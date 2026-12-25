---
segment: architecture
tags: [architecture, lloyd, workers]
type: reference
status: implemented
date: 2026-12-25
---

# The worker pool and the unified work queue

Everything Lloyd does without being asked runs through here. Scheduled
autonomy tasks, research jobs, session mining, the backlog triage that judges
his own code and the round that then changes it are all one queue drained by
a small number of workers.

This replaced three separate loops — a time-based autonomy scheduler, a
vault-change pipeline and a standalone autoresearch runner — and the reason to
keep them merged is that they compete for the same GPU. Three schedulers with
three ideas about what is busy is how you get a research job and a nightly
extraction on the same 24 GB card.

---

## 1. Shape

```
 config.yaml workers.sources.*
        │
        ▼
 SCHEDULER  ── enqueue_if_due(queue, cfg) ──►  QUEUE (sqlite, WAL)
 (1 task,                                        │
  60s tick)                                      │ claim_next(worker_id, quota, held)
                                                 ▼
                                        WORKERS  (N asyncio tasks)
                                                 │
                                                 ├─ execute(item) ──► run record
                                                 └─ mark_completed / mark_failed
```

Two loops, both inside the **backend** process (`server.py`):

- **The scheduler** wakes every 60 s, and for each enabled source whose
  `interval_seconds` has elapsed calls `enqueue_if_due`. It is the only thing
  that creates work. The same tick carries **five** deterministic seats that
  must not wait for a free slot, every one of them awaited before
  `_scheduler_pass` and outside the `try` around it, so a source raising in the
  pass cannot silence them: the poison sweep (`_maybe_sweep_poisoned`,
  `workers/maintenance.py`), the mitigation-drill seat (`_maybe_mitigation_drill`,
  `maintenance.maybe_run_mitigation_drill`, #2333, on its own hourly interval —
  §7), the service probe (`_probe_services`, `workers/service_probe.py`, #1359),
  which announces a supervised infra program whose declared port stays closed
  past its grace while supervisord still reports it up — the crash loop that
  reads RUNNING — the dispatch watch (`_watch_dispatch`,
  `workers/dispatch_watch.py`, #1681), and the fleet watchdog (`_watch_fleet`,
  `workers/fleet_watchdog.py`, #1682), whose stall and unparseable-file alarms
  were moved here precisely because they had lived inside
  `scheduled_task.enqueue_if_due`, which the pass skips outright for a source
  config says is disabled: an alarm that its own silencing cannot report.
  The sentence this one replaces said "two" for a month. `WorkerPool`'s own
  `_scheduler_loop` is the list, and `tests/test_workers_doc_claims.py` now pins
  the two together in both directions: a seat awaited there and not named here,
  or named here and no longer awaited, fails the suite.
- **The workers** — `workers.slots` of them — claim one item at a time and
  await its source's `execute`.

`workers.db` lives in the data root (`~/lloyd-data/workers.db`, outside the
code tree, [[data-home]]) and is opened in WAL mode, because the **MCP aggregator is a
second process** that writes to it: the effect ledger writes `tool_effects`
rows from inside a tool call, `autoresearch_status` reads the queue, and the
authority gate reads its grants. A process outside the backend never runs
`start_worker_pool`, so the singleton is never initialised there and a bare
`get_queue()` raises — which is how the `autoresearch_round` tool (retired
2026-09-23) answered "work queue not available" for most of its life, with not
one row in `workers.db` carrying the `targets` payload it sent. Callers outside
the backend ask `configured_db_path()` instead of inventing a path.

---

## 2. The queue

Three tables are this file's own. `queue` is the work, `runs` is the history,
`watermarks` is whatever a source needs to remember between ticks.

Five more share the database, and each is here because *this* file owns it:
`authority_grants` and `grant_dispatch` (#534) are declared in `queue.py`'s
`GRANT_DDL` and read by `app/harness/policy.py` rather than redeclared there —
two definitions of a table whose NOT-NULL `expires_at` is the whole safety
property is how one of them stops being true; `action_outcomes` (#4048) is in
`GRANT_DDL` beside them, one row per graded automod-ledger event with a NOT-NULL
`outcome` and `evidence_ref`, read by the (disarmed by default) action-class arm
inside the same `check_grants` (`app/harness/action_outcomes.py`); `pause_journal` (#2615) is in the
same `_SCHEMA`, one row per take and per lift of the durable pool hold with its
`holder_kind`, its `actor` and the `hold_id` of the take it lifts, which is the
history §7's overwritten-in-place `watermarks` pair cannot carry; `hold_journal`
(#3713) is in that `_SCHEMA` too, one row per engage and per release of the three
CLAIM GATES — the round hold, the KV gate, the primary hold — with the `held_sources`
each decision covered and the `hold_id` of the engage a release closes, which is the
record that lets a reader say days later that a lane's wait was a gate holding it
rather than a pool failing to claim (a gate's log lines are not that record:
`server.err` rotates at 10 MB and spanned 41 minutes on 2026-11-02, the day a round
hold had `owed-check` waiting 8 h 53 m); and
`tool_effects` (#544) is created by `agent_mcp/_tool_effects.py` against
`configured_db_path()`. One more shares the file without being *owned* here:
`egress_events` (#628), created by `agent_mcp/egress.py`, the egress guard's
record of every destination it saw. So `.tables` shows ten (`queue`, `runs`,
`watermarks`, `authority_grants`, `grant_dispatch`, `action_outcomes`, `pause_journal`,
`hold_journal`, `tool_effects`, `egress_events`), and only the first three are the work the pool
runs: `pause_journal` and `hold_journal` are the pool's own state
rather than a unit of work — and what bounds each differs, because `pause_journal`'s
horizon is enforced by the groundskeeper's sweep (`PAUSE_JOURNAL_MAX_AGE_DAYS`) while
`hold_journal`'s is enforced by its own writer (`HOLD_JOURNAL_MAX_AGE_DAYS`, applied
by `WorkQueue.hold_journal_append` on every row), so the groundskeeper's store list
names `pause_journal` and does not need to name `hold_journal`. How many stores that
list holds is read off the sweep's own report and is not restated here: the count this
sentence carried at the last review of this page stopped being true within the month
without any reader noticing, which is #3288's rule applied to this page's own prose.

An item walks one path:

```
queued ──claim──► claimed ──► running ──┬─ ok ──────────► completed
   ▲                                    │
   └────── requeue + not_before ────────┴─ fail ─┬─► queued  (attempts < max)
                                                 └─► poisoned (attempts ≥ max)
```

### Claiming

Ordered by **effective** priority — the stored `priority` minus a credit for how
long the row has been waiting — then `priority ASC, enqueued_at ASC`. **A lower
priority number runs sooner**, which is still worth saying out loud because it has
been read backwards once already: `autocode` sat at 80, behind research jobs at 70
that arrive every few minutes, and the first unattended round had no path to a slot.
It is at 40 now.

Waiting now buys urgency, because the plain order could not make it stop happening.
`AGING_PERIOD_HOURS`, `AGING_POINTS_PER_PERIOD` and `AGING_FLOOR_PRIORITY` in
`workers/queue.py` are 6 h, 15 points and 10: a row earns 15 points (lower, so
sooner) per six full hours queued, never below effective 10, computed inside the
`ORDER BY` and never written back — `enqueue`'s number is what the `priority` column
keeps, so the depth panel and every source's `DEFAULT_PRIORITY` still mean what they
say. Below six hours the order is exactly the old one. The reason is #2496: on
2026-10-10 thirty-one claimable rows sat at `attempts=0`, the oldest
23 h 37 m, every one of them at 65-80, while the pool claimed seven rows in twenty
minutes — all of them from the fresh 30 and 55 bands. A continuous stream of cheap
work at a lower number meant the head of the queue was never reached, and the loops
that settle owed clauses and distill transcripts were displaced indefinitely rather
than merely late. The curve is owed-check's to re-rule once real traffic has been
measured against it.

`max_inflight` per source is applied **in the SQL**, by excluding saturated
sources from the query. It used to select fifty rows and skip over-quota ones
in Python, which is a different thing entirely once a saturated source has
more than fifty items queued: they fill the window, the claimable row behind
them is never seen, and the pool reads the queue as empty and sleeps. A few
saturated sources sharing the handful of slots on this box makes that an
ordinary Tuesday.

### The KV budget gate

A source that declares `LONG_LIVED = True` — `autocode`, `autotriage`,
`deep-research`, `arch-review`, `owed-check`, `fitness`, `watch` — is not claimed while the primary's KV usage
is above `workers.kv_gate.max_kv_usage` (0.60); every other source claims as
before. The flag in `workers/sources/<name>.py` is the truth and this list is
a copy of it: `tests/test_kv_gate_docs.py` fails when a source flips the flag
without this sentence, the `kv_gate` comment in `config.yaml` or `vllm.md`
§6.3 being updated (#1341 — `arch-review` had been gated for a week while
both enumerations named three).
Held sources join the same `NOT IN` as the saturated ones, for the same
reason, and a held item keeps its place and its attempt.

The KV gate is one of **three** holds applied there. **`round_hold`**
(`workers.round_hold`, #1101's `exempt_bound`) keeps everything off its
exempt list unclaimed while an automod round is in flight, and since #2152 it
takes a covered exempt source back while the bound reads pressure: with no
`workers.round_hold.exempt_bound` key in config the value in force is
`workers.pool.DEFAULT_ROUND_HOLD_EXEMPT_BOUND` — `scheduled-task` above a 0.60
KV median — and `exempt_bound: {}` disarms it.
`architecture/automod.md` owns its semantics. **`primary_hold`** probes
whether the primary engine is answering *at all* and holds the sources it
names (default `autocode`) while it is not — the backend coming back before
the 95 GiB table is resident used to spend items' attempt budgets on
connection errors (#1430). Its kill switch is deliberately absent from
tracked config (a gate the loop must not be able to disarm); "The primary
reachability hold" below is the long form (#1465). All three report beside
`pool.kv_gate` in `/api/workers/status`, and `WorkerPool._claim_holds` is
the one call site that unions them into the claim query's `NOT IN`.
**`data_trip_hold`** is the fourth gate, armed by default since #4359. The class in
force since #4383 is `workers.data_trip_hold.deleter_tasks` in `config.yaml`, which
REPLACES rather than extends the code's `DEFAULT_DATA_TRIP_DELETER_TASKS`, so a reader
who learns the class from the constant reads the wrong list — and because the key
replaces, dropping `79` from it disarms the gate for the one sweep it was built for,
which is #1101's lesson that absence must not read as off. It is the only gate that is
not about the engine: while the guardian's `data-tripped.json` stands it holds *task ids*, not
sources, because the retention sweep dispatches under `scheduled-task` — the name of
every autonomy task — so a source hold for one bulk deleter would freeze the whole
scheduled lane (2026-11-19: a pause release started that sweep 331.8 ms later and it
deleted from the root the guardian had refused to snapshot). Hence `claim_next`'s
second list, `exclude_tasks`, applied in the same SQL: `held_tasks` never joins
`held_source_names()`, so a reader of the source union alone sees it as absent. It
holds the claim, never the release, and writes no journal row — `_data_trip_hold_held`.

It exists because of what the 09-09 stall turned out to be
(`vllm.md`): long-lived agent loops evicting each
other's prefixes. Each iteration re-submits a 100-200k context; between
iterations that prefix sits only in the engine's free pool, and three or
four long residents on the old 398k pool meant one of them came back cold on
most iterations. Short-lived jobs never came back to miss — seven youtube
digests at 81.5% KV ran clean. So the gate decides *who* starts, not how
many, and the classification is a static module attribute a reviewer can
read rather than a runtime guess at context size.

It reads `app/engine_pressure.py`'s background samples, never the engine,
so a claim does not wait on HTTP, and it judges their **median over the last
minute** (`kv_gate.window_seconds`), not the newest one. Measured on the FP8
build: a cold 200k prefill drives the gauge from 0.20 to 0.96 over its 21 s
and it drops to 0.50 the moment the prompt is in — a prompt being built
references ~2.5x its resident footprint — so a last-sample gate would hold
every long-lived job for the length of every prefill. No reading — sampler
off, engine down, a sample older than 30 s — means open. State is `pool.kv_gate` in
`/api/workers/status` and a row on the dashboard's worker panel, and each
transition logs one line.

### The primary reachability hold

The KV gate asks how the engine is *doing* and the round hold asks whether a
round is already in flight; while the primary is still loading, both are
silent. `primary_hold` (`workers/pool.py::_primary_hold_held`, #1430) asks
whether it is answering **at all**. It exists because of 2026-09-23 19:35: the
stack restarted, the backend came back before the primary had its 95.37 GiB
host-RAM n-gram table resident, and the pool claimed three autocode rounds in
65 seconds that each died with `All connection attempts failed` — each booked
as an attempt on its item (#1220 and #654 went to draft inside two minutes;
#1151 the same way on 09-18). vLLM does not open its port until the model is
resident, so "not answering `/health`" means "a turn started now cannot run",
not "slow". **It protects the attempt ledger, not the engine**: an item that
is never claimed keeps its attempt.

- **What it holds.** `LONG_LIVED` sources ∩ `sources` (default
  `[autocode]`, `DEFAULT_PRIMARY_HOLD_SOURCES`), and only while the last probe
  said *not answering*. Everything else claims as before.
- **The probe.** `primary_engine_answering` GETs the primary's own `/health`
  (`promote.PRIMARY_HEALTH`). HTTP 200 is answering; any other status, a
  refused connection **or a timeout** is not — a timeout holds the round
  rather than spending anything, so a low `probe_timeout_s` costs a late
  round, never a lost attempt. The one case that fails **open** is being
  unable to ask at all (the probe import fails or raises): a broken probe must
  not become a stalled pool, the same rule the KV gate states for a missing
  reading. An engine that answers 200 and then drops every stream is a
  different failure, bounded by the ledger's `INFRA_RETRY_CAP`.
- **Cached, off the loop.** Claims come every second or two, so the verdict
  is cached for `probe_seconds` (10) and refreshed through
  `asyncio.to_thread`; a claim never waits on HTTP. A probe already in flight
  is not joined — the previous answer stands — and the cache age is stamped
  from the *answer*, so a slow `/health` is not re-asked by every idle slot.
  `probe_timeout_s` is 2. It logs only on engage and release.
- **The kill switch is deliberately untracked.** `workers.primary_hold`
  (`enabled`, `sources`, `probe_seconds`, `probe_timeout_s`) is read over the
  code defaults only when a person puts it in `config.yaml`, and it is absent
  from the checked-in file on purpose: the gate that protects an item's
  attempt budget from this loop's own claims must not be something the loop
  can edit to disarm it. Do not "fix" its absence by adding the block; adding
  it is a human path. `tests/test_round_hold.py` pins the defaults and the
  no-block case.
- **State** is `pool.primary_hold` in `/api/workers/status`: `engaged`,
  `engaged_since`, `engagements`, `held_sources`, `answering` (None until the
  first claim asks) and `last_detail`, the probe's own words.

### What a claim binds

Two contextvars and a collector are set around the claimed job, and the pair
of scopes is the part worth keeping straight because they answer opposite
questions about the same run.

- **`grant_scope_for(item)`** — *whose authority is this turn borrowing.* An
  autonomy task is `autonomy-task:<id>`, everything else `worker:<source>`,
  because that is the difference between a human granting `email_send` to the
  nightly mail job and granting it to whatever runs on that source next.
- **`effect_scope_for(item)`** — *which run's effects must not happen twice.*
  `item:<source>:<id>`, the queue item, because that is the unit a retry
  re-runs: `run_id` is minted per attempt, so keying on it would let attempt 2
  fire a fresh effect, which is the bug. Deliberately **not** the grant scope —
  `autonomy-task:39` is stable across every run that task will ever have,
  which is right for a permission and would suppress a legitimate second
  effect forever.
- **`current_run_sessions`** — the transcripts the job created, collected by
  the pool rather than returned by each source. §7.

Both scopes are contextvars bound in the pool's own task, so they do **not**
survive the loopback POST a session-backed source makes; they travel in the
request body instead (§4).

### Dedup

`dedup_key` coalesces: enqueuing a key that already exists in
`queued|claimed|running` is dropped. **Completion releases the key**, because
most sources want to run it again later — `scheduled-task` dedups on
`scheduled-task:<id>` and has to run that task on its next interval.

A source that wants *once ever* must keep its own record. `session-distill`
does, with `done:<file>` watermark rows, and section 5 explains why it had to
learn that the expensive way.

### Failure

Two kinds, and the difference is the most useful thing in this file:

- **Raised** — infrastructure. The item is requeued with an exponential
  backoff (30 s, 60 s, 120 s, … capped at 10 min) and poisoned after
  `max_attempts`. The backoff exists so a wedged vLLM does not turn every item
  into a tight failure loop.
- **Returned** as `{"status": "failed", ...}` — the *job* failed, and re-running
  it will not help. It is recorded and the row is completed. Raising instead
  is what made one timed-out autonomy task re-run three times at 600 s each
  before the scheduler's own cooldown was ever consulted.

### Recovery

`pool.start()` returns **every** `claimed|running` row to `queued` — not just
the ones matching its current slot names. Worker ids are positional
(`worker-0` … `worker-{slots-1}`), so filtering by them stranded anything a
higher-numbered slot held the moment `workers.slots` was lowered. Those rows
stay `running` forever, and since `claim_next` counts `claimed|running`
toward the quota, a source with `max_inflight: 1` was then switched off
permanently and silently.

### The poisoned pile

(Moved from CLAUDE.md on 2026-09-25.) An item that fails
`workers.max_attempts` times lands in state `poisoned`, and nothing in the pool
ever looks at a poisoned row again. That is right for a queue and wrong for a
fleet: the pile is the only place a systemic failure shows up, and an unbounded
pile of untriaged rows reads the same as a healthy one. `workers/maintenance.py`
sweeps it on `workers.maintenance.interval_seconds` (default 900s), plus once at
pool boot. Each poisoned row is classified from its error string:

| Class | Examples | Outcome |
|---|---|---|
| transient | `TimeoutError`, dropped connection, 503 | **revived** — one more claim, after a delay |
| structural | `unknown source`, `KeyError`, bad payload | **quarantined** — terminal, needs a human |

An error matching neither is treated as structural. Retrying an unclassified
error spends GPU-hours on a guess; quarantining it costs a line in a report.

Two things veto a revive, both about the item in front of the sweep, for the
reason task #76's activity log already records — *"a weekly reset that does not
fix the cause just re-poisons"*: the item's `max_revives` budget is spent
(tracked in the row's own `triage_json`, so it survives a re-poisoning); or an
equivalent item is already open, because `mark_failed` NULLs `dedup_key` on
poison and a revive therefore cannot coalesce against what the source
re-enqueued.

The `(source, signature)` tally — poisonings across sweeps, kept in
`watermarks`, pruned after `tally_retention_days` — **escalates but does not
veto** (#1295). It counts how often a cause fired, which says nothing about the
row being triaged, and one fleet-wide event stamps the same error string on
every row it catches: on 2026-09-20, 13 self-mod landings restarted the backend
between 00:35Z and 05:57Z, three `bench-mine` claims died inside two of those
windows, and the shared tally quarantined all three with `class: transient`
printed beside a reason denying transience. A recurring signature still produces
one `escalations` entry per sweep — `logger.error`, the report's `## Escalations`
section, `runs.meta_json` — which is the only surface that says a source is
churning once its items are being revived instead of quarantined.

Three design choices that are load-bearing:

- **It runs from the pool's scheduler loop, not as a work source.** A source
  that repairs the queue has to be claimed by a free worker slot, and slots
  hold jobs for up to an hour — it would be starved exactly when the queue is
  backed up. The scheduler loop is a separate asyncio task on a 60s tick.
- **It is deterministic — no model call.** Autonomy task #76 (Queue Health
  Check) is the model-driven analyst on top, and its own log argues for a floor
  underneath it: it timed out at 600s on three of its last six runs, because
  reaching a model needs the primary engine, a free worker slot and a healthy
  queue — the three things in doubt when items are poisoning.
- **`quarantined` is a distinct state, not a flag on `poisoned`.** The
  dashboard's `poisoned_total` is an alarm; one that also counts every row
  already triaged stops being an alarm. Quarantined rows show as `+Nq` beside
  it.

A sweep that changed nothing records only its timestamp — at a 15-minute
cadence, a run row per tick would be 96 "nothing poisoned" rows a day burying
the handful that mean something. A sweep that acted writes
`autonomy-runs/queue-maintenance/sweep_<ts>.md` and a `runs` row, and logs
ERROR per escalation.

---

## 3. What a source is

A module in `workers/sources/` with:

```python
NAME: str
DEFAULT_PRIORITY: int
async def enqueue_if_due(queue, src_cfg) -> None | str
async def execute(item) -> dict
```

registered in `workers/sources/__init__.py`.

The scheduler calls `enqueue_if_due` once `interval_seconds` have passed
since the source's `last_enqueue_check`, then stamps it. A source that looked
and could not act *yet* returns `DECLINED` (`workers.sources`); with
`retry_seconds` in its config the stamp is back-dated so it is due again that
much sooner (`WorkerPool._scheduler_pass`). Anything else — `None`,
`ENQUEUED` — advances the full interval. autocode is the one user: a poll
that finds a promotion under observation — or whose enqueue coalesced against
the previous round's row, still `running` through its finalizer — retries in
60 s instead of 900, and its board housekeeping keeps the 900 s clock on its
own `last_housekeeping` watermark (`architecture/automod.md` §4.5d, §3.2d).

A source that sets `REPOLL_ON_COMPLETE = True` is also made due the moment one
of its runs ends: the worker loop's `finally` back-dates its
`last_enqueue_check` to the epoch (`WorkerPool._repoll_on_complete`), so the
next scheduler pass — at most 60 s later — asks it again. autocode sets it;
without it the next round was queued up to a full interval after the last one
ended. A failed write costs the early look, never the run's record.

### The result contract

`execute` returns a dict. `pool.normalize_result` is the authority:

| key | meaning |
|---|---|
| `status` | `success` \| `failed` \| `skipped`. Absent means success. |
| `summary` | one line, ≤500 chars — this is what a human reads later |
| `artifact_path` | what it produced |
| `response` | full output, ≤50k |
| `task_id` | for the per-task views |
| `meta` | structured detail (stop reason, flags) |
| `claims` | `{claim, check}` pairs to verify against disk — see below |

**`skipped` is not a failure and not a success**: the source looked and there
was nothing to do. That distinction is not cosmetic. `automod-regression`
signalled "I could not measure anything" by returning `{"skipped": reason}` —
a key where a status belongs — so all 22 of its runs were recorded as
successes with an empty summary. For a detector whose entire premise is *a
missing noise floor means cannot evaluate, never no regression*, that is the
one failure it cannot afford, and it was invisible in the runs table and on
the dashboard alike. `normalize_result` now reads a bare `skipped` key as a
status, and logs any result with neither summary nor artifact.

### Evidence, when a source offers any

`summary` is what the model *said*. `claims` (#525) is what was checked.
A source may end its run with `{claim, check}` pairs; the pool re-runs each
check against the filesystem at the moment the ledger row is written — off the
loop, because a check reads files — and stores the graded bundle in
`runs.claims_json`. `workers/evidence.py` is stdlib-only and never LLM-judged,
because a claim graded by a model is the narration this replaces, one layer up.
Two rules carry it:

- **A claim that cannot be evaluated is `insufficient`, not `verified`.** A
  gate that reads its own missing input as a pass is a failure mode this tree
  has recorded three separate times. A bundle with nothing in it reports a gap
  and a rate of `None`, never a clean zero.
- **Presence of the key is the scope switch.** A source that emits no `claims`
  gets no bundle at all and is counted as `runs_without_bundle` rather than
  scored as a clean check. An *empty list* is different and deliberate: the
  source is in the pilot and its model asserted nothing, which is a gap.

Whatever failed to verify is carried into the next run of that same task, as a
`gaps:<task_id>` watermark — a gap that lives only in the prose of the last run
is a gap nobody reads — and an empty list is written on a clean run so a
resolved gap stops being re-litigated. Still a pilot, and no longer a small
one: its scope is `app/autonomy.py`'s `EVIDENCE_PILOT_TASK_IDS`, seven task ids
since #2675 widened it from three, every one of them a nightly
`scheduled-task` fire. There is no config key for it, so the scope is readable
in the code and in the store and nowhere else.

**No denominator is stated on this page, and that is deliberate.** The
paragraph this one replaces named a bundled-row count and one week's claim
tallies as prose; its predecessor stated that count as three and stood for six
weeks after it stopped being true. A count in prose is a claim nobody re-runs
(#3288). Read it off a route instead: `GET /api/workers/health` puts
`runs_with_bundle`, `runs_without_bundle`, `claims_checked`,
`claims_verified`, `claims_refuted` and `claims_insufficient` in every source's
`health` object, beside `total`, over the request's `days` window — which is the
sentence "this source's verified rate rests on N bundled runs" said without
leaving the workers surface. `GET /api/autonomy/health` publishes the same six
per task and in its `fleet` block. Both come from one decoder
(`app/autonomy.py`'s `_row_claims` and `_claim_status`), so the two routes can
only disagree if one of them stops calling it, and a source whose
`runs_with_bundle` reads zero is outside the pilot: its tallies are then zero
because nothing was checked, which is the unknown-not-zero rule above stated as
a shape. This route publishes no claim rate, deliberately — the rate with the
unevaluable rule on it, `refuted_or_insufficient_rate`, stays the autonomy
route's, where a window whose runs mostly carry no bundle yields no rate at all.

### Event-loop discipline

**Everything here runs on the backend's one event loop** — the loop that
serves every HTTP request and streams every chat turn. A source that blocks it
does not slow the pool down, it stops Lloyd answering.

So: no `subprocess.run`, no `urlopen`, no unbounded file walk directly inside
`execute` or `enqueue_if_due`. Put the body in a plain function and hand it to
`asyncio.to_thread`. `automod_regression.execute` broke this with two
900-second eval arms and a `git worktree add` between them; the 109-second run
in its history is 109 seconds during which the backend answered nothing. It is
the shape of the fix that is worth copying: `execute` is now three lines that
`await asyncio.to_thread(_execute_blocking)`, and the whole comparison lives in
the sync function — async only at the edge, so there is no seam inside it where
a later edit can reintroduce a blocking call on the loop.
`test_workers_pool.py::test_no_source_blocks_the_event_loop_in_execute` greps
for it, and the queue's own writes are hopped onto threads for the same
reason.

---

## 4. Two ways to run a turn, and how to choose

| | `run_prompt_on_primary` | `run_prompt_in_session` |
|---|---|---|
| calls | `run_query` directly | `POST /api/message/stream` |
| session | yes, `platform: worker` | yes, `platform: worker` |
| transcript | recorded by `app/run_recorder.py` | persisted by the chat path |
| Inner Voice | never | per source, `workers.sources.<name>.inner_voice` |
| #534 grant gate | its own `HookRegistry` | installed by the endpoint, keyed on the session's platform |
| change ledger | yes — a `turn_id` is minted per run | yes |
| used by | research and mining | anything judging or changing Lloyd's code |

Until 2026-09-10 the left column read *none* and *discarded*: once a
`gap-fill` or `session-distill` run's text had been collected, what it did
existed nowhere. Both paths are **recorded** now, and the difference between
them is **observation** — which is the axis worth choosing on.
`app/routers/messages.py` is still the only turn path that attaches the
observer, so work a human must be able to audit as it happens goes through it
rather than having the observer wiring copied into a second place.
`automod_start` no longer asks for Inner Voice (2026-09-24, IV plan R5).
Since 2026-09-12 a worker or autonomy session already passed — the
observer's measured effect on rounds was negative (#874) — so the rule
refused only a round driven from a chat, and every turn is now recorded and
runs the deterministic turn guards. `automod.require_inner_voice: true`
restores the refusal for chat turns.
`architecture/background-runs.md` is the long version of both axes.

Both scopes §2 binds have to cross a process seam to reach the right column.
`run_prompt_on_primary` is in the pool's own task and reads the contextvars
directly; `run_prompt_in_session` posts to the backend, which handles the
request in a different task, so `grant_scope` and `effect_scope` ride in the
request body and the endpoint honours them only for a non-user platform. The
endpoint arms the grant gate on the session's platform regardless, so a caller
that omits the scope is still gated — what the scope buys is the *right* one.
Skipping that hop is not a degraded gate, it is the wrong bill: the effect
ledger ran with 25 items and 0 rows for its first sixteen hours because every
session-backed source read an empty contextvar.

There is a third in-process shape, `run_prompt_with_run_state` (#529): the same
model, priority and tool policy — all three turn builders go through
`_worker_run_options`, and a test asserts none of them constructs its own
`RunOptions` — but each step carries a schema-validated state object instead of
one transcript that only ever grows. It writes its own record
(`run_dir/state-trace.ndjson`) rather than a conversation, and **nothing in
production calls it yet**, so it is not a third column above.

### An empty turn is a failed turn

`run_prompt_on_primary` returns a `TurnResult`, not a string. It used to
return the concatenated text and nothing else, and a turn that ends at
`max_turns`, or on a tool call, or against a wedged engine produces no text —
indistinguishable from a short answer once the stop reason has been thrown
away.

What that cost: **225 of the 498 notes then staged under `pending-research/`
had the body `(no response)`** — that staging tree did not survive the
2026-09-22 deletion of `~/lloyd` (§8); 29 notes are staged now and none is
empty. The source responsible, `domain-research`, wrote the empty
note, ticked its topic off in the queue file so it could never be retried, and
returned success. It has since been retired for that whole class of reason.
Nothing anywhere said a research job had failed. Sources now check
`turn.ok` and write nothing when it is false.

### The turn's budget must sit under the pool's

The pool wraps `execute` in `asyncio.wait_for(…, max_duration_seconds)`.
Whoever's timer fires first decides what happens next, and if it is the
pool's, it cancels the *HTTP request* — while the chat path is explicitly
built to keep running when its client disconnects. The turn is then orphaned:
the pool records a failure and backs off, and for `autotriage` the retry
re-selects the same item, because no verdict was ever written. A second
90-iteration triage, racing the first one that never stopped.

So `run_prompt_in_session` defaults its own wall-clock bound to
`turn_timeout_for(source)` — the source's `max_duration_seconds` minus
`POOL_TIMEOUT_MARGIN_SECONDS` (60 s) — and on expiry it **cancels the turn in
the backend** before raising `TurnTimeout`. Same shape as
`autonomy.run_task`'s cap against the same pool timer, with a wider margin
because this path has to make an HTTP call on its way out.

Note that `httpx`'s timeout is per-read, not total: handing it the budget
bounds nothing on a stream that keeps producing.

---

## 5. The sources

One row each below; [[workers-jobs]] is one section each — what wakes a source,
what it reads, what it writes, and the measured state of it.

| source | enabled | prio | what it does | turn path |
|---|---|---|---|---|
| `scheduled-task` | enabled | 10–70 | runs `~/obsidian/autonomy/*.md` via `autonomy.run_task` | its own, recorded; IV per task |
| `errand` | enabled | 25 | one run of one of Alan's durable errands, in that errand's own session (`app/errands.py`, [[assistant]] "Errands") | session (reused per errand), IV on |
| `autotriage` | enabled | 55 | triages one backlog item, or consolidates one cluster | session, IV on (since 2026-09-25) |
| `autocode` | enabled | 40 | one gated automod round per confirmed item | session, IV on (since 2026-09-25) |
| `backlog-cluster` | enabled | 65 | nightly clustering of the open board for the above | none (numpy, off-loop) |
| `arch-review` | enabled | 62 | one `architecture/` doc or one functional group: check it against the tree, edit it, file the rest | session, IV off |
| `board-steward` | enabled | 68 | one board pass: proposed moves and the next item for `autocode`, recorded beside the state machine's | session (primary), IV off |
| `owed-check` | enabled | 72 | one item's `owed` list settled: evidence, a recheck date, a ruling, a follow-up item, a reopen or a close (`architecture/automod.md` §3.2k) | session (primary), IV off |
| `automod-regression` | enabled | 70 | paired A/B eval after a promotion | none (subprocess on a thread) |
| `frontend-probe-canary` | enabled | 80 | once a day, `python -m scripts.automod.frontend_probe_canary --seeds 16` (the whole must-detect table, `SEEDS`, raised from 12 on #2130; [[workers-jobs]] already states 16) against the default state dir; a run that did not measure or measured below the bar is recorded failed, and the measured fields ride the run's `meta` (#1981) | none (subprocess) |
| `fitness` | enabled | 85 | **armed in `config.yaml` since 2026-11-23** (`229337f6`, once every bench's noise floor read `ok`; the code default stays disabled and `file_items` is still false until ~8 nightly rows per bench exist). Once a night inside `window_start_hour`..`window_end_hour` (01–04 local) and no more often than `min_interval_seconds` (72000), `python -m scripts.automod.fitness run --once --pool-job`: the behaviour benches of `eval/fitness/manifest.yaml`, one at a time behind `regression.lock`, rows appended to `app.paths.FITNESS_SERIES` (`fitness.jsonl` in the data root's eval directory) ([[testing]] "Behaviour benches") | none (subprocess), KV-gated |
| `autoresearch` | enabled | 60 | one prompt-optimisation round | its own |
| `deep-research` | enabled | 70 | one registry topic, through the deep-dive-research skill | session, IV off |
| `youtube-digest` | enabled | 45 | one tracked-channel video: transcript → vault note → Lloyd eval → backlog draft | session, IV off |
| `watch` | enabled | 50 | one due topic watch Alan asked for: search and read, then Python keeps only new, URL-grounded items, appends the vault note and delivers (`app/watches.py`) | session, IV on |
| `session-distill` | enabled | 70 | mines finished chats for gaps and patterns | direct |
| `bench-mine` | enabled | 80 | new bench tasks from failed autonomy runs, and from baseline losses when the ledger has any it can read | direct |
| `failure-ledger` | disabled | 75 | sweeps the automod promotions ledger into the failure-issue ledger and sends one investigation a day after the strongest family — registered so a claimed row runs instead of being poisoned (#2079), and on a timer from its `workers.sources` block landing on 2026-10-06 (#2309) until `config.yaml` disabled it on 2026-12-06 (#4931) | direct |
| `cost-investigate` | enabled | 92 | writes the one record for a run that spent over 1.5x its own source's window P90 in tokens, naming where the tokens went and one candidate (`app/cost_outlier.py`) | direct, no model turn; armed by the pool at completion, never on a timer |

Priorities are each module's `DEFAULT_PRIORITY` unless config sets an explicit
`priority`: `errand` (25), `youtube-digest` (45, so a digest beats
low/background autonomy work for a slot while an autocode round still goes
first), `arch-review` (62, also its module default — set explicitly because
doc maintenance must sit below the digest and above the night's clustering),
`board-steward` (68), `owed-check` (72), and `cost-investigate` (92).
`scheduled-task` is a range because it maps each task's own frontmatter through
`_PRIORITY_MAP` — critical/high/medium/low/background to 10/20/30/50/70 — which
is why it can both preempt everything and sit behind everything in the same tick.
`autoresearch` was `enabled: false` from 2026-09-08 to 2026-09-16: it had
promoted generated prompt variants straight over the live `lloyd/SOUL.md`
with no gate, test, review or revert. It is **re-armed since 2026-09-16**
(Alan pre-approved 09-13 once #506 and #876 closed) behind the conditions
that were the reason for the stop: `promote()` refuses a variant that
breaks the prompt-surface invariants and commits through
`automod_vault_land`, and `autoresearch.promotion` sets the bench bar. It
runs every 4 h, exempt from the round hold — the share of the primary it
may take beside a live round, at most 30 min in 4 h. config.yaml carries
the full history.

`autotriage` takes a **cluster** before it takes a single item — one turn
closing several duplicates is finite work where the single pool is not — which
is what `backlog-cluster` exists to prepare. `architecture/automod.md` is the
long version of both.

The IV column is `workers.sources.<name>.inner_voice`, read through
`_common.source_inner_voice` (fallback **`False`** since #1015: an unkeyed
source now reads as unobserved, because `board-steward` arrived unkeyed on
2026-09-12 and inherited the old `True` — watched on the primary every
900 s nobody had chosen). **Since 2026-09-12 ("cut 1 of
senses-not-supervision") every session-backed source sets the key false**:
observer injects were measurably harmful on unattended turns (#874 —
abandoned at iteration 38 with 44 minutes left on an invented premise,
sixteen false repetition fires in a day), and the stall-rescue, budget and
context-pressure anchors now do deterministically what the observer used to
attempt. Observation stays on for chat, where a human reads it and its
value was measured there. **Since 2026-09-25 `autocode` and `autotriage` are
back on** (config.yaml sets `inner_voice: true` on both), on Alan's rule to fix
the harms inside Inner Voice rather than switch it off: a PLATFORM/round note in
every worker review and a rail that rewrites any "deliver the report" inject
([[inner-voice]] § "Workers"). The override file wins over config.yaml for this
key. `errand` and `watch` are later exceptions (`inner_voice: true` since 2026-12-09); the other session sources stay off. A `scheduled-task` run is watched when its task
file says `inner_voice: true`, which beats the fleet default
`autonomy.inner_voice` (off).

**It is meaningful only on a session row, and `/api/workers/health` reports it
tri-state to say so**: `null` means the source does not set the key, which for
a direct-path source is not "off, and you could turn it on" — nothing there can
be observed at all, because the observer is wired in `app/routers/messages.py`
and nowhere else. Reporting a flat `false` there would invite a knob that reads
as broken the one time somebody uses it. The promise *was* being broken, and
#1464 closed it (`fbbca754`): `config.yaml` had long since stopped setting
`inner_voice` on `backlog-cluster` — #1015 removed the key and a comment marks
the omission deliberate — but the UI-written override file re-added
`inner_voice: false` for it, which rendered the one source that *cannot* be
observed as one that had been switched off. The merge now refuses to
*introduce* the key on a source whose tracked block has none
(`app/config.py::_merge_tool_overrides`, pinned by
`test_an_override_may_not_introduce_inner_voice_on_an_unobservable_source`),
logs why, and `save_tool_overrides()` rebuilding from the merged `CONFIG` drops
the stale key from the file on the next write. Measured 2026-10-25:
`data/tool_overrides.yaml` names five sources and `backlog-cluster` is not one
of them, and `/api/workers/health` renders `inner_voice: null` for all nine
sources with no turn to observe.

**`deep-research` owns its own retries, and that is not a preference.** The
pool records an in-band `{"status": "failed"}` and then calls `mark_completed`
on the item regardless — only a *raised* exception reaches `mark_failed` and
the queue's backoff. So a source that returns `failed` and expects to be tried
again is simply not. That source puts the topic back in its own registry with
a `not_before`, and its `interval_seconds` is the retry cadence.
`architecture/research-pipeline.md` is the long version, including why the
markdown checklist it replaced could not hold an outcome.

**`youtube-digest`: the script fetches, a session judges.** [[workers-jobs]] §5
is its long version; what follows was CLAUDE.md's and is not stated there.
Two channels are tracked for new agent and model techniques — AI Engineer
(`@aiDotEngineer`) and Discover AI (`@code4AI`). Each new video becomes a vault
note under `knowledge/youtube/<Channel>/` **and** an answer to one question:
does it hold anything that would improve Lloyd? When it does, a draft backlog
item is filed, tagged `youtube-eval` and `<channel-key>`.
`scripts/youtube_channel_monitor.py` keeps `seen.json` per channel under
`~/.local/share/<channel>/` and writes the transcript, metadata and link
enrichment into a bundle with `--fetch`; `workers/sources/youtube_digest.py`
runs one real session per video through `run_prompt_in_session`. Before
2026-09-08 autonomy task #75 did all of it inside the script with a direct POST
to the model and thinking off — nothing of it was a transcript anyone could
read, which is why it moved (Alan's rule: unattended judging runs as a visible
session). Task #75 is paused; the old name `ai-engineer-monitor.py` is a shim
onto `--channel ai-engineer`, and the script path (`--process-one`) still works
as an operator fallback. A paper a video cites is read in a session of its
own and gets a note under `knowledge/papers/` ([[workers-jobs]] §5).

- **The eval rule is Alan's**: open source may be proposed for direct
  adoption, a commercial product never is (only the aspects worth recreating
  locally are named), and a paper becomes a bounded experiment.
  `eval/lloyd_profile.md` is the rubric's picture of Lloyd — keep it current
  when the stack changes, or the eval will propose what already exists.
- **Disk decides**, and the verdict is stored on the `seen.json` row and
  projected into `~/obsidian/projects/lloyd/channel-eval/<channel>.md` after
  every run.
- **Tracked from a date means a floor.** `--since-days N` registers the window
  and records the oldest video in it as `floor_video_id`; the new-video walk
  stops there. Without it a channel is crawled back through its whole history
  one video at a time, which is what happened to AI Engineer (628 notes).
  `--since-days N --requeue` also puts completed videos in the window back
  through the session so they get the eval.
- **Transcripts are wrapped at 100 columns**, because the Read tool pages by
  line and a 40-minute talk arrives as one 60 kB line.
- **The toolbox** denies `Bash`, `Edit`, `Task`, the automod tools and every
  queue writer; `Read`, `Write` and `backlog_write_task` stay because they are
  the job, and vault writes outside `knowledge/`, `backlog/` and the report
  directory are reported.
- Inner Voice is **off** for this source (`inner_voice: false` in config.yaml).
  CLAUDE.md said "Inner Voice on" until 2026-09-25; that predated the
  2026-09-12 cut and was stale.

`scheduled-task` carries the most traffic by far, and two of its behaviours
are load-bearing. It gates on the health of **the model each task pins**, not
just the primary, so a dead secondary does not turn its tasks into a
ConnectError flood. And it passes the pool's cap into `run_task` so the task's
own timer always wins — when the two were equal the pool cancelled the handler
before it could write anything, which is where 237 runs and 73.6 GPU-hours of
NULL `task_id` came from.

### session-distill selects four ways, and each one is scar tissue

A session is distilled **once**, **after it goes quiet**, **not while a turn is
running in it**, and **only if it is a user session**.

- *Once.* Selection keyed on an `mtime > last_mtime` watermark, and a
  session's mtime advances with every message. An active chat therefore
  crossed the watermark again on the very next tick, forever: **one chat was
  distilled 44 times, another 22, and the worst eight account for 138 runs.**
  The dedup key could not help, because completion releases it by design.
  Per-session `done:` markers replace the moving cursor — and they fix its
  mirror image too, where a session skipped for being busy was left stranded
  below the advanced watermark and never looked at again.
- *Quiet.* A chat still being typed into is not a transcript to learn from:
  `_QUIET_SECONDS` is 30 minutes since the file's last write.
- *No turn running.* `is_session_active` is a second, cheaper gate than the
  clock, and it is not redundant with it — a turn that has been thinking for
  forty minutes has a file older than the quiet window and a conversation that
  is not finished.
- *A user session.* `platform: worker` and `platform: autonomy` sessions are
  this system talking to itself; 12 of Lloyd's own triage transcripts had been
  mined back in as observations about the user before this gate existed.
  `sessions_io.NON_USER_PLATFORMS` is the one definition of that.

---

## 5.1 Structured verdicts

`autotriage`'s verdict was parsed out of `VERDICT:` / `SURFACE:` lines by
regex. That works until a turn words it slightly differently, and then a
`confirmed` is recorded as `unverifiable` and an item is retired for a
formatting reason.

`run_prompt_in_session(..., final_schema=...)` asks the harness for one extra
completion after the turn ends, restating its conclusion under a JSON schema
(`app/harness/finalizer.py`). It returns `structured` and `structured_error`
beside `text` and `stop_reason`.

- `scripts/automod/backlog.TRIAGE_VERDICT_SCHEMA` is built from
  `VERDICTS`/`SURFACES`, not restated — one list, or a new verdict lands in the
  grammar and not the validator. It carries no `maxLength`: that is enforced by
  the guided decoder, so the model would stop mid-sentence at the limit rather
  than write something shorter. The clamps stay in `parse_verdict`.
- **The regex stays and the `VERDICT:` block stays in the prompt.** The
  finalizer is *skipped* whenever the turn did not end of its own accord —
  forcing a verdict out of a `max_turns` turn recreates exactly the failure
  `INCOMPLETE` was added to fix — and it can also fail. A verdict pipeline with
  no fallback turns a transient engine error into a lost triage.
- The ledger event carries `verdict_source` (`structured` | `regex` | `none`)
  and `structured_error`, because a finalizer that quietly stopped working
  otherwise looks exactly like one that is working. Watch the fallback rate,
  not the feature flag.
- The router honours a schema only for a session whose platform is in
  `sessions_io.NON_USER_PLATFORMS`. A chat turn that quietly ran a second
  completion under a grammar would be paying tokens for something nobody reads.
- No kill switch: `workers.sources.autotriage.structured_verdict` was
  retired on 2026-09-24, and every triage turn asks for the object.

`deep-research` and `youtube-digest` take the same path since #710: each
module's `RESULT_SCHEMA` is built from the tuples its `parse_result` validates
against, `parse_verdict(text, structured)` prefers the object and falls back to
the `RESULT:` block (which stays in both prompts), the run's `meta` carries
`verdict_source` and `structured_error`, and each has its own
`structured_verdict` kill switch carried in the payload (default on, no config
key). One behaviour moved with it: once the finalizer has run on a
youtube-digest turn, "a clean stop with text" no longer counts as a turn that
ran over a pre-existing note — it needs a verdict with a known `RESULT`, since
the finalizer only runs on a clean stop and the old fallback would pass every
such turn. Follow-up, not done: a schema for `autocode.parse_spawned_line`.

## 6. Configuration

`workers.slots` is the one number a reader is most likely to find stale in a
doc like this one. The authoritative value lives only in `config.yaml`; it is
**floored** by `tests/test_loop_depth.py` at `rounds + triages + 1` — `slots >= rounds
+ triages + 1`, read off the two sources' own `max_inflight`, not an equality: with
`autocode` and `autotriage` both at `max_inflight: 2` the floor is 5 and this box sits
at 6, so the extra slot is spare capacity rather than a debt. The rule is the number of
autocode rounds plus the number of autotriage turns, plus one slot so a
scheduled task is never queued behind them. The copy in the block below is a
sample of the shape, not the live number — `tests/test_doc_worker_slots_parity.py`
fails if it ever contradicts `config.yaml`.

```yaml
workers:
  db_path: ~/lloyd-data/workers.db
  enabled: true
  slots: 6                      # concurrent workers — see the note above; truth is config.yaml
  max_attempts: 3               # before an item is poisoned
  kv_gate:                      # §2, "The KV budget gate"
    enabled: true
    max_kv_usage: 0.60          # hold LONG_LIVED sources above this
    window_seconds: 60          # the median window, not the last sample
  sources:
    <name>:
      enabled: true
      interval_seconds: 1800    # how often enqueue_if_due is called
      max_inflight: 1           # concurrent items from this source
      max_duration_seconds: 3600  # the pool's wait_for cap; unreadable ⇒ the one
                                  # fallback of 900 (`_DEFAULT_MAX_DURATION_SECONDS`),
                                  # named on the run row — #4103
      priority: 55              # optional; defaults to the source's own
      inner_voice: true         # session-backed sources only; see §4
```

Anything past those keys is the source's own: `autotriage` reads
`group_min_items` and `spawn_cap`, `deep-research` a `daily_max`,
`backlog-cluster` a `min_age_seconds`. The pool never looks at them — it
forwards `src_cfg` to `enqueue_if_due`, and most sources copy what they need
into the queue payload so a queued item runs under the config that was live
when it was enqueued.

`get_sources_config()` re-reads `CONFIG` on every call, so a toggle takes
effect without a restart.

**`workers.enabled` is UI-mutable and therefore does not live only in
config.yaml.** `POST /api/workers/enable` writes it to
`~/lloyd-data/data/tool_overrides.yaml`, which is untracked and merged over
config.yaml at boot (it moved out of the code tree with the rest of the
runtime data on 2026-09-22, after a pytest fixture teardown deleted
`~/lloyd` outright — commit `6426668b`). It used to `yaml.dump(CONFIG)` over `config.yaml` itself, and all three
consequences were serious: `CONFIG` is the *loaded* config, so the dump would
have written `${LIVEKIT_API_SECRET}` out expanded into a tracked file; it
flattened the comments out of a file that is mostly comments; and it left the
tree dirty, which `gate.py` and `promote.py` both refuse — so one click
silently stopped the self-modification loop. That is the same defect the Tools
page was moved off config.yaml to avoid, and this endpoint had kept it only
because nothing in the frontend calls it yet.

**`workers.sources.<name>.inner_voice` is UI-mutable the same way.** The
override merge honours that one key per source and nothing else: an override
may not add a source, enable one, or change its budget. A disagreement with
config.yaml is logged, like the other overridden keys, because a fresh clone
boots into whatever the tracked file says.

---

## 7. Operating it

```bash
curl -s localhost:8080/api/workers/status | jq       # pool + depth by source
curl -s localhost:8080/api/workers/health | jq       # per-source outcomes + recent runs
curl -s 'localhost:8080/api/workers/runs?limit=20' | jq
curl -s 'localhost:8080/api/background/sessions?limit=20' | jq   # the transcripts
curl -sX POST localhost:8080/api/workers/pause -d '{"paused":true}'
sqlite3 ~/lloyd-data/workers.db \
  "SELECT source,state,COUNT(*) FROM queue GROUP BY source,state;"
```

**Pause and drain before restarting the backend.** The pool lives in that
process, so a restart kills whatever is in flight — and if a worker turn dies
mid-flight during an automod landing, the connection errors it logs on the way
down land inside the guardian's observation window and get blamed on the
promotion. That is the 2026-09-06 20:14 false-positive rollback exactly. The
promoter now drains the pool itself, and `run_prompt_on_primary` refuses to
start a turn while a landing is draining.

**A person's pause survives a restart; a landing's does not.** Until
2026-09-22 the pause lived only in the backend process, so every restart came
back running, and three times that day the pool claimed 3-6 jobs (4 of them
autocode rounds) before a re-pause could land. Now `WorkerPool.pause` has two
owners. An **operator** pause (the default: the route, Mission Control, the
guardian's vault trip) is written to `workers.db` (`watermarks`, source `_pool`)
and read back when the pool is built, so a restarted pool claims nothing. An
**automod** pause (`{"owner": "automod"}`, sent only by
`promote.set_pool_paused`) stays in memory, because the promoter leaves its pause
for the landing's own restart to clear; persisted, every landing would leave
the pool paused for good. An automod resume lifts only its own pause, and an
operator resume lifts both. `status().paused_by` says which is holding.
`vaultwatch.py clear` does not resume the pool; it prints the command.

**A pause stops claims, not runs.** `_worker_loop` reads the flag before
`claim_next` and nowhere else, so a job already in `source.execute` runs to its
end. That is the design the landing depends on — pause, then wait for what is
in flight — not a gap; the stop for a run in flight is its turn's
`cancel_event` (`POST /api/sessions/{id}/cancel`, the Inner Voice cancel).
`scripts/mitigation_drill.py` (#703) fires both at a synthetic run, offline and
in-process, and classifies each by what it measured: `session_cancel` as
`in-flight` with seconds-to-stop, `pool_pause` as `dispatch-only`, and a
control stubbed to a no-op as `no-op`, which exits non-zero. It refuses while
`round_hold` is engaged.

**A reading is not a firing.** The drill's readings land in
`paths.MITIGATION_DRILL_STATE` and `/api/workers/status` publishes them per
surface, so the count there is what "has this control been drilled five times"
gets answered from — and on 2026-10-08 that answer was `n: 20` for a file whose
twenty readings were all stamped inside ten seconds, written by one process
looping while exactly two seat spawns were logged (#2431). Two things close
that. Each reading carries the writing process's `pid`, and the CLI stamps the
command line it was run under (`invocation`), so a seat firing and an ad-hoc
caller of `run()` are told apart off the bytes rather than off `server.err`; and
`mitigation_state.read()` publishes `spaced_firings` beside `n` — how many
firings the stored readings could have come from at `SPACING_GAP_S` apart, which
is 1 for that burst and rises only as readings land further apart. `n` stays the
readings, because that is what was measured. And the seat logs the ending of
every firing it can see: a reaped child's exit code with what the state file
says beside it, and a WARNING naming the stamp when the only evidence of a spawn
is a `last_drill_at` its own process did not write — a handle dies with the
process that spawned it, so a restart used to cost an hour of the series with no
line anywhere.

**One drill, machine-wide.** The 2026-10-08 reading named the wrong cause, and #2551
found it: those twenty processes were drills spawning drills. `drill_pool_pause` starts
a real `WorkerPool` to measure the pause, `start()` runs the maintenance seat on that
pool's scratch queue, and the scratch queue has no `last_drill_at` — so the hourly gate
passes on the first tick and the drill is handed a copy of itself, with no bound on the
chain. Four things close it. `mitigation_state.drill_process()` marks the running
drill's own process, and the seat declines with `skipped: inside-a-drill` while
`drill_recursion_blocked()` says the process asking is one — before the watermark, so a
drill cannot spend the series' next firing on itself. `mitigation_state.drill_slot()` is
the flock that lets exactly one drill record at a time, an `app.atomic_io.commit_lock`
named off the state file so a candidate venv and the live backend contend for the same
slot; a second drill takes none of it and comes back `declined` having recorded nothing,
which is also why the slot is taken after the round-hold wait and never across it. Each
reading carries `ppid` beside `pid`, and `read()` publishes `distinct_pids` beside `n`
and `spaced_firings`: 20 readings from 20 pids inside a minute is a chain, the same 20
over 20 hours is the series, and spacing cannot tell those two apart.
`scripts/mitigation_drill.py::_exit_now` is the
last, because a descendant holding the inherited stdout kept a piped caller waiting on a
report that had already arrived.

The dashboard reads the pool through `app/routers/dashboard.py::_workers`,
off the loop via `asyncio.to_thread`; `completed` is excluded from the "open"
counts because it dominates the depth table.

**A run row names its transcripts.** `meta.session_ids` lists every session
the claimed job created. The pool collects them itself
(`sessions_io.current_run_sessions`, bound around the job like
`current_scope`), not by asking the source to return them, and writes them on
the timeout and exception branches too — a timed-out run is the one most
worth opening. Mission Control's **Background** tab is where both are read:
runs grouped by producer, and a Sources view over `/api/workers/health`.
That endpoint exists because `/api/workers/status` reports what a source is
*allowed* to do and how much is queued, and nothing joined a source to its
outcomes. Its `fail_rate` is `null` over zero runs rather than 0.0.

**`/health` lists every source the config names, plus every source the
window's rollup or queue depth has seen** — a row with `configured: false`
is the one to look at. What such a row *is* has changed: the 2026-09-22
deletion of `~/lloyd` reset both tables (§8) and the retention sweep prunes
`runs` past 30 days, so the retirements and renamings earlier drafts of
this file enumerated there (`domain-research`, `backlog-selfmod`,
`selfmod-regression`, `autoimplement`, `backlog-implement` — see MEMORY.md's
naming history) no longer appear in any window it can ask for. The
unconfigured row an operator is likely to find at all is `queue-maintenance`:
the poison sweep's own ledger identity (`workers/maintenance.py`'s `SOURCE`) — a
mechanism that records runs without being a scheduled source. §2 is the reason
it is often absent: the sweep records a `runs` row **only when it acted**, so
the row appears in a window that reaches its last acting sweep and not otherwise
(measured 2026-10-25: newest `queue-maintenance` run 2026-10-17, so the default
7-day window shows no unconfigured row whatsoever, and the two idle sources —
`automod-regression`, `failure-ledger` — appear as `health: null`, which the
view renders "no runs in the window" rather than 0% failing).
`configured: false` now has two readings: a swept-away retirement, or a
mechanism wearing a source's name.

The other half of the router is the **pending-research review surface** —
`GET /api/workers/pending`, `/pending/read`, and `POST /pending/promote` /
`/pending/reject`. That is the human gate on everything the direct-path sources
write: a `bench-mine` candidate is staged, not adopted, and promotion moves it
into the vault under a per-source default destination (`_DEFAULT_DEST`), with
`review_status` rewritten on the way. Lloyd writing the tasks that grade Lloyd
is the known self-grading failure mode, and this is where it is stopped.

---

## 8. Known limits

- **Sources cannot express a dependency on each other.** Chaining is done in
  `~/obsidian/autonomy/` frontmatter with `depends_on` and runs through
  `scheduled-task`; the queue itself has no edges.
- **One pool per machine.** `claim_next` is safe across processes, but
  `recover_claimed()` at startup assumes nothing else is running.
- **`bench-mine` advertised an input it never opened, and had a second it
  could not read.** Before #522 its `enqueue_if_due` returned early on the ledger
  mtime, so the failed-run input its own docstring named since the first commit
  was unreachable and the queue held zero rows for its entire life. It now
  scans `AUTONOMY_RUNS_DIR/**/run_*.md` for `status: failed` on every tick,
  gated by nothing the ledger does. What that walk can offer is bounded by the
  selector and nothing else: `FAILURE_WINDOW_DAYS` (7), `SKIP_FAILURE_KINDS`
  (`infra`) and `MAX_ENQUEUE_PER_TICK` (3) are its only limits, all in
  `workers/sources/bench_mine.py`, so the number it holds moves with the
  retention sweep rather than with the code. The one reading of it this page
  carries is therefore a dated record and not a standing count: as of 2026-09-09
  the walk held 104 eligible failures against 4,044 run files in the directory
  (`a4e52633`, the #522 commit that landed the input). That era is gone and
  cannot be re-read — `scripts/groundskeeper/retention-sweep.py` deletes
  `autonomy-runs/<id>/run_*.md` past 30 days — which is why the present-tense
  sentence it shipped in is recorded as history rather than re-stamped with a
  date nobody can check.
  Each candidate is calibrated (10 trials, composite kept only strictly inside
  0.05–0.95, and a calibration that scored fewer than 3 is a measurement of the
  engine rather than of the task) and tagged with one escalation direction. The
  ledger half was dead for a second, dumber reason, and "idle" was never the
  right word for it: `variant_sandbox.py` writes `BASELINE_<int>` while the
  filter matched lowercase `baseline` — a case-sensitive comparison that held
  for no row the ledger ever wrote. `workers.db` therefore held 0 queue rows of
  kind `mine` against 134 of kind `mine-run` as of 2026-09-19, and the ledger
  itself held 4,080 baseline rows (370 distinct ids among 32,411 rows), none of
  them selectable. #625 made the comparison case-insensitive
  (`BM.BASELINE_ID_PREFIX`) and added the guard the widening made reachable: a
  loser may only be a trial whose `trace_status` is `success`, because
  `judge_trace` (`scripts/autoresearch/judge.py`) zeroes the composite of any trace that did not complete and
  all 77 `error` baseline rows sit below the 0.6 line by construction. Both are
  pinned in `tests/test_workers_sources.py`, one of those tests crossing the
  writer→ledger→selector seam by asking `materialize_baseline` for its own id.
  **The mechanism has since been observed, so what follows is a measurement and
  not a prediction.** The committed extract
  `tests/fixtures/workers_bench_mine_2077.jsonl` — the `queue` rows read out of
  `~/lloyd-data/workers.db` at 2026-10-02T22:18:17Z, duplicated byte-for-byte in the
  vault at `backlog/data/2026-10-02.2077-bench-mine-queue-witness.jsonl` — holds 212
  queue rows with `source='bench-mine' AND kind='mine'`: 211 `completed`, 1
  `quarantined`, the earliest enqueued `2026-09-22T22:03:16.477369+00:00` and the
  newest `2026-10-02T21:07:21.183481+00:00`. The ledger input has therefore been
  enqueueing `kind='mine'` rows since 2026-09-22, so the zero reading above is the
  pre-fix state and not the steady state, and every figure here carries the moment
  it was read because the live count moves on every enqueue. That settles the INPUT
  half, which is the half #876's rows frozen and then un-frozen could not settle;
  what the turns those rows started produced is the next paragraph, and that answer
  is worse than this one. Note
  too that mtime cannot be read as "the ledger is fresh": a watermark matched
  the file's `stat` across an eight-day gap in which no row was appended, which
  only proves the inode was touched.

  **Production has since answered the run-failure half of this paragraph, and
  the answer is that the input fires and the mining turn does not.** 60 runs since
  2026-09-09: 6 success, 5 `skipped` (a candidate with no mechanical check is
  rejected rather than counted against the source), and **49 failed, every one
  of them `empty response (stop_reason=max_turns) — nothing written`**. The
  run-failure items are enqueued and claimed exactly as #522 intended; the turn
  that has to read a failed run and write a bench task dies at its 8-iteration
  ceiling with no text, which `TurnResult.ok` catches and records in-band, so
  nothing is written and the candidate is retired after repeats. That is the
  budget being wrong for the job, not the input being unreachable — and it is
  the same failure `TurnResult` exists to make visible, working.

  **The same ceiling kills `session-distill` more often than it kills
  `bench-mine`, and this section named only the smaller instance.** 30 days to
  2026-09-20: `bench-mine` 123 failures of 146 runs, **120 of them
  `stop_reason=max_turns`**; `session-distill` 238 failures of 632, **209 the
  same string** — 209 deaths against 394 successes, on a source whose remaining
  failures are 21 `ConnectError` (engine-side) and 3 wall-clock
  `TimeoutError`s. Exclude those two buckets from any before/after count on the
  ceiling: they are different mechanisms, and mixing them moves the number
  without moving anything. `session-distill` runs `max_turns=15`
  (`DEFAULT_MAX_TURNS` in `workers/sources/session_distill.py`, overridden through
  `workers.sources.session-distill.max_turns`; the key this page named,
  `iterations_per_step`, is `run_prompt_with_run_state`'s per-segment cap and nothing in
  this source reads it) against `bench-mine`'s then-literal
  `max_turns=8` (`workers/sources/bench_mine.py`; since #896 on 2026-09-24 it is
  `workers.sources.bench-mine.max_turns`, 12, carried in the payload, default 8)
  and dies identically — it reads a whole
  transcript and runs out of iterations before it writes a note. Raising
  session-distill's ceiling is #980's decision. What #1050 changed is that the turn was never
  told: `_worker_run_options` set no `state_anchor`, so this path had the kill
  and no warning while the chat, session-backed-worker and autonomy paths all had
  the warning, and inner voice is off for these sources by design, so no observer
  could say it instead. Both clocks now ride every direct worker turn — 75 %/90 %
  of `max_turns`, 70 %/90 % of `turn_timeout_for(source)` — pinned in
  `tests/test_worker_budget_anchor.py`. Whether the warning changes what those
  turns do is a post-landing traffic question, and this line does not claim it.
- **`gap-fill` is retired (#897, 2026-09-24).** It resolved `label: gap`
  facts and no extractor ever emitted one, so it had zero rows in `runs` for
  its entire life while stat-walking the facts tree every 300 s.
  [[workers-jobs]] §7 has the rest.
- **Neither `queue` nor `runs` grows without bound any more.**
  The 6,268 / 5,910 / 9.4 MB reading of 2026-09-11 became history the moment
  `~/lloyd` was deleted whole on 2026-09-22 — a pytest fixture teardown, and
  every gitignored byte in it went with the code; commit `6426668b` moved
  all runtime data to `~/lloyd-data`, where both tables' oldest rows now
  read `2026-09-22T20:02Z`. `scripts/groundskeeper/retention-sweep.py` now
  prunes `runs` at 30 days (`WORKER_RUN_MAX_AGE_DAYS`, the same horizon as
  the markdown run records and the session archive — against a
  conversation's 90), and the `tool_effects` rows sharing the database prune
  themselves (14 days settled, 30 unknown). Measured 2026-09-25: 534 runs /
  493 queue rows / 1.5 MB. The `queue` table's terminal rows (`completed`,
  `poisoned`, `quarantined`) go at the same 30 days (`QUEUE_MAX_AGE_DAYS`,
  #1466); `queued`/`claimed`/`running` rows are never pruned.

## Review log

- 2026-09-25: **stale** — every mechanism checked out (claim SQL, backoff,
  dedup release, recovery sweep, KV gate, source protocol, result contract,
  hold-before-claim, pause ownership, routes); the live-status prose had
  moved. Corrected: `autoresearch` re-armed 2026-09-16 behind promotion
  gates (was "off since 09-08"); Inner Voice fallback `False` since #1015
  and every session-backed source off since 2026-09-12, with
  `automod_start`'s refusal chat-only (the table said "IV on" four times);
  the seventh shared table `egress_events`; first evidence bundles 2026-09-
  23; `tool_overrides.yaml`'s path; `/health`'s `configured: false` roster
  (now `queue-maintenance`, not the swept-away retirements); §8 counts —
  both tables reset by the 2026-09-22 deletion, `runs` pruned at 30 days,
  `queue` still growing. Filed #1463–#1466.
- 2026-10-25: **stale** — the mechanisms again held (claim SQL and its four
  predicates, the `UNIQUE` dedup-release branch, `backoff`/`attempts` on the
  claimed branch, `recover_claimed` ignoring its `older_than_seconds`, the
  `status: running → completed` result contract, hold-before-claim order,
  `MACHINE_LEASE_STALE_SECONDS = 300`, the 60 s tick and 900 s sweep,
  `STALE_AFTER_S = 30.0`, `LONG_LIVED = True` on `autocode`/`arch-review`
  alone, and every value §6 quotes against `config.yaml`); five passages had
  moved. Corrected: §1's tick "carries two deterministic chores" where
  `_scheduler_loop` runs five seats — the pin is #3286, since the two watches
  exist precisely to be unsilenceable and the list is what rotted; §2's shared
  table count missed `pause_journal` (#2615), now eight; §3's "3 rows carry a
  bundle … a sample of three" is 202 rows across a seven-task pilot (#2675
  widened it 2026-10-13), with the denominator cited to
  `/api/autonomy/health`'s counters (78 bundles over 253 runs, 919 claims, a
  genuinely 7-day window) rather than to prose; §5's #1464 paragraph still
  described an override file re-adding `inner_voice` on `backlog-cluster`,
  which `fbbca754` closed — the merge refuses to introduce the key and the
  stray key is gone; §7's "the unconfigured row an operator finds today",
  which a 7-day window shows no longer at all. Filed #3286–#3288.
- 2026-11-25: **stale** — the mechanisms held again (the five seats the loop awaits
  ahead of its pass, all nine declared tables and their two different retention
  writers, the aging trio at 6 h / 15 / 10, `max_inflight` excluded in the SQL,
  `LONG_LIVED` on exactly the six sources named, `DEFAULT_ROUND_HOLD_EXEMPT_BOUND`
  at `scheduled-task` / 0.60, the probe's 10 s cache and 2 s timeout, the 60 s tick,
  the 900 s sweep, the seven-task evidence pilot, and every per-source priority
  against `config.yaml`). Six statements had moved under it: §2 said the sweep's
  store count and the data-trip class was the code's constant, when #4383 moved the
  class to `workers.data_trip_hold.deleter_tasks`, which replaces it; §5 called
  `fitness` "off by default" while `config.yaml` has had it enabled since
  `229337f6` (2026-11-23), and named the canary's seed floor 12 where `SEEDS` went to
  16 on #2130 and the sibling doc already said so; §6 called the slots pin an
  equality where `test_loop_depth.py` asserts a floor; §8 named
  `iterations_per_step` as `session-distill`'s ceiling, a key that source has never
  read — its budget is `max_turns`, `DEFAULT_MAX_TURNS` = 15. Filed #4559 (the same
  disabled-is-false claim sitting in the fitness source's own docstring and in the
  registry comment, which no test pins).
- 2026-12-25: **stale** — verified the scheduler seats, queue constants, ten
  tables, holds, probe defaults, source registry and live health windows;
  corrected `failure-ledger`'s disabled state, the Inner Voice exceptions for
  `errand` and `watch`, and the explicit source-priority keys. Filed #5444.
