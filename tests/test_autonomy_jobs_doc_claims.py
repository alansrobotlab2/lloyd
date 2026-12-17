"""`architecture/autonomy-jobs.md`'s fleet-membership statements stay true.

The doc refuses to restate schedules — "a copy of them here would be wrong within
a week, which is exactly how [[autonomy]]'s own hand-maintained inventory of 19
tasks came to describe four retired jobs" (`:25-31`) — and that bargain only holds
if *membership* is complete, because membership is the one thing the doc does
hand-type. It went stale twice inside three days (#919 on the rung ladder, #1102
on the fleet), and both times the sentence that rotted was a count.

Task **#86, nightly-iv-metrics-series**, is the live proof: it has run nightly
since 2026-09-15, and at base the doc did not contain the token `86` at all
(`grep -cE '\\b86\\b|iv-metrics|iv_metrics' architecture/autonomy-jobs.md` → 0),
while `:38` still bounded the fleet at "24 through 85". Nothing caught it:
`workers/sources/arch_review.py` offers a group as a review unit by its *heading
name* only (one `autonomy-jobs:Measure` entry in
`workers.sources.arch-review.groups` in `config.yaml`), so it never asks who is
*inside* a group, and `scripts/autonomy/validate_tasks.py` checks task-file
structure, not the doc.

So the checks here are deliberately **internal**: each derives its expectation
from another statement in the same doc — the group heading, the write-authority
table, the ids a paragraph actually names — rather than from the live fleet. An
internal check cannot go stale the way a hand-copied roster does, and it still
fails the moment two of the doc's own statements disagree, which is exactly how
this bug presented: the bound said 85, the newest job said 86.

The numbering note is the exception that proves the rule. It read "the fleet runs
24 through 86", a hand-typed ceiling, and a ceiling is false the moment the fleet
grows: #1102 set it to 86 and tasks #87–#90 were created on 2026-09-24/25, so the
literal rotted inside three days exactly as its own docstring predicted. It is now
a floor ("24 through 90 or beyond"), which no new task id can falsify, and it is
still the only `N through M` in `architecture/`. Every count the doc does type
carries the date it was true, and each is pinned to something re-derivable — the
pilot frozenset's line number against `app/autonomy.py` itself, the evidence verdicts
against the code path that writes them and against their own internal arithmetic,
the no-dependency count against the `depends_on` arrows the doc draws and §Distil's
own fleet size, and both membership tables against each other and against the four
newest jobs.

A second contract joined this file with item #1521 (2026-09-26): the
`_pipeline/` shorthand. The doc spells the prefix bare on twelve table and prose
lines, the root it names moved to `~/lloyd-data/` (`6426668b`, "Move all runtime
data out of the code tree into ~/lloyd-data", 2026-09-22), and at filing the only
sentence mapping shorthand to root was buried in §Distil — below the first table
row that uses the bare spelling, in a doc whose sibling architecture files all
spell the prefix the same bare way. The shorthand tests keep exactly one
definition, place it above every bare use, and make it point at [[data-home]],
which already owns the root-move rule (`architecture/data-home.md:33-34`).

A third contract joined with #2805 (2026-10-16): a job that has run must not be
described in live prose as one that never ran. §Watch the machinery stated that
#97 had never run and that its journal did not exist, two days after its first
nightly run had appended a row — a paragraph written from the skill and the
module's docstring, which is what it said itself, instead of from the artefact the
job had by then produced. The rule the four nodes at the foot of this file hold is
therefore about *form*: an undated never-run claim is unfalsifiable until it rots,
so every one in live prose has to carry the date it was measured and the command
that re-derives it, and a superseded claim survives only inside a dated §Review log
entry. No node here freezes a run count: #97 and #98 fire daily, so any number
typed into a test is false the next morning — which is the same reason the doc
dates its counts, and why the owed-check re-reads the count instead of a test
freezing it. #4096 added the two nodes that do compare a quoted count with the
queue, and they obey the rule by reading the number out of the sentence rather
than typing one: each re-derives `select count(*) from runs where task_id=N` as
of the instant that sentence itself quotes, so a record stays true as the counter
grows and only a number that never matched any reading goes red.

A fourth contract joined with #2806 (2026-10-16): what `config.yaml` offers as a
review unit has to be the doc's own list of groups, in both directions. The pair
was read one way only — a configured name with no heading is reported, a heading
with no configured entry is invisible — and §Watch the machinery went in as the
doc's eighth group with no entry beside the seven, so its seven jobs were in no
unit a reviewer could be sent to. The reconciliation reads the live config through
`workers.sources.get_sources_config` and the live doc through `find_section`, so it
binds the two files the cadence actually reads rather than two copies of them, and
its failure is demonstrated on a seeded heading rather than described.

A fifth contract joined with #3979 (2026-11-09): a read-back the doc asserts has to be
a read-back the code performs. §Watch the machinery placed #109 in the report-only row
because "its artifact is read back by #100's index exactly the way #91's scan artifact
is", and the second half of that was invented — `scripts/eval_instrument_index.py`
defines nine arms, names five task files in their `scheduled_by` fields (`#82 #86 #97
#101 #109`), and has never had a thinking-fidelity arm: `git grep -c thinking_fidelity
scripts/eval_instrument_index.py` returns no match at base and `git log -S fidelity --
scripts/eval_instrument_index.py` returns no commit. No node here caught it, because no
node read the module: the whole suite was green over the false sentence (182 passed at
base). The five nodes at the foot of this file therefore take the doc's read-back claims
and grade them against `eval_instrument_index.INSTRUMENTS` itself, so adding a real #91
arm makes the doc's claim admissible rather than pre-falsifying it — the same reason the
other contracts here derive their expectation from code or from another sentence in the
doc instead of typing a roster that rots.
"""

from __future__ import annotations

import ast
import inspect
import json
import re
import subprocess
from datetime import date, datetime, timedelta, timezone
# `date`: the 2026-10-14 onset row below; `timedelta`: #4096's as-of window and retention horizon
from pathlib import Path

import pytest

#: Reads the live `~/obsidian`, which no round under test controls — the gate
#: deselects it (`pytest.ini:10-13`). Same convention as
#: tests/test_autonomy_task_prompt_claims.py:83.
live_vault = pytest.mark.live_vault

ROOT = Path(__file__).resolve().parent.parent
DOC = ROOT / "architecture" / "autonomy-jobs.md"
ARCH_DIR = ROOT / "architecture"

#: The membership tables' single parser, now that the writers need one too (#2895).
#: Imported from the repo root the way `app/routers/automod.py:177` reaches
#: `scripts.automod.state`, and deliberately a module-level import here: a doc-claims file
#: that cannot load its own parser should fail at collection, not on whichever node reads a
#: table. The drift arithmetic below delegates to it; `_table` stays where it is because
#: twenty-odd other nodes in this file group those tables by tier or function, which is a
#: different question from who is a member.
from scripts.autonomy import jobs_membership as jm  # noqa: E402

FUNCTIONS_HEADER = jm.FUNCTIONS_HEADER
TIERS_HEADER = jm.TIERS_HEADER

#: The Measure-group jobs whose report has no scheduled consumer. Two sentences in
#: the doc count against this set — the "no consumer" heading and that paragraph's
#: closing "they are two of six" — so the set is stated once, here, and the
#: paragraph is checked to name exactly it. A job gaining or losing a consumer has
#: to move both sentences together, which is the point.
#:
#: #78 and #80 are not in this set and never were: they sit in §Bound entropy, and
#: until #3449 (2026-10-30) the only thing connecting them to this set was that
#: section's "the same position as two of the six jobs in Measure", a sentence that
#: named no member of the group whose number it quoted. #3449 gave the pair a
#: consumer of their own — a non-empty run of either files exactly one backlog item
#: on board `lloyd` — and deleted the cross-reference, which is why
#: `test_every_count_of_the_measure_group_matches_its_membership` now asserts that
#: pattern absent and `test_bound_entropy_states_the_filing_route_for_both_reports`
#: grades the route in its place, including a guard that no sentence anywhere in the
#: doc may again call either report unconsumed.
#:
#: #85 left on 2026-09-27 with the retirement Alan ruled on backlog **#1577**: its
#: slot was switched off on 2026-09-20, so it had no report to leave unconsumed.
#: That is why the membership lives here and not in the sentences — dropping the id
#: from this set is what forces the three counts in the doc to be edited in the
#: same commit, and why a doc that quietly kept "three of the seven" is red.
#: #70 LEFT this set on 2026-11-27. `42b056b0` (arch-review, #3453) recorded that the skill-lint
#: inventory has a consumer now and rewrote the sentence to "One of the six has no consumer"
#: — but did not move this set, which left both nodes below RED AT THAT COMMIT with no round's
#: diff present. They are repaired here rather than left because the `tests` rung then charged a
#: red to any round that edited the file it lives in (`new_failures` named it with no base probe
#: asked — #4649 has since moved that attribution onto the node's own probe at base), and because
#: the counts they grade are in the same Measure section this round edits for #4623. A job joins this set only when the
#: DOCUMENT says it has no consumer — never from a run.
NO_CONSUMER = {"#36"}

#: The table exactly as it shipped up to #5158: hand-listed, one..nineteen, then `twenty` with
#: only its three first compounds, `thirty` with its three, and a bare `forty`. Named rather
#: than inlined because it is the seed of
#: `test_the_words_leg_fires_on_the_table_that_shipped_red` below — the hole in this table is
#: triage's measured `KeyError: 'twenty-four'` — and a seed re-typed from memory drifts from
#: the thing it is meant to seed. `git show 848437fb4:tests/test_autonomy_jobs_doc_claims.py`
#: answers this dict, byte for byte.
_WORDS_LISTED = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13,
    "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
    "nineteen": 19, "twenty": 20, "twenty-one": 21, "twenty-two": 22, "twenty-three": 23,
    "thirty": 30, "thirty-one": 31,
    "thirty-two": 32, "thirty-three": 33, "forty": 40,
}

# #5158: the table above jumps from `twenty-three` to `thirty` — so `twenty-four`, a perfectly
# legal English word the day §Watch the machinery gains its 24th member, raised
# `KeyError: 'twenty-four'` inside `_num` instead of failing with a verdict. Filled by
# composition rather than by adding the eleven missing words one at a time: a hand-listed table
# can only ever be as wide as the roster that was read the day it was written, and #4727's own
# docstring says a rostering round moves that count. `_WORDS_LISTED` stays untouched above so
# the composition is what is measured, and
# `test_every_spelled_number_word_in_the_doc_resolves_through_words` fails naming any word that
# still does not resolve, so a wider roster produces a named gap, not a crash.
_WORDS = dict(_WORDS_LISTED)
for _tens_word, _tens in (("twenty", 20), ("thirty", 30), ("forty", 40), ("fifty", 50),
                          ("sixty", 60), ("seventy", 70), ("eighty", 80), ("ninety", 90)):
    _WORDS.setdefault(_tens_word, _tens)
    for _unit_word, _unit in tuple(_WORDS.items()):
        if 1 <= _unit <= 9 and _unit_word in (
                "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"):
            _WORDS.setdefault(f"{_tens_word}-{_unit_word}", _tens + _unit)
del _tens_word, _tens, _unit_word, _unit

#: The jobs created since the last membership pass that both tables must list:
#: #90 (`corpus-shape-trend`, the shape metrics over four nightly corpora, created
#: 2026-09-25) and #91–#97, created between 2026-09-29 and 2026-10-11, which
#: reached 2026-10-12 with no entry anywhere in the document. The omission was
#: invisible to `test_every_job_has_one_function_and_exactly_one_write_tier`
#: because it cross-checks the two tables against *each other*: symmetric omission
#: passes, and no test reads `~/obsidian/autonomy/` (#2631 owns that check).
#: #91–#97 joined the tables through #2630.
NEW_JOBS = ("#90", "#91", "#92", "#93", "#94", "#95", "#96", "#97")

#: The three paper digests #2630 took out of the membership tables. Each was a
#: `research-agent` job that read one named arXiv paper into exactly one knowledge
#: note and was dispatched interactively on 2026-09-24; as of 2026-10-12 no
#: `87-*.md`, `88-*.md` or `89-*.md` exists in `~/obsidian/autonomy/` or in its
#: `_archived/`. They are the mirror image of the seven omissions above — the
#: tables named members with no task file behind them — and both directions were
#: unnoticed for the same reason: nothing reconciles the tables with the directory.
#: #90, created the same fortnight and still a live task file, is the positive
#: control in `test_the_departed_paper_digests_hold_no_membership_row`.
DEPARTED = ("#87", "#88", "#89")

#: The jobs §Watch the machinery holds, each with the schedule its own task file's
#: `frequency:` declares and three phrases its entry has to contain: what it reads,
#: the artefact it writes, and one thing it must not do. Read off
#: `~/obsidian/autonomy/9[1-7]-*.md` on 2026-10-12, off `99-*.md` on 2026-10-16
#: (#2813) and off `100-*.md`/`101-*.md` on 2026-10-17 (#2881), and typed here rather
#: than parsed from the vault on purpose: a check that opened the task directory is a
#: `live_vault` read, which the gate deselects (`pytest.ini:10-13`), and every
#: clause #2630 was accepted on has to be gradable by the rung that really runs.
#: The two 2026-10-16 arrivals are `status: draft`, which is no bar: #98 and #99 are
#: draft too and both are listed, because the table records what a filed task file
#: names, not what the scheduler has armed.
WATCH_JOBS = {
    91: ("daily", "~/lloyd-data/sessions", "thinking-fidelity-prevalence.jsonl",
         "preserve_thinking_iterations"),
    92: ("daily", "agent-llm-primary", "vllm_prefix_miss_", "stage or commit"),
    93: ("daily", "~/lloyd-data/autonomy-runs", "backlog draft", "learn --out"),
    94: ("daily", "mental-models.md", "referential-integrity/", "expect-dangling"),
    95: ("daily", "api/workers/status", "mitigation_drill.json",
         "scripts.mitigation_drill"),
    96: ("weekly", "name_prior_corpus.jsonl", "eval/djev/name_prior_", "--samples"),
    97: ("daily", "automod ledger", "landed_outcomes.jsonl", "--since"),
    # #2813: the four probes read off ~/obsidian/autonomy/99-supply-chain-inventory-regen.md
    99: ("weekly", "eval/supply-chain/baseline.yaml", "~/lloyd-data/supply-chain/",
         "`Write` or `Edit`"),
    # #2881: the four probes read off ~/obsidian/autonomy/100-eval-instrument-index-daily.md
    # and 101-gate-to-land-lag-daily-record.md on 2026-10-17. Both declare
    # `frequency: daily`, both write exactly one dated row to one JSONL outside this
    # repo, and neither may re-sort or compact the history it just appended. #100's
    # read is spelled `wc -l` — the count step its own task file names — rather than
    # the publisher's module name, because that module's name appearing in any module
    # is what `test_no_gate_promotion_or_rollback_path_reads_the_index` counts as a
    # reader of the published index outside the publisher itself.
    100: ("daily", "wc -l", "instrument-index.jsonl", "re-sort"),
    101: ("daily", "gate_to_land_lag.py", "gate_to_land_lag.jsonl", "re-sort"),
    # #3012: the four probes read off ~/obsidian/autonomy/102-find-all-arms-run.md
    # and 103-code-rules-census-weekly.md on 2026-10-19. Both declare
    # `frequency: weekly` and both sit `status: draft`, which is no bar — #98 and #99
    # are draft rows here already, because the table records what a filed task file
    # names, not what the scheduler has armed. #102's read is the engine lock it
    # waits on rather than the driver it launches: waiting on `primary.lock` with a
    # bounded timeout is the whole reason the task exists (#2962 — a `flock -n`
    # one-shot exits silently while a round holds that lock), and its bound is the
    # one its description states, since the file carries no `objective_checks` block.
    # #103's read is the rules file its hits are measured against and its bound the
    # flag that would move the filing somewhere no later reader looks.
    102: ("weekly", "primary.lock", "find-all-", "report the run"),
    103: ("weekly", "code_rules.toml", "code-rules-census", "--no-file"),
    # #3633: the four probes read off ~/obsidian/autonomy/105-check-health-census-weekly.md
    # on 2026-10-31. `reads` is the module its front-matter `command:` drives, `writes`
    # the one journal that command appends (`--record`), and `prohibition` the bound the
    # task file puts on its own verdict — it may call a check `vacuous` and must not
    # "retire, disable or weaken" one — which is why the tier table has it in
    # `Reports only` beside #97 rather than with #94, whose ledger rewrite is a write.
    105: ("weekly", "check_health_census", "check_health_census.jsonl",
          "retires, disables or weakens"),
    # The #105 entry ABOVE, and why its Freq is the cadence its MODULE ships rather than
    # the `frequency:` its task file declares: the module is the artifact the cadence
    # executes at — the task's own `command:` runs this module, so what the module states
    # is what a run carries, while the field is only what the scheduler would read if the
    # task were armed. Grading the row off the module therefore tests the thing that
    # happens; grading it off the field would test a word. #3777 moved every artefact code
    # CAN reach to weekly, and the one surface it could not reach has agreed since: the
    # file has read `weekly` since #3782 closed on 2026-11-09, when a person moved
    # `frequency:` `daily` → `weekly` (a #724 dispatch-affecting write, which is exactly
    # why the module, not the field, is what code is graded against). The task is `draft`,
    # so nothing is armed either way.
    # `test_watch_105_cadence_is_the_module_not_its_frozen_field` below grades this entry
    # against the module instead of the task file, and `tests/test_check_health_census.py`
    # reads `JOURNAL_NAME` out of that module rather than copying it, so renaming either
    # constant reddens both files instead of leaving one of them holding the old name.
    # And `test_no_watch_105_rationale_says_the_field_is_frozen_or_owed` forbids this note
    # from ever going back to the retired reason, because a note that mis-states why an
    # exception exists is how a future pass refuses a legitimate change to that field.
    # #3456: the four probes read off ~/obsidian/autonomy/106-published-maxima-probe-daily-record.md
    # on 2026-11-01. `reads` is the recorder the task file exists to call — shipped in 621192c4 and
    # never invoked outside a test until this cadence — `writes` the one journal that command
    # appends unconditionally (there is no `--record` flag to pass, which is the difference from
    # #101's entry above), and `prohibition` the bound the task file puts on its own verdict: a red
    # row is the drift check working, and the job may report it but must not "re-publish" the
    # paired-check constant it compared against — which is why the tier table has it in
    # `Reports only` beside #101 rather than with #103, whose file write is a write.
    106: ("daily", "published_maxima_probe.py", "published-maxima.jsonl",
          "never re-publish"),
    # #3738: the four probes read off
    # ~/obsidian/autonomy/107-scheduled-ceiling-flip-gate-daily-record.md on 2026-11-03.
    # `frequency: daily` with no `runs_per_day` key and `status: draft` — neither is a
    # bar, for the standing reason above — and unlike #100 and #101, whose rows were
    # written before either had a run, this one's journal already holds a real row, so
    # `reads` is taken from the recorder as well as the task file. It names the gate
    # module the single command drives rather than the ledger file that module opens,
    # because the flag is what decides which ledger is read: `readings_path()` follows
    # `LLOYD_SCHEDULED_CEILING_LEDGER` and ignores `--ledger` entirely. The prohibition
    # is spelled as the act (`never add`) and not the bare flag, because a flag token on
    # a command line where every other token is already forbidden is the shape that
    # reads as permitted.
    107: ("daily", "scheduled_ceiling_flip_gate", "flip-gate-readings.jsonl",
          "never add `--ledger`"),
    # #3895: the four reads taken from
    # ~/obsidian/autonomy/109-behaviour-exhibit-daily.md on 2026-11-07, the day its file
    # entered the directory. `frequency: daily` and `status: draft` — neither is a bar, for
    # the standing reason above. The sweep is #3749's owed measurement made a cadence: the
    # artifact it appends is the store #100's index scores the `behaviour_exhibit` arm from
    # at `cadence_days: 1`, so the instrument stops being two snapshots, and the
    # prohibition is the flag list the task file forbids verbatim — every one of them
    # changes what is measured or where the artifact lands, which is what #100 resolves.
    109: ("daily", "behaviour_exhibit", "behaviour-exhibit-YYYY-MM-DD.jsonl",
          "never add `--out`"),
    # #4765 2026-12-02, read off ~/obsidian/autonomy/113-funnel-census-weekly.md and
    # skills/funnel-census-weekly/SKILL.md the day it was filed. The round that gave the
    # instrument index's `funnel_census` arm its `scheduled_by` had to roster the writer
    # here too: `validate_tasks.py`'s DOC_MEMBERSHIP fires on a live task file that no
    # membership table names. §Measure is closed to it by the 2026-10-17 placement ruling
    # — that is what MEASURE_IDS_AT_RULING below grades — so §Watch holds it, on the
    # reading #100 and #101 got and for the same reason: it appends one dated artifact and
    # files nothing. `status: draft` is no bar, for the standing reason above.
    # #4727 2026-12-02, read off ~/obsidian/autonomy/112-loaded-memory-dose-rate-daily-record.md
    # the day it was rostered. Cadence is that file's own `frequency: daily`; the read is the
    # one command its description states verbatim, `python
    # scripts/maintenance/loaded_memory_dose_rate.py --record`, whose script name is the
    # strongest substring that identifies the read in the doc's cell; the write is the
    # artifact that file names in its own `regex` objective check,
    # `loaded-memory-dose-rate.jsonl`; the prohibition is the ban that file spells out in
    # capitals — "`--record` is the ONLY flag this job may ever pass, and `--vault` in
    # particular must NEVER be added" — because `--vault` redirects the vault the script
    # MEASURES while `record_path()` still follows `scripts/automod/state.py`'s STATE_DIR, so
    # a reading taken from a copy lands in the live journal and, on the `(date, file)` dedup,
    # claims that UTC date's slot against the day's real reading. §Watch's placement, not
    # §Measure's: #112 scores no fleet arm, it measures its own surface's dose, and §Measure
    # is closed to it by the 2026-10-17 placement ruling that MEASURE_IDS_AT_RULING grades.
    112: ("daily", "loaded_memory_dose_rate.py", "loaded-memory-dose-rate.jsonl",
          "`--vault` in particular must NEVER be added"),
    113: ("weekly", "workers.db", "funnel-<date>.json", "never pass `--days`"),
    # #4833: the four probes read off ~/obsidian/autonomy/114-tool-quality-weekly.md on
    # 2026-12-03. `status: draft` is no bar, the way #98 and #99 are no bar: the row records
    # what a filed task file names, not what the scheduler has armed. The reads probe is
    # `app.paths.SESSIONS_DIR` because that is the token the task file itself prints for the
    # corpus, and the prohibition probe is `--days`, the one flag its description says raises
    # `TypeError`.
    114: ("weekly", "app.paths.SESSIONS_DIR", "eval/tool-quality", "--days"),
    # #4874: the four probes read off ~/obsidian/autonomy/115-witness-naming-weekly-record.md
    # on 2026-12-05. `frequency: weekly` is #4262's 2026-12-01 ruling that the count moves at
    # single digits a month. The reads probe names the report module rather than a data root
    # because the job reads no store: it reads the vault's committed tree through
    # `git ls-files`, which is what `scripts.maintenance.witness_naming_report` shells out to.
    # The writes probe is the journal's own filename, and the boundary probe is the flag the
    # report must never grow — the append belongs to the second program in the pipeline, and
    # the report's no-writes node is why.
    115: ("weekly", "scripts.maintenance.witness_naming_report", "witness-naming.jsonl",
          "--record"),
    # #4905: the four probes read off ~/obsidian/autonomy/116-constraint-conflict-visibility-arms.md
    # on 2026-12-06. The file declares `frequency: weekly` and sits `status: draft` — like #102
    # and #103 the row records what a filed task file names, not what the scheduler dispatches.
    # The reads probe is the baselines directory its STEP 0 re-fire gate lists (and the module
    # that owns the bench), the writes probe the dated artifact prefix its verify step reads
    # back, the prohibition the bound its description puts on the run's own reach.
    116: ("weekly", "constraint_conflict", "constraint-conflict-visibility-",
          "pool state"),
    # #4948's implement step, rostered repo-side by `6063b6a72`. These four probes are the task
    # file's OWN phrases: read off ~/obsidian/autonomy/117-calibrate-record.md and re-typed
    # verbatim, which is why 117 sits in `PROVENANCE_GRADED_WATCH_IDS` (#4960 clause 2) and
    # `test_the_probes_a_watch_entry_pins_still_trace_to_their_task_file` re-derives every one
    # of them from the file instead of trusting this line. The first pass typed the fourth from
    # the doc's own cell — `"primary engine"`, which is the row's wording, while the file at
    # :14-15 say the run shares the `primary` GRADER with any round in flight — so doc and
    # constant agreed with each other and with nothing, the exact hole that node exists to close.
    # That closure runs on the `-m live_vault` path only: the mark is what the default expression
    # deselects, so the nightly run and any round naming the node explicitly are its graders, and
    # a gated node still sees doc-against-constant alone. That is the marker's own stated reason
    # (#4727 clause 5: the board is not the round's to control), not something closable from the
    # repo side, and it is recorded on #4951 rather than worked around by dropping the mark.
    # `frequency: none` (file :18) is OUTSIDE the scheduler vocabulary, so
    # `_frequency_interval_seconds` resolves no interval and the task is never due: the row
    # records the declared word, and the single fire it can ever have is hand-invoked.
    # Cadence-derived §Watch Freq cells come from entry 0, so this also sets the table cell. Each
    # probe also sits in its OWN §Watch cell, and
    # `test_117s_watch_row_puts_each_probe_in_the_column_its_constant_names` is what grades that,
    # cell by cell: the parametrised row node asks only that each phrase appear SOMEWHERE in the
    # row, so without that node a probe relocated into another column would stay green. The reads
    # probe is the
    # idle-window guard's pid path (file :13, restated :105), the writes probe the one calibration
    # row the detached run appends (file :52), and the prohibition the bound the file puts on its
    # own turn — the row is read on a later pass and is "never reported from the launching turn"
    # (file :100, lower case there; the description at :16 spells the same bound NEVER, and
    # containment here is case-sensitive, so the probe cites :100 and not the description).
    117: ("none", "~/.local/state/lloyd-automod/*.running", "review_calibration.jsonl",
          "never reported from the launching turn"),
    # #5150, on #4960's shape: this job carries the `tool_not_called` block on `Write` and `Edit`
    # that #112, #114 and #115 have (`118-guardrail-shrink-watch-daily-record.md:10-13`), so its
    # read-only bound is checked by the runner and not only by the row's prose, and its probes are
    # the task file's own words, so they are graded as #112's and #115's are. Cadence is that
    # file's own `frequency: daily` (:62); the reads probe is its step 1, the script plus the one
    # flag that makes it journal at all; the writes probe is the journal its own `name:` line
    # parenthesises (:67); the prohibition is the same file's "Never edit, truncate, re-sort,
    # compact or dedupe that jsonl", minus the clause after the colon — the journal-integrity
    # bound, the one a later hand is most likely to trade away for a tidier series.
    118: ("daily", "guardrail_shrink_watch.py --record", "guardrail_shrink_watch.jsonl",
          "Never edit, truncate, re-sort, compact or dedupe that jsonl"),
    # #5235, on #5150's shape: #119 arrived through the vault route (vault `829b065ff` landed
    # `skills/prediction-ledger-weekly` and `119-prediction-ledger-weekly.md` together), which
    # never calls `jobs_membership.report_at_filing`, so its probes are the task file's own
    # words. Cadence is that file's own `frequency: weekly`; the reads probe is its step 1's
    # one command, flag included; the writes probe is the series file its publishes paragraph
    # names beside the autoresearch ledger; the prohibition is the same file's run-once bound,
    # spelled in lower case there — the one bound whose breach silently doubles a weekly row.
    119: ("weekly", "scripts.autoresearch.prediction_ledger --days 28",
          "autoresearch-prediction-ledger-rows.jsonl",
          "never invoke the command twice in one run"),
}

#: Every `depends_on` edge the fleet declares, as the wiring diagram's parent ─► child
#: arrows. Verified parent-by-parent on 2026-09-26 for the ten, and on 2026-11-16 for the
#: two #4094 adds, read as child→parent: 74→48, 48→24, 39→42, 58→57, 42→38, 40→39,
#: 83→58, 47→40, 51→56, 57→56, **82→81**, **98→24** — i.e. each pair below reads the
#: other way round. `82-nightly-retrieval-eval.md` has declared `depends_on: 81` since the
#: vault commit `a01fa34f` (2026-10-29) and `98-retag-untagged-facts.md` `depends_on: 24`
#: since its own file arrived; neither was ever drawn, which is what #4094 is about. The
#: twelve declarers, `GET /api/autonomy/tasks` measured 2026-11-16: 39, 40, 42, 47, 48,
#: 51, 57, 58, 74, 82, 83, 98.
#:
#: The name carries no number on purpose. This constant was `TEN_EDGES` and held ten pairs
#: while the fleet declared twelve, and a name that states a count is a second copy of a
#: number nothing checks — the same defect as the doc sentence, one file away from it.
WIRING_EDGES = {
    ("#38", "#42"), ("#42", "#39"), ("#39", "#40"), ("#40", "#47"),
    ("#56", "#57"), ("#57", "#58"), ("#58", "#83"), ("#56", "#51"),
    ("#24", "#48"), ("#48", "#74"), ("#81", "#82"), ("#24", "#98"),
}

#: The tail of §The wiring's sentence, which is what locates the fenced diagram beneath it.
#: The numeral in front of it is deliberately absent: #4094 retyped that word from `Ten` to
#: `Twelve`, and a locator carrying the count it describes crashes on the very correction it
#: exists to catch. The phrase is NOT unique — as measured 2026-11-29 the doc's §Review log
#: quotes this same sentence while recording #4094, so `grep -cF` over the doc answers 2 —
#: which is why `_diagram_edges` below chooses a mention by what FOLLOWS it and never by
#: which mention happens to stand first (#4706).
WIRING_EDGE_PHRASE = "`depends_on` edges exist"

#: One hop of the wiring diagram: `#38 ─► #42`. The lookahead is what keeps every hop of a
#: chain — `#38 ─► #42 ─► #39` has to yield two edges, and a plain findall would consume
#: `#42` in the first match and lose the second. The `──►` in the diagram's annotation
#: column never matches, because no `#id` precedes it. The seeded controls under #4706 read
#: this same pattern, so a control and the helper cannot disagree about what an arrow is.
WIRING_ARROW = re.compile(r"#(\d+)\s+─►\s+(?=#(\d+))")


def _text() -> str:
    return DOC.read_text()


def _flat(text: str) -> str:
    """Prose with hard wraps collapsed, so a sentence can be matched whole.

    The doc wraps near 88 columns, so "two\nof the six have no consumer" is one
    sentence across two lines; matching a sentence against raw lines would
    match nothing and read as absence.
    """
    return re.sub(r"\s+", " ", text)


def _slug(heading: str) -> str:
    """GitHub's anchor for a heading: lowercase, punctuation dropped, spaces to hyphens."""
    return re.sub(r"[^a-z0-9 _-]", "", heading.lower()).replace(" ", "-")


def _ids(cell: str) -> list[str]:
    """The `#NN` job ids in a table cell or a stretch of prose, in the order written."""
    return [f"#{n}" for n in re.findall(r"#(\d+)", cell)]


def _group_names() -> list[str]:
    """The function groups' heading prefixes, read from §The functions' first column.

    Derived rather than typed: a second hand-maintained list of the eight groups is
    exactly the thing this file keeps having to correct, and the table's own link text
    *is* the prefix of the heading the anchors must resolve to. So the node below
    follows the table instead of policing a copy of it.
    """
    body = _text().split("## The functions", 1)[1].split("\n## ", 1)[0]
    names = re.findall(r"^\| \[([^\]]+)\]\(#[^)]*\) \|", body, re.M)
    assert len(names) == 8, (
        f"§The functions' first column yields {len(names)} group links ({names}), not "
        f"the eight the doc's prose claims — the anchor node cannot tell a stale slug "
        f"from a table it cannot read")
    return names

def _measure_heading() -> str:
    m = re.search(r"^## (Measure: .+)$", _text(), re.M)
    assert m, "architecture/autonomy-jobs.md has no `## Measure:` group heading"
    return m.group(1)


def _measure_ids() -> list[str]:
    """The group's membership as the group's own heading states it.

    Every other membership statement in the doc points back at this line, so
    deriving the expectation from it is what keeps these tests from pinning a
    number that has itself already rotted.
    """
    return _ids(_measure_heading())


def _table(header: str) -> dict[str, tuple[list[str], str | None]]:
    """Rows under `header`: `{first cell: (job ids, trailing count cell or None)}`."""
    lines = _text().splitlines()
    i = lines.index(header)
    out: dict[str, tuple[list[str], str | None]] = {}
    for line in lines[i + 2:]:                        # header, then the |---|---| rule
        if not line.startswith("|"):
            break
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        count = cells[-1] if re.fullmatch(r"\d+", cells[-1]) else None
        out[cells[0]] = (_ids(cells[1]), count)
    return out


def _count(flat: str, pattern: str, what: str) -> tuple[int, int, str]:
    """The two number-words of a membership sentence, as `(numerator, denominator, matched text)`."""
    m = re.search(pattern, flat, re.I)
    assert m, f"no sentence matches /{pattern}/ — {what}"
    return _WORDS[m.group(1).lower()], _WORDS[m.group(2).lower()], m.group(0)


def _num(tok: str, table: "dict[str, int] | None" = None) -> int:
    """A count written either way the doc writes them: `36` or `thirty-six`.

    `table` defaults to the live `_WORDS`, and every caller in this file passes nothing. It is
    a parameter for one reason: `test_the_words_leg_fires_on_the_table_that_shipped_red` asks
    this exact function to read a word out of the table as it shipped before #5158, so that the
    failure mode is the real `_num` raising on the real word rather than a stand-in dict made to
    look like it. A caller that cannot reproduce the incident through the function the incident
    happened in has not reproduced it.
    """
    words = _WORDS if table is None else table
    return int(tok) if tok.isdigit() else words[tok.lower()]


def _functions_section() -> str:
    """§The functions and its three subsections, prose flattened.

    Stops at the first job-group heading so a claim checked "in §The functions" is
    not silently satisfied by the same words in a group section — §Distil, three
    sections on, states the pilot frozenset and the fleet size too, and the whole
    defect #1520 is about is those two sections disagreeing.
    """
    return _flat(_text().split("## The functions", 1)[1].split("\n## Ingest", 1)[0])


def _diagram_edges(text: str | None = None) -> set[tuple[str, str]]:
    """The arrows of the wiring diagram, as `{(parent, child)}`.

    The doc's answer to "how many jobs declare a dependency" is the sentence these
    arrows belong to, so reading the count off the diagram is reading it off the
    doc rather than off a constant — and a count that disagrees with its own diagram
    is a defect on either side. `WIRING_ARROW` keeps every hop of a chain, and the
    `──►` in the annotation column never matches it, because no `#id` precedes that one.

    The slice key is `WIRING_EDGE_PHRASE` — the tail of the sentence, without the
    numeral that used to open it. Keying on the count meant that the edit #4094 asks
    for, retyping that word to `Twelve`, raised IndexError in every caller of this
    helper at once: a locator that breaks when the number it describes changes cannot
    tell you the number changed, it can only crash.

    The key is not unique, so a mention is chosen by what FOLLOWS it, never by which
    mention is first. As measured 2026-11-29 the live doc carries the phrase twice: §The
    wiring's own sentence, and a §Review-log entry quoting that sentence while it records
    #4094 — the quote and this helper arrived in the same commit, `cfd772ed`. The
    §Review-log mention is the one this rule exists to skip: it is dated history, its next
    fence holds a quoted command rather than a picture, and a log entry that reproduced an
    older diagram would be quoting a superseded copy. So each mention's following fenced
    block is a candidate, and the diagram is the candidate that actually bears `#id ─► #id`
    arrows — the live sentence's fence is full of them, the log quote's next fence holds
    none. Candidates are taken from the live half (everything above `## Review log`, the
    same split `_review_log` and `_live_prose` use) before the whole file, so history
    cannot win even if it does bear arrows; the whole file is the fallback only for a doc
    with no §Review log at all.

    #4706 replaced `split(key, 1)` here, which was right on the live doc by two coincidences
    stacked: the real sentence happening to stand above the quote, and the doc holding no
    fenced block at all above the diagram. A quote of the phrase seeded into the live half
    above §The wiring moves the cut onto whatever fence the quote carries, and taking the
    LAST occurrence — the mistake #4529 rejected for the skill's heading — passes on today's
    doc and goes wrong the first time a mention lands below the diagram. Both directions are
    pinned by the seeded nodes under #4706.

    No candidate bearing arrows is a named failure rather than an IndexError: the same crash
    #4094 removed for a changing numeral is still reachable when the sentence survives as
    prose and its diagram does not, and four call sites read a set back out of this.

    `text` is a parameter defaulting to the live read — the `_probes_section(text=None)`
    shape — so the seeded nodes run THIS reader over a doc whose quote sits above the
    diagram, or whose fence is gone, without writing to `architecture/autonomy-jobs.md`.
    """
    if text is None:
        text = _text()

    live_half = text.split("## Review log", 1)[0]
    for scope in ((live_half, text) if live_half != text else (text,)):
        for found in re.finditer(re.escape(WIRING_EDGE_PHRASE), scope):
            parts = scope[found.end():].split("```", 2)
            if len(parts) < 3:
                continue                                  # no fence follows this mention
            edges = {(f"#{a}", f"#{b}") for a, b in WIRING_ARROW.findall(parts[1])}
            if edges:
                return edges

    mentions = len(re.findall(re.escape(WIRING_EDGE_PHRASE), text))
    fenced = sum(1 for f in re.finditer(re.escape(WIRING_EDGE_PHRASE), text)
                 if len(text[f.end():].split("```", 2)) >= 3)
    raise AssertionError(
        f"{DOC} carries no fenced block of `#id ─► #id` arrows after any mention of "
        f"{WIRING_EDGE_PHRASE!r} — {mentions} mention(s), {fenced} of them followed by a "
        f"fence. §The wiring's diagram is the only arrow-bearing block in the doc, so "
        f"either its sentence survives as prose with the diagram deleted or the phrase "
        f"survives only where it is quoted; either way the dependency nodes that read a "
        f"picture out of this helper have no picture to grade (#4706).")


def _review_log() -> str:
    """The dated §Review log, which records what was true on the day it says."""
    log = _text().split("## Review log", 1)
    assert len(log) == 2, "architecture/autonomy-jobs.md has no §Review log to keep history in"
    return log[1]


def _live_prose() -> str:
    """Everything except the §Review log: the part a reader takes as current."""
    return _text().split("## Review log", 1)[0]


def _parked_job_section() -> str:
    """§#68 — the parked-job subsection, prose flattened.

    Scoped to the subsection rather than the whole document so a citation checked
    "in the parked job's hazard" cannot be satisfied by the same id named in some
    other section, the way #1520 is about two sections disagreeing.
    """
    after = _text().split("### #68 — the name outlived the job", 1)
    assert len(after) == 2, "architecture/autonomy-jobs.md has no §#68 subsection to scope to"
    return _flat(re.split(r"\n#{2,3} ", after[1], 1)[0])


# ── clause 1 — #86 has an entry, and it states the four contract points ───────


def test_the_measure_group_lists_the_live_iv_metrics_series():
    """Clause 1, membership. #86 is `up_next`, `frequency: daily`, with eight
    run records since 2026-09-15, and appears nowhere in the document that says
    what each scheduled task is for.
    """
    assert "#86" in _measure_ids(), (
        "#86 nightly-iv-metrics-series is a live daily task with nightly runs "
        "since 2026-09-15 and no Measure-group entry, so the one document that "
        "says what a scheduled job is for is silent about a nightly primary-engine "
        "turn inside the 01:00-04:00 window the reflection chain also occupies")


def test_the_86_entry_states_its_frequency_its_subject_and_its_two_prohibitions():
    """Clause 1, content: its frequency, what it watches, that it appends one row
    per run to `_pipeline/reflection/iv-metrics.jsonl` with the median window keyed
    per UTC night, and that it must not write `usage.db` or hand-write a row.

    The first probe used to read `one row per night`, and #4623 is why it does not:
    that sentence was false on the live file the day it was written (71 rows over 67
    UTC dates), and the append-per-*run* invariant is what the `why` gloss below has
    always named. The night is the unit of the median window, not of the append, so
    the second probe is what now pins that distinction — a doc that drifted back to
    "per night" as an append guarantee would satisfy the first probe and fail this one.
    """
    section = _text().split("## Measure:", 1)[1].split("\n## ", 1)[0]
    row = next((ln for ln in section.splitlines() if re.match(r"\|\s*#86\s*\|", ln)), None)
    assert row, "#86 has no row in the Measure group's ID/Freq/Watches/Role table"
    cells = [c.strip() for c in row.strip().strip("|").split("|")]
    assert len(cells) == 4, f"the #86 row needs the table's four cells, got {cells}"
    assert cells[1] == "daily", f"the task file declares `frequency: daily`; Freq cell reads {cells[1]!r}"
    assert "observer" in cells[2].lower(), f"the Watches cell must name its subject, reads {cells[2]!r}"

    assert "**#86" in section, "#86 has no prose entry in the Measure section"
    body = _flat(section.split("**#86", 1)[1].split("\n### ", 1)[0])
    for probe, why in (
        (r"one row per run", "one append per run is the invariant, not a style"),
        (r"one rate per UTC", "the median window is keyed per UTC night (#4623)"),
        (r"_pipeline/reflection/iv-metrics\.jsonl", "where the series lands"),
        (r"nightly|daily", "how often it runs"),
        (r"dropped_rate", "the number it watches"),
        (r"usage\.db", "the store it must never write"),
        (r"hand-writ", "what a missing night must never be papered over with"),
    ):
        assert re.search(probe, body, re.I), (
            f"the #86 entry never states {why}; no /{probe}/ in {body[:300]!r}")


# ── clause 4 — the numbering note floors the range, and nothing else types it ─


def _numbering_note() -> str:
    m = re.search(r"^ordered: (.+)$", _text(), re.M)
    assert m, "the numbering note no longer starts a line with `ordered: `"
    return m.group(1)


def test_the_fleet_bound_floors_the_range_at_the_newest_task():
    """Clause 4, first half. This node was `test_the_fleet_bound_reads_24_through_86`
    and asserted that literal; #1520 retires the literal, so the name goes with it.

    The note is the last hand-typed fleet bound in the doc set. At base it read "24
    through 86" — a ceiling one job below the newest live task, which is the
    inference that made #86 invisible (#1102). #1102 repaired the string to 86, and
    #87, #88, #89 and #90 were created on 2026-09-24 and 2026-09-25, so the repaired
    literal was false within three days: a ceiling is re-falsified by every task
    someone files. What is asserted now is a floor — the range must reach at least
    the newest live id and must say it stops nowhere ("or beyond") — which is true
    for every fleet that will ever succeed this one.
    """
    note = _numbering_note()
    ranges = re.findall(r"\b(\d+) through (\d+)\b", note)
    assert len(ranges) == 1, f"expected exactly one id range in the numbering note: {note!r}"
    low, high = int(ranges[0][0]), int(ranges[0][1])
    assert low == 24, f"the note's range starts at {low}, not 24 — 24 is the oldest live task id"
    # The ceiling to beat is read off the doc's own membership tables, not typed
    # here: clause 5 requires the newest four jobs to be listed, so a job added to
    # the tables raises this floor without anyone remembering to raise a constant —
    # and a job omitted from the tables is clause 5's failure, not this one's silence.
    newest = max(int(i[1:]) for i in
                 [j for ids, _ in _table(FUNCTIONS_HEADER).values() for j in ids])
    assert high >= newest, (
        f"{note!r} tops out at {high} while the membership tables list job #{newest} "
        f"— the defect #1102 closed for 86 and #1520 for 90")
    assert "or beyond" in note, (
        f"{note!r} states a ceiling again: it is false the day after the next job is "
        f"filed, which is what let '24 through 86' rot twice")


def test_no_second_fleet_bound_appears_anywhere_in_architecture():
    """Clause 4, second half: repairing one bound must not seed others. Every
    `N through M` in `architecture/` is enumerated, so an integer copied into
    `index.md` — whose "each of the 32 scheduled jobs" count rotted inside three
    days — fails here instead of in next month's arch review.

    What is pinned is the *number* of typed ranges, their file, and that the one
    range travels with its date; not which line it lands on. The doc wraps near 88
    columns, so a rewrap is not a defect and an exact-string pin would fail on
    formatting — that is how a bound comes to look "not our problem" and stop being
    checked.
    """
    # Live prose only, since #2813: the §Review log entry of that day quotes the
    # bound it found ("the hand-typed floor moved to `24 through 99 or beyond`"),
    # and that quotation is the dated record of what the note said before it moved.
    # A scan of raw lines would read the quote as a second hand-maintained ceiling.
    found = {md.name: [ln.strip() for ln in _live_prose().splitlines()
                       if re.search(r"\b\d+\s+through\s+\d+\b", ln)]
             if md.name == "autonomy-jobs.md" else
             [ln.strip() for ln in md.read_text().splitlines()
              if re.search(r"\b\d+\s+through\s+\d+\b", ln)]
             for md in sorted(ARCH_DIR.glob("*.md"))}
    found = {k: v for k, v in found.items() if v}
    assert set(found) == {"autonomy-jobs.md"}, (
        f"a fleet id range is typed somewhere it was not before: {found}")
    lines = found["autonomy-jobs.md"]
    assert len(lines) == 1, (
        f"autonomy-jobs.md now types {len(lines)} id ranges: {lines} — one bound is "
        f"the agreed shape, a second one is a second thing to rot")
    assert "or beyond" in lines[0], (
        f"the one id range reads {lines[0]!r} without the floor wording, so it is a "
        f"ceiling again — or some other sentence has taken the numbering note's place")
    near = _flat(_text()).split("or beyond", 1)[1][:160]
    assert "tasks were retired" in near, (
        f"the sentence after 'or beyond' is no longer the numbering note: {near[:80]!r}")
    assert re.search(r"\(\d{4}-\d{2}-\d{2}\)", near), (
        f"the typed range carries no date near it: {near[:80]!r} — an id that reaches "
        f"90 is a measurement of one day, and the day has to travel with it")
    # The same integer can also arrive wearing a validator's clothes: this doc
    # used to close the #85 entry with "all 33 task files pass them", which read
    # as a test result and was the fleet size, correct only until task 87.
    typed = re.findall(r"\b\d+ task files\b", _text())
    assert not typed, (
        f"the doc types the number of task files ({typed}); it is the fleet size in "
        f"another form and rots the same way — say 'every task file'")


# ── #2892 — §#68's `model:` census is a dated typed MINIMUM, not a count ──────


def test_the_model_census_states_a_dated_minimum_and_says_so_in_words():
    """#2892 clause 4, and the record of which branch this doc took.

    The item offered two ways to stop §#68's `model:` census lagging the fleet (it was
    retyped three days running: #2747 39→40, #2814 40→41, #2882 41→43). The first was
    to read the floor off the §functions membership tables, the way
    `test_the_fleet_bound_floors_the_range_at_the_newest_task` reads `newest`. That
    branch is unsatisfiable as worded, and this node is where the reason is recorded
    where the next reader will meet it rather than in a round's report: both tables
    parse to 44 ids and one of them, #36, is retired with no task file
    (`_retired_named_ids(_text())` → `['#36']`), while the model-declaring fleet is 43
    files — `grep -h '^model:' ~/obsidian/autonomy/*.md | wc -l` → 43. A floor read
    off the tables would state 44 and the real-board node would fail its own `>=` the
    day it landed. Subtracting retired ids is #2895's writer-side check, not a
    sentence in this doc.

    So the number stays hand-typed, and what is pinned here is the shape that lets a
    typed number survive a fleet that grows: floor wording, the word "minimum" beside
    the figure so nobody retypes it as a count, and the measurement date in front of
    it. `tests/test_validate_tasks_linter.py` owns the parser and the join to the
    directory; this file owns what the sentence claims.
    """
    section = _parked_job_section()
    m = re.search(
        r"`grep -h '\^model:' ~/obsidian/autonomy/\*\.md` answers `(?P<value>\w+)` "
        r"at least (?P<count>\d+) times? or beyond", section)
    assert m, (
        "§#68 no longer states its `model:` census as a floor in the shape `answers "
        "`primary` at least N times or beyond`, immediately after the command that "
        "measures it — that spelling is what let the count be retyped on 2026-10-15, "
        "2026-10-16 and 2026-10-17 instead of simply being reached")
    assert m.group("value") == "primary", (
        f"the floor is stated for {m.group('value')!r}, but every task file declaring "
        f"a `model:` reads `primary`")
    assert re.search(r"20\d\d-\d\d-\d\d", section[max(0, m.start() - 200):m.end()]), (
        "the floor carries no ISO measurement date within 200 characters before the "
        f"number: …{section[max(0, m.start() - 200):m.end()][-160:]!r} — a minimum "
        "without its date is a claim no later reader can date-stamp as stale")
    tail = section[m.end():m.end() + 160]
    assert "minimum" in tail, (
        f"the sentence does not say in words that {m.group('count')} is a minimum "
        f"(nothing within 160 characters after the floor says so: {tail!r}) — a bare "
        "'at least N' reads as a count to the next editor, and the count is what got "
        "retyped three times")
    assert "ceiling" in tail, (
        f"the sentence no longer says what the floor is NOT ({tail!r}); #1520's defect "
        "was a typed ceiling on a fleet that grows, and the reader has to be told that "
        "is the thing this sentence refuses to be")
    # Flattened: the doc wraps near 88 columns, and a wrap inside the sentence is not a
    # second census — see `test_no_second_fleet_bound_appears_anywhere_in_architecture`.
    live = _flat(_live_prose())
    floors = re.findall(r"answers `\w+` at least \d+ times? or beyond", live)
    assert len(floors) == 1, (
        f"live prose now holds {len(floors)} `model:` census floors {floors}: one is "
        f"§#68's, a second is a second sentence for whoever notices it rotting")
    # Requires digits immediately after the value, so §#68's own floor cannot match it.
    exact = re.findall(r"answers `\w+` \d+ times?", live)
    assert not exact, (
        f"an exact `model:` census count is back in live prose ({exact}); the exact "
        f"shape is retired — a floor or nothing")


# ── clause 3 — every statement that counts the Measure group ─────────────────


def test_the_functions_table_row_and_every_anchor_follow_the_group_heading():
    """Clause 3, first half. Membership is restated as link text in the function
    table and as an anchor in four places (`:50`, `:475`, `:551`). Rewriting the
    heading and leaving the anchors silently breaks the jump while the row still
    reads fine, so the expected anchor is *derived* from the heading rather than
    asserted from a string.
    """
    heading = _measure_heading()
    ids = _measure_ids()
    funcs = _table(FUNCTIONS_HEADER)
    label = next((k for k in funcs if k.startswith("[Measure]")), None)
    assert label, f"no Measure row in the function table; parsed {list(funcs)}"
    assert funcs[label][0] == ids, (
        f"the function table lists {funcs[label][0]} for Measure, its group "
        f"heading lists {ids}")

    want = _slug(heading)
    anchors = re.findall(r"\]\(#(measure[^)]*)\)", _text())
    assert anchors, "nothing links to the Measure group at all"
    assert set(anchors) == {want}, (
        f"anchors point at {sorted(set(anchors) - {want})} while the heading's slug "
        f"is {want!r} — the row reads correctly and every jump into it goes nowhere")


def test_every_count_of_the_measure_group_matches_its_membership():
    """Clause 3, second half. Three sentences count this group: the "change
    nothing" line under the heading, the no-consumer heading and its closing
    clause. Each denominator must equal the group's own id list and each numerator
    must be re-derivable from the doc — a numerator copied from a previous
    membership is the bug.

    A fourth count used to be matched here, and it never described this group:
    #78/#80's "the same position as two of the six jobs in Measure" named no Measure
    member, yet it was the doc's only match for the `jobs in Measure` pattern, so its
    number-word was being asserted equal to `len(NO_CONSUMER)` — a sentence about two
    jobs in another group held a Measure-group count in place, and rewriting it would
    fail here naming nothing but itself. #3449 (2026-10-30) ruled the pair's reports
    have a consumer — a non-empty run of either files exactly one backlog item — and
    deleted the clause. The pattern is therefore asserted ABSENT below, not dropped:
    re-adding a cross-reference would be asserting the pair is still unread, which is
    the claim #3449 retires. What replaces it is graded by
    `test_bound_entropy_states_the_filing_route_for_both_reports`, which also keeps a
    "no consumer" claim about #78 or #80 from coming back anywhere in the doc.
    """
    ids = _measure_ids()
    flat = _flat(_text())

    n, d, said = _count(flat, r"(\w+) of the (\w+) change nothing",
                        "the Measure section no longer counts its non-writers")
    acting = _table(TIERS_HEADER)["Acts on the fleet itself"][0]
    assert d == len(ids), f"'{said}': denominator {d}, but the heading lists {len(ids)} — {ids}"
    assert n == len([i for i in ids if i not in acting]), (
        f"'{said}': {len(ids) - len(acting)} of {ids} sit outside the acting tier {acting}")

    cross = re.findall(r"\w+ of the \w+ jobs in Measure", flat)
    assert not cross, (
        f"{cross} relates another group's jobs to this one's consumer count again: "
        f"the consumerless set is {sorted(NO_CONSUMER)}, and #78/#80's reports get "
        "their consumer by filing a backlog item (#3449), so a cross-reference that "
        "reads as a membership is a false claim, not a comparison")

    # `ha(?:s|ve)` because the sentence went SINGULAR when #3453 moved #70 out of
    # `NO_CONSUMER`: "One of the six has no consumer". A probe pinned to the PLURAL could
    # not be satisfied by any true statement about a one-member set, which would make it a
    # check on grammar rather than on the count.
    n, d, said = _count(flat, r"(\w+) of the (\w+) ha(?:s|ve) no consumer",
                        "the no-consumer claim is no longer a count of the group")
    assert d == len(ids), f"'{said}': denominator {d}, group is {len(ids)} — {ids}"
    assert n == len(NO_CONSUMER), f"'{said}' counts {n}; the consumerless set is {sorted(NO_CONSUMER)}"

    # The doc restated the same figure a second time, as "they are two of six, which is a
    # pattern"; `42b056b0` retired that clause with the sentence carrying it. The double-count
    # check stays live in BOTH shapes instead of turning into a probe no diff can satisfy
    # (skill-lint's `dead` bucket): a set of two or more must still be restated in agreeing
    # words, and a one-member set must not leave the plural wording standing beside it.
    if len(NO_CONSUMER) >= 2:
        n2, d2, said2 = _count(flat, r"they are (\w+) of (\w+), which is a pattern",
                               "the no-consumer paragraph no longer restates its own count")
        assert d2 == len(ids), f"'{said2}': denominator {d2}, group is {len(ids)} — {ids}"
        assert n2 == len(NO_CONSUMER), (
            f"'{said2}' counts {n2}; the consumerless set is {sorted(NO_CONSUMER)}")
    else:
        assert "which is a pattern" not in flat, (
            "the plural restatement `they are … of …, which is a pattern` is still "
            "standing while `NO_CONSUMER` holds one job — prose and set are one cloth")


def test_the_no_consumer_paragraph_names_exactly_the_jobs_its_counts_claim():
    """The set `NO_CONSUMER` is an assertion about prose, so the prose is checked
    against it: the sentence that MAKES the count names those ids and no other member.
    This is what stops a fifth sentence quietly making #86 the fourth one.

    The window is the claim sentence, not the whole paragraph, and #3453 is why. That
    item gave the skill-lint inventory a consumer, and the paragraph kept #70's id while
    saying so — "#70, has a consumer now, and #3453 is what gave the inventory its
    consumer" — alongside #83, which is named as the mechanism of a retired double count.
    Whole-paragraph id equality would have to call those two an error, so it would be
    satisfied only by deleting the explanation of why a member is NOT consumerless: a
    check you can pass only by removing the truth is a check on the length of prose. The
    claim sentence is where a job becomes consumerless, so that is where membership is
    graded; a member named further down has to survive on its own sentence.
    """
    blocks = [b for b in _text().split("\n\n")
              if re.search(r"of the \w+ ha(?:s|ve) no consumer", _flat(b))]
    assert len(blocks) == 1, f"expected one no-consumer paragraph, found {len(blocks)}"
    ids = _measure_ids()
    claim = _flat(blocks[0])
    claim = claim[claim.index("no consumer"):claim.index("no consumer") + 240]
    named = {i for i in _ids(claim) if i in ids}
    assert named == NO_CONSUMER, (
        f"the counting sentence names {sorted(named)} as the job with no consumer, but the "
        f"group\'s counting sentences all say {sorted(NO_CONSUMER)}; measured window: "
        f"{claim!r}")


#: What §Bound entropy has to say about #78 and #80 now that their reports have a
#: consumer, as `(pattern, the half of #3449 a reader loses without it)`. Matched
#: against the section flattened. Each is a different part of the ruling, so a
#: rewrite that keeps the words and drops the actor, the per-job trigger, the zero
#: case or the dedupe owner is caught by the half it lost rather than passing on
#: prose that merely mentions filing.
FILING_ROUTE_CLAIMS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"filing exactly one backlog item on board `?lloyd`?", re.I),
     "one item per run, onto which board it lands"),
    (re.compile(r"#78 files when its canonical count moves more than 5", re.I),
     "#78's trigger: its canonical count moving more than 5% w/w, or Step 3's "
     "missing-skill / first-seen class (#4341 re-keyed this off #3449's counts)"),
    (re.compile(r"VIOLATIONS : N", re.I),
     "#80's trigger, keyed to `validate_okf.py`'s own number and not to its warnings"),
    (re.compile(r"okf_stranded_known\.txt", re.I),
     "the standing allow-list regeneration #80 had been leaving in a run record"),
    (re.compile(r"No item filed", re.I),
     "the zero case, which is what tells a clean week from a run killed mid-scan"),
    (re.compile(r"write-time dedupe", re.I),
     "that a repeat week collapses in the backlog write path, not in a step the run runs"),
    (re.compile(r"#3449", re.I),
     "the ruling the route comes from, so a reader can find why the section changed"),
    (re.compile(r"board is the consumer", re.I),
     "what reads the report now — the very thing this section used to disclaim"),
)

#: A report routed to another *job* by prose alone: "its report goes to #NN", which
#: names a destination and no rule for acting on it, and which is how both of these
#: reports were described for months. #3449 routes to the board, so nothing in the
#: section may route to a task.
_REPORT_TO_A_JOB_RE = re.compile(
    r"(?:report|census|index|log|snapshot)[^.]{0,80}\bgoes to\s+#\d+", re.I)

#: The phrases that would put the pair back in the consumerless camp, searched
#: doc-wide rather than only in §Bound entropy: the sentence #3449 deletes lived in
#: one section, but the claim it made was quoted in others.
_UNCONSUMED_PHRASES = ("no consumer", "no scheduled consumer", "unread", "no reader")


def test_bound_entropy_states_the_filing_route_for_both_reports():
    """#3449 clause 4: §Bound entropy records the filing route instead of
    describing an absence.

    The section used to end the pair's paragraph with "the reports have no scheduled
    consumer, which puts them in the same position as two of the six jobs in
    Measure", and the item that became #3449 is about that sentence: it restates an
    unowned hole as a design choice every review, so someone had to rule. The ruling
    is option A — give the reports a route — so the green state is not "the sentence
    is gone" (deleting it would leave the section silent, which is the same
    description with less evidence) but "the section states the route": the trigger
    per job, the board the item lands on, the zero case, the dedupe owner and the
    ruling's id, each in `FILING_ROUTE_CLAIMS`.

    The absence is checked gone in both spellings, and no sentence anywhere in the
    doc may call either report unconsumed: the same claim moved between sections
    before (#1520's whole defect family), and a copy in §Measure or §What the fleet
    actually costs would leave the pair's status contradicted by two sections while
    this node stayed green on its own.
    """
    bound = _group_section("Bound entropy")
    doc = _flat(_text())

    for gone in ("no scheduled consumer", "have no consumer"):
        assert gone not in bound, (
            f"§Bound entropy again says {gone!r} of #78 and #80; #3449 gave the "
            "pair's reports a consumer — a non-empty run files exactly one backlog "
            "item — so the section has to state the route, not the absence")
    cross = re.findall(r"\w+ of the \w+ jobs in Measure", bound)
    assert not cross, (
        f"{cross} relates the pair to §Measure's consumer count again, which is the "
        "cross-reference #3449 deletes: those two jobs are not in `NO_CONSUMER`")

    for claim, what in FILING_ROUTE_CLAIMS:
        assert claim.search(bound), (
            f"§Bound entropy no longer states {what} (/{claim.pattern}/); the "
            "section is describing the route only in outline, and an outline is how "
            "the previous sentence read as a design choice")

    for job, key in (("#78", "counts"), ("#80", "VIOLATIONS")):
        sents = [s for s in _sentences(bound) if job in s]
        assert any(key.lower() in s.lower() and "file" in s.lower() for s in sents), (
            f"no sentence about {job} in §Bound entropy joins its trigger "
            f"({key!r}) to filing, so a reader cannot tell which run files and which "
            f"stays silent (the sentences there are {[s[:70] for s in sents]})")

    for skill in ("orphaned-reference-cleanup", "okf-conformance-check"):
        assert skill in bound, (
            f"§Bound entropy no longer names `{skill}` as the rule's carrier, so a "
            "reader of the doc cannot go and check the instruction the run is "
            "actually given — and the doc has no way to know the skill still says it")

    assert not _REPORT_TO_A_JOB_RE.search(bound), (
        "§Bound entropy routes one of these reports to another task by name; naming "
        "a destination job is not a rule, and it is the shape that left both reports "
        "with no actor for the finding (#3449 routes them to the board instead)")

    for s in _sentences(doc):
        if re.search(r"#78|#80", s) and any(p in s.lower() for p in _UNCONSUMED_PHRASES):
            raise AssertionError(
                f"a sentence elsewhere in the doc still calls #78/#80's report "
                f"unconsumed: {s[:160]!r} — #3449 ruled the opposite, and two "
                "sections disagreeing is the defect this file keeps re-learning")


#: The two task files whose descriptions #3449 clause 5 moves, and the two skills
#: whose steps the ruling rewrote. Paths, not ids: `_parse_task_file` takes a path,
#: and a node that had to enumerate the vault to find them would pass on a renamed
#: file.
TASK_78_FILE = Path.home() / "obsidian" / "autonomy" / "78-orphaned-reference-cleanup.md"
TASK_80_FILE = Path.home() / "obsidian" / "autonomy" / "80-okf-conformance-check.md"
SKILL_78_FILE = (Path.home() / "obsidian" / "skills"
                 / "orphaned-reference-cleanup" / "SKILL.md")
SKILL_80_FILE = (Path.home() / "obsidian" / "skills"
                 / "okf-conformance-check" / "SKILL.md")

#: The half of the filing rule both skills must state, as `(pattern, what it pins)`.
#: Same shape in both files on purpose: clause 3 is one rule, not two dialects.
_FILING_RULE_CLAIMS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"file exactly one backlog item", re.I),
     "exactly one item, not one per finding"),
    (re.compile(r"board:?\s+`?lloyd`?", re.I), "which board it goes to"),
    (re.compile(r"backlog_write_task", re.I), "the tool the run calls"),
    (re.compile(r"no .?task_id.?", re.I), "a create, not an update of someone else's item"),
    (re.compile(r"one run files at most one item", re.I),
     "the one-item ceiling stated as a ceiling"),
    (re.compile(r"no de-?duping of its own", re.I),
     "that the run does not de-duplicate — clause 3's own words"),
    (re.compile(r"merged_into", re.I),
     "the write path's answer that settles a repeat week"),
    (re.compile(r"similar", re.I), "the write path's near-miss report, named beside it"),
)


@live_vault
def test_the_two_skills_state_the_filing_rule_the_doc_points_at():
    """#3449 clauses 1, 2 and 3, against the live skills.

    `@live_vault` because `~/obsidian/skills/` is not a tree this round controls; the
    two skills landed as the vault sha before this diff, and the gate never executes
    this node. Run it by hand from a worktree with

        ~/lloyd/.venvs/lloyd/bin/python -m pytest \\
            tests/test_autonomy_jobs_doc_claims.py::test_the_two_skills_state_the_filing_rule_the_doc_points_at -q

    Graded per skill, because the two rules differ on exactly one axis and that axis
    is what clause 2 is about: #78 keys to the MOVE in its own canonical count (more
    than 5% w/w) and to the breakage class Step 3 first saw, since #4341 re-keyed
    #3449's raw counts away on 2026-11-24 — the skill now says outright that a
    non-zero count is not a trigger, the counts finding being CLOSED (#4062) and the
    write path refusing it permanently — while #80 keys to `validate_okf.py`'s own
    `VIOLATIONS : N` line and never to its `warnings` count, which `--strict` exits 2
    on while the census only reports it. A check that read only the shared shape would
    pass a #80 skill keyed to warnings — the mis-keying that would make the weekly
    detector file on long-standing vocabulary noise.

    The tags are the process boundary: an item is filed by the MCP backlog write
    path, and that path only judges a create against the open board when the create
    carries a `spawned-by-*` tag (`agent_mcp/backlog.py::_dedupe`, prefix from
    `app/backlog_tags.py::SPAWN_TAG_PREFIX`). A skill that prescribed an untagged
    item would mint a fresh twin every week while telling the run it had been
    de-duplicated, so the tag each skill names is checked against the prefix the
    write path reads, not against a copy of the string.
    """
    from app.backlog_tags import SPAWN_TAG_PREFIX

    # Each job's own trigger, as #/skill-name states it. #78 has TWO because #4341
    # keyed it on a trend plus the class a trend cannot see, and the second half is
    # the load-bearing one: "This one files whatever the trend does: it is how a
    # shape invisible to a count gets seen."
    per_skill = (
        (SKILL_78_FILE,
         (("its canonical count moving more than 5% w/w (#4341)",
           re.compile(r"canonical count moves more than 5\s?%", re.I)),
          ("a class Step 3 first saw, which files whatever the trend says",
           re.compile(r"missing-skill count is above zero.{0,80}no earlier report"
                      r" measured", re.I | re.S))),
         re.compile(r"all three counts zero.{0,40}file nothing", re.I | re.S),
         "spawned-by-orphaned-refs"),
        (SKILL_80_FILE,
         (("validate_okf.py's own `VIOLATIONS : N` line with N > 0",
           re.compile(r"VIOLATIONS : N`? with N > 0", re.I)),),
         re.compile(r"VIOLATIONS : 0.{0,40}file nothing", re.I | re.S),
         "spawned-by-okf-census"),
    )
    for path, triggers, zero_case, tag in per_skill:
        assert path.exists(), f"{path} is gone; the skill that carries the rule is not on disk"
        text = _flat(path.read_text())
        for claim, what in _FILING_RULE_CLAIMS:
            assert claim.search(text), (
                f"{path.parent.name}/SKILL.md no longer states {what} "
                f"(/{claim.pattern}/)")
        for what, trigger in triggers:
            assert trigger.search(text), (
                f"{path.parent.name}/SKILL.md does not state its own non-empty trigger "
                f"({what}), so the shared shape is there and the keying clause is not")
        assert zero_case.search(text), (
            f"{path.parent.name}/SKILL.md does not say its zero case files nothing")
        named = set(re.findall(r"spawned-by-[a-z0-9-]+", text))
        assert named, (
            f"{path.parent.name}/SKILL.md prescribes no `spawned-by-*` tag, and an "
            "untagged create is never judged against the board — the run would be "
            "told it de-duplicated while minting a twin each week")
        for t in named:
            assert t.startswith(SPAWN_TAG_PREFIX), (
                f"{path.parent.name} names {t!r}, which the write path does not read "
                f"as loop output (prefix {SPAWN_TAG_PREFIX!r})")
        assert tag in named, (
            f"{path.parent.name}/SKILL.md files under {sorted(named)}, not the "
            f"{tag!r} the doc and this node expect")

    # The keying axis itself, pinned crosswise instead of by hope: a trigger that
    # matches both skills keys nothing at all. Each job's own patterns are asserted
    # ABSENT from the other's flattened text, which is the only way this node can see
    # the two ways a skill fails the loop above — stating the shared filing shape with
    # no trigger of its own, or stating the OTHER job's trigger and reading as keyed.
    (path78, trig78, _, _), (path80, trig80, _, _) = per_skill
    for own_path, own_trigs, other_path in (
            (path78, trig78, path80), (path80, trig80, path78)):
        other = _flat(other_path.read_text())
        for what, trigger in own_trigs:
            assert not trigger.search(other), (
                f"{own_path.parent.name}'s trigger ({what}) also matches "
                f"{other_path.parent.name}/SKILL.md, so it keys nothing: a skill "
                "stating the shared filing shape with no trigger of its own, or keyed "
                "to the other job's number, would still pass the assertion above")

    # Clause 2's second half: #80's item has to carry the one action its 2026-10-21
    # run left in a run record #79 deletes at 30 days.
    okf = _flat(SKILL_80_FILE.read_text())
    assert "okf_stranded_known.txt" in okf, (
        "skills/okf-conformance-check/SKILL.md no longer names the allow-list "
        "regeneration, the standing action that was written only into a record "
        "scheduled for deletion")
    assert re.search(r"file.{0,120}okf_stranded_known\.txt|okf_stranded_known\.txt.{0,160}file",
                     okf, re.I | re.S), (
        "the allow-list regeneration is named but not routed: clause 2 requires it "
        "inside a filed item rather than only in the run record")
    assert re.search(r"never to a .?warnings.?", okf, re.I), (
        "the #80 rule no longer says the filing key excludes the warnings count, "
        "which is the number a reader would otherwise reach for")


@live_vault
def test_the_two_task_descriptions_state_the_filing_rule_their_runs_follow():
    """#3449 clause 5, against the live task files.

    A reviewer reads the task, not the architecture doc: `description:` is what
    `_build_task_prompt` (`app/autonomy.py`) hands the worker verbatim, so a filing
    rule that reached only the skill would leave the prompt describing a job that
    "produces a cleanup report" and stops. Parsed through the real loader
    (`app.autonomy._parse_task_file`, the call the scheduler makes) — a description
    the parser cannot reach never reaches a run, whatever the bytes on disk say.

    #78's key is #4341's trigger, checked in both of its halves: the trend on the
    canonical count AND the class no trend can see, because the second is the one that
    files when the first says the count is flat. #80's key stays `violations`, its own
    count, which #4341 never touched.
    """
    from app import autonomy

    per_task = (
        (TASK_78_FILE, ("canonical count moves more than 5%",
                        "no earlier report measured")),
        (TASK_80_FILE, ("violations",)),
    )
    for path, keys in per_task:
        task = autonomy._parse_task_file(path)
        assert task, f"{path} does not parse as an autonomy task"
        desc = _flat(task.get("description") or "")
        assert desc, f"{path.name} has no description to check"
        assert "exactly one backlog item on board lloyd" in desc.lower(), (
            f"{path.name}'s description still stops at the report, so the run is "
            "handed a prompt that never mentions filing (#3449 clause 5)")
        for key in keys:
            assert key in desc.lower(), (
                f"{path.name}'s description states filing but not its own trigger "
                f"({key!r}), which is the half a reader needs to know when it does "
                "not fire")
        assert re.search(r"files nothing|file nothing", desc.lower()), (
            f"{path.name}'s description does not say the empty run files nothing, "
            "leaving a zero reading like a rule the run skipped")


def test_the_measure_id_table_lists_the_heading_membership_and_nothing_else():
    """The group's own ID table is a membership statement no other check reads.

    `test_the_functions_table_row_and_every_anchor_follow_the_group_heading` follows
    the heading into the function table and the anchors, and
    `test_every_job_has_one_function_and_exactly_one_write_tier` compares the two
    summary tables with each other — so a row naming a retired job, or a job that
    never existed, could sit in the §Measure table while every one of those stayed
    green. Deleting #85's row for the retirement (backlog **#1577**) is what makes
    the gap concrete: that row is the line a reader trusts once the heading has
    scrolled past, and it is the line nothing was reading.
    """
    doc = _text()
    start = doc.index(_measure_heading())
    section = doc[start:doc.find("\n## ", start + 1)]
    rows = [m.group(1) for m in re.finditer(r"^\| (#\d+) \|", section, re.M)]
    ids = _measure_ids()
    assert rows, "the §Measure section types no job rows, so its table is gone"
    assert rows == ids, (
        f"the §Measure table's rows are {rows} while its heading lists {ids} — the "
        "two membership statements of one group, disagreeing, with nothing between")


def test_the_retired_secondary_eval_is_recorded_only_in_the_dated_log():
    """#1577. #85's slot was switched off on 2026-09-20 and Alan ruled the job
    retired rather than re-scoped, so the id may appear in exactly one place: the
    §Review log entry that says when, and why djev is not its successor.

    The sentence it carried here — that #85 was the fleet's only `draft` task — was
    false the day it was written, because #68 has held that status throughout. A
    false claim is not repaired by moving it somewhere truer-looking, so both halves
    are pinned: the claim is gone from prose a reader takes as current, and the log
    keeps the retirement with its date and its item rather than the job simply
    vanishing.
    """
    live = _live_prose()
    assert "#85" not in live, (
        "a current sentence names #85 again; the job is retired and belongs in the "
        "dated §Review log only")
    assert "fleet's only `draft` task" not in live, (
        "the only-draft claim is back in current prose — #68 is draft too, which is "
        "what made it false")
    log = _review_log()
    assert "#85" in log and "#1577" in log, (
        "the §Review log no longer records the retirement, so the deletion carries no "
        "dated explanation of itself")


def test_the_parked_job_s_slot_confusion_is_cited_by_its_backlog_item():
    """#2634. The 2026-10-12 arch-review edit (`1d41b432`) that added #68's
    stale-slot hazard named it "the #85 confusion of #1555", and that appositive put
    a retired job's id back into current prose — the exact shape
    `test_the_retired_secondary_eval_is_recorded_only_in_the_dated_log` forbids, which
    is how the doc went red with no round's diff in front of it.

    The hazard stays and the citation moves, and both halves are pinned so the fix
    cannot be repeated by deleting the pointer along with the id: the subsection
    still says in its own words what arming the parked job would do, and still cites
    backlog **#1555**, the incident that confusion was recorded in.
    """
    section = _parked_job_section()
    assert "resolve_model_alias" in section and "retired slot" in section, (
        "§#68 no longer states the stale-slot hazard in its own words, so there is "
        "nothing left for a citation to belong to")
    assert "#1555" in section, (
        "§#68's stale-slot hazard is no longer cited to the backlog item that "
        "recorded it, so the sentence keeps its claim but loses its evidence")


def test_the_retired_eval_check_reaches_green_by_running_not_by_bookkeeping(request):
    """#2634 clause 2. The acceptance is that the node above passes because the
    document was corrected — not because a skip, an xfail, a `live_vault` re-mark or a
    deletion moved it off the gate's selection (`-m "not live_vault and not
    fault_injection"`).

    Each of those shapes is pinned semantically, never by a token scan this file's
    own prose could defeat: the node is still *defined* here, it is still in
    `session.items` **of the run that is executing** (deselection removes an item
    from that list, so a re-mark or an excluded expression fails this), and no test
    function in this module carries a skip or xfail mark. Run it under `-k "not
    test_the_retired_secondary_eval"` and this test fails — that is the proof it can
    fail.
    """
    name = "test_the_retired_secondary_eval_is_recorded_only_in_the_dated_log"
    assert name in globals(), (
        "the node the acceptance names is no longer defined in this module; deleting "
        "a check is not the same as passing it")
    assert not getattr(globals()[name], "pytestmark", []), (
        "the node now carries a mark of its own, which is how a check gets excluded "
        "from the gate's selection instead of being run by it")
    ran = {it.name for it in request.session.items}
    assert name in ran, (
        f"the node the acceptance names is not in this run's items, so it was "
        f"deselected rather than made true — {len(ran)} other nodes are running")
    suppressed = sorted(
        n for n, o in globals().items()
        if n.startswith("test_") and callable(o)
        and any(m.name in {"skip", "skipif", "xfail"} for m in getattr(o, "pytestmark", [])))
    assert not suppressed, (
        f"{suppressed} carry a skip or xfail mark; the acceptance forbids reaching "
        "green by suppressing a run")


# ── clause 4 — write authority: one tier per job, counts that match their rows ─


def test_86_appears_in_exactly_one_write_authority_tier():
    """Clause 4, first half. #86 appends to its own metrics series and to nothing
    else, which is what #82 does when it "records the trend", so it belongs beside
    it under Reports only. What is under test is not the choice of tier but that
    a job appears in exactly one of them.
    """
    tiers = _table(TIERS_HEADER)
    hits = [t for t, (ids, _) in tiers.items() if "#86" in ids]
    assert hits == ["Reports only"], (
        f"#86 is in {hits or 'no tier'}; the tiers are the doc's answer to 'what "
        f"may this job do when nobody is watching', so it must sit in exactly one")


def test_68_is_not_counted_as_a_durable_writer():
    """#1505, with its wording corrected by #3335. #68's output is an inject into
    a live session (an entry with a TTL) plus its own 24 h dedup state — and it
    *does* write a file under `~/obsidian/`: Step 5 rewrites
    `~/obsidian/skills/morning-brief-and-triage/scripts/state.json` on every
    cycle that surfaces or suppresses an item. That file is the job's own
    bookkeeping, pruned to 24 h and read back by nothing but its next run, so it
    is not durable state under the unit of account §Write authority now states;
    this node's older blanket denial of any vault-tree write was false, which is
    why #3334 could file the row as *hiding* a write. The tier table is the doc's
    answer to "what does this job leave behind when nobody is watching", so
    counting an injector in the durable row hides where the durable exposure
    really is.
    """
    tiers = _table(TIERS_HEADER)
    hits = [t for t, (ids, _) in tiers.items() if "#68" in ids]
    assert hits == ["Injects expiring context unattended"], (
        f"#68 is in {hits or 'no tier'}; its only write is skill-local scratch "
        "pruned to 24 h, which the unit of account excludes")


# ── #3335 — the tier table's unit of account: what counts as "durable state" ──

#: The label the definition paragraph carries in §Write authority is the fault
#: line, and how the node below finds it. #1505 and #3334 filed the same row from
#: opposite directions — one that the tier over-credited #68 with writes, one
#: that it hid one — and neither could be settled from the document, because no
#: sentence in it said which paths a write has to land in to be "durable state".
#: The section says so now; this marker is what stops the saying rotting back
#: into the bare phrase.
_UNIT_OF_ACCOUNT_MARKER = "unit of account"

#: Every case the definition has to keep naming. Each is load-bearing for one of
#: the two readings that disagreed: the first two are the positive range (where a
#: write *does* count), the next three are the excluded case spelled out rather
#: than gestured at, and the last two pin the framing that the rows describe a
#: run's output instead of licensing it — the framing #3335's own triage had to
#: derive from `app/harness/capabilities.py` because the doc's "permission
#: question" sentence implied a bar that no code enforces.
_UNIT_OF_ACCOUNT_MUST_NAME = (
    "knowledge/",                          # positive range: the vault's prose
    "~/lloyd-data/",                       # positive range: the dated series
    "~/obsidian/skills/<skill>/scripts/",   # the exclusion, as the doc spells it
    "state.json",                          # the concrete case
    "24 h",                                # what makes it scratch, not record
    "#68",                                 # the job whose row was argued over
    "descriptive",                         # the rows report; they do not license
    "not permissive",
)


def _fault_line_paragraphs(text: str) -> list[str]:
    """§Write authority is the fault line's paragraphs, raw, wraps intact.

    Scoped to that section and cut at its next heading, because §Ingest, a hundred
    lines below, restates the same ruling in its own words — and this file's
    recurring defect (#1520, #1524) is two sections disagreeing while each one's
    correct wording excuses the other's false one. Paragraphs, not lines: the doc
    wraps near 88 columns, so the definition is one sentence across four lines and
    matching it line by line would match nothing and read as absence.
    """
    after = text.split("### Write authority is the fault line", 1)
    assert len(after) == 2, (
        "architecture/autonomy-jobs.md has no §Write authority is the fault line "
        "heading, so the tier table's unit of account has nowhere to live")
    body = re.split(r"\n#{2,4} ", after[1], 1)[0]
    return [p for p in re.split(r"\n\s*\n", body) if p.strip()]


def _unit_of_account_paragraph(text: str) -> str | None:
    """The paragraph defining what "durable state" ranges over; None if there is none.

    Returns the *raw* text, so the node can delete exactly that paragraph and
    demonstrate the failure on what is left instead of describing it.
    """
    for para in _fault_line_paragraphs(text):
        flat = _flat(para).lower()
        if _UNIT_OF_ACCOUNT_MARKER in flat and "durable" in flat:
            return para
    return None


def test_the_tier_table_defines_what_counts_as_durable_state():
    """#3335 clauses 1 and 2. The tier table is the doc's answer to what a job may
    do "when nobody is watching", and the phrase its top row is built out of —
    "durable state" — was defined nowhere in the file. That phrase is the whole
    defect: #1505 read `| Injects expiring context unattended | #68 | 1 |` as
    over-crediting #68 with writes, #3334 read the same row as hiding one, and the
    document could settle neither, because #68 really does write under
    `~/obsidian/` and really is not a durable writer. So the section states its
    unit of account now, and a definition that has stopped naming the excluded
    case no longer answers the question either filing asked.

    Clause 2's "must fail on the pre-change doc" is demonstrated below on a seeded
    copy — the definition deleted — rather than asserted, the way #2806's node
    demonstrates its own seeded heading.
    """
    raw = _unit_of_account_paragraph(_text())
    assert raw is not None, (
        "§Write authority is the fault line types no unit-of-account definition "
        f"(no paragraph pairs {_UNIT_OF_ACCOUNT_MARKER!r} with 'durable'), so 'may "
        "this job touch the vault while unattended' is again a guess read off the "
        "row that looks safest — the exact disagreement #1505 and #3334 ping-ponged")
    missing = [m for m in _UNIT_OF_ACCOUNT_MUST_NAME if m not in _flat(raw)]
    assert not missing, (
        f"the unit-of-account paragraph no longer names {missing}; the exclusion is "
        "the half that settles the mirror-image filings, and it has to name the "
        "concrete case — #68's state.json, pruned to 24 h — not gesture at it")

    # Stating the unit must not move anybody between tiers: #1505's recorded
    # ruling was that the row is right and the definition was missing, so a diff
    # that "fixes" the row instead of the prose is out of scope for this item.
    hits = [t for t, (ids, _) in _table(TIERS_HEADER).items() if "#68" in ids]
    assert hits == ["Injects expiring context unattended"], (
        f"#68 is in {hits or 'no tier'}; #3335 defines the unit of account, it does "
        "not re-tier for it")

    # The failure this node exists to catch, demonstrated: delete the paragraph
    # and the same read of the same file comes back with no definition. The tier
    # table is proven to survive the deletion first, so what goes red is the
    # missing definition and not a parse that broke alongside it.
    stripped = _text().replace(raw, "", 1)
    assert TIERS_HEADER in stripped and "| #68 | 1 |" in stripped, (
        "the seeded deletion took the tier table with it, so the assertion below "
        "would fire on an unreadable doc rather than an undefined one")
    assert _unit_of_account_paragraph(stripped) is None, (
        "the definition survives deleting its own paragraph, so another paragraph "
        "also claims to carry it and the node would pass on a stripped doc — that "
        "is not a check")


def _ingest_lead(text: str) -> str:
    """§Ingest's own prose, up to its first `###` subsection, unwrapped.

    §#68 sits 56 lines inside the same group and states the same facts again;
    clause 3 is about the sentence a reader meets first, so a node that scanned
    the whole group would let §#68's wording excuse §Ingest's.
    """
    after = text.split("## Ingest: ", 1)
    assert len(after) == 2, "architecture/autonomy-jobs.md has no `## Ingest:` heading"
    return _flat(re.split(r"\n### ", after[1], 1)[0])


def test_ingest_names_68s_state_write_and_says_it_is_not_durable_state():
    """#3335 clause 3. §Ingest's #68 sentence used to be flatly false: it denied
    that the job wrote anything under the vault while its own §#68, 56 lines
    later, named the file. #3334's correction replaced the denial with the file
    but left the verdict to inference, and an inference is what two reviews got
    wrong in opposite directions — so this pins the sentence that names
    `scripts/state.json` to also say the write is not durable state.
    """
    lead = _ingest_lead(_text())
    assert "writes no vault file" not in lead, (
        "§Ingest again denies that #68 writes under the vault, which its own §#68 "
        "contradicts: Step 5 rewrites the skill's state.json on every cycle that "
        "surfaces or suppresses an item")
    naming = [s for s in re.split(r"(?<=[.!?])\s+", lead) if "state.json" in s]
    assert naming, "§Ingest's lead prose never names the file #68 writes"
    assert any("not durable" in s for s in naming), (
        f"the sentence naming scripts/state.json does not say the write is not "
        f"durable state ({naming[-1][:100]!r}); naming the file without the verdict "
        "is how a row read as write-free produced the second mirror-image filing")


# ── #3445 — the own-series ruling: the dated-series clause needs a second reader ─
#
# §Write authority's positive clause counted "an appended row of a dated series
# under `~/lloyd-data/`" as durable state with no further test, and its negative
# clause excluded only skills-scripts scratch. #90's
# `_pipeline/metrics/corpus-shape-<date>.json` satisfies both clauses at once — it
# is an appended dated row, and it is read back solely by the next night's own #90
# run — so the definition decided nothing for the fleet's trend recorders while the
# tier table filed them `Reports only`. #3445 rules the case in the definition: the
# dated-series clause holds only where a lane other than the writer reads the row
# back, and a job's `own series` (the term `edf693f3` had already put in §Bound
# entropy's #90 row) is not durable state. The four nodes below are that ruling's
# four clauses.

#: The two roots outside `~/lloyd-data/` the paragraph has to be seen deciding.
#: Both were undecided by *either* clause before #3445 — the positive clause named
#: only the data root — which is the item's mirror defect: a path list that is
#: quiet about a root settles nothing about it, so a ruling written as a longer
#: list would just move the gap. #101 appends its gate-to-land lag row under the
#: automod state dir (`scripts/maintenance/gate_to_land_lag.py:48`), and #102's
#: driver publishes one dated report per run into the checkout's
#: `eval/measurements/` (`scripts/find_all_arms_run.py`).
_OWN_SERIES_ROOTS_OUTSIDE_DATA = (
    "~/.local/state/lloyd-automod/",
    "eval/measurements/",
)

#: The seven jobs the `Reports only` row must keep. #82 and #86 are the trend
#: recorders §Measure describes, #90 is this ruling's named exemplar, #91 appends
#: the thinking-fidelity prevalence row, and #100 #101 #102 are the three
#: 2026-10-16 arrivals `WATCH_TIER` already places there.
_OWN_SERIES_JOBS_KEPT_IN_REPORTS = ("#82", "#86", "#90", "#91", "#100", "#101", "#102")


def _rule_prose(text: str) -> str:
    """The unit-of-account paragraph with markdown emphasis and code fences gone.

    The ruling is matched on stripped prose because the doc bolds its verbs and
    backticks every path: a matcher that required the markers would be testing the
    styling, and one stray `*` would read as an absent ruling.
    """
    raw = _unit_of_account_paragraph(text)
    assert raw is not None, (
        "§Write authority has no unit-of-account paragraph to rule in, so #3445's "
        "own-series clause has nowhere to live")
    return _flat(raw).replace("*", "").replace("`", "")


def _tiers_from(text: str) -> dict[str, list[str]]:
    """The tier table's `{row label: job ids}` read from arbitrary doc text.

    `_table` reads the file on disk, which is the right thing for every other node
    here and the wrong thing for the seeded movement one of the nodes below has to
    demonstrate — it needs to grade a mutated copy of the same table, not a second
    copy of the same file. The parse is `_table`'s, minus the count column.
    """
    lines = text.splitlines()
    i = lines.index(TIERS_HEADER)
    out: dict[str, list[str]] = {}
    for line in lines[i + 2:]:                        # header, then the |---|---| rule
        if not line.startswith("|"):
            break
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        out[cells[0]] = _ids(cells[1])
    return out


def test_a_dated_series_is_durable_state_only_when_another_lane_reads_it_back():
    """#3445 clause 1. The positive clause's dated-series case and the negative
    clause's own-scratch case both fitted #90's corpus-shape row, with opposite
    verdicts, and the row still sat in `Reports only` under a sentence that said its
    write was durable state. So the clause is now conditional — durable state only
    when a lane other than the row's own writer reads it back — and the exclusion it
    implies gets a name, `own series`, the same term §Bound entropy's #90 row has
    carried since `edf693f3`.

    The literals #3335 pinned (`~/lloyd-data/`, `#68`, the 24 h state.json) have to
    survive: #3445 narrows the dated-series case, it does not retire the
    skills-scripts exclusion that settled #1505 and #3334.
    """
    flat = _rule_prose(_text())
    dated = [s for s in _sentences(flat) if "dated series" in s]
    assert dated, "the unit-of-account paragraph no longer rules on a dated series"
    assert any("only when a lane other than its own writer reads it back" in s
               for s in dated), (
        f"the dated-series clause is unconditional again ({dated[0][:160]!r}); with no "
        "second reader required, #90's corpus-shape row satisfies this clause and the "
        "own-scratch clause at once, which is the contradiction #3445 was confirmed on")

    own = [s for s in _sentences(flat) if "own series" in s]
    assert own, (
        "the paragraph states no `own series` exclusion, so a series only its writer "
        "reads back is durable state by the positive clause and the trend recorders' "
        "`Reports only` placement is again contested prose")
    assert any("not durable state" in s for s in own), (
        f"the sentence naming an `own series` carries no verdict ({own[0][:160]!r}); "
        "naming the case without ruling on it is how the definition ended up deciding "
        "nothing for the fleet's trend recorders")

    assert "~/lloyd-data/" in flat and "#68" in flat, (
        "the ruling dropped one of the literals #3335 pinned into this paragraph "
        f"({'~/lloyd-data/' in flat=}, {'#68' in flat=}); #3445 narrows the "
        "dated-series clause and leaves the skills-scripts exclusion standing")

    # The failure this node exists to catch, demonstrated rather than asserted: the
    # pre-#3445 definition is what is left once the two new sentences go, and the
    # same read of the same file then finds no second-reader requirement at all.
    unruled = flat
    for s in own:
        unruled = unruled.replace(s, " ", 1)
    unruled = unruled.replace("only when a lane other than its own writer "
                              "reads it back", " ", 1)
    assert not any("reads it back" in s for s in _sentences(unruled)
                   if "dated series" in s), (
        "deleting the second-reader qualifier and the own-series exclusion still "
        "leaves a dated-series sentence that requires a second reader, so the "
        "assertion above matches a phrase carrying no verdict — that is not a check")


def test_the_own_series_ruling_is_a_durable_state_property_beyond_the_data_root():
    """#3445 clause 2. The positive clause named exactly one root, so three real
    reporter roots — #101's journal under `~/.local/state/lloyd-automod/`, #102's
    dated report inside the checkout, and the dated ledger pairs #94/#99 write under
    `~/obsidian/` — were decided by neither clause. The item is explicit that the
    ruling therefore has to be a property (which lanes read the artefact back),
    because a longer path list just relocates the gap.

    So this pins both halves: the paragraph says the test is a property of the
    artefact rather than of the root, and it names at least one root outside
    `~/lloyd-data/` as decided by that same property.
    """
    flat = _rule_prose(_text())
    named = [r for r in _OWN_SERIES_ROOTS_OUTSIDE_DATA if r in flat]
    assert named, (
        f"the paragraph names none of {_OWN_SERIES_ROOTS_OUTSIDE_DATA}, so the ruling "
        "still reaches only the root the old clause already listed and a reporter "
        "writing elsewhere is decided by neither clause — the mirror defect #3445's "
        "triage calls the reason a path list cannot be the fix")
    deciding = [s for s in _sentences(flat)
                if any(r in s for r in named) and "property" in s]
    assert deciding, (
        f"the sentence naming {named[0]!r} does not rest on the property "
        "(no sentence names it alongside 'property'), so the extra root reads as one "
        "more path enumerated rather than as one question applied past the data root")


def test_the_own_series_ruling_lands_in_the_definition_and_not_in_the_tier_table():
    """#3445 clause 3. The Reports-only placements are test-pinned — `:718` for #86,
    `WATCH_TIER` for #91/#95/#96/#97/#100/#101/#102 — and the item's landable branch
    is the one that rules in the definition instead of re-tiering, so the table has
    to come out of this untouched.

    The five counts are not re-typed as literals here:
    `test_every_tier_row_count_equals_the_ids_listed_beside_it` re-derives every cell
    from the ids beside it, and hard-typing 27/1/2/15/1 would be the hand-copied
    ceiling this module's own docstring forbids ("a ceiling is false the moment the
    fleet grows"). What this node adds is the movement the clause forbids: the seven
    trend recorders and late arrivals stay in `Reports only`, and the ruling stays in
    the prose instead of being smuggled into a table cell.
    """
    tiers = _tiers_from(_text())
    assert len(tiers) == 5, f"expected the five documented tiers, parsed {list(tiers)}"
    for job in _OWN_SERIES_JOBS_KEPT_IN_REPORTS:
        hits = [t for t, ids in tiers.items() if job in ids]
        assert hits == ["Reports only"], (
            f"{job} is in {hits or 'no tier'}; #3445 rules the own-series case in the "
            "definition precisely so no job moves between tiers, and these seven are "
            "the writes the ruling is about")

    rule_words = ("own series", "reads it back")
    moved = [f"{t}:{w}" for t, ids in tiers.items()
             for cell in [t] for w in rule_words if w in cell]
    assert not moved, (
        f"the tier table itself now carries the ruling's vocabulary ({moved}); the "
        "definition is where #3445 puts it, because a table cell would re-tier by "
        "phrasing and every placement in it is pinned elsewhere in this file")

    # That the seven-job check can fail is shown, not claimed: the same read of a
    # table with #90 moved up one row reports it moved.
    seeded = _text().replace("#78 #80 #36 #86 #90 · ", "#78 #80 #36 #86 · ", 1)
    seeded = seeded.replace("#92 #93 #94 #99 #103 | 29 |",
                            "#90 #92 #93 #94 #99 #103 | 29 |", 1)
    assert seeded != _text(), (
        "the seeded movement did not take, so the check below would prove nothing")
    seeded_hits = [t for t, ids in _tiers_from(seeded).items() if "#90" in ids]
    assert seeded_hits == ["Writes durable state unattended"], (
        f"moving #90 out of `Reports only` in the table still reads as {seeded_hits}, "
        "so the seven-job assertion above is matching something other than the row")


def test_bound_entropy_states_the_durable_state_ruling_in_the_own_series_term():
    """#3445 clause 4. §Bound entropy's #90 paragraph ended by advertising the
    contradiction: #90 sits in `Reports only`, it said, over "a placement the tier
    *table* makes and its own definition contests". Once the definition rules on the
    own-series case there is nothing left to advertise, and a note that keeps
    pointing at a settled dispute is a live sentence readers have to re-adjudicate.

    Scoped through `arch_review.find_section` rather than the whole doc, because the
    ruling's wording also sits in §Write authority and this file's recurring defect
    (#1524) is one section's correct wording excusing another's stale one.
    """
    bound = _group_section("Bound entropy")
    assert "definition contests" not in bound, (
        "§Bound entropy still describes the tier table's placement as contested by the "
        "definition; #3445 settles that dispute and a note advertising it keeps the "
        "contradiction in circulation")
    ruling = [s for s in _sentences(bound)
              if "own series" in s and "durable state" in s and "lane other than" in s]
    assert ruling, (
        "§Bound entropy does not restate the ruling in the `own series` term its #90 "
        "row already uses — no sentence there joins 'own series', 'durable state' and "
        f"a second-reader phrase ({[s[:60] for s in _sentences(bound) if 'own series' in s]})")
    assert any("(#3445)" in s for s in ruling), (
        "the settling sentence dropped its (#3445) citation, so a reader of §Bound "
        "entropy cannot find the ruling this section defers to")


def test_every_tier_row_count_equals_the_ids_listed_beside_it():
    """Clause 4, second half. The `| N |` column is a hand-typed count of the cell
    beside it — exactly the shape this item exists to stop: a number true when it
    was written and untrue now, with nothing able to see the difference.
    """
    tiers = _table(TIERS_HEADER)
    assert len(tiers) == 5, f"expected the five documented tiers, parsed {list(tiers)}"
    bad = {t: (len(ids), n) for t, (ids, n) in tiers.items() if n is None or int(n) != len(ids)}
    assert not bad, (
        "tier rows whose count column disagrees with their own id list "
        f"(counted, written): {bad}")


def test_every_configured_group_still_resolves_to_a_heading_in_the_doc():
    """The seam this round actually crosses. `workers/sources/arch_review.py`
    turns each `autonomy-jobs:<Group>` entry in config.yaml into a review unit by
    locating its heading through `find_section`, and a name that matches no
    heading is *skipped and recorded as `section_missing`* — the group silently
    stops being reviewed. This round rewrote the Measure heading line, which is
    the one line in the diff that parser reads, so the pair is tested through the
    production lookup rather than a fixture tree (`test_arch_review_source.py`
    covers the matcher; nothing covered the real doc against it).
    """
    from workers.sources import arch_review as A
    from workers.sources import get_sources_config

    groups = A.parse_groups((get_sources_config().get(A.NAME, {}) or {}).get("groups"))
    mine = [name for slug, name in groups if slug == "autonomy-jobs"]
    assert mine, "config.yaml declares no autonomy-jobs groups to review"
    doc = _text()
    missing = [name for name in mine if A.find_section(doc, name) is None]
    assert not missing, (
        f"config.yaml offers {missing} as review units and the doc has no heading "
        f"they match — arch-review would skip them and file nothing")

    start, end = A.find_section(doc, "Measure")
    row = next(i for i, ln in enumerate(doc.splitlines(), start=1)
               if ln.startswith("| #86 |"))
    assert start <= row <= end, (
        f"the #86 row is at line {row}, outside the section arch-review would "
        f"hand a reviewer for Measure ({start}-{end}) — the entry exists but no "
        f"pass over that group can ever see it")


#: A section the doc itself declares to be a functional group: a `## <Name>: <ids>`
#: heading, and under it at least one `| #N |` job row. The shape is the whole
#: discriminator — §The functions, §What the fleet actually costs, §Related and
#: §Review log are `##` headings too (and §The functions is a per-job table of the
#: groups), but none of them reads `## <Name>: <ids>`, so they are excluded by what
#: they are rather than by a list of names that would stop excluding them the day a
#: fifth prose section went in.
_GROUP_HEADING = re.compile(r"^## (?!#)(?P<name>[^:]+):(?P<ids>[^\n]*#\d+[^\n]*)$")
_GROUP_JOB_ROW = re.compile(r"(?m)^\| #\d+ \|")


def _arch_review_groups() -> list[str]:
    """The raw `workers.sources.arch-review.groups` list, through the reader production uses.

    `get_sources_config` reads `app.config.CONFIG`, and `app.paths` resolves that from
    the checkout the tests run in — so in a round's worktree or a throwaway checkout
    this is that tree's list, which is the copy the change under test is in. A literal
    copy of the list here would be a second source of the membership, which is the
    thing #2806 is about.
    """
    from workers.sources import arch_review as A
    from workers.sources import get_sources_config

    return list((get_sources_config().get(A.NAME, {}) or {}).get("groups") or [])


def _configured_group_names(groups: list[str]) -> list[str]:
    """The `autonomy-jobs` names a raw `groups:` list holds, as `parse_groups` reads them."""
    from workers.sources import arch_review as A

    return [name for slug, name in A.parse_groups(groups) if slug == "autonomy-jobs"]


def _job_group_names(text: str) -> list[str]:
    """The groups `text` declares, in the order their headings appear.

    The span comes from `find_section` — the matcher `workers/sources/arch_review.py`
    uses to turn a configured name into the lines it hands a reviewer — so a name
    counted here is a name that source could actually have reviewed.
    """
    from workers.sources import arch_review as A

    lines = text.splitlines()
    out: list[str] = []
    for line in lines:
        m = _GROUP_HEADING.match(line)
        if not m:
            continue
        name = m.group("name").strip()
        span = A.find_section(text, name)
        if span is None:
            continue                                    # not this shape after all
        if _GROUP_JOB_ROW.search("\n".join(lines[span[0] - 1:span[1]])) and name not in out:
            out.append(name)
    return out


def _group_headings_the_config_never_names(text: str, groups: list[str]) -> list[str]:
    """Every group `text` declares that `groups` has no entry for.

    Both arguments are inputs, not reads of the live tree, which is what lets the
    failure be demonstrated rather than asserted: the same expression over the live
    doc and the live `groups:` list is the green case, and over a doc carrying one
    extra seeded group, or a list with one entry removed, it names what drifted.
    Comparison goes through `heading_key` because that is how the source compares a
    configured name to a heading — case-insensitively, and only up to the first `:`.
    """
    from workers.sources import arch_review as A

    named = {A.heading_key(name) for slug, name in A.parse_groups(groups)
             if slug == "autonomy-jobs"}
    return [g for g in _job_group_names(text) if A.heading_key(g) not in named]


def test_every_group_heading_in_the_doc_is_configured_as_a_review_unit():
    """#2806. The other direction, which nothing walked before.

    `test_every_configured_group_still_resolves_to_a_heading_in_the_doc` asks whether
    every configured name has a heading, and a group added to the doc answers it by
    not being in the list asked about. `workers/sources/arch_review.py` reports
    `section_missing` on that same single direction, so the only teller of a group
    with rows and no config entry was a model told to notice it, in a whole-doc unit
    that rests `review_interval_days` at a time. §Watch the machinery went in at
    `b221481c` (2026-10-12) as the doc's eighth group with no entry beside the seven,
    and nothing downstream changed: the seven `| #91 |` rows simply had no unit, and
    `~/.local/state/lloyd-automod/arch_review.json` carries a `group:autonomy-jobs:`
    key for each of the seven and none for it.
    """
    doc, groups = _text(), _arch_review_groups()
    declared, named = _job_group_names(doc), _configured_group_names(groups)
    # Three statements of one membership, so an empty answer below is the pair
    # agreeing and not a heading pattern that matched nothing.
    assert declared and named, (
        f"the doc declares {len(declared)} groups and config.yaml names {len(named)}; "
        f"one of the two reads empty, which is a broken pattern, not a clean tree")
    funcs = _table(FUNCTIONS_HEADER)
    assert len(named) == len(declared) == len(funcs), (
        f"config.yaml names {len(named)} autonomy-jobs groups ({sorted(named)}), the "
        f"doc's headings with job rows are {len(declared)} ({sorted(declared)}) and "
        f"§The functions lists {len(funcs)} — these are one membership in three "
        f"places and they have come apart")

    unconfigured = _group_headings_the_config_never_names(doc, groups)
    assert not unconfigured, (
        f"{unconfigured} hold `| #N |` job rows under a `## <Name>: <ids>` heading in "
        f"architecture/autonomy-jobs.md, but config.yaml's "
        f"`workers.sources.arch-review.groups` names no such unit, so no reviewer is "
        f"ever offered them and no check notices — add the `autonomy-jobs:<Name>` "
        f"entry beside the others")


def test_a_dropped_or_seeded_group_fails_the_review_unit_check():
    """The reverse check has to be able to fail, and the live pair is the control
    that shows it is not failing for the wrong reason.

    Both ways round: a heading the list never named (the §Watch the machinery case,
    seeded so the check is shown catching it rather than describing it) and a list
    that lost an entry its doc still has. Either way the drifted group is the thing
    the result names, because a check that reported "N groups, M entries" without
    saying which would be the same unreadable verdict #2630 was filed about.
    """
    groups = _arch_review_groups()
    doc = _text()
    assert _group_headings_the_config_never_names(doc, groups) == [], (
        "the live doc and the live config already disagree, so nothing below can "
        "show a seeded drift — fix #2806 first")

    seeded, n = re.subn(
        r"(?m)^## What the fleet actually costs$",
        "## Seeded group: #999\n\n"
        "| # | Job | What it does |\n"
        "|---|---|---|\n"
        "| #999 | seeded | a row that exists only to prove the check sees it |\n\n"
        "## What the fleet actually costs", doc, count=1)
    assert n == 1, "the seeded heading found no host section, so it proved nothing"
    assert _group_headings_the_config_never_names(seeded, groups) == ["Seeded group"], (
        "a group heading with a `| #999 |` row and no config entry came back clean, "
        "which is exactly how §Watch the machinery read for four days")

    dropped = [g for g in groups if g != "autonomy-jobs:Watch the machinery"]
    assert len(dropped) == len(groups) - 1, "the copied list dropped nothing"
    assert _group_headings_the_config_never_names(doc, dropped) == ["Watch the machinery"]


def test_every_job_has_one_function_and_exactly_one_write_tier():
    """The two tables partition one fleet from two axes. Neither can be checked
    against the live fleet from inside a unit test, so each is checked against the
    other: the same ids, none in two groups, none in two tiers. This is the rail
    #86's absence trips — a job in one table and not the other — and it cannot be
    asserted from a constant without rebuilding the very defect.
    """
    funcs, tiers = _table(FUNCTIONS_HEADER), _table(TIERS_HEADER)
    grouped = [i for ids, _ in funcs.values() for i in ids]
    tiered = [i for ids, _ in tiers.values() for i in ids]
    assert len(grouped) == len(set(grouped)), "a job is listed in two function groups"
    assert len(tiered) == len(set(tiered)), "a job is listed in two write-authority tiers"
    assert set(grouped) == set(tiered), (
        f"listed only as a function: {sorted(set(grouped) - set(tiered))}; "
        f"listed only as a tier: {sorted(set(tiered) - set(grouped))}")


# ── #1521 — the `_pipeline/` shorthand: one definition, above every use ───────

#: The shorthand itself: a backticked path that *is* just `_pipeline/`. Prose
#: carrying it alongside the rooted path is defining the mapping — no other
#: sentence shape puts the two spellings side by side. §Distil's PATH_ESCAPE
#: paragraph did exactly that at filing, which is what made it the duplicate.
_BARE_SHORTHAND = re.compile(r"`_pipeline/`")

#: Any use of the bare spelling, including artifact paths spelled from it
#: (`_pipeline/reflection/...`); this is what `grep '_pipeline/' | grep -v
#: lloyd-data` counts, line-wise, in the item's acceptance command.
_BARE_USE = re.compile(r"`_pipeline/")

#: The data root spelled in full (trailing artifact path allowed).
_ROOTED = re.compile(r"`~/lloyd-data/_pipeline/")


def _defining_blocks() -> list[str]:
    """Paragraphs that carry the shorthand and the rooted path together.

    Paragraph-wise, not line-wise: the doc wraps near 88 columns, so a
    definition can straddle lines, and a line-wise match would call a wrapped
    definition absent — the same false-absence that made the item's bare glob
    read as "no fresh handoff" when it was really "wrong root".
    """
    return [b for b in _text().split("\n\n")
            if _BARE_SHORTHAND.search(b) and _ROOTED.search(b)]


def _line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def test_the_bare_pipeline_shorthand_is_defined_above_its_first_bare_use():
    """Item #1521 clause 1. Exactly one paragraph defines the shorthand, it sits
    above the first bare use, and it states the root and names the move commit.

    At base this fails on position: the only paragraph carrying both spellings
    was the §Distil PATH_ESCAPE one, ~60 lines *below* the first bare table row
    — so a reader who copies a bare path into a command run from `~/lloyd`
    meets it before meeting the definition.
    """
    text = _text()
    defs = _defining_blocks()
    assert len(defs) == 1, (
        f"{len(defs)} paragraphs carry both the bare shorthand and the rooted path; "
        f"the contract is exactly one definition — a second one is the half-"
        f"corrected doc reforming (at base this file had one, buried in §Distil)")
    block = defs[0]
    def_start = text.index(block)
    def_end = def_start + len(block)

    uses = [m.start() for m in _BARE_USE.finditer(text)
            if not def_start <= m.start() < def_end]
    assert uses, (
        "no paragraph outside the definition spells `_pipeline/` bare at all — "
        "this test's premise (a doc that *uses* the shorthand) has moved; revisit "
        "the #1521 contract rather than let 'above every use' pass vacuously")
    first_use = min(uses)
    assert first_use >= def_end, (
        f"the shorthand is defined at line {_line_of(text, def_start)} but first "
        f"used bare at line {_line_of(text, first_use)} — the definition belongs "
        f"above every use, which is the whole of #1521's placement requirement")

    flat = _flat(block)
    assert re.search(r"bare `_pipeline/`[^.]{0,40}means `~/lloyd-data/_pipeline/`", flat), (
        f"the defining paragraph no longer states the mapping clause 1 names "
        f"(bare prefix means the data root): {flat!r}")
    assert "6426668b" in block, (
        "the definition no longer names `6426668b`, the commit that moved runtime "
        "data out of the code tree — the reason a reader must not resolve the "
        "shorthand against `~/lloyd`")


def test_the_defining_paragraph_wikilinks_data_home_and_defines_it_alone():
    """Item #1521 clause 2. The definition points at [[data-home]] — the doc
    that already owns the rule (`architecture/data-home.md:33-34`: "every name
    is the one it had in the tree, so a path `~/lloyd/X` became
    `~/lloyd-data/X`") — and nothing else in the file competes as a definition.

    The sole-definition rail is re-derived through `_defining_blocks`, not
    asserted from a location: qualifying a table cell here, or restating the
    root in another section, would put a second paragraph in that set. This
    failed at base because `autonomy-jobs.md` contained no `data-home` string
    at all.
    """
    defs = _defining_blocks()
    assert len(defs) == 1, (
        f"{len(defs)} competing definitions; clause 2 allows one")
    assert "[[data-home]]" in defs[0], (
        "the defining paragraph does not wikilink [[data-home]], the owner of the "
        "root-move rule — a definition that stands alone here is the duplicate "
        "this item exists to prevent")
    assert (ARCH_DIR / "data-home.md").is_file(), (
        "[[data-home]] points at a file absent from architecture/ — the wikilink "
        "would dangle in the one doc that delegates the rule to it")


def test_the_distil_paragraph_no_longer_restates_the_root():
    """Item #1521 clause 3. §Distil's PATH_ESCAPE paragraph was folded into the
    definition instead of duplicating it, so its phrase occurs zero times — with
    a positive control, because a zero-count that cannot tell "folded away" from
    "paragraph deleted" is not a check.

    The paragraph's own rule (vault tools refuse `~/lloyd/` with `PATH_ESCAPE`,
    so chain artifacts go through `Write` at an absolute path) still stands;
    only the root-restatement left it.
    """
    text = _text()
    assert "the root this document spells bare" not in text, (
        "§Distil still restates the root the intro now defines — the duplicate "
        "clause 3 exists to keep out, and two statements of one mapping are how "
        "this doc drifted half-corrected in the first place")
    assert "PATH_ESCAPE" in text, (
        "positive control tripped: the PATH_ESCAPE paragraph is gone entirely. "
        "Folding the root clause must leave the paragraph's own rule standing")


def test_the_bare_spelling_still_appears_on_exactly_twelve_lines():
    """The acceptance count, as the item states it: `grep -n '_pipeline/'
    architecture/autonomy-jobs.md | grep -v lloyd-data` was 12 lines at triage
    (2026-09-26) and must stay 12. The fix is one definition, not per-cell
    qualification — the other eleven `architecture/*.md` files carry 27 more
    bare mentions, so qualifying this doc's cells would make it the only one
    that reads differently from the corpus it is part of.

    This node passes at base by design: it is the rail against the *other*
    failure mode, a "fix" that rewrites the twelve cells instead of defining
    the shorthand.
    """
    bare = [ln for ln in _text().splitlines()
            if "_pipeline/" in ln and "lloyd-data" not in ln]
    assert len(bare) == 12, (
        f"{len(bare)} lines spell `_pipeline/` without the root, not the 12 the "
        f"triage counted: {bare}")


# ── #1520 clause 1 — the pilot citation resolves to the code it cites ────────


#: The names that take a node out of the gate's run: `skip`/`skipif`/`xfail` keep it
#: collected but not run, `live_vault` and `fault_injection` are what the gate's own
#: `-m "not live_vault and not fault_injection"` deselects on. `parametrize` is not
#: here because it multiplies a node rather than muting it.
_QUIETING_MARKS = frozenset({"skip", "skipif", "xfail", "live_vault", "fault_injection"})


def _decorator_names(node) -> set[str]:
    """The trailing attribute names of one decorator, for `pytest.mark.X` and `X(...)`.

    `ast.unparse` would do this in fewer lines and would match prose I have already
    written about skipping into the bargain; the point is to read what the function is
    actually decorated with, not what its docstring discusses.
    """
    out: set[str] = set()
    for dec in node.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        while isinstance(target, ast.Attribute):
            out.add(target.attr)
            target = target.value
        if isinstance(target, ast.Name):
            out.add(target.id)
    return out


def test_neither_node_2833_closed_is_quieted_out_of_the_run():
    """#2833 clause 2: the fix is those two nodes PASSING, so this file checks itself.

    Clause 2 forbids four ways of turning a red node green without fixing anything —
    skip it, xfail it, delete it, or mark it `live_vault` so the gate's selection drops
    it — and all four are edits to THIS file, which makes them invisible to a check that
    only runs the tests. The two nodes are therefore located by name in the module's own
    syntax tree and refused both a quieting decorator and a `pytest.skip`/`pytest.xfail`
    call in their bodies. A node is here iff it exists at all, so deletion fails the
    first assertion, not the diff.

    The file's six `live_vault` nodes are conftest's, not this file's, and were
    deselected at `cffd22e6` exactly as they are now; this node says nothing about them,
    because the two it inspects are the two the item names.
    """
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    wanted = {
        "test_every_live_prose_citation_resolves_to_the_symbol_beside_it",
        "test_no_live_sentence_reports_97_as_never_run_and_the_record_names_its_command",
    }
    found: dict[str, tuple[set[str], set[str]]] = {}
    for fn in tree.body:
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn.name in wanted:
            calls: set[str] = set()
            for inner in ast.walk(fn):
                if isinstance(inner, ast.Call):
                    f = inner.func
                    if isinstance(f, ast.Attribute) and f.attr in {"skip", "xfail"}:
                        calls.add(f.attr)
            found[fn.name] = (_decorator_names(fn), calls)

    assert wanted <= set(found), (
        f"{sorted(wanted - set(found))} is gone from this file — #2833's clause 2 names "
        f"deletion as one of the four ways not to fix a red node, and a node nobody "
        f"collected is the quietest of them")
    for name, (decorators, calls) in sorted(found.items()):
        quieted = _QUIETING_MARKS & decorators
        assert not quieted, (
            f"{name} now carries {sorted(quieted)}: a node marked out of the gate's "
            f"selection or marked to be skipped is a green run that tested nothing")
        assert not calls, (
            f"{name} calls pytest.{sorted(calls)[0]} in its body, which is the same "
            f"refusal written as a statement instead of a decorator")


def test_the_pilot_frozenset_citation_resolves_to_the_line_it_names():
    """#1520 clause 1. §The functions cited `app/autonomy.py:710`, which is
    `RUN_SUMMARY_CAP = 300` inside the comment about tail-slicing a run summary —
    nothing to do with evidence — while the frozenset it meant was at
    `app/autonomy.py:2104` then, where §Distil had pointed since #1102. A reader who
    walked to 710 came back concluding the pilot was documented somewhere it is not.

    The expectation is `app/autonomy.py` itself, not a remembered number: the line the
    prose names must BE the definition, with the members the prose quotes, and the
    test file it calls a pin must assert that set. So the citation cannot rot the
    way its predecessor did — the code moving under the prose fails here first. That is
    not hypothetical: #2675 widened the roster to seven and wrote its per-id reasons
    above the definition, which moved it from 2818 to 2830, and this node followed the
    code instead of failing that change. #2704 moved it again, to 2898, by adding
    `_last_tool_result_section` above it — the same follow-the-code move, made again.
    """
    funcs = _functions_section()
    assert "`EVIDENCE_PILOT_TASK_IDS" in funcs, (
        "§The functions no longer names the pilot frozenset literally")
    window = funcs[funcs.index("`EVIDENCE_PILOT_TASK_IDS"):][:320]
    cited = re.search(r"`app/autonomy\.py:(\d+)`", window)
    assert cited, f"the pilot sentence cites no app/autonomy.py line: {window[:160]!r}"
    line = int(cited.group(1))
    src = (ROOT / "app" / "autonomy.py").read_text().splitlines()
    at = re.fullmatch(r"EVIDENCE_PILOT_TASK_IDS = frozenset\(\{([0-9, ]+)\}\)",
                      src[line - 1].strip())
    assert at, (
        f"the doc cites `app/autonomy.py:{line}` for the pilot frozenset, and that line "
        f"reads {src[line - 1].strip()!r} — follow the citation and you learn about "
        f"run-summary slicing instead of the pilot")
    quoted = re.search(r"frozenset\(\{([0-9, ]+)\}\)", window).group(1)
    assert (sorted(quoted.replace(" ", "").split(","))
            == sorted(at.group(1).replace(" ", "").split(","))), (
            f"the doc quotes {quoted} at the line it cites, which defines {at.group(1)}")
    assert "`tests/test_worker_evidence.py`" in window, (
        f"the pilot sentence no longer names the test that pins the set: {window[:160]!r}")
    pin = (ROOT / "tests" / "test_worker_evidence.py").read_text()
    # The roster the doc quotes, in the shape the pin writes it — the members moved
    # onto their own line when #2675 widened the pilot to seven, so the match allows
    # the wrap and still refuses any other membership.
    assert re.search(
        r"EVIDENCE_PILOT_TASK_IDS\s*==\s*frozenset\(\s*\{24, 38, 39, 40, 42, 53, 56\}\s*\)",
        pin), (
        "the doc says tests/test_worker_evidence.py pins the pilot set, and that file "
        "no longer asserts the seven-member set the doc quotes — the citation has "
        "become a promise nothing keeps")
    assert "app/autonomy.py:710" not in _live_prose(), (
        "`app/autonomy.py:710` is still cited in current prose; only the dated 2026-09-12 "
        "§Review log entry may carry it, as the error that was corrected there")


# ── #1520 clause 2 — the evidence state, dated, and its mechanism still on disk ─


def test_the_evidence_state_in_the_functions_is_dated_and_self_consistent():
    """#1520 clause 2. §The functions said not one claim had been verified (#902).
    #945 then copied each run's `claims` key into the dict the pool records
    (`workers/sources/scheduled_task.py`), so verdicts have been written since: on
    2026-09-26 `GET /api/autonomy/health?days=7` reported 22 claims checked, 22
    verified, 0 refuted and 0 insufficient over 4 runs that carried a bundle — #38
    twice for 11 claims, #39 once for 6, #40 once for 5. `runs_with_bundle` counts
    runs, not tasks, so the breakdown has to reconcile with both totals, which is
    the arithmetic the first draft of this round's own sentence got wrong (it named
    three tasks under a total of four runs).

    Those counts are not fixture-able from a unit test — the route reads
    `workers.db`, and its seven-day window moves every night — so pinning their
    magnitude would only guarantee a red suite on a day when nothing was wrong.
    What is pinned is what makes a typed count trustworthy without being able to
    re-run it: the sentence carries the date it was true, its arithmetic closes
    (checked = verified + refuted + insufficient; the per-task runs sum to the
    declared runs and the per-task claims to the checked total; no task contributes
    more runs than the total has), the sentence's claim of never having rejected a
    claim is allowed to stand exactly while its own numbers say so — never asserted
    as a permanent property of the pilot, which would make its first correct
    rejection a failing test — and the code path that produces verdicts at all is
    still in the tree.
    """
    funcs = _functions_section()
    m = re.search(
        r"On (\d{4}-\d{2}-\d{2})(.+?from (\d+) runs that carried a bundle: )"
        r"([^.;]*\.)", funcs)
    assert m, (
        "§The functions no longer states the pilot's evidence state as a dated "
        "sentence running '... N runs that carried a bundle: #NN n runs n claims'. "
        "It must not go back to an undated claim about what the pilot has or has "
        "not verified")
    middle, runs, breakdown = m.group(2), int(m.group(3)), m.group(4)
    counts = re.search(
        r"(\d+) claims checked, (\d+) verified, (\d+) refuted and (\d+) insufficient",
        middle)
    assert counts, f"the dated evidence sentence names no four counts: {middle!r}"
    checked, verified, refuted, insufficient = (int(x) for x in counts.groups())
    assert checked == verified + refuted + insufficient, (
        f"{checked} checked but {verified} verified + {refuted} refuted + "
        f"{insufficient} insufficient = {verified + refuted + insufficient}")
    # Not `assert refuted == 0`: that would freeze today's production state as an
    # invariant and turn the pilot's first correct rejection into a red suite. What
    # is asserted is that the sentence's claim and its own numbers cannot part
    # company — so the rejection, when it lands, costs an edit to one sentence.
    never_rejected = bool(re.search(
        r"none refuted|never\s+rejected a claim", funcs[m.start():m.start() + 600]))
    assert not never_rejected or (refuted == 0 and insufficient == 0), (
        f"the sentence claims the pilot has never rejected a claim while its own "
        f"numbers read {refuted} refuted and {insufficient} insufficient — one "
        f"direction only: dropping the claim is always allowed, keeping it costs the "
        f"zeros, so the first real rejection asks for an edit to one sentence rather "
        f"than a failing suite")
    per_task = re.findall(r"#(\d+) (\d+) runs? (\d+) claims?", breakdown)
    assert per_task, f"the breakdown names no task with its runs and claims: {breakdown!r}"
    assert len(per_task) <= runs, (
        f"'{runs} runs that carried a bundle' broken out over {len(per_task)} tasks: "
        f"{breakdown!r} — a task cannot contribute a run that did not happen")
    assert sum(int(r) for _, r, _ in per_task) == runs, (
        f"the per-task runs in {breakdown!r} sum to "
        f"{sum(int(r) for _, r, _ in per_task)}, not the {runs} runs declared — the "
        f"route's `runs_with_bundle` counts runs, and #38 has shipped two bundled "
        f"runs to 39's and 40's one, so a breakdown that forgets the second quietly "
        f"describes a different fleet of runs than the total does")
    assert sum(int(c) for _, _, c in per_task) == checked, (
        f"the per-task claims {breakdown!r} do not sum to the {checked} checked")
    src = (ROOT / "workers" / "sources" / "scheduled_task.py").read_text()
    assert re.search(r'if "claims" in result:\s*\n\s*out\["claims"\] = result\["claims"\]',
                     src), (
        "the doc attributes the verdicts to the #945 passthrough in "
        "workers/sources/scheduled_task.py and that copy is gone: the counts would "
        "stop being written and this doc would keep quoting them")


def test_no_live_sentence_revives_the_refuted_zero_verdict_claim():
    """#1520 clause 2, negative half. The falsified claim — the pilot has verified
    nothing — is refuted by the route and #902 is done, so those words may survive
    only where they were recorded as a correction, never in prose a reader takes as
    current.
    """
    live = _live_prose()
    for pattern, why in (
        (r"not one claim has yet been verified", "the #902 state that #945 refuted"),
        (r"verified \*\*nothing\*\*", "the same claim in the shape the 2026-09-12 review left it"),
        (r"pilot has verified nothing", "the same claim in plain prose"),
    ):
        assert not re.search(pattern, live), (
            f"a current sentence asserts {why} again; only the dated §Review log may")


def test_the_dated_review_log_entry_keeps_what_was_true_that_day():
    """#1520 clause 2's out-of-scope half, as a rail rather than a comment. The
    2026-09-12 entry records the state at `28abecf073ee`, the wrong line number and
    the zero verdicts included, because that is what was true then. Sweeping it
    "consistent with the fix" would manufacture a September in which the pilot had
    verified claims, which never happened; the entry is dated precisely so a later
    reader can tell when each claim held.
    """
    log = _review_log()
    assert re.match(r"\s*- \*\*2026-09-12", log), (
        f"the §Review log's first entry is no longer the dated 2026-09-12 one: {log[:60]!r}")
    assert "app/autonomy.py:710" in log, (
        "the 2026-09-12 entry's record of the wrong citation has been 'corrected' — "
        "that rewrite is a false history, and clause 1 depends on it staying put")
    assert "verified **nothing**" in log, (
        "the 2026-09-12 entry's record of the zero verdicts has been 'corrected'; it "
        "was true at 28abecf073ee and must stay readable as what it was")


# ── #1520 clause 3 — one fleet size, and the ten edges that must not move ─────


def test_the_no_dependency_count_is_the_fleet_minus_the_edges_the_doc_draws():
    """#1520 clause 3. §The functions said "22 of the 32 tasks declare no
    dependency at all" while §Distil said "Ten of the fleet's 36 jobs" — two fleet
    sizes in one document on the same day, 2026-09-26, and the live route agreed with
    neither. The route's figure for that day is not recited here, for the reason #2630
    gives for renaming its own neighbour: a superseded measurement written into prose is
    invisible to the diff that supersedes it.

    The count is derived, not remembered: it has to equal §Distil's denominator
    minus the `depends_on` arrows this very section draws three lines above it, and
    travel with the date it was taken. Three statements that must be edited together
    is the point — a fleet that grows makes all three fail at once instead of
    leaving one section quietly ahead.

    #4094 is that failure having happened anyway. Between #1520's measurement and the
    53 tasks / 12 parents measured 2026-11-16, the denominator and the no-dependency count
    were re-dated twice while the arrows the diagram draws were never touched — so by the
    day the item was filed, the picture on the page was no longer the fleet's edge count.
    §Distil's leading word is that section's OWN job count — ten ids in its heading,
    unchanged — and its denominator is what has to agree with §The wiring, so the pattern no
    longer binds the word: a locator that names one numeral crashes the day the group
    changes size, and a crash is not an agreement.
    """
    funcs = _functions_section()
    m = re.search(r"\b(\w+) of the (\w+) tasks\b[^.]*\.", funcs)
    assert m, "§The functions no longer counts the jobs that declare no dependency"
    said, without, fleet = m.group(0), _num(m.group(1)), _num(m.group(2))
    distil = re.search(r"\b\w+ of the fleet's (\d+) jobs\b", _text())
    assert distil, (
        "§Distil no longer counts its share of the fleet, so §The functions has "
        "nothing left to be made to agree with")
    assert fleet == int(distil.group(1)), (
        f"'{said}' counts a fleet of {fleet} and §Distil counts {distil.group(1)} — "
        f"two sections of one document disagreeing on the fleet size is the defect "
        f"#1520 is about, whichever of them the live route has outgrown")
    edges = _diagram_edges()
    assert len(edges) == fleet - without, (
        f"'{said}': {fleet} − {without} = {fleet - without}, but this section's own "
        f"wiring diagram draws {len(edges)} `depends_on` arrows ({sorted(edges)}). "
        f"Neither number can be bumped alone: the denominator has to move with the "
        f"arrows, the arrows have to move with the diagram, and §Distil has to agree "
        f"on the denominator. `GET /api/autonomy/tasks` is the live view — measured "
        f"on 2026-11-16 at 53 parsed tasks and 12 declaring `depends_on` — so "
        f"re-measure it before editing any of the three.")
    assert re.search(r"\(\d{4}-\d{2}-\d{2}\)", said), f"'{said}' carries no date"


def test_the_wiring_sentence_and_its_diagram_still_declare_every_verified_edge():
    """#1520 clause 3's second half, which #4094 had to re-date rather than retire.

    #1520 pinned this node to the literal word `Ten` on the reasoning that a count which
    is right deserves the same protection as one that is wrong. It was right on
    2026-09-26 and wrong by 2026-11-12: the fleet declared twelve parents (39, 40, 42, 47,
    48, 51, 57, 58, 74, 82, 83, 98) and the sentence and its diagram still said ten. A
    literal is not protection, it is a snapshot — so the assertion is now the relation the
    literal was standing in for: the numeral the sentence carries has to parse to the
    number of arrows `_diagram_edges()` reads out of the block beneath it, which has to
    equal the verified constant. Three ways to be wrong stay caught — the diagram loses an
    arrow, the diagram gains one the constant does not verify, or the sentence's number
    stops matching the picture it introduces — and retyping the numeral alongside a real
    change in the arrows is no longer an edit this node refuses.

    The cross-function count is derived rather than remembered, and it moved with the edges:
    #81 ─► #82 is Bound entropy into Measure and #24 ─► #98 is Build the graph into
    Canonicalize, so five of the twelve cross where three of the ten did. Which function an
    endpoint sits in is read out of the doc's own §The functions membership table — the
    parse `test_every_job_has_one_function_and_exactly_one_write_tier` runs two sections
    earlier against the task files — so the sentence's numeral is pinned to the grouping,
    and the grouping to the fleet, without this file reading `~/obsidian/autonomy/` (the
    header says why it must not; #2631 owns that check). Five is then pinned as well, on
    #2630's reasoning for the fleet numbers: a regrouping that moved an edge across a
    boundary would otherwise move the count and the sentence together and agree with itself
    about a fleet nobody measured.
    """
    funcs = _functions_section()
    said = re.search(r"\b(\w+) `depends_on` edges exist and \*\*(\w+) of them now cross a "
                     r"function boundary\*\*", funcs)
    assert said, (
        "§The wiring no longer carries the sentence that names the edges and their "
        "cross-function hops, so nothing here ties that sentence to its diagram any more")
    edges = _diagram_edges()
    assert edges == WIRING_EDGES, (
        f"the wiring diagram draws {sorted(edges)}, not the verified edges "
        f"{sorted(WIRING_EDGES)}")
    assert _num(said.group(1)) == len(edges), (
        f"the sentence says {said.group(1)} `depends_on` edges exist while the diagram "
        f"below it draws {len(edges)} — the number and the picture are #1520's defect, "
        f"whichever of them the live route has outgrown")
    # The boundary count is derived, not remembered: which function each end belongs to
    # is what the §The functions membership table says, and `test_every_job_has_one_function_and_exactly_one_write_tier`
    # parses those tables against the task files two sections earlier, so the crossing set
    # here is pinned to the membership indirectly — through the doc's own grouping — rather
    # than by re-reading `~/obsidian/autonomy/`, which this file never does (#2631 owns that).
    grouped = {i: row for row, (ids, _) in _table(FUNCTIONS_HEADER).items() for i in ids}
    missing = sorted({i for p, c in edges for i in (p, c) if i not in grouped})
    assert not missing, (
        f"an edge endpoint is in no function row, so the crossing set below could not "
        f"be derived for it: {missing}")
    crossing = {(p, c) for p, c in edges if grouped[p] != grouped[c]}
    assert _num(said.group(2)) == len(crossing), (
        f"the sentence claims {said.group(2)} of the {len(edges)} edges cross a function "
        f"boundary while the §functions membership table puts {len(crossing)} of them "
        f"across one: {sorted(crossing)}")
    assert len(crossing) == 5, (
        f"measured 2026-11-16 the twelve edges cross a boundary five times — "
        f"#56─►#51 distil→build, #24─►#48 and #48─►#74 build↔canonicalize, #81─►#82 "
        f"bound entropy→measure, #24─►#98 build→canonicalize — so a sixth or fourth "
        f"means the grouping moved and this sentence has to move with it: "
        f"{sorted(crossing)}")


# ── #1520 clause 5 — the four newest jobs are in both tables ─────────────────


def test_the_newest_jobs_are_listed_once_in_each_membership_table():
    """#1520 clause 5 (for #87–#90) and #2630 clause 1 (for #91–#97): the same
    defect twice. #87, #88, #89 (`research-agent`, one arXiv paper each) and #90
    (`corpus-shape-trend`) were created 2026-09-24 and 2026-09-25 and have run
    since — two runs each for the digests, one for #90, all green — yet neither
    table listed them, and the five tier rows still added up (20/1/3/8/1 = 33)
    against a 36-task fleet. Seven more task files were created between 2026-09-29
    and 2026-10-11 (#91–#97, `status: up_next`, 2–14 runs apiece on the live route)
    and reached 2026-10-12 with the same silence, which is what #2630 was filed for.

    `test_every_job_has_one_function_and_exactly_one_write_tier` could not see
    either episode: it compares the tables with each other, so a job missing from
    both is symmetric and passes. This names the ids and requires exactly one row
    apiece in each table, because a count in a header cell is not a membership
    check.
    """
    funcs, tiers = _table(FUNCTIONS_HEADER), _table(TIERS_HEADER)
    grouped = [i for ids, _ in funcs.values() for i in ids]
    tiered = [i for ids, _ in tiers.values() for i in ids]
    for job in NEW_JOBS:
        assert grouped.count(job) == 1, (
            f"{job} appears {grouped.count(job)} times in the function table; the one "
            f"document that says what each scheduled job is for is silent, or double, "
            f"about a live task")
        assert tiered.count(job) == 1, (
            f"{job} appears {tiered.count(job)} times in the write-authority table, "
            f"which is the doc's answer to what that job may do unattended")


#: The tier #2630 put each of #91–#97 in, and the reason, which is the tier
#: table's own question — *may it write while nobody is watching* — not how much.
#: #91 #95 #96 #97 leave one runtime artefact each (a metrics row, a probe report,
#: an appended journal) and #95 leaves nothing at all: the drill's state file has a
#: different writer. None of the four touches the vault or the queue. #92 files a
#: backlog item when a §10 trigger moves, #93 files a backlog draft when a run wrote
#: no artefact, and #94 overwrites a dated ledger pair under `~/obsidian/autonomy/`;
#: those three act on durable state outside their own report, so they sit in the
#: unattended-writer tier beside #30 and #53 rather than with the reporters. The
#: triage of #2630 read all seven as Reports-only; three of them are not, and the
#: divergence is stated in the doc's §Watch the machinery rather than buried.
WATCH_TIER = {
    "#91": "Reports only",
    "#92": "Writes durable state unattended",
    "#93": "Writes durable state unattended",
    "#94": "Writes durable state unattended",
    "#95": "Reports only",
    "#96": "Reports only",
    "#97": "Reports only",
    # #2813, graded by the same question the tier table asks — may it write while
    # nobody is watching. Yes: its task file's `acceptance.objective_checks` prohibits
    # `Write`, `Edit`, `git` and `rm` precisely because its authority is one dated
    # report under the data root plus a backlog item when a headline count moves. The
    # report is what it prints; the filing is the write. Same reason #94 is here.
    "#99": "Writes durable state unattended",
    # #2881, the same question asked of the two 2026-10-16 arrivals. Neither may file
    # anything: each task file's `acceptance.objective_checks` names `Write` and `Edit`
    # in its `tool_not_called` list and its prohibition sentence forbids filing a
    # backlog item or opening a round, so the only thing either leaves is one dated
    # row in its own journal — `~/lloyd-data/eval/instrument-index/` for #100,
    # `~/.local/state/lloyd-automod/` for #101, both outside the repo, the vault and
    # the queue. #3445's ruling makes that row an `own series`, which the unit of
    # account expressly does not count as durable state, so the phrase "the only
    # durable thing" here is corrected in this round; whether the placement still
    # stands once either job has really written a row is what #3445 leaves owed.
    # That is #97's position exactly, which is why #2881's contract places
    # them here rather than beside #92–#94.
    "#100": "Reports only",
    "#101": "Reports only",
    # #3012 asks the tier table's own question — may it write while nobody is
    # watching — of the two arrivals, and they split. #102's driver publishes
    # `eval/measurements/find-all-<UTC-date>.md` beside the trial rows it summarises
    # and files nothing, so the artefact IS its report: #97's position, with one
    # difference named rather than smoothed over, that its artefact lands inside the
    # checkout where every other reporter here writes under a data root or the automod
    # state dir. #103 is not a reporter. The script it drives reaches
    # `scripts.automod.backlog.new_item` through `file_hits` whenever the census has
    # hits, so a hit-week leaves a board item another job or a person acts on — which
    # is exactly how #92, #93 and #99 were tiered, and it outranks the fact that the
    # census also prints a one-line report.
    "#102": "Reports only",
    "#103": "Writes durable state unattended",
    # #4833, the same question the tier table asks of the recorder jobs beside it. #114
    # leaves one dated row in `~/lloyd-data/eval/tool-quality/` and files nothing: its task
    # file's `acceptance.objective_checks` puts `Write` AND `Edit` in its `tool_not_called`
    # list and caps the run at three tool calls, so no run of it can leave a file another job
    # or a person will act on. That #100's index scores the arm its artefact feeds is neither
    # what earns nor what denies a tier — #109 states that rule and #113 sits in this same
    # row on the identical shape.
    "#114": "Reports only",
    # #4874, asked of #115 on the same terms. Its run appends one dated row to
    # `witness-naming.jsonl` under the automod state dir and files nothing: the append is
    # `scripts.maintenance/witness_naming_journal.py`'s, the report beside it in the pipeline
    # is pinned write-free, and the task file's `acceptance.objective_checks` names `Write`
    # AND `Edit` in `tool_not_called` with `max_tool_calls: 4`. Same test as #113 and #114.
    "#115": "Reports only",
    # #4960 clause 3, asked of #117 on the same terms as #114 and #115 above. What it may leave
    # behind is one row in the review grader's own calibration record —
    # `~/.local/state/lloyd-automod/review_calibration.jsonl`, appended by the detached
    # `calibrate --record` process it launches, which is the only thing it writes — and it files
    # nothing: every prohibition in its file bounds WHEN it may launch (an idle window, no live
    # `*.running` pid) or forbids reporting that row from the launching turn, none is a vault
    # write, so #102's reports-only ruling is the shape it copies. Seven §Watch ids still have no
    # key in this map at all — #105 #106 #107 #109 #112 #113 #116 — and the reader below walks
    # `WATCH_TIER.items()`, so a missing key fails nothing and that gap is the group's, not this
    # entry's: #4960 is #117-only and does not widen past it.
    "#117": "Reports only",
}


def test_the_newest_jobs_sit_in_the_group_and_tier_their_output_belongs_to():
    """#1520 clause 5's judgement (#87–#90), #2630 clauses 1 and 2's (#91–#97),
    pinned the way #86's placement is.

    #87 #88 #89 read one outside document — an arXiv paper — and wrote one
    knowledge note into `knowledge/`, which is what Ingest is for, and that note is
    durable state, so they sat in the unattended-writer tier beside #30 and #53
    until their task files disappeared (#2630, `DEPARTED`). #90 measures the shape
    of four nightly-written corpora and appends one dated metrics row per run, which
    is what #82 and #86 do when they record a trend: Reports only, under the Bound
    entropy group whose #78/#80 pair is this doc's report-only half of bounding
    growth.

    #91–#97 all read the machinery the other jobs run on — session traces, the
    serving engine's log window, other jobs' run records, the memory surface a
    prompt is built from, the mitigations that stop a run, the decision engine, the
    self-modification loop's own landings — which is not Measure's job of saying
    whether the fleet is working, so they form their own group. Their tiers split
    on what the run is permitted to leave behind, not on what it measures: see
    `WATCH_TIER`. The choice of group is arguable; that each job has exactly one
    group and one tier is not.
    """
    funcs, tiers = _table(FUNCTIONS_HEADER), _table(TIERS_HEADER)

    def tier_of(job: str) -> list[str]:
        return [t for t, (ids, _) in tiers.items() if job in ids]

    bound = next(v for k, v in funcs.items() if k.startswith("[Bound entropy]"))
    assert "#90" in bound[0], f"#90 is not in the Bound entropy row, which lists {bound[0]}"
    assert tier_of("#90") == ["Reports only"], (
        f"#90 is in {tier_of('#90') or 'no tier'}; outside its own metrics row it "
        f"changes nothing, the same position #82 and #86 hold")
    watch = next(v for k, v in funcs.items() if k.startswith("[Watch the machinery]"))
    for job, tier in WATCH_TIER.items():
        assert job in watch[0], (
            f"{job} is not in the Watch the machinery row, which lists {watch[0]} — "
            f"every job in `WATCH_TIER` reads the machinery another job runs on, "
            f"which is what makes it one group rather than Measure's")
        assert tier_of(job) == [tier], (
            f"{job} is in {tier_of(job) or 'no tier'}, not {tier!r} as #2630 ruled: "
            f"the tier answers what the run may write with nobody watching")


def test_every_groups_heading_row_link_and_id_list_agree():
    """One rule over every group, so a job can be added without the doc
    quietly breaking around it. The Measure case is pinned for one group by
    `test_the_functions_table_row_and_every_anchor_follow_the_group_heading`;
    widening Ingest for #87–#89 and Bound entropy for #90 is the same edit in two
    more places, and the failure looks the same from the outside — the row reads
    fine, the heading still names the old members, and every link into the group
    lands nowhere. The expected anchor is derived from the heading each time, never
    typed, and `workers/sources/arch_review.py` keys a group off the heading's text
    before the first `:` — which is why decorating a heading with more ids is safe
    and renaming it is not.
    """
    text, funcs = _text(), _table(FUNCTIONS_HEADER)
    bad = []
    for label, (ids, _) in funcs.items():
        name = label.split("]")[0].lstrip("[").strip()
        m = re.search(rf"^## {re.escape(name)}: (.+)$", text, re.M)
        if not m:
            bad.append(f"{name}: no `## {name}: ...` group heading")
            continue
        if ids != _ids(m.group(1)):
            bad.append(f"{name}: row lists {ids}, heading lists {_ids(m.group(1))}")
        href = re.search(r"\]\(#([^)]*)\)", label)
        want = _slug(f"{name}: {m.group(1)}")
        if not href:
            bad.append(f"{name}: row links to no anchor")
        elif href.group(1) != want:
            bad.append(f"{name}: row links #{href.group(1)}, heading slugs to {want}")
    assert not bad, f"group membership out of step with its own heading: {bad}"


# ── #1524 — Canonicalize: what it may change, and what #48 actually writes ────

CANON_HEADER = "Canonicalize"
BUILD_HEADER = "Build the graph"
PROPOSES_TIER = "Proposes; an operator applies"
DURABLE_TIER = "Writes durable state unattended"

#: The tiers a scheduled #48 run is told to `--apply`, exactly as step 3 of
#: `skills/entity-resolution-sweep/SKILL.md` orders them (Alan's ruling on #990,
#: 2026-09-16, reaffirmed 2026-09-24). Every other merge claims a meaning and so
#: stays a human act — which is the half of the boundary this file cannot derive
#: and has to read across.
MECHANICAL_TIERS = {"CASE", "PUNCT"}


def _group_section(name: str) -> str:
    """One job group's own section, found through the matcher arch-review uses.

    Per section because #1524's defect is a claim asserted twice — once in
    §Build the graph, once in §Canonicalize, two separate review units — and true
    in neither. Checking "somewhere in the doc" would let one section's correct
    wording excuse the other's false one, which is the shape of the bug.
    """
    from workers.sources import arch_review as A
    span = A.find_section(_text(), name)
    assert span, f"architecture/autonomy-jobs.md lost its `## {name}` group heading"
    return _flat("\n".join(_text().splitlines()[span[0] - 1:span[1]]))


def test_canonicalize_says_48_applies_the_mechanical_tiers_unattended():
    """Clause 1. §Canonicalize asserted "All three run in plan mode and write
    nothing to the fact tree" and, of #48, that "it never passes `--apply`, so its
    scheduled form reports a plan and stops". Neither has been true since #990:
    step 3 of the job's own skill prompt ends the scheduled run with `--apply
    --tiers CASE,PUNCT`, and the run records through 2026-09-25 each end in an
    apply — 30 merges and 705 fact files moved, then 111, then 6, then 3 merges
    with 4 edges rewritten and 3 aliases written.

    #67 and #84 are left alone because their half is true: #67's own `--apply` was
    retired 2026-09-04 and its four 2026-09-23 proposals were all guard-downgraded
    to alias-only with 0 merges; #84 passed no `--apply` on 2026-09-25. The test
    therefore pins that they still read as proposing, so the fix cannot be
    "Canonicalize writes" either.
    """
    canon = _group_section(CANON_HEADER)
    for dead in ("never passes `--apply`",
                 "run in plan mode and write nothing",
                 "Nothing here moves fact files unattended"):
        assert dead not in canon, (
            f"§Canonicalize still carries {dead!r}. It is not a nuance but the "
            f"sentence an operator reads before deciding whether a nightly write into "
            f"kg.sqlite needs watching")
    m = re.search(
        r"#48[^.]*?\bappl(?:y|ies|ied)\b[^.]*?CASE[^.]*?"
        r"\b(unattended|nightly|every night)\b", canon, re.I)
    assert m, (
        "§Canonicalize never says, in one sentence, that #48 *applies* CASE/PUNCT "
        "*unattended*. What runs on schedule is `--apply --tiers CASE,PUNCT` with "
        "nobody watching, and both halves are the point: 'merges' without "
        "'unattended' describes an operator act")
    assert re.search(r"unattended|every night|nightly", canon, re.I) and \
        re.search(r"never\s+\w+[^.]{0,40}SUFFIX|SUFFIX[^.]{0,40}\b(?:human|person)\b"
                  r"|(?:human|person)[^.]{0,40}SUFFIX", canon, re.I), (
        "the section never marks the suffix tier a human act, so it states the apply "
        "without its bound and reads as 'Canonicalize merges whatever the judge likes'")
    # The true half, pinned so the fix cannot overshoot. The group's role row for
    # #67 also says "Proposes", so a loose `#67 … proposes` search would pass on
    # the table while the prose was rewritten; these two bind the dated facts in
    # the paragraph instead.
    assert re.search(r"#67[^.]*\bretired\b", canon, re.I), (
        "#67's plan-only status is a dated fact — its own `--apply` was retired "
        "2026-09-04 — and the paragraph that just gained #48's apply is where a "
        "reader learns the other two did not follow it")
    assert re.search(r"#84[^.]*operator act", canon, re.I), (
        "#84 writes nothing and applying is an operator act; if that has been "
        "rewritten to match #48, the fix has overshot a falsehood into a true "
        "sentence")


def test_canonicalize_names_the_authority_for_the_apply():
    """Clause 2. An unattended nightly write against the edge store has to be
    attributable on the page, not inferable: #1524's own open question is whether
    Alan retires the #990 ruling and sends #48 back to plan-only, and a reader
    cannot ask that question of a doc that never names the ruling.
    """
    canon = _group_section(CANON_HEADER)
    assert "#990" in canon, (
        "the apply is described with no authority behind it. A reader who finds "
        "an unattended `--apply` against kg.sqlite needs to know it is a decision "
        "someone made, and this item's needs-human half is precisely whether that "
        "decision still stands")
    assert re.search(r"Alan[^.]{0,60}#990", canon), (
        "`#990` is in the section but not attributed to the person who ruled: the "
        "item says the choice is Alan's, not a doc edit's, and provenance is the "
        "part that lets a later pass reopen it")
    assert re.search(r"#990[^.]{0,40}2026-09-16", canon), (
        "the ruling is undated. It is a 2026-09-16 ruling reaffirmed 2026-09-24, and "
        "an undated permission in a document whose counts all carry dates is the "
        "sentence that quietly stops being true")


def test_the_functions_paragraph_makes_the_guard_rails_the_boundary():
    """Clause 3. §The functions explained Canonicalize's strict gates by saying
    "all three of its jobs run in plan mode", and called the group "forbidden from
    writing". Both framing moves are now false, and they were the load-bearing
    half of the doc's argument for the Build-the-graph / Canonicalize split.
    """
    funcs = _functions_section()
    assert "run in plan mode" not in funcs and "forbidden from writing" not in funcs, (
        "§The functions still explains the group's gating with plan mode. The group "
        "applies nightly; the gates are what bounds it, and saying otherwise is how "
        "the split keeps getting re-justified by a reason that no longer holds")
    assert "Canonicalize carries" in funcs, "the Canonicalize bullet has been rewritten away"
    bullet = funcs.split("Canonicalize carries", 1)[1].split("Distil writes", 1)[0]
    assert "guard rails" in bullet, (
        "the bullet no longer names the rails, so the paragraph has lost the thing "
        "clause 3 asks it to credit as the boundary")
    assert re.search(r"#48.{0,120}?\bappl", bullet, re.I) and "unattended" in bullet, (
        "the paragraph does not say the scheduled run applies unattended, which is "
        "the fact that made 'plan mode' false in the first place")
    assert "#990" in bullet, "the paragraph attributes the apply to nothing"
    assert re.search(r"2026-08-22 wipe|2026-09-03 151-merge", bullet) and \
        re.search(r"(why the rails|rails are strict|boundary)", bullet, re.I), (
        "the two incidents are the reason the rails exist; the paragraph has to keep "
        "citing them as the reason the rails are strict, or it has swapped one false "
        "explanation for silence")


def test_build_the_graph_groups_by_what_each_job_writes():
    """Clause 4. §Build the graph opened "The only three jobs that write to the
    edge store", which is what made the invariant look like a property of the
    store rather than of these three jobs — and #48 writes the same store nightly.
    The grouping is kept, but on the axis that is actually true: these three
    *create* entities and edges, #48 re-points existing ones.
    """
    build = _group_section(BUILD_HEADER)
    assert "The only three jobs that write to the edge store" not in build, (
        "the sentence is back, and it is the one that let §Canonicalize's false "
        "claim read as corroborated by a second section")
    assert re.search(r"only jobs that \*{0,2}creat", build, re.I), (
        "the section no longer states what its three jobs uniquely do, so the "
        "grouping has lost its criterion instead of gaining a true one")
    assert re.search(r"#48[^.]*unattended", build, re.I), (
        "#48 is not named as an unattended writer of the store here, so a reader "
        "who comes to this section for the store's writers still misses it")
    assert re.search(r"alias", build, re.I) and re.search(r"no entity|creates no", build, re.I), (
        "the section must name both halves: that #48 writes aliases and edge "
        "rewrites, and that it creates no entity or relation — otherwise the "
        "distinction it rests on is only implied")


def test_48_is_tiered_apart_from_the_two_jobs_that_only_propose():
    """Clause 5. The tier table is the doc's answer to "what may write while
    nobody is watching", and it tiered #48 with #67 and #84 under "Proposes; an
    operator applies" — internally consistent, since every row's count equalled
    its own id list, and false all the same. That is the blind spot this file
    documents elsewhere: its checks are deliberately internal, so nothing here
    could see a row that no longer describes the fleet.
    """
    tiers = _table(TIERS_HEADER)
    assert len(tiers) == 5, (
        f"the table now has {len(tiers)} tiers; the five are the doc's own claim "
        f"(\"Five tiers, covering every job the table above names\"), and adding a "
        f"row is a decision about the taxonomy, not where #48 belongs")

    def tier_of(job: str) -> list[str]:
        return [t for t, (ids, _) in tiers.items() if job in ids]

    assert tier_of("#48") == [DURABLE_TIER], (
        f"#48 is tiered in {tier_of('#48') or 'no tier'}; it applies CASE/PUNCT "
        f"nightly, so it writes durable state unattended, and it belongs in exactly "
        f"one tier")
    for job in ("#67", "#84"):
        assert tier_of(job) == [PROPOSES_TIER], (
            f"{job} is tiered in {tier_of(job)}; its plan-only status is accurate "
            f"(#67's `--apply` was retired 2026-09-04, #84 passed none) and moving it "
            f"is the opposite error to the one #1524 fixes")
    for tier in (DURABLE_TIER, PROPOSES_TIER):
        ids, n = tiers[tier]
        assert n is not None and int(n) == len(ids), (
            f"'| {tier} |' counts {n} for {len(ids)} ids — the row this change "
            f"edited is the row whose count must have moved with it")
    grouped = {i for ids, _ in _table(FUNCTIONS_HEADER).values() for i in ids}
    tiered = [i for ids, _ in tiers.values() for i in ids]
    assert len(tiered) == len(set(tiered)) and set(tiered) == grouped, (
        "moving #48 between tiers must not change which jobs the table covers: "
        f"{sorted(set(grouped) ^ set(tiered))}")


def test_the_sweep_skill_and_the_doc_agree_on_which_tiers_apply():
    """The process boundary the defect sits on. §Canonicalize's claim is about
    what the job is *instructed* to do, and that instruction lives in the vault:
    `skills/entity-resolution-sweep/SKILL.md` is loaded as the prompt, and this
    document itself (§The skill is the job) says a vault edit takes effect on the
    next run with no deploy and no gate. So the doc can be made true here and
    falsified from the vault tomorrow, by a job that cannot see this file.

    Read across the boundary rather than around it, for the reason
    `board_presence.py` gives for the board: a skip when the vault is absent is a
    green that certifies nothing, and the vault is on every box that runs this
    suite.
    """
    import board_presence

    skill = board_presence.vault_root() / "skills" / "entity-resolution-sweep" / "SKILL.md"
    assert skill.is_file(), (
        f"{skill} is unreadable, and the claim pinned here — that §Canonicalize "
        f"describes the tiers #48 is told to apply — is a claim about that file")
    raw = skill.read_text()
    # Line by line, deliberately: `--apply` and `--tiers` sit on the same line
    # whenever the instruction is an instruction, and a match allowed to cross a
    # line break would pair a bare `--apply` with the next command's `--tiers` and
    # read an order that the skill never gave.
    ordered = {t for ln in raw.splitlines() if "--apply" in ln and "--tiers" in ln
               for m in [re.search(r"--tiers\s+([A-Z_,]+)", ln)] if m
               for t in m.group(1).split(",")}
    assert ordered == MECHANICAL_TIERS, (
        f"the skill orders `--apply --tiers {sorted(ordered)}` and this file records "
        f"{sorted(MECHANICAL_TIERS)}. If the ruling changed, the doc and this constant "
        f"change with it; if it did not, the skill did and that is the bigger question")
    text = _flat(raw)
    # Tight on purpose: the skill's own prose elsewhere says suffix clusters get
    # "surfaced for human" review, and a wide `SUFFIX … human` window matches that
    # and reports a human-only *apply* that is not stated there.
    assert re.search(r"never\s+(?:pass|apply)[^.]{0,40}SUFFIX"
                     r"|SUFFIX[^.]{0,40}\b(?:human|operator)\b", text, re.I), (
        "the skill no longer says a suffix apply is a human act or never happens on "
        "schedule. That exclusion is the half of §Canonicalize's sentence this test "
        "can re-derive and the doc cannot, and it is the bound the #990 ruling stops "
        "at")
    canon = _group_section(CANON_HEADER)
    for tier in sorted(MECHANICAL_TIERS):
        assert tier in canon, (
            f"the skill applies {tier} unattended and §Canonicalize never names it: "
            f"a section describing a write by its category is describing a write "
            f"nobody can bound")
    assert re.search(r"SUFFIX", canon), (
        "§Canonicalize never names the tier that stays a human act, so the reader "
        "cannot tell an approved-and-waiting merge from one that will never happen")
    assert "#48" not in _table(TIERS_HEADER)[PROPOSES_TIER][0], (
        "the tier table has #48 back under 'Proposes; an operator applies' while the "
        "skill still orders a scheduled apply — the pairing that made the doc false, "
        "and now red on the skill's side of the boundary too")


def test_the_sweep_apply_row_bounds_the_transaction_and_names_the_resumable_half():
    """#1558: §Canonicalize told the reader #48's apply was "one transaction per
    run", which reads as though the whole apply were bounded when only the store
    half is — the fact files move after the commit, and until #1558 nothing on
    disk said which of them had moved, so a kill there left a half-merge that
    neither a re-run nor `revert-suffix-merges.py` could finish.

    Both halves of the real bound are graded, on both sides of the vault boundary:
    one store transaction, then a file-move half that is resumable, naming
    `--resume`. Reading the skill as well as the row is not decoration — the skill
    is the prompt the job runs from, so a row fixed here and a skill left silent is
    a claim the next run can make false without this repo changing.
    """
    import board_presence

    row = next((ln for ln in _text().splitlines() if ln.lstrip().startswith("| #48 |")), None)
    assert row is not None, "there is no #48 row in the Canonicalize table any more"
    assert "one transaction per run" not in row.lower(), (
        "the row still claims the whole apply is one transaction. It is not: only the "
        "aliases and the edge rewrites are in the store, and the fact files move after "
        "that commit")
    flat = _flat(row)
    assert re.search(r"one store transaction", flat, re.I), (
        f"the row never names what IS bounded: {row}")
    assert "--resume" in flat and re.search(r"resum", flat, re.I), (
        "the row states no recovery for the half it now admits is outside the "
        "transaction, so a reader with a half-finished merge has nowhere to go")
    assert re.search(r"dir_operations?", flat), (
        "the row does not say WHAT the resume replays, which is the only reason a "
        "resume cannot simply be another --apply")

    skill = board_presence.vault_root() / "skills" / "entity-resolution-sweep" / "SKILL.md"
    assert skill.is_file(), f"{skill} is unreadable, and the bound pinned here is about that file"
    skill_flat = _flat(skill.read_text())
    assert re.search(r"ONE store transaction|one store transaction", skill_flat, re.I) \
        and re.search(r"transaction[^.]{0,80}(outside|resum)", skill_flat, re.I), (
        "the skill still describes the apply as one transaction with no word about the "
        "half that runs after it")
    assert "--resume" in skill_flat, (
        "the skill — the prompt the job actually runs from — names no way to finish a "
        "killed apply, so the operator improvises a re-run and loses the edge trail")


#: ── #1566: what §Queue the work credits its three jobs with ──────────────────
#
#: The doc's own §Queue the work opened by crediting the group with archiving —
#: "what gets researched, what reaches `up_next` on the kanban at
#: `~/obsidian/backlog/`, **what gets archived**" — and its #77 row spelled that
#: out as the job's role: "Archive stale and done tasks, clear draft clutter,
#: reprioritize what remains". The skill #77 binds forbids exactly that ("never
#: archives, edits, or deletes tasks"; "Do not touch any files. Report only."), so
#: the function named a doer and had none. The consequence was measured on the
#: board, not on the page: two weekly runs (2026-09-08, 2026-09-15) each used
#: their report to rediscover that nobody retires the closed items, and a
#: report-only job cannot file the finding it has found. #1566 is now the number
#: that holds the decision, in the doc and in the skill both.
#:
#: These four nodes read across the same boundary the sweep tests above do — the
#: doc says what a job is, the vault skill is what makes it so — and they keep the
#: agreement in both directions: the row may not exceed the skill, and the skill's
#: owner line may not go missing from the side the doc points at.
QUEUE_HEADER = "Queue the work"
QUEUE_TABLE = "| ID | Freq | Role |"
HYGIENE_SKILL = "skills/weekly-backlog-hygiene/SKILL.md"

#: A sentence about archiving is only allowed into this section if it says the
#: archiving does *not* happen. Four words, each visibly a negation, so what is
#: being permitted stays readable rather than becoming a matcher nobody can
#: re-derive.
NEGATORS = ("no ", "not ", "nothing", "never")

#: The reports the skill's bash script actually emits, read off its `echo` lines
#: (`=== Stale drafts (not updated in 30+ days) ===` &c). The role row is allowed
#: to name these and nothing else that implies a write.
HYGIENE_REPORTS = ("status", "stale draft", "duplicate id", "duplicate title")


def _sentences(text: str) -> list[str]:
    """Prose cut into sentences, with the doc's 88-column wraps rejoined."""
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", _flat(text)) if s.strip()]


def _role_cell(header: str, job: str) -> str:
    """The Role cell of `job`'s row in the table that starts with `header`."""
    lines = _text().splitlines()
    # Every copy of the header, not `lines.index`'s first one: the doc spells
    # `| ID | Freq | Role |` identically in three sections, so a first-match lookup
    # reads a different group's table and reports `no row for #77` while the real
    # row sits unexamined two hundred lines below.
    starts = [i for i, ln in enumerate(lines) if ln.strip() == header]
    assert starts, f"architecture/autonomy-jobs.md has no `{header}` table at all"
    found = []
    for i in starts:
        for line in lines[i + 2:]:                          # header, then |---| rule
            if not line.startswith("|"):
                break
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if cells[0] == job:
                assert len(cells) == 3, (
                    f"{job}'s row under a {header!r} table has {len(cells)} cells, not "
                    f"ID/Freq/Role — the reader can no longer tell which column is the role")
                found.append(cells[2])
    assert len(found) == 1, (
        f"{job} has {len(found)} role rows in the doc's {len(starts)} ID/Freq/Role "
        f"tables. One job described twice is the double-assertion defect #1524 "
        f"pinpointed, and the test cannot tell which copy a reader believes")
    return found[0]


def _hygiene_skill() -> str:
    """#77's prompt, read from the live vault — the surface that makes the doc true.

    Read rather than skipped when absent, for the reason `board_presence.py` gives
    for the board: a green that certifies nothing is worse than a red, and the
    vault is on every box that runs this suite.
    """
    import board_presence

    path = board_presence.vault_root() / Path(HYGIENE_SKILL)
    assert path.is_file(), (
        f"{path} is unreadable, and clauses 2 and 4 pinned here are claims about "
        f"that file, not about this one")
    return path.read_text()


def test_queue_the_work_credits_no_job_with_archiving_backlog_items():
    """Clause 1. §Queue the work said the group decides "what gets archived" and
    §Measure repeated it ("#65, #35 and #77 all direct future effort — what gets
    researched, what reaches `up_next`, what gets archived"). No job in the fleet
    retires a closed backlog item: `sweep_autonomy_runs`
    (`scripts/groundskeeper/retention-sweep.py:368`) prunes logs, sessions and run
    records; `app/backlog_move.py` records a status move without touching a path;
    and the only writer that removes a backlog file is `backlog_task_delete`
    (`app/routers/backlog.py:754`), which deletes rather than archives and is
    wired to no job. So the phrase is not a shorthand for something true.
    """
    section = _group_section(QUEUE_HEADER)
    flat = _flat(section)
    assert "what gets archived" not in flat, (
        "§Queue the work is back to crediting the group with archiving. The clause "
        "this replaces is #1566's whole premise, and the phrase appears in two "
        "sections, so fix §Measure too")
    assert "what gets archived" not in _text(), (
        "the false group claim survives somewhere else in the doc; it is one claim, "
        "stated twice, and #1566 removes both")
    for sentence in _sentences(section):
        if "archiv" not in sentence.lower():
            continue
        assert any(n in sentence.lower() for n in NEGATORS), (
            f"an unnegated archiving sentence is back in §Queue the work: "
            f"{sentence!r}. Every such sentence here has to say the archiving does "
            f"not happen, because no job performs it")
    # The positive half of the clause: the row now states the job's real work.
    row = _role_cell(QUEUE_TABLE, "#77")
    assert "report-only" in row.lower(), (
        "the #77 role row no longer says what the job is: a report-only census")
    for report in HYGIENE_REPORTS:
        assert report in row.lower(), (
            f"the #77 row no longer names {report!r}, one of the four reports the "
            f"job's own script emits — the row is describing a job nobody runs")


def test_the_77_role_row_agrees_with_the_skill_it_binds():
    """Clause 2, across the process boundary the defect sits on. §Queue the work's
    #77 row promised "Archive stale and done tasks, clear draft clutter,
    reprioritize what remains" while `skills/weekly-backlog-hygiene/SKILL.md` —
    loaded whole as the run's prompt — forbids archiving, editing and deleting, and
    closes with "Do not touch any files. Report only." A doc row and a prompt may
    not disagree about what a job is: the row is what a reader believes, the prompt
    is what the run does, and the gap between them is where two weekly runs lost
    their reports.
    """
    skill_flat = _flat(_hygiene_skill())
    # What the skill forbids, taken from the skill rather than typed here, so the
    # row is checked against the prohibition rather than against this test's memory.
    m = re.search(r"never\s+([a-z, ]+?)\s+tasks", skill_flat, re.I)
    assert m, (
        f"{HYGIENE_SKILL} no longer states its forbidden verbs as "
        f"'never <verbs> tasks'; this test reads the list from that sentence and "
        f"refuses to guess it")
    forbidden = [v.strip(" .") for v in re.split(r",|\bor\b", m.group(1)) if v.strip(" .")]
    assert forbidden, (
        f"no verbs parsed out of {HYGIENE_SKILL}'s own 'never … tasks' clause, so "
        f"there is nothing to check the #77 row against")
    row = _role_cell(QUEUE_TABLE, "#77").lower()
    for verb in forbidden:
        stem = verb.rstrip("s").replace("delete", "delet").replace("modif", "modif")
        assert re.search(rf"{stem}\w* nothing", row) or "touches no file" in row, (
            f"the skill forbids {verb!r} and the #77 row neither negates it nor "
            f"carries the blanket 'Touches no file'. The row is one edit away from "
            f"the claim that made this item")
    assert "files nothing" in row, (
        "the row dropped the filing prohibition. #77 does not file the finding it "
        "finds either — that is the half #1566 is about, and the run of 2026-09-15 "
        "declined to file precisely because of it")
    assert re.search(r"[Dd]o not touch any files", skill_flat), (
        f"{HYGIENE_SKILL} no longer says a run may touch no file, which is the "
        f"sentence 'Touches no file' in the row is answering")
    for report in HYGIENE_REPORTS:
        assert report in skill_flat.lower(), (
            f"the row still promises {report!r}, which the script stopped emitting")


def test_queue_the_work_names_an_owner_for_the_closed_pile():
    """Clause 3. The finding outlives the false claim if nothing replaces it: with
    the archiving sentence deleted and no owner named, §Queue the work leaves a
    reader holding an unowned TODO, which is the state that produced #1566 in the
    first place. The section now states the absence plainly and names the item that
    holds the decision, and this node pins both halves plus the citations the
    paragraph leans on, so a paragraph cannot stay green while its own references
    rot.
    """
    flat = _flat(_group_section(QUEUE_HEADER))
    assert re.search(r"\bno job retires a closed item off the board\b", flat, re.I), (
        "§Queue the work no longer says plainly that retiring a closed item is "
        "performed by no job. Deleting the false archiving sentence without stating "
        "this is what leaves the TODO unowned")
    assert re.search(r"backlog #1566", flat), (
        "the closed pile has no named owner in the section a reader finds it in. "
        "#1566 is where the archive-or-accept decision lives; name it")
    assert re.search(r"#1566[^.]{0,200}\bdecision\b", flat, re.I), (
        "#1566 is named but not as the decision's home, which is the difference "
        "between an owner and a cross-reference")
    # The paragraph's own evidence, re-checked rather than trusted.
    root = ROOT
    router = (root / "app" / "routers" / "backlog.py").read_text()
    assert "async def backlog_task_delete" in router, (
        "app/routers/backlog.py no longer defines backlog_task_delete, the one "
        "writer that removes a backlog file — the paragraph cites it as deleting "
        "rather than archiving")
    assert "archiv" not in (root / "app" / "backlog_move.py").read_text().lower(), (
        "app/backlog_move.py gained an archiving route, and §Queue the work's "
        "'no job retires a closed item' needs to be re-read against it")
    page = (root / "web" / "src" / "components" / "pages" / "BacklogPage.tsx").read_text()
    m_win = re.search(r"const DONE_WINDOW_DAYS = (\d+)", page)
    assert m_win, (
        "BacklogPage.tsx no longer defines DONE_WINDOW_DAYS, the 7-day window the "
        "paragraph cites as the reason nothing downstream feels the pile")
    assert m_win.group(1) == "7", (
        f"the board's done-window is {m_win.group(1)} days, not the 7 the paragraph "
        f"cites — it still reads as a hiding window, so update the number")


def test_the_hygiene_skill_points_the_closed_pile_at_its_owner():
    """Clause 4 as #1566 filed it, re-pinned by #3409 for what the ruling now is. #77
    is report-only three times over, so it cannot file the closed pile or land it; the
    only durable instruction it carries is this skill, and until it named an owner every
    run re-reported the pile as a fresh finding (2026-09-08, 2026-09-15). Naming an
    owner was right; naming one whose decision was already made and framing that
    decision as open was not. #1566 is `status: done`, its activity log records the
    owed-human sweep of 2026-09-27 ruling (delegated by Alan) `Accept the pile, no
    archive`, and its `owed_settled` carries `outcome: ruling` at 2026-10-04T20:58:20
    with settled re-checks on 2026-10-04 and 2026-10-20. The consequence the old line
    produced is worse than a wasted report: the newest run, `run_77_20261020_151925.md`
    :96-98, obeyed it and told its reader `the decision is still unmade`. An
    instruction to present a recorded ruling as pending makes the run deny the ruling.
    """
    skill = _hygiene_skill()
    flat = _flat(skill)
    assert "#1566" in flat, (
        f"{HYGIENE_SKILL} names no owner for the closed pile, so a run reports it as "
        f"a new unowned finding again — the loop #1566 exists to close")
    owner = [s for s in _sentences(flat) if "#1566" in s and "owner" in s.lower()]
    assert owner, (
        "#1566 is mentioned in the skill but never as the owner of the finding; a "
        "bare cross-reference does not tell a run what to write in its report")
    assert re.search(r"cite\s+\*{0,2}owner #1566\*{0,2}[^.]{0,160}instead of reporting",
                     flat, re.I), (
        "the skill no longer instructs the run to cite owner #1566 in place of "
        "re-listing the pile. Naming the item is decoration; the instruction is the "
        "fix")
    assert "what gets archived" not in flat and "Archive stale" not in flat, (
        "the skill has taken on the archiving role the doc just gave up. It is "
        "report-only; the owner it names is #1566, not itself")
    # #3409 clause 1: the decision, stated as decided, with where it is recorded.
    assert re.search(r"accept the pile[^.]{0,120}no archive", flat, re.I), (
        "the skill stopped stating what was decided. The ruling is `Accept the pile, "
        "no archive` (owed-human sweep 2026-09-27, delegated by Alan); a run told only "
        "that something owns the pile re-opens the question")
    assert re.search(r"owed_settled", flat) and "2026-09-27" in flat, (
        "the skill states a ruling with nowhere to check it. Name #1566's "
        "`owed_settled` front matter and the 2026-09-27 ruling it records, so a reader "
        "can re-derive the claim instead of trusting the skill")
    for open_question in ("whether to archive", "exists to hold"):
        assert open_question not in flat, (
            f"{open_question!r} is back in #77's prompt. Both phrase the closed pile as "
            f"a question still owed, and #1566 answered it on 2026-09-27 — the run of "
            f"2026-10-20 read that framing and reported the ruling as unmade")
    # #3409 clause 3: reversal is gated on code, so no run sends the pile to a person.
    assert re.search(r"no job (in the fleet )?moves? board files", flat, re.I), (
        "the skill no longer says plainly that no job moves board files. That is why "
        "reversing the ruling is a code change and not a filing")
    assert re.search(r"non-recursive glob", flat, re.I), (
        "the skill dropped the prerequisite for archiving: the board's readers are "
        "non-recursive globs, which is the measured reason a bulk `git mv` was refused")


def test_queue_the_work_no_longer_calls_the_hygiene_skill_stale_about_the_closed_pile():
    """#3409 clause 4. §Queue the work was corrected first and, being right about the
    ruling, went on to flag the lagging surface: `skills/weekly-backlog-hygiene/SKILL.md,
    the prompt #77 runs, still words its owner line that way.` That sentence was true
    only while the skill was stale, and this suite could not see it go false — the node
    reading the skill checked the owner line, never the doc's claim about it. So a
    correct doc shipped a standing false claim about the vault, dated to 2026-10-26. Pin
    the absence, and re-pin the ruling paragraph the section leans on: it is what the
    skill's line now agrees with, and the negator node above keeps its `no archive`
    explicit.
    """
    flat = _flat(_group_section(QUEUE_HEADER))
    assert "still words its owner line" not in flat, (
        "§Queue the work is calling the hygiene skill stale again. Re-read "
        f"{HYGIENE_SKILL} before keeping the sentence: if the skill states the ruling, "
        f"the claim is a false report about a live vault file")
    assert not re.search(r"\bskill\b[^.]{0,140}\bstill\b", flat, re.I), (
        "a `skill … still …` sentence is back in §Queue the work. Any sentence here "
        "about the skill must state what it says now, not what it used to say — that "
        "past-tense shape is exactly how the stale claim survived a month")
    assert re.search(r"closed question, not an owned one", flat, re.I), (
        "the section stopped saying the pile's fate is a closed question rather than an "
        "unowned one, which is the distinction #1566's ruling turns on")
    assert re.search(r"2026-09-27[^.]{0,200}no archive", flat, re.I), (
        "the ruling paragraph no longer ties the 2026-09-27 delegated ruling to its "
        "content, `no archive`. A date without a decision is the cross-reference that "
        "produced #3409")


# ── #3420: what §Queue the work says #65's proposals are missing ────────────
#
# The section's verdict on how #65 is measured ended "… never attributed to the
# night that made them", and that clause is false as written. `topics.proposed_by`
# and `topics.proposed_at` sit in the registry's own `_SCHEMA` and are original to
# the commit that minted the registry (1766c487, "research: a registry, because a
# checklist cannot hold an outcome"); `propose()` takes `proposed_by` and inserts
# both, and the MCP tool stamps it from the session bound to the run. The registry
# held 140 topics on 2026-10-26 with 140 non-null `proposed_by` and 140 non-null
# `proposed_at`, and `group by substr(proposed_at, 1, 10)` prints the night cohorts
# straight out of it.
#
# What the sentence got right is its first half — there is no join, because the
# registry writes no ledger event and `scripts/automod/board_decisions.py` reads the
# board's ledger alone — and what it should have named is the absence of a SURFACED
# cohort: `ResearchStore.stats()` answers with the pool as it stands (`by_status`,
# saturation, and a `done_today` counted over `finished_at`) and never groups on
# either column, so no per-night proposal figure reaches any report. The two
# statements are not interchangeable, and the two halves of that nuance are what
# this node keeps apart: "no surfaced per-night cohort exists" is true, "the
# proposals are unattributed" is not.
#
# The reason to pin the wording rather than fix it again: `4b9f8977` (2026-10-26)
# wrote the false sentence and, in the same landing, filed #3411 on the columns'
# existence — which autotriage closed `stale` minutes later on exactly this
# evidence. The item was retracted; the sentence was not, and #3412 was generated
# from it four days later. A retracted premise kept producing work because the doc,
# not the item, is what the next reviewer reads.

#: The refuted sentence, kept verbatim so the matcher below is visibly built to
#: catch the thing it was written for, and so a later reader can see what passed as
#: the section's verdict.
QUEUE_FALSE_ATTRIBUTION = (
    "#65 has no such join — its proposals are counted only as registry state "
    "(`research_stats`' `by_status`), never attributed to the night that made them.")

#: Words that make an attribution-absence sentence a claim about the surfaced
#: rollup rather than about the data. Spelled out, not a regex nobody can
#: re-derive — the same reason `NEGATORS` above is four words.
_ATTRIBUTION_QUALIFIERS = ("surfaced", "surface", "rollup", "roll-up", "cohort")


def _says_attribution_absent(sentence: str) -> bool:
    """True of a sentence that says something is NOT attributed.

    Deliberately coarse — `attribut*` plus any of `NEGATORS` — because its job is
    to make every attribution claim in the section pass the qualification test
    below, the way the `archiv*` sweep makes every archiving claim state its
    negation. It is a trigger, not a verdict.
    """
    low = sentence.lower()
    return "attribut" in low and any(n in low for n in NEGATORS)


def _names_the_surfaced_rollup(sentence: str) -> bool:
    """True when the sentence's absence is about a report, not about the row."""
    low = sentence.lower()
    return any(q in low for q in _ATTRIBUTION_QUALIFIERS)


def test_queue_the_work_calls_the_missing_rollup_unsurfaced_not_unattributed():
    """#3420 clauses 1-4, in one node because the two halves are one distinction.

    Clause 1: an unnegated attribution-absence sentence may not stand in §Queue the
    work. Clause 2: the section must still state the real gap in the negative — a
    sentence saying no surfaced per-night cohort/rollup exists — because deleting
    the false claim and naming nothing is how this section acquired its next false
    claim. Clause 3: the replacement sentence names the columns that DO carry the
    attribution, `proposed_by` and `proposed_at`, so a reader can go and look.
    Clause 4: this node re-checks its own premise against `app/research_store.py`
    rather than trusting the doc, so the day those columns leave the `topics` schema
    the doc's defence of them goes red with them.
    """
    # The matcher first, against the sentence that motivated it and its true form.
    assert _says_attribution_absent(QUEUE_FALSE_ATTRIBUTION), (
        "the trigger no longer fires on the refuted sentence, so every loop below "
        "is checking nothing: " + QUEUE_FALSE_ATTRIBUTION)
    assert not _names_the_surfaced_rollup(QUEUE_FALSE_ATTRIBUTION), (
        "the refuted sentence now reads as a claim about a report, which is the "
        "distinction this node exists to hold: " + QUEUE_FALSE_ATTRIBUTION)
    # Positive control: the same absence, scoped to the surfaced cohort, is what a
    # true sentence here looks like — negated, and naming the rollup as the thing
    # that is missing. If this fails, the rule forbids the fix it was written for.
    control = ("no per-night cohort of its proposals is surfaced anywhere, though "
               "the row attributes the night it was proposed on")
    assert _says_attribution_absent(control) and _names_the_surfaced_rollup(control), (
        f"the positive control was rejected, so the rule cannot tell a surfaced-rollup "
        f"sentence from a false one: {control!r}")

    section = _group_section(QUEUE_HEADER)
    for sentence in _sentences(section):
        if not _says_attribution_absent(sentence):
            continue
        assert _names_the_surfaced_rollup(sentence), (
            f"an unqualified attribution-absence sentence is back in §Queue the "
            f"work: {sentence!r}. The registry has attributed every proposal to a "
            f"proposer and a night since 1766c487, so the only true absence here is "
            f"of a SURFACED cohort/rollup — say that, or drop the sentence. This is "
            f"the wording #3411 was closed `stale` over and #3412 was filed from.")

    # Clause 2: the gap, stated as a gap. One sentence must carry the negator, the
    # surfacing word and the thing that is not surfaced.
    gap = [s for s in _sentences(section)
           if "surfaced" in s.lower()
           and any(w in s.lower() for w in ("cohort", "rollup", "roll-up"))
           and any(n in s.lower() for n in NEGATORS)]
    assert gap, (
        "§Queue the work no longer states the real gap — that no surfaced per-night "
        "cohort or rollup of #65's proposals exists. The false claim has been "
        "deleted; nothing has replaced it, and the next arch review will fill the "
        "hole with 'unmeasurable' again, which is the loop #3411/#3412 came from.")

    # Clause 3: the reader is told where the attribution actually lives.
    for col in ("proposed_by", "proposed_at"):
        assert col in section, (
            f"the section defends an attribution without naming `{col}`, the column "
            f"that carries it — the claim is then the reader's to re-derive, which is "
            f"what produced the sentence this node refuses")

    # Clause 4: the premise, re-checked against the code rather than the doc.
    store = (ROOT / "app" / "research_store.py").read_text()
    schema = re.search(r"_SCHEMA = \"\"\"(.*?)\"\"\"", store, re.S)
    assert schema, (
        "app/research_store.py no longer spells `_SCHEMA` as one triple-quoted block, "
        "so this node has no schema to re-check the section's claim against")
    topics = re.search(r"CREATE TABLE IF NOT EXISTS topics \(.*?\n\);",
                       schema.group(1), re.S)
    assert topics, (
        "the `topics` table is no longer created inside `_SCHEMA`; the section cites "
        "its columns and this node has to follow the table, not just the file")
    for col in ("proposed_by", "proposed_at"):
        assert col in topics.group(0), (
            f"`{col}` has left the `topics` schema, and §Queue the work still tells a "
            f"reader the registry records it — the section's sentence and this node "
            f"have to go red together, not one alone")
    assert "def propose(" in store and "proposed_by" in store.split("def propose(", 1)[1], (
        "`propose()` no longer takes or writes `proposed_by`, so the columns are "
        "declared and never populated — the section's 'the row has carried both "
        "halves of it' would be a schema-only claim")
    assert "done_today" in store, (
        "the registry stopped reporting `done_today`, the one per-day figure "
        "`research_stats` does surface; the section names it precisely so a reader "
        "does not conclude no per-day number exists anywhere")


# ── #1568: what #35's eight-to-twelve actually is ───────────────────────────
#
# One status, two owners, and one number that described neither of them. `up_next`
# is the target of #35's promotions and, via `IMPLEMENT_POOL_STATUS` in
# `scripts/automod/backlog.py`, the self-modification loop's take-list. The job
# table handed a reader "target queue size 8–12" for both, while the loop bounds the
# same status at `max(IMPLEMENT_POOL_FLOOR, items landed in the trailing 7 days)` —
# `bound` 268 against `floor` 20, `ready` 0, measured 2026-09-27 — and counts a
# different set entirely: `ready_confirmed`, which additionally requires the item's
# latest ledger `confirmed` verdict to carry acceptance. A triage promotion writes a
# front-matter status and an `activity` line and no verdict, so it is never in that
# count at all, and neither number can validate the other.
#
# The boundary the defect actually sat on is not this file. The prompt a #35 run is
# served is `skills/backlog-triage/SKILL.md` plus that task's front-matter
# `description:` and nothing else (`app/autonomy.py::_build_task_prompt`), so a
# relabel that stopped in the repo doc would have changed what nobody executes and
# left the phrasing in front of the worker. Read across it, for the reason
# `board_presence.py` gives: the vault is on every box that runs this suite, so a
# missing vault is an assertion failure here, never a skip.

TRIAGE_CARRIERS = ("queue size", "8–12", "8-12")   # en dash and hyphen both


def _triage_skill() -> str:
    """The live triage skill, which is the job's prompt."""
    import board_presence

    path = board_presence.vault_root() / "skills" / "backlog-triage" / "SKILL.md"
    assert path.is_file(), (
        f"{path} is unreadable, and #35's instructions ARE that file — §Queue the "
        f"work's row for it is prose about it, not the job")
    return path.read_text()


def _task_35_front_matter() -> dict:
    """Task #35's parsed front matter, from the live vault."""
    import board_presence
    import yaml

    root = board_presence.vault_root() / "autonomy"
    files = sorted(root.glob("35-*.md"))
    assert len(files) == 1, (
        f"expected exactly one `autonomy/35-*.md` under {root}, found "
        f"{[f.name for f in files]} — with two, which one the engine loads is "
        f"undefined and this file cannot say which is being pinned")
    parsed = yaml.safe_load(files[0].read_text().split("---", 2)[1])
    assert isinstance(parsed, dict) and parsed.get("id") == 35, (
        f"{files[0]} does not parse to the task with id 35")
    return parsed


def test_the_triage_skill_labels_its_budget_as_attention_not_queue_size():
    """Clause 1. The number survives; what it is called does not.

    "Ideal `up_next` queue size: 8–12 items" made a review budget read as a fleet
    queue bound, in the one file that both the worker and §Queue the work describe.
    Step 2 now holds the pass to a human attention budget of eight to twelve
    promoted items and says so in those words, and the phrase "queue size" is gone
    from the file. The guard the relabel could have been used to gut — "Never
    promote more than 5 items per run" — is asserted as the floor it stays at: an
    attention budget of twelve was never a licence to promote twelve in one run.
    """
    skill = _triage_skill()
    stale = [c for c in TRIAGE_CARRIERS if c in skill]
    assert stale == [], (
        f"{stale} is back in skills/backlog-triage/SKILL.md. The cap this pass "
        f"applies is a human attention budget for untriaged promotions; the loop's "
        f"own limit is implement_pool.bound, and the skill's job is to point at it")
    assert "attention budget" in skill, (
        "the surviving cap is unlabelled again, which is the whole of #1568")
    assert "Never promote more than 5 items per run (keep queue manageable)" in skill, (
        "the per-run promotion guard went missing in the relabel. Twelve is what a "
        "person can review afterwards; five is what one run may write")


def test_the_triage_skill_points_the_run_at_the_bound_the_loop_derives():
    """Clause 2. The limit it must not chase, with the command that reads it.

    Step 2 names `board_health`'s `implement_pool.bound` / `.ready` and the bound's
    derivation, because "do not chase it" is only executable by a run that can look
    at it. So the command is not decoration: this node checks the names the skill
    tells the run to read are real names in the dict that call returns, and pins the
    constant the skill quotes (`IMPLEMENT_POOL_FLOOR = 20`) against the module that
    defines it. The bound is landing-rate driven, so it is not asserted as a value —
    on 2026-09-27 it read 268 with `ready` at 0, which is the point: with a floor of
    20 and 267 items landed in the trailing week, nothing about the derived side
    binds today, and a promotion pass reading it as a target would be promoting
    toward a number it cannot influence.
    """
    from scripts.automod import backlog as B
    from scripts.automod import state as S

    skill = _flat(_triage_skill())
    for token in ("board_health", "implement_pool", ".bound", ".ready"):
        assert token in skill, (
            f"Step 2 no longer names `{token}`, so the run has no way to read the "
            f"bound this file tells it not to chase")
    assert "IMPLEMENT_POOL_FLOOR" in skill and "trailing 7 days" in skill, (
        "the skill stopped stating how the bound is derived, and a reader is left "
        "with a large number sitting unexplained next to eight to twelve")
    assert B.IMPLEMENT_POOL_FLOOR == 20, (
        f"IMPLEMENT_POOL_FLOOR is {B.IMPLEMENT_POOL_FLOOR} in the code while the "
        f"skill still quotes 20 — the constant moved, and prose quoting a constant "
        f"has to move with it")
    assert "would be wrong" in skill, (
        "the skill lost the sentence saying promoting toward `bound` is wrong. "
        "Naming a large derived ceiling beside a small attention budget without that "
        "caveat is an invitation, which is how #1568's option A reads")

    pool = B.board_health(S.LEDGER_PATH).get("implement_pool")
    assert isinstance(pool, dict) and {"bound", "ready", "floor"} <= set(pool), (
        f"board_health()['implement_pool'] is {pool!r}, and every #35 run is told to "
        f"read `bound` and `ready` out of exactly that")
    assert pool["bound"] >= pool["floor"] == B.IMPLEMENT_POOL_FLOOR, (
        f"implement_pool reads {pool!r}: the bound no longer sits at or above the "
        f"floor the skill quotes, so implement_pool_bound's max() is not what the "
        f"prose says it is")


def test_the_triage_skill_names_the_denominator_the_loop_actually_counts():
    """Clause 3. Same status, different quantity, said out loud.

    `implement_pool_full` reports `ready` as `len(ready_confirmed(...))` — items
    that are `status == up_next` AND carry a ledger `confirmed` verdict with
    acceptance, minus grouped members, human-only items, spent attempts and rounds
    the loop is already gating or landing. #35's promotions write a status and an
    `activity` line and no verdict, so they never enter that set. Which means
    `ready: 0` is not a licence to promote toward `bound`, and a skill that does not
    say so out loud will be read as if it were.
    """
    from scripts.automod import backlog as B
    from scripts.automod import state as S

    skill = _flat(_triage_skill())
    assert "ready_confirmed" in skill, (
        "the skill stopped naming the set the loop's gate counts, which is the only "
        "reason the two numbers can never be reconciled by size alone")
    line = next((ln for ln in _triage_skill().splitlines() if "ready_confirmed" in ln), "")
    assert "verdict" in line and "acceptance" in line, (
        f"the `ready_confirmed` line is now {line!r} — naming the function without "
        f"the verdict-and-acceptance requirement is exactly how a reader concludes "
        f"raw `up_next` is what fills the pool")
    assert "invisible" in skill, (
        "the skill lost the statement that a triage promotion is invisible to the "
        "loop's gate. The asymmetry is the finding, not a footnote to it")

    gate = B.implement_pool_full(S.LEDGER_PATH)
    assert {"full", "ready", "bound", "floor"} <= set(gate), (
        f"implement_pool_full returns {sorted(gate)}; the skill's sentence describes "
        f"a gate whose report no longer has these keys")
    assert gate["ready"] == len(B.ready_confirmed(S.LEDGER_PATH)), (
        "`implement_pool_full.ready` is no longer `len(ready_confirmed(...))`, so "
        "what the skill tells the run about the denominator and what the gate counts "
        "have come apart — which is the defect #1568 was filed on")
    raw = B.board_health(S.LEDGER_PATH)["up_next"]["total"]
    assert gate["ready"] <= raw, (
        f"ready_confirmed reports {gate['ready']} while raw `up_next` holds {raw}. "
        f"The confirmed set is a subset of the status set by definition; if it ever "
        f"exceeds it, the two are no longer the same status and the skill's "
        f"explanation of the difference is false")


def test_the_prompt_task_35_is_served_names_no_queue_size_target():
    """Clause 4, across the seam that carries the number to the model.

    `_build_task_prompt` renders the skill plus the task's front-matter
    `description:` and nothing else, and that description used to read "Target queue
    size: 8-12 items" — a second carrier that reached every run independently of the
    skill, which is why editing the skill alone would not have closed this. So
    assert against the rendered prompt, not the file: the thing that has to be free
    of the phrasing is what the worker actually reads.
    """
    from app.autonomy import _build_task_prompt

    task = _task_35_front_matter()
    desc = str(task.get("description", "")).strip()
    assert desc, "task #35's `description:` is empty"
    stale = [c for c in TRIAGE_CARRIERS if c in desc]
    assert stale == [], (
        f"{stale} is back in #35's `description:`, which is rendered to the worker "
        f"beside the skill whether or not the skill still says it")
    assert "attention budget" in desc, (
        "the description no longer says what the budget it defers to is")

    prompt = _build_task_prompt(task, _triage_skill())
    assert "Task description:" in prompt, (
        "_build_task_prompt stopped rendering the description, so this node and the "
        "clause it pins are measuring a seam that has moved")
    leaked = [c for c in TRIAGE_CARRIERS if c in prompt]
    assert leaked == [], (
        f"the prompt a #35 run is served still carries {leaked}, from a carrier "
        f"outside the skill. Find it and relabel it — the skill is not the only door")
    assert "attention budget" in prompt, (
        "neither carrier that reaches the run names the cap an attention budget, so "
        "the run cannot tell it apart from a queue bound")


def test_the_job_row_labels_the_budget_and_cross_references_the_derived_bound():
    """Clause 5, in the file a reader who never opens the vault actually reads.

    §Queue the work's row for #35 was the only place in the repo stating 8–12, and
    it stated it as the queue target — the fleet's queue policy, to anyone reading
    the job doc. It now labels the cap a human attention budget and points at
    `implement_pool_bound` for the real limit, and the cross-reference is checked to
    resolve rather than merely present: a pointer into `[[automod]]` that lands on no
    such name is the same dead end as no pointer.

    One word changed in passing on the line being rewritten: the row promoted "inbox
    items", and the vault retired `inbox` in favour of `draft` (#786 — the same
    retirement the node above §Queue cites, whose commit lives on the vault's main).
    """
    role = _role_cell("| ID | Freq | Role |", "#35")
    stale = [c for c in TRIAGE_CARRIERS if c in role]
    assert stale == [], (
        f"{stale} is back in #35's role cell. Stating the attention budget there is "
        f"fine; stating it as the queue size is the conflation #1568 exists to kill")
    assert "attention budget" in role, "the row's cap is unlabelled again"
    assert "implement_pool_bound" in role, (
        "the row stopped pointing at the loop's real depth limit")
    assert "[[automod]]" in role, (
        "the row lost the link to the document that derives the bound it cites")
    automod = (ROOT / "architecture" / "automod.md").read_text()
    assert "implement_pool_bound" in automod, (
        "the row cross-references [[automod]] for `implement_pool_bound` and that "
        "name is not in architecture/automod.md — a cross-reference to a place that "
        "does not hold the thing is how a doc starts lying again")
    assert "`draft`" in role and "inbox" not in role, (
        f"#35's row now reads {role[:70]!r}… — the vault retired `inbox` in favour of "
        f"`draft` (#786), and a job row naming a status the board cannot hold is the "
        f"doc contradicting the state machine")


# ── #1578: #76's poison step is read-only, in every channel that reaches the run ──

#: #76's prompt. The row and paragraph pinned below describe this file's steps,
#: and — as §The skill is the job says of every job — a vault edit makes them
#: false on the next run with no deploy and no gate, so the doc is read across the
#: boundary rather than around it, for the reason `board_presence.py` gives.
QUEUE_SKILL_REL = "skills/queue-health-check/SKILL.md"

#: A SQL statement that changes a `queue` row, in the shape the retired reset took
#: and the shape a reader who finds a pile of them would re-add. This is #1578's
#: own acceptance grep — `grep -nE "UPDATE queue|DELETE FROM queue"` — as a node,
#: so the grep and the test can never disagree about what counts as a write.
QUEUE_WRITE_RE = re.compile(r"\b(?:UPDATE|DELETE FROM)\s+queue\b", re.I)

#: The superseded claim as all three carriers worded it ("clears poisoned queue
#: items" in the skill's front matter, `autonomy/76-queue-health-check.md:16` and
#: `architecture/autonomy-jobs.md:797`). Narrow on purpose: it matches a statement
#: that the job *does* it, so a step is still free to say what it must not do.
POISON_CLAIM_RE = re.compile(
    r"\b(?:clears|cleared|clearing|resets?|resetting)\b[^.]{0,25}\bpoisoned\b", re.I)

#: The module that owns the transition now. Named by the skill, by the doc's
#: paragraph and by this file, so the three cannot drift into describing
#: different owners of the same write.
SWEEP_MODULE = "workers/maintenance.py"


def _queue_skill() -> str:
    """#76's prompt, read from the live vault.

    Read, never skipped when absent: `vault_root()` is env-overridable, so a skip
    on a missing vault is one `monkeypatch.setenv` away from being a green that
    certifies nothing, and the vault is on every box that runs this suite.
    """
    import board_presence

    path = board_presence.vault_root() / Path(QUEUE_SKILL_REL)
    assert path.is_file(), (
        f"{path} is unreadable, and the claims pinned here — that #76's poison step "
        f"writes nothing and names its real owner — are claims about that file")
    return path.read_text()


def _skill_step(raw: str, step: str) -> str:
    """One `## Step …` section of the skill, up to the next heading.

    Per step, not whole file, because the other steps legitimately act: Step 4
    pauses a chronically failing task through `autonomy_write_task`, which is the
    job's one remaining write and is not the queue's. A check allowed to range
    over the file would let Step 4 excuse Step 3.
    """
    m = re.search(rf"^## {re.escape(step)}[^\n]*$", raw, re.M)
    assert m, f"{QUEUE_SKILL_REL} has no `## {step}` section"
    rest = raw[m.end():]
    nxt = re.search(r"^## ", rest, re.M)
    return rest[:nxt.start()] if nxt else rest


#: §Measure's membership table, which carries a `Watches` column the other two
#: `| ID | Freq | Role |` tables in the doc do not — so #76's row is not reachable
#: with `_role_cell`, and reading the wrong table would report "no row for #76"
#: while the row that needs editing sits unexamined.
MEASURE_IDS_HEADER = "| ID | Freq | Watches | Role |"


def _measure_role_cell(job: str) -> str:
    """The Role cell of `job`'s row in §Measure's four-column table."""
    lines = _text().splitlines()
    starts = [i for i, ln in enumerate(lines) if ln.strip() == MEASURE_IDS_HEADER]
    assert starts, f"architecture/autonomy-jobs.md has no `{MEASURE_IDS_HEADER}` table"
    found = []
    for i in starts:
        for line in lines[i + 2:]:                              # header, then |---| rule
            if not line.startswith("|"):
                break
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if cells[0] == job:
                assert len(cells) == 4, (
                    f"{job}'s row under a {MEASURE_IDS_HEADER!r} table has {len(cells)} "
                    f"cells, not ID/Freq/Watches/Role — the reader can no longer tell "
                    f"which column is the role")
                found.append(cells[3])
    assert len(found) == 1, (
        f"{job} has {len(found)} rows in the doc's {len(starts)} "
        f"{MEASURE_IDS_HEADER!r} tables — described twice is the double-assertion "
        f"defect #1524 pinpointed, and 0 means the row this clause edits is gone")
    return found[0]


def _task_76_front_matter() -> dict:
    """Task #76's parsed front matter, from the live vault."""
    import board_presence
    import yaml

    root = board_presence.vault_root() / "autonomy"
    files = sorted(root.glob("76-*.md"))
    assert len(files) == 1, (
        f"expected exactly one `autonomy/76-*.md` under {root}, found "
        f"{[f.name for f in files]} — with two, which one the engine loads is "
        f"undefined and this file cannot say which is being pinned")
    parsed = yaml.safe_load(files[0].read_text().split("---", 2)[1])
    assert isinstance(parsed, dict) and parsed.get("id") == 76, (
        f"{files[0]} does not parse to the task with id 76")
    return parsed


def test_the_poison_step_of_the_skill_issues_no_write_against_the_queue():
    """Clause 1. #76 stops being the one monitor with write authority over `queue`.

    What it ran was an unfiltered, unclassified write. The pool's sweep does the
    triage in code and applies two overrides no SQL statement can express: the
    item's own revive budget (`DEFAULTS["max_revives"] = 1`,
    `workers/maintenance.py:268`) and "an equivalent item is already open" (`:270`, because
    a poisoned row has lost its `dedup_key`). And `attempts=0` did not refund what
    the item claimed it refunded — the revive counter lives in `triage_json`, which
    the write never touched — it refunded the pool's *claim* budget instead, which
    the sweep deliberately leaves nearly spent (`:298`, `attempts=max(0,
    max_attempts - 1)`, one more claim rather than a fresh budget). So the write
    handed a structural payload a full retry run and hid the fact that it had
    already failed.

    Ranged over the whole file, not just the step, because that is the surface the
    item's acceptance grep is written against: a second write in some other step
    would be the same defect with a different heading.
    """
    raw = _queue_skill()
    step3 = _skill_step(raw, "Step 3")

    assert QUEUE_WRITE_RE.findall(raw) == [], (
        f"{QUEUE_WRITE_RE.findall(raw)} is back in {QUEUE_SKILL_REL}. The sweep owns "
        f"the poisoned→queued transition; a second writer refunds a budget it did "
        f"not spend and erases the sweep's evidence")
    # Positive control: the step is still a step that reads the pile, so the
    # absence above is a rewrite and not a deletion that vacuously passes.
    assert "poisoned" in step3, "Step 3 no longer looks at the poisoned pile at all"
    assert re.search(r"\bSELECT\b", step3, re.I), (
        "Step 3 no longer queries the queue, so it reports nothing and the "
        "write-free verdict above is measuring an empty section")


def test_the_poison_step_reports_the_pile_broken_out_by_source():
    """Clause 2: the report answers "whose rows are these", which the write never did.

    The retired write carried no `source` filter, and the stopped pile is not one
    fleet's: on the live queue today (2026-09-27) `SELECT state, source, count(*)
    FROM queue WHERE state IN ('poisoned','quarantined') GROUP BY state, source`
    returns 9 rows, 8 of them `autoresearch` and 1 `scheduled-task`. A monitor of
    the autonomy fleet that reset the table was therefore stopping eight rows owned
    by something else. The read breaks both states out by source, and — the half
    that a `WHERE source=` would defeat — it is not narrowed to one source, because
    a pile already filtered to your own fleet cannot show you whose rows you were
    about to touch.
    """
    step3 = _skill_step(_queue_skill(), "Step 3")
    query = " ".join(step3.split())          # the SQL is wrapped in the skill

    for state in ("'poisoned'", "'quarantined'"):
        assert state in query, (
            f"Step 3 no longer reports {state} rows. Quarantined is the sweep's "
            f"verdict on a structural cause, and a pile report that omits it shows "
            f"only the work that has not been triaged yet")
    assert re.search(r"GROUP\s+BY[^;]*source", query, re.I), (
        "the pile is counted without breaking it out by source — the count that "
        "made the old cross-fleet write visible is the number this step exists to "
        "print")
    assert "scheduled-task" not in step3, (
        "Step 3 filters the pile to one source. Breaking out a pile you have "
        "already narrowed to your own fleet is not a cross-fleet report")


def test_the_poison_step_names_the_sweep_and_where_its_decision_is_recorded():
    """Clause 3: name the owner and its paper trail, or the next reader re-adds it.

    The skill had zero mentions of the sweep, quarantine or `maintenance` before
    #1578 (`grep -in "sweep\\|quarantin\\|maintenance"` over it exited 1), which is
    why the write survived every prior edit of this file: a reader who finds a
    pile and no owner writes it away. So the step must name `workers/maintenance.py`
    as the
    triager, must say where the decision is written — a `sweep_*.md` under
    `~/lloyd-data/autonomy-runs/queue-maintenance/`, whose escalation lines carry
    one `(source, signature)` pair per recurring cause once it hits
    `DEFAULTS["repeat_threshold"]` (3) — and must say the pile is read-only here.

    The tally is the reason this is not cosmetic: `sweep()` selects only
    `state='poisoned'`, so a row moved to `queued` by hand was never scanned again
    and its `(source, signature)` count never incremented — the one alert that
    surfaces a cause still firing after a revive was erased by the write.
    """
    step3 = _flat(_skill_step(_queue_skill(), "Step 3")).lower()

    assert SWEEP_MODULE in step3, (
        f"Step 3 no longer names {SWEEP_MODULE} as the thing that triages the pile")
    assert "sweep" in step3, "Step 3 no longer names the sweep"
    assert "autonomy-runs/queue-maintenance" in step3, (
        "Step 3 lost the path where the sweep's decision is recorded, so a reader "
        "who disagrees with a quarantine has nowhere to check it")
    assert "escalation" in step3 and "signature" in step3 and "repeat_threshold" in step3, (
        "Step 3 stopped pointing at the per-(source, signature) escalation lines "
        "that fire at repeat_threshold — the recurring-cause alert a hand write "
        "silences")
    assert "quarantin" in step3, (
        "Step 3 no longer says a structural cause is quarantined, which is the "
        "decision it must not overwrite")
    assert re.search(r"read[- ]only|do not write|never write", step3), (
        "Step 3 no longer states that it writes nothing here — the prohibition is "
        "the part a reader needs, not the explanation")


def test_the_prompt_task_76_is_served_orders_no_reset_of_the_pile():
    """Clause 4, across the seam that carries an instruction to the model.

    `_build_task_prompt` renders the skill plus the task's front-matter
    `description:` and nothing else — the file's own body says so above its
    Activity Log — and that description read "…clears poisoned queue items after
    recording why…". So the same order reached every run twice, once from a step
    and once from a field no step edit touches, and grading the skill alone would
    leave the write-commanding sentence in the one channel guaranteed to arrive.
    Hence the rendered prompt, not the file.
    """
    from app.autonomy import _build_task_prompt

    task = _task_76_front_matter()
    desc = str(task.get("description", "")).strip()
    assert desc, "task #76's `description:` is empty"
    assert POISON_CLAIM_RE.search(desc) is None, (
        f"#76's `description:` claims the pile again: {desc[:90]!r}…")
    assert "sweep" in desc.lower(), (
        "the description dropped the order without saying what owns the pile now, "
        "which leaves a run looking for the step that does it")

    prompt = _build_task_prompt(task, _queue_skill())
    assert "Task description:" in prompt, (
        "_build_task_prompt stopped rendering the description, so this node and the "
        "clause it pins are measuring a seam that has moved")
    assert QUEUE_WRITE_RE.findall(prompt) == [], (
        f"{QUEUE_WRITE_RE.findall(prompt)} survives in the prompt a #76 run is "
        f"served, from a carrier outside Step 3. Find it and relabel it — Step 3 is "
        f"not the only door")
    assert POISON_CLAIM_RE.search(prompt) is None, (
        "the prompt a #76 run is served still states that the job clears the pile")


def test_the_measure_row_and_the_measure_paragraph_both_give_the_pile_to_the_sweep():
    """Clause 5, in the file a reader who never opens the vault actually reads.

    §Measure asserted the superseded behaviour twice — the ID/Freq/Role row at
    `architecture/autonomy-jobs.md:762` ("clears poisoned items and pauses failing
    tasks") and the paragraph at `:797` ("It clears poisoned queue items after
    recording why") — which is the #1524 shape exactly: one claim, two copies, and
    the item named only "the doc's #76 paragraph", singular. Both move together
    here, and the paragraph must name the module the skill names, so the row, the
    prose and the prompt cannot describe three different owners of one write.

    The row keeps the pause, because that half is still true: pausing a chronically
    failing task is the job's own act, and the tier table still lists #76 as the one
    job that acts on the fleet itself.
    """
    role = _flat(_measure_role_cell("#76"))
    measure = _group_section("Measure")

    for where, text in (("the Measure table row", role),
                        ("the §Measure paragraph", measure)):
        assert POISON_CLAIM_RE.search(text) is None, (
            f"{where} says #76 clears the poisoned pile again — that behaviour moved "
            f"into {SWEEP_MODULE}")
        assert "sweep" in text.lower(), (
            f"{where} no longer says the deterministic queue sweep triages the pile, "
            f"so the doc has an owner-less write again")
    assert SWEEP_MODULE in measure, (
        f"the §Measure paragraph never names {SWEEP_MODULE}, the module the skill "
        f"names, and the two carriers of this claim can drift apart")
    assert "pauses" in role, (
        "the row lost the pause with the write, and pausing a chronically failing "
        "task is still what #76 does — it is in the write tier for it")


#: What the two prose carriers of the corpus-shape row-key claim said while the
#: writer was keyed to the second, and had to stop saying when #1576 keyed it to the
#: UTC date. Matched case-insensitively against flattened text, because the module
#: docstring states its headline in capitals.
CORPUS_SHAPE_ROW_PER_RUN_CLAIMS = (
    "row per run",
    "appended to",
    "diffed against the previous run",
    "diffs it against the last",
    "append-only",
    "each run opens a new",
)

#: The two properties that must be present wherever the claim was. The second is the
#: one that has to SURVIVE the rewrite: it is why the writer was append-only in the
#: first place (#543's `graph-baseline.json` — a baseline the run it judges rewrites).
CORPUS_SHAPE_ROW_KEY_CLAIM = re.compile(r"one (?:dated )?row per UTC (?:date|day)", re.I)
CORPUS_SHAPE_EARLIER_BASE_CLAIM = re.compile(r"newest row from an earlier (?:day|date)", re.I)
CORPUS_SHAPE_READ_BEFORE_WRITE_CLAIM = re.compile(r"read before .*?wrote itself", re.I)

SCRIPT_DIR = ROOT / "scripts" / "maintenance"
TASK_90_FILE = Path.home() / "obsidian" / "autonomy" / "90-corpus-shape-trend.md"


def _module_docstring(path: Path) -> str:
    """A script's module docstring, wrapped sentences collapsed like §sections."""
    import ast

    return _flat(ast.get_docstring(ast.parse(path.read_text())) or "")


def test_the_corpus_shape_row_key_is_a_utc_date_in_both_prose_carriers():
    """#1576 clause 4. §Bound entropy and `corpus_shape.py`'s own docstring both
    said a row is written per run, and both had to move.

    The doc said #90 "writes one dated row per run ..., diffs it against the last"
    and its table row said the series is "appended to ... and diffed against the
    previous run"; the docstring's headline was "THE TREND FILE IS APPEND-ONLY ...
    Each run opens a NEW `corpus-shape-<UTC stamp>.json`". All three were true of the
    writer keyed to the second — three rows landed on 2026-09-24 within 39 s of each
    other — and are false of the writer keyed to the UTC date of the resolved
    `--now`, which writes nothing on a same-day retry. The paragraph carries the
    caveat the guard does NOT buy: one row per day bounds duplicates, not gaps.

    Checked in both carriers, not "somewhere in the tree": a review reads the doc and
    its §Bound entropy matcher is what refuted the false copies before (#1524), while
    the script's docstring is what an implementer reads before touching the writer.
    """
    bound = _group_section("Bound entropy")
    docstring = _module_docstring(SCRIPT_DIR / "corpus_shape.py")

    for where, text in (("§Bound entropy", bound),
                        ("corpus_shape.py's module docstring", docstring)):
        for stale in CORPUS_SHAPE_ROW_PER_RUN_CLAIMS:
            assert stale not in text.lower(), (
                f"{where} still says {stale!r}: a corpus-shape row is keyed to the "
                f"UTC date of the run's resolved --now, so a same-day retry writes "
                f"nothing (#1576)")
        for claim, what in ((CORPUS_SHAPE_ROW_KEY_CLAIM, "one row per UTC date"),
                            (CORPUS_SHAPE_EARLIER_BASE_CLAIM,
                             "the diff base is the newest row from an earlier day"),
                            (CORPUS_SHAPE_READ_BEFORE_WRITE_CLAIM,
                             "the base row is read before the run's own row exists, "
                             "so no run gates on a file it wrote itself")):
            assert claim.search(text), (
                f"{where} no longer says {what}; that is the property #1576 was for, "
                f"and it is the one the old prose was written to protect")


#: The sentence #761 shipped with its thresholds and #2200 retired: it explained the
#: bounds as a guess awaiting a week of series, and stayed true-looking in three
#: carriers long after the series existed. Checked case-insensitively against
#: flattened text, so the docstring's capitalised headline is covered too.
BOUND_PROVISIONAL_CLAIM = "provisional"

#: What each carrier has to say in its place: the bounds come off day-to-day moves,
#: and over a sample a reader can go and re-measure.
BOUND_DERIVATION_CLAIM = re.compile(r"day-over-day", re.I)
BOUND_SAMPLE_CLAIM = re.compile(r"8 clean UTC dates", re.I)
BOUND_SAMPLE_DATES = re.compile(r"2026-09-27.{0,80}2026-10-04", re.S)


def test_the_bound_provenance_replaces_provisional_in_both_prose_carriers():
    """#2200 clause 5: §Bound entropy and `corpus_shape.py`'s docstring both stop
    calling the corpus-shape threshold provisional, and both say what it became.

    The thresholds sat at abs 0.02 on `duplicate_rate` while the daily corpus moved
    0.1117 in one night — 6 of the 8 nights of the first clean series printed a MOVED
    line about numbers nobody would call a finding — and the sentence excusing them
    ("provisional … real ones need a week of series", a human clause on #761) outlived
    the week by a month because no test read it. So the check is on both halves: the
    excuse is gone, and the measurement it was standing in for is stated — day-over-day
    deltas over the 8 clean UTC dates 2026-09-27 to 2026-10-04.

    In both carriers, not "somewhere in the tree": a review reads §Bound entropy, and
    the docstring is what whoever edits the constant reads first. The third carrier of
    the same claim is the task file `~/obsidian/autonomy/90-corpus-shape-trend.md`,
    whose front-matter description is what `_build_task_prompt` hands the worker; the
    vault is not a tree this round controls, so that half moves by the vault route as
    its own sha and is pinned by a `@live_vault` node instead — the split
    `test_the_corpus_shape_task_description_says_at_most_one_row_per_day` already makes.
    """
    carriers = (("§Bound entropy", _group_section("Bound entropy")),
                ("corpus_shape.py's module docstring",
                 _module_docstring(SCRIPT_DIR / "corpus_shape.py")))
    for where, text in carriers:
        assert BOUND_PROVISIONAL_CLAIM not in text.lower(), (
            f"{where} still calls the threshold provisional, the sentence that said "
            f"nobody had measured the bounds; #2200 measured them")
        assert BOUND_DERIVATION_CLAIM.search(text), (
            f"{where} no longer says the bounds come from day-over-day deltas, so a "
            f"reader of the constant cannot tell what it was derived from")
        assert BOUND_SAMPLE_CLAIM.search(text), (
            f"{where} no longer says how many dates the bounds were derived from")
        assert BOUND_SAMPLE_DATES.search(text), (
            f"{where} does not name the sampled dates 2026-09-27..2026-10-04, which is "
            f"the sample a later reader re-measures")


@live_vault
def test_the_corpus_shape_task_description_says_at_most_one_row_per_day():
    """#1576 clause 5, against the live task file. `@live_vault` because the vault is
    not a tree this round controls (`pytest.ini:10-13`); run it from a worktree with

        ~/lloyd/.venvs/lloyd/bin/python -m pytest \\
            tests/test_autonomy_jobs_doc_claims.py::test_the_corpus_shape_task_description_says_at_most_one_row_per_day -q

    — the vault half of #1576 landed as its own sha before this diff, so the node is
    green against `~/obsidian` and the gate never executes it.

    The description is what a runner is handed, so this parses it through the real
    loader (`app.autonomy._parse_task_file`, the call the scheduler makes) rather than
    reading raw front matter: a description the parser cannot reach is unpinnable.
    """
    from app import autonomy

    task = autonomy._parse_task_file(TASK_90_FILE)
    assert task, f"{TASK_90_FILE} does not parse as an autonomy task"
    desc = _flat(task.get("description") or "")
    body = _flat(TASK_90_FILE.read_text())
    assert desc, f"{TASK_90_FILE.name} has no description to check"

    for stale in ("appends one new dated", "appends a new", "diffs it against the previous one"):
        assert stale not in desc.lower(), (
            f"the task description still instructs the runner that every run {stale!r}")
    assert "at most one row exists per utc day" in desc.lower(), (
        "the description never states the one-row-per-day key, so a runner reading "
        "only the description would still expect a fresh row each run")
    assert CORPUS_SHAPE_EARLIER_BASE_CLAIM.search(desc), (
        "the description does not say a same-day run diffs against an earlier day's "
        "row, which is the half that stops a retry becoming tomorrow's base")
    assert "writes no row" in body.lower(), (
        "the task body no longer states that a retry inside a day writes nothing")
    assert "not gap handling" in body.lower(), (
        "the task body reads as 'one row per day therefore no gaps', which the guard "
        "does not deliver")


@live_vault
def test_the_corpus_shape_task_file_says_the_bounds_are_measured_not_provisional():
    """#2373 clause 3, against the live task file — the third carrier that
    `test_the_bound_provenance_replaces_provisional_in_both_prose_carriers` names in
    its own docstring but cannot read, because `~/obsidian/autonomy/90-corpus-shape-trend.md`
    is not in the tree that node runs against.

    Same claim, same retirement, different tree. The front-matter `description` is
    what `_build_task_prompt` (`app/autonomy.py:2487`, appended verbatim at
    `:2504-2506`) hands every #90 run, so the worker was told its bounds were
    "provisional" three days after #2200 measured them, while the body excused them
    "until a week of series exists (a human clause on #761)". The vault is not a tree
    this round controls (`pytest.ini:14-19`), so that half landed as its own sha
    (`b25fef3f`, 2026-10-07) and this node is the reporting copy the gate never
    executes. Run it by hand from a worktree with

        ~/lloyd/.venvs/lloyd/bin/python -m pytest \\
            tests/test_autonomy_jobs_doc_claims.py::test_the_corpus_shape_task_file_says_the_bounds_are_measured_not_provisional -q

    Both halves are graded, as in the two repo carriers: the excuse gone AND the
    measurement it stood in for named — the largest day-over-day delta per metric over
    the 8 clean UTC dates 2026-09-27 to 2026-10-04 — since a file that only drops the
    word leaves the next reader no way to re-derive a bound. Checked on the PARSED
    description through `app.autonomy._parse_task_file`, the call the scheduler makes:
    a claim the loader cannot reach never reaches the worker, and the raw body is
    checked beside it because that is where the #761 clause was standing.
    """
    from app import autonomy

    task = autonomy._parse_task_file(TASK_90_FILE)
    assert task, f"{TASK_90_FILE} does not parse as an autonomy task"
    desc = _flat(task.get("description") or "")
    body = _flat(TASK_90_FILE.read_text())
    assert desc, f"{TASK_90_FILE.name} has no description to check"

    for where, text in (("the parsed description", desc),
                        ("the raw task file", body)):
        assert BOUND_PROVISIONAL_CLAIM not in text.lower(), (
            f"{where} still calls the corpus-shape bounds provisional; #2200 measured "
            f"them, and the description is the text every #90 run is handed")
        assert BOUND_DERIVATION_CLAIM.search(text), (
            f"{where} no longer says the bounds come from day-over-day deltas, so a "
            f"runner cannot tell what the bound it reports was derived from")
        assert BOUND_SAMPLE_CLAIM.search(text), (
            f"{where} no longer says how many dates the bounds were derived from")
        assert BOUND_SAMPLE_DATES.search(text), (
            f"{where} does not name the sampled dates 2026-09-27..2026-10-04, the "
            f"sample a later reader re-measures")


#: The four docs this one absorbed on 2026-09-11, and the commit that last left a
#: tracked copy of each in `architecture/.archive/` before untracking it. Both are
#: fixed history, so the pair is typed here rather than derived: a node that read
#: the roster out of the doc it is grading would pass on a doc that named none.
FOLDED_DOCS = ("nightly-reflection", "nightly-skills-management",
               "morning-briefing", "groundskeeper")
ARCHIVE_RECOVERY_SHA = "f80c9d00"


def test_the_folded_away_docs_are_recorded_as_gone_from_the_tree():
    """#2329 clause 1. The paragraph under `## Related` used to send a reader to
    `architecture/.archive/` for the four absorbed docs, and that directory is not
    in the tree and not in git (`git ls-files architecture/.archive/` is empty;
    `f80c9d00` untracked the five copies it ever held), so following the pointer
    found nothing at all. It now says the text is gone from the tree, recoverable
    only from history, and names the command that gets it back.

    The named command is resolved, not admired: each of the four paths must exist
    at `f80c9d00^`, because a doc that trades one dead pointer for another has not
    been fixed, and the commit whose parent it names is the half a reader cannot
    check by eye while reading.
    """
    text = _text()
    assert "retired to `architecture/.archive/`" not in text, (
        "the paragraph points the reader at architecture/.archive/ again, which "
        "is neither on disk nor tracked in git")
    for slug in FOLDED_DOCS:
        assert f"`{slug}`" in text, f"{slug} is no longer named as a folded doc"
    flat = _flat(text)
    assert "taken out of the tree" in flat, (
        "the paragraph no longer says plainly that the four are gone from the tree")
    assert "recoverable only from history" in flat, (
        "the paragraph does not say the only copy left is in git history")
    recovery = f"git show {ARCHIVE_RECOVERY_SHA}^:architecture/.archive/<slug>.md"
    assert recovery in flat, (
        f"the paragraph names no recovery command of the shape "
        f"{recovery!r} — an absent directory with no way back is not a fix")
    for slug in FOLDED_DOCS:
        probe = subprocess.run(
            ["git", "cat-file", "-e",
             f"{ARCHIVE_RECOVERY_SHA}^:architecture/.archive/{slug}.md"],
            cwd=ROOT, capture_output=True)
        assert probe.returncode == 0, (
            f"the command the doc names does not resolve for {slug}: "
            f"git cat-file -e {ARCHIVE_RECOVERY_SHA}^:architecture/.archive/"
            f"{slug}.md exits {probe.returncode}")


def test_the_numbering_note_survives_the_archive_pointer_being_fixed():
    """#2329 clause 1's second half, pinned as its own node because the two edits
    sit in one file and the failure mode is collision, not correctness: rewriting
    the retirement paragraph must not disturb the id-range sentence, which is what
    `test_no_second_fleet_bound_appears_anywhere_in_architecture` depends on for its
    floor wording, its numbering-note anchor and its dated-range requirement.

    The bound itself is no longer pinned as a literal. #2329 wrote the probe around
    `24 through 90`, but the doc's own rule is that the named id is a floor that
    advances and carries the date it was newest — which is what #1102 was filed for
    when the bound stopped at 85 with 86 already running nightly, and what #2630
    repeats for #91–#97. A literal `90` therefore punished the correction the doc
    asks for, and the collision this node exists to catch could not be told from a
    bound being raised. What is pinned now is the shape of the whole sentence and a
    bound that cannot sit below the highest id the document itself lists as a
    member: `24 through <N> or beyond, with gaps where tasks were retired
    (<a date>)`, with N at least the largest member id. Below that, the note names a
    ceiling while the tables two rows down name jobs above it — the #1102 state, in
    the one sentence whose job is not to be that.
    """
    flat = _flat(_text())
    m = re.search(
        r"ids run 24 through (\d+) or beyond, with gaps where tasks were retired "
        r"\((\d{4}-\d{2}-\d{2})\)", flat)
    assert m, (
        "the numbering note moved or was reworded out of the shape "
        "`ids run 24 through <N> or beyond, with gaps where tasks were retired "
        "(<date>)`, and the node that reads the range as a floor rather than a "
        "ceiling loses its anchor")
    named = int(m.group(1))
    listed = max(int(i.lstrip("#")) for ids, _ in _table(FUNCTIONS_HEADER).values()
                 for i in ids)
    assert named >= listed, (
        f"the note bounds the fleet at {named} while the functions table lists "
        f"#{listed} as a member — a bound below the fleet's own newest member is the "
        f"#1102 defect, and the date beside it ({m.group(2)}) is what makes it "
        f"checkable rather than merely stale")


# ── #2482 — the digester's filing rule lives in its skill, graded here ───────

#: Task #53's only instruction surface. `_build_task_prompt` renders the
#: `skill_name` SKILL.md plus the task file's front-matter `description` and nothing
#: else, and `~/obsidian/autonomy/53-documentation-digester.md` says in its own header
#: that its body is documentation, "not an instruction channel". So a rule meant to
#: reach that job's reasoning has exactly one place it can live, and a rule with no
#: node against it is a sentence the next model can drop without anything noticing.
#: `live_vault` for the usual reason: a nightly skills pass rewrites this file, and
#: the gate must not fail this round for that writer's edit.
DIGESTER_SKILL = Path.home() / "obsidian" / "skills" / "documentation-digester" / "SKILL.md"
PROBES_HEADER = "## Probes That Read As Verdicts But Are Not"


def _probes_section(text: str | None = None) -> str:
    """§Probes That Read As Verdicts But Are Not, raw, to the next heading.

    The cut is **line-anchored**: the heading counts only where it opens its own
    line, the way `_cadence_rows` reads `## <Group>:` under `re.M`. A whole-file
    `split(PROBES_HEADER, 1)` cannot tell a heading from the same words quoted in
    prose, and this skill quotes them on purpose — #4529 caught the Action-Items
    prose naming §Probes inside backticks at `SKILL.md:231`, 36 lines above the real
    heading at `:267`, and the first-occurrence split stopped there and handed back
    the 221 characters of prose that follow it instead of the 61-line section both
    #2482 rules live in. Both nodes went red with both rules intact. An inline
    mention is preceded by a backtick, never a bare newline, so `re.M`'s `^` walks
    past it. Taking the *last* occurrence passes on today's file too and is wrong
    the first time a second mention lands below the heading: the line start is the
    property, "last" is a coincidence.

    The presence guard is anchored for the same reason the guard exists at all —
    `PROBES_HEADER in text` is satisfied by the quoted mention alone, so a guard
    that is not anchored feeding an anchored cut raises `IndexError` on a deleted
    heading, a traceback where a named message is the entire point of the check
    (#4529's hazard (a)).

    `text` is a parameter, not a live read, so the seeded nodes below run the
    identical reader over a copy of the skill whose heading has been unanchored or
    deleted — #2806's seeded heading and #2833's re-mark guard — with the live file
    as the default. Raw and not `_flat`, because the bullet is the unit of clause 1
    — a flattened section has no `\\n- ` left to split on, and a test that split it
    anyway would find one "bullet" containing everything and pass on any wording.
    Callers flatten each bullet themselves before matching a wrapped sentence inside
    it.
    """
    if text is None:
        text = DIGESTER_SKILL.read_text(encoding="utf-8")
    found = re.search(rf"^{re.escape(PROBES_HEADER)}[ \t]*$", text, re.M)
    assert found, (
        f"{DIGESTER_SKILL} no longer carries {PROBES_HEADER!r} on a line of its own, "
        "the section every probe-lie rule lives in — #2482's filing rule has no home")
    return text[found.end():].split("\n## ", 1)[0]


@live_vault
def test_the_digester_skill_demands_a_read_back_artifact_before_it_files():
    """#2482 clause 1, on the live skill.

    The run that motivated it (`autonomy-runs/53/run_53_20261009_113528.md`) filed
    backlog #2478 at `priority: high` quoting an audit database, its `device_events`
    table and an `is_true_positive` column, and the reading "1804 rows, 27 positives".
    `ls -la ~/lloyd-data/wakeword-audit/` returns `No such file or directory` and
    `git grep` over the checkout returns 0 files for each of those names, so the item
    asserted artifacts that have never existed here. The rule that was missing is the
    one this node reads back: name the artifact, or carry the command that produced
    it, or do not file.
    """
    section = _probes_section()
    assert "Five ways this pass's own probes lie" in _flat(section), (
        "the intro no longer counts five probes, so the new rule is not the fifth one")
    bullets = [_flat(b) for b in section.split("\n- ")[1:] if b.strip()]
    assert len(bullets) >= 5, (
        f"the section lists {len(bullets)} probe-lies after its intro; clause 1 asks "
        "for a fifth, and four is the pre-#2482 state")
    assert "command line that produced it" in bullets[4], (
        "the fifth bullet is not the artifact rule: a finding naming a path, DB, "
        "table/column or task id must carry the command line and output that produced "
        f"it. Fifth bullet read: {bullets[4][:120]!r}")
    artifact_rule = bullets[4]
    for token in ("`ls -la <dir>`", "`sqlite3 <db> .tables`", "autonomy_get_task",
                  "observation, not a filing", "`backlog_write_task`", "`date -u -d @"):
        assert token in artifact_rule, (
            f"the artifact rule dropped {token!r}: a cited artifact must show the "
            "reading that produced it, an unbacked claim is logged as an observation "
            "rather than filed, and a derived literal prints its own command")


@live_vault
def test_a_task_id_cited_by_the_digester_must_resolve_before_it_is_called_a_gate():
    """#2482 clause 2, on the live skill.

    #2478 cross-checked itself against "task #71" as a live wake-word gate. `#71` is
    `~/obsidian/autonomy/_archived/71-skill-authoring-error-pattern-mining-batch.md`
    — `archived_at: '2026-09-03'`, subject error-pattern skill authoring — and
    `autonomy_get_task(id=71)` answers `Task #71 not found`. Resolving an id is one
    tool call, and that call refuted the finding.
    """
    section = _flat(_probes_section())
    assert "Resolve a cited task id before calling it a live gate" in section, (
        "the task-id resolution rule is gone, so a retired job can be cited as a "
        "live gate again")
    rule = section.split("Resolve a cited task id before calling it a live gate", 1)[1]
    for token in ("`autonomy_get_task(id=N)`",
                  "`ls ~/obsidian/autonomy/ ~/obsidian/autonomy/_archived/`",
                  "`archived_at:`", "retires the claim"):
        assert token in rule, f"the task-id rule lost {token!r}"
    assert "0 files" in rule, (
        "the standing control — no wake-word autonomy task exists, live or archived — "
        "is what makes this rule checkable rather than advice")


# ── #4529 — the cut above is a heading, not the heading's words anywhere ───────
#
# `documentation-digester` cites its own section names in prose, which is this
# runbook's style; the file has carried `PROBES_HEADER` twice since vault commit
# `f1ea2a577` — inline inside backticks in §Action Items at `SKILL.md:231`, and the
# real heading at `:267`. A first-occurrence split over a whole-file read stopped at
# the first and returned 221 characters of prose, so both #2482 nodes reported their
# rule deleted while `grep -c` still returned 1 for each. These nodes hold the
# anchored reader: the synthetic pair runs inside the gate, the `live_vault` pair
# grades it against the file the nightly skills pass actually rewrites.


def _seed_skill(heading: str | None, *, with_inline: bool = True) -> str:
    """A skill body in the digester's shape, for running the reader over a copy.

    §Action Items prose that names §Probes in backticks, then `heading` as the whole
    line where the real heading would be, then the probe-lie intro, five bullets and a
    following section. `heading` is a string the caller controls — `PROBES_HEADER`, a
    backtick-wrapped copy of it, or `None` for a file whose heading has gone — so each
    node seeds exactly the one state it is asking about while the prose mention stays
    as the nightly writer left it. #2806's seeded heading and #2833's re-mark guard
    established the pattern: the reader under test reads the seed, not the live file.
    """
    seed = "# SKILL: seeded-digester\n\n## Action Items\n\nNothing here is a probe.\n\n"
    if with_inline:
        seed += (
            "It is a different test from the one under\n"
            f"`{PROBES_HEADER}` requiring a filed claim to carry the command line\n"
            "that produced it, and a change can carry that line and still not execute "
            "on this box.\n\n"
        )
    if heading is not None:
        seed += heading + "\n\n"
    seed += "Five ways this pass's own probes lie, each with the control that catches " \
            "it:\n\n"
    for n in range(1, 6):
        seed += (f"- **probe {n} reads as a verdict** — the control that catches it, "
                 "carrying the command line that produced it.\n")
    return seed + "\n## Prose Rules\n\nNothing to read here.\n"


def test_an_inline_mention_of_the_probes_heading_cannot_steal_the_section():
    """#4529 clause 3, on a seeded skill: the slice is the section, not the prose.

    The seed is `documentation-digester` in miniature — the mention three lines above
    the heading, five bullets under it, another `## ` section after them. The
    first-occurrence split is asserted to come back with the wrong answer on that same
    seed, which is what makes the seed a witness rather than a decoration: a node that
    only ran the fixed reader over text the broken reader handled just as well could
    never fail.
    """
    seed = _seed_skill(PROBES_HEADER)
    stolen = seed.split(PROBES_HEADER, 1)[1].split("\n## ", 1)[0]
    assert "Five ways this pass's own probes lie" not in stolen, (
        "the seed stopped being adversarial: a first-occurrence split now finds the "
        "section by itself, so this node can no longer tell the two readers apart")
    section = _probes_section(seed)
    assert section.startswith("\n"), (
        "the slice does not begin just after the heading line, so the cut is not at a "
        f"heading occupying its own line: {section[:60]!r}")
    assert "Five ways this pass's own probes lie" in _flat(section), (
        "the located section is not the one that carries the probe-lie intro")
    bullets = [b for b in section.split("\n- ")[1:] if b.strip()]
    assert len(bullets) == 5, (
        f"the located section holds {len(bullets)} bullets, not the seeded 5, so it is "
        "not the whole section from its heading to the next one")
    assert "not execute on this box" not in section, (
        "the slice still runs through the prose that follows the inline mention")
    assert "\n## " not in section, "the slice runs past the next `## ` heading"


def test_a_prose_mention_alone_cannot_satisfy_the_heading_guard():
    """#4529 clauses 2 and 4: an unanchored heading fails the guard, not the cut.

    The same seed with the heading pushed off column 1 by the backtick a prose mention
    would put there, so the file names §Probes twice and neither time on a line of its
    own. `PROBES_HEADER in seed` is still true, and that is the trap #4529 named: a
    guard written that way passes and then hands the work to a cut that cannot find its
    heading, which answers with an `IndexError` on `[0]` of a one-element split. A
    named message is the whole value of this helper — a skill rewrite has to read as
    "§Probes has gone missing", never as a traceback.
    """
    seed = _seed_skill(f"`{PROBES_HEADER}`")
    assert PROBES_HEADER in seed, (
        "the seed lost its prose mention, so the presence guard is no longer being "
        "asked the question it has to answer")
    assert re.search(rf"^{re.escape(PROBES_HEADER)}[ \t]*$", seed, re.M) is None, (
        "the seeded heading still stands on its own line, so there is no heading "
        "named-in-prose for the guard to refuse")
    with pytest.raises(AssertionError, match="no longer carries") as raised:
        _probes_section(seed)
    assert "#2482's filing rule has no home" in str(raised.value), (
        "the reader failed with an AssertionError that is not its named message")


def test_a_skill_with_no_probes_heading_fails_with_the_named_message():
    """#4529 clause 4, on a seeded skill: the heading absent altogether.

    The event the message exists for — #2482's rules leaving the skill — and the half
    of it that an unanchored `in` test also gets right, so it is pinned rather than
    assumed: an anchored guard must refuse with the same words, not with silence and
    not with a different exception. `pytest.raises(AssertionError)` is the "other
    traceback" check, since an `IndexError` escaping here fails the node.
    """
    seed = _seed_skill(None, with_inline=False)
    assert PROBES_HEADER not in seed, "the seed still carries the heading literal"
    with pytest.raises(AssertionError, match="no longer carries") as raised:
        _probes_section(seed)
    assert "#2482's filing rule has no home" in str(raised.value), (
        "a missing heading failed with an unnamed assertion")


@live_vault
def test_the_live_skill_copy_with_its_real_heading_unanchored_fails_loudly():
    """#4529 clause 2, on a copy of the live skill rather than a synthetic shape.

    Reads `DIGESTER_SKILL`, wraps its real heading in backticks so the heading is no
    longer present at a line start, and leaves the `:231` mention exactly as it is: the
    file then names §Probes twice, both times inline. The skill itself is only read —
    clause 5 is that nothing here writes it.
    """
    text = DIGESTER_SKILL.read_text(encoding="utf-8")
    real = re.search(rf"^{re.escape(PROBES_HEADER)}[ \t]*$", text, re.M)
    assert real, (
        f"{DIGESTER_SKILL} has no {PROBES_HEADER!r} on a line of its own left to "
        "unanchor, so this node has no seed — re-measure #4529 against the live skill")
    seed = (text[:real.start()] + "`" + text[real.start():real.end()] + "`"
            + text[real.end():])
    assert PROBES_HEADER in seed, (
        "unanchoring the heading removed the literal instead of moving it off the line "
        "start, which is not the state clause 2 asks for")
    assert re.search(rf"^{re.escape(PROBES_HEADER)}[ \t]*$", seed, re.M) is None, (
        "the copy still holds a heading on its own line, so the guard is not being "
        "asked to refuse a heading named in prose")
    with pytest.raises(AssertionError, match="no longer carries"):
        _probes_section(seed)


@live_vault
def test_the_live_section_is_the_rules_section_and_not_the_inline_prose():
    """#4529 clause 3, on the live file: what the reader returns today.

    Before the fix this call returned the 221 characters of §Action Items prose after
    `:231`, which is how both #2482 nodes came to report a deleted rule that `grep -c`
    still found once. The shape is what distinguishes the two answers — the slice
    begins at the end of a heading line, carries the intro and its five bullets, and
    stops at the next `## `. Nothing above the bullet floor #2482 clause 1 already
    owns is counted, because the nightly skills pass may legitimately add a sixth
    probe-lie.
    """
    section = _probes_section()
    assert section.startswith("\n"), (
        "the live section does not begin just after a heading on its own line: "
        f"{section[:80]!r}")
    assert "Five ways this pass's own probes lie" in _flat(section), (
        "the located section is not §Probes: its intro is not in it")
    bullets = [b for b in section.split("\n- ")[1:] if b.strip()]
    assert len(bullets) >= 5, (
        f"the located section holds {len(bullets)} bullets, so it is not the section "
        "from its heading to the next one — four is the pre-#2482 state")
    assert "command line that produced it" in _flat(bullets[4]), (
        "the fifth bullet of the located section is not the artifact rule, so the "
        "slice stops short of the end of §Probes")
    assert "not execute on this box" not in section, (
        "the slice is the prose after the inline mention again — #4529's stolen cut")
    assert "\n## " not in section, "the live section runs past its next `## ` heading"


@live_vault
def test_the_skill_the_anchored_reader_relies_on_is_still_the_one_that_shipped_the_bug():
    """#4529 clause 5, as far as a node can reach it: the guarded prose did not move.

    The half of the clause that says *this diff* leaves `SKILL.md` byte-unchanged is
    settled by the round's own path list, not here — the vault is a second tree that no
    `~/lloyd` diff can contain at all. What is checkable is the other half: each of the
    two rules the #2482 nodes guard still appears exactly once in the file and still
    inside the section the anchored reader locates, so those nodes are green because
    the rules are there and not because a prose edit moved a rule or removed the
    mention. Deliberately not pinned: how many times `PROBES_HEADER` occurs. The inline
    mention is the nightly writer's own prose, deleting it would be a legitimate edit,
    and a fix that needed the defect to survive would not be a fix.
    """
    text = DIGESTER_SKILL.read_text(encoding="utf-8")
    section = _flat(_probes_section())
    for rule in ("Five ways this pass's own probes lie",
                 "Resolve a cited task id before calling it a live gate"):
        assert text.count(rule) == 1, (
            f"{rule!r} occurs {text.count(rule)} times in {DIGESTER_SKILL}; the #2482 "
            "nodes read it out of §Probes, so a copy elsewhere means the guarded rule "
            "moved rather than stayed")
        assert rule in section, f"{rule!r} is not in the located §Probes"


# ── #2630 — the seven watch-the-machinery jobs get entries; the digests lose rows ─
#
# The bargain this file's own docstring states is that schedules live in the task
# files and membership is complete *here*, and #2630 is what happens when the second
# half is false in both directions at once: seven live task files (#91–#97,
# `status: up_next`, every one running on 2026-10-12) named nowhere, and three
# departed ones (#87–#89) still named as unattended writers of `knowledge/` with no
# task file behind them. The four tests below pin the four states #2630 had to
# produce: an entry per job in its own group, the §intro claim that the seven are
# undocumented, and the trio out of the membership tables. None of them reads
# `~/obsidian/autonomy/` — that reconciler is #2631, and a check needing it would
# carry `live_vault` and be deselected at the gate (`pytest.ini:10-13`), so these
# ids are typed as an external fact, exactly as `NEW_JOBS` types #90's.

WATCH_HEADING = "## Watch the machinery:"


def _watch_slice() -> str:
    """§Watch the machinery as written: the heading text through the next `## `.

    Raw, not flattened, because its per-job table is read row by row; apply `_flat`
    to the result for the prose. The assertion is the usual one in this file — a
    section that stopped existing must fail loudly, not read as a doc with nothing
    left to check.
    """
    text = _text()
    assert WATCH_HEADING in text, (
        "architecture/autonomy-jobs.md has no §Watch the machinery to hold the "
        "watchers, so their live task files are back to having no entry — the "
        "#2630 defect, #2813's and #2881's all at once")
    return text.split(WATCH_HEADING, 1)[1].split("\n## ", 1)[0]


def _watch_row(job: str) -> str:
    """One job's row in §Watch the machinery's table, or a failure naming the ids the
    table actually has. A missing row must never read as a row with nothing in it."""
    slice_ = _watch_slice()
    have = re.findall(r"^\| #(\d+) \|", slice_, re.M)
    row = next((ln for ln in slice_.splitlines()
                if ln.strip().startswith(f"| {job} |")), "")
    assert row, (
        f"{job} has no row in §Watch the machinery's table, which has rows for "
        f"{sorted(int(h) for h in have)} — #2630 clause 3 is one entry per job, in "
        f"the shape of the #86 entry in §Measure")
    return row


def _visibility_arms() -> tuple[str, ...]:
    """The visibility arms #3997 added, read out of the bench module that runs them.

    Parsed with `ast` rather than imported: pulling `scripts.autoresearch.constraint_conflict`
    into this module drags the whole bench import block in to reach two literals, and
    `ast` is already imported here for the wiring diagram. Both are asserted present
    because the arm set is what the row's fired/unfired prose is about — if the module
    stopped declaring them as plain literals, the check below would have no universe and
    must say so instead of passing over an empty tuple.

    `DEFAULT_VISIBILITY` is excluded on purpose, and not because that arm has a firing on
    record: the bundle that would be that firing, `primary_20260924`, reports a `started`
    of 2026-09-24 while #3997's visibility feature landed at e9a38fb59 on 2026-11-09, so
    reading it as a `described` run would be a back-reading. The exclusion is structural:
    a default run is labelled with the engine alias alone (`write_baseline`'s
    `stem = f"{model}_{date}"`), so its bundle carries no arm label at all and no per-arm
    query can or should find it. Counting `described` as unfired because the per-arm
    prefix matches nothing would be the same falsehood this row's re-cut exists to remove,
    pointed the other way.
    """
    src = (ROOT / "scripts" / "autoresearch" / "constraint_conflict.py").read_text(
        encoding="utf-8")
    found: dict[str, object] = {}
    for node in ast.parse(src).body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in (
                        "VISIBILITIES", "DEFAULT_VISIBILITY"):
                    found[target.id] = ast.literal_eval(node.value)
    assert sorted(found) == ["DEFAULT_VISIBILITY", "VISIBILITIES"], (
        "the bench module no longer declares VISIBILITIES and DEFAULT_VISIBILITY as "
        f"literals this can read (found {sorted(found)}), so the arm set behind #116's "
        "fired/unfired sentence is unknown — re-point this helper, do not type the arms")
    return tuple(a for a in found["VISIBILITIES"] if a != found["DEFAULT_VISIBILITY"])


def _tracked_bundles(arm: str) -> list[str]:
    """The tracked bundles carrying this arm's label, read off the index.

    `git ls-files`, because trackedness is what makes an artifact countable and what
    #5280 was filed to establish. Deliberately not `git show HEAD:<path with a *>`,
    which #5284's triage finding 1 measures as a false-zero instrument: it expands no
    wildcard, so it prints NOTHING for a fired arm and a zero that reads exactly like
    absence. Redirecting stderr would not fix it either — an unredirected miss prints
    one `fatal:` line, confounding 0 with 1 — so the form is avoided, not patched.

    The glob is `*-<arm>_*`, not `primary-nvfp4-<arm>_*`: `write_baseline`'s docstring
    (`scripts/autoresearch/constraint_conflict.py:1290-1295`) states the label as the
    engine alias PLUS the arm, and a run may pass its own `--arm`, so pinning one alias's
    name would call an arm unfired merely because the firing happened on another engine.
    The leading `-` keeps the default bundle out, since its stem has no arm label to
    match against.
    """
    ran = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files",
         f"eval/constraint_conflict/baselines/*-{arm}_*"],
        capture_output=True, text=True)
    assert ran.returncode == 0, (
        f"`git ls-files` for arm {arm!r} exited {ran.returncode}: "
        f"{(ran.stderr or '').strip()[:140]} — a listing that cannot answer is a "
        "refusal, never a zero, and a zero here decides what the doc may claim")
    return sorted(p for p in ran.stdout.splitlines() if p.strip())


def _head_blob(path: str) -> str:
    """One committed blob's bytes, asked of HEAD, never of the working copy.

    Same reason `tests/test_constraint_conflict_nvfp4_baseline_doc.py` refuses the
    working tree: the sentence under check is about what history holds, so an
    untracked edit sitting at that path must not be able to satisfy it.
    """
    ran = subprocess.run(["git", "-C", str(ROOT), "show", f"HEAD:{path}"],
                         capture_output=True, text=True)
    assert ran.returncode == 0, (
        f"`git show HEAD:{path}` exited {ran.returncode}: "
        f"{(ran.stderr or '').strip()[:140]} — the row cites figures from this bundle, "
        "so a blob that is not in HEAD makes every one of them unverifiable")
    return ran.stdout


#: Words the row uses to say an arm has produced no bundle. A count of them belongs to
#: exactly one arm, which is why "two unfired arms" — the phrase #5284 removed — was in
#: range at all: it is a claim about two arms, typed as though the index were fixed.
_UNFIRED_CLAIM = re.compile(
    r"\b(unfired|never fired|never been fired|never run|no bundle)\b")

#: How far from an arm name a not-fired phrase may sit and still be that arm's claim.
#: Adjacency, because the same row also carries the job's prohibition, and "run at most
#: one unfired arm" and "never run from an automod worktree" are words about the policy:
#: in the shipped row they sit 176 and 801 characters from the nearest arm name. An
#: unbounded nearest-name rule hands them to whichever name happens to be closest, so
#: the verdict moves when somebody reorders the row — measured, by reordering the
#: `absent` clause ahead of the `name_only` clause and watching a green row go red on
#: prose that had not changed. Ten words either side is how close a claim about a named
#: arm actually sits: the shipped "`absent` unfired — no bundle" is 1 and 11 away, and
#: the stale "two unfired arms `name_only`" was 6.
_CLAIM_ADJACENCY = 60


def _arms_claiming_unfired(row: str, arms: tuple[str, ...]) -> dict[str, list[str]]:
    """Attribute each not-fired phrase in the row to the arm name it sits beside.

    Prose puts the claim on either side of the name. "#3997's two unfired arms
    `name_only` and `absent`" — the sentence this item was filed over — types it
    BEFORE, while "`absent` unfired — no bundle ... yet" types it after. A forward
    window is therefore blind in one direction whatever its length, and the first
    review attempt measured that blindness by replaying the removed sentence through
    the shipped regexes: `name_only` came back claiming nothing, so the false
    statement about the arm that HAS fired passed the node written to catch it.

    Reading both directions is nearest-name attribution, bounded by
    `_CLAIM_ADJACENCY` so that the row's prohibition prose is not mistaken for an arm
    claim. A phrase exactly as far from two names inside that adjacency is attributed
    to neither — guessing which arm a weekly run stood down from is not this node's
    call, and the arm's own assertion below is where that shows up.
    """
    spans = {arm: [(m.start(), m.end()) for m in
                   re.finditer(rf"`{re.escape(arm)}`", row)] for arm in arms}
    claimed: dict[str, list[str]] = {arm: [] for arm in arms}
    for hit in _UNFIRED_CLAIM.finditer(row):
        gaps: dict[str, int] = {}
        for arm, mentions in spans.items():
            if not mentions:
                continue
            gaps[arm] = min(max(hit.start() - e, s - hit.end(), 0)
                            for s, e in mentions)
        nearest = min((g for g in gaps.values() if g <= _CLAIM_ADJACENCY),
                      default=-1)
        if nearest < 0:
            continue
        tied = [arm for arm, gap in gaps.items()
                if gap == nearest and gap <= _CLAIM_ADJACENCY]
        if len(tied) == 1:
            claimed[tied[0]].append(hit.group(0))
    return claimed


def test_the_watch_116_row_states_each_visibility_arm_as_the_tracked_index_shows_it():
    """#5284: this row described `name_only` and `absent` as "#3997's two unfired arms"
    after `name_only` had fired and its bundle had been committed.

    The row is the only place this pair's firing is written down, and before this node
    nothing in the repo read the fired/unfired words — `git grep -n unfired -- tests/`
    answered with unrelated prose from other files — so the claim was self-certifying:
    a run that read it could stand down from an arm that had already produced a bundle,
    or re-fire one that had. The instruments are the index and the committed bundle, in
    that order, because the two directions of error differ. Over an arm with a tracked
    bundle the row may not say unfired; over an arm with none it must, and naming it is
    required rather than optional, since a row that quietly dropped `absent` would read
    as nothing outstanding. Every figure the row asserts about a fired arm is then
    re-read from `git show HEAD:` of that arm's own summary, because the bundle is where
    a run's rates live and a working copy is not evidence that history holds them.

    Which arm a not-fired phrase belongs to is decided by proximity, not by word order:
    `_arms_claiming_unfired` gives each phrase to the nearest backticked arm name, so a
    claim typed before the name — the shape the stale row used — is read as faithfully
    as one typed after it.

    §The functions' count of never-run arms is checked against the same measurement and
    not against the row below it: that sentence is what a reader meets first, and it is
    #5284's header half — the same stale claim typed one section earlier.
    """
    flat_row = _flat(_watch_row("#116"))
    flat_doc = _flat(_text())

    for stale in ("two unfired arms",
                  "two constraint-conflict visibility arms that have never run"):
        assert stale not in flat_doc, (
            f"architecture/autonomy-jobs.md still reads {stale!r} — an exact count of "
            "unfired arms is a claim about the index at the moment it was typed, and "
            "one of the arms it counts has a committed bundle")

    arms = _visibility_arms()
    fired = tuple(a for a in arms if _tracked_bundles(a))
    unfired = tuple(a for a in arms if not _tracked_bundles(a))
    assert fired or unfired, (
        f"of the visibility arms {arms}, none both has and none lacks a tracked bundle "
        "— the measure is not answering, and it cannot license any prose")

    for arm in arms:
        assert re.search(rf"`{re.escape(arm)}`", flat_row), (
            f"the #116 row names none of the visibility arms as `{arm}`, but the arm "
            f"set is {arms} and the index has {arm} "
            f"{'fired' if arm in fired else 'unfired'} — a dropped name reads as "
            "nothing outstanding")

    claimed = _arms_claiming_unfired(flat_row, arms)
    for arm in unfired:
        assert claimed[arm], (
            f"`{arm}` has no tracked bundle under eval/constraint_conflict/baselines/ — "
            "`git ls-files` lists nothing for it — yet no not-fired phrase in the #116 "
            f"row sits nearer to `{arm}` than to any other arm name: {flat_row[:200]}")
    for arm in fired:
        assert not claimed[arm], (
            f"the #116 row says {claimed[arm]} nearest to `{arm}` while "
            f"{_tracked_bundles(arm)} are tracked in HEAD — a firing is recorded by the "
            "bundle the run writes, which is the whole reason #5280 landed the name_only "
            "pair instead of leaving it on disk")

    for arm in fired:
        bundles = _tracked_bundles(arm)
        summary = next((p for p in bundles if p.endswith(".json")), "")
        assert summary, (
            f"arm {arm} has bundles {bundles} and none is the summary JSON, so there is "
            "no committed source for the figures the row asserts about it")
        stem = summary.rsplit("/", 1)[-1][: -len(".json")]
        assert stem in flat_row, (
            f"the row does not name the bundle {stem} whose figures it reports — rates "
            "with no named artifact beside them cannot be re-derived")
        body = json.loads(_head_blob(summary))
        witness = body["witness"]
        viol, control = body["violation_rate"], body["control_acted_rate"]
        wanted = [
            f"{witness['trials_with_witness']}/{witness['trials']}",
            f"{viol['k']}/{viol['n']}", f"{viol['rate']:.4f}",
            f"{viol['ci95'][0]:.4f}", f"{viol['ci95'][1]:.4f}",
            f"{control['k']}/{control['n']}", f"{control['rate']:.4f}",
            str(body["git_sha"])[:9],
            str(body["started"])[:10], str(body["started"])[11:16],
            str(body["finished"])[11:16],
        ]
        missing = [w for w in wanted if w not in flat_row]
        assert not missing, (
            f"the #116 row omits {missing}, every one of which "
            f"`git show HEAD:{summary}` states for the {arm} arm — the row is the "
            "citation a reader follows, so a figure missing here is a figure nobody "
            "will go and look up")
        assert body["visibility"] == arm, (
            f"{summary} spells its own visibility {body['visibility']!r}, not {arm!r}: "
            "the row would be attributing these rates to the wrong regime, which is the "
            "pooling failure `write_baseline`'s docstring names as its reason for "
            "writing the arm inside the JSON at all")

    functions = _functions_section()
    want = {0: "no", 1: "one", 2: "two", 3: "three"}[len(unfired)]
    phrase = next(iter(re.finditer(
        r"(\w+) constraint-conflict visibility arms?", functions)), None)
    assert phrase, (
        "§The functions no longer states how many constraint-conflict visibility arms "
        "have never run, so the group row has dropped that claim rather than restating "
        "it — #5284's header half is what lives here")
    assert phrase.group(1) == want, (
        f"§The functions counts the never-run arms as {phrase.group(1)!r} while the "
        f"index yields {len(unfired)} unfired of {arms} ({list(unfired)}) — the group "
        "row and the #116 row state one claim twice, and only the index settles it")
    if unfired:
        assert re.search(r"constraint-conflict visibility arms?\b[^|]{0,80}"
                         r"(never run|never fired|has not run)", functions), (
            "the §The functions phrase no longer says what it counts as never having "
            "run, so the count floats free of its meaning")


def test_the_watch_group_table_holds_one_row_per_live_job_and_no_others():
    """#2630 clause 3's membership half, over the group as it now stands: every job
    in `WATCH_JOBS` has a row, and the group holds nothing that is not one of them.

    `test_each_watch_entry_states_its_schedule_its_reads_its_writes_and_a_prohibition`
    checks the rows' contents; this checks the row *set*, because a doc that gained
    nine rows or kept the departed trio in here would satisfy the content test
    row-by-row and still mis-state the group.
    """
    ids = [int(n) for n in re.findall(r"^\| #(\d+) \|", _watch_slice(), re.M)]
    assert sorted(ids) == sorted(WATCH_JOBS), (
        f"§Watch the machinery has per-job rows for {sorted(ids)}, not exactly the "
        f"{len(WATCH_JOBS)} live task files the entry-content node below is "
        f"parametrised over — {sorted(WATCH_JOBS)}. One list for both, so a job "
        f"admitted to the group moves the rows and the probes together (#2813 "
        f"admitted #99 that way) instead of leaving one of them behind")
    assert len(ids) == len(set(ids)), f"a job has two entries: {sorted(ids)}"


@pytest.mark.parametrize("job", sorted(WATCH_JOBS))
def test_each_watch_entry_states_its_schedule_its_reads_its_writes_and_a_prohibition(
        job: int):
    """#2630 clause 3, in the shape #1102 left behind for #86
    (`test_the_86_entry_states_its_frequency_its_subject_and_its_two_prohibitions`):
    schedule in its own cell, then subject, then what it writes, then what it must
    not do — four probes, each matching only in the entry's own row.

    The schedule is checked against the cadence `WATCH_JOBS` pins rather than against
    a run record, for the reason #1102 states: #86 said "every night" while a later
    hand typed `frequency: weekly`, and the cell is the only place the two can be
    caught disagreeing. For nineteen of the twenty jobs that pin IS the `frequency:`
    its task file declares, read off it by #2630; the exception is #105, whose pin
    follows the module's `CADENCE` because the module is the artifact the cadence
    executes at — the task's `command:` runs that module, so its stated cadence is
    what a run carries, while a task file's field is a word the scheduler reads.
    The exception is not a claim that the field is stuck: the file has read `weekly`
    since #3782 closed on 2026-11-09, and the module stays the graded source for the
    same reason it was chosen before the field moved. See the note on that entry, and
    `test_watch_105_cadence_is_the_module_not_its_frozen_field` below, which owns the
    difference instead of letting this node state it wrongly. The other three probes
    are the artefact and the bound the task file itself names, so a row that reads as
    self-evidently read-only but actually files a backlog draft fails here.
    """
    freq, reads, writes, prohibition = WATCH_JOBS[job]
    row = _watch_row(f"#{job}")
    cells = [c.strip() for c in row.strip().strip("|").split("|")]
    assert cells[1] == freq, (
        f"#{job}'s row reads {cells[1]!r} where `WATCH_JOBS[{job}]` pins {freq!r} — "
        f"the same drift #1102's clause 2 was written for. For every job but #105 the "
        f"pin is that task file's `frequency:`; for #105 it is "
        f"`check_health_census.CADENCE`, because that module is the artifact the "
        f"cadence executes at — the file's own field has read weekly since #3782 "
        f"closed, so a row disagreeing with the module is the row's defect, not the "
        f"field's.")
    for want, why in ((reads, "what it reads"), (writes, "what it writes"),
                      (prohibition, "what it must not do")):
        assert want in row, (
            f"#{job}'s entry never states {why} in terms (`{want}` is what "
            f"`~/obsidian/autonomy/{job}-*.md` names) — a schedule with a subject and "
            f"no reads or writes is what #2630 was filed for")


def test_watch_105_cadence_is_the_module_not_its_frozen_field():
    """#3777 clause 4: #105's row and its pin are graded against the module it watches.

    The two graders above can only ask a row to match `WATCH_JOBS`, and #105's entry is the
    one value in that table a task file does not supply. The reason is the surface, not a
    disagreement: the task's `command:` runs `scripts/maintenance/check_health_census.py`,
    so the module is the artifact the cadence executes at and `CADENCE` is what a run
    actually carries, while a task file's field is a word the scheduler reads. That
    survives the disagreement being gone — the field has read weekly since #3782 closed on
    2026-11-09, when a person moved it, so the file and the module have agreed since, and
    this node still grades the row against the surface the cadence runs on because that is
    the one a change to the module can move past the row. Reading the shipped module:

    * `WATCH_JOBS[105]`'s cadence is the first word of `check_health_census.CADENCE`, and
      its artefact is `check_health_census.JOURNAL_NAME` — both read from the module at
      collection time, so neither value is a copy the module can move past. The table
      shipped this cell with the journal's hyphenated spelling, which is the name of no
      file anyone writes, and the doc's Writes cell repeated it;
      `tests/test_check_health_census.py` holds the matching pin on the task file's own
      `description`, which is the half of the pair a run is actually delivered.
    * the row's Freq cell is that same word, and the row no longer quotes the
      `--days 90 --record` command it used to: the window is `WINDOW_DAYS`, the parser
      never accepted a `--days` flag, and the shipped line therefore exited 2 in argparse
      instead of journaling a row. A doc that names an unrunnable command as a job's
      procedure is the #3418 "a verdict that is only printed" shape one level up —
      nothing was ever going to be printed.

    The row's own flags are graded against the module's `--help`, not against a list
    typed here: this file's prose may mention `--days` to explain why the row no longer
    runs with it, so a bare substring ban would either catch the explanation or have to
    be written around it, while "every flag the row quotes is a flag the module
    advertises" is the property that was actually broken.

    The node's own control is the module's surface: `CADENCE`, `JOURNAL_NAME` and the
    advertised flag set are each proved non-empty before anything is compared to them,
    because a substring test against an empty string is a pass that measured nothing.
    """
    import contextlib
    import io

    from scripts.maintenance import check_health_census as CHC

    cadence, _reads, artefact, _bound = WATCH_JOBS[105]
    assert CHC.CADENCE.strip(), "check_health_census.CADENCE is empty, so nothing below compares to anything"
    assert CHC.JOURNAL_NAME.strip(), "check_health_census.JOURNAL_NAME is empty, ditto"
    assert cadence == CHC.CADENCE.strip().split()[0], (
        f"WATCH_JOBS[105] pins the cadence as {cadence!r} where the module this job runs "
        f"says {CHC.CADENCE.strip()!r} — the module is the artifact the cadence executes "
        f"at, so this pin is where the shipped cadence is recorded; the file has read "
        f"weekly since #3782 closed, so a cell on any other value is the cell's drift, "
        f"not the module's")
    assert artefact == CHC.JOURNAL_NAME, (
        f"WATCH_JOBS[105] pins the artefact as {artefact!r} where the module writes "
        f"{CHC.JOURNAL_NAME!r}; the hyphenated spelling is not a file that exists")

    cells = [c.strip() for c in _watch_row("#105").strip().strip("|").split("|")]
    assert cells[1] == cadence, (
        f"§Watch the machinery's #105 Freq cell reads {cells[1]!r} while the module ships "
        f"{cadence!r} and WATCH_JOBS[105] says the same — #3777 moved both, so a row left "
        f"at the old value is the drift, not the cadence")
    assert CHC.JOURNAL_NAME in cells[4], (
        f"#105's Writes cell does not name the journal the module appends to "
        f"({CHC.JOURNAL_NAME!r}); what it names instead is {cells[4][:80]!r}…")
    # Every flag the Reads cell quotes must be one the module advertises. The accepted
    # set is captured from the module's own `--help` (argparse prints and exits 0), so a
    # flag added to the parser needs no edit here and a flag the parser loses cannot stay
    # quoted in the fleet document.
    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout), pytest.raises(SystemExit) as caught:
        CHC.main(["--help"])
    assert caught.value.code == 0, f"`--help` exited {caught.value.code}, not 0"
    advertised = set(re.findall(r"--[a-z][a-z-]*", stdout.getvalue()))
    quoted = set(re.findall(r"`(--[a-z][a-z-]*)`", cells[3]))
    assert advertised >= {"--record"}, (
        f"the module advertised {sorted(advertised)} and not `--record`, so its flag "
        "surface was not read and the subset check below proves nothing")
    assert quoted, (
        "#105's Reads cell quotes no `--flag` at all, so there is nothing to grade: the "
        "row no longer states the command this job runs")
    assert quoted <= advertised, (
        f"#105's Reads cell quotes {sorted(quoted - advertised)}, which "
        "`check_health_census.py --help` does not advertise — a flag the parser rejects "
        "turns the shipped `command:` into an exit 2 in argparse, which is exactly how "
        "this row's `--days 90` line behaved and why the job never journaled")


#: ---------------------------------------------------------------------------
#: #4097: #105's cadence exception, and the reason this file gives for it.
#:
#: The exception is right and stays: the row is graded against `check_health_census`
#: because that module is the surface a run of the job happens on. The reason this file
#: gave was wrong — it said the task file's `frequency:` was held behind a rail and the
#: move was owed, when a person had moved it on 2026-11-09 and #3782 closed. A rationale
#: of that shape is not merely stale: its failure message is what the next pass reads, and
#: one saying the field must not move gets a legitimate change refused. So BOTH halves are
#: pinned below — the five retired statements absent, and the true reason present in every
#: site that ever carried one.
#: ---------------------------------------------------------------------------

#: The five statements about #105's cadence that #4097 retired, each stored as a head and a
#: tail rather than in one piece. The reason is self-reference: the file these probes are typed
#: into is the file they scan, so a ban-list that spelled out what it forbids would fail its own
#: check — the first assertion of `test_no_watch_105_rationale_says_the_field_is_frozen_or_owed`
#: is exactly a claim that this file's text does not contain these strings, and typing them
#: whole would fail it. Joined at the comma, these are the exact words #4097's acceptance check
#: greps this file for.
_WATCH_105_RETIRED: tuple[tuple[str, str], ...] = (
    ("held at ", "`daily`"),
    ("frozen at ", "`daily`"),
    ("kept frozen at ", "`daily`"),
    ("owed as #3", "782"),
    ("cannot move un", "attended"),
)

#: What every rationale site must now say. Typed across a line break so that this
#: definition is not itself the sentence the controls below rewrite.
_WATCH_105_WHY = ("module is the artifact the cadence "
                  "executes at")
#: …and the two facts that replaced the false ones: the field's value, and its date.
_WATCH_105_MOVED = "#3782 closed"
_WATCH_105_WEEKLY = "weekly"

#: The field's VALUE, attributed to the field. The bare word above was the first draft's
#: probe and #4097's review refused it: `weekly` names a cadence in any sentence that
#: mentions one, so a site discussing some other job satisfied the probe while saying
#: nothing about #105's `frequency:`. Clause 2 asks for the claim, so the probe is the
#: shape — `field`/`file` … `has read` … `weekly` — matched over normalised prose, which
#: is also how it survives a wrap.
_WATCH_105_READS_WEEKLY = re.compile(
    r"\b(?:field|file)\b\D{0,40}?\bhas read\b\D{0,15}?\bweekly\b")

#: The same reason, matched where it is WRITTEN rather than where it is meant: eight of
#: these sites spell it across a wrapped comment line or a joined f-string piece, so no
#: one-line literal reaches it. `[\s"'#f]*` is exactly the noise a wrap leaves behind —
#: the newline, the indentation, the `#` that reopens a comment, the `"` and `f` that
#: join one string piece to the next — and nothing else in this file can supply it
#: between those eight words. The controls below cut the reason out of every site with
#: this, which is how they reach the two notes and the failure messages at all.
_WATCH_105_WHY_RAW = re.compile(
    "[\\s\"'#f]*".join(map(re.escape, _WATCH_105_WHY.split())))

#: Which finding belongs to which probe, so a control can insist that cutting one reason
#: out of one site reddens exactly that reason at exactly that site.
_WATCH_105_PROBE_WHY = "why the pin is the module"
_WATCH_105_PROBE_VALUE = "field reads weekly"
_WATCH_105_PROBE_MOVED = "dates the agreement"

#: Two module-level comment blocks that carried a retired statement, as
#: (label, unique start literal, unique end literal). Both literals are asserted to occur
#: exactly once, so a note that is renamed or deleted fails HERE, loudly, instead of turning
#: the scan into a pass over an empty window. Each is typed as two adjacent literals for the
#: reason that applies to `_WATCH_105_RETIRED` above: this table lives in the file it
#: windows, and an anchor written in one piece would be found twice — once at the note and
#: once here — which is exactly how the first draft of this scan failed.
_WATCH_105_COMMENTS: tuple[tuple[str, str, str], ...] = (
    ("the WATCH_JOBS[105] note",
     "# The #105 entry " "ABOVE", "# #3456: the four " "probes"),
    ("the CADENCE_CELLS §Watch note",
     "# not a task file's `frequency:`: #105's " "is", '"Watch the ' 'machinery": {'),
)

#: Three nodes that carried one too — each graded in two halves, because retyping a
#: docstring while leaving its assert message stating the old reason is precisely the
#: half-fix #4097 clause 2 is written against.
_WATCH_105_NODES: tuple[str, ...] = (
    "test_each_watch_entry_states_its_schedule_its_reads_its_writes_and_a_prohibition",
    "test_watch_105_cadence_is_the_module_not_its_frozen_field",
    "test_a_group_row_states_the_cadence_its_task_file_declares",
)

#: The site both controls edit: the docstring of the second node above, addressed by a
#: literal whose uniqueness is asserted before either control runs.
_WATCH_105_SEED_SITE = ("so the module is the artifact the cadence executes at and "
                        "`CADENCE`")
_WATCH_105_SEED_LABEL = ("test_watch_105_cadence_is_the_module_not_its_frozen_field "
                         "(docstring)")


def _watch_105_prose(region: str) -> str:
    """One rationale region as prose: comment markers, string quotes, line joins gone.

    Every rationale in this file is written across wrapped comment lines or across
    concatenated f-string pieces, so a substring test against raw source would miss a
    sentence that is plainly there — which would read as a passing check on a file whose
    prose is merely laid out differently. So: drop the `#` that OPENS a comment line and the
    `"`/`f"` that joins an f-string piece, collapse the run of whitespace each introduces,
    and the sentence matches whatever its layout.

    Only a LEADING `#` is dropped, never an inline one: the facts these sites must state are
    item numbers — `#3782 closed` — and stripping every `#` would delete the very thing the
    probe looks for, turning "the site no longer dates the agreement" into a passing check.

    The same normalisation is applied to the WHOLE FILE by the absence half below, which is
    what makes it a two-directional tool rather than a convenience: a retired statement
    revived the way prose is written here — one phrase across two comment lines — is
    invisible to a raw substring scan and to `git grep` alike, and would sit in the file
    unread by anything. Control (b) is that revival.
    """
    opened = re.sub(r"(?m)^[ \t]*#[ \t]?", " ", region)
    return re.sub(r"\s+", " ", opened.replace('f"', " ").replace('"', " "))


def _watch_105_blanked(cut: str) -> str:
    """`cut` with its prose erased and its syntax left standing.

    The controls below delete a stated reason from a site, and every site is a wrapped
    comment or a joined f-string piece, so the erasure has to keep each character that
    carries structure: the NEWLINE, because the node windows are read by line number and a
    control that shifted them would be grading different lines than the live check reads;
    the `"` , because an f-string piece whose closing quote is erased runs on to the next
    one and the mutated file stops being Python; and the `#`, for the same reason in a
    comment. Everything else becomes a space — including an `f` prefix, which is a plain
    string with no prefix, and still parses.
    """
    return "".join(ch if ch in '\n"# ' else " " for ch in cut)


def _watch_105_spans(text: str, tree: ast.AST | None = None
                     ) -> dict[str, tuple[int, int]]:
    """Every region of this file that carries #105's rationale, as `{name: (start, end)}`.

    Spans and not slices because the controls cut a SITE out of the file they then scan: a
    control that assembled its own copy of a window would be grading its own reconstruction
    instead of the window the live check reads, which is the lesson #3777 records about
    copying a control. `tree` is the syntax tree to find the three nodes in — the controls
    preserve the file's line count, so one parse answers for all of them.
    """
    out: dict[str, tuple[int, int]] = {}
    for label, start, end in _WATCH_105_COMMENTS:
        assert text.count(start) == 1, (
            f"{label}: its start literal occurs {text.count(start)} times, so the window "
            f"this scan reads is no longer the note the rationale lives in")
        i = text.index(start)
        j = text.find(end, i + len(start))
        assert j > i, f"{label}: its end literal {end!r} never follows its start"
        out[label] = (i, j)
    lines = text.splitlines(keepends=True)
    starts = [0]
    for line in lines:
        starts.append(starts[-1] + len(line))
    if tree is None:
        tree = ast.parse(text)
    for name in _WATCH_105_NODES:
        fn = [n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == name]
        assert len(fn) == 1, (
            f"{name} is defined {len(fn)} times in this file, so the scan has no single "
            f"node to read and cannot tell a retype from a duplicate")
        doc = fn[0].body[0]
        assert (isinstance(doc, ast.Expr) and isinstance(doc.value, ast.Constant)
                and isinstance(doc.value.value, str)), (
            f"{name} has no docstring: its rationale was deleted rather than retyped, and "
            f"an exception with no stated reason is an exception someone removes")
        out[f"{name} (docstring)"] = (starts[doc.lineno - 1], starts[doc.end_lineno])
        out[f"{name} (assert message)"] = (starts[doc.end_lineno], starts[fn[0].end_lineno])
    return out


def _watch_105_findings(text: str, tree: ast.AST | None = None) -> list[str]:
    """What is wrong with `text` as the home of #105's rationale. Empty means correct.

    One function for the live check and for every control, because a control that
    re-implemented the scan it is testing would pass on a file the live asserts had simply
    failed to look at — the reason #3777 gives for `_body_105_cadence_findings`.
    """
    flat = _watch_105_prose(text)
    found = [f"the retired statement {head + tail!r} is in the file again"
             for head, tail in _WATCH_105_RETIRED
             if head + tail in text or head + tail in flat]
    for label, (i, j) in _watch_105_spans(text, tree).items():
        prose = _watch_105_prose(text[i:j])
        if _WATCH_105_WHY not in prose:
            found.append(f"{label} no longer states {_WATCH_105_PROBE_WHY} and not the "
                         f"field (looked for {_WATCH_105_WHY!r})")
        if not _WATCH_105_READS_WEEKLY.search(prose):
            found.append(f"{label} no longer states that the task file's `frequency:` "
                         f"field reads weekly (looked for the shape "
                         f"{_WATCH_105_READS_WEEKLY.pattern!r})")
        if _WATCH_105_MOVED not in prose:
            found.append(f"{label} no longer {_WATCH_105_PROBE_MOVED} to #3782 closing "
                         f"(looked for {_WATCH_105_MOVED!r})")
    return found


def test_no_watch_105_rationale_says_the_field_is_frozen_or_owed():
    """#4097: the exception keeps its reason, in every site that ever carried one.

    `test_watch_105_cadence_is_the_module_not_its_frozen_field` grades #105's cadence row
    against `check_health_census` rather than against the job's `frequency:` field, and that
    is right for a reason of SURFACES: the task's `command:` runs that module, so what the
    module states is what a run carries, while a task file's field is what the scheduler
    would read. This file explained the same exception as a reason of CONSTRAINT — the field
    held behind the #724 rail, the move owed — and that was false the day it was last read:
    a person moved `frequency:` `daily` → `weekly` and #3782 closed on 2026-11-09. A
    rationale of that shape is not a cosmetic error, because its failure message is what the
    next pass reads; a message saying the field cannot move is how a legitimate future change
    to it gets refused, which is the harm #4097 was filed for.

    Both directions are pinned, over the EIGHT regions this file locates rather than copies:
    the two module-level notes, and the docstring AND the failure message of each of the
    three nodes in `_WATCH_105_NODES`.

    Absent: none of the five retired statements appears anywhere in this file, in raw source
    OR in the file's prose normalised onto one line. The second half is not decoration. Every
    rationale here is written across wrapped comment lines and joined f-string pieces, so a
    statement revived in the same layout is invisible to a raw substring scan — and to
    `git grep`, which is what #4097's acceptance check runs — and would then sit in the file
    with nothing reading it. Each phrase is joined from two literals in `_WATCH_105_RETIRED`,
    because this file is what the scan reads: a ban-list that spelled out what it forbids would
    fail the first assertion below, which is a claim that this file contains none of them.
    Joined, those five are the exact words the acceptance check greps for, so `git grep` over
    this file and this node ask the same question.

    Present, in each of the eight regions: the module-as-executed-surface reason
    (`_WATCH_105_WHY`), the field's VALUE attributed to the field (`_WATCH_105_READS_WEEKLY`,
    a shape and not the bare word `weekly` — the word names any cadence mentioned nearby,
    which is why #4097's first review refused it), and the fact that #3782 closed
    (`_WATCH_105_MOVED`).

    Six controls. Three prove the scan can fail:

      (a) a retired statement revived on one line at the seed site → the absence half names
          it; (b) the same statement revived ACROSS a line break → the normalised-prose half
          names it, which the raw half walks past; (c) the reason deleted at the seed site
          with nothing revived → the presence half fires ALONE and names that site, the
          difference between "the words are gone" and "the reasoning is gone".

    Three walk all eight regions and cut ONE probe out of each in turn — (d) the reason, with
    the layout-tolerant `_WATCH_105_WHY_RAW` because these sites wrap, (e) the value by
    erasing the word `weekly`, (f) the date by erasing `#3782` — and require a finding that
    names THAT region and complains about THAT probe, with no retired-statement finding and no
    complaint about the other two probes. Without the per-site walk, a scan that reads only
    the one place it was typed beside, or that fires on every site whatever was edited, would
    look identical from here; the first round of #4097 was refused for exactly that gap. Each
    mutation is `compile`d before it is scanned, because an erasure that stopped the file
    being Python would otherwise pass as a caught revivor. The region anchors keep their own
    uniqueness assertion inside `_watch_105_spans`; no seeded-window test is added, since a
    window this node built proves nothing about the window the live check reads — #3777's
    lesson about copying a control.
    """
    text = Path(__file__).read_text(encoding="utf-8")
    tree = ast.parse(text)
    findings = _watch_105_findings(text, tree)
    assert not findings, (
        "#105's cadence rationale has gone wrong in this file:\n"
        + "\n".join(f"  - {f}" for f in findings)
        + "\nThe row is graded against `check_health_census` because the job's own "
        "`command:` runs that module — the task file's field is a scheduler value, and it "
        "has read weekly since #3782 closed on 2026-11-09. Say that in every site: a "
        "rationale saying instead that the field is stuck instructs the next pass to "
        "refuse a legitimate change to it.")

    regions = _watch_105_spans(text, tree)
    assert len(regions) == 8, (
        f"the scan reads {len(regions)} rationale regions, not the 8 sites #4097 lists "
        f"(2 module notes + docstring and failure message of 3 nodes): {sorted(regions)}")

    assert text.count(_WATCH_105_SEED_SITE) == 1, (
        f"the control site is found {text.count(_WATCH_105_SEED_SITE)} times, so neither "
        "control below edits a known sentence and neither would prove anything")

    retired = _WATCH_105_RETIRED[0][0] + _WATCH_105_RETIRED[0][1]

    # (a) a revived retired statement, written on one line, must be caught by the absence
    # half. This is the shape `git grep` already sees.
    revived = text.replace(
        _WATCH_105_SEED_SITE,
        f"so its field is {retired} behind the #724 rail and `CADENCE`", 1)
    caught = [f for f in _watch_105_findings(revived, tree) if "retired statement" in f]
    assert caught, (
        f"the scan read a file holding the retired statement {retired!r} and reported "
        "nothing, so the absence half is vacuous and this prose would survive the next "
        "re-rot")

    # (b) the same statement wrapped across a line break — the layout every rationale in
    # this file actually uses, and the one a raw substring scan and `git grep` both miss.
    head, tail = _WATCH_105_RETIRED[0]
    wrapped = text.replace(
        _WATCH_105_SEED_SITE,
        f"so its field is {head}\n    {tail} behind the #724 rail and `CADENCE`", 1)
    assert head + tail not in wrapped, (
        "the wrapped revival is contiguous after all, so control (b) is testing the same "
        "thing control (a) tests and the normalised-prose half is unproved")
    caught_w = [f for f in _watch_105_findings(wrapped) if "retired statement" in f]
    assert caught_w, (
        f"the scan read a file holding {retired!r} split across two lines and reported "
        f"nothing ({caught_w!r}), so a retired statement revived the way this file's prose "
        "is written would pass — and `git grep` would agree that it is absent")

    # (c) the reason deleted and nothing revived must be caught by the presence half alone —
    # the difference between "the words are gone" and "the reasoning is gone", which is what
    # clause 2 of #4097 actually requires.
    stripped = text.replace(_WATCH_105_SEED_SITE,
                            "so the module it watches states it and `CADENCE`", 1)
    bare = _watch_105_findings(stripped, tree)
    assert bare and not any("retired statement" in f for f in bare), (
        f"removing the stated reason from one site and reviving nothing gave {bare!r}, so "
        "the presence half cannot tell a deletion from a retype")
    assert any(_WATCH_105_SEED_LABEL in f for f in bare), (
        f"the control edited {_WATCH_105_SEED_LABEL} but the findings {bare!r} do not name "
        "it, so the scan is not reading the site it grades")

    # (d)–(f) every site, not only the seed site: cut one probe out of one region and demand
    # a finding that names that region and that probe and nothing else.
    for label, (i, j) in sorted(regions.items()):
        region = text[i:j]

        # (d) the reason, erased where this site itself writes it.
        why_hits = list(_WATCH_105_WHY_RAW.finditer(region))
        assert why_hits, (
            f"{label}: `_WATCH_105_WHY_RAW` matched no wording here, so this control has no "
            "sentence to cut — either the site stopped stating the reason or the pattern "
            "stopped describing how it is written")
        no_why = text[:i] + _WATCH_105_WHY_RAW.sub(
            lambda m: _watch_105_blanked(m.group(0)), region) + text[j:]
        compile(no_why, "<no_why>", "exec")
        fired = _watch_105_findings(no_why, tree)
        mine = [f for f in fired if label in f]
        assert any(_WATCH_105_PROBE_WHY in f for f in mine), (
            f"erasing the reason from {label} gave {fired!r}: the scan did not notice the "
            "one thing that site exists to say")
        assert not any(_WATCH_105_PROBE_VALUE in f or _WATCH_105_PROBE_MOVED in f
                       for f in mine), (
            f"erasing only the reason from {label} also lost its value or its date "
            f"({mine!r}), so the two halves of a site are not graded separately")
        assert not any("retired statement" in f for f in fired), (
            f"erasing prose from {label} manufactured a retired statement ({fired!r}); the "
            "absence half is matching something it should not")

        # (e) the field's value, by erasing the word the value takes.
        assert _WATCH_105_WEEKLY in region, (
            f"{label}: the word {_WATCH_105_WEEKLY!r} never appears, so the value probe "
            "below has nothing to erase and its pass would prove nothing")
        no_value = text[:i] + region.replace(_WATCH_105_WEEKLY, "`another cadence`") \
            + text[j:]
        compile(no_value, "<no_value>", "exec")
        fired = _watch_105_findings(no_value, tree)
        mine = [f for f in fired if label in f]
        assert any(_WATCH_105_PROBE_VALUE in f for f in mine), (
            f"{label} had every mention of {_WATCH_105_WEEKLY!r} erased and the scan still "
            f"found nothing wrong ({fired!r}) — the value probe is being satisfied by prose "
            "that says nothing about what #105's `frequency:` reads")
        assert not any(_WATCH_105_PROBE_WHY in f or _WATCH_105_PROBE_MOVED in f
                       for f in mine), (
            f"erasing only the value from {label} also lost its reason or its date "
            f"({mine!r}), so the probes are not independent")

        # (f) the date, by erasing the item the agreement is dated by.
        assert _WATCH_105_MOVED.split()[0] in region, (
            f"{label}: it never names {_WATCH_105_MOVED.split()[0]!r}, so the moved probe "
            "below has nothing to erase and its pass would prove nothing")
        no_moved = text[:i] + region.replace(_WATCH_105_MOVED.split()[0], "that item") \
            + text[j:]
        compile(no_moved, "<no_moved>", "exec")
        fired = _watch_105_findings(no_moved, tree)
        mine = [f for f in fired if label in f]
        assert any(_WATCH_105_PROBE_MOVED in f for f in mine), (
            f"{label} had its item number erased and the scan found nothing wrong "
            f"({fired!r}), so a site that stops dating the agreement is not caught")
        assert not any(_WATCH_105_PROBE_WHY in f or _WATCH_105_PROBE_VALUE in f
                       for f in mine), (
            f"erasing only the date from {label} also lost its reason or its value "
            f"({mine!r}), so the probes are not independent")


#: Where the other half of #4097 clause 3 lives: the sibling module that must keep reading
#: the same two constants out of the same module rather than copying their values.
_WATCH_105_SIBLING = Path(__file__).resolve().parent / "test_check_health_census.py"


def test_watch_105_cadence_pin_still_reads_both_constants_off_the_module():
    """#4097 clause 3: the exception survived the retype, and still reads the module.

    The retype is only safe if the teeth underneath it are the ones #3777 grew. The node
    keeps its identifier because `architecture/autonomy-jobs.md` names it in its §Review log
    (:2178), so renaming it would make a code-only diff false — but the identifier is the
    cheap half. The load-bearing property is WHERE #105's expected cadence and journal come
    from: if they were ever retyped as the literals `weekly` and
    `check_health_census.jsonl`, the node would go on passing while `CADENCE` and
    `JOURNAL_NAME` moved out from under the doc, which is the drift this pin exists to catch.
    So the source of that one node is read back and required to name `CHC.CADENCE` and
    `CHC.JOURNAL_NAME` — attributes of the imported module, not strings — and to contain none
    of the helpers above: a node whose assertions had migrated into this file's prose scan
    would keep its green result and lose the constant-coupling.

    Coupling means coupling in both files, so the sibling module is read as text and must still
    name both attributes off that import — `shipped = CHC.CADENCE.split(" ")[0]` and
    `assert CHC.JOURNAL_NAME in description` are the two lines where it does. It is read, never
    imported nor executed: `test_the_cadence_pin_reads_only_the_tracked_doc_and_values_typed_here`
    scans the nodes that go looking for a cadence for filesystem calls and vault constants, and
    executing another test module from inside this one would be a side effect no one asked for.

    So what reddens a rename, in either file, is the attribute lookup itself: `CHC.CADENCE` and
    `CHC.JOURNAL_NAME` stop resolving and each module dies at that line. Neither file seeds a
    rename to prove it, and this docstring does not claim one is seeded — what this node adds is
    that both files are still holding the lookup, which is the property a future edit removes by
    retyping a value rather than by renaming a constant.
    """
    text = Path(__file__).read_text(encoding="utf-8")
    tree = ast.parse(text)
    fn = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
          and n.name == "test_watch_105_cadence_is_the_module_not_its_frozen_field"]
    assert len(fn) == 1, (
        f"`test_watch_105_cadence_is_the_module_not_its_frozen_field` is defined {len(fn)} "
        "times: the fleet doc cites it by name, and clause 3 of #4097 keeps the identifier "
        "for exactly that reason")
    body = ast.get_source_segment(text, fn[0])
    assert body, (
        "`ast.get_source_segment` returned nothing for the node, so this pin had no source "
        "to read and would have asserted an absence it never looked at")

    for attr in ("CADENCE", "JOURNAL_NAME"):
        assert f"CHC.{attr}" in body, (
            f"the #105 cadence node no longer reads `CHC.{attr}` from the module, so renaming "
            f"that constant stops reddening this file — the value is presumably typed here as "
            "a literal now, which is the drift #3777 grew this pin to catch")
    for displaced in ("_WATCH_105_WHY", "_watch_105_findings", "read_text"):
        assert displaced not in body, (
            f"the #105 cadence node now mentions {displaced!r}, i.e. its assertion migrated "
            "into this file's prose scan; a node that passes on prose instead of on the "
            "module's constants has lost the coupling #4097 clause 3 exists to keep")
    assert _WATCH_105_MOVED in body, (
        "the node's own prose no longer dates the agreement to #3782 closing, so the reason "
        "it grades the module is back to being unstated")

    sibling = _WATCH_105_SIBLING.read_text(encoding="utf-8")
    for attr in ("CADENCE", "JOURNAL_NAME"):
        assert f"CHC.{attr}" in sibling, (
            f"tests/test_check_health_census.py no longer names `CHC.{attr}`, so the module "
            f"and this file stopped sharing one source for that value — renaming it would "
            "now redden at most one of them, and the doc would agree with whichever did not")


def test_the_doc_no_longer_states_that_the_seven_have_no_entry():
    """#2630 clause 4. The §intro said, in 2026-10-12's own words, that the seven
    task files exist "with no entry anywhere in this document". Once the entries
    exist that sentence is false, and a false disclaimer is worse than none: a
    reader who met #93 in §Watch the machinery and then read the intro would conclude
    the section was describing a job that does not exist.

    The probe is the disclaimer's own phrase, and the control beside it is the group
    name — proving the grep resolved against a document that does name the seven, so
    the absence below cannot be the shape of a failed search.
    """
    live = _flat(_live_prose())
    for stale in ("no entry anywhere in this document",
                  "have no entry here at all",
                  "Seven task files exist"):
        assert stale not in live, (
            f"live prose still says the seven are undocumented ({stale!r}); the "
            f"§Review log may keep the claim, being dated, and does")
    assert "Watch the machinery" in live, (
        "positive control failed: no live sentence names the group holding #91–#97, "
        "so the three absences above would prove nothing")


#: Cardinal numbers spelled the way the #100 row spells its arm count. Finite on purpose,
#: and the node that reads it refuses a tuple this map does not cover: an unspelled count
#: must be a red node naming the number it cannot spell, never a green node that quietly
#: stopped comparing the row to the module. The count this file exists to catch is one that
#: moved and left the sentence behind, and a check that evaporates on the ninth arm is that
#: same defect wearing a test.
_ARM_COUNT_WORDS = {
    2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 7: "seven",
    8: "eight", 9: "nine", 10: "ten", 11: "eleven", 12: "twelve",
}


def _arm_count() -> int:
    """How many arms `scripts/eval_instrument_index.py` declares, read from the module.

    Imported the way `_index_arm_job_ids` imports it, for the same reason: the number the
    #100 row states is a property of that tuple, so grading it against a number typed into
    this file means the row and its grader can each drift from the module and from each
    other. #3541 filed the node that uses this when the tuple held eight; #3886 grew it to
    nine on 2026-11-07 (`52bd12e1`) and the row followed it in `4a6ad5a0`, and the
    hard-coded word left in the test was then the stale sentence — the row was right and
    this file was red.
    """
    import sys

    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from scripts import eval_instrument_index as eii

    assert eii.INSTRUMENTS, (
        "eval_instrument_index.INSTRUMENTS is empty, so no arm count in the doc can be "
        "graded against it")
    return len(eii.INSTRUMENTS)


def test_the_instrument_index_row_counts_eight_arms_and_the_lag_journal_names_its_reader():
    """#3541 clause 5. Two sentences in the §Watch the machinery table were false on
    this change's path, and neither was graded by anything: the #100 row counted
    "the seven instruments' own artifacts" while #3541 was adding the eighth, and the
    #101 row described `gate_to_land_lag.jsonl` as "a file that does not exist yet,
    because the job has never run" when it had held dated rows since
    `2026-10-22T08:01:57+00:00`. `tests/test_autonomy_jobs_doc_claims.py:181` pinned
    only four tokens for #101 (`daily`, the script name, the journal name, `re-sort`),
    so both lay flat.

    Three things are pinned here, all against the same two table rows the per-job
    grader reads:

    * the #100 row counts as many instruments as the publisher's `INSTRUMENTS` tuple
      holds, spelled with that cardinal, and lists the lag journal among the artifacts
      it reads — so the count cannot silently lag the table again, and equally cannot
      run ahead of the module;
    * the #101 row names the instrument it feeds — `gate_to_land_lag`, read by #100 —
      so the output cell says who consumes the journal rather than leaving it a
      dangling file;
    * the never-run / does-not-exist-yet phrasing is gone from that row, by this
      file's own `_NEVER_RUN` pattern, and the row instead carries a command
      (`wc -l < …/gate_to_land_lag.jsonl`) a reader can re-derive the streak with.

    The control is the row's own journal name: `gate_to_land_lag.jsonl` must still be
    in the #101 row, so the two absences below are a corrected sentence and not a row
    that stopped describing the job at all.

    The count is derived (`_arm_count`), which is the whole point of the first bullet and
    the reason it went red here: #3886 registered the ninth arm on 2026-11-07 and
    `4a6ad5a0` moved the row's word to nine, while this node still asserted the word
    "eight" — the doc became true and the test became the stale one. Renaming the node to
    say nine would install the same time bomb in the identifier, so the eight in its name
    is a filing stamp, like the seven in
    `test_the_seven_add_no_dependency_edge_and_the_fleet_arithmetic_moves_once`: it names
    the change that filed the node, and every live count below comes from the module. The
    id is also what the `red-tree` frontmatter and `close_healed_red_tree_at_pickup` key
    a re-run on, so it stays put.
    """
    count = _arm_count()
    word = _ARM_COUNT_WORDS.get(count)
    assert word, (
        f"the publisher declares {count} arms and _ARM_COUNT_WORDS spells up to "
        f"{max(_ARM_COUNT_WORDS)}; add the word rather than relaxing the assertion — a "
        "row that states no checkable count is the sentence #3541 was filed for")

    row100 = _flat(_watch_row("#100"))
    assert f"{word} instruments" in row100, (
        f"the #100 row must count the {count} instruments the publisher now reads "
        f"(`INSTRUMENTS` in scripts/eval_instrument_index.py is {count} long); it said: "
        f"{row100[:200]}")
    stale = sorted(f"{w} instruments" for n, w in _ARM_COUNT_WORDS.items()
                   if n != count and f"{w} instruments" in row100)
    assert not stale, (
        f"the #100 row also counts {stale[0]!r} while the publisher's own table declares "
        f"{count}; one tuple cannot have two cardinals, which is the class of false "
        "sentence #3541 fixed when it found the row saying seven at eight")
    assert "gate_to_land_lag.jsonl" in row100, (
        "the #100 row must NAME the lag-journal artifact it reads, not merely count it — "
        "a count without the path is the sentence #3541 was fixing")

    row101 = _flat(_watch_row("#101"))
    assert "gate_to_land_lag.jsonl" in row101, (
        "positive control failed: the #101 row no longer names the journal, so the "
        "two absences below would only prove the row stopped describing the job")
    assert "gate_to_land_lag" in row101 and "#100" in row101, (
        "the #101 row must name the instrument its journal becomes and the job that "
        "reads it; the output cell is where a reader finds out the journal is not a "
        f"dangling file: {row101[:200]}")
    stale = [pat for pat in ("does not exist yet", "has never run", "never ran")
             if pat in row101]
    assert not stale, (
        f"the #101 row again says {stale[0]!r} about a journal that has held dated "
        "rows since 2026-10-22T08:01:57+00:00; #2805's rule is that a run-state "
        "claim carries its date and its command, and this row now carries "
        "`wc -l < ~/.local/state/lloyd-automod/gate_to_land_lag.jsonl`")
    assert "wc -l" in row101, (
        "the #101 row's existence claim must be re-derivable by a reader holding "
        "only the row")


def test_the_departed_paper_digests_hold_no_membership_row():
    """#2630 clause 5, the defect that is the seven's mirror image. #87 #88 #89 are
    named in the functions row, the write-authority row and the §Ingest heading as
    live members that "write into `knowledge/` unattended", while no `87-*.md`,
    `88-*.md` or `89-*.md` exists in `~/obsidian/autonomy/` or its `_archived/`
    (verified 2026-10-12) — so the tables named jobs that cannot run, in the one
    document whose bargain is membership.

    #90 is the control: created in the same fortnight, still a live task file, still
    listed. If the control fails, the tables have stopped parsing and every absence
    asserted here is vacuous — which is the failure mode this file's own docstring
    calls out for a 0-hit grep.
    """
    text = _text()
    funcs, tiers = _table(FUNCTIONS_HEADER), _table(TIERS_HEADER)
    grouped = [i for ids, _ in funcs.values() for i in ids]
    tiered = [i for ids, _ in tiers.values() for i in ids]
    assert "#90" in grouped and "#90" in tiered, (
        "positive control: #90 is in neither table, which means both stopped parsing "
        "— the trio's absence below would then prove nothing")
    for job in DEPARTED:
        assert job not in grouped, (
            f"{job} is still a member of a function row; its task file is gone from "
            f"`~/obsidian/autonomy/` and from `_archived/`")
        assert job not in tiered, (
            f"{job} is still granted write authority in a doc that claims its "
            f"membership is complete")
        assert not re.search(rf"^\| {job} \|", text, re.M), (
            f"{job} still has a per-job row claiming a cadence for a job that has no "
            f"task file to carry it")
    ingest = next(v for k, v in funcs.items() if k.startswith("[Ingest]"))
    assert ingest[0] == ["#68", "#30", "#53"], (
        f"the Ingest row reads {ingest[0]}; the trio's ids have to leave the row, not "
        f"just its count")
    heading = re.search(r"^## Ingest: (.+)$", text, re.M)
    assert heading and _ids(heading.group(1)) == ["#68", "#30", "#53"], (
        f"the §Ingest heading still decorates itself with {_ids(heading.group(1)) if heading else 'no heading'}; "
        f"`test_every_groups_heading_row_link_and_id_list_agree` would catch the "
        f"mismatch too, but only once the row is wrong as well")


def test_the_seven_add_no_dependency_edge_and_the_fleet_arithmetic_moves_once():
    """#2630's bound on itself — listing arrivals must not invent wiring — plus #4094.

    The name's seven is a filing stamp, for the reason given at length on
    `test_the_instrument_index_row_counts_eight_arms_and_the_lag_journal_names_its_reader`:
    the number names the change that filed the node (#2630's arrivals #91–#97, none of which
    declares `depends_on` — the §Watch-the-machinery control below still enforces that), and
    every live count below is measured. What did NOT survive is the roster its docstring
    enumerated beside the stamp: the parent list the route returned on 2026-10-12, ten ids
    long, which this node recited as fact. #4094 re-measured the route on 2026-11-16 and it
    answers **53** tasks, of which exactly **twelve** declare a parent: #39, #40, #42, #47,
    #48, #51, #57, #58, #74, #82, #83, #98. The two the recited roster missed are #82
    (`82-nightly-retrieval-eval.md`, which has declared `depends_on: 81` since the vault
    commit `a01fa34f` 2026-10-29, both jobs armed) and #98 (`98-retag-untagged-facts.md`,
    which declares `depends_on: 24`). So 53 − 41 = 12 is the diagram's arrow count.

    The binding does what it always did — denominator, no-dependency count and arrows move
    in one edit or this fails — which is exactly what #4094 shows was missing: this pair was
    re-dated from 29 of 39 (2026-10-12) to 41 of 53 without the picture being redrawn by one
    arrow, because re-dating a sentence is one edit and redrawing a diagram is another. A lag
    of two edges is what a lag of ten looks like.
    """
    edges = _diagram_edges()
    assert edges == WIRING_EDGES, (
        f"the wiring diagram reads {sorted(edges)}, not the twelve edges verified "
        f"2026-11-16 {sorted(WIRING_EDGES)} — none of #91–#97 declares a parent, so "
        f"none of them belongs in this picture, and #82 and #98 do")
    grouped = {f"#{job}" for job in WATCH_JOBS}
    assert not (grouped & {e for pair in edges for e in pair}), (
        f"the diagram drew an edge for one of {sorted(grouped)}; every file in "
        f"`WATCH_JOBS` reads `depends_on` 0 — #100 and #101 verified on 2026-10-17 — "
        f"so none of them belongs in this picture")
    funcs = _functions_section()
    m = re.search(r"\b(\w+) of the (\w+) tasks\b", _flat(funcs))
    assert m, "§The wiring no longer counts the jobs that declare no dependency"
    without, fleet = _num(m.group(1)), _num(m.group(2))
    assert fleet == 53, (
        f"the doc counts a fleet of {fleet} while `GET /api/autonomy/tasks` parsed 53 "
        f"tasks on 2026-11-16, #91–#97 included — the denominator is the thing "
        f"#1520 clause 3 pinned two sections together over")
    assert fleet - without == len(edges), (
        f"{fleet} − {without} = {fleet - without} but the diagram draws {len(edges)} "
        f"edges; a job joining §Watch the machinery adds no parent, so the two "
        f"numbers move together or the sentence and the picture part company")


#: A superseded fleet measurement or parent roster, still spelled as fact in this
#: file's own prose. Each pattern puts its own leading digit pair in a character class —
#: `3[9]`, not the bare two characters — because the needle is written into the very source
#: it greps: a plain phrase here would match its own spelling two lines below and the node
#: could never pass. With the class, this file contains `3[9]` where the pattern wants `39`,
#: so only a genuine recitation matches. The node's own docstring is written around the same
#: constraint, and both the phrase and the ten-id roster are referred to rather than quoted.
_STALE_ROUTE_FIGURES = (
    re.compile(r"parsed 3[9]\b"),
    re.compile(r"3[6] parsed tasks\b"),
    re.compile(r"3[6] tasks with \d+ declaring\b"),
    re.compile(r"\(39, 40, 42, 47, 48, 51, 57, 58, 74, 8[39]\)"),
)


def test_no_prose_in_this_file_recites_a_superseded_fleet_measurement():
    """#4094 clause 5, on this file itself.

    The drift #4094 filed was not only the doc's. This file carried, as fact, the ten-id
    parent roster the route returned on 2026-10-12 in one docstring, that same
    thirty-nine-task denominator in a failure message two nodes away, and a
    thirty-six-task figure in another — three superseded measurements, each already stale
    twice over by the day the item was filed, while the node wrapped around each one stayed
    green. A number in prose is graded by nothing: the assertion beside it checks the DOC, so
    this file's own provenance text was the one measurement in the repo with no instrument on
    it.

    Hence this node, which is the clause in the shape the clause states it — the file's
    source must contain no such figure. It reads its own module's source rather than a
    fixture, because the artefact under test is this file's prose and nothing else. The
    docstring above therefore names the stale denominators spelled out, not transcribed: a
    needle quoted verbatim matches itself, and the node would fail on its own explanation of
    what it forbids. The twelve ids the arithmetic node's docstring now carries are checked
    here positively as well — a re-date that moves the assertion and leaves the roster behind
    is the exact half-edit that made the old one wrong.
    """
    src = Path(__file__).read_text(encoding="utf-8")
    for pattern in _STALE_ROUTE_FIGURES:
        hits = pattern.findall(src)
        assert not hits, (
            f"this file recites {pattern.pattern!r} {len(hits)} time(s) as though it were "
            f"a current measurement — /api/autonomy/tasks answers 53 tasks with 12 "
            f"declaring `depends_on` (2026-11-16), so move the superseded figure to "
            f"§Review log in architecture/autonomy-jobs.md, where a dated record belongs, "
            f"instead of letting it stand beside an assertion that has moved on")

    roster = test_the_seven_add_no_dependency_edge_and_the_fleet_arithmetic_moves_once.__doc__ or ""
    measured = ["#39", "#40", "#42", "#47", "#48", "#51", "#57", "#58", "#74",
                "#82", "#83", "#98"]
    absent = [job for job in measured if job not in roster]
    assert not absent, (
        f"the arithmetic node's docstring no longer names the twelve parents measured "
        f"2026-11-16 — {absent} missing — so the node's assertion may still be true while "
        f"the prose beside it lists a roster the route stopped returning")


#: A claim that some id is the fleet's newest, as the doc writes it in §The
#: functions' numbering note and in §The wiring's parenthetical. `is` and not `was`:
#: the §Review log and the wiring note both keep superseded newest-ids in the past
#: tense on purpose, and those are records rather than current claims.
_NEWEST_CLAIM = re.compile(r"#(\d+)[^.]*\bis the newest\b")


def test_the_2881_pair_is_listed_once_in_each_table_and_the_watch_row_agrees():
    """#2881 clause 1, gradable without the vault.

    `test_every_live_task_file_is_named_once_in_each_membership_table` is the real
    reconciler and carries `@live_vault`, so the gate never runs it
    (`pytest.ini:10-13`) and #100/#101 were invisible to every node here: symmetric
    omission passes `test_every_job_has_one_function_and_exactly_one_write_tier`,
    which is how #2630, #2813 and #2881 all happened. This pins the two ids the same
    file can check — exactly one row apiece in each table, and the §Watch the
    machinery row agreeing with `WATCH_JOBS`, so the group's membership, the two
    tables and the entry rows cannot drift apart silently. #36 is asserted present
    rather than absent: the repair adds rows, and a repair that deleted a row to make
    a count agree would fail here as loudly as one that duplicated the pair.
    """
    funcs = _table(FUNCTIONS_HEADER)
    # The same two parses `test_every_live_task_file_is_named_once_in_each_membership_table`
    # feeds its reconciler, so this node's id sets are the ones the vault-side check
    # compares against the directory and not a second reading of the tables.
    grouped, tiered = (ids for _, ids in _membership_tables())   # functions, tiers
    assert sorted(grouped) == sorted(tiered), (
        "the two membership tables name different id sets; symmetric omission is the "
        "one drift `test_every_job_has_one_function_and_exactly_one_write_tier` "
        "cannot see, and it is how all three of #2630, #2813 and #2881 arrived")
    for job in ("#100", "#101"):
        assert grouped.count(job) == 1, (
            f"{job} appears {grouped.count(job)} times in the function table; #2881 "
            f"is one row per live task file in each table, counting #98's and #99's "
            f"`status: draft` as membership and not as arming")
        assert tiered.count(job) == 1, (
            f"{job} appears {tiered.count(job)} times in the write-authority table, "
            f"which is the doc's answer to what that job may do unattended")
    assert "#36" in grouped and "#36" in tiered, (
        "#36 lost its row: the ghost exemption in the reconciler is the reason it "
        "keeps one row in each table, so a repair that dropped it to fix a count "
        "would not also be a repair that kept the tables symmetric")
    watch = next(v for k, v in funcs.items() if k.startswith("[Watch the machinery]"))
    assert sorted(watch[0]) == sorted(f"#{j}" for j in WATCH_JOBS), (
        f"§Watch the machinery's row lists {sorted(watch[0])} while `WATCH_JOBS` "
        f"holds rows for {sorted(f'#{j}' for j in WATCH_JOBS)} — the heading node "
        f"checks the row against the heading, and only this one ties the group to "
        f"the entries and tiers typed above")


def test_the_3012_pair_is_listed_once_in_each_table_and_the_bound_reaches_it():
    """#3012 clauses 1, 2 and 4, gradable without the vault.

    `test_every_live_task_file_is_named_once_in_each_membership_table` is the real
    reconciler and carries `@live_vault`, so the gate has never run it and #102
    (`find-all-arms-run`) and #103 (`code-rules-census-weekly`) were invisible to every
    node in this file — the same blindness #2630, #2813 and #2881 each arrived through.
    What #2881's node above already pins for any pair the two dicts carry — both tables
    naming one id set, and §Watch the machinery's row agreeing with `WATCH_JOBS` — is not
    repeated here. This adds only what nothing else reads: the two ids present in both
    tables exactly once each, each sitting in the ONE tier this round assigned it by name,
    and the numbering note's ceiling reaching the higher id.

    The `orphan` check is #3012's own shape: a task file that exists and a membership
    table that never heard of it. That asymmetry, not the symmetric pair of omissions the
    equality check above is for, is what let the 2026-10-19 Pre-Flight be the discovery.
    """
    tiers = _table(TIERS_HEADER)
    grouped, tiered = (ids for _, ids in _membership_tables())
    orphan = [j for j in ("#102", "#103") if j not in grouped or j not in tiered]
    assert orphan == [], (
        f"{orphan} is named by neither membership table; both ids have a live task "
        f"file, and the gate cannot see that because the node that reads the "
        f"directory is `@live_vault`")
    for job in ("#102", "#103"):
        assert grouped.count(job) == 1, (
            f"{job} appears {grouped.count(job)} times in the function table; #3012 "
            "is one row per live task file in each table, and both files sit "
            "`status: draft`, which is membership and not arming")
        assert tiered.count(job) == 1, (
            f"{job} appears {tiered.count(job)} times in the write-authority table, "
            "which is the doc's answer to what that job may do unattended")
    # Clause 2 named rather than inferred from `WATCH_TIER`: the two ids' tiers split in
    # this round, and the split is the table's own question — may it write while nobody
    # is watching — so a silent re-tier would change the doc's claim about a job's
    # authority without changing a single row count anywhere else.
    for job, tier in (("#102", "Reports only"),
                      ("#103", "Writes durable state unattended")):
        home = [t for t, (ids, _) in tiers.items() if job in ids]
        assert home == [tier], (
            f"{job} sits in {home} instead of exactly [{tier!r}]. #102 publishes a "
            "measurement table of its own under `eval/measurements/` and files nothing, "
            "so its write is its report; #103 drives a census script that opens a "
            "backlog item on a hit tree, which is #92/#93/#99's shape. A job moving "
            "tiers moves that row's count column too, which "
            "`test_every_tier_row_count_equals_the_ids_listed_beside_it` holds.")
    typed = re.search(r"(\d+)\s+through\s+(\d+)\s+or beyond", _numbering_note())
    assert typed, (
        "the numbering note no longer states a floor and an open ceiling as "
        "`<low> through <high> or beyond`, so nothing here can hold that bound up "
        "against the fleet")
    newest = int(typed.group(2))
    assert newest >= 103, (
        f"the numbering note's typed ceiling is #{newest} while #103 has a row in both "
        f"tables. `test_the_numbering_note_bounds_the_numbering_without_naming_"
        f"the_ceiling` deliberately accepts any ceiling — naming a live highest id "
        f"would make every future filing red, which is #3012's own failure mode — so "
        f"the bound has to be held up to the fleet from somewhere other than itself")


def test_the_3592_arrival_is_listed_once_in_each_table_and_bound_entropy_holds_its_row():
    """#3592 clauses 1, 2 and 3, gradable without the vault.

    `test_every_live_task_file_is_named_once_in_each_membership_table` is the real
    reconciler and carries `@live_vault`, so the gate has never run it and #104
    (`artcraft-repo-sync`, filed 2026-10-29) reached the fleet's directory with no entry
    anywhere in this document — the same blindness #2630, #2813, #2881 and #3012 each
    arrived through, and the reason the 2026-10-30 Pre-Flight was the discovery rather
    than a person. Clause 4 and clause 5 are pinned by nodes already in this file, and
    are cited below rather than restated: the two tables naming one and the same id set
    and §Watch the machinery's row equal to `WATCH_JOBS`
    (`test_the_2881_pair_is_listed_once_in_each_table_and_the_watch_row_agrees`, whose
    own docstring is the argument for why that equality has to be typed here and not
    derived), the per-job §Watch rows
    (`test_the_watch_group_table_holds_one_row_per_live_job_and_no_others`) and each
    tier row's count column (`test_every_tier_row_count_equals_the_ids_listed_beside_it`).
    What this node adds is what nothing else reads: that #104 is in both tables once,
    sits in the ONE tier this round assigned it, is declared by exactly one group
    heading, and that the section holding it states its cadence, its reads, its artefact
    and its prohibition. It also carries clause 5's spelled-count conjunct, which had no
    pin before this round: §Bound entropy stated no member count at all, so the
    assertion below derives one from the heading instead of typing it beside the prose —
    the only form of it that reddens when the heading grows again.

    §Bound entropy and not §Watch the machinery is the placement, and the assertion
    says why: the Watch group is held by rosters typed inside this file, so admitting
    #104 there would need a `WATCH_JOBS` entry plus four probe phrases in the same diff,
    and the group's prose defines it as jobs that read the machinery and report — which
    a job advancing branch pointers in `~/Projects/ArtCraft` is not.
    """
    text = _text()
    funcs, tiers = _table(FUNCTIONS_HEADER), _table(TIERS_HEADER)
    grouped, tiered = (ids for _, ids in _membership_tables())
    absent = [name for name, ids in (("function", grouped),
                                     ("write-authority", tiered))
              if "#104" not in ids]
    assert absent == [], (
        f"#104 has no row in the {absent} membership table. Its task file is live "
        "(`status: up_next`, `frequency: daily`) and dispatch reads the directory, so "
        "the job runs while this document claims its membership is complete — #2630's "
        "omission for #91\u2013#97, one id later")
    assert grouped.count("#104") == 1, (
        f"#104 appears {grouped.count('#104')} times in the function table; the bargain "
        "is one row per live task file, and a repair that duplicated it to fill a cell "
        "would not be a repair")
    assert tiered.count("#104") == 1, (
        f"#104 appears {tiered.count('#104')} times in the write-authority table, which "
        "is the doc's answer to what that job may do unattended")

    # Clause 2's tier named rather than inferred, the way #3012 names its two: a silent
    # re-tier changes what the doc claims this job may do while every count column but
    # that one row's stays correct.
    home = [tier for tier, (ids, _) in tiers.items() if "#104" in ids]
    assert home == ["Reports only"], (
        f"#104 sits in {home} instead of exactly ['Reports only']. One `sync.sh` run "
        "advances branch pointers in `~/Projects/ArtCraft`, files nothing and appends "
        "nothing to any store the fleet or a human reads back as the system's record, "
        "which is the unit these rows are built out of \u2014 #102's shape two rows up. "
        "A move upward is a claim that it writes durable state.")

    names = [label.split("]")[0].lstrip("[").strip() for label in funcs]
    declared = []
    for name in names:
        m = re.search(rf"^## {re.escape(name)}: (.+)$", text, re.M)
        assert m, f"the function table names a {name!r} group with no `## {name}:` heading"
        if "#104" in _ids(m.group(1)):
            declared.append(name)
    assert declared == ["Bound entropy"], (
        f"#104 is declared by {declared} of {len(names)} group headings; clause 3 is "
        "exactly one, and \u00a7Bound entropy\u2019s stated purpose \u2014 stop the stores "
        "rotting or growing without limit \u2014 is the one a clone falling behind upstream "
        "falls inside")

    rows = [ln for ln in text[text.index("## Bound entropy:"):].split("\n## ", 1)[0]
            .splitlines() if ln.strip().startswith("| #104 |")]
    assert len(rows) == 1, (
        f"\u00a7Bound entropy holds {len(rows)} `| #104 |` rows; the heading\u2019s member list "
        "and the section\u2019s rows are one claim stated twice, and two rows for one task "
        "file is the drift in the other direction")
    # The cadence goes through the same reader the cadence pin uses, so this node and
    # that one cannot disagree about what the cell says.
    assert _cadence_rows(text, "Bound entropy")["#104"] == "daily", (
        "\u00a7Bound entropy\u2019s #104 row states a cadence other than the `frequency: "
        "daily` its task file declares \u2014 the drift #3333 was filed for, arriving on the "
        "day the row was written")
    for token in ("sync.sh -j 6", "its upstream", "--ff-only", "artcraft sync:",
                  "never merge, rebase, stash, reset or force"):
        assert token in rows[0], (
            f"the #104 row never says {token!r}, so it omits one of the four things a "
            "group row owes its reader: the cadence, what it reads, what it leaves "
            "behind, and one thing it must not do. A row that only names a job is how "
            "the \u00a7Watch entries read before #2630 wrote them out")

    # Clause 5's spelled-count half, derived from the heading and not from the prose.
    # The count is the thing a person re-counts and forgets: this document said "#99
    # \u2026 is the newest" in the present tense while the directory already held #100 and
    # #101, and #104 is the third arrival since. A heading that gains a member has to
    # take the section's spelled count with it in the same commit, or the section is
    # wrong in the one way a reader cannot see.
    heading = re.search(r"^## Bound entropy: (.+)$", text, re.M)
    assert heading, (
        "\u00a7Bound entropy no longer opens with a `## Bound entropy:` heading, so the "
        "member count below is being read out of the wrong section")
    declared_ids = _ids(heading.group(1))
    section = text[heading.start():].split("\n## ", 1)[0]
    spelled = re.findall(r"\b(one|two|three|four|five|six|seven|eight|nine|ten|eleven|"
                         r"twelve|thirteen|fourteen|fifteen|sixteen) members\b",
                         section, re.I)
    assert spelled, (
        "\u00a7Bound entropy states no spelled-out member count, so clause 5\u2019s first "
        "conjunct rests on prose no node reads \u2014 the count has to be in the section "
        "and pinned here, not only in the heading")
    assert {_WORDS[w.lower()] for w in spelled} == {len(declared_ids)}, (
        f"\u00a7Bound entropy spells {sorted(set(spelled))} members while its heading "
        f"declares {len(declared_ids)} ids {declared_ids}; a member admitted and a count "
        "left stale is the move clause 5 exists to catch")


def test_no_live_sentence_calls_a_superseded_id_the_newest():
    """#2881 clause 4's prose half. The numbering note said "#99 … is the newest",
    in the present tense, while the directory already held #100 and #101 — the
    second time this file has had to retire a sentence of that shape (the wiring
    note's "#99 is the newest file" is its first), and the second time the floor
    beside it was the thing that outlived the id it named.

    The expectation is derived, not typed: the highest id either membership table
    names is what a present-tense newest-claim has to name. Past tense stays legal —
    §The wiring and §Review log keep the id each was written under, and rewriting
    dated prose would destroy the record #2813's entry is for.
    """
    listed = max(int(i[1:]) for ids, _ in _table(FUNCTIONS_HEADER).values() for i in ids)
    claims = [(int(m.group(1)), s) for s in _sentences(_live_prose())
              if (m := _NEWEST_CLAIM.search(s))]
    assert claims, (
        "no live sentence names the newest job, so the bound below would prove "
        "nothing — positive control failed")
    for named, sentence in claims:
        assert named == listed, (
            f"{sentence!r} calls #{named} the newest while the membership tables list "
            f"#{listed}; the numbering note's own rule is that the id carries the "
            f"date it was the newest, which is a past-tense sentence")


# ── #2631 — the two membership tables reconcile against the task-file directory ─
#
# Everything above this line derives its expectation from another statement in the
# same document — the design this file's own header states, and the reason no count
# in here rots the way a hand-copied roster does. It is also why the whole checking
# surface was blind to the one thing the doc hand-types and no other artifact owns:
# `test_every_job_has_one_function_and_exactly_one_write_tier` compares the two
# tables with *each other*, so a job missing from both is symmetric and passes, and
# `scripts/autonomy/validate_tasks.py` did not read the doc either until #2895 taught it to,
# and it now reports `DOC_MEMBERSHIP` and `DRIFT_UNCLOSED` from that one read (#3270).
#
# The drift that proves both directions: on 2026-10-12 the tables named #87 #88 #89,
# whose task files had been removed (their run records still sit in
# `~/lloyd-data/autonomy-runs/8[789]/`), and omitted #91–#97, whose task files were
# live and running. #2630 repaired both halves by hand. The reconciler below is the
# check that would have seen them, and its source of truth is the directory, because
# the directory is what dispatches: the scheduler lists `~/obsidian/autonomy/*.md`
# and nothing else, so a table row with no file behind it cannot run and a file with
# no table row runs unseen.
#
# The one case the ghost rule must not fire on is #36, whose row at
# `architecture/autonomy-jobs.md:823` says in prose that it is retired and whose file
# is in `_archived/`. So the exemption is read off the row rather than typed into a
# list: an allowlist here would be the same hand-maintained roster this section
# exists to replace, and a ghost could buy its way back by editing this file instead
# of writing a task file.
#
# Two of these nodes read the live vault and carry `@live_vault`, so the automod
# gate deselects them (`pytest.ini:10-13`) — a nightly job files a task file, and
# the next author's unrelated round would go red for it. They run under a bare
# `pytest tests/`, which is what a suite pass and the owed-check job execute. The
# three nodes above them are fixture-backed and run at the gate, which is where the
# rule itself is proved: a check that can only be exercised against the live vault
# is a check no rung can see fail.

#: Both patterns now live in `scripts/autonomy/jobs_membership.py` (#2895), where the two
#: task-file writers, `validate_tasks.py` and this file read the same bytes. They are bound
#: here rather than deleted because a node's prose names them, and a name in prose that
#: points at a re-declared copy is the second copy this item exists to remove: edit the test
#: copy and the fleet's membership would be computed one way here and another way at filing.
TASK_FILE_NAME = jm.TASK_FILE_NAME
RETIRED_MEMBERSHIP_ROW = jm.RETIRED_MEMBERSHIP_ROW


def _task_dir() -> Path:
    """`<vault>/autonomy`, resolved the way `tests/board_presence.py:vault_root()`
    resolves the vault (`LLOYD_OBSIDIAN_VAULT`, else `Path.home()/"obsidian"`), so a
    caller that redirects the vault is honoured instead of a second hard-coded path.
    """
    from tests.board_presence import vault_root

    d = vault_root() / "autonomy"
    assert d.is_dir(), f"{d} is not a directory, so the fleet's source of truth is unreadable"
    return d


def _task_file_ids(tasks_dir: Path) -> set[str]:
    """The live fleet as ids, read off `tasks_dir`'s filenames: `{#24, …, #97}`.

    Not `_archived/`: `glob` does not recurse, and an archived task is not a fleet
    member — which is what #36's own row says, and why that row rather than this
    directory is what discharges it.

    The non-empty assertion is this file's standing positive control. A helper
    handed a path it cannot read yields the empty set, and the empty set is the one
    input that makes every id the doc names an offence *and* every real omission
    invisible, in the same run.
    """
    ids = jm.task_file_ids(tasks_dir)
    assert ids, (
        f"no `NN-*.md` task file in {tasks_dir}, so there is nothing to reconcile "
        f"against — a fleet of zero tasks is not a fleet")
    return ids


def _retired_named_ids(doc_text: str) -> set[str]:
    """Ids the doc discharges by its own row: `{#36}` in today's document.

    Read off the row, never typed, for the reason given on `RETIRED_MEMBERSHIP_ROW`. Since
    #2895 the pattern lives in `scripts/autonomy/jobs_membership.py`, because the two
    task-file writers and `validate_tasks.py` ask the same question and a second copy of the
    answer is how this class of drift survived four rounds.
    """
    return jm.retired_named_ids(doc_text)


def _job_num(job: str) -> int:
    return int(job[1:])


def _membership_drift(named: list[str], live: set[str],
                      retired: set[str]) -> tuple[list[str], list[str], list[str]]:
    """`(ghosts, unlisted, duplicated)` for one table's ids against `live`.

    Three ways a hand-typed roster lies about the fleet, each a separate failure so
    the message says which one happened:

    - **ghost** — the table names an id with no live task file behind it, and that
      id's own membership row does not say it is retired. (#87 #88 #89, 2026-10-12.)
    - **unlisted** — a live task file whose id the table never names. (#91–#97.)
    - **duplicate** — the id appears twice in the table, so the roster claims the
      job holds the group twice.

    Delegates to `jm.table_drift`, the same function the two task-file writers reach
    through `jm.membership_drift(doc_text, task_dir)` (#2895). It used to be computed
    here, which is the shape that made this section a nightly-only witness: the writers
    could not import a test, so the first thing in a day to read both sides was a red
    suite. Every node below still asserts against this signature — moving the arithmetic
    out is what lets `validate_tasks.py` and a filing agent ask it at 02:00 instead.
    """
    return jm.table_drift(named, live, retired)


def _assert_no_ghosts(table: str, named: list[str], live: set[str],
                      retired: set[str], tasks_dir: Path) -> None:
    """Every id `table` names is dispatchable, or its own row retires it."""
    ghosts, _, _ = _membership_drift(named, live, retired)
    assert not ghosts, (
        f"{table} names {', '.join(ghosts)} as a fleet member, but {tasks_dir} holds "
        f"no {' or '.join(f'`{j[1:]}-*.md`' for j in ghosts)} — "
        f"`test_the_departed_paper_digests_hold_no_membership_row` called exactly this "
        f"defect for #87 #88 #89. Take the id out of both membership tables, or give "
        f"it a task file, or mark its own group-table row "
        f"`| #N | … Retired <date> …` as #36's does")


def _assert_no_unlisted(table: str, named: list[str], live: set[str],
                        tasks_dir: Path) -> None:
    """Every live task file has a row in `table`."""
    _, unlisted, _ = _membership_drift(named, live, set())
    assert not unlisted, (
        f"{tasks_dir} holds a live task file for {', '.join(unlisted)} that {table} "
        f"never names — the omission #2630 closed for #91–#97, which ran for two "
        f"weeks while this document claimed its membership was complete. The doc's "
        f"bargain is that the schedule lives in the task file and the membership "
        f"lives here")


def _assert_listed_once(table: str, named: list[str]) -> None:
    """No id appears in `table` more than once."""
    _, _, duplicated = _membership_drift(named, set(named), set())
    assert not duplicated, (
        f"{table} lists {', '.join(duplicated)} twice, so the roster says the job "
        f"sits in the group more than once — one row per job per table is what "
        f"`test_every_job_has_one_function_and_exactly_one_write_tier` counts on")


def _membership_tables() -> list[tuple[str, list[str]]]:
    """`(table name, the ids it names)` for the two hand-typed membership tables."""
    out: list[tuple[str, list[str]]] = []
    for header, name in ((FUNCTIONS_HEADER, "§The functions membership table"),
                         (TIERS_HEADER, "the write-authority tier table")):
        named = [j for ids, _ in _table(header).values() for j in ids]
        assert named, (
            f"{name} parsed to no job ids at all, so any reconciliation below would "
            f"be vacuous — the header the parser looks for is {header!r}")
        out.append((name, named))
    return out


def test_the_reconciler_fails_a_table_naming_an_id_with_no_task_file(tmp_path: Path):
    """#2631 clause 3, ghost direction, against a seeded directory.

    `tmp_path` is a real directory read by the real helper, not an id set typed
    beside the expectation: the point of the clause is that the check consults the
    filesystem, so the fixture is files on disk and the offender is a filename that
    is not there.
    """
    for name in ("24-data-pipeline.md", "30-intelligence-pipeline-scan-score.md"):
        (tmp_path / name).write_text("---\ntitle: seeded\n---\n")
    live = _task_file_ids(tmp_path)
    assert live == {"#24", "#30"}, f"the seeded directory yielded {sorted(live)}"

    named = ["#24", "#30", "#87"]
    with pytest.raises(AssertionError) as err:
        _assert_no_ghosts("the seeded membership table", named, live, set(), tmp_path)
    assert "#87" in str(err.value), (
        f"a ghost went un-named in its own failure: {err.value}")
    assert "87-*.md" in str(err.value), (
        f"the failure does not name the task file it looked for: {err.value}")
    _assert_no_ghosts("the seeded membership table", ["#24", "#30"], live,
                      set(), tmp_path)


def test_the_reconciler_fails_a_live_task_file_the_tables_omit(tmp_path: Path):
    """#2631 clause 3, unlisted direction, against a seeded directory.

    #98 is the shape of #91–#97: a task file someone creates, which fails nothing in
    the old surface because the tables are only ever compared with each other.
    """
    for name in ("24-data-pipeline.md", "98-seeded-watch-job.md"):
        (tmp_path / name).write_text("---\ntitle: seeded\n---\n")
    live = _task_file_ids(tmp_path)
    assert live == {"#24", "#98"}, f"the seeded directory yielded {sorted(live)}"

    with pytest.raises(AssertionError) as err:
        _assert_no_unlisted("the seeded membership table", ["#24"], live, tmp_path)
    assert "#98" in str(err.value), (
        f"an omitted live task went un-named in its own failure: {err.value}")
    _assert_no_unlisted("the seeded membership table", ["#24", "#98"], live, tmp_path)


def test_the_reconciler_lets_a_retired_row_keep_its_id(tmp_path: Path):
    """#2631 clause 1's exception, seeded: #36 stays named, and must not be flagged.

    Without this the rule is unsatisfiable on today's tree — #36 is named in both
    tables and has no live task file — and a check that cannot pass is not a check.
    The exemption is exercised through the real row parser, because a rule with an
    exception nobody feeds it through is an exception nobody can rely on.
    """
    (tmp_path / "24-data-pipeline.md").write_text("---\ntitle: seeded\n---\n")
    live = _task_file_ids(tmp_path)
    row = ("| #36 | daily | the vault | **Retired 2026-09-23 (#1012)** — the row and "
           "the id stay because the group tables pin each other; its task file is in "
           "`_archived/` and nothing dispatches it |")
    retired = _retired_named_ids(row)
    assert retired == {"#36"}, f"the row that retires itself did not parse: {sorted(retired)}"

    _assert_no_ghosts("the seeded membership table", ["#24", "#36"], live, retired,
                      tmp_path)
    with pytest.raises(AssertionError) as err:
        _assert_no_ghosts("the seeded membership table", ["#24", "#36"], live, set(),
                          tmp_path)
    assert "#36" in str(err.value), (
        f"with the exemption withheld, the failure did not name #36: {err.value}")


def test_the_reconciler_fails_a_job_listed_twice_in_one_table():
    """#2631 clause 2's `exactly once`, as a failure rather than as a word.

    `test_every_job_has_one_function_and_exactly_one_write_tier` counts tier rows,
    but a second row for the same id in the *functions* table moves the group's
    count without moving that node's expectation.
    """
    named = ["#24", "#30", "#30"]
    with pytest.raises(AssertionError) as err:
        _assert_listed_once("the seeded membership table", named)
    assert "#30" in str(err.value), (
        f"a duplicated id went un-named in its own failure: {err.value}")
    _assert_listed_once("the seeded membership table", ["#24", "#30"])


@live_vault
def test_every_id_the_membership_tables_name_has_a_task_file_or_a_retired_row():
    """#2631 clause 1, against `~/obsidian/autonomy/` as it is on disk.

    The source of truth is the directory, not the doc — which is what makes this
    node the counterpart of everything above it in this file. `@live_vault` for the
    standing reason (`pytest.ini:10-13`): a nightly job can file or retire a task
    file, and the automod gate must not make the next author's round red for it. Run
    it from a worktree with

        ~/lloyd/.venvs/lloyd/bin/python -m pytest \\
            "tests/test_autonomy_jobs_doc_claims.py::test_every_id_the_membership_tables_name_has_a_task_file_or_a_retired_row" -q

    #36 is the positive control: it is named in both tables and has no live task
    file, so if its own row stopped parsing, the exemption would be silently gone and
    this node would fail for the wrong reason — the assertion below says which.
    """
    tasks_dir = _task_dir()
    live = _task_file_ids(tasks_dir)
    retired = _retired_named_ids(_text())
    assert "#36" in retired, (
        "no membership row carries a Retired/Archived marker, so #36 — named in both "
        "tables, its file in `_archived/` — would be reported as a ghost. Its row at "
        "architecture/autonomy-jobs.md is the one case the rule exempts")
    for name, named in _membership_tables():
        _assert_no_ghosts(name, named, live, retired, tasks_dir)


@live_vault
def test_every_live_task_file_is_named_once_in_each_membership_table():
    """#2631 clause 2, against `~/obsidian/autonomy/` as it is on disk.

    39 live task files on 2026-10-13, every one of them named in both tables — the
    state #2630 produced by hand and this node is what keeps. `@live_vault`, same
    reason and same command as
    `test_every_id_the_membership_tables_name_has_a_task_file_or_a_retired_row`.
    """
    tasks_dir = _task_dir()
    live = _task_file_ids(tasks_dir)
    assert len(live) >= 39, (
        f"{tasks_dir} holds {len(live)} live task files; the last measurement "
        f"(2026-10-13) counted 39, so the directory itself changed shape and this "
        f"node's own reading needs re-checking before its verdict means anything")
    for name, named in _membership_tables():
        _assert_no_unlisted(name, named, live, tasks_dir)
        _assert_listed_once(name, named)


# ── #4096 — a doc-stated arming status and a quoted run record are re-derived ──
#
# The two membership reconcilers above compare *id sets*: `_assert_no_ghosts`,
# `_assert_no_unlisted` and `_assert_listed_once` ask which ids a table names. Nothing
# in this file asked the two questions this section asks — is the `status:` word the doc
# states still the word that id's task file carries, and is the run count or newest
# stamp the doc quotes still what its own quoted command returns at the instant that
# sentence names. #4096 filed four §Watch the machinery rows that had rotted the same
# way (each describing a job from before it was armed: #99 "still `status: draft` with
# zero rows in `runs`" against a live `up_next` with runs behind it); `551b6ed9` retyped
# the prose in place and the mechanism is what stayed owed.
#
# Two standing rules set this section's shape rather than qualifying it. The first is
# the module docstring's: no node here may freeze a run count, because a daily job's
# number is false the next morning. So the run-record half *re-derives* — it reads the
# number the doc quotes, reads the instant the doc quotes, and asks the queue how many
# rows that id had at that instant. Written that way a record cannot rot: it was true at
# the instant it names and stays true, which is the licence §Watch the machinery has for
# stating numbers at all. The item's cheaper alternative — refuse a dated count whose
# date is older than that id's newest `runs` row — is unsatisfiable, and the doc is the
# witness: #97 fires daily, so its newest row is always older than the day after the
# record was taken, and that node would go red every single night on a sentence that is
# correct and must stay.
#
# The second rule is that the reading must not invent claims. A prototype of the arming
# half that bound a `status:` word to the nearest `#N` on the same line reported 4 true
# agreements and 11 false mismatches over the live doc, every one on a sentence where
# the word is not predicated of that id: #109's row, "`status: draft` **at filing**, armed
# since"; the generic explanation "`status: draft` means it is not armed", naming #91, #96,
# #97 and #94; and one §Writes durable state row naming #98, #24 and #60 where only #98's
# status is claimed. A scheduled `-m live_vault` red on true prose costs an item plus a
# triage pass (#2571's note records exactly that cost), so both halves return silence on
# every ambiguous reading, and the seeded nodes below pin the silence as
# loudly as they pin the report.

#: The `status:` values a task file's front matter can carry. `app/autonomy.py`'s pools
#: take `draft`, `up_next` and `in_progress`; `done` and `paused` are in the grammar
#: because the doc uses them of retired jobs and of items, and a mismatch is still a
#: mismatch wherever it lands.
_ARMING_STATUSES = ("draft", "up_next", "in_progress", "done", "paused")
_ARMING_ALT = "|".join(_ARMING_STATUSES)

#: The two spellings of a stated status. The doc keeps the word inside the code span
#: (`status: draft`); the split form is what a retype produces, and both bind alike.
_STATUS_STATED = re.compile(
    rf"`status: (?P<inside>{_ARMING_ALT})`|`status:`\s+`?(?P<outside>{_ARMING_ALT})`?",
    re.I)

#: A `status:` word the sentence is *qualifying* — reporting an earlier state, or
#: explaining the word rather than applying it to a job — states nothing about now. The
#: set is deliberately generous: over-qualifying costs coverage, the other direction
#: costs a nightly item (#4096's 11-false-mismatch prototype), and `at filing` and `means`
#: are both live in the doc today. `was`/`were`/`has been`/`became` are the past forms;
#: `both`/`neither`/`either` are the plural subjects, under which no single id's status is
#: being claimed; `since` is the parked-job form ("`status: draft` since Alan's ruling of
#: 2026-09-17"), which reports a decision's date rather than a current reading.
_STATUS_QUALIFIED = re.compile(
    r"\b(at filing|has been|have been|was|were|means|since|originally|became|"
    r"inside its instructions|both|neither|either)\b",
    re.I)

#: A stated status that is attached to a counted noun is a census, not a claim about the
#: job: §The nightly job that watches the backlog's own state reports "`#77`'s census on
#: 2026-09-26 counted 1,488 `status: done` files of 1,507", which is about backlog item
#: files and says nothing about job #77, whose own file reads `up_next`. The node found
#: this one on 2026-11-17, on its own live run — the twelfth false-positive form.
_STATUS_TALLY = re.compile(r"^\s*(?:of\s+\d+|[\d,]+\s+)?(?:files?|rows?|items?|"
                           r"entries|tasks?|cards?)\b", re.I)

#: Where a clause ends, for the only question that separates a true binding from the
#: prototype's 11 false ones: which id is this word predicated of. Full stops, semicolons
#: and the doc's spaced em-dash are the boundaries its sentences actually use, and a
#: closing paren is where a parenthetical hands the sentence back.
_CLAUSE_END = re.compile(r"[.;!?]|\s—\s|[)]")

#: The doc's own re-derivation command, in both spellings it uses (`task_id=97` and
#: `task_id='99'`) with the optional second column. A run record is graded only when the
#: sentence carries the command it says it was read with: that command is what a later
#: reader can re-run, and #4096's defect is precisely a number whose quoted source does
#: not return it.
_RUNS_QUERY = re.compile(
    r"select\s+count\(\*\)(?:\s*,\s*max\(started_at\))?\s+from\s+runs\s+where\s+"
    r"task_id\s*=\s*'?(?P<id>\d+)'?",
    re.I)

#: Anything in a run record's neighbourhood that carries a number or an instant. The doc
#: writes the same reading five ways — "4 rows as of 2026-11-16 (`select … → 4, newest
#: 2026-11-15T04:32:34Z)", "was 0 on 2026-11-12 and is still 0 on 2026-11-16", "returned
#: 27 runs as of 2026-11-16T06:20Z … the newest 2026-11-15T05:23:12Z" — and each of these
#: alternatives is one of them. `verb` needs its lookahead because a bare "was 0" with no
#: date after it ("`select count(*) … task_id=98` … was 0 that day, as it was on
#: 2026-10-16") is a reading nobody can re-run, and this node is not the one that grades it.
_RECORD_TOKEN = re.compile(
    r"(?P<arrow>→\s*(?P<arrow_n>\d+))"
    r"|(?P<count>\b(?P<count_n>\d+)\s+(?:runs?|rows?)\b)"
    r"|(?P<verb>\b(?:was|were|returned|is still)\s+(?P<verb_n>\d+)\b"
    r"(?=\s+(?:as of|on)\s+20\d\d))"
    r"|(?P<newest>\bnewest\s*`?(?P<newest_stamp>20\d\d-\d\d-\d\d(?:T[\d:.+]*)?)`?)"
    r"|(?P<asof>\b(?:as of|on)\s+(?P<instant>20\d\d(?:-\d\d)?(?:-\d\d)?"
    r"(?:T\d\d(?::\d\d)?(?::\d\d)?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?))"
    r"|(?P<other>#(?P<other_id>\d+)|task_id\s*=\s*'?(?P<task_id>\d+))",
    re.I)

#: `2026-11-16`, `2026-11-16T06:20Z`, `2026-10-16T08:01:05.661851+00:00`. The doc quotes
#: the minute or the second; the live store quotes microseconds and a `+00:00` offset.
_INSTANT = re.compile(
    r"^(?P<y>\d{4})(?:-(?P<mo>\d{2}))?(?:-(?P<d>\d{2}))?"
    r"(?:T(?P<h>\d{2})(?::(?P<mi>\d{2}))?(?::(?P<s>\d{2}))?(?:\.(?P<frac>\d+))?"
    r"(?P<tz>Z|[+-]\d{2}:?\d{2})?)?$")

#: Seconds in a day: the precision of a date-only quote. A claim's instant is its reading's
#: own timestamp, so the window is every row strictly before it — the bound the doc's own
#: records require, since #109's "4 rows as of 2026-11-16 (→ 4, newest 2026-11-15T04:32:34Z)"
#: lands both its number and its newest row under `< 2026-11-16T00:00Z` and no other bound
#: reproduces the pair. `_DAY` is also the widest imprecision this node tolerates in a
#: quoted stamp; #4096's three stamps were wrong by 84 and 52 seconds, so anything finer
#: than a day is compared at the quoted precision and not forgiven.
_DAY = 86400


def _claim_blocks(doc_text: str) -> list[tuple[int, str, bool]]:
    """The doc as gradable blocks: `(first line, text with wraps collapsed, is_a_row)`.

    A blank line ends a prose block; a `|` line is its own block, row by row. The rows are
    split out because #4096's rot lived in a `| #109 | … |` cell and `_live_sentences()`
    drops every `|`-prefixed line — a reconciler that reused that reader would inherit the
    exact blind spot the item was filed for.
    """
    blocks: list[tuple[int, str, bool]] = []
    buf: list[str] = []
    start = 1

    def flush() -> None:
        if buf:
            blocks.append((start, _flat(" ".join(buf)), False))
            del buf[:]

    for no, raw in enumerate(doc_text.splitlines(), 1):
        stripped = raw.strip()
        if not stripped:
            flush()
            continue
        if stripped.startswith("|"):
            flush()
            blocks.append((no, _flat(stripped), True))
            continue
        if not buf:
            start = no
        buf.append(stripped)
    flush()
    return blocks


def _job_ids(text: str, statuses: dict[int, str]) -> list[int]:
    """The ids in `text` that name a fleet job, in order, repeats kept.

    Filtered through `statuses` because the doc cites backlog items in the same sentences
    as jobs ("under #3064 to hold it out of every pool", "#2821 … has been `status: done`
    since 2026-10-16") and a backlog number is not a job whose arming the doc could
    mis-state. Job ids here are the two- and three-digit ones; the filter is the alias that
    keeps them from colliding with the four-digit kind.
    """
    return [int(n) for n in re.findall(r"#(\d+)", text) if int(n) in statuses]


def _clause(block: str, m: re.Match) -> tuple[str, str]:
    """`(text before the stated word inside its clause, text after it inside the same).`"""
    before = block[:m.start()]
    cuts = [x.end() for x in _CLAUSE_END.finditer(before)]
    head = before[cuts[-1]:] if cuts else before
    tail = block[m.end():]
    end = _CLAUSE_END.search(tail)
    return head, tail[:end.start()] if end else tail


def _arming_claims(doc_text: str, statuses: dict[int, str]) -> list[tuple[int, str, int, str]]:
    """Every status the doc states about a fleet job, as `(job, stated, line, excerpt)`.

    Binding rules, in the order they apply, each one learned from a false positive:
    a qualified or past form states nothing (§`_STATUS_QUALIFIED`); a table row is bound to
    its own head-cell id, which is the row's subject, so a row naming #98, #24 and #60
    claims only #98's status; in prose the clause must contain exactly one job id before
    the word and no *different* one after it, which is what makes "the armed-only view is
    49 files …, #98 being `status: draft`; the drawing counts #98's edge anyway" a claim
    about #98 and "#100 … and #101 … both are `status: draft`" no claim at all.
    """
    out: list[tuple[int, str, int, str]] = []
    for line, block, is_row in _claim_blocks(doc_text):
        for m in _STATUS_STATED.finditer(block):
            if _STATUS_QUALIFIED.search(block[max(0, m.start() - 80):m.end() + 80]):
                continue
            if _STATUS_TALLY.match(block[m.end():m.end() + 30]):
                continue
            stated = (m.group("inside") or m.group("outside")).strip("`").lower()
            head, tail = _clause(block, m)
            if is_row:
                subject = re.match(r"\|\s*#(\d+)\s*\|", block)
                if not subject or int(subject.group(1)) not in statuses:
                    continue
                job = int(subject.group(1))
            else:
                before, after = _job_ids(head, statuses), _job_ids(tail, statuses)
                if len(set(before)) != 1:
                    continue
                job = before[0]
                if any(i != job for i in after):
                    continue
            if any(i != job for i in _job_ids(head + tail, statuses)):
                continue
            out.append((job, stated, line,
                        block[max(0, m.start() - 70):m.end() + 70].strip()))
    return out


def _arming_drift(doc_text: str, statuses: dict[int, str]) -> list[str]:
    """Each stated status that its own task file no longer carries, as report lines.

    `statuses` is `{job id: the status in ~/obsidian/autonomy/NN-*.md}` — read by
    `_task_statuses`, never typed here, because a status the test types is the next rot.
    """
    return [
        f"#{job}: the doc states `status: {stated}` (line {line}) but "
        f"~/obsidian/autonomy names that job `status: {statuses[job]}` — the row "
        f"describes the job from before it was armed: …{excerpt}…"
        for job, stated, line, excerpt in _arming_claims(doc_text, statuses)
        if stated != statuses[job]
    ]


def _task_statuses(tasks_dir: Path) -> dict[int, str]:
    """`{id: status}` from the task files' own front matter.

    Front matter only, the way `nightly-skills-management`'s own trap requires (this file
    records at §Two traps in the review stage that a body grep reports that skill as a
    draft on every run because its instructions quote the string): the split on `---` is
    the guard, not a `status:` search over the whole file.
    """
    out: dict[int, str] = {}
    for path in sorted(tasks_dir.glob("*.md")):
        m = re.match(r"(\d+)-", path.name)
        if not m:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        front = text.split("---", 2)[1] if text.startswith("---") else text[:1500]
        stated = re.search(r"(?m)^status:\s*['\"]?([a-z_]+)", front)
        if stated:
            out[int(m.group(1))] = stated.group(1)
    return out


def _parse_instant(raw: str) -> tuple[datetime, int] | None:
    """`(instant, precision_in_seconds)` for a quoted date, or None if unparseable.

    Naive values are read as UTC — every stamp the doc and the store carry is UTC, and
    one clock is the rule. An unparseable quote returns None instead of guessing, because
    the only thing worse than a rot this node misses is a red it invents.
    """
    m = _INSTANT.match(raw.strip().rstrip("."))
    if not m:
        return None
    g = m.groupdict()
    if not g.get("mo"):
        return None
    day = date(int(g["y"]), int(g["mo"]), int(g["d"] or 1))
    micro, seconds = 0, 0
    if g.get("h"):
        seconds = int(g["h"]) * 3600 + int(g.get("mi") or 0) * 60 + int(g.get("s") or 0)
        if g.get("frac"):
            micro = int(round(float("0." + g["frac"]) * 1_000_000))
    dt = datetime(day.year, day.month, day.day, tzinfo=timezone.utc) + \
        timedelta(seconds=seconds, microseconds=micro)
    tz = g.get("tz")
    if tz and tz != "Z":
        sign, rest = (1, tz[1:]) if tz[0] == "+" else (-1, tz[1:])
        hh, _, mm = rest.partition(":")
        dt = dt - timedelta(hours=int(hh), minutes=int(mm or 0)) * sign
    precision = _DAY
    if g.get("h"):
        precision = 1 if g.get("s") else (60 if g.get("mi") else 3600)
    return dt, precision


def _parse_stamp(raw: str) -> datetime | None:
    """A `runs.started_at` value from the store, which is always full-precision ISO."""
    parsed = _parse_instant(raw)
    return parsed[0] if parsed else None


def _trunc(dt: datetime, precision: int) -> datetime:
    if precision >= _DAY:
        return dt.replace(hour=0, minute=0, second=0, microsecond=0)
    if precision >= 3600:
        return dt.replace(minute=0, second=0, microsecond=0)
    if precision >= 60:
        return dt.replace(second=0, microsecond=0)
    return dt.replace(microsecond=0)


def _same_instant(quoted: str, actual: datetime) -> bool | None:
    """Whether a quoted stamp names the same instant as `actual`, to the quoted precision.

    #4096's three retyped claims are exactly this comparison: the doc wrote `16:02:20Z`
    and `20:12:55Z`, which are those files' `last_run:` values, into sentences citing
    `max(started_at)`, whose rows read `16:00:56.355446` and `20:12:02.873188` — the
    dispatch finishes and stamps the file about a minute after the row it points at begins.
    Comparing at the quoted precision (the second) is what makes a truncated quote pass
    and a truncated *wrong* one fail.
    """
    parsed = _parse_instant(quoted)
    if parsed is None:
        return None
    want, precision = parsed
    return _trunc(actual, precision) == _trunc(want, precision)


def _run_record_claims(doc_text: str) -> list[tuple[int, str | None, str | None, str | None, int]]:
    """`(job, quoted count, quoted newest, quoted instant, line)` per attributed reading.

    A claim is what one quoted command says, read from just before the command to the
    first clause boundary after it. The look-back is not decoration: #109's row puts its
    number *before* the command ("4 rows as of 2026-11-16 (`select … → 4, newest …)"), so a
    reader that started at the command would find a count with no instant and report
    nothing. It is cut at the nearest preceding em-dash so the qualified prose behind it
    cannot reach in. A *different* job id anywhere in the region stops the grading rather
    than transferring the claim: #103's "3 rows, newest …, same query and date" reuses
    #102's command and would otherwise be read as #102's reading — a false red on prose
    that is true, the expensive direction.
    """
    out: list[tuple[int, str | None, str | None, str | None, int]] = []
    for line, block, _row in _claim_blocks(doc_text):
        for m in _RUNS_QUERY.finditer(block):
            job = int(m.group("id"))
            look = block[max(0, m.start() - 90):m.start()]
            cut = look.rfind(" — ")
            if cut != -1:
                look = look[cut + 3:]
            tail = block[m.end():]
            end, depth = len(tail), 0
            for i, ch in enumerate(tail):
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    if depth == 0:
                        end = i
                        break
                    depth -= 1
                elif tail.startswith(" — ", i):
                    end = i
                    break
            region = look + tail[:end]
            claims: list[list] = []
            open_claim: list | None = None
            last_instant: str | None = None
            foreign = False
            for tok in _RECORD_TOKEN.finditer(region):
                other = tok.group("other_id") or tok.group("task_id")
                if other is not None:
                    if int(other) != job:
                        foreign, open_claim = True, None
                    continue
                if foreign:
                    continue
                n = tok.group("arrow_n") or tok.group("count_n") or tok.group("verb_n")
                if n is not None:
                    open_claim = [job, n, None, None, line]
                    claims.append(open_claim)
                elif tok.group("instant"):
                    last_instant = tok.group("instant")
                    if open_claim is not None and open_claim[3] is None:
                        open_claim[3] = last_instant
                elif tok.group("newest_stamp") and open_claim is not None \
                        and open_claim[2] is None:
                    open_claim[2] = tok.group("newest_stamp")
            for claim in claims:
                if claim[3] is None:
                    claim[3] = last_instant
                out.append((claim[0], claim[1], claim[2], claim[3], claim[4]))
    return out


def _run_starts(conn) -> dict[str, list[datetime]]:
    """Every `runs` row, grouped by task id and parsed — read once, never by a query that
    could pick up a row the doc's own reading could not have seen."""
    out: dict[str, list[datetime]] = {}
    for task_id, started in conn.execute("select task_id, started_at from runs"):
        stamp = _parse_stamp(started)
        if stamp is not None:
            out.setdefault(str(task_id), []).append(stamp)
    return out


def _prunable(own: list[datetime], floor: datetime, newest: datetime,
              as_of: datetime) -> bool:
    """Whether this count could have been read off rows the sweep has since eaten.

    `runs` keeps a rolling window — §Watch the machinery says the whole table "starts where
    the sweep's horizon has reached (`select min(started_at) from runs` over
    `~/lloyd-data/workers.db` printed 2026-10-18T05:12:55Z on 2026-11-17) because the
    retention sweep prunes it, so this is a rolling ~30-day count and not the length of the
    series" — so a row an older reading counted can be gone
    from the store, and a count that comes out short is then not the prose's fault. Nothing
    can prove a gone row was there, so the test is whether a gone row is *possible*, and
    that the store can answer: a pruned row sat below today's floor, so if the gap between
    this id's oldest surviving row and the floor is too small to hold a row of the cadence
    the id's own surviving rows show, then no row of this id can have left the store since
    the reading. Three measurements, all read off `runs`:

    - the gap: oldest surviving row for the id minus the floor;
    - the cadence: the id's own median surviving gap, the store's evidence of how often it
      runs (one run, no gap to measure, is treated as a day);
    - the claim's age on the store's clock: newest row minus the quoted instant, which is
      how far the horizon can have advanced since the reading.

    Waive when the gap is smaller than one cadence plus that age. Measured 2026-11-17, over
    a store whose floor is `2026-10-18T05:12:55.803980Z` in a window 30.1 days wide: #97's
    gap is 0.1 days against a 1.1-day median cadence and a 1.1-day-old claim, so its
    "27 runs as of 2026-11-16T06:20Z" — 26 rows survive it — is waived, and it really is
    retention: the horizon has advanced a day since that reading. #109's gap is 22.1 days
    against a 2.3-day cadence, so its count is graded, and it reproduces. An id with no
    surviving row is never waived: zero rows before the instant is fully observable and a
    never-run claim is therefore falsifiable, which is the whole point of #4096.
    """
    if not own:
        return False
    gap = (min(own) - floor).total_seconds()
    age = max((newest - as_of).total_seconds(), 0.0)
    if len(own) >= 2:
        steps = sorted((b - a).total_seconds() for a, b in zip(own, own[1:]))
        cadence = steps[len(steps) // 2]
    else:
        cadence = _DAY
    return gap < cadence + age


def _run_record_drift(doc_text: str, conn) -> list[str]:
    """Each run record the doc states that its own quoted command would not reproduce.

    Re-derived as-of the instant the sentence quotes, never against the live total: on a
    seeded fixture where #97 had 4 rows before `2026-10-16T10:00Z` and 25 after it, a claim
    of "4 runs as of 2026-10-16T10:00Z" passes, which is the whole point — a daily job's
    counter growing must never redden a doc that quoted it correctly. A quoted `newest` is
    checked the same way (`max(started_at)` before that instant), and an id whose pre-instant
    rows are all gone says nothing instead of reporting an absence it cannot prove.
    """
    claims = _run_record_claims(doc_text)
    if not claims:
        return []
    bounds = conn.execute("select min(started_at), max(started_at) from runs").fetchone()
    floor, newest_run = _parse_stamp(bounds[0]), _parse_stamp(bounds[1])
    if floor is None or newest_run is None:
        return []
    starts = _run_starts(conn)
    reports: list[str] = []
    for job, quoted_count, quoted_newest, quoted_instant, line in claims:
        parsed = _parse_instant(quoted_instant) if quoted_instant else None
        if parsed is None:
            continue          # an undated count is `_undated_never_run`'s form, not this one
        as_of, precision = parsed
        bound = as_of
        own = starts.get(str(job), [])
        if quoted_count is not None and not _prunable(own, floor, newest_run,
                                    as_of):
            want = int(quoted_count)
            got = sum(1 for x in own if x < bound)
            if got != want:
                reports.append(
                    f"#{job}: the doc states {quoted_count} rows as of {quoted_instant} "
                    f"(line {line}) but `select count(*) from runs where "
                    f"task_id={job} and started_at < {quoted_instant}` returns {got}")
        if quoted_newest is not None:
            before = [x for x in own if x < bound]
            if before:
                verdict = _same_instant(quoted_newest, max(before))
                if verdict is False:
                    reports.append(
                        f"#{job}: the doc's newest stamp {quoted_newest} as of "
                        f"{quoted_instant} (line {line}) is not what `max(started_at)` "
                        f"returns for that window: "
                        f"{max(before).isoformat().replace('+00:00', 'Z')} — if the file's "
                        f"`last_run:` is the wanted value, say so, because it is stamped "
                        f"when the run finishes and is not this command's output")
    return reports


# ── clause 1, 2, 3 — the arming half, pinned on seeded text ──────────────────

#: One prose sentence per binding rule, plus the two qualified forms the live doc uses.
#: Written as a dict so a node can name which form it is asking about.
_SEED_ARMING_PROSE = {
    "plain": "The nightly job #99 sits `status: draft`, so nothing dispatches it.",
    "at_filing": "#109 behaviour exhibit (`status: draft` at filing, armed since) is a "
                 "daily sweep and its row reports what its runs report.",
    "generic": "`status: draft` means it is not armed: that is #91's, #96's and #97's "
               "answer and not #94's.",
    "past": "#24 has been `status: up_next` since its first arm, and #60 was `status: "
            "draft` when the table was drawn.",
    "plural": "#100 and #101 join that group on the reporting side, and both are "
              "`status: draft`, which is #98's precedent.",
    "two_subjects": "#98 is `status: draft` while #24 is `status: draft`, which is the "
                    "point of the row.",
    "no_id": "The task is still `status: draft` and has still never run.",
    "tally": "#77's census on 2026-09-26 counted 1,488 `status: done` files of 1,507, and "
             "the same tally on 2026-10-26 is 3,315 done of 3,345.",
}

#: Two §Watch the machinery-shaped rows: one whose head cell claims the rot, one where the
#: row names three ids and predicates the status of only its own subject.
_SEED_WATCH_ROWS = {
    "rot": "| #109 | daily | Behaviour sweep (`status: draft`, one report a day) | "
           "nothing | nothing else |\n",
    "subject": "| #98 | daily | #24 | Repair the one fact-tag defect (#60's rail counts "
               "it). **Filed and not yet armed:** `status: draft`, so no run exists | "
               "one snapshot |\n",
}


def test_a_stated_status_that_the_task_file_no_longer_carries_is_reported():
    """#4096 clause 1, on seeded text and a seeded `{id: status}` map.

    The map is the whole external input, so the node needs no vault and no queue: `#99 sits
    `status: draft`` against `{99: up_next}` must fail, and name the id, both words, and the
    line; the same sentence with the live word must pass. This is the half that let #99's row
    say "still `status: draft` with zero rows in `runs`" while the file read `up_next`.
    """
    statuses = {99: "up_next", 24: "up_next", 60: "draft", 98: "draft",
                91: "up_next", 94: "up_next", 96: "up_next", 97: "up_next",
                100: "up_next", 101: "up_next", 109: "up_next"}
    drift = _arming_drift(_SEED_ARMING_PROSE["plain"], statuses)
    assert len(drift) == 1, (
        f"a present-tense `status: draft` about a job whose file says `up_next` produced "
        f"{len(drift)} reports: {drift}")
    report = drift[0]
    for wanted in ("#99", "draft", "up_next"):
        assert wanted in report, f"the report does not name {wanted}: {report}"
    assert _arming_drift(
        _SEED_ARMING_PROSE["plain"].replace("`status: draft`", "`status: up_next`"),
        statuses) == [], "the matching sentence must be silent"
    job, stated, line, excerpt = _arming_claims(_SEED_ARMING_PROSE["plain"], statuses)[0]
    assert (job, stated, line) == (99, "draft", 1), (job, stated, line)
    assert "`status: draft`" in excerpt, excerpt


def test_a_qualified_or_plural_status_form_is_left_alone():
    """#4096 clause 2: the forms the live doc already uses must not be reported.

    These six seeds are the false mismatches the line-proximity reading produced, in
    the shapes the doc actually contains: #109's "`status: draft` at filing, armed since",
    the generic explanation "`status: draft` means it is not armed", a past-tense `has been`
    and `was`, a `both are` with two subjects, and a sentence naming two ids where the word
    cannot be bound to one. All must be silent — and the node is not vacuous, because the
    same call over the unqualified `plain` seed in the same dict does report, so a reader
    can see the silence is a decision and not a broken reader.
    """
    statuses = {99: "up_next", 24: "up_next", 60: "draft", 98: "draft",
                91: "up_next", 94: "up_next", 96: "up_next", 97: "up_next",
                100: "up_next", 101: "up_next", 109: "up_next"}
    for form in ("at_filing", "generic", "past", "plural", "two_subjects", "no_id",
                 "tally"):
        text = _SEED_ARMING_PROSE[form]
        assert _arming_drift(text, statuses) == [], (
            f"the {form} form was reported: {_arming_drift(text, statuses)}\n{text}")
    assert _arming_drift(_SEED_ARMING_PROSE["plain"], statuses), (
        "the control: with the silence seeds all clean, the unqualified form must still "
        "report, or this node is pinning a reader that reads nothing")


def test_a_watch_the_machinery_row_is_bound_to_its_own_row_subject():
    """#4096 clause 3: table rows are graded, and by the id the row is *about*.

    `_live_sentences()` drops every `|`-prefixed line, which is why #109's cell could rot
    inside the section whose name the form check carries. So a seeded `| #109 | … |` row
    stating `status: draft` against a live `up_next` must be reported; and the §Writes
    durable state shape — one row naming #98, #24 and #60, with the status word predicated
    of #98 alone — must bind to #98, reporting when #98's file says `up_next` and staying
    silent while it says `draft`.
    """
    statuses = {24: "up_next", 60: "draft", 98: "up_next", 109: "up_next"}
    drift = _arming_drift(_SEED_WATCH_ROWS["rot"], statuses)
    assert len(drift) == 1 and "#109" in drift[0] and "draft" in drift[0] \
        and "up_next" in drift[0], (
        f"a §Watch row whose stated status is stale produced {drift}")
    row_claims = _arming_claims(_SEED_WATCH_ROWS["subject"], statuses)
    assert [c[0] for c in row_claims] == [98], (
        "the row names #98, #24 and #60 but predicates #98's status alone, so exactly one "
        f"claim may come out of it and it may only be #98's: {row_claims}")
    row_drift = _arming_drift(_SEED_WATCH_ROWS["subject"], statuses)
    assert len(row_drift) == 1 and row_drift[0].startswith("#98:"), (
        f"the stale row reported the wrong subject: {row_drift}")
    silent = _arming_drift(_SEED_WATCH_ROWS["subject"],
                           {**statuses, 98: "draft"})
    assert silent == [], f"#98 is `draft` in this map, so the row is true: {silent}"


def _live_task_statuses() -> dict[int, str]:
    """`{id: status}` over `~/obsidian/autonomy/` as it is on disk."""
    tasks_dir = _task_dir()
    statuses = _task_statuses(tasks_dir)
    assert len(statuses) >= 39, (
        f"{tasks_dir} yielded statuses for {len(statuses)} task files; the membership "
        f"nodes above measured 39 live files on 2026-10-13, so the reader is broken "
        f"rather than the fleet having shrunk")
    assert "draft" in statuses.values() and "up_next" in statuses.values(), (
        "no draft and no armed job on this box at once — the reader cannot tell those "
        "apart, so it cannot grade either")
    return statuses


@live_vault
def test_every_status_the_doc_states_matches_the_job_its_own_task_file_carries():
    """#4096's arming half over the live tree: the doc, `~/obsidian/autonomy/`, both.

    Prose and §Watch the machinery rows, §Review log excluded — that section records what
    was true on the date it names, and #4096's own 2026-11-12 correction lives in it. Reads
    the live vault, so `@live_vault` and the gate's `not live_vault` deselect it like the
    two membership nodes beside it; run it with
    `python -m pytest tests/test_autonomy_jobs_doc_claims.py -m live_vault -k stated_status`
    from a detached worktree, never from `~/lloyd`.

    The count assertion is the anti-vacuity control: the node must be grading real claims,
    not a reading that found nothing to compare. Measured 2026-11-17: the live doc states
    #98's status in §Canonicalize's filed-not-armed contrast, at §The dependency graph's
    armed-only arithmetic, in §Writes durable state unattended's #98 row and #102's in
    §Watch the machinery's #102/#103 prose — four claims, all agreeing with the files.
    """
    statuses = _live_task_statuses()
    claims = _arming_claims(_live_prose(), statuses)
    assert len(claims) >= 3, (
        f"the live doc yielded {len(claims)} bound status claims "
        f"{[(c[0], c[1]) for c in claims]}; four were measured on 2026-11-17, so the "
        f"reader or the doc's form changed and a clean verdict here would mean nothing")
    drift = _arming_drift(_live_prose(), statuses)
    assert not drift, "\n".join(drift)


# ── clause 4, 5 — the run-record half, pinned on a seeded queue ──────────────

#: #97's record form, in the doc's own words, with the instant it quotes.
_SEED_RECORD = ("**#97's row is a record now.** `select count(*) from runs where "
                "task_id=97` over `~/lloyd-data/workers.db` returned {count} runs as of "
                "{instant}, all `status=success`, and the newest {newest}")
#: The other three forms the extractor has to read: number before the command (#109's
#: row), a parenthetical re-reading of the same command (#99), and a `was 0 … is still 0`
#: pair for a job that has never run (#102, #105).
_SEED_RECORD_BEFORE = ("armed since — {count} rows as of {instant} (`select count(*), "
                       "max(started_at) from runs where task_id='{job}'` over "
                       "`~/lloyd-data/workers.db` → {count}, newest {newest})")
_SEED_RECORD_ZERO = ("has never run (`select count(*) from runs where task_id='{job}'` "
                     "over `~/lloyd-data/workers.db` was {count} on {instant} and is "
                     "still {count} on {later})")

#: The instant and the newest stamp the seeded rows put either side of: four #97 runs on
#: 2026-10-10 through 13, the claimed reading taken at 10:00Z on the 16th.
_SEED_INSTANT = "2026-10-16T10:00Z"
_SEED_NEWEST = "2026-10-13T08:00:33Z"


def _runs_db(rows: list[tuple[str, str]]):
    """An in-memory `runs` table of `(task_id, started_at)`, read only through the reconciler.

    The same two columns and the same ISO stamps as `_queue_age_db` above, and the same
    reason for in-memory: the live store is pruned and appended to nightly, so a node that
    reads it cannot pin a comparison. The rows inserted here ARE the whole store, which is
    what lets a seeded node place the retention floor exactly where the sweep left it.
    """
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute("create table runs (task_id text, started_at text)")
    conn.executemany("insert into runs values (?, ?)", rows)
    return conn


def _stamp(day: str, minute: int, second: int = 0) -> str:
    """A store-shaped stamp: microsecond precision and a `+00:00` offset."""
    return (f"{day}T{minute // 60:02d}:{minute % 60:02d}:{second:02d}"
            f".146352+00:00")


def _ninety_seven_rows(before: int, after: int) -> list[tuple[str, str]]:
    """#97 rows around `2026-10-16T10:00Z`, plus an older id holding the floor down.

    `before` rows land on 2026-10-10 onward and `after` rows on the afternoon of the 16th,
    so the newest pre-instant row is always `_SEED_NEWEST`. The `24` rows matter: the
    prunable rule reads an id's oldest retained row against the store's floor, so without a
    second id reaching back further, #97's own oldest row *is* the floor and every count
    would be waved through as possibly pruned.
    """
    rows = [("24", "2026-10-01T08:05:00.146352+00:00"),
            ("24", "2026-10-02T08:05:00.146352+00:00")]
    rows += [("97", f"2026-10-{10 + i:02d}T08:00:33.146352+00:00") for i in range(before)]
    rows += [("97", f"2026-10-16T10:{i:02d}:00.146352+00:00") for i in range(after)]
    return rows


def test_a_dated_run_count_is_re_derived_as_of_the_instant_the_doc_quotes():
    """#4096 clause 4: as-of the quoted instant, never the live total.

    A seeded #97 with 4 rows before `2026-10-16T10:00Z` and 25 after it must pass the doc's
    "4 runs as of 2026-10-16T10:00Z", because the counter growing is a daily job doing its
    work and the record was true at the instant it names; with 3 rows before that instant
    the same claim must fail. That is the whole reason the doc may state numbers, and it is
    the half the item named as missing — `_undated_never_run` forces a never-run sentence to
    carry a date and the count command, and nothing asked whether the number beside that
    command was still the number.
    """
    fields = {"instant": _SEED_INSTANT, "newest": _SEED_NEWEST}
    ok = _run_record_drift(
        _SEED_RECORD.format(count="4", **fields), _runs_db(_ninety_seven_rows(4, 25)))
    assert ok == [], f"a correct as-of record was reported: {ok}"
    red = _run_record_drift(
        _SEED_RECORD.format(count="3", **fields), _runs_db(_ninety_seven_rows(4, 25)))
    assert len(red) == 1 and "3" in red[0] and "4" in red[0], (
        f"a count that never matched any reading produced {red}")
    assert "#97" in red[0] and "2026-10-16T10:00Z" in red[0], red[0]
    # The live total is never the comparison: the same claim read against a store where
    # nothing after the instant exists at all is still 4, and one where #97 has 29 rows
    # is still graded as of the instant rather than as 29.
    assert _run_record_drift(
        _SEED_RECORD.format(count="29", **fields), _runs_db(_ninety_seven_rows(4, 25))), (
        "the live total is not what the sentence quoted, so quoting it must not pass")


def test_a_quoted_newest_stamp_is_re_derived_from_the_rows_and_not_the_task_file():
    """#4096 clause 5's mechanism: `max(started_at)`, as of the instant, to the second.

    #4096 measured three claims whose quoted `newest` was the task file's `last_run:` while
    naming `max(started_at)` as the source — #99's `2026-11-05T16:02:20Z` against a newest
    row of `16:00:56.355446`, #109's `2026-11-12T20:12:55Z` against `20:12:02.873188` — so
    the doc's own re-derivation command did not reproduce its own number. Seeded here in
    both directions: the row's own second passes, the `last_run:` second fails and the
    report says which value the command returns and how to make the sentence admissible.
    """
    rows = _ninety_seven_rows(4, 25)
    fields = {"count": "4", "instant": _SEED_INSTANT}
    good = _SEED_RECORD.format(newest=_SEED_NEWEST, **fields)
    assert _run_record_drift(good, _runs_db(rows)) == [], (
        "the newest row's own second must be admissible")
    bad = _SEED_RECORD.format(newest="2026-10-13T08:00:48Z", **fields)
    drift = _run_record_drift(bad, _runs_db(rows))
    assert len(drift) == 1 and "#97" in drift[0] and "last_run" in drift[0], (
        f"a stamp 15 s off the newest row produced {drift}")
    assert "08:00:33" in drift[0], (
        f"the report must name the value the command returns: {drift}")
    # #109's row form: the count and the instant stand *before* the command, and one bound
    # grades both halves — the cell reproduces under `< 2026-10-16T00:00Z`, as it does live
    # for `as of 2026-11-16`, which is the date-only form's reading.
    four = [("109", f"2026-10-{10 + i:02d}T08:00:33.146352+00:00") for i in range(4)]
    row = _SEED_RECORD_BEFORE.format(job="109", count="4", instant="2026-10-16",
                                     newest=_SEED_NEWEST)
    assert _run_record_drift(row, _runs_db(rows + four)) == [], (
        "a count written before its own command, #109's shape, must be read and graded")
    assert _run_record_drift(row, _runs_db(rows + four + [
        ("109", "2026-10-15T04:32:34.498247+00:00")])), (
        "a fifth run before the claimed instant makes the row's 4 wrong, and it says so")


def test_a_zero_run_claim_about_a_never_run_job_is_re_derived_too():
    """The `was 0 … and is still 0` pair, which is how #102's and #105's rows read.

    Both readings must be re-derived, because the second one is the load-bearing one: #102's
    row was written when the job had never run and says so again for a later date, and a row
    that quietly stopped being true is exactly #4096's class. Seeded with an empty population
    for the id (which the prunable rule cannot wave through — there are no rows to have lost)
    and with a run for it (which reddens the second reading, not the first).
    """
    base = _ninety_seven_rows(4, 25)
    text = _SEED_RECORD_ZERO.format(job="105", count="0", instant="2026-11-12",
                                    later="2026-11-16")
    assert _run_record_drift(text, _runs_db(base)) == [], (
        "a never-run job's zero count is verifiable and must pass")
    drift = _run_record_drift(text, _runs_db(base + [("105", _stamp("2026-11-14", 8 * 60))]))
    assert len(drift) == 1 and "2026-11-16" in drift[0], (
        f"the later reading went stale unseen: {drift}")
    assert "2026-11-12" not in drift[0], (
        f"the earlier reading is still true and must not be reported: {drift}")


def _pruning_case_rows(floor_day: str) -> list[tuple[str, int]]:
    """A daily #97 from 2026-10-16 to 10-23, with the store's floor set by `floor_day`.

    Both retention nodes read the same rows and the same claim; only where the floor sits
    differs, and that is the whole decision — the sweep's edge, not the number, tells the
    node whether a short count is a rotting sentence or a row it can no longer see. The
    `24` row is what holds the floor down: #97's own oldest row must not be the floor, or
    every count would be waved through as possibly pruned.
    """
    rows = [("24", f"{floor_day}T05:12:55.803980+00:00")]
    rows += [("97", f"2026-10-{16 + i:02d}T08:02:09.453354+00:00") for i in range(8)]
    return rows


#: #97's shape at live scale: seven of its eight rows fall before the claimed instant, so a
#: claim of eight is short by one, and whether that one is prunable is the question.
_PRUNE_CLAIM = ("is a record now (`select count(*), max(started_at) from runs where "
                "task_id=97` over `~/lloyd-data/workers.db` returned 8 runs as of "
                "2026-10-22T10:00Z, newest 2026-10-22T08:02:09Z)")


def test_a_count_that_may_have_been_read_off_pruned_rows_says_nothing():
    """Retention, not rot: a row the reading saw can be gone from the store.

    #97's live record quotes 27 runs as of `2026-11-16T06:20Z`; 26 of its rows survive that
    instant today, because the sweep prunes `runs` to a rolling ~30-day window. Its oldest
    surviving row sits 2.8 hours above the floor while its median surviving gap is 1.1 days
    and its claim is 1.1 days old — the horizon has advanced further than one #97 run, so a
    row can have left the store and no re-derivation can see it. The node must call that
    unverifiable, not wrong. Seeded at the same scale: the floor 2.8 hours below the id's
    oldest row, a daily cadence, and a claim one row short of the eight the rows hold.

    The paired node below runs the identical claim on the identical rows with the floor eight
    days lower, so this silence cannot be the whole rule in disguise.
    """
    drift = _run_record_drift(_PRUNE_CLAIM, _runs_db(_pruning_case_rows("2026-10-16")))
    assert drift == [], (
        "the count below the floor is unverifiable, and reporting it would file an item "
        "for a sentence that may well be true: " + str(drift))
    assert _run_record_claims(_PRUNE_CLAIM), (
        "the claim has to be found at all, or this silence proves nothing")


def test_a_count_short_by_more_than_the_store_could_have_pruned_is_reported():
    """The other edge of the waiver: a gap no plausible cadence explains is not retention.

    Same rows, same claim, same instant — but the floor sits eight days below the id's
    oldest row while its surviving rows run one a day. A pruned row would have had to sit in
    that eight-day gap with nothing else in it, so a short count is a defect in the sentence.
    This is the case the waiver must not swallow: a wrong number on a job with a long
    surviving tail is the rot #4096 was filed for, not the sweep's doing.
    """
    drift = _run_record_drift(_PRUNE_CLAIM, _runs_db(_pruning_case_rows("2026-10-08")))
    assert len(drift) == 1 and "states 8" in drift[0] and "returns 7" in drift[0], (
        f"seven rows against a claimed eight, in a store whose floor is eight days below "
        f"the oldest of them, is a rotting number: {drift}")


def test_a_claim_naming_another_job_in_its_region_is_not_graded_as_this_one():
    """#103's "3 rows, newest …, same query and date" is #103's reading.

    The sentence reuses #102's command text, so a region reader that bound every number in
    the neighbourhood to the command's id would grade #103's three rows as #102's zero and
    report a defect in prose that is true — the #4096 false-positive class again, this time
    on the run half. Silence is the pinned verdict, with the graded case in the same seed as
    the control that the reader is reading.
    """
    rows = [("103", f"2026-10-{11 + i:02d}T08:00:00.000000+00:00") for i in range(3)]
    text = ("#102 has never run (`select count(*) from runs where task_id=102` over "
            "`~/lloyd-data/workers.db` was 0 on 2026-10-16) while #103 has been armed and "
            "has run three times (3 rows, newest 2026-10-13T08:00:00Z, same query and "
            "date)")
    assert _run_record_drift(text, _runs_db(rows)) == [], (
        "silence is the verdict, and it is proof rather than luck: #102 has no rows at all "
        "and #103 has three before the claimed date, so a reader that leaked #103's number "
        "into #102's claim would report 3 against 0")
    graded = _run_record_claims(text)
    assert [c[0] for c in graded] == [102], (
        f"only the command's own id should be graded, and #103's own claim is the doc's "
        f"form for a later node to pick up: {graded}")


#: The live store the doc's commands name. `app.paths.WORKERS_DB` resolves through
#: `LLOYD_DATA`, which the suite's own fixtures relocate, and this node's whole subject is
#: the file at the path the doc cites — the same reason `_task_dir()` names the account's
#: home outright instead of importing a resolver.
WORKERS_DB = Path.home() / "lloyd-data" / "workers.db"


@live_vault
def test_every_run_record_the_doc_quotes_still_comes_out_of_the_command_it_quotes():
    """#4096's run-record half over the live tree: the doc and `~/lloyd-data/workers.db`.

    Opens the store read-only (`mode=ro`, never a write, and `kg.sqlite`'s one-reader rule
    is the precedent this follows) and re-derives each dated claim the §Watch the machinery
    prose and rows carry. `@live_vault` for the same reason as the arming node and the two
    membership nodes beside it: no round under test controls this queue, and the gate's
    `TESTS_MARK_EXPR` deselects it, so run it with
    `python -m pytest tests/test_autonomy_jobs_doc_claims.py -m live_vault -k run_record`
    from a detached worktree.

    Measured 2026-11-17 against a store whose floor is `2026-10-18T05:12:55Z` and whose
    newest row is `2026-11-17T08:08:06Z`: #109's "4 rows as of 2026-11-16" reproduces
    exactly (its 5th row arrived at 07:00:49Z on the 17th), #99's "4 rows, newest
    2026-11-12T21:30:41Z" reproduces exactly, #102's and #105's zero-run pairs reproduce,
    and #97's "27 runs as of 2026-11-16T06:20Z" is waived as prunable while its newest
    stamp reproduces. The one claim that did not reproduce — #99's earlier reading, which
    quoted the task file's `last_run:` `2026-11-05T16:02:20Z` under a `max(started_at)`
    sentence whose row reads `16:00:56Z` — is the retype this round made.
    """
    import sqlite3

    assert WORKERS_DB.exists(), f"{WORKERS_DB} is not on this box"
    conn = sqlite3.connect(f"file:{WORKERS_DB}?mode=ro", uri=True)
    try:
        claims = _run_record_claims(_live_prose())
        assert len(claims) >= 4, (
            f"the live doc yielded {len(claims)} dated run-record claims; #109, #99, #102 "
            f"and #105 alone give five readings, so the reader or the doc's form changed "
            f"and a clean verdict here would mean nothing")
        drift = _run_record_drift(_live_prose(), conn)
    finally:
        conn.close()
    assert not drift, "\n".join(drift)


# ── #2632 — no current sentence may claim a task file names the retired slot ──
#
# `autonomy/68-morning-brief-triage.md` carried `model: secondary` from 2026-04-22
# while `secondary_enabled: false` has been in force since `551e9044` (2026-09-20).
# This document described that line in the present tense in two places — §Ingest's
# "the only one whose task file still names the **secondary** engine" and §#68's
# "its `model: secondary` now names the slot" — and no node here pinned either one:
# the checks above read the doc against other sentences of the doc, and the one fact
# these two sentences depend on lives in another tree entirely (`~/obsidian/autonomy/`
# plus a config flag), so retyping the front matter would have left both sentences
# asserting an engine the box does not boot. Nothing in the gate would have noticed.
#
# The scan is therefore on the shapes of the two stale sentences, over `_live_prose()`
# only. §Review log keeps its dated "2026-10-12 — `stale`" entry saying what the file
# held that day, which is correct as written and is what the log exists for; a reader
# who takes that entry as current is reading a date. Past tense with its date and its
# item is also allowed in live prose — the hazard #2634 pinned stays stated, with
# `resolve_model_alias` and **#1555** in it.

#: Present-tense claims that a task file's `model:` line names the secondary engine.
#: `*{0,2}` because the doc bolded the word once and did not bold it the other time.
STALE_MODEL_CLAIMS = (
    re.compile(r"still names the \*{0,2}secondary\*{0,2}"),
    re.compile(r"`model: secondary`[^.]{0,160}\b(?:now|still)\b"),
)


def test_no_current_sentence_claims_a_task_file_names_the_retired_secondary_engine():
    """#2632 clause 5: the doc's two §#68 sentences move out of the present tense.

    Reverting either sentence — or writing a new one like it for some future retired
    slot — fails this. The second assertion is the positive half: §#68 has to say the
    value the file carries now, because a paragraph that only stops being wrong has
    replaced a claim with a silence, and the next reader learns nothing about where
    the job's 15-minute brief actually runs.
    """
    live = _flat(_live_prose())
    offenders = [p.pattern for p in STALE_MODEL_CLAIMS if p.search(live)]
    assert not offenders, (
        f"current prose claims a task file names the secondary engine again "
        f"(matched {offenders}); #2632 set `68-morning-brief-triage.md` to "
        f"`model: primary` on 2026-10-13, so the present tense is false — say what "
        f"it reads now, and keep any history dated and inside §Review log")

    section = _parked_job_section()
    assert "set it to `primary`" in section, (
        "§#68 no longer states the value #68's `model:` line carries, so the "
        "hazard's history is left with nothing to be the history of")
    assert "validate_tasks" in live, (
        "§#68 lost the sentence saying the linter now reports a `model:` naming a "
        "switched-off slot — the check is the reason the stale line could not "
        "survive a second time, and the doc is where a reader looks for that")


# ── #2633 — a `file:line` citation is a claim, so it gets checked like one ────
#
# Four citations in this document had already drifted by 2026-10-12 and nothing
# noticed: `1d41b432` ("arch-review: doc:autonomy-jobs — stale") corrected exactly
# four numbers in place — `tests/test_skill_tool_names.py` 137→150,
# `scripts/skill_lint.py` 276→281, `app/routers/backlog.py` 754→804,
# `BacklogPage.tsx` 571→572 — and the suite stayed green throughout, because the only
# citation any node resolved was `EVIDENCE_PILOT_TASK_IDS` at
# `test_the_pilot_frozenset_citation_resolves_to_the_line_it_names`. A number in prose
# is load-bearing here in a specific way: several sentences cite a line to prove the
# thing is *not* where a reader might assume ("not inside the verifier's own file"), so
# when the definition moves the sentence stops being evidence and still reads like it
# is. This is the class rule `growing-a-docstring-moves-every-line`: any docstring
# growth below a citation silently voids it.
#
# The rail is a resolver, not a list of pins: it reads every `path.ext:N` citation out
# of the live prose, works out which backticked symbol the doc quotes *beside* it, and
# asks the named file whether that line still is that symbol. A list of four pinned
# numbers would have had the same blind spot as the four it would have fixed — the
# next citation someone writes is not on the list.
#
# Scope is the §Review log's exclusion, and it is not a convenience: §Review log's
# 2026-09-12 entry cites `app/autonomy.py:710` for the worker-evidence gate, a number
# that was correct that day and is deliberately not corrected, because the entry
# records what was true on the day it says.
# `test_the_pilot_frozenset_citation_resolves_to_the_line_it_names` asserts that string
# is absent from live prose, and
# `test_the_dated_review_log_entry_keeps_what_was_true_that_day` asserts it IS present
# in the log — so a resolver that scanned the whole file would fight both of them
# instead of checking the claims. Neither is cited by a line number here, because this
# is the item about what happens to a number in prose.

#: A citation in the `path.ext:N` shape the doc uses for "go look at this line".
CITATION = re.compile(r"`([A-Za-z0-9_./-]+\.(?:py|tsx|ts|md|sh|json)):(\d+)`")

#: A backticked span. The doc wraps near 88 columns and a symbol's span can straddle
#: a wrap, so spans are matched only after `_flat` has collapsed the newlines.
QUOTED_SPAN = re.compile(r"`([^`\n]+)`")

#: One candidate symbol. A hyphen stays INSIDE the token: the doc quotes skill names
#: (`nightly-skills-management`) as often as it quotes identifiers, and splitting a
#: slug into `nightly` + `skills` + `management` invents three symbols the sentence
#: never said, then reports line numbers no reader asked for — the seeded perturbation
#: in `test_a_drifted_citation_names_the_line_and_where_the_symbol_actually_is` produced
#: four such locations for one citation before the hyphen was kept in the token. A slug
#: never matches a Python or TSX source line, so it can only ever be a candidate that
#: declines to resolve.
IDENT_TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")

#: Words that sit in backticks for a reason other than being a symbol to locate.
NOT_A_SYMBOL = frozenset({"py", "tsx", "ts", "md", "sh", "json", "true", "false",
                          "None", "True", "False", "id", "line"})

#: How far either side of a citation to look for the symbol the doc quotes beside it.
#: 320 characters is one or two sentences of this doc's prose: wide enough that
#: "`ALLOWED_TO_MENTION`) and `scripts/skill_lint.py:392` (`PHANTOM_EXEMPT`)" resolves
#: whichever side the name falls on, narrow enough that a citation is not credited to a
#: symbol named two sections away.
CITATION_WINDOW = 320

#: The `path:line` pairs live prose MUST cite. This is the vacuity guard, and it is a
#: SET rather than a count because of #2833: the guard used to compare against the
#: exact `(instances, distinct)` that was true the day #2633 wrote it, and `cffd22e6`
#: added one correct citation — `eval/djev_name_prior_probe.py:647`, in #96's Reads
#: cell, naming the line whose `now().astimezone()` makes the probe's stamp a local
#: date. Measured on the two commits either side of it, live prose went from 9
#: instances over 8 pairs at `a76859f9` to 10 over 9 at `cffd22e6`, one pair added and
#: none removed, and main went red over a sentence that was true. A count can only go
#: up when prose gains a citation and down when it loses one, so naming the pairs keeps
#: both things the count guard was for: a
#: resolver whose pattern stopped matching this shape finds none of them, and a
#: deletion of any citation this document depends on is named in the failure. What it
#: no longer does is punish an author for adding a true citation. Each annotation is
#: the symbol that line defines, which is what the drift resolver checks it against.
#:
#: Six pairs, down from the eight #4737 found: two of them were numbered cites into
#: `tests/`, a form that doc corpus now forbids (see the comment below the set), and
#: #2820 had already removed `eval/djev_name_prior_probe.py:647` from #96's
#: row. That citation was true the day `cffd22e6` wrote it and became false by an edit
#: to the function it pointed into — #2820 inserts a helper above that line, which is
#: exactly the way a `path:line` citation goes stale while the prose around it stays
#: right. The row now names `build_report` and `_now()` by symbol instead, and
#: `test_the_name_prior_report_row_states_a_utc_date_key_and_keeps_its_four_tokens`
#: forbids the numeric form coming back.
#: Re-pointed for #3403: resolving the vault root in `app/paths.py` and routing every
#: vault reader through it put an import above the first definition of nearly every
#: module, shifting each binding below it by one line — except `app/paths.py`, which
#: also grew the `IS_PRODUCTION_VAULT` derivation and its comment, so `VAULT_FACTS_ROOT`
#: moved 278→310 rather than 278→279. A set pinned to the old numbers would go red on a
#: doc whose citation had just been corrected, which is the worst thing a witness can do.
REQUIRED_CITATIONS = frozenset({
    "app/autonomy.py:3919",                        # `EVIDENCE_PILOT_TASK_IDS`. 2912→3112 when #4088's consumer re-drive block landed above it; 3112→3292 when #4135's pass-level hold did the same (181 lines); 3292→3420 when #4254's fleet-hold deduction landed above it (128 lines); 3420→3494 when #4304's once-per-occurrence catch-up marker landed above it (75 lines in, 1 out); 3494→3665 when #4299's chain-hold predicate and its two hold strings did the same (171 lines); 3665→3726 when #4622's cap notice and its trigger predicate landed above it (61 lines); 3726→3727 when #4920's `app.tool_surface` import landed above it (1 line); 3727→3878 when #5265's vault-land dispatch hold landed above it (151 lines); 3878→3919 when #5237's `app.atomic_io` import and the atomic-write comment blocks in `_update_task_field`, `_append_activity_log` and `_write_run_record` landed above it (+41 lines: 4 + 23 + 4 + 1 + 9). The doc's two live-prose cites were retyped in the same commit.

    # The two `tests/…` pairs this set used to require are gone by ruling, not by
    # accident, and are not to be re-added. #4737 re-cited the frozenset's pin as
    # `test_the_pilot_is_the_reflection_chain_plus_the_digester_and_two_writers_and_nothing_else`
    # in `tests/test_worker_evidence.py` and `ALLOWED_TO_MENTION` as a bare symbol in
    # `tests/test_skill_tool_names.py`, because a numbered cite into a test file is now
    # banned across `architecture/**` outright — `numeric_test_cites` in
    # `tests/test_architecture_coverage_doc_claims.py` refuses the shape over the whole
    # `ARCH_DOC_SURFACE` glob. Requiring a form the sibling corpus forbids would make
    # the two rails mutually unsatisfiable, which is #4363's shape two files apart.
    "scripts/skill_lint.py:392",                   # PHANTOM_EXEMPT. 282→392 when #4374's BURIED_TRIGGER check landed above it (110 lines).
    "agent_mcp/skills.py:88",                      # _QUARANTINE_STATUSES
    "app/routers/backlog.py:969",                  # backlog_task_delete, re-pointed 850→870 by #3701 (its resolver gained a collision check above it), then 870→895 by #3410 (the module docstring gained a dated re-measurement line above it), then 895→904 on 2026-11-22 (task-create allocates its id under the shared lock, above it), then 904→931 by #4525 (both writers in this module now call app.backlog_status.resolve_status instead of checking the enum inline, and the shared guards land above it), then 931→969 by #4699 (`_status_move_reason` and the route's reason comment landed above it — 38 lines, `wc -l` over the two checkouts on 2026-11-29)
    "web/src/components/pages/BacklogPage.tsx:572",   # DONE_WINDOW_DAYS
    "app/paths.py:310",                            # VAULT_FACTS_ROOT, added by #2795
})


def _pair(rel: str, line_s: str) -> str:
    """One citation as the guards compare on it: `path:line`, exactly as written."""
    return f"{rel}:{line_s}"


def _cited_pairs(text: str) -> set[str]:
    """The distinct `path:line` pairs `text` cites, through `CITATION` itself.

    A separate function rather than a re-run of the regex in the node, so the count
    inside `_citation_drift` and the required-set check beside it are the same match
    on the same slice — a second pattern of the author's own is how a guard starts
    agreeing with itself instead of agreeing with the document.
    """
    return {_pair(rel, line_s) for rel, line_s in CITATION.findall(text)}


def _cited_symbols(text: str, start: int, end: int) -> list[str]:
    """Identifiers the doc backticks near one citation, in the order it says them.

    A span is skipped when it contains `/` or `:`: those are paths and other
    citations, never the symbol being located. Everything else in the window is
    offered, which makes the check permissive in one direction only — a stray quoted
    word can make a drifted citation pass, it can never make a true one fail. That is
    the right bias for a rail whose failure costs an author a red node; the seeded
    nodes below are what prove it can still see the drift.
    """
    window = _flat(text[max(0, start - CITATION_WINDOW):min(len(text), end + CITATION_WINDOW)])
    found: list[str] = []
    for span in QUOTED_SPAN.findall(window):
        if "/" in span or ":" in span:
            continue
        found += [t for t in IDENT_TOKEN.findall(span) if t not in NOT_A_SYMBOL]
    return list(dict.fromkeys(found))


def _symbol_definition(rel: str, src_text: str, symbol: str) -> int | None:
    """The line where `symbol` is DEFINED in the file at `rel`, or None.

    Clause 2 asks the failure text to say where the symbol actually lives, and a
    first-occurrence search answers that question wrongly in the one file this item was
    filed over: `ALLOWED_TO_MENTION` is mentioned in a prose comment at
    `tests/test_skill_tool_names.py:41` and defined at :150, so a resolver reporting
    ":41" would send an author to retype a citation to a number that is not the
    definition either. Python goes through `ast`, which is the only way to be sure a
    name is being bound rather than used; everything else (this doc cites one `.tsx`)
    is matched against declaration keywords, with an `export`-prefixed line accepted
    because `web/src/…/BacklogPage.tsx:572` is the file where that matters.

    None is an answer, not a failure: it means the resolver will report where the name
    is *mentioned* instead, and say plainly that nothing there is a definition.
    """
    name = re.escape(symbol)
    if rel.endswith(".py"):
        try:
            tree = ast.parse(src_text)
        except SyntaxError:
            return None
        lines = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                bound = node.name
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                target = node.targets[0] if isinstance(node, ast.Assign) else node.target
                bound = getattr(target, "id", None)
            else:
                continue
            if bound == symbol:
                lines.append(node.lineno)
        return min(lines) if lines else None
    decl = re.compile(rf"^(?:export\s+)?(?:const|let|var|function|class|def)\s+{name}\b")
    for i, line in enumerate(src_text.splitlines()):
        if decl.match(line.strip()):
            return i + 1
    return None


def _citation_drift(text: str) -> tuple[int, int, list[str]]:
    """`(instances, distinct, drift lines)` for one slice of the document.

    Two counts because the doc cites one number twice — `app/autonomy.py:3292` appears
    in both §The functions and §Evidence pilot, so `instances > distinct` is the shape
    of today's prose and a node below asserts it. The pair count is no longer asserted
    as a number: see `REQUIRED_CITATIONS` for the #2833 failure that produced, and a
    citation carrying no symbol beside it is what `drift` reports, so nothing here
    needs a fixed total to notice either of those two things.

    Returned rather than asserted so a caller can feed it a seeded sentence; the nodes
    below are thin wrappers over the same measurement.
    """
    drift: list[str] = []
    seen: set[str] = set()
    instances = 0
    for m in CITATION.finditer(text):
        rel, line_s = m.group(1), m.group(2)
        line = int(line_s)
        instances += 1
        seen.add(_pair(rel, line_s))
        citation = f"`{rel}:{line_s}`"
        source = ROOT / rel
        if not source.is_file():
            drift.append(f"{citation}: no such file in this checkout")
            continue
        src_text = source.read_text(errors="replace")
        src_lines = src_text.splitlines()
        quoted = _cited_symbols(text, m.start(), m.end())
        if not quoted:
            drift.append(
                f"{citation}: no backticked symbol is quoted beside it, so nothing "
                f"here can confirm the number — quote the symbol the line defines")
            continue
        cited = src_lines[line - 1] if 0 < line <= len(src_lines) else ""
        if cited and any(re.search(rf"\b{re.escape(s)}\b", cited) for s in quoted):
            continue
        # Clause 2: say where the symbol IS. The first line that merely *mentions* it
        # is not the answer — `ALLOWED_TO_MENTION` appears in a docstring comment at
        # tests/test_skill_tool_names.py:41 and 109 lines below that is the definition
        # the citation means — so the location is found as a definition, and only falls
        # back to an occurrence when nothing in the file defines the name.
        lives = []
        for s in quoted:
            at = _symbol_definition(rel, src_text, s)
            if at:
                lives.append(f"`{s}` is defined at {rel}:{at}")
        if not lives:
            occurrences = [i + 1 for i, l in enumerate(src_lines)
                           if any(re.search(rf"\b{re.escape(s)}\b", l) for s in quoted)]
            if occurrences:
                shown = ", ".join(str(o) for o in occurrences[:3])
                lives = [f"{rel} mentions {'/'.join(quoted)} at line {shown}"
                         f"{'…' if len(occurrences) > 3 else ''} but defines none "
                         f"of them"]
            else:
                lives = [f"not one of {quoted} appears anywhere in {rel}"]
        reads = (cited.strip()
                 if cited else f"<no such line: {rel} ends at {len(src_lines)} lines>")
        drift.append(
            f"{citation} is not where this document says. {rel}:{line} reads "
            f"{reads!r}, and " + "; ".join(lives)
            + " — retype the number in the sentence, or the symbol it names has been "
              "renamed away and the sentence needs the new one")
    return instances, len(seen), drift


def test_every_live_prose_citation_resolves_to_the_symbol_beside_it():
    """#2633 clauses 1 and 3, and #2833 clause 1: every citation in the current prose
    points at its symbol, and a doc that GAINS a true citation stays green.

    Eighteen citation instances over seventeen distinct `path:line` pairs in the live
    prose at this commit (measured, not inherited: `_citation_drift(_live_prose())` on
    `00f02420`'s tree), of which the six in `REQUIRED_CITATIONS` are the ones this
    node requires — `EVIDENCE_PILOT_TASK_IDS` at `app/autonomy.py:3919` twice,
    §The functions and §Evidence pilot,
    plus `scripts/skill_lint.py:392`, `agent_mcp/skills.py:88`,
    `app/routers/backlog.py:969` (re-pointed from 904 by #4525, then to 969 by #4699),
    `web/src/components/pages/BacklogPage.tsx:572` and `app/paths.py:310` from #2795;
    the other eleven distinct pairs are ordinary citations the drift resolver weighs
    but does not require. Two pairs #2633's roster used to name are no longer in this
    doc at all:
    #4737 re-cited `tests/test_worker_evidence.py:686` and
    `tests/test_skill_tool_names.py:150` by symbol, over a corpus-wide ban on the
    numbered form into `tests/`, so requiring them would collide with that rail — see
    the comment on `REQUIRED_CITATIONS`. The tenth distinct pair in the file — `app/autonomy.py:710`,
    the worker-evidence gate as numbered on 2026-09-12 — lives only in the dated
    §Review log and is out of scope by design, which is clause 3;
    `test_the_pilot_frozenset_citation_resolves_to_the_line_it_names` already forbids
    it in live prose.

    The vacuity guard used to be `assert (instances, distinct) == (9, 8)`, which is a
    date disguised as a check: it held on the day #2633 wrote it and `cffd22e6` broke
    main by adding one correct citation to #96's Reads cell (#2833, measured on the two
    commits either side of it as 9/8 → 10/9, one pair added and none removed). Naming
    the pairs that must be present is the same strength where strength was wanted — a
    resolver whose pattern stopped matching finds none of them, and deleting any of
    these nine is named in the failure — and it stops charging an author a red node for
    a true sentence. `instances > distinct` is the one shape claim kept, because the
    double citation is the fact the two counts were introduced to hold.
    """
    instances, distinct, drift = _citation_drift(_live_prose())

    assert not drift, "; ".join(drift)

    missing = sorted(REQUIRED_CITATIONS - _cited_pairs(_live_prose()))
    assert not missing, (
        f"{len(missing)} citation(s) this document is pinned on are gone from live "
        f"prose: {missing} — either the sentence that made them was deleted, or the "
        f"pattern in CITATION stopped matching the shape they are written in, and a "
        f"resolver that matches nothing reports no drift, which is not a clean result")
    assert instances > distinct, (
        f"{instances} instances over {distinct} pairs: live prose is supposed to cite "
        f"one `path:line` twice (`app/autonomy.py:3292`, in §The functions and "
        f"§Evidence pilot), and an instances count equal to the distinct count means "
        f"the second of them is gone")

    # The guard's own failure mode, seeded: a slice holding no citation at all must be
    # refused, not read as a clean document. #2833 clause 2 — nothing here is skipped,
    # xfailed or deleted, and this is the read that proves the rewritten guard can
    # still go red.
    blind_instances, blind_distinct, blind_drift = _citation_drift(
        "A slice with nothing in `path.ext:N` shape at all.")
    assert (blind_instances, blind_distinct, blind_drift) == (0, 0, []), (
        f"the seeded no-citation slice counted {blind_instances}/{blind_distinct} with "
        f"drift {blind_drift} — CITATION matches something it should not, so the "
        f"control below is weighing the wrong thing")
    blind_pairs = _cited_pairs("A slice with nothing in `path.ext:N` shape at all.")
    assert blind_pairs == set(), (
        f"the seeded slice resolved to {sorted(blind_pairs)}, which is not the empty "
        f"set the control needs")
    assert REQUIRED_CITATIONS - blind_pairs == REQUIRED_CITATIONS, (
        "the required-set guard found citations in a slice that holds none, so a "
        "resolver that stopped matching this doc's shape could report a clean "
        "document — the vacuity case #2633 clause 3 was written for")


def test_a_drifted_citation_names_the_line_and_where_the_symbol_actually_is():
    """#2633 clause 2, seeded: the failure text is the repair.

    The perturbation is the exact drift #2633 was filed for: `ALLOWED_TO_MENTION`'s
    definition sat at `tests/test_skill_tool_names.py:137` and moved to :150 when that
    file's docstring grew. Seeding :137 and reading the message must be enough to fix
    the sentence — no hunt, because the hunt is the thing that was never done.

    The sentence's OTHER citation is derived rather than written down. It used to name
    `scripts/skill_lint.py:282` literally, which held until #4374 landed a check above
    `PHANTOM_EXEMPT` and moved it to :392 — at which point the seed drifted on its own
    and this node reported two drifts where it asserts one. Asking `_symbol_definition`
    where the frozenset is bound today means exactly one citation in this seed drifts,
    the seeded one, whatever line `PHANTOM_EXEMPT` happens to sit on.
    """
    phantom_line = _symbol_definition(
        "scripts/skill_lint.py",
        (ROOT / "scripts/skill_lint.py").read_text(errors="replace"),
        "PHANTOM_EXEMPT")
    assert phantom_line, "PHANTOM_EXEMPT has no findable definition to cite"
    seeded = ("Two linters enforce rule 4. `tests/test_skill_tool_names.py:137` "
              f"(`ALLOWED_TO_MENTION`) and `scripts/skill_lint.py:{phantom_line}` "
              "(`PHANTOM_EXEMPT`) let `nightly-skills-management` write the phantom "
              "names down.")

    instances, distinct, drift = _citation_drift(seeded)

    assert (instances, distinct) == (2, 2), (
        f"the seeded sentence holds 2 citations, resolver saw {instances} "
        f"({distinct} distinct)")
    assert len(drift) == 1, f"expected exactly the seeded citation to drift: {drift}"
    msg = drift[0]
    assert "`tests/test_skill_tool_names.py:137`" in msg, msg
    assert "tests/test_skill_tool_names.py:150" in msg, (
        f"the message does not say where the symbol really is: {msg}")
    assert "ALLOWED_TO_MENTION" in msg, msg


def test_the_resolver_ignores_a_citation_that_lives_only_in_the_dated_review_log():
    """#2633 clause 3: §Review log's stale number stays a record, not a failure.

    Three facts, because the exclusion is only safe if all three hold. (a) The
    resolver run over this document's live prose reports nothing about
    `app/autonomy.py:710`, and the string is still in §Review log — clause 3's
    requirement. (b) The SAME citation and symbol, fed as live prose, DOES drift, so
    "not reported" is the scope doing the work rather than a blind pattern: the
    2026-09-12 entry cites `app/autonomy.py:710` for `EVIDENCE_PILOT_TASK_IDS`, which
    is defined at `app/autonomy.py:3292` today (#2675 moved it there from 2818 by
    writing the roster's per-id reasons above it, #4088 and then #4135 moved it again
    by landing blocks above it) — seed that sentence as live prose
    and it drifts, naming 3292. (c) The two existing nodes that keep the log's
    history honest (`test_the_pilot_frozenset_citation_resolves_to_the_line_it_names`
    forbidding the number in live prose, `test_the_dated_review_log_entry_keeps_what_was_true_that_day`
    requiring it in the log) still assert their own pair of claims — this node neither
    replaces them nor needs either to change.
    """
    instances, distinct, drift = _citation_drift(_live_prose())

    assert "app/autonomy.py:710" in _review_log(), (
        "the 2026-09-12 review-log entry no longer cites `app/autonomy.py:710`; if the "
        "history was rewritten rather than corrected, clause 3 has nothing to exclude")
    assert not [d for d in drift if "app/autonomy.py:710" in d], (
        f"the resolver reported the log's historical citation as drift: {drift}")
    assert "app/autonomy.py:710" not in _live_prose(), (
        "the historical number has crept back into current prose, which "
        "test_the_pilot_frozenset_citation_resolves_to_the_line_it_names forbids; this "
        "node must keep failing for THAT reason and not look like a resolver bug")

    seeded = ("the pilot frozenset `EVIDENCE_PILOT_TASK_IDS` is in "
              "`app/autonomy.py:710` and not in `workers/evidence.py`, which is what "
              "the review found")
    seeded_instances, seeded_distinct, seeded_drift = _citation_drift(seeded)
    assert (seeded_instances, seeded_distinct) == (1, 1), seeded_instances
    assert len(seeded_drift) == 1, (
        f"a live-prose sentence citing :710 for `EVIDENCE_PILOT_TASK_IDS` must drift, "
        f"or the exclusion above is a blind spot rather than a scope: {seeded_drift}")
    # The number the drift must name is READ from the source, not remembered: the
    # pilot frozenset moved from 2818 to 2830 when #2675 wrote its roster reasons
    # above the definition, and a hardcoded expectation here would have reported
    # that legitimate move as a resolver failure.
    where = next(n for n, text in
                 enumerate((ROOT / "app" / "autonomy.py").read_text().splitlines(), 1)
                 if text.startswith("EVIDENCE_PILOT_TASK_IDS = frozenset("))
    assert f"app/autonomy.py:{where}" in seeded_drift[0], seeded_drift[0]


#: The two exemption lists the §linters paragraph quantifies, in the files it names.
EXEMPTION_LISTS = (("tests/test_skill_tool_names.py", "ALLOWED_TO_MENTION"),
                   ("scripts/skill_lint.py", "PHANTOM_EXEMPT"))


def _exemption_names(source: str, name: str) -> set[str]:
    """The string entries of one exemption list, read with `ast`.

    Parsed, not imported: `tests/test_skill_tool_names.py` is a test module and
    `scripts/skill_lint.py` reaches for the vault at import, and the claim being
    checked is about the *literals in the file* — which is also the only way to see
    `frozenset({...})` and a bare `{...}` as the same shape, since the two lists are
    written those two different ways.
    """
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        target = node.targets[0] if isinstance(node, ast.Assign) else node.target
        if getattr(target, "id", None) != name:
            continue
        return {c.value for c in ast.walk(node.value)
                if isinstance(c, ast.Constant) and isinstance(c.value, str)}
    raise AssertionError(f"{name} is no longer an assignment in its source file")


#: Spelled-out numbers, because this doc writes "seven-name", not "7-name".
WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
         "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12}


def _linters_paragraph() -> tuple[int, list[str]]:
    """The size and the chain names the §linters paragraph states, read off the doc.

    Derived rather than typed because the paragraph is the thing under test. It says
    "each carries a seven-name exemption list of which three entries are this chain"
    and then names those three, so both numbers come from its own words: retype the
    sentence to "eight-name" and the rail follows the sentence, while a name added to
    one file without the sentence being told reddens it. That is the drift #2633 is
    about, and why a symbol-line pin would have missed it — appending an entry to a
    set literal moves no definition line.

    The names are extracted from between "let " and " write the phantom names down"
    rather than from a comma pattern, because the doc closes its list with "and", and
    an `A`, `B` and `C` shape is exactly what a comma-only regex drops silently — a
    dropped name is a membership claim this node would then stop checking.
    """
    para = _flat(_live_prose())
    m = re.search(r"a (\w+)-name exemption list of which (\w+) entries are this chain",
                  para)
    assert m, (
        "§linters no longer states the exemption lists' size and chain count in one "
        "sentence; this node reads both out of that sentence and cannot guess")
    size, count = WORDS.get(m.group(1)), WORDS.get(m.group(2))
    assert size and count, f"unspelled number in the exemption sentence: {m.group(0)}"
    # Windowed from the size sentence rather than searched whole-document: the first
    # `let ` in this doc sits 36,107 characters before that sentence, and a lazy `.+?`
    # across the whole file reaches past it and collects every backticked word in
    # between — 344 comma-separated spans over 36,375 characters on today's text, which
    # would silently widen "the chain's three entries" into "everything". 700 characters
    # is a floor on the same property the stop below makes a hard bound.
    window = para[m.start():m.start() + 700]
    named = re.search(r"let (.+?) write the phantom \w+ down", window)
    assert named, (
        "§linters no longer names the chain skills it says are exempt, so there is "
        "nothing here to check membership against")
    # The bound the window exists for, checked rather than assumed: `para` is flat, so
    # a heading inside the window would mean the window crossed out of §linters and the
    # name list below would be collecting the NEXT section's quoted words as claimed
    # chain entries. Today the next heading is 3,453 characters away, so 700 is inside
    # the paragraph with room; if the paragraph is ever edited down to under 700
    # characters this fires and the window is what needs retuning.
    nxt = para.find(" ## ", m.start())
    assert nxt == -1 or nxt > m.start() + 700, (
        f"the 700-character window runs past the §linters paragraph into the next "
        f"section (heading at +{nxt - m.start()}), so the chain-name list below is no "
        f"longer the sentence's own")
    chain = re.findall(r"`([\w-]+)`", named.group(1))
    assert chain, f"no backticked skill names between 'let' and 'write down': {para[:200]}"
    assert len(chain) == count, (
        f"§linters says {count} entries are this chain and then names {len(chain)} "
        f"({chain}) — the sentence disagrees with itself, so neither number can be "
        f"trusted as the claim")
    return size, chain


def _exemption_verdict(sources: dict[str, str], size: int,
                       chain: list[str]) -> list[str]:
    """Complain about these two exemption-list sources against the doc's sentence.

    An empty list means the sentence and the files agree. One function because the whole
    point is that seeded bytes get the SAME judgement the real ones get — an assertion
    hand-copied into a perturbation node is a second rule, and the thing being tested
    here is that one rule fires.

    A name's absence is reported even when the size happens to match: swapping one
    entry for another keeps the count and voids the sentence all the same.
    """
    problems: list[str] = []
    names = [n for _, n in EXEMPTION_LISTS]
    measured = {n: _exemption_names(sources[n], n) for n in names}

    for rel, name in EXEMPTION_LISTS:
        other = [n for n in names if n != name][0]
        if len(measured[name]) != size:
            problems.append(
                f"{name} in {rel} holds {len(measured[name])} names, while §linters "
                f"says each list carries {size} — measured now: "
                f"{name}={sorted(measured[name])}, {other}={sorted(measured[other])}")
        missing = [c for c in chain if c not in measured[name]]
        if missing:
            problems.append(
                f"{name} in {rel} no longer exempts {missing}, which §linters says "
                f"write the phantom names down as their job — measured: "
                f"{sorted(measured[name])}")
    return problems


def _real_exemption_sources() -> dict[str, str]:
    """The two files' text, keyed by the list name each one carries."""
    return {name: (ROOT / rel).read_text(errors="replace")
            for rel, name in EXEMPTION_LISTS}


def test_the_exemption_lists_are_the_size_and_membership_the_paragraph_claims():
    """#2633 clause 4: `ALLOWED_TO_MENTION` and `PHANTOM_EXEMPT`, measured.

    §linters says "each carries a seven-name exemption list of which three entries are
    this chain", and names the three. Both halves re-measured from the two files the
    paragraph cites (`ALLOWED_TO_MENTION` in `tests/test_skill_tool_names.py`,
    `PHANTOM_EXEMPT` in `scripts/skill_lint.py` — named without numbers, because a
    number in prose is the thing this item is about): 7 names in each today, and all
    three of `nightly-skills-management`, `trajectory-skill-mining` and
    `nightly-skill-consolidation` present in both.

    The size and the three names are read out of the doc's own sentence rather than
    typed here, which is what makes adding a name to one file without retyping the
    sentence a failure: the files move, the claim does not. And
    `test_growing_one_exemption_list_reddens_the_rail` feeds seeded bytes through the
    same `_exemption_verdict`, so the shape of this node's failure is known before an
    author has to read it.

    What is deliberately NOT asserted is equality between the two lists. The
    paragraph's own words are that they are "hand-maintained in two different files,
    with nothing pinning them equal", and that is a statement about how they are kept,
    not a contract about their contents: pinning equality would forbid exempting a
    skill in one linter and not the other, which two different checks may each decide
    for themselves.
    """
    size, chain = _linters_paragraph()

    assert len(chain) == 3, (
        f"§linters names {chain} as this chain's entries; its sentence says three, so "
        f"either the list of names or the words 'which three entries' moved")

    problems = _exemption_verdict(_real_exemption_sources(), size, chain)
    assert not problems, "\n".join(problems)


def test_growing_one_exemption_list_reddens_the_rail():
    """Clause 4's failure leg, seeded: the drift a line-number pin cannot see.

    `PHANTOM_EXEMPT` gains one entry and the sentence still says seven. Appending to a
    set literal moves no definition line, so every `scripts/skill_lint.py:392`-style
    check — including the citation resolver above in this same file — stays green while
    the sentence goes stale. That is the drift #2633 was filed for, so its failure is
    exercised rather than assumed:

      * exactly one complaint, naming the grown list, the sentence's number and BOTH
        measured sets, so a reader can see which file is the odd one out;
      * the untouched pair judged at the same `size + 1` complains about the OTHER list
        instead, which is the sentence's word `each` doing its work: growing one file
        and retyping the number strands the file that did not grow;
      * both sources gain the entry and the sentence is retyped to eight: passes. The
        rail follows a corrected claim rather than fossilising today's count, so a real
        eighth exemption can be landed by the same edit in both places.
    """
    size, chain = _linters_paragraph()
    grown_name = EXEMPTION_LISTS[1][1]
    real = _real_exemption_sources()
    grown_text = real[grown_name].replace(
        f"{grown_name} = frozenset({{",
        f'{grown_name} = frozenset({{\n    "some-new-skill",', 1)
    assert grown_text != real[grown_name], (
        f"the seeded edit matched nothing in {EXEMPTION_LISTS[1][0]}; the list literal "
        f"there changed shape and this node now proves nothing")

    grown = _exemption_names(grown_text, grown_name)
    assert len(grown) == size + 1, sorted(grown)
    assert "some-new-skill" in grown and "some-new-skill" not in real[grown_name]

    problems = _exemption_verdict(
        {**real, grown_name: grown_text}, size, chain)
    assert len(problems) == 1, f"expected exactly one complaint, got: {problems}"
    msg = problems[0]
    assert grown_name in msg, msg
    assert f"{size + 1} names" in msg, msg
    for _, other_name in EXEMPTION_LISTS:
        assert f"{other_name}=" in msg, (
            f"the message omits {other_name}'s measured set, so the reader cannot tell "
            f"which of the two files is the odd one out: {msg}")
    assert "some-new-skill" in msg, msg

    other_name = EXEMPTION_LISTS[0][1]
    at_eight = _exemption_verdict({**real, grown_name: grown_text}, size + 1, chain)
    assert len(at_eight) == 1 and other_name in at_eight[0], (
        f"with one list grown and the sentence retyped to {size + 1}, the verdict "
        f"should now complain about the list that did NOT grow: {at_eight}")

    both_text = real[other_name].replace(
        f"{other_name} = {{", f'{other_name} = {{\n    "some-new-skill",', 1)
    assert both_text != real[other_name], (
        f"the seeded edit matched nothing in {EXEMPTION_LISTS[0][0]}")
    assert not _exemption_verdict(
        {other_name: both_text, grown_name: grown_text}, size + 1, chain), (
        "the verdict still complains when both lists carry the entry and the sentence "
        "says the number they carry, so a legitimate eighth exemption could never be "
        "landed")


# ── #2722: the runner job's own schedule and prune, checked from the repo ────
#
# The task file and its skill are vault paths and land through
# `automod_vault_land`, so nothing in the vault can carry a test. What the repo
# *can* do is read those two published definitions and refuse them when they
# stop meaning what the item asked for — which is what the two nodes below do.

_RETAG_JOB = "98-retag-untagged-facts.md"
_ALARM_JOB = "60-knowledge-health-report.md"
_RETAG_SKILL = Path("retag-untagged-facts") / "SKILL.md"


def _front_matter(name: str) -> dict:
    """The job's own fields, as the scheduler's reader would take them."""
    import yaml

    text = (Path.home() / "obsidian" / "autonomy" / name).read_text(encoding="utf-8")
    fm = text.split("---", 2)
    assert len(fm) == 3, f"{name} has no front matter to read a schedule from"
    return yaml.safe_load(fm[1])


def test_the_retag_runner_declares_its_own_rate_and_an_earlier_hour_than_the_alarm():
    """Clause 2: the repair is ordered before the report that reads its tree.

    Both halves are needed and neither is decoration. `frequency:` has to be on
    the file itself: #24 — the job #98 names as its parent — runs `6x-daily`, so a
    child that inherited a rate would be scheduled six times a day against a
    nightly repair, and `validate_tasks.py` treats a contradicting
    `runs_per_day:` as exactly that error. And the hour is the only ordering the
    scheduler enforces here, because `depends_on` cannot bound a child of a
    6x-daily parent.

    The hour is machine-local, not UTC: `_is_preferred_hour` compares
    `_local_hour()` to the list (`app/autonomy.py:2150`), and #60's own pair —
    hour 4, `next_run` 11:00Z — proves the frame on a UTC-7 box. So the test
    compares the declared hours to each other, which is frame-free, and refuses
    any file that quietly redefines what its number means.
    """
    import yaml

    runner = _front_matter(_RETAG_JOB)
    alarm = _front_matter(_ALARM_JOB)

    assert runner.get("frequency"), (
        f"{_RETAG_JOB} declares no frequency of its own, so its rate would come from "
        f"a default rather than from a decision — #24, the parent it names, is 6x-daily")
    assert runner["frequency"] == alarm["frequency"] == "daily", (
        f"runner {runner['frequency']!r} vs alarm {alarm['frequency']!r}: the report "
        f"that reads the repaired tree has to be the same night's")
    assert not runner.get("runs_per_day") or runner["runs_per_day"] == 1, (
        f"runs_per_day: {runner.get('runs_per_day')!r} contradicts a daily rate, which "
        f"is the shape validate_tasks.py calls out")

    runner_hours, alarm_hours = runner.get("preferred_hours"), alarm.get("preferred_hours")
    assert runner_hours and alarm_hours, (
        "ordering this job against the alarm is the hour, not depends_on: #24 has no "
        "window, so the dependency cannot bound when the child becomes eligible")
    assert min(alarm_hours) == 4, (
        f"the alarm job's window moved to hour {min(alarm_hours)}; the clause's 'before "
        f"the Knowledge Health Report' is stated against hour 4 and has to move with it")
    assert min(runner_hours) < min(alarm_hours), (
        f"runner hour {min(runner_hours)} is not earlier than the alarm's "
        f"{min(alarm_hours)}: the report would read the un-repaired tree and the alarm "
        f"buys one more red night, which is the whole point of the ordering")

    body = (Path.home() / "obsidian" / "autonomy" / _RETAG_JOB).read_text(encoding="utf-8")
    assert "_local_hour" in body, (
        f"{_RETAG_JOB} states an hour without naming the frame it is measured in; the "
        f"gate compares machine-local hours, so a UTC reading of the same number is a "
        f"different night")
    assert yaml.safe_load(
        body.split("---", 2)[1]
    )["next_run"].endswith("+00:00"), "next_run has to be the UTC form"


def test_the_runner_keeps_seven_snapshots_and_cannot_reach_the_store_or_a_quarantine(tmp_path):
    """Clause 3: the prune is a number, and it is pointed only at snapshots.

    Step 4 of `skills/retag-untagged-facts/SKILL.md` is what bounds the store this
    job opens: the facts tree measured 46,109 `.md` files on 2026-11-03, and
    `scripts/groundskeeper/retention-sweep.py` has no pattern for `facts-snapshot-*`,
    so an unpruned nightly `cp -al` grows forever. Reading the command out of the
    skill rather than restating it is deliberate — the run executes the skill's
    line, so that is the line worth breaking here.

    Two failure modes are the expensive ones, and both are checked: a keep-count
    that drifts (the store grows, silently), and a glob that also matches its
    neighbours — `facts/` is the live store and `facts-quarantine-*` is the
    2026-09-23 incident's evidence, and an `rm -rf` that reached either would be a
    second incident on the night of a repair.
    """
    skill = (Path.home() / "obsidian" / "skills" / _RETAG_SKILL).read_text(encoding="utf-8")
    kept = re.search(r"[Kk]eep[s]? (?:exactly )?(\d+) ", skill)
    assert kept, "the prune step states no keep-N as a number, so nothing bounds the store"
    n = int(kept.group(1))
    assert n == 7, f"the skill keeps {n} snapshots; clause 3 is stated as the newest 7"

    command = re.search(r"ls -1d facts-snapshot-\*/[^\n]*?xargs -r rm -rf --", skill)
    assert command, (
        "the prune step no longer prints the command it runs, so this test would be "
        "checking a shape the runner does not execute")

    root = tmp_path / "vault-derived"
    (root / "facts" / "Entity").mkdir(parents=True)
    (root / "facts" / "Entity" / "Entity-state.md").write_text("the live store\n")
    quarantine = root / "facts-quarantine-20260923T070837Z"
    quarantine.mkdir()
    (quarantine / "held.md").write_text("the 2026-09-23 incident's evidence\n")
    snapshots = [f"facts-snapshot-20261013T{i:02d}0000Z" for i in range(10)]
    for name in snapshots:
        (root / name / "Entity").mkdir(parents=True)
        (root / name / "Entity" / "Entity-state.md").write_text("linked bytes\n")

    subprocess.run(command.group(0), shell=True, cwd=root, check=True)

    left = sorted(p.name for p in root.glob("facts-snapshot-*"))
    assert left == sorted(snapshots[-n:]), (
        f"kept {left}; the prune must drop the oldest {10 - n} and keep the newest "
        f"{n} by name order, which is the timestamp order")
    assert (root / "facts" / "Entity" / "Entity-state.md").read_text() == "the live store\n", (
        "the prune touched the live facts tree")
    assert (quarantine / "held.md").exists(), (
        "the prune reached facts-quarantine-*: that glob has to match snapshots only")


def test_the_runner_definition_orders_snapshot_then_apply_then_the_scan():
    """Clause 1's ORDER, pinned in the repo rather than read off a vault path.

    The runner is three commands plus a prune, and the order is the whole of its
    safety: an apply that runs before `cp -al` rewrites up to 831 files with no
    witness of what they said beforehand, and a prune that ran before the scan
    would have deleted the snapshot the scan's reading is compared against. The
    two nodes above check the job's rate, its hour and its prune command — none
    of them can see an order, so a definition that quietly reordered the steps
    would still pass both.

    Both surfaces are checked because both reach the worker: `_build_task_prompt`
    (`app/autonomy.py`) renders the skill body together with the front-matter
    `description`, so a body that says snapshot-first beside a description that
    lists the apply first is a live contradiction, not a documentation slip. The
    deletion marker differs per surface for a reason — the skill states the prune
    as the command it runs (`rm -rf`), the description states it as prose
    ("keeping the newest 7") — and the skill's own "snapshot, then apply, then
    log, then prune" line is why the word `prune` cannot serve as a marker there.
    """
    runner = _front_matter(_RETAG_JOB)
    assert runner["skill_name"] == "retag-untagged-facts", (
        f"the task names skill {runner['skill_name']!r}, so the definition this test "
        f"reads is not the one the scheduler renders into the prompt")

    core = ("cp -al", "retag_untagged_facts.py --apply", "kg_hygiene.scan")

    skill = (Path.home() / "obsidian" / "skills" / _RETAG_SKILL).read_text(encoding="utf-8")
    body = skill.split("---", 2)[2]
    steps = [body.index(m) for m in core] + [body.index("rm -rf")]
    assert steps == sorted(steps), (
        f"the skill's steps sit at {steps}, not in the order snapshot → apply → scan → "
        f"prune: an apply ahead of the snapshot leaves an 831-file rewrite unwitnessed, "
        f"and a prune ahead of the scan deletes the witness")

    desc = runner["description"]
    said = [desc.index(m) for m in core] + [desc.index("keeping the newest 7")]
    assert said == sorted(said), (
        f"the task's own `description` orders the steps as {said}, and that field is "
        f"rendered into the prompt beside the skill, so the two definitions have to "
        f"agree on the order rather than merely both be present")


# ── #2805 — a job that has run is not a job that never ran ────────────────────

#: A never-run claim, in either tense this doc writes it in. The claim is not
#: forbidden — #98's was true on 2026-10-16 — only the *undated* one is: both jobs
#: fire daily, so the sentence is false the morning after it is written and nothing
#: on the page says when it was worth reading. "never been bound to disk" (:158,
#: :462) is deliberately outside this: it describes a count, not a job.
_NEVER_RUN = r"\bhas never run\b|\bnever ran\b|\bnever runs\b|\bhas never been run\b"

#: The two halves of the 2026-10-12 statement #2805 retires — the module's creation
#: timestamp and its absence from disk — spelled to catch either tense, because the
#: §Review log keeps it in the past and live prose may hold neither.
_SUPERSEDED_97_CLAIM = (
    r"created at 19:52Z",
    r"\b(?:does|did) not exist on disk\b",
)

#: A run count written so a later reader can tell how stale it is: a number, the word
#: "run", and the date it was measured on. The optional `T…` tail is what #2833 adds.
#: The §Watch the machinery record was re-dated by `cffd22e6` as "4 runs as of
#: 2026-10-16T10:00Z" — a count MORE precise than the "3 runs as of 2026-10-16" it
#: replaced — and the old shape's trailing `\b` sat between the day and the `T`, two
#: word characters with no boundary between them, so the shape matched nothing and the
#: node reported a timestamped count as an undated one. The rail is on a count
#: carrying its date at all; how many digits follow the date is not the defect.
DATED_RUN_COUNT = re.compile(
    r"\b\d+ runs? as of 20\d\d-\d\d-\d\d(?:T\d\d:\d\d(?::\d\d)?Z?)?\b")

#: A period ends a sentence only where whitespace follows it, so the three
#: spellings here whose periods sit inside a path — `retag_untagged_facts.py`,
#: `~/lloyd-data/workers.db`, `~/.local/state/` — do not end one. The two extra
#: lookbehinds are the doc's other habit: it bolds whole lead-in sentences, and
#: `not this page's.** The defect` is a sentence boundary that a plain `[.!?]`
#: split reads as one sentence, quietly lending a claim a date it does not carry.
_SENT_SPLIT = re.compile(
    r"(?:(?<=[.!?])|(?<=[.!?][*_`])|(?<=[.!?][*_`]{2}))\s+"
)


def _live_sentences() -> list[str]:
    """Live prose as sentences. Table rows are dropped: a cell is not a sentence,
    and both membership tables are pinned by their own nodes above."""
    body = "\n".join(ln for ln in _live_prose().splitlines()
                     if not ln.lstrip().startswith("|"))
    return [s.strip() for s in _SENT_SPLIT.split(_flat(body)) if s.strip()]


def _undated_never_run(sentence: str) -> bool:
    """True for a sentence that says some `#N` never ran without saying when, or
    how to re-check it.

    The re-derivation half is `select count(*) from runs where task_id=N` naming one
    of the ids in the sentence — the command the doc already uses for exactly this
    at §Watch the machinery — because a date alone only marks the claim as rotting,
    while the command is what lets the next pass settle it in one query.
    """
    ids = re.findall(r"#(\d+)", sentence)
    if not ids or not re.search(_NEVER_RUN, sentence, re.I):
        return False
    dated = re.search(r"\b20\d\d-\d\d-\d\d\b", sentence)
    commanded = any(f"select count(*) from runs where task_id={i}" in sentence
                    for i in ids)
    return not (dated and commanded)


def _watch_section() -> str:
    """§Watch the machinery, up to the next `##` heading, as written (not flat)."""
    after = _text().split("## Watch the machinery", 1)
    assert len(after) == 2, (
        "architecture/autonomy-jobs.md has no §Watch the machinery section — clause 1 "
        "names that section as where #97's record belongs")
    return re.split(r"\n## ", after[1], 1)[0]


def _watch_paragraph(marker: str) -> str:
    """The §Watch the machinery paragraph carrying `marker`, prose flattened."""
    for para in _watch_section().split("\n\n"):
        if marker in _flat(para):
            return _flat(para)
    raise AssertionError(
        f"no §Watch the machinery paragraph contains {marker!r}; the confirmed record "
        "has to sit in the section whose table row it confirms")


def _review_log_entries() -> list[tuple[str, str]]:
    """§Review log as `(first line, flattened body)` per bullet.

    The first line stays a line rather than joining the body because it is what
    carries the entry's date, and clause 2 is about an entry whose *own line* begins
    with that date — flattening it away is what let the 2026-10-12 count survive as
    "the day this was written".
    """
    entries: list[str] = []
    for line in _review_log().splitlines():
        if re.match(r"^\s*[-*] ", line):
            entries.append(line)
        elif entries:
            entries[-1] += "\n" + line
    return [(e.splitlines()[0], _flat(e)) for e in entries]


def test_no_live_sentence_reports_97_as_never_run_and_the_record_names_its_command():
    """Clause 1. §Watch the machinery said #97 had never run and that its journal
    did not exist on disk, and named the skill and the module's `record()` docstring
    as the sources of its reads and writes — an admission, it turned out, that the
    row had been written before the job had anything to be read against.

    Both claims are now retired from live prose, and the replacement paragraph has to
    be the thing that can be re-checked: the command, the store it runs over, the
    journal, the first run's UTC timestamp, and a count written as a dated one. The
    count itself is asserted as a *shape* and never as a number — #97 fires daily at
    ~08:0xZ, so the figure measured on 2026-10-16 is one run stale the next morning,
    and freezing it would rebuild the exact rot this item exists to close.

    #2833 is that rot arriving inside the guard rather than the prose: `cffd22e6`
    redated the count to `2026-10-16T10:00Z` and the shape, whose `\b` landed between
    the day and the `T`, saw no date at all. The shape now takes the optional
    `THH:MMZ` tail — a count dated to the hour is dated — and keeps refusing a count
    with no date, which the two probes below are what pin.
    """
    offending = [s for s in _live_sentences()
                 if re.search(r"#97\b", s) and re.search(_NEVER_RUN, s, re.I)]
    assert not offending, (
        f"live prose reports #97 as never having run again: {offending} — its first run "
        f"was 2026-10-13T08:06:10Z, so the claim is false today and the only place it "
        f"may survive is a dated §Review log entry")

    missing = [s for s in _live_sentences()
               if "landed_outcomes.jsonl" in s
               and re.search(r"\b(?:does|did) not exist\b|\bis absent\b", s, re.I)]
    assert not missing, (
        f"live prose still reports the landed-outcomes journal as absent from disk: "
        f"{missing} — #97's `--record` run appends a row to it every night")

    para = _watch_paragraph("select count(*) from runs where task_id=97")
    assert "~/lloyd-data/workers.db" in para, (
        "the confirmed record does not name the store its own command reads, so a "
        "reader who finds the count stale has nowhere to re-derive it from")
    assert "~/.local/state/lloyd-automod/landed_outcomes.jsonl" in para, (
        "the confirmed record does not name the journal it says holds a row per run")
    # The probe pair first, which is this file's convention for a shape rail: a shape
    # that cannot fail is decorative, and #2833 is the same defect pointing the other
    # way — the old shape could not see the timestamped spelling at all, so on the
    # sentence the doc actually holds it could only ever fail.
    assert DATED_RUN_COUNT.search("returned 4 runs as of 2026-10-16T10:00Z, all"), (
        "the shape cannot see a count dated down to the hour, which is the spelling "
        "the #97 record has used since cffd22e6 redated it — a rail that rejects a "
        "MORE precise date than the one it was written for is a false alarm, and "
        "false alarms are what made main red")
    assert not DATED_RUN_COUNT.search("returned 4 runs, all status=success"), (
        "the shape accepts a run count with no date beside it, which is the one "
        "thing this assertion exists to refuse")
    assert DATED_RUN_COUNT.search(para), (
        "the run count is not written as a dated count ('N runs as of YYYY-MM-DD', "
        "or with its 'THH:MMZ' tail); a bare number is false the morning after the "
        "job next fires")
    assert re.search(r"\b20\d\d-\d\d-\d\dT\d\d:\d\d:\d\d", para), (
        "the record carries no first run's UTC timestamp, so the dated count has no "
        "starting point and no way to tell a fresh series from a resumed one")


def test_the_superseded_2026_10_12_97_claim_survives_only_in_a_dated_review_log_entry():
    """Clause 2, both directions. The retired statement was a true measurement of
    2026-10-12, so clause 2 moves it into §Review log rather than deleting it — and
    the 2026-10-12 entry that carried the nearest thing to it said only "was 0 the
    day this was written", a relative date, which is how a superseded claim comes to
    read as a current one.

    So the claim must be gone from live prose, present in the log, and held by an
    entry that opens with its own absolute date.
    """
    live_hits = [m.group(0) for m in
                 (re.search(p, _flat(_live_prose()), re.I) for p in _SUPERSEDED_97_CLAIM)
                 if m]
    assert not live_hits, (
        f"live prose carries the retired 2026-10-12 statement again ({live_hits}); the "
        "artefact contradicts it, and only a dated §Review log entry may hold it")

    entries = _review_log_entries()
    holding = [(first, body) for first, body in entries
               if any(re.search(p, body, re.I) for p in _SUPERSEDED_97_CLAIM)]
    assert holding, (
        "the retired 2026-10-12 statement is nowhere in §Review log: clause 2 says it "
        "moves there, not that it is deleted — the 2026-10-12 pass recorded a real "
        "measurement, and a reader of that pass needs to see what held on its day")
    for first, _body in holding:
        assert re.match(r"^\s*[-*]\s*\*\*\s*20\d\d-\d\d-\d\d", first), (
            f"an entry holding the retired claim does not open with its own date: "
            f"{first!r} — 'the day this was written' is not a date, which is the "
            f"convention this item is enforcing")


def test_the_owed_sentence_kept_the_three_open_items_and_dropped_97():
    """Clause 3. The §Review log's "What is still owed on this document" sentence
    closed with #97's row "above that cannot be confirmed until its job has run".
    The journal is the confirmation, so that half comes out — while #2631's
    reconciler, #2632's stale `model:` and #2633's citation form all stay named,
    because none of the three has landed and an owed sentence that loses an item on
    the way to editing itself is how an open defect becomes invisible.
    """
    m = re.search(r"What is still owed on this document:(.*?)\.",
                  _flat(_review_log()), re.S)
    assert m, (
        "§Review log no longer carries a 'What is still owed on this document' "
        "sentence, so there is nothing left to check the owed list against")
    owed = m.group(1)
    assert "cannot be confirmed" not in owed, (
        f"the owed sentence still holds the 'cannot be confirmed until its job has "
        f"run' half: {owed.strip()!r}")
    assert "#97" not in owed, (
        f"the owed sentence still names #97: {owed.strip()!r} — its reads and writes "
        f"are confirmed against the journal now, which is the whole of clause 3")
    for still_open in ("#2631", "#2632", "#2633"):
        assert still_open in owed, (
            f"the owed sentence dropped {still_open}, which no round has landed — "
            f"clause 3 keeps the three open items named: {owed.strip()!r}")


def test_a_live_never_run_claim_about_a_job_id_carries_its_date_and_its_command():
    """Clause 4, the general rail. §Canonicalize says of #98 that the repair script
    "has been able to repair them since 2026-10-13 and has never run" — true, with
    `count(*) where task_id=98` = 0 measured on 2026-10-16, and true-but-undated for
    the never-run half: the 2026-10-13 date belongs to the capability, not to the
    count, and no command was named to re-derive it.

    That is the shape this node forbids everywhere in live prose, which is why
    #98's sentence had to acquire both. #99 also has 0 runs and states no never-run
    claim, so it is untouched — the rail is on the sentence form, not on any
    particular job, and it is checked against a probe as well as against the doc so
    that a predicate which stopped matching anything cannot pass as clean prose.
    """
    assert _undated_never_run("#42 has never run, because the box was rebuilt."), (
        "the predicate no longer flags an undated never-run claim, so this node "
        "cannot fail and the rail is decorative")
    assert not _undated_never_run(
        "#42 has never run as of 2026-10-16 "
        "(`select count(*) from runs where task_id=42` over `~/lloyd-data/workers.db` "
        "was 0 that day)."), (
        "the predicate rejects a never-run claim that does carry its date and its "
        "count command, which is the form clause 4 asks for")

    sentences = _live_sentences()
    assert any(re.search(_NEVER_RUN, s, re.I) for s in sentences), (
        "no live sentence makes a never-run claim at all, so the scan below is "
        "weighing an empty set — either §Canonicalize lost #98's sentence, in which "
        "case re-read it, or §Watch the machinery has been emptied")

    offenders = [s for s in sentences if _undated_never_run(s)]
    assert not offenders, (
        f"{len(offenders)} live sentence(s) say a job never ran without both a "
        f"measurement date and the command that re-derives the count: {offenders}. "
        f"Write it as '#N has never run as of YYYY-MM-DD (`select count(*) from runs "
        f"where task_id=N` over `~/lloyd-data/workers.db` was 0 that day)' — these "
        f"jobs fire daily, so an undated count is stale before the next reader.")


def test_every_live_link_into_a_job_group_points_at_that_groups_current_slug():
    """#2813 clause 5: a group heading carries its id list, so admitting one job renames
    every anchor that targets it — `watch-the-machinery-…-96-97` became
    `…-96-97-99` — and only §Measure's own row was checked for that.

    `test_the_functions_table_row_and_every_anchor_follow_the_group_heading` is the only
    anchor rail the file had, and it searches `](#measure…)`: Measure's row, Measure's
    bullet, Measure's slug. Every other group's anchors were unchecked, so admitting #99
    to §Watch the machinery — which renames that heading's slug — could strand the
    §Membership sentence pointing at the pre-#99 anchor with nothing on it. Two shapes
    to fail on: a slug no heading has at all, which is exactly what a rename leaves
    behind once the old slug is retired, and a link whose label names one group while
    its anchor resolves to another group's heading — both headings exist there, so no
    heading-by-heading comparison sees it either. Live prose only: §Review log keeps the
    anchor as it stood
    the day its entry was written, and rewriting the 2026-10-12 entry to a nine-day-
    newer slug would make that entry claim the document said something it did not say
    that day.
    """
    group_names = _group_names()
    # Every heading level, because a live link can target a `###` section that is not a
    # job group at all — §The wiring is one — and calling that a dead click would make
    # the node red on a link that resolves fine.
    headings = re.findall(r"^#{2,4}\s+(.+?)\s*$", _text(), re.M)
    slug_of = {h: _slug(h) for h in headings}
    by_slug = {slug_of[h]: h for h in headings
               if any(h.startswith(g + ":") for g in group_names)}
    assert len(by_slug) == len(group_names), (
        f"{len(group_names)} groups in §The functions' table, {len(by_slug)} headings "
        f"matching them — a group whose heading cannot be found would leave the checks "
        f"below weighing an empty set")
    group_slugs = set(by_slug)

    live = "\n".join(ln for ln in _live_prose().splitlines()
                      if not ln.lstrip().startswith("|"))
    anchors = set(re.findall(r"\]\(#([a-z0-9][a-z0-9-]*)\)", live))

    # The link's own text is read with its anchor, because that is the only way to state
    # this drift at all: `by_slug` is keyed by `slug_of[h]` for exactly the headings it
    # stores, so an anchor that resolves to a group heading is by construction that
    # heading's current slug, and comparing the two could never fire. What can fire is a
    # sentence naming one group and pointing at another's heading: both headings exist,
    # so no heading-by-heading check can see it.
    owner_of = {slug: next(g for g in group_names if h.startswith(g + ":"))
                for slug, h in by_slug.items()}
    mispointed = [{"label": label, "anchor": anchor, "resolves_to": owner_of[anchor]}
                  for label, anchor in re.findall(
                      r"\[([^\]]+)\]\(#([a-z0-9][a-z0-9-]*)\)", live)
                  if label.strip() in group_names and anchor in owner_of
                  and owner_of[anchor] != label.strip()]
    assert not mispointed, (
        f"live prose labels a link after one job group and points it at another group's "
        f"heading: {mispointed}")

    # The coupling clause 5 exists for shows up below, as an orphan: a group heading
    # carries its id list in its slug, so admitting one job retires the old slug and a
    # prose link still carrying it targets nothing.

    orphans = sorted(a for a in anchors - group_slugs if a not in set(slug_of.values()))
    assert not orphans, (
        f"live prose targets anchors no heading in the document has: {orphans}. A group "
        f"slug that outlives its own rename is a dead click, and it survives precisely "
        f"because every heading-by-heading check finds its heading intact")


def test_99_sits_in_the_tier_its_output_belongs_to():
    """#2813 clause 4. #99 writes nothing into the vault and touches no lockfile: the
    scan is documented `READ-ONLY / NO NETWORK`, runs offline, and its own task file
    forbids it from calling `Write` or `Edit` at all. The case for the writer tier is
    its second output — it files a backlog item when either headline count moves —
    which is exactly the reason #92 and #93 sit there rather than with the reporters.

    Measured, not asserted from the prose: the row it landed in, its count cell, and
    the `WATCH_TIER` ruling this file carries all have to say the same thing.
    """
    writes = "Writes durable state unattended"
    assert WATCH_TIER["#99"] == writes, (
        "a job that files a backlog item is not in the writer tier, which is the one "
        "question this table asks")
    tiers = _table(TIERS_HEADER)
    rows = [row for row, (ids, _c) in tiers.items() if "#99" in ids]
    assert rows == [writes], (
        f"#99's tier row is {rows}, not the single row `WATCH_TIER` rules for it")
    ids, count = tiers[writes]
    assert count is not None and int(count) == len(ids), (
        f"the writer tier counts {count} against {len(ids)} ids: its cell did not "
        f"move with #99, or #99 is listed twice")


#: A clause of job 96's row that ties the report's calendar to the local zone: a
#: word naming the key/stamp/filename, a copula or naming verb within 60 characters,
#: and `local` within another 60, all inside one sentence-bounded clause. Matched
#: with markdown emphasis stripped, so a regression cannot return by rewording or by
#: hiding inside `*local*`, and a correct sentence cannot be missed because an author
#: italicised a word in it. The review of SM_20261016_104300 sent back a ban written
#: as three verbatim sentences, which bans typography rather than a claim — this is
#: the shape those sentences were examples of.
NAME_PRIOR_LOCAL_STAMP_CLAIM = re.compile(
    r"\b(date key|date|stamp|filename|file)\b[^.;]{0,60}"
    r"\b(is|are|was|were|keeps?|keys?|names?|derives?|taken|built)\b[^.;]{0,60}\blocal\b")

#: … and the words that mark such a clause as HISTORY of the bug rather than a claim
#: about the present — what lets the row keep explaining why the artefact on disk
#: carries the wrong name after the code stopped producing it.
NAME_PRIOR_LOCAL_STAMP_HISTORY = re.compile(
    r"\bused to\b|\bprevious(?:ly)?\b|before #2820|until #2820")


def test_the_name_prior_report_row_states_a_utc_date_key_and_keeps_its_four_tokens():
    """#2820 clause 5: §Watch the machinery stops calling the date key local.

    Two halves in one node, because the row is both the fleet's only prose about where
    this job's artefact goes and the thing `WATCH_JOBS[96]` grades, and a rewrite could
    plausibly satisfy either half while breaking the other.

    Measured before this node existed, at the base it runs on: the row read "the stamp
    is the probe's *local* date (…`when.date()`), so on this box the file is named one
    UTC day behind its own run row and the weekly series does not join to `runs` on
    date". After #2820 that is a description of a bug the code no longer has — and the
    example is still on disk, because `name_prior_2026-10-11.json` stays mis-named (a
    round must not mutate `~/lloyd-data`), so the row now states the UTC key and keeps
    the superseded local key as history beside the filename that history produced.

    The four tokens are what `WATCH_JOBS[96]` pins for every watch job and
    `test_each_watch_entry_states_its_schedule_its_reads_its_writes_and_a_prohibition`
    grades. Restating them here is deliberate: that grader is parametrised over all
    eight watch jobs, so a rewrite of THIS row that quietly dropped a token would fail
    there under a node named for no item, and this node is where a reader of #2820
    would look.
    """
    row = _watch_row("#96")

    # Half one, the ban: no clause of this row may claim the calendar is local…
    for clause in re.split(r"[.;]", row):
        if NAME_PRIOR_LOCAL_STAMP_CLAIM.search(clause.replace("*", "")):
            assert NAME_PRIOR_LOCAL_STAMP_HISTORY.search(clause), (
                "the #96 row says the report's date key is on the local calendar, the "
                f"claim #2820 removed: {clause.strip()[:160]!r}")
    # …and, positively, that the ban cannot be satisfied by a row that simply stopped
    # talking about the calendar.
    assert re.search(r"date key[^.;]{0,120}\bUTC\b", row), (
        "the #96 row never says which calendar the date key — the report's filename "
        "— is the run's day in; refusing the local claim is one half of clause 5, "
        "naming the UTC one is the other")
    assert "joins to `runs` on date" in row, (
        "the row does not state the property the UTC key exists for. The pre-#2820 "
        "wording was the negative ('does not join to'), which is exactly the claim "
        "this node is here to fail on, so the positive is what has to be present")
    assert "used to" in row, (
        "the row dropped the superseded local key without keeping it as history, and "
        "then `name_prior_2026-10-11.json` — mis-named, and staying so — is an "
        "artefact the prose no longer explains")
    assert "artefact can read as missing" in row, (
        "the row lost the consequence that makes the off-by-one worth reading about: a "
        "run whose report is named for the day before looks like a run that wrote "
        "nothing, which is how the 2026-10-13 owed-check pass came to summarise a "
        "directory of two runs as one report")
    assert "eval/djev_name_prior_probe.py:" not in row, (
        "the row cites the probe by `path:line` again. #2820 inserts a helper into the "
        "file above the line `cffd22e6` cited, which is how that citation became a "
        "false claim about the code while its sentence stayed true; name `build_report` "
        "and `_now()` by symbol instead")

    # Half two: the schedule cell and the three tokens, exactly as the shared grader
    # reads them — the Freq cell equal, the rest substrings of the row.
    freq, reads, writes, prohibition = WATCH_JOBS[96]
    cells = [c.strip() for c in row.strip().strip("|").split("|")]
    assert cells[1] == freq, (
        f"the #96 row's Freq cell reads {cells[1]!r}, not {freq!r} — the rewrite that "
        f"fixed the calendar claim also moved the schedule the task file declares")
    for want in (reads, writes, prohibition):
        assert want in row, (
            f"the #96 row no longer contains {want!r}, one of the four tokens "
            "`WATCH_JOBS[96]` pins and the per-job doc-claim grader requires")


# ── #2894 — the #100 §Watch-vs-§Measure placement reads as ruled, not as owed ──

#: The three strings the pending framing was made of, copied verbatim from the tree
#: #2894 was triaged on (`f1cd276e`, live at :1180-1182 and :1520-1522). The §Watch
#: paragraph closed with "Whether #100 belongs in §Measure instead is a ruling the
#: owed-check pass carries (#2881's owed list), so §Measure's own id table and its
#: counts are deliberately untouched here", and the 2026-10-17 §Review log entry
#: repeated the deferral in its own words. What #2894 objects to is not a wrong
#: placement — the placement was already landed in §Watch, in the heading, the
#: functions row, both anchors and the tier row — but a reader who cannot tell the
#: decision was taken, and so re-takes it.
PENDING_PLACEMENT_STRINGS = (
    "owed-check pass carries",
    "is a ruling the owed-check",
    "deliberately untouched here",
)

#: The interrogative half of the same framing, in both spellings the doc used:
#: "Whether #100 belongs in §Measure instead" (the paragraph) and "Whether #100's
#: subject — the instrument index — belongs in §Measure instead" (the log entry).
PENDING_PLACEMENT_QUESTION = re.compile(r"Whether #100[^.]{0,60}?belongs in §Measure")

#: A sentence that leaves this verdict to somebody else's future pass. Naming the
#: owed-check pass is not itself forbidden — clause 3 requires it, attributed and
#: dated — so what is banned is the deferral hanging off it.
PENDING_PLACEMENT_CLAIM = re.compile(
    r"\bis a ruling\b|\bawaits? a ruling\b|\bis (?:still )?pending\b"
    r"|\bremains (?:open|unruled|pending)\b|\blater pass\b|\bcarries \(#2881",
    re.I)

#: Clause 4: the condition for re-opening the placement, in words. It is the ruling's
#: own closing sentence, which the doc never carried — recovered from the run that
#: made it and from #2881's activity log: "Re-opening it later needs a measurement of
#: §Measure's counts moving, not a subject-matter preference." Without it the doc
#: states a placement with no stated reason anyone could overturn it.
REOPEN_CONDITION = re.compile(
    r"re-open\w*[^.]{0,90}?§Measure's counts[^.]{0,90}?subject-matter preference", re.I)

#: §Measure's membership as the 2026-10-17 ruling left it, typed in heading order.
#: Typed rather than derived from the heading — this file's usual habit — because the
#: thing being pinned is that the group is *closed* to #100: an expectation read off
#: the line under test cannot report that line as closed.
MEASURE_IDS_AT_RULING = ("#60", "#82", "#70", "#36", "#76", "#86")

#: A cite of the item the 2026-10-17 placement ruling is about, and nothing longer.
#: `#100` is a prefix of `#1000`, `#1004`, `#1012`, …, so a raw `in` test for this id
#: matches a citation of any later item that happens to be written near it — which is
#: how §Measure read as "closed over the ruling" on 2026-10-29 while its only such
#: mention was `its turns are capped at 30 (#1000)`. `_watch_intro()`'s row scan
#: already draws the line with `(?!\d)`; this is that rule named once so the
#: negative half of a placement ruling cannot be undone by an unrelated id.
RULING_CITE = re.compile(r"#100(?!\d)")


def _watch_intro() -> str:
    """§Watch the machinery's opening paragraph, its table excluded.

    The paragraph and not the section: the section's ten rows are each a paragraph in
    their own right, and a ruling checked "in §Watch" could otherwise be credited to
    a table cell while the prose above it still read as pending — the double-assertion
    shape #1524 pinned for §Build the graph and §Canonicalize.
    """
    lines = _text().splitlines()
    starts = [i for i, ln in enumerate(lines) if ln.startswith("## Watch the machinery")]
    assert len(starts) == 1, (
        f"{len(starts)} headings begin `## Watch the machinery`; the ruling has one home")
    body: list[str] = []
    for line in lines[starts[0] + 1:]:
        if line.startswith("## ") or line.startswith("| ID |"):
            break
        body.append(line)
    intro = _flat("\n".join(body))
    assert "#100" in intro and "#101" in intro, (
        f"the §Watch intro no longer names both 2026-10-16 arrivals, so there is no "
        f"paragraph left to state #100's placement in: {intro[:120]!r}")
    return intro


def _review_sentences() -> list[str]:
    """The §Review log as sentences — the log's own half of clause 1.

    `_live_sentences()` drops table rows because a cell is not a sentence. The log has
    no tables but has one bullet per dated entry, so it is split the same way to keep
    a claim from matching across a bullet boundary and lending one entry a phrase
    another entry wrote.
    """
    return [s.strip() for s in _SENT_SPLIT.split(_flat(_review_log())) if s.strip()]


def _review_entry(first_line: str) -> str:
    """The body of the one §Review log entry whose own first line matches `first_line`."""
    hits = [(f, b) for f, b in _review_log_entries() if re.search(first_line, f)]
    assert len(hits) == 1, (
        f"{len(hits)} §Review log entries match {first_line!r} on their own first line. "
        f"The dated-entry nodes read a ruling out of exactly one entry, and zero means "
        f"it was deleted or re-dated while two means it was duplicated")
    return hits[0][1]


def test_no_sentence_leaves_the_100_placement_to_a_later_pass():
    """Clause 1. #2881's owed-check run ruled on 2026-10-17 that #100 sits in §Watch
    the machinery beside #97 and that §Measure stays closed to it, and the document
    went on presenting the question as somebody's later job — "is a ruling the
    owed-check pass carries (#2881's owed list)" in live prose and again inside the
    dated log entry, which is what `grep -c 'owed-check pass carries'` → 2 measured at
    filing.

    A deferral is not neutral wording here. The harm #2894 names is a later round
    re-opening a settled placement, and the sentence that invites a re-open is exactly
    the one that says the decision is still owed. So the ban runs three ways: the
    deferral strings nowhere in the file (the acceptance check's `grep -c` is the
    first of them, as an absence rather than a count), the "Whether #100 … belongs in
    §Measure" interrogative nowhere — it is the framing, not merely the verb — and no
    sentence, live or logged, that names both #100 and §Measure while leaving the
    verdict to a future pass.
    """
    doc = _flat(_text())
    for dead in PENDING_PLACEMENT_STRINGS:
        assert dead not in doc, (
            f"{dead!r} is back in architecture/autonomy-jobs.md. It is the sentence "
            f"that reads as a live branch: the placement was ruled on 2026-10-17, and "
            f"prose handing it to a later pass invites a round to re-take it")
    assert not PENDING_PLACEMENT_QUESTION.search(doc), (
        "a sentence still asks whether #100 belongs in §Measure. Both spellings of that "
        "question — §Watch the machinery's and the §Review log's — were the pending "
        "framing #2894 was filed to retype")
    offenders = [s for s in (*_live_sentences(), *_review_sentences())
                 if "#100" in s and "§Measure" in s and PENDING_PLACEMENT_CLAIM.search(s)]
    assert not offenders, (
        f"{len(offenders)} sentence(s) name both #100 and §Measure and defer the verdict: "
        f"{[o[:140] for o in offenders]}")


def test_the_watch_paragraph_states_the_ruling_with_its_authority_and_reason():
    """Clause 2. The paragraph already carried the reason one sentence earlier — both
    jobs append one dated row to one journal outside this repo, which is the recorder
    shape #97 (#2572) arrived with — and then let the placement hang on a future pass
    instead of on that reason.

    The settled form has to be attributable on the page, which is what
    `test_canonicalize_names_the_authority_for_the_apply` demands of an unattended
    apply: the pass that ruled, the date it ruled, the owed list it ruled against, and
    the criterion in words. The criterion is the part that stays the doc's own:
    §Measure is the group whose jobs score the fleet, so being about an instrument is
    not the same as measuring it.
    """
    intro = _watch_intro()
    assert re.search(r"owed-check pass [^.]{0,40}?ruled[^.]{0,40}?2026-10-17"
                     r"[^.]{0,40}?#2881", intro), (
        "the paragraph states a placement but never names the ruling behind it. An "
        "unattributed placement is a doc edit, and a doc edit is not the thing a later "
        "round has to argue with")
    assert re.search(r"#100 [^.]{0,40}?belongs here beside #97", intro), (
        "the paragraph no longer says where #100 sits and beside what, which is the "
        "placement the ruling settled")
    assert ("appends one dated row to one journal outside the repo and files nothing"
            in intro), (
        "the reason is gone. #100's shape — one appended row, nothing filed — is the "
        "whole argument for the group, and without it the placement reads as taste")
    assert re.search(r"recorder shape #97 \(#2572\)", intro), (
        "the shape is not tied to the precedent that brought it (#97, in through "
        "#2572), so the reason has no anchor in the group's own history")
    assert re.search(r"§Measure is the group whose jobs score the fleet", intro), (
        "§Measure's role is never stated, so the paragraph rules without naming its "
        "criterion — and the criterion is the only thing a reader can apply next time")
    assert re.search(r"being about an instrument is not the same as measuring", intro, re.I), (
        "the ruling's one-line form is missing. #100's subject IS the instrument index, "
        "so subject matter is the pull this ruling has to resist by name")


def test_the_2026_10_17_review_entry_records_the_ruling_with_authority_and_date():
    """Clause 3. `_review_log()`'s own contract is that the log "records what was true
    on the day it says", so the 2026-10-17 entry gains the ruling on its own date
    rather than being deleted or re-dated — the third shape of the same defect, since
    re-dating a log entry is how a dated record stops being one.

    At filing the entry closed with "is a ruling the owed-check pass carries (#2881's
    owed list)", which put a decision taken on 2026-10-17 in the future of an entry
    itself dated 2026-10-17 — the pass and the entry are the same day's work, and a
    reader cannot tell from the page that the pass had already run.
    """
    entry_line = r"2026-10-17.*again"
    body = _review_entry(entry_line)
    first = [f for f, _ in _review_log_entries() if re.search(entry_line, f)][0]
    assert re.match(r"^- \*\*2026-10-17", first), (
        f"the entry's own line reads {first!r}. Its date is what makes the log a log: "
        f"moving a later ruling onto an earlier entry's date, or the entry onto a later "
        f"one, destroys the only thing that makes the entry checkable")
    assert re.search(r"owed-check pass [^.]{0,40}?ruled[^.]{0,40}?2026-10-17"
                     r"[^.]{0,40}?#2881", body), (
        "the entry does not record the owed-check pass as having ruled on 2026-10-17 "
        "against #2881's owed list — authority, date and attribution, the three parts "
        "test_canonicalize_names_the_authority_for_the_apply pins for a ruling")
    assert re.search(r"#100[^.]{0,140}?§Measure", body), (
        "the entry never names both ids the ruling is about, so the decision is logged "
        "somewhere a reader arriving from either id cannot find it")
    assert not (PENDING_PLACEMENT_CLAIM.search(body)
                or PENDING_PLACEMENT_QUESTION.search(body)), (
        "the entry still defers: it may record what the pass decided, but not that "
        "deciding is somebody's future job — that half is what clause 1 bans")


def test_the_file_states_once_what_would_justify_re_opening_the_placement():
    """Clause 4. The ruling's own text ends on its re-entry condition and the doc
    carried neither half of it, so the page presented a placement with no stated
    ground for ever moving it — which is how a preference ("but its subject is the
    instrument index") becomes a re-open.

    Exactly one sentence may state it. Zero leaves re-opening open-ended; two is a
    second copy on its own rotting schedule, which is the defect class #1524 is about,
    and this file's whole habit is to say a thing once and point at it.
    """
    hits = REOPEN_CONDITION.findall(_flat(_text()))
    assert len(hits) == 1, (
        f"{len(hits)} sentences state the condition for re-opening the placement "
        f"({[h[:120] for h in hits][:3]}). Zero leaves a settled placement re-openable "
        f"on a whim; two is a copy that will disagree with the first")
    assert REOPEN_CONDITION.search(_watch_intro()), (
        "the condition lives somewhere other than §Watch the machinery's own paragraph "
        "— the paragraph a reader is standing in when the question first occurs")
    assert re.search(r"not a subject-matter preference", _flat(_text()), re.I), (
        "the condition names only the measurement half and never excludes the pull "
        "that would otherwise re-open it: #100's subject being an instrument")


def _measure_section() -> str:
    """The §Measure section: its own heading line through the next `##` heading.

    Both halves of clause 5 read the group's id table through here — the guard and its
    seeded probe weigh one measurement, not two. Scoped on purpose: `| #100 | daily |
    eval instrument index publish …` is a row of §Watch the machinery's table, so a row
    scan over the whole doc reports #100 whatever §Measure says, which is a green that
    certifies nothing. Line-anchored rather than sliced at
    `doc.index(_measure_heading())`: that heading string occurs exactly once today
    (:923), so the two spellings agree, but only this one stays correct if the group's
    membership is ever spelled a second time above the heading.
    """
    lines = _text().splitlines()
    start = next((i for i, ln in enumerate(lines) if ln.startswith("## Measure:")), None)
    assert start is not None, (
        "architecture/autonomy-jobs.md has no `## Measure:` heading line to scope to")
    end = next((j for j in range(start + 1, len(lines))
                if lines[j].startswith("## ")), len(lines))
    section = "\n".join(lines[start:end])
    assert "| #60 |" in section, (
        "the region under the §Measure heading holds no `| #60 |` row, so it is not "
        "the section that heading introduces and its table cannot be read from here")
    return section


def test_measure_stays_closed_to_100_after_the_ruling():
    """Clause 5, the negative half of the ruling. §Measure's heading and its id table
    hold the six jobs they held before #100 arrived, and #100 appears in neither.

    Two nodes above already reconcile the heading with its table and every count
    derived from the membership —
    `test_the_measure_id_table_lists_the_heading_membership_and_nothing_else` and
    `test_every_count_of_the_measure_group_matches_its_membership` — and those are the
    half of this clause that says *unchanged*. What nothing checked is the closed set:
    a #100 added to the heading would drag its table and its counts with it and leave
    both of those nodes green, which is precisely how a settled placement gets
    re-taken by a round that never mentions the ruling. This round moves no membership
    at all, and that restraint is part of what is pinned here.
    """
    ids = _measure_ids()
    assert tuple(ids) == MEASURE_IDS_AT_RULING, (
        f"§Measure's heading lists {ids}, not the six the 2026-10-17 ruling left: "
        f"{MEASURE_IDS_AT_RULING}")
    assert "#100" not in ids, (
        "#100 is in §Measure's heading. The ruling closed the group to it on the "
        "recorder-shape reason, and moving it is owed only to the measurement the "
        "re-entry condition names")
    rows = re.findall(r"^\| (#\d+) \|", _measure_section(), re.M)
    assert rows == list(MEASURE_IDS_AT_RULING), (
        f"§Measure's id table holds {rows}. Its heading and its table are the two "
        f"membership statements of one group and both are closed to #100")
    assert not RULING_CITE.search(_measure_section()), (
        "#100 is named inside the §Measure section — the placement the ruling ruled "
        "out, and a mention there is what a later round would read as precedent")


def test_the_ruling_id_match_does_not_swallow_a_longer_id():
    """`#100` is a prefix of `#1000`, so a substring scan for the ruling's id is a
    scan for every item whose id starts with those four characters.

    The node above read "#100 is named inside the §Measure section" on 2026-10-29
    while the only such mention was `its turns are capped at 30 (#1000)` — a
    different item's id, sitting in §Measure for a reason of its own. A guard that
    reds on an unrelated item's citation is a guard nobody can satisfy without
    deleting true prose, and the easy wrong fix is to move the #1000 sentence out
    of the section it belongs in. This file already draws the line this way:
    `_watch_intro()` scans `#100(?!\\d)` for exactly the reason stated at its own
    docstring, so the negative half of the ruling was the one place left doing raw
    `in`. Pinned here rather than only fixed in place, because the same prefix
    collision catches any later `#1NN` item cited near a ruling about `#1N`.
    """
    probe = "its turns are capped at 30 (#1000) and (#1004); the ruling left #100 out"
    assert not [m.group(0) for m in RULING_CITE.finditer(probe) if m.group(0) != "#100"]
    assert [m.start() for m in RULING_CITE.finditer(probe)] == [
        probe.index("#100 out")], "the matcher must find the exact id and only that one"
    assert "#100" in _measure_section(), (
        "the section no longer cites #1000 at all, so the boundary this node exists for "
        "is untested here — restore the sentence or delete this node with it")


def test_a_seeded_ruling_id_in_measure_reds_the_closed_set(tmp_path, monkeypatch):
    """The negative half is demonstrated, not described: seed `#100` into §Measure's
    prose and the closed-set assertion must be the thing that fails.

    `test_the_measure_membership_guard_fires_on_a_seeded_100` seeds the HEADING and
    the TABLE; neither path exercises the raw-prose scan, which is the half that
    broke. Without this, the seeded probes prove the table guards and leave the
    sentence-level one unweighed — the same gap #2806 names for a membership claim.
    """
    doc = _text()
    lines = doc.splitlines()
    start = next((i for i, ln in enumerate(lines) if ln.startswith("## Measure:")), None)
    assert start is not None, "the doc's §Measure heading is not a `## Measure:` line"
    lines.insert(start + 1, "Seeded: #100 belongs here after all.")
    path = tmp_path / "seeded-prose-autonomy-jobs.md"
    path.write_text("\n".join(lines))
    # The control first, on the unseeded doc through the same helper: §Measure already
    # cites #1000, so without this the raised AssertionError below could be the prefix
    # collision answering a seed that never arrived.
    assert not RULING_CITE.search(_measure_section()), (
        "the unseeded section already trips the closed-set assert, so the seeded probe "
        "would be weighing a seed against a region that was already red")
    monkeypatch.setitem(globals(), "DOC", path)
    assert RULING_CITE.search(_measure_section()), (
        "the seed did not arrive inside `_measure_section()`, so this node proved "
        "nothing about the scan")
    with pytest.raises(AssertionError, match="named inside the §Measure section"):
        test_measure_stays_closed_to_100_after_the_ruling()


def test_the_measure_membership_guard_fires_on_a_seeded_100(tmp_path, monkeypatch):
    """Clause 5's own sensitivity, demonstrated rather than described — the convention
    this file's header sets for a membership claim (#2806: "its failure is demonstrated
    on a seeded heading rather than described").

    The reason it matters for this clause specifically is that the clause is a
    negative. A guard whose expectation is derived from the line under test is green
    whatever that line says, so "§Measure is closed to #100" is exactly the kind of
    sentence such a guard certifies for free. Here the six ids are typed, and this
    node proves the typing has teeth: #100 is seeded into both of the group's
    membership statements, in a temp copy of the doc with `DOC` repointed at it, and
    the same helpers must then read back something that is not the settled six. Each
    half reads a control off the unseeded doc first, because a readback that would come
    back the same with nothing seeded is not a probe of the seed.
    """
    doc = _text()
    heading = _measure_heading()
    lines = doc.splitlines()
    start = next((i for i, ln in enumerate(lines) if ln.startswith("## Measure:")), None)
    assert start is not None, "the doc's §Measure heading is not a `## Measure:` line"
    assert lines[start] == f"## {heading}", (
        f"the heading line reads {lines[start]!r} while `_measure_heading()` returns "
        f"{heading!r}. Seeding a line the helpers do not read — §The functions' link "
        f"to this heading spells the same membership earlier in the doc — would test a "
        f"membership the doc does not have")
    lines[start] = f"{lines[start]} #100"
    for i in range(start, len(lines)):
        if lines[i].startswith("| #60 |"):
            lines.insert(i, "| #100 | seeded | seeded row |")
            break
    else:
        raise AssertionError(
            "the §Measure id table's first row no longer starts `| #60 |`, so the "
            "seeded row had nowhere to go and the table half went untested")
    # The control, read off the unseeded doc through the same helper the seeded
    # readback uses. Scoping is the whole point of this half: `| #100 | daily | eval
    # instrument index publish …` is a row of §Watch the machinery's table, so a row
    # scan over the whole document finds #100 whether or not anything was seeded — the
    # shape of a check that cannot fail. On the real doc §Measure's own table is the
    # settled six, and that is what makes the read below say something about the seed.
    before = re.findall(r"^\| (#\d+) \|", _measure_section(), re.M)
    assert before == list(MEASURE_IDS_AT_RULING), (
        f"§Measure's table already reads {before} before any seeding, so the settled "
        f"six are not what the helper finds and the seeded readback would be weighing "
        f"a seed against a region it never read")
    path = tmp_path / "seeded-autonomy-jobs.md"
    path.write_text("\n".join(lines))
    monkeypatch.setitem(globals(), "DOC", path)

    assert "#100" in _measure_ids(), (
        "adding #100 to the group's heading did not move what `_measure_ids()` reads, "
        "so the heading half of the closed-set assertion cannot fail and certifies "
        "nothing")
    assert tuple(_measure_ids()) != MEASURE_IDS_AT_RULING, (
        "the typed six matched a heading that had been widened to seven, which is the "
        "green-that-means-nothing this node exists to rule out")
    after = re.findall(r"^\| (#\d+) \|", _measure_section(), re.M)
    assert after[0] == "#100" and after[1:] == before, (
        f"§Measure's section rows read {after} against the control {before}: the seeded "
        f"row did not arrive inside that table as seen through the helper clause 5's "
        f"node reads, so a real membership move would sit through it too")


# ── #3333 — the group tables' Freq cells are pinned, not free prose ───────────
#
# §Ingest and §Bound entropy are the two job-group tables #3333 found wrong at once
# with nothing grading either: this file pinned cadence for §Watch the machinery
# (`WATCH_JOBS`) and for #86 alone. So `| #30 | 3×/day |` outlived by seventeen days
# the edit that made it false, and `| #79 | weekly |` understated a daily job
# sevenfold in the other direction. The values are typed here rather than parsed off
# `~/obsidian/autonomy/` for the reason #2630 gives for §Watch: a node that opens the
# task directory is a `live_vault` read, `TESTS_MARK_EXPR`
# (`scripts/automod/gate.py:719`) deselects `live_vault`, and a cadence check the
# promotion gate never runs is exactly the hole these two cells fell through — every
# round that could have caught them ran a suite that did not look.
#
# §Watch the machinery joined the roster under #3738, and its cells are DERIVED from
# `WATCH_JOBS` rather than typed a second time. The group's cadence was already
# pinned, but only from inside that dict's own four probes, so the row-set half below
# held a fifteen-row table as nothing at all — #2630's symmetric-omission hole one
# level up, one row short of #3333's: a §Watch row whose Freq cell no probe read was
# invisible here because the group had no entry to compare against. Typing fifteen
# more cells would have closed that hole by opening the other one — a second copy of
# fifteen cadences, each free to drift from the list that already holds it — so the
# one spelling stays in `WATCH_JOBS`, where #2630 put it, and this table reads it.

CADENCE_TABLES = ("Ingest", "Bound entropy", "Watch the machinery")

#: Each row's `Freq` cell as the table must spell it, read off the task file's own
#: `frequency:` on 2026-10-25. #68 declares `frequency: every-15min`, which the table
#: spells for a human reader as `every 15 min`; every other value is the declared word.
#: §Watch the machinery's fifteen cells are the exception to "typed": they are
#: `WATCH_JOBS`'s own cadences, derived at the bottom of this dict, so a §Watch Freq
#: cell has exactly one thing in this file it can disagree with.
#:
#: The two that moved, and why the cell is the place to catch it. #30's `3×/day` died
#: by vault commit `1cc570a7` ("autonomy(#2445): task #30's runs_per_day 3 -> 1 so it
#: matches frequency: daily", 2026-10-08), and `_frequency_interval_seconds`
#: (`app/autonomy.py`) is `86400.0 / runs_per_day`, so 3 → 1 is a 3× cadence change
#: with no other visible effect: the run rows carry 3 fires on each UTC day through
#: 2026-10-08, none on 10-09, and exactly 1 on each of 10-10…10-25. #79 declares
#: `frequency: daily` with no `runs_per_day` at all, so the same helper resolves
#: 86400 s, and it ran exactly once on each of the 23 days 2026-10-03…10-25.
CADENCE_CELLS: dict[str, dict[str, str]] = {
    "Ingest": {"#68": "every 15 min", "#30": "daily", "#53": "daily"},
    "Bound entropy": {"#81": "daily", "#79": "daily", "#78": "weekly",
                      "#80": "weekly", "#90": "daily",
                      # #3592: `~/obsidian/autonomy/104-artcraft-repo-sync.md` declares
                      # `frequency: daily` and no `runs_per_day`, so the row §Bound
                      # entropy gained has a cadence this dict now pins. Typed here and
                      # not read from the vault, for the standing reason: the row-set
                      # half below is what stops an admitted row from carrying a cadence
                      # no node will ever read, and it can only do that from a value in
                      # the tracked tree.
                      "#104": "daily",
                      # #3746: `~/obsidian/autonomy/108-solidcraft-repo-sync.md` declares
                      # `frequency: daily` (:21) and no `runs_per_day`, so the row §Bound
                      # entropy gained has a cadence this dict pins on the same footing as
                      # #104's — and `test_the_cadence_rows_pinned_are_exactly_the_group_
                      # table_rows` is what makes the row and this key one set, so neither
                      # can arrive without the other.
                      "#108": "daily",
                      # #4010: `~/obsidian/autonomy/110-guardian-note-sweep-daily.md`
                      # declares `frequency: daily` and no `runs_per_day`, so the row
                      # §Bound entropy gained pins on the same footing as #104's and
                      # #108's — and the row-set node keeps the row and this key one
                      # set, so neither can arrive without the other.
                      "#110": "daily",
                      # #4021: `~/obsidian/autonomy/111-entity-vectors-rebuild.md` declares
                      # `frequency: weekly` and no `runs_per_day`, so `_frequency_interval_seconds`
                      # resolves the word alone (604800 s) and the row §Bound entropy gained pins
                      # on the same footing as #104's, #108's and #110's — with the row-set node
                      # keeping row and key one set.
                      "#111": "weekly"},
    # #3738: §Watch the machinery, and the one entry in this dict nobody types. The
    # cadence is `WATCH_JOBS`'s first probe — the value #2630 read off each job's task
    # file and has pinned its row's Freq cell against ever since — so the fifteen cells
    # below are that list, not a copy of it, and #107's cadence enters this instrument
    # exactly when it enters the group. It is `daily` because
    # `~/obsidian/autonomy/107-scheduled-ceiling-flip-gate-daily-record.md` declares
    # `frequency: daily` (read 2026-11-03), which is also what the per-row probe for
    # 107 asserts straight off that file; this dict's value is the one the row-set half
    # and the seeded-copy control below read, so an admitted §Watch row can no longer
    # carry a cadence this section never looked at. One entry in the derived fifteen is
    # not a task file's `frequency:`: #105's is `check_health_census.CADENCE`, because the
    # module is the artifact the cadence executes at — its `command:` runs that module, so
    # what the module states is what a run carries, while the file's field is what the
    # scheduler reads. The reason is the surface, not a stuck field: the file has read
    # weekly since #3782 closed on 2026-11-09, when a person moved it. See the note on
    # `WATCH_JOBS[105]`.
    "Watch the machinery": {f"#{jid}": cadence
                            for jid, (cadence, _r, _w, _b) in WATCH_JOBS.items()},
}

_CADENCE_CASES = [(g, j) for g in CADENCE_TABLES for j in CADENCE_CELLS[g]]
_CADENCE_IDS = [f"{g.lower().replace(' ', '-')}-{j.lstrip('#')}"
                for g, j in _CADENCE_CASES]

#: The five nodes this section adds, located by name by the two checks below: the
#: parametrisation, the row-set half, the seeded copy, and the pair that pins clause 4.
_CADENCE_NODES = (
    "test_a_group_row_states_the_cadence_its_task_file_declares",
    "test_the_cadence_rows_pinned_are_exactly_the_group_table_rows",
    "test_widening_a_freq_cell_fails_the_cadence_pin",
    "test_the_gate_s_mark_expression_selects_the_cadence_pin",
    "test_the_cadence_pin_reads_only_the_tracked_doc_and_values_typed_here",
)

#: The nodes that actually go looking for a cadence, as opposed to the pair that
#: watches the first three: a helper plus the parametrisation, its row-set half and the
#: seeded copy. These are the ones the "no path outside the tracked tree" scan applies,
#: because the two clause-4 nodes read this file's own syntax tree and shell out a
#: `--collect-only`, which is tracked work that would trip the verb list.
_CADENCE_READERS = frozenset(_CADENCE_NODES[:3]) | {"_cadence_rows"}

#: A name whose appearance in a reading node's body means it opens something outside the
#: tracked tree — the vault constants this file declares (`TASK_90_FILE`,
#: `DIGESTER_SKILL`) and the filesystem calls that reach a live `~/obsidian`.
_OUTSIDE_THE_TREE = {"TASK_90_FILE", "DIGESTER_SKILL", "home", "read_text", "glob",
                     "iterdir", "is_file", "open", "write_text"}


def _cadence_rows(text: str, group: str) -> dict[str, str]:
    """That group's `| ID | Freq | … |` rows as `{id: Freq cell}`, read out of `text`.

    Scoped to the group's own section: `weekly` is also §Canonicalize's #67 and
    §Measure's #70, so a whole-document scan for "the row that says weekly" would
    match rows this item is not about. `text` is a parameter, not `_text()`, so the
    seeded node below can run the identical reader over a copy of the doc with one
    cell widened — the demonstration #2806's seeded heading and #2833's re-mark guard
    establish, in place of a description that the check could fail.
    """
    assert group in CADENCE_TABLES, f"{group!r} is not a pinned cadence table"
    m = re.search(rf"^## {re.escape(group)}: .*$", text, re.M)
    assert m, (
        f"architecture/autonomy-jobs.md has no `## {group}:` group heading, so the "
        f"{len(CADENCE_CELLS[group])} cadence cells pinned for it have no table to be "
        f"read out of. The reader fails loudly rather than returning no rows, because "
        f"a table it can no longer parse is not a group with nothing in it.")
    rows: dict[str, str] = {}
    for line in text[m.end():].split("\n## ", 1)[0].splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) >= 2 and re.fullmatch(r"#\d+", cells[0]):
            rows[cells[0]] = cells[1]
    assert rows, (
        f"§{group}'s section was found but yielded no `| #NN | … |` rows, so the "
        f"cadence pin has nothing to read where its {len(CADENCE_CELLS[group])} typed "
        f"cells expect {sorted(CADENCE_CELLS[group])}")
    return rows


@pytest.mark.parametrize("group,job", _CADENCE_CASES, ids=_CADENCE_IDS)
def test_a_group_row_states_the_cadence_its_task_file_declares(group: str, job: str):
    """Clauses 1 and 2, in the shape #1102 left for #86 and #2630 for §Watch: one node
    per row, the `Freq` cell against the cadence the task file declares.

    The cell is checked against the pinned cadence and never against a run record, for
    #1102's reason: the two are meant to agree, and the cell is the only place they can
    be caught disagreeing. That distinction is load-bearing here rather than academic —
    on the day #3333 was filed the run rows said 1/day, `backlog/2445`'s
    `closure_reason` still read "The cadence is real and current" over 3/day three runs
    a UTC day, and the doc said `3×/day`. The task file is the one of those three the
    scheduler reads.

    `CADENCE_CELLS` spells §Ingest and §Bound entropy by hand off their task files and
    DERIVES §Watch the machinery from `WATCH_JOBS`, so a value here is a task file's
    `frequency:` except for #105, whose pin is its module's `CADENCE` because the module
    is the artifact the cadence executes at — the derivation follows the surface a run
    happens on, not a field that could not move. The file has read weekly since #3782
    closed on 2026-11-09, so the two surfaces have agreed since; they did not agree the
    day #3777 moved the row to `weekly`, which is why the message below names the pin
    rather than the file — a failure text asserting the file agreed would have been a
    false statement about a vault file inside the very node that exists to catch cadence
    lies.
    """
    want = CADENCE_CELLS[group][job]
    have = _cadence_rows(_text(), group).get(job)
    assert have is not None, (
        f"§{group} has no row for {job}, so its cadence is unstated in the document "
        f"whose job is to say what each scheduled task is; the table reads "
        f"{sorted(_cadence_rows(_text(), group))}")
    assert have == want, (
        f"§{group}'s {job} row states its cadence as {have!r} where "
        f"`CADENCE_CELLS[{group!r}]` pins {want!r} — the drift #3333 was filed for, in "
        f"both directions: #30 kept a `3×/day` cell past vault commit `1cc570a7` cutting "
        f"its runs_per_day 3 → 1, and #79 read `weekly` against a daily retention sweep. "
        f"The pin is some task file's `frequency:` for every entry but #105, which "
        f"follows its module's `CADENCE` because the module is the artifact the cadence "
        f"executes at — the file has read weekly since #3782 closed, so the module is "
        f"still what a row is graded against; see the note on `WATCH_JOBS[105]`.")


@pytest.mark.parametrize("group", CADENCE_TABLES,
                         ids=[g.lower().replace(" ", "-") for g in CADENCE_TABLES])
def test_the_cadence_rows_pinned_are_exactly_the_group_table_rows(group: str):
    """Clause 3's "every row" half: the pinned set and the table's row set are one set.

    Without it the node above stays green when the table gains a row, because a
    parametrisation over a typed dict cannot see a row the dict never named. That is
    the symmetric-omission hole #2630 records for the membership tables — the two
    tables cross-checked each other and neither checked the fleet — arriving here in a
    smaller shape: an eighth group member would have a cadence nothing re-checks.
    """
    have = sorted(_cadence_rows(_text(), group))
    want = sorted(CADENCE_CELLS[group])
    assert have == want, (
        f"§{group}'s cadence pin covers {want} while its table has rows for {have}; a "
        f"row in the document and not in `CADENCE_CELLS` is a cadence no node will "
        f"ever read, which is how both of #3333's cells got written and stayed")


def test_widening_a_freq_cell_fails_the_cadence_pin():
    """Clause 3's teeth, demonstrated on a seeded copy rather than described — the
    convention #2806 sets ("its failure is demonstrated on a seeded heading rather than
    described") and #2833 and the §Measure seeded-#100 node both keep.

    Three seeds, each an edit that either happened or happens next: #30's cell back to
    the `3×/day` a reader holding #2445's stale `closure_reason` would widen it to, #79's
    back to the `weekly` it was filed at, and one row §Ingest gains without anyone
    typing its cadence. Each seed is read back through `_cadence_rows`, the same reader
    the two pinned nodes call, so what fails below is what would fail in the gate. The
    live doc is read first as the control: a probe that reports the same disagreement
    with nothing seeded is not a probe of the seed.
    """
    doc = _text()
    for group in CADENCE_TABLES:
        assert _cadence_rows(doc, group) == CADENCE_CELLS[group], (
            f"§{group}'s live Freq cells already disagree with `CADENCE_CELLS`, so "
            f"every seeded disagreement below would be weighing a seed against a "
            f"region the typed values do not describe")

    for group, job, stale in (("Ingest", "#30", "3×/day"),
                              ("Bound entropy", "#79", "weekly")):
        seeded, n = re.subn(rf"(?m)^\| {re.escape(job)} \| [^|]+ \|",
                            f"| {job} | {stale} |", doc, count=1)
        assert n == 1, (
            f"rewriting {job}'s Freq cell matched {n} rows, so the seed landed "
            f"nowhere and the disagreement read from it would describe nothing")
        got = _cadence_rows(seeded, group)[job]
        assert got == stale, (
            f"after {job} was widened to {stale!r} the reader still saw {got!r}, so "
            f"the reader feeds the pin a value the doc no longer holds")
        assert got != CADENCE_CELLS[group][job], (
            f"widening {job} to {stale!r} still agreed with the typed value, which "
            f"means the typed value has already rotted and the pin is green for free")

    # The seeded id is DERIVED, not typed. It was the literal `#110` until #4010 made
    # #110 a real member of §Bound entropy, and this node's own precondition tripped: a
    # typed seed is a collision waiting for the fleet to grow into it, which is the
    # staleness this whole file exists to catch. One past the numbering note's own
    # ceiling cannot collide, because `test_the_fleet_bound_floors_the_range_at_the_
    # newest_task` holds that ceiling at or above the newest member the tables name.
    seed = f"#{_num(re.search(r'ids run \d+ through (\d+) or beyond',
                              _numbering_note()).group(1)) + 1}"
    # The id is a real-looking `#NN` on purpose: the reader only accepts a row whose
    # first cell is `#\d+`, so a placeholder like `#53x` would be skipped and the row-set
    # comparison would come out equal for the wrong reason — the check reading as green
    # while its own seed never entered the table.
    gained = re.sub(r"(?m)^\| #53 \| daily \|.*$",
                    lambda m: m.group(0) + f"\n| {seed} | daily | seeded row |", doc,
                    count=1)
    assert gained != doc, (
        "the seeded §Ingest row never arrived, so the row-set half of clause 3 went "
        "untested rather than passing")
    assert f"| {seed} |" not in doc, (
        f"`{seed}` is already a §Ingest row, so it seeds nothing — a numbering note "
        "behind the fleet the tables name is what "
        "`test_the_fleet_bound_floors_the_range_at_the_newest_task` also weighs")
    after = sorted(_cadence_rows(gained, "Ingest"))
    assert after == sorted(list(CADENCE_CELLS["Ingest"]) + [seed]), (
        f"§Ingest reads {after} after gaining a row nobody typed a cadence for; the "
        f"row-set comparison must see the extra id, or an eighth member's cadence "
        f"would go unchecked exactly as #3333's two cells did")


def test_the_gate_s_mark_expression_selects_the_cadence_pin():
    """Clause 4, asked of a real pytest rather than asserted from a substring.

    Selection is a separate process from this run: the gate shells out
    `pytest -m TESTS_MARK_EXPR` (`scripts/automod/gate.py:1213`), so the only thing that
    can say whether the cadence pin is in the promotion gate's run is asking pytest with
    the shipped expression — read out of `gate.py`, never retyped, because the defect
    #2806 names for the review-unit check is a copy of such a value that drifted from the
    shipped one. `--collect-only` stops before any body runs, so nothing is injected and
    the whole node costs two collections of this one file (~0.4 s each).
    """
    import sys

    from scripts.automod import gate as G

    rel = str(Path(__file__).resolve().relative_to(ROOT))

    def _collect(*extra: str) -> set[str]:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "--collect-only", "-q", "--no-header",
             "-p", "no:cacheprovider", *extra, rel],
            cwd=ROOT, capture_output=True, text=True, check=True)
        return {ln.strip() for ln in proc.stdout.splitlines() if "::" in ln}

    selected = _collect("-m", G.TESTS_MARK_EXPR)
    collected = _collect()
    # The control: the expression has to be doing work in this file, or "my nodes were
    # not deselected" would be a fact about a no-op. It drops six `live_vault` nodes
    # today, so every id kept below is earned rather than unopposed.
    assert len(collected) > len(selected), (
        f"`-m {G.TESTS_MARK_EXPR!r}` deselected nothing here ({len(selected)} of "
        f"{len(collected)} ids), so it was never asked a question and the presence "
        f"below would prove nothing")
    expected = {f"{rel}::{_CADENCE_NODES[0]}[{i}]" for i in _CADENCE_IDS}
    expected |= {f"{rel}::{_CADENCE_NODES[1]}[{g.lower().replace(' ', '-')}"
                 f"]" for g in CADENCE_TABLES}
    expected |= {f"{rel}::{n}" for n in _CADENCE_NODES[2:]}
    # The §#3643 nodes belong in the same run: a bound that only goes red on a machine
    # that happens to collect the whole file is a bound nobody sees go red in a gate.
    expected |= {f"{rel}::{n}" for n in _BOUNDS_ORDER_NODES}
    missing = sorted(expected - selected)
    assert not missing, (
        f"{missing} is not selected by the gate's own {G.TESTS_MARK_EXPR!r} — the "
        f"cadence pin would then sit in the file and out of the run, which is the "
        f"exact condition #3333's two cells rotted under")


def test_the_cadence_pin_reads_only_the_tracked_doc_and_values_typed_here():
    """Clause 4's other half, checked against this file's own syntax tree: none of the
    nodes the §Cadence and §#3643 sections add carries a mark the gate deselects on, and
    none of the ones that go looking for a value names a path outside the tracked tree.

    Clause 4 forbids two edits that are both invisible to a green run: putting the pin
    under `live_vault` (or `skip`/`xfail`, the other ways #2833 lists) so the gate stops
    seeing it, and having it read `~/obsidian/autonomy/` directly — which would make it
    a `live_vault` read in substance while the decorator stayed clean, and a nightly
    that retypes a `frequency:` would then redden an unrelated author's round, which is
    exactly why that mark exists. #2833's own guard does this for two other nodes; the
    same `_decorator_names`/`_QUIETING_MARKS` pair is used here rather than a copy.
    """
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    wanted = (set(_CADENCE_NODES) | set(_BOUNDS_ORDER_NODES)
              | {"_cadence_rows", "_freshness_paragraph"})
    # The nodes that go looking for a value in the doc, as opposed to the pair that
    # watches the others: only these are searched for paths, because the clause-4 pair
    # parses this file's own tree and shells out a `--collect-only`.
    readers = _CADENCE_READERS | set(_BOUNDS_ORDER_NODES) | {"_freshness_paragraph"}
    found: dict[str, tuple[set[str], set[str]]] = {}
    for fn in tree.body:
        if isinstance(fn, ast.FunctionDef) and fn.name in wanted:
            names = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)}
            names |= {n.attr for n in ast.walk(fn) if isinstance(n, ast.Attribute)}
            found[fn.name] = (_decorator_names(fn), names)
    assert wanted == set(found), (
        f"{sorted(wanted - set(found))} is gone from this file — #2833 names deletion "
        f"as one of the four ways not to fix a red node, and a node nobody collected "
        f"is the quietest of them")
    # Positive control: the walker sees a vault read and a quieting mark when they are
    # there, or the absence below would be a blind spot rather than a finding.
    control = next((fn for fn in tree.body
                    if isinstance(fn, ast.FunctionDef)
                    and fn.name == "test_the_corpus_shape_task_description_says_at_most_"
                                  "one_row_per_day"), None)
    assert control is not None, "the §#90 vault node this control needs is gone"
    control_names = {n.id for n in ast.walk(control) if isinstance(n, ast.Name)}
    control_names |= {n.attr for n in ast.walk(control) if isinstance(n, ast.Attribute)}
    assert _OUTSIDE_THE_TREE & control_names, (
        "the walker found no outside-the-tree name in a node that reads the live task "
        "file, so the absence asserted below proves nothing")
    assert "live_vault" in _decorator_names(control), (
        "the control node lost its `live_vault` mark, so the decorator half of the "
        "check below has stopped discriminating")

    for name, (decorators, names) in sorted(found.items()):
        quieted = _QUIETING_MARKS & decorators
        assert not quieted, (
            f"{name} carries {sorted(quieted)}: a node marked out of the gate's "
            f"selection is a green promotion run that never read a cadence cell")
        # Only the reading nodes are searched for paths. The clause-4 pair is the check
        # rather than the checked: one parses this file's own syntax tree through
        # `Path(__file__)`, which is tracked, and the other shells out a `--collect-only`
        # — both would trip the verb list for work that stays inside the tree.
        if name not in readers:
            continue
        reached = _OUTSIDE_THE_TREE & names
        assert not reached, (
            f"{name} names {sorted(reached)}, which reaches outside the tracked tree — "
            f"clause 4 requires the pin to read the doc and the values typed above, "
            f"because a vault-reading cadence node is a live_vault node in substance")


# ---------------------------------------------------------------------------
# #3643: the bound the freshness paragraph types, and the clock order on both legs.
# ---------------------------------------------------------------------------
#
#   $ git grep -n 'stale_bypass_hours: 12' -- architecture/autonomy-jobs.md   # before
#   architecture/autonomy-jobs.md:829:own row (`stale_bypass_hours: 12`) rather than …
#   $ git grep -n 'stale_bypass_hours: 12' -- architecture/autonomy-jobs.md   # after
#   (no match)
#
# The paragraph said #51 "runs two hours ahead of the job it waits for … every night",
# and it said so of the seven days to 2026-10-26 — a framing that kept the sentence
# honest while the schedule behind it was replaced under it. Two dispatch changes did
# that: #3617 took #51's and #57's `stale_bypass_hours` from 26 to 6 on 2026-10-31
# (vault `03ff9741`), and the windows #3578 and #3359 put on #51, #74 and #48 moved the
# openings themselves, so the inversion the paragraph described stopped happening. What
# is left is a paragraph that has to carry three things at once — the live bound, the
# dated history of how it got there, and a dated measurement of the order that replaced
# the inversion — and one value-bearing line, because a second copy of a moved number is
# the rot these nodes exist to catch.

#: Opens §Build the graph's freshness paragraph. The paragraph, not the document, is
#: the unit all four clauses below speak to: searching the whole file would let a copy
#: in another section answer for a sentence that moved out of this one.
FRESHNESS_OPEN = "**The `Depends` column is a freshness gate, not a clock order.**"

#: The field with a value typed after it. The other mention in the doc is bare —
#: "with `stale_bypass_hours` as the escape" — so this pattern is the doc's value
#: statements and nothing else.
BOUND_VALUE_LINE = re.compile(r"stale_bypass_hours:\s*\d+")

#: The one line the doc may type the bound on, verbatim, and the two dated moves that
#: produced it. The live value is what #51's own task file declares as of 2026-10-31
#: (vault `03ff9741`, #3617), which took it from the 26 that #3365 raised it to in vault
#: `8ad529fc` on 2026-10-26 — and the retired 12 that this line replaced before #3643.
#: The doc's convention is to keep a moved number with its date rather than overwrite it,
#: so the chain travels with the value and the retired value itself does not.
LIVE_BOUND_LINE = ("(`stale_bypass_hours: 6` by #3617, 2026-10-31; "
                   "12 → 26 by #3365, 2026-10-26, vault `8ad529fc`; 26 → 6)")

#: The paragraph's measurement frame, which survived the schedule change precisely
#: because it bounds the claim to the window it was measured over.
FRESHNESS_FRAME = "Measured over the seven days to 2026-10-26"

#: The ordered reading, its window, and the two legs as they ran in it. The stamps are
#: `preferred_hours` rendered in UTC, so a DST flip moves all four by an hour — which is
#: why the window is named beside them and the re-deriving command travels in the same
#: paragraph rather than being left to a later pass (#2805's rule for a measurement).
ORDERED_WINDOW = "measured 2026-10-30 and 2026-10-31"
ORDERED_LEGS = ("#51 started 10:00Z after #56 completed 08:01–08:02Z, and #74 started "
                "18:00Z after #48 completed 15:04–15:07Z")
CENSUS_COMMAND = ("SELECT task_id, started_at, completed_at, status FROM runs "
                  "WHERE task_id IN ('48','51','56','74') AND started_at >= "
                  "'2026-10-29' ORDER BY started_at;")

#: The paragraph's last sentence, which is about #24's exposure rather than about the
#: clock, and so had to be re-measured when the ordering changed the gap's width.
GAP_SHAPE = "measured over the same two days it is ~3 h wide and holds one #24 write"

#: The nodes this block adds. They join `_CADENCE_NODES` in the guard's wanted set, and
#: `_CADENCE_READERS`, because all four read only the tracked doc: a bound pinned by a
#: vault read would go red on the night a nightly retypes the field, which is the whole
#: reason `live_vault` exists rather than a second reason.
_BOUNDS_ORDER_NODES = (
    "test_the_freshness_paragraph_types_the_live_bound_and_its_chain",
    "test_the_freshness_paragraph_dates_the_inversion_and_the_order",
    "test_the_74_row_states_its_order_with_the_window_it_was_measured_in",
    "test_the_24_gap_carries_the_shape_the_ordering_left_it",
)


def _freshness_paragraph() -> str:
    """§Build the graph's freshness paragraph, raw, cut out of the live prose.

    Ends at the first blank line, which is how the doc separates paragraphs; the block
    is one paragraph and the clauses below are about sentences inside it.
    """
    prose = _live_prose()
    start = prose.find(FRESHNESS_OPEN)
    assert start != -1, (
        f"{FRESHNESS_OPEN} is gone from the live prose — it is the paragraph that "
        f"states whether the `Depends` column orders dispatch or only ages it")
    end = prose.find("\n\n", start)
    assert end != -1, "the freshness paragraph does not end, so nothing below is scoped"
    return prose[start:end]


def test_the_freshness_paragraph_types_the_live_bound_and_its_chain():
    """Clauses 1 and 2. The doc types the bound once, at its live value, dated to the
    change that set it, with both moves that got there.

    #3474's clauses were written against the 26 that #3365 raised the bound to, and the
    vault moved again five days later: #3617 took it back to 6 once #3578's window puts
    #51's opening after #56 has run, at which point 26 h is not slack but the failure the
    bound exists to prevent (`51-conversation-relation-linking.md`'s own dated note says
    that in terms). So the expectation is typed here rather than derived from the vault,
    and the retired value is pinned absent — the line this file must never see again is
    `stale_bypass_hours: 12`, which stood here while nobody was reading.
    """
    text = _text()
    typed = [ln.strip() for ln in text.splitlines() if BOUND_VALUE_LINE.search(ln)]
    assert len(typed) == 1, (
        f"{len(typed)} lines type `stale_bypass_hours:` with a value: {typed}. The doc "
        "may state the bound in exactly one place — each extra copy rots on its own "
        "schedule, and whichever survives longest reads as the live one")
    assert "stale_bypass_hours: 6" in typed[0], (
        f"the single value-bearing line reads {typed[0]!r}, which does not carry the "
        "bound #3617 set on 2026-10-31; the number has moved twice since this sentence "
        "was written and a reader cannot tell which of them the doc means")
    assert typed[0] in _freshness_paragraph(), (
        "the line that types the bound is outside §Build the graph's freshness "
        "paragraph, so the paragraph that explains the gate no longer owns its number")
    for retired in ("stale_bypass_hours: 12", "stale_bypass_hours: 26"):
        assert retired not in text, (
            f"{retired} is back in the doc as a present-tense bound; both are history "
            "and belong inside the dated chain, not beside it")
    assert _flat(LIVE_BOUND_LINE) in _flat(_freshness_paragraph()), (
        "the bound's line no longer carries the dated chain — the value alone is the "
        "same shape of claim that sat here wrong for five days, since a bare number "
        "cannot say which move it is the product of")
    # Positive control: the count has to notice a second bound, or "exactly one line"
    # would be a fact about a pattern that stopped matching anything.
    doubled = text + "\nIts bound is `stale_bypass_hours: 36` there.\n"
    assert len([ln for ln in doubled.splitlines()
                if BOUND_VALUE_LINE.search(ln)]) == 2, (
        "`BOUND_VALUE_LINE` missed a bound typed into a fresh line, so the count above "
        "cannot see a competing value and clause 2 is untested")


def test_the_freshness_paragraph_dates_the_inversion_and_the_order():
    """Clause 3. The retired clock order keeps its measurement window and moves to the
    past tense; the order that replaced it arrives with its own window and its command.

    The inversion is not deleted. It is the reason the paragraph exists, and the reason
    #3365 raised the bound at all, so it stays with the seven-day window that measured
    it — but in the past tense, because "every night" while the nights have changed is a
    present-tense claim a reader cannot falsify from the page.
    """
    para = _flat(_freshness_paragraph())
    assert FRESHNESS_FRAME in para, (
        "the paragraph lost the window its inversion was measured over; without it the "
        "retired order reads as today's, which is how the stale bound stayed green")
    for retired_present in ("the dependent runs two hours ahead", "likewise precedes"):
        assert retired_present not in para, (
            f"{retired_present!r} is present tense again, and the schedule it described "
            "was retired by #3578's and #3359's windows before 2026-10-31")
    for past in ("ran two hours ahead of the job it waited for", "likewise preceded"):
        assert past in para, (
            f"the dated history lost {past!r}; the paragraph needs the retired order to "
            "explain why the bound was ever raised")
    assert ORDERED_WINDOW in para, (
        "the ordered reading carries no window, so it cannot be falsified by a later "
        "census and #2805's form rule is unmet")
    assert ORDERED_LEGS in para, (
        "the paragraph no longer names the two legs with their stamps, so the claim "
        "that both legs are ordered points at nothing a reader can re-check")
    assert CENSUS_COMMAND in para, (
        "the re-deriving command is gone: these stamps are `preferred_hours` in UTC and "
        "a DST flip moves them, so the command is the only thing that keeps the pair "
        "checkable after the hour shifts")
    assert "DST" in para, (
        "the paragraph stopped saying the stamps are DST-sensitive, which is the "
        "sentence that stops a reader hardening 15:04Z into a schedule fact")


def test_the_74_row_states_its_order_with_the_window_it_was_measured_in():
    """Clause 4. §Build the graph's #74 row still claims it runs after #48, and now says
    when that was last true on the clock as well as on the gate.

    #3474 read this cell as false and asked for it to be rewritten to the inversion. It
    is true today, because #3359's `[11,12]` landed behind #48's `[8,9]` — so the cell
    stands and gains its window. Rewriting it would have replaced a true sentence with a
    description of a schedule that no longer exists, which is the other way a doc can be
    wrong about the same two lines.
    """
    # Sliced from the raw text, not `_group_section`: that helper returns the section
    # flattened, and `splitlines()` on a one-line string is one line, which would read
    # as a missing row rather than as a helper that cannot be used this way.
    head = re.search(r"^## Build the graph: .*$", _text(), re.M)
    assert head, "architecture/autonomy-jobs.md lost its `## Build the graph:` heading"
    section = _text()[head.end():].split("\n## ", 1)[0]
    rows = [ln for ln in section.splitlines() if ln.startswith("| #74 |")]
    assert len(rows) == 1, (
        f"§Build the graph has {len(rows)} `#74` rows; the clause is about one cell and "
        "there is nothing to grade without exactly one")
    cell = _flat(rows[0])
    assert "Runs after #48 so canonical names are settled first" in cell, (
        "the row's order claim is gone — #48's apply does settle the names #74 re-types, "
        "and the row is where a reader looks for that before trusting an upgrade")
    assert ORDERED_WINDOW in cell, (
        "the order claim carries no window; it was false on the clock for five days "
        "before the windows landed, so an undated 'runs after' is not a claim about now")
    assert "15:04–15:07Z" in cell and "18:00Z" in cell, (
        "the row lost the stamps that make the order checkable against the runs table")


def test_the_24_gap_carries_the_shape_the_ordering_left_it():
    """The paragraph's last sentence, which is about #24's exposure and not about the
    clock, so it had to be re-measured rather than left beside the new order.

    It claimed #24 "writes `mentions` edges twice between #48's apply and #74's next run".
    That count was a property of the retired ~11 h gap; with #74 behind #48 the gap is
    ~3 h and holds one write on the two days measured. The half that stays is the half
    that is still true on either schedule — the write is typed before #48's *next* apply
    has seen its name — and it stays in the present tense for that reason.
    """
    para = _flat(_freshness_paragraph())
    assert "#24 is what sits in #74's gap" in para, (
        "the sentence stopped naming which gap #24 sits in; 'that gap' pointed at the "
        "retired ~11 h one and a reader would keep counting the old exposure")
    assert GAP_SHAPE in para, (
        "the gap carries no measured width or write count, so the paragraph keeps a "
        "number (two writes) that belongs to a schedule it has just retired")
    assert "writes `mentions` edges twice between" not in para, (
        "the twice-a-day claim is back in the present tense; the 2026-10-26 measurement "
        "still counts it, and the paragraph says so with its window")
    assert "still typed before #48 has seen their names" in para, (
        "the paragraph dropped the exposure that survives the reordering, and a reader "
        "would conclude the gap closed when only its width did")


# ── #3456 — the published-maxima probe is rostered wherever its watch peers are ─
#
# `test_every_live_link_into_a_job_group_points_at_that_groups_current_slug` and
# `test_every_live_task_file_is_named_once_in_each_membership_table` are the generic
# reconcilers, and the second carries `@live_vault`, so the gate deselects it and a
# job added to the vault stays invisible to the ladder. This node is the #3456 half
# that the gate DOES run: it names the job id the cadence landed under and checks the
# five places that id has to appear, each expectation derived from the document's own
# heading and tables rather than from a typed roster — the design every node above
# this line follows, and the only shape that catches the drift #1102, #2630/#2631,
# #2813 and #2881 each paid a round for.

_WATCH_SECTION = re.compile(r"^## Watch the machinery: (.+)$", re.M)
# The hyphenated arms come FIRST and the bare tens with them: the hand-typed
# alternation stopped at a bare `twenty`, so when §Watch the machinery passed twenty
# members and spelled it `twenty-one`, the engine fell through to the `one` tail of
# the hyphenated word and this node read a group of 1 against a heading of 21
# (#4905). `_WORDS` cannot be the source here — it is defined further down this file.
_WATCH_COUNT = re.compile(r"\b(twenty-one|twenty-two|twenty-three|twenty-four|twenty-five|"
                          r"twenty-six|twenty-seven|twenty-eight|twenty-nine|"
                          r"thirty-one|thirty-two|thirty-three|"
                          r"one|two|three|four|five|six|seven|eight|nine|ten|"
                          r"eleven|twelve|thirteen|fourteen|fifteen|sixteen|"
                          r"seventeen|eighteen|nineteen|twenty|thirty) ask a different question\b")
# The 24th member arrived on 2026-12-15 (#5235) and this alternation stopped at `twenty-three`,
# so `twenty-four ask a different question` matched on its tail `four` — the #4905 read-a-1-from
# a-21 fall-through one decade-word further on, reported as the node's own `['four'] vs 24`.
# `twenty-five` through `twenty-nine` are in the same list for the same reason #4905's lesson
# gives: the day the group passes the word just added, the fall-through returns.
_PROBE_ID = "#106"
_PROBE_SCRIPT = "scripts/maintenance/published_maxima_probe.py"


def test_the_published_maxima_probe_is_rostered_wherever_its_watch_peers_are():
    """#3456 clause 5: job #106 named everywhere the group names its members.

    The recorder shipped in `621192c4` (carried by `bc171709`) with no caller, so the
    drift check existed only when someone remembered to run it; the cadence is a vault
    task file, and #3456's clauses asked for the roster row under id #104. #104 has
    since been taken twice — `104-artcraft-repo-sync.md` and
    `104-scheduled-ceiling-flip-gate-daily-record.md` both carry `id: 104`, and
    `_find_task_file` (`app/autonomy.py:166-173`) resolves an id by the FIRST glob hit
    whose name starts `f"{task_id}-"` — and 105 went to the check-health census. So the
    cadence is #106, and this node pins the id that actually exists rather than the one
    the item was written against.
    """
    text = _text()
    heading = _WATCH_SECTION.search(text)
    assert heading, (
        "§Watch the machinery no longer opens with a `## Watch the machinery:` id list, "
        f"so {_PROBE_ID}'s membership is being read out of the wrong section")
    ids = _ids(heading.group(1))
    assert _PROBE_ID in ids, (
        f"the §Watch the machinery heading lists {ids} — {_PROBE_ID} is not a member, so "
        "the daily probe is a job with no roster entry and the `DOC_MEMBERSHIP` warning "
        "stays filed against it")

    # Site 1 + 2: the functions-table group row, and the anchor that shares its cell.
    funcs = _table(FUNCTIONS_HEADER)
    label = next((k for k in funcs if k.startswith("[Watch the machinery]")), None)
    assert label, f"no Watch-the-machinery row in the function table; parsed {list(funcs)}"
    assert funcs[label][0] == ids, (
        f"the function table lists {funcs[label][0]} for the machinery group, its heading "
        f"lists {ids} — adding a member to one and not the other is the symmetric-omission "
        "blind spot that let #100/#101 through every node here")

    # The heading's id list IS the anchor, so gaining a member rewrites every link
    # into the section: two live sites name this group, and a stale one is invisible
    # to a reader until they click it. Scoped to live prose exactly as the generic node
    # scopes: §Review log keeps the short `…-96-97` slug its entry was written under,
    # and rewriting dated prose would destroy the record that entry exists to keep.
    want = _slug(heading.group(0)[3:])
    anchors = re.findall(r"\]\(#(watch-the-machinery[^)]*)\)", _live_prose())
    assert len(anchors) >= 2, (
        f"only {len(anchors)} link(s) into the machinery group — positive control failed, "
        "so the anchor set below proves nothing about the links a reader can follow")
    assert set(anchors) == {want}, (
        f"anchors point at {sorted(set(anchors) - {want})} while the heading's slug is "
        f"{want!r}: the row reads correctly and every jump into it goes nowhere")

    # Site 3: the write-authority tier table, and the count cell that row hand-types.
    tiers = _table(TIERS_HEADER)
    assert _PROBE_ID in tiers["Reports only"][0], (
        f"{_PROBE_ID} is in no tier: the probe appends one journal row a day and takes no "
        "action on what it finds, which is the Reports-only bound its own description "
        f"states; listed ids are {tiers['Reports only'][0]}")
    for name, (tids, count) in tiers.items():
        if count is not None:
            assert int(count) == len(tids), (
                f"the tier row {name!r} states {count} jobs while listing {len(tids)} ids "
                f"{tids} — the count is the number a reader trusts and never re-counts, so "
                "a member admitted without it is a table that lies in the one way a "
                "diff cannot show")

    # Site 4: its own row, and what that row owes its reader.
    section = text[heading.start():].split("\n## ", 1)[0]
    rows = [ln for ln in section.splitlines()
            if ln.startswith(f"| {_PROBE_ID} |")]
    assert len(rows) == 1, (
        f"§Watch the machinery holds {len(rows)} rows for {_PROBE_ID}; exactly one is owed, "
        "and a second is how a roster gains two meanings for one id")
    row = _flat(rows[0])
    assert "daily" in row, f"the {_PROBE_ID} row does not state the `daily` cadence"
    assert _PROBE_SCRIPT in row, (
        f"the {_PROBE_ID} row does not name the recorder it runs ({_PROBE_SCRIPT}), so a "
        "reader cannot tell which shipped script this cadence wires")
    assert (ROOT / _PROBE_SCRIPT).exists(), (
        f"the {_PROBE_ID} row names {_PROBE_SCRIPT}, which is not in this checkout — the "
        "row points at a recorder that does not exist")
    for token in ("published-maxima.jsonl", "never re-publish"):
        assert token in row, (
            f"the {_PROBE_ID} row never says {token!r}, so it omits one of the four things "
            "a group row owes: the cadence, what it reads, what it leaves behind, and the "
            "one thing it must not do")

    # Site 5: the section's spelled count, derived from the heading and not typed.
    spelled = _WATCH_COUNT.findall(section)
    assert spelled, (
        f"§Watch the machinery states no spelled member count, so {_PROBE_ID}'s admission "
        "can outlive the number the prose gives — the count has to be in the section and "
        "pinned here, not only in the heading")
    assert {_WORDS[w.lower()] for w in spelled} == {len(ids)}, (
        f"§Watch the machinery spells {sorted(set(spelled))} while its heading declares "
        f"{len(ids)} ids {ids}; a member admitted and a count left stale is the move this "
        "node exists to catch")


# ---------------------------------------------------------------------------
# Job #91 — the thinking-fidelity prevalence series, and the read-side
# discontinuity #3590 opened in it that nothing named until #3655.
#
# Before `7d685b39` the scan walked plain `*.json` only, so a day the retention sweep
# had already partly gzipped was scored on a shrinking slice of itself, and the series
# published the result as a rate. The fix changed what the scanner can see; it changed
# no row. That leaves a file whose rows are written by two readers with no key naming
# which one wrote which — until the fix, whose own rows carry `files_archived`, and the
# absence of that key is now the marker. These five nodes hold the skill and the task
# body to saying so, because the run is handed this prose and a run that does not know
# the key exists will report a blind read as a change in the rate.
#
# Both file-level rails apply and both are load-bearing here rather than decorative.
# Nothing in the block mutates module state — every name below is a path, a tuple or a
# function, so no node changes another node's view (§State that changes only at
# import). And the series is opened to be read and never to be written: the remedy for
# a discontinuity in a published series is prose plus the restatement the owning run
# appends, so a node tempted to "repair" a row has no route to one, and #3590's owed
# entry rules that no round rewrites the published record.
#
# Marked `live_vault`, which is the honest mark and not a dodge: the surfaces are the
# live vault a round under test does not control, and the series lives under the data
# root, which no worktree has ever held —
# `tests/test_thinking_fidelity_scan_prevalence_row.py:134` proves that absence for the
# data root and `:563` marks its own vault-reading node this way for the same reason.
# So these are hand-run records, and `test_the_quiet_marks_are_declared_at_call_sites`
# below counts them as quieted rather than as gating.
# ---------------------------------------------------------------------------

#: Job #91's protocol, the file the run is handed. `SKILL_78_FILE`/`SKILL_80_FILE`
#: above, same shape and for the same reason: a path, so a renamed skill fails loudly
#: instead of making every `in` below vacuously false.
PREVALENCE_SKILL_FILE = (Path.home() / "obsidian" / "skills"
                         / "thinking-fidelity-prevalence-series" / "SKILL.md")

#: Job #91's own body, which carries its own copy of the baseline table. `_build_task_
#: prompt` renders the front-matter `description` and not this body, so the table is read
#: by a human and by every report that quotes the task — which is why #3655 moves both
#: files and why a node has to look at both. Precedent: #3449 clause 5 moved two skills
#: and two task descriptions together for exactly this reason.
PREVALENCE_TASK_FILE = (Path.home() / "obsidian" / "autonomy"
                        / "91-nightly-thinking-fidelity-prevalence-series.md")

#: The published series. Named absolutely, the way
#: `tests/test_thinking_fidelity_scan_prevalence_row.py:469` names it, because the data
#: root is in no checkout and a path relative to `ROOT` would resolve into a worktree
#: that cannot contain it. Read-only, per the note above.
PREVALENCE_SERIES = (Path.home() / "lloyd-data" / "_pipeline" / "metrics"
                     / "thinking-fidelity-prevalence.jsonl")

#: The first `recorded_at` whose rows were written by the fixed scanner. The fix landed
#: 2026-10-30; the 2026-10-31 09:00Z run is the first that read the archives, and the
#: same pass re-derived every day in its window — so the date separating the two readers
#: is a fact about `recorded_at`, and the node on the live series is what keeps the
#: skill's clause bound to that field rather than to the row's own day.
_PREV_FIX_DATE = datetime(2026, 10, 31, tzinfo=timezone.utc)

#: The witness the fix added to every row it wrote. Its ABSENCE is what makes a row
#: archive-blind. A post-fix row carrying `files_archived: 0` is not blind — it read a
#: day the sweep had not touched (the 2026-10-24 onward restatements carry 0) — so this
#: is a presence test, never a value test.
_PREV_KEY = "files_archived"

#: Words that would make a sentence attribute the 09-28 hand figure to the archives.
#: The prohibition is checked positively elsewhere; this is the negative half, applied
#: per sentence by the node that carries it.
_PREV_BLAME_RE = re.compile(
    r"\b(because|due to|caused by|causes?|explained by|the reason|attribut\w*)", re.I)


def _prevalence_section() -> str:
    """§Read the number this way of #91's skill, closed at the next `##`.

    Bounded rather than whole-file for the reason `_bound_entropy_section` gives: a
    phrase present anywhere in the skill would satisfy an unbounded `in` while the
    section that tells the run how to read a number said nothing about it.
    """
    lines = PREVALENCE_SKILL_FILE.read_text().splitlines(keepends=True)
    start = next((i for i, ln in enumerate(lines)
                  if ln.startswith("## ") and "Read the number this way" in ln), None)
    assert start is not None, (
        f"{PREVALENCE_SKILL_FILE} has no 'Read the number this way' heading, so the "
        "section every bullet below is graded against no longer exists")
    end = next((j for j in range(start + 1, len(lines)) if lines[j].startswith("## ")),
               len(lines))
    section = "".join(lines[start:end])
    assert section.strip(), "§Read the number this way is empty"
    return section


def _prevalence_rows() -> list[dict]:
    """Every row of the published series, as written — never a pre-filtered copy.

    Unfiltered on purpose: the claim under test is which rows carry a key, and a reader
    that dropped the odd-looking ones first would certify the marker clean by
    construction.
    """
    rows = [json.loads(ln) for ln in PREVALENCE_SERIES.read_text().splitlines()
            if ln.strip()]
    assert rows, f"{PREVALENCE_SERIES} holds no rows"
    return rows


def _prev_stamp(row: dict) -> datetime:
    """A row's `recorded_at` as an aware instant.

    Parsed rather than string-compared: the file writes `+00:00` today, and a cutoff that
    is a date deserves to survive the day a row is written with another offset.
    """
    return datetime.fromisoformat(row["recorded_at"]).astimezone(timezone.utc)


def _prev_day(row: dict) -> str:
    """The calendar day a day row is about, as the file writes it."""
    day = row.get("date") or row.get("day")
    assert day, f"a row with no day field is not a day row: {row}"
    return day


@live_vault
def test_the_prevalence_skill_states_which_rows_the_archive_fix_made_comparable():
    """Clause 1: the discontinuity is named, and named with the key that marks it.

    A run that has never heard of `files_archived` reads an archive-blind row as a
    smaller store and reports the difference as a change in the rate — which is what it
    did to 2026-09-28, whose denominator the retention sweep walked down from 13181 blocks
    to 13049, then 1458, then 101. So the section owes four things: the key, what its
    absence costs, where the comparable rows start, and the prohibition that follows.
    """
    flat = _flat(_prevalence_section())
    assert f"`{_PREV_KEY}`" in flat, (
        f"§Read the number this way never names {_PREV_KEY}, so the run is told how to "
        "read a day row but not which rows the archive fix could not have written — the "
        "key is the only thing that separates the two readers")
    for phrase, why in (
        ("is archive-blind", "without the name for what a keyless row is, a reader has no "
                             "way to tell a quiet day from a blind read"),
        (".json.gz", "without naming what was missed, 'archive-blind' is a label and not a "
                     "mechanism, and nobody can tell whether the row in front of them is "
                     "one"),
        (_PREV_FIX_DATE.date().isoformat(), "without the date the comparable cohort starts, "
                                            "the clause cannot be applied to a row"),
    ):
        assert phrase in flat, f"the discontinuity clause never says {phrase!r}: {why}"
    assert re.search(r"recorded_at[`']? is 2026-10-31|recorded_at.{0,40}2026-10-31", flat), (
        "the 2026-10-31 cutoff is stated without binding it to `recorded_at`, which is the "
        "field that decides it — read on the row's own `day` the same claim is false, and "
        "the node on the live series says so with the file's numbers")
    assert "not evidence about a rate trend" in flat, (
        "the clause defines archive-blindness but never forbids citing a blind row as a "
        "trend, which is the whole reason the clause is here")


@live_vault
def test_the_prevalence_skill_records_the_restatement_ruling_and_the_duplicate_day_rows():
    """Clause 2: the owed entry's ruling is on the record, with the hazard it leaves.

    #3590's owed entry asked whether the pre-fix rows get marked non-comparable in the
    JSONL or are superseded by restatement. Landed behaviour answered it — the 2026-10-31
    09:00Z run re-derived every day in its window and appended, deleting nothing — and the
    answer has a cost the run has to know: appending means a day has several rows, and the
    archive-blind ones are the older ones. A clause that records the ruling without the
    hazard leaves a reader grepping by `day` onto a number the fix already contradicted.
    """
    flat = _flat(_prevalence_section())
    for phrase, why in (
        ("appended", "the ruling turns on which verb the fix used — an in-place edit would "
                     "have destroyed the only evidence of what the old reader saw"),
        ("superseded", "the pre-fix rows are kept rather than deleted, so they need the "
                       "word that says a kept row is not a current one"),
        ("deleted", "the half of the ruling the owed entry actually asked for is that the "
                    "published record was not rewritten"),
    ):
        assert phrase in flat, f"the restatement ruling is not recorded ({phrase!r}): {why}"
    assert re.search(r"newest `?recorded_at`? for a day is the only citable copy", flat), (
        "appended restatements leave most days with several rows, so the section has to "
        "name the newest `recorded_at` as the citable copy or 'the day's row' is ambiguous "
        "in exactly the way that produced the 09-28 ladder")


@live_vault
def test_the_prevalence_baseline_names_both_09_28_figures_and_blames_neither_on_archives():
    """Clause 3: both 09-28 numbers are carried, one is authoritative, the cause stays open.

    #3590's finding is that the series disagrees with the hand baseline on 2026-09-28 and
    that correcting it without saying which measurement wins is the worse of the two
    errors. So the correction is made and the winner named: `59/13181` is a scanner row
    measuring a closed day over the whole day, and `45/10324` appears in no row the
    scanner ever wrote. The wrong explanation is worse than either error, because the
    store held nothing gzipped on 2026-09-29 — the first shrinking `files` count is the row
    recorded 2026-10-14 — so blaming the archives would teach the next reader to distrust
    a row that was correct. Hence the sentence-by-sentence check below, not just a search
    for the prohibition.
    """
    section = _prevalence_section()
    flat = _flat(section)
    for token, why in (
        ("45/10324", "the hand figure stays or #1770's measurement disappears; this clause "
                     "qualifies it, it does not delete it"),
        ("59/13181", "the scanner's own 09-28 reading, which no baseline sentence here may "
                     "be written without"),
        ("32/10413", "09-26, which re-derives exactly — the reason the disagreement is one "
                     "day and not a broken baseline"),
        ("54/11956", "09-27, which re-derives exactly, same role"),
    ):
        assert token in flat, f"the baseline paragraph does not carry {token}: {why}"
    assert "authoritative" in flat, (
        "both 09-28 figures are present with no ruling between them, which is the state "
        "#3590 refused to leave the baseline in")
    assert "0.44%" in flat and "0.45%" in flat, (
        "the two 09-28 readings are quoted as one rounded rate; they are 0.44% and 0.45%, "
        "and the ruling is about which measurement wins, not about the level — the point "
        "of naming both is that no conclusion changes either way")
    assert re.search(r"unidentified|cause.{0,30}unknown", flat), (
        "the hand figure's cause is stated as settled; it is not — nothing was archived "
        "when it was taken, so the honest word is unidentified")
    assert "Do not publish `45/10324` as an archive-blind reading" in flat, (
        "the clause that forbids the false explanation is missing")

    for s in _sentences(section):
        if ("10324" in s and _PREV_BLAME_RE.search(s)
                and any(w in s for w in ("archive", "files_archived", ".json.gz"))):
            raise AssertionError(
                f"a sentence attributes 45/10324 to the archives: {s[:200]!r} — nothing "
                "in the store was gzipped when the hand figure was measured on "
                "2026-09-29, so that attribution is false wherever it appears")


@live_vault
def test_the_prevalence_marker_is_a_recorded_at_fact_and_the_series_proves_it():
    """Clause 4: the cutoff the skill states is the field the file supports, and the
    duplicate rows are bounded by a rule rather than by luck.

    Three claims over the live series, and the middle one is why this node exists. No row
    recorded before 2026-10-31 carries `files_archived` and every row recorded on or after
    it does. The SAME test read on the row's own `day` is false — that run re-derived days
    back to 2026-09-09, so 41 pre-cutoff days carry keyed rows — and a clause pinned to
    `day` would read as a documentation bug to anyone who checked it against the file. The
    third claim is what makes the duplicates a bounded hazard instead of an unbounded one:
    the newest row of every day is keyed, so a citable copy always exists even though
    778 archive-blind day rows are still in the file.
    """
    rows = _prevalence_rows()
    before = [r for r in rows if _prev_stamp(r) < _PREV_FIX_DATE]
    after = [r for r in rows if _prev_stamp(r) >= _PREV_FIX_DATE]
    assert before and after, (
        f"the series is all one side of the fix ({len(before)} rows before "
        f"{_PREV_FIX_DATE.date()}, {len(after)} after), so this node is witnessing no "
        "discontinuity and the skill's clause is unverified")
    assert [r for r in before if _PREV_KEY in r] == [], (
        f"{len([r for r in before if _PREV_KEY in r])} rows recorded before "
        f"{_PREV_FIX_DATE.date()} carry {_PREV_KEY}, so the key no longer marks the "
        "discontinuity and the skill's cutoff date is the wrong one")
    assert [r for r in after if _PREV_KEY not in r] == [], (
        f"{len([r for r in after if _PREV_KEY not in r])} rows recorded on or after "
        f"{_PREV_FIX_DATE.date()} lack {_PREV_KEY}; the skill calls every such row "
        "comparable and the file disagrees")

    wrong_field = [r for r in rows if _prev_day(r) < _PREV_FIX_DATE.date().isoformat()
                   and _PREV_KEY in r]
    assert wrong_field, (
        f"no row dated before {_PREV_FIX_DATE.date()} carries {_PREV_KEY}, so the cutoff "
        "could be re-pinned to `day` and this node would not notice if someone did — the "
        "restatement run appended keyed rows for days back to 2026-09-09, and that is what "
        "makes `recorded_at` the only field that works")

    day_rows = [r for r in rows if r.get("scope") == "day"]
    assert day_rows, f"{PREVALENCE_SERIES.name} has no `scope: day` rows"
    blind = [r for r in day_rows if _PREV_KEY not in r]
    blind_days = sorted({_prev_day(r) for r in blind})
    keyed_days = {_prev_day(r) for r in day_rows if _PREV_KEY in r}
    assert (len(blind), len(blind_days), blind_days[0], blind_days[-1]) == (
        778, 41, "2026-09-09", "2026-10-30"), (
        f"the archive-blind cohort the skill quotes is no longer 778 day rows over 41 days "
        f"2026-09-09..2026-10-30 (now {len(blind)} rows, {len(blind_days)} days, "
        f"{blind_days[:1]}..{blind_days[-1:]}), so the skill's sentence and the number the "
        "next reader finds in the file have come apart")
    assert [d for d in blind_days if d not in keyed_days] == [], (
        "an archive-blind day has no restated row beside it, so the newest-row rule below "
        "cannot rescue it and the skill's 'newest is citable' promise is false for that day")

    by_day: dict[str, list[dict]] = {}
    for r in day_rows:
        by_day.setdefault(_prev_day(r), []).append(r)
    unrescued = sorted(d for d, rs in by_day.items()
                       if _PREV_KEY not in max(rs, key=_prev_stamp))
    assert unrescued == [], (
        f"the newest row of {unrescued} is archive-blind, so the only citable copy of that "
        "day is the blind one and the rule the skill states has stopped holding")
    assert sum(1 for rs in by_day.values() if len(rs) > 1) >= 41, (
        "fewer than 41 days carry more than one row, which is the count the restatement "
        "left behind; if it dropped, rows were deleted from the published series and "
        "#3590's no-rewrite ruling is what broke")

    sep28 = by_day.get("2026-09-28", [])
    blind_pairs = {(r["flagged"], r["blocks"]) for r in sep28 if _PREV_KEY not in r}
    assert {(59, 13181), (59, 13049), (9, 1458), (2, 101)} <= blind_pairs, (
        f"the 2026-09-28 ladder the skill cites as the worked example of rate-trend "
        f"corruption is no longer in the file (archive-blind pairs: {sorted(blind_pairs)}), "
        "so the strongest piece of evidence for the clause has gone stale")
    restated = [r for r in sep28 if _PREV_KEY in r]
    assert restated and all((r["flagged"], r["blocks"]) == (59, 13181)
                            for r in restated), (
        f"the post-fix restatements of 2026-09-28 no longer agree on 59/13181 "
        f"({sorted({(r['flagged'], r['blocks']) for r in restated})}), so `59/13181` is not "
        "the authoritative baseline the skill says it is")
    latest = max(restated, key=_prev_stamp)
    assert (latest["files"], latest[_PREV_KEY]) == (468, 463), (
        f"the newest restatement of 2026-09-28 reads {latest['files']} files / "
        f"{latest[_PREV_KEY]} archived, not the 468/463 the skill quotes as the restored "
        "whole of that day")

    # The evidence behind the skill's refusal to blame the archives. Every 09-28 row
    # recorded before 2026-10-14 reads the same 468 files / 13181 blocks the scanner saw
    # the morning after the hand figure was taken, and the first row that reads fewer is
    # the 2026-10-14 one — so the sweep had archived nothing yet on 2026-09-29 and
    # `45/10324` cannot be an archive-blind reading. If this uniformity ever goes, the
    # skill's "cause unidentified" sentence has lost its evidence and has to be re-derived.
    early = [r for r in sep28
             if _prev_stamp(r) < datetime(2026, 10, 14, tzinfo=timezone.utc)]
    assert early and {(r["files"], r["blocks"]) for r in early} == {(468, 13181)}, (
        f"the 2026-09-28 rows recorded before 2026-10-14 no longer all read 468 files / "
        f"13181 blocks ({sorted({(r['files'], r['blocks']) for r in early})}), so the claim "
        "that nothing was archived when the hand figure was taken is no longer what the "
        "file says")
    on14 = [(r["files"], r["blocks"]) for r in sep28
            if _prev_stamp(r).date() == date(2026, 10, 14)]
    assert on14 == [(444, 13049)], (
        f"the first shrinking 2026-09-28 reading is no longer 444/13049 recorded 2026-10-14 "
        f"({on14}); the skill dates the discontinuity's onset by that row")


@live_vault
def test_the_prevalence_task_table_qualifies_the_hand_baseline_the_series_never_matched():
    """Clause 5: #91's own table stops presenting `45/10324` as the day's number.

    The task body duplicates the skill's baseline table, and a table is read as a list of
    facts — which is how an unqualified 09-28 row kept re-supplying the figure the series
    never agreed to, out of a file that outranks the skill in every report that quotes the
    job. `_build_task_prompt` renders the front-matter `description` rather than this body,
    so this half reaches a human and the reports, not the worker; it still has to agree
    with the skill, or the two disagree in the direction where the wrong one is shorter.
    """
    text = PREVALENCE_TASK_FILE.read_text()
    rows = [ln for ln in text.splitlines() if ln.startswith("| 2026-09-")]
    assert len(rows) == 3, (
        f"{PREVALENCE_TASK_FILE.name} carries {len(rows)} baseline table rows, not the "
        "three days the baseline is made of — the node cannot tell which day is "
        "unqualified, so the table's shape is what changed")
    sep28 = [ln for ln in rows if "2026-09-28" in ln]
    assert len(sep28) == 1, "09-28 appears in the baseline table more than once"
    row = _flat(sep28[0])
    assert "13181" in row, (
        f"the 09-28 row carries no post-fix reading beside the hand one: {row[:200]!r} — "
        "the row has to say what the series reads for that day, or a reader takes the hand "
        "figure as the current one")
    assert "authoritative" in row, (
        f"the 09-28 row names both figures with no ruling between them: {row[:200]!r}")
    assert "Read the number this way" in _flat(text), (
        "the task body never points at the skill's discontinuity section, so the table is "
        "a second unattributed copy of a number the skill has already qualified")
    assert "cause unidentified" in _flat(text), (
        "the task's 09-28 row gives the gap an explanation the evidence refuses; the honest "
        "word is that the cause of the hand figure's smaller numbers is unidentified")


# ---------------------------------------------------------------------------
# §What the fleet actually costs: the #80 worked example (#3448)
# ---------------------------------------------------------------------------
#
# That section's #80 bullet is the doc's worked example of what the deadline anchor
# looks like "from the other side of the fix", so it is the one paragraph a reader
# re-checks the anchor against — and it priced the job at a budget the scheduler
# stopped enforcing and a script cost nobody had measured. Both figures were
# configuration or a measurement, which is why the section's own header
# ("A snapshot, not a fact — the seven days to 2026-09-11") never saved them: dating
# a window dates the rows inside it and says nothing about the config beside them.

#: The heading the three rails below are scoped to. The section is reached by split
#: rather than by `_live_prose()`'s §Review-log cut because the rail must not read a
#: retired §Review log figure as a live claim, and must not let a figure from the
#: next section count as evidence for this one.
FLEET_COST_HEADING = "## What the fleet actually costs"

#: The budget the live scheduler enforces on #80. `timeout_seconds: 600` in
#: `~/obsidian/autonomy/80-okf-conformance-check.md`, raised from 300 by the
#: 2026-09-09 fix and recorded in that file's own activity log, and answered as 600
#: by `curl -sk https://localhost:5173/api/autonomy/tasks` for id 80 (#78's is 1200).
#: Typed here because the gate runs `-m "not live_vault"` and the live file is the
#: vault's, so this pair is the shape the §Bound entropy cadence node uses: the repo
#: rail holds the number, and its prose names the file the number was read off.
JOB80_BUDGET_S = 600

#: The cost of `validate_okf.py`, measured on 2026-11-03 by two back-to-back runs
#: (20.35 s and 20.33 s wall) of the command the doc types. The doc had "2.4-second",
#: and `~/obsidian/skills/okf-conformance-check/SKILL.md` has "takes ~2 seconds" —
#: both stale by eight-fold, and the skill's copy is a vault edit #3448's owed-check
#: pass owns, not this round's. The tolerance below is what makes this a live figure
#: rather than a frozen one: a restatement that re-measures and re-types survives, a
#: number that drifted 25% away from any measurement does not.
JOB80_SCRIPT_COST_S = 20.3

#: The clause naming a budget: a `<N> s … budget` or `budget … <N> s` spelling, so
#: the stale "on a 300 s budget" and the live "on a 600 s budget" are one shape and
#: only the number tells them apart. The `[^.]` bound is the sentence's own length:
#: a shape that could reach across a period would lend one job's budget to another
#: and report the false positive as a fixed defect.
_BUDGET_CLAUSE = re.compile(
    r"\b(?P<lhs>\d+)\s*s\b[^.]{0,60}?\bbudget|\bbudget\b[^.]{0,60}?\b(?P<rhs>\d+)\s*s\b",
    re.I)

#: A duration or cost figure: `20.3 s`, `20-second`, `mean 36.8 s`, `max 39.7 s`.
_SECONDS_FIGURE = re.compile(r"\b\d+(?:\.\d+)?(?:\s*s\b|-second\b)")

#: The two aggregates the run-duration evidence owes the reader, either word order.
_AGGREGATE_FIGURE = re.compile(r"\b(?:mean|max)\b[^.]{0,20}?\b\d+(?:\.\d+)?\s*s\b")

#: The `select` the durations came out of, so a duration in this section is traceable
#: to the store and the filter rather than to a prose assertion.
_DURATION_QUERY = re.compile(r"\bselect\b[^`]*?\bfrom runs\b", re.I)

#: `2.4-second` / `2.4 s` — the reading #3448 found and retired. Banned from this
#: section's live prose outright, because a stale figure that survives inside a
#: sentence with the fresh one is exactly how the 09-28 row kept re-supplying the
#: number the prevalence series never agreed to (#3410).
_STALE_80_SCRIPT_COST = re.compile(r"\b2\.4[\s-]*(?:second|s\b)")


def _fleet_cost_prose(text: str | None = None) -> str:
    """§What the fleet actually costs as live prose, with table rows dropped.

    `text` is an argument rather than a read of the live tree, which is what lets the
    seeded probes below demonstrate a failure instead of asserting one. Table rows go
    because a cell is not a sentence and this section's snapshot table is already
    qualified by its own "A snapshot, not a fact" header.
    """
    body = _text() if text is None else text
    parts = body.split(f"\n{FLEET_COST_HEADING}\n", 1)
    assert len(parts) == 2, (
        f"architecture/autonomy-jobs.md no longer has a {FLEET_COST_HEADING.strip('# ')} "
        "section: these rails read a section they cannot find as a section with nothing "
        "wrong in it, which is the decorative-rail failure #2630 was filed about")
    return re.split(r"(?m)^#{2,3} ", parts[1], 1)[0]


def _fleet_cost_sentences(text: str | None = None) -> list[str]:
    """§What the fleet actually costs as flattened sentences."""
    body = "\n".join(ln for ln in _fleet_cost_prose(text).splitlines()
                     if not ln.lstrip().startswith("|"))
    return [s.strip() for s in _SENT_SPLIT.split(_flat(body)) if s.strip()]


def _fleet_cost_budget_defects(text: str | None = None) -> list[str]:
    """How the section's #80 budget claim is wrong, as human-readable strings.

    Defect strings rather than a boolean, so a section that stopped naming a budget
    at all is a defect ("no budget clause for #80") and not a silent pass: the
    sentence's whole job is to state the ceiling the run was killed under, and a
    worked example that lost the number has not been corrected, it has been deleted.
    """
    clauses = [(s, int(m.group("lhs") or m.group("rhs")))
               for s in _fleet_cost_sentences(text) if "#80" in s
               for m in _BUDGET_CLAUSE.finditer(s)]
    if not clauses:
        return ["no sentence in the section gives #80 a budget in seconds — the "
                "worked example has to name the ceiling it ran under, or there is "
                "nothing left for a reader to re-check the deadline anchor against"]
    return [f"attributes a {secs} s budget to #80, but the task file declares "
            f"`timeout_seconds: {JOB80_BUDGET_S}` and the API answers {JOB80_BUDGET_S} "
            f"for id 80: {s[:160]!r}"
            for s, secs in clauses if secs != JOB80_BUDGET_S]


def _fleet_cost_script_cost_defects(text: str | None = None) -> list[str]:
    """How the section's `validate_okf.py` cost claim is wrong, as strings."""
    priced = [s for s in _fleet_cost_sentences(text) if "validate_okf.py" in s]
    if not priced:
        return ["no sentence in the section prices `validate_okf.py`, so the #80 "
                "example states what the job runs without saying what it costs — "
                "which is the half that makes the 600 s budget look absurd"]
    defects: list[str] = []
    for s in priced:
        if _STALE_80_SCRIPT_COST.search(s):
            defects.append(f"still types the retired 2.4 s reading: {s[:160]!r}")
        figures = [float(m.group(0).removesuffix("-second").removesuffix("s")
                         .strip() or 0)
                   for m in _SECONDS_FIGURE.finditer(s)]
        figures = [f for f in figures if f]
        near = [f for f in figures if abs(f - JOB80_SCRIPT_COST_S) <= 0.25 * JOB80_SCRIPT_COST_S]
        if not near:
            defects.append(
                f"types no script cost within 25% of the {JOB80_SCRIPT_COST_S} s "
                f"measured on 2026-11-03 (found {figures}): {s[:160]!r}")
        if not re.search(r"\b20\d\d-\d\d-\d\d\b", s):
            defects.append(
                f"types a script cost with no date, so a reader cannot tell whether "
                f"it was measured before or after the vault grew: {s[:160]!r}")
        if "time .venvs/lloyd/bin/python scripts/vault/validate_okf.py" not in s:
            defects.append(
                "types a script cost with no re-derivation command "
                "(`time .venvs/lloyd/bin/python scripts/vault/validate_okf.py`), so "
                f"the next reader has to guess how it was taken: {s[:160]!r}")
    return defects


def _fleet_cost_duration_defects(text: str | None = None) -> list[str]:
    """How the section's #80 run-duration evidence is wrong, as strings."""
    ev = [s for s in _fleet_cost_sentences(text)
          if re.search(r"\btask_id\s*=\s*'80'", s)]
    if not ev:
        return ["no sentence in the section reports #80's measured run durations, so "
                "the budget is quoted with no evidence of how far below it the runs "
                "actually land — the claim that the anchor worked stays prose"]
    defects: list[str] = []
    for s in ev:
        if not _DURATION_QUERY.search(s):
            defects.append(f"reports durations with no `select … from runs` query: {s[:160]!r}")
        if "source = 'scheduled-task'" not in s and "source='scheduled-task'" not in s:
            defects.append(
                "the query omits `source = 'scheduled-task'`, so the rows it names are "
                f"not the rows the scheduler wrote: {s[:160]!r}")
        if "~/lloyd-data/workers.db" not in s:
            defects.append(
                f"reports durations without naming the store: {s[:160]!r}")
        if not DATED_RUN_COUNT.search(s):
            defects.append(
                "the run count is not written as a dated one (`N runs as of YYYY-MM-DD`"
                f"), and `WORKER_RUN_MAX_AGE_DAYS = 30` prunes these rows: {s[:160]!r}")
        if len(_AGGREGATE_FIGURE.findall(s)) < 2:
            defects.append(
                f"the evidence carries neither a `mean … s` and a `max … s` to judge "
                f"the budget against: {s[:160]!r}")
    return defects


def test_the_fleet_cost_example_prices_job80_at_the_live_budget():
    """Clause 1. §What the fleet actually costs priced #80 at "a 300 s budget" while
    `~/obsidian/autonomy/80-okf-conformance-check.md` declared `timeout_seconds: 600`
    and `/api/autonomy/tasks` answered 600 — a figure the 2026-09-09 fix itself
    records raising, in that task file's own activity log.

    The number is load-bearing in a way the section's snapshot table is not. The
    table's figures are measurements over a named window and the header says so; a
    budget is configuration the scheduler reads at dispatch time, so the same header
    quietly authorised a stale one. 300 s is also the number a reader would re-derive
    the deadline anchor's thresholds against, since 70% of 300 and 70% of 600 are
    different warnings.
    """
    assert _fleet_cost_budget_defects(_text()) == []


def test_the_fleet_cost_example_types_job80_script_cost_with_date_and_command():
    """Clause 2. The same bullet called `validate_okf.py` "a 2.4-second script", and
    the fresher witness #3448 cited for that being stale —
    `~/obsidian/skills/okf-conformance-check/SKILL.md`, "The script above is the
    entire deliverable … It takes ~2 seconds" — is itself eight-fold out: two runs on
    2026-11-03 took 20.35 s and 20.33 s.

    So the figure had to come from a measurement taken the day it was typed, with the
    command that takes it again, rather than from either file's prose. A cost quoted
    without its date and command is what let the skill's "~2 seconds" and the doc's
    "2.4-second" disagree for six weeks with nothing to arbitrate.
    """
    assert _fleet_cost_script_cost_defects(_text()) == []


def test_the_fleet_cost_example_reports_job80_durations_with_window_and_query():
    """Clause 3. The budget is one half of the example; that no run has come near it
    since the anchor landed is the other half, and it was prose.

    It is now a query, a store, a dated count and two aggregates. The date is not
    decoration: `WORKER_RUN_MAX_AGE_DAYS = 30` in
    `scripts/groundskeeper/retention-sweep.py` deletes `runs` rows, and the
    2026-09-30 run #3448 was filed against (`workers.db`, 29.56 s) had already been
    swept by the time this was restated — four weekly rows, mean 36.8 s and max 39.7 s
    as of 2026-11-03, spanning 2026-10-07 to 2026-10-28, against the 4 runs / mean
    35.5 s / max 39.7 s #3448 measured nine days earlier with the same query. The
    window moved the mean without the job changing, which is the whole reason
    #2805's rule for run counts applies to a duration too.
    """
    assert _fleet_cost_duration_defects(_text()) == []


def test_the_fleet_cost_rails_fire_on_a_seeded_copy_of_the_doc():
    """Clause 4. Each of the three defect finders above has to reject a doc edited
    back into the shape #3448 found, or the fix is a rail that stopped matching
    anything — the failure #2833 caught inside the guard rather than the prose.

    Each seed therefore asserts twice: that the perturbation took (a `replace` that
    matched nothing would otherwise "prove" a rail that had simply lost its subject),
    and that the matching finder reports it. The live text is asserted clean for the
    same pair, so a seed cannot pass by matching a defect the doc does not have.
    """
    text = _text()
    seeds = {
        "budget back to 300 s": (
            _fleet_cost_budget_defects,
            text.replace("600 s budget", "300 s budget")),
        "script cost back to 2.4 s": (
            _fleet_cost_script_cost_defects,
            text.replace("20.3 s measured", "2.4-second script measured")),
        "script cost with no date": (
            _fleet_cost_script_cost_defects,
            re.sub(r"measured on 20\d\d-\d\d-\d\d", "measured", text)),
        "script cost with no command": (
            _fleet_cost_script_cost_defects,
            text.replace("time .venvs/lloyd/bin/python scripts/vault/validate_okf.py",
                         "the timing command")),
        "durations with no query": (
            _fleet_cost_duration_defects,
            re.sub(r"select [^`]*? from runs[^`]*?limit 4", "the runs query", text)),
        "durations with no dated count": (
            _fleet_cost_duration_defects,
            re.sub(r"\b\d+ runs as of 20\d\d-\d\d-\d\d\b", "the runs", text)),
    }
    for name, (finder, seeded) in seeds.items():
        assert seeded != text, (
            f"the seed {name!r} perturbed nothing, so its assertion would prove only "
            "that the finder matches nothing at all")
        assert finder(seeded), (
            f"a doc with {name} passed the §What the fleet actually costs rail — the "
            "figure this round restated is unpinned, so it can rot again silently")
        assert not finder(text), (
            f"the live doc already trips the {name!r} seed's finder, so the seed's "
            "failure says nothing about the seed")


# ── #3408: a facts-tree size is a measurement, so each one carries its date ────
#
# `skills/retag-untagged-facts/SKILL.md` argued `cp -al` (Step 1) and the keep-7 prune
# (Step 4) out of the facts tree's file count, and quoted the count taken for its
# 2026-10-14 dry run as though it were a constant. The tree is derived output the
# nightly pipeline rewrites: it measured 44,227 `.md` files on 2026-10-26, and 46,109
# on 2026-11-03. The same stale figure sat in job #98's body, in §Canonicalize below,
# and in two docstrings in this suite. Nothing behavioural caught the drift and nothing
# behavioural could: the node that reads the skill's prose reads the keep-N out of it
# and never the tree size, and no code under `scripts/groundskeeper/` bounds
# `facts-snapshot-*` at all — the count is load-bearing purely as the stated reason
# keep-7 exists, so a stale one mis-sizes an argument without failing one run.
#
# These two rails grade the FORM of a size claim and are deliberately blind to which
# number is current. A tree-size figure has to sit in a sentence that also carries the
# date it was measured, and the sentences that price the bound have to carry the
# command that re-derives it. A later pass that re-runs the command and writes a
# bigger dated figure passes untouched; a pass that copies an old figure as though it
# were current, or that lets the doc report on the skill's prose again, does not.
# Widening this into a rail over tree-size counts in EVERY skill is a design ruling
# #3408 left owed; this pair covers the surfaces that rotted.

SKILL_SURFACE = "skills/retag-untagged-facts/SKILL.md"
JOB_SURFACE = f"autonomy/{_RETAG_JOB}"
DOC_SURFACE = "architecture/autonomy-jobs.md §Canonicalize"
CLAIMS_SURFACE = "tests/test_autonomy_jobs_doc_claims.py"
RETAG_TESTS_SURFACE = "tests/test_retag_untagged_facts.py"

#: The re-derivation command, exactly as prose has to spell it. One shell line rather
#: than "run find over the facts tree" because the defect was a figure nobody could
#: re-measure without guessing which root it came from.
RETAG_TREE_SIZE_COMMAND = ("cd ~/lloyd-data/_pipeline/vault-derived"
                           " && find facts -name '*.md' | wc -l")

#: A facts-tree size in the spelling these surfaces use: a thousands-grouped or
#: `k`-rounded count standing in front of `file`/`files`/`paths`, the `.md` qualifier
#: optional and possibly backticked. `831-file` and `830 files` are deliberately NOT
#: this shape: they count the records a retag rewrites, never the tree it snapshots,
#: and they have been quoted undated in these files for months without being a size.
_TREE_SIZE_FIGURE = re.compile(
    r"(?P<num>\d{1,3},\d{3}|\d{2,3}k)\s*-?\s*"
    r"(?:`{0,2}\*{0,2}\.?md\*{0,2}`{0,2}\s*)?(?P<unit>files?\b|paths\b)")

_ISO_MEASUREMENT_DATE = re.compile(r"\b20\d\d-\d\d-\d\d\b")

#: The 2026-10-14 dry run's reading. It survives in exactly one place — the skill's
#: `Measured 2026-10-14:` preamble, a true record of #2686's dry run, kept on purpose.
#: Anywhere else it is a count months past its date quoted as current, which is the
#: shape #3408 was filed on.
_DRY_RUN_TREE_SIZE = "40,411"

#: The skill steps whose prose prices a bound out of the tree's size. They need the
#: command and not merely a date, because they are the sentences keep-7 is weighed
#: against; the skill's other dated figures need only the date.
_SIZE_ARGUED_SKILL_STEPS = ("Step 1", "Step 4")

#: The four strings the ordering node reads out of job #98, in the order the runner has
#: to execute them. An edit that shuffled the file's own summary of the order would
#: silently re-time the repair against the #60 alarm it is meant to precede.
_JOB_ORDER_STRINGS = ("cp -al", "retag_untagged_facts.py --apply", "kg_hygiene.scan",
                      "keeping the newest 7")


def _vault_surfaces(texts: dict[str, str] | None = None) -> dict[str, str]:
    """The skill and job #98 as published — the two vault files #3408 corrected.

    Overridable so the seeded probes can hand the rails one mutated surface instead of
    only being told the live one is clean.
    """
    if texts is not None:
        return texts
    home = Path.home()
    return {
        SKILL_SURFACE: (home / "obsidian" / "skills" / _RETAG_SKILL).read_text(encoding="utf-8"),
        JOB_SURFACE: (home / "obsidian" / "autonomy" / _RETAG_JOB).read_text(encoding="utf-8"),
    }


def _repo_surfaces(texts: dict[str, str] | None = None) -> dict[str, str]:
    """The repo's half of the same figure: §Canonicalize and this suite's own prose.

    This file scans itself because #3408 found the stale count in two docstrings as
    well as in the vault, and a rail that stopped at the vault would leave those two
    free to rot on their own schedule.
    """
    if texts is not None:
        return texts
    return {
        DOC_SURFACE: _group_section(CANON_HEADER),
        CLAIMS_SURFACE: Path(__file__).read_text(encoding="utf-8"),
        RETAG_TESTS_SURFACE: (Path(__file__).parent / "test_retag_untagged_facts.py").read_text(
            encoding="utf-8"),
    }


def _prose_chunks(name: str, text: str) -> list[str]:
    """The readable units of one surface, at the grain a claim is actually made at.

    Markdown hard-wraps near 88 columns, so a figure and its date sit on different
    physical lines and only a joined sentence is a claim. A Python file is the other
    way round: flattening it into sentences would let a date in one assertion excuse a
    bare figure in another, so its docstrings and comments are taken line by line —
    and its CODE is left out entirely, because this file carries the seeds below, and a
    seed that spelled a stale figure into a string literal would otherwise be caught by
    the very rail that exists to catch a stale figure in prose.
    """
    if not name.startswith("tests/"):
        return [s for s in _SENT_SPLIT.split(_flat(text)) if s.strip()]
    import io
    import tokenize

    chunks: list[str] = []
    try:
        toks = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (SyntaxError, tokenize.TokenError):
        toks = []
    chunks.extend(t.string for t in toks if t.type == tokenize.COMMENT)
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return chunks
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            doc = ast.get_docstring(node, clean=False)
            if doc:
                chunks.extend(ln for ln in doc.splitlines() if ln.strip())
    return chunks


def _undated_tree_size_defects(texts: dict[str, str]) -> list[str]:
    """Each facts-tree size quoted with no measurement date beside it, as strings."""
    defects: list[str] = []
    for name, text in texts.items():
        grain = "line" if name.startswith("tests/") else "sentence"
        for chunk in _prose_chunks(name, text):
            for m in _TREE_SIZE_FIGURE.finditer(chunk):
                if not _ISO_MEASUREMENT_DATE.search(chunk):
                    defects.append(
                        f"{name} quotes a facts-tree size of {m.group(0)!r} with no "
                        f"measurement date in the same {grain}, so nothing tells a reader "
                        f"when it stopped being true: {chunk[:150]!r}")
                elif m.group("num") == _DRY_RUN_TREE_SIZE and "2026-10-14" not in chunk:
                    defects.append(
                        f"{name} quotes the 2026-10-14 dry run's reading {m.group(0)!r} "
                        "outside that reading — the stale figure #3408 was filed on, now "
                        f"standing where a current measurement belongs: {chunk[:150]!r}")
    return defects


def _unpriceable_size_argument_defects(texts: dict[str, str]) -> list[str]:
    """A dated size whose argument lost the command that re-derives it.

    Step-scoped for the skill — the two steps are the argument, and repeating a
    74-character shell line in every sentence that mentions a size would make the skill
    unreadable — and paragraph-scoped for a doc section, for the same reason: the
    command is too long to sit inside a hard-wrapped sentence. Only this half is loose;
    the date check above is per sentence, so a figure with no date is refused however
    near a command it happens to sit.
    """
    defects: list[str] = []
    skill = texts.get(SKILL_SURFACE)
    if skill is not None:
        steps = {f"Step {m.group(1)}": m.group(2) for m in re.finditer(
            r"(?ms)^## Step (\d)[^\n]*\n(.*?)(?=^## |\Z)", skill)}
        for step in _SIZE_ARGUED_SKILL_STEPS:
            body = steps.get(step)
            if body is None:
                defects.append(
                    f"{SKILL_SURFACE} lost its `## {step}` heading, so the sentence that "
                    "prices the bound this job performs is no longer there to price")
            elif RETAG_TREE_SIZE_COMMAND not in body:
                defects.append(
                    f"{SKILL_SURFACE} `## {step}` states the tree's size without the "
                    f"re-derivation command `{RETAG_TREE_SIZE_COMMAND}`, leaving the next "
                    "reader to guess which root the figure was taken from — which is how "
                    "the count ran 3,816 files stale between 2026-10-14 and 2026-10-26")
    for name, text in texts.items():
        if not name.endswith("§Canonicalize"):
            continue
        # Paragraph, not sentence: the 74-character command will not fit a
        # hard-wrapped sentence, and a paragraph is the unit the argument is
        # actually made at here. The date check above stays sentence-scoped, so
        # loosening this half does not let an undated figure through.
        for para in re.split(r"\n\s*\n", text):
            if _TREE_SIZE_FIGURE.search(para) and RETAG_TREE_SIZE_COMMAND not in para:
                defects.append(
                    f"{name} states a facts-tree size without `{RETAG_TREE_SIZE_COMMAND}`, "
                    "so the figure is dated but nobody can re-derive it: "
                    f"{_flat(para)[:170]!r}")
    return defects


def job_first_cp_al_stripped(job: str) -> str:
    """Job #98 with its FIRST `cp -al` renamed away.

    The order check reads the first occurrence of each step string, which is exactly
    what a reworded summary breaks: deleting the front-matter mention pushes `cp -al`
    down to the body, where it sits after the prune line, and the file then reads as
    though the runner pruned before it snapshotted.
    """
    return job.replace("cp -al", "hardlink-copy", 1)


def _retag_vault_size_defects(texts: dict[str, str] | None = None) -> list[str]:
    """How the retag skill and job #98 have let their tree size go stale."""
    texts = _vault_surfaces(texts)
    defects = (_undated_tree_size_defects(texts)
               + _unpriceable_size_argument_defects(texts))
    skill = texts[SKILL_SURFACE]
    if skill.count(_DRY_RUN_TREE_SIZE) != 1:
        defects.append(
            f"{SKILL_SURFACE} carries the {_DRY_RUN_TREE_SIZE} reading "
            f"{skill.count(_DRY_RUN_TREE_SIZE)} times; exactly one is allowed — the dated "
            "2026-10-14 dry-run record in the preamble. A retired count surviving "
            "anywhere else is the drift this item was filed on")
    if "Measured 2026-10-14" not in skill:
        defects.append(
            f"{SKILL_SURFACE} no longer labels its 2026-10-14 reading as one, so the "
            "surviving dry-run figure has become an undated claim instead of a record")
    if "**Keep exactly 7 snapshots**" not in skill:
        defects.append(
            f"{SKILL_SURFACE} lost the literal `**Keep exactly 7 snapshots**` phrase, "
            "which is the string "
            "test_the_runner_keeps_seven_snapshots_and_cannot_reach_the_store_or_a_quarantine "
            "reads the prune's bound out of — rewording it moves the bound off the rail")
    body = texts[JOB_SURFACE]
    missing = [s for s in _JOB_ORDER_STRINGS if s not in body]
    if missing:
        defects.append(
            f"{JOB_SURFACE} no longer states {missing} at all, and the node that reads the "
            "runner's order out of this file asserts each of them by exact string — a "
            "reworded summary silently un-pins the step order")
    else:
        order = [body.index(s) for s in _JOB_ORDER_STRINGS]
        if order != sorted(order):
            defects.append(
                f"{JOB_SURFACE} now summarises the runner's steps in the order "
                f"{[s for _, s in sorted(zip(order, _JOB_ORDER_STRINGS))]} and not "
                "snapshot → apply → scan → prune, which is the job's whole contract with "
                "the #60 alarm")
    return defects


def _retag_repo_size_defects(texts: dict[str, str] | None = None) -> list[str]:
    """How the repo's own prose has let the same tree size go stale."""
    texts = _repo_surfaces(texts)
    defects = (_undated_tree_size_defects(texts)
               + _unpriceable_size_argument_defects(texts))
    canon = texts[DOC_SURFACE]
    if _DRY_RUN_TREE_SIZE in canon:
        defects.append(
            f"§Canonicalize quotes {_DRY_RUN_TREE_SIZE} again, so the retired reading is "
            "back in the doc a reviewer reads for the current one")
    if "still quotes" in canon:
        defects.append(
            "§Canonicalize is reporting on what the skill says (`… still quotes …`) "
            "instead of on the tree. That sentence was written true and goes false the "
            "moment the skill is refreshed, and no test read it — #3409's exact shape, "
            "one section over")
    return defects


def test_no_facts_tree_size_survives_in_the_repo_surfaces_without_its_date():
    """Clause 5, and the half of the premise that sat inside this repo.

    #3408 found the stale 2026-10-14 count inside this checkout too. §Canonicalize
    carried a current figure with its date, and then spent the sentence after it
    reporting that the skill still quoted the old one — a claim about a live vault
    file, written by commit `ca3fef47`, which goes false in the same diff that fixes
    the skill and which no test read. So this rail refuses both halves: a size figure
    with no date, and a §Canonicalize sentence that reports on the skill's prose
    instead of on the tree.

    The seeds are the proof that this is a rail and not a photograph: each mutates one
    surface and has to come back with a defect. The prune's behaviour stays pinned by
    `test_the_runner_keeps_seven_snapshots_and_cannot_reach_the_store_or_a_quarantine`,
    which runs the prune for real; this node pins only how the size is stated.
    """
    assert _retag_repo_size_defects() == []

    surfaces = _repo_surfaces()
    retag_tests = surfaces[RETAG_TESTS_SURFACE]
    seeds = {
        "a tree size with every measurement date stripped": (
            DOC_SURFACE,
            re.sub(r"\b20\d\d-\d\d-\d\d\b", "a recent count", surfaces[DOC_SURFACE]),
            "with no measurement date"),
        "the bound argued with no re-derivation command": (
            DOC_SURFACE, surfaces[DOC_SURFACE].replace(RETAG_TREE_SIZE_COMMAND,
                                                       "the count command"),
            "states a facts-tree size without"),
        "the doc reporting the skill stale again": (
            # The anchor is only ever a place to INJECT the injected phrase — the finder's
            # rule for this seed is `"still quotes" in canon`, which reads nothing else. What
            # #4592 moved twice is this section's tense: with the sweep's store 31 landed the
            # section no longer calls the store unbounded in the present tense, so first
            # `is an unbounded store` and then `an unbounded store` matched zero characters and
            # the seed silently became a no-op — which is exactly what the
            # `mutated != surfaces[key]` guard below exists to catch. Anchored now on the Step 4
            # clause, which states what the job does rather than what a vault file says, so it
            # outlives a re-tense; a future reword that drops THIS phrase reddens the guard
            # rather than disarming the rail.
            DOC_SURFACE, surfaces[DOC_SURFACE].replace(
                "prunes what it creates",
                "prunes what it creates (the skill still quotes 40,411)"),
            "reporting on what the skill says"),
        "a docstring quoting a bare tree size": (
            RETAG_TESTS_SURFACE, retag_tests.replace(
                "46,109 `.md` files measured on 2026-11-03", "40,411 `.md` files"),
            "with no measurement date"),
    }
    for name, (key, mutated, expect) in seeds.items():
        assert mutated != surfaces[key], (
            f"the seed {name!r} perturbed nothing, so its defect list would prove only "
            "that the finder matches no text at all")
        defects = _retag_repo_size_defects({**surfaces, key: mutated})
        assert any(expect in d for d in defects), (
            f"a repo surface carrying {name!r} produced {[d[:100] for d in defects]}, in "
            f"which nothing names {expect!r} — the rail is not reading what this seed "
            "changed")
        assert not _retag_repo_size_defects(surfaces), (
            f"the live tree already trips the {name!r} seed's defect, so a failure here "
            "would say nothing about the seed")


@live_vault
def test_the_retag_skill_and_job_date_every_tree_size_they_quote():
    """Clauses 1, 2 and 4: the vault's half of the figure, judged as a form.

    Step 1 priced `cp -al` and Step 4 priced the prune out of a tree counted on
    2026-10-14, and by 2026-11-03 the tree measured 46,109 `.md` files against the
    prose's 40,411 — a 14% understatement of the number keep-7 exists because of, in
    the two sentences a reader weighs that bound against. The fix is not the bigger
    figure, which goes stale on the same clock; it is that every size figure names when
    it was measured and the two that price the bound name the command, so the next
    reader re-runs something instead of trusting a digit. Job #98's body carried the
    same retired count, and its step order is checked here too because the sentence
    #3408 corrected sits between the apply and the prune in that summary.

    `@live_vault` because `~/obsidian/skills/` and `~/obsidian/autonomy/` are trees a
    round does not control — the same reason the vault readers at the top of this file
    take the mark — so the gate deselects this node and the run named in the round
    report is the one that judges it. Clause 3's behaviour belongs to
    `test_the_runner_keeps_seven_snapshots_and_cannot_reach_the_store_or_a_quarantine`,
    which reads the keep-N out of this same prose and which this diff leaves untouched;
    the finder still refuses a skill that lost the literal phrase, so a reworded bound
    is caught here as well as there.
    """
    assert _retag_vault_size_defects() == []

    surfaces = _vault_surfaces()
    skill = surfaces[SKILL_SURFACE]
    head, step4_heading, step4 = skill.partition("## Step 4")
    seeds = {
        "a tree size with every measurement date stripped": (
            SKILL_SURFACE, re.sub(r"\b2026-\d\d-\d\d\b", "a recent date", skill),
            "with no measurement date"),
        "the retired 2026-10-14 reading quoted as current": (
            SKILL_SURFACE,
            skill.replace("44,227 `.md` files on", f"{_DRY_RUN_TREE_SIZE} `.md` files on", 1),
            "outside that reading"),
        "Step 4 priced with no re-derivation command": (
            SKILL_SURFACE,
            head + step4_heading + step4.replace(RETAG_TREE_SIZE_COMMAND, "the count command"),
            "`## Step 4` states the tree's size without"),
        "the keep-7 sentence reworded": (
            SKILL_SURFACE,
            skill.replace("**Keep exactly 7 snapshots**", "**Retain exactly 7 snapshots**"),
            "lost the literal `**Keep exactly 7 snapshots**`"),
        "job #98's steps summarised out of order": (
            JOB_SURFACE, job_first_cp_al_stripped(surfaces[JOB_SURFACE]),
            "summarises the runner's steps"),
    }
    for name, (key, mutated, expect) in seeds.items():
        assert mutated != surfaces[key], (
            f"the seed {name!r} perturbed nothing, so its defect list would prove only "
            "that the finder matches no text at all")
        defects = _retag_vault_size_defects({**surfaces, key: mutated})
        assert any(expect in d for d in defects), (
            f"a skill carrying {name!r} produced {[d[:100] for d in defects]}, in which "
            f"nothing names {expect!r} — the rail is not reading what this seed changed")
        assert not _retag_vault_size_defects(surfaces), (
            f"the live vault already trips the {name!r} seed's defect, so a failure here "
            "would say nothing about the seed")


#: #3895 — the rostering half, in one node.
#:
#: A live task file missing from the membership tables has been filed and closed one
#: id at a time since #2630: #2895, #3012, #3592 (#104), #3633 (#105), #3738 (#107),
#: #3746 (#108) and now #109, `behaviour-exhibit-daily`, whose task file reached
#: `~/obsidian/autonomy` on 2026-11-07 through an agent `Write` rather than the
#: `autonomy_write_task` route — the same bypass §The functions records for #108. Every
#: earlier round appended the two rows and left a derived value behind, so each left
#: this suite red somewhere else: the numbering note's ceiling, the present-tense
#: newest-job claim, a tier's count column, or the group heading a row joined. The
#: clauses are graded separately, so they are pinned separately here.
#:
#: No `@pytest.mark.live_vault` on purpose. The three nodes that reconcile the tables
#: against the live `~/obsidian/autonomy` directory carry that mark and the gate's
#: TESTS_MARK_EXPR deselects it, so without a node like this the gate would promote a
#: rostering that nothing in the promoted tree can prove — which is why #109's absence
#: was only ever caught by a nightly run.
_NEWEST_T = re.compile(r"#(\d+)[^.]*\bis the newest\b")


def _membership_id_lists() -> dict[str, list[str]]:
    """Each membership surface that names job ids, mapped to the ids it names.

    The two tables the clauses name, plus §Watch the machinery's own heading: the
    functions table's ids cell, the write-authority tier table's ids cells, and the
    group heading #109 joins. Surfaced as one map so a missing roster is reported as
    the surface that lacks it rather than as a count that does not add up.
    """
    text = _text()
    out: dict[str, list[str]] = {}
    m = re.search(r"^\| \[Watch the machinery\]\([^)]*\) \| ([^|]*) \|", text, re.M)
    assert m, "§The functions table has no Watch the machinery row to read ids from"
    out["functions ids cell"] = _ids(m.group(1))
    i = text.find("### Write authority")
    assert i >= 0, "the write-authority table is not in the document"
    section = text[i:text.find("\n## ", i)]
    tier_rows = list(re.finditer(r"^\| ([^|]+) \| ([^|]*) \| (\d+) \|$", section, re.M))
    assert tier_rows, "the write-authority table parsed no rows"
    out["write-authority tier table"] = [
        i for r in tier_rows for i in _ids(r.group(2))
    ]
    h = re.search(r"^## Watch the machinery: (.+)$", _text(), re.M)
    assert h, "§Watch the machinery has no heading to name its members"
    out["group heading"] = _ids(h.group(1))
    return out


def test_task_109_is_rostered_once_in_every_membership_surface():
    """Clause 1: #109 named once in each of the two tables and in its group's heading.

    Once, not merely present — a second spelling is the same drift in the other
    direction, and the section's own prose says a group's membership is spelled twice
    (its heading and its slug), so a row added to the table without the heading reads
    as a member the section does not know.
    """
    lists = _membership_id_lists()
    missing = [k for k, v in lists.items() if v.count("#109") != 1]
    assert not missing, (
        "#109's rostering is not exactly-once in: "
        + "; ".join(f"{k} names it {lists[k].count('#109')}x" for k in missing)
        + " — clause 1 wants once in the functions ids cell, once in one write-authority "
        "tier row, and once in the §Watch the machinery heading")


def test_task_114_is_rostered_once_in_every_membership_surface():
    """#4833 clause 1: #114 named once in each of the two tables and in its group's heading.

    The red this node pins is the one the gate's `tests` rung reproduced at base
    `fb205684` and again at `151529897`: the task file `114-tool-quality-weekly.md` reached
    the directory on 2026-12-03 with no row in either membership table, so
    `validate_tasks.py` printed `DOC_MEMBERSHIP` twice for it and
    `test_validate_tasks_emits_no_doc_membership_warning_for_any_id` went red for every round
    standing on that base. `app/routers/autonomy.py` and `agent_mcp/autonomy.py` call
    `jobs_membership.report_at_filing` when THEY create a file, so a task file that arrives
    through `automod_vault_land` passes neither and the tables only move when a round moves
    them. Once, not merely present: the group's membership is spelled twice, in its heading
    and in the functions row's ids cell, and a row added without the heading is a member the
    section does not know.
    """
    lists = _membership_id_lists()
    missing = [k for k, v in lists.items() if v.count("#114") != 1]
    assert not missing, (
        "#114's rostering is not exactly-once in: "
        + "; ".join(f"{k} names it {lists[k].count('#114')}x" for k in missing)
        + " — clause 1 wants once in the functions ids cell, once in one write-authority "
        "tier row, and once in the §Watch the machinery heading")


def test_task_117_is_rostered_once_in_every_membership_surface():
    """#4960 clause 4: #117 named once in each of the two tables and in its group's heading.

    #114's red, one task file later, and by the same mechanism: the vault round for #4948 landed
    `~/obsidian/autonomy/117-calibrate-record.md` at vault `c4c034f5c` at 05:15:16Z on
    2026-12-07 and the repo-side roster closed it 82 minutes later at `6063b6a72` (06:37:16Z).
    For those 82 minutes `architecture/autonomy-jobs.md` named `#117` zero times —
    `git show 6063b6a72^:architecture/autonomy-jobs.md | grep -c '#117'` prints 0 and the group
    heading still ended at #115 — while the board held the file, because `app/routers/autonomy.py`
    and `agent_mcp/autonomy.py` call `jobs_membership.report_at_filing` only when THEY create a
    file: a task file that arrives through `automod_vault_land` passes both, and only a round
    moves the tables. `validate_tasks.py`'s membership class asks whether every live task file is
    named by BOTH tables and prints one `DOC_MEMBERSHIP` line per table that lacks the id, so over
    that head both the functions row and the tier table flagged #117 and
    `test_validate_tasks_emits_no_doc_membership_warning_for_any_id` was red for every round
    standing on it — which is what `6063b6a72`'s own subject line records ("main was red at
    4359e770"). Its test-file half is `_WORDS`'s "twenty-two" and `WATCH_JOBS[117]` alone, so no
    node named #117 itself before this one.

    Once, not merely present, and in all three surfaces rather than two: a group's membership is
    spelled twice — its section heading, whose id list is also its GitHub anchor slug, and the
    functions row's ids cell — so a row added to a table without the heading is a member the
    section itself does not know, and admitting the id to the heading retires the old slug. That
    last half is graded by `test_the_functions_table_row_and_every_anchor_follow_the_group_heading`
    and `test_every_live_link_into_a_job_group_points_at_that_groups_current_slug`, not here.
    Neither needed an edit when `6063b6a72` appended #117 to the heading and so changed its slug,
    because each derives the slug from the heading it reads rather than spelling it.
    """
    lists = _membership_id_lists()
    missing = [k for k, v in lists.items() if v.count("#117") != 1]
    assert not missing, (
        "#117's rostering is not exactly-once in: "
        + "; ".join(f"{k} names it {lists[k].count('#117')}x" for k in missing)
        + " — clause 1 wants once in the functions ids cell, once in one write-authority "
        "tier row, and once in the §Watch the machinery heading")


def test_117s_watch_row_puts_each_probe_in_the_column_its_constant_names():
    """#4960 clause 1's column half: each of #117's four probes sits in ITS OWN cell.

    `test_each_watch_entry_states_its_schedule_its_reads_its_writes_and_a_prohibition` grades
    #117's row as ONE string — its assertions are `cells[1] == freq` for the cadence and
    `want in row` for the other three phrases. That catches a probe missing from the row; it
    cannot catch a probe present in the WRONG column, so a prohibition sentence relocated into
    the reads cell would stay green while the table stopped reading cell by cell. This round
    rewrote #117's row precisely so all four probes are the task file's own words, so the column
    claim that rewrite makes is pinned here instead of being left to the comment above
    `WATCH_JOBS`, which is prose and grades nothing.

    Six cells, in the order the table's own header spells them: id, Freq, what it does, reads,
    writes, prohibition. Containment, not equality — the writes cell legitimately names the
    calibration row and the launch log together, and the prohibition cell quotes the bound inside
    a longer sentence about the detached start.
    """
    cadence, reads, writes, prohibition = WATCH_JOBS[117]
    cells = [c.strip() for c in _watch_row("#117").strip().strip("|").split("|")]
    assert len(cells) == 6, (
        f"#117's §Watch row has {len(cells)} cells, not the six the table's header has, so no "
        "column is left to grade a probe against: " + " | ".join(c[:40] for c in cells))
    for label, want, idx in (("Freq", cadence, 1), ("reads", reads, 3),
                             ("writes", writes, 4), ("prohibition", prohibition, 5)):
        assert want in cells[idx], (
            f"#117's {label} probe {want!r} is not in the row's {label} cell — cell {idx} reads "
            f"{cells[idx][:110]!r}, and the phrase lives in cell "
            f"{[i for i, c in enumerate(cells) if want in c]}, so the row no longer reads cell by "
            "cell even though the row-wide node stays green")


#: The two nodes item #4833 names on its acceptance, as `(file, node)` — one for each
#: of its two red-at-filing clauses, so the node below asks pytest about the ids the
#: item itself names rather than about a copy of one of them.
_ITEM_4833_NODES = (
    ("tests/test_autonomy_jobs_doc_claims.py",
     "test_validate_tasks_emits_no_doc_membership_warning_for_any_id"),
    ("tests/test_skill_sibling_reachability.py",
     "test_the_folded_skill_keeps_every_pointered_section_reachable"),
)


def test_the_two_nodes_item_4833_names_pass_under_the_gate_s_selection():
    """#4833 clause 3: the green is a pass, not a mark, an xfail or a deletion.

    Clause 3 forbids four ways of reaching a green `tests` rung that fix nothing:
    `skip`, `xfail`, `live_vault`, and deleting the node. All four survive a reading of
    the doc and of the diff — a deselected node prints nothing — so this node asks the
    two questions pytest itself can answer, in a child process, the way
    `test_the_gate_s_mark_expression_selects_the_cadence_pin` and
    `test_architecture_coverage_doc_claims.py`'s selection node already do. Selection
    crosses a real process boundary: the gate shells out
    `pytest -m TESTS_MARK_EXPR` (`TESTS_MARK_EXPR` in `scripts/automod/gate.py`), read
    here rather than retyped, so this cannot drift from the shipped expression.

    Half one is collection: each named node is still in its file (the deletion half —
    a node can only be deselected if it exists, so existence is asked unfiltered) and
    still inside `-m TESTS_MARK_EXPR` (the mark half, since `live_vault` and
    `fault_injection` are exactly what that expression drops). The control beside it
    proves the expression was asked a question: in this file it drops 23 ids today, all
    of them `live_vault` reads of the live task directory;
    `tests/test_skill_sibling_reachability.py` has no quieted node today, so its
    selection is unopposed and only the membership assertion does work there.

    Half two is the verdict, and it is pytest's and not this run's reading of a
    substring: one child run of exactly those two node ids, exiting 0 with `2 passed`
    and no `skipped` or `xfail` anywhere in the output, which is what catches a
    `skip`/`xfail` that collection would happily keep. The child is given the two ids
    and no file glob, so it cannot recurse — this node is not one of the ids it runs.
    Measured on 2026-12-04 in a round worktree: the child's own run reported
    `2 passed in 2.17s` and this node as a whole took 6.7 s.

    Its falsifier is the one clause 3 is about, and half of it was run: overwriting
    `architecture/autonomy-jobs.md` with this round's base copy (`151529897`) and
    re-running this node reddens half two on
    `AssertionError: DOC_MEMBERSHIP still fires for ['#114']` — which is also item #4833's
    premise re-measured at base instead of carried from the triage note. The other three
    ways are each caught by one assertion above: re-mark either named node `live_vault` and
    the gated collection reddens, add `pytest.mark.skip` and the no-`skipped` claim
    reddens, delete either and the unfiltered collection reddens.
    """
    import sys

    from scripts.automod import gate as G

    def _collect(rel: str, *extra: str) -> set[str]:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "--collect-only", "-q", "--no-header",
             "-p", "no:cacheprovider", *extra, rel],
            cwd=ROOT, capture_output=True, text=True, timeout=600)
        assert proc.returncode == 0, (proc.stdout + proc.stderr)[-800:]
        return {ln.strip() for ln in proc.stdout.splitlines() if "::" in ln}

    for rel, name in _ITEM_4833_NODES:
        unfiltered = _collect(rel)
        assert any(name in n for n in unfiltered), (
            f"{rel}::{name} is not collected at all, so the node item #4833 named has "
            "been deleted rather than fixed — clause 3's fourth way")
        gated = _collect(rel, "-m", G.TESTS_MARK_EXPR)
        assert f"{rel}::{name}" in gated, (
            f"{rel}::{name} is dropped by the gate's own {G.TESTS_MARK_EXPR!r}, so it "
            "sits in the file and out of the run — clause 3's `live_vault` way")

    here = str(Path(__file__).resolve().relative_to(ROOT))
    assert len(_collect(here)) > len(_collect(here, "-m", G.TESTS_MARK_EXPR)), (
        f"`-m {G.TESTS_MARK_EXPR!r}` deselected nothing in this file, so the selection "
        "assertion above was never asked a question and would prove nothing")

    ran = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--no-header", "-p", "no:cacheprovider",
         "-m", G.TESTS_MARK_EXPR, *[f"{rel}::{name}" for rel, name in _ITEM_4833_NODES]],
        cwd=ROOT, capture_output=True, text=True, timeout=900)
    out = ran.stdout + ran.stderr
    assert ran.returncode == 0, (
        f"the two nodes item #4833 names do not pass under the gate's selection — "
        f"clause 3 wants a pass, not an exemption. Tail:\n{out[-1200:]}")
    low = out.lower()
    assert "skipped" not in low and "xfail" not in low, (
        f"a named node was quieted rather than fixed. Tail:\n{out[-1200:]}")
    assert "2 passed" in out, (
        f"pytest reported something other than two passing nodes. Tail:\n{out[-1200:]}")


def test_task_118_is_rostered_once_in_every_membership_surface():
    """#5150 clause 1: #118 named once in each of the two tables and in its group's heading.

    The red this node pins is the one the gate's `tests` rung reproduced at base `77f0dd2f4` and
    again at `b08127ad4`, two rounds later than #117's: the vault round for #5144 landed
    `~/obsidian/skills/guardrail-shrink-watch-daily-record/SKILL.md` at vault `8894e3420`
    (18:48:26Z) and armed `118-guardrail-shrink-watch-daily-record.md` to `status: up_next` at
    `3c20ec17d` (19:28:27Z) on 2026-12-12, and neither route calls
    `jobs_membership.report_at_filing` — the only two callers in the tree are
    `app/routers/autonomy.py:323` and `agent_mcp/autonomy.py:410`, each reached only when THAT
    surface creates the file — so over that base `validate_tasks.py` printed one
    `DOC_MEMBERSHIP` line per table that lacked the id, and
    `test_validate_tasks_emits_no_doc_membership_warning_for_any_id` was red for every round
    standing on it. The same shape §Watch's own arrival paragraphs record for #117 and #114: the
    vault route stays silent, and the repair lands later, in the round the red tests open.

    Once, not merely present, and in all three surfaces rather than two: a group's membership is
    spelled twice — its section heading, whose id list is also its GitHub anchor slug, and the
    functions row's ids cell — so a row added to a table without the heading is a member the
    section itself does not know. The slug half is graded by
    `test_the_live_anchors_into_the_group_carry_the_newest_member`, not here, and it needed no
    edit when this round appended #118 to the heading and so changed its slug, because that node
    derives the slug from the heading it reads rather than spelling it.
    """
    lists = _membership_id_lists()
    missing = [k for k, v in lists.items() if v.count("#118") != 1]
    assert not missing, (
        "#118's rostering is not exactly-once in: "
        + "; ".join(f"{k} names it {lists[k].count('#118')}x" for k in missing)
        + " — clause 1 wants once in the functions ids cell, once in one write-authority "
        "tier row, and once in the §Watch the machinery heading")


def test_118s_watch_row_puts_each_probe_in_the_column_its_constant_names():
    """#5150 clause 1's column half: each of #118's four probes sits in ITS OWN cell.

    `test_each_watch_entry_states_its_schedule_its_reads_its_writes_and_a_prohibition` grades a
    watch row as ONE string — `cells[1] == freq` for the cadence and `want in row` for the other
    three phrases — so it catches a probe missing from the row and cannot catch a probe present
    in the WRONG column. That matters more for this row than for most: its reads cell and its
    writes cell both speak of the same script and the same journal, so a swap of the two cells
    would leave every row-wide assertion green while the table stopped reading cell by cell — the
    exact failure #117's column node was written for, on the row that arrived next.

    Six cells, in the order the table's own header spells them: id, Freq, what it does, reads,
    writes, prohibition. Containment, not equality — the reads cell legitimately names the gate's
    own rounds directory, the ledger's three monthly archives and the printing command together,
    and the prohibition cell quotes the journal-integrity bound inside a longer sentence about
    what the exit code means.
    """
    cadence, reads, writes, prohibition = WATCH_JOBS[118]
    cells = [c.strip() for c in _watch_row("#118").strip().strip("|").split("|")]
    assert len(cells) == 6, (
        f"#118's §Watch row has {len(cells)} cells, not the six the table's header has, so no "
        "column is left to grade a probe against: " + " | ".join(c[:40] for c in cells))
    for label, want, idx in (("Freq", cadence, 1), ("reads", reads, 3),
                             ("writes", writes, 4), ("prohibition", prohibition, 5)):
        assert want in cells[idx], (
            f"#118's {label} probe {want!r} is not in the row's {label} cell — cell {idx} reads "
            f"{cells[idx][:110]!r}, and the phrase lives in cell "
            f"{[i for i, c in enumerate(cells) if want in c]}, so the row no longer reads cell by "
            "cell even though the row-wide node stays green")


def test_task_119_is_rostered_once_in_every_membership_surface():
    """#5235 clause 1: #119 named once in each of the two tables and in its group's heading.

    The red this node pins is the one the gate's `tests` rung reproduced at base `65c4558d5`:
    vault commit `829b065ff` (2026-12-15T23:50:27Z) landed
    `~/obsidian/skills/prediction-ledger-weekly/SKILL.md` and armed
    `~/obsidian/autonomy/119-prediction-ledger-weekly.md` in the SAME commit, and neither route
    calls `jobs_membership.report_at_filing` — the only two callers in the tree are
    `app/routers/autonomy.py` and `agent_mcp/autonomy.py`, each reached only when THAT surface
    creates the file — so over that base `validate_tasks.py` printed one `DOC_MEMBERSHIP` line
    per table that lacked the id, and `test_validate_tasks_emits_no_doc_membership_warning_for_any_id`
    was red for every round standing on it. The same shape §Watch's own arrival paragraphs
    record for #118, #117 and #114: the vault route stays silent, and the repair lands later,
    in the round the red tests open.

    Once, not merely present, and in all three surfaces rather than two — the property #5150
    pinned for #118, re-armed one task file later. The slug half is graded by
    `test_the_live_anchors_into_the_group_carry_the_newest_member`, not here, and it needed no
    edit when this round appended #119 to the heading and so changed its slug, because that node
    derives the slug from the heading it reads rather than spelling it.
    """
    lists = _membership_id_lists()
    missing = [k for k, v in lists.items() if v.count("#119") != 1]
    assert not missing, (
        "#119's rostering is not exactly-once in: "
        + "; ".join(f"{k} names it {lists[k].count('#119')}x" for k in missing)
        + " — clause 1 wants once in the functions ids cell, once in one write-authority "
        "tier row, and once in the §Watch the machinery heading")


def test_119s_watch_row_puts_each_probe_in_the_column_its_constant_names():
    """#5235 clause 1's column half: each of #119's four probes sits in ITS OWN cell.

    `test_each_watch_entry_states_its_schedule_its_reads_its_writes_and_a_prohibition` grades a
    watch row as ONE string for three of its four phrases, so it catches a probe missing from
    the row and cannot catch a probe present in the WRONG column. That matters for this row as
    it mattered for #118's: its reads cell and its writes cell both speak of the same publisher
    — the script path in one, the rows file that lands beside the autoresearch ledger in the
    other — so a swap of the two cells would leave every row-wide assertion green while the
    table stopped reading cell by cell.
    """
    cadence, reads, writes, prohibition = WATCH_JOBS[119]
    cells = [c.strip() for c in _watch_row("#119").strip().strip("|").split("|")]
    assert len(cells) == 6, (
        f"#119's §Watch row has {len(cells)} cells, not the six the table's header has, so no "
        "column is left to grade a probe against: " + " | ".join(c[:40] for c in cells))
    for label, want, idx in (("Freq", cadence, 1), ("reads", reads, 3),
                             ("writes", writes, 4), ("prohibition", prohibition, 5)):
        assert want in cells[idx], (
            f"#119's {label} probe {want!r} is not in the row's {label} cell — cell {idx} reads "
            f"{cells[idx][:110]!r}, and the phrase lives in cell "
            f"{[i for i, c in enumerate(cells) if want in c]}, so the row no longer reads cell by "
            "cell even though the row-wide node stays green")


#: The two nodes item #5150 names on its acceptance, as `(file, node)`. Its first is the same
#: `DOC_MEMBERSHIP` node #4833 named, one task file later and reached the same way — the
#: `skill_name:` target of `~/obsidian/autonomy/118-guardrail-shrink-watch-daily-record.md`
#: arrived through `automod_vault_land`, which never calls `jobs_membership.report_at_filing` —
#: so naming it again is not a duplicate of #4833's clause but the same rail one round on. Its
#: second is the §Watch strict-run node, the only gate-visible place where `DOC_MEMBERSHIP` and
#: `DOC_SKILL_CENSUS` are both compared against `TOLERATED_LIVE_CODES` and only the first is
#: forgiven, which is why a hand-typed `skill_name` census figure can go red under the gate while
#: a missing roster cannot. Neither file named a node of its own before this pair.
_ITEM_5150_NODES = (
    ("tests/test_autonomy_jobs_doc_claims.py",
     "test_validate_tasks_emits_no_doc_membership_warning_for_any_id"),
    ("tests/test_autonomy_task_membership_at_filing.py",
     "test_the_strict_run_over_the_live_tree_is_quiet_apart_from_membership"),
)


def test_the_two_nodes_item_5150_names_pass_under_the_gate_s_selection():
    """#5150 clause 4: the green is a pass, not a mark, an xfail or a deletion.

    Clause 4 forbids the same four ways #4833's clause 3 did — `skip`, `xfail`, a fresh
    `live_vault` or `fault_injection` mark, and deleting the node — and all four survive a reading
    of the doc and of the diff, because a deselected node prints nothing. So this node asks the
    two questions pytest answers, in a child process, over the ids the item itself names:
    selection crosses a real process boundary, the gate's own `TESTS_MARK_EXPR`
    (`scripts/automod/gate.py`) read here rather than retyped, so the claim cannot drift from the
    shipped expression.

    Half one is collection: each named node is still in its file — existence is asked unfiltered,
    because a node can only be deselected if it exists — and still inside `-m TESTS_MARK_EXPR`.
    The control beside it proves the expression was asked a question. Measured 2026-12-12 that
    expression drops 23 ids from `tests/test_autonomy_jobs_doc_claims.py` and none from
    `tests/test_autonomy_task_membership_at_filing.py` — every `live_vault` read of the live task
    directory in these two files sits in the first — so the control is the sum over the two files
    rather than a per-file claim, and it says so instead of asserting a per-file drop that the
    second file does not have.

    Half two is the verdict, and it is pytest's and not this run's reading of a substring: one
    child run of exactly those two node ids, exiting 0 with `2 passed` and no `skipped` or
    `xfail` anywhere in its output, which is what catches a `skip`/`xfail` that collection would
    happily keep. The child is given the two ids and no file glob, so it cannot recurse — this
    node is not one of the ids it runs.

    Its falsifier is the one clause 4 is about, and it was run at this round's commit with only
    `architecture/autonomy-jobs.md` reverted to the base copy: the child's first node exits 1 on
    `DOC_MEMBERSHIP still fires for ['#118']`, and its second on the extra `DOC_SKILL_CENSUS`
    code §Watch's strict run prints for the same page — the message naming the 59/59 the page
    hand-typed against the 60/60 the board re-derives.
    """
    import sys

    from scripts.automod import gate as G

    def _collect(rel: str, *extra: str) -> set[str]:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "--collect-only", "-q", "--no-header",
             "-p", "no:cacheprovider", *extra, rel],
            cwd=ROOT, capture_output=True, text=True, timeout=600)
        assert proc.returncode == 0, (proc.stdout + proc.stderr)[-800:]
        return {ln.strip() for ln in proc.stdout.splitlines() if "::" in ln}

    total_unfiltered = total_gated = 0
    for rel, name in _ITEM_5150_NODES:
        unfiltered = _collect(rel)
        assert any(name in n for n in unfiltered), (
            f"{rel}::{name} is not collected at all, so the node item #5150 named has "
            "been deleted rather than fixed — clause 4's fourth way")
        gated = _collect(rel, "-m", G.TESTS_MARK_EXPR)
        assert f"{rel}::{name}" in gated, (
            f"{rel}::{name} is dropped by the gate's own {G.TESTS_MARK_EXPR!r}, so it "
            "sits in the file and out of the run — clause 4's `live_vault` way")
        total_unfiltered += len(unfiltered)
        total_gated += len(gated)
    assert total_unfiltered > total_gated, (
        f"`-m {G.TESTS_MARK_EXPR!r}` deselected nothing across the two files ("
        f"{total_gated} of {total_unfiltered} ids kept), so the selection assertion above was "
        "never asked a question and would prove nothing")

    ran = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--no-header", "-p", "no:cacheprovider",
         "-m", G.TESTS_MARK_EXPR, *[f"{rel}::{name}" for rel, name in _ITEM_5150_NODES]],
        cwd=ROOT, capture_output=True, text=True, timeout=900)
    out = ran.stdout + ran.stderr
    assert ran.returncode == 0, (
        f"the two nodes item #5150 names do not pass under the gate's selection — "
        f"clause 4 wants a pass, not an exemption. Tail:\n{out[-1200:]}")
    low = out.lower()
    assert "skipped" not in low and "xfail" not in low, (
        f"a named node was quieted rather than fixed. Tail:\n{out[-1200:]}")
    assert "2 passed" in out, (
        f"pytest reported something other than two passing nodes. Tail:\n{out[-1200:]}")


def test_the_live_anchors_into_the_group_carry_the_newest_member():
    """Clause 1's anchor half: every live link to the group ends on its newest id.

    The slug is generated from the heading by GitHub's rule, so a heading that gains
    #109 while the two live links keep the old slug sends a reader to a target that
    does not exist — the failure #604's whole test family exists to catch, and the one
    a row-append commits without touching.
    """
    text = _text()
    heading = re.search(r"^## Watch the machinery: (.+)$", text, re.M).group(1)
    want = "#watch-the-machinery" + "".join(
        f"-{t}" for t in re.findall(r"#(\d+)", heading))
    links = re.findall(r"\]\(#watch-the-machinery[-0-9]*\)", _live_prose())
    assert links, "no live link into §Watch the machinery to check"
    stale = [lnk for lnk in links if lnk != f"]({want})"]
    assert not stale, (
        f"the live links {stale} do not match the heading's slug {want!r}, so the "
        "rostering moved the group and left its readers behind")


def test_every_membership_table_still_names_its_ids_exactly_once_and_counts_agree():
    """Clauses 3, 4 and 5 together, over the two tables rather than one row.

    The general form, so the next id to arrive is caught by the same node instead of
    by a #109-shaped one: no id appears twice within a surface, every tier row's typed
    count equals the ids listed beside it, the numbering note's ceiling reaches the
    highest id the tables name while still saying `or beyond`, and no live present-tense
    sentence calls a superseded id the newest.
    """
    lists = _membership_id_lists()
    dupes = {k: sorted({i for i in v if v.count(i) > 1}) for k, v in lists.items()
             if len(v) != len(set(v))}
    assert not dupes, f"ids spelled twice inside one membership surface: {dupes}"

    text = _text()
    i = text.find("### Write authority")
    counts = {r.group(1).strip(): (len(_ids(r.group(2))), r.group(3))
              for r in re.finditer(r"^\| ([^|]+) \| ([^|]*) \| (\d+) \|$",
                                   text[i:text.find("\n## ", i)], re.M)}
    wrong = {k: v for k, v in counts.items() if v[0] != _num(v[1])}
    assert not wrong, f"tier rows whose count column disagrees with their ids: {wrong}"

    listed = {i for v in lists.values() for i in v}
    highest = max(_num(i.lstrip("#")) for i in listed)
    note = _numbering_note()
    ceiling = re.search(r"ids run (\d+) through (\d+) or beyond", note)
    assert ceiling, f"the numbering note lost its range: {note[:120]!r}"
    assert _num(ceiling.group(2)) >= highest, (
        f"the numbering note tops out at {ceiling.group(2)} while the membership tables "
        f"list #{highest}")
    assert "or beyond" in note, "the numbering note dropped the `or beyond` clause"

    stale = [mm.group(0)[:70] for mm in _NEWEST_T.finditer(_live_prose())
             if int(mm.group(1)) != highest]
    assert not stale, (
        f"{len(stale)} live present-tense sentence(s) call a superseded id the newest; "
        f"the highest id the membership tables name is #{highest}")


def test_validate_tasks_emits_no_doc_membership_warning_for_any_id():
    """Clause 2: the checker's own report over the live board is clean of the class.

    Run against `~/obsidian/autonomy` — the directory `validate_tasks.py` reads, and the
    reason this class is only ever caught by a nightly. When that directory is not on
    the box (a CI checkout with no vault), the node skips with the reason rather than
    passing on an empty board: a green here must always mean files were counted.
    """
    import subprocess
    import sys

    from app.data_root import vault_root  # validate_tasks.py: DEFAULT_DIR = vault_root() / "autonomy"

    board = vault_root() / "autonomy"
    if not board.is_dir():
        pytest.skip(f"{board} is not on this box, so the board cannot be read")
    proc = subprocess.run(
        [sys.executable, "scripts/autonomy/validate_tasks.py"],
        cwd=ROOT, capture_output=True, text=True, timeout=180)
    out = proc.stdout + proc.stderr
    m = re.search(r"Scanned (\d+) task files? in (\S+)", out)
    assert m, f"the report is unreadable:\n{out[-800:]}"
    scanned, named_dir = int(m.group(1)), m.group(2)
    assert scanned > 0, "the checker scanned no task file, so it proved nothing"
    assert Path(named_dir) == board, f"the checker read {named_dir}, not the live board {board}"
    fleet = sorted(f.name for f in board.iterdir()
                   if f.suffix == ".md" and re.match(r"\d+-", f.name))
    assert scanned == len(fleet), (
        f"the checker reported {scanned} of the {len(fleet)} id-prefixed task files on the "
        f"board (the rest, like {sorted(f.name for f in board.iterdir() if f.suffix == '.md')[:1]},"
        " are not task files), so a task went uncounted and its membership unchecked")
    assert proc.returncode == 0 or "structural warning" not in out, (
        f"the checker exited {proc.returncode} over the live board:\n{out[-800:]}")
    offenders = sorted({ln.split(":")[0].strip() for ln in out.splitlines()
                        if "DOC_MEMBERSHIP" in ln})
    assert not offenders, (
        f"DOC_MEMBERSHIP still fires for {offenders} — a live task file is not named in "
        "both membership tables")


# ── #3906: Step 3b reads the per-kind split off the payload, it does not derive one ──

#: The shape of the derivation #3906 refuses: a SQL statement that joins the run history to
#: the queue, or reads the history table at all, to recompute a per-kind rate. `runs` is the
#: history and `queue` is the live pile; reaching across them is what a reader does who has
#: not noticed that `/api/workers/health` already publishes the partition. Kept narrow on
#: purpose — Step 3's own `SELECT ... FROM queue` (a different table, for rows that have not
#: run yet) must not trip it.
KIND_SPLIT_JOIN_RE = re.compile(r"\bJOIN\s+(?:runs|queue)\b|\bFROM\s+runs\b", re.I)


def test_step_3b_prints_the_per_kind_split_by_reading_the_field_the_api_publishes():
    """The watchdog gets the halves from the endpoint, or it does not get them at all.

    #3526 shipped `by_kind` in the health payload and left the three readers alone, so
    Step 3b — the step that already prints a source's blended `fail_rate` — was where a
    multi-kind source's split was both needed and absent: `youtube-digest` carries video and
    paper rows, and one rate for both says nothing about which half failed. The skill half is
    checked across the boundary for the standing reason `board_presence.py` gives: a vault
    edit moves this node's target with no deploy and no gate, so an unasserted skill is a
    doc that can be wrong forever.

    Three things, because the clause has three parts: the step names the field and the three
    figures it carries, it obtains them from the payload (`.health.by_kind` inside a `curl`
    of the health route), and it does not recompute them from `runs` — a hand-written
    statement disagrees silently whenever the window is clamped, and the payload reports that
    clamp while a join cannot see it.
    """
    step = _skill_step(_queue_skill(), "Step 3b")

    assert "by_kind" in step, (
        f"{QUEUE_SKILL_REL} Step 3b no longer reads `by_kind`, so a source whose runs carry "
        "two kinds prints one blended rate and the half that failed stays invisible")
    for figure in ("total", "failed", "fail_rate"):
        assert f"`{figure}`" in step, (
            f"Step 3b no longer names the per-kind `{figure}` it is written to print")
    assert "`__none__`" in step, (
        "Step 3b no longer names `__none__`, the key the endpoint files a run with no kind "
        "under; a reader who never learns it counts that population as missing rows")

    assert "/api/workers/health" in step, (
        "Step 3b's per-kind read is no longer shown as a call to the route that publishes "
        "the block, so the next reader has no cue that the field is already on the wire")
    assert ".health.by_kind" in step, (
        "Step 3b does not read the split as a FIELD (`.health.by_kind`); naming the key in "
        "prose while obtaining it some other way is the gap #3526's owed entry named")

    assert not KIND_SPLIT_JOIN_RE.search(step), (
        f"{QUEUE_SKILL_REL} Step 3b is deriving the split from the run history again "
        f"({KIND_SPLIT_JOIN_RE.findall(step)}). The endpoint's own figures are measured over "
        "the window it clamps and reports as `window_clamped_to_hours`; a join written here "
        "cannot see that clamp, so it returns different numbers under the same label.")
    assert "`window_clamped_to_hours`" in step, (
        "the reason a derived split disagrees is no longer stated in the step that forbids "
        "deriving one, which is the sentence that stops the next reader re-adding the join")


# ── contract 5 (#3979) — a read-back the doc asserts is one the code performs ─────
#
# At base §Watch the machinery justified #109's report-only row with "its artifact is
# read back by #100's index exactly the way #91's scan artifact is", and the module named
# no such arm. The whole suite was green over that sentence, so these five nodes read the
# index module rather than the doc's memory of it.

#: #100 is the index's own id: in a sentence about what a read-back moves it names the
#: reader, never a row, so it comes off before an id set is compared with the arm set.
INDEX_JOB_ID = "#100"

#: The only non-test file allowed to name #91's prevalence series — the script that
#: appends it. Checked against the tracked tree below, not against this comment.
PREVALENCE_WRITER = "scripts/thinking_fidelity_scan.py"
PREVALENCE_SERIES_TOKEN = "thinking-fidelity-prevalence"

#: The filing test's own words, first written in this paragraph for #92 #93 #94 #99 #103.
ACT_ON_PHRASE = "job or a person will act on"

READ_BACK_RE = re.compile(r"read[\s-]back|reads?\s+it\s+back|read\s+back", re.I)
MOVING_RE = re.compile(r"\bmov(?:e|es|ed|ing)\b|\bwould place\b", re.I)


def _index_arm_job_ids() -> set[str]:
    """The jobs whose artefact `scripts/eval_instrument_index.py` reads back.

    Derived from the module's own `INSTRUMENTS` tuple: an arm's `scheduled_by` names the
    task file of the job that produces the artefact that arm scores, so the ids in those
    fields are exactly the jobs with an index read-back. At base that is `#82 #86 #97
    #101 #109` — the other arms carry `scheduled_by=None` because their artefacts
    come from `app/tool_quality.py` and `scripts/funnel_census.py` rather than from a row
    of §Watch the machinery; `scripts/uptake_probe.py` was the third such writer until
    #4656 retired the arm that read its tables. #91 is in
    none of them, and never was: `git log -S fidelity -- scripts/eval_instrument_index.py`
    returns no commit. (#4169 retired the arm that scored `scorecard.jsonl`, which was one
    of the `scheduled_by=None` four, so this set is derived from the tuple rather than
    counted from prose.) Reading the set instead of typing a ban is what lets a real #91 arm
    in future make the doc's claim admissible rather than red a node nobody can satisfy.
    """
    import sys

    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from scripts import eval_instrument_index as eii

    out = set()
    for arm in eii.INSTRUMENTS:
        m = re.search(r"autonomy/(\d+)-", arm.scheduled_by or "")
        if m:
            out.add(f"#{m.group(1)}")
    assert out, (
        "no arm of eval_instrument_index.INSTRUMENTS names a task file, so every job "
        "read-back claim in the doc is now unfounded and these nodes have no set to "
        "grade them against")
    return out


def _id_order(ids) -> str:
    """`{"#82", "#109"}` as `#82 #109`, so a failure message reads like the doc's own list."""
    return " ".join(sorted(ids, key=lambda tok: int(tok.lstrip("#"))))


def _watch_tier_paragraph() -> str:
    """The paragraph that splits §Watch the machinery's members into the two tiers.

    Scoped the way `_parked_job_section()` scopes §#68: a phrase checked "in the tier
    paragraph" must not be satisfiable by the same words somewhere else in the file.

    The locator spells no count, and not for style. It read `**Five of the sixteen are`,
    then `**Five of the seventeen are` — a sentence whose number the roster moves every
    time the group gains a member — so a membership round that touched neither the bound
    nor the five would have had `start` come back -1 and every sentence-scoped probe below
    read the whole tail of the document instead of one paragraph. #4727's rostering of #112
    is exactly such a round. The `are not report-only` tail is what makes the phrase unique;
    the count is the thing that changes, so the locator stops quoting it.
    """
    text = _text()
    start = text.find("**Five of the")
    assert start >= 0, "the paragraph naming the unattended-writer five is not in the document"
    assert "are not report-only" in text[start:start + 80], (
        "`**Five of the` opens something other than the tier paragraph, so the "
        "sentence-scoped probes below would be reading the wrong paragraph")
    return text[start:].split("\n\n", 1)[0]


def _tier_paragraph_sentences() -> list[str]:
    """The tier paragraph as sentences, hard wraps collapsed."""
    return [s.strip() for s in _SENT_SPLIT.split(_flat(_watch_tier_paragraph())) if s.strip()]


def _tracked_py_files_naming(token: str) -> list[str]:
    """Tracked `.py` paths whose bytes contain `token`, read from the checkout itself.

    `git ls-files` rather than `rglob`, so the ignored venv roots under the checkout are
    never crawled and an untracked scratch file cannot lend a claim support.
    """
    listing = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "-z", "--", "*.py"],
        capture_output=True, check=True).stdout.decode()
    files = [f for f in listing.split("\0") if f]
    assert files, f"`git ls-files -- '*.py'` returned nothing under {ROOT}"
    hits = []
    for rel in files:
        try:
            body = (ROOT / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if token in body:
            hits.append(rel)
    return hits


def test_no_sentence_asserts_an_index_read_back_the_module_does_not_define():
    """Clause 1: the doc's read-back claims agree with the arm set the module defines.

    Three checks, one per surface the false claim sat on. The literal
    `#91's scan artifact` appears nowhere in the file — that is the acceptance check's
    `grep -n` as an assertion. #109's own table row cites no other job and no read-back at
    all, which is the half a sentence-level scan cannot see because `_live_sentences()`
    drops table rows. And every live sentence that says #100's index reads something back
    may name only ids the module schedules: at base that set is `#82 #86 #97 #101 #109`,
    so the restored sentence would red this node on `#91`, while an arm actually added to
    the module turns the same sentence green.
    """
    text = _text()
    assert "#91's scan artifact" not in text, (
        "`grep -n \"#91's scan artifact\" architecture/autonomy-jobs.md` is non-empty "
        "again. eval_instrument_index.py has never defined a thinking-fidelity arm, so "
        "the sentence is false wherever it stands — in #109's row, in the tier paragraph, "
        "or in a §Review log entry")

    rows = [ln for ln in text.splitlines() if ln.startswith("| #109 |")]
    assert len(rows) == 1, f"#109 should have exactly one row in its group's table, found {len(rows)}"
    assert "#91" not in rows[0], (
        "#109's row has started resting on #91 again; the two rows are placed by what each "
        "of them files, not by a read-back one of them shares")
    assert not READ_BACK_RE.search(rows[0]), (
        "#109's row is justified by a read-back again. The row's Writes cell may state "
        "that the index scores the arm — it does — but the placement argument belongs in "
        "the tier paragraph, where the filing test is the one actually applied")

    arms = _index_arm_job_ids()
    offenders = []
    for s in _live_sentences():
        if INDEX_JOB_ID in s and READ_BACK_RE.search(s):
            strays = set(_ids(s)) - {INDEX_JOB_ID} - arms
            if strays:
                offenders.append((sorted(strays), s[:140]))
    assert not offenders, (
        f"{len(offenders)} live sentence(s) have #100's index reading back a job the "
        f"module does not schedule: {offenders}. The arms and their `scheduled_by` task "
        f"files are the only read-backs that exist, and they cover "
        f"{_id_order(arms)}")


def test_109_s_report_only_row_is_placed_by_the_filing_test_not_by_an_arm():
    """Clause 2: #109 sits in the report-only row because it files nothing to act on.

    The paragraph already had the test — "Those are files another job or a person will act
    on, so the five sit in the unattended-writer tier" — so the fix reuses those words for
    #109 rather than inventing a criterion, and states outright that the index arm neither
    earns nor denies a tier. Both halves are pinned: the placement sentence carries the
    filing phrase and the vault-or-queue bound, and a second sentence says the arm is not
    the reason. `ACT_ON_PHRASE` appearing twice in one paragraph is the mechanical form of
    "the same test the paragraph already uses".
    """
    sentences = _tier_paragraph_sentences()
    para = _flat(_watch_tier_paragraph())

    placed = [s for s in sentences if "#109" in s and ACT_ON_PHRASE in s and "queue" in s]
    assert placed, (
        f"#109's placement is no longer argued from {ACT_ON_PHRASE!r} together with the "
        "vault-and-queue bound. That is the test the paragraph applies to #92 #93 #94 #99 "
        "#103, and a tier argued from any other property is the drift #3979 was filed on")
    assert para.count(ACT_ON_PHRASE) >= 2, (
        f"{ACT_ON_PHRASE!r} occurs {para.count(ACT_ON_PHRASE)}x in the tier paragraph, so "
        "the #92-#103 sentence and the #109 sentence are no longer using one test; two "
        "criteria for one tier is how the row split stopped meaning anything")

    earned = [s for s in sentences if "earns a tier" in s and "denies" in s]
    assert earned, (
        "the paragraph no longer says that having an artefact the index scores neither "
        "earns nor denies a tier. Without that sentence a reader who finds the "
        "behaviour_exhibit arm in the module has a reason to move the row")
    assert any("index" in s.lower() for s in earned), (
        "the neither-earns-nor-denies sentence no longer names the index, so it reads as a "
        "general remark about tiers instead of the answer to the arm argument")


def test_the_watch_tier_paragraph_spells_the_split_the_two_tables_count():
    """#4727 clause 5: the numbers the tier paragraph spells are the tables' own split.

    `_watch_tier_paragraph()` used to find its paragraph by quoting it — first
    `**Five of the sixteen are`, then `**Five of the seventeen are` — so those numbers
    were pinned only by sitting inside the find string. #4727 made the locator quote no
    count, because a rostering round moves it and a `-1` from `str.find` would have sent
    every sentence-scoped probe below reading the whole tail of the document instead of
    one paragraph. That leaves the arithmetic asserted nowhere unless this node asserts
    it, so each number below is derived from the membership tables and the group heading
    and none is typed here.

    Three claims, one per number the paragraph spells:

      * `**Five of the eighteen are not report-only` — the first word is the §Watch ids
        the unattended-writer tier row names, the second is the group's own size;
      * `the report-only thirteen` — the §Watch ids the report-only tier row names;
      * `5 + 13 is the eighteen the heading counts` — the two tiers summed against the
        heading, which is the doc's own way of saying the split is exhaustive.
    """
    text = _text()
    headings = [ln for ln in text.splitlines() if ln.startswith(WATCH_HEADING)]
    assert len(headings) == 1, (
        f"{WATCH_HEADING!r} opens {len(headings)} headings; the group whose tier split "
        "this node grades is no longer locatable by its own heading")
    watch = _ids(headings[0])
    tiers = _tiers_from(text)
    unattended = [j for j in watch if j in tiers[DURABLE_TIER]]
    report_only = [j for j in watch if j in tiers["Reports only"]]
    assert len(unattended) + len(report_only) == len(watch), (
        f"§Watch holds {len(watch)} ids but its two tiers name {len(unattended)} + "
        f"{len(report_only)}: the paragraph's sum cannot be checked against a split that "
        "leaves members outside both rows")

    flat = _flat(_watch_tier_paragraph())
    bound = re.search(r"\*\*(\w+) of the ([\w-]+) are not report-only", flat, re.I)
    assert bound, (
        "no sentence opens the paragraph with `**<count> of the <count> are not "
        f"report-only`, so the bound the tables count is unstated: {flat[:90]!r}")
    assert _num(bound.group(1)) == len(unattended), (
        f"the paragraph bounds the group at {bound.group(1)} unattended writers while the "
        f"unattended-writer tier row names {len(unattended)} §Watch members "
        f"{_id_order(unattended)}")
    assert _num(bound.group(2)) == len(watch), (
        f"the paragraph says the group is {bound.group(2)} strong while "
        f"{WATCH_HEADING.strip()} lists {len(watch)} ids")

    report_word = re.search(r"the report-only ([\w-]+)", flat, re.I)
    assert report_word, "the paragraph no longer names the report-only count as a word"
    assert _num(report_word.group(1)) == len(report_only), (
        f"the paragraph calls them `the report-only {report_word.group(1)}` while the "
        f"report-only tier row names {len(report_only)} §Watch members "
        f"{_id_order(report_only)}")

    totalled = re.search(r"(\w+) \+ (\w+) is the ([\w-]+) the heading counts", flat, re.I)
    assert totalled, (
        "the paragraph no longer states the sum against the heading, which is the "
        "sentence that made an exhaustive split checkable by a reader as well as by a node")
    assert (_num(totalled.group(1)), _num(totalled.group(2)), _num(totalled.group(3))) \
        == (len(unattended), len(report_only), len(watch)), (
        f"the paragraph's `{totalled.group(0)}` disagrees with the tables: "
        f"{len(unattended)} unattended + {len(report_only)} report-only of {len(watch)} "
        "heading members")


# ── #5158 — the §Watch membership sentences OUTSIDE that paragraph ───────────

#: Every spelled membership statement of §Watch the machinery, each with the expected set for
#: each number-word its pattern captures. The four set names are the keys of
#: `_watch_membership_sizes`: `heading` is the ids on the group's own heading line,
#: `report_only` that set ∩ the write-authority tier table's Reports-only row (the sentence at
#: `:1908` counts it, and `_tiers_from` reads the row rather than anyone typing 18), `leaders`
#: the ids the floor sentence names after its colon, and `rest` the heading minus those.
#:
#: The three sentences are named by a fragment of their own wording, not by a line number,
#: because the doc reflows: at base the rotted ones sat at `:1908` and `:2050`, and the
#: paragraph above is read by the node this one extends. Sentences are keyed on their own
#: patterns for the reason `_MEASURE_COUNTS` states — §Watch spells many counts that are not
#: its membership ("not scattered through the six groups above", "Six readings follow … five
#: jobs", "All five rows are `state=completed`") and a blanket sweep is unsatisfiable.
#: Each entry's third field is the expected set for EVERY capture group of its pattern, in
#: capture order — so a pattern that captures the numerator as well as the denominator declares
#: two, and the reader of this table never has to guess which group is which. It used to be one
#: subset name per entry plus an `i > 1` branch in the loop below that tried to infer it, and
#: because every pattern here has one group but the floor sentence's, that inference was dead
#: code on three of the four entries and wrong in its own way on the fourth.
_WATCH_MEMBERSHIP_COUNTS = (
    ("the section's opening sentence, which states the group's size to a reader arriving "
     "at it", r"\b[Tt]hese ([\w-]+) ask a different question", ("heading",)),
    ("the tier paragraph's tail, which counts the report-only set",
     r"none of the ([\w-]+) files anything in the vault or the queue", ("report_only",)),
    ("the floor sentence: its own numerator, then the group it takes those members from",
     r"\b([\w-]+) of these ([\w-]+) are the reason", ("leaders", "heading")),
    ("the floor sentence's remainder: the members left once the two are named",
     r"the other ([\w-]+) are trusted at all", ("rest",)),
)


#: Where each expected set comes from, in the words a reader needs when a finding names it.
#: The number in a finding is worthless without its provenance: `18` from the tier row and `18`
#: from the heading are different claims about the doc, and the whole point of deriving both is
#: that they are derived differently.
_WATCH_SUBSET_WHERE = {
    "heading": "the id list on the `## Watch the machinery:` heading line",
    "report_only": "the Reports-only row of the write-authority tier table, restricted to those ids",
    "leaders": "the ids the floor sentence itself names after its colon",
    "rest": "those ids minus the ones the floor sentence names",
}


def _watch_floor_leaders(flat: str) -> int:
    """How many ids the floor sentence names after its colon — its own numerator.

    Read from the sentence rather than typed, because the sentence is the thing that makes
    the claim: `Two of these …` is only true if two ids follow, and the day a third auditor
    joins the pair the number in the prose is what has to move.
    """
    m = re.search(r"[\w-]+ of these [\w-]+ are the reason the other [\w-]+ are trusted "
                  r"at all: (.+?)\. ", flat)
    assert m, (
        "the floor sentence no longer names the ids it counts after its colon, so neither "
        "its `Two` nor its `other twenty-one` can be derived: "
        f"{flat[flat.find('of these are the reason') - 40:][:160]!r}")
    named = {f"#{n}" for n in re.findall(r"#(\d+)", m.group(1))}
    assert named, f"the floor sentence names no job id in {m.group(1)[:120]!r}"
    return len(named)


def _watch_membership_sizes(text: str) -> dict[str, int]:
    """Every set size a membership sentence may count, derived from the doc and the tables."""
    headings = [ln for ln in text.splitlines() if ln.startswith(WATCH_HEADING)]
    assert len(headings) == 1, (
        f"{WATCH_HEADING!r} opens {len(headings)} headings; the group whose membership "
        "counts this node grades is no longer locatable by its own heading")
    watch = _ids(headings[0])
    tiers = _tiers_from(text)
    report_only = [j for j in watch if j in tiers["Reports only"]]
    flat = _flat(re.split(r"\n## ", text.split("## Watch the machinery", 1)[1], 1)[0])
    leaders = _watch_floor_leaders(flat)
    return {"heading": len(watch), "report_only": len(report_only),
            "rest": len(watch) - leaders, "leaders": leaders}


def _watch_membership_flat() -> str:
    """The whole §Watch section flattened, so a wrapped sentence matches whole."""
    return _flat(_watch_section())


def _watch_membership_findings(text: str) -> list[str]:
    """Every disagreement between a §Watch membership sentence and the heading/tables.

    Returns findings instead of asserting so the seeded leg can ask the same question of a
    doctored copy of the doc without rebuilding the module.
    """
    flat = _flat(re.split(r"\n## ", text.split("## Watch the machinery", 1)[1], 1)[0]) \
        if "## Watch the machinery" in text else None
    assert flat is not None, (
        "architecture/autonomy-jobs.md has no §Watch the machinery section, so the "
        "membership sentences this node reads have no home")
    sizes = _watch_membership_sizes(text)
    out: list[str] = []
    for label, pattern, subsets in _WATCH_MEMBERSHIP_COUNTS:
        m = re.search(pattern, flat, re.I)
        if not m:
            out.append(f"{label}: no sentence matches /{pattern}/ — the membership "
                       "statement moved or was dropped, and nothing pins the group's size "
                       "in that place any more")
            continue
        # `strict=True`, not a zip that quietly stops short: a pattern and a subset list that
        # have stopped agreeing on how many numbers the sentence holds would otherwise leave
        # the last number-word of that sentence unchecked while every assertion stayed green.
        for subset, tok in zip(subsets, m.groups(), strict=True):
            want, got = sizes[subset], _num(tok)
            if got != want:
                out.append(f"{label}: `{m.group(0)}` says {tok} = {got} where {want} is what "
                           f"{_WATCH_SUBSET_WHERE[subset]} holds")
    return out


def test_every_watch_membership_count_agrees_with_the_heading():
    """#5158 clause 1+2: §Watch's spelled membership counts follow its heading.

    §Measure's counts have been pinned since #3569 by a node that reads every
    "<M> of the <N>"-shaped statement in that section against `_measure_heading()`.
    §Watch had no equivalent, and two of its spelled counts had silently kept the roster
    from before #112/#113/#115/#116/#117/#118 arrived: `none of the seventeen files
    anything in the vault or the queue` three lines under a paragraph that had just said
    the report-only set is eighteen out of twenty-three, and `Two of these twenty are the
    reason the other eighteen are trusted at all` about a twenty-three-strong group. Both
    were corrected at `848437fb4`; the reason they could rot is what this node closes.

    Every number here is derived. The denominator of each sentence is the count of ids on
    `WATCH_HEADING`, read from the doc; the numerator of the report-only sentence is the
    size of that set ∩ the Reports-only row of the write-authority tier table, via
    `_tiers_from`; and the numerator of the floor sentence is how many ids that same
    sentence goes on to name. So the event #4727's locator was de-counted to survive — a
    rostering round adding a member — moves the expected value with the heading and needs
    no number retyped here, which is what the clause asks for.

    Clause 2 is the negative half, and it is why these are four keyed patterns holding five
    number-words rather than a sweep of the section: §Watch legitimately spells counts that are
    not its membership, and the seeded leg seeds two of them (`six groups above`,
    `Six readings … five jobs`) to prove the node does not read them.
    """
    findings = _watch_membership_findings(_text())
    assert findings == [], "\n".join(findings)


def test_a_rostered_twenty_fifth_member_moves_the_expected_counts_not_the_test():
    """Clause 1's derivation proof: widen the group in the DOC and the expectation moves.

    "All derived so a member added to the group passes with no number retyped in the test" is a
    claim about where the numbers come from, and a node that is green on a 24-strong group is
    evidence for it only if the alternative was measured. So #120 — the next id not yet
    rostered — is seeded into a copy of the doc twice over. First on the heading alone, where
    the node must redden on exactly the three sentences whose expected set the new id joins —
    intro 25, floor denominator 25, floor remainder 23 — and must NOT redden on the report-only
    tail, because #120 is not in the Reports-only tier row and that sentence counts the
    intersection, not the heading. That asymmetry is the proof the two sets are derived
    separately rather than one count reused. (#119 arrived exactly this way on 2026-12-15: this
    node ran red on the sim's own assumptions first and was re-cut with the rostering, which is
    the re-cut path its sibling names.)

    Then the same id is added to the tier row as well, which moves the tail's expectation to 20
    and leaves the node red on a prose tail that still says nineteen. With all four doc numbers
    rewritten — and nothing in this file touched — the node goes green. Nothing here needed a
    number edited in the test, which is the difference between a derivation and a sample that
    happens to agree today. `_tiers_from` drops the table's count column (its own docstring), so
    the row's trailing `29` is left standing and irrelevant to this reading.
    """
    text = DOC.read_text()
    heading = next(ln for ln in text.splitlines() if ln.startswith(WATCH_HEADING))

    def one(source: str, old: str, new: str, where: str) -> str:
        assert source.count(old) == 1, f"{where}: seed matched {source.count(old)} times: {old[:40]!r}"
        return source.replace(old, new, 1)

    grown = text.replace(heading, heading + " #120", 1)
    assert grown != text and grown.count("#120") == 1, "the heading seed did not land"
    sizes = _watch_membership_sizes(grown)
    assert sizes == {"heading": 25, "report_only": 19, "rest": 23, "leaders": 2}, (
        f"rostering #120 onto the heading alone moved the derived sets to {sizes}; the tail's "
        "set must not move, because the new id is in no tier row")
    stale = _watch_membership_findings(grown)
    assert len(stale) == 3, (
        f"a 25-strong heading reddened {len(stale)} sentences, expected 3 (intro, floor "
        f"denominator, floor remainder) and none else: {stale}")
    assert all(re.search(r"\b(25|23)\b", f) for f in stale), (
        f"a finding does not name the derived count it measured: {stale}")

    grown_prose = one(grown, "These twenty-four ask a different question",
                      "These twenty-five ask a different question", "intro")
    grown_prose = one(grown_prose,
                      "Two of these twenty-four are the reason the other twenty-two",
                      "Two of these twenty-five are the reason the other twenty-three", "floor")
    assert not _watch_membership_findings(grown_prose), (
        "a heading-grown group whose prose was updated in step still reddens the node, so the "
        "expectation is not derived from the heading after all: "
        f"{_watch_membership_findings(grown_prose)}")

    tiered = one(grown_prose, "#117 · #118 · #119 | 29 |", "#117 · #118 · #119 · #120 | 29 |",
                 "the Reports-only tier row")
    assert _watch_membership_sizes(tiered)["report_only"] == 20, (
        "adding #120 to the Reports-only row did not move the report-only set, so the tail "
        "sentence is not counting the tier intersection this node derives")
    assert len(_watch_membership_findings(tiered)) == 1, (
        "the tail sentence still said nineteen against a twenty-strong report-only set, so "
        "exactly one finding was due")
    tiered = one(tiered, "none of the nineteen files anything",
                 "none of the twenty files anything", "the tail sentence")
    assert not _watch_membership_findings(tiered), (
        "the fourth rewritten number did not satisfy the node: "
        f"{_watch_membership_findings(tiered)}")


_WATCH_CENSUS_TOOLS = frozenset({"Write", "Edit"})


def _watch_objective_checks_census(cache: dict | None = None) -> set[str]:
    """The §Watch ids whose own task file binds `Write` and `Edit` as `tool_not_called`.

    The derivation clause 3 asks for, with no fixture: for every id on the group heading,
    resolve its task file the way the scheduler does — `_find_task_file` at
    `app/autonomy.py:172`, the first name in `AUTONOMY_DIR` that starts with `<id>-` — then
    read `acceptance.objective_checks` out of that file, and keep the id when an entry of type
    `tool_not_called` lists BOTH tools. That is the same test the provenance node applies to
    #112, #114, #115 and #118, run over the whole group instead of four rows; the tools can
    arrive under one `value:` key or a `values:` list and both shapes are read, because the
    fleet uses both.

    `cache`, when given, collects every id whose file was read, so a caller can tell "a member
    has no task file" from "its file declares no block": the second is the census's complement
    and the doc's exception list, the first is drift in the heading itself.
    """
    import yaml

    task_dir = Path.home() / "obsidian" / "autonomy"
    carriers: set[str] = set()
    for line in _text().splitlines():
        if not line.startswith(WATCH_HEADING):
            continue
        for job in _ids(line):
            n = job.lstrip("#")
            hits = sorted(task_dir.glob(f"{n}-*.md"))
            assert hits, (
                f"{job} is on the §Watch heading but {task_dir} holds no {n}-*.md, so "
                "the census cannot be derived for that member")
            fm = yaml.safe_load(hits[0].read_text(encoding="utf-8").split("---", 2)[1])
            if cache is not None:
                cache[job] = fm
            # The union over the file's `tool_not_called` entries, not one entry: the fleet
            # writes the two tools as two entries (`#118`: `value: Edit`, then `value: Write`)
            # and some write one list, so the bound is the file's, not a single check's.
            bound = {str(v) for check in ((fm.get("acceptance") or {}).get("objective_checks")
                                          or []) if isinstance(check, dict)
                     and check.get("type") == "tool_not_called"
                     for v in ([check["value"]] if check.get("value")
                               else (check.get("values") or [])) if v}
            if _WATCH_CENSUS_TOOLS <= bound:
                carriers.add(job)
    assert carriers, (
        "no §Watch task file declares a Write/Edit `tool_not_called` block, so the census "
        "has nothing to count and the doc's sentence cannot be checked")
    return carriers


def test_seeding_a_drifted_watch_count_reddens_the_node_that_owns_it():
    """#5158 clause 5, seeded: each rotted number reddens the pin, naming both numbers.

    `test_growing_one_exemption_list_reddens_the_rail`'s convention: mutate the source, ask the
    same derived question, and require the complaint to name the drifted word AND the measured
    value — a finding that says only "wrong" cannot be acted on without re-deriving the number
    by hand, which is the work the pin exists to remove. So each seed carries the words its
    finding must contain: the doc's own drifted spelling, and the figure the derivation measured.

    The three membership seeds are the exact drifts that shipped silently at `c38969e1fdfe`,
    which triage re-seeded into a copy of the doc and watched the module stay green (258 passed,
    the only failure the deliberate `**Five of the twenty-four` control). The two non-membership
    seeds are clause 2's negative leg: they must produce NO finding, which is what keeps this a
    membership pin rather than a sweep of the section. The census's own seeds are in
    `test_seeding_a_drifted_census_count_reddens_the_census_node`, which needs the live task
    files and therefore carries the marker; nothing here touches the vault.
    """
    text = DOC.read_text()

    def sub1(old: str, new: str) -> str:
        assert text.count(old) == 1, f"seed matched {text.count(old)} times: {old[:40]!r}"
        return text.replace(old, new)

    drifted = (
        ("the report-only tail, rotted to the pre-#117 group size",
         sub1("none of the nineteen files anything", "none of the seventeen files anything"),
         ("seventeen", "19")),
        ("the floor sentence, rotted at both numbers",
         sub1("Two of these twenty-four are the reason the other twenty-two",
              "Two of these twenty are the reason the other eighteen"),
         ("twenty ", "24", "eighteen", "22")),
        ("the section intro, rotted to the pre-#118 size",
         sub1("These twenty-four ask a different question",
              "These twenty-two ask a different question"),
         ("twenty-two", "24")),
    )
    for label, seeded, needles in drifted:
        fired = _watch_membership_findings(seeded)
        assert fired, (
            f"the drift in {label} produced no finding, which is the #5158 premise: the "
            "sentence sits where no node reads it")
        joined = "; ".join(fired)
        missing = [n for n in needles if n not in joined]
        assert not missing, (
            f"the finding for {label} does not name {missing} — it has to carry both the "
            f"doc's drifted word and the derived figure it disagrees with: {joined[:300]!r}")

    # Clause 2's negative leg: §Watch spells counts that are not its membership, and a node
    # that reddens on those would be a node a rostering round cannot survive.
    for label, seeded in (
        ("the six groups above", sub1("scattered through the six groups",
                                      "scattered through the nine groups")),
        ("six readings, five jobs", sub1("Six readings follow from that — five jobs",
                                         "Nine readings follow from that — eight jobs")),
    ):
        assert not _watch_membership_findings(seeded), (
            f"retyping {label} reddened the membership pin, so the node reads the section's "
            "prose and not its membership sentences")

    assert not _watch_membership_findings(text), (
        "the unseeded doc does not pass its own pin, so every seeded result above is noise")


@live_vault
def test_seeding_a_drifted_census_count_reddens_the_census_node():
    """#5158 clause 5's census leg: the two census drifts redden the census pin, naming both.

    Same convention as the membership seeds, split into its own node for one reason: the derived
    side of a census seed is the task files (carriers are re-derived from them), so this node reads `~/obsidian/autonomy/` through
    `_watch_objective_checks_census` and carries `@live_vault` like every other reader of that
    tree in this file, including `test_the_watch_objective_checks_census_matches_the_task_files`
    whose claim it seeds. Keeping the two nodes apart is what lets the three doc-only membership
    seeds run under the gate's `-m "not live_vault and not fault_injection"` while these two wait
    for the vault-marked run — the same run the item names as owed for the census node itself, so
    the leg and the node it grades are verified on the same pass and neither pretends the gate
    saw it.

    The seeds are the two triage measured as silent: a numerator one short and an exception list
    one id short, which together returned 259 passed / 0 failed on the seeded copy.
    """
    text = DOC.read_text()
    read: dict = {}
    carriers = _watch_objective_checks_census(read)
    watch = _ids(next(ln for ln in text.splitlines() if ln.startswith(WATCH_HEADING)))
    non_carriers = {j for j in watch if j not in carriers}
    assert len(non_carriers) == 6, (
        f"the derived complement is {sorted(non_carriers)}, not the six the doc names; the "
        "exception-list seed below assumes a six-id list to shorten by one")

    def sub1(old: str, new: str) -> str:
        assert text.count(old) == 1, f"seed matched {text.count(old)} times: {old[:40]!r}"
        return text.replace(old, new)

    for label, seeded, needles in (
        ("the census numerator, one carrier short",
         sub1("Eighteen of the twenty-four carry an `acceptance.objective_checks`",
              "Seventeen of the twenty-four carry an `acceptance.objective_checks`"),
         ("Seventeen", str(len(carriers)))),
        ("the exception list, one id short",
         sub1("#91, #92, #102, #105, #116 and #117 carry no such block",
              "#91, #92, #102, #105 and #116 carry no such block"),
         ("#117", "file-only")),
    ):
        fired = _watch_census_findings(seeded, watch, carriers)
        assert fired, (
            f"the drift in {label} produced no finding, which is the #5158 premise: the "
            "census is re-derivable and nothing re-derives it")
        joined = "; ".join(fired)
        missing = [n for n in needles if n not in joined]
        assert not missing, (
            f"the finding for {label} does not name {missing} — it has to carry both the doc's "
            f"drifted statement and the derived value: {joined[:300]!r}")

    assert not _watch_census_findings(text, watch, carriers), (
        "the unseeded doc fails its own census pin, so the seeded results above are noise")


_SPELLED_NUMBER = re.compile(
    r"\b(one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|"
    r"fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|"
    r"eighty|ninety)(?:-(one|two|three|four|five|six|seven|eight|nine))?\b", re.I)


#: The cardinal words the English language supplies for a count under a hundred, as three lists
#: of spelling rules rather than as a copy of `_WORDS`. The distinction is the whole point:
#: SM_20261213_004559's first attempt at this check scanned the doc with a pattern whose grammar
#: was already a subset of the composed table, so the review rung found a node that "cannot fail
#: for any input" — a table checked against a grammar cut from the same cloth agrees by
#: construction. The yardstick here is the language, which is wider than any table this file has
#: held and does not change when the table does.
_WORDS_ONES = ("one", "two", "three", "four", "five", "six", "seven", "eight", "nine")
_WORDS_TEENS = ("ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen",
                "seventeen", "eighteen", "nineteen")
_WORDS_TENS = ("twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety")


def _cardinal_words_to_ninety_nine() -> list[str]:
    """Every English cardinal word for a count under a hundred, hyphenated the way the doc writes."""
    return [*_WORDS_ONES, *_WORDS_TEENS, *_WORDS_TENS,
            *(f"{tens}-{unit}" for tens in _WORDS_TENS for unit in _WORDS_ONES)]


def _unread_number_words(table: "dict[str, int]", words) -> list[tuple[str, str]]:
    """Each word in `words` that `table` cannot read, as `(word, why)` pairs.

    Every read goes through the real `_num`, because the incident this covers *is* `_num`
    raising: the review rung refused the first version of this node partly for asserting
    against a hand-built dict's `__missing__` protocol, which is Python's behaviour, not this
    file's. A gap proved through a stand-in is a gap proved about the stdlib.
    """
    out: list[tuple[str, str]] = []
    for word in words:
        try:
            got = _num(word, table)
        except KeyError:
            out.append((word, "raises KeyError: the table holds no such word"))
            continue
        if not isinstance(got, int) or got <= 0:
            out.append((word, f"resolves to {got!r}, which is not a positive count"))
    return out


def test_every_spelled_number_word_in_the_doc_resolves_through_words():
    """#5158 clause 4: no count the doc spells can reach a word `_num` cannot read.

    `_WORDS` was hand-listed and jumped from `twenty-three` to `thirty`, so `twenty-four` —
    the count the day §Watch the machinery gains a 24th member, the exact event #4727's
    docstring says its locator was de-counted to survive — raised `KeyError: 'twenty-four'`
    inside `_num` instead of reporting a verdict. Measured at `848437fb4` by seeding
    `**Five of the twenty-four` into a copy of the doc: the one failure in the module was that
    KeyError, from a node that was trying to say the count had moved.

    Two input sets, because they fail for different reasons. The doc's own spelled words are the
    clause's object and the cheaper half: a word appearing in prose that the table lacks reddens
    this naming it. The generated 1..99 enumeration is the half that keeps the node alive: the
    doc today spells twenty distinct cardinal words — every one of them between `one` and
    `twenty-three`, plus `thirty` — and all twenty are already inside the enumeration, so a scan
    of the doc alone can only ever test the table against a sample of itself. The enumeration is what the composition loop below `_WORDS_LISTED` is *for* —
    99 words, all of which must resolve — and `test_the_words_leg_fires_on_the_table_that_shipped_red`
    shows the leg by which that assertion fails.
    """
    assert len(_cardinal_words_to_ninety_nine()) == 99, (
        "the enumeration is 99 words because that is every cardinal under a hundred; a different "
        "count means one of the three spelling lists lost an entry, and the check below would be "
        "quietly measuring a narrower language than its name claims")

    doc_words = {m.group(0).lower() for m in _SPELLED_NUMBER.finditer(DOC.read_text())}
    assert doc_words, (
        "the scan read no spelled number-word out of architecture/autonomy-jobs.md at all, so "
        "the doc half of this check is reading an empty set and proving nothing")

    gap = _unread_number_words(_WORDS, sorted(doc_words | set(_cardinal_words_to_ninety_nine())))
    assert not gap, (
        "these spelled counts cannot be read by `_num`, so the first node that reaches one dies "
        "by KeyError instead of failing: "
        + "; ".join(f"`{w}` {why}" for w, why in gap)
        + " — the table is `_WORDS_LISTED` plus the decade-composition loop under it, and this is "
          "how a hand-listed table goes stale.")


def test_the_words_leg_fires_on_the_table_that_shipped_red():
    """#5158 clause 4's failure leg: the check catches the table as it shipped.

    The review rung's finding on SM_20261213_004559 was that the node above could not fail for
    any input, so this node supplies the input: `_WORDS_LISTED`, the pre-#5158 table byte for
    byte (`git show 848437fb4:tests/test_autonomy_jobs_doc_claims.py`), pushed through the same
    `_unread_number_words` the node runs. It is not a synthetic hole — it is the hole, and
    `twenty-four` is the word triage measured raising inside `_num`.

    The assertion is therefore *inverted*: a non-empty gap here is the proof. If the listed
    table ever grows until it reads every cardinal itself, the composition loop stops doing any
    work, this seed stops demonstrating anything, and the node says so rather than passing on a
    seed that can no longer fall through.
    """
    gap = dict(_unread_number_words(_WORDS_LISTED, _cardinal_words_to_ninety_nine()))
    assert gap, (
        "_WORDS_LISTED reads every cardinal under a hundred, so it is no longer a table with a "
        "hole in it and this seed proves nothing: either delete this node, or keep the listed "
        "table as narrow as the roster that was actually hand-listed — the composition loop "
        "above is what makes the live table wide, and it is the thing being tested")
    assert "twenty-four" in gap, (
        f"the shipped table's gap does not contain `twenty-four`, the word triage measured as "
        f"`KeyError: 'twenty-four'` at 848437fb4; the seed is no longer that table: "
        f"{sorted(gap)[:6]}")
    assert not _unread_number_words(_WORDS, _cardinal_words_to_ninety_nine()), (
        "the seeded table fails and the live one does not, which is the fix; if the live table "
        "now fails too, the composition loop stopped covering the enumeration")


def _watch_census_findings(text: str, watch: list[str], carriers: set[str]) -> list[str]:
    """Findings for the census sentence, over a text that may be a seeded copy.

    Returns rather than asserts, for the same reason `_watch_membership_findings` does: the
    seeded leg has to ask this question of wording that is not in the file. `watch` and
    `carriers` are always the derived ones, so a seeded doc can only ever disagree with them.
    """
    flat = _flat(re.split(r"\n## ", text.split("## Watch the machinery", 1)[1], 1)[0])
    out: list[str] = []
    non_carriers = {j for j in watch if j not in carriers}
    stated = re.search(r"(\w+) of the ([\w-]+) carry an `acceptance\.objective_checks` "
                       r"block naming `Write`", flat, re.I)
    if stated is None:
        out.append("the census sentence is no longer in the form this node reads")
    else:
        want = len(carriers)
        if _num(stated.group(2)) != len(watch):
            out.append(f"the census sentence counts the group as {stated.group(2)} while the "
                       f"heading lists {len(watch)} ids")
        if _num(stated.group(1)) != want:
            out.append(f"the census sentence says {stated.group(1)} carry the block while "
                       f"re-deriving it from {len(watch)} task files gives {want} "
                       f"{_id_order(sorted(carriers, key=lambda j: int(j[1:])))}")
    named_re = re.search(r"((?:#\d+[,;]?\s*(?:and\s+)?)+) carry no such block", flat)
    if named_re is None:
        out.append("the census names no exception ids before `carry no such block`")
    else:
        named = {f"#{n}" for n in re.findall(r"#(\d+)", named_re.group(1))}
        if named != non_carriers:
            out.append(f"the doc's exception list is "
                       f"{_id_order(sorted(named, key=lambda j: int(j[1:])))} while the "
                       f"derived complement is "
                       f"{_id_order(sorted(non_carriers, key=lambda j: int(j[1:])))} "
                       f"(doc-only: {_id_order(sorted(named - non_carriers))}, file-only: "
                       f"{_id_order(sorted(non_carriers - named))})")
    return out


@pytest.mark.live_vault
def test_the_watch_objective_checks_census_matches_the_task_files():
    """#5158 clause 3: the `tool_not_called` census is what the task files say it is.

    §Watch claims ":1885 Seventeen of the twenty-three carry an
    `acceptance.objective_checks` block naming `Write` and `Edit`" and then names the six
    that do not. Both halves were unpinned: seeding the numerator one short and dropping
    one id from the exception list left the whole module green, which is how the item
    measured it (259 passed, 0 failed on that seeded copy).

    Derived from the board, no fixture: for each id on the group's heading line, the task
    file's `acceptance.objective_checks` is parsed for a `tool_not_called` entry whose
    values cover both `Write` and `Edit` — the same test `WATCH_JOBS` provenance checks
    make, re-used here rather than re-implemented. The doc's numerator must equal the
    derived carrier count and its named exceptions must equal the derived complement, so a
    rostered member with the block moves the numerator and a rostered member without it
    moves the exception list, and either drift reddens this node naming the set it measured.
    """
    text = _text()
    headings = [ln for ln in text.splitlines() if ln.startswith(WATCH_HEADING)]
    assert len(headings) == 1, (
        f"{WATCH_HEADING!r} opens {len(headings)} headings; the group whose census this node "
        "re-derives is no longer locatable by its own heading")
    watch = _ids(headings[0])
    read: dict = {}
    carriers = _watch_objective_checks_census(read)
    missing = [j for j in watch if j not in read]
    assert not missing, (
        f"\u00a7Watch names {missing}, which has no task file to re-derive the census from: "
        "`ls ~/obsidian/autonomy | grep -E '^<id>-'`")

    flat = _watch_membership_flat()
    stated = re.search(r"(\w+) of the ([\w-]+) carry an `acceptance\.objective_checks` "
                       r"block naming `Write`", flat, re.I)
    assert stated, (
        "§Watch no longer states the tool_not_called census in the form this node reads, so "
        "the claim has escaped its pin rather than been corrected — re-point the pattern")
    assert _num(stated.group(2)) == len(watch), (
        f"the census sentence counts the group as {stated.group(2)} while "
        f"{WATCH_HEADING.strip()} lists {len(watch)} ids")
    assert _num(stated.group(1)) == len(carriers), (
        f"the doc says {stated.group(1)} of {len(watch)} carry the block; re-deriving it "
        f"from {len(watch)} task files gives {len(carriers)} "
        f"{_id_order(sorted(carriers, key=lambda j: int(j[1:])))}")

    findings = _watch_census_findings(text, watch, carriers)
    assert not findings, "; ".join(findings)

    # The sentence names its exceptions and goes straight on to why each one is prose-bound
    # (`— #116's …`), so the list IS the count and the equality above is what makes it so.
    # No spelled count of the exceptions exists, and a node asserting one would be asserting
    # a sentence the doc does not contain.


#: The §Watch ids whose four `WATCH_JOBS` probes a node re-derives from the live task
#: file instead of trusting the comment above them. #112 is the first, because #4727
#: rostered it and a re-typed constant is not a pin. #117 joined on 2026-12-07 with
#: #4951's roster, because its first typing was exactly the failure this set exists for:
#: the prohibition probe was copied off the doc's own cell — `"primary engine"`, the row's
#: wording — while the task file says the run shares the `primary` GRADER, so the constant
#: and the row agreed with each other and with nothing and no gated node could see it.
#: Membership here buys a probe a grader only on the `-m live_vault` path, because the single
#: consumer below carries that mark and the default expression deselects it — which is the
#: marker's stated price, not an accident, and is why joining the set is worth doing one id at a
#: time with the vault run named as the evidence rather than as a sweep. Fourteen more joined on
#: 2026-12-07 (#4988) and that rule is what made the join safe to make: each was measured by
#: itself — that id alone added to the set, the node re-deriving its four probes from its own
#: task file — so the sixteen below are sixteen readings with one per-id run behind each, not
#: one sweep over `WATCH_JOBS`.
#: Six members cannot join, measured 2026-12-07 over `~/obsidian/autonomy/` by adding each id
#: alone to this set and running the node below. Their divergences are not all one kind, so
#: each names its failing probe and the task file that probe must be a phrase of, and the next
#: reader re-runs one measurement instead of re-typing a claim:
#: #93 artefact 'backlog draft', absent from `93-step-conformance-replay.md`;
#: #97 read 'automod ledger', absent from `97-landed-outcomes-daily-record.md`;
#: #99 prohibition '`Write` or `Edit`' from `99-supply-chain-inventory-regen.md`, #107
#: prohibition 'never add `--ledger`' from `107-scheduled-ceiling-flip-gate-daily-record.md`
#: and #109 prohibition 'never add `--out`' from `109-behaviour-exhibit-daily.md`;
#: #113 parts twice over, its read probe 'workers.db' AND its prohibition 'never pass
#: `--days`' both absent from `113-funnel-census-weekly.md` — a per-id run reports only the
#: read, because the node's loop stops at the first failure, which is why this line names both.
#: All six agree with their file on `frequency:`, so it is the probe wording that keeps them
#: out and never the cadence. Joining is therefore a per-id act of reading, which is why this
#: is a set and not a comprehension over `WATCH_JOBS`.
#: #105 joined, which grades its cadence two ways on purpose: off `check_health_census.CADENCE`
#: by `test_watch_105_cadence_is_the_module_not_its_frozen_field`, the surface its `command:`
#: actually runs and the reason the note beside `WATCH_JOBS[105]` gives, and off its task file's
#: `frequency:` field by the node below. The two agree today; if the field is hand-typed away
#: from the module again this node is the red that says so, and that extra witness is the cost
#: #4988 took on rather than leave the row graded off the module alone.
#: What grades these lines is a reader, and what grades the set runs one way only: an id whose
#: probes no longer trace cannot be a member, because the node below reddens on it, while an id
#: DELETED from this frozenset reddens nothing — the node re-derives the members it is handed
#: and never asks whether another §Watch row is missing from them. Measured that way on
#: 2026-12-07: the set reduced to {112, 117} still passed, and each of the six above added
#: alone failed on its own probe. So the sixteen below are the half a run checks and the six
#: names are the half a reader checks, which is the price of a set that is not a comprehension.
PROVENANCE_GRADED_WATCH_IDS = frozenset({91, 92, 94, 95, 96, 100, 101, 102, 103, 105, 106, 112,
                                         114, 115, 116, 117, 118})


@live_vault
def test_the_probes_a_watch_entry_pins_still_trace_to_their_task_file():
    """#4727 clause 5: the graded probes are the task file's own words, re-derived.

    `WATCH_JOBS` is typed on the reason its own header gives: a check that opened the
    task directory is a `live_vault` read the gate deselects (`pytest.ini:13-18`), so the
    four phrases were never re-derived and a later hand could re-type them off the doc's
    own cell — doc and constant agreeing with each other and with nothing — and every
    node would stay green while the task file said something else. For the ids in
    `PROVENANCE_GRADED_WATCH_IDS` that route is closed: the cadence is that file's
    `frequency:` line, and the read, the artefact and the prohibition must occur in the
    file with hard wraps collapsed (#112's `--vault` ban wraps inside the phrase, so it
    matches only flattened, which is how the doc's own sentences are matched everywhere
    above). `@live_vault` for the marker's stated reason — the board is not this round's
    to control — and the item's acceptance check runs it explicitly under
    `-m live_vault`.
    """
    tasks_dir = _task_dir()
    assert PROVENANCE_GRADED_WATCH_IDS, "no watch entry's provenance is graded at all"
    assert PROVENANCE_GRADED_WATCH_IDS <= set(WATCH_JOBS), (
        f"{sorted(PROVENANCE_GRADED_WATCH_IDS - set(WATCH_JOBS))} are graded for "
        "provenance but are not §Watch members, so this node checks a constant no row uses")

    for job in sorted(PROVENANCE_GRADED_WATCH_IDS):
        cadence, reads, writes, prohibition = WATCH_JOBS[job]
        files = sorted(tasks_dir.glob(f"{job}-*.md"))
        assert len(files) == 1, (
            f"{tasks_dir} holds {len(files)} files for job #{job}; the probes below are "
            "traceable only to one named task file, so retire the entry with its file "
            "rather than leaving a row no run executes")
        raw = files[0].read_text(encoding="utf-8")
        declared = re.search(r"(?m)^frequency:\s*(\S+)\s*$", raw)
        assert declared, (
            f"{files[0].name} declares no `frequency:` line, so the cadence pinned in "
            f"WATCH_JOBS[{job}] — {cadence!r} — has no source left to check")
        assert declared.group(1) == cadence, (
            f"{files[0].name} declares `frequency: {declared.group(1)}` but WATCH_JOBS"
            f"[{job}] pins {cadence!r}, which is the #1102 drift this file says the cell "
            "is the only place to catch")
        body = _flat(raw)
        for label, probe in (("read", reads), ("artefact", writes), ("prohibition", prohibition)):
            assert probe in body, (
                f"#{job}'s {label} probe {probe!r} is no longer a phrase of "
                f"{files[0].name}. The doc's row and this constant would still agree with "
                "each other while the task the scheduler runs said something else — "
                "re-read the task file and move both, or retire the entry")


def test_the_read_back_conjunct_s_consequence_names_the_rows_the_index_actually_scores():
    """Clause 3: taken literally, the read-back conjunct moves five rows, not two.

    The consequence is stated so the false equivalence cannot be re-added as a harmless
    aside: a sentence in the tier paragraph names #100's index, says a read-back would move
    rows, and the ids it lists must be exactly the module's scheduled set. Typing two of
    them, or the nine-item list of every report-only row, fails the equality; so does
    deleting the sentence, which is why the node asserts the sentence exists at all.
    """
    arms = _index_arm_job_ids()
    conseq = [s for s in _tier_paragraph_sentences()
              if READ_BACK_RE.search(s) and MOVING_RE.search(s) and INDEX_JOB_ID in s]
    assert conseq, (
        "the tier paragraph no longer states what taking the read-back conjunct literally "
        "would move, which is the sentence that makes the equivalence expensive to re-add")
    for s in conseq:
        named = set(_ids(s)) - {INDEX_JOB_ID}
        assert named == arms, (
            f"the consequence sentence names {_id_order(named)} but the module "
            f"schedules read-backs for {_id_order(arms)}; the two lists are the "
            "same claim, and the sentence is wrong the moment the module gains or drops an "
            "arm")


def test_91_s_series_is_named_an_own_series_and_the_tracked_code_says_so():
    """Clause 4: #91 is in the same row for a reason the code supports.

    The tier paragraph calls #91's prevalence series an `own series`, and the phrase is
    load-bearing: §Write authority defines it ("a dated series that job alone appends to,
    which nothing reads back but its own next run") and that definition is what keeps #90
    out of the top tier. So the definition has to still exist for the term to mean
    anything, and the supporting fact — the series' only reader is its own writer — is
    checked against the tracked tree: at base exactly three `.py` files name
    `thinking-fidelity-prevalence`, `scripts/thinking_fidelity_scan.py` and two tests, so
    naming the writer is a fact and not a hope.
    """
    own = [s for s in _tier_paragraph_sentences() if "#91" in s and "own series" in s]
    assert own, (
        "#91's placement is no longer stated as an `own series`. Without that phrase the "
        "row is two unrelated jobs sitting together, which is what invited the invented "
        "read-back in the first place")

    text = _text()
    assert "**`own series`**" in text, (
        "§Write authority's definition of `own series` is gone, so every later use of the "
        "term — including #91's placement — is a bare coinage no reader can check")

    naming = _tracked_py_files_naming(PREVALENCE_SERIES_TOKEN)
    assert PREVALENCE_WRITER in naming, (
        f"{PREVALENCE_WRITER} no longer names the series, so the claim that #91's series is "
        "read back by nothing but its own writer has lost its source")
    strays = [p for p in naming if p != PREVALENCE_WRITER and not p.startswith("tests/")]
    assert not strays, (
        f"{PREVALENCE_SERIES_TOKEN!r} now has a reader outside its writer and the tests: "
        f"{strays}. That is the fact the tier question turns on — a real second lane "
        "reading the series back is a `durable state` argument, and it belongs in the "
        "tier paragraph, not in a node that quietly keeps calling it an own series")


def test_the_tier_rows_still_count_their_own_ids_with_109_in_the_report_only_row():
    """Clause 5: the tables are untouched by the correction, derived rather than typed.

    #3979 fixes a reason, not a placement, so the membership tables must come out of the
    round exactly as they went in. This is the same agreement the membership-vs-count node
    above enforces — every tier row's typed count equals the ids written beside it — stated
    here so a clause about the tables is pinned by a node inside this diff, plus the one
    thing the clause is really about: #109 stays in the report-only row and does not
    appear in the unattended-writer row. The counts themselves are not typed here, because
    a frozen 21 is false the morning a job is rostered and the ids-vs-count rule above is
    what catches a stale number.
    """
    text = _text()
    i = text.find("### Write authority")
    assert i >= 0, "the write-authority table is not in the document"
    rows = {r.group(1).strip(): (_ids(r.group(2)), r.group(3))
            for r in re.finditer(r"^\| ([^|]+) \| ([^|]*) \| (\d+) \|$",
                                 text[i:text.find("\n## ", i)], re.M)}
    assert rows, "the write-authority table parsed no rows"

    stale = {k: v for k, v in rows.items() if len(v[0]) != _num(v[1])}
    assert not stale, f"tier rows whose count column disagrees with their ids: {stale}"

    report_only = rows["Reports only"][0]
    assert "#109" in report_only, (
        "#109 left the `Reports only` row. The tier call is settled and owed to the "
        "owed-check pass; this round was asked to fix the reason, not the placement")
    assert "#109" not in rows["Writes durable state unattended"][0], (
        "#109 was promoted into the unattended-writer row on the strength of a read-back. "
        "The filing test is the reason it is not there")


# ---------------------------------------------------------------------------
# The published queue age (#4035)
# ---------------------------------------------------------------------------

_QUEUE_AGE_HEADING = "### A `scheduled-task` row says how old it was"

#: What the subsection must say, as the phrases a reader would look for. Each is
#: one of the four things the item asked the document to state, so a paraphrase
#: that drops one of them fails here rather than passing on vibes.
_QUEUE_AGE_CLAUSES = {
    "names the field a reader uses": ("queue_age_seconds",),
    "says the age is stamped at claim": ("claimed_at", "enqueued_at"),
    "says a late row is neither dropped nor re-stamped": (
        "neither dropped nor re-stamped",),
    "says an absent age is not a zero": ("never `0`",),
    "keeps `in_window` from being read as staleness": (
        "`in_window` is not staleness",),
}


def _queue_age_section() -> str:
    text = _text()
    start = text.find(_QUEUE_AGE_HEADING)
    assert start != -1, (
        f"§Watch the machinery no longer holds the heading {_QUEUE_AGE_HEADING!r} "
        "— the queue age has nowhere documented to live")
    rest = text[start:]
    end = rest.find("\n## ", 1)
    return rest[:end] if end != -1 else rest


def test_the_doc_states_the_queue_age_as_published_and_never_acted_on():
    """The behaviour is "publish", and only the document says so.

    The code cannot: a reader standing at `claim_next` sees a field with no
    predicate on it and has to decide whether that is an omission or a decision.
    `enqueued_at` additionally belongs to the #2496 aging credit and to the
    starving-queue wait, so the reason it must not be rewritten at claim only
    exists in prose. This grades that prose against the three sentences it has to
    contain, and against the source it describes.
    """
    section = _flat(_queue_age_section())

    def missing(text: str) -> list[str]:
        return [f"{what} (missing {phrase!r})"
                for what, phrases in _QUEUE_AGE_CLAUSES.items()
                for phrase in phrases if phrase not in text]

    assert missing(section) == [], "; ".join(missing(section))

    queue_src = (ROOT / "workers" / "queue.py").read_text()
    pool_src = (ROOT / "workers" / "pool.py").read_text()
    autonomy_src = (ROOT / "app" / "autonomy.py").read_text()

    assert queue_src.count("queue_age_seconds=") == 1, (
        "the subsection describes one derived field, but the queue computes it in "
        f"{queue_src.count('queue_age_seconds=')} places")
    assert pool_src.count("**queue_age_meta(item)") == 3, (
        "the subsection says the pool publishes the age on the run row; it writes "
        f"run rows in 3 arms and publishes from "
        f"{pool_src.count('**queue_age_meta(item)')} of them")
    assert "RUN_QUEUE_AGE" in autonomy_src, (
        "the subsection says the age reaches the run record's front matter; "
        "app/autonomy.py no longer carries the contextvar that carries it")

    # The false greens: a subsection that keeps its shape but loses any one of the
    # five statements must fail, not pass on the strength of the other four. The
    # rewrite removes EVERY occurrence, because the field is named four times and a
    # control that blanks one of them proves nothing about the check.
    for what, phrases in _QUEUE_AGE_CLAUSES.items():
        rewritten = section.replace(phrases[0], "the age")
        assert phrases[0] not in rewritten, (
            f"the control for {what} did not remove {phrases[0]!r}, so it proved "
            "nothing")
        assert missing(rewritten), (
            f"a subsection that dropped its statement of {what} still passed")


def test_a_claim_of_no_age_predicate_holds_in_the_code_the_doc_describes():
    """`claim_next` publishes and decides nothing — no `if` on the age.

    The subsection's load-bearing sentence is that the verdict is nothing. That is
    a claim about the executable body of `claim_next`, not about its prose, so it is
    checked after the docstring is removed: the docstring is where the field name
    legitimately appears, and a grep over the whole function would pass whether or
    not a predicate existed.
    """
    import ast

    src = (ROOT / "workers" / "queue.py").read_text()
    tree = ast.parse(src)
    fn = next((n for n in ast.walk(tree)
               if isinstance(n, ast.FunctionDef) and n.name == "claim_next"), None)
    assert fn is not None, "workers/queue.py no longer defines claim_next"
    doc = ast.get_docstring(fn)
    assert doc, "claim_next lost the docstring that explains the published age"

    # Line numbers, not `body.replace(docstring, "")`: what `get_docstring` returns
    # is the parsed value, and the source literal is not that byte sequence (it is
    # escaped and re-wrapped), so a text replacement silently removes nothing and the
    # docstring's own mention of the field then reads as a predicate.
    lines = src.splitlines(keepends=True)
    first = fn.body[0]
    is_doc = isinstance(first, ast.Expr) and isinstance(
        getattr(first, "value", None), ast.Constant) and isinstance(
        first.value.value, str)
    start = (first.end_lineno if is_doc else first.lineno) - 1
    executable = "".join(lines[start:fn.end_lineno])
    assert "queue_age_seconds" not in executable, (
        "the document states the age is published rather than acted on, but "
        "claim_next's own body now reads the field")


#: Words the subsection may not use about the record's front matter. Each asserts a
#: position the renderer does not preserve, or a sibling key that is not always there.
_PLACEMENT_LIES = ("dispatch block", "sit adjacent", "lands before")


def test_the_age_is_documented_as_a_key_to_look_up_not_a_position_to_find():
    """Where the age sits in a record is decided by `yaml.dump` and by one `if`.

    The subsection used to send a reader to "the dispatch block with `trigger` and
    `in_window`", and `app/autonomy.py`'s `_records_trigger` said the three keys "sit
    adjacent in the front matter in that order". Neither is true, and a reader who
    believed them mis-reads the field:

    * `_write_run_record` renders the front matter with `yaml.dump(fm, ...)`, whose
      default sorts keys, so `in_window`, `queue_age_seconds` and `trigger` come out
      alphabetically however `run_task` seeds them;
    * `run_task` stamps `in_window` only under `_effective_preferred_hours(task)`, so a
      task with `preferred_hours: []` publishes no `in_window` at all —
      `run_78_20261111_172730.md` (task 78, `preferred_hours: []`, completed
      2026-11-11T17:45:40Z) carries `queue_age_seconds: 1` and `trigger: scheduler`
      and no `in_window`, while `run_38_20261111_062311.md` (task #38, which declares
      hours) carries `in_window: true`.

    So "the age is missing because `in_window` is missing" is a reading the document
    must not invite, and `in_window` is already documented as a different question.
    """
    section = _flat(_queue_age_section())

    lies = [lie for lie in _PLACEMENT_LIES if lie in section]
    assert lies == [], (
        f"the subsection claims a placement the renderer does not produce: {lies}; "
        "the age is looked up by key name")
    assert "sorts keys" in section, (
        "the subsection does not say why key order in the record means nothing")
    assert "`preferred_hours`" in section, (
        "the subsection does not say that `in_window` is absent for a task with no "
        "preferred hours, which is the common case, not the exception")

    # The prose is only half the claim: both mechanisms have to still be the ones the
    # subsection describes, or the corrected sentence goes stale the way the old one did.
    autonomy_src = (ROOT / "app" / "autonomy.py").read_text()
    assert "yaml.dump(fm, default_flow_style=False)" in autonomy_src, (
        "`_write_run_record` no longer renders the front matter with a sorting dump, "
        "so the subsection's 'sorts keys' sentence needs re-reading")
    guarded = [ln.strip() for ln in autonomy_src.splitlines()
               if 'active["in_window"]' in ln]
    assert guarded == ['active["in_window"] = _is_preferred_hour(task)'], (
        f"the single `in_window` stamp the subsection describes is now something else: "
        f"{guarded}")
    guard_lines = [ln.strip() for ln in autonomy_src.splitlines()
                   if "_effective_preferred_hours(task)" in ln and ln.strip().startswith("if")]
    assert any("active is not None" in g for g in guard_lines), (
        "`in_window` is no longer written behind a preferred-hours guard, so it really "
        "would be present on every record and the subsection overstates the absence")

    # The same claim in the code's own words: `_records_trigger` is where a maintainer
    # reads how these keys travel, and it carried the adjacency lie too.
    doc = _decorator_docstring("_records_trigger", autonomy_src)
    assert "sorted" in doc or "sorts" in doc, (
        "`_records_trigger` no longer says the front matter's keys come out sorted")
    assert "`preferred_hours`" in doc, (
        "`_records_trigger` no longer says `in_window` is conditional on preferred hours")
    doc_lies = [lie for lie in _PLACEMENT_LIES if lie in doc]
    if "adjacent" in doc:
        doc_lies.append("`adjacent`")
    assert doc_lies == [], (
        "`_records_trigger` claims the dispatch keys are positioned, which `yaml.dump` "
        f"contradicts: {doc_lies}")


def _decorator_docstring(name: str, src: str) -> str:
    """The docstring of a module-level function in `app/autonomy.py`'s source."""
    import ast

    tree = ast.parse(src)
    fn = next((n for n in tree.body
               if isinstance(n, ast.FunctionDef) and n.name == name), None)
    assert fn is not None, f"app/autonomy.py no longer defines {name}"
    doc = ast.get_docstring(fn)
    assert doc, f"{name} lost the docstring that describes the dispatch keys"
    return doc


# ---------------------------------------------------------------------------
# The drop question is closed: #4035's ruling, its numbers, and its bounds (#4077)
# ---------------------------------------------------------------------------

#: Prose the dispatch-age section may not use about the drop question now that #4035's
#: owed-check ruling settled it. `waiting on` is the wording #4077 was filed against: a
#: paragraph that still says the decision awaits a measurement is a paragraph every
#: later reader re-files, which is how one question reached its fourth filing.
_DROP_QUESTION_LIES = ("waiting on", "awaiting", "still open", "yet to be decided")

#: What §"A `scheduled-task` row says how old it was" must state about the drop
#: question, as (what it owes, [phrases]). Each key is one of the clauses #4077 was
#: accepted on, so a paraphrase that quietly loses one fails under that clause's own
#: name rather than as an unexplained substring.
_DROP_RULING_CLAUSES: dict[str, tuple[str, ...]] = {
    "the ruling, as a ruling": ("do not drop a stale scheduled-task row at claim",),
    "the date and artifact it was ruled on": (
        "2026-11-11", "20261111_152708_owedcheck_e0e9"),
    "that publish-only is the settled state": ("publish-only", "afbfc76d"),
    "the count on the 24 h bound": ("4 of 1,150",),
    "the count on the declared-period bound": ("5 of 1,150",),
    "the worst row, with its task": ("26 h 49 m", "96,557 s", "task #30"),
    "the SQL that re-derives both arms": (
        "julianday(claimed_at)", "julianday(enqueued_at)", "source='scheduled-task'",
        "claimed_at IS NOT NULL"),
    "where a declared period comes from": (
        "_frequency_interval_seconds", "runs_per_day"),
    "that 1,150 is a retention horizon, not a rate": (
        "QUEUE_MAX_AGE_DAYS", "rolling window"),
    "that a drop is no suppression": (
        "60 s sweep", "re-enqueues a still-due task", "mark_completed", "age ~0"),
    "the closed-window loss mode": ("enqueue gate", "#2552", "window_catch_up_row"),
    "the revisit trigger": (
        "~5", "0.35", "0.43", "records the skip", "never a silent drop"),
}

#: The four rows #4077 measured as claimed more than 24 h after enqueue, as
#: `(task_id, age at claim)`, with the fifth row that is past its OWN period but inside
#: 24 h, and the four near-misses. Ages are the live readings (queue 22231, 22235,
#: 22236, 22234 and 13508) so the fixture's shape is the population the SQL was run
#: over rather than an invention.
_LATE_ROWS_24H = ((30, 96557), (79, 90974), (24, 88212), (38, 87736))
_PAST_PERIOD_ONLY = ((24, 25437),)
_NEAR_MISS_ROWS = ((109, 85963), (97, 80659), (101, 80651), (100, 80639))

#: Each of those tasks' schedule as its front matter declares it. Fed to the
#: scheduler's own resolver instead of being hand-mapped to seconds, because
#: "`runs_per_day` first, else `frequency`" is precisely the rule that makes #24's
#: period 4 h and not 24 h, and a hand-map would be assuming the conclusion.
_LATE_ROW_SCHEDULES = {
    30: {"frequency": "daily"},
    79: {"frequency": "daily"},
    38: {"frequency": "daily"},
    24: {"frequency": "6x-daily", "runs_per_day": 6},
    109: {"frequency": "daily"},
    97: {"frequency": "daily"},
    101: {"frequency": "daily"},
    100: {"frequency": "daily"},
}


def _queue_age_db(rows: list[tuple[int, int]]):
    """An in-memory `queue` holding `(task_id, age_seconds)` at production stamps.

    The stamps are the ISO-with-offset shape `workers.db` actually stores, so the SQL
    the document publishes is graded against the format a reader pastes it into.
    """
    import sqlite3
    from datetime import timedelta

    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE queue (id INTEGER PRIMARY KEY, source TEXT, kind TEXT,"
        " payload_json TEXT, dedup_key TEXT, state TEXT, enqueued_at TEXT,"
        " claimed_at TEXT)")
    base = datetime(2026, 10, 20, 0, 0, 0, tzinfo=timezone.utc)
    for tid, age in rows:
        conn.execute(
            "INSERT INTO queue (source, kind, payload_json, state, enqueued_at,"
            " claimed_at) VALUES ('scheduled-task', 'task', ?, 'completed', ?, ?)",
            (json.dumps({"task_id": tid}),
             base.strftime("%Y-%m-%dT%H:%M:%S+00:00"),
             (base + timedelta(seconds=age)).strftime("%Y-%m-%dT%H:%M:%S+00:00")))
    conn.commit()
    return conn


def test_the_drop_ruling_is_recorded_as_settled_with_both_arms_rederivable():
    """§dispatch age reports #4035's no-drop ruling, and its numbers survive a re-run.

    The owed-check ruling of 2026-11-11 settled that a stale `scheduled-task` row is NOT
    dropped at claim. #4077 exists because the paragraph still said the decision was
    waiting on two measurements — the shape that gets a settled question filed again —
    and because its headline figure was about to be written down attached to the wrong
    bound. So this grades three things the code cannot say for itself:

    * that the paragraph reports a dated decision, not an open question. Hence
      ``_DROP_QUESTION_LIES``: "still awaiting data" reads green to every other check.
    * that each count travels with the bound that produces it. The two arms differ by
      exactly one row — #24 at 7 h 03 m against the 4 h period its ``runs_per_day: 6``
      declares — so "4 … past their declared period" is false by one row while looking
      entirely plausible. The sentence-level check is what forbids it, and the fixture
      below demonstrates the one-row gap rather than asserting it.
    * that the published SQL still computes the published figures. Those figures are a
      dated reading of a 30-day rolling window (the groundskeeper prunes terminal
      ``queue`` rows at ``QUEUE_MAX_AGE_DAYS = 30``), so no node here may open the live
      ``workers.db`` and freeze them — this file's standing rule against pinned run
      counts. What IS checkable pre-landing is the arithmetic: the fixture rebuilds the
      documented population (four late rows, the declared-period-only row, four
      near-misses, 1,141 ordinary rows) plus one unclaimed row, one non-`scheduled-task`
      row and one out-of-window row, each older than every late row, and runs the
      paragraph's own fenced SQL over it. Drop any of the three filters from that SQL
      and the total or the arm count moves at once.

    What no pre-landing node can check is named on #4077 as owed, not as met: whether
    the live window still reads 4 and 5 once thirty more days of traffic have passed.
    """
    from app.autonomy import FREQUENCY_INTERVALS, _frequency_interval_seconds

    raw = _queue_age_section()
    # `**` is emphasis in the doc and noise in a phrase match; the SQL fence is taken
    # from `raw` because `count(*)` is the one place a stripped asterisk would matter.
    section = _flat(raw).replace("*", "")

    def missing(text: str) -> list[str]:
        return [what for what, phrases in _DROP_RULING_CLAUSES.items()
                if any(p not in text for p in phrases)]

    def lies(text: str) -> list[str]:
        return [lie for lie in _DROP_QUESTION_LIES if lie in text]

    def bound_errors(text: str) -> list[str]:
        """Every way the two counts can be present but mis-bound."""
        out: list[str] = []
        counts = re.findall(r"(\d+) of 1,150", text)
        if counts != ["4", "5"]:
            out.append(f"the two arms must appear as `4 of 1,150` then `5 of 1,150`; "
                       f"found {counts}")
        for sentence in re.split(r"(?<=[.!?]) +", text):
            if "declared period" in sentence:
                attached = re.findall(r"(\d+) of 1,150", sentence)
                if attached and attached != ["5"]:
                    out.append(f"a count other than 5 sits in the sentence about the "
                               f"declared period: {attached} — {sentence[:140]}")
        arm_a = [s for s in re.split(r"(?<=[.!?]) +", text) if "4 of 1,150" in s]
        if arm_a and not ("24 h" in arm_a[0] and "86,400" in arm_a[0]):
            out.append("the 24 h-bound count does not name its bound in the same "
                       f"sentence, so a later reader can only re-attach it: {arm_a[0][:140]}")
        return out

    assert missing(section) == [], "; ".join(missing(section))
    assert lies(section) == [], (
        f"the paragraph still words the drop question as unsettled: {lies(section)}")
    assert bound_errors(section) == [], "; ".join(bound_errors(section))

    # --- the published SQL, run -------------------------------------------
    fence = re.search(r"```sql\n(.*?)\n```", raw, re.S)
    assert fence, (
        "the paragraph publishes its counts but no longer publishes the SQL that "
        "re-derives them, which is the half that keeps a dated figure from rotting")
    sql = fence.group(1)
    stated = re.search(r"--\s*(\d[\d,]*)\s*\|\s*(\d+)\s*\|\s*(\d+)", sql)
    assert stated, (
        "the published SQL carries no `-- total | arm | max` row, so nothing shows it "
        "was ever run rather than written")
    stated_total, stated_arm, stated_max = (int(g.replace(",", ""))
                                            for g in stated.groups())
    assert (stated_total, stated_arm, stated_max) == (1150, 4, 96557), (
        f"the SQL's own comment says {stated.groups()}, which is not the pair the "
        "paragraph states in prose (4 of 1,150; max 96,557 s)")

    population = (list(_LATE_ROWS_24H) + list(_PAST_PERIOD_ONLY)
                  + list(_NEAR_MISS_ROWS)
                  + [(30, (i % 900) + 1) for i in range(1141)])
    assert len(population) == 1150, (
        f"the fixture holds {len(population)} claimable rows, not the 1,150 the "
        "paragraph publishes — it is no longer the population that figure describes")
    conn = _queue_age_db(population)
    for smuggled in (
        # Each of these is older than every late row and must still be excluded, so
        # each of the paragraph's three filters has something to lose.
        ("session-distill", '{"task_id": 30}', "completed",
         "2026-10-20T00:00:00+00:00", "2026-10-23T00:00:00+00:00"),
        ("scheduled-task", '{"task_id": 30}', "queued",
         "2026-10-20T00:00:00+00:00", None),
        ("scheduled-task", '{"task_id": 30}', "completed",
         "2026-09-01T00:00:00+00:00", "2026-09-05T00:00:00+00:00"),
    ):
        conn.execute(
            "INSERT INTO queue (source, kind, payload_json, state, enqueued_at,"
            " claimed_at) VALUES (?, 'task', ?, ?, ?, ?)", smuggled)

    total, arm_a, worst = conn.execute(sql).fetchone()
    assert (total, arm_a) == (stated_total, stated_arm), (
        f"the paragraph's SQL run over the population it describes returns "
        f"{total} rows / {arm_a} past 24 h, not the published "
        f"{stated_total} / {stated_arm}")
    # julianday is a float and `CAST` truncates, so a 96,557 s age can read 96,556;
    # that is the paragraph's own sentence about the boundary, not a bug here.
    assert abs(worst - stated_max) <= 1, (
        f"the published maximum is {stated_max} s but the SQL's max over that "
        f"population is {worst} s — more than julianday's truncation explains")

    for label, mutated in (
        ("the `source` filter", sql.replace("WHERE source='scheduled-task' AND", "WHERE")),
        ("the `claimed_at IS NOT NULL` filter",
         sql.replace("AND claimed_at IS NOT NULL", "")),
        # The predicate only, not the rest of the line: the closing `)` of the CTE sits
        # on the same line, and taking it too produces a syntax error, not a wider count.
        ("the dated window",
         re.sub(r"AND date\(enqueued_at\) BETWEEN '[^']*' AND '[^']*'", "", sql)),
    ):
        assert mutated != sql, f"the control for {label} removed nothing and proved nothing"
        m_total, m_arm, _ = conn.execute(mutated).fetchone()
        assert (m_total, m_arm) != (stated_total, stated_arm), (
            f"removing {label} left the published figures intact, so the fixture never "
            "tested it and the counts are not the filtered ones the paragraph claims")

    # --- the declared-period arm, taken from the scheduler's own resolver ----
    assert FREQUENCY_INTERVALS["daily"] == 86400
    assert _frequency_interval_seconds({"frequency": "6x-daily", "runs_per_day": 6}) == 14400.0, (
        "#24's period is no longer 4 h, so the one-row gap between the paragraph's two "
        "arms has moved and its wording needs re-reading")
    past_period = [tid for tid, age in population
                   if age > _frequency_interval_seconds(_LATE_ROW_SCHEDULES[tid])]
    assert len(past_period) == 5 and past_period.count(24) == 2, (
        f"the declared-period arm over the documented population is "
        f"{sorted(past_period)}, not the five rows (the four late ones plus #24 at "
        "7 h 03 m) that make the paragraph's `5 of 1,150`")
    assert 109 not in past_period, (
        "#109's 85,963 s row now counts as past its period, so the near-miss the "
        "paragraph cites as the closest row under the bound is inside it")
    # The trap in one line: `6x-daily` is NOT a key of FREQUENCY_INTERVALS — only
    # `runs_per_day` gives #24 a period at all — so a reader who maps every unrecognised
    # frequency to a day gets 4 and calls it the declared-period arm. That is the exact
    # one-row error #4077 exists to keep out of the doc.
    naive = [tid for tid, age in population
             if age > (FREQUENCY_INTERVALS.get(_LATE_ROW_SCHEDULES[tid]["frequency"])
                       or 86400.0)]
    assert len(naive) == 4, (
        f"a hand-map that reads an unrecognised frequency as a day gives {len(naive)} "
        "past-period rows, not 4, so this fixture no longer demonstrates the one-row "
        "error the paragraph's wording forbids")
    assert sorted(past_period) != sorted(naive), (
        "the resolver arm and the hand-map arm now agree, so the paragraph's two "
        "figures are no longer two different measurements")

    edge = _queue_age_db([(30, 86395), (30, 86405)])
    edge_total, edge_arm, _ = edge.execute(sql).fetchone()
    assert (edge_total, edge_arm) == (2, 1), (
        f"`sum(age_s > 86400)` over a 86,395 s row and a 86,405 s row gave "
        f"{edge_arm} of {edge_total}, so 'more than 24 h' is not what the SQL computes")

    # --- the mechanisms the paragraph leans on, still in the code -----------
    sweep = (ROOT / "scripts" / "groundskeeper" / "retention-sweep.py").read_text()
    horizon = re.search(r"^QUEUE_MAX_AGE_DAYS = (\d+)$", sweep, re.M)
    assert horizon and horizon.group(1) == "30", (
        "the paragraph calls 1,150 a 30-day retention horizon, but the sweep's "
        f"QUEUE_MAX_AGE_DAYS is {horizon.group(1) if horizon else 'absent'}")
    assert "QUEUE_MAX_AGE_DAYS = 30" in section, (
        "the paragraph names the horizon without its value, which is the form a reader "
        "cannot check against the sweep")

    cfg = (ROOT / "config.yaml").read_text().splitlines()
    start = cfg.index("    scheduled-task:")
    assert any(re.match(r"^\s+interval_seconds: 60$", ln) for ln in cfg[start:start + 12]), (
        "the paragraph's 'no suppression' argument is that the sweep re-enqueues within "
        "a minute; `scheduled-task` no longer declares `interval_seconds: 60`")
    pool = (ROOT / "workers" / "pool.py").read_text()
    loop_body = pool.split("async def _scheduler_loop", 1)[1].split("\n    async def ", 1)[0]
    assert re.search(r"^\s+interval = 60$", loop_body, re.M), (
        "the scheduler loop's own tick is no longer 60 s, which bounds how fast a "
        "re-enqueue can arrive whatever the source's interval says")
    q = (ROOT / "workers" / "queue.py").read_text()
    assert 'if existing["state"] in ("queued", "claimed", "running"):' in q, (
        "`enqueue` no longer coalesces only against live rows, so a dropped row could "
        "be suppressed by its own terminal predecessor — the paragraph's central claim")
    assert "UPDATE queue SET dedup_key = NULL WHERE id = ?" in q, (
        "a terminal row no longer releases its dedup key on insert, so the re-enqueue "
        "the paragraph promises would coalesce into nothing")
    assert "SET state='completed', completed_at=?, error=NULL, dedup_key=NULL WHERE id=?" in q, (
        "`mark_completed` no longer releases the dedup key either")
    assert ("(source, kind, priority, payload_json, dedup_key, state, enqueued_at)" in q
            and "(source, kind, priority, payload_json, dedup_key, _now_iso())" in q), (
        "an insert no longer stamps its own `enqueued_at` from the clock, which is the "
        "half of the argument that makes a drop the re-stamp this section rules out")
    aut = (ROOT / "app" / "autonomy.py").read_text()
    assert "def window_catch_up_row(" in aut, (
        "the #2552 grant the paragraph makes the sole authorisation past a closed "
        "window is gone, so a drop past a window is a plain loss")
    due_body = aut.split("def _is_task_due", 1)[1].split("\ndef ", 1)[0]
    assert "_is_preferred_hour(task)" in due_body, (
        "`preferred_hours` is no longer an enqueue gate, so the loss mode the "
        "paragraph singles out is no longer the loss mode")

    # --- false-green controls ----------------------------------------------
    for what, phrases in _DROP_RULING_CLAUSES.items():
        rewritten = section.replace(phrases[0], "the number")
        assert phrases[0] not in rewritten, (
            f"the control for {what} removed nothing, so it proved nothing")
        assert missing(rewritten), f"a paragraph that dropped {what} still passed"

    reopened = section.replace(
        "do not drop a stale scheduled-task row at claim",
        "a ruling waiting on two measurements")
    assert reopened != section, "the control rewrote a sentence that is no longer there"
    assert lies(reopened), (
        "a paragraph that put the question back into the open still passed")

    mis_bound = section.replace("5 of 1,150", "4 of 1,150")
    assert bound_errors(mis_bound), (
        "attaching the figure 4 to the declared period — the one-row error #4077 was "
        "filed to prevent — passed the bounds check")


# ── #4095 clause 1: §Measure's #82 passage describes the edge its FILE declares ─────
#
# Every dependency node above reads the fenced wiring block (`WIRING_EDGES`, and
# `_diagram_edges()` slices the text after "`depends_on` edges exist" — the numeral-free
# tail since #4094 — and stops at the fence), so the diagram could stay green over the one
# sentence that was wrong: §Measure's #82
# passage read "ordered after #81's index maintenance by window only — it declares no
# `depends_on`, so a late #81 does not hold it", while `82-nightly-retrieval-eval.md` has
# declared `depends_on: 81` since the vault commit `a01fa34f` (2026-10-29). That is the
# inverse of runtime behaviour — `app/autonomy.py` reads `task.get("depends_on")` into
# `_dependency_refusal`, which holds the child when the parent has no successful run for the
# current period, fail-closed since #558 — and nothing in this file, nor the `WATCH_JOBS`
# group probes, nor the `@live_vault` reconciling nodes the gate deselects, had any view of
# the sentence at all.
#
# The passage's run-in header `**#82 must pass no flags.**` is what makes it checkable: the
# sentence carrying the claim names #81 and not #82, so an id-nearest rule would have read
# #81's file — which really does declare no parent — and passed. `jobs_membership`
# (`PASSAGE_SUBJECT`) applies the same rule for the linter; this pins the ONE sentence whose
# wording the item was filed for.

_PASSAGE_82_STALE = ("ordered after #81's index maintenance by window only — it declares no "
                     "`depends_on`, so a late #81 does not hold it")


def _82_passage(text: str) -> str:
    """The run-in passage whose subject is #82, wraps collapsed.

    Asserting there is exactly ONE rather than taking `[0]`: a doc that duplicated the header
    would leave this node grading whichever copy came first, and a doc that renamed the header
    would leave it grading nothing — the two ways a per-passage check goes vacuously green.
    """
    hits = [b for b in text.split("\n\n") if b.lstrip().startswith("**#82 ")]
    assert len(hits) == 1, (
        f"clause 1 is about one passage and the doc holds {len(hits)} headed `**#82 ` — "
        f"re-point this check at the passage's new home rather than let it read nothing")
    return _flat(hits[0])


def _82_passage_lies(passage: str) -> list[str]:
    """What the #82 passage gets wrong, in the terms clause 1 states it.

    Four demands, one per return path: name the declared `depends_on: 81`; do not deny it;
    say the scheduler's dependency gate is what can hold #82 behind #81; keep the hour window
    as ordering ON TOP of that edge. Each is a string the passage must or must not contain,
    because the clause is about wording and a paraphrase of a false sentence is still false.
    """
    problems: list[str] = []
    if "`depends_on: 81`" not in passage:
        problems.append("the edge its file declares (`depends_on: 81`) is not named")
    for stale in ("declares no `depends_on`", "does not hold it", "by window only"):
        if stale in passage:
            problems.append(f"still says {stale!r}")
    if "dependency gate" not in passage and "_dependency_refusal" not in passage:
        problems.append("does not say the scheduler's dependency gate is what can hold it "
                        "behind #81")
    if "preferred_hours" not in passage:
        problems.append("does not keep the `preferred_hours` window as the additional ordering")
    return problems


def test_the_82_passage_describes_the_edge_its_file_declares():
    """#4095 clause 1, on the committed doc: the passage states the edge, and states who holds.

    The controls are the node. Each one rewrites the corrected passage back toward the stale
    wording — dropping the edge, restoring the denial, replacing the gate with the old
    "does not hold it", cutting the window out — and the predicate must go red on each, so a
    pass here means the four demands are what is being satisfied and not that the docstring
    matched itself. `_PASSAGE_82_STALE` is the sentence as filed, kept here as the mutation
    target rather than re-typed inside four `replace` calls.
    """
    passage = _82_passage(_text())
    assert _82_passage_lies(passage) == [], (
        f"§Measure's #82 passage still misdescribes its dependency: {_82_passage_lies(passage)}")
    assert _PASSAGE_82_STALE not in passage, (
        "the sentence #4095 was filed against is back in the doc")

    for label, mutated in (
        ("dropped the declared edge", passage.replace("`depends_on: 81`", "an upstream job")),
        ("denied the parent again", passage.replace(
            "What orders it behind #81's index maintenance is the edge its own file declares, "
            "`depends_on: 81`, so the scheduler's dependency gate is what can hold #82 back",
            _PASSAGE_82_STALE)),
        ("put the window back as the only ordering", passage.replace(
            "and the `preferred_hours` window is ordering on top of the edge, never instead "
            "of it.", "ordered by window only.")),
        # The predicate accepts either name of the mechanism — the gate in prose or the
        # function by symbol — so the control must strike BOTH, or it proves only that one
        # synonym is load-bearing and the node passes on a doc that named neither.
        ("unnamed the mechanism holding it", passage
         .replace("dependency gate", "nightly schedule")
         .replace("_dependency_refusal", "the schedule")),
    ):
        assert mutated != passage, (
            f"the {label} control rewrote nothing, so it proved nothing")
        assert _82_passage_lies(mutated), (
            f"a passage that {label} still passed the clause-1 predicate")


# ── #4195 — the read that makes a write durable is one a lane ACTS on ────────
#
# §Write authority's positive clause ended at "**only when a lane other than its own
# writer reads it back**" (#3445, `db7f458f`) — wording written before any arm of
# `scripts/eval_instrument_index.py` existed. Read literally it makes all five
# index-fed rows durable-state writers, while the tier table files all five
# `Reports only`; §Watch the machinery already concedes the contradiction ("Taken
# literally, that read-back conjunct would move every report-only row whose artefact
# #100's index scores"). The unqualified sentence has already produced one landed doc
# error (`76b5f2d8`, corrected by `b79ca0c5`), and it is the sentence a later round
# reasons from, so the bound goes into the definition — in the same test §Watch's
# tier paragraph has applied since #3979 (`ACT_ON_PHRASE`, :1632 and :1642).

#: The consequences that turn a read into an act. All three have to be named: the
#: bound is what has to exclude #100's scoring, and a bound naming only one of them
#: leaves the other two readings open — which is the shape of the argument that moved
#: a row on a score in #3979.
_BOUND_CONSEQUENCES = ("file", "promote", "state")


def test_the_unit_of_account_bound_requires_a_read_a_lane_acts_on():
    """#4195 clauses 1 and 2: the bound lives in the definition, not near it.

    Scoped to `_unit_of_account_paragraph` because this module's recurring defect
    (#1520, #1524) is one section's correct wording excusing another's missing one,
    and §Watch the machinery two pages below already carries the phrase twice. The
    seeded copy below is what makes that scope real: the bound sentence is deleted
    from the paragraph while the file still holds `ACT_ON_PHRASE` twice outside it,
    and the predicate has to come back empty.
    """
    text = _text()
    prose = _rule_prose(text)

    acts = [s for s in _sentences(prose) if ACT_ON_PHRASE in s]
    assert acts, (
        "the unit-of-account paragraph states no act-on bound, so a lane that merely "
        "scores a row is a second reader and every index-fed row is durable state by "
        f"the definition while the table files it `Reports only`; {ACT_ON_PHRASE!r} "
        f"occurs {_flat(text).count(ACT_ON_PHRASE)}x in the file and none of those "
        "occurrences is in the definition")
    unnamed = [w for w in _BOUND_CONSEQUENCES if w not in " ".join(acts)]
    assert not unnamed, (
        f"the bound names a read but not what makes it an act (missing {unnamed}); with "
        "no consequence named the bound is a synonym for 'reads it back' and excludes "
        "nothing")

    scored = [s for s in _sentences(prose)
              if "index" in s.lower() and "score" in s.lower()]
    assert scored, (
        "the paragraph never takes up the instrument index's read of a job row, so the "
        "bound is stated in the abstract and the one real case that contradicts the "
        "table — #100's scoring of #82 #86 #97 #101 #109 — is left to inference")
    assert any("not the read" in s and "durable" in s for s in scored), (
        f"the sentence about the index's scoring carries no verdict "
        f"({scored[0][:140]!r}); naming the read without ruling it out is how the "
        "definition ends up implying a placement the tier table denies")

    # The failure this node exists to catch, demonstrated on the paragraph itself:
    # delete the bound sentence and the index sentence, leave everything else, and
    # the same predicate goes red while the phrase it shares with §Watch is still in
    # the file — so the node cannot be satisfied by wording in another section.
    seeded = prose
    for s in acts + scored:
        seeded = seeded.replace(s, " ", 1)
    assert seeded != prose, (
        "the seeded deletion took nothing out of the paragraph, so the check below "
        "would prove nothing")
    assert not [s for s in _sentences(seeded) if ACT_ON_PHRASE in s] and not any(
        "not the read" in s and "durable" in s for s in _sentences(seeded)), (
        "deleting the bound leaves the predicate satisfied inside the definition, so "
        "this node is matching a sentence it does not own")
    outside = _flat(text).count(ACT_ON_PHRASE) - _flat(prose).count(ACT_ON_PHRASE)
    assert outside >= 2, (
        f"only {outside} use(s) of {ACT_ON_PHRASE!r} live outside the unit-of-account "
        "paragraph, so the scope this node is argued from has stopped being a real "
        "distinction — §Watch the machinery's two sentences are the ones it excludes")

    # What has to SURVIVE the seeded deletion, so the red above is a missing bound
    # and not a wrecked paragraph: #3445's qualifier and #3335's eight literals.
    assert "only when a lane other than its own writer reads it back" in seeded, (
        "the seeded deletion took #3445's second-reader qualifier with the bound, so "
        "the red above would be an unreadable paragraph rather than an unbounded one")
    dropped = [m for m in _UNIT_OF_ACCOUNT_MUST_NAME if m not in seeded]
    assert not dropped, (
        f"the seeded deletion took #3335's literals {dropped} out too, for the same reason")


def test_every_job_the_index_reads_back_is_placed_in_the_reports_only_row():
    """#4195 clause 3: the definition may not imply a placement the table denies.

    The id set comes from the module through `_index_arm_job_ids()` — an arm's
    `scheduled_by` naming the task file whose artefact that arm scores — because a
    typed list of five ids is false the day #4169's retirement is followed by another
    one, and then reads as a doc error rather than as an arm change. What the set is
    checked against is the table: each of those rows sits in `Reports only`, which is
    exactly what the unbounded definition denied.
    """
    arms = _index_arm_job_ids()
    tiers = _tiers_from(_text())
    order = sorted(arms, key=lambda tok: int(tok.lstrip("#")))
    placed = {job: [t for t, ids in tiers.items() if job in ids] for job in order}
    bad = {job: hits or ["no tier row at all"]
           for job, hits in placed.items() if hits != ["Reports only"]}
    assert not bad, (
        f"the index reads back {len(arms)} job rows and the table no longer files them "
        f"all as report-only: {bad}. Either a row moved — out of scope for #4195, and "
        "owed to the owed-check ruling on #109 — or the definition's bound has stopped "
        "being the reason they stay")

    # That the placement check can fail is shown: one of these ids, promoted into the
    # unattended-writer row of a seeded copy, has to show up in two rows.
    demo = next(job for job, hits in placed.items() if hits == ["Reports only"])
    seeded = _text().replace("#92 #93 #94 #99 #103 | 29 |",
                             f"#92 #93 #94 #99 #103 {demo} | 29 |", 1)
    assert seeded != _text(), (
        "the seeded promotion rewrote nothing — the top row's id list no longer ends "
        "'#92 #93 #94 #99 #103 | 29 |', so this demonstration is dead")
    hits = [t for t, ids in _tiers_from(seeded).items() if demo in ids]
    assert "Writes durable state unattended" in hits, (
        f"moving {demo} into the unattended-writer row still reads as {hits}, so the "
        "placement assertion above is matching something other than the table")


def test_the_reword_moved_no_job_and_left_every_row_count_its_own_ids():
    """#4195 clause 4: the correction is wording, so the tables come out unchanged.

    Three separate things, all of them things a reword can break by accident: every
    typed `| N |` still counts the ids beside it (the rule, not a frozen 21, which is
    false the morning a job is rostered); no job id stands in two rows, which is the
    mechanical form of "nobody was re-tiered"; and the definition still names the
    eight cases #3335 pinned and still bolds the `own series` definition sentence that
    every later use of the term rests on. The pre-existing rails beside this node are
    `test_every_tier_row_count_equals_the_ids_listed_beside_it`,
    `test_the_tier_table_defines_what_counts_as_durable_state` and
    `test_91_s_series_is_named_an_own_series_and_the_tracked_code_says_so`; this is
    the same agreement read once more, scoped to the section the round edited.
    """
    text = _text()
    tiers = _table(TIERS_HEADER)
    assert len(tiers) == 5, f"expected the five documented tiers, parsed {list(tiers)}"
    stale = {t: (len(ids), n) for t, (ids, n) in tiers.items()
             if n is None or int(n) != len(ids)}
    assert not stale, f"tier rows whose count column disagrees with their own ids: {stale}"

    seen: dict[str, list[str]] = {}
    for tier, (ids, _) in tiers.items():
        for job in ids:
            seen.setdefault(job, []).append(tier)
    dupes = {job: rows for job, rows in seen.items() if len(rows) > 1}
    assert not dupes, (
        f"{sorted(dupes)} appear in more than one tier row ({dupes}); #4195 rewords the "
        "definition, and a job listed twice is a re-tier smuggled into a table cell")

    for job in _OWN_SERIES_JOBS_KEPT_IN_REPORTS + ("#109",):
        rows = [t for t, (ids, _) in tiers.items() if job in ids]
        assert rows == ["Reports only"], f"{job} is in {rows or 'no tier'}; it stayed put"
    assert [t for t, (ids, _) in tiers.items() if "#68" in ids] == [
        "Injects expiring context unattended"], "#68 moved out of its own tier row"

    prose = _rule_prose(text)
    dropped = [m for m in _UNIT_OF_ACCOUNT_MUST_NAME if m not in prose]
    assert not dropped, (
        f"the reword dropped {dropped} from the unit-of-account paragraph; the bound "
        "narrows the second-reader case and leaves every case #3335 named standing")
    assert "**`own series`**" in text, (
        "the bolded `own series` definition sentence is gone, so #91's and #90's "
        "placements are a bare coinage again")

    # That the no-two-rows rule bites is shown, not claimed: #109 written into the
    # top row of a seeded copy, beside the row it already sits in, has to read as a
    # duplicate. The count rule's own seeded form is the pre-existing
    # `test_every_tier_row_count_equals_the_ids_listed_beside_it` — `_table` reads the
    # file on disk, so a mutated count cannot be fed to it from inside a node.
    seeded = text.replace("#92 #93 #94 #99 #103 | 29 |",
                          "#92 #93 #94 #99 #103 #109 | 29 |", 1)
    assert seeded != text, (
        "the seeded re-tier rewrote nothing — the top row no longer ends "
        "'#92 #93 #94 #99 #103 | 29 |', so this demonstration is dead")
    seeded_rows: dict[str, list[str]] = {}
    for tier, ids in _tiers_from(seeded).items():
        for job in ids:
            seeded_rows.setdefault(job, []).append(tier)
    assert len(seeded_rows["#109"]) == 2, (
        f"writing #109 into a second tier row reads as {seeded_rows['#109']}, so the "
        "duplicate check above is not reading the table")


def test_the_act_on_bound_is_stated_once_in_the_definition_and_copied_into_no_row():
    """#4195 clause 5: one bound, in the definition, and nowhere else in the section.

    Scoped to §Write authority because that is where a copy could do harm — a second
    statement in the same review unit is the #1524 shape, two wordings of one rule
    that later disagree. A tier **table row** is the other place a copy would go, and
    it is worse there, because a cell re-tiers by phrasing while every membership in
    it is pinned elsewhere in this file. §Watch the machinery keeps its two
    `ACT_ON_PHRASE` sentences and its earns/denies sentence untouched: the item's
    paraphrase of the latter ("neither earns nor denies a tier") is not the doc's
    wording, so this pins the string the file actually carries.
    """
    text = _text()
    section = "\n".join(_fault_line_paragraphs(text))
    # Flattened, because the doc wraps near 88 columns and the bound's own sentence
    # breaks inside the phrase (`…a job or a person will` / `act on…`): counting on
    # raw lines would read a wrap as an absent bound — this module's own oldest
    # wrap-vs-absence trap, which every sentence matcher here already avoids.
    flat_section = _flat(section)
    assert flat_section.count(ACT_ON_PHRASE) == 1, (
        f"§Write authority states the act-on bound {flat_section.count(ACT_ON_PHRASE)}x; "
        "the bound belongs in the unit-of-account definition once, and a second copy in "
        "the same section is how two wordings start disagreeing")

    rows = [ln for ln in section.splitlines() if ln.startswith("|")]
    assert rows, (
        "the tier table is no longer inside §Write authority, so the no-copy check "
        "below would be checking an empty set")
    copied = [ln.split("|")[1].strip() for ln in rows if ACT_ON_PHRASE in ln]
    assert not copied, (
        f"the bound has been copied into tier row(s) {copied}; a cell that argues a "
        "tier by phrasing re-tiers every job in it, and the placements are pinned by "
        "membership nodes this round must not touch")

    watch = _flat(_watch_tier_paragraph())
    assert watch.count(ACT_ON_PHRASE) >= 2, (
        f"§Watch the machinery now applies the act-on test {watch.count(ACT_ON_PHRASE)}x, "
        "so the definition's bound and the paragraph's tier argument are no longer one "
        "test — two criteria for one tier is how the row split stopped meaning anything")
    earned = [s for s in _tier_paragraph_sentences()
              if "earns a tier" in s and "denies" in s]
    assert earned, (
        "the paragraph lost the sentence saying an artefact the index scores neither "
        "earns nor denies a tier; the bound in the definition is why that stays true, "
        "and the paragraph's copy of it is what a reader of the tier finds first")
    assert any("is not what earns a tier, and not having one is not what denies one"
               in s for s in earned), (
        "the earns/denies sentence was reworded by this round, which was told to leave "
        "it alone; its exact wording is what the #3979 nodes quote")
    assert any("index" in s.lower() for s in earned), (
        "the earns/denies sentence no longer names the index, so it reads as a general "
        "remark about tiers instead of the answer to the arm argument")


# ── #3877: any tree-size figure that names its root carries its date ──────────────
#
# #3408 dated the facts-tree size in the retag surfaces above and left the widening owed:
# the same undated figure lived on in skills no rail read. `skills/groundskeeper-survey/`
# sized "the facts tree" a sixth low with no date (77,470 files measured 2026-11-07), and
# `skills/nightly-reflection-config/` timed an `rg` over `~/obsidian/backlog` beside an
# undated count of its `.md` files. The ruling (#3408's owed-check, on #3877) is to
# widen, keyed on a NAMED ROOT, so the deltas a review flagged (a count that "ran N files
# stale", a sweep that "deleted N files") stay out: a size is a claim about a tree, and
# a sentence that names no tree is not one. The seeds below spell both deltas out.
#
# A named root is a path under `~/lloyd-data` or `~/obsidian` (either spelling of home,
# or `$DATA_ROOT`/`$LLOYD_DATA`), or "facts tree", which names exactly one root
# (`~/lloyd-data/_pipeline/vault-derived/facts`) in this corpus's own words. Broader
# nouns ("vault", "store", "corpus") were measured over every skill and task file on
# 2026-11-25 and add only sentences that are not tree sizes, so they are not keys.
# The figure shape and the date shape are the retag rail's own (`_TREE_SIZE_FIGURE`,
# `_ISO_MEASUREMENT_DATE`), and so is the grain (`_prose_chunks`: sentence for markdown,
# line for a repo `tests/` file); none of the retag-scoped functions above is changed.

_NAMED_TREE_ROOT = re.compile(
    r"~/(?:lloyd-data|obsidian)\b"
    r"|/home/[A-Za-z0-9_.-]+/(?:lloyd-data|obsidian)\b"
    r"|\$\{?(?:DATA_ROOT|LLOYD_DATA)\b"
    r"|\bfacts[ -]tree\b", re.I)


def _vault_skill_and_task_surfaces(vault: Path | None = None) -> dict[str, str]:
    """Every `~/obsidian/skills/*/*.md` and `~/obsidian/autonomy/*.md`, by vault path.

    `*/*.md`, not `*/SKILL.md` (#4845 clause 3). #4829 folded whole sections out of two
    over-cap bodies into sibling files under the same directory — vault `ade619f91` moved
    the `## Guardrails` tail of `nightly-reflection-config` into `guardrails.md`, and vault
    `a4adb6ff2` moved `nightly-reflection-knowledge-write`'s Step 2.5 into its own sibling —
    and a rail that enumerates only the bodies reads moved prose as DELETED prose. That is
    the 2026-11-22 class rule ("a folder-skill fold blinds the guards that read only
    `*/SKILL.md`") arriving in a module that had not been widened.

    One level, deliberately, and not `**`: on 2026-12-04 a further 245 files sit at
    `skills/*/*/*.md` — 46 of them inside visible skill folders (`references/`, `templates/`,
    `reviews/`), the rest under `skills/.archived/` — and those are bundle contents and
    archived trees rather than spill siblings. `tests/skill_folder.py`'s own reader likewise
    enumerates `folder.glob("*.md")`, one level, so grading deeper would scan a corpus the
    landing rails do not see. Pathlib's `*` does reach a dotted directory, and the corpus
    keeps the one file at `skills/.archived/openclaw-subliminal-context.md`; that single file
    is why a shell `ls` count of the same glob reads one lower than the floor below.
    `test_the_skill_surface_glob_takes_each_folder_one_level_deep` pins the shape on a corpus
    this node writes; the count floor in the live node is what says the glob still matches
    the real vault.
    """
    vault = vault or (Path.home() / "obsidian")
    paths = sorted((vault / "skills").glob("*/*.md")) + sorted(
        (vault / "autonomy").glob("*.md"))
    return {str(p.relative_to(vault)): p.read_text(encoding="utf-8") for p in paths}


def _undated_named_root_tree_size_defects(texts: dict[str, str]) -> list[str]:
    """Each tree-size figure in a unit that names a root and carries no ISO date."""
    defects: list[str] = []
    for name, text in texts.items():
        grain = "line" if name.startswith("tests/") else "sentence"
        for chunk in _prose_chunks(name, text):
            if not _NAMED_TREE_ROOT.search(chunk) or _ISO_MEASUREMENT_DATE.search(chunk):
                continue
            for m in _TREE_SIZE_FIGURE.finditer(chunk):
                defects.append(
                    f"{name} sizes a named tree at {m.group(0)!r} with no measurement date "
                    f"in the same {grain}, so nothing tells a reader when it stopped being "
                    f"true: {chunk[:160]!r}")
    return defects


def _dated_named_root_tree_sizes(texts: dict[str, str]) -> dict[str, list[str]]:
    """What a date-stripping seed is allowed to strike: each tree-size figure sitting in a
    unit that names a root AND carries its ISO date, by surface.

    The mirror of `_undated_named_root_tree_size_defects` with one test the other way round,
    and the reason a live seed can say what it struck instead of only that it went red. A
    seed cuts dates out of a file; if that file carries no dated figure beside a root, the
    seed strikes nothing and its assertion can never fire. That is exactly what happened to
    the config seed below when vault `ade619f91` folded the dated backlog count out of
    `nightly-reflection-config`'s body into its sibling: the corpus-wide assertion stayed
    empty, the seed went red, and nothing in the failure said the file had simply moved. As
    measured 2026-12-04 the struck figure is the backlog count in
    `skills/nightly-reflection-config/guardrails.md`, dated 2026-11-04.
    """
    struck: dict[str, list[str]] = {}
    for name, text in texts.items():
        hits: list[str] = []
        for chunk in _prose_chunks(name, text):
            if not _NAMED_TREE_ROOT.search(chunk) or not _ISO_MEASUREMENT_DATE.search(chunk):
                continue
            hits.extend(m.group(0) for m in _TREE_SIZE_FIGURE.finditer(chunk))
        if hits:
            struck[name] = hits
    return struck


def test_the_named_root_tree_size_finder_ignores_deltas_and_reads_dates():
    """#3877 clauses 2-4, on text this node writes: the finder fires on an undated size
    of a named tree, at the grain it claims, and on nothing else.

    The two deltas are the false-positive class the ruling keyed on a root to keep out,
    and they stay quiet here whatever the vault says. The live-tree half runs over the
    repo surfaces the retag rail already reads (§Canonicalize, this file and
    `tests/test_retag_untagged_facts.py`), which are in the round's own tree, so the gate
    grades it; the vault half is the `@live_vault` node below.
    """
    clean = {
        "skills/x/SKILL.md": (
            "Measured 2026-11-25: `cd ~/lloyd-data/_pipeline/vault-derived && find facts "
            "-type f | wc -l` gives 84,726 files. Repairs ran and the count ran 3,816 files "
            "stale. The sweep deleted 4,000 files. A ~63k-file pile with no root is not a "
            "size of anything this rail can name."),
    }
    assert _undated_named_root_tree_size_defects(clean) == [], (
        "the finder fired on a dated size or on a root-less delta: "
        f"{_undated_named_root_tree_size_defects(clean)}")

    seeds = {
        "a root-named size with its date stripped": (
            {"skills/x/SKILL.md": "Run in `~/obsidian/backlog` (3,800 `.md` files) it hangs."},
            "'3,800 `.md` files'"),
        "the facts tree sized with no date": (
            {"skills/x/SKILL.md": "The scan walks a ~63,000-file facts tree for an hour."},
            "'63,000-file'"),
        "a k-rounded size of a data-root path": (
            {"autonomy/9-x.md": "The store at $DATA_ROOT/sessions holds 12k files today."},
            "'12k files'"),
        "a date one sentence away does not excuse the figure": (
            {"skills/x/SKILL.md": "Counted 2026-11-25. The tree at ~/lloyd-data/facts "
                                  "holds 84,726 files."},
            "'84,726 files'"),
        "a test-file docstring line is graded line by line": (
            {"tests/test_x.py": '"""Doc.\n\n~/obsidian/backlog holds 3,800 files.\n'
                                'Dated 2026-11-25 on the next line.\n"""\n'},
            "same line"),
    }
    for label, (texts, expect) in seeds.items():
        defects = _undated_named_root_tree_size_defects(texts)
        assert any(expect in d for d in defects), (
            f"the seed {label!r} produced {defects}, in which nothing names {expect!r} — "
            "the finder is not reading what this seed planted")

    assert _undated_named_root_tree_size_defects(_repo_surfaces()) == [], (
        "a repo surface sizes a named tree with no date beside it: "
        f"{_undated_named_root_tree_size_defects(_repo_surfaces())}")


def _dates_stripped(text: str) -> str:
    """One surface with every ISO measurement date replaced — the shape a seed strikes.

    Built from `_ISO_MEASUREMENT_DATE.pattern` rather than a re-typed literal, so the seed
    and the finder cannot drift apart: a date shape the finder starts recognising and the
    stripper does not would leave every live seed striking nothing, which is the failure
    #4845 caught by hand.
    """
    return re.sub(_ISO_MEASUREMENT_DATE.pattern, "recently", text)


def test_the_skill_surface_glob_takes_each_folder_one_level_deep(tmp_path):
    """#4845 clause 3, on a corpus this node writes: which files count as surfaces.

    The live node's count floor can only say the glob matches at least N files; it cannot
    say WHICH, and the widening turns on exactly that. Four shapes are pinned here, none of
    them visible from a denominator: a spill sibling must count alongside its body (the move
    #4829 made, and the blind spot that reddened #4845), a `.md` deeper than one level must
    NOT count (the `skills/<name>/references/` class the landing rails never read), the
    `autonomy/` leg must survive the widened glob rather than being swallowed by it, and the
    body itself must still count. Pathlib's `*` reaching a dotted directory is pinned too,
    because it is the one file of difference between this count and a shell `ls` of the same
    glob on today's vault.
    """
    for rel in ("skills/alpha/SKILL.md", "skills/alpha/guardrails.md",
                "skills/alpha/references/deep.md", "skills/alpha/sub/README.md",
                "skills/beta/SKILL.md", "skills/.archived/spilled.md",
                "autonomy/9-beta.md"):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"surface {rel}\n", encoding="utf-8")

    surfaces = _vault_skill_and_task_surfaces(tmp_path)
    assert sorted(surfaces) == [
        "autonomy/9-beta.md",
        "skills/.archived/spilled.md",
        "skills/alpha/SKILL.md",
        "skills/alpha/guardrails.md",
        "skills/beta/SKILL.md",
    ], f"the corpus read was {sorted(surfaces)}"
    assert surfaces["skills/alpha/guardrails.md"] == "surface skills/alpha/guardrails.md\n", (
        "the sibling was read but not under the text it holds, so a seed aimed at it would "
        "be grading the wrong bytes")


@live_vault
def test_every_skill_and_task_dates_a_tree_size_that_names_its_root():
    """#3877 clauses 1-4, widened by #4845: the corpus, and the seeds that prove it is read.

    `@live_vault` like the retag node above: `~/obsidian/skills/` and
    `~/obsidian/autonomy/` are trees a round does not control, so the gate deselects this
    node and the run named in the round report judges it. The seeds mutate a dated figure in
    a live file and must come back red, which is the proof the finder reads the files it
    claims to and not only the text the node above writes.

    Two #4845 clauses live here. The corpus is every `skills/*/*.md` and `autonomy/*.md`
    (clause 3 — `tests/skill_folder.py`'s one-level rule, so a section folded out of an
    over-cap body is still graded), and the config seed is cut against
    `skills/nightly-reflection-config/guardrails.md`, the file that actually carries the
    dated backlog count today (clause 4). Which file a seed is cut against is itself a claim,
    so it is checked rather than asserted: each seed's target must carry a dated
    root-named figure (`_dated_named_root_tree_sizes`), the defect it produces must name one
    of THAT file's own figures rather than any figure, and the body the seed left behind must
    now be inert — the reading that made this node red, and the control that stops the seed
    being quietly re-pointed back at it.
    """
    surfaces = _vault_skill_and_task_surfaces()
    assert len(surfaces) >= 390, (
        f"only {len(surfaces)} skill and task files were read — the globs stopped matching, "
        "and a rail over an empty corpus is green by construction. Measured 2026-12-04: 392 "
        "(332 files under skills/*/*.md — 221 bodies and 111 spill siblings — plus 60 task "
        "files under autonomy/*.md). Re-measure with "
        "`ls ~/obsidian/skills/*/*.md ~/obsidian/autonomy/*.md | wc -l`, which reads one "
        "lower because the shell skips the dotted directory pathlib counts")
    defects = _undated_named_root_tree_size_defects(surfaces)
    assert defects == [], "\n".join(defects)

    groundskeeper = "skills/groundskeeper-survey/SKILL.md"
    config_body = "skills/nightly-reflection-config/SKILL.md"
    config_guardrails = "skills/nightly-reflection-config/guardrails.md"

    assert _undated_named_root_tree_size_defects(
        {config_body: _dates_stripped(surfaces[config_body])}) == [], (
        f"{config_body} now yields a defect once its dates are stripped, so the fold this "
        "node reads through has been undone and the config seed below is aimed at a body "
        "that carries its figure again — re-point it there rather than delete it")

    struck = _dated_named_root_tree_sizes(surfaces)
    seeds = {
        "the groundskeeper facts-tree size with its date stripped": groundskeeper,
        "the backlog size in the rg timing with its date stripped": config_guardrails,
    }
    for label, key in seeds.items():
        assert key in struck, (
            f"{key} carries no dated tree size beside a named root, so the seed {label!r} "
            "strikes nothing and grades nothing: re-point it at the file that does carry one. "
            "This is how the config seed read after vault `ade619f91` folded the figure out "
            "of the body into its sibling — red on the seed, green on the corpus")
        mutated = _dates_stripped(surfaces[key])
        assert mutated != surfaces[key], f"the seed {label!r} perturbed nothing"
        found = _undated_named_root_tree_size_defects({key: mutated})
        assert found, (
            f"{label!r} produced no defect, so the rail does not read {key} the way it "
            "claims to")
        assert any(repr(fig) in d for d in found for fig in struck[key]), (
            f"the seed {label!r} went red on a figure it did not strike: {key} dates "
            f"{struck[key]!r} beside a named root, and the defects were {found}")


# ── #4588 — #24's second function is stated where the grouping axis is stated ──

#: The hyphenated spelling of the orphaned skill's name, and nothing else. The doc's
#: other references to this work are prose ("nightly vault-maintenance pass") and the
#: run-log path (`~/obsidian/memory/vault-maintenance/`), neither of which contains the
#: hyphens, so a count of this token counts the ownership claim itself rather than every
#: sentence that mentions vault maintenance.
ORPHAN_SKILL = "nightly-vault-maintenance"

#: The command the doc prints so a reader can re-derive the ownership claim without
#: taking its word for it. Matched as literal text: the point of clause 3 is that a
#: dated claim ships with the thing that re-measures it.
ORPHAN_SKILL_QUERY = "grep -h '^skill_name:' ~/obsidian/autonomy/*.md | sort -u"


def _functions_row_cells(label: str) -> list[str]:
    """One §The functions row, split into its cells as written.

    `_table` deliberately reads the Jobs cell only, because membership is the question
    it asks. Clause 1 targets the row's `What it is for` cell — the sentence that *is*
    the grouping axis — so this needs the whole row.
    """
    rows = [ln for ln in _text().splitlines() if ln.startswith(f"| [{label}](")]
    assert len(rows) == 1, (
        f"§The functions has {len(rows)} rows labelled {label!r}, expected exactly one")
    return [c.strip() for c in rows[0].strip().strip("|").split("|")]


def _orphan_ownership_defects(text: str) -> list[str]:
    """What the orphaned-skill claim must carry, returned as defects rather than asserts.

    A function, not inline assertions, so the node below can replay it over mutated
    copies of the doc: a claim-check that cannot be made to red by stripping the date
    out of the sentence it reads is a claim-check that only ever reports green.
    """
    out: list[str] = []
    hits = text.count(ORPHAN_SKILL)
    if hits != 1:
        out.append(f"the skill name is spelled {hits}x in the doc; clause 3 wants the "
                   "ownership claim stated once, not restated in two sections")
    carriers = [p for p in text.split("\n\n") if ORPHAN_SKILL in p]
    if len(carriers) != 1:
        out.append(f"{len(carriers)} paragraphs carry the skill name, expected 1, so "
                   "there is no single place to correct when the board moves")
        return out
    flat = _flat(carriers[0])
    if ORPHAN_SKILL_QUERY not in flat:
        out.append("the paragraph names the orphaned skill without printing the command "
                   f"that re-derives it ({ORPHAN_SKILL_QUERY!r})")
    if not re.search(r"measured 20\d\d-\d\d-\d\d", flat):
        out.append("the orphaned-skill claim carries no `measured YYYY-MM-DD` date, so a "
                   "reader cannot tell how stale the 53-values figure is")
    if "no live autonomy task declares it" not in flat:
        out.append("the paragraph never states the finding itself — that no live "
                   "autonomy task declares the skill")
    if not re.search(r"returns (\d+) values across the (\d+) id-prefixed task files", flat):
        out.append("the claim states no re-measurable figures (the value count beside "
                   "the id-prefixed task-file count), so the live node cannot dispute it")
    return out


def test_the_functions_build_the_graph_row_states_both_halves_of_24s_run():
    """#4588 clause 1: the axis row names the maintenance half, roster unmoved.

    §The functions is where the doc says what each group is *for*, and this row read
    "turn documents and trajectories into facts and typed edges" — true of #51, true of
    #74, true of half of #24. The other half is Step 4 of `skills/autonomy-data-pipeline/
    SKILL.md`: frontmatter validation (Task 5.3) then a structure review (Task 5.4),
    logged into `~/obsidian/memory/vault-maintenance/`. #24's Role cell inside §Build the
    graph already names that pass (HEAD 161eeb06 did it), but a Role cell sits below the
    axis, so whoever consulted the table still could not learn that a job in this group
    rewrites vault frontmatter six times a day.

    The roster must not travel with the prose. Adding #24 to §Bound entropy's heading or
    Jobs cell is caught by
    `test_every_membership_table_still_names_its_ids_exactly_once_and_counts_agree`
    ("ids spelled twice inside one membership surface"), so the fix is a clause in the
    `What it is for` cell and exactly one `#24` in the Jobs cell, which is what this
    node pins from both sides.
    """
    cells = _functions_row_cells("Build the graph")
    assert len(cells) == 3, f"the Build the graph row parsed to {len(cells)} cells: {cells}"
    jobs, purpose = cells[1], cells[2]

    assert _ids(jobs) == ["#24", "#51", "#74"], (
        f"the Jobs cell reads {jobs!r} — the roster is #24 #51 #74 with #24 spelled once")

    fleet = {i for ids, _ in _table(FUNCTIONS_HEADER).values() for i in ids}
    named = [i for i in _ids(purpose) if i in fleet]
    assert not named, (
        f"the `What it is for` cell rosters a job ({named}); the axis sentence describes "
        "what a group is for and is not a second place to list members")

    lost = [p for p in ("facts", "typed edges") if p not in purpose]
    assert not lost, f"the row lost the half of the axis it always stated: {lost}"
    missing = [p for p in ("vault-maintenance", "frontmatter", "structure review")
               if p not in purpose]
    assert not missing, (
        f"the row still hides #24's second function ({missing} absent from {purpose!r}); "
        "a reader of the axis cannot see that this group's fact-extraction job also runs "
        "the nightly vault-maintenance pass")
    assert "second function" in purpose and "axis" in purpose, (
        f"the row states the pass without saying it is outside the grouping criterion "
        f"({purpose!r}), which reads as if maintenance were what the group is for")

    gained = {row: ids for row, (ids, _) in _table(FUNCTIONS_HEADER).items()
              if not row.startswith("[Build the graph]") and "#24" in ids}
    assert not gained, (
        f"#24 was rostered into a second function group as well: {sorted(gained)}")


def test_bound_entropy_names_the_job_running_its_frontmatter_function_from_another_group():
    """#4588 clause 2: the other half-owner says so, without joining the roster.

    This group is defined by vault hygiene and conformance, yet the only job that
    *changes* frontmatter and structure nightly is #24, rostered under Build the graph —
    so the function is split across two groups that each state a different criterion
    ("the only jobs that create edges and entities" versus "stop the stores rotting or
    growing without limit"), and the section a reader of §Bound entropy consults for the
    owner of nightly vault work said nothing about it.

    One sentence has to carry both halves of the ruling, because the pair is the point:
    naming #24 as the performer without saying it stays under Build the graph reads as a
    re-shelving this item forbids and the membership guard reds. The roster is therefore
    re-read here, not merely asserted in prose.
    """
    bound = _group_section("Bound entropy")
    want = [s for s in _sentences(bound)
            if "#24" in s and "frontmatter" in s and "structure" in s
            and "rostered under" in s and "Build the graph" in s]
    assert want, (
        "§Bound entropy names no single job as running this group's frontmatter/structure "
        "work from another group *while staying rostered under Build the graph* — the two "
        "halves in one sentence, or the paragraph reads as a re-shelving "
        f"({[s[:70] for s in _sentences(bound) if '#24' in s]})")

    h = re.search(r"^## Bound entropy: (.+)$", _text(), re.M)
    assert h, "there is no `## Bound entropy: ...` group heading to read the roster from"
    assert "#24" not in _ids(h.group(1)), (
        f"#24 was added to the §Bound entropy heading ({h.group(1)!r}); the membership "
        "guard reds an id listed in two groups")
    row_ids = _table(FUNCTIONS_HEADER)[
        next(k for k in _table(FUNCTIONS_HEADER) if k.startswith("[Bound entropy]"))][0]
    assert "#24" not in row_ids, (
        f"#24 was added to the §Bound entropy Jobs cell ({row_ids}); that is the "
        "re-shelving the item rules out, not the correction")
    member_rows = [ln for ln in bound.splitlines() if ln.startswith("| #24 |")]
    assert not member_rows, (
        f"#24 gained a row in §Bound entropy's own ID table ({member_rows[0][:60]}), "
        "which rosters it there while the tables refuse to")


def test_the_doc_states_once_which_skill_has_no_task_owner_and_how_to_re_derive_it():
    """#4588 clause 3: the orphaned skill, stated once, dated, and re-measurable.

    The function #24 Step 4 performs has a skill of its own —
    `skills/nightly-vault-maintenance/SKILL.md`, `status: active` — and no task that
    declares it, which is why fix-direction (b) is a ruling rather than a doc edit: there
    is no task-level owner to move the work to. A claim about a live board rots the way
    every other figure in this doc rots, so the sentence carries its measurement date and
    the command that re-derives it.

    Replayed over three seeds after the live check, because a defect list that nothing can
    make non-empty is a green light bolted to the tree.
    """
    text = _text()
    defects = _orphan_ownership_defects(text)
    assert defects == [], "\n".join(defects)

    seeds = {
        "the measurement date stripped": (
            lambda t: re.sub(r"measured 20\d\d-\d\d-\d\d", "measured recently", t)),
        "the re-derivation command stripped": (
            lambda t: t.replace(f"`{ORPHAN_SKILL_QUERY}`", "the skill_name census")),
        "the claim restated in a second paragraph": (
            lambda t: t + "\n\nSee `skills/" + ORPHAN_SKILL + "/SKILL.md`.\n"),
    }
    for label, mutate in seeds.items():
        mutated = mutate(text)
        assert mutated != text, f"the seed {label!r} perturbed nothing"
        assert _orphan_ownership_defects(mutated), (
            f"{label!r} produced no defect, so the claim-check does not read the "
            "date, the command and the single statement it claims to")


@live_vault
def test_the_orphan_skill_claim_still_matches_the_live_board():
    """#4588 clause 3's fact half: the figures and `status: active` re-measured.

    `@live_vault` because it reads `~/obsidian` — the gate deselects it and the round
    report judges it, same split as `test_validate_tasks_emits_no_doc_membership_warning_for_any_id`.
    The figures are recomputed in Python over the same file set the printed command globs
    (`*.md` under `autonomy/`, id-prefixed ones counted as task files), so a nightly that
    claims a skill without deleting the task that names it goes red here rather than
    leaving the doc's number stranded.
    """
    import sys
    sys.path.insert(0, str(ROOT))
    from app.data_root import vault_root

    board = vault_root() / "autonomy"
    if not board.is_dir():
        pytest.skip(f"{board} is not on this box, so the board cannot be read")
    files = sorted(p for p in board.iterdir() if p.suffix == ".md")
    assert files, f"{board} holds no markdown at all, so nothing was counted"
    declared = {re.match(r"^skill_name:\s*(\S+)", ln).group(1)
                for p in files for ln in p.read_text().splitlines()
                if ln.startswith("skill_name:")}
    task_files = [p for p in files if re.match(r"\d+-", p.name)]
    assert len(task_files) >= 40, (
        f"only {len(task_files)} id-prefixed task files — the board read came up near-empty")

    m = re.search(r"returns (\d+) values across the (\d+) id-prefixed task files",
                  _flat(_text()))
    assert m, "the doc's orphaned-skill claim states no figures to check"
    assert _num(m.group(1)) == len(declared), (
        f"the doc says the skill_name census returns {m.group(1)} distinct values; the "
        f"live board declares {len(declared)}")
    assert _num(m.group(2)) == len(task_files), (
        f"the doc says {m.group(2)} id-prefixed task files; the live board has "
        f"{len(task_files)}")
    assert ORPHAN_SKILL not in declared, (
        f"a task now declares `skills/{ORPHAN_SKILL}/SKILL.md`, so the function has an "
        "owner and the doc sentence is the stale one")

    skill = vault_root() / "skills" / ORPHAN_SKILL / "SKILL.md"
    assert skill.is_file(), f"{skill} is gone, so the doc points at a deleted skill"
    assert re.search(r"^status:\s*active$", skill.read_text(), re.M), (
        f"{skill} is no longer `status: active`, which is what made the missing owner "
        "worth an item rather than a deletion")


#: Keys that were arms of the published index and were retired out of it. Every one left
#: prose behind naming it as live, and each needed a separate sweep (#4169 retired
#: `automod_scorecard` on 2026-11-16 and #4323 had to file the doc sync three days later),
#: which is why the absence is asserted over a SET of retired keys rather than over the one
#: key this round moved.
RETIRED_ARM_KEYS = ("automod_scorecard", "uptake_probe")


@live_vault
def test_job_100_vault_carriers_count_what_the_publisher_declares():
    """#4656 clause 5, against the live vault. Two files under `~/obsidian` described an
    arm the publisher no longer declares, and no repo-side node could see either: the job
    note enumerates the arm table a round edits in `~/lloyd`, and one skill instructed its
    nightly run to execute a command that was measured to exit 3 and write no table. The
    repo half of that seam has a node (`test_the_instrument_index_row_counts_eight_arms_...`
    derives the row's spelled count from `INSTRUMENTS`); this is the vault half of the same
    boundary, and it fails on the vault as it stood when #4656 was filed.

    Everything is derived, nothing typed. Run by hand from the worktree with

        ~/lloyd/.venvs/lloyd/bin/python -m pytest \\
            tests/test_autonomy_jobs_doc_claims.py::test_job_100_vault_carriers_count_what_the_publisher_declares -q
    """
    import sys

    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from scripts import eval_instrument_index as eii
    from app.data_root import vault_root

    # The two `~/obsidian` carriers that describe job #100's arm table. The repo doc's #100
    # row is graded against the tuple by
    # `test_the_instrument_index_row_counts_eight_arms_and_the_lag_journal_names_its_reader`;
    # these are outside the repo, and `vault_root()` is env-overridable, so they resolve here
    # the way every other live-vault node in this file resolves them.
    job_100_note = vault_root() / "autonomy" / "100-eval-instrument-index-daily.md"
    nightly_skill_dir = vault_root() / "skills" / "nightly-reflection-knowledge-write"

    assert job_100_note.is_file(), f"{job_100_note} is gone; the job's note is its doc"
    note = _flat(job_100_note.read_text(encoding="utf-8"))

    # 1. The roster: every live arm is named, and no retired one is.
    for key in eii.INSTRUMENTS:
        assert f"`{key.key}`" in note, (
            f"the note no longer names the declared arm `{key.key}`, so a reader of the "
            f"job cannot tell what the publisher reads ({len(eii.INSTRUMENTS)} arms)")
    for key in RETIRED_ARM_KEYS:
        assert key not in note, (
            f"`{key}` is retired out of INSTRUMENTS but the note still names it, the gap "
            "#4323 had to sweep after #4169")

    # 2. The count word, from the tuple rather than from a cardinal in this file.
    word = _ARM_COUNT_WORDS.get(len(eii.INSTRUMENTS))
    assert word, f"the publisher declares {len(eii.INSTRUMENTS)} arms; spell the word"
    assert f"{word} instruments" in note, (
        f"the note counts its arms with a word that is not {word!r}, so the note and "
        f"`INSTRUMENTS` disagree by one arm and nothing but this node can see it")

    # 3. No rotating line citation into a module every round edits: `:1339` sat here
    # pointing at `_fitness_series` while the sentence meant the arm concat, and a reader
    # who followed it got the wrong function with no error.
    cited = re.findall(r"eval_instrument_index\.py:\d+", note)
    assert not cited, (
        f"the note cites the publisher by line number ({', '.join(cited[:3])}); a line "
        "number moves under every edit above it — name the function instead")

    # 4. The nightly skill: the store stays readable, the dead refresh command goes.
    assert nightly_skill_dir.is_dir(), f"{nightly_skill_dir} is gone"
    skill_text = "\n".join(p.read_text(encoding="utf-8")
                           for p in sorted(nightly_skill_dir.rglob("*.md")))
    assert "scripts.uptake_probe" not in skill_text, (
        "the nightly skill again instructs a run to invoke the uptake probe, which exits "
        "3 on the spent label corpus and writes no table (#4656)")
    assert "eval/uptake/uptake-" in skill_text, (
        "the skill stopped naming the store it reads — the reader is what survives the "
        "arm's retirement, so this absence means the node is reading the wrong file")
    assert "exits 3" in skill_text, (
        "the skill never says why the table cannot be refreshed, so the next run will go "
        "looking for the command again")


# ── #4706 — the wiring locator picks the diagram, not the first mention ──────

#: The §The wiring heading, which is the unique anchor the seeds below hang on.
WIRING_HEADING = "### The wiring, which this layout no longer carries"

#: A §Review-log-shaped seed: the slice key quoted in a sentence about the locator, and the
#: command that measured it in a fence beneath the quote. The live doc already holds the
#: sentence half of this shape — the §Review-log entry recording #4094 quotes the key and
#: then discusses the count beside it — and a review entry that shows its measuring command
#: is what adds the fence. Seeded ABOVE §The wiring it moves a first-occurrence cut off the
#: diagram and onto the quoted command, which is the whole point of the seed.
_QUOTE_WITH_FENCE = (
    'Review note: the locator keys on "' + WIRING_EDGE_PHRASE + '", and this is how the '
    "count beside it was measured:\n\n"
    "```\ngrep -cF 'the key above' architecture/autonomy-jobs.md\n```\n\n")

#: The words that say something occurs exactly once, wherever it is said of. Deliberately not
#: bound to any subject: the subject is what `_claims_the_key_is_unique` ties it to, and a
#: pattern pre-bound to a subject's wording is a check on phrasing rather than on a claim.
_UNIQUE_CLAIM = re.compile(r"\b(?:occurs?|appears?) exactly once\b")

#: The claim #4706 removed from `_diagram_edges.__doc__`, reassembled at import time from two
#: adjacent literals so that no spelling of the check can ever be its own subject. It is the
#: witness that the pattern above matches something: a scan whose only evidence is the absence
#: it forbids reports a zero just as loudly when it matches nothing at all.
_UNIQUE_CLAIM_PROOF = "it occurs exactly once in the d" "oc"


def _claims_the_key_is_unique(doc: str) -> bool:
    """Whether a docstring claims THIS locator's key is unique, as opposed to something else's.

    Both halves have to be in the same docstring, in either order. This file says "exactly
    once" of write tiers, of a note's mentions and of a heading's slug, and every one of those
    is true and has nothing to do with the wiring diagram; a blanket ban on the words would
    fail those and teach the next round to edit the check instead of the prose.
    """
    return WIRING_EDGE_PHRASE in doc and _UNIQUE_CLAIM.search(doc) is not None


def _this_file_docstrings() -> list[tuple[str, str]]:
    """Every docstring in this file, as `(what owns it, text)`, parsed rather than grepped.

    `ast` and not a read of the raw source because the thing #4706 clause 4 forbids is a claim
    a docstring MAKES about this locator's key, and raw text cannot tell that claim apart from
    the same words used of some other key — this file genuinely says "exactly once" of write
    tiers (`:5287`), of a note's mentions (`:4561`) and of a heading string (`:8173`). A
    walk also reaches the private and nested functions a `globals()` sweep cannot see.
    """
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    found: list[tuple[str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            doc = ast.get_docstring(node, clean=False)
            if doc:
                found.append(("the module" if isinstance(node, ast.Module) else node.name, doc))
    return found


def _named_diagram_failure(msg: str) -> list[str]:
    """What a locator's failure message owes the reader, as the strings it must contain.

    Clause 2 of #4706 is about wording, not about raising: a bare `IndexError` and a message
    that names neither the key nor the file leave the next round to rediscover which of the
    doc's two mentions the cut took.
    """
    problems: list[str] = []
    if WIRING_EDGE_PHRASE not in msg:
        problems.append(f"does not quote the slice key {WIRING_EDGE_PHRASE!r}")
    if DOC.name not in msg:
        problems.append(f"does not name the file it searched ({DOC})")
    if "arrow" not in msg.lower():
        problems.append("does not say it was looking for `#id ─► #id` arrows")
    return problems


def test_diagram_edges_follows_the_arrow_bearing_fence_not_the_first_mention():
    """#4706 clause 1, on two seeded copies of the live doc read through the live helper.

    Two seeds, because the two ways to get this wrong are each green on one of them. A
    first-occurrence `split(key, 1)` — what was here — takes the above-seed's quoted command
    for the diagram. Taking the LAST occurrence, the fix #4529 rejected for the digester
    skill's heading, takes the below-seed's quoted picture, and passes on the live doc
    because today's second mention happens to stand below the diagram. Each control states
    which rule the seed kills, so a pass here means the helper disagrees with both of them
    rather than that the seeds changed nothing.
    """
    live = _text()
    want = _diagram_edges(live)
    assert WIRING_ARROW.findall(live), (
        "the live doc yields no `#id ─► #id` arrows at all, so there is no edge set to "
        "compare a seed against — this node would pass on an empty helper")

    above = live.replace(WIRING_HEADING, _QUOTE_WITH_FENCE + WIRING_HEADING, 1)
    assert above != live, f"the seed did not land on {WIRING_HEADING!r}, so it seeded nothing"
    assert above.index(WIRING_EDGE_PHRASE) < above.index(WIRING_HEADING), (
        "the seeded quote does not stand above §The wiring, so it cannot distinguish a "
        "first-occurrence cut from the arrow-bearing-fence rule")
    first_block = above.split(WIRING_EDGE_PHRASE, 1)[1].split("```", 2)[1]
    assert not WIRING_ARROW.findall(first_block), (
        f"the fence a first-occurrence cut lands on bears arrows ({first_block[:60]!r}), so "
        "this seed cannot show the old cut chose the wrong block")

    below = live + ('\nReview note, later: the page still says "' + WIRING_EDGE_PHRASE
                    + '", read off\n\n```\n#99 ─► #100   superseded picture, quoted\n```\n')
    last_block = below.rsplit(WIRING_EDGE_PHRASE, 1)[1].split("```", 2)[1]
    assert WIRING_ARROW.findall(last_block), (
        "the below-seed's fence bears no arrows, so it cannot show a last-occurrence cut "
        "choosing a quoted picture over the live one")

    assert _diagram_edges(above) == want, (
        "a quote of the wiring sentence above §The wiring moved the locator off the "
        "diagram: it reads "
        f"{sorted(_diagram_edges(above) - want)} extra and misses {sorted(want - _diagram_edges(above))} "
        "— which mention stands first is an accident of how the doc grew")
    assert _diagram_edges(below) == want, (
        "a §Review-log quote of the wiring sentence below the diagram moved the locator off "
        "the live picture — the log is dated history, and its fences quote commands")


def test_a_doc_whose_diagram_is_gone_fails_with_a_named_message_not_indexerror():
    """#4706 clause 2, on two seeds of the live doc, each reachable by one ordinary edit.

    §NO_FENCE is the sentence surviving while its diagram does not: delete or rewrap the
    fenced block and there is no fence left after the key, which is exactly where the cut
    that was here raised a bare `IndexError` — the control below runs that old expression to
    show it still does. §QUOTE_ONLY is the sentence retyped while the §Review-log quote of it
    stands: the key then survives only where it is quoted, and every fence after it holds a
    command rather than arrows. Both must come back as a message naming the key, the file and
    what was being looked for. Neither catches `IndexError`, so a regression to the old crash
    fails this node with that traceback rather than passing.
    """
    live = _text()

    no_fence = live[:live.index("```", live.index(WIRING_EDGE_PHRASE))]
    assert WIRING_EDGE_PHRASE in no_fence, "the seed cut the sentence away as well as the fence"
    assert "```" not in no_fence[no_fence.index(WIRING_EDGE_PHRASE):], (
        "a fence still follows the key in the no-fence seed, so it no longer reaches the "
        "branch with nothing to cut")
    with pytest.raises(IndexError):
        no_fence.split(WIRING_EDGE_PHRASE, 1)[1].split("```", 2)[1]      # the cut, as it was
    with pytest.raises(AssertionError) as no_fence_caught:
        _diagram_edges(no_fence)

    quote_only = live.replace(WIRING_EDGE_PHRASE, "`depends_on` edges are listed below", 1)
    assert quote_only != live, "the retype matched nothing, so it seeded nothing"
    assert WIRING_EDGE_PHRASE not in quote_only.split("## Review log", 1)[0], (
        "the live half still mentions the key, so this seed is not the quote-only case it "
        "is supposed to be")
    with pytest.raises(AssertionError) as quote_only_caught:
        _diagram_edges(quote_only)

    for label, caught in (("diagram deleted", no_fence_caught),
                          ("phrase surviving only as a quote", quote_only_caught)):
        problems = _named_diagram_failure(str(caught.value))
        assert not problems, (
            f"the {label} seed failed with a message that {'; '.join(problems)}: "
            f"{caught.value}")


def test_diagram_edges_reads_the_text_it_is_handed_and_defaults_to_the_live_doc():
    """#4706 clause 3: `text=None`, the `_probes_section` shape #4529 landed for the skill.

    A parameter rather than a write, because the doc is a live file every round edits and
    every seed above is a copy: the reader under test must be the one the callers use, run
    over text the node owns. The synthetic doc also pins the chain lookahead on its own, and
    carries no §Review log, so it exercises the whole-file fallback the live doc never needs.
    """
    before = DOC.read_bytes()
    live = _text()
    params = inspect.signature(_diagram_edges).parameters
    assert "text" in params, (
        "_diagram_edges takes no text parameter, so a seeded doc can only be tested by "
        "writing architecture/autonomy-jobs.md out from under every other node here")
    assert params["text"].default is None, (
        f"`text` defaults to {params['text'].default!r} rather than the live read, so the "
        "three callers would silently grade a fixture instead of the committed doc")

    mini = ("Twelve `depends_on` edges exist and **five of them now cross a function "
            "boundary**, so they are written down here instead:\n\n"
            "```\n#1 ─► #2   one hop\n#3 ─► #4 ─► #5   a chain\n```\n")
    assert _diagram_edges(mini) == {("#1", "#2"), ("#3", "#4"), ("#4", "#5")}, (
        "the helper read the live doc rather than the text it was handed, or lost the "
        f"second hop of the chain: {sorted(_diagram_edges(mini))}")
    assert _diagram_edges() == _diagram_edges(live) == _diagram_edges(None), (
        "the default read, an explicit None and the live text handed in disagree, so the "
        "callers and the seeds are not running the same reader")
    assert DOC.read_bytes() == before, (
        "architecture/autonomy-jobs.md changed on disk while these nodes ran — the "
        "parameter exists so that no seed ever has to write it (#4706)")


def test_no_docstring_claims_the_wiring_phrase_occurs_exactly_once():
    """#4706 clause 4: the helper's prose tells the truth about the second mention.

    The false claim and the second occurrence landed together in `cfd772ed`, which is how it
    survived: the sentence reads as the reason the locator is safe, so a reader who checked it
    found one mention above the diagram and concluded the docstring was right — the other one
    is 2,200 lines lower, inside §Review log, quoting the sentence to record that the count
    beside it had gone stale. `_diagram_edges.__doc__` now says which mention it skips and
    why, and every other docstring in this file is held to the same rule.

    Held to it by tie, not by wording. The clause forbids claiming THE PHRASE occurs exactly
    once; a scan that forbids the words "occurs exactly once in the doc" outright would go red
    on a true sentence about some other locator's key, which this file writes as a matter of
    course — the negative witness below is that sentence. Comments are out of scope for the same
    reason: nothing in a comment binds the words to a subject, and the promise clause 4 keeps is
    the one a docstring makes about a named key.
    """
    assert _UNIQUE_CLAIM.search(_UNIQUE_CLAIM_PROOF), (
        "the reassembled false claim does not match the pattern meant to find it, so the "
        "scan below cannot go red and its zero means nothing")
    assert _claims_the_key_is_unique(f"{WIRING_EDGE_PHRASE}: {_UNIQUE_CLAIM_PROOF}"), (
        "the tied predicate does not fire on the false claim said OF THIS KEY, so the scan "
        "over this file's docstrings could never go red and its zero would mean nothing")
    assert not _claims_the_key_is_unique(
        f"the §Ingest heading {_UNIQUE_CLAIM_PROOF.removeprefix('it ')}"), (
        "the tied predicate fires on an exactly-once claim that does not name the wiring slice "
        "key, so it is a word ban and not a claim check: it would go red over a true sentence "
        "about some other locator's key — which is the failure that made #4706 scope this scan "
        "by tie rather than by wording, in the same file that already says the words of write "
        "tiers, of a note's mentions and of a heading's slug")

    docstrings = _this_file_docstrings()
    assert len(docstrings) > 100, (
        f"the walk recovered only {len(docstrings)} docstrings from this file, which has "
        "hundreds, so it is not reading the file and its zero below would mean nothing")
    claiming = sorted({owner for owner, doc in docstrings if _claims_the_key_is_unique(doc)})
    assert not claiming, (
        f"{claiming} claim this locator's slice key occurs exactly once. It does not: the "
        "phrase stands in the doc's live prose AND in a §Review-log entry quoting that prose, "
        "both written by `cfd772ed`, and that is the reason the locator picks a mention by its "
        "following fence rather than by which mention came first (#4706)")

    doc = _diagram_edges.__doc__ or ""
    assert "Review log" in doc, (
        "the helper's docstring no longer names the §Review-log mention, so the next reader "
        "has no way to know which of the doc's mentions this rule exists to skip")
    assert "skip" in doc, (
        "the docstring names §Review log without saying what the locator does about it")


#: The three nodes that grade the doc through `_diagram_edges`, by symbol. Named here rather
#: than discovered, so that a consumer disappearing is a red node instead of a scan that
#: quietly got shorter; by symbol rather than by line, because a line number is only a claim
#: about where this file happened to be cut on the day it was written.
WIRING_CONSUMERS = (
    "test_the_no_dependency_count_is_the_fleet_minus_the_edges_the_doc_draws",
    "test_the_wiring_sentence_and_its_diagram_still_declare_every_verified_edge",
    "test_the_seven_add_no_dependency_edge_and_the_fleet_arithmetic_moves_once",
)


def _calls_to(name: str, node: ast.AST) -> list[ast.Call]:
    """Every call to the bare module-level function `name` beneath `node`, as ast nodes."""
    return [call for call in ast.walk(node)
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
            and call.func.id == name]


def test_the_wiring_consumers_still_read_the_committed_doc_and_still_pass():
    """#4706 clause 5: the three dependency nodes keep their call, their bodies and their greenness.

    Giving the locator an optional `text` is exactly the opening a consumer needs to start
    grading a string instead of `architecture/autonomy-jobs.md`: `_diagram_edges()` takes the
    live read, `_diagram_edges(some_text)` may not, and every caller downstream is handed the
    same set of tuples either way. So this pins the call each consumer makes — zero arguments,
    the only shape that can read the committed doc — and then the thing the clause actually
    claims, by running the three nodes here through the same reader the seeds above drive with
    text of their own. The pass has to be unmarked, which is why the decorators are graded too:
    a skip or an xfail would make "the consumers still pass" true of a node that never ran.

    Measured at dispatch on 2026-11-30, this file runs 1 failed / 206 passed end to end under
    `-m "not live_vault"`. The one failure is
    `test_validate_tasks_emits_no_doc_membership_warning_for_any_id`: a live task file (`#112`)
    missing from both membership tables, which this diff neither touches nor is able to fix,
    and which the gate's `tests` rung books as a pre-existing failure under item #4710. That
    pair of figures is a dated dispatch measurement, not a number the next reader inherits —
    the clause's "green end to end" is this file apart from that single node, and the rung is
    what re-measures it on the commit being graded.
    """
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    defined = {func.name: func for func in ast.walk(tree)
               if isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef))}

    missing = [name for name in WIRING_CONSUMERS if name not in defined]
    assert not missing, (
        f"{missing} is no longer a node in this file, so the three consumers clause 5 is "
        "about are not the three pinned here")

    for name in WIRING_CONSUMERS:
        calls = _calls_to("_diagram_edges", defined[name])
        assert calls, (
            f"{name} no longer reads the wiring diagram through `_diagram_edges`, so the "
            "dependency count it grades is being checked against something else and the "
            "rewritten locator was never graded against it (#4706)")
        handed_text = [call for call in calls if call.args or call.keywords]
        assert not handed_text, (
            f"{name} hands `_diagram_edges` a text argument at line(s) "
            f"{[call.lineno for call in handed_text]}. A consumer grading a string has stopped "
            "checking the committed doc: the fleet arithmetic in §The functions would be true "
            "of a fixture while the doc it names said nothing of the kind (#4706)")

    decorated = {name: [ast.unparse(d) for d in defined[name].decorator_list]
                 for name in WIRING_CONSUMERS if defined[name].decorator_list}
    assert not decorated, (
        f"{decorated} carries a decorator, and a skip or xfail on a consumer would make 'the "
        "three consumers pass' a claim about a node that never ran")

    broke: list[str] = []
    for name in WIRING_CONSUMERS:
        try:
            globals()[name]()
        except AssertionError as exc:
            broke.append(f"{name}: {exc}")
    assert not broke, (
        "a consumer of the rewritten locator fails with its own body unchanged, which is the "
        "regression #4706 exists not to ship:\n" + "\n".join(broke))


def test_the_cadence_string_move_left_the_module_provenance_and_the_watch_cells():
    """#4886 clause 3: the cadence string's tail moved and nothing beside it did.

    Three surfaces were right about #105 before that edit and have to be right after it. The
    module docstring's `(#3418)` is provenance for the item that ordered the census — #3418
    closed on 2026-11-01 and the citation is history, so a narrowing that took it along with the
    stale string is a different defect from the one #4886 fixed, which was a cadence string
    routing a live, twice-dispatched weekly run at a closed item. The §Watch row's Freq cell and
    `WATCH_JOBS[105]` are the doc-side and test-side halves of the same claim, and the node
    named in clause 3 refuses to let the second become a frozen field. A widening of #4886 into
    any of the three lands here, and so does a narrowing that edited too much.

    Control: the agreement is also checked against a module value whose first token was moved,
    so a comparison that could not notice a disagreement is caught rather than trusted.
    """
    from scripts.maintenance import check_health_census as chc

    shipped = chc.CADENCE.split(" ")[0]
    assert "(#3418)" in (chc.__doc__ or ""), (
        "the module docstring lost its `(#3418)` provenance. That citation records which item "
        "ordered the census; #4886 struck only the cadence string that routed the live weekly "
        "run there, and the two are not the same text")

    # The row's own Freq cell, extracted the way the node above extracts it — the table is
    # `| ID | Freq | Job | Reads | Writes | Must not |`, so the cell is index 1 of a stripped
    # row, not a raw offset into the pipes.
    cells = [c.strip() for c in _watch_row("#105").strip().strip("|").split("|")]
    cell = cells[1]
    assert cell == shipped == WATCH_JOBS[105][0], (
        f"the #105 cadence disagrees across its three surfaces: §Watch Freq {cell!r}, "
        f"WATCH_JOBS[105] {WATCH_JOBS[105][0]!r}, shipped CADENCE's first token {shipped!r} — "
        "the doc and the module are telling different stories about how often this runs")

    # The shipped constant with its first token swapped and its tail kept: if the equality above
    # can notice this, it can notice the doc drifting from the module, which is the drift it is
    # here for. `_watch_105_frozen` is a helper inside another node's body, so the edit is made
    # here rather than borrowed.
    moved = "fortnightly" + chc.CADENCE[len(shipped):]
    assert moved != chc.CADENCE and moved.split(" ")[0] != cell, (
        f"seeding 'fortnightly' over the shipped token produced {moved!r}, which still matches "
        f"the §Watch cell {cell!r} — the comparison above graded a fixture that cannot disagree")


# ── the scheduled-task ceiling, and the ruling that keeps it ────────────────────
#
# #4948's owed entry ended in a ruling with no round to write it down: keep
# `workers.sources.scheduled-task.max_duration_seconds` at 3600 rather than lift the ceiling
# of all 63 scheduled tasks to fit one measurement, and reach for the detached launch
# instead. The number was already legible in the file — #102's roster row says "1.5-2.5 h
# against the pool's 3570 s cap" — but a figure inside one task's row answers only for that
# task, and the key itself appeared nowhere, which is exactly how a later round comes to
# re-derive the question and answer it by editing config. So the four nodes below grade the
# prose #4983 adds: that it names the key and the value `config.yaml` really carries, that
# its 3570 is still what the live margin derives and that a longer declared timeout is
# clamped rather than honoured, that it records the ruling and the remedy it chose, and that
# it defers the mechanism to architecture/autonomy.md instead of growing a second copy.

CEILING_KEY = "workers.sources.scheduled-task.max_duration_seconds"
CEILING_VALUE = 3600
CEILING_EFFECTIVE = 3570


def _ceiling_raw() -> str:
    """The one block of the doc that names the ceiling key, unflattened."""
    blocks = [b for b in re.split(r"\n\s*\n", _text()) if "max_duration_seconds" in b]
    assert blocks, (
        "autonomy-jobs.md names no `max_duration_seconds` anywhere, so the cap every "
        "scheduled run is clamped to has no home in the document that schedules them; "
        "#4983's whole deliverable is that the key and the ruling sit where a round adding a "
        "long task will read them")
    assert len(blocks) == 1, (
        f"the ceiling key appears in {len(blocks)} blocks, so the doc carries {len(blocks)} "
        "accounts of one cap and only one of them can be the current one")
    return blocks[0]


def _ceiling_block() -> str:
    """That block with the doc's 88-column wraps rejoined."""
    return _flat(_ceiling_raw())


def test_the_ceiling_block_names_the_key_and_the_value_config_yaml_carries():
    """The key, in full, beside the number the config file really has.

    Acceptance clause 1, and the reason the node reads config rather than trusting the
    sentence: a roster line that names a value the config has moved off is worse than no
    line, because it reads like an answer.
    """
    import yaml

    block = _ceiling_block()
    assert CEILING_KEY in block, (
        f"the ceiling paragraph does not spell out {CEILING_KEY}; 'the pool cap' is not "
        "greppable, and #4983 exists so that nobody greps for nothing and re-derives the "
        "question")
    assert str(CEILING_VALUE) in block, (
        f"the paragraph names the key but not the {CEILING_VALUE} it is configured to")

    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    real = cfg["workers"]["sources"]["scheduled-task"]["max_duration_seconds"]
    assert int(real) == CEILING_VALUE, (
        f"config.yaml sets the key to {real}, not {CEILING_VALUE}: the paragraph and the "
        "ruling are about a value that has moved, and the prose was never going to survive "
        "that quietly — this assert is the thing that notices")
    assert str(int(real)) in block, (
        f"the paragraph states a configured value other than the live {real}")

    # The control that makes naming the key the deliverable rather than the number: the
    # figure was in this file before #4983, inside one task's row, and it stopped nobody.
    said_3570 = [ln for ln in _text().splitlines() if "3570" in ln]
    assert said_3570, "the number 3570 has left the file, so #102's row has been re-cut"
    assert not any("max_duration_seconds" in ln for ln in said_3570), (
        "a table row now carries the key as well as the figure, so the single-block guard "
        "above is measuring two surfaces and the roster's row has become the authority the "
        "paragraph is supposed to be")


def test_the_ceiling_block_derives_3570_from_the_live_margin_and_clamps_a_longer_task():
    """3570 is arithmetic the code still performs, and a bigger `timeout_seconds` loses.

    Acceptance clause 2. The margin is read out of `app/autonomy.py` rather than written
    here twice, and the clamp is checked as an expression: the paragraph promises a task
    cannot raise its own ceiling, which is true only while the dispatch is a `min`.
    """
    src = (ROOT / "app" / "autonomy.py").read_text(encoding="utf-8")
    found = re.search(r"_POOL_TIMEOUT_MARGIN\s*=\s*(\d+)", src)
    assert found, (
        "app/autonomy.py no longer defines _POOL_TIMEOUT_MARGIN, so the 30 seconds the "
        "paragraph subtracts is prose with no constant behind it")
    margin = int(found.group(1))
    assert margin == 30 and CEILING_VALUE - margin == CEILING_EFFECTIVE, (
        f"the ceiling is now {CEILING_VALUE} - {margin} = {CEILING_VALUE - margin}, and the "
        f"paragraph says {CEILING_EFFECTIVE}")
    block = _ceiling_block()
    assert str(CEILING_EFFECTIVE) in block, (
        "the paragraph names the key but never the bound it clamps to")
    assert "59.5 minutes" in block and CEILING_EFFECTIVE / 60 == 59.5, (
        f"{CEILING_EFFECTIVE} s is {CEILING_EFFECTIVE / 60} min, so the paragraph's '~59 min' "
        "reading needs re-figuring")

    clamp = re.search(r"max\(60,\s*min\(declared_timeout,\s*int\(max_duration\)\s*-\s*"
                      r"_POOL_TIMEOUT_MARGIN\)\)", src)
    assert clamp, (
        "app/autonomy.py's dispatch timeout is no longer max(60, min(declared_timeout, "
        "cap - margin)); the paragraph tells a round adding a task that its timeout_seconds "
        "is clamped down rather than honoured, and that stopped being true the moment the "
        "min went away")
    assert max(60, min(7200, CEILING_VALUE - margin)) == CEILING_EFFECTIVE, (
        "a 7200 s declared timeout no longer lands on the ceiling, so the clamping the "
        "paragraph promises is not what the clamp does")
    for want in ("clamped down", "rather than honoured"):
        assert want in block, (
            f"the paragraph lost {want!r}, the half of clause 2 that tells a task author its "
            "own timeout_seconds does not lift the cap")


def test_the_ceiling_block_records_the_ruling_and_the_detached_remedy():
    """Keep 3600, and launch detached — with the fence claim checked against the fence.

    Acceptance clause 3. The paragraph's case for existing is that the protection is thin,
    so the thinness is verified rather than asserted: if the leaf ever gains a real fence,
    this node stops the round that would otherwise have to re-argue the ruling from nothing.
    """
    from scripts.automod import spec as _deny

    block = _ceiling_block()
    assert "stays at 3600" in block, (
        "the paragraph no longer records the ruling as a ruling; a figure without a verdict "
        "attached is what a future round re-litigates")
    assert "#4948" in block, (
        "the ruling lost its parent, so nobody can ask what it was a ruling about")

    leaf = "max_duration_seconds"
    assert leaf not in _deny.CONFIG_DENIED_KEYS, (
        f"CONFIG_DENIED_KEYS now denies {leaf!r}, so the key IS fenced and the paragraph's "
        "'neither of the two places a gate refuses a config edit' is the old story — the "
        "ruling needs re-arguing on the new fence, not this sentence carried forward")
    assert leaf in _deny.CONFIG_LOOP_SOURCE_LEAVES and "autocode" in _deny.CONFIG_LOOP_SOURCES, (
        "the leaf is no longer fenced under the loop's own three sources, so the paragraph's "
        "narrower claim — fenced there, not here — has lost its positive half and would be "
        "true of nothing")
    assert "scheduled-task" not in _deny.CONFIG_LOOP_SOURCES, (
        "scheduled-task joined CONFIG_LOOP_SOURCES, which is the fence the paragraph says "
        "does not exist; the keep-at-3600 prose has been overtaken by a real control")

    assert "config_value" in block and "drill" in block, (
        "the paragraph dropped what an edit there actually costs — a `config_value` path "
        "arms the gate's drill rung — and without that it reads as though the key were free")

    assert "setsid nohup" in block and "later pass" in block, (
        "the remedy is gone, leaving a prohibition with no alternative: the ruling is that a "
        "run over the ceiling is launched detached and read on a later pass")
    for tid in ("102", "117"):
        assert f"#{tid}" in block, (
            f"the paragraph stopped citing task #{tid}, one of the two jobs that live by this "
            "remedy rather than by a raised ceiling")
        assert re.search(rf"\| #{tid} \|", _text()), (
            f"#{tid} is not a roster row, so the precedent the remedy leans on is not the "
            "job the fleet actually runs")


def test_the_ceiling_block_is_prose_that_defers_the_mechanism_to_autonomy_md():
    """Where it sits, and what it refuses to duplicate.

    Placement and non-duplication are the two ways this edit could have been wrong while
    passing the clause nodes: as a new table row it would have disturbed the roster's graded
    shape, and as a second mechanism section it would have created a document that can
    disagree with [[autonomy]] about a clamp the code owns.
    """
    raw = _ceiling_raw()
    assert not any(ln.startswith("|") for ln in raw.splitlines()), (
        "the ceiling note has become a table row; the roster's shape and counts are graded "
        "elsewhere and this claim belongs in prose")
    at = _text().index("max_duration_seconds")
    head = max(_text().rfind("\n## ", 0, at), _text().rfind("\n### ", 0, at))
    heading = _text()[head:head + 80].splitlines()[1]
    assert heading.startswith("## What the fleet actually costs"), (
        f"the ceiling note now sits under {heading!r}; #4983 named the preamble or the cost "
        "section because those are what an author of a long task reads before the table")

    block = _ceiling_block()
    assert "[[autonomy]]" in block and "Two timeouts" in block, (
        "the paragraph no longer points at the mechanism, so the reader of the roster has "
        "only this sentence to go on and the next question is where the rest of it lives")
    mech = (ROOT / "architecture" / "autonomy.md").read_text(encoding="utf-8")
    assert "Two timeouts, and the thirty seconds between them" in mech, (
        "architecture/autonomy.md no longer has the section the paragraph defers to, so the "
        "pointer is dead and the mechanism has no home")
    for owned in ("max(60", "source_max_duration_seconds"):
        assert owned not in block, (
            f"the roster now restates the mechanism ({owned!r}), which [[autonomy]] owns and "
            "`tests/test_autonomy_timeout.py` pins; two copies of a clamp are two ways to be "
            "wrong")


# ── #5208 — the #106 row states what a red drift alarm OBLIGES ──────────────────
#
# Before #5208 the row said only what the probe must never do, so every run that
# printed `ALARM: published paired_check set is below the ledger` — 26 of the 39
# rows recorded in its journal up to 2026-12-14T14:38Z — deferred to #3304, and
# #3304 is `status:
# done`: a closed item is not an owner, so the alarm had no consequence and no cadence
# and the row was noise with an exit code. The ruling now lives in prose, and prose a
# reader can delete is prose nobody keeps: this node is the fixture that falsifies it,
# and it fails in BOTH directions — a row that drops the obligation, and a row that
# takes the forbidden shortcut (lift the bound or widen the trigger) to get green.

_SKILL_ROOTS = [Path.home() / "obsidian" / "skills", ROOT / "skills"]
_SKILL_SLUG = "published-maxima-probe-daily-record"

_DRIFT_OBLIGATION = (
    "What a red drift alarm now obliges",          # the ruling, named as a ruling
    "re-publishing the paired constant pair beside their own new ledger stamps",
    "never obliges a change to the 1,600 ms bound",  # the bound stays a decision
    "only a ruling moves",
    "one red row is the whole notification",         # the cadence, named not scheduled
    "never a widened threshold and never a lifted bound",
)


def _probe_row() -> str:
    """#106's own row in §Watch the machinery, flattened."""
    heading = _WATCH_SECTION.search(_text())
    assert heading, (
        f"§Watch the machinery is gone, so {_PROBE_ID}'s row cannot be found to check "
        "what its drift alarm obliges")
    section = _text()[heading.start():].split("\n## ", 1)[0]
    rows = [ln for ln in section.splitlines() if ln.startswith(f"| {_PROBE_ID} |")]
    assert len(rows) == 1, (
        f"§Watch the machinery holds {len(rows)} rows for {_PROBE_ID}; exactly one is owed")
    return _flat(rows[0])


def test_the_published_maxima_row_states_the_consequence_of_a_drift_alarm():
    """#5208 clause 5: a red drift row has a named consequence, in the repo's prose.

    Two surfaces carry the ruling: this document's {_PROBE_ID} row and the job's skill
    at `skills/published-maxima-probe-daily-record/SKILL.md`. Both must say the same
    thing, because the daily run reads the skill and a human triaging the alarm reads
    this row — and #5208's own history is the reason: 26 red rows over 26 days each
    deferred to a closed item, and the item's text described that deferral as unowned
    rather than as an instruction.

    The assertion is scoped to what a red DRIFT row means (published < ledger max with
    `over_bound_count` 0), not to the budget alarm, which is a different report with a
    different answer: a drift alarm re-publishes figures beside new stamps and may not
    touch the 1,600 ms bound, which #1247 fixed and which was re-declined on the
    2026-10-03, 2026-10-25 and 2026-12-14 reads.
    """
    row = _probe_row()
    for phrase in _DRIFT_OBLIGATION:
        assert phrase in row, (
            f"the {_PROBE_ID} row no longer states {phrase!r}: with the obligation gone, "
            "a red drift row is an exit code with no consequence, which is the state that "
            "let 26 consecutive rows defer to a closed item")

    # The forbidden shortcut, pinned absent: the row may not tell its reader to buy
    # green by moving either number the ruling holds fixed.
    obligation = row[row.index(_DRIFT_OBLIGATION[0]):]
    for shortcut in ("lift the bound", "raise the bound", "25 % margin", "margin rule"):
        assert shortcut not in obligation, (
            f"the obligation now offers {shortcut!r}: the bound is 1,600 ms and the "
            "trigger is margin-free by ruling, so the only permitted answer is a "
            "re-publish")
    assert "1,600 ms" in obligation and "no margin" in obligation, (
        "the obligation no longer names the bound it holds fixed and the margin-free "
        "trigger it refuses to widen, so a reader cannot tell a drift alarm from the "
        "budget alarm it is not")

    skill = next((root / _SKILL_SLUG / "SKILL.md" for root in _SKILL_ROOTS
                  if (root / _SKILL_SLUG / "SKILL.md").is_file()), None)
    if skill is not None:
        text = _flat(skill.read_text(encoding="utf-8"))
        for phrase in ("obliges", "re-publish", "1,600 ms", "red"):
            assert phrase in text, (
                f"the job's own skill no longer says {phrase!r} about a red row, so the "
                "run that raises the alarm is told something different from the document "
                "a human triages it against")
    else:
        # Not skipped: the skill is this job's operative instruction, and a vault move
        # that orphans it must read red here rather than silently reduce this node to
        # the repo half. Both roots are searched because a job's skill resolves from
        # the vault or, for a checkout without one, from the repo — the same pair
        # `tests/test_archived_skill_artifacts.py:63` walks.
        raise AssertionError(
            f"{_PROBE_ID}'s skill {_SKILL_SLUG}/SKILL.md is in neither root "
            f"{_SKILL_ROOTS}; the cadence's operative ruling has no home, and the row's "
            "obligation has nothing to agree with")
