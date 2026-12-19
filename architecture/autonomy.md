---
segment: architecture
tags:
- architecture
- lloyd
status: implemented
type: reference
timestamp: '2026-12-13T00:00:00'
---
# Autonomy System Architecture

**Created:** 2026-03-22
**Last updated:** 2026-12-13
**Status:** Active — 60 task files, dispatched by the `scheduled-task` worker source

## Overview

**Autonomy is for recurring work only.** There is no run-once task: every
task re-dispatches on its `frequency` until its file is deleted, and `done` is not a
scheduler status. A one-off goes on the backlog, where autocode works it and closes
it on its clauses. (2026-09-24: three one-off arXiv digests, #87–#89, were filed
here with `frequency: daily` and re-ran daily until deleted 2026-09-26.)

A scheduled task is a markdown file. `~/obsidian/autonomy/NN-slug.md` carries a
skill name, a frequency and a set of gates in its frontmatter; the
`scheduled-task` worker source reads that directory every 60 s, asks
`autonomy._is_task_due` which files are ready, and enqueues them into the one
work queue. `autonomy.run_task` then loads the named skill, runs it as a real
agent turn, and writes what happened to four places at once.

Until mid-2026 this was a different system, and its vocabulary outlived it:
four "agent types" — memory, operator, idler, researcher — pulled work with LLM
dispatch gated on GPU utilization, polling every 250 ms and dispatching under
30%, so that background work never competed with a foreground turn. That loop
is gone. `workers/pool.py` is the only dispatcher now and
`architecture/workers.md` is its document; the surviving trace of the old model
is the `agent_id:` field, still written on 58 of the 60 task files (28 `memory`,
23 `worker`, 4 `researcher`, 2 `general-purpose`, 1 `operator`) and read by
nothing that schedules.

**Storage:** Vault markdown files (migrated from SQLite 2026-03-29). Task files
at `~/obsidian/autonomy/{id}-{slug}.md`,run records at
`~/lloyd-data/autonomy-runs/{task_id}/run_{task_id}_{YYYYmmdd_HHMMSS}.md`
(`app.paths.AUTONOMY_RUNS_DIR`, anchored to `DATA_ROOT` and not to the code tree
since the 2026-09-22 runtime-state rule, so a self-mod canary writes run records
into its own worktree rather than the live ones),and
a small key/value block at `~/obsidian/autonomy/_config.md` that only the
`autonomy_config` (read) and `autonomy_config_set` (write) MCP tools touch —
nothing in the engine applies a key there, which both tools' own descriptions
say out loud. qmd indexes both collections —
`autonomy` over the vault directory and `autonomy-runs` over `*/run_*.md`
(`~/.config/qmd/index.yml`).

**Eight readers**, where this overview used to name three (MCP tools, an MC
extension, the idler daemon):

| reader | what it does |
|---|---|
| `app/autonomy.py` | task-file CRUD, the due predicates, `run_task`, `compute_health` |
| `workers/sources/scheduled_task.py` | enqueues what is due; executes a claimed item |
| `workers/fleet_watchdog.py` | the fleet's stall alarms and the unparseable-file scan, read off the board through `dependency_resolution_set` (#1682 — see *The source*, below) |
| `app/routers/autonomy.py` | `/api/autonomy/{run,tasks,task-write,task-delete,health,runs}` |
| `agent_mcp/autonomy.py` | eight `autonomy_*` MCP tools |
| `app/routers/dashboard.py::_autonomy` | the overdue/held split on Mission Control |
| `app/routers/mc_ui.py::_summarize_autonomy` | the tab summary the agent reads |
| `scripts/memory/conversation_relations.py::resolve_llm_target` | #51's Stage-2 model pin, read out of the task file that names it. Until #4105 this was the one reader that carried neither guard — it globbed the directory itself and split the text on the fence; it now asks `app.routers.autonomy.autonomy_task_files()` for the enumeration and `app.autonomy._parse_task_file` for the value, so `_TASK_NAME_RE` and the graduated recovery come with the read, and the module holds no path to the directory at all. A file that names the skill but yields no pin is a **stop**, not a fallback: `LlmTargetUnresolved` with a WARNING, because the constants it used to return silently ARE the #420 pin |

**The rule is one sentence, and it is written down in three shapes.** A task file is
named `NN-slug.md`, so the config block and the stray reports in that directory are not
tasks whatever their frontmatter says. It is NOT true that every reader skips a file
whose name does not start with a digit: the shared pattern `_TASK_NAME_RE` also needs a
**hyphen** after the digits, `app/routers/dashboard.py:742` settles for
`path.name[:1].isdigit()`, and `agent_mcp/autonomy.py` skipped exactly one filename by
literal until #1692. The three shapes:

* **Shared** — `app/routers/autonomy.py::_TASK_NAME_RE` (`re.compile(r"\d+-")`, applied
  with `.match`, so effectively `^\d+-`) gates the task route, the tab summary
  `mc_ui._summarize_autonomy` through `autonomy_task_files()` / `list_parsed_tasks()`
  (#1594), and since #1692 `agent_mcp/autonomy.py::_handle_tasks` — the reader #1594
  did not enumerate. It globbed the directory, excluded one filename by literal, and
  accepted everything else on frontmatter alone, so `meta-analysis-2026-06-03.md`, a
  prose note with legal frontmatter and no `name:` key, reached every `autonomy_tasks`
  call as `{id: 0, name: "", status: "draft"}`: 33 rows for the 32 task files on disk.
  Pinned by `tests/test_agent_mcp_autonomy_tasks_gate.py`.
* **Re-spelled inline** — the identical pattern appears four times in the scheduler as
  `re.match(r"\d+-", path.name)`: `recover_stuck_tasks`, `_find_task_file`,
  `_all_board_tasks` and `_iter_task_files` (anchors move with every landing;
  `grep -n 're.match(r"\\d+-"' app/autonomy.py` named all four, at 104/169/1139/5431,
  on 2026-11-12). Same behaviour, four more copies of the literal, none of them importing
  the constant. `workers/sources/scheduled_task.py` has no gate of its own; it reaches
  the fleet through `app.autonomy` and inherits these.
* **Looser by one character** — `app/routers/dashboard.py:742`, inside `_autonomy()`,
  gates on `path.name[:1].isdigit()`. Because the shared regex requires the hyphen,
  a file named `9x-notes.md` counts on the Mission Control panel and is not a task to
  the route, the tab or the MCP tool. (`:885` is the same idiom over the *backlog*
  directory, where nothing dispatches on the difference.) The two id allocators,
  `_autonomy_next_id` and `_next_task_id`, parse the numeric prefix themselves and
  still skip the config block by literal.

The walk is `glob("*.md")` and never `rglob`, which is why `_archived/` — 15 retired
tasks — is invisible to the scheduler rather than merely inactive. #1594 closed a
different divergence in this same discussion: `mc_ui._summarize_autonomy` used to gate
on frontmatter, count a prose note as a task, and drop three real tasks whose
frontmatter ran past its 2000-byte read window — 32 task files reported as 30.

## Every run is recorded (2026-09-10)

> Every task runs through the `scheduled-task` worker source into
> `autonomy.run_task`; `architecture/workers.md` is the queue's document and
> `architecture/background-runs.md` the long version of this section.

Until 2026-09-10 `run_task` called `run_query` directly and kept only the
text, so the record of what a task *did* was a 200-character summary in its
run file. That day an autonomy task was the prime suspect in a full vault
wipe and could be neither confirmed nor cleared: its tool calls had never
been written down. At 851 runs in the week to 2026-09-10 (122 a day), it was
the largest single share of what this machine did unattended — 851 of 2,115
background runs that week.

Each run now leaves four records, all joined:

| record | where | keyed by |
|---|---|---|
| session + transcript | `sessions/<ts>_autonomy_<4hex>.json`, `platform: autonomy`, `source: autonomy-task:<id>`, titled `#<id> <name>` at creation | session id |
| event log | `event_logs/<session>.events.jsonl` — the same `brain1.*` trail a chat turn writes | session id + `turn_id` |
| run file | `autonomy-runs/<id>/<run_id>.md`, whose frontmatter now carries `session_id` on **every** outcome — success, timeout, cancellation, empty response, exception | `run_id` |
| change ledger | `sessions/<session>.changes/<run_id>/` — pre-images of every file the run wrote, revertable | `turn_id = run_id` |

- **It is a passthrough.** `app/run_recorder.py` wraps the existing
  `run_query` loop, persists each event and re-yields it unchanged, so the
  #534 grant hook, the deadline anchor, `saw_tool_call`, `tool_errors` and the
  timeout partial are all untouched. Routing the run through the chat
  endpoint instead — a stale sandbox branch tried it — drops the grant gate,
  which that endpoint does not install on its own registry's behalf.
- **A run killed at its deadline keeps what it had.** Persistence is
  incremental and the final flush is shielded from the cancellation that
  ended the run, which is how the interesting ones end.
- **`turn_id` is the load-bearing option.** It is what switches on the
  per-turn change ledger, so a scheduled task's file writes can be undone. It
  was the only turn path with no undo.
- **The failure record says what is undoable, and undoes nothing.** A failed or
  timed-out run's front matter carries `changes: sessions/<sid>.changes/<run_id>/
  (N files)` with N read from that turn's `index.json` — not from anything the
  dying run asserted, which is why the number can be trusted — and the body lists
  the paths (`autonomy._change_ledger_note`). Nothing reverts on that path: a
  nightly that wrote 6 of its 9 notes before dying has 6 notes of real progress,
  so restoring stays a decision made from the record, through
  `autonomy.revert_run_writes(session_id, run_id)`. That call answers per path,
  and a file another writer moved since the snapshot comes back `refused` by name
  instead of being overwritten or skipped.

**Observation is a separate opt-in.** A task file's `inner_voice: true` makes
the Inner Voice observer watch the run; `autonomy.inner_voice` in config.yaml
is the fleet default and ships **off**, because the observer runs on the
primary at priority 1 and spends a goal extraction plus a critique per turn.
Frontmatter beats config in both directions, and the key survives the
degraded parser (`fallback_fields`). The observer attaches to this direct
path by passing `run_task`'s own `HookRegistry` — `attach_observer_for_turn`
creates one only when none exists — so an observed task keeps its grant gate.
Its `cancel` lever is wired to the loop; its ambient and clarify callbacks
are not, because both exist to reach a human mid-turn and nobody is reading.

`architecture/background-runs.md` is the long version.

## Design Principles

1. **Sense -> Analyze -> Act** — ingest raw data, reflect on it, then improve from it
2. **One job per task** — each task has a single clear responsibility with no overlap
3. **Fail forward** — `stale_bypass_hours` lets dependent tasks run with stale input rather than blocking the whole chain when one step fails
4. **Priority orders the queue; nothing preempts** — `preemptible: true` sits on
   almost every task file and is read by no scheduling decision. What priority
   actually buys is a position in the work queue (`_PRIORITY_MAP`) and a place
   in `get_due_tasks`'s sort. A running task runs to its timeout.
5. **Closed-loop learning** — trajectories feed skill mining, reflection feeds dream, dream feeds skills management. Nothing is write-only.

## How a task becomes a run

Five steps, three processes, and the seams are where it has gone wrong.

1. **The file.** `~/obsidian/autonomy/NN-slug.md`. Frontmatter carries the
   schedule and the gates; `skill_name` names the skill under
   `~/obsidian/skills/<slug>/SKILL.md` that is the actual instruction.
2. **Due-ness.** Every 60 s (`workers.sources.scheduled-task.interval_seconds`)
   `enqueue_if_due` calls `autonomy.get_due_tasks()`, which reads the directory
   once into **two** lists — `dependency_resolution_set()` (the whole board) to
   resolve `depends_on` against, `_all_runnable_tasks(resolution)` (status- and
   grant-filtered) for the candidates — pins one `now` for the whole pass, then
   runs `_is_task_due` over the runnable set and sorts by priority, then by
   staleness.
3. **The queue.** Due tasks are enqueued under `dedup_key =
   scheduled-task:<id>`, so one already waiting is never enqueued twice, at a
   priority mapped from the frontmatter word:
   `critical|high|medium|low|background → 10|20|30|50|70`, default 30. Lower
   runs sooner. `max_inflight: 2`.
4. **The run.** `execute` calls `autonomy.run_task(id, max_duration=3600)`,
   which builds the prompt, resolves the model, opens a session and streams a
   real agent turn through `run_query`.
5. **The records.** Four of them, joined — see above.

`app/autonomy.py` owns 1, 2 and 4; `workers/sources/scheduled_task.py` owns 3 and
the health gates around it. Nothing schedules inside `app/autonomy.py` any more,
which is what its docstring means by scheduling having moved to the unified
work queue.

## The five gates

`_is_task_due` is the whole of "should this run now", and it is five questions
asked in order. Anything that answers no is a **hold**, not a failure:

1. **A skill.** No `skill_name` and no `skill_path` means the task can never
   run, so it warns **once** (`_no_skill_warned`) and skips forever. Silence
   here dead-lettered #79 in June 2026.
2. **`status == "up_next"`.** Only that one word dispatches. `in_progress` used
   to stay "due", so a task could be enqueued while a copy of itself was still
   running — two runs of #38 once started nine seconds apart and interleaved.
   `_all_runnable_tasks` nonetheless *admits* `failed` into the set, purely so
   `_is_dependency_met` can still see a disabled upstream; without that the
   lookup misses it, returns True, and a dependent runs off a broken input.
3. **The interval has elapsed.** `_frequency_interval_seconds` reads
   `runs_per_day` first (`86400 / n`), then the four-word vocabulary in
   `FREQUENCY_INTERVALS` (the one definition, #815 — `validate_tasks.py`
   imports it): `hourly` 3600, `every-15min` 900, `daily` 86400, `weekly`
   604800. Anything else yields `None`, which is **not due, ever**, and warns
   once per process like the no-skill gate (`_no_frequency_warned`). #24's
   `frequency: 6x-daily` is not in that map and runs only because
   `runs_per_day: 6` is consulted first; the linter warns on such a file the
   day `runs_per_day` goes missing, **and** on the opposite error (#2445) — a
   word that IS in the map contradicting a `runs_per_day` that is present, which
   is what #30 did for 47 days (`daily` + `3`, resolved 28800 s, dispatched 3×/day)
   while the linter passed all 38 files. The two are silent on `weekly` +
   `0.14` (2.04% apart: two decimals of 1/7) and on `6x-daily` + `6` (the label
   is outside the map on purpose).
4. **No cooldown of either kind, and the dependency is met.** Two cooldowns, in
   this order: the infra ceiling first (`_in_infra_rest`, #1085 — a task resting
   on `infra_rest_until` is inside both, and the weaker claim must not win the
   explanation), then the retry cooldown.
5. **The current hour is a preferred hour.**

None of the five reads content. A task's `monitor_script`/`monitor_url` (#5029) is not
a sixth gate: it runs after dispatch, inside `run_task`, and decides only whether a
model session opens — see *Monitor mode*, below.

`hold_reason(task, all_tasks)` mirrors those gates *in the same order and
through the same predicates*, returning the first that bites — `"no skill"`,
the raw status, `"no frequency"`, `"infra ceiling (5 consecutive infra failures),
resting until <iso>"`, `"failure cooldown"`, `"waiting on #42"`,
`"outside hours 00-04,23"` — or `RUN_SUCCESS_HOLD`, the one sentinel that means
the job is not late at all. It exists because Mission Control had
grown a second, private definition of "due" out of elapsed time alone, and on
2026-09-06 reported six tasks overdue on a night this scheduler considered none
of them late: four nightly jobs outside their window, two paused, all six
behaving exactly as configured. A nightly task is past due for the eighteen
hours a day it is not allowed to run, so that counter was never zero and
therefore said nothing.

One exception to that order, and it exists only on this side of the seam
(#1739): where the dependency gate bites and its detail comes back EMPTY,
`hold_reason` consults `_already_ran_this_period` before returning the string, and
answers `"already ran this period"` instead of `"waiting on #N"`. An undescribed
`waiting on #N` is not a claim about the chain, it is the absence of one:
`_dependency_refusal` returns `''` both when the dependent's own `last_run` has
already consumed this cycle — the HEALTHY chain, seconds after its last link —
and when the dependent declares no `stale_bypass_hours` for the detail to name. So
a completed chain and a chain behind a dead upstream printed one identical string:
measured 2026-09-28T09:32Z, #42, #39 and #40 had each finished that night's cycle
and `/api/autonomy/tasks`, `dashboard._autonomy` and the stall alert all read
`waiting on #38` / `#42` / `#39` over their own run records. A detail that names a
clock still wins, so a dependent that ran while its upstream still owes the cycle
inside its declared bound keeps `waiting on #N (inside its 36 h ...)`.
`_is_task_due`'s order is untouched: there the run-record scan stays LAST because
it is the only gate that pays a disk read, and dispatch is not served by a better
sentence (#1296).

Both readers call it rather than restating it — `/api/autonomy/tasks` per row
as `blocked`, and `dashboard._autonomy` to split past-due rows into `overdue`
(nothing holds it) and `held` (something does). The dashboard reports
`classifier: "naive"` when `from app import autonomy` failed and every past-due task is
being called overdue again, because a downgrade that looks like success is the
failure this split exists to prevent. Note that the dependency gate resolves
`depends_on` against the set it is handed, and since #558 a dependency it
cannot find, or finds unpromisable, is **not met** — so every caller must
resolve against the *whole* board. `/api/autonomy/tasks?status=up_next`
classified against its own filtered list is the wrong direction now: the
upstream is usually the task that just left that status, so the filtered view
would report a satisfied dependency as `waiting on #N` and the hold would be
invisible rather than under-reported. Either way one caller reading a
half-board gets the wrong answer, which is the point of the next paragraph.
That is no longer a convention each caller honouring on its own — #870 made it
one function, `autonomy.dependency_resolution_set(directory)`, and dispatch
(`get_due_tasks`), `_grossly_overdue`, `/api/autonomy/tasks` and
`dashboard._autonomy` all call it. Before that, dispatch resolved the same
`depends_on` against the status-filtered runnable set while the board resolved
it against everything: a `paused` upstream was invisible to the scheduler, and
the board printed `waiting on #42` in the same second the scheduler dispatched
the task underneath it.

### Dependencies, and failing forward

`depends_on` is a single id. The gate is freshness, not mere completion.
Without it, yesterday's upstream satisfies today's gate and the chains settle
into a stable inverted order where every downstream task consumes a day-old
artifact — observed June 2026, with reflection running 39→38/40→42 and
trajectory running 57 before 56. What "fresh" means depends on the windows:

- **Both tasks windowed, dependent daily or slower** (#1437 Defect B,
  `_window_dependency_fresh`): the dependent's cycle is its window occurrence
  that last opened, closing at C; the upstream's output is fresh unless the
  upstream still OWES a run before C — its next slot (`_next_run_after`, the
  instant dispatch will next take it) falls before C. So #57 (open 03:00
  local, its window `[3, 4, 5, 6, 7, 8]` measured 2026-12-13) waits for #56
  (open 01:00 local, `[1, 2]`) of the same night, and #42 follows #38
  in their shared window `[22, 23, 0, 1, 2, 3, 4]`, whatever the hour count. The old bound, half the
  dependent's interval, straddled the window whenever a dependent's window
  opened before its upstream's: in the healthy chain it needed a bypass over
  21.9 h to stay safe and after a slip one under 21.0 h to release, so no
  `stale_bypass_hours` could serve both. When the upstream is owed, a dependent
  that declares no `stale_bypass_hours` waits the whole window; one that declares
  it is released by the bound alone (#1538). Until then the gate also asked
  `_upstream_due_in_window` — is the upstream inside its own window and due on this
  very tick? — and held before the bound was consulted, which made a declared bound
  unreachable in exactly the hours its dependent may run: #42 sat from
  2026-09-22T05:16:36Z through four cycles with #38's last success 36.1 h and 38.5 h
  old against `stale_bypass_hours: 36`, #39 starved behind it, `failure_count: 0`
  the whole time. The bound is the owner's decision to forward on the previous
  cycle's file, so a prediction about the next tick no longer overrules it. What
  still refuses is the bound's own elapsed check (upstream 35.0 h old against a
  36 h bound: held, so the race the prediction guarded against stays impossible),
  an upstream `in_progress`, and #1437's requirement that a declared
  `output_artifact` be on disk. `_upstream_due_in_window` survives as the sentence
  in `hold_reason`, and now applies `_already_ran_this_period` as `_is_task_due`
  does, so a reverted `last_run` cannot make it predict a dispatch the scheduler
  will veto (#1296).
- **Otherwise** (either side windowless, or a sub-daily dependent): the
  upstream must have succeeded within **half this task's interval**, as
  before.

Either way the upstream's run must be newer than the dependent's own last run.

**An edge is a history predicate, not a cycle order** (#4078). A `depends_on` edge
is satisfied by the upstream's last recorded success, judged fresh by the rule above
and newer than the dependent's own `last_run`, and never by the order in which the
queue's rows were claimed: both deciders, `_dependency_refusal` and
`_window_dependency_fresh`, read `last_run` stamps and run records, never a queue
row. So a link whose upstream and dependent are enqueued seconds apart in one sweep
is the healthy chain, not a race. Witness, re-checkable read-only from the `queue`
table of `workers.db` (rows with `source='scheduled-task'`): in the
2026-11-15T03:58:38 sweep #38 and its dependent #42 were enqueued 4 ms apart and
claimed 0.17 s apart, #42 released by #38's previous success; the #51/#57 pair (both
on #56) went in 3.7 ms apart at 2026-11-10T11:00:11. The gate is consulted at
enqueue only (`get_due_tasks` → `_is_task_due` → `_is_dependency_met`) and nothing
on the worker's execution path asks it again, so a row already claimed is not
re-held when the upstream later moves. A dependency-aware claim order is ruled out:
both orders a row passes through are dependency-blind (`_priority_key` sorts the due
list by priority and overdue-ness, and `WorkQueue.claim_next` takes
`ORDER BY … priority ASC, enqueued_at ASC`), and teaching either one the graph
would put a second dependency decider beside the gate. The only intra-cycle
sequencing a chain gets is ordered `preferred_hours`, the upstream's window opening
before the dependent's; [[autonomy-jobs]] has the measurement under "The `Depends`
column is a freshness gate, not a clock order".

A dependency the gate cannot name holds its dependent — **fail closed** (#558).
Two shapes reach that: no task file answers the id at all, and an upstream that
exists but could not itself dispatch (parked `paused`/`draft`, disabled without
ever having succeeded, or dropped for an unreadable `grants:` block — the same
`_dispatch_blockers` list `_is_task_due` uses, so "may this task run?" and "may
this task certify its dependent's input?" cannot diverge again, which is the
2026-09-08 inversion: #42 sat `paused`, the scheduler could not see it, and
#39/#40 ran at 06:00–06:03Z against a vacuously-satisfied gate while #42's
handoff landed at 06:10Z). The hold is not silent: `_warn_fail_closed` logs the
dependent, the upstream id, and what was found, deduplicated per episode so a
60 s dispatch tick cannot shout. `stale_bypass_hours` is the escape and still
fires, so a genuinely-dead upstream forwards on stale input rather than
retiring the chain — and the bypass still refuses while the upstream is
`in_progress`, which is why a wrong-id misconfiguration cannot use the bypass to
dispatch both tasks on top of each other.

The gate is `_dependency_refusal`, which answers *why not* — `None` when the
dependent may run, else the detail `hold_reason` puts inside `waiting on #N`.
`_is_dependency_met` is its boolean projection, and dispatch calls only that, so
the detail (a run-record scan plus an artifact stat) is built only for the board
and for the stall alert, never on the per-tick path (#1538). The detail matters
because one bare string used to stand for two opposite states: 48 alarms naming
#42 fired over three days, each reading `held: waiting on #38`, and none could say
whether the chain was one run behind (`inside its 36 h stale_bypass window: #38
ran 14.5 h ago`, which releases by itself at the bound) or lost (`stale_bypass
36 h passed; #38 is in_progress`, which does not). A dependent that declares no
bound prints the bare `waiting on #N` exactly as before.

`stale_bypass_hours` is principle 3 made real, and for a long time it was not:
the field was set on the reflection chain and described in this document as
letting a dependent run with stale input, and **nothing read it**.
`_dependency_bypassed` does now. It bypasses only while the upstream is not
`in_progress`, so a merely-late upstream is still waited for, and an upstream
that has never succeeded is bypassable. Since #4254 the elapsed measure is the
upstream's *unpaused* age (`_unpaused_age_s`): held time never accumulates toward
the bound, so a parked upstream cannot age its dependent's fail-forward open. A
passed bound is still not a dispatch either: `_dependency_refusal` holds the
dependent when the scheduler is starting that upstream in the same pass (the
dependent would consume nothing of it), and #4299 widened that hold to the case
where the upstream is not merely due but **itself held** higher in the chain —
`_chain_block_above` walks up, and `CHAIN_HELD_UPSTREAM_HOLD` holds the dependent
until the chain catches up. Since #1437 a bypass also needs the
upstream's declared `output_artifact` on disk (`_upstream_artifact_on_disk`: a
`{date}` candidate for its last run, dated by completion or by start, at least
512 bytes; no mtime test, since stale input is the point): fail-forward means
stale input, not none, and on 2026-09-24 #39 was released 50.7 h past #42 onto a
handoff that existed under no spelling. Held that way, it logs one warning per
episode naming the missing file; an upstream that declares no artifact keeps the
elapsed-time rule alone. Every run record also carries `trigger` (`scheduler`,
`api`, `mcp`, or `direct` for an unnamed caller, set with `run_trigger(...)`)
and, for a windowed task, `in_window` — the out-of-window runs of #38/#56 on
2026-09-23 that pinned both chains were attributable to nobody. The chains on
disk today:

| task | depends on | bypass |
|---|---|---|
| #42 Reflection: Knowledge Analysis | #38 Signals | 36 h |
| #39 Reflection: Knowledge Write | #42 | 36 h |
| #40 Reflection: Config | #39 | 36 h |
| #47 Dream Consolidation | #40 | — |
| #48 Entity Resolution Sweep | #24 | — |
| #51 Conversation Relation Linking | #56 | 6 h |
| #57 Trajectory Mining | #56 | 6 h |
| #58 Skill Consolidation | #57 | — |
| #74 KG Mention Classifier | #48 | — |
| #82 Nightly Retrieval Eval | #81 QMD Index Maintenance | 36 h |
| #83 Nightly Skills Management | #58 | — |
| #98 Retag Untagged Facts | #24 | — |

### Hours, and the window that drifts shut

`preferred_hours` is a list of **machine-local** hours — this box runs
America/Los_Angeles, and the Autonomy page's input placeholder still says UTC
while the scheduler does not. Empty means no window.
`_effective_preferred_hours` falls back to the hour in `scheduled_at` when it
parses as `HH:MM`, because several tasks documented a schedule there and left
`preferred_hours` null, so nothing enforced it — #81 ran at 17:57 and took the
qmd daemon offline mid-afternoon. A cron-expression `scheduled_at` yields no
window.

`last_run` is a *completion* time, so the due moment drifts later by the run's
own duration every cycle; for a task pinned to a one-hour window that drift
eventually steps past the window and skips a day. So when a window is in force
the interval check allows `min(3600, interval * 0.25)` of slack.

A daily-or-slower windowed task also counts its period from the window
occurrence its run belonged to, not from the run (#1437 Defect B,
`_elapsed_due_at`): due again at that opening plus the interval less the
slack, floored at half an interval after the run. Before this, one
out-of-window run re-anchored the task outside its window — #38 finished at
14:31Z on 2026-09-23, came due at 13:31Z the next day after its window had
closed, and lost that night too. Now it is due at 05:00Z. The run-record guard
asks the same function of each success, and a completion writes `next_run` as
the first in-window instant at or after it (`_next_run_after`), so the board
names the slot dispatch will use. Windowless and sub-daily tasks are unchanged:
`last_run + interval - slack`, `next_run = last_run + interval`. Thirty-seven of
the 60 tasks end up with an enforced window: thirty-six set
`preferred_hours`, and #84's empty list falls through to the hour in its
`scheduled_at`.

The skip is no longer always total (#2552, 2026-10-11). When a *witnessed* block
— the operator pool pause — covers the exact `preferred_hours` occurrence a
windowed task lost, `window_catch_up_row` finds that loss record and the hours
gate yields **one** out-of-window enqueue. Three conditions, and the third is
the spend: a real window, a loss record (only a witnessed block can write one),
and a `last_run` still older than the lost occurrence — so the grant spends
itself against the same completion stamp every other gate reads, there is no
second "already caught up" flag to fall out of sync, and a failed catch-up is
retried under `_in_failure_cooldown` rather than marked done. With no loss record
the hours gate refuses exactly as it always did.

## Failure is a state machine, not a log line

A failed run used to leave `last_run` untouched — and `_is_task_due` gates on
`last_run` — so a task that timed out was due again on the very next 60 s tick,
forever. That produced 12 consecutive 600 s timeouts on #36 in one night and
~130 on #69 over two days, roughly 21 GPU-hours spent on a task whose script
was gone. `failure_count` and `max_retries` were parsed, stored and displayed,
and no scheduling decision read either.

`_record_failure` is now the single failure path — run record, backoff,
activity log, alert — and it splits two kinds:

- **`task`**: the task itself failed. Increments `failure_count`, and at
  `max_retries` sets `status: failed` and alerts once. The cooldown step is
  derived from the task's own period since #1086, not a flat ladder: first step
  `interval / _FAILURE_BACKOFF_PERIOD_FRACTION` (a quarter of the period), floored
  at `_FAILURE_BACKOFF_BASE` (600 s) and capped at `_FAILURE_BACKOFF_CAP_SECONDS`
  (6 h) and at the period, then doubled per consecutive failure and never allowed
  past the period — so weekly runs 6 h/12 h/24 h and hourly runs 15 m/30 m/60 m.
  The old `600 × 2^(n-1)` with a 6 h ceiling survives only as the branch for a
  frequency `_frequency_interval_seconds` cannot read (`6x-daily`, the spaced
  `every 15 min`), because handing such a task a period it never declared would
  space its retries past its own cadence.
- **`infra`**: the model server hiccuped. Flat 600 s cooldown, and it never
  touches the retry budget, so an outage cannot disable the whole fleet — on
  2026-09-01 every task returned empty for eleven hours straight. "Never
  touches" is not "unbounded", though: after `_INFRA_CEILING` (5) consecutive
  infra failures the task rests until its next declared period
  (`infra_rest_until`, #1085), which spends the outage's retry attempts without
  ever writing `status: failed`. `hold_reason`
  prints the ceiling before the retry cooldown, for the same reason the gate
  checks it first. An exception
  whose type name is in `_INFRA_EXC_NAMES` is infra: the httpx transport and
  socket connection errors, `ToolDiscoveryError` when the aggregator never
  answered tool discovery, and `StreamStalledError` when an engine that had
  already started producing goes quiet mid-generation and the loop's own retry
  cannot take it back. Membership is the frozenset in `app/autonomy.py` — read
  it there rather than counting the prose, because the sentence this replaced
  said "the eight" while the set already held nine. And an empty response
  inside `_INFRA_EMPTY_MAX_SECONDS` (15 s) **with no tool call** is infra too:
  that fast and that silent, it is a thinking-only turn or a 200 with no
  content, not work.

`_DEFAULT_MAX_RETRIES` is 5, and it is the only default the field has anywhere.
`max_retries_budget()` is the single function that turns a task dict into that
budget: `_record_failure` charges against it, and both read projections call the
same function — `app/routers/autonomy.py::_autonomy_parse` for
`GET /api/autonomy/tasks` (which is what Mission Control renders), and
`agent_mcp/autonomy.py::_parse_task_file` for `autonomy_tasks` /
`autonomy_get_task`. So a file declaring `max_retries: N` is retired at N and
shows N everywhere, and a file declaring no key is retired at
`_DEFAULT_MAX_RETRIES` and shows **that** number everywhere — including the
eleven files that carry none today (#83, #91, #92, #104, #105, #108, #113, #114,
#115, #116 and #119; the
code's own comment beside `max_retries_budget()` still says five, which is a count of
the fleet on the day #2640 landed, not a fact about the parser). That is the property #2640
exists to hold: until it, each of those two readers defaulted the field to a
literal 3 of its own, so on a key-less file the budget a person read was not the
budget that disabled the task, and it was wrong in the direction that handed the
task two extra failures. The two create paths are declarations, not second
defaults, and they still differ deliberately: the HTTP create route stamps an
explicit `max_retries: 3` into the new file's frontmatter, while the MCP writer
omits an unset key — which is what makes an MCP-created task key-less, and why
it now reads 5 on the board for the 5 failures it actually gets.
`tests/test_autonomy_fallback_field_parity.py` pins both projections to the
constant, so a future change to the number moves the scheduler and every surface
in the same commit or fails.

**`last_run` means the last success; `last_attempt` means every attempt.** The
cooldown reads "last_attempt newer than last_run" as "the most recent attempt
failed", so a success must write both — and `last_run` has to keep meaning
success, because it is what the dependency freshness gate reads. Bumping it on
failure would let a broken upstream satisfy everything downstream of it.

**An empty response is a failure.** It used to be relabelled "(No response)"
and recorded as a success: `last_run` advanced, `failure_count` reset,
dependents unblocked. That is how #79 went dark for a week on 0.6 s
"successes", and how ~180 phantom runs passed during the 2026-09-01 window.
`compute_health` still reclassifies those historical rows as it reads them,
because what is on disk says success.

**And a run that completes can still have failed.** `_detect_silent_failures`
greps the final text for four high-precision shapes — `failed because`, a
traceback header, a non-zero `exit code`, a bare builtin exception name — and
marks the run record and activity log without changing the status. A task's own
`expected_error_patterns` suppress what it deliberately provokes: #48's dry-run
is *required* to raise `FileNotFoundError` while the graph is missing, which
produced 33 false positives in a week and taught everyone to ignore the
indicator. Tool errors are collected separately from `tool_result` events with
`is_error` — the harness hands those back to the model rather than raising, so
without that collection they never reach the record at all.

**`[SILENT]`** is the one sentinel in the prompt: exactly that string and
nothing else means "nothing to report", and it suppresses the Discord
completion embed. Combining it with content is explicitly refused, because a
delivery decision made by substring against a long answer is one made by
accident. `compute_health` tracks the rate, and the rate is almost entirely a
cadence artefact rather than a behaviour: **337 of 808 runs in the week to
2026-09-13 came back `[SILENT]`**, 306 of them from two tasks — #68 Email &
Calendar Triage at every-15-minutes (132 of 428) and #75 AI Engineer YouTube
Monitor (174 of 180), which was archived on 2026-09-09 and will age out of the
window.

## Two timeouts, and the thirty seconds between them

Both caps apply and the smaller wins: `timeout_seconds` in the task's own
frontmatter, enforced by `run_task`'s `asyncio.timeout`, and
`workers.sources.scheduled-task.max_duration_seconds` (3600), enforced by the
pool's `asyncio.wait_for`. When the two were equal the **pool** timer won the
race, cancelling `run_task` before its own handler could run: no run record, no
activity-log line, the task file left `in_progress`. 309 such runs — 96.9
GPU-hours, the last one on 2026-09-03 and none since — were measured in
`workers.db` with a NULL `task_id` on 2026-09-13. **They are no longer there to
be read:** the retention sweep prunes the `runs` table, and the store measured
2026-10-13 spans 2026-09-22 onward (676 scheduled-task rows, zero with a NULL
`task_id`). A residue quoted from this document is a claim about a snapshot, not
about the database — `sqlite3 ~/lloyd-data/workers.db "SELECT
min(date(completed_at)), max(date(completed_at)) FROM runs;"` is the read.

So `run_task` derives `max(60, min(declared, cap − 30))`
(`_POOL_TIMEOUT_MARGIN`) and the task handler always wins.
`tests/test_autonomy_timeout.py` pins the pair, including that the margin is a
positive number of seconds and that a short cap still leaves working time. The
**cap itself has had one reader since #4103**:
`workers/pool.py::source_max_duration_seconds` returns `(seconds, reason)`, the
pool hands those seconds to its `wait_for`, and `scheduled_task.execute` asks the
same call what to size `run_task`'s deadline under — so no config state can put a
longer deadline under a shorter kill again. There is **one fallback number, 900**
(`workers/pool.py` `_DEFAULT_MAX_DURATION_SECONDS`) for the cap the pool enforces on
**every** source, and when it fires the run says so: a WARNING naming the reason, and
`meta.duration_cap_fallback` on the run row carrying `key_absent`, `block_absent`,
`value_invalid` or `config_unreadable` — on the arm where the source returned AND on
the arm where the pool's timer killed it. Absent means the cap came from config: a
fleet-wide halving has to be legible on the rows, or it reads as a week of tasks
that each timed out early.
`tests/test_workers_pool.py::test_no_config_state_puts_the_two_timers_in_the_same_order`
runs all five states and asserts the derived deadline stays strictly under the cap
the pool enforces; its `key_absent` row used to be 1770 under a 900 kill.
`workers/fleet_watchdog.py`'s `DEFAULT_MAX_DURATION_SECONDS` (1800) is **not** this
cap and stays where it is: that reader only weighs the oldest claimable item against
the number to decide whether dispatch is starving, and a fallback of 900 — or 0,
which is what reading a missing block naively yields — would call ordinary queued
work starving. One second reader of the key is still standing and is not this
incident: `workers/sources/deep_research.py` defaults its own copy to 1800 for
`turn_timeout_for`, a value its config block also ships, so the two agree today and
there is no inner/outer pair to race — folding it into the accessor is the ruling
owed after #4103, not a defect in it. The sibling constant on the session-backed worker path,
`_common.POOL_TIMEOUT_MARGIN_SECONDS`, is 60 — deliberately wider, because that path
has an HTTP call to make on its way out.

**A `CancelledError` is not an exception.** The pool cancels through
`wait_for`, and `CancelledError` is a `BaseException`, so neither the timeout
branch nor `except Exception` caught it: the run vanished with no record and
the file stayed `in_progress` until `recover_stuck_tasks` found it. It is now
caught, recorded (with `alert=False`, since nobody chose this failure) and
re-raised so cancellation still propagates.

### The budget the model can see

`asyncio.timeout` is invisible to the thing it kills. On 2026-09-08 task #80
ran `validate_okf.py` — a 2.4 second script — on a 300 s budget, failed three
consecutive times recording `(no output before timeout)`, and auto-disabled at
`max_retries`. It had not hung: the run records show 39 completions and real
findings in the partial text. The model had the answer inside the first minute,
kept investigating, and was killed without ever being asked to write it down.
#78 and #24 died the same way in the same window.

`app/deadline_anchor.py::build_deadline_anchor` is passed as
`RunOptions.state_anchor` and fires once at **70%** and once at **90%** of the
budget (`BUDGET_WARN_FRACTIONS`). Three things about it are load-bearing. It is
built from the **resolved** timeout, not the declared one, because the pool
clamps the frontmatter value and a warning at 70% of the declared budget can
land after the kill. The two levels say different things: at 70% it is "do not
open new lines of investigation", at 90% "stop calling tools and write the
report from what you have", and a partial report beats a failed run. And each
level fires once, because a warning re-sent every iteration is one the model
learns to skip.

Resolution is one iteration — a single tool call longer than the remaining
budget still overruns. That is the accepted limit: the failure being fixed is
twenty short iterations past the stopping point, not one long one. The module
lives in `app/` rather than privately in `app/autonomy.py` because the automod
worker turn needs identical behaviour, and two copies of "how close is the
deadline" drift in the direction nobody is watching.
`tests/test_autonomy_budget_anchor.py` pins it, including that `run_task` wires
it to the resolved timeout.

#### The second clock: iterations (moved from CLAUDE.md, 2026-09-25)

A run is bounded by **two** clocks, and for years it was warned about neither,
then about one. Beside the wall clock (`asyncio.timeout(timeout_seconds)` in
`autonomy.run_task`) is the iteration clock, `RunOptions.max_turns`
(`agent.max_turns`, 60), which `app/harness/loop.py` enforces and
`app/harness/finalizer.py` records **no verdict for at all**. The chat path has
warned at 75%/90% of `max_turns` since `_build_state_anchor` landed, but that
warning was a closure inside that function, so `run_task` — which calls
`run_query` directly — had nothing to import and passed no `state_anchor`.

20 scheduled-task runs between 2026-09-04 and 09-18 died at
`stop_reason=max_turns, turns=61`. Six of those predate the wall-clock anchor
(`af038eb`, 2026-09-08 20:21 −07:00); of the 14 after it, every one finished its
61 iterations below 70% of its own clamped timeout — the shortest at 269 s, the
longest at 2059 s against a 2499 s level — so the warning that did exist could
not have fired on a single one (#1061). So `_build_task_anchor(timeout,
max_turns)` is now the single `RunOptions.state_anchor`, carrying both clocks:
70%/90% of the resolved wall-clock budget, plus 75%/90% of `max_turns` in the
chat path's exact `<budget>Iteration N of M` wording. Both builders live in
`app/deadline_anchor` — `build_deadline_anchor` and `build_iteration_anchor`,
joined by `compose_state_anchors`.

**One callable, and it is not `None` just because the wall clock is absent.**
The harness takes exactly one `state_anchor`, and `app/harness/loop.py` calls it
inside a `try` that swallows what it raises and logs a warning — so a composed
anchor that misbehaves fails the same way a missing one does: a warning nobody
hears and no run record. A task with `timeout_seconds: 0` has no wall clock but
still has a turn cap and still dies on it, so `_build_task_anchor` returns an
iteration-only anchor there, and `None` only when neither budget exists. (The
70% level is computed from `timeout`, never `declared_timeout`: the pool clamps
the frontmatter value to `max_duration - _POOL_TIMEOUT_MARGIN`.)

#### The skills matter as much as the mechanism

A budget only helps a task that knows when it is done. All three of the
2026-09-08 deaths had an unbounded step:

- **#80** named `okf_migrate.py --apply` as the repair path without saying "not
  from this task", and its last successful report *ended in a question* ("Want
  me to run the migrate pass?"). Nobody answers an autonomy report, so the next
  three runs went looking for their own permission to act. Its runs also spent
  time diagnosing a bubblewrap sandbox that did not exist then (nothing in
  `agent_mcp/builtin_bash.py` sandboxed anything; the bench/eval sandbox in
  `agent_mcp/_tool_sandbox.py` came 2026-09-14 and applies to bench sessions
  only).
- **#78** Step 2 asked the model to hand-filter "unreferenced notes" — but only
  711 of 4,448 vault files contain a wikilink at all, so the sweep returned
  ~3,600 files, 84% of the vault. Its Step 3 was `[! -f "$file" ]`, which is not
  valid shell: it raises `[!: command not found` every iteration and has never
  detected a missing skill.
- **#24** Step 1 ran `nightly_extraction.py` in the foreground. The Bash tool
  defaults to 120 s and caps at 600 s; that script's last seven real runs took
  545–1666 s, so the call *cannot* complete and the model improvises a `nohup`.
  On 2026-09-08 the improvised run finished fine 40 minutes later — the task had
  already timed out, so `files_processed=133 facts=4969 failed=1048` was
  reported to nobody. (Those 1048 were one incident, not 1048 problems: the
  extractor talks to the primary on :8096 and that engine restarted mid-run, so
  every remaining document raised `Connection refused`. Unhashed files retry.)

## Monitor mode: skip the session when a cheap source is unchanged (#5029)

The five gates decide *when* a task may run; none of them looks at *whether there is
anything to do*, so a watcher whose work is "check X for new things" spent a whole
session finding nothing. #53 Documentation Digester is the measured case: 15 runs from
2026-11-25 to 2026-12-08 averaged 797 s (11,959 s in all), and in the eight daily
windows of 2026-12-01..08 — the span the five sources' release feeds cover in full —
one window saw no upstream release at all (six of fifteen over the whole span, an
upper bound because a feed lists only its newest entries). Adapted from hermes-agent
cron/monitor.py, an outside repo (MIT); the code is `app/autonomy_monitor.py`.

**The fields.** A task file may declare ONE of:

| field | what runs |
|---|---|
| `monitor_script` | a shell command, in a **read-only** bubblewrap sandbox: `agent_mcp/_tool_sandbox.bwrap_argv` (the bench sandbox) with the network namespace shared (`--share-net`), the resolver file bound back in, and every `PROTECTED_READ_ROOTS` entry masked; a minimal environment (`PATH`, `HOME`, `USER`, `LANG`…), never the backend's. No bwrap is a refusal, never an unsandboxed run. Stdout capped at `max_bytes`; a non-zero exit is a failure |
| `monitor_url` | one bounded GET (256 KiB, raw bytes, `Accept-Encoding: identity`). Redirects are followed by hand, at most 5, and **every hop** is put to `agent_mcp.egress.guard("http_fetch", …)` — the `http_fetch` lane's decision and its telemetry row, so an enforced egress policy refuses a monitor exactly as it refuses the tool — and to the private/internal floor (`egress._is_private_host`), which applies with `enforce` off as well |
| `monitor_timeout_seconds` | the source's own bound; default `autonomy.monitor.timeout_seconds` (60), capped at `max_timeout_seconds` (300) |

Declaring both is a configuration error (a failed run, below). Vault text becoming a
command is why the script lane is read-only: a task file can already make its model
run Bash, so a monitor command is no new authority — but a model's Bash passes the
safety hooks, and this does not, so it gets the bench sandbox's walls instead: it
can read and reach the network, and it cannot write, signal a service over a socket,
or read a credential file.

**Where it runs.** In `run_task`, after the `in_progress` flip and before the prompt
is built or any session exists. Monitor mode is not a sixth gate: the task is due
and dispatched exactly as before, so `hold_reason` and Mission Control's overdue split
are unchanged. Three outcomes:

- **Unchanged** (sha256 of the exact output equals the stored hash, same source) — no
  session, no model. `autonomy_monitor.record_no_change` writes a run record with
  `status: success` and `monitor: no_change` (plus `monitor_hash`,
  `monitor_last_changed_at`, `monitor_seconds`, `silent: false`), stamps the task file as
  a success (`last_run`, `last_attempt`, `next_run`, `failure_count: 0`) and appends a
  `— no_change` activity line. `success` is deliberate: `last_run` means "the last
  success", the run-record veto (`_already_ran_this_period`) and the stall alarm read
  `success` records, and a check that found nothing did its job. `compute_health` counts
  the row in `no_change_runs` (per task and fleet) and never as a failure, an empty run
  or a `[SILENT]` one; the autonomy tab's run log renders it `NO CHANGE`, not a green
  `SUCCESS` with nothing in it. No Discord notice: there is no response to post.
- **Changed, or the first observation** — the new state (hash, `last_changed_at`, the
  output itself, and the block delivered) is saved **before** the model runs, then a
  `## MONITOR CHANGE DETECTED` block — a unified diff capped at `max_diff_chars` (4000)
  and the new output capped at `max_output_chars` (8000) — is appended to the end of
  the task prompt, framed as data rather than instructions and fenced longer than any
  backtick run inside it. A first observation (or a changed `monitor_*` value) gets a
  `## Monitor baseline (first run)` block instead. The run record's meta says
  `monitor: changed` / `first_run`. The session's deadline is shortened by the seconds
  the check spent, so the pool's cap still wins the race (*Two timeouts*).
- **Source failure** (non-zero exit, timeout, egress or floor refusal, HTTP ≥ 400, a
  network error) — **an error, never a change**. The stored state is not touched, no
  session opens, and `_record_failure(kind="task")` books it like any task failure:
  `monitor: error` on the record, the period-derived backoff, and at `max_retries` the
  task is disabled with an alert — a broken monitor cannot silently stop watching.

**One rule Hermes does not have: a failed session gets the change again.** Hermes
saves state at detection so a failed agent run does not re-alert forever; here a
change handed to a session that then failed would otherwise be swallowed, because the
next check reads "unchanged". So the state remembers which run was handed the change
(`delivered_run_id`) and the block itself; when the source is unchanged but that run's
record is not `success` (failed, or missing because the pool killed it), the block is
delivered again (`monitor: redelivered`). The retry ladder above bounds it.

**State** is one JSON file per task under `app.paths.AUTONOMY_MONITOR_DIR`
(`~/lloyd-data/autonomy-monitor/<id>.json`): `source`, `hash`, `last_changed_at`,
`last_checked_at`, `output`, `delivered_run_id`, `delivered_block`. Never in the vault
note and never in the tree, so it survives a backend restart and a vault revert alike;
an unreadable file is a first run (a baseline is delivered), never a suppression.
A monitor's output must be stable: a timestamp or a download counter in it is a
change every period. `autonomy.monitor.enabled: false` (config.yaml) turns the mode off
fleet-wide; every monitor task then runs a full session each period, as before. All
three fields are in `AUTONOMY_TASK_FIELDS`, so a YAML-broken task file keeps them.

**In the fleet:** #53 Documentation Digester (vault `e335e421d`), whose
`monitor_script` prints the newest five release ids of its five upstream feeds plus the
primary's `/version` and the djev engine's vLLM dist-info — the deployed builds the
skill says an upstream tag cannot stand in for. Measured 2026-12-09 in the sandbox:
5.8 s cold, 0.9 s warm, identical hash on consecutive reads.

## The task file

Read by the scheduler, and therefore worth getting right:

| field | what it does |
|---|---|
| `id`, `name`, `description` | identity; `description` is appended to the prompt |
| `status` | `up_next` dispatches; `in_progress` is a live run; `failed` is disabled-after-retries; `draft`/`paused` are held |
| `skill_name` | slug under `~/obsidian/skills/<slug>/SKILL.md`, or a path; `skill_path` is the legacy spelling |
| `frequency`, `runs_per_day` | the interval; `runs_per_day` wins |
| `preferred_hours`, `scheduled_at` | the window, machine-local |
| `depends_on`, `stale_bypass_hours` | the chain, and the fail-forward escape |
| `timeout_seconds` | the task-side cap (default 1800) |
| `max_retries`, `failure_count` | the disable ladder |
| `last_run`, `last_attempt`, `next_run`, `updated` | success / attempt / display / stuck-detection |
| `model` | alias, resolved through `config.resolve_model_alias` |
| `expected_error_patterns` | suppressions for the silent-failure detector |
| `inner_voice` | per-task observer opt-in |
| `notify_on_complete` | whether the completion notice posts to Discord — read by `execute` *after* the run, and only for a successful non-`[SILENT]` result, so a failed or timed-out run cannot notify whatever this says |
| `grants` | #534 authority; an unreadable block makes the task **not runnable** |
| `monitor_script`, `monitor_url`, `monitor_timeout_seconds` | #5029 monitor mode: a cheap source checked before the session; unchanged → a `no_change` success and no session (*Monitor mode*, above) |

Written and displayed, read by no scheduling decision: `agent_id`,
`preemptible`, `auto_advance`, `pipeline_mode`, `pipeline`, `cron_id`. They are
the old four-agent model's vocabulary, kept because deleting a key a human
still reads is worse than carrying one nothing acts on.

`grants` is the exception that is not inert. `_all_runnable_tasks` drops any
task whose block fails `validate_task_grants`, because the block **is** the
human's authorization: parsing it badly and running anyway is fail-open with a
log line attached, and the task would then take durable external actions under
an authority nobody wrote. Such a task is not due, not enqueued, and does not
drain; the error names the problem and the file is one edit away. No live task
declares one today.

**Unknown keys survive a write.** `/api/autonomy/task-write` overlays
`_WRITABLE_TASK_KEYS` onto the file's *existing* frontmatter rather than
rebuilding it from that list, which is what it used to do — so every key not
named there was silently destroyed by any UI edit or task-write call. `tags`
was never in the list at all, and neither were the fields added later.

### The dispatch-affecting fields, and the three surfaces that write them

Seven front-matter fields decide whether a task runs: `SCHEDULE_STATE_FIELDS` =
`status`, `scheduled_at`, `depends_on`, `auto_advance`, `frequency`, `skill_name`,
`preferred_hours` (`app/harness/policy.py:324`). **#724's rail holds `vault_write`
too, the third of the three surfaces that can write them** — with
`autonomy_write_task` and the vault-round landing route — **and the page names the
lanes it does not reach.** The first is the tool: `effective_tier` demotes an
`autonomy_write_task` call that moves none of them back to tier 1, so re-arming or
parking a task needs a grant and appending an activity note does not. The second is
the landing route an unattended turn can use instead of the tool —
`scripts/automod/vault_round.py` classifies `autonomy/**` as validated and used to
check only that the file still parses, so a round denied the call could write the
same field into the file. On 2026-10-01 one did exactly that:
`autonomy/92-vllm-prefix-miss-daily.md` landed at 18:51:05Z, eighteen seconds after
the rail denied that round's `autonomy_write_task` (the denial row is in
`~/lloyd-data/safety/denials.jsonl`, and its witness copy is
`~/obsidian/backlog/data/denials.jsonl`). It came in `status: draft`, so nothing was
armed — but nothing stood in the way of `up_next` either.

Since #2190 `vault_round.schedule_state_errors()` refuses it, from the same
frozenset rather than a copied list, and it refuses on the **diff**: the baseline is
`git show HEAD:autonomy/<file>`, so a round that rewrites a description, appends an
activity note, or re-quotes the YAML lands, and one that moves a value does not. Two
asymmetries are deliberate. A **create** is judged the way `policy` judges one — only
`status: up_next` dispatches, so a new task written `draft` with its skill and window
set is the nightly chain's hand-down shape and passes. A **deleted** task file is not
refused at all, because the lifecycle retires tasks by moving them out of the live set
and #777 is what a lander made unable to retire anything does. The tool gate, by
contrast, cannot see the disk and so denies a *resend* of `up_next` to a task that is
already armed; the vault route reads HEAD and lets an unchanged value through, which
is the difference between guarding a field and refusing to write the file.

The **third** surface is `vault_write` (#2362), and it is the one that proves the rail
had a hole rather than a design: it is tier 1 and consults only the protected-path
deny-set, whose entries do not include `~/obsidian/autonomy/`, so a call the rail denied
could be spelled one tool later and land in the same file. On 2026-10-05 a turn whose
`autonomy_write_task` was refused at 06:38:16Z had already created
`autonomy/96-djev-name-prior-probe.md` with `status: up_next` through `vault_write` at
06:27:38Z, and `run_scheduled-task_20261005_062825_b3ceb1` started 47 seconds after that
write — armed through the open door, refused through the closed one. That refusal has
committed bytes of its own: row 75 of `~/lloyd-data/safety/denials.jsonl` is the 06:38:16Z
`grant` denial, and its witness copy is `~/obsidian/backlog/data/denials.2362.witness.jsonl`
(1 row / 678 bytes, byte-identical to that row). It is a **separate** witness because
#2190's `~/obsidian/backlog/data/denials.jsonl` is a frozen extract that ends
2026-10-04T18:23:51Z and holds no `target #96` row, so appending this denial to it would move
the 63 rows / 32,504 bytes #2190 quotes from it. `tests/test_denial_journal.py` pins both
files' counts, so a silent truncation of either reddens a test. It is not a rare shape
either: 17 of the 2514 rows in `~/obsidian/memory/audit/writes.jsonl` are
`vault_write` onto `autonomy/`, across 7 sessions. `agent_mcp/vault.py`,
`_autonomy_schedule_refusal`, now refuses it, and it shares its rule rather than
restating it: `policy.front_matter_map`, `policy.schedule_value_moves` and
`policy.create_arms_a_task` are one definition read by both file lanes, so widening
`SCHEDULE_STATE_FIELDS` widens every lane with no edit to a lane, and both fail closed on
a front matter they cannot parse and on a rail they cannot import.

**The gate is on the file, not on the spelling of its path.** The first version of
this lane tested `path.startswith("autonomy/")` on the string
`_normalize_vault_path` returned, and that function validated `Path(p).parts` —
where a `./` is already gone — while handing back the caller's dots.
`VAULT / './autonomy/96-x.md'` is the same file as `VAULT / 'autonomy/96-x.md'`, so
one leading dot-segment reached a live task file with both phases returning `None`:
the bypass this section documents, rebuilt inside the guard written to close it.
`_normalize_vault_path` now returns the reduced path (`Path(*parts).as_posix()`),
and that is the root fix rather than a second prefix test, because the value it
returns is the choke point for everything downstream — the two `knowledge/`-only OKF
guards, the `path` field of the row appended to `memory/audit/writes.jsonl` (which is
what the owed-after-landing check on this item greps for), and the `path` in the
success result. `_is_autonomy_task_path` is the second line, so a phase reached
through another caller cannot reintroduce it. Pinned by
`tests/test_vault_write_schedule_guard.py::test_the_normalizer_hands_every_guard_one_spelling_of_a_path`
and the two spelling-parametrised nodes beside it.

**What the rail does not reach, stated rather than implied.** `memory_add` /
`memory_replace` / `memory_remove` are not lanes at all: that tool's `file` argument is
grammar-bound to `MEMORY.md|USER.md|topics/<slug>` (`app/memory_ceiling.py`,
`agent_mcp/session.py`), so it cannot name a task file. `Write`/`Edit`
(`agent_mcp/builtin_fs.py`) are the **fourth** surface — the heading above counts the
three that existed when #2362 rewrote this page — and they are **covered** as of
#2516: `_autonomy_schedule_refusal` sits beside `_knowledge_vocabulary_refusal`,
prices the same POST bytes under the same commit lock against `mut.pre_bytes`, imports
`policy.front_matter_map`, `policy.schedule_value_moves` and `policy.create_arms_a_task`
rather than restating them, and records one `denial_journal` row per refusal like its
neighbours. That row is the only trace this lane leaves: `memory/audit/writes.jsonl`
is `agent_mcp/vault.py`'s log and `builtin_fs.py` keeps no audit row of its own, so
before #2516 a task file moved through this door was visible only in the session
transcripts. What stays open is a Bash child, and it is **ACCEPTED-OPEN by ruling, not
owed on anything**: `agent_mcp/_path_sandbox.py` closes a route only by adding a
read-only bind per `PROTECTED_WRITE_ROOTS` entry, and `~/obsidian/autonomy/` can never
become one of those entries, because the sanctioned writers of these very files are
Bash tasks — #94 runs `--report ~/obsidian/autonomy/referential-integrity-latest.md`
and `cp … ~/obsidian/autonomy/referential-integrity/$(date -u +%F).md`, and its skill
text instructs it to write nothing under the vault except those two paths and to use
Bash, never `Write` or `Edit`, for both. A bind over the directory would refuse the
nightly ledger the directory exists to keep, which is what recording the half-open
lane means; it stands beside #2190's deletion asymmetry as the second deliberate
asymmetry rather than an oversight. The asymmetry above still stands with both of
them: a task file that leaves the live set is retired, not refused, and none of these
surfaces can delete one. The body rule #2589 landed (`64b501c3`) — refuse a task body
that orders a tool the built prompt never delivers — is open on this lane for that same
bind-mount reason and not for a second one: a Bash child authors a body with `cat >` and
`sed -i`, so there is no write-time rail for it to reach. What enforces it here instead
is the land-time probe: the environment it builds hands that probe its vault down
both routes a node can resolve one by — `LLOYD_VAULT_ROOT`
(`scripts/automod/vault_guards.py:851`) and the child's own home directory (`HOME`),
each naming the same directory — and the corpus the probe grades is
`tests/test_research_doc_claims.py::_task_files`, which is why a shell-authored body
naming an undelivered tool reddens the next round's base probe rather than the turn that
wrote it. Reopen this ruling on one observable: that sweep yields an offender with no
`guard="autonomy_body_rail"` denial row beside it — `agent_mcp/builtin_fs.py:573` and
`agent_mcp/vault.py:2104` write such a row on each closed lane — because an offender that
reached the corpus unrefused means the lane is producing bodies nobody refused, which is
not what accepting it claimed.

### The parser can never drop a task

On 2026-05-28 a bulk edit corrupted the `tags` field of 34 of 40 task files (an
inline list followed by orphan block-list items), `yaml.safe_load` raised, and
the scheduler silently skipped each one: no failure record, no alert. About 85%
of the fleet was dormant for six days before anyone noticed.

`_parse_task_file` uses the shared graduated-recovery parser
(`agent_mcp._shared.parse_frontmatter_text`): plain YAML → orphaned-tag repair →
regex extraction of a named field list. A task can come back degraded
(`_yaml_broken: True`) but it can never silently vanish, and the next
`yaml.dump` write normalizes the file on disk. That `fallback_fields` list is
the contract — a field missing from it is lost on a degraded file, which is why
`inner_voice` was added there and not only to the reader.

**The list is one constant, and all three readers import it** (#1014, closed
2026-09-13). `agent_mcp._shared.AUTONOMY_TASK_FIELDS` is passed as
`fallback_fields` by the scheduler, by `agent_mcp/autonomy.py::_parse_task_file`
and by `app/routers/autonomy.py::_autonomy_parse`. Before that each display
reader carried its own shorter list — the MCP reader's 13 names lacked
`preferred_hours`, `depends_on`, `model`, `stale_bypass_hours`, `inner_voice`,
`max_retries` and seven more, and the route parsed with no fallback list at all,
returning `None` for a YAML-broken file so the task was simply absent from the
board while the scheduler dispatched it. The reason one list matters more than a
tidy refactor: `_write_task_file` writes from what it read, so a degraded file
read through a short list came back **with those fields written away** — the
display path was a writer. The route now also flags a recovered file
`yaml_broken: True` and refuses it at the write endpoint: visible, not
rewritable in place.

Two things guard the same failure from outside:
`scripts/autonomy/validate_tasks.py` is a fail-loud linter (exit 1 unparseable,
exit 2 structural), and `workers/fleet_watchdog.py::_unparseable_task_files` runs
as an alert with the filenames — from the watchdog, not the source (#1682), and
every 30 min rather than once at boot, because the scan used to be one-shot per
process and a file corrupted *after* startup then stalled silently until the
next restart.

`_update_task_field` uses the same recovering parser rather than
`yaml.safe_load`, because it is called from the *failure* handler — the exact
moment a task most needs its status and `failure_count` recorded.

### Stuck, and recovered

A worker that dies mid-run leaves `status: in_progress` on disk, which gate 2
then holds forever. `recover_stuck_tasks` resets any `in_progress` task whose
`updated` is older than its own `timeout_seconds` (1800 default) back to
`up_next`, with an activity-log line. It runs at backend startup
(`start_autonomy_ticker`) and again at the top of every enqueue tick.

It **rewrites vault files**, so `autonomy.ticker_enabled: false` switches the
startup half off — an automod canary sets it as a second explicit layer behind
its own scratch `HOME`. That startup hook is all that remains of the ticker the
function is named after; scheduling is the pool's.

`run_task` holds the matching guard on the other side: it refuses to start a
second run of a task whose `in_progress` is still fresh and returns `skipped`,
which `/api/autonomy/run` turns into a 409. The manual and MCP entry points
bypass due-checks entirely, so this guard is the only thing between an
impatient human and two interleaved copies of #38.

## The source's two health gates, and the watchdog that holds the alarms

`workers/sources/scheduled_task.py` wraps the enqueue in gates that exist
because a wedged engine turns every due task into a ConnectError flood. **What
it no longer holds is the fleet's alarms** (#1682, 2026-09-27): the stall alarm,
the next_run alarm, the starving-queue clause, the operator-pause clause and the
unparseable-file scan were about 500 lines sitting on the body of
`enqueue_if_due`, the one call whose exception `pool.py` swallows — so
`enabled: false` on this source disarmed every alarm the fleet has for scheduled
work and said nothing about the disarmament. They now live in
`workers/fleet_watchdog.py`, run from `WorkerPool._watch_fleet` beside the poison
sweep and the service probe, on a seat that runs whether or not a worker slot is
free and outside the per-source `try`. The watchdog reads exactly one field from
this source's config block — `max_duration_seconds` — and never its `enabled`
key. Deliberately left in the source: the vLLM gate and `_note_vllm_outage`,
because #938's invariant is that an outage pauses dispatch and not the watching.
Beside them sits `workers/dispatch_watch.py` (#1681), which watches the source
itself through a `last_enqueue_ok` watermark the pool stamps only on a clean
return — the only signal that survives a source raising on every tick. Five steps have
joined the seat since #1682 moved those in, and its roster of record is now **nine**
(#3516, held to `tick()` by `tests/test_fleet_watchdog.py`), so the list above is
missing five: the lost-cycle ledger `_window_losses` (#2552), the one reader that can
see a `preferred_hours` occurrence close while the pool's claims were held, the
failure-throughput census `_census_failure_throughput` (#2890, extended by #2899,
#2956 and #3494), the only writer about worker-pool failure throughput — it reads the
newest COMPLETE UTC day's `failed` count against its calendar-adjacent predecessor and
posts on either of two legs over that one reading: a `_THROUGHPUT_RATIO` (10×,
denominator floored at 1) rise, or the absolute `_THROUGHPUT_FLOOR` (40). The floor is
#2899's repair for the ratio's own blind spot — the two worst days the store holds,
2026-09-29 at 187 failures and 2026-10-07 at 75, are both under 10× because the day
before each was already bad, so neither reached a note. Both legs share one per-day
watermark (`_THROUGHPUT_WM_KEY`), so a day that trips both reaches a person once; the
line classifies that day's failures off `runs.summary` with an `other` remainder, and
carries the host's boot instant (#2956) and a failure-cluster width (#3494) —
and three detectors that arrived after the November review: the engine-build check
`_check_engine_build` (#4137, its own 6 h cadence), the caller
`scripts/maintenance/engine_build_drift.py` never had — a true DRIFT sat at exit 1
for 32 days because nothing ran it — and the only seat here that reaches the
engine, `/version` only, placed last in the tick so a slow answer stays off the
stall alarms' path; the research-artifact watch `_check_research_artifacts` (#4273,
second arm #4971, 6 h), which alerts when `research_store.stats()` newly names a
missing artifact path or an unsnapshotted settle row; and the untracked-research-note
probe `_check_research_untracked` (#4865, its own 4 min cadence, NOT behind the 6 h
gate), which brackets the write-then-delete exposure measured at 2 min 50 s to
1 h 34 min and attributes notes `git log --diff-filter=D` can never see.

The two gates that stayed:

- **Before enqueuing at all**, a `/health` probe of the primary.
  Down, nothing is enqueued and no task is executed — but the tick is not
  abandoned there. The probe's verdict is taken first and acted on only after
  both stall alarms and the outage's own alert have run. Returning at the probe
  used to silence dispatch AND the watchdogs together, and left one deduped
  `logger.warning` line behind (#938): an outage stops work, it does not stop
  watching. An outage continuous past `_VLLM_DOWN_ALERT_SECONDS` (45 min) raises
  one alert of its own. It is **not** the only route that names the model server:
  `workers/service_probe.py` (#1359, #1683) co-watches the same port from the
  pool's loop and announces `LLM Primary is not serving: :8096 closed` once its
  grace elapses, and that grace is asserted strictly BELOW this threshold so the
  probe always speaks first (pinned in
  `tests/test_service_probe.py::test_the_primary_grace_always_precedes_the_dispatch_gate_alert`).
  The two do not measure one thing — the probe watches the PORT under supervisord,
  this gate watches `/health` — so neither can retire the other, and `_note_vllm_outage`
  reads its elapsed minutes off the probe's streak instead of counting its own
  ticks. `agent-services/guardian/policy.py` watches `lloyd-backend`, `lloyd-mcp`
  and `agent-tts`, never the `:8096` port, and the vault tasks that probe it are autonomy
  tasks dispatched through this gate, so they go down with it. Neither watcher
  writes a guardian ledger row for an engine outage, by ruling (#1683): the only
  route to one also rewrites `ALERT.md` last-writer-wins.
  Neither endpoint is the literal `:8096` any more (#1684): `_primary_health_target`
  derives it from the default model's `models.<name>.base_url` (then its
  `env.ANTHROPIC_BASE_URL`) and returns the config key alongside it, so an alert
  says which endpoint it probed and where that came from, and a port move stops
  the fleet on a true reading rather than on a stale literal.
- **Per task**, a probe of the engine that task actually runs on.
  `_model_health_url` resolves `model:` through `resolve_model_alias` and
  `_get_model_env`, falling back to the config-derived primary on every failure
  leg, so a dead secondary skips only its own tasks instead of turning each into
  a retry loop.
- **Inside `execute`**, up to 90 s (18 × 5 s) of polling for recovery before
  spending an attempt, because the enqueue-side gate cannot help items already
  in the queue when the engine wedges under them.

**A task failure is reported in-band, never raised.** Raising sends the item
back through the queue's retry path, so a single timeout became up to
`max_attempts` full re-runs — 3 × 600 s on #36 — before the scheduler's own
cooldown was ever consulted. By then `run_task` has already written the run
record, bumped `failure_count` and set the cooldown.

The **stall alarm** (`workers/fleet_watchdog.py::_grossly_overdue`) watches the
opposite failure, the 2026-05-28 silent stall:
a task that is due *right now*, overdue by more than 2.5× its interval, and has
**no queue row**. The queue-row exclusion is the whole point — a task sitting
behind a saturated pool is starved for capacity, not stalled, and flagging it
forever is what fired this alarm 100 times in six days. It needs 5 consecutive
ticks and re-alerts at most every 6 h. `_queue_starving` catches the mirror
case (dispatch fine, workers dead) from the age of the oldest claimable item.

A **second, quieter assertion** sits beside it
(`workers/fleet_watchdog.py::_next_run_stalled`, #421, 2026-09-12), keyed on each
task's own `next_run` rather than on due-ness: any task more than one whole
period past its `next_run`, **whatever its `status`** — it used to read
`status != "up_next"` as a skip, and that single line is why #68 sat ~50 cycles
past its own `next_run` with the alarm built for exactly that shape reporting zero
stalls, since an unattributed `up_next -> draft` flip is precisely how a task goes
dark (#1121). The status is now carried in the alert instead of filtering the
scan, and a deliberate park is declared by the file itself (`parked:` →
`autonomy.parked_declaration`) rather than inferred from the status it shares with
an accidental flip. Separate streak counter, 24 h cooldown, so neither alarm can
reset the other's. The bound is one shared predicate,
`autonomy.next_run_gap`, which `compute_health`'s `stalled` list also reads — the
alert and the report cannot call one board two things. It
exists because the three exclusions that make the first alarm survivable are
exactly the shapes that sat silent for 41 h on #51 and 60 h on #40 — a
dependent whose upstream's run was never recorded is *not due*, so the due-ness
alarm cannot see it. Each entry carries `hold_reason`, dispatch's own words, so
the alert says why it has not run rather than only that it has not.

Two shapes sit outside that period and are reported anyway — each a row the period
cannot measure, not a widening of it. #2342 admits the row whose file carries **no
`next_run` at all** and trusts its own run records. #2417 admits a row that *is*
past its `next_run` but by less than a period, and only when the upstream named in
its `depends_on` is `late_or_dead`: its newest run record is not a `success`, **or**
the upstream is itself past its own `next_run` by more than
`_NEXTRUN_UPSTREAM_GRACE_HOURS` (1 h, #2695 — `next_run` moves at *completion*, so an
upstream that launched on time and is still running carries a stamp behind it by
exactly the length of that run, and a `> 0` test printed a line every morning of the
nightly chain). An upstream ahead of its own stamp has never named a chain, and that
verdict is not part of #2950; what #2950 changed is the suppression **record** beside
the verdict, which now requires `0 < up_hours ≤ 1 h`, because "not late" is equally
true of an upstream whose completion pushed its stamp hours into the future — #98 →
#24 had put 3,556 lines reading `sits -167 min past its own next_run` into four days
of log. A dead upstream still opens the door at any lateness: the record leg carries
no grace. The line then names the chain — `blocked-by #38, which failed at
2026-10-08T05:04:09Z` — because a late dependent is the symptom and the upstream's
run record is the cause. That upstream read goes through
`autonomy.newest_run_record`, the status-agnostic twin of `newest_successful_run`,
which filters to `success` before it sorts and so hears a dead upstream as "no
records". Neither door touched the bound: a task with no `depends_on` still waits one
whole period, which is what keeps the false stalls #2342 retired from coming back.

Alerts and completion notices are sent through `app/discord_notify.py`, and on
this box an alert lands on today's daily note (`memory/<date>.md`), not on Discord.
Discord is unconfigured by decision rather than by accident: `config.yaml` ships
`discord.home_channel: null` and the bot token is empty, and
`tests/test_autonomy_failure_alert.py` reads that null off the disk and fails a
round that configures it, because whether Discord is ever set is Alan's edit. The
two calls behave differently when the transport is missing:

- **An alert falls back.** `discord_alert` logs its warning and hands the message
  to `_survive_the_dropped_alert`, which appends a "Scheduler alert not delivered"
  line to the daily note through `app.autonomy.append_daily_alert_line` (#1592).
- **A completion notice is dropped.** `_discord_notify_task_complete` returns
  without posting and has no fallback; a finished task's record is its run file.

The append has a read-back contract (#1736): a returned `True` means the line was
readable back from the note at the moment the call returned, not that the alarm
can no longer be lost — a later whole-file rewrite from an older snapshot still
removes it. The witness after the return is the ledger
`~/lloyd-data/alerts/daily-note-appends.jsonl`, one row per confirmed append
(#1799), and its reader is the `daily_note_appends` component of the system
health check (`~/obsidian/skills/system-health-check/system_health_check.py`),
which re-reads the last 48 h of rows and reports a line that is no longer in its
note.

This is the subsystem's own route and predates the guardian's fan-out:
`agent-services/guardian/notify.py` does not carry autonomy's alerts. Both stacks
do write `memory/<date>.md` — the guardian through its own
`agent-services/guardian/daily_note.py`, sharing the header rendering in
`app/daily_note.py` — so the daily note is the one surface where the two meet.

## Fleet health

`GET /api/autonomy/health?days=7` and the `autonomy_health` MCP tool read
**`workers.db`**, not the per-task run records, because the 309 pool-timeout
rows with a NULL `task_id` were unreachable from any per-task view by
construction — and `/api/autonomy/runs` requires a `task_id`. A task that timed
out on every single run was indistinguishable from a healthy one.

`autonomy.compute_health` is a pure function over those rows: per-task and
fleet failure rate, GPU-hours, wasted hours, timeouts, empty runs, `[SILENT]`
rate, `max_turns` runs, tool-error runs, consecutive failures — plus
`idle_tasks`, the tasks with a file and no runs in the window, which a
rows-only view cannot see at all.

It carries the #525 evidence bundle beside those numbers.
`EVIDENCE_PILOT_TASK_IDS = {24, 38, 39, 40, 42, 53, 56}` — the reflection chain plus the
Documentation Digester (joined 2026-10-09, #2482) plus the two writers #902 named and
left for a later ruling, #24 Data Pipeline and #56 Nightly Trajectory Extraction
(joined 2026-10-14, #2675), with #81 QMD Index Maintenance held out because what it would
claim is the qmd embedding index's own state and none of the four check kinds reads it —
a literal set rather than a config key because widening it should be a change someone
reads — get a claims block
appended to their prompt, binding checkable
assertions (`file_exists`, `count_eq`, `json_key`, `regex`) to paths on disk.
The pool verifies them when it writes the row, *after* the run, so nothing the
run did — including its own tool calls, which could have edited the file being
claimed — can affect the measurement of what it asserted. Refuted claims are
carried into the next run of that task by name, through the queue's watermarks
rather than the task file: the gap list is ledger state, and a human-edited
vault file is not somewhere a worker should be writing hourly. A run with no
bundle counts as `runs_without_bundle` and never as clean, because a metric
that reads its own missing input as zero is the failure mode this file has been
burned on three times. **The pilot is measuring now** (#945 landed in
`eafce636`): `scheduled-task.execute` used to return a hand-written result dict
with no `claims` key, so the bundle was dropped one hop before the verifier was
called and every `claims_checked: 0` in a report meant "never measured". The fix
is a presence copy — `if "claims" in result: out["claims"] = result["claims"]` —
so an absent key stays "no bundle" and an empty list stays a bundle with nothing
in it. Measured over the seven-day window on 2026-10-13 (unclamped: 238 runs,
`window_clamped_to_hours` null): `runs_with_bundle` 31, `claims_checked` 204,
201 verified and 3 refuted, and `evidence_unevaluable_reason` naming the 207 runs
that carried none. The counting rule still matters for exactly that reason: those
207 are not clean runs, they are unmeasured ones.

**A declared acceptance is graded, and decides nothing yet (#623).** A task may
carry an `acceptance:` block — `objective_checks` drawn only from
`scripts/autoresearch/judge.py`'s `CHECK_TYPES`, plus `rubric` names — and
`app/run_acceptance.py` grades every successful run against it with the judge's
deterministic layer, over two kinds of evidence that a check's own type picks
between: the `TOOL_BEHAVIOUR_CHECKS` members (`tool_called` and its six
siblings) are graded over the run's own dispatch record (`tool_trace_authoritative`,
hook-refused calls filed as denied) with no prose fallback, while `contains` and
`regex` are graded off the trace's `final_text` — the last assistant block that is
not a sign-off reached across only the todo and goal bookkeeping calls (#5003),
deliberately not the block the silent sentinel and the run record read (#1507) —
so such a pattern has to name
a token the task's own `SKILL.md` mandates, and a `graded_fail` resting only on
prose is a phrasing miss rather than a false completion. The
grade (`graded_pass` / `graded_fail` / `no_acceptance` / `acceptance_invalid` /
`not_measurable` / `grader_error`) rides on the run's `meta` as
`acceptance_grade`, so it is in the run record's front matter and in
`runs.meta_json`; `false_completion_rate` reads the share of `success` rows
graded `graded_fail`, per source or per task, `None` where nothing was graded.
The status stays the literal `success`, nothing is requeued, the rubric is
recorded as `rubric_ungraded` rather than scored (no model call), and
`grader: false` removes the key entirely. Gating on the grade waits on a
hand-labelled check of the grader.

## The fleet today

60 task files measured 2026-12-13: **54 `up_next` and six `draft`** — #68 Email
& Calendar Triage, parked on purpose by Alan on 2026-09-17 with a `parked:`
declaration in its own file and a standing ruling that nobody restore it or
re-file an item to re-enable it; #98, #102 and #117, each likewise carrying its
own `parked:` line (the #4104 hand-down rule has since been refuted — see that
item's closure); and #115 Witness naming weekly record and #116
constraint-conflict visibility arms, `draft` with **no** `parked:` declaration.
#115 is the #1121 shape again — armed (a stamped `next_run`, one recorded success
on 2026-12-05) in a dispatch-stopping status nobody declared a reason for, past
its own stamp — while #116 has never run, which #4104's closure distinguishes as
a never-triaged filing rather than an unexplained park. (#105, which held the
undeclared slot at the last review, was triaged to `up_next` on 2026-12-10.)
Nothing sits `in_progress` between runs,
which is the point of the recovery path rather than a normal state. **All 60 pin
`model: primary`** — the `secondary` pin and the undefined-alias task this
section used to list are both gone from the fleet — and **no task sets
`inner_voice: true`**, so the fleet is recorded and unobserved. Fifteen retired
tasks sit in `_archived/`, invisible to a non-recursive walk rather than merely
inactive, and on this date **none of them has a run row in the seven-day
window** (unclamped: `window_clamped_to_hours` null, 285 runs, 4.2% fail rate,
30.1 GPU-h); `compute_health` would report such a row as `task: null` and never as a
ghost, `idle_tasks` names seven live files with no run in window (the six drafts
plus #84), and `stalled` names three of them (#68, #98, #102).

The nightly chain is **#38 → #42 → #39 → #40 → #47**, and two of the ids this
document used to give were wrong: Knowledge Analysis is **#42**, never "#39a",
and Dream Consolidation depends on #40, runs weekly, at `medium`.

This section used to be a hand-maintained inventory of 19 tasks, and by
2026-09-11 it was four months stale in the way such a table always goes stale —
it still listed #25 Memory Capture, #29 Self-Improvement Loop and #45/#46
Trajectory Extraction and Mining, all since retired to `_archived/` and
superseded by #56/#57/#58/#83, and #33/#34 Groundskeeper Loop and Research and
#41 Email+Calendar Monitor, which are gone from the fleet altogether (#68
Email & Calendar Triage covers the old #41's ground). The *schedule* is not
reproduced here again: `GET /api/autonomy/tasks` is the current one, the
Autonomy tab renders it with each row's `blocked` reason, and
`python scripts/autonomy/validate_tasks.py` is the structural check.

What each job is **for**, on the other hand, does not change on a nightly
clock, and that is [[autonomy-jobs]] — one entry per task, grouped by the chain
it belongs to, including the orderings no single file reveals: the nightly
reflection chain, trace2skill, and the knowledge-graph chain below.

## Config

`autonomy:` in config.yaml now carries four scalar keys plus the `monitor:`
sub-block #5029 landed with, and of the keys this block recognises three are read
— `ticker_enabled` is live in the code
(`CONFIG.get("autonomy").get("ticker_enabled", True)`) but is **not written in
config.yaml at all**, present only in the automod canary's generated config:

| key | status |
|---|---|
| `inner_voice: false` | **live** — the fleet default for the observer; a task's own `inner_voice:` beats it |
| `monitor:` | **live** — monitor mode's block (`app/autonomy_monitor.py`): `enabled: true` the fleet-wide switch, `timeout_seconds: 60` per task (capped by `max_timeout_seconds: 300`), `max_bytes: 262144` the stdout/body bound, plus the diff and output display caps |
| `ticker_enabled` | **live** — default true; `false` skips the startup stuck-task recovery (the automod canary sets it) |
| `task_dir: ~/obsidian/autonomy` | dead — no reader reads the key. Each one derives `vault_root() / "autonomy"` (`app/autonomy.py:82`, `app/routers/autonomy.py:37`, `agent_mcp/autonomy.py:59`), so since the runtime-state rule what relocates the fleet is `$LLOYD_VAULT_ROOT`, not this key. `scripts/memory/conversation_relations.py` carried a fourth derivation of it until #4105 asked the router for the enumeration instead |
| `tick_interval: 60` | dead — the real cadence is `workers.sources.scheduled-task.interval_seconds`, which is also 60 |
| `enabled: true` | dead — nothing reads it; the live switch is the source's own `enabled` |

The dead three are worth naming rather than deleting: `task_dir` in particular
reads like the way to relocate the fleet, and editing it would change nothing at
all — the relocation lever that does work is the environment variable, and it
moves the whole vault with it, not just this directory.

## Knowledge-Graph Chain

Ordered because each step's input is the previous step's output. #24 produces
entities and `mentions` edges; #48 settles canonical names; #74 types the
edges; #60 measures the result; #82 measures whether retrieval improved.

| ID | Name | Freq | Depends | Applies? | Role |
|----|------|------|---------|----------|------|
| #24 | Data Pipeline | 6x/day | -- | yes | Extract facts from the `sources.paths` corpus; emit `mentions` edges with source_doc + evidence |
| #51 | Conversation Relation Linking | daily | #56 | yes | Co-access pairs from trajectories -> edges **typed by the Stage-2 classifier**, `co_accessed` only as the unclassified fallback for a pair nothing classified (#420, 2026-09-12); provenance INFERRED |
| #48 | Entity Resolution Sweep | daily | #24 | **CASE/PUNCT only** | Cluster near-duplicates, run the semantic gate, print the plan and #67's proposals — then apply the two mechanical shape tiers itself (`--apply --tiers CASE,PUNCT`, Alan's ruling on #990, 2026-09-16). A SUFFIX merge is still a human action |
| #67 | Semantic Entity Resolution | weekly | -- | **no** | LLM-judge the pairs string rules cannot; write `semantic-proposals-latest.jsonl` for #48's review list |
| #74 | KG Mention Classifier | daily | #48 | yes | Re-type `mentions` into typed relations via `edges.retype`, one transaction |
| #60 | Knowledge Health Report | daily | -- | no | God/thin/orphan entities, contamination, provenance. **Exits 2 and alerts** on store-unreadable, below-baseline, contamination, or duplicate fact IDs |
| #82 | Nightly Retrieval Eval | daily | #81 | no | 20-query eval with production's recall defaults; records the trend. Follows #81 QMD Index Maintenance on a 36 h `stale_bypass_hours` so a measured recall drop cannot be an un-refreshed index |

#51, #74 and **#48's two mechanical tiers** write to the edge store, and since
2026-09-16 this chain is no longer read-only: #48 ends its scheduled run with
`--apply --tiers CASE,PUNCT`, on Alan's ruling on #990 — a case or punctuation
variant of one name is a mechanical merge, and coverage decayed for weeks while
that apply waited on a person. What bounds it is not a human but the shape of the
apply: the degraded-graph refusal, the high-value exclusion, one store
transaction, and an apply report that journals each dir outcome so a kill in the
gap between the transaction and the fact-file half is finished by
`--resume <that report>`. SUFFIX pairs still never apply on schedule — a suffix is
a claim about meaning, and it needs the semantic gate's unanimous verdict *and* a
person. #67 proposes into `semantic-proposals-latest.jsonl` and stops (its own
`--apply` was retired 2026-09-04); #60 and #82 only measure. The
2026-08-22 wipe and the 2026-09-03 151-merge incident were both unattended applies
of exactly the kind #48 now performs under a narrower definition — which is the
reason the tiers are named on the command line rather than inferred.

**One store.** Edges, aliases, the entity registry and the fact index live in
`_pipeline/vault-derived/kg.sqlite`, behind `app.kg_store`. Nothing else opens
it. See `architecture/knowledge-graph.md`.

## Review log

- **2026-09-13 — `current`.** Every mechanism described here still runs: the
  five gates and their order, the two-list dispatch (`dependency_resolution_set`
  + `_all_runnable_tasks`, #870), the failure ladder and its two kinds, both
  timeout margins, the deadline anchor, the four joined records, the graduated
  parser. What had moved is the snapshots: 30 `up_next` + 1 `in_progress` is now
  31 `up_next` + 1 `draft`; the pool-timeout residue is 309 rows / 96.9 GPU-h and
  closed on 2026-09-03, not 237 / 73.6 and ongoing; the enforced-window count is
  14 (thirteen `preferred_hours` plus #84 via its `scheduled_at` hour), not 13;
  and `max_retries: 3` is on thirty of thirty-one files, with #84 at 2 and #83
  carrying none. Two statements were aspirational in the bad sense and are now
  marked: the #525 evidence pilot has verified **nothing** — 0 bundles and 0
  `claims_checked` across 808 runs — because `scheduled-task.execute` returns a
  result dict with no `claims` key for `pool.py` to read (#945, umbrella #966);
  and `[SILENT]`'s 42% fleet rate is two high-frequency tasks, not a behaviour.
  Added the second stall alarm (`_next_run_stalled`, #421) beside the due-ness
  one, and one sentence naming what the display readers do with a degraded task
  (#1014).

- **2026-10-13 — `stale`.** Every gate, predicate and constant still stands; what
  had moved is ownership and the snapshots. #1682 took the stall alarms, the
  starving-queue clause and the unparseable-file scan out of
  `workers/sources/scheduled_task.py` into `workers/fleet_watchdog.py` (the scan
  is now every 30 min, not one-shot at boot), so a section written as "the source
  and its alarm" became a section about two modules. #1014 landed and unified the
  three `fallback_fields` lists into one imported constant, so the paragraph
  describing two shorter display lists described a closed bug. #945 landed, so the
  evidence pilot is no longer measuring nothing (7-day window, unclamped: 31
  bundles, 204 claims, 3 refuted). #1121 widened `_next_run_stalled` to every
  status, #1085 added the infra ceiling as a gate, #2552 added the one-shot
  out-of-window catch-up, and #990 made #48 an unattended applier of CASE/PUNCT —
  which refutes this document's "nothing in this chain moves fact files
  unattended" outright. The residue numbers rotted too: the 309 NULL-`task_id`
  rows are pruned (the store spans 2026-09-22 onward), no archived task has a run
  row in the current window, and the fleet is 39 files (38 `up_next`, #68 parked),
  all on `primary`, 21 with an enforced window, 15 retired in `_archived/`. Filed:
  #2640 (the `max_retries` default disagreement between scheduler and board) and
  #2641 (sibling `architecture/knowledge-graph.md` still states "applies are
  attended" as an incident rule).

- **2026-11-12 — `stale`.** Every gate, predicate, constant and seam still stands —
  the five gates and their order, `dependency_resolution_set`, `_POOL_TIMEOUT_MARGIN`
  30 against `_common.POOL_TIMEOUT_MARGIN_SECONDS` 60, `BUDGET_WARN_FRACTIONS`
  0.70/0.90, `_INFRA_CEILING` 5, `_INFRA_EMPTY_MAX_SECONDS` 15, the four silent-failure
  shapes, the seven-key `SCHEDULE_STATE_FIELDS`, all six `/api/autonomy/*` routes and
  the eight `autonomy_*` tools. What had moved: the retry ladder is derived from the
  task's own period since #1086, so "`600 × 2^(n-1)`, capped at `max(interval, 6 h)`"
  described the pre-#1086 code and the fallback branch only; the #2417 door's stamp leg
  has carried a 1 h grace since #2695 and its suppression record has carried both edges
  of that grace since #2950, neither of which the sentence about that door said;
  #51's and #57's `stale_bypass_hours` are 6 h, not the 12 h the chain table carried,
  and #82 → #81 and #98 → #24 had never been added to it; `task_dir`'s readers derive
  `vault_root() / "autonomy"` now, so the dead key's stated reason was a retired
  literal. The snapshots all moved: 53 task files (49 `up_next`, 4 `draft`, one of
  them — #105 — undeclared as a park), 51 carrying `agent_id:`, 35 with an enforced
  window, six files with no `max_retries:`. Re-pointed six drifted `file:line`
  citations, named the two steps missing from the watchdog paragraph —
  `_window_losses` (#2552) and `_census_failure_throughput` (#2890, #2899, #2956,
  #3494) — with the seat's six-step roster of record (#3516), added the eighth reader
  of the task directory —
  `scripts/memory/conversation_relations.py`, which gates on nothing and parses the
  front matter itself — and deleted a duplicated `## Review log` heading stranded
  mid-list. Filed: #4102 (a code comment naming five key-less task files where six
  exist), #4104 (#105's missing `parked:` declaration), #4105
  (`conversation_relations.py`'s private task-file parse, whose fallback is the #420
  pin). #4103, filed in the same pass — `execute`'s second default of 1800 for
  `max_duration_seconds`, half the configured 3600 and a third number from the pool's
  own 900 — is closed: the cap has one reader now, and *Two timeouts, and the thirty
  seconds between them* above carries what replaced it.

- **2026-12-13 — `stale`.** The scheduler mechanics all re-verified against the
  tree — the gate order, `dependency_resolution_set` and its three watchdog
  callers, every constant (`_INFRA_CEILING` 5, `_INFRA_EMPTY_MAX_SECONDS` 15,
  the period-derived ladder, `_POOL_TIMEOUT_MARGIN` 30), the chain table's
  depends/bypass pairs, the eight MCP tools, the run-record shape and the
  monitor section. What had moved: the nightly chain's windows were re-timed
  (the doc's `#57 open 23:00 / #56 open 01:00` example is now `[3,4,5,6,7,8]`
  and `[1,2]`) so the window-freshness
  example was re-pointed to the current hours; `stale_bypass_hours` has two
  semantics the doc did not carry — #4254's unpaused-age measure and #4299's
  chain-held hold — now named in the bypass paragraph; the watchdog seat grew
  from six to nine with `_check_engine_build` (#4137), `_check_research_artifacts`
  (#4273/#4971) and `_check_research_untracked` (#4865); the fleet snapshot moved
  to 60 files (54 `up_next`, six `draft`, two of the drafts — #115 and #116 —
  undeclared parks, #105 triaged back to `up_next`), the config block grew the
  `monitor:` sub-block, and the seven-day health figures were re-measured
  (285 runs, 4.2%, 30.1 GPU-h, unclamped). Filed: #5160 (#115's armed,
  past-`next_run`, undeclared `draft`).
