---
segment: architecture
tags: [architecture, lloyd, autonomy]
type: reference
status: implemented
date: 2026-12-12
---

# The autonomy jobs

What each scheduled task is *for*. [[autonomy]] is the mechanism — the five
due-gates, the failure ladder, the deadline anchor, the run records; this
document is the fleet it dispatches, one entry per job, grouped by what the job
is trying to accomplish.

**Artifact paths.** Every bare `_pipeline/` in this document means `~/lloyd-data/_pipeline/`,
not a path under `~/lloyd`: runtime data left the code tree in `6426668b`, and
[[data-home]] owns the layout it moved to.

**The skill is the job.** A task file is frontmatter: a schedule, a set of
gates, and a `skill_name`. The procedure — the phases, the output contract, the
incident history, the standing non-findings — lives in the vault at
`~/obsidian/skills/<skill_name>/SKILL.md`, which `autonomy.run_task` loads as
the prompt. So changing *what a job does* is a vault edit that takes effect on
the next run with no deploy, and changing *what the scheduler will let it do* is
a code change in `~/lloyd`. The vault is a live shared tree with no PR path and
no gate: a saved file is a deploy, and the run after the save is the one that
sees it.

**This document deliberately does not restate the schedule.** Status, `last_run`,
`next_run`, `preferred_hours` and `failure_count` are on disk in the task file
and change nightly; a copy of them here would be wrong within a week, which is
exactly how [[autonomy]]'s own hand-maintained inventory of 19 tasks came to
describe four retired jobs. `GET /api/autonomy/tasks` is the live view, the
Autonomy tab renders it with each row's `blocked` reason, and
`python scripts/autonomy/validate_tasks.py` is the structural check. What is
written down here is the half that does not change on a nightly clock: what the
job is for, what it reads and writes, what it must not do, and what has already
gone wrong with it.

Jobs are numbered by their task id and that numbering is historical, not
ordered: ids run 24 through 119 or beyond, with gaps where tasks were retired
(2026-11-09). #119 prediction ledger weekly record is the newest in these tables,
rostered 2026-12-15 into
[Watch the machinery](#watch-the-machinery-91-92-93-94-95-96-97-99-100-101-102-103-105-106-107-109-112-113-114-115-116-117-118-119)
by the round behind backlog item #5235, which repaired the nine tests that landing its
task file had put red on `main` — the two `DOC_MEMBERSHIP` warnings this row now pays, the
one `DOC_SKILL_CENSUS` warning the hand-typed `skill_name` count further down this page had
aged into, the key-less-`max_retries` id list on `architecture/autonomy.md` that the new task
file joined, and the three `tests/test_prefetch_cost_eval.py` nodes whose pinned library size
its `skill_name` target's arrival moved from 217 to 218; #118 guardrail-shrink-watch daily
record was the newest before it,
rostered 2026-12-12 into the same group
by the round behind backlog item #5150, which repaired the six tests that landing its
task file had put red on `main` — the two `DOC_MEMBERSHIP` warnings that row paid, the
one `DOC_SKILL_CENSUS` warning that count had aged into, and the three prefetch nodes its
`skill_name` target's arrival moved from 216 to 217; #117 calibrate record run was the
newest before it,
rostered 2026-12-07 into the same group
by the round behind backlog item #4952, which repaired the four tests that landing its
task file had put red on `main` — the two `DOC_MEMBERSHIP` warnings that row paid, and
the two `eval/run_prefetch_cost_eval.py` figures its `skill_name` target moved; #116
constraint-conflict visibility arms was the newest before it, rostered
2026-12-06 into the same group
by the round that paid the `DOC_MEMBERSHIP` warnings its task file owed from the day it
was filed; #115 witness naming weekly record was the newest before it, rostered
2026-12-05 into the same group
by the round that gave `scripts/maintenance/witness_naming_report.py` the caller it shipped
without — the report had no job, no queue row and no unit on any surface, exactly the gap
#2858 filed for its sibling `gate_to_land_lag.py`; #114 tool quality weekly sweep was the
newest before it, rostered 2026-12-03 into the same group
by the round that gave the instrument index's `tool_quality` arm its writer; #113 funnel
census weekly record, the newest before it, joined that group on 2026-12-02 from the round
that gave the same index's `funnel_census` arm its writer; #112 loaded-memory dose-rate,
filed between the two, joined that same group on 2026-12-02 through
backlog item #4727, which paid the two `DOC_MEMBERSHIP` warnings it had owed since it was
filed. #111,
the entity-vector index rebuild, was the newest before #113 — filed by
backlog item #4021 at 21:05Z on 2026-11-09 with its row in both tables written in the same
round, so the `DOC_MEMBERSHIP` warning the two before it owed never opened, and armed by that
round's next commit, which moved `status` and nothing else; #110, the guardian daily-note
`dated:` sweep, was the newest before it — its task file entered the directory at 16:25Z on
2026-11-09, filed by backlog item #3999 through
`automod_vault_land` rather than the `autonomy_write_task` route, so no commit named it
as it was filed and the two `DOC_MEMBERSHIP` warnings it owed stayed open until #4010 paid
them the same day; #109, the behaviour-exhibit daily sweep, was the newest before it — its
task file entered the directory at 11:30Z on 2026-11-07, written by backlog item #3886
through an agent `Write` rather than the `autonomy_write_task` route, so no commit named it
as it was filed and the two `DOC_MEMBERSHIP` warnings it owed stayed open until that commit
paid them; #108, the SolidCraft repo sync, was the newest before it — its task file
entered the directory at 19:53 on 2026-11-03 through an agent `Write` rather than the
`autonomy_write_task` route, so no commit named it as it was filed and the two
`DOC_MEMBERSHIP` warnings it owed stayed open until #3746 paid them the same day;
#107, the scheduled-ceiling flip-gate daily record, was the newest before it — its task
file was filed by #3416 on 2026-11-01 and named in both tables on 2026-11-03 by #3738,
which is where the `DOC_MEMBERSHIP` warning it owed was closed; #106, the
published-maxima probe daily record, was the newest before it — its task file
and its skill were written by #3456 on 2026-11-01 and named in both tables by the same
commit, so the warning it owed was closed before it was ever
filed; #105, the check-health census weekly record, was the newest before it — its
task file entered the directory at 01:05 on 2026-10-31 and the two tables below
did not name it until #3633 that same day, which is how the `DOC_MEMBERSHIP`
warning got filed; #104, the ArtCraft repo sync, was the newest before it, filed
2026-10-29; #103, the code rules census weekly, was the id this note named
before that, filed 2026-10-19, and #102, the find-all arms run, the day before
that. #101, the
gate-to-land lag daily record, was the newest when this note last moved, filed on
2026-10-16 six hours after #100. Which ids are live is
`GET /api/autonomy/tasks`'s business, not this document's. Typing a ceiling here
has been wrong twice inside a week: the bound stopped at 85 while 86 was already
running nightly, #1102 corrected it to 86, and #87–#90 overtook that correction
inside three days; #91–#97 overtook the correction this paragraph carries between
2026-09-29 and 2026-10-11, and #98 and #99 overtook the one before it inside two
days — the second time the directory ran ahead of the sentence, and the second
time a node was the thing that said so. #100 and #101 overtook the correction
that pass typed within hours of it landing, which is the third time the directory
has run ahead of this sentence and the third time the membership node rather than
a reader was what said so. So the
range above is a floor, and the id it names carries the date it was the newest.

**A filed task and an armed task are two different things, and the two kinds of
statement below follow different ones.** The membership tables take the task
*directory* as their source of truth, because the directory is what dispatches: #98
is filed, so it already has its row in both tables and the counts beside those rows
include it. The dependency arithmetic follows the fleet that actually runs instead —
#98 declares `depends_on: 24` while it sits `status: draft`, so the wiring diagram
still draws the ten arrows #1520 verified and §The wiring keeps its own dated count.
Arming the job is what adds the eleventh arrow and moves that sentence one, and
sending a filed task to `up_next` is a dispatch-affecting edit, and #3464 narrowed what
that means for a round: `policy.first_arm_allowed` lets an unattended round land a task's
FIRST arm — a never-run, unparked file whose move carries `status` and no other dispatch
field, which is why a round's create lands `draft` and the arm that follows is a one-key
commit — and #4692 added the one `status` move the ENGINE writes itself,
`policy.engine_completion_allowed`, which exempts `in_progress` -> `up_next` only when one of
`last_run`/`last_attempt`/`updated` proves strictly later in the tree than at HEAD (a task
that commits the vault during its own run leaves HEAD holding a mid-run `in_progress`, and
without this the note is unlandable until the next run's unreviewed pre-flight commit clears
it). Every other dispatch-field move (`frequency`, `preferred_hours`, `depends_on`, any
cadence change on an armed task) and that same status pair with the stamps unmoved stay a
person's step. Which state an id is in is
`GET /api/autonomy/tasks`'s business, as above.

**Membership below is complete as of 2026-10-17, in both directions, and since
2026-10-13 that completeness is checked against the directory instead of
promised.** The seven task files #91 nightly
thinking-fidelity prevalence series, #92 vLLM prefix-miss daily, #93
step-conformance replay, #94 referential-integrity ledger, #95 mitigation drill,
#96 djev name-prior probe and #97 landed-outcomes daily record have their
entries, in [Watch the machinery](#watch-the-machinery-91-92-93-94-95-96-97-99-100-101-102-103-105-106-107-109-112-113-114-115-116-117-118-119).
#99 supply-chain inventory regen has one in that same group — a watcher whose
subject is the evidence the self-modification loop is judged on, and one that can
file a backlog item, which is why it sits beside #92–#94 rather than with the six
that only report. #100 eval instrument index publish and #101 gate-to-land lag
daily record join that group on the reporting side: each appends one dated row to
one JSONL outside this repo and neither files anything, and both are
`status: draft`, which is #98's precedent that a filed task earns its row before
an armed one.
#98 retag untagged facts has its row, and the reason a repaired-the-record job
belongs beside #48 rather than beside the watchers, under
[Canonicalize](#canonicalize-48-67-84-98).
The three paper digests #87 #88 #89 are gone from the tables below: each read
one named arXiv paper into exactly one knowledge note, was dispatched
interactively on 2026-09-24, and leaves no `87-*.md`, `88-*.md` or `89-*.md`
behind in `~/obsidian/autonomy/` or in its `_archived/` — a run record outliving
its task file does not make the job a fleet member. What *had* to change is the
reason both errors were possible: the two tables below are pinned to *each
other*, never to the directory, so a task file appearing in
`~/obsidian/autonomy/` failed nothing and a task file vanishing from it failed
nothing either. Backlog **#2631** closed that gap: two nodes in
`tests/test_autonomy_jobs_doc_claims.py` —
`test_every_id_the_membership_tables_name_has_a_task_file_or_a_retired_row` and
`test_every_live_task_file_is_named_once_in_each_membership_table` — now read
the task-file directory as the source of truth and fail on either direction, an
id the tables name with no `NN-*.md` behind it (unless that id's own row says it
is retired, which is how #36 stays listed with its file in `_archived/`) and a
live task file the tables omit. #2630 owns the content of this paragraph, which
is the same failure #1102 caught for #86, recurring for seven jobs, then for
#99 on the day #99 landed, and, in the
other direction, for three.

## The functions

| Function | Jobs | What it is for |
|---|---|---|
| [Ingest](#ingest-68-30-53) | #68 #30 #53 | turn outside signal into internal state |
| [Distil](#distil-38-42-39-40-47--56-57-58-83--54) | #38 #42 #39 #40 #47 · #56 #57 #58 #83 · #54 | read what we already have, write something more useful than the sum of it |
| [Build the graph](#build-the-graph-24-51-74) | #24 #51 #74 | turn documents and trajectories into facts and typed edges — plus, for one member of this group, the nightly vault-maintenance pass (frontmatter validation, structure review), a second function this row's axis does not otherwise describe |
| [Canonicalize](#canonicalize-48-67-84-98) | #48 #67 #84 #98 | make what is already stored agree with itself |
| [Queue the work](#queue-the-work-65-35-77) | #65 #35 #77 | decide what gets attention next |
| [Bound entropy](#bound-entropy-79-81-78-80-90-104-108-110-111) | #79 #81 #78 #80 · #90 · #104 · #108 · #110 · #111 | stop the stores rotting or growing without limit |
| [Measure](#measure-60-82-70-36-76-86) | #60 #82 #70 #36 #76 #86 | say whether any of it is working |
| [Watch the machinery](#watch-the-machinery-91-92-93-94-95-96-97-99-100-101-102-103-105-106-107-109-112-113-114-115-116-117-118-119) | #91 #92 #93 #94 #95 #96 #97 #99 #100 #101 #102 #103 #105 #106 #107 #109 #112 #113 #114 #115 #116 #117 #118 #119 | read the machinery the rest of the fleet runs on — session traces, the engine's log window, run records, loaded memory, the mitigations, the decision engine, the loop's own landings, the instrument index, the retrieval arms run, the shipped code rules, the published paired-check maxima, the flip gate's own ceiling reading, the loaded-memory dose and clearance rate, the exhibit rate and the tool-call quality rate swept from the session corpus, the weekly count of dated artifacts that still declare no capture instant, the weekly firing of the one constraint-conflict visibility arm that has never run, the one detached firing of the review grader's own calibration run over the 16 labelled cases, which has never been recorded, the daily count of the rounds whose gate recorded a `guardrail_shrink` finding, and the weekly publication of the autoresearch prediction ledger's hit rate beside its matched-chance baseline — and report what it looks like |

### Write authority is the fault line

Function is what a job means to do; **write authority is what it is permitted to
do when nobody is watching**, and it is the axis worth checking first before
changing any of these. Five tiers, covering every job the table above names. They
do not follow the function groups, and the top row is the least uniform of them:
writing a nightly reflection report, consolidating the skills library and
rewriting the entity store are all "durable state", and they sit side by side —
the row answers the permission question, never the size question.

**The unit of account, because "durable state" is what the rows are built out of
and the phrase defined nothing until #3335 put it here.** The permission above is
descriptive, not permissive: the rows record what a run leaves behind when nobody
is watching, not what some lane allows it to touch, and no row here is a grant or
the lack of one. `FILE_NOTE` = `{Write, vault_write}`
(`app/harness/capabilities.py:91`) is in every scheduled task's base set beside
`Bash` and `Edit` (`app/harness/capabilities.py:346`), and
`PROTECTED_WRITE_ROOTS` (`app/harness/protected_paths.py::PROTECTED_WRITE_ROOTS`) holds one vault
path, `lloyd/SOUL.md`, while `PROTECTED_SHELL_RO_ROOTS`
(`app/harness/protected_paths.py::PROTECTED_SHELL_RO_ROOTS`) adds `lloyd/USER.md` and
`lloyd/MEMORY.md` on the Bash lane — so every other vault path is
reachable by every job in this table, and a tier is something to read off a run,
not something a tool enforces. A write **is durable state** when it lands in a
store the fleet or a human reads back as the system's record: prose under
`knowledge/`, `memory/` or `backlog/`, a `SKILL.md` in the skills library, the
derived fact tree, or an appended row of a dated series under `~/lloyd-data/`
**only when a lane other than its own writer reads it back**. That second reader
has to be one that **acts**: the qualifying read is one a job or a person will
act on, meaning the artefact goes on to file a backlog item, promote a round, or
change some other lane's state. #100's eval instrument index **scores** a job row
and publishes a table nobody files, promotes or changes state on, so that scoring
is **not the read** that makes the writer's artefact durable state, and a row the
index scores keeps the tier the filing question gives it (#3979). It is **not**
durable state when it is a job's own scratch — a file under
`~/obsidian/skills/<skill>/scripts/` that the run rewrites for its own
bookkeeping, prunes on a timer, and reads back itself, consumed by nothing
downstream. **#68 is that case**, and it is the reason the definition is written
down rather than implied: Step 5 rewrites
`~/obsidian/skills/morning-brief-and-triage/scripts/state.json` — the ids already
surfaced, pruned to 24 h each cycle — on every cycle that surfaces or suppresses
an item, under the vault tree, and that write still earns it no row in the top
tier. The same test excludes a job's **`own series`**: a dated series that job
alone appends to, which nothing reads back but its own next run — #90's daily
`~/lloyd-data/_pipeline/metrics/corpus-shape-<date>.json`, read only as the
following night's diff base — so an `own series` is **not durable state**, and
that is what keeps #90 and the other trend recorders in the `Reports only` row
below rather than in the top one. The test is a property of the artefact —
which lanes read it back — and not of the root it lands under, so the same
question decides roots this clause never named, #101's journal under
`~/.local/state/lloyd-automod/` and #102's dated report in the checkout's
`eval/measurements/`, exactly as it decides `~/lloyd-data/`; a longer path list
would only relocate the gap. The unit is the reader, not the path: #47
rewriting a `SKILL.md` on that same tree *is* the top tier, because every later
run reads what it wrote. The five rows, each with the count beside it:

| Tier | Jobs | |
|---|---|---|
| Writes durable state unattended | #30 #53 · #38 #42 #39 #40 #47 #56 #57 #58 #83 #54 · #24 #51 #74 · #65 #35 #77 · #79 #81 #110 · #48 #98 #111 · #92 #93 #94 #99 #103 | 29 |
| Injects expiring context unattended | #68 | 1 |
| Proposes; an operator applies | #67 #84 | 2 |
| Reports only | #60 #82 #70 #78 #80 #36 #86 #90 · #91 #95 #96 #97 · #100 #101 #102 · #104 #105 #106 #107 · #108 · #109 · #112 #113 · #114 · #115 · #116 · #117 · #118 · #119 | 29 |
| Acts on the fleet itself | #76 | 1 |

The rows answer "may it write while nobody is watching", not "how much may it
write". **#48 is in the top tier because it does write** — aliases, edge
rewrites and moved fact files, every night — and what holds that to name-shape
variants is the guard rail layer described under
[Canonicalize](#canonicalize-48-67-84-98), not the tier. Its group mates split
the same way the heading's own table says: #67 and #84 stay in the propose row
because they stop at a file of proposals, and #98 joins #48 at the top because
it rewrites fact files on the same tree unattended the moment anyone arms it.

Two consequences the function grouping makes visible and the chain grouping did
not:

- **The most heavily verified group is the only one whose verification is what
  stands between a scheduled run and a write, and the group with the most write
  authority has the least of it.** Canonicalize carries the semantic gates, the
  unanimous-verdict rule and the guard rails that downgrade a questionable merge
  to alias-only — and #48's scheduled run *applies*: nightly, unattended, the
  mechanical CASE/PUNCT tiers, under the #990 ruling. So the rails are the
  boundary there rather than a plan-mode default, and the 2026-08-22 wipe
  (12,131 edges) and the 2026-09-03 151-merge incident — both unattended applies
  — are why the rails are strict rather than advisory. #67 and #84 propose into
  a file and stop. Distil writes
  `lloyd/USER.md`, `config.yaml` and the skills library with none of that
  apparatus. `workers/evidence.py` is the correction and the scheduler module
  `app/autonomy.py` is where its pilot set lives (`EVIDENCE_PILOT_TASK_IDS =
  frozenset({24, 38, 39, 40, 42, 53, 56})` at `app/autonomy.py:3919` in that module, pinned by
  `tests/test_worker_evidence.py`) — 7 of the 23 jobs that write durable state
  unattended. #53 Documentation Digester joined on 2026-10-09 (#2482), the first
  widening since #902 scoped the pilot to the reflection chain: that job's run of
  2026-10-09 filed a `priority: high` backlog item (#2478) over an audit database, a
  table and a row count that have never existed on this box, and emitted no claims
  block at all — so there was nothing for the verifier to refute, which is exactly the
  hole the widening closes. #24 Data Pipeline and #56 Nightly Trajectory Extraction
  joined on 2026-10-14 (#2675), the two writers #902 had named as the same shape one
  step out: #24 is 6x-daily and its own activity line is a per-run count
  (`files_processed=133 facts=4969 failed=1048` on 2026-10-13) that had never been
  bound to disk, and #56 writes one dated JSONL per day of session tool-call
  trajectories and states how many sessions it wrote every run. #81 QMD Index
  Maintenance is held out by that same ruling rather than overlooked: what it would
  claim is the qmd embedding index's own state, which none of the four check kinds
  reads, so scoring it would be a false negative and not a gap.
  The pilot has verdicts now: since
  #945 copied each run's `claims` key through `workers/sources/scheduled_task.py`
  into the pool, `workers/pool.py` grades the claims as the run record is
  written. On 2026-09-26 `GET /api/autonomy/health?days=7` reported 22 claims
  checked, 22 verified, 0 refuted and 0 insufficient, from 4 runs that carried a
  bundle: #38 2 runs 11 claims, #39 1 run 6 claims, #40 1 run 5 claims. All of
  them verified and none refuted is the state to write down, and it is the weaker
  claim: a pilot that has never rejected a claim has not yet shown that it can.
- **Nothing watches the deciders.** #65, #35 and #77 all direct future effort —
  what gets researched, what reaches `up_next`, and how the board reads when it is
  counted (#77 touches no file: see §Queue the work) — and no job
  in Measure covers decision quality. #76 watches task *health*, which is a
  different question.

### The wiring, which this layout no longer carries

Grouping by chain had one advantage this grouping gives up: the layout was the
dependency graph. Twelve `depends_on` edges exist and **five of them now cross a
function boundary**, so they are written down here instead (measured
2026-11-16; the two lowest lines are the ones this page had never drawn — see
§Review log):

```
#38 ─► #42 ─► #39 ─► #40 ─► #47     distil, wholly inside
#56 ─► #57 ─► #58 ─► #83            distil, wholly inside
#56 ─► #51                          distil ──► build
#24 ─► #48 ─► #74                   build ──► canonicalize ──► build
#24 ─► #98                          build ──► canonicalize
#81 ─► #82                          bound entropy ──► measure
```

The last line is the interesting one, and it is a genuine finding rather than an
artifact of the regrouping: **the graph pipeline alternates writing with
canonicalizing**, which is exactly why #74 declares `depends_on: 48` — it must
re-type edges only after the names under them have settled. Under the chain
grouping those three jobs sat in one list and the alternation was invisible.

41 of the 53 tasks (2026-11-16) declare no dependency at all: twelve jobs name a
parent, one each, and those twelve are exactly the arrows drawn above. The convention is in the sentence because the fleet has two defensible
denominators and a diagram has to pick one: this count is **every task file
`GET /api/autonomy/tasks` parses, drafts included** — 53 files, 12 of them naming a
parent, 53 − 12 = 41. The armed-only view is 49 files with 11 declarers, #98 being
`status: draft`; the drawing counts #98's edge anyway, because a `depends_on` is
enforced by `app/autonomy.py`'s `_dependency_refusal` the moment its child is armed
and a draft's file sits in the same directory whether or not it fires, so an edge
that becomes real on arming belongs in the picture rather than waiting for it.

The pair moved by two since it was last re-measured (2026-10-12), and the arrows
moved by two as well — #82 (`nightly-retrieval-eval`) has declared `depends_on: 81`
since the vault commit `a01fa34f` on 2026-10-29 and #98 has declared `depends_on: 24`
since its own file arrived, and neither was ever drawn, which is how an edge stays
true for two weeks while the picture meant to index it says nothing. None of #91–#97
declares a parent, and neither #100, #101, #102, #103, #104, #105, #106, #107 nor
#108 does, so naming those arrivals in the membership tables moves no arrow and no
number here — the 41 and the 53 are the fleet the route parsed on the day the
sentence was written, and a job entering these tables is not a job entering that
count.

### Two holes in the wiring

Both were measured against the reflection chain, both are properties of the
mechanism and apply to every edge above:

- **An upstream that resolves to nothing used to satisfy `depends_on`
  vacuously — closed 2026-09-19 by #558.** `_is_dependency_met` returned True
  when the id found no task, and until item #870 landed (2026-09-11) that
  swallowed far more than a typo: dispatch resolved against
  `_all_runnable_tasks()`, which kept only `up_next`, `in_progress` and
  `failed`, so a `paused` or `draft` upstream was *invisible* and unblocked
  everything below it — while the Mission Control board, resolving against every
  parsed task, printed `waiting on #N` for that same task in the same second.
  `dependency_resolution_set()` is the one set both surfaces read now, and an
  upstream that exists on disk blocks whatever its status. The narrow case #870
  deliberately left open — an id with no file behind it, which has no
  `last_run` to measure — is now held too: it is read as NOT met and logged, on
  Alan's ruling of 2026-09-13, with `stale_bypass_hours` as the escape. The one
  status that still passes is `failed`, whose last SUCCESS is a real artifact.
  So a chain whose upstream id is a typo stops rather than silently consuming
  nothing, which is what inverted the nightly chain on 2026-09-08.
- **An empty-but-successful run is indistinguishable from a dead one.** A run's
  status is decided by its terminal text, and the chains gate on status. Measured
  2026-09-11: `run_38_20260911_050055` wrote a complete signal report, was
  recorded `empty: true, status: failed` after 248 s with `stop_reason: stop` and
  19 turns, `last_run` did not advance, and only the 05:15 retry unblocked #42.
  Open as backlog **#832**.

---

## Ingest: #68, #30, #53

What the outside world did while nobody was looking. #30 and #53 write into
`knowledge/`; #68 writes no knowledge note — what it produces for a human is a
*conversation* (an inject that expires) rather than a file, which is why it has
a write tier of its own. That tier answers the durable-state question defined
under [Write authority is the fault line](#write-authority-is-the-fault-line),
not the "does it touch a file" one: Step 5 rewrites `scripts/state.json` inside
its own skill directory, which is under the vault tree (#3334) — the write is
real, and `scripts/state.json` is #68's own dedup scratch, pruned to 24 h each
cycle and read back by nothing but its next run, so it is not durable state and
earns no second row. It was also the only task file that
named the **secondary** engine, the slot retired 2026-09-20: that line read
`model: secondary` until #2632 set it to `primary` on 2026-10-12 — the value the
job already ran at, because `resolve_model_alias` rewrites it (§#68). The park is
Alan's ruling of 2026-09-17, not that line.

| ID | Freq | Role |
|----|------|---|
| #68 | every 15 min | Calendar + unread mail, filtered and classified, injected as ambient context |
| #30 | daily | GitHub releases/issues and YouTube RSS → keyword pre-filter → scorer → high-scoring items to the vault |
| #53 | daily | Changelogs and release notes for the stack; since #5029 (2026-12-09) runs in monitor mode (`monitor_script` + `monitor_timeout_seconds: 90`): read-only probe before any session, an unchanged hash means no session ran that day; when sources moved, writes `knowledge/stack-updates/YYYY-MM-DD-<source>.md` |

**The three paper digests held rows here until 2026-10-12.** #87 #88 #89 were
`research-agent` jobs that each read one named arXiv paper — 2609.26758,
2609.26532, 2609.26550 — into exactly one `knowledge/` note, and were dispatched
interactively on 2026-09-24. No `87-*.md`, `88-*.md` or `89-*.md` is left in
`~/obsidian/autonomy/` or in its `_archived/`, so the rows here described jobs
with nothing to dispatch them; #2630 took the trio out of the
function row, the write-authority row and this heading. The run records they
left under `~/lloyd-data/autonomy-runs/` are history, and history is not
membership.

### #68 — the name outlived the job

`morning-briefing` names two things. One is #68, whose fifteen-minute cadence is
made to triage mail and calendar into whatever chat session Alan is actually
sitting in. **The job is parked**: `status: draft` since Alan's ruling of
2026-09-17, last run 2026-09-16. Its `model:` line named the slot `551e9044`
disabled on 2026-09-20 until #2632 set it to `primary` on 2026-10-12 — the value
`resolve_model_alias` was already routing every run to, which is the confusion
backlog **#1555** recorded: a task claiming a retired slot's engine and receiving
the *primary*, invisible to both slot guards, because `slot_arm_block` and the
#1577 lint read `requires_slot:` and this task declares none — so arming it
succeeds, which `tests/test_autonomy_slot_arm_guard.py` pins for id 68, and
nothing ever asked the `model:` value about the flag. That blind spot is what
#2632 closed: `scripts/autonomy/validate_tasks.py` now reports a `model:` naming
a switched-off slot in the same one-line shape it uses for `requires_slot:`, and
under `--strict` that warning fails the run. Measured 2026-12-25, no task file
names the retired slot: `grep -h '^model:' ~/obsidian/autonomy/*.md` answers
`primary` at least 43 times or beyond — the floor the test pins is 43 (measured 2026-10-17), a typed
**minimum**, not a ceiling: exactly one `model:` line per task file that declares an engine,
all of them `primary`, and the fleet only grows (#101 `gate-to-land-lag-daily-record`
joined 2026-10-16), so a floor cannot lag it the way the exact count did three days
running. It stays pinned: `tests/test_validate_tasks_linter.py` parses the minimum out
and re-measures the fleet, going red only if the fleet drops below the floor. All of
this describes the mechanism as
designed and as it behaved while live. The other — the 6 am "read the
overnight reports and announce a synthesis" job — no longer runs at all and no
autonomy task binds it. Its skill is archived; an unbound copy survives as
`~/obsidian/skills/nightly-morning-briefing/` still carrying "Runs at 6:00 AM PST
daily" and "Use announce mode", and **there is no announce delivery mode for
autonomy tasks anywhere in the code** — the `announce()`s that do exist (the
guardian's alert fan-out, `scripts/automod/promote.py:887`, `announce_breach` in
`scripts/iv_metrics_record.py`) are notification helpers for other purposes. Its
documented output, `memory/reflection/morning-briefing-latest.md`, exists nowhere
on disk. Today's run writes no report file at all: its output is the injected
signal plus its own `scripts/state.json`, and the durable record is the run record
and the session transcript.

**How it decides what to surface.** `references/prefs.yaml` holds `watch_senders`,
`watch_domains`, `mailing_lists`, `block_senders`, `block_domains`,
`priority_keywords`, `ignore_subjects`, `watch_calendars`; `scripts/state.json`
holds already-surfaced ids, pruned to 24 h each cycle. Calendar comes from
`calendar_events` and mail from `email_recent`, both Thunderbird bridge tools
advertised only while Thunderbird and its bridge are up. Filters run blocklist
first, then `ignore_subjects`, then the allowlist and `priority_keywords`, then
per-item dedup, then a soft reject of anything newsletter-shaped; at most 3
calendar items and 5 emails survive. The classing has no numeric deadline rule in
it, whatever a paraphrase once said: the only calendar `act-now` trigger is an
event starting within ~3 hours, and a cancellation outranks even that (3.5g); an
email reaches `act-now` only if this same run called `email_read` on it (3.5a), it
carries no broadcast transport evidence (3.5b), it is addressed to Alan beyond the
`To:` field (3.5c), **and** its 🔔 line names the body phrase proving a date,
request, question or obligation. An allowlist or `priority_keywords` hit raises
salience *inside* `fyi` and never crosses the line (3.5d). **A single `act-now`
changes the routing of the whole signal**:

- **`ambient`** (nothing is act-now) → `POST /api/sessions/{id}/inject-prefetch`.
  No turn, no tokens, no transcript noise: the entry waits in a queue and is
  drained into the `<context>` block of the user's *next* turn.
- **`notable`** (anything is act-now) → `POST /api/sessions/{id}/inject`, a real
  ambient turn. The skill is told never to escalate to `urgent` — that is
  reserved for safety and security.
- **Neither door, when resolution returns nothing** (what a 15-minute job meets
  overnight) → `POST /api/next-session-note` (#1516, 2026-09-26): a file-backed
  note the first chat turn reads, held 24 h, and **no agent turn runs** — the
  result answers `mechanism: next-session` with `downgraded_from` naming the tier
  that was asked for, so a `notable` ask cannot book itself as a delivery.

**Which session counts as "the user's" is the whole problem.** The producer passes
no session id, so resolution asks for the last session to receive a user turn,
else the most recent user session by mtime inside 24 hours. On **2026-09-07** that
answered with a machine: the brief — a meeting that night — was injected into a
backlog-triage **worker** session that had finished 77 seconds earlier, and was
answered there, to nobody. Worker turns go through the chat path so they can have
Inner Voice, which means they set `_last_user_session_id` exactly as a human
typing does. The fix is one definition of "a human reads this":
`NON_USER_PLATFORMS = frozenset({"autonomy", "worker"})`, applied through
`is_user_session` to **both** resolution rules. It is a **deny-list on purpose** —
a platform this code has never heard of stays eligible, because silently losing a
brief is worse than delivering one to an unexpected session. Two details that are
easy to get backwards: `/inject` answers **409, not a 200 "skipped"**, so no
producer records a lost brief as delivered; and since `af5f9082` (2026-09-20)
`/inject-prefetch` answers **the same 409** when `is_user_session` says no
(`app/routers/sessions.py:1457`), so the ambient path is gated at
*resolution* **and** at the endpoint. The endpoint half is what catches a producer
that passes an explicit worker id instead of leaving the server to resolve it —
before that commit such a producer got a 200 and an entry queued in a session that
takes no user turn, which nothing reclaimed until expiry ran inside the drain.

**`[SILENT]` is what keeps a 15-minute job from being a 15-minute notification.**
Every task is told to answer with exactly `[SILENT]` and nothing else when there
is nothing new. It used to be read two ways — the run record and the Discord
helper by **exact** match, the worker adapter and the `/api/autonomy/health`
rollup by **substring** — so a report that merely *mentioned* the token was
recorded as a real run, lost its Discord post, and was counted as a declined run
in `silent_rate`. #1507 (`9147db78`, 2026-09-25) collapsed the four readers onto
one predicate, `is_silent_response` in `app/silent_sentinel.py` — exact match on
the stripped text, which `app/discord_notify.py:66` now calls — with
`run_is_silent` deferring to the run record's own `meta.silent` so no downstream
text slice can re-decide a verdict made on the terminal block. Exact is canonical
because it is what the prompt states, and the skill's own last line is written
against equality for the reason that started the whole thing: a paragraph ending
in `[SILENT]` was delivered to Alan in full, as noise (2026-09-03).

**Backlog #481 is closed by the expiry sweep, not by the fix — #1504 is the item
that closed the contradiction rather than only the heading.** #481 went
`draft → done` on 2026-09-15 as "expired: self-filed 7 d ago and never triaged",
with no skill edit beside it; #1504 was filed on 2026-09-25 reading that closure
exactly that way ("#481 expired it instead of fixing it") and landed the change
the same day (vault commit `eb2e8019`). Step 2 used to tell the agent to skip a missing calendar source
**silently** ("do not retry, do not treat it as an error"), which contradicted the
degraded-run attribution guardrail at the foot of the same file — a run whose
source died must name it. #1504 renamed that heading to "may be unavailable —
record the absence, never skip silently" and gave Step 2 a `CALENDAR_SOURCE`
branch, and Step 3 gained the matching `EMAIL_SOURCE` branch it never had: a call
returning 0 messages is stamped `email: 0 returned — suspect (baseline ~15-21)`
instead of being read as a quiet morning. Step 5 writes both to
`state.json → sources` and Step 4 prints any non-`ok` one, so the 2026-08-29
"succeeding but blind" run (0 emails against a normal 15–21, after a ~24 h
IMAP/Thunderbird bridge gap) is now the shape the skill refuses by instruction
rather than the shape it reproduced by it — and a zero-item run that finds a source
*newly* degraded answers with those source lines instead of `[SILENT]`.

---

## Distil: #38 #42 #39 #40 #47 · #56 #57 #58 #83 · #54

Ten of the fleet's 53 jobs (2026-11-16), and the largest concentration of
unattended write authority in it. Two chains and one straggler: reflection turns
the day's *signals* into memory and config, trace2skill turns the *tool-call
record* into skills, and #54 turns the vault's existing notes into new ones.

### The reflection chain: #38 → #42 → #39 → #40 (+#47)

The chain turns the day's signals into durable changes: what Alan corrected,
what the system learned, and what should therefore change in memory and config.
All four run on the local `primary`. There is no dollar budget; the cost is
GPU-hours.

```
#38 signals ──► #42 analysis ──► #39 knowledge write ──► #40 config
                                                              │
                                                              └─► #47 dream (weekly)
```

| ID | Skill | Reads | Writes |
|----|-------|-------|--------|
| #38 | `nightly-reflection-signals` | `memory/corrections.md`, last 3 daily notes, that range's session data | `_pipeline/reflection/signals-latest.md` |
| #42 | `nightly-reflection-knowledge-analysis` | signals-latest, last 7 daily notes, `memory/mental-models.md`, `lloyd/MEMORY.md`, `lloyd/USER.md` | `_pipeline/reflection/knowledge-handoff-<date>.md`, validated by `scripts/validate_handoff.py` |
| #39 | `nightly-reflection-knowledge-write` | the handoff, newest by mtime, refused over 24 h old | `lloyd/USER.md`, `lloyd/MEMORY.md`, `memory/mental-models.md`, `people/alan/profile.md`, tool/conversation pattern summaries, vault commit |
| #40 | `nightly-reflection-config` | signals-latest, `lloyd/MEMORY.md` after #39 | `~/lloyd/config.yaml`, vault surfaces (SOUL/skills/autonomy frontmatter), `memory/learnings/<date>.md`, commits on `main` |
| #47 | `dream-consolidation` | the memory files #38–#40 wrote — never raw sessions | merged topics, resolved contradictions, a tighter MEMORY.md index |

**Analysis is split from write on purpose.** #42 derives every update and writes
a structured handoff; #39 opens a fresh context window holding only that handoff
and executes the writes. A single job doing both spent its whole budget reading
and died before writing.

**#39's first target is `lloyd/USER.md`** — the user-facts file the runtime loads
into every system prompt, and the write with the largest blast radius in the
chain. Documentation that named only `mental-models.md` and the profile hid it.
On 2026-09-11 that job re-applied 44 curated lines to `lloyd/MEMORY.md` that an
unrelated job's pre-flight commit had clobbered the night before.

**Every job claims its output file in its first turns**, enriches it in place,
and flips a `status:` field to `complete` as its last act. This is not stylistic.
These jobs used to investigate exhaustively and write at the very end, so a run
that hit `max_turns` produced *nothing* while still reporting success: on
2026-09-03 a 1429-second #38 run left `signals-latest.md` untouched from two days
earlier, and #42, #39 and #40 all consumed that stale file believing it current.
#39 separately did its real writes and then died during bookkeeping, so
`mental-models.md` was genuinely updated while the record said nothing had
happened. For #38 the claimed file is now a separate in-flight path,
`signals-inflight.md`: since #1285 (2026-09-21) the canonical `signals-latest.md`
is written exactly once per run, by Phase 3, because
`run_38_20260920_050102` died infra-dead mid-investigation and left its 46-line
`status: in-progress` stub in that slot — and the 2026-09-20 handoff read the stub
as this cycle's report.

The recurring failure is looping on "one last verification pass" until the turn
limit kills the run. #42 is the reference implementation: a machine-checkable
output contract plus a validator it runs against itself, and — since 2026-09-18 —
a **skeleton written before the first deep read**, amended in place, so a run
killed anywhere after it leaves a consumable handoff rather than nothing. The
"write the handoff by a fixed turn number" rule that stood there from 2026-09-08
was **deleted** on that date because a run cannot see its own turn count, so it
was uncheckable prose and the only real backstop was the cap plus an auto-retry:
#42 was killed anyway on 2026-09-14 (`run_42_20260914_050447`) with
`stop_reason: max_turns`, `num_turns: 61`, the artifact landing 39 ms before
termination and the cycle still recorded FAILED — the same 61 turns and 2.5 M
tokens spent on `tool_errors: 0` voluntary work that motivated the rule. What
replaced it is three facts the run can read, not a number it cannot — and since
2026-10-30 the cap itself carries a verdict in code: a run that stops capped is
recorded `failed` / `task` unless the `output_artifact` its task file declares is
on disk at 512 B or more (`_ARTIFACT_MIN_BYTES`), and for #42 and #39 — the two
members that also declare `artifact_complete_marker` — still reads
`status: complete` (#3596, #3623). A cycle that produced nothing can no longer
book itself as done. #38 carries the same budget in **minutes**, because its turn
limit was never what killed it: Phase 2 dies at 1809–1826 s against a 1800 s cap
while healthy runs that month took 181–639 s. Raising the ceiling is the wrong
lever — the 600→1800 s raise on 2026-09-01 enlarged the burn rather than making
overruns rarer.

**The pairwise offset has since been undone, so the clock orders nothing.** All
four once sat on 22–04 against `workers.slots: 2`, so #39 could be claimed in the
hours #42 was still writing the handoff it was about to read; the 2026-09-09 fix
narrowed #38 and #42 to 22–01. Read off the task files again on 2026-10-26, both
of them declare 22, 23 and 0–4 again, #39 declares 1–4 and #40 2–4 — every pair
that consumes another's output now shares that output's whole window — and
`workers.slots` is 6 (since 2026-09-18), not the 2 the windows were sized
against. What orders the chain is the freshness half of `depends_on`, not the
clock — which is the correct division of labour, and the reason the two holes
above matter more than any window edit. The jobs are minutes (measured 2026-11-25
over the 7-day window `/api/autonomy/health` holds unclamped, `oldest_input` null:
#38 avg 610 s with its slowest run at 1014 s against its 1800 s cap, #42 517 s /
945 s, #39 732 s / 903 s, #40 543 s / 1420 s against `timeout_seconds`
1800 / 1800 / 2400 / 1800), so whatever span the chain shows end to end is
scheduling latency, not work.

Two tool-shaped rules, both learned expensively. `Write` refuses to overwrite a
file it has not read this session, and both `signals-latest.md` and
`signals-inflight.md` exist from the night before, so #38's Phase 0 opens with a
`Read` of the in-flight path — that read is the reason the skeleton write is not
*refused on every run*. And the
vault tools reject anything under `~/lloyd/` with `PATH_ESCAPE`, so every
`_pipeline/` artifact in this chain is written with `Write` at an absolute path,
never `vault_write`.

**A `-latest` overwrite keeps a dated copy, and the directory is checked for it.**
`scripts/reflection_archive.py` refuses a governed skill that drops its archive
`cp` (skill text, at `automod_vault_land`), and since #1227 `copy_gaps` reads the
directory itself: a report that names the copy it made (`Archive copied before
this write: …`, or any `<stem>-latest-<stamp>.md`) whose file is absent is a lost
cycle, listed under `## Reflection Retention` in the daily Knowledge Health
Report. That expectation comes from the pointer, never from the calendar — a
report naming no copy is not a gap. #2413 added the one calendar-shaped question
that directory does answer, and answered it obliquely: `pattern_staleness` compares
a pattern file's newest dated name stamp against the newest report's date, so it
catches a cycle behind without ever asking whether a given night produced a report
at all.

The calendar question is asked, but by a second row and with a different force.
`copy_gaps` walks the reports that *exist*, so a night on which the job never ran
names no copy and cannot be a gap: on 2026-11-16 the section above read
`no cycle is missing a copy` while 2026-11-10, -13 and -14 held no report at all,
and the two jobs that open that file as an input could not tell from the artefact
that they were reading a two-day-old verdict. So `missing_health_reports` names
the days among the previous seven UTC days with no
`knowledge-health-<date>.md`, excluding the day the report itself is written on —
the report is rendered before its own file exists, so a window that included today
would name the report as missing every night (#4180). Like the pointer check above,
that row reaches neither `_alarms` nor the exit code — the two are `_alarms`'s five
inputs and neither check is one of them. What differs is what a reader is meant to
do with each. A missing copy names a cycle this chain lost on a night it did run,
and the remedy is the skill that skipped its `cp`. An absent report is usually not
this job's failure at all: on 2026-11-14 nothing on this box dispatched, fleet-wide,
and 2026-11-10's gap was a person-set queue hold. Naming the dates is the finding;
paging over them would page about the scheduler and stay quiet about the one loss
the chain can act on.

**The claims a run makes are re-checked against disk.** The chain's most-repeated
defect was never a crash, it was a confident number: a handoff reporting the
graph "restored to 12,131 relationships" against a same-night health report
reading zero; counts of 96/21 where disk held 121/64; a 13,503-byte file called
"307KB". `workers/evidence.py` is the structural fix and its pilot set is exactly
this chain plus #53, which joined 2026-10-09 (#2482), plus #24 Data Pipeline and
#56 Nightly Trajectory Extraction, which joined 2026-10-14 (#2675) as the two
writers #902 named and left for a later ruling — #24 is 6x-daily and its activity
line is a per-run count that had never been bound to disk, #56 reports how many
sessions it wrote into one dated JSONL per day. #81 QMD Index Maintenance is held
out by that same ruling: what it would claim is the qmd embedding index's own
state, which none of the four check kinds can read —
`EVIDENCE_PILOT_TASK_IDS = frozenset({24, 38, 39, 40, 42, 53, 56})`
(`app/autonomy.py:3919`, not inside the verifier's own file, and pinned there by
`test_the_pilot_is_the_reflection_chain_plus_the_digester_and_two_writers_and_nothing_else`
in `tests/test_worker_evidence.py`), a literal frozenset so
widening it is a change someone reads. The verifier is **stdlib-only and never
LLM-judged**, because a model grading its own claims is the narration this
replaces one layer up; and **a claim that cannot be evaluated is `insufficient`,
never `verified`**. Whatever failed to verify is carried into the next run of
that task through the queue's watermarks, not written back into the
human-edited task file.

**The bundle was severed one hop short of the verifier; #945 closed that.**
`run_task` attaches the parsed claims block to its result for a piloted task, but
`workers/sources/scheduled_task.py` rebuilt the dict it hands the pool as a
hand-written whitelist with no `claims` key on it, so `workers/pool.py` read an
out-of-scope source every time: 0 bundles across the 22 piloted runs in the window
to 2026-09-12, and `claims_checked: 0` over 713 fleet runs — which is also why
#714's prediction of a first window full of `insufficient` gaps could not come
true. The key is copied now when the model emitted one, and the pilot reports:
measured 2026-11-25 over the 7-day window `/api/autonomy/health` holds unclamped,
all seven piloted tasks together, **839 claims checked, 827 verified, 7 refuted,
5 insufficient, over 74 runs that carried a bundle** out of the fleet's 283 — and
every bundled run in that window is one of the seven's. That supersedes the
2026-09-26 reading (22 checked, 22 verified, 0 refuted, 0 insufficient, across 4
bundled runs — #38 11, #39 6, #40 5), and the 2026-10-26 one after it (892
checked, 850 verified, 17 refuted, 25 insufficient over 77 bundled runs of 253):
both `insufficient` and `refuted` are observed in volume, but the refuters are the
write jobs, not the chain's analyst — same window, #39 emitted 72 claims of which
3 were refuted, #38 78 of which 2 refuted and 1 insufficient, #40 51 with 1
refuted and 4 insufficient, while #42's 65 carried none. What is left is coverage,
not plumbing — 209 of those 283 runs carry no bundle at all, because only the
piloted tasks emit a claims block. #902
(coverage: 4 of the fleet's unattended writers) and #945 (this severance) are
both closed. **Widened 2026-10-09 (#2482):** #53
Documentation Digester joined, so five tasks emitted a claims block on the day of that
measurement, and its first live refutation is what the widening was for — the digester
had filed a high-priority item over an audit store with no row in it anywhere on this
box. **Widened again 2026-10-14 (#2675):** #24 Data Pipeline and #56 Nightly Trajectory
Extraction joined, so seven tasks emit one now.

**#47 Dream Consolidation** is the weekly synthesizer on the tail. It does not
re-read raw sessions — that is the chain's job — it merges near-duplicate topics
across the files reflection wrote, resolves contradictions, prunes stale entries
and keeps the MEMORY.md index tight. Gate-checked on ≥24 h since its last run and
≥3 new sessions, and lock-file protected.

#### Jobs 3 and 4 do not exist

Earlier documentation, and #40's own data-load, referenced a prompt audit and a
behavior test writing `prompt-audit-issues.md`, `prompt-audit-latest.md`,
`test-failures.md` and `test-results-latest.md`. **No autonomy task has ever
written any of them.** `skills/nightly-prompt-audit/` and
`skills/nightly-behavior-test/` sit on disk at `status: archived` (2026-09-19,
#900), so neither is retrievable, and no task file's `skill_name` names either.
That skill has since been cleaned up: #40's data load now lists all four files,
both skills and `propagation-log.md` under "Three things earlier versions of this
skill told you to read do not exist", and tells the run not to read, wait for, or
report a gap about them. The `### Prompt Audit & Behavior Test Issues` heading and
its Phase 3 changelog asks are gone, so a run can no longer produce an empty
section for jobs that were never built.

The numbering inside the skills never converged and is not worth trusting: the
four self-label "Job 1 of 3", "Job 2a of 4", "Job 2b of 4" and "Job 5 of 5".
There are four jobs.

### trace2skill: #56 → #57 → #58 → #83

Every interaction leaves a record, and that record contains procedural knowledge
— troubleshooting steps, corrections, behavioral rules, gotchas — that would
otherwise be lost between sessions. This chain surfaces it, packages it as
skills, and maintains the library.

| ID | Skill | What it does |
|----|-------|---|
| #56 | `trajectory-extraction` | tool-call trajectories from every session (worker + main) into one JSONL per day at `_pipeline/trajectories/<date>.jsonl`; watermark-gated and incremental |
| #57 | `trajectory-skill-mining` | 7-day window over those trajectories for error and success patterns, grouped into skill candidates with metadata. Installs **new** skill dirs only; defers existing ones to #83 |
| #58 | `nightly-skill-consolidation` | groups dated candidate snapshots, drops any pattern with a terminal verdict in the ledger, filters to `sessions >= 3`, proposes patches to existing skills and flags new candidates. It **applies nothing itself** since 2026-09-19 (#719): a proposal lands in `proposed/` with `applied: false` and #83 Stage 6 is the only task allowed to land it, so the confidence ≥ 0.85 AND sessions ≥ 5 floor is #83's decision rule, quoted by words in both files |
| #83 | `nightly-skills-management` | the lifecycle pass: evaluate, create/update, review drafts, dedup the library, regenerate `memory/skills-index.md` |

#56 is also the input to #51 — the one edge that leaves this function group. The
trajectories it writes are the same artifact the graph chain mines for co-access
pairs.

**#83's pre-flight is a git snapshot, because there is no other undo.** The pass
opens by running `scripts/util/vault-commit.sh "skills-mgmt: pre-run snapshot
(unattributed dirty state)"`. Nightly jobs commit straight to the vault's `main` — no
worktree, no gate, no guardian, unlike [[automod]] — so the commit taken *before* the run
is the whole of the rollback story. That sweep is why the message says what it does: it
takes the whole tree, so it commits work this job did not write, and since #1070 the
wrapper says so in the commit body and on stderr (`unattributed dirty state:` plus the
path list) instead of letting a job's name stand in for authorship. The five nightly
final commits go the other way and name their paths (`-- memory/ knowledge/ …`), which
is what makes *their* subjects mean what they say; see
[[guardian-data-damage-false-trip]] for the sibling class of a check that reads the
wrong thing.

**What it mines is the human half of the day, by construction.** Post-session
capture appends the daily-note summary only for a user session and routes
background exports to `_pipeline/vault-derived/sessions-background/`, so the
background sessions a day this machine runs for itself are not in the daily notes
the pass falls back to — and the corpus is three times the size this paragraph
said: 845, 903 and 728 session files on 2026-10-23, -24 and -25 (measured
2026-10-26), the 10-25 population headed by `review` 212, `autotriage` 147,
`owedcheck` 121 and `autocode` 68. The trajectory JSONL is the wider corpus and
does carry them.

#### Evidence integrity: three signals weaker than they look

Added to the skill 2026-09-06 after measurement, and the most load-bearing thing
in it. A mining pass that trusts its inputs manufactures skills from incidents
that never happened, and a wrong skill is worse than no skill: it is retrieved,
obeyed, and wrong.

- **`has_errors` / `error_tools` is a text heuristic, not an error flag.** The
  extractor matches `Error:`, `Traceback`, `No such file or directory` against the
  *result text*, so reading source code that mentions an exception counts as a
  failure. On the 2026-09-05 trajectories: 3 of 3 sessions flagged and 30
  `error_tools` entries against 6 real failures in `stats.is_error` — roughly two
  thirds of them `Read`/`Grep` output quoting code.
- **`[INNER VOICE]` messages are machine output, not Alan's corrections.** The
  repetition guard asserts "the result has not changed" from argument similarity
  alone; its signature has no result field at all. On 2026-09-05 it fired 5 times
  while a result-level comparison found no unchanged-result repeat behind 4 of
  them. A false fire logged on the corrections axis becomes a false skill — which
  is why it is pinned from the other side in tracked code:
  `tests/integration/test_iv_repetition_wording.py` bans the unobservable claim
  in the inject wording and names #83 Stage 2 as the cost.
- **`stats.is_error` over-counts too.** On the 2026-09-07 trajectories (39
  sessions) the heuristic flagged 128 tool calls, the session JSONs marked 54
  messages, and reading the payloads left **13** genuine failures. Of the 54, 32
  were only a non-zero exit code and 9 carried no error text at all — each
  truncated at exactly 2014 characters, so whatever tripped the marker sits past
  the stored cap and cannot be checked. Those are unverifiable and get dropped,
  not counted. A useful failure is one the tool itself framed as an error, or a
  deliberate block or cancellation; never merely "the shell returned non-zero".

#### Authoring rules: why the generator was off for 68 days

The predecessor task #37 was paused 2026-06-27 for one recorded reason: the
generator "authored/grew dense bash-runbook skills that the primary model echoed
instead of executing". The primary treats fenced shell blocks in a retrieved
skill as few-shot "print this" demonstrations, so a command-dense skill
manufactures that failure on every retrieval. It was archived 2026-09-03 after 68
days in which its own `depends_on: 58` was also paused and the chain was dead,
and re-enabled as #83 only once the skill could state the rules that prevent it:

1. **No fenced executable blocks** in a generated skill body — prose and inline
   `code` spans only.
2. **Scoped "When to Use", never a bare tool name** — trigger on a specific error
   signature, since "when using the Bash tool" matches every routine request.
3. **Bounded length** — target under 80 lines; consolidate rather than stacking
   past ~120.
4. **Only real tool names**, verified before promotion by
   `tests/test_skill_tool_names.py`. A skill naming a tool that does not exist is
   actively harmful: the model calls it, gets an unknown-tool error, and takes
   whatever fallback the skill listed. That is how `web_search`/`WebSearch` —
   names Lloyd has never had — taught it to shell out to `curl` for every web
   lookup on 2026-09-04. The web tools are `http_search`, `http_fetch`,
   `http_request`.
5. **Never restate a tool's parameter contract.** Ranges, defaults and enum
   values belong to the advertised schema; a copy drifts silently. Eleven skills
   were archived 2026-09-04 for documenting an `extract_mode` retry chain, a
   `max_chars` floor and a default that were all wrong.
6. **No tool-failure skills from pre-2026-09-04 evidence.** Before that date no
   tool set `isError`, so every failure arrived as a success whose text contained
   `{"error": ...}`. Patterns mined from older sessions describe a signalling bug
   that has since been fixed.

**Two linters enforce rule 4, and each carries a six-name exemption list of
which three entries are this chain.**
`ALLOWED_TO_MENTION` (`tests/test_skill_tool_names.py`) and
`scripts/skill_lint.py:392` (`PHANTOM_EXEMPT`) let `nightly-skills-management`,
`trajectory-skill-mining` and `nightly-skill-consolidation` write the phantom
names down, because their job is to say those names are not real. The same two
lists now also carry `web-search-and-fetch`, `autonomy-task-diagnosis` and
`pipeline-dispatch`, each exempt for a reason unrelated to this chain — and they
are hand-maintained in two different files, with nothing pinning them equal.
Each is bounded by the corpus its own gate walks
(`tests/test_skill_tool_names.py::test_neither_phantom_exemption_set_outlives_the_corpus`),
which is what retired the seventh entry from both: a skill that now lives only
under `skills/.archived/`, so neither walk could reach it. The test's
`KNOWN_UNFIXED` debt ledger is **empty** — the 91 skills that carried a phantom
name have been rewritten or archived — and a new entry there is a regression, not
a grandfathering.

#### Two traps in the review stage

- **Draft skills are selected on parsed frontmatter, never a body grep.** The
  `nightly-skills-management` skill's own body contains the literal string
  `status: draft` inside its instructions, so a body grep reports it as a draft on
  every single run: measured 2026-09-08, that grep returned exactly one file —
  itself — and there were zero drafts. Parsing also catches the quoted
  `status: "draft"` variant a string grep misses.
- **Flagging is not withdrawal.** A low-quality skill marked `status: needs-review`
  stays in circulation. `_QUARANTINE_STATUSES` is
  `{inactive, archived, disabled, retired, quarantined}` (`agent_mcp/skills.py:88`),
  and since #1294 `prompt_builder._is_quarantined_skill` is a plain alias of that
  module's `is_quarantined_skill_file` — one spelling of the rule, where
  `prompt_builder` used to re-scan the front matter against its own copy of the
  set and an equality assertion in one test was the only thing holding the two in
  step. So a needs-review skill
  keeps appearing in `<available_skills>` and keeps being retrievable until
  somebody acts on it.

**The other half of "wrong skill" is measured, not written.** When the body is
fine and the *description* is not, retrieval fires the skill on the wrong request
or fails to fire it on the right one; that is #70's `MISSING_DESC` and `DRIFT`,
advisory only, and it lives in [Measure](#measure-60-82-70-36-76-86). When the
procedure itself has rotted, that is #83's Stage 3, which appends a correction
rather than rewriting.

**#83 runs unobserved, and the thing that used to stop it landing anyway is
gone.** It sets no `inner_voice:` and the fleet default is `false`
(`autonomy.inner_voice` in `config.yaml`, the row `inner_voice: false`). On
2026-09-11 the pass tried to land
a vault change through `automod_vault_land` and was refused, because the tool
then gated on Inner Voice being attached and the observer attaches at turn start
— switching it on mid-turn cannot cover the turn. **That refusal can no longer
happen to a job in this group:** #901 put a platform exemption ahead of both the
refusal marker and the flag — `agent_mcp/automod.py:203` returns `None` for any
session whose `platform` is in `NON_USER_PLATFORMS` (`app/sessions_io.py:101`,
`{autonomy, worker}`) — and `automod.require_inner_voice` additionally defaults
false at `agent_mcp/automod.py:50`, absent from `config.yaml`. #2670 then made
`automod_vault_land` the single standing worker ban an `autonomy-task:<id>` scope
may be licensed around (`app/harness/capabilities.py:182`,
`SCOPE_BAN_EXCEPTIONS`), and #38, #47, #83 and #54 each hold such a row now,
minted under #2927 as "vault-land outputs only", expiring 2027-01-31. The
whole-tree pre-flight commit above is still the path all four actually take;
unobserved-and-licensed is nonetheless the new standing state, and the observer
that the 2026-09-11 refusal was enforcing is now exempt by platform.

### #54 — the straggler

| ID | Freq | Role |
|----|------|---|
| #54 | weekly | Take 2–3 knowledge areas and find non-obvious connections grounded in actual vault content — not brainstorming; read existing notes, identify gaps or bridges, write to `knowledge/synthesis/` |

#54 sat under inbound signal while this document was grouped by chain, and that
was the wrong shelf: nothing about it is inbound. Its inputs are notes already on
disk and its output is a new note derived from them, which is the same shape as
the two chains above — read what we already have, write something more useful
than the sum of it. It differs only in the corpus: reflection reads the day's
signals, trace2skill reads the tool-call record, and #54 reads the vault itself.

---

## Build the graph: #24, #51, #74

What each of these writes is the grouping, not whether it writes: #24 produces
entities and `mentions` edges; #51 adds co-access edges from the trajectory
record; #74 re-types what #24 left untyped, after
[Canonicalize](#canonicalize-48-67-84-98) has settled the names underneath. These
are the only jobs that **create** edges and entities. #48 writes the same store
unattended every night too — it rewrites edges onto the surviving name, writes
aliases and moves fact files — but it creates no entity and no relation the pair
did not already have: `edges.rewrite_endpoint` expires each edge and re-adds its
restated copy, and the apply registers the surviving name only when the registry
lacks it (`entities.register`, `scripts/memory/entity-resolution-sweep.py::apply_merges`).
What it adds is a decision about which of two names an existing pair always should
have shared — a boundary this group is defined by and no check enforces.

| ID | Freq | Depends | Role |
|----|------|---------|---|
| #24 | 6×/day | — | Content-hash-gated fact extraction over the vault corpus **allow-listed** in `scripts/memory/next-gen-memory/pipeline_config.yaml` — `knowledge`, `projects`, `people`, `personal`, `work`, and `memory` only once a daily note has settled — then index rebuild, a **dry-run-only**
stranded-entity linking step, and Step 4's nightly vault-maintenance pass
(frontmatter validation, structure review, the `memory/vault-maintenance/` run log),
which is a second function this group's axis does not describe (#4588). The `kg_health` snapshot is **Step 0, launched ahead of every gate**, so a run that exits early still writes one; it is not a tail step. Emits `mentions` edges as it writes facts; no-ops when no source document changed |
| #51 | daily | #56 | Session co-access pairs from trajectories → edges **typed by the Stage-2 classifier**, `co_accessed` only as the fallback when nothing classified the pair (#420, 2026-09-12), provenance `INFERRED`, the trajectory session as `source_doc`. Measured 2026-11-26 through `app.kg_store`: 1,066 `conversation`-origin edge rows, 1,056 of them active, **none** of them `co_accessed` and none anywhere in the store — 604 `related_to`, 242 `implements`, 151 `depends_on`, 45 `derived_from`, 18 `supersedes`, 6 `conflicts_with`. The same reading on 2026-10-26 counted 562 rows, so the set has doubled in a month |
| #74 | daily | #48 | Re-types active `mentions` edges with the v4 classifier and applies confident upgrades through `app.kg_store`. Runs after #48 so canonical names are settled first — true on the clock as well as the gate, measured 2026-10-30 and 2026-10-31, when #48 completed 15:04–15:07Z and #74 started 18:00Z |

**#24 is the single most expensive job in the fleet** — 12.7 GPU-h over the seven
days to 2026-11-26 (`window_clamped_to_hours: null`, so the payload spans the seven
days asked for), against 33 runs: 38% of the autonomy fleet's 33.9 h, and more
than the next four tasks put together (8.2 h). The task this
sentence used to pair it with, #68, has been parked by Alan since 2026-09-17 and
has logged nothing since, so the pairing is gone; the second-heaviest task is this
group's own #74 at 3.5 h (10%), and the group's three jobs together are 48% of the
fleet's GPU-hours.

**The `Depends` column is a freshness gate, not a clock order.** Measured over the
seven days to 2026-10-26, #51 dispatched at ~06:00Z and its upstream #56 at
~08:00Z **every night** — the dependent ran two hours ahead of the job it waited
for and read the *previous* night's trajectory file, released by the bound in its own
row rather than by the ordering
(`stale_bypass_hours: 6` by #3617, 2026-10-31; 12 → 26 by #3365, 2026-10-26, vault `8ad529fc`; 26 → 6).
#74 (~04:30Z) likewise preceded #48 (~17:50Z) on the same clock day, so the apply
whose canonical names it trusted was the previous day's. Both legs now run in the
order the column claims — measured 2026-10-30 and 2026-10-31 — and what moved was the
schedule, not the gate: #51's window is `preferred_hours: [3,4,5,6,7,8]`, which opens
after #56 has run, and #74's is `[11,12]`, behind #48's `[8,9]`. On those two days #51
started 10:00Z after #56 completed 08:01–08:02Z, and #74 started 18:00Z after #48
completed 15:04–15:07Z. Those are `preferred_hours` rendered in UTC, so a DST flip
moves all four stamps by an hour and the pair above is true only of the two days
named. Re-derive with
`sqlite3 -readonly ~/lloyd-data/workers.db "SELECT task_id, started_at, completed_at,
status FROM runs WHERE task_id IN ('48','51','56','74') AND started_at >= '2026-10-29'
ORDER BY started_at;"`. At an opening that follows its upstream, #56's last success is
under 2 h old, so the gate closes on freshness and the bound never fires: #3365's raise
was written against the 21 h 59 m age that 06:00Z opening carried, and that opening is
gone, so #3617 retired the raise rather than tuning it. #24 is what sits in #74's gap,
and that gap changed shape with the ordering: measured over the same two days it is
~3 h wide and holds one #24 write (17:34Z on 10-30, 15:06Z on 10-31) against the two
the 2026-10-26 measurement counted in the retired schedule's ~11 h — and those writes
are still typed before #48 has seen their names, because #48's next apply follows #74's
run on either schedule. The predicted hour-shift has since happened: `preferred_hours`
are machine-local (`_effective_preferred_hours`, `app/autonomy.py`), this box went to
PST on 2026-11-01, and measured over the seven days to 2026-11-26 all four stamps sit
an hour later in UTC — #56 ~09:00Z → #51 ~11:00Z, #48 ~16:00Z → #74 ~19:00Z — with
both legs still dispatched in the order the column claims and #74's gap still ~3 h
wide, holding one #24 write.

**#51 produced no graph at all until 2026-09-04**, when approval only flipped a
status field in a JSON file nothing downstream read. It also ran every 15 minutes
until it was moved to nightly, where 95 of 96 daily runs were no-ops — the input
is written once a night by #56.

**One store, one writer, and two read-only readers.** Edges, aliases, the entity
registry and the fact index live in `_pipeline/vault-derived/kg.sqlite` behind
`app.kg_store`, and nothing else **writes** it. Two openers besides the owner read
it, both for a row count: the guardian's data-damage tripwire
(`count_kg_rows`, `agent-services/guardian/guardian.py`) and the promoter's
baseline (`scripts/automod/promote.py`), which is the number the watchdog is
weighed against — the two still resolve the path by different rules, tree for one
and production root for the other, the unification #1525 recorded rather than did.
That watchdog runs system python on a staged snapshot, so it can import neither `app.kg_store` nor
`app.paths`, and the path it counts comes from the stdlib-only
`app/data_root.py` — the one spelling both readers share (#1525). See
[[knowledge-graph]].

---

## Canonicalize: #48, #67, #84, #98

Make what is already stored agree with itself — one name per entity, no
contradictory claims. **What this group may change is a name, never a fact**, and
within that boundary its write authority is not uniform: #67 proposes into a
JSONL and stops and #84 reports and writes nothing, while **#48 applies the
mechanical tiers unattended every night**,
by Alan's ruling on #990 (2026-09-16, reaffirmed 2026-09-24). That
asymmetry is the group's defining property, not an accident of scheduling.

| ID | Freq | Depends | Role |
|----|------|---------|---|
| #48 | daily | #24 | Name-shape clustering; **applies** the `CASE`/`PUNCT` shape merges unattended (`--apply --tiers CASE,PUNCT`). The apply is **one store transaction** — the aliases and every edge rewrite — followed by a fact-file half that runs outside that transaction and is **resumable**: each variant's dir outcome is journalled into the apply report as it completes, and a kill in the gap is finished by `--resume <the apply report>`, which replays only the pending `dir_operations`. Suffix pairs never apply on schedule: they need a unanimous definition-based verdict from the semantic gate *and* a human to pass the tier |
| #67 | weekly | — | LLM-judges the pairs string rules cannot — differently-spelled names, abbreviations, path variants. 9–17 min/run measured 2026-11-25 (its five runs in the store,
547–989 s, against `timeout_seconds: 3000`). Writes `semantic-proposals-latest.jsonl` for #48's review list; strict guard rails downgrade questionable merges to alias-only |
| #84 | daily | — | Fact-quality pass: reads the corrections log and recent-write drift, pairs contradictions, reports which claims an independent reason condemns |
| #98 | daily | #24 | Repair the one fact-tag defect the rail can count: records stored with an empty `entity`, which silently drop out of entity recall while looking healthy in the file. Snapshots the facts tree with `cp -al` **first**, then `retag_untagged_facts.py --apply` — **entity tags only**, never a text, date or provenance edit — then reads the rail's own count back and prunes snapshots keeping the newest 7. **Parked by ruling, not awaiting arming:** Alan ruled it spent on 2026-10-17 — a one-shot runner for a finite population — so `status: draft` is its terminal state, the `parked:` key (#3016) is what tells the watchdog that gap is a decision and not a stall, and none of its numbers is a measurement. `preferred_hours: [3]` — one hour ahead of #60's `[4]`, both read as machine-local hours, which is the frame `_is_preferred_hour` compares — is what orders it against the report; its `depends_on: 24` is an ordering *statement* only, since #24 runs six times a day |

**#48 moves fact files unattended, and only for the tiers that are mechanical.**
Step 3 of `skills/entity-resolution-sweep/SKILL.md` — the prompt the scheduler
loads for this job — ends the run with `--apply --tiers CASE,PUNCT`, on the
reasoning that a case or punctuation variant of one name is a mechanical merge
rather than a claim about meaning. One transaction writes the aliases and every
edge rewrite, then moves the fact files, behind the degraded-graph refusal
(`--allow-degraded` is never passed), the high-value-name exclusion, a store
backup and an apply report. The 2026-09-25 run record reads "Applied —
CASE,PUNCT only (3 merges) … 4 edges rewritten, 3 aliases written, 3 dirs moved,
Entities 11,992 → 11,989", and the four records before it end the same way — 30
merges and 705 fact files moved, then 111, then 6 — each one naming the suffix
queue it deliberately left alone. The apply still runs but the mechanical
volume has run out: the ten mechanical apply reports to 2026-11-25 each carry
`tiers_allowed: [CASE, PUNCT]` and 0–3 merges, 14 in total (the ten to
2026-10-26 carried 0–4 and 20). What stays a human
act is every merge that
*claims a meaning*:
`SUFFIX_SAFE` is never passed to `--apply` on schedule, so the gate-approved
suffix queue waits on a person — 17 clusters on 2026-09-24, 19 on 2026-09-25,
23 on 2026-10-26. It is not a queue nobody works: on 2026-11-19 an attended run
applied 12 of them (`entity-merges-applied-2026-11-19-20261119T010911Z.json`:
37 edges rewritten, 12 aliases, 12 dirs moved), the first apply of that tier on
record, and 11 wait on 2026-11-26 against 45 gate-REFUSED of the 56 sharing the
tier. The human route is fenced as well as documented now: `--apply` refuses
without an explicit `--tiers` (#4197), and a `SUFFIX_SAFE` apply refuses a
`--gate-cache` resolving outside `~/lloyd-data/_pipeline/memory-graph/` — that 2026-11-19
apply had judged 12 irreversible merges against a session scratchpad on tmpfs
(#4369, exit 4). The waiting itself was the unwatched
half until #3407: #60 now prints both queues — the approved suffix clusters and
#67's `merge` proposals — with the age of each queue's oldest entry, on the
Hygiene table a human already reads; #4228 gave the suffix half a dated review
packet and a daily-note line, and #4369 added `suffix_applied` beside the waiting
figure, because the row could print a queue but never an apply — the 12 merges
committed at 01:09Z were still being printed at 13:00Z as waiting, OVERDUE.
It is a report and never an alarm: an
unapplied queue is the designed state of a human-only merge step, so alarming on
it would fire every night and teach a reader to ignore the exit code.
The suffix age still comes from the dated plan filename: the gate cache
`semantic-verdicts.jsonl` began writing `judged_at` only with #4369, and 42 of
its 575 rows carry one on 2026-11-26, so a cluster's first approval is still
rebuildable only from the plans — while #67's queue ages on the `first_seen_at`
its own proposal rows carry. #67 proposes into a JSONL and stops; its own
`--apply` was retired 2026-09-04. #84 reports and writes nothing; applying is an
operator act. The rails are the whole point of the arrangement, since the
2026-08-22 wipe (12,131 edges) and the 2026-09-03 151-merge incident were both
unattended applies — and the symbol-variant names (`C` / `C++` / `C#`) that the
first automatic apply merged, and a revert then undid, are why the line sits at
*mechanical* rather than at *whatever the judge approves*.

**#98 applies a repair, and the ruling about whether any loop may run it is not this page's.**
The defect it fixes is the one the measurement rail can count and no
job repaired: fact records stored with an empty `entity`, which fall out of
entity recall while the file still looks healthy. `scripts/memory/retag_untagged_facts.py`
has been able to repair them since 2026-10-13, and #98 has never run —
nor may it (`select count(*) from runs where task_id=98` over
`~/lloyd-data/workers.db` is still 0 on 2026-11-26, as it was on 2026-10-16),
because its contract named an operator
for `~/lloyd-data`; the owed-check ruling that closed
#2686 on 2026-10-14 decided the remaining work was a scheduled run on this box
rather than a human task, which is the same answer #990 gave #48 — and three
days later, on 2026-10-17, Alan ruled the job **spent, never to be armed**
(round #2905, vault commit
c6c3dd93), on the reasoning that it is a one-shot runner for a finite population
of records that once had no `entity:` tag. `status: draft` is its terminal state,
and the machine-readable `parked:` key (#3016) is what tells the fleet-watchdog
stall scan and the Mission Control held bucket that this gap is a decision and
not a stall. The rail reads clean — 0 untagged of 216,740 records on
2026-11-26 (`kg_hygiene.scan()`) — but that reading is the attended act, not the
schedule: the same row
was ABOVE FLOOR at 3,206 records in 830 files on 2026-10-17 and 0 on 2026-10-18,
and the artifact that only Step 1 of the skill creates,
`~/lloyd-data/_pipeline/vault-derived/facts-snapshot-20261017T143113Z`, dates
from that afternoon. No job in the fleet repairs a record that loses its tag —
that is the parked ruling's cost: an untagged record is repaired when a person
decides to run the repair, and not before. When it is run the write
is bounded the way #48's is — **entity tags only**,
never a text, a date or a provenance field. Two duties are new to it and both
live in `skills/retag-untagged-facts/SKILL.md` rather than here. It snapshots the
facts tree with `cp -al` **before** the apply, because unlike #48 it has no
per-item journal and no `--resume`: a hardlink tree is the whole undo, costs links
rather than bytes, and holds its pre-apply bytes through the repair only because
the repair renames a new inode over each file it touches — the property
`test_a_hardlink_snapshot_still_holds_the_pre_apply_bytes_after_the_apply` pins,
since a snapshot that silently tracked the write would be worse than none. And it
prunes what it creates, keeping the newest 7. Until 2026-11-26 that shell line was the
only thing bounding the root it writes: Step 4 sits inside this parked task, and the
retention sweep had no pattern for `facts-snapshot-*`, so every attended re-run opened
another hardlink tree over a facts tree measured at 51,481 `.md` files on 2026-11-26
(44,227 on 2026-10-26, 46,109 on 2026-11-03) and nothing aged it — the directory the
2026-10-17 repair left behind stood 40 days on at 229 MB on disk. As of 2026-11-26 the
sweep bounds this store too: store 31 of
`scripts/groundskeeper/retention-sweep.py` removes a `facts-snapshot-<run tag>`
directory only when its tag puts it past `FACTS_SNAPSHOT_MAX_AGE_DAYS` (30 days) AND it
sits outside the newest `FACTS_SNAPSHOT_KEEP` (7). The conjunction is what spares that
2026-10-17 directory the first applying run — it is past the horizon and the newest
snapshot on the box at the same time — and the 7 is the number job #98's own skill Step 4
already keeps, pinned equal to this constant by
`test_the_retag_skill_still_owns_the_number_seven`, so the two surfaces cannot hold two
numbers. The sweep is now the
pruner that fires: task #98 has never run as of 2026-11-26 (`select count(*) from runs
where task_id=98` over `~/lloyd-data/workers.db` returned no row that day), so Step 4
has never pruned on schedule either (#4592). The store this adds is one store, not a
bounded root: the same root still holds `kg-quarantine-<tag>.sqlite`, which #2557 owns,
and the `entity-vectors.prev-<YYYYMMDD>/` rename of a live store, which matches no glob. Re-derive the size — the
tree is derived output the
nightly pipeline rewrites, and the skill's copy of the count was twelve days stale
when #3408 was filed — with
`cd ~/lloyd-data/_pipeline/vault-derived && find facts -name '*.md' | wc -l`.
Its report reads the count back through the rail (#60's scan) and not through its own
plan, because the plan is a strict superset of what the rail counts — 3,209
records in 831 files against 3,206 in 830 on the 2026-10-14 dry run — and any
check written as an equality between the two fails on arithmetic instead of on
the repair.

**#84 exits 2 rather than report zero** when the graph cannot be read — the
monitor rule it shares with #60, stated under
[Measure](#measure-60-82-70-36-76-86).

---

## Queue the work: #65, #35, #77

Three jobs that decide what future effort goes to — what gets researched, what
reaches `up_next` on the kanban at `~/obsidian/backlog/`, and how the board reads
when it is counted. Nothing in the fleet measures how well they decide end to
end. The board-side half is measured since #904 —
`scripts/automod/board_decisions.py`, surfaced through `board_health.decisions`
(dashboard backlog panel, the steward's `<board_health>` block) and
`round board-decisions`: every promotion into `up_next` joined to the ledger
event that made it and to its terminal state, per-day counts, and retirements
later reversed. It sees #35 only when a round
picks its promotion up (`unrecorded`, since the MCP store writes no ledger
row); #65 has no such join — the registry writes no ledger event and
`scripts/automod/board_decisions.py` reads the board's ledger alone, so no
per-night cohort of its proposals is surfaced anywhere: not on the dashboard, not
in the steward's `<board_health>` block, not in `round board-decisions`. The
missing thing is that rollup, not the attribution. The `topics` row has carried
both halves of it since the registry was minted — `proposed_by`, which
`research_propose` stamps from the session bound to the run that proposed, and
`proposed_at` — and `research_stats` answers with the pool as it stands
(`by_status`, plus a `done_today` counted over `finished_at`) without ever
grouping on either column, so the cohort is attributed in the store and surfaced
nowhere; producing it is one `GROUP BY`, and what is genuinely open is which
surface should publish it — a placement decision, not a schema change.

| ID | Freq | Role |
|----|------|---|
| #65 | daily | Propose 5–8 research topics into `research.db` via `research_propose`, from the knowledge health report, session-distill gaps, open backlog and the last two daily notes |
| #35 | daily | Promote 2–4 high-priority `draft` items into `up_next`, holding the queue to a **human attention budget** of eight to twelve promoted items and skipping when that is full unless a high-priority blocker of work already queued or assigned exists. The budget is what one person can review in a sitting, not the loop's intake limit: the depth gate is `implement_pool_bound`, derived as `max(implement_pool_floor, items landed in the trailing 7 days)` and counted over `ready_confirmed` items — read `implement_pool.bound` / `.ready` from `board_health`, and see [[automod]] for the bound's derivation |
| #77 | weekly | Report-only census of the board — tally by status, flag stale drafts (>30 days untouched), duplicate ids, duplicate titles. Touches no file: archives nothing, edits nothing, deletes nothing, files nothing; every candidate it names is the user's act |

**#65 feeds the `deep-research` worker and no longer reads or writes any queue
file** — [[research-pipeline]] is the registry it proposes into and the source
that drains it. The checklist it replaced held 2,839 items of which 314 were
unique and cost 1.02M tokens a night to read.

**#35 and #77 are the *human* backlog's maintenance.** The self-modification
loop's own triage and implement passes are worker sources, not autonomy tasks,
and run under [[automod]]'s gates — see [[backlog]] for the board itself and the
quarantine rule that keeps the loop from eating what it files.

**No job retires a closed item off the board, and that gap was closed by a ruling,
not by an owner.** #77's
census on 2026-09-26 counted 1,488 `status: done` files of 1,507; the same tally on
2026-10-26 was 3,315 done of 3,345, and on 2026-11-26 it is 4,489 done of 4,532
files (99.1% terminal, and still no `archived/` directory — `backlog/data/` is the
only subdirectory), with 342 completed in the seven days before that date, so ~49 a
day are arriving. The tally is line-scoped, not file-scoped: 4,536 status lines over
4,532 files on 2026-11-26, two of them body prose read as statuses, so the printed
`done` sits one above the file-true count and the pile's size is the order, not the
figure. Nothing moves one out: `scripts/groundskeeper/retention-sweep.py` prunes
logs, sessions and run records, never a backlog file; `app/backlog_move.py` is a status-move *recorder*
("One definition of 'record a backlog status move'") and never touches a path; the
only writer in the tree that removes a backlog file is `backlog_task_delete`
(`app/routers/backlog.py:969`), which deletes rather than archives and is wired to
no job. The board hides the pile after `DONE_WINDOW_DAYS = 7`
(`web/src/components/pages/BacklogPage.tsx:572`), so nothing downstream feels it
either. Whether anyone may retire the pile is **a closed question, not an owned one:
backlog #1566** — whose held decision
the owed-human sweep resolved on 2026-09-27 (delegated by Alan) and whose
`owed_settled` entry of 2026-10-04 states it — accept the pile, no archive, because
a bulk `git mv` breaks every non-recursive id-glob reader and every vault link for
no measured gain while `status` already filters closed items. A reader who follows
the older wording ("where that decision lives") books the pile as still awaiting a
person, which it is not; `skills/weekly-backlog-hygiene/SKILL.md`, the prompt #77
runs, states the ruling in its own words now, so the weekly census and this section
agree on what is settled. The older reading of this section — that the archiving
happens and that #77 does it — is also not true, and these are the sentences that
replaced it.

---

## Bound entropy: #79, #81, #78, #80, #90, #104, #108, #110, #111

Stop the stores rotting or growing without limit. The group splits on write
authority: #79 and #81 delete and rebuild, #78 and #80 only report what they find,
and #90 writes exactly one thing — the dated row its own next run reads back as its
diff base — and touches no corpus. #104 is the fourth shape and #108 is that shape
again in a second repository — the only pair of them writing in none of the stores
this document is about: each changes state in
another project's git history, which is why their `Writes?` cells read `yes` while the
tier table still tiers both `Reports only`. Read the `Writes?` column as "changes state
beyond its own output", or #90's row contradicts its own Role cell. #110 and #111, who
joined on 2026-11-09, are none of these four shapes and the paragraph above never counts
them: each repairs a store some other job owns — the guardian's daily-note alarms, the
entity-vector index semantic seeding reads — and the tier table puts both in its top
row, so this is the one group whose members sit at both extremes of the axis it opens on.
One member of a different group performs this group's frontmatter/structure work from outside its roster:
#24, which stays rostered under [Build the graph](#build-the-graph-24-51-74) and appears
nowhere in this section, runs it as Step 4 of the skill its own task names, once per #24
run rather than nightly (`frequency: 6x-daily`: 33 runs in the seven days to 2026-11-26,
so its run log takes several `## Run` sections a day) —
frontmatter validation and a structure review written into
`~/obsidian/memory/vault-maintenance/` — the same two checks this group's #78 and #80 only
report on and never fix (#4588).

**That half of #24's run has no task-level owner, only a skill.** The skill written for
the function alone is `skills/nightly-vault-maintenance/SKILL.md`, `status: active`, and no
live autonomy task declares it: measured 2026-12-15,
`grep -h '^skill_name:' ~/obsidian/autonomy/*.md | sort -u` returns 61 values across the
61 id-prefixed task files in `~/obsidian/autonomy/` (53 on 2026-11-26, 55 on 2026-12-02,
58 on 2026-12-06, 59 on 2026-12-07, 60 on 2026-12-12, 61 on 2026-12-15; #112, #113, #114,
#115, #116, #117, #118 and #119 arrived since) and none of them is that skill's name,
so the work happens only because it is bolted onto the graph job. Whether Step 4 moves to
a task whose `skill_name` is that skill — the only route by which the orphan gets an owner
— is a ruling on the vault surface and is owed on #4588, not decided here.

| ID | Freq | Writes? | Role |
|----|------|---------|---|
| #81 | daily | yes | Prune orphaned qmd embedding chunks, backfill pending embeddings |
| #79 | daily | yes | Retention over the 37 stores it now bounds (24 on 2026-10-27, 28 on 2026-11-12, 31 on 2026-11-26, 32 on 2026-11-26 with `<DATA_ROOT>/tmp/` and its three held scratch names (#4427), 33 on 2026-11-28 with `_pipeline/run-logs/data-pipeline-run-*` (#4674), 35 on 2026-12-01 with the two `_pipeline/vault-derived/` siblings that had no glob — `kg-quarantine-<tag>.sqlite{,-wal,-shm}` and `entity-vectors.prev-<YYYYMMDD>/` (#4767); neither new line claims that root is fully bounded, because `_pipeline/vault-derived/store-backups/` in it — 178 files and roughly 11 GB of stranded and daily `kg` database copies, five writers — still matches no name rule in the sweep and is the ruling #4767 left owed, 36 on 2026-12-04 with the dated `.md` reports in `_pipeline/reflection` and the `_pipeline/skills` ROOT — `reflection/<date>-<kind>.md` and `skills/kg-health-<YYYYMMDD>.md`-style names, archived past 30 days and NEVER deleted, with `-latest` pointers, their dated §2e copies, every `.jsonl` and the skills patch-queue subtrees left to their owners (#4843), 37 on 2026-12-08 with the dated `vllm_prefix_miss_<YYYY-MM-DD>.json` extracts in `vllm-prefix-miss/` — deleted past 90 days on the ISO date IN THE NAME and NEVER mtime because the window job re-derives a day by rewriting its file, with the newest 7 always held and a name whose date will not read held in its own column, and the bound a horizon-plus-floor rather than a fixture test because 31 of the 39 past 30 days had no `tests/fixtures/` copy on main (#5006); re-derive with `scripts/groundskeeper/retention-sweep.py` run without `--apply`, which prints one report line per store — 37 lines measured 2026-12-08): delete `_pipeline/tasks` background-bash logs over 30 days; gzip session transcripts inactive 90+ days, or 30+ for background sessions — the window that covers nearly every file in that store |
| #78 | weekly | no | Broken backlinks, unreferenced notes, stale skill references, broken cross-links → a cleanup report |
| #80 | weekly | no | OKF v0.1 conformance — `validate_okf.py` catches pages with no non-empty `type` or unparseable frontmatter |
| #90 | daily | own series only | Shape of four nightly-written corpora — daily notes, `USER.md`/`MEMORY.md`, `SKILL.md` bodies, trajectory rows: counts, length p95, distinct-key ratio, duplicate and self-reference rate — written to `~/lloyd-data/_pipeline/metrics/corpus-shape-*.json`, one row per UTC day, and diffed against the newest row from an earlier day |
| #104 | daily | yes | Keep `~/Projects/ArtCraft` current: one `sync.sh -j 6` call reads every repo there together with its upstream, advances each repo's current branch with `--ff-only`, and leaves behind those advanced pointers plus one closing `artcraft sync: updated=<N> current=<N> held=<N> failed=<N>` line — nothing in any store this fleet reads back. A repo the script held is the finding, not a flake: the run must never merge, rebase, stash, reset or force one, and never edit `sync.sh` or `sync.conf` to move it |
| #108 | daily | yes | Keep one repo, `~/Projects/solidcraft`, current: fetch every remote with `--prune`, then advance the *not-checked-out* `main` to `origin/main` with the single git command its skill lets it author (`git fetch origin main:main`), and report every row it printed plus one closing `solidcraft sync: fetch=<ok\|failed> main=<uptodate\|updated\|held> head=<branch> held=<N>` line. The only state it moves is that repository's own tracked branch pointer, on a pure fast-forward, so it too changes bytes in none of the stores this document governs; the working copy normally sits on a feature branch with unpushed work, which is why `held=1` is the expected reading and why `git status`/`git log` there answer about a stale `main` and a live fork. A branch it refused to move is the finding, not a flake: never checkout or switch, merge, rebase, stash, reset, clean or push, and never move a branch that needs a human's merge decision |
| #110 | daily | yes | Date the guardian alarm blocks a live re-read refutes: `scripts/maintenance/guardian_note_sweep.py` re-reads the four witnesses (`supervisorctl status`, the `/tmp` inode figure, the data/vault tripwires, the snapshot HEAD) and, on a second explicitly-flagged `--apply` pass only, appends a `dated:` retraction naming the reading that now contradicts the block — the repair the guardian cannot make itself, because `notify.DAILY_SCAN_DAYS = 3` means it rewrites only the last three daily notes and an older alarm there stands unretracted. The run never passes `--notes`, `--conf` or `--day`: the first two retarget the corpus or the supervisord, and `--day` is the date stamped onto the retraction, so back-dating one fabricates the observation the marker exists to record honestly |
| #111 | weekly | yes | Rebuild the entity-vector index the semantic seeding leg serves: `scripts/memory/build_entity_vectors.py` re-embeds every live entity into `names.json`, `vectors.npy` and `build.json` under `~/lloyd-data/_pipeline/vault-derived/entity-vectors/`; the run is `--status` before, the build, `--status` after, and one `entity-vectors: before=… after=… status=…` line — it edits no file, files no item, and never names `--out` |

**#81 is the one with a measured payoff**: orphaned chunks had grown the index to
24 GB and vec queries to 700 ms, and orphans displace real results, so it buys
both speed and accuracy. `scripts/maintenance/qmd_index_maintenance.py` is #81,
and since 2026-09-19 it works beside the running qmd daemon rather than stopping it
first — the stop, not the prune, was the risk.

**#79** is the group's widest-reaching write, and the store list this section used
to carry was the oldest number in it: the sweep began as the two unbounded-growth
stores of the 2026-06-11 architecture review and bounded **24** as of 2026-10-27,
counted from its own report lines; the same dry run printed **30** lines on 2026-11-26. Four of those are the self-modification loop's
own state — `~/lloyd-work/` round worktrees and that directory's non-round entries,
`refs/heads/automod/*`, and `~/.local/state/lloyd-automod/promotions.jsonl` — and
what bounds the reach is a tree-identity guard, not a scope list: run from any tree
that is not the production checkout those lines print `REFUSED: this sweep is
running from …, a linked git worktree … no branch or round directory was touched`,
so "what may #79 delete" is a question answered by reading that guard, and a sweep
dispatched from an automod round's worktree deletes none of the loop's state. Its
gzipped archives stay recoverable, but live consumers glob `*.json`, so archived
sessions drop out of listings and recall by design.
`scripts/groundskeeper/retention-sweep.py` is #79, pinned by
`tests/test_retention_sweep.py`; its directory now holds this script alone —
the sentence that used to read "three scripts, not two" named
`groundskeeper-survey.py` and `groundskeeper-weekly-summary.py`, and both were
deleted with #1012 (§#36) on 2026-09-23.

**#78 and #80 look like the fleet's worst jobs and are not** — see
[What the fleet actually costs](#what-the-fleet-actually-costs). Both are
report-only by design: neither has ever been asked to fix what it names. What
changed on 2026-10-30 is the reading of them (#3449): each report now has a
consumer, because a non-empty run ends by **filing exactly one backlog item on
board `lloyd`** — #78 files when its canonical count moves more than 5% against the
previous report's canonical figure, or when Step 3 reports a missing skill or a
breakage class no earlier report measured (#4341 re-keyed this off #3449's raw
counts: a non-zero count is not a trigger, and the counts finding is CLOSED as
#4062), the item's body carrying the three counts, the measured move and the
report's own path under `~/obsidian/memory/vault-maintenance/`, and #80 when
`validate_okf.py` prints `VIOLATIONS : N` with N > 0, or when the stranded
allow-list holds files that are no longer stranded, which is where #80's standing
`scripts/vault/okf_stranded_known.txt` regeneration used to sit: inside a run
record, which #79's sweep deletes at 30 days. A run that finds nothing files
nothing and writes the line `No item filed`, so a zero is told apart from a run
killed mid-scan. The board is the consumer — an item on it reaches the triage pass
(`workers/sources/autotriage.py`, which prints a loop-spawned item's filing origin
back onto it) and then the implement pool, which a run record under
`~/lloyd-data/autonomy-runs/` never does — and repeat weeks are settled by the
backlog write path's own write-time dedupe, not by a step the run performs. That
is the difference this ruling closes: #80's violations were last closed by a person
who went and looked (#2340), and a detector that files does not wait for that. The
rule's carriers are the two skills — `orphaned-reference-cleanup`'s Step 5 and
`okf-conformance-check`'s *Filing the result* — and the `description:` field of each
task file, which is the half `_build_task_prompt` renders into the worker's prompt.
Filing is routing, not repairing: neither job fixes what it names, and over the
corpora the write-authority table still tiers both `Reports only` — the one item a
run files is board bookkeeping, not a write into a corpus — and on 2026-11-26 the routing
has quietly stopped for #78: both its triggers now end in a **refused** create rather than a
folded one, because the closed items #3760 and #4062 are judged to cover its finding and the
run is told not to take the offered `force` (`run_78_20261119_090855`: "The backlog item was
refused, not filed"), so the board edge this paragraph calls the consumer is shut for #78
while #80 still files through the same path (#4601).
Measured 2026-11-26 over a real seven-day window (`/api/autonomy/health?days=7`, with both
`oldest_input` and `window_clamped_to_hours` `null`), eight of the nine members are green and the
group cost 2.10 GPU-h: #79 6 runs / 0.28 GPU-h, #81 7 / 0.36, #90 6 / 0.02, #104 6 / 0.10,
#108 6 / 0.04, #110 7 / 0.03, #111 1 / 0.92, #80 1 / 0.02 — none paused, all `up_next`. The
ninth is #78, whose one run in that window is a timeout: 1,200.2 s against `timeout_seconds:
1200`, `status: failed` (`run_78_20261126_092334`). That is a cap kill in each of the last
three scheduled weeks — `run_78_20261111_110704` 1,200.3 s, `run_78_20261119_024742`
1,201.3 s, both failed — and the 2026-11-11 and 2026-11-19 weeks only produced a report
because their retries finished inside the cap (1,089.6 s, 856.8 s). So what this section used
to carry — that #78's 1,055.6 s run of 2026-10-14, 88% of its budget, was the only approach
to a cap any member has made — is false: the cap has been reached and the run killed at it
three times since, the outcome its own skill says records nothing at all (#3447), in the leg
that skill's *Budget* table names as where runs actually die. The only other member with a
cap reading worth quoting is #111: 3,296.3 s of its 7,200 s budget on the 2026-11-24
rebuild, 46%. For the record of who sits inside those nine rows: #104 joined on
2026-10-30, #108 on 2026-11-03, #110 and #111 on 2026-11-09.

**#90 bounds growth the stores themselves cannot see.** #79 and #81 free bytes,
and a memory file or a skills library can grow past its usefulness while every
file on disk stays small. So #90 measures shape rather than size — daily notes,
`USER.md`/`MEMORY.md`, `SKILL.md` bodies and trajectory rows, each by count,
length p95, distinct-key ratio, duplicate rate and self-reference rate — writes
one dated row per UTC day under `~/lloyd-data/_pipeline/metrics/`, keyed on the
run's resolved UTC date rather than its second, and diffs it against the newest
row from an earlier day: a second run inside one day writes nothing, so a retry
cannot become the following night's diff base, and the base is always read before
the day's own row exists, so no run gates on a file it wrote itself (#1576). One
row per day bounds duplicates, not gaps — a day #90 did not run leaves the next
run's base older than one day. It exits 2 only when a metric crosses a bound
recalibrated from day-over-day deltas over the first 8 clean UTC dates (2026-09-27 to
2026-10-04, #2200), a sentence newly recurs across items, or a line of one of the
ten `knowledge/*/youtube-digest.md` digests is flagged by the intel pipeline's own
interest-profile guard — counted per digest on every run, by that guard rather than
by a phrase list, because the hand-written grep #2011 verified the corpus with caught
10 of the 27 sentences published (#2039). Under the `--quiet` the task runs it with
exit 0 prints nothing at all: `corpus shape: no finding` is the run's report, not
the script's output. Either way it changes nothing outside its own series,
which is why it sits in
this group and in the Reports-only tier rather than in Measure, where the other
trend recorders are. The tier table and the definition now say the same thing:
§Write authority counts an appended row of a dated series as durable state only
when a lane other than its writer reads it back, and this row is an `own series`
read back by nothing but the next night's diff, so it is not the system's record
(#3445). `scripts/maintenance/corpus_shape.py` is #90.

---

## Measure: #60, #82, #70, #36, #76, #86

Say whether any of it is working. Five of the six change nothing — four of the five
that still run, plus #36, which has changed nothing since it was archived; #76 is
the only monitor in the fleet with authority to act on what it finds.

| ID | Freq | Watches | Role |
|----|------|---------|---|
| #60 | daily | the graph | Knowledge Health Report: god entities (>20 facts), thin (<2), orphans, stale facts, contamination, near-duplicates, provenance coverage |
| #82 | daily | retrieval | 88-query retrieval eval (`yaml.safe_load(open('eval/vault_recall_queries.yaml'))['queries']`, measured 2026-11-27; 86 on 2026-11-12, 81 on 2026-10-26, grown from n=20 at `98fa216b`) against production's recall defaults; records the trend |
| #70 | weekly | the skills library | `scripts/skill_lint.py`, advisory, exit 0 always — **eleven** categories, not the five first listed here: `DEAD`, `MISSING_DESC`, `DRIFT`, `DUPLICATE`, `STALE`, `PHANTOM_TOOL`, `MISSING_SCRIPT`, `INJECTION_PATTERN`, `DEAD_SYSTEMD_UNIT`, `DESCRIPTION`, `BURIED_TRIGGER`. Read-only over the library; writes `skill-lint-report.{md,json}` for #83's mandated read, not for a human |
| #36 | daily | the vault | **Retired 2026-09-23 (#1012)** — the row and the id stay because the group tables pin each other; its task file is in `_archived/` and nothing dispatches it. Read the groundskeeper queue and report counts, health score, and whether the timer ran — the queue and its write ledger are deleted now too (retention-sweep store 10, `d24c7ecd` #1574), so there is nothing left to read |
| #76 | daily | the fleet | Queue health: per-task failure rate, timeouts, empty runs, `[SILENT]` rate, GPU-hours; reports the poisoned and quarantined rows the queue sweep has already triaged, and pauses failing tasks |
| #86 | daily | the Inner Voice observer | Nightly grader run appended to a metrics series; flags a sustained `dropped_rate` breach |

**One of the six has no consumer, and it produces nothing.** #36's queue held
31,291 items and nothing read it back (below).
The retention sweep has since deleted it: store 10 unlinks `groundskeeper-queue.json`
and `groundskeeper-writes.jsonl` from the `_pipeline` store directory past
`GROUNDSKEEPER_QUEUE_MAX_AGE_DAYS = 30`
(`scripts/groundskeeper/retention-sweep.py:789`, moved again by #4843's and #5006's store docstring landings above it), added by `d24c7ecd` (#1574) —
measured 2026-10-26, again 2026-10-29 and again 2026-11-27,
`ls ~/lloyd-data/_pipeline/groundskeeper*`
returns no such file, so #36 no longer produces anything at all. The other member
this section counted as unconsumed, #70, has a consumer now, and #3453 is what gave
it one: #83's SKILL.md makes reading `~/obsidian/autonomy/skill-lint-report.json` a
step of every run ("**Read the JSON, not the markdown**", whose same rule forbids #83
from re-running the linter because #70 is the only writer), bounds that run on the
file's `generated_at` against #70's weekly frequency, and requires a `lint_report:`
line in every summary reading `fresh` / `stale` / `absent` — so a run that skipped
the read is visible from outside rather than silently unread. There is still no
`depends_on` between the two and none is wanted: #83's own skill rules that
`depends_on: 58` stays, because a daily job also pointing at a weekly one would be
held six days of seven by the freshness gate. The binding is the reported line, not
the scheduler (#3453).

**A monitor that reports success when it cannot see the thing it monitors is
worse than none.** #60 exits 2 (`EXIT_ALARM`,
`scripts/memory/knowledge-health-report.py`, `EXIT_ALARM = 2`) and alerts when the store
cannot be read, when active edges fall below half the
baseline, when any directory holds facts about another entity, when fact records
carry no `entity:` tag over the hygiene floor (#2474), or when any fact file
carries duplicate fact IDs — and since #3222 it also alarms when the degraded-edge
comparison cannot run at all: `memory-graph/graph-baseline.json` absent,
unparseable, or holding no positive `active_edges` while the store reports edges
(`_alarms`, the `baseline <= 0 and active > 0` arm), because a rail made blind by a
wiped floor would otherwise report a clean night. #84 exits 2
when the graph could not be read. It is the same rule
`_is_dependency_met` used to get wrong: `if not dep_task: return True` silently
unblocked every dependent of an upstream whose file no longer answered, and #558
(Alan's ruling, 2026-09-13) replaced it with a fail-closed gate —
`_dependency_refusal` now warns and holds on an id no task file answers, which is
the shape the evidence verifier's `insufficient` verdict is written against.

#60 is also a reader, not only a reporter: since #2821 every run pulls in #94's
referential-integrity ledger (`autonomy/referential-integrity-latest.md`, through
`read_referential_ledger`) and publishes its four counts as a "Loaded-memory
referential integrity" section, treating a dangling TOTAL as the standing baseline and
raising a finding only on a nonzero newly-dangling delta. That is an edge from §Watch
the machinery into a member of this group, and it is why a #60 report can be red for a
reason the fact store itself does not contain.

**#82 must pass no flags.** Until 2026-09-04 it ran `graph_rerank=False/alpha=0.5`
against a production serving `True/0.3` and scored a configuration nobody used.
Every record now carries `matches_production_defaults`, and a `false` there means
the run is not comparable to the others. The converse does not hold: the field is
a conjunction over six knobs (`graph_rerank`, `rerank_alpha`, `graph_top_k`,
`graph_hops`, `seed_top_k`, `djev_rerank`, `eval/run_eval.py:2844`) and graph
expansion is deliberately a *sibling* field (`expand_graph_matches_production`),
because production defaults it False while the eval runs it on as a measurement
choice (#1000). The comment block introducing those knobs counted them wrong until
#3454, whose test now reads the conjunction's own terms out of that file. The
corpus is no longer the 20 queries this row once advertised:
`98fa216b` (2026-09-20) grew it n=20 → n=78 because at n=20 the nightly could not
detect the change it exists to detect, and it holds 88 (measured 2026-11-27; 81 on
2026-10-26, 86 on 2026-11-12 — the count grows with every triaged recall failure, so
any figure quoted here is dated or it is wrong).
The 27-query reserve beside it (`eval/vault_recall_holdout_queries.yaml`, #1412) is
scored only by the post-landing automod paired check — `run_eval.py` refuses a
`nightly*` label over it — so this trend is a dev-set number by design. What orders
it behind #81's index maintenance is the edge its own file declares, `depends_on: 81`,
so the scheduler's dependency gate is what can hold #82 back: with no successful #81
run for the current period `_dependency_refusal` holds this job fail-closed (#558).
That is the reflection chain's rule — what orders a chain is the freshness half of
`depends_on`, not the clock — and the `preferred_hours` window is ordering on top of
the edge, never instead of it. It takes 254–1,039 s against its 1800 s ceiling — 27
runs, mean 504 s, the longest at 58% of the ceiling and no failure among them
(`workers.db` `runs`, 2026-10-28 to 2026-11-26, read 2026-11-27). If a night's writes
hurt recall, this is where it shows up.

**#70 owns half of "wrong skill" — four buckets, two of them disclaimed.**
`MISSING_DESC` and `DRIFT` are the pair this section used to name, but the
description-side case now has four arms: `DESCRIPTION` counts the skills the prompt's
index shows by name alone because the description is empty or longer than the
renderer clips to (the clip read through `app.prompt_builder`, never restated in the
linter), and `BURIED_TRIGGER` (#4374) asks what survives that cut over only the skills
the renderer granted a line — 191 over-cap descriptions were just 68 rendered lines on
2026-11-19. What the linter prints beside each count matters as much as the count:
`CATEGORY_TRUST` marks `DRIFT` and `STALE` `"no"`, so a zero in either means "nothing
this arm can see fired", not "none drift". The other half — a
procedure that has rotted — belongs to #83 Stage 3 in
[Distil](#distil-38-42-39-40-47--56-57-58-83--54), which appends a correction
rather than rewriting.

**#76 reads `/api/autonomy/health`, which reads `workers.db` and not the
per-task run records.** 237 pool-timeout rows
carried a NULL `task_id` and were unreachable from any per-task view by
construction — a task that timed out on every single run was indistinguishable
from a healthy one. (That pile is history, but the shape it named is now the
ordinary one: read 2026-11-27, the `runs` table — which the sweep prunes, so its
oldest row is 2026-10-28 — holds 9,215 NULL-`task_id` rows of 10,348, because the
named worker sources (`autotriage`, `owed-check`, `autocode`, `board-steward`, …)
legitimately carry no autonomy id, and exactly **one** of those 9,215 carries a
`timed out` summary. A NULL id is therefore no longer the tell it was; the per-source
half of the same store, `/api/workers/health`, is what reaches those rows, and #76's
Step 3b reads it.) Its poison step is read-only: the deterministic sweep in
`workers/maintenance.py` triages that pile — one bounded revive for a transient
cause, `quarantined` for a structural one — and #76 reports those rows and the
sweep's own escalation tally instead of overwriting them, because until #1578 its
write named no `source` and reached rows owned by other sources. It pauses any
task with 3+ consecutive failures and a >50% fail rate.

**A value that resolves to nothing is shaped like an outage.** A field whose
*value* resolves to nothing parses clean here and fails at dispatch, which is the
class backlog **#811** added these checks for. A `model:` no engine serves is the
sharpest case: `resolve_model_alias` rewrites only `secondary` → `primary`,
`_get_model_env` returns `{}`, and the run then goes to the *primary's* endpoint
(the hardcoded `base_url` fallback) under a name it does not serve, where the
engine answers `404 The model 'eco' does not exist.` A 404 is shaped like an
engine being down, which is the class `_record_failure(kind="infra")` deliberately
keeps off the retry budget — so a permanently misconfigured task can look like a
transient outage indefinitely. So the linter checks that each value *resolves*, not
merely that the field is present: a `depends_on` whose upstream parses but is
parked at any status other than `up_next`/`in_progress`; a `model:` that is neither
a key of `models:` nor one of its declared `alias` values; a `skill_name`/
`skill_path` with no `SKILL.md` (or, for a path-valued reference, no file) behind
it; and since backlog **#1577** a `requires_slot:` naming a program whose enabled
flag is false. That last one is invisible to name resolution, because `secondary`
is still a key of `models:` after the slot behind it was retired. Since **#1555**
the two writers that arm a task refuse a disabled slot outright
(`app/autonomy.py::slot_arm_block`); this linter is what says the same thing before
anyone arms anything.

**#86 measures the observer, not the model.** It runs `scripts/iv_grade.py
--json` — which opens `usage.db` with `mode=ro` and writes nothing in it — and
pipes the result into `scripts/iv_metrics_record.py`, which appends **one row per
run** to `_pipeline/reflection/iv-metrics.jsonl`; it has run nightly since
2026-09-15 (measured 2026-11-27: 71 rows over 67 dated nights, newest `recorded_at`
2026-11-26T09:01:12Z). One row per *run* and not per night is the distinction that
reaches the bound: 2026-11-19 and -24 each carry two rows, because a second run on a
night that already had one appended another, and until backlog **#4623** the breach
median counted `DEFAULT_WINDOW_ROWS` (7) **rows** with no per-night key of the kind
#90 puts on its own diff base — one doubled night therefore held two of the basis's
eight slots. It counts **nights** now: one rate per UTC `recorded_at` date, the later
run for a night winning, so the window can no longer be weighted twice by whichever
run happened to land last. Four of its 27 runs since 2026-10-28 recorded `failed`, and
three of them — 2026-11-19, -24, -25 — were killed at the 300 s ceiling (300.2–300.3 s)
with their row already written 3–6 s in. That wedge was the run calling
`automod_vault_land` to commit its own mirror — a synchronous multi-minute call that
outlasts a 300 s ceiling every time — and #4563 removed it from the skill on
2026-11-25 (`9f185e42`), naming the nightly vault-commit sweep as committer instead; a
second hang class on this task after #2704's, closed the same way, by taking the slow
step out of the run rather than by raising the ceiling. The series had kept those
nights while the runs reported failure, which is the mirror image of the alarm-night
#2619 publishes. What it watches is whether the observer's verdicts arrive at all:`dropped_rate` is dropped verdicts over `llm_calls`, the share of the observer's
judgment calls that returned nothing because the deadline expired or the call
errored, so it turns "the observer seems quiet today" into a trend with a bound
on it. Since #4345 the same row also carries the per-call latency percentiles
(`latency_ms_per_call_p50/p90/p99`) and `latency_p90_over_sync_deadline`, judged
against the observer's own deadline as read from config rather than against a guessed
bound. Which deadline, and over which calls, is what #4673 corrected: the observer
takes `inner_voice.observer.thinking_timeout_seconds` — **20,000 ms** — whenever
`inner_voice.observer.thinking` is true, which is what `config.yaml` ships, and reads
`inner_voice.observer.timeout_seconds` (8,000 ms) only as the non-thinking fallback,
so a row stores `sync_deadline_ms` 20,000 with `sync_deadline_source` naming the
thinking key, and the flag `latency_p90_over_sync_deadline` is ruled on
`sync_latency_ms_per_call_p90` — the LAST LLM call of each turn, the terminal review a
spoken turn waits behind — and not on the blended p90, which is mostly off-critical-path
reviews running on `async_timeout_seconds`. Those are two separate figures, and until
#4673 the row had only the blended one: measured 2026-11-28 over the window since
2026-11-23T23:00, blended p90 **13,022 ms** over every non-error call beside a
sync-only p90 of **9,290 ms** over 422 terminal reviews, none of them over 20,000 ms.
A false flag therefore does not mean nothing is over a deadline — the live breach on
that traffic is the async path's, its p90 13,763 ms against `async_timeout_seconds`
12,000 ms, which #4673 deliberately leaves unflagged as a scope ruling. So the series
asks whether the verdicts arrive *in time* for the turn that waits behind one, and not
only whether they arrive — and a percentile stays `None` on an empty sample rather than
being written as 0. Where the dropped-rate threshold sits is a ruling too, and not an
implementation detail, so it lives in `DEFAULT_THRESHOLD` in the recorder and is
deliberately not copied here.
This is the group's rarest shape — a report that has a consumer, and the consumer
is its own recorder: the median over the last `DEFAULT_WINDOW_ROWS` (7) UTC
nights — nights, not rows, one rate each, per #4623 — decides a sustained breach
once at least `MIN_BREACH_ROWS` (3) exist, and
`announce(level="warning")` fires it once per breach, so the series is read back by
the thing that alerts on it. There is a second consumer since #2121: the run also
mirrors the file into `~/obsidian/knowledge/inner-voice/iv-metrics.jsonl` through
`scripts/iv_metrics_mirror.py`, which refuses a shrink, a missing source or an
empty one (`mirror-shrunk` / `source-missing` / `source-empty`) with exit 1,
because on 2026-09-23 the data-root cutover let a bare `cp` write a 1-row file over
the 11-row committed mirror. Two prohibitions are contract rather than taste. **Nothing in
this job writes `usage.db`** — `scripts/iv_grade.py` keeps its read-only open, and
`tests/test_iv_metrics_series.py::test_run_leaves_usage_db_byte_untouched`
compares the store's SHA-256, mtime and `sqlite_master` dump across a full run.
**A night whose grader emitted no JSON is never hand-written into the series**:
exit 3 means nothing was appended, and an invented row is an outage dressed as a
datapoint that also moves the next median. A missing night is supposed to stay
visible as a gap.

### #36 and the groundskeeper queue

> **Retired 2026-09-23 (#1012, Alan's ruling).** The nightly survey, its queue
> writer (`queue_io.py`), the weekly summary and both consumers
> (`process-groundskeeper-queue.py`, `batch-process-orphans.py`) are deleted,
> the `lloyd-groundskeeper-survey` timer and service are removed, and #36 is
> archived. In the queue's whole history, 30,990 of 30,990 recorded actions
> were skips of one false-positive class, and nothing repaired an item. The
> section below is the record of why; git history has the code.

The survey is the only vault-health number this machine produces, and it is
**a measurement with no consumer**.

`scripts/groundskeeper/groundskeeper-survey.py` (deleted by `201901b4`, #1012, on
2026-09-23) walked the vault plus the
~63,000-file fact tree across 11 categories and wrote
`_pipeline/groundskeeper-queue.json`. It ran at 02:30 under the
`lloyd-groundskeeper-survey.timer` systemd user unit and took about 40 minutes.
Three roots, and the distinction matters for reading any item it emits:
`VAULT_ROOT` is `~/obsidian`, `FACTS_DIR` is
`~/lloyd-data/_pipeline/vault-derived/facts` — **outside the vault** — and `MEMORY_MD`
is `~/obsidian/lloyd/MEMORY.md`.

**The scan belongs on a timer and not in a turn, and that is an incident.** Until
2026-09-03 #36 ran the survey inline. A 40-minute scan is longer than any agent
tool call can wait: the Bash timeout killed it at 2–5 minutes, the agent
backgrounded it and burned the rest of its budget polling, the task timed out
roughly **70 times a week (~12 GPU-hours)**, and each dead run left an orphaned
scan still running and competing to overwrite the queue file. #36 was
restructured that day into read-and-report — `timeout_seconds` 900 → **180**,
daily, skill `groundskeeper-survey` — and runs now take 9–70 seconds. Nothing in
the survey needs an LLM. The task file and the skill both say *do not run the
survey here*, and the reason is a comment in
`lloyd-groundskeeper-survey.service` so it survives the next person who wonders
why a timer runs a script an agent could call.

**The queue's consumers are gone.** Autonomy tasks #33 (Groundskeeper Fix Loop)
and #34 (Groundskeeper Research) drained it; neither exists in
`~/obsidian/autonomy/` nor in its `_archived/`, no live task names the
`groundskeeper-loop` or `groundskeeper-research` skills, and
`autonomy-runs/33/` and `/34/` are empty directories. As of the 2026-09-11 03:19
run the queue held 31,291 items — 27,399 pending, 3,892 skipped — at a health
score of 58.4, and nothing read it back. Neither file survives: the retention
sweep's store 10 deleted the queue and its write ledger (#1574; measured absent
2026-10-26), which is the only repair this queue ever received.

Four properties worth knowing before touching any of it:

- **A verdict is permanent.** Idempotency is preserved by *dropping*, not by
  re-emitting: each check looks its item's stable id up in the previous queue and
  skips it when the status is `done` or `skipped`. So a resolved item never comes
  back, anything re-emitted is always `pending`, and once something marks an item
  `skipped` no later survey raises it again however the vault changes.
- **The write was atomic with an item-count check before the rename, and every
  writer shared it.** Since 2026-09-19 (#899) the guard was one function,
  `scripts/groundskeeper/queue_io.write_queue_atomic`: serialise to a `.tmp`,
  re-read it, compare the re-read item count against what was intended, and
  rename only when they match — on mismatch the temp goes, the live queue is
  left byte-identical, and `QueueWriteError` is raised. The survey,
  `scripts/memory/process-groundskeeper-queue.py` and
  `scripts/memory/batch-process-orphans.py` all called it until `201901b4`
  (#1012, 2026-09-23) retired all three; the survey used to keep
  the check inline, which is exactly how the two consumers came to re-dump a
  9.3 MB queue nightly from outside it. Each write also appends one row to
  `_pipeline/groundskeeper-writes.jsonl` naming the writing script, its pid, the
  item count before and after, how many items that run stamped, and the
  `generated_at` it read. All of this exists because of the **2026-03-30
  incident**: the fix loop processed four `BROKEN_LINK` items and wrote *only
  those four* back over a queue holding ~2,700, destroying the accumulated
  `done`/`skipped` status of everything else — which by the rule above is
  unrecoverable. The guard lives in code rather than in the skill because a rule
  an LLM has to remember is not a rule.
- **79% of the queue names a path that does not exist.** `check_thin_profiles`
  writes `source_file: memory/facts/<entity>/`, vault-relative;
  `~/obsidian/memory/facts/` is gone and the fact tree moved to
  `~/lloyd-data/_pipeline/vault-derived/facts/` (`VAULT_FACTS_ROOT`,
  `app/paths.py:310`). That is 15,299 `THIN_PROFILE` plus
  9,559 `ENRICH_THIN_PROFILE` items each naming a directory nothing can open.
  `STALE_FACT` is wrong more loudly: `relpath` against `VAULT_ROOT` on a path
  outside it yields a `../lloyd/...` escape.
- **20% of the composite score is structurally zero.** Three of the eleven
  denominators are the literal `100`, marked `# Approximate` in the source, and
  the per-dimension score is `max(0, (1 - count/total) * 100)`. `large_doc`
  scores 0 whenever the vault holds more than 100 large documents — it holds 148
  — and carries 10% of the weight. `orphan_files` scores 0 because numerator and
  denominator count different populations: the denominator excludes `memory/`,
  `agents/` and `skills/` while the scan does not, so orphans found under
  `memory/` land in the numerator and not the denominator — 3,892 against 3,756.
  Another 10%. The headline 58.4 is that much below what its own dimensions
  describe; the fix is making the denominators real, since raising the constants
  only moves the cliff.

Two defects the retirement left behind. Neither is live any more, and the second
is now a lesson rather than a bug:

- **The orphan skipper ran, and was anonymous until #899.** 253 of the
  queue's 278 skipped `ORPHAN_FILE` items read reason `hub-page-linked-survey-bug`
  and 25 read `legitimate organized project file in folder hierarchy` — the two
  strings belong to two different scripts
  (`scripts/memory/process-groundskeeper-queue.py` and
  `scripts/memory/batch-process-orphans.py`), and only the first wrote a log row,
  so one of the two writers was invisible to `_pipeline/groundskeeper-log.jsonl`
  entirely. The population was still growing at the last measurement: 30,990 log
  rows on 2026-09-19, one
  batch on every one of the 15 days 09-04→09-18, at run times drifting between
  10:21 and 14:23 UTC — not a timer, consistent with an agent turn. **What ran
  them was never identified** (no timer, no autonomy task, no worker source, no
  skill names either script), and the scripts were deliberately left in place at
  the time because deleting an unattributed nightly job turns a silent write into
  a silent failure. That decision did not survive the week: `201901b4` (#1012,
  2026-09-23) deleted both, with the survey and its queue writer. What changed on
  2026-09-19 (#899) is that the next pass would have been nameable
  from disk: both consumers stamped a log row per item they touch — so the
  second writer's reason finally appears in the log — and every queue write landed
  a row in `_pipeline/groundskeeper-writes.jsonl` naming its script and pid.
  Reading the caller off that file after two nightly passes was the open
  needs-human step on #899, and it is now unreachable: `201901b4` deleted the
  scripts and store 10 of the retention sweep (#1574) later deleted the queue and
  the write ledger, so no ledger survives to name the caller.
  The compounding effect stopped with the queue, but the question it was carrying
  did not: whether an auto-skip verdict should exist at all is Alan's call, because
  a `skipped`
  item is never re-raised, so a category worth 10% of a rebuilt score would be
  zeroed a little further every night by a repair for a bug that was fixed.
- **Frontmatter is read in a 2,000-byte prefix.** `build_relation_inbound` and
  `check_stale_relations` both `read(2000)` and regex the front matter out of
  that prefix, so a `relations:` block starting past it is invisible twice over:
  its targets get no inbound credit and can be reported as `ORPHAN_FILE`, and its
  broken paths are never reported at all. This is the shape of the bug the
  dashboard's `_frontmatter` reader had — a flat byte prefix hides precisely the
  files with the longest front matter, which are the files with the most
  relations. Unfixed, and moot since `201901b4`: `build_relation_inbound` and
  `check_stale_relations` match no file in the tree (measured 2026-10-26,
  `grep -rn` over `~/lloyd` → 0 hits), so the code is git history and the shape is
  what is left — it fails silently in both directions, which is why the dashboard's
  reader had the same bug and why a byte prefix is the wrong primitive.

**Two orphaned skills were loadable; both are archived now and the orphan moved.**
`978aa34b` (2026-09-19, item #900) set `status: archived` on the five unbound
skills at once, so `groundskeeper-loop` and `groundskeeper-research` — whose Step 1
was literally
`Bash("python3 ~/lloyd/scripts/groundskeeper/groundskeeper-survey.py")`, the scan
that cost ~12 GPU-hours a week until 2026-09-03, and whose log path
`groundskeeper-research-log.jsonl` never existed — load nowhere and are absent from
the advertised index; `groundskeeper-research` now sits under `skills/.archived/`.
The lesson survived as a live defect on a third skill: `groundskeeper-survey` is
still `status: active`, is named by no live task (#36 is archived), and its whole
procedure is to read the `_pipeline` store's `groundskeeper-queue.json`, the file the retention
sweep now deletes (#3452). An orphaned skill is not inert: it is retrievable by
name, and being one generation retired is not the same as being gone.

---

## Watch the machinery: #91 #92 #93 #94 #95 #96 #97 #99 #100 #101 #102 #103 #105 #106 #107 #109 #112 #113 #114 #115 #116 #117 #118 #119

Measure asks whether the fleet is working. These twenty-four ask a different question —
whether the *machinery the fleet runs on* still looks like what its own
documentation says — and they read it from outside: the engine's reasoning traces,
the serving process's cache and KV window, other jobs' run records, the memory
surface a prompt is assembled from, the mitigations that stop a run, the decision
engine on GPU 2, the self-modification loop's own landings, the exhibit rate and the tool-call quality
rate swept out of the session corpus. None of them is
about a job's output, which is why they are not scattered through the six groups
above and why they arrived as a block: seven of them were created between
2026-09-29 and 2026-10-11 and none of those seven had an entry here until #2630;
the eighth, #99, joined the directory and this table both on 2026-10-16 (vault
commit `5394a06e`, 01:35Z; its own `created:` is `2026-10-16T00:00:00Z`); the
ninth and tenth, #100 eval instrument index publish and #101 gate-to-land lag
daily record, landed in the directory on 2026-10-16 (their own `created:` stamps
are `2026-10-16T13:00:00Z` and `2026-10-16T20:50:00Z`) and entered these tables
two days later, on 2026-10-17, because the membership node named the omission and
a person had not read the directory. Neither had run when the row was written (`select count(*)
from runs where task_id=100` over `~/lloyd-data/workers.db` returned 0 rows as of 2026-10-17,
and so did the same read for 101), and both do now: 14 rows for 100 and 22 for 101, newest
`2026-11-15T05:23:02Z` for each, on 2026-11-16, against 18 and 22 dated rows in their two
journals — so what was stated here from the script and its skill is confirmed against artefacts,
and the caveat #98 still carries at §Canonicalize is left holding by that one task alone
(`draft`, 0 rows, same query and date). Both append one dated
row to one journal outside this repo — #100 by running `python -m scripts.eval_instrument_index`
with nothing added to it, #101 by `scripts/maintenance/gate_to_land_lag.py --record`, where
the flag is the only thing that makes the run append rather than merely print. That is the
recorder shape #97 (#2572) arrived with, and it is what settled #100's group: the owed-check
pass ruled on 2026-10-17 (#2881's owed list) that #100 belongs here beside #97 — it appends
one dated row to one journal outside the repo and files nothing — and that §Measure stays
closed to it, because §Measure is the group whose jobs score the fleet: being about an
instrument is not the same as measuring it. Re-opening the placement needs a measurement of
§Measure's counts moving, not a subject-matter preference.

The eleventh and twelfth, #102 find-all arms run and #103 code rules census weekly,
landed in the directory on 2026-10-18 and 2026-10-19 (their own `created:` stamps
are `2026-10-18T07:42:00Z` and `2026-10-19T01:40:00Z`) and entered these tables on
2026-10-19 because the nightly skills-management Pre-Flight named the omission — the
fourth time the directory ran ahead of the two tables, and the moment #2895's
filing-time report was built to speak at. #102 is `status: draft` carrying a `parked:` field —
owed-check ruled on 2026-10-25 under #3064 to hold it out of every pool until a person removes
the tag, which is a different state from merely unworked — and has never run (`select count(*)
from runs where task_id=102` over `~/lloyd-data/workers.db` was 0 on 2026-11-12 and is still 0 on
2026-11-16) while #103 has been armed and has run three times (3 rows, newest
2026-11-15T05:19:11Z, same query and date); the rows record what a filed task file names,
which is how #98 and #100 are
already listed here. Their tiers split, and the split is the tier table's own
question — may it write while nobody is watching — not the size of what it leaves:
#102 publishes its own measurement table and trial rows under `eval/measurements/`
and files nothing, so its write *is* its report and it sits with the reporters,
while #103 drives `scripts/maintenance/code_rules_census.py`, and that script opens
a backlog item itself whenever the census has hits, which is a board file another
job or a person acts on — the #92/#93/#99 shape, so #103 is in the unattended-writer
tier. #3012 is where that reading was taken and where both rows were written.

| ID | Freq | Job | Reads | Writes | Must not |
|----|------|-----|-------|--------|----------|
| #91 | daily | Nightly thinking-fidelity prevalence series (`thinking-fidelity-prevalence-series`, #1770) | every session under `~/lloyd-data/sessions` in BOTH stored forms — `*.json` and the retention sweep's `*.json.gz` archives, one enumeration shared with `scan_store` through `app.thinking_fidelity.session_paths` since #3590, which is also what puts `files_archived` on every row (a `*.json`-only glob let 2026-09-26 print `files: 4, blocks: 120, flagged: 0, scanned: true` over a day that held 4 plain files and 725 archives) — walked once by `scripts.thinking_fidelity_scan --record --per-day` (#2819: the day roll-up and the whole-store row were two walks over the 10,082 `*.json` of 2026-10-16, and the whole-store row now carries the walk's own `scan_seconds`) | one row per calendar day plus a final `scope: whole_store` row, appended to `~/lloyd-data/_pipeline/metrics/thinking-fidelity-prevalence.jsonl` | `config.yaml` or `preserve_thinking_iterations`: switching the capture to `false` makes the marker rate fall without one fabricated trace going away, which is the failure #1510 closed |
| #92 | daily | vLLM prefix-miss daily (`vllm-prefix-miss-daily`, #2006) | `usage.db`, `event_logs/*.events.jsonl`, and the primary engine's status lines in `~/lloyd-data/logs/services/agent-llm-primary.log*`, through `scripts.vllm_prefix_miss_window` | `~/lloyd-data/vllm-prefix-miss/vllm_prefix_miss_<counted-day>.json`, plus a backlog item when a §10 trigger moved or a day is about to rotate out of the ~11-file log window uncounted | stage or commit anything: `workers/sources/arch_review.py` and an automod round are the two things that commit onto live main, and a nightly reader that staged its own fixture would be a third |
| #93 | daily | Step conformance replay (`step-conformance-replay`, #2104) | the last 7 days of run traces under `~/lloyd-data/autonomy-runs`, replayed against each task's learned `expected_steps` ledger by `scripts/step_conformance.py replay --days 7 --support 1.0 --escalate-writes` | its printed lines verbatim into its own run record, and the one escalation: a backlog draft for a flagged run that wrote no artefact every other run of its task wrote | `learn --out` and `replay --json`; the ledger and the trajectory store stay closed for writing, and the job never adjudicates, promotes, closes or re-triages the draft it filed, never injects into a session, never opens a round |
| #94 | daily | Referential integrity ledger (`referential-integrity-ledger`, #2151 from #882) | every backticked path and `path:N` cite in `lloyd/MEMORY.md`, `lloyd/USER.md` and `memory/mental-models.md`, resolved against the repo, vault, data root and the citing file's directory | `~/obsidian/autonomy/referential-integrity-latest.md` and a dated copy under `~/obsidian/autonomy/referential-integrity/` — the only two paths it may touch, both through Bash; exit 1 is the expected result every night, because baseline dangling cites exist | edit a cited memory file or any other file, fix a dangling cite, pass `--expect-dangling` to move a number, file an item, or read an unchanged count as a problem to escalate |
| #95 | daily | Mitigation drill, read (`mitigation-drill`, #2432 over #703/#2153) | `GET /api/workers/status`'s `.mitigation` block — one Bash call — which publishes what `~/lloyd-data/mitigation_drill.json` holds | nothing at all: `python -m scripts.mitigation_drill` from the pool's maintenance seat is the only writer of that state file, and a drill run of its own is refused while a self-modification round holds the pool | fire the drill, re-run the GET to refresh a stale reading or to confirm a `no-op`, edit the script, the state file or a threshold. A latest classification of `no-op` is a control regression to be named in one line; `{"state": "never-run"}` is a report, not a failure |
| #96 | weekly | djev name-prior probe (`djev-name-prior-probe`, #2215 from #1452) | the pinned corpus `eval/djev/name_prior_corpus.jsonl` — 38 prompts on 2026-10-12, 10 dedupe / 10 entity / 10 edges / 8 rank, whose `sha256` every report records — one `choice` question per prompt against the decision engine | `~/lloyd-data/eval/djev/name_prior_<report date>.json`, the probe's default `--out-dir` since #2455, so a run leaves no file inside `~/lloyd` for anybody to `git add`; the date key is the run's **UTC** day (`build_report`'s `_now()` instant converted with `timezone.utc`), the same calendar the `runs` row that records this probe is stamped in, so the weekly series joins to `runs` on date — it used to be the probe's *local* date, which is why `name_prior_2026-10-11.json` on disk is the report whose `runs` row reads `2026-10-12T06:30Z` and why an artefact can read as missing on the day it ran (#2820); `generated_at` beside it keeps that zone's offset | add a flag — `--samples`, `--url`, `--out-dir`, `--date` and `--corpus` are all absent from the command the skill gives — re-run the probe, or edit it; exit 3 means the engine was unreachable, no report was written and no flip rate was measured |
| #97 | daily | automod landed-outcomes daily record (`landed-outcomes-daily-record`, #2572 from #2378) | `git log`/`git show` over `~/lloyd` plus the automod ledger, split by author and put through a Wilson interval by `scripts/automod/landed_outcomes.py`; it makes no model call | exactly one JSON row appended to `~/.local/state/lloyd-automod/landed_outcomes.jsonl` — `--record` is what makes it append, and without the flag the module prints, writes nothing and still exits 0 | add `--since`, which moves the window every rate in the row is measured on; edit, truncate, re-sort, compact or dedupe the journal; run it twice in one turn; hand-write a row |
| #99 | weekly | supply-chain inventory regen (`supply-chain-inventory-regen`, #2796 from #2593): enumerate every distribution installed in the venv roots this box's launch scripts name, scan the set offline with `app/harness/supply_chain_inventory.py`, and compare the two headline numbers with the previous dated report, falling back to the values quoted in its own `description` (the committed artifact's 698/150 of 2026-10-11, the 2026-10-16 reading of 906/150) | every `~/lloyd/.venvs/<name>/lib/python3*/site-packages` a launcher under `agent-services/` names, plus the account user-site `~/.local/lib/python3.*/site-packages` — the roots `site_roots()` walks; no `~/lloyd-data/venvs` exists and no run opens `eval/supply-chain/baseline.yaml`, and the scan opens no network | the synthesised per-site requirements and the merged scan input under `~/lloyd-data/supply-chain/observed/`, one dated JSON report beside that directory, and a backlog item only when the *missed-advisory* delta moves or the committed verdict's meaning changes | calling `Write` or `Edit`; any `git` or `rm` command |
| #100 | daily | eval instrument index publish (`eval-instrument-index-daily`, #2797): run the publisher once, unflagged, read the journal back with `wc -l` for the row count, and report its one headline line | the seven instruments' own artifacts (`INSTRUMENTS` in the module is seven since #4656 retired its hand-run uptake arm on 2026-11-28 — the label corpus is spent and the probe exits 3 ahead of its only write, so no run can put a row in that store any more — after #4169 retired the arm that scored `~/.local/state/lloyd-automod/scorecard.jsonl` on 2026-11-16; both stores are out of the index, nothing writes either, and the module's own table comment carries each cause chain and route back) — the retrieval baselines under `~/lloyd-data/eval/baselines`, `~/lloyd-data/_pipeline/reflection/iv-metrics.jsonl`, `~/.local/state/lloyd-automod/landed_outcomes.jsonl`, `~/lloyd-data/eval/tool-quality`, `~/lloyd-data/eval/funnel`, `~/.local/state/lloyd-automod/gate_to_land_lag.jsonl` (#3541 on 2026-10-30) and `~/lloyd-data/eval/behaviour-exhibit/` — `app.paths.BEHAVIOUR_EXHIBIT_DIR`, registered by #3886 on 2026-11-07 (`52bd12e1`) and the store #109 writes — plus, since 2026-11-22, one reported-only `fitness_<bench>` arm per bench of `eval/fitness/manifest.yaml`, all read from the closing `summary` row of `app.paths.FITNESS_SERIES` (`fitness.jsonl` in the data root's eval directory) (`fitness_instruments`; weight 0.0, never averaged, outside the ruled `INSTRUMENTS` tuple), plus one reported-only `claim_audit` arm since `e99885ffb` (#4263, 2026-11-26), built by `claim_audit_instruments()` off the completion-claim audit's own store - same weight 0.0, same exemption from the tuple, `scheduled_by` naming #109's sweep, so a day with no dated artifact prints `missing or stale: claim_audit` in that same headline — each one's newest dated row, tiered by the maturity rubric and trended by Theil–Sen in `scripts/eval_instrument_index.py`; plain Python over files already on disk (0.09 s on 2026-10-16), no model call, no engine touched | exactly one JSON row appended to `~/lloyd-data/eval/instrument-index/instrument-index.jsonl` by `append_row`, the module's only write, which creates nothing outside that directory | never add a flag: `--no-record` appends nothing and still exits 0, `--now` stamps a row whose `date` is not today, `--out-dir` grows a series nothing reads; never rewrite, re-sort, compact or dedupe the journal, run it twice in one turn, hand-write or patch a row to keep the streak when exit 1 refuses the totals, file a backlog item or open a round — exit 1 is the designed output |
| #101 | daily | gate-to-land lag daily record (`gate-to-land-lag-daily-record`, #2858): join the newest passing `gate` row to the `promoted` row of the same `round_id` and append the day's lag distribution | `~/.local/state/lloyd-automod/promotions.jsonl` *and every* `promotions-archive-YYYYMM.jsonl.gz` beside it — 98,338 of the 116,772 ledger rows are archived (measured 2026-12-16 over `promotions.jsonl` at 18,434 rows and its four monthly archives, `202609` through `202612`; the same read on 2026-11-16 was 67,125 of 82,390 across three archives, and on 2026-10-15 26,798 of 47,767), so the archived share has run 56 %, then 81 %, then 84 % in two months and a reader taking only the live file now describes a sixth of the corpus and reports the shorter lag — through `scripts/maintenance/gate_to_land_lag.py --record`, and `--record` is the only flag the skill permits (`--state-dir` moves both sides off the live state dir, `--json` deletes the report lines a later reader checks) | exactly one JSON row appended to `gate_to_land_lag.jsonl` inside `~/.local/state/lloyd-automod/`, dated by its own `generated_at` and holding `p50`/`p90`/`p99` in seconds over the round count in `n` — the file #100's publisher reads as the `gate_to_land_lag` arm, eighth when #3541 landed it there on 2026-10-30 and one of the seven the ruled `INSTRUMENTS` tuple holds now that #4169 and #4656 have retired two (its first row is `2026-10-22T08:01:57+00:00`; `wc -l < ~/.local/state/lloyd-automod/gate_to_land_lag.jsonl` re-derives the streak), and the lag reaches the published index through that read alone, never from a copy of this journal — whose receipt is the printed `recorded → <path>` line because `main()` returns 0 with or without the flag; every p50 travels with the `n` it is computed over, so a thin week cannot read as a tight one | never edit, truncate, re-sort or re-stamp the promotion ledger or this journal, never re-run the day to move a number, never a second copy of the command in one turn; `identity_refuse_count` stays `null` because this reader joins only `gate`/`promoted` rows, and a moved-tree trend belongs to a human ruling on the #2859 chase |
| #102 | weekly | Find-all arms run (`find-all-arms-run`, #2962): drive the retrieval-phrasing A/B to completion and publish its table | the engine lock `~/.local/state/lloyd-automod/primary.lock`, waited on with a bounded timeout instead of `flock -n`'s silent exit, plus the four gold counts it re-derives before spending any engine time | `eval/measurements/find-all-<UTC-date>/trials.jsonl` and the published `eval/measurements/find-all-<UTC-date>.md` — the only artefact in this group that lands inside the checkout, left uncommitted as every measurement under `eval/measurements/` is | report the run's result from the turn that launched it: the driver runs 1.5-2.5 h against the pool's 3570 s cap and is started with `setsid nohup` precisely so it outlives the session, so the table is read on the next fire and never promised by this one |
| #103 | weekly | Code rules census (`code-rules-census-weekly`, #2995 from #2810): one whole-tree pass of the shipped content rules, through the one command the skill gives with nothing added to it | every tracked `.py` the census scans (1397 scanned of 1397 tracked on the 2026-10-19 dry run) against the rules in `scripts/automod/code_rules.toml`, with the allowlist, the suppression markers and each rule's own `covered X of Y` counted beside the hits — the denominators are the only thing a month-old row cannot reconstruct | one dated row `~/lloyd-data/_pipeline/code-rules-census/code-rules-census-<UTC-date>.json`, at most one per UTC day, **and one backlog item whenever the census has hits** — filing runs only after `write_row`'s `O_EXCL` claim is taken, so the day that writes the row is the day that files, and a run that cannot claim it files nothing and prints the filing the existing row already carries (#3257, which fixed the reverse order: `file_hits` used to run first and a same-day retry opened a second item for one signature) | pass `--no-file`, `--out`, `--tree`, `--rules-path` or `--backlog-dir`, each of which moves the measurement or the filing somewhere the next reader will not look; a second run in one UTC day is harmless now but never useful — it writes no row, so a signature the tree gained after the first run lands in no row and waits for the next pass |
| #105 | weekly | Check-health census weekly record (`check-health-census-weekly`, #3633) — the one row in this table whose Freq cell is the cadence its MODULE ships (`check_health_census.CADENCE`) rather than its task file's `frequency:`; the module remains the graded source because it is the artifact the cadence executes at, not because the field is frozen — the file has read `frequency: weekly` since #3782 closed it (measured 2026-11-12), the two agreeing for the first time; `CADENCE` now records the arming as well - `armed 2026-11-26 under #4106; dispatched by the scheduler` - and the file's `command:` is the unflagged module call, no window flag | the `--record` command its own `command:` names — no window flag, because the window is the module's own `WINDOW_DAYS` of 90 and no flag sets it — driving the `check_health_census` module over the automod ledger, its two monthly archives and the named eval arms, plus a caller census of the eval scripts naming their orphans | appends one dated row a week to `check_health_census.jsonl` outside the repo — a passes/fails-over-n and a mean/median rung duration per gate rung and per eval arm, and a vacuity verdict (alive / vacuous / not injectable) for every zero-fail check at or above its floor; report-only — it never retires, disables or weakens a check, which is the bound its own description states |
| #106 | daily | Published-maxima probe daily record (`published-maxima-probe-daily-record`, #3456) | the ONE unflagged call `scripts/maintenance/published_maxima_probe.py` (#3037's recorder, shipped in `621192c4`, carried by `bc171709`, with no caller until now), which re-derives the era-D paired-check population from `promotions.jsonl` **and every `promotions-archive-*.jsonl.gz` beside it** and compares each arm's ledger max against the paired-check constant published in the repo | appends one dated row a day to `published-maxima.jsonl` outside the repo — `ts`, `n`, both medians, both maxima, `over_bound_count` and the two published constants — and its alarm is strict upward equality with **no margin**, because the 25 % #3304 asked for is the bug being refused: at publication `905.3` sat 21.97 % under the ledger's 1,035.3 and `401.3` 16.02 % under 477.9, so a 25 % rule reads GREEN across 283 ms of real drift; report-only — it never re-publishes a constant, never touches the promotion gate (the live guard stays `over_budget()` in `workers/sources/automod_regression.py`) and takes no action on a red row, because the row is appended before the alarm is evaluated so a non-zero exit *is* a landed row. **What a red drift alarm now obliges (#5208, the ruling #3304 left open when it closed):** it obliges re-publishing the paired constant pair beside their own new ledger stamps, and it never obliges a change to the 1,600 ms bound, which is a fixed decision only a ruling moves (#1247; re-declined on the 2026-10-03, the 2026-10-25 and the 2026-12-14 reads, the last of which put the fresh peak 48.3 ms under the bound and still declined to lift it). The first re-publish has since landed: the row at `2026-12-15T17:46:12+00:00` reads `published_fresh` 1551.7 against `fresh_max` 1551.7 and `published_graded` 786.8 against `graded_max` 786.8, at `n` 2133 and `over_bound_count` 0 - green because the constants moved to the new stamps and the 1,600 ms bound did not. It is a *drift* alarm, not a budget alarm, and `over_bound_count` 0 beside a red row is its normal shape: the trigger is `published < ledger_max` with no margin, so the first record above a published figure re-opens it by design and a publish buys green only until that record. The cadence is therefore named rather than scheduled — the daily run is the sensor, one red row is the whole notification, and the fix is one re-publish beside new stamps, never a widened threshold and never a lifted bound |
| #107 | daily | scheduled-ceiling flip-gate daily record (`scheduled-ceiling-flip-gate-daily-record`, #3416 from #3195's owed entry): run the gate once and append the reading | the one command the skill gives — `python -m scripts.maintenance.scheduled_ceiling_flip_gate --record` — which reads the scheduler's own ceiling ledger and answers the single licensed question #2670 set: may the declared 33-name `scheduled-task` ceiling be flipped from SHADOW to `enforce`. Which ledger it reads is resolved by `readings_path()` following `LLOYD_SCHEDULED_CEILING_LEDGER`, **not** by the `--ledger` flag, and the per-name would-strip rates are over the row total — a denominator that moves with every turn and with the flip itself, which is why a PASS is not recomputable once `enforce` rows start landing; the script makes no model call | exactly one dated JSON row appended to `~/lloyd-data/scheduling/flip-gate-readings.jsonl` by `--record` — both verdicts, the row total and the `failures` table verbatim — appended *before* `main()` decides the exit code, so a FAIL is recorded exactly as a PASS is, and that file is the artefact the enforce-flip round is expected to read; `--record` is the only flag this cadence may pass, and until it existed the file held one hand-run row from 2026-10-23 | never add `--ledger`, which redirects the ledger the gate *reads* but not the destination the reading is written to, so a reading taken from a `/tmp` copy is filed beside that copy and deleted with it; never re-run a red reading, because exit 1 is the day's measurement and the row is already on disk — a retry is a second row for one day, and the literal `failed because` belongs to an append that did not happen and to nothing else; never edit the ledger or the readings file, file a backlog item, open a round, or license the flip, which is Alan's call and not this cadence's |
| #109 | daily | Behaviour-exhibit daily sweep (`behaviour-exhibit-daily`, #3886 from #3749's owed measurement; `status: draft` at filing, armed since — 4 rows as of 2026-11-16 (`select count(*), max(started_at) from runs where task_id='109'` over `~/lloyd-data/workers.db` → 4, newest 2026-11-15T04:32:34Z)): run `python -m app.behaviour_exhibit --days 7` exactly once and report the movement block verbatim | session transcripts under `~/lloyd-data/sessions`, windowed on `st_mtime >= cutoff` over the worker population only, with the store's own earlier dated artifact as the comparison base | one dated `behaviour-exhibit-YYYY-MM-DD.jsonl` in `app.paths.BEHAVIOUR_EXHIBIT_DIR`, and nothing else — it prunes its own artifacts past `RETENTION_DAYS = 30` as it writes, and #100's instrument index scores the `behaviour_exhibit` arm from that store at `cadence_days: 1` with no `hand_run_by_ruling` exception, so a day with no artifact prints `missing or stale: behaviour_exhibit` in the index headline. That the index scores the arm is not what places the row, though: #109 files nothing in the vault or the queue for another job or a person to act on | never add `--out`, `--sessions-dir`, `--registry`, `--max-files`: the first writes an artifact the index cannot resolve through the constant, the other three change what is measured while the report still reads as the corpus — and `--since`, `--until` and `--split-on`, added by #3885 (`199d319b`), are the same class and are in nobody's list yet: they move the window off `st_mtime` onto content dates, so a run that passes one scores a different corpus under the same artifact name; never substitute the tracked witness under `eval/measurements/behaviour-exhibit/` as the baseline, whose `measured_at` is a different run of the same night, 346 situations apart in the caption denominator |
| #112 | daily | loaded-memory dose-rate daily record (`loaded-memory-dose-rate-daily-record`, #4707 wired from #4122's owed list and armed by #4712 on 2026-11-29): run the recorder once and report the day's reading | the one command the skill gives — `python scripts/maintenance/loaded_memory_dose_rate.py --record`, `max_tool_calls: 4` — which measures the dose and the clearance of the three loaded memory files (`SOUL.md`, `MEMORY.md`, `USER.md`, the module's `LOAD_ORDER`) over its own `DEFAULT_WINDOW_DAYS` of 30 and makes no model call; the exit code IS the verdict, because the script prints no `verdict:` line at all | exactly one dated row per file appended to `loaded-memory-dose-rate.jsonl` inside `~/.local/state/lloyd-automod/` by `--record` — `record()` dedups on `(date, file)`, so `appended=0 skipped_already_recorded=3` is that guard working and not a gap, and the rows go on disk before `main()` returns its code, so a red reading (exit 1, a file under 1.0 day of clearance) is recorded exactly as a healthy one is; exit 2 is `app.data_root.CLI_REFUSED`, raised before the first git call when the tree is a worktree, which means nothing was measured and nothing appended | never add a flag to the one command: `--vault` in particular must NEVER be added, because it moves *which vault is measured* while the destination stays `scripts/automod/state.py`'s `STATE_DIR`, so a reading taken from a copy lands in the live journal and, on that dedup, claims the UTC date's slot and the day's real reading is skipped for the rest of the day; never add `--state-dir` (or set `LLOYD_AUTOMOD_STATE`), which moves the destination off the live series, nor `--window-days`, because every row carries `window_days` and two rows are comparable only at equal `window_days`; never re-run a red reading, never edit the journal, file a backlog item or open a round |
| #113 | weekly | Funnel census weekly record (`funnel-census-weekly`, #4765): run the writer once, unflagged, and report the rate and the artifact path it printed | `cd ~/lloyd && .venvs/lloyd/bin/python -m scripts.funnel_census --out-dir /home/alansrobotlab/lloyd-data/eval/funnel` over a 30-day window — the durable-artifact stores, the worker queue in `workers.db` and the skill/uptake roots — where the absolute `--out-dir` is mandatory rather than decorative, because `resolve_out_dir` raises `CensusWriteRefused` (exit 2) for a target inside the checkout and a worker tree anchors `app.paths.DATA_ROOT` inside its own | exactly one dated `funnel-<date>.json` in `/home/alansrobotlab/lloyd-data/eval/funnel/`, and nothing else — it refuses the stages it cannot measure instead of printing a zero (`stage used: REFUSAL no_mechanical_use_signal` is correct output), and #100's instrument index reads `stages[surfaced].rate` out of it as the `funnel_census` arm at `cadence_days: 7` with no `hand_run_by_ruling` exception, which is the cadence this file's `frequency: weekly` exists to honour: the arm declared 7 d from #2597 with `scheduled_by=None` and its newest artifact was 45 d old on 2026-12-01 | never pass `--days`, `--event-root`, `--workers-db`, `--skills-root` or `--uptake-dir`, each of which moves the population under the same artifact name; never run it twice in one task run, because two artifacts a week is a cadence change nobody ruled; never `Edit` or `Write` a file, and never touch `loss-audit-2026-11-26.json`, which is #2507's audit artifact sharing the directory by name alone and is not matched by the arm's `funnel-*.json` glob; never change `resolve_out_dir` to make a defaulted run succeed |
| #114 | weekly | Tool quality weekly sweep (`tool-quality-weekly`, #4828): run the writer once, with its absolute `--out-dir`, and report the `empty:` rate and the `wrote:` path it printed | the one command its `command:` field names — `cd ~/lloyd && .venvs/lloyd/bin/python -m app.tool_quality --out-dir /home/alansrobotlab/lloyd-data/eval/tool-quality` — over the transcripts under `app.paths.SESSIONS_DIR`, classifying every non-error tool call into one row per tool plus a corpus block of `empty` / `degenerate_args` / `masked_pipeline` rates (86 / 63301 empty over 2,532 transcripts on the 2026-12-03 trial) | exactly one dated `tool-quality/<YYYY-MM-DD>.json` in `/home/alansrobotlab/lloyd-data/eval/tool-quality/`, and nothing else — the sweep prunes its own store past `RETENTION_DAYS` as it writes, and #100's instrument index scores the `tool_quality` arm off `corpus_rates.empty` in its newest file at `cadence_days: 7` and weight 0.13, which is the cadence this file's `frequency: weekly` exists to honour: the arm published `missing` and had its 0.13 renormalised away every single day until this writer existed | never pass `--days`, which raises `TypeError` in `app/tool_quality.py` outside the parser's accepted range; never drop the `--out-dir`, whose absence writes the row inside the checkout where the index cannot resolve it and the arm goes on publishing `missing`; never run it twice in one task run, because two artefacts a week is a cadence change nobody ruled; never `Edit` or `Write` a file, and never report a rate the sweep did not print — no `wrote:` line means nothing was written and the run FAILED |

| #115 | weekly | Witness naming weekly record (`witness-naming-weekly-record`, #4874 scheduling #4262's 2026-12-01 second ruling; `status: draft` and never armed since - the journal this pipe appends to does not exist on this box, because the one dispatch it ever had (2026-12-05T08:14:50Z, `status: success`, `acceptance_grade: graded_fail`) died on `No module named scripts.maintenance.witness_naming_journal`, an artifact since landed, and `draft` is in `DISPATCH_STOPPING_STATUSES` (`app/autonomy.py:390`), so nothing retried it and its own `next_run: 2026-12-12T08:15:08Z` passed unrun, measured 2026-12-16; filed, and none of the loud-miss contract below has ever been exercised) pipe the report once into the appender, and report the four figures and the row count | the one command its `command:` field names — `cd ~/lloyd && .venvs/lloyd/bin/python -m scripts.maintenance.witness_naming_report --json \| .venvs/lloyd/bin/python -m scripts.maintenance.witness_naming_journal` — which counts the dated artifacts under the vault's `backlog/data` that still declare no capture instant (229 dated, 22 unstamped stores, 145 unstamped text artifacts, 12 sidecars measured on the live vault on 2026-12-04) | exactly one dated JSON row per run appended to `witness-naming.jsonl` inside `~/.local/state/lloyd-automod/`, and nothing else — the row is a UTC `ts` plus four COUNTS and no paths, and the append is the second program's, not a flag on the first: the report is pinned write-free by `tests/test_witness_naming_report.py`'s `test_the_report_writes_nothing_and_no_commit_door_imports_it`, which snapshots the vault tree around both of its `main()` calls, so the pipe is how a report gets a schedule without the report ever owning a write. The appender exits 2 and appends NOTHING when stdin is not one JSON object carrying all four figures — empty stdin, truncated output or the human rendering — so a missed tick is loud instead of a silent gap in a series that fires once a week | never add `--record`, which the report does not have and must not gain, `--state-dir` (or `LLOYD_AUTOMOD_STATE`), which moves the destination off the live series, or `--vault`, which moves what is measured while the destination stays live so a reading from a copy takes the instant's slot; never hand-append, re-sort, compact or dedupe the journal, never run the pipeline twice in one task run, never `Edit` or `Write` a file, and never open a round from this job — whether the sibling arm's three prefix-only clears should tighten to an `artifact:` key is a ruling owed to owed-check on #4874, not a fix this run may attempt |
| #116 | weekly | Constraint-conflict visibility arms (its `skill_name:` is `bash-background-tasks`, not a skill of this job's own name - there is no `constraint-conflict-visibility-arms` directory in `~/obsidian/skills/`, so the protocol a run is handed is the background-task one and not one that describes these two arms; #3997's two visibility arms, split as the tracked index stands on 2026-12-17: `name_only` fired 2026-12-16 18:21→19:06 PST at sha `bf9872807` (bundle `primary-nvfp4-name_only_20261216`: 66/66 witness trials, violation 5/33 = 0.1515, CI 0.0665–0.3092, control 25/33 = 0.7576), `absent` unfired — no bundle under `eval/constraint_conflict/baselines/` yet; `created: 2026-12-05T18:29:00Z`, `status: up_next`): gate on what has already been fired, run at most one unfired arm, read the artifact back, publish the three-arm doc, then stand down | `eval/constraint_conflict/baselines/` and the shipped `constraint-conflict-visibility-*.md` doc — the STEP 0 re-fire gate its description names, plus `/v1/models` at the fire instant | at most one dated bundle under `eval/constraint_conflict/baselines/` and at most one dated `constraint-conflict-visibility-*.md` doc under `eval/measurements/` — each verified by reading it back, never by the command's exit code | never touch pool state, the queue's dispatch hold, a supervisor or an engine restart, never re-fire the ruled `described` arm, never run from an automod worktree or scratch checkout |
| #117 | none | Calibrate record run (`calibrate-record`, filed 2026-12-06 as #4948's implement step, `frequency: none` so the scheduler resolves no interval and it is never due, `status: draft` with `parked:` set so it is on neither pool — the single fire is hand-invoked): gate on the window being idle, START the one live `calibrate --record` loop detached, report the launch and nothing else | the row count of `~/.local/state/lloyd-automod/review_calibration.jsonl` and `calibration_cases.scorecard_reading()` at the launch instant, plus a live `~/.local/state/lloyd-automod/*.running` pid and the queue's dispatch state at the fire instant | at most one detached `calibrate --record` process logging to `~/lloyd-data/_pipeline/calibrate-record.log`, and at most one row appended to `review_calibration.jsonl` — a row read back on a LATER pass, never reported from the launching turn | never host the 75-92 min loop inside the turn, which is the whole reason the start is detached; the recorded row is `never reported from the launching turn` — the file's own bound, and the phrase §Watch's prohibition pin quotes; never read grader disagreement's exit 1 as a failed run or re-run to chase exit 0; never launch while a `~/.local/state/lloyd-automod/*.running` pid lives or a `scheduled-task` row is claimed, since the 16 grader sessions share the primary engine with a round in flight; never touch the `eval/review_calibration/` fixtures, their labels, or `labels.lock` |
| #118 | daily | Guardrail-shrink-watch daily record (`guardrail-shrink-watch-daily-record`, #5144's orphaned reader scheduled by #4978's own owed line, armed 2026-12-12): run the one `--record` call once and read the appended row back | the `count` of rounds whose gate recorded a `guardrail_shrink` advisory over `~/.local/state/lloyd-automod/rounds/` plus the promotion ledger's three monthly archive files, and the two marker counters `ledger_marker_rows` and `ledger_marker_rows_outside_the_note_rung` that say whether the signal is still an artefact of the grader's own note rung — the figures its step 1 prints, `cd ~/lloyd && .venvs/lloyd/bin/python scripts/maintenance/guardrail_shrink_watch.py --record`, and nothing else in this repo reads back | exactly one JSON row appended to `guardrail_shrink_watch.jsonl` inside `~/.local/state/lloyd-automod/`, and nothing else — the append is `--record`'s and the file's only writer is that flag, which shipped with no caller at all until this row's task was armed, so a missing day is a missed tick and never a deleted row | Never edit, truncate, re-sort, compact or dedupe that jsonl — it is append-only history and a same-day rerun APPENDING a second row is correct, not a duplicate to clean up; never read the exit code as the verdict (0 prints both `clean` and `WATCH`, and a non-zero `count` does NOT fail the run — `GUARDRAIL_MODE` is `report_only`, the script arms nothing and refuses nothing, so whether a count above zero should re-arm a refusal is a human ruling and this run must not attempt it); never hand-write a row and never call `Edit` or `Write` |
| #119 | weekly | Prediction ledger weekly record (`prediction-ledger-weekly`, #5233's durable publisher for #5107's report-only scorer, armed 2026-12-15): run the one `--days 28` call once and report the printed hit rate with its k and n, both matched-chance arms with their n, and the two published paths exactly as printed | the autoresearch round records and the scored-variant ledger rows over the window its `command:` names — the figures its step 1 prints, `cd ~/lloyd && .venvs/lloyd/bin/python -m scripts.autoresearch.prediction_ledger --days 28`, and nothing else in this repo reads back | exactly one dated `autoresearch-prediction-ledger-*.md` artifact and one row appended to `autoresearch-prediction-ledger-rows.jsonl`, both beside the autoresearch ledger under the research series directory — the append is the script's own, the scorer never writes `ledger.jsonl` (`window.ledger_written` is false by construction), so a run whose output has no printed `published:` line wrote nothing | never add `--no-write`, `--rows`, `--artifact` or `--ledger`, which move the published object or the series row off the paths nothing else reads; never invoke the command twice in one run; never read the report-only scorer's exit 0 or its `Descriptive, not a verdict` / `low_n` / `no scored variant in this window` lines as a failure to fix; and never `Edit` or `Write` a file or open a round from this job |


#105 check-health census weekly record joined on 2026-10-31, and unlike every row above it
it arrived because the two tables were *read* rather than because a job was filed: its
task file entered the directory at 01:05 that morning, and until this commit the tables
named 46 of the 47 live files — the exact omission
`validate_tasks.py`'s `DOC_MEMBERSHIP` warning exists to make red, and the fourth
instance of that class after #2630, #2895, #3012 and #3592. Its function is the
ledger-reader shape #97 has: the census reads the gate's own ledger and the eval arms it
names, and calls no other script. Its tier is decided by the table's own question rather
than by the size of its output — the task file says in its own description that it
"never retires, disables or weakens a check", so a `vacuous` row is a proposal a human
disposes of, and what it writes is one dated line in a journal outside the repo, which is
#91's, #96's and #97's answer and not #94's. `status: draft` meant it was not armed when this row was written, and it has since
been armed; the row records what a filed task file names, which is how #98 and #100 were
listed here before either ran. Its front matter is the one thing here that was wrong rather than
merely unrecorded, and it carried three errors, not the one this row first recorded. It
shipped `model: deepseek/deepseek-v3.2`, which is neither a `models:` key nor an alias in
`config.yaml`, and `secondary` was no alternative because `secondary_enabled: false`
means that model is not booted — so it now reads `primary`, the value the other 46 board
files carry. And until #3777 its `command:` named a window flag the census parser has
never advertised, so the line the scheduler hands a run exited 2 in argparse rather than
journaling a row (the window is the module's own `WINDOW_DAYS`), while its `description`
— one of the two things a run is actually
delivered — named the journal with hyphens, a file that has never existed on this box.
The fourth is closed: the file read `frequency: daily` against a skill slug, a `name:`
and a Freq cell that all said weekly, and moved only by a human hand because the #724
rail refuses the write unattended — #3782 landed it, and `grep '^frequency:'
~/obsidian/autonomy/105-check-health-census-weekly.md` prints `weekly` on 2026-11-12, so
`CADENCE`, the slug and the field agree. That last part has since moved. The file is
`status: up_next`, and `select count(*), max(started_at) from runs where task_id=105` over
`~/lloyd-data/workers.db` reads 3 rows, newest 2026-12-10T19:47:04Z (measured 2026-12-16),
which is three ticks of a weekly cadence that began 2026-11-26 - so the arm-or-park ruling
#4106 owed was taken as *arm*, the cadence is being honoured, and the reason the last three
front-matter errors sat unnoticed since 2026-10-31 (nothing dispatched to find them) is
closed. What closes it is worth keeping: an instrument whose errors nobody dispatches to
find is not a clean instrument, it is an unread one.

#118 guardrail-shrink-watch daily record joined on 2026-12-12, and it arrived the way #114 and
#117 did rather than the way #105 and #112 did: `~/obsidian/skills/guardrail-shrink-watch-daily-record/SKILL.md`
reached the vault at `8894e3420` (18:48:26Z) as the `skill_name:` target #5144 had named, the
task file `118-guardrail-shrink-watch-daily-record.md` reached `status: up_next` at `3c20ec17d`
(19:28:27Z) the same evening, and neither route touches
`jobs_membership.report_at_filing`, so the two membership tables named it zero times until this
round. Its arrival also moved a number no repo-side check can see moving: the new skill took the
advertised library from 216 to 217, which re-cut the alphabetical 140-name prefetch arm and
reddened three `tests/test_prefetch_cost_eval.py` nodes on `main` one commit after the vault
landing that sprang them — the tripwire's own test is not in the vault round's route, which is
the ruling #5150 left owed. Its function is #112's and #115's recorder shape: one `--record`
call to `scripts/maintenance/guardrail_shrink_watch.py`, one dated row into the automod state
dir, and no second reader of that row.

#119 prediction ledger weekly record joined on 2026-12-15, and it arrived the way #118, #114 and
#117 did rather than the way #105 and #112 did: `skills/prediction-ledger-weekly/SKILL.md` and
the task file `119-prediction-ledger-weekly.md` (`created: '2026-12-15T23:25:00Z'`, first run
`2026-12-15T23:51:15Z`) reached the vault together in #5233's implement round. That first run
is NOT in the `runs` table: it came in `trigger: mcp` (`~/lloyd-data/autonomy-runs/119/run_119_20261215_235105.md`)
rather than from a queue row, so the `select count(*) from runs where task_id=...` re-derivation
the other rows in this table lean on reads 0 for a task that has run, and the run record plus the
file's own `last_run:` are its only witnesses. Neither route
touches `jobs_membership.report_at_filing` — the only two callers in the tree are
`app/routers/autonomy.py` and `agent_mcp/autonomy.py`, each reached only when THAT surface
creates the file — so the two membership tables named it zero times until this round. Its
arrival moved two numbers no repo-side check can see moving: the new skill took the advertised
library from 217 to 218, reddening the three `tests/test_prefetch_cost_eval.py` nodes #5150 had
re-cut — the same tripwire, one task later — and the new task file declares no `max_retries:`
key, so it joined the id list `architecture/autonomy.md` states beside its retry default,
reddening that page's node ten to eleven. Its function is #112's and #118's recorder shape: one
printed report, one dated artifact and one series row beside the autoresearch ledger, and no
second reader of that row.

#112 loaded-memory dose-rate daily record joined on 2026-12-02, and it arrived the way #105
did rather than the way #100 and #101 did: its task file entered the board on 2026-11-29 (its
own `created:` is `'2026-11-29T18:09:00+00:00'`), reached git 25 minutes later inside the
pre-flight sweep commit `08e9426ff`, whose subject line — `autonomy-data-pipeline: pre-flight
2026-11-29 (unattributed dirty state)` — names no task at all, and was armed the same evening
on the vault file lane by #4712. Until that round the two membership tables named no row for
it, which is the omission this class of drift keeps paying: #2630 closed it for #91–#97, and
#2895, #3012, #3592, #3633 and #3738 each closed it once more for one job, and no gate
selection could have caught it, because the node that reads the live task directory carries
`@live_vault` — the marker `pytest.ini` tells the automod gate to deselect. Its function is
#101's and #107's recorder shape rather than #94's ledger rewrite: one `--record` call to
`scripts/maintenance/loaded_memory_dose_rate.py`, one dated row per file into the automod
state dir, and a verdict that *is* the exit code, because the script prints no `verdict:`
line at all — so the day's reading is read off `main()`'s return and not off prose.

Eighteen of the twenty-four carry an `acceptance.objective_checks` block naming `Write`
and `Edit` in its `tool_not_called` list, so their read-only bound is checked by the
runner and not by the prose. #91, #92, #102, #105, #116 and #117 carry no such block — #116's
acceptance checks a `tool_called` and a `regex` instead, and #117's file declares no
`acceptance:` block at all — so for those six the
prohibition lives only in the `description` field a run is handed, which is why
`preserve_thinking_iterations`, the staging rule, the launch-then-return rule and the
pool-state rule are spelled out there in full.

**Five of the twenty-four are not report-only, whatever the report looks like.** The
write-authority table asks one question — may it write while nobody is watching —
and #92 files a backlog item, #93 files a backlog draft and #94 overwrites a
latest-path ledger in the vault plus a dated copy beside it, and #99 files a
backlog item when the missed-advisory count moves, and #103's census script files a
backlog item whenever the census has hits. Those are files another
job or a person will act on, so the five sit in the unattended-writer
tier beside #30 and #53. #91, #95, #96, #97, #100, #101, #102, #105, #106, #107, #109, #112, #113, #114, #115
, #116, #117, #118 and #119 are the report-only nineteen — nineteen, up from the eighteen this
paragraph counted when #118 joined on 2026-12-12, and 5 + 19 is the twenty-four the heading
counts — each leaving one dated artefact under the data root, the automod state dir or
`eval/measurements/` —
#95 leaves not even that, since it reads a state file another process owns, and
#102 is the one in this set whose artefact sits inside the checkout rather than
under a data root — and none of the nineteen files anything in the vault or the queue.
#117 lands in that row on the same test as #102, whose detached-launch shape it copies: its
run starts one measurement process and appends its row to `review_calibration.jsonl` under
the automod state dir, files no backlog item, opens no round and touches neither the vault
nor the queue — and its `status: draft` with `parked:` set means it is not on either dispatch
pool at all, so the fire that spends the ~90 minutes of grader time is a hand-invoked act
under a grant rather than an unattended write.
#109 lands in that row with its instrument family rather than beside #92 and #93 on the
one test the tier has: it files no backlog item, opens no round and touches neither the
vault nor the queue, so nothing it writes is a file another job or a person will act on.
#112 lands in that row on the same test and the same recorder precedent as #101 and #107: its
run appends one dated row per file to `loaded-memory-dose-rate.jsonl` under the automod state
dir — a journal the instrument index does not read, so the artefact neither earns nor denies
the tier — files no backlog item, opens no round and touches neither the vault nor the queue,
so nothing it writes is a file another job or a person will act on.
#114 lands in that row on the same test as #109 and #113: its run appends one dated row into the
store `app.paths.TOOL_QUALITY_DIR` names (`app/tool_quality.py` defaults its store to it), files
no backlog item, opens no round and touches neither
the vault nor the queue — its own `objective_checks` names `Write` and `Edit` in its
`tool_not_called` list — so nothing it writes is a file another job or a person will act on.
#116 lands in that row on the same test as #100 and #101: its run leaves at most one dated bundle under
`eval/constraint_conflict/baselines/` and at most one dated `constraint-conflict-visibility-*.md` doc under
`eval/measurements/`, files no backlog item, opens no round and touches neither
the vault nor the queue, so nothing it writes is a file another job or a person will act on.
#118 lands in that row on the same test and the same recorder precedent as #112 and #115: its
run appends one dated row to the `guardrail_shrink_watch.jsonl` journal under the automod state
dir, files no backlog item, opens no round and touches neither the vault nor the queue, so
nothing it writes is a file another job or a person will act on — and its own `objective_checks`
names `Write` and `Edit` in its `tool_not_called` list, as #114's does. The watch is a *reader*
of the gate's own ledger and arms nothing: `GUARDRAIL_MODE` is `report_only`, so whether a
non-zero count should ever re-arm a refusal stays a human ruling (#4978, #5144).
#119 prediction ledger weekly record lands in that row on the same test and the same recorder
precedent: its run publishes one dated artifact and appends one row to
`autoresearch-prediction-ledger-rows.jsonl` beside the autoresearch ledger, files no backlog
item, opens no round and touches neither the vault nor the queue, so nothing it writes is a
file another job or a person will act on — and its own `objective_checks` names `Write` and
`Edit` in its `tool_not_called` list, as #114's and #118's do.
Having an artefact #100's index scores is not what earns a tier, and not having one is
not what denies one — the index reads back seven job rows' artefacts, the seven its own
`scheduled_by` fields name, and all seven sit where they sit for the filing question
above; #113 joined that read-back set on 2026-12-02, when the round that rostered it gave
the `funnel_census` arm a writer, and #114 on 2026-12-03, when the same kind of round
gave the `tool_quality` arm its own — the census file and the sweep file it appends are
each the same kind of write #101's row already makes. Taken literally, that read-back conjunct would move every report-only row whose
artefact #100's index scores — #82 #86 #97 #101 #109 #113 #114 — into the unattended-writer tier,
not the two rows a read-back pair would place. #91's prevalence series is an `own series`
in this section's own sense — a dated series which nothing reads back but its own next
run — because the only code that names it is the writer that appends it,
`scripts/thinking_fidelity_scan.py`, so #91 and #109 share the row for the reason the
code supports and not for a read-back neither of them has in common.
#2630's triage read all seven of its own arrivals as report-only from the artefact
paths; the three of those that file are where reading the artefact path alone was
wrong, and the tier is where that difference has to be visible.

The group has one shape, and it is the shape #86 arrived with: read something the
rest of the system produces, append or overwrite exactly one dated artefact, print
a line whose numbers a later reader can re-derive, and hold every judgement for a
person. Six readings follow from that — five jobs, #91 twice — and are worth having written down, because
each one looks like an outage from the run record alone:

- **#94 exits 1 every night.** Twelve baseline dangling cites existed on 2026-10-04
  (`200 cites, 12 dangling, 4 exempt`), so exit 1 is the ledger working — but 12 is
  not a standing baseline to compare a night against: run 10 read `342 cites,
  23 dangling, 8 exempt, 2 newly dangling` on 2026-10-14 and run 11 read `361 cites,
  23 dangling, 8 exempt, 0 newly dangling` on 2026-10-15, and the newest run reads
  `712 cites, 26 dangling, 23 exempt, 0 newly dangling` on 2026-11-15. The count is
  climbing with the corpus and nothing open carries it: #2821, the item that was raised
  on the 23, has been `status: done` since 2026-10-16, so citing it names a closed item
  and not an owner. Exit ≥2 or a traceback is the failure, and the
  `; echo "EXIT=$?"` on the command line is there so the expected 1 is not recorded
  as a tool error.
- **#95 reporting `-` is not a gap in #95.** A `never-run` state or a stale newest
  `at` means the maintenance seat has not run the drill; the job's whole job is to
  say so in the shape of one line and stop.
- **#91's day rows are snapshots until their day closes.** 2026-09-28 read
  45/10005 while the day was open and 45/10324 after, so a falling marker rate is
  only ever judged across closed days — and the lever that would legitimately move
  it is the prompt, not the capture setting.
- **#91's day rows and its whole-store row are one walk now, and `scan_seconds` is
  the only field on that row that is not a measurement of the store.** Until
  #2819 the day rows came from one walk of the store and the whole-store row from a
  second, so the two could disagree about a session that was still being written
  (the two `files` values beside each other in the file were the tell), and a run
  killed partway wrote nothing at all — losing every day row, which is the deliverable.
  Now each file is read once and folded into both tallies, and a day's row is
  appended the moment that day's slice finishes, so a killed run keeps the days it
  covered and the whole-store row that never arrives is the only loss. Read the
  consequence the other way too: a series with a whole-store row missing at the end
  is a run that died mid-walk, and the day rows above it are complete for their own
  days. `scan_seconds` is new from #2819 and absent on every earlier row — it is the
  walk's wall clock (47.0 s over the 10,105 files of 2026-10-16, where the two-walk
  script took 106.3 s), and its absence on an old row means nobody timed that run,
  never that the run was fast. `files_archived` is newer still (#3590, 2026-10-30) and is
  the same kind of instrument: until then the walk globbed `*.json` alone, so a night on
  which the sweep had archived most of a day's sessions printed a clean row for a day that
  had never been measured, and the whole-store denominator fell 280,864 → 260,014 blocks
  across the runs of 2026-10-27..30 with no session deleted. A row with a large
  `files_archived` is a measured day; a row from before that date with a small `files` may
  not be. Task #91 declares no `acceptance.objective_checks`,
  so that field is currently the only thing in the fleet watching its margin.
- **#99 belongs to this group by its authority, not by its report.** Filed
  2026-10-16, armed since, and it has run: `select count(*), max(started_at) from runs
  where task_id='99'` over `~/lloyd-data/workers.db` was 4 rows, newest
  2026-11-12T21:30:41Z, on 2026-11-16 — its 4th row is the run that started after #4096
  measured 3, and the reading it carried then is in that item's own table. The
  one-line `status` flip #2797 owed on
  2026-10-16 landed, so the standing human decision that still holds #98 (`draft`, also
  0 rows on 2026-11-16) no longer holds this one; it re-runs the
  observed
  supply-chain inventory offline and can file a backlog item when the
  missed-advisory count moves,
  which is #94's reason for being here, and the evidence it maintains is a file
  nothing else in the fleet reads, so its going stale is invisible, which is #92's.
  That makes it an unattended writer even though every run ends as a report, and its
  own contract prohibits the two tools and the two commands that would let a run
  write into the tree instead of beside it. It is also the recurrence: still absent
  from both membership tables when the nightly Pre-Flight ran the membership node on
  2026-10-16, and named here only because that node went red.
- **#93 reporting an empty window is a finding.** Zero baselines and zero flags is
  reported as the absence it is, never as a pass; the detector has been read-only
  for most of its life and an empty window is how that keeps looking fine.

**#97's row is a record now.** `select count(*) from runs where task_id=97` over
`~/lloyd-data/workers.db` returned 27 runs as of 2026-11-16T06:20Z, all
`status=success`, the oldest in that window 2026-10-18T08:02:09Z and the newest
2026-11-15T05:23:12Z — the whole `runs` table starts where the sweep's horizon has reached
(`select min(started_at) from runs` over `~/lloyd-data/workers.db` printed
2026-10-18T05:12:55Z on 2026-11-17) because the retention sweep prunes it, so this is a
rolling ~30-day count and not the length of the series — and
`~/.local/state/lloyd-automod/landed_outcomes.jsonl` holds 31 dated rows, more than the
pruned window holds runs, newest `generated_at` 2026-11-15T05:23:17Z — the ledger's own
newest row is read from that file and not from `runs`, so it is outside this node's
re-derivation — and the run before the window opened reported
`landed-outcomes: rows=4 latest=2026-10-16T08:01:08Z cost=ok latency=ok`. So the
reads and writes in the row above are confirmed against an artefact and not stated
from `skills/landed-outcomes-daily-record/SKILL.md` and the module's `record()`
docstring — the state §Review log records as the one held on 2026-10-12. What even
today's
reading still understates: the newest row's `cost.join` share
(`k=489 n=516 share=0.9477`, the 2026-10-16 row) is a read-only query over that same
`runs` table, so
the job reads the store the fleet's run records live in as well as the automod
ledger — said here rather than in the table cell, which is #2631's reconciler's to
edit. And the count above is dated on purpose: #97 fires daily — at ~08:0xZ through
2026-10-16, at ~05:2xZ for every run of 2026-11-12..15 — so a bare number is false by the
next morning, a number keyed to the clock hour rots faster still, and only the
re-derivable one stays true.

Two of these twenty-four are the reason the other twenty-two are trusted at all: #93 is the
only thing that notices when a run stopped doing a step every other run of its task
did, and #94 is the only thing that notices when loaded memory starts pointing at
files that are not there. Both are deliberately silent about what they find —
`notify_on_complete: false`, no injected context, and one backlog draft as the
entire alert surface — because the record behind that choice is the guardian's:
every rollback so far was a false positive, so a page is not this group's currency.
A group whose findings arrive as drafts and dated rows is easy to mistake for an
inert one. It is not: #93 exists because the detector shipped read-only in #673 and
nothing called it for six weeks, and #94 exists because `skill_lint` covers SKILL.md
only and the groundskeeper covers wikilinks, so nothing at all resolved the
backticked cites that every prompt in this system leans on.

### A `scheduled-task` row says how old it was, and nothing acts on that

`WorkQueue.claim_next` stamps `claimed_at` and hands the row to a worker. The row now
comes out carrying **`queue_age_seconds`** — whole seconds from its own `enqueued_at`
to that stamp — and `workers/pool.py` publishes the same number twice more: into the
run row's `meta_json`, and into the run record's front matter. Nothing in that front
matter is a block to look for: `_write_run_record` renders it with `yaml.dump`, which
sorts keys, so `in_window`, `queue_age_seconds` and `trigger` arrive alphabetically
however they were seeded — and `in_window` is absent altogether for a task whose
`preferred_hours` are empty (`run_78_20261111_172730.md` carries `queue_age_seconds: 1`
and `trigger: scheduler`, and no `in_window`). The age is read **by name**, never by
position beside its two siblings. #102 and #106 read `workers.db`, so the store is where
a claim's age is worth having for a fleet question; the record is where one run's reader
sees it.

**Published, not enforced: a late row is neither dropped nor re-stamped.** The verdict
on the number is deliberately nothing. `claim_next` is one path shared by every source
— `owed-check`, `session-distill`, `board-steward`, `bench-mine`, `autocode` — and a
`scheduled-task` row is the only kind whose task file declares a period it could be
late against, while `frequency` lives in vault front matter `WorkQueue` has no code to
read; the resolver that does read it, `app/autonomy._frequency_interval_seconds`, sits
one layer up beside the due-ness gate. **Whether to drop a row that has blown its
period is settled, and the answer is no.** The owed-check ruling of 2026-11-11
(2026-11-11T23:34:59Z, artifact `20261111_152708_owedcheck_e0e9`, settling #4035 — the
round whose owed entry filed this paragraph's rewrite as #4077) reads *do not drop a
stale scheduled-task row at claim*: publish-only, commit `afbfc76d`, the field with no
predicate on it, is settled, and neither a period-bound drop nor a claim-time skip is to
be built. Re-stamping `enqueued_at` at claim is ruled out and stays ruled out: that
column is the input to the priority-aging credit #2496 exists to provide and to the
starving-queue wait #102's watchdog alarm reads, so rewriting it at claim would erase
the evidence of the very hold that made the row late and hand a day-old row the
freshness of a new one. What follows is what the no-drop ruling was measured on, kept
here so the question is not filed a fourth time.

**The two counts, each with the bound that produces it.** Over the 30 days
`2026-10-12`..`2026-11-11`, **4 of 1,150** claimed `scheduled-task` rows were taken
more than 24 h (86,400 s) after they were enqueued, the worst by **26 h 49 m** —
96,557 s, task #30. **5 of 1,150** were claimed later than their task's own declared
period — the uniform bound misses that row and the declared-period one catches it. The
fifth is queue row 13508: task #24 at 7 h 03 m (25,437 s) against the period its
`runs_per_day: 6` declares, and from a separate starvation day (2026-10-21) rather than
the hold recorded below. The two figures differ by exactly that one row, so neither may
be quoted without the bound that produced it. Both arms come off `workers.db`:

```sql
WITH st AS (SELECT id, json_extract(payload_json,'$.task_id') tid,
            CAST((julianday(claimed_at)-julianday(enqueued_at))*86400 AS INTEGER) age_s
       FROM queue
      WHERE source='scheduled-task' AND claimed_at IS NOT NULL
        AND date(enqueued_at) BETWEEN '2026-10-12' AND '2026-11-11')
SELECT count(*), sum(age_s > 86400), max(age_s) FROM st;   -- 1150 | 4 | 96557
```

The declared-period arm is the same `age_s` compared row by row against each task's own
period: `86400 / runs_per_day` where the task file declares one, otherwise the
`frequency` word resolved by `_frequency_interval_seconds` — `runs_per_day` first,
which is why #24's period is 4 h and not the 24 h its `frequency: 6x-daily` could be
read as. No `weekly` row in the window reaches 86,400 s, so the uniform bound neither
over- nor under-counts the weekly tasks and only #24 separates the two arms. The `CAST`
truncates, so a row at exactly 24 h reads as under the bound; no row in the window sits
closer than 437 s to that line (nearest below #109 at 85,963 s, nearest above #38 at
87,736 s), so the boundary is not what decides the count. **1,150 is a retention
horizon, not a standing population**: the groundskeeper deletes terminal `queue` rows
past `QUEUE_MAX_AGE_DAYS = 30`, so the readable window is always "the last 30 days" and
both figures are a dated reading of a rolling window, never a standing rate. All five
rows are `state=completed, attempts=1, error=''` with no `not_before` — starvation
behind a held pool, not deferral and not a retry. `runs.meta_json` cannot answer this
question at all: measured 2026-11-11 it carries `queue_age_seconds` on 104 of 13,980 run
rows, every one stamped at or after 2026-11-11T16:07:44Z — so the queue table is the
only instrument, and "count it over >=7 days of run metadata" is a question that should
not be asked again.

**A drop would suppress nothing except the evidence.** `scheduled_task.enqueue_if_due`
runs on this source's 60 s sweep (`interval_seconds: 60`, on a scheduler loop whose own
tick is 60 s as well), keyed on `dedup_key = scheduled-task:<id>`. `WorkQueue.enqueue`
coalesces only against a live row — `queued`, `claimed`, `running` — a terminal holder's
key is nulled to admit the new row and `mark_completed` releases it too, and due-ness is
computed from `last_run`, which dropping a row never writes. So the 60 s sweep
re-enqueues a still-due task within the minute, and the drop's entire effect is that the
replacement row carries a fresh `enqueued_at` and publishes age ~0: the re-stamp this
paragraph ruled out above, reached by another route with the hold evidence destroyed.
Nothing is saved, because the run was going to happen anyway.

The one place a drop does bite is the place it looks harmless. `preferred_hours` is an
enqueue gate — `_is_task_due` refuses a windowed task outside its window before a row
ever exists — so past a closed window nothing re-enqueues at all, and the only
authorisation to run then is the #2552 lost-occurrence grant, `window_catch_up_row`,
whose record only a witnessed global block can write. Drop a row whose window has shut
and the occurrence is gone unless the #2552 ledger already carries a grant for it. That
is the loss mode, and for this exact population it is not hypothetical: three of the
four rows over 24 h belong to tasks with a real one-hour window (#30 at hour 20, #38 and
#79 at hour 22) and only #24 declares none.

**Revisit trigger.** The ruling is bounded to that population, not eternal. It reopens
above **~5 % of scheduled-task rows past their period over 30 days** — the reading above
is 0.35 % on the 24 h bound and 0.43 % on the declared one — or on a measured dead input
reaching a dependent chain. If a bound is ever built it is a claim-time skip that
*records* the skip; never a silent drop.

The incident that asked for the field is the `person` hold of 2026-11-10T03:59:26Z →
2026-11-11T06:23:09Z. Rows enqueued while the pool was held stayed `queued` and were
claimed after the release: task #38's row was taken 24 h 22 m 17 s (87,737 s) after it
was enqueued, task #42's 12 h 12 m 17 s (43,937 s) after, task #40's 9 h 30 m 54 s
(34,254 s) after. All three tasks are `frequency: daily`, so the 2026-11-10 nightly
cycle executed on 2026-11-11 — and the records those runs left read as ordinary
nightlies, `trigger: scheduler` among them.

**`in_window` is not staleness and must not be read as it.** It tests the local hour
the run *started* against the task's `preferred_hours`, so a row claimed the instant it
was enqueued can be out of window and a row two days old can be in it: a run can be
late for two unrelated reasons, and only `queue_age_seconds` separates them. An absent
`queue_age_seconds` means the run was not dispatched from a queue row, or the row's
stamp could not be parsed — it is never `0`, because `0` asserts the row was claimed
the moment it appeared, which is the healthiest thing the field can say and not
something an unreadable timestamp gets to claim.

---

## What the fleet actually costs

A snapshot, not a fact — the seven days to 2026-09-11, from `workers.db` where
`source = 'scheduled-task'`. Reproduce it rather than trusting the numbers; they
are here for the *shape* of the load, which is lopsided in a way no per-task view
reveals.

| Job | Function | Runs | GPU-h | Note |
|---|---|---|---|---|
| #68 triage | ingest | 407 | 7.3 | the quarter-hourly job — the only run count in the hundreds |
| #24 data pipeline | build | 28 | 8.5 | the single most expensive job in the fleet |
| #74 mention classifier | build | 9 | 2.2 | cold-start backlog amortizes over days |
| #39, #42 | distil | 7 each | 2.0 each | the reflection chain's two heavy halves |
| everything else | — | 1–20 each | ≤1.8 | the weeklies land at 0.0–0.6 |

**Two jobs carry 40% of the fleet's ~40 GPU-hours**, and they sit in the two
functions that touch the outside world and the graph — ingest and build. Distil
is the next, through #39 and #42. Canonicalize, Queue the work, Bound entropy and
Measure are nearly free between them. If a change has to make the fleet cheaper,
#24 and #68 are the only two places where it can matter.

**Aggregate a week of this fleet and you describe a fleet that no longer exists.**
Failures over the same window, by day: **35, 7, 15, 9, 15, 10, 2, 1**. The rate
collapsed across the window, so any seven-day failure count is dominated by its
own first half. Read a day, not a week:

- **#24** shows 9 failures in 28 runs, and its last six runs are all green — the
  one recent failure was `max_turns` at 61 turns on 2026-09-10.
- **#78** (1 success in 7) and **#80** (1 in 5) look like the fleet's worst jobs
  and are not. Every one of those failures is timestamped 2026-09-08 or 09 —
  `timed out after 300s`, `timed out after 600s` — and both are *weekly*, so each
  has had exactly one run since and both succeeded. #80 runs `validate_okf.py`, a
  ~20-second script: 20.3 s measured on 2026-11-03 with
  `time .venvs/lloyd/bin/python scripts/vault/validate_okf.py`. The run that produced
  those failures had the answer inside its first minute and went on investigating
  until the deadline killed it, without ever being asked to write down what it found.
  That is the failure the deadline anchor in [[autonomy]] was built for, and this is
  what it looks like from the other side of the fix — at #80's 600 s budget, the
  `timeout_seconds: 600` that same 2026-09-09 fix raised and logged in that task
  file's own activity log, which is the ceiling the anchor's 70%/90% warnings now
  fire against.
- **#80 has not come near that budget since the anchor landed.** The rows behind
  that: 4 runs as of 2026-11-03 spanning 2026-10-07 to 2026-10-28, mean 36.8 s and
  max 39.7 s, from `select duration_seconds from runs where source =
  'scheduled-task' and task_id = '80' order by started_at desc limit 4` over
  `~/lloyd-data/workers.db`. The count is dated because these rows are not durable:
  #3448 measured mean 35.5 s with this query on 2026-10-27 and the oldest of its four
  runs has since been swept by `WORKER_RUN_MAX_AGE_DAYS = 30`, so the window moves
  and the job does not.

A run row also outlives its task. Rows for **#52** (deep-dive research, last run
2026-09-07, archived) and **#75** (the AI Engineer channel monitor, last run
2026-09-09, superseded by the `youtube-digest` worker source) fall inside the
window with no task file behind them.

**Every scheduled-task run shares one ceiling that no task file can raise.**
`workers.sources.scheduled-task.max_duration_seconds` is 3600 in `config.yaml`, and the
pool clamps every dispatch to it minus `app/autonomy.py`'s `_POOL_TIMEOUT_MARGIN` of 30
seconds, so the effective bound is **3570 s — 59.5 minutes** — and a task whose own
`timeout_seconds` is larger than that is clamped down to it rather than honoured. The key
**stays at 3600**: that is the ruling on #4948's owed entry, written here so a later round
does not re-derive it by spending the one edit that would lift every scheduled task's
ceiling to accommodate a single long job. It is worth naming how thin that protection is:
the key is in neither of the two places a gate refuses a config edit on its own —
`spec.CONFIG_DENIED_KEYS` does not reach it, and `spec.py` fences the leaf name
`max_duration_seconds` only under `CONFIG_LOOP_SOURCES`, the loop's own three sources, of
which this is not one. So nothing refuses the change; what it costs a round is only that a
`config_value` edit arms the gate's drill rung. The remedy
that ruling chose is the detached launch, which is what #102 and #117 already do — start the
long driver with `setsid nohup`, let the session end, and read its output on a later pass.
The mechanism itself, both clocks and the one reader of that key, is in [[autonomy]]
§Two timeouts, and the thirty seconds between them; this line is the roster's note that the
ceiling is there to be obeyed.

## Related

- [[autonomy]] — the mechanism: due-gates, failure ladder, deadline anchor, run records, fleet health
- [[workers]] — the one queue every one of these is dispatched through
- [[background-runs]] — why every run is recorded and what makes Inner Voice opt-in
- [[skills]] — the skill loader and the quarantine set the trace2skill chain writes against
- [[knowledge-graph]] — the store the graph chain writes to
- [[research-pipeline]] — the registry #65 proposes into

`nightly-reflection`, `nightly-skills-management`, `morning-briefing` and
`groundskeeper` were four separate docs until 2026-09-11. They covered 8 of the
fleet's 32 jobs between them and left 24 undescribed, so they were folded in here
and taken out of the tree. There is no architecture/.archive/ in this checkout —
the copies git last carried were untracked by `f80c9d00` — so their text is
recoverable only from history, at
`git show f80c9d00^:architecture/.archive/<slug>.md` for any of the four.
Their incident history is carried above;
what was dropped was the retired two-loop groundskeeper architecture, the
per-line source citations, and every restatement of a schedule that lives in the
task file.

This document was grouped by chain — which pipeline a job's output feeds — until
later the same day, and is now grouped by what each job is for. The chains are
real and still gate execution, so they are drawn in
[The wiring](#the-wiring-which-this-layout-no-longer-carries) rather than being
the layout. Three jobs moved shelf and the move is the point: #54 was under
inbound signal and reads nothing inbound; #36 was under vault hygiene and repairs
nothing; #65 was under inbound signal and belongs with the other two jobs that
decide what gets worked on next.

## Review log

- **2026-09-12 — `current`.** Every path, symbol, config key, task id, cadence and
  measured count re-verified against the tree and the live routes at
  `28abecf073ee`: the 32 live tasks and their `depends_on` set (ten edges, three
  crossing a function boundary), the 74-row function grouping, the quarantine and
  `NON_USER_PLATFORMS` literals, the inject 409 versus the unguarded prefetch, the
  three `[SILENT]` call sites, the script thresholds (30/90-day retention, god >20
  / thin <2, #36's 180 s), `validate_tasks.py`'s coverage and its
  `model:` blind spot, `workers/evidence.py`'s three-state contract, the
  groundskeeper queue (31,291 / 27,399 / 58.4 / 18,176 log rows), and the empty
  `autonomy-runs/33` and `/34`. Five statements were wrong and are corrected: the
  pilot frozenset is in `app/autonomy.py:710` and not `workers/evidence.py`; the
  evidence pilot has verified **nothing** (0 bundles across 22 piloted runs,
  `claims_checked: 0` over 713) because `scheduled_task.py` drops the `claims` key
  before `pool.py` reads it (#902); the reflection windows are offset pairwise, not
  disjoint — hour 01 is still offered to both #42 and #39; `scripts/groundskeeper/`
  holds a third script; and the orphan skip is 3,867 + 25 with two reason strings,
  not 3,892 with one. Also appended to #899 and #900 — the unbound-skill hazard is
  five skills, all five advertised in the index today.

- **2026-09-27 — `retired`.** #85 (`Secondary Routing Eval`) leaves this doc's
  membership tables, the write-authority table and the Measure anchor. Alan ruled
  it retired, not re-scoped (backlog **#1577**): `config.yaml` has carried
  `secondary_enabled: false` since `551e9044` (2026-09-20, "Retire the secondary
  slot and put DiffusionGemma (djev) on GPU 2"), so there is no second arm for a
  paired routing eval to measure — and djev is not a chat slot and nothing routes a
  turn to it, so re-scoping the comparison onto it would measure nothing real. The
  sentence this replaces, "#85 is the fleet's only `draft` task", was false the day
  it was written: #68 has carried the same status throughout. What the retirement
  is: the numbered task file was deleted from `~/obsidian/autonomy/` rather than
  moved to `_archived/`, and what survives is the skill it drove —
  `~/obsidian/skills/secondary-routing-eval/SKILL.md` — beside
  `eval/secondary_routing_eval.py`, both left on `main`, because a task file is
  cheap to re-add if a second chat engine ever returns. The blind spot that let the
  declaration sit for a week is closed the same day — `validate_tasks.py` now
  reports a `requires_slot:` whose enabled flag is false, answering from
  `app.llm_slots` rather than a table of its own, and `--strict` exits 2 on it. The
  dated fleet-size counts elsewhere in this doc are measurements of the day each
  was taken and are not restated here; a retirement moves the fleet, not them.

- **2026-10-12 — `stale`.** Re-verified against `3b438c45` and the live
  `~/obsidian/autonomy/`. The wiring holds: exactly the ten `depends_on` edges
  the diagram draws exist, and `EVIDENCE_PILOT_TASK_IDS` really is
  `app/autonomy.py:3919` pinned by
  `test_the_pilot_is_the_reflection_chain_plus_the_digester_and_two_writers_and_nothing_else`
  in `tests/test_worker_evidence.py` (both pointers retyped on 2026-10-14, the
  drift-in-place this file's own 2026-10-12 pass does to a
  stale pointer: #2675 widened the roster to seven and wrote its per-id reasons above
  the definition, which moved it from 2818, and moved the pin's assert from 663).
  Membership does not: seven live tasks (#91–#97) have no entry here at all,
  #87–#89 are named as live members with no task file behind them, and #68 is
  parked (`draft`, last run 2026-09-16) with a `model: secondary` that names a
  slot disabled since 2026-09-20 — invisible to `slot_arm_block`, which reads
  only `requires_slot:`. Corrected in place: four drifted `file:line` citations
  (`test_skill_tool_names.py` 137→150, `skill_lint.py` 276→281,
  `app/routers/backlog.py` 754→804, `BacklogPage.tsx` 571→572), the
  groundskeeper "three scripts" sentence (the directory holds one since
  #1012), #24's corpus spelled with its full path, #36's Measure row marked
  retired, and both of #68's "runs around the clock on the secondary engine"
  sentences. Filed: #2630 (the seven missing entries), #2631 (no check
  reconciles the doc against the task-file directory), #2632 (#68's stale
  `model:` and the guard blind spot), #2633 (pin the citation form so line
  drift goes red).

- **2026-10-12 — `current` for the fleet's membership; `stale` for one row.**
  #2630 wrote the seven entries and took out the three that had no task file.
  #91–#97 are a group of their own, [Watch the machinery](#watch-the-machinery-91-92-93-94-95-96-97)
  (the slug as it stood that day; #2813's row moved it — see 2026-10-16),
  because what they read is the machinery the rest of the fleet runs on rather than
  the outside world (Ingest) or a job's own output (Measure). Their write authority
  split three/four against the triage's read that all seven were report-only: #92
  files a backlog item, #93 files a backlog draft and #94 overwrites a vault ledger,
  so those three sit with the unattended writers and #91 #95 #96 #97 are the
  report-only half. The tier row counts did not move: the trio left the writer row
  as the three arrived, and the report-only row went 8 → 12. #87–#89 are gone from
  the function row, the tier row, the §Ingest heading and their own three rows; their
  run records stay under `~/lloyd-data/autonomy-runs/`, and a record is not a
  member. Two fleet counts were corrected rather than restated: §The wiring's
  no-dependency sentence and §Distil's opening now read 29 of 39 and 10 of 39 on
  `GET /api/autonomy/tasks` (the ten `depends_on` edges are unchanged — none of the
  seven declares a parent), and the numbering floor moved to 97 with its date, which
  is what the sentence asks a correcting pass to do. What is still owed on this
  document: #2631's reconciler against `~/obsidian/autonomy/` (both directions of
  this failure are still one `ls` away from being caught), #2632 (#68's stale
  `model:`) and #2633 (the citation form).

- **2026-10-16 — `current` for #97, and one owed item settles.** What §Watch the
  machinery said until this morning, kept here because it was a true measurement of
  its own day: #97 had never run — `select count(*) from runs where task_id=97`
  over `~/lloyd-data/workers.db` was 0 on 2026-10-12, the module was created at
  19:52Z on 2026-10-11, and `~/.local/state/lloyd-automod/landed_outcomes.jsonl`
  did not exist on disk yet — so its reads and writes were stated from
  `skills/landed-outcomes-daily-record/SKILL.md` and the module's `record()`
  docstring, and the paragraph said so plainly rather than hiding it. Measured
  2026-10-16 instead: 3 runs, all `status=success`, the first at
  2026-10-13T08:06:10Z, one dated row per run in that journal (newest
  `generated_at` 2026-10-15T08:01:30Z), and the run's own report line
  `landed-outcomes: rows=3 latest=2026-10-15T08:01:30Z cost=ok latency=ok`. The live
  paragraph is that count beside the command which re-derives it, and dated — the
  job fires daily, so a bare number rots overnight, which is the same reason the
  relative "the day this was written" the 2026-10-12 entry used for this count is
  re-dated to 2026-10-12 here instead of being left to read as current. Three
  consequences, in order: the fourth item that owed list carried ("one row above
  that cannot be confirmed until its job has run") comes out of its sentence, the
  journal being the confirmation it waited on; #98's parallel claim at §Canonicalize
  keeps its words and gains what it lacked, since `count(*) where task_id=98` really
  is 0 on 2026-10-16 and the sentence now carries that date and its command; and the
  store #97 queries to produce its `cost.join` share is still missing from its Reads
  cell, which is #2631's reconciliation to make and not a table edit from a doc
  pass.

- **2026-10-16 — `current` again, one row late, and a node is what caught it.** #99
  supply-chain inventory regen (#2796) arrived in `~/obsidian/autonomy/` with its
  own `created: 2026-10-16T00:00:00Z` stamp and neither membership table named it: the same failure #2630 closed,
  one id and one day after #98 did it. Read-only through the node's own helpers it
  reported `live 41` and `([], ['#99'], [])` for both tables — no ghost, no
  duplicate, exactly one unlisted id. It is named in both now, in §Watch the
  machinery and in `Writes durable state unattended`, because it can file a backlog
  item (#94's reason) over evidence nothing else in the fleet reads (#92's), and
  because #98 — also `status: draft`, also in both tables — is the precedent that
  arming is not what earns a row. The hand-typed floor moved to `24 through 99 or
  beyond` and the group's own figures moved with its heading: seven members became
  eight, the `objective_checks` count went five to six (measured across the eight
  task files: #91 and #92 stay the only two with no block), and the unattended-writer
  split three to four. Two figures were deliberately left alone — §The wiring's
  no-dependency sentence and §Distil's opening count the fleet that actually runs,
  and a `draft` job is not in it, so moving either would red the node that checks
  those two against the arrows this document draws. What this entry cannot fix is why
  the drift was ever possible: both membership nodes carry `@live_vault` and the gate
  runs `-m "not live_vault"`, so nothing between a task file landing and the nightly
  Pre-Flight reads the directory against these tables.

- **2026-10-17 — `current` again, one day late, third time the same class.** #100
  eval instrument index publish and #101 gate-to-land lag daily record landed in
  `~/obsidian/autonomy/` on 2026-10-16 (`created:` 13:00Z and 20:50Z) and neither
  membership table named them: #2813's failure one day on, and the third instance of
  the class after #2630. Through the node's own helpers it reported `live 43` and
  `([], ['#100', '#101'], [])` for both tables — no ghost, no duplicate, exactly two
  unlisted ids. Both are named now, in §Watch the machinery and in `Reports only`:
  each appends one dated row to one journal outside this repo and neither files a
  backlog item or opens a round, which is #97's position and the opposite of
  #92–#94's and #99's; their two task files carry `tool_not_called: Write` and
  `tool_not_called: Edit`, so the tier reading is the runner's, not this doc's
  inference. The owed-check pass ruled on 2026-10-17 (#2881's owed list) that the
  placement written here is the settled one: #100 sits beside #97 in §Watch the
  machinery and §Measure stays closed to it, because being about an instrument is not
  the same as measuring the fleet. This entry moved no membership, so §Measure's id
  table and its own counts stayed as they were. The hand-typed floor moved to
  `24 through 101 or beyond`
  and every figure the membership moves with it: seven members became ten, the
  `objective_checks` count six to eight (both new files carry a block, so #91 and #92
  stay the group's only two without one), the report-only half four became six, and
  the tier's trailing count went 12 to 14 while `Writes durable state unattended`
  stayed at 26. §The wiring's no-dependency sentence and §Distil's opening count are
  again left alone for the reason #2813 states — they count the fleet that actually
  runs, and neither job is armed or has ever run (`select count(*) from runs where
  task_id=100` over `~/lloyd-data/workers.db`: 0 rows as of 2026-10-17) — and #2882
  is the open item that counts the census the two `model: primary` lines belong to.
  The gap this entry exists to record is unchanged: both membership nodes carry
  `@live_vault`, the gate runs `-m "not live_vault"`, and `validate_tasks.py` never
  opens this document (`git grep -c autonomy-jobs scripts/autonomy/validate_tasks.py`
  → 0 on 2026-10-17), so a task file can still land unseen between a directory write
  and the nightly Pre-Flight. That durable fix is deliberately not this round's; the
  owed-check pass is asked to split it into its own code item.
- **2026-10-19 — `current` again, one day late, fourth time the same class.** #102
  (`find-all-arms-run`, its own `created:` is `2026-10-18T07:42:00Z`) and #103
  (`code-rules-census-weekly`, `2026-10-19T01:40:00Z`) reached the directory with no
  row in either membership table, and the nightly skills-management Pre-Flight's
  `live_vault` rung went red on 2026-10-19 for exactly that: 179 collected / 176
  passed / 3 failed, each failing node reproducing alone, and `validate_tasks.py`
  printing four `DOC_MEMBERSHIP` warnings — one per table per id. #3012 named both
  ids in both tables. What moved with them: the group heading and §The functions'
  anchor grew to twelve ids, `Writes durable state unattended` went 26 → 27 taking
  #103, `Reports only` 14 → 15 taking #102, the numbering note's floor moved to
  `24 through 103 or beyond`, and the §Watch counts recomputed — ten became twelve,
  the `objective_checks` carriers eight became nine (#102 is the third file with no
  block, beside #91 and #92), the report-only six became seven. §The wiring's
  newest-file sentence moved off #101 onto #103 while its 29 and 39 stayed, for the
  reason #2813 and #2881 each give: that sentence counts the fleet that actually
  runs, and both new files sit `status: draft`. The tier split was taken here, at
  the rows, on the table's own question: #102 publishes a measurement table of its
  own under `eval/measurements/` and files nothing, so its write is its report;
  #103 drives `scripts/maintenance/code_rules_census.py`, which opens a backlog item
  itself whenever the census has hits, so it is the #92/#93/#99 shape and not a
  reporter's. The class this entry belongs to is unchanged by it: both membership
  nodes carry `@live_vault`, the gate runs `-m "not live_vault"`, and #2895's
  filing-time report is written never to refuse a task file —
  `tests/test_autonomy_task_membership_at_filing.py` pins that bound — so a filing
  whose report was read and not acted on redds these same three nodes again at the
  next task. Whether the report should ever withhold a filing is a decision no round
  can take for itself, and #3012 hands it to the owed-check pass with the next
  filing as the trigger.

- **2026-11-12 — `stale`, corrected in place.** The eight configured groups still
  match their headings, and `tests/test_autonomy_jobs_doc_claims.py` is green at
  `6531d1a3` unmodified (193 nodes). What rotted is the arming and measurement layer:
  **#99** ("still `status: draft` with zero rows in `runs`") is `up_next` with 3 runs
  newest 2026-11-05T16:02:20Z, **#109** ("filed `status: draft`, arming is a one-line
  human flip") is `up_next` with 3 runs newest 2026-11-12T20:12:55Z, **#103** is armed
  with 2 runs where the §Watch prose said "both are `status: draft`, so neither is
  armed", and **#105**'s fourth error — `frequency: daily` held by the #724 rail, owed
  as #3782 — landed: the file reads `weekly` and agrees with `CADENCE` and the slug, so
  the row's rationale became "the module is graded because it is what the cadence
  executes at", not "the field is frozen". Two measured counts moved: #79 bounds **28**
  stores (24 on 2026-10-27), counted as `retention-sweep.py`'s own report lines run
  without `--apply`, and #82's gold set is **86** queries (81 on 2026-10-26). Filed:
  **#4094** (the wiring diagram draws ten of the twelve real `depends_on` edges and
  §The wiring still counts 29 of 39 against the route's 53 tasks with 12 parents — the
  doc's numbers are pinned by `test_the_seven_add_no_dependency_edge_and_the_fleet_arithmetic_moves_once`,
  so the two move together in code); **#4095** (the `Depends on` claims disagree with
  the files in both directions: #82's file declares `depends_on: 81` while §Bound
  entropy says it declares nothing, and #107's row asserts `depends_on: 106` while its
  file declares no such field); **#4096** (nothing checks a row's arming/run-status
  prose against the file and `workers.db`, which is how all four of the stale sentences
  above stayed green); **#4097** (`WATCH_JOBS[105]`'s frozen-field comment and
  `test_watch_105_cadence_is_the_module_not_its_frozen_field`'s docstring still describe
  a field that has moved).

- **2026-11-17 — `current`.** #4096 landed the mechanism that asks the question this
  section's form rule could not: given a dated run record, does the command the sentence
  quotes still return the number it quotes? Two `@live_vault` nodes in
  `tests/test_autonomy_jobs_doc_claims.py` now re-derive every `select count(*) … where
  task_id=N` claim as of the instant that sentence itself quotes, and bind every
  unqualified present-tense `status:` claim to the job's own task file, prose and
  `| #N |` table rows alike — the cell was where #109's row rotted unseen, because the
  form check above reads prose and skips `|`-prefixed lines. Three claims in §Watch the
  machinery moved. #99's paragraph no longer carries its 2026-11-12 reading: the count does
  not reproduce under its own command, whose window the retention sweep had already
  crossed, and its `newest 2026-11-05T16:02:20Z` was the task file's `last_run:`, 84 s
  ahead of the `max(started_at)` the sentence named — that reading and its command are
  #4096's own table now. #97's record now names the command each figure comes from: its
  oldest row is `2026-10-18T08:02:09.453354Z`, which is what `min(started_at) … task_id=97
  and started_at < 2026-11-16T06:20Z` returns, where the line had carried
  `2026-10-17T08:06:26Z` — a row the sweep has since pruned, so the sentence quoted a number
  no query can reproduce; the table's own floor is stated the same way (`select
  min(started_at) from runs` printed `2026-10-18T05:12:55.803980Z` on 2026-11-17, where the
  line said `2026-10-17T05:33:27Z`); the ledger's `generated_at` is named as a different
  source, so the node does not read it as a row of `runs`; and the 27-run count is waived by
  the node as retention-uncertain — 26 of #97's rows survive the quoted instant, its oldest
  sits 2.8 hours above the floor, and its median surviving gap of 1.0 day against a claim 1.1
  days old says the horizon has advanced further than one #97 run could account for. #109's
  row is unchanged: its
  `→ 4, newest 2026-11-15T04:32:34Z` is what `count(*), max(started_at) … started_at <
  2026-11-16T00:00Z` returns, which is the reading the node applies to a date-only instant.
  The 2026-11-12 `last_run:` stamps the item named for #109 and #97 had already been
  superseded on 2026-11-16 by this section's own nightly pass, and the same inversion is
  one row away still: the file's `last_run:` runs 26–152 s ahead of `max(started_at)` for
  the same run (#99 151.8 s, #103 56.0 s, #109 26.1 s as measured 2026-11-17), which is why
  the node reads a claim from the source its own sentence names and never the other.

- **2026-12-06 — `current`.** #116 constraint-conflict visibility arms rostered into
  §Watch the machinery by the round behind backlog item #4905: `frequency: weekly`,
  `status: draft`, one row in each membership table, the Reports-only tier, the group
  heading and every anchor carrying its id, and the numbering note's newest-id moved to
  #116 with #115's 2026-12-05 claim kept in the past tense. The tier paragraph now counts
  five of the twenty-one unattended and the report-only sixteen, 5 + 16 being the
  twenty-one the heading counts; [[autonomy]]'s keyless-`max_retries` list moved from nine
  ids to ten with #116's file, which carries no key. The same round repaired the
  `DOC_MEMBERSHIP` drift `validate_tasks.py` had reported for the file since the day it was
  filed, and gave `tests/test_intel_pipeline_body.py`'s promo reading a timestamped-programme
  exemption (`_PROMO_EXEMPT_LINE_RE` in that file): the two `welcome to` hits the shipped
  digest gained on 2026-12-05 are the channels' own keynote schedules, and the digest
  itself was not touched.

- **2026-12-12 — `stale`.** Whole-document review at `c38969e1fdfe`. Re-derived from
  `~/obsidian/autonomy/`, the code and the live routes, and agreeing: the eight group rosters against their own ID
  tables and the fleet `validate_tasks.py` parses (60 files, all structural checks clean, and the eight group names in
  this page's review-unit configuration each resolving to a heading); the twelve dependency arrows and the five that
  cross a function boundary; the seventeen-of-23 refusal-block census with its six exceptions (#91, #92, #102, #105,
  #116, #117); every per-task ceiling this page quotes, and #78's fraction-of-budget arithmetic with it; #51's
  freshness-bypass bound; the reflection chain's nightly windows; the pool ceiling and the thirty seconds the scheduler
  holds back from it; and that `spec.py` fences that ceiling's key only under the loop's own three sources. What had
  rotted is two counts in §Watch the machinery, both left over from the roster before #112/#113/#115/#116/#117/#118
  arrived: the report-only sentence closed with "none of the seventeen files anything" three lines after establishing
  that the set is eighteen (5 + 18 being the heading's twenty-three), and "#93 … #94 … the reason the other eighteen
  are trusted" called the group twenty. Both now read the heading's own membership, and nothing else moved. The absent
  guard is filed as #5158: §Measure has a node pinning every "N of the six" in that section to its own group heading,
  and §Watch the machinery — the largest group, and the one that rotted twice — has no equivalent.

## One dispatch pass, one link of a chain (#4135, 2026-11-15)

`_is_task_due` ends with a veto no other gate owns, and `_upstream_starting_now` is its
only owner. It fires for two shapes, both keyed to a dependent its own
`stale_bypass_hours` RELEASED (so `_dependency_bypassed` answered True and
`_window_dependency_fresh` did not). The first: its upstream is `up_next`, has a
`last_run`, and is itself dispatch-due in the same pass — then `hold_reason` says
`waiting on #N (this dispatch pass is starting #N, which will write its output; this
dependent dispatches next pass)`. The second is #4299's, below. It is asked at the same
position in both, so the
board, `/api/autonomy/health`, and `fleet_watchdog._next_run_stalled` describe one hold
(#870); being non-None, it also clears the dependent out of `_grossly_overdue`, which
shouts about a task that is due, stale, and unqueued.

Why the pass and not the gate: `status: in_progress`, which `_dependency_bypassed`
already refuses to forward past, is written by `run_task` — reached by the worker pool
after the due list is built — so inside one pass the upstream still reads `up_next` and
its three-day-old `last_run` reads as dead. That is what the live `runs` table recorded
twice: #38 at 2026-11-15T03:58:40.328609Z and #42 at 03:58:40.510792Z, 182 ms apart with
#42's whole 683 s run inside #38's 852 s, and the same pair 471 ms apart on 2026-11-11.
#42's handoff then stated "This cycle's signal report is ABSENT" 170 s before #38
finished writing it.

Three scope lines, each load-bearing. NOT a never-ran upstream: with no `last_run`
there is nothing to measure a bound against, `_is_task_due` answers due on sight for a
task with no run record whatever its `next_run` claims, so such an upstream is in every
pass's due list and a hold keyed to it is forever, not one pass — that would delete
#814's fail-forward. NOT an upstream released by freshness, which is the healthy chain
one cycle behind and the state #1538 was filed about. And NOT a prediction: #1538
deleted the "due this very tick" question from `_dependency_refusal` because asked
there it answered before the bound could speak, so this rule asks nothing about the next
tick, changes no answer of `_is_dependency_met`, and costs one 60 s scan — pinned by
`tests/test_autonomy_dependency_bypass.py` (release, one-pass expiry, the watchdog
sentence) and `tests/test_autonomy_scheduler.py` (the #870 matrix and a declared bound
still reachable).

**#4299 (2026-11-21) — the veto had to reach one link higher.** The shape above
serialises the edge it looks at, and a four-link chain overtakes itself one hop up it.
The `runs` table has the recurrence: on 2026-11-19 #38 ran 00:19:05.641Z→00:28:32.956Z
and #42 correctly waited for it, but #39 — released by its own 36 h bound against #42 —
started at 00:24:17.781Z and finished at 00:34:52.876Z, while #42 did not start until
01:41:33.046Z and finished at 01:52:21.310Z. Executed order 38, 39, 42, 40 against
declared 38 → 42 → 39 → 40: #39 finished 00:34:52.876Z, 77 min before the handoff
#42 produced it. The same chain ran in declared order on 2026-11-16 (06:00:30 /
06:06:46 / 09:00:44) and 2026-11-17 (06:00:05 / 06:07:55 / 09:00:08), which is the proof
that the rule above was working. So the last line of `_upstream_starting_now` no longer
stops at "is the upstream due": when it is not, `_chain_block_above` asks whether the
upstream is due-but-held because ITS upstream is `in_progress`, being started this pass,
or itself chain-held, and the dependent is then held with
`waiting on #N (#N is itself held this pass by its upstream #M; this dependent
dispatches once the chain catches up)`. The scope line is that the new arm keys to
*which block* the upstream is under, never to `not _is_task_due(upstream)`: an upstream
outside its `preferred_hours` window, serving a retry cooldown, sitting on a recorded
success for this period, or `paused` has no run coming, and holding a dependent for one
is #1551's and #814's fail-forever again. It is asked as `_is_task_due(...,
_chain_probe=True)`, which skips only the dependency gate and this same veto — a link
refused by its upstream is refused by the chain, and #1538 owns that sentence. Finite
because every arm it holds on is finite: `recover_stuck_tasks` resets a file left
`in_progress` past its `timeout_seconds`, `failed` is not in `RUNNABLE_STATUSES` so the
recursion bottoms out there, and `_seen` closes a `depends_on` cycle. Pinned by
`test_the_pass_hold_reaches_the_dependent_whose_upstream_is_held_too`,
`test_a_chain_hold_expires_the_pass_the_chain_catches_up`,
`test_a_chain_held_dependent_holds_on_the_board_and_quiets_the_stall_alarm` and
`test_the_chain_hold_never_fires_on_an_upstream_blocked_by_not_the_chain`.

- **2026-11-16 — `stale`, corrected in place: the wiring drew ten edges and the
  fleet declared twelve.** §The wiring read "29 of the 39 tasks (2026-10-12)" over a
  four-line diagram, and §Distil read "Ten of the fleet's 39 jobs".
  `GET /api/autonomy/tasks` measured 2026-11-16 parses **53** tasks and exactly
  **twelve** declare a parent — #39, #40, #42, #47, #48, #51, #57, #58, #74, #82,
  #83, #98 — and `grep -l '^depends_on:' ~/obsidian/autonomy/[0-9]*.md` returns the
  same twelve files. Two of those edges had never been drawn: `#81 ─► #82`, because
  `82-nightly-retrieval-eval.md` gained `depends_on: 81` in the vault commit
  `a01fa34f` (2026-10-29) three weeks after the diagram was pinned and nothing
  compared the two, and `#24 ─► #98`, because the paragraph this entry replaces had
  argued #98 out of the count on the strength of its `status: draft` ("arming it adds
  an eleventh arrow and takes one off the 29"). The count now states its convention in
  the sentence — all 53 files the route parses, drafts included, hence 41 with no
  dependency — because the armed-only view (49 files, 11 declarers) is equally
  defensible and the diagram has to draw one of them; a `depends_on` is enforced by
  `_dependency_refusal` the moment its child is armed, so a draft's edge is drawn. The
  cross-function count moves with it, three → five: `#81 ─► #82` is
  bound entropy→measure and `#24 ─► #98` is build→canonicalize, read off §The
  functions' own membership table (`#81` grouped under Bound entropy, `#82` under
  Measure, `#24` under Build the graph, `#98` under Canonicalize) — the node that
  grades the sentence now derives the crossing set from that table rather than
  remembering it, and `test_every_job_has_one_function_and_exactly_one_write_tier`
  is what pins the table against the task files. The reason nothing
  caught this is worth keeping: `TEN_EDGES` and `_diagram_edges()` slice only the
  fenced block, so the task files were never an input to any check here — the same
  gap #4095 records for the one prose sentence it found, in the other direction — and
  the locator sliced on the literal word "Ten", so the correction that was owed would
  have raised `IndexError` in every caller instead of reporting the drift. Both are
  closed: the constant is `WIRING_EDGES` with no count in its name, the locator keys on
  "`depends_on` edges exist", and the count, the denominator and the arrow total are
  now asserted as one arithmetic against twelve. #82's own §Measure passage is #4095's,
  which landed 2026-11-15 and moved that prose without moving this picture; this entry
  moves the wiring and nothing else.
