---
segment: architecture
tags: [architecture, lloyd, automod]
type: reference
status: implemented
date: 2026-12-11
---

# Automod: self-modification with automatic rollback

Lloyd changes his own code through a gated loop that can undo itself. This
describes the framework, the process for using it, and the reasoning behind
the parts that look arbitrary — most of which are scar tissue from something
that actually went wrong.

---

## 1. Why this needed machinery at all

**The git working tree is production.** `agent-services/supervisor/conf.d/lloyd-backend.conf` runs
`server.py` out of `/home/alansrobotlab/lloyd`. No build step, no release
artifact, no staging. A saved file is a deploy, pending only a restart.

**The repair mechanism lives inside the thing that breaks.** The agent loop,
the tool dispatcher and the autonomy scheduler all run in one process —
`server.py` starts the autonomy ticker on its own startup event. If
`lloyd-backend` goes FATAL, nothing is left alive to fix it. Break
`agent_mcp/main.py` instead and the backend survives with no tools: it can see
the problem and cannot touch it.

That asymmetry is why the pre-existing autoresearch loop mutates only SOUL.md,
MEMORY.md and USER.md. A bad prompt makes Lloyd dumb; a bad import makes him
dead. Extending self-modification to code needed two things prompts never
did — something that proves a build boots, and something that survives it not
booting.

---

## 2. Shape

```
 propose ──► WORKTREE ──► GATE (§4 rungs) ─► PROMOTER ──► live tree
                              │                  │
                              └── fail ──────────┤
                                                 ▼
                                          GUARDIAN (systemd, stdlib)
                                    liveness · errors · data · regression
                                                 │
                                                 └──► rollback to last-known-good
```

Four components, one state directory, and a hard rule about which of them may
write what.

| Component | Lives in | May write |
|---|---|---|
| Round | `scripts/automod/round.py` | its worktree |
| Gate | `scripts/automod/gate.py` | nothing in the live tree |
| Promoter | `scripts/automod/promote.py` | live tree, `current.json` |
| Guardian | `agent-services/guardian/` | live tree, `last_known_good.json`, `last_settled.json` |

### 2.1 Names

| Name | What it is | Where it lives |
|---|---|---|
| `automod` | the whole architecture: round, gate, promoter, guardian, state, tools, routes, config | `scripts/automod/`, `agent_mcp/automod.py` (`automod_*` tools), `app/routers/automod.py` (`/api/automod/*`), `automod:` in config.yaml, `~/.local/state/lloyd-automod/`, `automod/<round>` branches |
| `autotriage` | worker source: judges one `draft` item per run and records a verdict; never opens a round | `workers/sources/autotriage.py` |
| `autocode` | worker source: takes one `up_next` item and runs one round on it through the gate | `workers/sources/autocode.py`, dedup key `autocode:round`, tag `spawned-by-autocode` |
| `automod-regression` | worker source: paired A/B eval after a promotion, read by the guardian's regression detector | `workers/sources/automod_regression.py` |
| `SM_<stamp>` | a round id; the prefix predates both renames below and stays | `automod/SM_…` branches, `~/lloyd-work/SM_…` worktrees |

The rule: `automod` names the machinery and anything only the machinery
touches; a source is named for its job. A round is automod's unit of work
whoever opened it — a human at the CLI, `autocode`, or the vault route — so
"an automod round" is right and "an autocode round" is not.

**Two earlier names survive on disk, and that is history, not drift.** The
loop was `selfmod` (sources `backlog-selfmod` / `backlog-implement`) until
2026-09-09 11:21, then `autoimplement` — one word for both the loop and its
implement source, which is the ambiguity this split removes — until 23:06 the
same day. Deliberately not rewritten either time: the ledger's event types
(`backlog_triage`, `backlog_implement`; append-only), the `runs` and `queue`
rows in `workers.db` under retired source names, the `spawned-by-selfmod` /
`spawned-by-autoimplement` tags and `selfmod_landed` / `autoimplement_landed`
markers on backlog items (`scripts/automod/backlog.py` reads all of them
beside the current ones — a quarantine that stopped recognising an old tag
would re-admit every item carrying it to the triage pool at once), session ids
with the `autoimpl_` slug, and the round-id prefix. Both renames landed the
same way: commit, bridge the old state dir with a symlink so the pinned
guardian keeps reading, `round restart` under the guardian lease, re-stage the
guardian, remove the symlink.

**The promoter never advances last-known-good and the guardian never
promotes.** That split is what makes LKG mean *observed healthy in
production* rather than *passed a pre-flight*, and it guarantees a rollback
always targets a commit that already survived a full observation window.

**Nothing inside the blast radius rolls back inline.** A rollback stops the
backend and the aggregator, so any code performing one from inside either
process issues the stop that kills its own caller and never reaches `git
reset` — the stack goes down and the tree does not move, which is worse than
both doing it and not doing it. The backend, the aggregator and the quality
worker all *request* a rollback (`rollback_request.json`); the guardian is the
one component outside that radius and it performs every one. For the same
reason a **landing runs detached** (`state.spawn_detached`, a new session,
which is what supervisord's `stopasgroup` signal cannot reach): the promoter
restarts the very process it is usually called from.

**The round is a wrapper, not a code generator.** `automod_start` returns a
worktree path; Lloyd edits it with the ordinary Edit/Write/Bash tools and
commits. There is deliberately no `automod_write_code` tool — proposing a
change is just normal work that happens somewhere safe.

**Retired 2026-09-24 (IV plan R5): `automod.require_inner_voice` now defaults
to false.** Since 2026-09-12 worker and autonomy sessions were already exempt,
so the rule below refused only a chat-driven round, and both of its reasons are
now met without the observer: every turn is recorded and every turn runs the
deterministic turn guards (`app/harness/turn_guards.py`). Setting the key true
restores the refusal described here for chat turns.

**A round runs under Inner Voice, or not at all.** `automod_start` refuses a
turn with no observer attached. Two reasons, and the second is the one that
survives a round nobody was watching live: the observer catches the loop
drifting off the request while it happens, and an IV session is the only kind
the Inner Voice tab lists, so this is what makes self-modification reviewable
afterwards. A round driven from a plain session leaves a ledger row and a diff,
which say what changed and nothing about how the agent got there.

It **enables the flag and then refuses once**, rather than just switching it
on, because the observer attaches at turn start — `attach_observer_for_turn`
runs before `run_query`. Flipping the flag mid-call covers the next turn and
not the one that flipped it, the same shape as the position-0 rule for the
system prompt. A single-turn round would otherwise report itself observed while
running blind. The retry runs observed.

Two paths stay unobserved on purpose. The **canary smoke turn** is a gate rung,
not an automod job, and the observer would add LLM calls and non-determinism to
a check whose value is failing if and only if code under test is broken.
**Worker turns** have no session at all, so `messages.py` cannot attach an
observer to them; that is why workers and Task subagents are barred from the
automod tools rather than trusted with a prompt that says not to.

---

## 3. The process

### 3.1 For Lloyd (autonomous)

```bash
python -m scripts.automod.round start "make X faster"   # cuts a worktree
#   ...edit that worktree, commit inside it...
python -m scripts.automod.round gate  SM_<id>           # the rung ladder (§4)
python -m scripts.automod.round land  SM_<id>           # idle-gated, verified
```

Or the same steps as MCP tools: `automod_start`, `automod_gate` (returns
at once; the gate runs detached), `automod_gate_wait` (blocks in slices and
hands back the per-rung report), `automod_land`, `automod_status` (plus
`automod_abort`, `automod_amend_clause` and `automod_rollback`; the vault
route adds `automod_vault_land` and `automod_vault_revert`). Every mutating
tool refuses while `automod.enabled` is false, which is the default — with
one deliberate exception, `automod_abort`, because abandoning a round has to
stay possible after the switch has gone off. §4.5b says why the gate is
detached.

### 3.2 Unattended

Two worker sources — a source defaults to off in `workers/pool.py` and
`config.yaml` enables both, so on this box the loop is running, not parked —
chained so that implementation can never start from an unverified premise:

- **`autotriage`** records a verdict with evidence. It takes a *cluster* from
  `clusters.json` before it takes a single item (§3.2c); failing that, one
  open item per run, oldest first. `stale` and `already_done` close the item;
  `confirmed` records an acceptance check and stops. It never opens a round.
  Items this loop filed itself are held out of the single-item candidate pool
  — see "The pass may not eat what it files" below.
- **`autocode`** takes a still-open `confirmed` item that has an acceptance
  check and runs one round on it through the normal gate. Not simply the
  oldest: `select_confirmed` orders nearest-to-landing first, then fresh
  confirmations, then other re-offers (§4.5). It refuses while the loop is
  anything but free — disabled, halted, BROKEN, a promotion under observation,
  a rollback pending, a round open — and checks that twice, once before
  queueing and again before spending the turn. **One attempt per item**, where
  an attempt means a round that reached a verdict on the change; §4.2c is what
  a round has to do to spend one. The attempt is recorded before the turn
  starts, so a crash cannot put the item back on the pile; a second try is a
  human's call.

Both run **in a real session through `POST /api/message/stream`**, not through
`run_query` directly. That is the only turn path that attaches the Inner Voice
observer, and it is what leaves a transcript in the Inner Voice tab — the same
way the three hand-driven rounds ran. `run_prompt_in_session` in
`workers/sources/_common.py` is that path; `run_prompt_on_primary` is the
unobserved one, and it must not be used for anything that judges or changes
this code. (It stopped being session-less on 2026-09-10 — every background run
records a transcript now — but a transcript is not an observer.) Whether the
observer watches is `workers.sources.<name>.inner_voice` — `false` for both
from 2026-09-12 to 09-25 and `true` again since (inner-voice.md, "Workers"), and since the same date the chat endpoint installs the #534
grant gate on their sessions by platform. Before that, the two sources that
rewrite this repo were among the four session-backed workers that ran
ungated. `architecture/background-runs.md` is the long version.

Three things were measured to be in the way before this was safe to leave
alone, each now pinned by a test:

| | was | measured need | now |
|---|---|---|---|
| iteration budget | 30 | 45, 65, 76 on the three hand-driven triages | 90, per-request via `max_turns`, on the worker ceiling (300) |
| item body | 6,000 chars | next item 12,279; largest 21,300 | 30,000, cut from the end |
| observer | none | — | attached, transcript kept |

The ceiling is enforced at the endpoint, not by the source, and it binds:
`messages._turn_budget` (in `app/routers/messages.py`) clamps whatever a worker
asks for to `agent.max_turns_ceiling_worker` (300) — anything arriving on the
worker platform, which is every pool source, the scheduler's `scheduled-task`
rows and `arch-review` — and to `agent.max_turns_ceiling` (120) for everyone
else. Both keys are `agent:` sub-keys, and the branch is on the caller, not on
the request. Triage asks for 90 and gets it; `autocode` asks for 250 and gets
it. Raising a source's `max_turns` past its platform's ceiling moves nothing.

**Running out of budget is not a conclusion.** The loop stops cleanly at
`max_turns` with whatever text it has, which for a triage means no verdict
block. That used to be recorded as `unverifiable`, a *terminal* verdict, so
the hardest items on the board were retired for good on first contact for a
reason indistinguishable from "states no checkable claim". It is now recorded
as `incomplete`, the item comes back, and only a second exhaustion retires it —
with evidence that says exactly that and names the transcript.

**A turn that answers nothing is not a conclusion either, and it is not the same
failure.** The same terminal `unverifiable` used to be written when a turn ended
for a *non*-budget reason with no verdict block — `stop`, an API error, a
finalizer that produced nothing. Nothing had rendered that verdict; the finalizer
was recording the absence of output as a judgement, and `triaged_ids`, which read
only the `verdict` field, then held the item out of promotion as though triage
had judged it. #2378 has been unreachable since: too "triaged" to re-triage,
triaged-out for the loop. Such a row is now `no_measurement` with
`verdict_source: none`, non-terminal and allowed one retry; the worker reports it
as `skipped`, not `success`, with the session id in the summary. Only the second
consecutive occurrence is terminal, and it is recorded under
`verdict_source: retry_cap` rather than `none` — a cap the reader also ignored
would be a bound that bound nothing — with evidence naming both sessions.
`verdict_source` is the field that decides: `structured` and `regex` mean a model
did render a judgement, and that item still parks exactly as before.

Two more were found by the first unattended run itself (#229, 2026-09-07:
`stale`, closed, 9 of 90 iterations), which is what a dry run is for:

- **A worker session is not the user's session.** 77 seconds after the
  triage turn ended, the morning brief — a MockBOT meeting that night — was
  injected into that session and answered there, to nobody.
  `session_inject_context` with no target asks `GET /api/sessions/active`,
  whose first rule is "the last session to receive a user turn", and a worker
  turn arrives through the chat path precisely so that it gets Inner Voice.
  `sessions_io.NON_USER_PLATFORMS` now excludes `worker` beside `autonomy` in
  both resolution rules, and `/inject` refuses such a session with **409**
  rather than a 200 "skipped", so the producer's `ok` is false and nothing
  records the brief as delivered. It is a deny-list on purpose: a client the
  list has never heard of must keep receiving its briefs.
  `tests/test_active_session_resolution.py` pins both.
- **The verdict template taught its own placeholder.** The prompt spelled the
  not-confirmed case as `ACCEPTANCE: <… else: ->` and the model copied the
  template's closing bracket verbatim, so the ledger read `acceptance: "->"`.
  `select_confirmed`'s guard stripped the `-` and was left with `>` — truthy —
  so a `confirmed` written the same way would have handed the implementer `>`
  as its contract. `backlog.acceptance_text` is now the one definition of
  blank (no alphanumerics, or a lone placeholder word), the parser records
  `""`, and the prompt says "otherwise the word none".
- **A finding that lives only in EVIDENCE is lost.** #229's verdict said two
  surviving claims "belong in two new items, not this one" — and filed
  nothing, in a turn whose prompt forbade writing anything. The item was then
  closed. Both prompts now make filing a **required step**: anything real the
  in-focus item does not cover — a claim that survives a `stale`, a bug seen
  on the way, scope the implementer's acceptance check does not reach — is
  filed with `backlog_write_task` (tags `spawned-by-triage` /
  `spawned-by-autocode`, first line naming the source item) *before* the
  verdict, and listed under a new `SPAWNED:` field. The triage prompt's
  read-only rule now says read-only **on the code**, because as written it
  forbade the very write. What the model says it filed is a claim and the
  file is the fact: `backlog.existing_ids` checks each id on disk, the ledger
  records `spawned` and `spawned_unverified` separately, and the closed item's
  activity log names the ids so the split is followable from either end.

  **The pass may not eat what it files.** That required filing step met
  `select_candidate`, which takes the oldest untriaged *open* item, and
  `OPEN_STATUSES` contains `draft` — the status `backlog_write_task` writes.
  So every item triage filed re-entered the queue it came out of, and the
  pass became its own supplier. Measured over the loop's first 48 hours
  (2026-09-06 to 09-08): **40 triage runs closed 28 items and filed 78**, a
  reproduction number of **1.95**, or +46 open items a day at the then-cadence
  of one run per 30 minutes. The open board went **19 → 122**, with 110 of the
  122 written by the loop. R > 1 is the whole defect — the queue doubles
  rather than drains, however good the verdicts are, and no cap on spawns per
  run changes that shape. Only cutting the edge does.

  Oldest-first ordering is what hid it. Self-filed items sort to the back, so
  the pass works the real backlog first and reads as healthy right up to the
  moment there is nothing else left; on 2026-09-08 that moment was three hours
  and 6 items away. `backlog.is_quarantined` holds an item tagged
  `spawned-by-triage` or `spawned-by-autocode` out of the single-item pool.
  The first cut released it at 30 days (`SPAWN_TRIAGE_MIN_AGE_DAYS`) on the theory
  that an unimplemented item can go stale; by 2026-09-11 that was 291 items
  due back in triage in October, each spawning ~2 more, so **age no longer
  releases**. The exits are the ones that do not re-enter the queue: the
  clustering pass and a group triage `keep` (§3.2c), expiry, and a human
  reopen. The gate keys on those tags and **not** on `draft`, which is the
  status of most of a stale backlog — a rule that skipped drafts would switch
  the pass off rather than bound it. A **live blocker** — an open `blocker`
  whose blocked item is still open (`backlog.live_blockers`) — is exempt from
  quarantine, the depth-gate hold and expiry, and is taken first by triage
  and early by autocode; until 2026-09-14 it was quarantined and then expired,
  orphaning the clause deferred to it. `architecture/backlog.md` has the table.

  An exhausted queue therefore has two meanings. `backlog.triage_pool` returns
  the held count beside the candidates so the skip summary can say which one:
  "every open backlog item has been triaged" was true, and misleading, on a
  board of 122 where 106 were this loop's own drafts. `SPAWN_CAP` bounds
  fan-out per run — 1 for both since 2026-09-13. For autocode the one thing
  that may become an item is a **blocker**; for triage it is one survivor of
  a closing verdict; every other finding goes onto an item as `## Findings`
  (§3.2c), never nowhere (#229's lesson still holds). Triage's cap was 3 plus
  a "Further findings from…" overflow item until then. Until 2026-11-22 it was **recorded, not enforced**: the items are on disk before
  `SPAWNED:` is parsed, so unfiling them would destroy real work, and
  `spawned_over_cap` on both event types was a field nothing read. It is now
  **refused at the write**: `agent_mcp/backlog.py::_spawn_cap_refusal` counts
  `spawned-by-*` creates per (session, tag) and answers a create past
  `workers.sources.<source>.spawn_cap` (default 1) with `Tool call denied`,
  journaled under guard `spawn_cap`. Unattended sessions only; `blocker` and
  `umbrella` are exempt; a write the dedupe merged spends nothing; the check
  fails open. The count lives in the aggregator process, so a restart can
  allow a mid-turn session one extra item. Owed-check's follow-ups go through
  `new_item`, not this tool: their bound is `spawn_cap` in `apply_verdict`
  (3 → 1 the same day) plus the derived-name rule (`architecture/backlog.md`,
  "The tags the loop writes on itself").
  `tests/test_backlog_spawn_loop.py` pins it, including the counterfactual —
  with the spawn tags unrecognised the same run grows the queue.
  The proving run on #278 (`confirmed`, 16 iterations) filed #402 and #403
  before its verdict, after checking `backlog_tasks` for duplicates — and
  exposed that the acceptance check, the implementer's contract, was cut at
  600 chars in the ledger mid-way through its regression guards and written
  nowhere in the item. It is now kept whole (3,000) and `record_verdict`
  writes it into the item as **Acceptance — what must become true**, because
  the item is the handoff and a contract only the ledger holds is one the
  item's next reader never sees.

  **The at-cap clause cohort, MEASURED 2026-12-14 by `backlog.clause_pointer`
  (`CLAUSE_POINTER_RX`, `scripts/automod/backlog.py`).** One count of the cut
  above is published, and every future count of it must come from that
  predicate: it is run over the `acceptance_clauses` front-matter key of every
  `~/obsidian/backlog/*.md`, and scanned 5,133 files — 3,653 of them carrying
  at least one — in which that key holds 16,365 clauses. Of those, **112 sit at
  exactly `CLAUSE_MAX_CHARS` (600) characters** and **109 of those return an
  empty `clause_pointer()`**; all 112 are on `status: done`, so not one is a
  contract a round still has to satisfy. A count derived any other way is a
  different measurement, and is not this one: the same board has already
  carried two figures for this cohort, and the only one that can be re-run from
  this page is the one above. The figures are a dated snapshot of a moving
  board, not a property of it — to refresh, re-run that predicate over that key
  and rewrite this row's date. The standing ruling — owed-check on #5120,
  2026-12-14, over the cohort `CLAUSE_POINTER_RX` selects — is that these
  clauses stay exactly as stored: no bulk re-word pass, no new scan item,
  because a clause is what a finished round was graded against, and re-wording
  one rewrites that record.

**Surfaces.** The verdict block carries `SURFACE: code|frontend|vault|mixed|
external`, and it decides the implementer's route. `code` and `frontend` go
through a worktree round and the gate (the frontend rung builds `web/src`).
`vault` goes through `scripts/automod/vault_round.py`, because the vault is a
separate git repo and a *live* tree — Lloyd, the nightly jobs and Alan write
into it at once, and `prompt_builder` and `autonomy` read it straight from
disk — so there is no candidate to gate in isolation. The route is therefore
*validate → commit only these paths → revert on failure*: `.obsidian/**`,
`.git/**` and `.trash/**` are denied; every changed `.md` must have front
matter that parses to a mapping; for paths that feed a prompt or the
scheduler (`skills/**`, `lloyd/**`, `autonomy/**`) the real loaders run in a
fresh interpreter, scoped to what changed — the system prompt must still
build, a touched skill must still load, a touched task must still parse. A
failure puts the round's paths back (tracked ones to HEAD, new ones deleted),
because on a live tree "nothing lands" has to mean "nothing stays". Success
commits exactly those paths on the vault's `main` (the same branch guard as
`scripts/util/vault-commit.sh`) and records a `vault_land` ledger event with
the sha — and, when the vault review passed, its per-clause verdicts as
`review_clauses` (§3.2b); `automod_vault_revert` is a plain `git revert`,
also recorded. Both
tools sit behind the Inner Voice gate like `automod_start`, and both are
denied to session-less worker turns. `not_code` is now reserved for
`external` — hardware, robots, third-party services — and vault items get
real verdicts.

**The drain is armed once the pool is empty — before any quiet poll, never
during the pool wait.** The promoter used to poll for three consecutive quiet
ticks and only *then* arm the drain — the one moment it is no longer needed.
Against a worker pool that starts a research or distill job every few
minutes, three quiet polls in a row never arrive: the first landing of the
unattended era (SM_20260907_233449, the frontend rung's proof round) spent
its entire 900 s budget watching `harness_runs` flicker between 1 and 2 and
never drained at all. The fix over-corrected: armed before the FIRST poll,
the drain closed chat for the entire budget-exempt pool wait, and on
2026-09-26 an eager landing 503'd every user turn for 23 minutes while it
waited out one worker job — 907 s more on a natural-gap flush the same night.
The drain was buying nothing there: the *pause* is what stops new jobs, and a
job already in flight neither posts to `/api/message/stream` nor reads the
flag. So `wait_idle` now leaves chat open while the paused pool still has
jobs in flight and arms the drain on the first empty-pool look — every path
that counts a quiet poll passes the arming first (pinned by
`tests/test_automod_promote.py`, including at `idle_quiet_polls: 1`), so the
race the flag exists for, a turn arriving between the last quiet poll and
`stopProcess`, stays closed. The cost: a chat turn admitted during the pool
wait burns the quiet budget once the drain arms, and an unlucky long one
fails the flush — `FlushNotStarted`, nothing restarted, entries retried at
the next trigger — which is the right order: the user's turn outranks the
loop's restart. The drain is re-armed inside its 180 s TTL and released on
give-up so a failed landing does not leave the backend refusing turns. The
web client's side of the same event — holding a 503'd message and resending
it when the drain clears — is `architecture/mission-control.md` § "Pending
restarts and the chat drain".

**A turn that dies at its budget is not the end of the round.** The second
unattended implement attempt on #278 (session `20260908_000804_backlogi_3828`)
wrote the whole feature — a headless default for Chromium, an SSE route, a
Browser page in Mission Control, 356 lines of tests — and died at iteration
101 of 100 without ever calling the gate. Three things now stand between
that and a lost round, in order:

1. **The budget anchor.** `_build_state_anchor` appends a `<budget>` message
   at 75% and 90% of `max_turns`: how many iterations remain, and that a
   round left open must be gated and landed or aborted now. Deterministic
   and free; the observer's own `iteration_pressure` nudge is LLM-judged and
   subject to its inject cap, which this very round exhausted on repetition
   guards before any budget warning reached it.
2. **The observer's ambient follow-up**, which is what actually rescued
   #278: two minutes after the cut-off it queued "the round ended at the cap
   with no report; if the gate passed, land it" into the same session, and
   that turn gated, landed, and the feature was live at 17:34. The first
   responder.
3. **`reap_abandoned_rounds`**, the backstop: a round this source opened,
   still open, nothing under observation, its session idle, is aborted with
   its branch kept and the item told where the work is — after its three
   rescues (§3.2g) decline. It used to wait twenty minutes while the source
   was observed, for #278's post-turn follow-up; that follow-up was retired
   with IV R2, and since 2026-09-25 the wait is its own key,
   `abandon_grace_seconds`, default 0, whatever `autocode.inner_voice` says:
   `_run_and_record` reaps the moment the turn ends (see §3.2d). It never reaps a
   round whose detached gate (`gate.running`) or landing (`land.running`) is
   still alive — protections the twenty minutes used to provide by accident.

The reaper reads terminal rows (`finished`, `infra_failed`), and a turn killed
*with the backend* writes neither: its item's last row is `started`, which is
exactly what a live turn looks like. On 2026-09-15 systemd-oomd took the whole
unit down at 04:48:34Z two minutes into #1131's round; supervisord had
everything back in half a minute, and every autocode poll declined "a round is
already open" for thirteen and a half hours. `settle_orphaned_turns` closes
that gap once per backend process, at the first poll after boot: a turn runs
inside the backend, so a `started` row older than the process cannot still be
running, and it is written `infra_failed` (`stop_reason: backend_restarted`) —
an `infra` re-offer, not a spent attempt — naming the round it opened, which
the reaper then closes under its usual guards. The round is the last
`round_start` between that row and the boot whose `run_spec.yaml` does not bind
another item; `_round_opened_since` has no upper bound, and after a restart
its answer can be the next item's live round. Outside the backend (no pool in
the process) the pass does nothing, since from a CLI every live turn started
before the process did.

**Human-only.** A few paths the loop may never touch remain: `data/**`,
`.env*`, `pytest.ini`, `.gitignore`, the frontend's build inputs, and anything
outside the repo and the vault — except the two DATA roots: the loop's own runtime
root (`_RUNTIME_DATA_ROOTS`, #3027) and an application's data directory
(`_APP_DATA_ROOTS`: `~/.local/share`, `~/.local/state`, #4683), where a rename or a
truncation is an operational step rather than a rail, and where four `confirmed` rows
spent 2026-11-27 parked on a `decide`. The qmd fork and `chrome-extension/` stay
among the untouchables — the gate cannot build either. A triage whose fix needs one records
`confirmed` with an acceptance that begins `human-only:`, and
`select_confirmed` skips it — the alternative was an implement round spent
discovering it, which is what #278 cost before `web/src` was allowed. **The
marker stands only where the gate would refuse the path** (2026-10-05,
`backlog.is_human_only` → `_names_a_guard`, §3.2k): one that names a protected
path (`scripts/automod/**`, the guardian, a service unit — they land, with the
drill), `config.yaml` (rung 0 judges the content, §10), a vault file the vault
round may write, or only a decision is read as an ordinary contract and the
item goes to the implement pool. A *condition* a round cannot satisfy — an
audit, a sign-off, a measurement that needs real traffic — is the other shape,
and it goes in `human_clauses`, never in `acceptance_clauses`: the item is
still implemented, the reviewer does not grade those, and they go on the
item's `owed` list for the owed-check job (§3.2k; before 2026-09-27 the
landing left it open tagged `needs-human`, §4.5c).

### 3.2a Status is the state machine

Two jobs, one board, and until 2026-09-09 neither job wrote to it. The
ledger decided everything (`backlog_triage` verdicts, `backlog_implement`
phases) and `status` decided only open-versus-done — so the board could not
tell you where anything was, and nine landed items sat as `up_next`.

```
draft ──autotriage: confirmed──▶ up_next ──autocode: round opens──▶ in_progress
  │                                 ▲                                        │
  └──autotriage: already_done/stale─┼──── attempt ended without a verdict ◀──┤
                          done ◀────┘◀── landed & met, or unnecessary / rejected ┘
```

`rejected` (2026-09-16) is Alan's rule that every backlog item is a
**proposal for research and eval**, deployed only when the measurement says
it improves things. A round that built or measured the idea and found no
gain closes the item `done`, tagged `rejected`, with the measurement in its
activity log — no re-triage, no `needs-human`. Before this the loop had no
honest exit for a negative result: a round either forced a landing or spent
its attempts as `not_met`. The scorecard's row 9 counts rejections beside
landings, because the loop is judged on items *resolved*, not shipped.

`autotriage` reads `draft` only; `autocode` reads `up_next` only. Every
other transition is derived, not scattered: `backlog.desired_statuses`
computes the status each open item *should* have from the ledger — in flight
(`started` with nothing after it), landed-and-awaiting, promoted-and-observing,
an outcome that re-offers (`up_next`) or spends the attempt (`draft`, with
a decision owed to the owed-check job — §3.2k; it was the `needs-human` tag
until 2026-09-27, and like the tag the owed decision goes when a reopen or a
re-triage takes the item back), a confirmed verdict, a non-confirmed
verdict — and `reconcile_statuses` writes the differences, on
every implement poll and after every turn. One table, so the migration of the
existing board and the steady state are the same code.

Two rules keep it from fighting a human: `done` is terminal for this writer,
and the loop rewrites only statuses it has a ledger opinion about. The one
exception is an untriaged item parked in `up_next` — nothing can pull it from
there, so it goes back to `draft`, where triage looks.

Since 2026-09-14 the first spend is sent back through triage once instead of
parking (`retriage_spent_items`, §3.2d), and only the second parks for a
human. Kill switch: `workers.sources.autocode.status_pipeline`.

**A status outside that vocabulary is invisible to the loop and open on the
board**, and the pass above is structurally unable to fix it: `set_status` and
`reconcile_statuses` both reach items through `open_items`, which filters *on
status*. So the one defect this state machine cannot see is a status that is
wrong in exactly this way — the dashboard counts it as open work while
`OPEN_STATUSES` cannot see it at all. #287 (`review`) and #304 (`closed`) sat
there from April 2026 until 2026-09-09, stranded when the vocabulary was
narrowed to four words and nothing migrated what was already on disk.
`app/backlog_status.py` is the one definition, and `rescue_off_vocabulary`
runs at the *top* of every reconcile — walking by **board** rather than by
status, and before the main pass, so a rescued item gets a real verdict in
that same pass instead of waiting for the next one. The mapping is
deliberately lopsided: only words already known to be terminal (`closed`,
`cancelled`, `wontfix`) reach `done`, everything else becomes `draft`. Calling
a word terminal when it is not buries a live item where nothing will look
again; calling it live when it is not costs one triage run that closes it.

### 3.2b The item is closed when the round says so, once the landing settles

The loop wrote three records about a landing — the promotion, the guardian's
`settled`, the turn's `finished` — and read none of them back to the item.
Nine settled landings, nine open items. `implemented_ids` kept them from
being re-picked, so the failure was invisible from inside the loop and
visible only as an open count that never went down.

An implement turn now ends the way a triage turn does: one more completion
under a grammar (`IMPLEMENT_OUTCOME_SCHEMA`) restating the result as
`{landed, acceptance: met|not_met|deferred|unnecessary|rejected, clause_outcomes:
[{clause, outcome, evidence, deferred_to}], deferred_to, summary, spawned}`,
recorded on the `finished` event as `outcome`, with `outcome_error` beside it
so a finalizer that quietly stopped working does not look like one that is
working. `close_settled_items` runs on every implement poll: for each
settled promotion (or vault landing) whose item is still open and not yet
marked, it writes `automod_landed: <sha>` and an activity line, and sets
`status: done` **only when every clause said `met`**.
A vault round lands on its own `vault_land`, with no window, so the join is
`settled → promoted → finished` for code and the `vault_land` row for the
vault. `deferred` with an id is the honest answer for a check that needs
traffic or a nightly run (#520 → #618). Kill switch for the finalizer:
`workers.sources.autocode.structured_outcome`, carried in the queue payload
like the budgets; the closer itself has had no switch since 2026-09-24
(`close_on_settle` retired with `reopen_reverted` and
`unfold_spent_umbrellas`).

**A landing a rollback took off `main` is not a landing, whatever the row
names** (2026-09-21). `rollback_succeeded` names one commit: the promotion the
guardian was observing, or HEAD. A `reset` removes everything between HEAD and
the commit it restored, and seven readers took the named commit as the whole
of it. That day a regression check blamed a802b979 (#763) while 1e219da9
(#1038) was under observation on top of it. The guardian reset both away and
wrote `commit: 1e219da9`, so a802b979 read as settled and #763 closed as
landed, a minute after its change was reverted. #939 (dbec85aa) went the same
way an hour later. `state.reverted_commits` is the one definition now: a
`reset` counts every promotion on the `parent` chain from `head_before` back to
`restored`, plus the commit the `rollback_requested` named. Every reader of
"reverted" uses it (`backlog`, `scorecard`, `review_tools`, the regression
queue). The regression check reads a promotion after it settles, so its
rollback usually lands on an item this closer already closed.
`reopen_reverted_landings` runs beside the closer in autocode's housekeeping and
in `round board-pass`. It reopens an item that is `done`, whose
`automod_landed` names a reverted commit, and whose newest `item_landed` row is
this loop's own close of that commit. It moves the item to `up_next` (the
`rolled_back` re-offer) or `draft`, swaps the marker for `automod_reverted`, and
writes `item_reopened {by: rollback}`. An item a human closed is never touched.
The `rolled_back` re-offer names the commit to cherry-pick: the landed commit
outlives the rollback, held by the guardian tag, and a squashed round's history
is at `refs/automod/rounds/<round>`. No switch (`autocode.reopen_reverted`
was retired 2026-09-24). Why the guardian reset past the
newer promotion at all is #1358. `tests/test_backlog_unattended.py` pins it
with the incident's rows.

The acceptance is **clauses** since the review rung (§4.5): triage writes
`acceptance_clauses` (schema field, `ACCEPTANCE_CLAUSES:` numbered lines in
the text block, and the item's front matter), the implementer reports per
clause, and `parse_outcome` derives the overall word from them. **A deferral
that names no id is `not_met`.** #544 declared `deferred` with
`deferred_to: []`; the sweep wrote "deferred to an unnamed follow-up; close
this when that closes" and `desired_statuses`' landed branch parked it
`in_progress` with nothing ever re-reading the empty list. A landed round
whose own outcome says a clause is `not_met` is offered **once more for
exactly those clauses** (`implement_outcomes` → `partial`, cap 1); the branch
is gone with the landing, so that round starts from live main.

Only the round judged the acceptance, and it is asked in a grammar rather
than read out of prose. Everything else is noted and left open: `deferred`
names the ids it waits on, `not_met` says so, and a round with no structured
outcome says "owed-check decides" ("a human decides" on rows before
2026-10-05). A closed item is never re-triaged, which is
the whole reason not to guess — and the reason the prompt tells the model
that `met` on an unverified acceptance is the one claim the loop cannot
recover from. Items confirmed before clauses existed carry prose only; every
reader (`acceptance_clauses_of`) treats that prose as one clause rather than
refusing the whole current pool.

**A vault item has a second judge, and it is used when the round has none.**
#575 (2026-09-14) landed its fix through `automod_vault_land` at 21:25Z; the
vault review graded all five clauses `met`, and so did three code reviews
after it. The item was re-offered twice and a third round was stopped by
hand, because four things combined:

- The contract and the prompt both read as a code round for every surface.
  Triage ended every clause "— tests/<file>.py", and the implement prompt
  said `automod_start`, a test pinning each clause, the gate — so the vault
  turn cut a round for a test file about a script `~/lloyd` does not own, and
  8 of the first 15 vault turns had done the same. A `vault` clause now ends
  with the vault path that shows it, and a `vault` item's prompt carries
  `VAULT_SURFACE_RULES`: a vault change is not a round, the vault review asks
  for no test in `~/lloyd`, and a pinning test is a finding.
- `settled_landings` read a finished row with a `round_id` only as a code
  landing, so a vault landing beside a round that never promoted was
  invisible. It counts now for a `vault` surface. A promotion of the round
  that has not settled holds it; once settled, the code landing is recorded.
  A landing still waiting for idle has no `promoted` row yet, so the vault
  landing is recorded first and the later promotion is not processed again —
  right for a `vault` contract, which the review graded against the vault.
- A turn dead at `max_turns` gets no finalizer, so the landing had no
  outcome. The vault grader's per-clause verdicts now ride on the
  `vault_land` event (`review_clauses`, one row per contract clause,
  recorded only on a `pass`), and `vault_review_outcome` builds a `met`
  outcome from the **newest** of the turn's vault landings when every row is
  `met` — `partial`, `not_met`, `post_landing`, a gap, a newest landing the
  grader did not pass (a 503 during a drain) or a reverted commit all answer
  nothing. It fills a missing outcome only, on a `vault` surface only, on
  every path (no round, a round, a settled promotion); an outcome the turn
  reported is never overridden, and a landing beside a round closes on a
  reported `met` only when the review agrees. `item_landed` carries
  `acceptance_source: vault_review | round`. The wall-clock exit
  (`TurnTimeout`) now records `vault_commits` and `surface` too, or the same
  landing was invisible by that door.
- The sweep ran only in housekeeping, once per `interval_seconds`, while
  `REPOLL_ON_COMPLETE` asks for the next round at once: the turn-end reconcile
  put #575 back in `up_next` at 22:06:38Z and the next round took it at
  22:08:44Z. `execute` now sweeps at turn end, before the reconcile —
  only after a turn that made a vault landing, because the sweep walks the
  board on the event loop (~2.3 s measured) and a code landing has the
  guardian's window to wait out anyway. It is synchronous like the reconcile
  beside it, and `close_settled_items` takes a module lock, because
  housekeeping sweeps in a worker thread at the same time.

Landings recorded before `review_clauses` existed carry none, so none of
them changes. `tests/test_vault_surface_churn.py` pins all of it.

**Who may move an item is now ordered, not merely listed** (2026-11-02,
#3467). Closing above stays `close_settled_items`'s and the board steward is
never a closer — `STEWARD_STATUSES` has no `done` in it — but the statuses it
does write now reach the board through the ledger. Each move whose writer
said yes appends one `steward_move` row (item, the status it moved from, the
status it moved to, the note, the tick), and `desired_statuses` answers that
item with the row's status and abstains from its own verdict until a
`promoted`, `item_landed` or confirmed-triage row is stamped after it. The
steward's applied move thus outranks the state machine until a later machine
event ends the claim — and the machine's own `status_moved` row cannot end
it, because that row is exactly the move the abstention exists to stop:
counting it would let a writer cancel a restraint by doing the thing it is
restrained from. So the claim expires rather than becoming a permanent park —
a landing, a promotion or a fresh confirmed verdict restores this table's
answer — and nothing here touches the closer: a `met` landing still ends the
item at the sweep, and `apply` is still `false`, because the row is written
by the writer that flag gates. What lands is the handover's mechanism, not
its switch. `tests/test_board_steward.py` and
`tests/test_backlog_unattended.py` pin both halves.

### 3.2c Bounding the board: the loop must close more than it opens

Quarantine bounded one edge. Over 2026-09-07 → 09-11 the board still took
**453 new items against 49 closed**: triage filed 1.9 per run and closed
0.46; implement rounds filed 2.1 per turn and closed 0.12, seventeen for
one; 84 parent items had 282 children linked only in prose, and a
re-offered round re-derived and re-filed the same findings (#549 ran four
times in 110 minutes and filed ten children, three of them one finding).
Both closers were one item wide and both producers were unbounded. Six
mechanisms, landed 2026-09-11 across three commits — `03e98d8` the inflow
cuts, `30be051` the nightly clustering pass, `eb224d5` group triage and
umbrellas — and none of them deletes anything.

**Inflow is cut at the source.**

- **`backlog_write_task` checks the board before it writes**
  (`agent_mcp/backlog_similar.py`). The triage prompt used to say "run
  `backlog_tasks` to be sure no item already covers it" — a tool with no
  text search that returns ~800 titles. Now every create runs the qmd
  daemon's reranked vector search over the `backlog` collection it already
  embeds, plus a lexical Jaccard over the item heads on disk. A create
  tagged `spawned-by-*` whose finding an open item already covers is
  **appended** to that item under a "Merged finding" heading (the activity
  log names the session) and the result carries `merged_into`; a human's
  write is only ever advised (`similar`). The reranker score alone never
  merges — an unrelated query still scored 0.75 on its top hit — so rule A
  needs the lexical leg to agree, and rule B (a strong lexical match on an
  item created in the last ten minutes) covers the qmd watcher's debounce.
  `umbrella` and `blocker` writes are never merged; `force: true` bypasses;
  every decision is logged to `dedupe.jsonl`; it fails open. Config
  `backlog.dedupe`, `merge: false` is observation mode.
- **A finding an implement round turns up goes onto the item it came from**
  (`## Findings (round …)`, appended with `backlog_write_task`), counted off
  the file into `findings_appended`. Only a blocker — a finding that stops a
  clause of the round's contract from becoming true — becomes an item, one
  per round. The first round under the new prompt (#578) appended ten
  findings and filed none.
- **A re-offered round is told what earlier rounds filed** (`prior_spawned`
  in `_reoffer_block`) and told to append rather than re-file.
- **A single triage appends as well** (2026-09-13). After the cuts above the
  board still netted +48 and +47 on 09-11 and 09-12, and scorecard row 4 read
  triage at 0.989 items filed per item closed: 80 of the first 100
  `confirmed` single triages filed at least one item (0/1/2/3/4 in
  20/34/29/15/2 runs) and not one row carried an append. The prompt was
  formatted with six fields — nothing about tags, parent, who filed it or a
  group `keep` — and step 6 told every verdict "the item you are triaging is
  about to be closed", which is false for `confirmed`. Step 6 is now the
  implement rule: `confirmed`, `unverifiable` and `not_code` append each
  finding to the item and file nothing; `stale`/`already_done` send a
  survivor to an open item that covers it, then the parent, then at most
  `spawn_cap` (1) new item. `render_prompt` carries an `<origin>` block
  (tags; parent and its status; `spawn_origin` off the ledger's
  `backlog_triage.spawned`/`backlog_implement.spawned`/`arch_review.filed`
  rows; the group `keep` with its date; `prior_triage_spawned`, `incomplete`
  rows included; the count of `## Findings` sections). A triage's append is
  headed `## Findings (triage …)`. The weekend cuts above had taken implement
  filings from 45 to ~1 a day and missed this one. `findings_appended` is
  counted off the file before `record_verdict` rewrites it, and the overshoot
  tolerance lost its `+1` with the overflow item.
- **Spawn accounting is mechanical**: `max_item_id()` before the turn, and
  `split_claimed` reads an id at or below it as a merge, above it as a
  spawn — #370's finished row had listed itself and a pre-existing #221 as
  spawns. Both event types carry `merged` and `id_floor`.

**Expiry is the hard bound.** `backlog.expire_stale_spawns` runs in
autocode's housekeeping and closes a self-filed `draft` that nothing
triaged, implemented, clustered or tagged in `spawn_expiry_days()` —
`done`, tagged `expired`, text kept. The bound is
`workers.sources.autocode.expire_spawns_after_days`, 7 since 2026-09-14 (14
from 09-13, when it still had never fired: the oldest open self-spawn was 7.0
days old),
failing open to `SPAWN_EXPIRY_DAYS` (30; its unread alias
`SPAWN_TRIAGE_MIN_AGE_DAYS` was removed 2026-11-22). At a hardcoded 30 it had never triggered — the oldest self-spawn was
six days old — while 400 self-spawned items sat open, and `over_bound 0`
read healthy throughout. Expiry, autotriage's skip summary and the scorecard
gauge all read the one function, or `over_bound` would be measured against
a different bound from the one expiry runs at. A human setting its status back to
`draft` reopens it: the reconciler strips the tag and `expired_ids` keeps it
released, so it is never expired twice. Never `grouped`, `umbrella` or
`needs-human` items, never a human's draft. Scorecard row 4 carries the open
self-spawned count and `over_bound`, which should read 0. Kill switch
`workers.sources.autocode.expire_spawns`.

**Clustering puts the split items back together.**
`scripts/automod/cluster.py` groups the open drafts by three signals already
on disk, deterministically and offline: cosine over the chunk-0 vectors qmd
keeps for the `backlog` collection (read through qmd's own bundled
`vec0.so` at `qmd/node_modules/sqlite-vec-linux-x64/`, falling back to the
live tree's copy because `node_modules` is not checked in; 0.12 s for the board; chunk 0 only, because mean-pooling pulls
long items toward the corpus centroid); shared file paths named in
backticks, by basename; and a common `parent`, parsed from the prose first
line and persisted to frontmatter once. A shared parent is an edge on its
own — #549's twelve children are one consolidation job whatever their
pairwise cosine, and a cut that demanded a cosine to confirm it dropped that
family entirely. A giant component is **peeled** into hub-centred groups of
at most 12, never trimmed (trimming dropped most of the board from the
output); a pair is a cluster. The optional pair-judge (the secondary,
priority 2, cached by body hash in `cluster_judgments.jsonl`) adjudicates
only ambiguous edges and an error keeps the edge. Quarantine is deliberately
not applied — its question is staleness, this one is sameness. The
`backlog-cluster` worker source runs it nightly ("nightly" = the output is
older than `min_age_seconds`, so a restart never doubles it up) and writes
`clusters.json` in the state dir; `round cluster --write` runs it by hand.
Since 2026-09-14 it also rebuilds a used-up file early — at least
`exhausted_min_age_seconds` (2 h) old, with nothing `select_cluster` would
take — and the ledger row carries `trigger: nightly|exhausted`;
`clusterable_items` leaves out ids a group triage already judged, so a
rebuild offers only fresh items (left in, they re-form the same groups and
hide the fresh items peeled in with them). The trigger: on 2026-09-13 the
night's 31 clusters were gone by mid-morning and group triage sat idle all
day. `round cluster --no-judge` prints without writing. Every path default
resolves at call time: a default bound at import made the first test run
write to the real state dir.
First live run: 53 clusters over 322 of 407 drafts, 200 pairs judged, 291
parents persisted.

**Group triage judges a cluster per run.** `autotriage` takes a cluster
before it takes a single item (`backlog.select_cluster`: re-validated
against disk, ids a group run already judged dropped, duplicate pairs kept
together, largest surviving cluster, `group_min_items` 2 /
`group_max_items` 4, 8 until 2026-09-14). One turn, `GROUP_PROMPT`, `GROUP_TRIAGE_SCHEMA` built
from `RETIRING`/`SURFACES` (no `maxLength`), per-item verdicts. Quarantine does
not apply: the question is consolidation, and a one-day-old item can be a
duplicate of last week's.

- `duplicate_of #t` → `done`, `duplicate_of` in frontmatter, a `stale`
  triage row. Chains resolve to the terminal survivor against the verdicts
  *as given* (resolving against the rewrites in progress let 4→5→4 come out
  as "duplicate of a keep"); a cycle or a target outside the cluster is
  `keep`.
- `stale` / `already_done` → as today.
- `fold` → `group: <umbrella>`, tag `grouped`, stays `draft`; ledger verdict
  `folded`, outside `VERDICTS` so `triaged_ids` does not count it as judged.
  A member is out of both pools and the reconciler parks it `draft` whatever
  else the ledger says.
- `keep` → an activity note, no triage row, and the id is released from
  quarantine so single triage reaches it.
- The **umbrella** the turn filed (tags `umbrella`, `spawned-by-triage`) is
  confirmed through `record_verdict` exactly like any confirmed item —
  `up_next`, `acceptance_clauses` on disk, ≤`MAX_CLAUSES` (6) — plus `members`. Two
  folds minimum: one fold is a keep, and an umbrella over one item is a copy. No umbrella on disk turns every fold
  into a keep and records `umbrella_missing`.

One `backlog_triage` row per member and one `backlog_group_triage` summary
(`judged: {id: verdict}`), so the scorecard, the status pipeline and
`triaged_ids` see ordinary verdicts. Unparsed degrades to `keep`, never to a
close; budget exhaustion is `incomplete` once and `abandoned` the second
time, writing nothing on the items. The first live run (c-6047a94c, eight
items, twelve turns, structured): three `already_done`, two folded into
umbrella #858, three kept. Kill switch
`workers.sources.autotriage.group_triage`.

**Implement stays one item per round**, so the gate, the review rung and
the rollback unit are untouched. An umbrella is an ordinary confirmed item
whose prompt carries `<member>` blocks (`_members_block`) and whose review
contract appends the
members as context under its own clauses. When it settles `met`,
`close_settled_items` closes every still-open member with "landed via
umbrella #u" and an `item_closed {by: umbrella}` event
(`close_members_on_settle`); `not_met`, `deferred` and no-outcome leave them
folded; `unnecessary` or `rejected` closes the umbrella but tags it
`needs-human` with the members still folded — a wrong `unnecessary` on six findings is the one
claim the loop should not make alone. `backlog.unfold_umbrella(id, reason)`
is the human escape hatch; `unfold_spent_umbrellas` applies it to every open
umbrella whose attempt is spent (§3.2d). Scorecard row 11 counts all of it; folds and
duplicates count as closures on row 4.

**Single triage pauses while the implement pool is full** (2026-09-13).
Triage confirmed 59 items on 09-12 and 28 by 08:00 on 09-13; `record_verdict`
moves each to `up_next` unconditionally and no code counted the depth, so 78
of 89 `up_next` items had never been attempted. After the cluster pick and
before `select_candidate`, `autotriage.execute` computes
`backlog.ready_confirmed` — the readiness filter `select_confirmed` used to
hold inline (up_next, not grouped, acceptance present, not human-only, not
spent), extracted so the gate counts exactly what autocode would take — and
`implement_pool_bound`: `max(implement_pool_floor, landed_items_trailing(7))`.
The trailing count is **distinct items** with a settled code landing or an ok
`vault_land`, not rows, because a re-offered item lands repeatedly (rows
overcount about 3x, #487). At or
above the bound the run was `skipped` with both numbers in the summary and no
ledger row; group triage kept running, since it is net negative on open
items. `implement_pool_floor` (20) and `spawn_cap` ride in the queue payload
like the budgets. On landing day it read 87 ready against a bound of 55.

**…and since 2026-09-14 it holds the confirmation instead.** Skipping the run
stopped triage's retirements with its confirmations — 23 `stale` /
`already_done` closes the day before, the loop's largest closer — and in the
gate's first ten hours the loop filed 6 items and closed 3, with ready (103)
too far above the bound (58) to reopen for days. Now the run always goes
ahead. When the verdict is `confirmed` (and not human-only) the gate is asked
again at record time (`backlog.implement_pool_full`, since a turn runs for
minutes); if full, `record_verdict(hold=True)` leaves the item `draft` tagged
`confirmed-held` and the ledger row carries `held: true`.
`backlog.held_confirmations` reads that row minus any later
`backlog_confirm_released`; `desired_statuses` keeps a held item `draft`;
`release_held_confirmations` moves held items to `up_next` oldest first while
`bound − ready > 0`, from the top of every triage run and from autocode's
housekeeping (which reads triage's config block, so a disabled triage cannot
strand them). A held item a human moved out of `draft` is released where it
stands (`reconcile_statuses` runs that first). Group triage passes `hold` to
`record_group_verdict` for its umbrella. `hold_confirmations: false` restores
the skip and releases everything held.

**One definition of the board's shape.** `backlog.board_health` returns the
open counts, a `draft` partition (grouped > needs-human > held > triaged >
quarantined > pool, each item once), `up_next`
(umbrellas/singles/never-attempted/ready/unready), 24 h and 7 d flow
(`board_flow`: `created` in, `completed` else `updated` out — `record_verdict`
now stamps `completed` on a close like the other closers; each stamp is read
in its writer's clock, `created` and a `completed`-less `updated` as local
time, `completed` as UTC), the open
self-spawned count and the pool bound. Three readers: the dashboard's backlog
panel (a `health` sub-object on its own 60 s cache, `by_status` left raw),
scorecard row 13 (board net flow, plus `spawn.triage_findings_appended`), and
the board steward's `<board_health>` block, recorded on its ledger row. No
announce: board health is a dashboard and scorecard number.

Triage polls every 15 minutes again (it was raised to an hour on 09-08 as
the second half of the quarantine fix, for a pass that filed two items per
item it read). It never opens a round, so it may overlap an autocode round
or its observation window; two pool slots and the KV gate arbitrate for the
primary. Autocode's own gate (`_loop_is_free`) is what keeps two rounds
apart: no worktree open, no promotion under observation (an `observing` one
is allowed with `automod.chamber` on, §3.2d), no rollback pending, checked at
enqueue and again at run.

### 3.2d Throughput: the loop must not idle between rounds

Measured over the week to 2026-09-14 (`promotions.jsonl`, `workers.db`,
`logs/server.err`): 137 rounds, 54 promoted, 48.3 h of autocode turns
running and **61.6 h idle between a run's end and the next enqueue** — 31.7 h
of landing plus observation window (46 landings, median 20.9 min), ~20 h of
an enqueue race (56 gaps, median 12.6 min), ~7 h of reaper grace (15 rounds,
median 26 min). And of the rounds that ran, the review rung refused 109 of 147
reviews. Five changes, each with a switch.

**Pacing.** Three idle sources, three fixes:

- *The coalesce race.* `enqueue_if_due` returned `DECLINED` only when
  `_loop_is_free` said no. When the model called `automod_abort` (worktree
  gone) and then spent one to three minutes on its finalizer, the loop read
  free while the round's queue row was still `running`, so the enqueue
  coalesced on `autocode:round`, the source returned None, and the pool
  stamped a full `interval_seconds`. A coalesced enqueue returns `DECLINED`.
- *Nothing woke the source.* A source with `REPOLL_ON_COMPLETE = True` has its
  `last_enqueue_check` back-dated to the epoch in `WorkerPool._worker_loop`'s
  `finally`, so the next 60 s scheduler pass asks it. Autocode opts in; it
  covers a `skipped` run that took milliseconds and a round shorter than the
  interval.
- *The reaper's grace.* See §3.2 item 3. The grace existed for the observer's
  ambient follow-up, which cannot come (with the observer off, and since IV R2
  with it on — the grace is `abandon_grace_seconds` now, default 0), and
  27 of 136 turns ended with the round open. `_run_and_record` calls the
  reaper (off the event loop) after the `finished` row and in the
  `TurnTimeout` branch, passing the session that just ended so its own
  wind-down is not read as busy; not on `infra_failed`. Housekeeping's 900 s
  pass stays the backstop. `land.running` is the gate marker's twin:
  `_land_detached` writes it with the child's pid before `automod_land`
  returns, `round.land` rewrites it with its own pid and clears only its own
  in a `finally`, a dry run never touches it, and a second landing of one round
  is refused.

**The chamber** (`automod.chamber`, **on**). `config.yaml` has carried
`chamber: true` since 2026-09-15 (`52958ffb`); `state.chamber_enabled` defaults
to false, so the switch is a config choice, and reading the code alone says
"off" while the box says "on". `_loop_is_free` refused
a new round for a promotion's whole window, though only `land` needs it — the
turn and gate touch the worktree and the canary ports, and triage and digest
turns already run on the live backend during observation. With the switch on
an `observing` promotion is free; `landing`, a rollback request, halt and
BROKEN are not. The next round's turn and gate (~33 min median) then hide the
observation window entirely (7a; 15 min until 2026-09-20), and only its
landing waits:
`promote.wait_for_settle`, called by `round.land` *outside* the automod lock
(round starts and arch-review commits take it) and before `wait_idle` pauses
the pool, polls `current.json` every 10 s for up to `settle_max_wait()` (the
larger observation window + 120 s slack; see 7a),
then asks halt, BROKEN and the rollback request again. Each way it ends
without a landing is an external `land_failed` (`waited_for_settle: true`),
so the item keeps its attempt; `promote`'s "still under observation" refusal
stays behind it for any caller that did not wait, and a moved `main` takes
the existing `_regate_after_move` path. Accepted failure mode: a rollback of
the observed promotion restarts the stack under the next round's turn, which
ends `infra_failed` and is re-offered as `infra`. The objection this was written against — a round waiting to land is exactly
what the turn-end reaper must not touch, and it wanted a few days of
`land.running` in production first — has been a live condition since 2026-09-15,
not a future one. §9.11's re-measurement of land failures is what grades it. True two-wide
concurrency was considered and not taken: five single-writer resources
(`current.json`, fixed canary ports, the worktree count, `S.Lock`,
`select_confirmed`) would need sharding, and two 150k-token turns contend for
one primary's KV pool.

**The clause budget.** The per-clause not-met rate was 13%, so six clauses
pass together ~43% of the time and twelve ~19%; first reviews by clause count
promoted 3/16 at ≤4, 21/52 at 5–8, 3/11 at 9+; 62 confirmations in the week
carried 9–12. `MAX_CLAUSES` 12 → 6, capped on all four parse paths (single
and group, regex and structured) through `cap_new_clauses` and again in
`record_verdict`, with `clauses_dropped` on the verdict row;
`SINGLE_MAX_CLAUSES` (5) is interpolated into the single prompt; each clause
ends with the test file that pins it (the grader downgrades a `met` with no
test node). A contract already **on disk** is read at `READ_MAX_CLAUSES` (12):
56 umbrellas carried 8–12, and capping the readers would grade a round on
half its contract, close the item on the half it met, and let `amend_clause`
write the truncation back. `group_max_items` 8 → 4.

**Spent umbrellas unfold.** Umbrellas were 56 of 92 `up_next`, 5 of 68 formed
had landed, and 156 members sat `grouped` — expiry-exempt, triageable by
nothing. `unfold_spent_umbrellas` (autocode housekeeping, before the
reconcile): an open umbrella whose outcome is `spent` and that carries no
landed marker is unfolded, closed `done` tagged `unfolded` with
`needs-human` removed, and a `backlog_umbrella_unfolded` row written. Members
are not re-clustered (`group_triaged_ids`) and self-filed ones stay
quarantined and expire; `grouped` stays in `EXPIRY_EXEMPT_TAGS`, because a
member of a live umbrella closed by expiry would be misattributed by
`close_settled_items`. No switch (`autotriage.unfold_spent_umbrellas` was
retired 2026-09-24).

**One automatic second life.** A spent attempt used to park the item for a human:
~35 a week, and 42 of the 67 a person reopened later landed.
`retriage_spent_items` (autocode housekeeping, after the unfold, before the
reconcile) sends an item back through *triage* — because what failed was
usually the contract — once. Eligible: outcome `spent`, latest row not
`started`, not an umbrella or member, no live promoted round and no landed
marker (a landed `met` item owing human clauses is a person's), fewer than
`RETRIAGE_CAP` (1) prior re-triages. It is moved to `draft`, tagged
`re-triage`, loses `needs-human` and `review-disagreement`, and gets a
`backlog_retriage` row with the refused round, the review's findings, its last
per-clause verdicts and `unmet_twice`; the refused `acceptance_clauses` come
off the item (front matter wins in `acceptance_clauses_of`) and ride the row
as `previous_clauses`. That row is a **mark**:
`retriage_marks` feeds `triaged_ids`, `confirmed_verdicts` (and through it
`held_confirmations`), `incomplete_counts`, `implement_outcomes`,
`review_events_for_item`, `last_review_all_met` and the review rung's
`prior_reviews`, which all ignore rows at or before it; `released_ids`
includes it. The item is therefore untriaged, unattempted and unquarantined,
and oldest-first puts it near the front. Single triage's `<origin>` carries a
`RE-TRIAGED` line and its prompt says: a new contract without the
twice-refused clauses, within the cap, or retire. The second spend leaves a
`decide` entry for the owed-check job (§3.2k), which reopens, reopens with the
refused clause reworded, or closes. `implement_outcomes` also resets its
attempt count at a `reopen_item` now — it reset only the latest row, so a
reopened item's first new round could already be past every re-offer cap. A
review disagreement is announced to no one: until 2026-10-05 it said "#N needs
you" once the re-triage was used up, and the `review_escalated` row now names
its `decider` (`retriage` or `owed-check`) instead. Switch
`workers.sources.autocode.retriage_spent`.

**The reconciler's spent park reads the same two rules** (2026-09-24). It
used to hand every spent item to `draft` + `needs-human` the moment the ledger
said `spent`: an item `items_with_unfinished_rounds` names now stays
`in_progress`, and one whose second life is owed
(`backlog.second_life_owed`, not waiting on an open deferral target) goes to
`draft` untagged. 95 of a week's 103 hand-offs had been undone, median 13 min;
replayed, 72 are withheld and none that stuck.

**What the first review of this section found** (same day, before landing).
`spent` is not "over": `implement_outcomes` reads it for a turn in flight, for
a round whose landing is still waiting for idle or re-gating, for an observed
round and for a promotion the settle sweep has not reached. The unfold pass had
no guard at all and would have closed nearly every umbrella under its own
round; re-triage guarded only two of the shapes. `items_with_unfinished_rounds`
is the one guard both read. `implement_history` drops a `started`/`skipped`
pair (a landing drain refused the turn) so a turn that never ran is not a
spend. `desired_statuses` keeps a marked item `draft` until a post-mark
confirmation, or a reopen or a raced landing would have stranded it in
`up_next`. The re-triage mark clears the refused contract from the front
matter. The review-disagreement escalation had run before the `finished` row,
read an empty detail and never fired; it runs after it. The enqueue asks the
queue for a live round row (`WorkQueue.has_live`) before the two-second board
walk. With the chamber, a wait that ends with `current.json` clear but no
`settled` row for the commit waited on is a rollback, not a settle, and
preflight rebases `--onto <live> <base>` (`W.rebase_onto(upstream=)`) so a
reset-away base is never replayed. Smaller: dropped clause text is kept (row and item), the writers
coerce string `tags`, a zombie child's marker reads dead, the reaper reaps
nothing when it cannot read the session snapshot, and a YouTube filing merged
into another item verifies.

**youtube-eval is loop output** (Alan, 2026-09-14). `EVAL_SPAWN_TAGS`
(`youtube-eval`) is in `LOOP_SPAWN_TAGS` (expiry, gauge) and in what
`quarantine_tags()` returns, with `SPAWN_TAGS` itself unchanged; the MCP dedupe merges a
`youtube-eval` write like a `spawned-by-*` one. Readers call
`quarantine_tags()` / `loop_spawn_tags()`, which honour
`workers.sources.youtube-digest.loop_spawned`. 125 were filed in the week and
101 were open. Quarantine as well as expiry, because a confirmed eval item
would become `confirmed-held`, which expiry exempts. The scorecard gauge now
coerces tags through `normalize_tags`, since the digest has written them as a
string.

**Idle between turns (2026-09-27).** Over 09-25..27 autocode was busy 37% of
the wall clock and autotriage 13%. There were 70 drafts on the board and
nothing confirmed. Three causes, each fixed and pinned in
`tests/test_loop_duty.py`:

- Autotriage ran one ~2-minute turn per 900 s whatever was waiting. It now
  looks again after `retry_seconds` (60) while it has work and the implement
  pool has room (`autotriage._has_work`). A full pool or an empty board keeps
  the interval, which is the 09-16 lesson of 39 held confirmations. Its depth
  is 2.
- Autocode slept a full interval when nothing was confirmed. It now declines,
  which means a retry after `retry_seconds`, so a fresh confirmation starts a
  round within a minute.
- A parked draft was out of every pool until a person removed the tag. It is
  now `triage_pool`'s fallback: offered only when nothing unparked waits.

### 3.2e The sweep: switching gears to read the whole board once

**The measurement (2026-09-15, 7 d of `promotions.jsonl` and `workers.db`).**
The board held 560 open items. Triage was not the slow part: 50–66 single runs a day at 216 s each, 73%
`confirmed`. Implement was: 178 rounds ended, 57 promoted (32%), the first
review refusing 74%, 88 h of 168 h idle between implement turns, ~10.6
distinct items landed a day (5 of them vault). Confirmations therefore
arrived ~3× faster than landings — 156 confirmed items queued (87 ready, 69
held), 64 of 88 `up_next` never attempted — and the board could not be
"caught up" by implementing. Two structures made it worse: 56 of the 88
`up_next` were umbrellas, every one with 8–12 clauses from before
`group_max_items` fell to 4, landing 5 of 27 rounds against 52 of 151 for
singles, with 158 members folded under them; and 82 quarantined drafts had
never been read by anything, because quarantine's only exits were
clustering (exhausted), a group `keep`, a human, and expiry — 27 were due to
close unread within 24 h, 29 of the 82 were `youtube-eval` ideas. Expiry,
the bound §3.2c added, had become the mechanism by which the board lost
sight of work.

**The shape.** "Caught up" means every item read and ranked by a reader,
within days, and the loop then working the best items first while the long
tail waits in the open. Four moves, each with a switch:

- *Sweep mode* (`workers.sources.autotriage.sweep`: an absent key means off,
  and `config.yaml` has carried `sweep: true` since 2026-09-27 — the pool is
  being swept, as the counts in §3.2e and §12.3 show). While
  `backlog.sweep_pool` is non-empty, `autotriage.execute` takes
  `sweep_batch` (8) items in one turn before it considers a cluster or a
  single item. The pool is every open `draft` or `up_next` item not yet
  swept or parked, not grouped, not an umbrella, not `needs-human` or
  `expired`, and not in a batch abandoned twice — quarantine does **not**
  apply, since reading a self-filed item once is the point; never-judged
  items first, then oldest. `SWEEP_PROMPT` asks one question per item —
  is it dead? — answered from the text or one cheap check, and otherwise
  `keep` with `worth` (high / medium / low, the rubric in the prompt) and
  `size` (small / medium / large). The turn runs under `SWEEP_DISALLOWED`
  (no `Edit`, `Write`, `backlog_write_task`, `vault_write`, `Task`, the
  automod and autonomy tools), so it is read-only by construction rather
  than by instruction, and it files and appends nothing. `parse_sweep_verdict`
  reads the finalizer's `SWEEP_SCHEMA` object or the `SWEEP_VERDICTS:` block;
  an unlisted member is **not** filled in as `keep` — it stays unswept and is
  offered again, because a rank the turn never wrote is not a rank.
  `record_sweep_verdicts` writes retirements through `record_verdict` with an
  ordinary `backlog_triage` row (`sweep_batch` on it), so `triaged_ids`, the
  status pipeline and the scorecard see a normal close; `duplicate_of` may
  name any open item on the board, resolved by `_resolve_duplicates` with
  the open external targets treated as members, and a closed, parked or
  missing target makes it a `keep`. A `keep` writes `worth`/`size` and the
  `swept` tag; a `low` draft is also `parked`. A `low` confirmed item is only
  ranked — the implement order sorts it last — because parking a
  confirmation would fight the reconciler. The summary row is `backlog_sweep`
  (`batch_id`, `judged`, `ranked`, counts). A batch that reaches no verdict
  block is `incomplete` once — the same batch is re-selected, its items
  being still unswept — and `abandoned` the second time (`item_ids` on the
  row, read by `sweep_abandoned_ids`), after which those items are left to
  the ordinary passes.
- *Parked replaces expiry as the exit.* `parked` is out of `select_cluster`,
  last in `triage_pool` (its fallback, so `select_candidate` reaches it when
  nothing unparked waits), its own `draft` bucket in `board_health` and on the
  dashboard, and in `EXPIRY_EXEMPT_TAGS` with `swept`. It holds nothing for a person. Expiry
  (`expire_spawns_after_days`) went 7 → 30 the same day and reaches only
  what the sweep has not read.
- *The rank orders every pool — under the human's priority.* `Item` carries
  `worth`, `size` and `clause_count` from front matter; `rank_key` is
  (worth, size) with unranked between medium and low. Since 2026-09-16
  `priority_key` (the item's `priority`: high, medium, low; anything else
  low) sorts ahead of it everywhere, on Alan's rule that the pace is
  tolerable if the tag is honoured. `select_candidate` sorts by live
  blocker, priority, rank, age; `select_confirmed` by priority, near tier,
  rank, clause count, then the existing keys; `release_held_confirmations`
  fills room by priority then rank; `sweep_pool` by never-judged, priority,
  age; `select_cluster` takes the cluster whose best member has the highest
  priority, largest among equals, and keeps high members through the trim.
  Across the two triage pools, a single candidate that outranks every member
  of the cluster group triage would take runs first (`priority_beats`, in
  `autotriage.execute`; the cluster is the fallback if the depth gate pauses
  single triage). The default on both writers is `low`, so a value nobody
  chose never outranks one somebody did; `round priority-backfill` wrote it
  onto the files that had none.
- *A `high` item is picked up next* (`is_high`, `select_urgent`). Alan's
  ask: submit a high item and have it taken next. In triage it goes ahead
  of a sweep batch (`sweep_pool` never lists it), ahead of any cluster,
  ahead of a live blocker, and past the depth gate's pause with holding
  off; its confirmation is never `held` (on 2026-09-16 the pool read 73
  ready against a bound of 73, so a held high would have waited for
  never), and `release_held_confirmations` moves a held item a person
  raises to high without waiting for room. In the implement pool it is
  first by `priority_key`, and **within `high` the newest goes first**
  (`recency_key`), the sweep's rank, the contract length and
  fresh-before-re-offer not applying: the board carried 87 open highs that
  day, 17 ready, most months old, and oldest-first would have queued the one
  just raised behind all of them — and on 2026-09-17 the fresh-first key
  alone put that item, re-offered with its branch, 27th behind 26 untried
  highs. Only the near tier precedes recency (a high one fix cycle from
  landing).
  Latency is one autotriage interval to the contract, then the next round.
  `round priority-backfill --reset-open` is the stronger reading of
  "default low for existing items": every open item written `low`, the old
  value in its activity line, so the high tier starts empty; human-only.
  `tests/test_autotriage.py` ("picked up next") and
  `tests/test_backlog_priority.py` pin it.
- *Swept ids are in `released_ids`*, so a swept self-spawn enters single
  triage. The single prompt's `<origin>` says the sweep's rank so the
  contract fits the size. *Item class (2026-11-22).* Single triage also states what kind of work a confirmed item is — `class: improvement | fix | maintenance | simplify`, plus `metric:` for an improvement — and `select_confirmed` reads it inside one priority band, after the near tier and ahead of the sweep's rank, never within `high`: `automod.selection.prefer_improvement` (ships false) puts an improvement that names a metric first, and `automod.selection.net_lines_budget` (ships null) puts `simplify` items first while the recorded weekly net non-test growth (scorecard row 18, read from `scorecard.jsonl`, never from git) is over it. A `simplify` round's net non-test Python lines removed are recorded by `preflight`, observe-only. All of it is `scripts/automod/item_class.py`; long version in `architecture/backlog.md` "Item class".
- *2026-09-17, what #1199's three rounds taught.* (1) A worker turn may
  not restart or stop an engine or a service: `app/harness/service_control.py`
  is the fourth check in `safety.check_bash_command`, keyed on the session
  id like `_tool_sandbox`, parsed like `protected_paths`, read-only verbs
  allowed, chat sessions never refused. (2) A tool-opened round no implement
  row names is an orphan: `round_start` carries `opened_by` and `session_id`,
  and `reap_abandoned_rounds` has a second pass that aborts one whose opener
  is quiet after `ORPHAN_ROUND_MIN_AGE_SECONDS`. (3) The implement prompt:
  a review refusal with fewer than 25 iterations left is `automod_abort`,
  never an edit or a `land`. (4) The triage prompt: a clause pins the
  change, never an invariant the tree does not already hold.
- *Autocode can yield* (`workers.sources.autocode.yield_to_sweep`, ships
  off): `enqueue_if_due` returns `DECLINED` while `sweep_pending` > 0, so
  the sweep runs back to back rather than in the gaps the round hold
  leaves it. It ran on for the sweep's first three batches (22:24–22:50Z)
  and was switched off on Alan's rule that an autocoder round runs 100% of
  the time. `autotriage` is exempt from the round hold instead
  (`workers.round_hold.exempt`): a sweep batch is ~40k tokens beside a
  round's ~150k on the 692k FP8 pool, and the KV gate still holds it over
  60% median KV. Measured before the change, 88% of the previous 24 h had
  an implement turn in flight, across 21 gaps with the largest 22 min.
- *Umbrellas.* `form_umbrellas: false` on autotriage appends
  `NO_UMBRELLA_RULE` to the group prompt and records a `fold` as `keep`
  with no umbrella confirmed, so group triage still closes duplicates and
  retires the stale while the pool is over its bound.
  `unfold_oversized_umbrellas` (`round unfold-oversized`, `--min-clauses 8`,
  `--dry-run`) unfolds every never-attempted open umbrella with at least
  that many clauses and closes it `done` tagged `unfolded`; a member's
  `folded` row is not a verdict, so it goes back to `draft` untriaged where
  the sweep reads it, and it does not re-cluster (`group_triaged_ids`). An
  attempted, landing or landed umbrella is not touched.
- *Umbrellas back on* (2026-09-16, `autotriage.form_umbrellas`). Measured
  after the sweep (rounds since 09-11, hours from `round_start` to landing or
  abort): singles landed 30 of 96 rounds and closed 0.51 items per
  round-hour; umbrellas landed 5 of 21 and closed **1.47** per round-hour
  (the umbrella plus 2–3 members each, rounds no longer); YouTube-digest
  proposals landed 2 of 29, 0.13. Landing rate per round is the wrong gauge
  for a grouping change — count items resolved per round-hour. Two things had
  to change with the flag: a `keep` recorded while folding was off is not a
  sameness verdict (`group_triaged_ids(binding_only=True)`,
  `UMBRELLAS_OFF_SINCE`), or the sweep's runs would have struck 286 of 404
  open drafts from clustering for good; and the `backlog_group_triage`
  summary row now carries `form_umbrellas`.

`round sweep-status` reports `board_health.sweep` (`unswept`, `swept`,
`parked`, `worth`), worth × size over the open items and the last batches.
Sprint settings to undo when `unswept` reads 0: `autotriage.interval_seconds`
300 → 900; `form_umbrellas` back on once `implement_pool.ready` is under
`bound`. `tests/test_backlog_sweep.py` pins the pool, the parser, the
recorder, the rank ordering in all three pools, the yield, the umbrella
switch and the unfold. Since 2026-11-22 a sweep does not retire an item whose round is running, and an abandoned batch stays abandoned across the ledger's 14-day fold (`sweep_verdicts_not_mid_round`; §12.2 rows 3 and 5).

### 3.2f Depth: more than one round, more than one triage turn

Added 2026-09-17. The measurements that prompted it, over the seven days
before: 191 implement turns (median 24.3 min; two gate runs per round at
~8.5 min of `tests` + `review` each), 66 landed, 68.2 h idle between turns,
worker pool occupancy 0/1/2 jobs for 24% / 43% / 32% of the window at
`slots: 2`. Review refused 134 of 206 graded attempts: 61 with an unmet
clause, 27 with every clause met and only a skip-pattern precheck blocking.

| what | where | rule |
|---|---|---|
| depth | `workers.sources.{autocode,autotriage}.max_inflight` | claim cap, slot keys, tolerated worktrees; 1 when absent |
| slots | `workers.slots` | ≥ rounds + triages + 1 |
| landings | `round._land_lock` | queued, one at a time; chamber re-checked after the lock |
| suite, canary ports | `state.GATE_TESTS_LOCK_PATH`, `GATE_CANARY_LOCK_PATH` | queued per gate, `Gate.SERIAL_MAX_WAIT`; `review` overlaps |
| landing vs the other turn | `promote.wait_for_rounds` then `wait_idle` | phase 1 pauses nothing; `landing` state holds new rounds |
| idle budget | `automod.landing.idle_max_wait_s`, `idle_hard_max_wait_s` | budget burns only while the pool is empty |
| turn → round | `autocode._round_opened_since` | by `session_id` / `item_id`, not by time alone |
| triage selection | `backlog.claim_for_triage`, `autotriage._claiming` | in-memory claim under an `asyncio.Lock` |
| skip precheck | `review._skip_is_conditional` | conditional → advisory; unconditional → blocking |
| external landing failure | `backlog._external_budget_left` | capped on its own count |

Alan's call on 2026-09-17: 2 and 2 while the board is caught up, 1 and 1
afterwards. What the rows above mean in practice:

- **One number, three uses.** `max_inflight` sets the claim cap, the queue
  rows offered (slot keys `autocode:round`, `autocode:round:1`; slot 0 keeps
  the bare key so a row queued across the landing restart still coalesces),
  and how many owned worktrees `_loop_is_free` tolerates. `workers.slots`
  below rounds + triages + 1 queues a scheduled task behind them. A change
  needs a backend restart.
- **Landings queue rather than die.** A second landing used to die on
  `LockHeld` with a gated round; it now waits on `round._land_lock` and
  re-checks the chamber AFTER taking the lock, because the winner's promotion
  was written while it waited. The suite and canary locks are
  `gate-tests.lock` and `gate-canary.lock` in the state dir (the drill reuses
  the canary ports): a port collision would have spent a review attempt on a
  round that did nothing wrong.
- **Phase 1 of a landing runs in `round.land` BEFORE the automod lock, never
  inside `promote`.** `round start` takes the same lock, and the first
  concurrent landing held it while waiting for a turn that then got
  `LockHeld` from `automod_start`: #1204's landing sat 15 minutes on #1210's
  turn, which gave up having done nothing (Lloyd's own #1215). What keeps a
  NEW round from starting during the wait is `autocode._rounds_about_to_land`
  — a passed `gate.json` or a live land marker on an open round — because
  `current.json` does not read `landing` until the promoter is running;
  #1204's gate passed at 17:03:34 and the free slot was claimed at 17:03:53.
- **Rounds get 250 iterations, and are told so.** 26 of 176 finished turns in
  the week died at `max_turns`; #1210 spent 151 in 23 minutes of steady
  9-second steps with 37 minutes of clock left and no gate run. The wall
  clock is the bound that means something (`agent.max_turns_ceiling_worker`
  300). The pacing block had been formatted with the code default rather
  than the payload's budget.
- **A turn is credited with its own round.** `_round_opened_since` took the
  latest `round_start` since the turn began; with two turns that is the
  other one's, and a `finished` row naming it hands the reaper a live round.
- **Triage claims what it reads.** A triage turn writes nothing on its item
  until it ends, so a second run's selection would take the same item,
  cluster or sweep batch. The claim is in memory because both runs live in
  the backend (a restart that loses it kills the turns too); `triage_pool`,
  `sweep_pool` and `select_cluster` honour it, and a cluster with any claimed
  member is skipped whole, or what is left of it forms a second group over
  the theme the first is filing an umbrella for. Selection spans several
  awaits, so `_claiming` is held from the top of `execute` until the claim.

Three things that cost #1199 and #1204 the night of 2026-09-17, fixed with it:

- **A conditional skip is advisory.** 27 of the week's 134 review refusals
  had every clause graded `met` and were refused by the `pytest.skip` /
  skip-marker patterns alone — a `live_vault` test skipping without a vault,
  a loader test skipping without libyaml — while the grader, reading the
  same line, called it advisory. #1204 was refused three times that way at
  five of five met. `skipif`, and a `pytest.skip(` whose nearest shallower
  line opens a branch, go to the grader as advisory; a bare
  `@pytest.mark.skip` or a skip as a test's first statement still blocks.
- **The idle budget does not burn on a pool job.** #1204 then passed all
  nine rungs and its landing gave up at 900 s with `harness_runs=1`:
  scheduled task #74, ~37 min every night, finished 112 s later. With the
  pool paused a job in flight is a bounded wait, so `idle_max_wait_s` counts
  only time the pool is EMPTY and the backend still busy (a chat turn, a
  leaked counter); `idle_hard_max_wait_s` (4500, above the longest worker
  `max_duration_seconds`; 9600 since autocode's cap went to 9000 on
  2026-12-24, §3.2g.1) bounds the whole wait. Those keys had been in
  config.yaml and read by nothing.
- **An external landing failure has its own count.** `external` was capped
  on the item's attempts, which #1204's refusals had already used, so a
  finished, graded change read as `spent` and went back to triage.
  `_external_budget_left` caps a `land_failed` on the item's external landing
  failures instead; a red tree is still capped on attempts.

What a second round costs: the second landing waits for the first's
observation window (the chamber), then rebases onto it and re-gates. So depth
2 is a pipeline, not a doubling — the gain is the gate time and the idle time
that now overlap another round's turn. Going back to 1 and 1 is two numbers
in config.yaml (and `slots` back to 3) and a backend restart; nothing else
changes shape. `tests/test_loop_depth.py` pins all of it.

#### What counts as an open round (2026-10-01)

The depth guard counts registered worktrees, and only the loop's own: a
directory under `~/lloyd-work` whose name starts `SM_` (a round, or the
rehearsal's `SM_<id>-drill`) or `review_` (a review or calibration checkout).
Anything else is logged as stray and never counted (`autocode._loop_worktrees`).

Until 2026-10-01 the test was "under `~/lloyd-work`". Worker sessions left four
scratch checkouts there (`1858-base` on 09-29, then `base1961`,
`check-1919-owed`, `check-1929-owed`). The first held one of the two slots for
two days; the second closed the other, and from 01:20 to 07:04 Pacific the loop
read "4 round(s) open, depth 2" with 58 items ready and nothing in flight. The
board went +52 in 24 h because inflow (owed-check follow-ups, triage
confirmations) kept running. It is the 2026-09-13 `/tmp/wt484` stall one
directory in, and the fix is the same shape: own by name, not by location.

The decline was also nearly invisible: logged once at INFO, then DEBUG. A
standing decline is now repeated at INFO every `DECLINE_RELOG_SECONDS` (1800).

### 3.2f.1 A landing killed from outside is not a verdict (2026-09-17)

#1179's turn ran `timeout 120 … -m scripts.automod.round land SM_…` in the
foreground of its own Bash instead of calling `automod_land`. A landing waits
for the backend to go idle and that turn was what kept it busy, so `timeout`
sent SIGTERM at 120 s. Python's default SIGTERM skips `finally`: the land
marker named a dead pid, nothing reached the ledger, the reaper closed the
round one second after the turn ended, and a change with nine green rungs and
a kept branch read as `spent`. Three layers, because each alone leaves the
next incident open:

| layer | where | rule |
|---|---|---|
| the Bash guard refuses it | `app/harness/service_control.py` (background sessions only) | `round land` in any spelling, `--dry-run` excepted, with a message that names `automod_land` and says to end the turn. A person's CLI landing is untouched. The old allow-list had `round gate && round land` in it |
| a signalled landing says so | `round._die_loudly_on_signal` | SIGTERM/SIGHUP become `LandingKilled`, after writing an external `land_failed` with `killed_by_signal`; `land`'s `finally` then clears the marker |
| gate passed, nothing landed, nothing recorded → `external` | `backlog.gate_passed_unlanded_rounds` | the round's last gate event is an ok `drill` (the ladder's last rung), with no promotion and no `land_failed`. Capped on its own count. The re-offer tells the round to resume the branch, gate, and call `automod_land`. Replayed over the live ledger it changes two verdicts, #1179 and an already-closed #1190 |

`tests/test_landing_killed.py` pins all three, the second with a real child
process and a real SIGTERM. (The handlers `round.land` installs are also why
a test's process must get them back — §4.3.) A fourth layer since 2026-11-22: a landing that raises before the merge with no `land_failed` written leaves a `land_refused` row, which is a record and never a verdict (`round._landing_raised`; §12.2 row 1).

### 3.2g Between the gate and `main`: a finished change is not lost

Added 2026-09-18, from one day read end to end: 22 rounds, 12 promotions, no
rollback — and **250 of that day's 994 implement minutes (25%) spent redoing
changes that had already passed every rung**. Six rounds passed their gate and
were then thrown away, by three mechanisms; and two items were closed
"tried it and rejected it" minutes before their changes promoted. None of it
showed as a failure anywhere: each lost round was re-offered, and landed.

**The gate outgrew the turn.** `backlog.gate_duration_stats` is the measure:

| day | full gates | median (s) | p90 | `tests` rung | `review` rung |
|---|---|---|---|---|---|
| 09-12 | 6 | 311 | 354 | 153 | 158 |
| 09-14 | 32 | 483 | 674 | 231 | 241 |
| 09-16 | 26 | 692 | 841 | 343 | 330 |
| 09-18 | 23 | 995 | 1234 | 476 | 401 |

The suite went from ~4,900 to ~5,830 tests and runs serially (no single hot
test: the slowest is 12 s); at depth 2 the second gate queues 400–470 s for
`gate-tests.lock`; the grader shares the primary with four turns. The turn's
clock stayed 3540 s, and the prompt still said "the first `automod_gate` by
minute 30; after minute 40 start nothing you cannot gate", written when a gate
took five minutes. The four rounds the clock cost opened their gates at minutes
37, 40, 42 and 45 — each as told. Three turns ended with the gate still
running; it passed 1, 5 and 7 minutes later. The fourth saw the pass with 146 s
left and obeyed the 90% anchor's "stop calling tools".

| what | where | rule |
|---|---|---|
| a passed gate whose turn is over is **landed** | `autocode._land_if_passed`, from `reap_abandoned_rounds` | gate `ok` at the commit the worktree still holds; the turn did not end on `unnecessary`/`rejected`; no `promoted`/`land_failed`/`land_rescued` row yet; not halted, not BROKEN, enabled. Ledger row `land_rescued`. Switch `workers.sources.autocode.land_passed_gates` |
| one definition of "start a landing" | `round.land_detached(round_id, by=)` | the checks, `spawn_detached`, the marker with the child's pid — `automod_land` and the reaper both call it |
| the reaper keeps up | `autocode.enqueue_if_due` → `_reap_quietly` | also on every look the loop declines (`retry_seconds`), not only at turn end and with housekeeping: a gate that finished after its turn sat up to 900 s, holding the other slots through `_rounds_about_to_land` |
| pacing is measured | `autocode._pacing_marks` → `{gate_minutes}`, `{first_gate_by}` | median for "a full gate takes about N minutes now"; `first_gate_by = clamp(turn − 1.5 × p90 − 5, 10, 30)` — the slow gate, one refusal, the half-length re-gate. 09-18's ledger: 16 and 23 |
| gate late rather than not at all | the prompt's pacing block | "commit and gate, however late: a gate that passes after your turn ends is landed by the loop, a refused one comes back with its findings"; "when a gate passes, `automod_land` at once"; "run the tests you changed, never the whole suite — the gate runs it" (22 turns launched the full suite 31 times that day; one slept 12 minutes on it) |
| the tool says how long | `automod._gate_minutes_note` in `automod_gate`'s RESULT | never in the tool's description: that is part of every turn's cached prompt prefix, and a number that moved with the ledger would re-prefill every session |

This is #278's rescue, made deterministic. That round died at its cap with the
change written, and the Inner Voice observer sent "if the gate passed, land it"
into the session. Cut 1 of senses-not-supervision (09-12) switched the observer
off for unattended turns and replaced its stall, budget and context nudges with
deterministic anchors — but not that one.

**Work nobody gated is gated, not destroyed (2026-09-25).** The two rescues
above cover a round whose gate passed and one whose grader was unreachable.
The largest loss was neither: in the week to 09-25, 139 of 489 rounds were
aborted as "implement turn ended with the round still open, no gate or
landing" — 100 on `stop`, the model writing its report with the change in the
worktree — and 39 more after a review refusal the turn fixed and never
re-gated. The abort is `git worktree remove --force`, so what the turn had not
committed was deleted, not kept on the branch. `autocode._gate_if_ungated`
runs after the other two:

| rule | detail |
|---|---|
| commit the leftovers | `worktree.commit_pending`: `add -A` (ignores honoured), one commit naming the reaper |
| gate what no gate judged | a change against the run spec's base AND no `gate.json` naming the commit the worktree now holds |
| land a pass at once | `round.gate_detached(..., land_on_pass=True)` → `round gate --land-on-pass reaper` → `land_detached` + a `land_rescued` row; the unreviewed re-gate uses it too |
| once | `gate_rescued` with `kind: ungated`, `UNGATED_CAP` 1: a refusal is then an ordinary verdict, closed and re-offered with findings |
| never | an item verdict (`unnecessary`/`rejected`: nothing committed either), a round something tried to land, a stopped loop. Switch `workers.sources.autocode.gate_ungated` |
| the item closes on the review | `backlog.ungated_rescued_rounds`: the turn's outcome predates every gate, so `settled_landings` and `implement_outcomes` take the review rung's all-`met` grading in its place; a review that did not vouch for every clause leaves the turn's word standing |

**The next item continues in the last round's session (2026-09-25).** Every
round started cold: a fresh session, the ~55k-token prompt, and a median 64
tool calls before its first gate, much of it re-learning what the previous
round on the slot had just used. `autocode._warm_session` hands the next item
on a slot (`QueueItem.dedup_key`) the previous turn's session when that turn
ended on `stop` with its item decided (`continuable` on its `finished` row: a
landing seen, a vault commit, or an item verdict), finished within
`continue_within_s` (1800), the session has carried fewer than
`continue_max_items` (3), nothing runs in it, and its history rebuilds under
`continue_max_history_tokens` (60k; measured 20–55k, since stored tool
results are 2 KB pointers). The prompt is prefixed with a `<next_item>` block
(the previous round is the loop's now; nothing concluded about that item is
evidence about this one) and is otherwise the full implement prompt.
`run_prompt_in_session(session_id=)` posts into the existing session. Still
one round per item and one turn per pool job, so every per-round invariant
holds. Ledger: `slot`, `chain` and `continues_session` on `started`, `slot`,
`chain`, `continuable` on `finished` — compare chained and fresh rounds on
iterations to first gate and landing rate before widening it. The session
keeps its first item's title. Switch `workers.sources.autocode.continue_session`.

**A change to who may call the aggregator must list its callers by
`mcp_servers:` URL too.** #1053 missed `app/mcp_discovery.py`, which never
names the port; the Tools page and one LIVE-service test went red on `main`
the moment it landed, and its own gate could not see it.

The reaper's 20-minute grace no longer follows `autocode.inner_voice`. It
waited for the observer's post-turn follow-up, which R2 of the IV plan retired
(the observer's one LLM judgment is now the terminal review, before the turn
ends), so switching the observer back on for autocode would have held every
round open for a rescue that cannot come. `abandon_grace_seconds` (default 0)
is its own key now.

**A model that misreads a pass.** Four rounds in four days were aborted by
their author 20–90 s after passing every rung, each reporting a refusal that is
on no ledger row: #1131 (09-15, "both review attempts spent" on a 5-of-5 pass),
#1190 (09-16, "review refused clause 4" on a first-attempt pass and a green
rollback drill), #1053 twice (09-18, quoting "REVIEW refused: fixable
problems" — a phrase in no tool result of that session). The model had the
whole report each time: `transcript_entries.TOOL_RESULT_MAX_CHARS` clamps the
stored transcript, never what the model is sent, and the spill threshold is
50 kB against a 10–21 kB report. What it had was `gate.json` verbatim —
`"ok": true` on line five, and several hundred lines later the reviewer's
**advisory** findings, worded as a refusal's are ("cannot fail", "is still
grep-only"). `_gate_wait` added a `next` only for an external blocker, because
only that misreading had happened yet.

| what | where | rule |
|---|---|---|
| verdict first | `automod._with_headline` | `verdict` and `next` lead every finished report: PASSED → `automod_land` now; REFUSED at review → which attempt, and what that leaves; NOT JUDGED (external) → wait and re-gate; NOT GRADED; FAILED at `<rung>` |
| advisories are labelled | same | on a pass they move out of the review rung into `notes_that_did_not_block`, which says they did not block and are already on the item; preflight's `allowed` bucket (a second copy of `changed_paths`) is dropped |
| an abort asks first | `automod._abort_refusal` | refused once for a round whose gate PASSED at its current commit (`discard_passed_gate=true` to mean it), and always while the round's landing is running — `round.abort` removes the worktree. The CLI and the reaper call `round.abort` directly and are not asked |

**An item verdict from a round that is landing.** `unnecessary` and `rejected`
close the item at the end of the turn, and `parse_outcome` keeps them "as
stated whatever the clauses say". `rejected` was recorded twice in its first
two days and was wrong both times: #1242 (`landed: false`, no clauses, a
summary saying it "cannot state `landed: true` on evidence I do not have" —
its own `automod_land` was in flight) and #1053 (`landed: true`, four clauses
`met`, empty summary). Both landed. `close_settled_items` walks open items, so
neither landing reached its item, and had either promotion failed the item
would never have been offered again. In a third turn that day the finalizer's
`summary` invented a review refusal while the review was still running.

| what | where | rule |
|---|---|---|
| the verdict carries its own evidence | `backlog.settle_item_verdict`, called by `autocode.execute` before the close | `unnecessary` stands only when nothing landed (the schema: "close WITHOUT a landing"), no landing is owed (`landing_owed` empty), and no clause of its own report says `met`. `rejected` stands only with a `summary` of at least `MIN_REJECTION_SUMMARY` (25) characters AND either nothing landed or a clause reported `not_met`; with nothing landed it is also refused when every reported clause is `met` (2026-12-24: 13 of 25 `rejected` closes all-time were finished, unlanded work from a capped turn — #4635 and #4651 passed both rungs minutes later). Either is refused when the ledger shows a landing and the outcome says `landed: false`. Acceptance re-derived from the clauses, `""` with none. `outcome_refused` on the `finished` row |
| what "landing" means | `autocode._landing_seen`, or a vault commit this turn made | the live land marker, `current.json`, a `promoted`/`land_failed`/`land_rescued` row, or `vault_commits` — never the turn's word |
| what "a landing was OWED" means | `autocode._gate_reached` × `not _landing_seen` | one `gate` row carrying the round's id means the ladder was walked over a committed diff, so the round owed a call to `automod_land`; if none was seen, `unnecessary` is refused, the owed landing goes on the item, and the reaper re-offers it. #3729's round `SM_20261103_100438` had `gate` rows and no landing row and its item was still booked `done` — the verb said already true and only the close reason said otherwise |
| the review stands in for a missing outcome | `backlog.code_review_outcome`, in `settled_landings` | the vault rule (§3.2b) for the other surface: newest graded review of the round, not blocking, clauses 1..n all `met`. A reported outcome is never overridden |
| said where it is read | `automod_land`'s result (`outcome`), the finalizer's own prompt | what `landed` means costs the length-bounded template nothing; the template gained one sentence — a clause is judged on the change, "never that it is not promoted yet" (two turns reported every clause `not_met` for a finished, gated change) |

What still stands: `unnecessary` with nothing landing and no landing owed (a
round that opened and never gated owes nothing — the guard keys on the gate row,
not on the verb), and `rejected` with its measurement — including a round that
landed its instrument and rejected the idea (`landed: true`, a clause not met,
the numbers in `summary`). A rejected change is meant to have no landing, which
is why the owed-landing guard is not applied to it.

The first cut of that check listed contradictions, and a third false `rejected`
walked through it the same evening: #982, a vault landing the vault review had
just graded 4 of 4 met, whose finalizer wrote `landed: true`, no clauses, and
the summary `"placeholder"`. Not empty; no clauses to be all met; and a vault
turn has no round for a landing to be seen on. All three were the structured
finalizer degenerating at the end of a long turn (333–865 tokens against ~1,000
for a real outcome), and a degenerate object is still schema-valid — so the
rule asks what a closing verdict SHOWS rather than what it contradicts.
Replayed over the ledger: three item verdicts ever recorded, all `rejected`,
all false, all refused; `unnecessary` has never been used.

**A deferral waits for what it deferred to.** `backlog._open_deferral_targets`:
`retriage_spent_items` skips an item whose last round deferred to a still-open
item. #1069 deferred to blocker #1242, was re-triaged 25 minutes later on a
tree that still had the obstacle, got a `human-only:` contract citing #1242 —
and #1242 landed two hours after that with nothing left to read #1069 again.

Scorecard row 9 counts `landings_rescued` and `item_verdicts_refused`. Tests:
`test_reaper_lands_passed_gates.py`, `test_gate_report_headline.py`,
`test_outcome_item_verdict.py`, `test_prompt_pacing_and_ordering.py`.

#### 3.2g.1 The turn clock and the gate after the turn (2026-12-24)

The 2026-12-23 review of `autocode` found 43% of rounds landing, and the main
cause was arithmetic: the turn had 3540 s, and one gate cycle took a median
33 min and a p90 56, all charged to the turn. Of the week's 53 reaper-abandoned
rounds with a `finished` row, 44 had a gate in flight when the turn ended and
50 had their deciding gate event after the `finished` row (a p50 of 79 min and
a p90 of 107 min from turn start). The last judged event was the round's own
tests failure in 22, a graded review refusal in 11, a review that could not run
in 9, a tests-rung `LockHeld` in 5, static in 3, and an external `land_failed`
in 2. The next round on the item was told only "ran out of clock".

| what | where | rule | switch (undo) |
|---|---|---|---|
| the clock | `workers.sources.autocode.max_duration_seconds` 3600 → 9000 | the human edit #5363 owed (fenced from rounds). Sized on the p90 full gate (4196.4 s by 12-22): `(cap-60)/60 ≥ 10 + 1.5·p90 + 5` needs ~120 min; 9000 gives 149. The turn timer (cap − 60), the budget anchors and `_pacing_marks` scale from it; `automod.landing.idle_hard_max_wait_s` 4500 → 9600 so a landing's wait for a sibling turn still outlives it | 3600 and 4500 |
| the resume arm | `autocode._resume_if_refused`, after the re-gate arm | `gate.json` refuses the clean worktree head, was written after the author's last turn ended, and its failed rung is the diff's own (not an external blocker, an unsound premise or the last review attempt) → a `resume` queue row; `execute` runs it as one more turn in the author's session (`run_prompt_in_session(session_id=…)`) with the findings, and always writes `round_resume_finished` (the round's new turn end). Parked while queued or running (`_resume_in_flight`); at most `resume_max_per_round` (2, fenced in `spec.CONFIG_LOOP_SOURCE_LEAVES`); never when the item would be `spent` anyway. Resumed rounds close on the review grading (`backlog.ungated_rescued_rounds`). 35 of the 53 were this shape | `resume_refused_gates: false` |
| a turn may end with its gate running | `guards.gate_running_after`, `turn_guards` round-open guard | the rail no longer says "call automod_gate" while one runs; it stands down, and a stall rescue says wait or end the turn | — |
| a refusal the author never saw is not a spend | `backlog._verdict_unseen` in `implement_outcomes` | a non-review own refusal that arrived after the turn (and any resume) ended is `incomplete`, on the same once-only budget, whether the turn stopped or timed out | — |
| the re-offer carries the refusal | `backlog._incomplete_carry`, `autocode._reoffer_verdict` | the `incomplete` detail names the rung, detail, new failures, review findings and `from_branch`; the banner says pass `from_branch` and answer that gate first | — |
| the same commit is not re-gated | `agent_mcp.automod._identical_tests_refusal` | `automod_gate` at a (base, head) the item's rounds were refused at by the tests rung with failures of the commit's own is answered from that report (`identical_regate_answered`); #5328's second round re-paid 4282 s for one node | `answer_identical_tests_refusals: false` |
| re-gate discipline | `autocode._regate_if_unreviewed` | due only `retry_after_s` after the report (`REGATE_DEFERRED` parks); `operator_hold` and `tests_lock_timeout` spend no `REGATE_CAP` re-gate, back off by doubling, bounded at 8; a tests rung's `tests_lock_timeout`/`suite_infra` is re-gated too. 3 of the week's rounds spent both re-gates under 70 s apart | `regate_unreviewed` |
| landing retries | `autocode._landing_retry_due` | while the newest `land_failed` is external, up to 3 landing attempts, 120 s apart | `land_retry_external: false` |
| abandon reasons | `autocode._abandon_cause`, `_review_note` | built from the event that last judged the round; a review that never ran is not "sent the round back" (9 of 20 were) | — |
| late-refusal rule | `autocode._late_refusal_rule` → `{late_refusal}` | in minutes (half the p90 gate + 5), not "25 iterations"; with the resume arm on, gate and end the turn | follows `resume_refused_gates` |
| pickup probe | `autocode._red_tree_settled_at_pickup` | a "still red" answer is kept per (item, live HEAD), so a re-offer does not pay it again out of the turn | — |
| finished report | `agent_mcp.automod._gate_wait` | opens with `running: false` and `finished_s_ago` | — |

Expected, not yet measured live: replayed against the ledger, 51 of the 53
deciding events fall inside a 9000 s turn, and 35 of the 53 would have been
resumed rather than abandoned. Tests: `tests/test_automod_ar_*.py`.

### 3.2h A landing must not starve the rounds beside it (2026-09-19)

Depth went to four rounds at a time on 2026-09-18, and that night's ledger
(18:00–08:00 PDT) shows what a landing cost the other three:

| | |
|---|---|
| rounds started / promoted | 44 / 19, no rollback |
| review attempts that could not run | 17 of 51 (16 `HTTP 503 … Lloyd is landing a code update`, 1 timeout) |
| minutes the backend spent draining | 189 of 840, in seven spans of 12–36 min; every other landing drained < 2 min |
| rounds aborted with the change finished and green | ~11 — #832 took five rounds, #800 four, #1250 #789 #874 three each |
| promotions that changed nothing either service had loaded | 9 of 19 |

**The cycle.** A landing arms the drain and waits for every turn in flight. A
sibling round's turn is waiting on its detached gate. That gate's review rung
needs a grader turn on the live backend, which the drain refuses with a 503.
Nothing moves until the grader's 420 s give-up — usually twice — after which
the turn, told "the grader, not the diff", writes its report and stops with
the round open, and the reaper aborts it. `wait_for_rounds` (§3.2f) exists to
keep a landing out of the drain while sibling turns run, and did not hold: it
took ONE unanswered 5 s probe of `/api/workers/status` as "the backend cannot
say" and went straight on. At 21:45:58 a post-session capture was on the event
loop; the drain armed at 21:46:13 beside three live turns and stayed armed for
24 minutes. Nothing recorded what the wait had seen.

Four changes, each with its own switch or none needed:

1. **The drain admits a review grader while something else is running**
   (`app/routers/automod.py::drain_admits`). Only a session the review rung
   minted (`source: automod-review`, a non-user platform), and only while
   `active_turn_summary()` is non-zero. The second half keeps the drain's
   guarantee: the promoter restarts after N consecutive QUIET polls, so a
   grader admitted onto a quiet backend could be the turn the restart kills,
   while one admitted beside a running turn resets the count and is itself
   counted until it ends. Admitting it can only shorten the wait — the landing
   is already waiting on the turn that is waiting on the grader. Fails closed.
2. **A round whose only failed rung was an unreachable grader is gated again,
   not aborted** (`autocode._regate_if_unreviewed`, ledger `gate_rescued`,
   switch `workers.sources.autocode.regate_unreviewed`). The sibling of
   `_land_if_passed` one step earlier: gate report at the commit the worktree
   still holds, exactly one red rung, `review`, carrying `external_blocker`;
   no item verdict; nothing has tried to land it; at most `REGATE_CAP` (2)
   times. The re-gate reuses what the ledger has for that commit, so it is
   the review's few minutes rather than a new 40-minute turn. A pass is then
   landed by `_land_if_passed` on the reaper's next look; a graded refusal
   closes and re-offers with its findings, as before. `round.gate_detached`
   is the one spawn, for the tool and the reaper both. While that gate or
   landing runs the item's outcome still reads `external` — a re-offer — so
   `backlog.items_being_gated_or_landed` holds it out of `ready_confirmed`:
   live markers only, never a bare worktree, which an abort that failed would
   leave behind for good.
3. **`wait_for_rounds` needs `ROUNDS_UNREADABLE_POLLS` (6, a minute) unreadable
   probes in a row** before it stops waiting, and `round.land` writes what it
   saw as `land_wait_rounds {ok, detail, waited_s}` either way.
4. **A landing that changes nothing either service has loaded restarts
   nothing** (`promote.restart_needed`, switch `automod.landing.skip_restart`).
   The drain, the wait for siblings and the restart exist so that what landed
   is what runs; when no changed file is a module the backend or the
   aggregator has loaded, what runs is unchanged by the merge. Python is
   judged by ASKING the two processes (`app/loaded_paths.py`, `POST
   /api/automod/loaded` on the backend, `POST /loaded` on the aggregator,
   inside its credential) rather than by directory, because the backend
   imports `scripts/automod/**`, `scripts/autoresearch/**` and `scripts/vault/`
   and a list would not have known about the next one. Everything that is not
   Python is an allowlist (`.md`, `tests/`, `architecture/`, `eval/`);
   `agent-services/**` always restarts (the guardian runs from a snapshot, the
   rest belongs to supervisord programs). It fails closed at every step — a
   server that does not answer, a wrong-shaped answer, an unknown path, an
   empty diff. A module imported lazily after the question loads the landed
   file, so it needs nothing; the promoter asks a second time after the merge
   to catch an import that raced it, and then drains and restarts late.
   On this path `round.land` does not call `wait_for_rounds`, `promote` does
   not pause the pool, arm the drain or take the restart lease, and the
   verification is "live HEAD is the commit and `/health` still answers"
   (`/health.commit` names the BOOT commit and proves nothing without a
   restart). The record carries `restart: false`, the `promoted` row
   `restarted: false` with the reason. The observation window, the settle and
   the LKG advance are unchanged — **except that the guardian does not blame a
   crash or an error spike on a promotion that replaced no running code**
   (`guardian.tick`, `unrestarted`): a crash reads "Service down, but no
   promotion to revert", and `evaluate_errors` is skipped. Data damage is still
   judged, since a changed script can be run by a job inside the window.
   `bless` accepts a served commit that differs from HEAD only by such paths
   (`_served_code_is_head`), as it already did for `.md`.

5. **What was held for the round stays held for its landing**
   (`WorkerPool._landing_in_flight`, `state.rounds_landing`). The round hold
   ended with the last round's turn, which is exactly when a waiting landing
   proceeds: the first landing under the changes above (#608) waited 430 s for
   a sibling turn, three held sources were released 25 s before it paused the
   pool, and it then waited fourteen minutes for them. A live land marker now
   keeps the hold engaged; exempt sources are unaffected. Asked at most every
   5 s; fails open. The ask walks every round directory (2,477 by 2026-11-05),
   so the claim path runs it on a thread (`pool._refresh_landing_probe`) and
   reads the cached answer: on the event loop it competed for the GIL with the
   dashboard's scan threads and held `/health` up to 13 s.

6. **A gated round that will restart nothing holds no slot**
   (`autocode._rounds_about_to_land`, `_landing_restarts`). The hold on new
   rounds exists so a freed slot does not start a turn the landing's restart
   would kill. A landing under 4 kills nothing, yet its passed gate kept every
   slot empty until it landed — up to a whole observation window behind the
   promotion before it. The verdict is `restart_needed(..., in_backend=True)`:
   `_loop_is_free` runs on the backend's event loop, so it reads its own
   `sys.modules` rather than requesting itself over HTTP, and gives the
   aggregator two seconds. Cached per `(round, head)` for two minutes; an
   unreadable report, no paths, no head, or a verdict that raises all hold as
   before. `tests/test_loop_depth.py`.

7a. **The observation window is two numbers, and both come from config**
   (2026-09-20, `promote.errors_window`, `automod.landing.errors_window_s` /
   `.errors_window_unrestarted_s`, defaults 450 / 120, and 300 / 120 since
   2026-09-24 — Alan's ruling with the land train, §3.2i). It was a flat 900 s
   constant, and on 2026-09-20 that was **13.5 h of a 24 h window** across 54
   promotions — while every rollback the window has EVER caused fired within
   5.5 minutes of the landing:

   | trigger | when | fired after landing | verdict |
   |---|---|---|---|
   | `error_rate` | 09-07 | 4 s | false positive (the landing's own restart) |
   | `crash` | 09-06 | 147 s | false positive |
   | `data_damage` | 09-10 | 262 s | the `bench_010` vault wipe, blamed on whichever promotion was observing |
   | `data_damage` | 09-17 | 327 s | a `.git` repack the file counter did not skip |

   The other five rollbacks in the ledger's history came from `promote_failed`
   (4, the promoter's own inline failure) and `regression` (1, detached since
   `a54ccda`) — neither needs a window. So 450 clears the longest signal ever
   observed with margin, at half the serialization, and a landing that
   restarted nothing gets 120: the guardian already skips liveness and the
   error rate for such a promotion (5 above), and what it still judges — data
   damage from a changed script a job runs — is a guard weak enough by
   construction (a nightly changed at 14:00 runs at 02:00) that shortening it
   costs nothing the window was really providing. Both are clamped to
   `[60, 3600]`: a window under a minute settles a promotion nothing judged and
   advances the LKG anyway, quietly turning "last known good" into "last
   landed", while above the ceiling the loop stops landing.

   `errors_window_s` had sat in `automod.landing` unread since that block was
   written — the same defect as the two idle keys found dead on 2026-09-17 —
   and `liveness_window_s` beside it named a `LIVENESS_WINDOW` constant already
   deleted as dead, so it is gone. `idle_quiet_polls` and `drain_ttl_s` are
   read now too. `S.landing_cfg` gained the `ledger_rows` mtime cache in the
   same change: config.yaml is 89 KB and `yaml.safe_load` costs **45 ms** a
   call, which the idle budget was already paying twice per landing and the
   window keys would have made six. The promotion record and the `promoted` row
   both carry `errors_window_s`, and `promotion_announcement` states the window
   it was given rather than formatting the constant.

   **The guardian is untouched by design.** It is a pinned stdlib-only snapshot
   that never imports from `scripts/`, so a shorter window reaches it only as a
   smaller `errors_until_ts` on the record; `tests/test_observation_window.py`
   asserts `ERRORS_WINDOW` appears nowhere in `guardian.py`, because a second
   copy of the number would move the promoter and leave the watchdog on the old
   one. No restage, no protected path, no drill.

   **Known and accepted: the LKG's `eval` slot goes staler.** `maybe_settle`
   folds `eval_last.json` into the LKG record only when it names the commit
   settling right then, and the regression check takes a **median 368 s** after
   the promotion (n=103 over the three days to 2026-09-20; min 339 s). At 900 s
   71 of those 103 landed inside their window and at 450 s 69 — the
   distribution is bimodal, so the restarted window costs almost nothing — but
   **none finished inside 120 s**, so an unrestarted promotion will not carry
   its own measurement onto the LKG. It carries the previous record's instead
   (`set_lkg` keeps `existing["eval"]` when handed None), so this is staleness,
   not loss: the check still runs, still writes `eval_last.json`, still records
   its `regression_check` row and still raises a rollback request if it finds
   one. Nothing reads the LKG's `eval` as a control input — the runner
   baselines each commit against `subject["parent"]`, never against LKG — it is
   a record shown by `round status` and `/api/automod`. The obvious fix, letting
   the runner write LKG itself, is what `maybe_settle`'s docstring refuses: the
   guardian being the only writer of `last_known_good.json` is what makes LKG
   mean *observed healthy in production*.

   The settle wait derives from the **larger** of the two windows
   (`settle_max_wait`), never the waiting round's own: what it waits on is
   somebody else's promotion. And it now records — `land_wait_settle`, with
   `waited_s` and `behind`, mirroring `land_wait_rounds`. A successful settle
   wait wrote nothing at all before, so the cost this change is about was
   invisible; scorecard row 14 carries both waits, because they have different
   fixes (the window's length, and depth) and the `promotion_gap` idle class cannot
   tell them apart.

7. **A landing that lost the race for a settled window waits out the
   winner's too** (`promote.wait_for_settle`, `SETTLE_QUEUE_CAP` 4). Landings
   queue behind an observed promotion; when it settles one of them lands
   within seconds, and the other used to be held to what was left of the
   FIRST window: `854144ab` settled 21:45:25, `0c15ba3d` promoted 21:45:32,
   and at 21:47:22 a green round was refused "still under observation after
   waiting 17 min" and reaped. It first happened the day landings got fast
   enough for two to queue. Each new promotion restarts the clock; every one
   queued behind must have a `settled` row, not merely have cleared.

Scorecard row 9 carries `gates_rescued`, `reviews_unavailable` (should fall to
near zero) and `landed_without_restart`. `tests/test_landing_review_deadlock.py`
and `tests/test_landing_without_restart.py` pin all four; `tests/conftest.py`
points the promoter's aggregator URL at the discard port as well as the
backend's, so an unstubbed test gets "restart", never production's answer.

### 3.2i The land train: a merge is a landing, a restart is a flush (2026-09-24)

**Why.** In the week to 2026-09-24 the loop had 58 idle hours, and 32 of them
were gaps around landings. Replayed from the ledger they decompose as: the
settle wait 5.3 h, chase re-gates 4.8 h, and **31.4 h of drain after the last
sibling turn ended** — `_land_lock` → `wait_idle` pausing the pool and waiting
out triage turns and scheduled jobs → restart → verify, median 4.5 min, p90
31 min, recorded by no ledger row. All 172 restarting landings ran with zero
implement turns in flight: `_rounds_about_to_land` held new rounds while
`wait_for_rounds` waited out the old ones, so the loop drained itself to zero
before every restart. The idle is `restarts × drain`, and only fewer restarts
move it. Capping `wait_for_rounds` would have killed ~91 turns a week and
recovered none of the drain; dropping the hold starts turns the restart then
kills.

**The model.** `promote` splits in two:

- **`merge_round`** — everything up to the fast-forward, as before: halt,
  BROKEN, the gated head, the denylist before and after a chase, the chase
  itself (`_regate_after_move`), overlapping live dirt, the squash. Then the
  merge, a `promoted` row carrying `deferred: true`, `restart_pending`, and
  `errors_until: null`, the regression runner, and an entry on
  `pending_restart.json`. No settle wait (an observed promotion is running
  other code; a merge changes nothing that runs), no idle wait, no drain, no
  pool pause, no lease, **no window**. The rollback point is still written
  before the tree moves: the entry is appended, verified, first; the flush
  drops an entry whose commit never reached `main`.
- **`flush_pending(reason, kill_turns=False)`** — today's post-merge block,
  applied to the batch: `wait_for_rounds` and `wait_for_settle` outside the
  automod lock (#1215's rule), then under it the pending list trimmed
  (`_live_pending`: settled already, or no longer an ancestor of HEAD →
  `pending_dropped`), the record written in state `landing`, `wait_idle`, the
  restart legs under the lease, and proof that `/health.commit` contains the
  newest batch commit and `boot_id` changed. The record then reads `observing`
  with `commits: [oldest..newest]`, `rollback_target` = the oldest entry's
  parent, `entries` (each commit's own paths and tree hash), and the kg/vault
  counts taken before the FIRST merge. `restart_flushed` carries the idle wait
  (`waited_s`), the rounds and settle waits, and the batch.

  Two shortcuts: nothing pending needs a restart → a `restart: false` record
  with the 120 s window and no drain; every restart-needed entry already
  contained in the running `/health.commit` (the guardian's rollback restart,
  a human's, a crash booted it) → no restart, the window opens on what is
  running (`already_live`). `kill_turns` (`round flush --now`) skips both
  waits; the pool is paused and every turn in flight dies and is re-offered.

**Triggers** (`promote.flush_due`): nothing pending needs a restart; the oldest
entry has waited `restart_after_s` (2700); `restart_batch_max` (4) need one; or
the loop is at a **natural gap** — no implement turn in flight, where today's
landings restarted anyway and the drain is cheapest. Never while a record is
`landing`/`observing`, a flush or landing runs, promotions are halted, BROKEN
or a rollback request is pending, and never a two-entry batch the staged
guardian cannot judge. Asked by the implement source on every look BEFORE the
free check (a flush wins the gap over the next round, and its marker then
holds it) and at every turn end with the asking turn's own slot row excluded
(`autocode._maybe_flush`), and by `round land` after a merge. The spawn is
`round.flush_detached`, which writes `flush.running` with the child's pid
before it returns. A human's `round restart` of the backend or aggregator IS a
flush while anything is pending (`restart_stack` → `flush_pending(force_restart=True)`),
or the restart would make pending code live without a window.

**Eager landings** (`promote.landing_is_eager`, which names the reasons): a
candidate venv, anything under `agent-services/`, or the train off. They take
today's path — wait for rounds, the chamber's settle wait, drain, restart —
and carry whatever the train holds: the record is stamped with the batch
(`_write_record`), the pending list empties, and `restart_flushed` is written
`by: land`. With the train off the batch is empty and every write is exactly
`S.write_verified(CURRENT_PATH, …)`: the landing path is unchanged.

**The interlock.** A guardian that predates this reads a batch record as one
commit with an older rollback target, and resets from the newest commit to the
oldest one's parent — over any foreign commit between. So
`state.guardian_batch_aware()` reads the STAGED snapshot
(`~/.local/state/lloyd-guardian/bin/gstate.py`, as text) for `BATCH_SCHEMA = 2`,
and while it is false `restart_deferred()` reads the flag as off. A guardian
change reaches the repo long before it is staged, and only the staged copy
decides what a rollback does. `defer_restart` ships **false**: land, restage,
run `rehearse --yes-i-mean-it --batch`, then flip it.

**After a batch rollback, landings go singly** for
`batch_suspend_after_rollback_s` (21600): every rollback this loop has
performed has been a false positive, and a batch rollback blames several
changes at once; re-landing them one at a time lets each be judged on its own
window, so a real regression, if there is one, is named alone.

**What waits on a flush.** `flush.running` is a landing to everything that
waits for one: `_rounds_about_to_land` holds every slot while it is live (and
no longer holds for a gated round that will only merge);
`WorkerPool._landing_in_flight` keeps the round hold engaged;
`bless` refuses while restart-needed entries are pending (HEAD is not what is
served); `round status` / `automod_status` carry `pending_restart` (entries,
ages, `flush_due` and why). Scorecard row 14's `waits` gains `flush`, and
`_duty_cycle` classes a gap holding `restart_flushed` with the promotion gaps.

**Failure.** Before the restart: the record is cleared, `flush_failed`
(`restarted: false`), the entries stay pending for the next trigger. After it:
the batch is undone inline by the guardian's own rule (`_undo_batch`: reset only
on an exact range, `revert_commits` otherwise), `rollback_succeeded` names every
commit, and if that fails the batch goes to the guardian as ONE request
(`request_rollback(commits=…)`), which escalates if it cannot either.

**Killed outright (a stranded `landing` record, 2026-10-26).** Neither
failure path runs when the process is killed. At 14:53 PT on 2026-10-26 the
host rebooted under a flush that had already merged #3399 and f6471e40, so
`current.json` stayed `landing`. The services came back on the merged code,
but every reader treats `landing` as "the promoter is mid-flight": autocode's
`_loop_is_free` refused every poll, `flush_due` and `_flush_locked` refused,
and the guardian, which skips a `landing` record (nothing deployed yet),
never opened the window that would have settled it.
`round._clear_dead_landing_record` covered only a landing killed before its
merge. For 2.3 days no round started, and 128 items stacked up in `up_next`.
`promote.release_stranded_landing` closes the gap. Both writers of a
`landing` record hold the automod lock for its whole life, so a `landing`
record read while the lock can be taken (without waiting) is stranded,
whatever pid or boot wrote it. It clears the record (`current_cleared`,
`requeued`, `not_in_main`) and puts every commit already in `main` and not
yet settled back on `pending_restart.json`; `restart` is assumed true when
the record does not say. The next flush then observes those commits like any
pending landing, and `already_live` spares the restart when they are
running. It is called at the top of every autocode look (before
`_maybe_flush`) and at the top of `_flush`, so `round flush` recovers too.

**Expected** (ledger replay): restarts 172 → ~60–95 a week, 20–26 of the 32
idle hours back, `land_wait_settle` gone for merges, no turns killed by the
loop. Watch the first night: `restart_flushed` count and batch sizes, row 14's
zero-turn gaps, `infra_failed` within 3 minutes of a flush (must stay 0), and
any `rollback_succeeded` with `batch > 1`. `tests/test_land_train.py`,
`tests/test_guardian_rollback.py` (batch), `tests/test_loop_depth.py` (train).

#### 3.2i.1 The chase outside the lock; a retryable failure keeps the round (2026-12-24)

From the 2026-12-23 landing review. Landing was safe and wasteful in one place:
the rebase-and-retest ("chase", `_regate_after_move`), a fresh full gate run when
live `main` moved after the round's gate. 19 of 70 landings in the week chased,
for 754 minutes, all of it holding the automod lock that `round start` takes
without waiting, so 471 of those minutes were the loop at zero turns. And a
landing failure the round did not cause threw the gated round away: the reaper
refuses a round with any `land_failed`, so a race or a lock timeout cost a whole
re-implementation (37 to 235 minutes each). Replayed over the live ledger since
2026-12-01: 45 chases, 7 `land_failed`, of which 6 were retryable kinds (2
fast-forward races, 3 tests-lock timeouts in the chase, 1 dirty-worktree
co-author refusal) and 1 a real rebase conflict.

**Retryable failures keep the round** (`merge_round`, `promote`). The chase
repeats while `main` keeps moving, at most `automod.landing.max_chases` (3)
re-gates per landing. HEAD is read again last thing before `merge --ff-only`; a
move there, or a fast-forward refused because HEAD moved, raises the private
`_FastForwardRace`, and `merge_round` chases again instead of failing. Any failure
before the merge puts the round's branch back on the head `gate.json` names
(`W.restore_branch`, an `update-ref` of HEAD): the squash and the reword run
first, so after a refused fast-forward the branch used to sit on a sha no gate
had judged, which the reaper reads as ungated. Every retryable failure is an
external `land_failed` with a `blocker_kind`: `ff_race` (gave up after
`max_chases`), `idle_timeout` (the idle or rounds wait), `drain_handshake` (a
turn or job started during the drain; the handshake was a bare raise before,
seen only as `land_refused`), `signal`, `dirty_worktree`, and for a failed chase
the failed rung's own kind when the gate wrote one (`tests_lock_timeout`,
`suite_infra`, ...; `_chase_blocker`). The reaper's retry of an external
`land_failed` (autocode, at most 3 landings per round) is what consumes them.

**The chase outside the automod lock** (`automod.landing.chase_outside_lock`,
on; `round._land_queued`). `round land` takes a second lock,
`land-queue.lock` (`S.land_queue_lock_path`, beside the automod lock), for the
whole landing, takes the automod lock (with the chamber's settle wait in front
of it for an eager landing) and calls `promote(chase=False)`. Under the lock the
promoter never chases: it reads live HEAD before it writes anything, and a HEAD
that is not the round's base raises `HeadMoved`. The landing then releases the
automod lock, chases holding only the queue (`P.chase_to_live`) and tries the
merge again — under a second of automod lock — inside the same `max_chases`
budget; a `HeadMoved` after a chase is a race the re-check caught and is written
as `land_head_moved`.
One landing still chases at a time (the queue lock); rounds start meanwhile.
`_flush` takes the queue before the automod lock, so a restart never lands
under a chase's review grader; `arch_review.commit_reviewed` and `commit_doc`
take both without waiting and defer on either. The eager path's second chase
inside its drain (after `wait_idle`, pool paused) still runs under the automod
lock: releasing it there would hand a paused pool to the next landing. Off:
`round land` holds the automod lock across `promote`, which chases under it, as
before.

**The lock order** is land-queue, then automod, then gate-tests, then
gate-canary, for every holder: a landing (queue; tests and canary inside the
chase, released; then automod; then tests and canary again only in an eager
drain chase), a flush (queue, automod), an arch-review commit (queue, automod,
both non-blocking), `round start` and the stranded-record sweep (automod alone,
non-blocking), a round's gate and the vault probe (tests, canary). Nothing holding
a later lock waits for an earlier one, so no wait-for cycle can form; a
non-blocking acquire cannot wait at all. `tests/test_automod_ar_land_queue.py`
records every acquisition during a landing with a chase and during a flush and
fails on any lock taken while a later-ranked one is held.

**Fewer needless chases.** An arch-review doc commit now waits while any round
has a gate running, a gate passed and not landed, or a landing running
(`S.round_gates_unlanded`, one `scandir` of `~/lloyd-work`; `commit_reviewed`
returns `deferred` and the content is retried every tick). In 11 of the 45
December chases the moved range was arch-review commits and nothing else; those
chases do not happen. A commit stored longer than `DEFER_FOR_GATES_MAX_S` (6 h)
stops waiting for gates, so a busy loop cannot hold a doc for ever. **Not done:
the tests-lock handoff wait** (finding 3). A gate that takes `gate-tests.lock`
the second the previous round's tests rung releases it runs its suite on a base
that moves when that round lands 20–80 s later (6 of 19 chases). Waiting for that
landing and then redoing the preflight rebase inside the tests rung would leave
every rung before `tests` (pyright, prose_consumers, frontend, static) judged on
the pre-rebase tree, and `gate.json` would name a base no chase then re-tests:
that is narrowing the retest, which this change keeps whole. The sound version
restarts `Gate.run` from preflight with the tests lock held; it belongs to the
gate. The chase's retest is never narrowed or skipped: about a dozen of ~400
chases found a real new failure.

**Smaller fixes in the same pass.**

| what | where | rule |
|---|---|---|
| a train merge undone in the tree only | `merge_round` → `_undo_batch_and_record(restart=False)` → `_rollback_inline(restart=False)` | the merge restarted nothing, so nothing is stopped, restarted or leased; `rollback_succeeded.tree_only`. The only realistic trigger was the 30 s Vite probe after a `web/` merge, which used to kill every turn in flight |
| a reverted service definition is applied again | `_rollback_inline` → `_reverted_service_paths` → `_apply_service_changes` | a revert of a commit that touched `agent-services/{supervisor,systemd,guardian}/` re-runs `reread`/`update`, the unit links and the guardian restage, as the landing did; `rollback_succeeded.service_changes`. The guardian's own rollback route does not yet (below) |
| a stranded landing gets its `promoted` row | `_release_stranded_locked` → `_backfill_promoted` | every requeued commit in `main` with no `promoted` row gets one (`backfilled: true`), once; the regression runner is started. `settled_landings`, the regression queue and the reaper join on that row |
| the red set carries to the new head | `_carry_red_set`, after the merge on both paths | the landing round's `pre_existing_failures` become the red set of the commit it put on `main` (same tree), so the next round's base probe skips them; merged, never replacing |
| a natural gap needs an empty pool | `_flush(gap=True)` (`round flush` reads the trigger's reason off `--by`, or `--gap`), `automod.landing.gap_flush_idle_max_s` (300) | a gap-triggered flush refuses a busy pool before pausing anything and caps its whole idle wait (`wait_idle(hard_cap=)`); either refusal writes `flush_gap_declined` and keeps the gap trigger quiet for `GAP_FLUSH_RETRY_S` (600). Three gap flushes held the loop 10–28 min behind a pool job in the week to 12-23. 0 turns it off |
| docs and tests are not regression-checked | `automod_regression.run_pending` | a promotion whose paths are all `.md`, `tests/` or `architecture/` gets one `regression_not_applicable` row and no run (22 of 70 checks in the week, ~2.4 h); `eval/` is measured |

The guardian pause lease (`S.set_pause`/`clear_pause`, §7.4) now has an owner;
the squash builds its commit with `commit-tree` (§6.1).

**Undo.** `chase_outside_lock: false` puts the chase back under the automod lock;
`max_chases: 1` is the old single chase (the race retry and the branch restore
stay: they are bug fixes); `gap_flush_idle_max_s: 0` is the old gap flush.
`tests/test_automod_ar_land_queue.py`, `tests/test_automod_ar_landing_fixes.py`.

### 3.2j The ReasoningBank A/B: lessons from refusals, measured live (#1489, 2026-09-25)

`scripts/automod/reasoning_bank.py` distils the review rung's refusals into
dated strategy items (cause, lesson, the grader's words). Offline, retrieving
them by item similarity was no better than random, and a static paragraph of
the three most frequent causes named a held-out refusal's cause best (recall
0.78, n = 64; eval/measurements/reasoningbank-2026-09-25.md). Whether a round
told it lands more often is a live question, so
`workers.sources.autocode.reasoning_bank` is `off | on | ab` (code default
`off`, config `ab` since 2026-09-25):

- **Arms.** `control` gets nothing; `common_causes` gets the `prior` block
  (recomputed from the ledger through the hourly bank cache, held under
  `AB_MAX_BLOCK_CHARS` ≈ 530 tokens). It goes into the implement prompt's
  `{reoffer}` slot, the turn's USER message — never the system prompt or a tool
  description, so both arms share the cached prefix.
- **Assignment** (`assign_arm`): per item-round, key `<item>:<attempt>`,
  sha256-hashed, with a balance cap (`BALANCE_SLACK` 3) — deterministic and
  re-derivable from the ledger. A warm continuation (`continue_session`)
  inherits the arm and cluster of the session it continues, because the
  earlier prompt is in its history; the report resamples by that cluster.
- **Markers.** `reasoning_bank_arm` / `_arm_key` / `_cluster` / `_arm_how` on
  the `backlog_implement started` row (written before the turn), and
  `reasoning_bank_arm` / `_arm_key` copied onto the round's `round_start` by
  `round.start` (`arm_for_round`). A CLI round carries none.
- **Reading.** `python -m scripts.automod.reasoning_bank ab-report [--json]`:
  per arm, done rounds, landed rate (Wilson), review refusals per round and
  items resolved per round-hour (cluster bootstrap), the
  `common_causes − control` differences, the refusal-cause mix, and the n per
  arm a 0.15 landed-rate MDE needs. Under 50 done rounds in either arm it says
  `insufficient`. **Stop rule:** 150 done rounds per arm or 10 days, whichever
  first; then `on` only if resolved-per-round-hour is up with the landed rate
  not down (the house rule), else `off`. `tests/test_reasoning_bank.py`.
  **Read out 2026-10-04 (#1677): no measured difference** (resolved per
  round-hour −0.134 [−0.482, +0.209] over 266 / 271 rounds), so config.yaml
  ships `off`; the table is in `eval/measurements/reasoningbank-2026-09-25.md`.

### 3.2k Owed work: nothing parks on Alan (2026-09-27)

**What an item still owes after the loop is done with it is settled by Lloyd.**
The `needs-human` tag is retired as a destination: no code adds it
(`tests/test_owed_check.py::test_no_code_adds_the_needs_human_tag`), every
close removes it, and it survives only on legacy files until a writer touches
them.

**Why.** Four paths parked on the tag: a `met` landing with `human_clauses`
or post-landing clauses (#1210's close), a path the loop may not write
(`record_human_paths`), a spent attempt after its second life (the
reconciler), and the parking triage verdicts (`not_code`, `unverifiable`, a
`human-only:` contract). Nothing ever came back for the tag: 257 closed items
piled up. A hand sweep on 2026-09-27 found 95 already done, 30 moot, 20
waiting on a date, 68 policy calls Alan had delegated anyway, 63 pieces of
leftover work written as prose on closed items, and 10 needing his hands.
Alan's ruling that day: "i don't want any more needs-human … lloyd can approve
his own choices now."

**The mechanism.** Each of those paths writes an entry on the item's `owed`
list (`scripts/automod/owed.py`: `what`, `kind` = check | path | decide,
`since`, `recheck_after`, `rechecks`). The `owed-check` worker source
(`workers/sources/owed_check.py`, `workers.sources.owed-check`) runs one
visible session per item with a due entry, and its tick offers up to `batch`
such items at once (`DEFAULT_BATCH`, open items owed a decision first, then oldest owed entry first, one queue row per
item — #1909: one item per tick could not drain what the loop was filing). The
session measures each entry
against the live system, then answers with one of these:

- `settled`, with the evidence;
- `recheck`, with a date. The date is clamped to 30 days, and an entry already
  rechecked four times is ruled on instead;
- `ruling`, the call Lloyd makes under Alan's delegation;
- `work`, a draft follow-up item on `lloyd`, at most `spawn_cap` per item;
- `reopen`, another implement attempt (open items only). It may carry
  `amend_clause {clause, text}` (2026-10-05, `owed.amend_item_clause`): when
  both reviews of a disagreement said the work is right and the clause wrong
  as written, the clause is reworded before the reopen is recorded, the old
  text goes on the item and in a `clause_amended` ledger row, and an amendment
  that cannot be applied leaves the decision owed. This is the decider's
  route, between rounds; `automod_amend_clause` is the implementer's,
  mid-round, ratified by the review rung (§4.5c);
- `close`, through the shared status recorder, stamped `closed_by: owed-check`;
- `outside`.

The apply step is the only writer; the session cannot edit files or write the
board.

**A ruling that names a re-arm condition schedules it (#4343).** A ruling whose
text carries the literal `RE-ARM` (any case — `owed.rearm_condition` takes
everything after it, and paraphrases none of it) and which files a child writes
that condition onto the child as an owed row with a `recheck_after` seven days
out, because the child is the item created to carry the ruling forward. Left as
prose inside the `ruling:` field it schedules nothing at all: the parent goes
`done`, owed-check never revisits a `done` item, and `derived_entries` counts
`owed_settled` as recorded — so a ruling reading "RE-ARM only on a measured
fire …" is a permanent close. That is what happened to #4185 at
2026-11-19T09:26:30Z: its child #4337 was created with no owed row, both items
are now `done` with `owed: None`, and `grep -l 'RE-ARM' ~/obsidian/backlog/*.md`
finds the condition in no open item. A ruling with no marker files its child
exactly as before and its settled record keeps `what`/`outcome`/`at` plus
`ruling`/`follow_up`, with no `recheck_after`.

**A settled record's text is bounded visibly (#1955).** `evidence` and `ruling`
are stored up to `owed.SETTLED_TEXT_LIMIT` (1200) characters. Past it the field
is cut at the last sentence end, else the last whitespace, and ends with the
literal ` … [truncated]`; the record then carries `artifact` — the path the
session named, else the session id — so the full text has a witness. The cap
had been a bare `[:500]` (and an unmarked `[:800]` upstream in `parse_answer`):
on 2026-10-01, 494 of 576 settled fields on the board were exactly 500
characters and none was marked, and #1644's 951-character ruling had lost its
clause (c), the reopen bound. `parse_answer` keeps only a 6000-character
ceiling, so the writer's cut is the only one. The fields cut before this are
not backfilled: most originals are unrecoverable.

**A filed follow-up quotes the owed line without its line range (#2013).** The
child's trailer ("Filed by owed-check from #N's owed entry: …") goes through
`owed.cite_for_child`: every `path:start-end` loses the range and keeps the
path, labelled `repo-relative` or `vault-relative` by which tree in
`owed.CITE_ROOTS` holds that file, or `root unresolved` when neither does (a
root is never guessed: 60 of the cited tokens on the board resolved in neither
tree). The trailer ends with the revision it was read at, or `cited at an
unpinned revision`. The parent's own entry is left byte-identical, and the
children filed before this are not rewritten.

**An empty `owed` list on an open item is a closed item.** When the answers that
settle the last entry are applied, the same write closes the item
(`closed_by: owed-check`) — the sweep that empties the list is the sweep that
knows why. An entry ruled `outside` or sent for recheck keeps the item open:
the question is still live. Before #1909 the close only happened on an explicit
`close` answer, so #1751 sat open with every entry settled until a hand sweep
found it, and a `decide` entry ruled settled left its draft item owing nothing.

**`outside` is the one thing that reaches Alan**, and it means physical or his
alone: hardware, sudo on the host, a secret, login or account he holds, money,
posting under his name to a third party. It moves to `owed_outside`, which
`board_health.owed.outside` and Mission Control's backlog panel list, and the
job announces it once. It is never a tag and never blocks the board. Deleting
or moving data is not `outside`; it is ruled on and filed as work for a gated
round. Neither is a protected path, a `config.yaml` edit or a decision — the
prompt says so by name since 2026-10-05, because each had been coming back as
one.

One clause is one entry on that list. A clause derived from `human_clauses`
(#2055) is deduped against `owed_outside` as well as `owed` and `owed_settled`,
and a second `outside` ruling on a clause restates its entry in place, keeping
the first date. Before that (2026-10-02) #538's one clause was re-derived every
tick and filed six times in 28 minutes, each with a toast and a spoken alert.

**The loop taking an item back makes its owed decisions moot.** Every move that
used to strip `needs-human` (a reopen, a re-triage, an unfold, the reconciler
putting an item back in a pool) drops the item's `decide` entries in the same
write (`backlog._take_back`). So owed-check never closes an item the loop is
working again.

A take-back is only a move that really takes the item back: the tag was on the
item, or the move is into `up_next`. The reconciler passes the tag on every move.
From 09-27 to 09-28 that erased the `decide` entry on every human-only
confirmation. Triage had moved the item to `up_next`, and the reconciler's move
back to `draft` counted as a take-back. The result was 13 triaged drafts that no
pool and no job read. A human-only confirmation now stays in `draft`, and a move
to `draft` of an untagged item keeps its owed list
(`tests/test_autotriage.py::test_a_move_to_draft_takes_back_only_what_was_tagged`).

**Guards are not approvals.** Lloyd approving his own choices does not relax the
safety layers: vault protection, the guardian, the bench sandbox, the scope
check. But a guard is only what the gate would actually refuse, and `outside`
is only what is physical — see the next section, which narrowed both.

#### 2026-12-24: owed-check's inflow

By the 2026-12-23 review owed-check was the board's largest filer: 324 items in 30
days, and of the 322 a replay over the ledger and its archives reaches, 171 were
children of an item owed-check had itself filed (generations 1..9: 151, 82, 36,
20, 12, 11, 6, 3, 1). None of the 15 newest changed anything a user would notice.
Three holes, one write site (`owed.apply_verdict`, routed by `owed.follow_up_route`):

- **The cap counted one call.** `spawn_cap` (1) compared against `filed`, a local
  of one pass, though it said "per item". It now counts the `follow_up` ids already
  on the item's `owed_settled` too.
- **No generation cap.** With `generation_cap` N, an item N owed filings deep
  (`owed.owed_lineage`: the child's `owed_parent` key, or for older children the
  "Filed by owed-check from #N" trailer) files no child. `generation_cap: 1` means
  only an item owed-check did not file may file.
- **No dedupe.** Filing called `B.new_item` directly. It now asks
  `owed.dedupe_follow_up`: the same `backlog_similar` rules, config block and
  decision log `backlog_write_task` uses (an open match takes the text, a closed
  match refuses the create). Measured honestly: on the 137 filings the two caps
  leave, the best lexical Jaccard against an older item is p50 0.16, max 0.31,
  under the 0.4 the merge rules need, so it would have withheld none of them. It
  is there for consistency with every other loop writer, not for a measured gain.

A follow-up that a cap withholds is not dropped and does not re-fire: it is
appended to a **carrier** as an "Owed work carried here" section
(`owed.append_follow_up`): the item's newest still-open follow-up, else the root
of its lineage (for a generation-0 item, itself). The entry settles with
`appended_to`; a dedupe refusal settles with `covered_by`. Before this, a capped
`work` stayed owed and was answered again every day until `MAX_RECHECKS` (30 of
248 unfiled-`work` passes in 14 days were the cap). Replayed over 30 days, the
generation cap withholds 171 of 322 filings (89 at `generation_cap: 2`) and the
per-item cap 14 more: 185 of 322 become appended sections instead of items.

The same review's smaller findings, in the same function:

- **The re-file loop on human-only data-root work** (#5351 → #5379, #5388,
  #5389, #5390, #5394, #5396 in two days). The prompt said deleting data is
  `work`; triage parked each child on the same `human-only:` clause; its landing
  owed the clause again. A `work` answer on a step marked `human-only:` that names
  a real guard (`B.is_human_only`) or a path under the live data root
  (`~/lloyd-data/`, which `is_human_only` deliberately does not call a guard,
  #3027, but which no round's worktree can write either) is ruled `outside`, and
  the prompt says so. And the pass that closes an item by filing books the item's
  `human_clauses` as carried by that child (`settle_clauses_under_discharge`), so
  the closed item does not derive them and file a second child.
- **A third of passes moved nothing** (262 of 798). Identical duplicate answers to
  one entry are kept once (`owed.collapse_duplicate_answers`; every one of 61
  colliding entries had the same outcome twice — answers that differ in
  `amend_clause` or follow-up name still collide, #3908). An unfiled `work` note
  names its refusal (`owed.unfiled_work_reason`). And a pass that settles,
  files, carries or rules outside nothing while holding an entry backs the item
  off 2, 4, then 8 days (`owed_stalls` on the item); any progress resets it, and
  a dated `recheck` answer is neither.
- **`reopen` on a closed item** discharged the entry and did nothing (#5246). With
  a fileable follow-up it is taken as `work`; without, it stays owed, counted,
  with a note saying why.
- **Amendments and reopens are bounded.** `amend_item_clause` refuses a text that
  keeps under `MIN_AMEND_COVERAGE` (25 %) of the old clause's words (clauses of
  four words or more): over the 31 `clause_amended` rows that refuses #5096's
  wholesale swap (0 %), #4616's second (18 %) and #5013's rotations of its pinned
  file (21 %, 24 %), and admits every other. Reopens past `max_reopens` (2) per
  item are refused and held, so the next pass closes or rules.
- **`defer` erased entries recorded during the session**; it now merges them
  back (`owed.late_entries`), as `apply_verdict` has since 2026-11-22.

Switches, all under `workers.sources.owed-check`, all shipped on:
`generation_cap: 1` (0 = unbounded), `dedupe: true`, `refile_guard: true`,
`max_reopens: 2` (0 = uncapped), `stall_backoff: true`. The per-item count of
`spawn_cap` is a bug fix and has no switch. `apply_verdict`'s own defaults are
off, so a direct call behaves as before; the worker passes the config
(`owed_check.inflow_bounds`). Tests: `tests/test_automod_ar_owed_inflow.py`.

#### 2026-10-05: the loop goes with its own recommendation

Eight days after the paragraph above the board stood at 24 open with an empty
implement pool, and Alan had been approving, unread, whatever each stalled item
recommended. His ruling: "empower automod to go with its own recommendations
and not wait for me, unless there's something physical that i need to do."
Fourteen days of ledger said where the waiting came from, and little of it was
policy:

| Source | 14 d | What it was |
|---|---|---|
| `human-only:` contracts | 48 of 757 confirmations | 22 named `config.yaml`, 12 a protected path, 12 an unlisted tree (the qmd fork, `chrome-extension/`), 2 a file outside the repo |
| review disagreements | 12 | "clause N came back unmet on two consecutive reviews; a human decides" |
| `human_paths` rows | 69 | a round reporting a path it believed it could not write |
| `outside` rulings | 12 | #538 and #947: hardware. The only ones that were his |

Three changes, each at the place the wait was manufactured:

1. **The marker is checked against the rail it cites** (`backlog.is_human_only`
   → `_names_a_guard`). `scripts/automod/**`, the guardian and the service units
   were never denied — `spec.py` has said since the first version that "Lloyd
   may edit these, but the change must additionally survive a live rollback
   drill" — but the triage prompt said "paths the loop may never touch", the
   reasoning bank filed "protected path" beside "cannot be written by any
   diff", and the predicate honoured the marker on any path at all. So #2205,
   #2211 and #2214 each read `human-only: scripts/automod/gate.py` while the
   fix sat finished on `automod/SM_20261005_024736`. A marker now stands only
   for a path `spec.classify` calls denied or unlisted, a file outside the repo
   and the vault, the vault subtrees a vault round may not write (`autonomy/`
   is the #724 dispatch rail's), or a head that names something physical. A
   head that names only a decision is not a guard: the decision is the loop's.
2. **`config.yaml` values land inside a fence** (`spec.config_value_change`,
   §10). About half the 22 wanted a comment reworded, landable since 8098fa33
   and marked anyway; the rest wanted a tunable. The fence is the lock-out the
   denial was written for, named key by key.
3. **A review disagreement is owed-check's** (`owed.amend_item_clause`). The
   spent item already carried a `decide` entry; what was missing was the power
   the human had been using — reopening *with the clause reworded* when both
   reviews said the work was right and the clause wrong as written (#2228's
   clause 5 named another item's witness file). The status reason reads
   "owed-check decides", `_escalate_review_disagreement` no longer announces
   "#N needs you", and `owing_items` offers an open item owed a decision before
   any older check on a closed one — on the day of the ruling those sat at
   positions 121–145 of 150.

What did not move: the denied set (`.gitignore`, `pytest.ini`, `data/**`,
`.env*`, the `web/` build inputs), the fenced config keys, the worker-session
refusal of service and engine control, vault protection, and arming an
autonomy task (`vault_round.validate`, the #724 grant rail) — the last is not
physical, and is still Alan's until he says otherwise. The qmd fork and
`chrome-extension/` stay hand-landed because the gate cannot build either, which
is a missing rung and not an approval.

`apply: false` records the answers (`owed_check` ledger rows) and writes
nothing. That is how the job was checked against the 2026-09-27 hand verdicts
before it was switched on. The dry run covered 9 items:

- The 4 dated checks came back `recheck`, as the sweep had them.
- The sweep had left 5 for Alan. 2 came back `outside` (a drive, and sudo); the
  CA answer also caught that the sweep's command had gone stale.
- The other 3 were settled or ruled with evidence newer than the sweep.

`apply` is `true` from that day.

### 3.3 For humans (this repo's development)

`/home/alansrobotlab/lloyd` is production. Non-trivial work belongs in the
**`~/lloyd-sandbox` clone** and reaches main as a PR:

```
~/lloyd-sandbox   remotes:  origin = GitHub (PRs)
                            live   = /home/alansrobotlab/lloyd
```

A clone rather than a worktree, deliberately: a worktree shares the live
object store, so a bad `gc` or ref contention reaches production. A clone
cannot. Landing from it stays offline — `git fetch /home/alansrobotlab/lloyd-sandbox <branch>`
reads the filesystem, no network.

The sandbox needs a venv to run tests. On btrfs that is nearly free:

```bash
cp --reflink=always -a /home/alansrobotlab/lloyd/.venvs/lloyd .venvs/lloyd
# measured: 3.2s, ~0 allocation, 6.2GB across 48k files
ln -s /home/alansrobotlab/lloyd/.env .env   # gitignored, absent from clones
```

**Why the autonomous loop does not use PRs.** A PR step in an auto-landing
loop is either ceremony (auto-merged, adding a GitHub dependency to the
failure path) or a contradiction (not auto-merged, reintroducing the human
tier that was deliberately removed). The loop cuts worktrees from live `main`
and lands offline. The sandbox is for work that is *too big to auto-land* —
which is also the natural home for dependency changes and guardian edits.

**Friction worth knowing:** nightly jobs commit directly to live `main`, so
`main` is written from two directions and the sandbox needs regular rebasing.

### 3.3a A hand merge onto live `main` is followed by a restart, and is never refused

Alan, 2026-09-17, #1218's second clause. `git merge --ff-only` moves the tree,
not the process: the backend and the aggregator keep serving the commit they
booted on until something restarts them. On 2026-09-17 a hand fast-forward at
17:49Z left `/health.commit` at `88a3d89e` for 80 minutes while `main`
carried the fix for the landing deadlock the loop was then sitting in, and
#1218 was filed against a bug that was already fixed on disk. The rule:

- One branch, squashed to ONE commit (§6.1), fast-forwarded with `git fetch`
  + `git merge --ff-only`. Not `git pull --ff-only`: the production checkout
  has `pull.rebase=true`, so a pull refuses on any dirty tree.
- If the merge touches anything the backend or the aggregator imports, follow
  it with `round restart` (`--only lloyd-backend` when `agent_mcp/` is
  untouched) — or let the next landing's restart pick it up, and SAY which.
  What runs fresh per invocation needs neither: `scripts/automod/gate.py`,
  `promote.py`, `round.py`, the test suite, docs.
- Afterwards `/health.commit` must equal `git rev-parse HEAD` (or differ only
  by docs, tests and files neither service has loaded — `round bless` checks
  exactly this). That equality is the check; a merge that "should be live" is
  not.
- It is a rule for people and for Claude Code, not a refusal in code: every
  loop fix on 2026-09-17 reached production as a hand merge, several of them
  to unblock the landing path itself, and a guard that refused merges outside
  that path would have refused its own repair.

---

## 3.3 Map the blast radius before editing

Both the `automod-change-own-code` skill and `autocode`'s PROMPT now
put one step between opening a round and doing the work: `graph_refresh`, then
`graph_affected` for each symbol about to change and `graph_explain` for its
callers (`agent_mcp/code_graph.py`, an AST extraction with no LLM calls). The
round report names the depth-1 callers and the file list, and quality gate 4
requires it.

Two things about it that are easy to get wrong:

- **Pass `root=<worktree>` on every call.** The default is `LLOYD_HOME`, the
  live checkout — an implementer that omits it reads confidently about a tree
  it is not editing. `root` is never inferred from the session: nothing on disk
  links a chat session to an open round, since `round_start` ledger rows carry
  no session id.
- **The graph is blind across process seams.** There is no edge from
  `run_prompt_in_session` to `run_query` (HTTP), and none from `run_query` into
  a tool handler (MCP). Grep is still the right tool for string keys, route
  paths and config names.

The code graph is built outside the tree (`~/lloyd-data/code-graph/<tree>/`,
`architecture/tools.md` §9), so a `graph_refresh` inside a round cannot dirty
the worktree that `gate.py` and `promote.py` refuse when dirty.
`graphify-out/` stays gitignored, unanchored, for a hand-run `graphify`.

## 4. The gate

Sixteen rungs, cheapest first, short-circuiting. **Every rung fails closed** —
`_rung` catches exceptions and records them as failures, because with no human
review tier a rung that errors and reads as "didn't fail" silently removes a
check.

The gate always runs **from the live tree** against the worktree, so a
candidate that weakens the gate is judged by the old gate.

| Rung | Typical | Catches |
|---|---|---|
| preflight | ~0s | dirty tree, moved base, merge commits, out-of-scope paths; an item with no clauses, a code diff with no test. Also, **observe-only at `report_only` (#4932)**: a registered guardrail this diff reduces — the judge is `scripts/automod/guardrails.py`, armed by `GUARDRAIL_MODE` in that file, and its findings ride `gate.json` under `guardrail_shrink` and this rung's own detail line; it blocks nothing at `report_only`, and at `enforce` the same finding refuses the round. Arming it is a human commit into a denied file (§10.3) |
| vet | <1s | **observe-only (#679)**: a tracked file non-empty at base and empty at HEAD, a newly-added binary outside the allowlist, a diff over `automod.gate.max_diff_lines`. Records to `gate.json` and the ledger; blocks nothing during the soak |
| code_rules | ~2s | **observe-only (#2574)**: a code shape `scripts/automod/code_rules.toml` declares forbidden, run as stdlib `ast` matchers over the round's changed `.py` files — five rules, each citing the incident or doc claim it encodes, an uncited rule refused by the loader. Hits ride `gate.json` and the landing event; blocks nothing during the soak, and flipping one is a human ruling |
| recovery | ~1s | **observe-only (#3930)**: whether the state OUTSIDE the diff is recoverable at all. The round's changed paths are mapped through a checked-in table (`scripts/automod/recovery.py::SURFACES`) onto the non-git state that APPLYING the change mutates — supervisor's loaded program set, the user manager's unit set, the guardian's pinned snapshot, the KG store, the job queue, the running config — and a read-only witness is captured per surface (`capture_witness`). Recovery is credited only when every captured field comes back byte-equal (`verify_restore`); a surface that cannot be read, or that has no declared inverse, is `unevaluated` / `unrecoverable`, never clean, and an empty field list is never read as verified. Records to `gate.json` and the round's ledger event; blocks nothing, and no candidate is applied-and-unwound yet (#3930 step 3 deferred) |
| static | ~2s | syntax errors, **import failures**, new pyflakes findings |
| pyright | ~1-30s | **observe-only (#2450)**: a new pyright finding in the round's changed `.py` files *or in an unchanged file that calls what they changed* — the caller a signature break breaks that the diff never touched. Same run at HEAD and at the round's base, reported as the multiset difference (rule+symbol+file, never line), vendored fork excluded. Records to `gate.json` and the ledger; blocks nothing during the soak |
| prose_consumers | ~2-20s | **observe-only (#3538)**: a durable file outside the code tree still naming a name this round RETIRES — the module-level symbols its diff deletes, plus the paths and roots its removed string literals name. `grep -F` over the vault, then matched with the retired token INCLUDING its root, so a retired path is never found in the tail of a live one; `skills/**/SKILL.md` and `autonomy/<id>-<slug>.md` are the instruction corpus and listed as hits, `backlog`/`knowledge`/`memory`/`lloyd` are the record corpus and counted only, because a note citing a dead path is a documentation defect and not a failed build. The candidate list is recorded verbatim before anything is matched. Records to `gate.json` and the ledger; blocks nothing — the corpus's precision for this class measured ~11% (#882), and the label pass over 20 landed rounds comes before anyone may act on a hit |
| frontend | ~5s | new tsc errors, a broken vite build (only when `web/` changed) |
| tests | ~1,000s wall on 8 workers (median 1,129s with the lock wait, measured 2026-11-22, §12.1 row 20; the ~70s of 2026-09 is long gone) | the full suite, plus floors on collected AND passed — §4.2f |
| prompt_surface | conditional | a scored regression in what the model is told (only when the prompt surface moved) |
| review | 3.5-6.5m | a diff that does not do what the item asked — §4.5 |
| venv | 3s–5m | only when `requirements.txt` or `requirements.lock` changed — not `requirements-dev.txt`, §10 |
| judgment_replay | conditional, up to ~60m | a round's rewrite of a judge that made the judging worse: the triage prompt that stops confirming work that landed, the grader that passes a known-bad change. Only when a judging prompt's **text** changed, and only when `automod.gate.judgment_replay` is not `off` (the key's absent-default is `off`; this box has carried `advisory` since 2026-11-23, §12.5) — §4.6 |
| canary_boot | ~2-30s | a build that will not start |
| canary_smoke | ~5-15s | a build that starts but cannot dispatch a tool — and only that. The structural trace it records beside the verdict (event sequence, event count, turns, response length, plus the diff against the previous passing smoke) is **informational and must never fail this rung** (#3055, on #828's ruling): the four deterministic assertions in `canary_smoke.run` are the only thing it can report, and no agreement floor is armed on any trace feature |
| drill | ~35s | only when the diff touches the rollback path |

Timings above are the measured runtimes of the last full ladder
(`gate.json` per round, 2026-09-11/12): static 2s, tests 127-152s, review
215-394s, canary_boot 2.3s, canary_smoke 6-7s, drill 33s. A week later the
same serial `tests` rung took 430-600 s and `review` a median 401 s
(`backlog.gate_duration_stats`, §3.2g); `tests` has run in parallel since
2026-09-18 (§4.2f), and the prompt and the gate tool read the current figure
off the ledger rather than from this table.

Every rung is in `gate.json`; not every rung is on the ledger. Since
2026-09-24 a **skipped** `frontend`, `prompt_surface`, `venv`,
`judgment_replay` or `canary_smoke` writes no `gate` row (`Gate.QUIET_SKIP_RUNGS`) — ~1,900
zero-second rows a week that said only "not this round", read by nothing.
`drill` is always written, skipped or not, because
`backlog._last_gate_per_round` and `gate_passed_unlanded_rounds` key a full
pass on an ok `drill` row; a failed skip (none exists today) would still be
written.

Two rungs carry most of the weight.

**static** runs `python -c "import server, agent_mcp.main"`. An import-time
failure is the number-one way a self-modification bricks the boot, and this
catches it in seconds without binding a port or running a startup hook.

**canary_boot** starts both services from the worktree on 18080/18500 under a
throwaway supervisord and asserts the backend resolved MCP to *its own* port.
That last assertion is the point: a round that broke `service_url()` would
leave the canary talking to the *live* aggregator, and every other check would
still pass.

`pytest` substitutes for neither. It imports modules in its own process and
never starts `server.py`, so it stays green through a broken startup event, a
port collision, or an aggregator that registers no tools.

**pyright** is the analyser half of a check this loop only ever had one half of.
The agent half — a model reading the diff — is the `review` rung; #528's edit-time
rail lists the callers of a changed symbol and states in its own Risks section
that it is *not* type checking, because judging that list is still on the model.
So a changed signature and an unchanged caller disagreeing was invisible until a
test happened to execute the caller: D13 (`9595ddc3`) deleted the `env` field from
`RunOptions` while `eval/run_prefetch_cost_eval.py` went on passing it, and
pyright reads that break off the caller's own line. The rung therefore checks the
round's changed `.py` files **plus the inbound callers of its changed
module-level symbols** — the file set #528 computes — and it is a delta like
`static`'s pyflakes and `frontend`'s tsc: the same run at HEAD and at the round's
base, subtracted as a multiset keyed on rule+symbol+file, because the tree carries
1,837 `basic`-mode findings in Lloyd's own files and an absolute bar fails every
round forever. `scripts/automod/typecheck.py`. Observe-only: what may make it
block is its flag rate over real rounds, readable off the `pyright` record on the
round events, and #2450 says a zero rate closes the item instead.

### 4.5 The review rung: did it do what was asked?

Eight rungs asked whether the change *broke* something. None asked whether
it did what the acceptance check said, and the only verdict on that was the
round's own self-report. Over the loop's first four days every landed round
was green on every rung, seven items closed, and #544 — 3,271 tests, canary,
smoke, a flat regression eval — had one of five acceptance clauses skipped,
half the worker fleet uncovered by the ledger it added, an `Edit` replay that
silently reverted files, and a test asserting `x == [] or True`. A human with
the item and the diff found all four in forty minutes. That is the grader's
whole input.

`scripts/automod/review.py`. A **fresh session on the live backend** — the
primary model, `platform: worker`, Inner Voice off, `priority: 1` — is handed
the item, its clauses, `git diff base...HEAD` and the changed test files, and
**not** the triage evidence or the round's report: the author's prose primes
agreement. It reads the worktree at its absolute path and may run tests only
through `<round>/gate-state/run_tests.sh`, which bakes in the gate's
interpreter, cwd and scratch state so a grader-run suite cannot write live
automod state. It answers under `REVIEW_SCHEMA`: a premise verdict, one entry
per clause with `evidence_path`, `test_node_id` and `how_verified`, a
`test_honesty` list and a `seams_unverified` list.

Not the canary, deliberately. The canary is candidate code end to end
(`canary_config.py` puts the worktree on `PYTHONPATH`): its harness,
finalizer, prompt builder and tool policy are the round's own, so a round
touching `app/harness/finalizer.py` would grade itself with itself — the
gate's founding rule in reverse. The canary's sessions dir is also deleted
with the worktree, and the grader transcript is what the scorecard reads.

Three rails keep the verdict honest without trusting the model:

- **`parse_review` downgrades `met` to `partial`** when `evidence_path` is not
  in the worktree, `test_node_id` is not in a test file the diff changed, or
  `how_verified` is `inferred`. A clause the grader did not mention is
  `partial`. A lazy grader cannot pass a round. The path is *normalised*
  before it is judged (`normalize_evidence_path`): the schema asks for a bare
  worktree-relative file and graders write `app/x.py:164`,
  `scripts/a.py:224,253`, `app/autonomy.py::_pin`, `~/obsidian/…`, or an absolute
  path into the review snapshot that has since been removed — every one of the
  first four backfill rows had a `met` downgraded for a path that was real. A
  line suffix, a trailing symbol or anchor, and a dead absolute prefix whose
  tail resolves in the worktree are all accepted; anything left is a genuine
  miss, and the downgrade reason records what the grader actually wrote, so a
  rail that fires wrongly is visible rather than silent. The cited *line* is
  bounded too (`evidence_line_past_eof`, #1254): a file inside the worktree is
  the commit under review, so an `evidence_line` past its end is recorded
  under `citation_unresolved` on every verdict and downgrades a `met` — 23
  `met` clauses across 15 rounds had cited past EOF before this and nothing
  checked. A vault path is live and shared, so its line is not checked, and
  neither is a path the rail resolved through a later citation token — the
  number describes the file the grader named first.
  Three shapes stand as `met` besides a changed test, each recorded on the
  clause as `accepted` (§4.5d): a suite-level node (`tests/ -k expr`, a test
  file with no `::`) or an existing `tests/` node outside the diff, both only
  when the grader `ran` it and the gate's own `tests` rung passed on this
  commit; and an `evidence_path` naming something the diff deleted (in the
  diff's paths and gone, or marked `(absent)`/`(deleted)`/`(removed)`) beside
  a node in a changed test file — never stacked on the suite-level waiver.
  "Test file" means one of `pytest.ini`'s `testpaths` — `tests/` and
  `app/harness/tests/` alike, and a collectable `test_*.py` under `scripts/` —
  through the one predicate in `scripts/automod/testpaths.py`, which the
  changed-test set, the prechecks, the grader prompt, the node rail, the tests
  rung's partial narrowing and `review_tools` all call. A root-only
  `startswith("tests/")` downgraded every clause pinned in the harness suite
  (#1322, SM_20260921_030016: four of five).
- **Deterministic honesty checks run first**, as a delta against the base
  version of each changed test file: `or True`, `assert True`, a new skip or
  xfail, and — when the item has clauses and code changed — no new `def
  test_`. A hit is a finding whatever the grader says.
- **An unverified seam blocks — if a test could have crossed it.** The three
  worst defects in #544 were all cross-process (a contextvar lost over a
  loopback POST, a `Task` subagent, `_meta` over MCP) and the code graph is
  blind across every one of them. Since 2026-09-11 each seam carries
  `testable_before_landing`, and only a testable one refuses: #870 met all
  eight clauses on its second attempt and was refused on two seams the grader
  raised fresh on the last pass, one of which the grader itself called a
  post-landing check — a real pool tick in the worker process, which no test
  in this repo can drive. An untestable seam is recorded on the event
  (`seams_untestable`) and rides the findings. #544's lesson is about seams a
  test *could* have crossed. A bare-string seam keeps the old reading, so the
  calibration cases and the backfill are unchanged. A testable seam refuses
  only while `automod.review.seams_block` says so — attempt 1 under `first`,
  every attempt under `always` — and never when the grader calls it a repeat;
  the rule was dead code until 2026-09-13 (§4.5d). **Shipped policy is `never`
  since 2026-09-24**: over the week before, 72 of 130 send-backs had every
  clause `met` and were refused only on a seam on attempt 1, each costing a
  review (457 graded, median 326 s), a ~15 min fix cycle and a full re-gate.
  A seam now always rides as a post-landing check; `first`/`always` stay in
  code so `review_tools redecide --seams-policy` replays history. What a passing review did not
  refuse on is written onto the item (`post_landing_seams` and one activity
  line, `backlog.note_review_advisories`) and into the rung's data as
  `advisory_seams`/`advisory_findings`. It is recorded, never held open: 23
  of the grader era's first 30 seams were untestable by the grader's own word.

The rung's four outcomes, and where each goes:

| grader says | rung | then |
|---|---|---|
| every clause `met`, no findings | pass | ladder continues |
| premise sound; a clause unmet/partial, a `blocking` honesty finding, a seam a test could cross before landing only under `seams_block: first`/`always` (advisory honesty entries and post-landing seams ride the findings without refusing — #866 and #870, the evening the rung first ran) | fail, `review_retry` + `review_findings` on the gate event | the round fixes what it names, commits, and gates again; the second graded refusal of a *distinct commit* says *abort and report*; a third is refused without asking the model. Re-gating the same commit is answered from the ledger with the same findings and spends nothing. A turn that ends unlanded hands the item back as `implement_outcomes` → `review_retry` (cap 2), findings in `reoffer_reason`, branch kept — the next round passes it as `automod_start(from_branch=…)` and begins where this one stopped, rebased onto live main |
| premise sound; a clause `unsatisfiable` as written | fail, `review_retry`, the findings name `automod_amend_clause`; **spends no attempt** | a refusal of the contract, not the diff: the author amends exactly that clause (refused for any other), gates again, and the next review sees the amendment as an `<amendments>` block and ratifies it or refuses it and restores the old text (§4.5c). `REVIEW_HARD_CAP` — 5 graded reviews per round, passes included — is the ceiling that keeps the free move from looping |
| premise unsound | fail, `review_premise_unsound` | the existing `spent` path: `draft` with a `decide` entry for owed-check (§3.2k; `needs-human` before 2026-09-27), tag `review-premise`, the grader's summary on the item |
| grader unreachable, 503, timeout, unusable object | fail, `external_blocker` | the engine, not the diff; the item keeps its attempt. Never a SKIPPED pass — a waived review is the #544 shape |

It sits **after `tests`**, so it can trust a green tree and is handed the
counts, and **before `venv`**, so a refusal saves the build, the boot, the
smoke and the drill (and because `canary_smoke` must immediately precede
`drill`). It is skipped, and recorded as skipped, only for a round with no
item bound — a human's round has no contract to grade against.

A green `tests` rung is not always a green tree since 2026-09-24: the rung
passes over failures that reproduce at the round's base (§4.2b). The grader is
told their ids ("fail here and at base; not this diff's; a clause leaning on
one is at most `partial`"), and `parse_review` enforces it — a `met` whose
`test_node_id` names one of them is downgraded, whatever `how_verified` says,
and so is a citation naming no node at all (a bare file path, or a suite run
whose first token is such a file) whose file holds one. Since #4717 the veto
reads a `path::node` citation by that node and not by its file: the node a
round authored is measured green by the very rung it cites, so it may back a
`met` even in a file that holds a pre-existing red — the shape that refused
every clause of SM_20261129_235356 (`_cites_pre_existing`).

**Termination.** Three bounds end the author/grader loop: two graded
refusals of distinct commits per round (a grader timeout and a duplicate
review of one commit spend nothing — §4.5b), `REVIEW_RETRY_CAP = 2` across
rounds, and an early exit — when the same clause comes back unmet on two
consecutive reviews of an item *on two different commits*
(`review_disagreement`), the item is `spent` at once, tagged
`review-disagreement`, and announced through the guardian's fan-out. A
third round would re-run the same argument; a human resolves it.

A clause Python **downgraded** does not count toward that disagreement. A
`met` the grader wrote and the evidence rails demoted is not the grader
disagreeing with the author, it is the grader agreeing without receipts:
#860's clause 8 ("the suite exits 0") was downgraded on both reviews, once
for the test node and once for the path, and would have parked the item as a
disagreement nobody had.

`select_confirmed` orders the pool so this cannot monopolise it, in three
keys. **Nearest to landing first**: a re-offer whose last graded review met
every clause has one small task left — a test across a seam, an amendment to
ratify — and lands in one gate, while a fresh item costs an hour and two
review attempts. On 2026-09-11 five such re-offers sat behind fresh umbrellas
that each took the hour and aborted. Then fresh confirmations, then other
re-offers, then oldest first: oldest-first alone let a sent-back item be
re-picked on the very next round for as long as its cap allowed, while the
rest of the pool waited.

Vault rounds have no worktree and no ladder — the edit is live the moment it
is saved — so the same reader runs inside `vault_round.land`, between
validation and `git add`, over the staged diff (`vault_round.GRADER`, wired
by the aggregator; `None` in tests and from the CLI records `review:
skipped`). The first refusal leaves the edit in place for the model to fix;
the second, or an unsound premise, reverts it — so the nightly vault sweep
cannot land unreviewed text under someone else's commit.

It grades only a **`vault`-surface** item's clauses, and skips with a note
otherwise. #551 was a `code` item whose round landed a skill and a task file
first; grading the whole contract against that half refused it for the code it
had not written yet — and would have, every time. A `code` or `mixed` item's
clauses belong to the code gate; the vault half is still validated through the
real loaders either way.

**Calibrating the grader.** A rung that blocks from day one has to be
checked against diffs whose verdict is already known.
`scripts/automod/review_tools.py` runs the grader exactly as the rung does —
same prompt, schema and live backend — over a detached worktree of an
already-landed commit, so nothing it does can touch a round or the ledger.
`eval/review_calibration/*.json` are the cases: #544's own landing
(`0f019f9`; expected `retry`, clause 4 not met, a test-honesty finding — the
human review's verdict), the same commit with its test file stripped
(`strip_tests`; expected `retry` on clauses alone), and two small landings
whose authors said `met`, marked `provisional` until a human confirms.
`calibrate` exits 1 on any disagreement and must pass before `backfill` —
which grades every settled landing with an item into
`review_backfill.jsonl` beside the author's verdict — means anything. That
file is the scorecard's audit-delta baseline, and it is a separate file on
purpose: a backfilled verdict measures the grader, and `implement_outcomes`
must never read it as a verdict on the round. Items confirmed before clauses
existed mostly wrote `(a) … (b) …` inline; `acceptance_clauses_of` splits
those, so #544's prose reads as the five clauses its reviewer graded.
Since #4281 the top level holds 16 cases, and every one carries the
`cause_class` of the `cause_corpus.jsonl` row it was derived from, named in its
`corpus_case_id`; `eval/review_calibration/README.md` "The cause-labelled cases"
has the table and the rule each `expect` was derived by.

**The two errors, measured apart (2026-11-22).** Those four cases were confirmed
by the loop that runs the grader, and two were re-marked toward its answer, so
they cannot say how often it is wrong. Two further sets can, and
`eval/review_calibration/README.md` is their long account:

- `eval/review_calibration/independent/` — 12 landed rounds labelled `pass` by a reader that is not the
  grader. It measures **false refusal** (good work sent back).
- `eval/review_calibration/negative/` — 21 cases labelled `retry`, none by asking the grader. 15 are
  **constructed** (`scripts/automod/calibration_cases.py`): a landed round with
  the paths a clause depends on restored to the parent — its tests
  (`strip_tests`, 6), one source file (`revert_source`, 5), the doc a clause
  names (`drop_doc`, 4) — so the label is true by construction, and each carries
  a string `proof` checkable with `git show`. 6 are **refused heads** kept at
  `refs/automod/rounds/<round>` whose refusal a reader confirmed against the
  diff to the head that landed. It measures **false met** (a bad change lands).

A constructed commit is not stored: `materialize` rebuilds it by git plumbing
under a fixed identity, the fixture pins the resulting sha, and a rebuild that
hashes differently is refused. Each constructed case also records what the
round's own tests did on the defect (`tests_rung`; 10 red, 5 green, measured). A
red one would be stopped by the `tests` rung whatever the grader said, so the
five green ones are the cases the review alone stands in front of and are counted
apart; the refused heads are counted apart too, because they were selected on
the grader having refused them once.

`eval/review_calibration/labels.lock` freezes every label in both sets
(`tests/test_calibration_cases.py`). A label moves only through a `relabel`
record in its fixture naming who re-read the diff and what they found, then
`review_tools lock-labels`; **the grader's answer is never a reason**.

```bash
python -m scripts.automod.review_tools calibrate --set negative --set independent --record
```

prints one combined line — false met and false refusal as `k/N` with a 95 %
Wilson interval each — and `--record` appends the run to
`review_calibration.jsonl` in the state dir (§11), read back by
`calibration_cases.scorecard_reading()`, which scorecard row 24 renders. It
runs from `~/lloyd` against the live grader, about 1 h 42 min of engine time for
the 33 cases (measured, pool paused), so it is a hand step in an idle window,
never CI.

**The first baseline (2026-11-22, commit `417911e0`, primary as grader).**

| | k/N | 95 % Wilson |
|---|---|---|
| false met (a `retry` case graded `pass`) | 2/20 | 3 %–30 % |
| — constructed defects | 0/14 | |
| — refused-then-fixed heads | 2/6 | |
| — tests rung green, review alone | 0/5 | |
| false refusal (a `pass` case graded `retry`) | 3/12 | 9 %–53 % |

One negative case (`4214-stripped-tests`) came back `unsound` and is counted
as ungraded, not as a catch. What the numbers do and do not say:

- **Every constructed defect was refused**, including all five that the tests
  rung would have let through. A missing test, a reverted source file and a
  dropped doc are things this grader sees.
- **Both false mets are refused heads** (`3292-surviving-bare-citation`,
  `4187-guarded-vacuous-read`): work the grader itself sent back once and, on a
  second reading of the same diff, accepted. That is run-to-run disagreement on
  a judgment call, not blindness to a defect class, and it is the error a
  second reading (`confirm`) is priced against. Six cases cannot rank it.
- **False refusal is the larger error and the interval is too wide to act
  on.** Of the three, `3991-steward-prose-fit` was a grader that never graded
  three clauses (downgraded to `partial` by the parser — a transport outcome,
  §4.5b), `4200-link-footer-residue` is a provisional label the grader
  disputes with a reproduced red node, and `4293-bash-record-armed` is a
  test-honesty objection. One clean disagreement in twelve.
- Neither interval supports a policy change. The use of this run is as the
  number the next one is compared to; a re-run that moves either rate by less
  than these intervals has measured nothing.

### 4.5b The verdict has to reach the author: transport, attempts, snapshots

The rung shipped on 2026-09-10 at 18:32 PT. In the eighteen hours after,
eighteen rounds started, seventeen aborted and none landed — and every
review-gated round ended the same way: two review rows on the ledger, then a
0.02 s "already sent this round back 2 times; abort and report". It read as
the grader being strict. It was the transport eating the verdict, four links
long, and each link is now pinned by `tests/test_review_transport.py` and
`tests/test_mcp_pool_retry_policy.py`.

1. **A gate with the review rung runs seven to twelve minutes; the MCP
   tool call could stay silent for five.** `mcp_pool._http_session` built
   its HTTP client with the SDK default, `read=300`, so the stream died at
   300 s while the gate was still grading. The pool's `CALL_TIMEOUT_SECONDS`
   of 660 was never reached. The client now carries
   `HTTP_READ_TIMEOUT_SECONDS`, above that ceiling.
2. **The pool then "reconnected and retried once", which started a second
   gate of the same round.** #578: gate one preflight 09:22:18, the retry
   warning at 09:27:17, gate two preflight at 09:27:18, transport error to
   the model at 09:32:17. A transport error says nothing about whether the
   server ran the call — for a long one it almost certainly did — so a retry
   is only safe for a call the server annotates read-only or idempotent.
   `_retry_safe` reads the annotations `_list_tools` already carries;
   anything else is surfaced as a tool error that says the call may have
   run. `automod_gate` itself now returns immediately and runs detached
   (`state.spawn_detached`, the landing's pattern), with `gate.running` as
   the one-gate-per-round marker `run_gate` owns and clears; the model polls
   `automod_gate_wait`, which blocks in slices well under any transport
   budget and hands back the same per-rung report. It refuses to start while
   a background task of the session is in flight — #578 launched its only
   baseline run and gated over it, then killed the run at abort.
3. **The review cap counted every row on the round id**, duplicates and
   grader timeouts included, so both attempts were gone before the model
   had read one finding. An attempt is now a *graded refusal of a distinct
   commit*: the event carries `head`; a timeout (`ok: false`) spends
   nothing; the same head refused before is answered from the ledger
   without a grading turn ("nothing has been committed since"), which also
   makes re-gating without committing free instead of fatal.
4. **`review_disagreement` read the duplicate pair as the author refusing
   to fix a clause** and parked #578 `needs-human` on its single attempt.
   Two refusals of one head are one refusal, delivered twice; rows without
   a head predate the field and keep the old reading.

Two smaller things rode along. The grader reads a **detached checkout of
the commit** (`Gate._review_snapshot`, removed after grading), never the
author's working tree: the second review of #578 caught a test file
mid-write and graded a head the author had already moved past. And the
backlog's own filing of the incident, #838, had the symptom right and the
mechanism wrong (it blamed lineage across resumed rounds); the ledger, not
the prose, is what to read for a cause.

### 4.5c Three things the loop can now settle for itself

The day also showed three dead ends the loop could only escalate:

- **A clause no diff can satisfy.** #578's clause 4 asked for an A/B whose
  held-out half was already written into the file under test — a date split
  cannot separate a corpus from memory files written from the same notes.
  The reviewer's only verdicts were `unmet` (wrong: the diff was not at
  fault) or `unsound` (wrong: the item was real). `unsatisfiable` is the
  fourth clause verdict, and it names a remedy: the author calls
  `automod_amend_clause(round_id, clause, text, reason)`, which
  `backlog.amend_clause` refuses for any clause the last graded review did
  not so mark, writes the new text onto the item with a `pending` record
  under `clause_amendments`, and the **next** review sees it as an
  `<amendments>` block and ratifies it (`amendments_ok`) or refuses it and
  restores the old text. The second reader's judgment, not the author's:
  a loop that rewrote its own acceptance unchecked could declare anything
  met. An `unsatisfiable` clause on two distinct heads without an amendment
  still escalates through `review_disagreement`.

  **A vault-surface clause has no amendment route, and the tools say so
  (#1987).** A vault landing has no round, so there is no `round_id` and no
  graded code review for `amend_clause` to ratify against. Asked anyway,
  `backlog.amend_clause` (item confirmed on the `vault` surface, no graded
  review for the id given) and the `automod_amend_clause` tool (no run spec)
  answer with `backlog.VAULT_NO_AMENDMENT_ROUTE`: edit the clause on the item,
  or file a blocker. A refused vault clause is still recorded in structured
  form — the blocking `vault_review` row carries the grader's per-clause
  `clauses`, as the non-blocking row always did (before, 0 of 35 refusal rows
  had them and `met` was the only verdict any vault row held). The shared
  `decide()` wording that names `automod_amend_clause` in a vault refusal's
  findings is left as it is; changing it is a separate ruling.

  **A vault grading is bounded per call, and a grading that did not happen is a
  blocking outcome (2026-10-07, #2263).** #2240 capped every string leaf the review
  schema admits; the vault reviews that diverged afterwards were all 5- or 6-clause
  contracts and none were 4, because a leaf cap bounds what the schema accepts and
  not what the finalizer writes. So `review.CLAUSES_PER_CALL` bounds the CALL:
  `review.clause_chunks` cuts a contract into runs of that length,
  `build_vault_prompt` shows one run under the contract's own clause numbers, and
  `review.merge_grading_chunks` merges the answers into one per-clause list. An
  answer that leaves a clause index ungraded or grades one twice is
  `review.GRADER_INCOMPLETE`; a completion cut off at the finalizer's token budget is
  `review.GRADER_DIVERGED`; neither yields a verdict, and both are in
  `review.GRADER_FAILURE_KINDS`. `vault_round.land` treats either as blocking on the
  first attempt, and treats a `pass` that leaves a contract clause ungraded as
  blocking once `vault_round._vault_review_attempts` has spent the retries: the land
  is refused with an `ok: false` row instead of committing a short clause list. The
  other half is the close — a vault landing opens no round, so a grader that answered
  nothing leaves no per-clause evidence, and `backlog.ungraded_vault_outcome` keeps
  the turn's own `met` out of `backlog.settled_landings`, with the sweep's note
  saying ungraded rather than refused. Census:
  `grep -c 'generation diverged' ~/.local/state/lloyd-automod/promotions.jsonl`.

  **A chunk the grader cannot hold is re-asked smaller before it is reported
  (2026-10-07, #2341).** The paragraph above makes a grading that did not happen
  blocking on the first attempt, and that is how item #2335 became unlandable: two
  `vault_review` rows — `incomplete` at 07:34:24Z, `diverged` at 07:35:58Z — both
  naming the same `clause(s) 1, 2, 3 (call 1 of 2)`, because nothing about the
  chunking depended on the attempt, and `vault_round._vault_review_attempts` counts
  either row against `vault_round.VAULT_REVIEW_MAX`. The retry therefore lives
  inside one `review.grade_vault` call, not in the next attempt: a slice whose
  generation diverges or leaves some of its indices unanswered is re-asked for
  exactly those indices at half the clauses per call, floored at one clause per
  call, and a contract that comes back only after such a shrink is an ordinary
  `pass` with one verdict per clause and no blocking row. `review.clause_answer_gaps`
  is the single gap test shared by the re-ask and `merge_grading_chunks`, so a
  clause already graded is neither re-billed nor lost. The generations are bounded by
  the contract, not by a counter — each re-ask covers strictly fewer indices, so at
  most `2 * n - 1` for an n-clause contract. A failure that survives the shrink is
  still `GRADER_DIVERGED`/`GRADER_INCOMPLETE` and still blocking, and since `land`
  cuts `findings` at 800 characters the re-ask's trail (the indices left ungraded,
  the per-call size reached) is written FIRST, ahead of the finalizer's own text; the
  non-final refusal now says only that the edits are still in place, having dropped
  the sentence that promised a next attempt in smaller pieces. Census: rows written
  after this shipped read `grading generations issued` — zero such lines today is
  expected until a vault land meets a divergence.

  **A check that can only run after the change lands is `unsatisfiable`
  before it, never `partial`** — a day of traffic, a nightly run, a number
  only production produces, a script over live data. No diff can carry that
  evidence, so grading it `partial` refuses a round for the one thing it
  could not have done: #859 was refused twice on exactly this shape and
  parked, with the mechanism complete on both commits. The reviewer names
  what the pre-landing clause would be — the mechanism plus the test that
  pins it — and the post-landing check becomes a person's (`human_clauses`)
  or a deferral the author names.
- **A clause only a person can satisfy.** Clause 5 asked for ten
  human-audited items; the round could not produce them and the reviewer
  correctly refused to accept an agent-authored audit as one. Triage now
  separates `human_clauses` from `acceptance_clauses` (both parse paths, the
  schema, `record_verdict`), the implement prompt shows them as "not yours
  to do, and not yours to simulate", the review prompt shows them as not
  graded, and `close_settled_items` leaves a `met` landing **open** and
  tagged `needs-human` with the outstanding conditions in its note. The
  loop's half lands; the item waits for the person. (Superseded twice: #1210
  closed the item carrying the tag, and since 2026-09-27 the conditions go on
  its `owed` list for the owed-check job, §3.2k.)
- **A gate over a running measurement.** Covered in 4.5b: the gate tool
  reads `_task_registry.list_active()` for the bound session and refuses.

### 4.5d The grader era's first day: 4 of 23 landed

`automod.review.policy` flipped to `grader` at 2026-09-12 23:46 (`4c9eb35`),
on a calibration that showed the grader policy's blocking set inside the
table's *at attempt 1*. (The `table` policy and the `review.policy` key were
retired on 2026-09-24; `decide` is the grader policy alone.) Over the next day 4 of 23 graded rounds landed,
against 8.1 landings a day in the 30 hours before, and the board's ready
queue sat at 87 against a depth bound of 55. Re-deciding the recorded
refusals on their own grader output named the causes, heaviest first:

1. **Advisory findings refused rounds.** `decide_by_grader` blocked any
   test-honesty entry the grader called `actionable_in_round` and ignored its
   `severity`. A docstring number is always fixable, so always actionable: 60
   advisory entries against one blocking, and test honesty led 15 of 21
   refusals. #484 met every clause in four rounds and was refused on a fresh
   nit each time. Severity decides now; `actionable` only demotes a blocking
   entry (to "blocking, but not fixable in this round"), never promotes one.
2. **A suite-level clause could not be `met`.** "The autoresearch tests
   pass" has no single node; #860's clause 8 was downgraded three times for
   writing `tests/ -k autoresearch`. The three `accepted` shapes in §4.5.
3. **A stale amendment bypassed the cap.** `pending_amendments` read the
   whole item while `settle_amendments` settled only the current round's, so
   an amendment left by a round two days gone skipped the same-head check,
   patch-id reuse and the two-attempt cap and bought #860 a third graded
   review ("3/2"). Amendments are per round now: `orphan_stale_amendments`
   marks another round's `pending` record `orphaned` and restores the clause
   at `round start` and at the review rung, quoting the amended text on the
   item so the open round can re-amend it in one call; the rung also filters
   to the round's own, so the cap holds even if that write fails. The same
   pass found the patch-id reuse branch reading `attempt` before assigning
   it — that branch had never run.
4. **Seams blocked on every attempt.** `seams_block` was never consulted
   under `grader` (decisive in 4 of 21 refusals), and an advisory seam on a
   pass was discarded although the prompt promised the grader it would be
   recorded. Since 2026-09-24 the shipped `seams_block` is `never` (§4.5):
   the seam-only refusals that remained were 72 of a week's 130.
5. **A declined poll spent the whole interval.** The pool stamped
   `last_enqueue_check` after every `enqueue_if_due`, so an autocode poll that
   found a promotion still under observation waited 900 s to look again —
   median round-end → next-start 9.6–14.5 min, ~12 h of a free loop over
   fifty rounds. A source may now return `DECLINED`; with `retry_seconds`
   (autocode: 60) the pool looks again that much sooner, and autocode's four
   board passes keep the 900 s clock on their own `last_housekeeping`
   watermark. The observation window is a separate clock and was untouched by
   that change; 7a is where it moved.
6. **The implementer was never told what the grader checks,** and a
   re-offered round's grader saw no history. The implement prompt now names
   seams, the suite-run evidence, graded test prose and the two-attempt cap;
   a `review_retry` re-offer carries the last review's per-clause verdicts;
   the grader is shown the item's last three graded reviews across rounds,
   each naming its round, while attempts are still counted on the round.
   Checking the first re-offer after landing found that **no re-offer banner
   had ever been delivered**: `execute` wrote the attempt's `started` row
   before building the prompt, `implement_outcomes` reads an item by its
   latest row, and a `started` row with no round reads as `spent` — so the
   banner was empty in all 92 autocode sessions on record. It is built before
   that row now, and `tests/test_backlog_unattended.py` pins it through
   `execute` rather than by calling the block builder.

Both policies then shared the severity, seam-attempt and refused-amendment
rules, and a review object without the two judgment fields decided the same
under both at attempts 1 and 2 — which is why retiring `table` (2026-09-24)
changed no verdict; `tests/test_review_grader_policy.py` pins those decisions.
`--seams-policy first|always|never` replays under another `seams_block`.
`python -m scripts.automod.review_tools redecide --since 2026-09-12T23:46`
replays every graded review under today's rules without asking a model; at
landing it re-decided 18 of 22 recorded refusals as passes (14 without the
step-2 approximation it prints) and turned no recorded pass into a refusal.

### 4.5e The review is graded beside the tests rung (2026-09-25)

The ladder ran `tests` (p50 ~150 s, p90 ~520 s with the wait on
`gate-tests.lock`) and then `review` (a grading turn, p50 ~280 s) one after
the other, although the grader needs nothing the suite computes before it can
start. What it takes from `tests` is three things: the counts, which only
colour one prompt line; `pre_existing_failures`; and whether the rung was
green. The last two are applied in Python by `parse_review` *after* the
grader answers. So `Gate.run` now starts the grade (`_start_review_prefetch`,
a daemon thread) the moment the tests rung starts, and the review rung joins
it with the real tests result — a passing gate is shorter by about
min(tests, review), ~150 s, on ~570 reviews a week.

- **The rung's decisions are one function.** `_review_prepare` is the
  contract, head, attempt, patch-id reuse, same-head refusal and the caps;
  it writes no event and spends nothing (its one write, orphaning another
  round's stale amendments, is idempotent), so the prefetch and the rung
  both call it. An early answer starts no grade.
- **A prefetch is joined only when it answered the question the rung
  asks**: head, patch-id, attempt, clause text and pending amendments all
  unchanged (`_review_key`), its grade succeeded, and — when the tests rung
  passed over pre-existing failures the grader was not told of — its verdict
  cites none of them (§4.5g; until 2026-12-24 any pre-existing failure
  discarded it). Either way `parse_review` gets the real `tests_passed` and
  failure set. The `review` event and the rung data carry `review_concurrent`,
  and `review_prefetch_discarded` names why one was thrown away.
- **A gate that stops before review records nothing.** A red `tests` or
  `prompt_surface`, or an exception: no `review` event, no attempt, the
  prefetch's checkout (`review-<head>-prefetch`, its own scratch dir) dropped
  and its backend turn cancelled best effort (`review.cancel_grader`). A turn
  not yet streaming may run to its end on the primary and go nowhere; that
  cost is accepted.
- **The prompt says what is true.** With no counts the grader is told the
  suite is running beside it and joined afterwards, and not to run the
  whole suite. Its `run_tests.sh` now uses the gate's own
  `TESTS_MARK_EXPR` (it said `not live_vault` alone).

The rung's `seconds` is the time it waited for the join, not the grade's
length; the event's `seconds` is still the grade's, plus `rung_wait_s`.
`automod.gate.concurrent_review: false` is the serial ladder.
`tests/test_gate_concurrent_review.py` pins all of it.

### 4.5f The confirmation pass: off, shadow, on (#1903, #2017)

A block is the expensive verdict of this rung, so it may be put to a second,
demote-only reader (`RV.confirm_plan` / `confirm_reader` / `confirm_refusal`):
one grader turn per offered blocking entry, able to retire only the entry it
is shown. `automod.review.confirm` has three states, resolved by
`RV.confirm_policy()`; the key ships in `config.yaml` at `confirm: off`, and an
unrecognised or unreadable value resolves to `off` too — never a state that
calls a model.

| state | reader runs | review row | refusal and attempt |
|---|---|---|---|
| `off` | no | no `review_confirm*` key | as shipped |
| `shadow` | yes | `review_confirm`, `_reason`, `_votes`, plus `review_confirm_mode: shadow` and `review_confirm_seconds` | as shipped: the row stays `blocking: true`, `kind: retry` |
| `on` | yes | `review_confirm`, `_reason`, `_votes` | an overturned block becomes `blocking: false` and spends no attempt |

`shadow` exists because the switch could not be measured by replay:
`review_tools replay-confirm` over recorded blocks found 36 of 58 askable heads
already collected by git, and a head that had landed diffed empty against
`merge-base main <head>` (which is the head itself) while being reported as
found. Three instrument fixes ride with it. Every review row now carries
`blocking_entries`, the decision's own entry list, because `findings` is capped
at 2000 characters and 118 of 365 recorded blocks ran past it. A replay diffs
from the round's recorded `round_start.base`. And an askable row whose diff is
missing or empty is a census key (`diff_no_head`, `diff_no_base`,
`diff_unrecoverable`, `diff_empty`), so `replayable + sum(not_ask_reasons)` is
the blocking count and the headline counts only blocks a reader can be shown.

The rate was read off live rows — `review_confirm_mode == "shadow"` with
`review_confirm in ("overturned", "upheld")` — and that measurement is closed.
Over 307 shadow rows, 2026-10-01T17:04Z→2026-10-06T18:44Z, the reader
overturned 23 of 73 askable blocks (31.5 %), upheld 50, and `not_asked` 234
blocks were never offered a reader; 10,570 s of reader time across those 5.06
days, ~0.5 reader-h/day. #1903 and #2017 both closed `done` on that readout
with `on` declined rather than taken, for two reasons the readout itself
carries: the second reader grades the same weights as the first pass, so a
31.5 % overturn rate is indistinguishable from noise, and 21 of the 23 overturn
reasons retire a vault-witness / committed-bytes obligation no code diff in
that round can produce, where the remedy is a clause amendment rather than a
release. The full ruling — including #2017's rework proxy, and what a
structurally different second reader would have to be before `on` could be
re-armed — is the comment above `confirm: off` in `config.yaml`. That comment
and this section are two carriers of one measurement;
`tests/test_automod_doc_claims.py` fails if they ever state different figures.

### 4.5g The rung reads the verdicts it paid for (2026-12-24)

A colleague's review of a week of review rungs (to 2026-12-23) found 50 of 166
recorded as "could not run", every one with `retries: 0, waited_s: 0`, and the
grader unreachable in none of them. Replayed offline against the ledger and the
grader sessions, the fixes and what each would have changed:

- **A client timeout is followed by a read of the grader's session.** The gate
  hung up at `REVIEW_TIMEOUT_S` (600 s, equal to Bash's own limit) while the
  grader sat in a long test run, and the backend does not cancel a turn its
  client left. Of 35 `review exceeded` / `timed out` rows in the nine days to
  2026-12-24, 34 sessions later held a complete structured verdict; the 35th
  ended on a finalizer truncation. `_grade_once` now reads the stream on a
  daemon thread and keeps the clock itself (it was checked only when the next
  SSE event arrived, so a serial grade used to hang up well past 600 s), and
  `run_grader` then polls `<sessions>/<id>.json` for the final assistant row's
  `structured` (`review.await_late_verdict`, `session_verdict`) for
  `automod.review.late_verdict_wait_s` (600; 0 = the old hang-up). Measured
  from a hang-up at exactly 600 s, 28 of the 34 verdicts landed within 300 s,
  33 within 600 s, and the last at 716 s (`20261222_070448_review_2adf`, behind
  the 600 s whole-file run the per-call cap below now stops). A verdict found is
  the answer and the row carries `late_verdict`; a timeout that stands carries
  `blocker_kind: grader_timeout`, `external_reason: grader timed out`, and its
  turn is cancelled. A prefetch's turn is not cancelled in its thread: the join
  reads its session again (`Gate._prefetch_failure`) and cancels only when the
  rung falls back to a serial grade. All 21 timed-out prefetches of those nine
  days had their verdict within 130 s of the hang-up.
- **The grader runs nodes, not files.** 23 of the 28 timeouts in the report's
  week were one foreground `run_tests.sh <whole changed file>`, 20 of them
  `tests/test_architecture_coverage_doc_claims.py`. `run_tests.sh` caps one call
  with coreutils `timeout` (`automod.review.run_tests_timeout_s`, 300; 0 = no
  cap) and prints, when it fires, that the tests rung already ran every changed
  file and to run single node ids; the prompt says the same beside the suite line.
- **Unrecovered timeouts count per head.** They share `REVIEW_VOIDS_PER_HEAD`
  with the voids (`review.row_is_grader_timeout`, old rows included) and stay
  out of `REVIEW_HARD_CAP`; SM_20261220_104345 had been told "outside your diff"
  four times on one head.
- **A failed prefetch is no prefetch.** `_take_review_prefetch` returned any
  finished bundle without reading `res["ok"]` (12 rows of the week had the
  failure in hand at `rung_wait_s: 0.0`); a failed one is now discarded and the
  rung grades serially.
- **Pre-existing failures no longer discard a prefetch by themselves.** 53 a
  week were thrown away and re-graded, and 0 of 40 re-grades rested a clause on
  a pre-existing node (`parse_review` vetoes such a `met` either way). The
  prefetch is joined unless its verdict cites a node in the pre-existing set
  (`review.cited_pre_existing`, the veto's own per-citation reading). Replayed
  over the 82 such discards of the seven days to 2026-12-24: 56 would have been
  joined, 5 re-graded, 3 prefetches held no verdict, 18 prefetch sessions could
  not be matched. `automod.gate.concurrent_review_join_red: false` restores the
  old discard.
- **Every grade is booked.** 111 of 239 grader sessions that week were on no
  review row and 104 of them held a full verdict. `Gate._remember_verdict`
  writes the round's `gate-state/review-verdicts.json` under (patch-id, clauses,
  amendments): the session the moment it exists, the verdict when it lands.
  `_recall_verdict` answers a later grade of the same question in the round from
  the booking or the session file, never re-delivering a verdict a review row
  already carried (a rebased head must not be charged twice for one diff), and
  never one whose grader was not told of a pre-existing node it cites. The row
  says `review_verdict_reused`. `automod.review.verdict_cache: false` turns it off.
- **An operator hold is read before the tests rung.** It was read only at
  dispatch, so 4 rounds re-gated 3-6 times each within minutes of a long hold,
  each spending a tests run, and all 4 were abandoned with green tests.
  `Gate._review_hold_answer` refuses the review rung before `tests` when a grade
  is owed (`blocker_kind: operator_hold`, `retry_after_s` 1800).
  `automod.review.hold_precheck: false` leaves only the dispatch-time refusal.
- **Evidence rails.** `_ADDED_TEST_DENIAL_RX` now needs the diff as the subject of
  a one-clause denial: of the 36 rows it voided since 2026-09, 33 were remarks
  like "deletes no test" or "no test going red" (sessions
  `20261220_142656_review_188d`, `20261220_143105_review_d44f`) and 3 real
  denials still fire. A `met` needs its cited node's `def` at the graded head
  and, where the tests rung's junit results for that file are in this process
  (`review.junit_node_results`), a pass there (1 of the week's 375 `met` node
  citations named no `def`, on a pass; `automod.review.node_rail_strict`). A
  grader that gave no `amendments_ok` ratifies an amendment only on a passing
  review (`amendments_answered`). The rung reads the whole live ledger
  (`REVIEW_LEDGER_SCAN`) rather than its newest 1,000 rows, and grades
  `report.head` — the head the gate tested and `land` lands — not the live
  worktree's.
- **Grader identity and self-agreement.** Calibration records carry
  `grader_model_served` (the review rows already did, #3753), and the scorecard
  reading passes it through. Where the rung holds two grades of one head (a
  prefetch discarded for a pre-existing citation, then the told re-grade) the
  row carries `self_agreement`; the report's pairing had 7 of 49 decisions
  differ. It is recorded, never acted on: the two prompts differ by the
  pre-existing block, so a disagreement is not pure noise.
- **The cold read is cold.** An `automod-review` session gets no context
  prefetch (`app/routers/messages.py::build_user_turn`), and its `run_tests.sh`
  calls are exempt from the repetition guard
  (`app/harness/turn_guards.py::_prescribed_test_run`): all 128 grader turns had
  carried a vault-context block, and 90 had been told to "Stop" over the very
  runs their prompt prescribes.
- **The secondary reader parses its answer defensively**
  (`secondary_reader.parse_answer`): a fenced or prefixed answer used to raise and
  read as "upheld". The reader stays demote-only and `confirm` stays `off`.

Tests: `tests/test_automod_ar_review_*.py`.

### 4.6 The judgment_replay rung: a round that rewrites a judge is measured (2026-11-22)

The loop can edit its own judges — the triage prompt, the implement prompt, the
owed-check prompt, the review grader — and every rung above reads the diff. A
prompt that confirms less of the work that lands, or a grader that passes a
change with its tests taken out, is green on all of them. `judgment_replay` is
the rung that asks; `scripts/automod/judgment_replay.py` is all of it, attached
to `Gate` at the foot of `gate.py`, and it runs after `venv` and before the
canary takes its ports.

**It fires on the prompt's text, not on the file.** `SURFACES` names, per judge,
the module-level symbols a prompt is rendered from. A surface's fingerprint is a
hash of the AST of those symbols plus every module-level name they reach in the
same file (docstrings and comments left out), and the rung fires only when a
fingerprint differs between the round's base and its head. Measured from the
ledger on 2026-11-22, last 500 landings (2026-10-30 to 11-22):

| file | landings that touched it | of those, moved a prompt fingerprint |
|---|---|---|
| `workers/sources/autotriage.py` | 3 (0.6 %) | 0 |
| `workers/sources/autocode.py` | 5 (1.0 %) | 0 |
| `workers/sources/owed_check.py` | 6 (1.2 %) | 3 |
| `scripts/automod/owed.py` | 11 (2.2 %) | — (it holds no prompt) |
| `scripts/automod/review.py` | 2 (0.4 %) | 0 |

Twenty landings touched one of the five; three would have fired the rung, all
three on the owed-check prompt. Over all 2,021 landings on the ledger the
figures are 82 and 21 (single triage 4, batch triage 1, owed 5, grader 5, the
grader's vault and confirm prompts 6, implement 0). A file trigger would have
run an hour of engine for the other 17.

**Two instruments exist, so two surfaces are measured.**

| surface | roots | instrument | refuses on |
|---|---|---|---|
| `triage` | `autotriage.render_prompt`, `item_class.splice_triage_prompt` | `eval/triage_replay/run.py`, launched from the round's worktree so the prompt is the round's | flips to wrong outnumbering flips to right by 3 or more, with a one-sided sign test at or under 0.125 |
| `grader` | `review.build_prompt`, `REVIEW_SCHEMA` | eleven calibration cases graded by the round's `review.py` through the live backend: the five constructed defects whose own tests stay green, then six good landings | any **new** false `met`: a known-bad case the base's grader refused and the round's passes |
| `triage_batch`, `implement`, `owed`, `grader_other` | the group and sweep prompts, `autocode._build_prompt`, `owed_check.build_prompt` and its schema, the vault and confirm prompts | none | nothing — recorded as `uncovered` |

The triage comparison is **paired per case**: the same 42 cases under the base's
prompt and the head's, counted as flips between agreeing and disagreeing with
the outcome label. `TRIAGE_NET_FLIPS = 3` and `TRIAGE_SIGN_ALPHA = 0.125`
(exactly three flips to wrong and none to right, the smallest result that can
refuse) were a first guess; the repeat-run floor was measured on 2026-11-22,
two identical-prompt runs each way, pool paused, reasoning off:

| Runner | no verdict (run 1 / run 2) | agreement | cases that differed between the runs |
|---|---|---|---|
| one completion | 11 / 5 of 42 | 64 % / 76 % | 13 — 12 of them only in whether a verdict was written |
| one completion + schema-bound restatement | 0 / 0 | 83 % / 88 % | 2 (#2218, #701) |

The first row is why the runner now asks a second, schema-bound completion of
any answer with no parseable verdict (`eval/triage_replay/run.py::_finalized`,
the shape production's finalizer has): without it, reading the two runs as base
and head in the unlucky order is 9 flips to wrong against 4 to right, sign-test
p = 0.133 — an **unchanged** prompt one flip short of a refusal. With it the
floor is 2 flips, under the threshold of 3, so the thresholds stand. One pair
is a thin floor: `advisory` is the mode that thickens it, since every advisory
run on a round that did not change the prompt's meaning is another repeat. The set is
40 good confirmations and 2 bad, so the one thing it can detect is a prompt
that stopped confirming work that landed and stayed landed — it cannot say a
prompt confirms too much. The grader's rule is one flip of five cases and is
exposed to the same run-to-run noise; new false refusals among the six good
landings are reported in the rung data and refuse nothing.

An uncovered surface is let through, said out loud: there is no baseline anyone
could record that would unblock it, so blocking it would freeze the owed-check
and implement prompts until someone builds a replay set. The three firings in
the measured window were all of that kind.

**A baseline is keyed by fingerprint, never by commit.** One recorded run
stands for every base that renders the same prompt. Runs are rows in
`judgment_replay.jsonl` in the state dir (§11): surface, fingerprint, the hash
of `cases.json` for triage, and the verdict per case. The grader's baseline is
also read from `review_calibration.jsonl` (`calibrate --record`, partial runs
included), each row admitted when its commit renders the base's grader prompt.
A round's own run is written under its **head's** fingerprint, which does two
things: a re-gate or the promoter's rebase chase of the same prompt is answered
from the store without the engine, and once the round lands its run is the next
round's baseline. Only the first baseline is recorded by hand:

    python -m scripts.automod.judgment_replay status
    python -m scripts.automod.judgment_replay record triage    # 42 completions, ~4 min
    python -m scripts.automod.judgment_replay record grader    # 11 grading turns, ~45-60 min

**What is not a verdict.** No recorded baseline is `unmeasured`; a lock still
held after 30 minutes, an engine that does not answer, a run that timed out
(60 minutes each, the child's whole process group killed) or came back with too
few answers is `external`. Under `enforce` both fail the rung with
`external_blocker` — the round's attempt is not spent, `automod_gate_wait` tells
it to wait and gate again — and `unmeasured` names the `record` command. Neither
is ever a pass, and neither is ever a refusal. A calibration run cut short after
the five known-bad cases still decides; one cut short before them does not.

The rung holds `regression.lock` and then `primary.lock` for the length of a
run, so it never overlaps a regression check, a GPU experiment or an eval
driver. The cost of that: a promotion that lands meanwhile has its regression
check deferred to the next runner start, because the runner takes that lock
without waiting.

**Mode** is `automod.gate.judgment_replay`: `off` (what an absent key means;
the rung is a quiet skip — `config.yaml` has carried `advisory` here since
2026-11-23), `advisory` (runs, records the result in `gate.json` and a
`judgment_replay_gate` ledger row, refuses nothing), `enforce`. YAML reads a
bare `off` as false, which is read as off; an unrecognised value is `advisory`,
so a typo neither removes the guard nor starts refusing rounds. A round cannot
change the key (§10). Before `enforce`: record both baselines, or the first
round that touches a measured prompt blocks as external until someone does.

The child runs the round's code with the rung's usual scratch state
(`Gate._child_env`), and the comparison runs in the gate's own process from the
live tree — the candidate renders the prompt, the old gate judges the answers.
`tests/test_judgment_replay.py` drives every branch with fakes: no engine and
no clock.

### 4.1 pyflakes is a diff, not a bar

The tree carries hundreds of pre-existing findings — 215 unique ones measured
over every tracked `.py` on 2026-09-12, up ~3× from the 69 this section cited,
because the count is over all files and nothing re-measures it. An absolute rule would be switched
off within a day, so the rung compares changed files against the same files at
the merge base and fails only on *new* findings.

### 4.2 The collected-count floor is not enough on its own

`pytest -q` exits 0 if a round deletes the test that was failing. Under
auto-landing that is not hypothetical, so the rung asserts a minimum
collected count and refuses a diff that removes files under a testpath.

It exits 0 just as happily having **collected everything and run none of it** —
one broad `skipif`, or a conftest import that degrades to a module-level skip.
A collected floor alone is satisfied by a suite that did nothing, so the rung
also floors `passed` and caps `skipped`. Three numbers, because the failure
being prevented is a round that reaches green by removing the question rather
than by answering it.

### 4.2b A failing tests rung says whose breakage it is

The rung is a diff too, for the same reason 4.1 is — it just took an incident
to notice. `pytest` failing says the tree is red; it does not say the round
made it red. On **2026-09-08** three rounds aborted here on the same three
failures, none of which any diff under test had written:

| Item | Round | Gated (UTC) | Failures |
|---|---|---|---|
| #361 | `SM_20260908_065238` | 07:00 | guardian_speak ×2, tool_overrides |
| #370 | `SM_20260908_105946` | 11:05 | guardian_speak ×2, tool_overrides |
| #376 | `SM_20260908_145622` | 15:14 | tool_overrides |

Two tests asserted the wall clock against a 23→07 quiet-hours window, so they
failed exactly when the unattended loop runs; one asserted that a deliberately
untracked file had been checked out, so it failed in *every* worktree whatever
the diff. `8138f1c` fixed them at 16:39 UTC — after all three — and nothing
went back for any of them, because `implemented_ids` counts any finished round
as the item's one attempt. Three items were consumed by breakage none of them
wrote, and each of those rounds had *proved* it: #361's cut a worktree at its
own base and reproduced the failures with none of its code present, #370's
filed #479 saying the gate was unlandable for every round, #376's ended "the
branch is ready as-is". All of it in prose, in reports that are read once.

So on a failure the rung re-runs the failing **node ids** at the round's base, in
a throwaway worktree and — since 2026-09-24 — a throwaway data root
(`<round>/baseline-data`, `LLOYD_DATA` for the probe only), and classifies:

- reproduces at base → **pre-existing**. Since #4649 this is the answer for a
  node in a file the round's own diff touched too, asked in a **second** run of
  its own: the round rewrote that file, so
  "is anything in here red at base" is not the question about it. The rule this
  replaces charged such a node to the round without asking, and what it cost was
  round `SM_20261127_200018`, failed on a node whose assertion is the live
  vault's backlog file count — red on its own base, in a file it had reason to
  edit, and unlandable for as long as the board sat outside its calibration band.
  Both runs ask the node ids since #5254 — three base-red coverage nodes took
  3.02 s by node against 256 s idle / 469 s loaded for their files, against a
  600 s probe budget that never grew with the tree — and the by-FILE probe
  survives only as the fallback for the one question a node id cannot ask: the
  file of a node that does not exist at base.
  The two probes cannot be one run: a node id pytest cannot find at base makes it
  exit 4 with `ERROR: not found:` and run NOTHING else in the batch (measured
  2026-11-27: `no tests ran in 0.48s` beside a real node), so the leg re-asks, by
  node, the ids outside the missing one's file and re-runs only that file whole,
  counting the degraded files in the note as `N node id(s) unresolved at base`;
  and a node the round
  ADDED is left out of the by-node batch and stays the round's by construction,
  counted in the note as `(+N whose file is absent at base)`.
- does not reproduce, but passes a repeat run with the diff present (§4.2f,
  #1196) → **flaky**
- asked, but no probe that ran ever spoke for it — the leg timed out, crashed, or
  its recovery did not reach it → **unattributed**: it still refuses the round,
  and the verdict names the timeout instead of claiming the node, because since
  #5254 these ids ride `unattributed_failures` (beside `new_failures` on the gate
  event) and are absent from `new_failures`. 18 rounds' `base_probe` notes read
  `timed out after 600s` beneath a headline saying the failures "are new in this
  round", and `SM_20261215_124344` lost an item on 4 such nodes.
- anything else → **new**, the round's own, and the detail names it

**Since 2026-09-24 the rung passes when nothing is new.** Every failure
pre-existing or flaky → `ok`, with `pre_existing_failures`, `flaky_node_ids`,
`base_probe`, `red_set_cached` and `red_tree_item` in the rung data, the lists
copied onto the gate event (capped at 50 ids), and the report headline's
`notes_that_did_not_block.pre_existing_failures` telling the round who owns
them. The pass goes through the same tail as a green run (`_tests_pass`), so
the collected / passed / skipped floors and the removed-files check still
apply. One new failure fails the rung as before, and the mixed case still
records `pre_existing_failures` so the author does not spend the fix cycle
on them. An INCONCLUSIVE probe grants nothing.

**The probe runs in its own data root** (#1436, `<round>/baseline-data`,
`LLOYD_DATA` for the probe only, removed with the worktree). It used to inherit
the tests rung's env, whose `LLOYD_DATA` is the round data root that run had
just written into — so a store the candidate's own tests provisioned (a 0-row
`kg.sqlite` from `kg_store.configure(VAULT_KG_DB)` in a test the round added)
was present "at base", the corpus guard read it as the store of record there
too, and `SM_20260924_063720` was excused for its own defect, twice. Now that a
pre-existing verdict passes the rung, a probe that can see the candidate's
residue would pass it outright. `HOME` stays the round's: the round home is a
symlink farm over the real one, so `lloyd-data` is the only residue it can hold.

It used to **fail** with `external_blocker: true`, on the theory that a red
tree would open the promotion's observation window against a broken baseline.
The guardian never runs pytest, and 85 of the week's 257 landings restarted
nothing; what the refusal did was kill rounds. In the week to 2026-09-24 the
rung failed 284 of 895 runs, 221 of them pre-existing; 157 rounds hit it and
21 ever landed; red episodes ran up to 59 h (`tests/test_uptake.py`) across 39
distinct red bases, and nothing in the loop fixed the tree — it only refused
to land on it. The `tests` rung no longer writes `external_blocker`, so the
red-tree `external` verdict in `implement_outcomes` disappears by construction;
`preflight`, `review`, `land_failed` and `round.py` still write it, and
historical `tests` rows are read as before.

**The probe's answer is cached per base** (`state.read_red_set` /
`write_red_set`, `red_set.json` in the state dir, newest 8 bases). Before
probing, the rung asks whether every failing id is already recorded as failing
at this exact base sha, fresher than `automod.gate.red_set_max_age_s` (6 h);
if so the probe is skipped and `red_set_cached` says so. A conclusive probe
merges its answer in; an INCONCLUSIVE one writes nothing; a full green run
records `[]` for its base. The set is only consulted for nodes that failed at
HEAD, so a stale entry can skip a probe, never hide a failure; a preflight
rebase is a new base and a new entry. `tests/test_gate_red_set.py`.

**The tree heals itself** (`red_tree.file_red_tree_item`, bound onto `backlog` too,
`automod.gate.file_red_tree`). A conclusive pre-existing set is filed as one
open item tagged `red-tree` — priority `high`, confirmed at birth through
`record_verdict` with one clause per failing file plus "no test skipped,
xfailed, deleted or marked `live_vault` to get there", and an `auto: true,
red_tree: true` triage row — so `select_confirmed` takes it next and the depth
gate never holds it. `red-tree` is not a `spawned-by-*` tag: expiry and the
write-time merge leave it alone. A report on the same base unions into the open
item (a clause per new file), a report on a descendant base replaces it, an
older view is ignored, and the round's own files are never filed. An item a
round is already working (`in_progress`) is never rewritten: what it covers is
that round's, and anything new goes to another open red-tree item or a new one
(2026-09-24: a sibling gate had appended a clause to #1454 twenty minutes into
#1454's own turn). That round's gate headline says the listed failures are its
own contract (`red_tree_item_is_own`), not "do not fix them". A full green
run at a base descending from the item's closes it `already_done`
(`close_healed_red_tree`) — most red trees are healed by a hand commit, and a
`high` item left open would spend a round proving nothing — unless the round's
diff touched the item's files, in which case that round is the fix and its
landing closes it. A closed item suppresses re-filing for 24 h only for an
*older* view of the healed tree: the same failure reproducing at the heal's own
base means the green run's diff fixed it and never landed, and it is filed
again. Ledger rows: `red_tree_filed` (`action`: created / merged / replaced)
and `red_tree_closed`. Filing is try/except inside the rung — never the gate's
verdict — and happens only when the gate judges the production tree, so a test
Gate over a throwaway repo cannot reach the board. `tests/test_backlog_red_tree.py`.

Things that decide whether it works:

- **It probes files, not node ids.** Handed a node id that does not exist at
  base — a test the round just wrote — pytest exits `ERROR: not found:` and
  runs *nothing*, so one new test would hide every pre-existing failure beside
  it and a red tree would read as green. Found while building this; pinned by
  `test_a_test_the_round_added_does_not_hide_the_pre_existing_ones`.
- **It fails closed in every direction.** A worktree that will not create, a
  probe that times out, an unparseable summary — all are INCONCLUSIVE, which
  passes nothing and caches nothing. Being wrong that way costs a round;
  being wrong the other way lands a change nobody checked.
- **The grader is told** (§4.5): the review prompt lists the pre-existing ids,
  and `parse_review(pre_existing_failures=…)` never lets a `met` stand on a
  node in the set, nor on a citation that names no node at all whose file holds
  one, whatever `how_verified` says. A `path::node` citation is judged by that
  node (#4717).
  The residual risk is a `met` on a different changed-test node while the
  clause really depends on a red unchanged test — the same residual as before.

### 4.2c A round that never reached a verdict has not spent the item

`implemented_ids` counted any finished round as the item's one attempt,
"whatever it did". Across the loop's first seventeen unattended attempts,
**six** were spent by something that was never a judgment on the change:

| Item | What ended it | Work left behind |
|---|---|---|
| #361, #370, #376 | pre-existing test failures (§4.2b) | 3 branches |
| #446 | wall clock, 14 s and one `automod_gate` call short of landing | 757 lines |
| #447 | `preflight: live tree is dirty` — an unrelated uncommitted edit in production | 587 lines |
| #392 | the turn never ran; the backend was down | none |

`implement_outcomes` classifies each attempt instead, and only `spent` closes
the item. Everything else is offered again, each bounded by its own cap
because `select_confirmed` takes the *oldest* ready item — an uncapped
re-offer is re-picked every round for as long as the cause persists, starving
everything behind it.

- **`incomplete`** — `turn_timeout` or `max_turns` on a round that did not
  promote. Triage has recorded budget exhaustion this way since #229 ("the
  item comes back once"); implement never got the rule. #446 is why: it
  committed 757 lines at 06:43:36 and was killed at 06:43:50, with 32 of its
  100 iterations unspent. **Once means once, counted on budget deaths
  alone** (since 2026-09-14): the rule used to read the shared attempt count
  as `n <= 1 + INCOMPLETE_RETRY_CAP`, which re-offered a second budget death
  as well, while counting every attempt would spend it on an unrelated
  earlier verdict. A second budget death is `spent`, which
  `retriage_spent_items` (§3.2d) sends back through triage once rather than
  running the same contract a third time. On that day's ledger it moved one
  item: #577, dead at its budget on 09-11 and 09-13.
- **`infra`** — the turn never reported completion. `run_prompt_in_session`
  returns `stop_reason=None` when the stream closes without a `done` frame.
  #392 was recorded as its item's one attempt *one second* after starting, on
  a session holding a single user message, while the guardian was alerting
  that supervisord was unreachable. New runs record `infra_failed`; the read
  path also recognises the old shape, so history heals without a backfill —
  but only an **explicit null**, never a missing key, so a writer whose shape
  we do not know falls through to `spent`.
- **`external`** — preflight's two live-tree refusals, an unreachable review
  grader and an external `land_failed`. A red tree was the first case (§4.2b)
  until 2026-09-24, when the `tests` rung started passing over one instead.
- **`rolled_back`** — the round landed and the guardian reverted it. Nothing
  joined those two facts before: the promotion carries the round id, the
  rollback carries only the commit. Every rollback this loop has performed has
  been a false positive, which is the argument for re-offering rather than
  against it. The landing deletes the branch, so the redo really is a redo and
  the detail says where the tree is (the `guardian-broken-*` tag).

**A promotion is a verdict however the turn ended,** and that check runs
first. #278 died at `max_turns` and the observer's ambient follow-up gated and
landed it anyway; without the short-circuit the `incomplete` rule would
re-offer a change already in `main`.

The reason travels: `reoffer_reason` puts it at the top of the next round's
prompt, because a re-offer is not a fresh start — the branch may still hold
the work. (#446's and #447's both still rebase onto `main` cleanly.)

### 4.2d A worker turn can see its wall clock

`agent.max_turns` has been warned about since `_build_state_anchor`, but
iterations are not the budget unattended work dies on. `autonomy.run_task`
got a deadline anchor on 2026-09-08 after #80, #78 and #24 each died holding
an answer they were never asked to write down; #446 is the same failure
against the autocode worker's clock. `app.deadline_anchor` is now the one
definition — autonomy delegates to it, and `/api/message/stream` takes a
`deadline_seconds` the anchor announces at 70% and 90%.

Only a caller that *enforces* a clock sends one. A chat turn has none, and
telling a human's turn it has 900 seconds left would be a lie.

### 4.2e The tree is shared: rebase and retest, tolerate dirt that is not ours

`~/lloyd` is production and a human works on `main` while rounds are open.
Until 2026-09-09 the loop treated that as an error in three places: `start`
refused a dirty tree, `preflight` refused a dirty tree or a moved HEAD
("something landed under you; abort and re-cut"), and `promote` refused both
again at landing. Each refusal threw away work that was fine — the round's
diff, to be reapplied by hand onto a base one commit newer — and on
2026-09-09 the loop's only drain was blocked three separate times by an
uncommitted file nobody was going to commit for an hour.

**A moved `main` is rebased onto, and the ladder is the retest.**
`rung_preflight` runs `git rebase <live HEAD>` in the worktree, records
`rebased: {from, onto, old_head, new_head}`, and continues. Every rung below
then judges the round's change *on top of what landed* — which is the only
build that was ever going to be live, and the one nothing had tested. Only a
conflict fails, it names the files, and `rebase --abort` leaves the worktree
exactly as it was. That failure is `external_blocker`: someone else's change
collided.

The base has three homes and a rebase must move all of them: `report.base`
(what `gate.json` carries and `land` reads), `run_spec.yaml`'s `code.base_commit`
(what the *next* `run_gate` reads), and the promotion record's `parent` /
`rollback_target`. Leave the spec's copy stale and the next gate computes the
round's diff against a commit that is no longer its parent, sweeping the
human's commits into the round's changed paths, its scope check and its
tree hash. `run_gate` writes it back whenever `report.base` moved.

**The promoter chases too, twice.** It runs detached and the human is still
committing: once before the idle wait, and once more inside the drain after
it, `promote` re-runs the gate with the *old* base — whose preflight does the
rebase — and lands the retested head. Not a second implementation of the
rebase; one. A third miss is a `fast-forward failed` and the loop stops
chasing: `main` is moving faster than it can retest, which is a reason to
say so, not to keep up. The round is left rebased, gated and open; the
reaper closes it; the branch is kept.

**A refusal at landing is now a verdict.** `land_failed` is the ledger event,
and `backlog._last_gate_per_round` reads it beside `gate` — ordered by `ts`,
because a round can pass every rung and *then* lose the race, and that later
event is the one that decides whether the item's attempt was spent.

**Uncommitted edits in production are tolerated when they are outside the
round's diff.** `merge --ff-only` never touches a file it is not merging, so
they stay where they are, in the editor they are open in. Overlap — two
writers on one file — is refused by name at both the gate and the promoter,
before the pool is paused; git would refuse the merge anyway. `start`
records the dirt on the `round_start` event rather than refusing. What was
uncommitted at landing is written to `current.json` as `live_dirty_paths`,
because the guardian's window will blame errors on the promotion and a
half-finished human edit live in the same process is the other suspect.

One consequence had to be handled before any of this was safe: the
promoter's inline rollback runs the guardian's `restore_tree`, which is
`reset --hard` after writing uncommitted edits to `broken/<stamp>/dirty.patch`.
It used to run for *pre-merge* failures too — a drain-handshake failure
stopped, restored and restarted the services for a tree that had not moved.
With dirt tolerated in that tree, that path would have stashed the human's
edits out from under their editor for nothing. A `merged` flag gates it now;
a post-merge failure still restores, and the event names the patch.

### 4.2f The suite runs in parallel; a failure is re-asked serially

Added 2026-09-18. The `tests` rung was the largest fixed cost of every round
and the one that compounds with depth: serial pytest on a 32-core box, 153 s on
09-12 and ~600 s on 09-18 (4,900 → 5,900 tests, the slowest of them 12 s — it
is slow by breadth), holding `gate-tests.lock` for all of it, so each further
round in flight queues that long again (400–470 s measured at depth 2; depth
went to 3 the same day). `Gate._run_suite` runs a FULL suite on
`automod.gate.test_workers` xdist workers, `--dist loadfile`:

| run | workers | wall | result |
|---|---|---|---|
| serial, gate env | 1 | 602 s | 5895 passed |
| trial 1–3 | 8 | 76 / 67 / 69 s | 1 failed, the same test each time |
| trial 4–6, after the budget fix below | 8 | 69 / 67 / 70 s | green, 5896 passed |
| trial 7 | 12 | 58 s | green |
| trial 8 | 16 | 56 s | green |

8, not 16: doubling the workers buys thirteen seconds, and the box is also
serving two engines and up to four turns.

**What parallelism costs is load, so a failure under it is never believed.**
The one test that failed, three runs in three, asserts that the blast-radius
rail answers inside its 90 ms budget; under eight workers the first call of
that file (it pays the graph module's imports) did not. That is a fact about
the box during the run. Every file with a failure is run again serially (by
node id within the file since 2026-12-24, red-set nodes first excluded: §4.2g),
and that run is the verdict:

- it passes → the rung passes, and `parallel_only_failures` in the rung data
  (and in the pass line) names what flinched, so a load-sensitive test is a
  number on the ledger rather than a mystery;
- it fails → the failure is judged exactly as a serial run's always was: by the
  serial run's node ids, through the same base probe (§4.2b). The counts stay
  the whole suite's;
- a parallel failure that names no file (a crashed worker, a timeout), or more
  than `PARALLEL_RETRY_MAX_FILES` (40 — that is a broken tree, not load),
  re-runs the whole suite serially.

`loadfile` keeps one file's tests on one worker, in order, so a module-scoped
fixture (a booted uvicorn, a temp repo) is built once per file as before. A
partial run — the changed test files a re-gate gets — stays serial. Serial too,
and saying so (`parallel_unavailable`), whenever `xdist` is not importable in
the venv the gate runs tests with: a candidate venv, a fresh clone, a box where
nobody installed it must all still gate. `pytest-xdist` is in
`requirements.txt` and the lock; it pulls in `execnet` and nothing else.

The test itself was fixed rather than left to flinch on every gate:
`_edit_diagnostics.callers_block` bound `RAIL_BUDGET_S` as a default argument
at import, so nothing could move it, and every test about what the rail SAYS
was also a test of whether the box could load a graph in 90 ms while it ran.
It is read at call time now; the content tests take a budget no load can spend
and the budget keeps its own test. A gate rung must not depend on the wall
clock (§4, the quiet-hours tests) — nor on how busy the machine is.
`tests/test_gate_parallel_tests.py`.

### 4.2g The tests rung's queue, re-ask and fast tier (2026-12-24)

By December the `tests` rung was 91% of all gate time and had outgrown the
60-minute implement turn: over the 14 days to 2026-12-24 a hold of
`gate-tests.lock` (rung seconds minus `lock_wait_s`) was p50 1,137 s, p90
2,345 s, max 3,362 s, and the lock wait totalled 53 h. The §4.2f account above
still holds for how the full run is made; what changed is what happens around
it. The full suite stays the pass condition throughout. Every switch below is
under `automod.gate` in `config.yaml` and read by each gate process at start.

**The queue is FIFO, sized from measured holds, and a timeout is not the
round's failure.** `SERIAL_MAX_WAIT` (2,400 s) dates from "a full suite is
~6 min"; 21 `tests` rungs in two weeks failed `LockHeld` after it, each
recorded as the round's own failed rung with empty data (`_rung`'s generic
exception arm), and 7 of 9 in one week were followed directly by
`round_aborted`. The queue was unordered polling (gates every 5 s, the vault
probe every 2 s), so SM_20261221_115115 timed out twice behind holders that
began waiting after it. Now:

- `state.Lock.acquire_wait` queues by ticket for a lock named in
  `FIFO_LOCK_NAMES` (`gate-tests.lock`, all three consumers: the gate, the
  vault-land probe, the promoter's under-lock re-gate). A ticket is a file in
  `<lock>.queue/`, flocked by its owner for life, so a dead waiter's ticket is
  dropped by the next reader; a live waiter that has not touched its ticket for
  `TICKET_STALE_S` (60 s) is passed over without losing its place.
- The wait is `max(SERIAL_MAX_WAIT, 2 × p90 hold)` over the newest 40 holds
  (`_tests_lock_budget`), and past it the gate keeps queueing while the holder
  is alive and inside `1.25 ×` the longest recent hold, up to
  `tests_lock_max_wait_s` (7,200). Undo: `tests_lock_max_wait_s: 2400`.
- A queue that still times out returns the external-blocker shape:
  `external_blocker`, `blocker_kind: tests_lock_timeout`, `retry_after_s`
  (the holder's expected remainder plus one p50 hold per waiter ahead, clamped
  to [60, 3600]), `lock_wait_s`, `lock_queue_ahead`. A `TimeoutExpired` from a
  suite subprocess is `blocker_kind: suite_infra`, `retry_after_s: 300`.
  `_rung` copies `blocker_kind`, `retry_after_s`, `external_reason` and
  `lock_queue_ahead` onto the durable `gate` row for the autocode reaper.
- The parallel run's timeout was the literal 1,800 s, a cliff under a p90 hold
  of 2,345 s. It is `suite_timeout_s` (0 = derived: `1.5 ×` p90 hold, clamped
  to [1,800, 5,400]). Undo: `suite_timeout_s: 1800`.

**The serial re-ask is by node, red set first, under one wall budget.** All
112 full-run reports on disk for the week took the re-ask path, and it re-ran
every failing FILE whole: rung p50 1,063 s with no doc-claims file re-run
(n=55), 1,682 s with `test_architecture_coverage_doc_claims.py` (n=32),
2,224 s with that and `test_vllm_doc_claims.py` (n=21). Now a node already in
the fresh red set for this base is not re-asked and goes to attribution red
(where `_base_failures` answers it from the same cache); the rest are re-asked
by node id, one pytest per file (`_reask_by_node`), whole-file only for a
collection error or an id pytest cannot resolve (exit 4). One budget,
`reask_budget_s` (1,800), covers the re-ask and the reconfirm repeats; a file
the budget cannot reach keeps its nodes red for the base probe, and a
reconfirm with under 20 s left is skipped, the nodes staying the round's (the
fail-closed reading of `repeats off`). Expected gain, from the review: 15–20 h
a week of rung time.

**Only exit 1 takes the re-ask, and a short session is not laundered.** An
interrupted (2), internal-error (3) or usage-error (4) session that printed
FAILED lines goes to attribution unlaundered. A session whose every failure
passed its re-ask is green only if it ran at least `EARLY_END_FRACTION` (90%)
of the recent median `collected`; otherwise it is refused as `parallel session
ended early`, `suite_infra`.

**A fast tier runs before the full suite, outside the lock** (`fast_tier`).
The rung takes its queue ticket, then runs the direct affected-test selection
(`affected_tests.select`) plus the always-run rail
(`tests/test_skill_lint_size.py`; 18 of the 20 transitive shadow misses
2026-12-09..23 sat in it and in `tests/test_architecture_coverage_doc_claims.py`,
which is deliberately not a rail, see below) at 4 workers, while queued. Why before the lock: the lock wait is where rounds lose
the most time, the tier's minutes overlap it, and a round the tier fails never
takes the lock at all, which shortens every other round's queue. A failure there
is believed only as a full-run failure is: red-set nodes are not the round's,
the rest are re-asked by node, probed at base and reconfirmed
(`_tests_failed`, which never files a red-tree item from the tier), and only a
conclusive NEW failure fails the rung (`fast_tier_verdict`). Green,
pre-existing, flaky, unattributable or timed out all proceed to the full suite.
Skipped when the selection is a forced full run, over `max_files` (160), or the
rung is a delta-only run. Replayed against the week's 178 `test_selection_shadow`
rows (2026-12-17..24): 30 were forced full; of 47 red rungs with blamed nodes,
36 were eligible at ≤ 160 files and the tier would have caught a blamed node in
35 of them (direct selection alone: 30), rungs whose holds summed 17.1 h
(p50 1,691 s) plus 3.8 h of lock wait. The cost is the tier's own wall on a
green round that would not have queued. With both files as rails that was
bounded below by the architecture doc-claims file, 365 s serially after the
2026-12-24 test pass, paid by every green round to catch at most the 5 red
rungs of 47 the rails added, about half of them pure line shifts that the
`stale_citations` check now refuses at `static` in seconds. So the shipped rail
list holds `test_skill_lint_size.py` alone (53 s in a loaded full run); the
direct selection still brings the doc-claims file in when the diff touches
what it imports. Undo: `fast_tier.enabled: false`. The `test_selection_shadow` rows keep
flowing; from accounting 2 they also carry `tier_files` and `missed_tier` (the
direct selection plus the rails), so the tier's miss count restarts there
rather than inheriting misses a rail now covers.

**Smaller rules on the same rung.**

- *Second base sample before filing* (`red_tree_second_sample`): 6 of 38
  red-tree items since 12-09 named only a node other runs record as flaky. A
  node this rung's probe reproduced for the first time is sampled at base once
  more, by node, before it is filed; an unconfirmed one is still not the
  round's, just not filed (`red_tree_unconfirmed`). An entry this round's own
  tier wrote to the red set does not count as earlier evidence.
- *The lock goes after the red path's last pytest*: the backlog write, the
  excerpts, the lineage read and the selection shadow (p50 12 s) no longer hold
  it.
- *The delta-only partial run* falls back to the full suite for a non-`test_*`
  file under a test tree (a shared helper) and for a test file another test
  imports or names (direct selection).
- *The lineage baseline* (`_predating_baseline`) is the newest green full run
  of a round with a `promoted` ledger row; a never-landed round's quarantined
  skips no longer excuse the next round's.
- *A zero-history parallel-only node in a touched file* is named the round's
  own (`parallel_only_owned`, `own_parallel_flinch: advisory`). Not enforced:
  replayed over the 3,136 full runs in the rounds store, the rule names 18
  rounds and in only 8 did the node flinch again in the next 20 runs.
- *The red-tree closer* skips the item the gating round is bound to (#5331
  was closed by its own round's green suite and the round was then abandoned).

Not done here: filing one item for a node that flinches in N of the last 20
runs (needs a backlog filer of its own); a fresh data root for the head side
of the attribution; the worker-count trial (§4.2f table, a coordinator
measurement). Tests: `tests/test_automod_ar_tests_lock_queue.py`,
`test_automod_ar_tests_reask.py`, `test_automod_ar_fast_tier.py`,
`test_automod_ar_tests_rung_rules.py`, `test_automod_ar_red_tree_own_item.py`.

### 4.3 Rungs that run candidate code run it against scratch state

Only the canary redirected `LLOYD_AUTOMOD_STATE`. The static, tests and venv
rungs executed candidate code against the **live** state directory, so a
candidate test that forgot its isolation fixture could write a real `BROKEN`
or `promotions-halted` flag, or append to the production audit trail — from
inside the gate whose entire contract is read-only judgment. `Gate._child_env`
points all three at a per-round scratch dir and sets `LLOYD_VOICE_ALERTS=0`.

**That held for one test file, from 2026-09-09 to 2026-09-18.**
`test_automod_hardening.isolated_state` — "Point the state module at a scratch
dir. Never the live one." — tore down with `delenv("LLOYD_AUTOMOD_STATE")` and
`importlib.reload(S)`. A reload re-reads the environment, so `S.STATE_DIR` came
back as `~/.local/state/lloyd-automod` for every test that ran after that file
in the session. A two-test probe under the gate's exact environment shows it:
scratch alone, production after one `isolated_state` test. It was latent until
two things met it:

- `round.land` installs SIGTERM/SIGHUP handlers and never gave them back. The
  CLI's process ends with the landing; a test's does not. A round's model
  `pkill`ed its own background suite run before gating, twice in a day, and the
  handler a finished `land("SM_L")` had left behind wrote `land_failed` for
  that fixture round into the production ledger.
- `test_a_landing_owns_its_marker…` stubs `wait_for_settle` and fakes the lock,
  and `round._land_lock` re-checks `current.json` after taking the lock and
  loops while it reads `observing` — with no sleep. Reading production's
  `current.json`, it spun at one core for as long as production had a promotion
  under observation: 822 s in one run, three of 09-18's gate runs stretched by
  three to seven minutes, and one turn slept twelve minutes on its own suite.

Fixed four ways, because each alone leaves the next one open: the fixture
restores the variable it found; `tests/conftest.py` sets both state variables
to a scratch dir at import when the caller set none, so a model's plain
`pytest` cannot address production either; `land` restores the handlers in its
`finally`; and the re-check sleeps `LAND_LOCK_POLL` before it loops.
`tests/test_automod_state_isolation.py` pins all four, the first as a child
pytest session.

### 4.3a The suite's own tree, and the HOME the layout was built for

On 2026-09-22 the production tree was deleted from inside a round — `.git`,
`.venvs`, `qmd`, `data`, `web/node_modules`, the model weights, every tracked
file, in about 35 seconds at 11:18:50. Three directories survived with their
original inodes (`~/lloyd`, `web/`, `event_logs/`) because live writers
re-created files inside them mid-walk and the closing `rmdir` hit `ENOTEMPTY` —
which is what identifies it as a recursive delete of the root rather than a
`git clean`, and the only reason the shape could be reconstructed at all: the
transcripts were among the files it removed.

What had reach: round `SM_20260922_174331`'s gate `tests` rung failed at
11:18:17 with 24 errors, and the turn re-ran the **whole suite against
production** to decide whether those failures were pre-existing — 9,716 node
ids, rootdir `/home/alansrobotlab/lloyd`, from 11:15:57 (`.pytest_cache`
re-created at 11:19:14 is the record; the run's own reasoning says "At the live
tree (base 3e8748fd)"). The exact call that deleted the tree cannot be named,
because naming it needs the transcript.

Two anchors decide which tree a test addresses, and both were production there:
`app.paths.LLOYD_HOME`, which resolves from `__file__`, and
`Path.home()/"lloyd"`. Two holes, closed separately:

- **The suite refuses production as its own tree**
  (`tests/conftest.py::_refuse_the_production_tree`, opt-out
  `LLOYD_ALLOW_LIVE_TREE_TESTS=1`). It runs at conftest import, before a single
  fixture, because that is the one point every invocation passes through
  however it is spelled. It cannot live lower down: `protected_paths` parses
  Bash COMMAND STRINGS, `pytest tests/` is not destructive on its face, and the
  deletion happened inside the test process, in Python, which is not a tool
  call. The refusal names the supported route and the opt-out — a guard whose
  exit is undocumented gets deleted rather than used. Not conditional on the
  selection: one file is the same fixtures with the same teardowns, and "how
  much of the suite" was never what made this safe.
- **The gate redirects `HOME` for candidate code** (`W.ensure_round_home`,
  `Gate._child_env(isolate_home=True)`). `worktree.py` has laid a round out as
  `<round>/home/lloyd` since the beginning *so that* `HOME=<round>/home` makes
  `Path.home()/"lloyd"` the worktree — its module docstring says exactly that —
  and `_child_env` set `"HOME": str(Path.home())` anyway, so the isolation the
  layout exists to provide was never applied. The round home is a symlink farm
  over the real one, every entry but `lloyd`: a directory holding only a
  checkout is not a home, the vault and `~/.gitconfig` are genuinely shared, and
  `shutil.rmtree` refuses a symlink to a directory, so the same farm that keeps
  the vault readable makes a teardown aimed at `Path.home()/"obsidian"` raise
  instead of run. On for the three rungs that execute candidate test code (the
  suite, the base probe, the flake re-confirm) and off elsewhere, because the
  other rungs run scripts this repo controls and `tool_choice` deliberately
  works from the live tree. Fails open to the real home and puts the reading on
  the rung's data on the pass as well as the failure — a silent downgrade here
  is indistinguishable from the isolation working.

**The two fixes collide if the guard reads production through `Path.home()`,
and the collision is worse than the bug.** Under the new `HOME`,
`Path.home()/"lloyd"` IS the worktree, so such a guard fires on every gate run
and on nothing else: the loop stops running its tests. `_production_tree()`
reads the passwd entry, the one anchor `$HOME` cannot move.
`tests/test_live_tree_isolation.py::test_a_round_worktree_is_never_refused` is
that case; if it ever fails the gate cannot test anything.

The implement prompt carries the rule as contract (`never from ~/lloyd`, and
the `base_probe` detail is where "is this pre-existing?" is already answered) —
the prompt is what stops the attempt, the refusal is what stops the damage. It
cost +190 chars and the template's bound went 5.9k -> 6.1k, the third such raise
and recorded like the other two in
`tests/test_prompt_pacing_and_ordering.py::test_the_template_stays_bounded`.

Note what this does **not** claim to fix: a test that resolves a path from
neither anchor, and anything running outside a gate with a plain environment,
still reach production if they try. The refusal is the backstop for both.

### 4.4 The canary smoke asserts only what is deterministic

It requires: a `Bash` tool_start, a sentinel round-tripping through a real
tool result, a terminating `done` with non-empty content, and no error events.

It does **not** require the model to repeat the sentinel in prose. An early
version did, and it failed on a perfectly healthy build that answered "it
printed the string you asked for". Whether the model paraphrases is model
behaviour, not code correctness — gating on it would fail promotions at the
whim of sampling.

---

## 5. Isolation: one lever

The canary runs with `HOME=<round>/home` and its worktree at
`<round>/home/lloyd`. That makes `Path.home()/"lloyd"` and
`app.paths.LLOYD_HOME` the same directory, and `LLOYD_HOME.parent/"obsidian"`
and `$HOME/obsidian` the same directory.

One lever neutralizes the sessions dir, `autonomy-runs/`, the task registry,
`workers.db`, the vault paths, and `app/autonomy.py`'s `AUTONOMY_DIR` — which no
config key reaches (`autonomy.task_dir` in config.yaml is dead; nothing reads
it), so an empty scratch vault is what makes `recover_stuck_tasks()` a no-op.

The worktree must be a real directory, not a symlink: `app/paths.py` calls
`.resolve()`.

A config overlay (`LLOYD_CONFIG_OVERLAY`) handles what escapes the
filesystem: ports, `workers.enabled: false` (`workers/queue.py::claim_next`
does claim-by-UPDATE, so a second pool executes *real* jobs), and a
deliberately bogus `LLOYD_SUPERVISOR_SOCK` so a canary's startup hook
physically cannot reach the live supervisord and stop the live secondary vLLM.

`secondary_enabled` is deliberately **not** overridden — it must equal live so
that reconcile is a no-op by construction.

---

## 6. Landing

`scripts/automod/promote.py`, **in a detached session**, in this order:

0. **Refuse unless the candidate is the commit the gate judged, and unless
   nothing else is under observation.** With `automod.chamber` on, `round.land`
   first *waits* for an observed promotion to settle (§3.2d) and this refusal is
   the backstop; throughout, `land.running` tells the implement source's reaper
   the round is being landed, not abandoned. `land` passed the base along but the
   candidate HEAD was re-read from the worktree, so a commit made after a
   passing gate landed completely ungated. And a second landing simply
   overwrote `current.json`: the first promotion never settled, never advanced
   the LKG, and the new record's rollback target became a commit that had
   never survived a window — quietly breaking the one invariant the
   promoter/guardian split exists to provide.
1. **Write the rollback point and read it back.** Nothing is mutated until
   `current.json` round-trips. This is the strict analogue of
   `test_snapshot_current_prompts_raises_when_it_holds_no_prompt` in
   `tests/test_autoresearch_promotion.py`, which used to be an
   xfail: `snapshot_current_prompts` mkdirs unconditionally, never verified the
   copy, and promoted anyway — which is why 26 of 83 historical promotions have
   no rollback point. **That half is fixed** (2026-09-08): the function now
   raises when the copy yields no file, and the test is a real one. What the
   promoter here must not copy is the older shape, not the fixed one.
2. **Pause the worker pool, arm the drain, then** idle-gate on `/health.turns`
   — three consecutive quiet polls, resetting on any activity. The order is
   the fix described in §3.2: the **TTL'd drain flag** goes up *before* the
   first poll, not after the last, so a turn arriving between the last poll
   and the restart gets a 503 instead of being cancelled mid-flight and
   nothing new starts while the count is being taken. It is re-armed every 60s
   because its 180s TTL is shorter than the wait, and released on give-up. The
   TTL is mandatory: a promoter that dies here cannot wedge the endpoint, and
   the flag is in-memory so the restart clears it anyway. The pool is *paused*
   rather than merely drained, because the drain makes a dispatched worker job
   **fail** — each refusal counts an attempt, and three attempts poison the
   job — whereas a paused pool starts nothing and lets what is in flight
   finish. Only a pause this promoter set is released; a pause a human set is
   never touched. "Idle" counts `harness_runs` as well as the session queues —
   worker jobs call `run_query` directly and never enter a queue, so a
   ten-minute research job was invisible to the gate that exists to avoid
   killing it.
3. `git merge --ff-only`, swap the venv if one was built.
4. **Apply changed service definitions**, then restart MCP then backend, and
   **verify `/health.commit` and `boot_id` both changed** — the only proof the
   restart picked up new code rather than a stale process still serving. The
   restart lease is refreshed before each leg: it is 120s and each leg may
   legitimately spend 90s waiting on health, so one lease taken before the
   merge could expire mid-restart and hand the guardian its own deploy to
   judge.

**The caller must then stop talking.** The idle gate counts the calling turn
too, so an agent that lands and then polls `automod_status` in a loop is itself
the reason the backend never goes idle — the landing waits its full 15 minutes
and gives up. This is not a bug in the gate: the landing restarts the backend,
which ends that turn regardless. `automod_land` says so in its own result, and
the skill's step after "land it" is "end your turn". It only shows up when the
loop is driven by the agent rather than from a terminal, which is exactly the
path that had never been exercised.

**Landing a *definition* is not the same as landing code.** `spec.py` calls
the supervisor confs, the systemd units and the guardian "protected" — allowed
to change, provided the drill passes — but nothing ever *applied* such a
change. supervisord includes `conf.d` straight out of the repo and needs
`reread`/`update` to notice; systemd reads `~/.config/systemd/user`, so a unit
edit in the repo reached nothing at all; and the guardian runs from a pinned
snapshot re-staged only on a unit restart. A round could pass a full drill,
land, be marked healthy, and leave the running system on the old definition
indefinitely. `_apply_service_changes` closes all three, and
`round status` reports `unit_drift` from any other cause.

Any failure between 3 and 4 reverts inline rather than waiting for the
guardian's next tick.

**On the land train (§3.2i) steps 2 and 4 move to the flush.** A deferrable
landing does 0, 1 (the pending entry is its rollback point), the chase, the
squash and 3, and stops: no window. The flush later does 2 and 4 once for the
whole batch and writes the one record. An eager landing (a venv,
`agent-services/`) still does all of it inline, carrying the batch.

### 6.1 One commit on main per landing (2026-09-17)

Until 2026-09-17 the promoter fast-forwarded a round's whole working history
onto `main` — #1204 put eight commits there, most of them `test(#1204): …`
fix-ups answering a review — and hand work from `~/lloyd-sandbox` arrived the
same way. Alan's rule: work on a branch, squash when it is promoted.

- **The loop** (`automod.landing.squash`, default on): `promote` calls
  `W.squash_onto` after the LAST gate and before `merge --ff-only`. It is
  `reset --soft <live HEAD>` plus one commit, and it is only kept when the new
  commit's tree equals the gated HEAD's — otherwise the branch is reset back
  and the round lands as it was gated. What was tested is what lands, byte
  for byte; only its history differs. A one-commit round is left alone, and
  a branch not on top of live is left for the fast-forward to refuse. Since
  2026-12-24 the commit is built from the gated tree with `commit-tree` and
  the branch moved with `update-ref` (the reword likewise), so uncommitted
  edits in the worktree neither reach what lands nor stop the squash: they
  used to stop both the squash and the reword, and #5339's landing then
  failed on a foreign co-author line the reword would have removed. A
  pre-merge failure puts the branch back on the gated head (§3.2i.1).
- **The record is rewritten before the merge.** `current.json`'s `commit` is
  what the guardian rolls back by and what `/health.commit` is verified
  against, so it must name the squashed sha; `squashed_from` carries the
  gated one. The review's ledger reuse is keyed on patch-id, which a squash
  does not change.
- **The working history is kept** at `refs/automod/rounds/<round>` — outside
  `refs/heads`, so it shows in no branch list and gc never takes it — and the
  child subjects ride in the squashed commit's body, with the round id. The
  subject is the round's title.
- **Hand work**: one branch per change in the sandbox, squashed to one commit
  before the `merge --ff-only` command is handed over (§3.3a).

`tests/test_landing_squash.py` pins it, including a squash sabotaged into a
different tree restoring the branch.

#### 6.1a Who a landing credits (2026-09-26)

The author of a landing commit is the live repo's identity (Alan); its one
co-author is `automod.landing.coauthor`, default `Lloyd <lloyd@local>`. Every
`Co-Authored-By` line the round's own commits carry is dropped, because the
model writes them. It imitates a history where most commits end in a Claude
trailer, and it invents them. #1238's landing (`adfd8022`, 2026-09-19) carried
`Lloyding <69833984+Lloyding@users.noreply.github.com>`. GitHub resolves a
`<id>+<login>@users.noreply.github.com` address by its number, and 69833984 is
a real account (`mikeh760`), which the public repo's sidebar then listed as a
contributor. #1241's landing (`9728fbbb`) carried `lllydeon@proton.me`, which
anyone could claim later. The squash copied the first. The second was a
one-commit round, which the squash never touches.

- **`squash_message`** writes the landing's line and carries no child
  trailers.
- **`settle_attribution`** runs after the squash on both landing paths (eager
  and train). It calls `W.reword_onto(worktree, live_head, attributed)`, which
  rewrites the message of each commit `squash_onto` left alone: a one-commit
  round, or every commit when `squash` is off. Each keeps its tree and parent
  chain, and is authored as the repo's configured identity
  (`landing_author`, read from git config): a commit the model made under
  another name is rewritten too. #1577 and #1543 landed on 2026-09-26, after
  this fix, authored `Lloyd <lloyd@localhost>`, because their messages were
  already right and the author was kept. The final tree is proved equal to the gated one; the
  unrewritten history is kept at `refs/automod/rounds/<round>`; and
  `squashed_from` names the gated sha, as a squash does. A branch whose
  messages are already right keeps its shas.
- **The backstop:** `foreign_coauthors` reads `live_head..HEAD` just before
  the fast-forward, and any credit line other than the landing's own refuses
  the landing (`land_failed`).
- Only trailer-shaped lines (`Co-authored-by: … <…>`) count. Prose that starts
  with the words is left alone.
- Removing the two credits already on `main` needs a history rewrite and a
  force push to the public repo. It was not done; it is Alan's call.

`tests/test_landing_attribution.py` pins it, and
`tests/test_land_train.py::test_an_invented_coauthor_never_reaches_main`
drives a whole train landing through it.

**The observation window starts at step 4, not step 1.** The idle gate may
legitimately wait fifteen minutes; a window started early would be mostly
spent before the build existed. The record is written in state `landing` with
null windows, and the guardian treats `landing` as nothing to observe.

---

## 7. The guardian

`agent-services/guardian/`. A **systemd `--user` unit**, not a supervisord
program, for three reasons:

- `agent-supervisord.service` sets `KillMode=control-group`, so every
  supervisord child dies when that unit restarts — exactly when a watchdog is
  needed.
- Its remediation set includes "restart supervisord". A child cannot restart
  its own supervisor and survive.
- supervisord parks a program in FATAL after `startretries` and never un-parks
  it; systemd `Restart=always` with `StartLimitIntervalSec=0` never gives up.

`StartLimitIntervalSec` belongs in `[Unit]`. In `[Service]` systemd silently
ignores it and applies the default 5-starts-in-10s limit, which would let the
watchdog rate-limit *itself* into a failed state.

**Stdlib only, on `/usr/bin/python3`**, and it never imports from `app/`. Not
even `app.supervisor_client`, which has no third-party imports *today* — the
moment it grows an `app.config` import, a malformed `config.yaml` would take
down the watchdog along with the patient. The AF_UNIX XML-RPC transport is
copied rather than imported, and the code says why.

### 7.1 What guards the guardian

`ExecStartPre` stages the source into a pinned snapshot at
`~/.local/state/lloyd-guardian/bin/` **only if** it compiles and passes its own
selftest. `ExecStart` runs the snapshot. So a SyntaxError written into the
guardian degrades to a *stale* watchdog, never to *no* watchdog. The unit
invokes staging with a leading `-`, so even a crash there cannot prevent a
start. Verified by breaking it on purpose.

Lloyd may edit the guardian. A diff touching it triggers the `drill` rung: the
drill boots a deliberately unbootable build under a canary, runs the
**candidate** guardian against it, and requires that the tree came back and
the service returned. A bound on *how* it changes, not a ban on changing it.

### 7.2 The liveness predicate

Deliberately inverts `app/supervisor_client.py::_health`, whose comment reads
"port being open is the strongest signal — trust it over supervisord state".
Correct for the Services page; catastrophic for a watchdog, because a FATAL
backend whose port is held by a zombie would read "healthy".
`tests/test_guardian_predicates.py` asserts the divergence side by side so it
stays deliberate.

Supervisord state is consulted **first**, FATAL is decisive, and a probe may
only *add* failure. It also catches the crash loop that never reaches FATAL —
`autorestart=true` plus too small a `startsecs` retries forever while every
sample says RUNNING — by watching distinct spawn timestamps rather than
`statename`.

**Probe failures are classified by cause**, and there are three causes, not
two. A refused connection means nothing is listening: 3 ticks. A timeout means
the socket accepted but the app was busy: 5 minutes, measured in seconds from
the streak's first timeout (24 ticks were >= 360 s, since a timed-out tick costs
the probe timeout plus the sleep). A promotion does not settle while any probe
streak is open, so the budget may outlast the window. See §9 for why that distinction
cost a false rollback to learn.

The third is an **answered non-200**, and folding it into "refused" was wrong
in both directions. The aggregator returns 503 whenever *any* module is
degraded — a closed Thunderbird bridge — so three ticks of an ordinary,
expected condition read as a dead aggregator, while the careful
newly-degraded-since-LKG check sat *after* the down predicate and never got a
vote. The aggregator's 503 is now judged only by `mcp_degraded_is_fatal`, and that
verdict is itself **confirmed across 3 ticks** — it fires on a body reporting
zero tools, and an aggregator answering mid-restart parses to exactly that, so
one bad response would otherwise revert a promotion on its own. Every other
detector here confirms across ticks; this one used to be reached only via a
503, which hid how sharp it was. The backend's own 503 is real (a router that
failed to mount, a startup event that never completed) and gets its own much
wider budget: 36 ticks.

**A deliberate stop is not an outage.** `STOPPED` and `EXITED` shared a branch,
so when flap protection quarantined the backend — the guardian stopping it on
purpose — the watchdog then alerted about the outage it had itself created,
every 15 minutes for as long as the quarantine lasted. `STOPPED` while
promotions are halted is excused; `EXITED` never is.

### 7.3 Four invariants

1. **`HEAD == last-known-good` ⇒ never roll back.** Everything on fire with
   nothing promoted is infrastructure, not a bad change.
2. **No promotion under observation ⇒ never roll back.** HEAD legitimately
   differs from LKG most of the time — a human commit, a nightly job.
   Reverting then destroys work nobody asked the guardian to judge.
3. **Unreachable supervisord restarts the unit**, never reverts code.
4. **A promotion that is no longer in history is never re-reverted.** It may
   have been undone by hand, or by a promoter that failed after its merge and
   reverted itself inline. Its recorded `rollback_target` still points
   somewhere real, so every other check passes and the guardian would happily
   rewind the tree a second time, discarding whatever landed since. Absence
   from `git merge-base --is-ancestor` is the tell — and it is asked of the
   commit being **blamed**, not of the record sitting in `current.json`: a stale
   duplicate request naming an already-reverted commit otherwise passes every
   gate while a live observation record vouches for someone else, which is how
   one rollback could become two (#1358).

### 7.4 Rollback order

**Reset when HEAD is still the commit being *blamed*; revert in place when it is
not.** `reset --hard` to a promotion's parent is only correct while HEAD *is*
that promotion. Nightly jobs commit straight to live `main`, so an observation
window can legitimately close over work the loop never touched, and resetting past it
destroys commits nobody asked the guardian to judge. That is the 26-commit
incident one level down: there the wrong *target* was chosen, here the right
target is reached by the wrong *route*. When HEAD has moved on, the guardian
reverts exactly the blamed commit and leaves the rest standing; a conflict
has no safe automatic answer, so it escalates instead of guessing.

**Blame and observation are two different questions** (#1358, 2026-09-24). The
sentence above says *the commit being blamed*, and that word is load. Two things
reach `do_rollback`: a liveness trip, which blames the promotion under
observation because that is the only change it can see, and a written rollback
request, which names a commit the detached quality check measured and may blame a
promotion that **settled** hours earlier while a newer one sits under observation.
Until #1358 the requested commit was read only when `current.json` was absent, so
a request that arrived while a window was open had its blame dropped and the
observed promotion was punished for it: HEAD *was* the observed promotion, the
route was `reset`, and both changes left `main` while the ledger row named the one
nobody blamed (2026-09-21, `a802b979`→`1e219da9`, then `dbec85aa`→`edc8ec60`). So
now the blame is resolved once, at the top of `do_rollback`, and the route, the
is-ancestor guard, the denylist and the alert all read *that*; a request whose
commit differs from the observed promotion's also makes that record's
`rollback_target` unreachable, because it describes the tree before some *other*
promotion. A promotion under observation and not blamed has its window **closed
unjudged** (Alan's decision, 2026-09-23): not settled, so LKG does not advance to
it, and `rollback_succeeded.left_unjudged` names it beside the reverted commit.
Reopening it across the rollback's own restart would convict it of the rollback,
and every rollback this loop has performed so far has been a false positive.

**A batch is one rollback, and only the batch** (the land train, §3.2i;
`gstate.BATCH_SCHEMA = 2`). A record carrying `commits` (two or more, oldest
first, ending in its `commit`) resets to its `rollback_target` only when HEAD is
the newest batch commit **and** `rev-list target..HEAD` is exactly the batch
(`rollback.range_is_exactly`); anything else — a nightly commit between two
landings, which 127 of 379 first-parent commits in a week made routine, or HEAD
moved past the batch — reverts every batch commit in place, newest first
(`rollback.revert_commits`). A conflict there takes back the reverts it already
made, leaves the tree exactly as found, and escalates without a retry
(`RevertConflict`: the same commits conflict the same way every time). Batch
commits already gone from history are not reverted twice. Every batch commit is
denylisted by its own content (`entries`, else `git diff-tree`), the row carries
`commits` and `batch`, and `settled` is written once per commit. A request
blaming ONE commit of an observed batch (the detached regression check) is the
#1358 case: that commit is reverted, the batch's window closes unjudged. A
request may name a batch itself (`commits`), which is how the promoter hands
over a flush it could not undo. A record without `commits`, or with one, is
judged exactly as before — `tests/test_guardian_rollback.py` pins both.

**The pointer must not outlive the change it certifies.** `maybe_settle` used to
be the only writer of `last_known_good.json`, so a rollback that removed the
commit LKG named left the pointer aimed at a dead commit — and
`rollback_target(None)`, asked with no `current.json`, hands that dead commit to
the *next* rollback, which would reset `main` back onto it and discard everything
since (2026-09-21: `dbec85aa` settled 21:37:32Z, reverted 21:45:05Z; the pointer
was cleared by hand with `round bless` at 2026-09-22T01:12:49Z, row
`b444b25de`, note "blessed by hand"). `_rollback_once` now repoints
LKG at the commit it restored whenever the rollback took the certified commit out
of the restored history, and says so in the row as `lkg_repointed_from`.

Stop the writers *before* moving the floor. The agent is what writes into this
repo, and `git reset --hard` during an `Edit` produces a half-applied revert —
strictly worse than either version. This is why both supervisor confs gained
`stopasgroup`/`killasgroup`: without them a Bash tool's child outlives the
stop.

**"Writer" means a write fd on the code tree**, not a process whose cwd is
somewhere under the repo. The cwd predicate was true of every shell, editor
and agent on the box, so the drain was never empty: it burned its full 20s on
every rollback and logged 44 pids that meant nothing, hiding the one case it
existed to detect. Scoping matters as much as the fd check — supervisord holds
`logs/server.err` open for append forever, so an unscoped fd scan just swaps
one always-true predicate for another. Only `.git` and the code directories
count.

**The rescue must not outlive the watchdog.** `WATCHDOG=1` was sent once per
loop iteration and a rollback *is* one iteration: two blocking stops at
`stopwaitsecs=15`, a writer drain, and up to 90s waiting for the backend —
comfortably past `WatchdogSec=90`. systemd killed the guardian mid-rescue, it
restarted, the resume path began the same rollback again, and it was killed at
the same place: a loop that can never reach `BROKEN`, in exactly the situation
`BROKEN` exists to report. Every slow step now beats. Deliberately *not* from
a background thread — that would keep the watchdog satisfied for a genuinely
hung guardian, which is the whole thing `WatchdogSec` is there to catch.

The XML-RPC client timeout must exceed `stopwaitsecs`, or a blocking stop that
is working reports failure and the rollback proceeds without knowing whether
the writers are actually down.

Evidence is preserved before it is destroyed: HEAD is tagged
`guardian-broken-<ts>`, the dirty tree is stashed by name, untracked sources
are copied aside. A rollback that erases the bug guarantees you fix it twice.
This is not decorative — it is how `a6c0eba` and a set of in-flight nightly
changes were both recovered after the incident in §9.

`git clean` is **path-scoped**, never repo-root: the root holds `.env` and
`.venvs/`, gitignored and not replaceable. (The databases, sessions and logs
used to sit there too; since 2026-09-22 they live in `~/lloyd-data`,
[[data-home]].)

If rollback fails twice, services are left **stopped** and `BROKEN` is
written. With no human in the loop, an honestly-dead system is safer than an
autonomous agent running half-reverted code.

**Which target: the promotion's own, never the LKG first.**
`gstate.rollback_target(current)` prefers the `rollback_target` that
`current.json` recorded at landing time, then its `parent`, and only then the
LKG pointer. The LKG is a blunt fallback because it advances *only when a
promotion settles*: two rollbacks in a row strand it wherever it last settled
while HEAD keeps moving with ordinary human commits, so every rollback that
does not settle makes the next one wider (the 26-commit incident, §9.1).
`HEAD == last-known-good` never rolls back: everything broken with nothing
promoted is infrastructure, not a bad change.

**The pause lease has an owner (2026-12-24).** The lease file is one global
expiry, and on 2026-12-21 a flush overwrote an 1800 s hand-session lease with
its own 120 s one and then cleared it, twice (12:36 over `nemochonk-fitness`,
20:05 over `primary-switch`). `S.set_pause` now never shortens a lease on disk
(`kept_longer_lease` on the `pause_set` row) and `S.clear_pause` removes only the
text this process last wrote, so a longer or foreign lease is left to expire.
**Not yet bounded: how long a lease may defer a settle.** The paused branch of
`guardian.tick` returns before `maybe_settle`, so a lease held past a window's
end freezes `current.json` at `observing`, which `flush_due` and every landing
wait behind. The fix is guardian-side (a staged, stdlib-only snapshot) and was
not made here: in the paused branch, when `current` is `observing` and
`now > errors_until_ts + SETTLE_DEFER_MAX_S` (1800), call `maybe_settle` with a
`settled_during_pause: true` marker — the window had already run unpaused up to
the lease, and settling is not an action on the services. It needs the guardian
selftest, a restage and its own review.

**Rollback is not yet symmetric with landing on the guardian's route.** The
promoter's inline rollback re-applies a reverted service definition (§3.2i.1).
`guardian.do_rollback` / `rollback.py` do not: after a revert of a commit that
touched `agent-services/supervisor/` nothing runs `supervisorctl reread`/`update`,
and `touched_guardian` on the record is written and read by nobody, so a
reverted guardian change keeps running from the snapshot. The guardian-side
change, not made here: after the tree moves in `_rollback_once`, read the blamed
commits' paths (`git diff-tree --name-only -r`), run `reread` and `update` through
its own supervisor transport when any is under `agent-services/supervisor/`, and
when any is under `agent-services/guardian/` write a `restage_requested` flag the
unit's next `ExecStartPre` honours (the guardian cannot restart itself mid-rollback).
Separately, the guardian stashes the live checkout's uncommitted work on every
route including the in-place revert, which the promoter's inline rollback
deliberately does not; aligning them is the same change.

**Which tape: the log cursor moves on every tick.** `Guardian.drain_logs()`
runs at the top of `tick()`, above every early return, and `evaluate_errors`
reads the buffer it fills. Errors are still *judged* only inside a window;
what changed (after §9.1) is that the tape always moves. The paused path
additionally **discards** its buffer rather than skipping it, because the
promoter holds that pause across its own supervisord restart and the window
for that very deploy opens seconds later. The log is
`~/lloyd-data/logs/server.err`, never `server.log`: `basicConfig` writes to
stderr, so `server.log` is uvicorn's access log and holds zero error-shaped
lines.

---

## 8. Detectors

| Trigger | Window | Source |
|---|---|---|
| crash / won't boot | ~2 min | supervisord state + `/health` |
| error-rate spike | ~15 min | `~/lloyd-data/logs/server.err` by byte offset |
| data damage | ~15 min | KG row count, vault note count (`vaultwatch.measure`, `.git/**` excluded) |
| retrieval-quality regression | nightly | paired `eval/run_eval.py` — retrieval only; no post-landing agent-loop axis (§8.1, §13) |

**Errors come from `server.err`, not `server.log`.** `server.py`'s
`basicConfig` writes to stderr, so all application logs land in `.err`;
`server.log` is uvicorn's access log and contains zero error-shaped lines. A
watchdog grepping it would find nothing forever.

Log reading is by `(device, inode, offset)`. Rotation is by rename, so the
inode changes and the predecessor's tail must be drained before starting the
new file. Signatures normalize digits, hex, paths and durations, so
`…1266 min old` and `…1300 min old` collapse to one.

Anything seen in ≥3 distinct hours over 7 days is **chronic** and can never
fire. Production has emitted `autonomy scheduler may be stalled` hourly for
days; a detector that counted it would revert on its first tick. Ten such
signatures were learned on first boot.

**The chronic set expires after 24 hours**, in the cache *and* in the process.
Learned once and kept forever, it describes the box as it was on the first
boot after the state dir was created — so every recurring error that starts
happening afterwards stays "novel" indefinitely and the next promotion is
reverted for a steady-state failure it had nothing to do with. That is the
same shape as the stale log cursor: a detector quietly judging a new commit by
old evidence.

**Data damage is the class `git reset` cannot undo.** The KG and the vault are
gitignored, so a change that deletes rows or notes boots fine, logs nothing,
passes every eval, and *survives* the revert. Two counts cover it.

### 8.1 Retrieval-quality regression: measured, not assumed

The autoresearch composite is **not** used. Three identical baseline runs
scored 0.719 / 0.542 / 0.624 — spread 0.177 against a 0.05 threshold, and 61
of 83 historical promotions were decided inside that noise.

`eval/run_eval.py` has no LLM in it. Measured here, five consecutive runs
against an unchanged vault produced **identical** values for every quality
metric (stdev 0.0000 for entity_hit_rate, entity_recall_avg,
fact_entity_recall_avg, ndcg10, mrr_doc, doc_hit_rate, doc_recall_avg). Only
`latency_ms_avg` moved, at 562ms stdev — and it is the one metric that cannot
take part in a paired comparison: the qmd daemon caches query embeddings, so the
same text returns 20-34x faster than unseen text (priced 2026-09-18 at production
width — pool 240, rerank on, a fresh query text per sample: 3,672-4,027 ms for a
fresh query against 119-183 ms for the identical repeat). A before/after latency delta therefore measures arm
order, not the change. So it is compared against a number instead of against the
other arm — the per-context absolute ceiling `LATENCY_BUDGET_MS` (4,800 ms for
the nightly `eval/run_eval.py` context, 1,600 ms for the pinned paired check) —
and an over-ceiling average is the named verdict `latency_over_budget`, written
into the `regression_check` event and `eval_last.json` as a report. It never
enters `regressed` or `reasons`, so it cannot request a rollback (§13).

So the eval contributes no noise — and the real confound is **vault drift**.
Cross-day baselines differ by up to 0.044 because the vault changed, not the
code. The check is therefore a **paired same-data A/B**: the last-known-good
commit is checked out into a scratch worktree and pointed at the *live* fact
tree and KG via `LLOYD_FACTS_ROOT`/`LLOYD_KG_DB` — env vars that exist for
rebuilds, used here in reverse (old code, current data). Both arms run in the
same window, so drift cancels.

A missing noise file means "cannot evaluate", never "no regression".

**It runs after landing, not as a gate rung, and that is forced.** The canary
is deliberately data-isolated — `HOME` redirection gives a candidate build an
empty scratch vault, which is what stops a bad promotion touching live
sessions, `workers.db` and the autonomy dir. A quality eval run there scores
an empty corpus and measures nothing. The check has to see live data in a
separate worktree, which is exactly what the paired A/B does.

Three things had to be fixed before it could ever fire:

- **It keyed on `current.json`, which is deleted at settle.** A once-a-day job
  therefore found "no promotion under observation" essentially always — this
  source has zero runs in its entire history. The guardian now writes
  `last_settled.json` at settle, carrying the promotion's own parent.
- **It compared against the LKG commit, which by then *is* the promoted
  commit.** Both arms would have checked out the same code: a comparison
  structurally incapable of finding anything. The baseline is the parent.
- **An empty corpus was indistinguishable from a healthy one.** See below.

**Not every armed metric can see the graph.** Measured 2026-09-06 against an
empty `LLOYD_FACTS_ROOT`/`LLOYD_KG_DB`: with the graph deleted entirely,
`mrr_doc` (0.468), `ndcg10` (0.563), `doc_hit_rate` (0.90) and every
per-category `mrr_doc` came back **identical** to the real run. Two reasons —
`RECALL_GRAPH_RERANK` is `False`, so the graph never reorders documents, and
the document leg queries the qmd daemon over an absolute URL that keeps
working regardless. Only `entity_hit_rate`, `entity_recall_avg` and
`fact_entity_recall_avg` moved, to zero.

**The document corpus is pinned, and it has two halves.** The comparison
already held the fact tree and the knowledge graph still. It now also serves
both arms from a frozen qmd snapshot (`scripts/automod/evalpin.py`: qmd keeps
its index in one SQLite file and takes `--index <name>`, so a `VACUUM INTO`
copy on a second port is a 1.5-second freeze) and points both at one
`LLOYD_CODE_ROOT`.

That second half is the surprising one. **This retriever greps the repository
it ships in** — `_grep_lloyd_code` searches `agent_mcp/`, `app/`, `scripts/`
and `workers/` under its own checkout — so the code under test is also part of
the corpus, and each arm was searching its own source. Pinning qmd alone did
not fix the false positive: the arms still differed by exactly -0.0060, and
the query `lloyd-vllm-rel` returned six different files per arm. With both
halves pinned the arms agree to 0.0000 on all seven metrics, and four repeat
runs move 0.0000.

**All seven are armed:** `entity_hit_rate`, `entity_recall_avg`,
`fact_entity_recall_avg`, `ndcg10`, `mrr_doc`, `doc_hit_rate`,
`doc_recall_avg`. Both the count and the names are pinned:
`tests/test_automod_doc_claims.py` fails if the doc states a set different
from `ARMED_METRICS`. The pin is a precondition:
`execute` refuses rather than falling back to the live daemon, which would be
the old broken comparison wearing the new name.

**It is not free.** Measured: one eval run is 82s wall and **128 seconds of
qmd CPU**, and a paired comparison is two runs plus a second embedding model.
The cost is fan-out rather than embedding — `_vault_recall` queries each of the
twelve vault segments separately, so a twenty-question run makes 240 qmd
requests. Fine once per promotion, which is what the dedup enforces. Not fine
in a loop: re-measuring the noise floor repeatedly during development loaded
the live daemon and slowed real retrieval for everything else on the box.

qmd itself is GPU-accelerated (3.6 GB resident, spiking to 93% on a vector
leg). An earlier revision of this section claimed it was CPU-only; that came
from piping `nvidia-smi --query-compute-apps` through `head`, which cut qmd off
at entry fourteen of nineteen.

**The armed set was cut down once, and the size it was cut to came from being
wrong.** The original set was chosen because five consecutive runs gave stdev
0.0000 for all of them — a real measurement of the wrong thing. It describes
repeatability inside one short window; the paired A/B runs its arms *minutes*
apart, and it cancels drift only in what `LLOYD_FACTS_ROOT` and `LLOYD_KG_DB`
redirect. The document leg came from neither, and before the pin it came from
no pin either: the live qmd daemon at an absolute
`http://localhost:8181/query`, over a vault being written continuously by
nightly jobs and session capture.

The first real run proved it. On a promotion whose entire diff was text inside
an inject string — incapable of touching retrieval — it reported `ndcg10`
0.5680 → 0.5620 and `mrr_doc` 0.4740 → 0.4680, both "beyond 3σ", and asked for
a rollback. Three back-to-back runs of identical code and data then gave
0.0000 spread on every entity metric and **0.0250 on `doc_recall_avg`**, eight
times its own tolerance. The document leg, unlike the fact side, was not stable
across the window this check spans — so the four document metrics were pulled
out of the armed set, which left every graph-to-document change unfalsifiable.

That conclusion was right about the symptom and wrong about the cause: the leg
was unstable because each arm measured a *different* corpus, not because
document retrieval cannot be measured. Pinning both halves (above) made the
four repeatable, and they are armed again — `evaluate` loops `ARMED_METRICS`
and appends a rollback reason for any drop past `SIGMA_MULTIPLIER × σ`, so a
`doc_recall_avg` delta is now the line that stops a promotion, not noise to be
ignored. The limit that survives is `latency_ms_avg`: it still has no tolerance
and cannot make a comparison regress — `regressed` and `reasons` remain the seven
quality metrics and new eval errors, which is the only channel to
`request_rollback` — but it is no longer merely recorded. Since #1129 it is
compared against an absolute per-context ceiling, `LATENCY_BUDGET_MS` (4,800 ms
nightly, 1,600 ms for the pinned paired check), and an over-ceiling average is
the named report `latency_over_budget` — §8.1.

**A query the daemon did not answer is not a score of zero.** On 2026-09-17
05:34Z the check reverted #1194 — a change to `scripts/memory/revert-suffix-
merges.py`, nothing on the retrieval path — for `doc_hit_rate` 1.00 → 0.95,
`ndcg10` −0.022, `mrr_doc` −0.012, `doc_recall_avg` −0.025 and
`fact_entity_recall_avg` −0.025, all "beyond 3σ = 0.003". Every one of those
deltas is exactly one query: `backlog-363` came back from the pinned qmd
daemon with **zero documents and no error** (its fact leg resolved fine), and
0.4307/20, 0.25/20, 0.5/20 and 0.5/20 are the five numbers above. The same
code answered it with twenty documents four hours later. The eval itself is
still deterministic — re-measured that day, five pinned trials agree to
0.0000 on all seven armed metrics — so the tolerance is not the fix; a floor
wide enough to absorb one dropped answer (0.05) would absorb a real one-query
regression too. Instead `_load_run` records which queries the document leg
answered with nothing (`empty_doc_queries`, off `result_summary.n_docs`), and
an arm with a *strict subset* of its queries unanswered is `regression_skipped`
("did not answer, cannot evaluate"), never a score. Every query empty stays a
score, because that is the one shape a change under test can produce: a
retriever that returns nothing regresses to zero and is reverted.
`measure_noise` drops such trials for the same reason.
`tests/test_automod_regression.py` pins both halves.

**A floor cannot be narrower than the number it grades** (#1352, 2026-09-22). The
threshold `evaluate` applies is `max(k·σ, 1/n_queries + 0.001)`, where `n_queries`
is the denominator BOTH arms report — not a constant. Both terms are arithmetic
about the score, not a budget for noise. Every armed metric is `avg` over the
arm's scored records, so one question's whole contribution is `1/n`, and for the
two hit-rates the per-query score IS 0/1, which makes that the smallest non-zero
move the metric has at all; the reported value is `round(mean, 3)`, so a further
rounding step is added because the difference of two reported values can overstate
one question by up to that step. At the 87-question set live on 2026-09-21 the
floor `3 × MIN_SIGMA` produced was 0.0030 against a quantum of 0.011494, and the
three `doc_hit_rate` values that evening — 0.529, 0.517, 0.506 — are 46/87, 45/87
and 44/87: one question flipping three times, each booked as a regression "beyond
3σ" and two of them spent reverting a commit. Any tolerance below `1/n_queries` on
a 0/1 metric is guaranteed to fire on a single question, which means the rung
could not express "no change" at all. The σ and the winning term are published per
metric in the check's record as `sigma`, `sigma_source` (`measured`, or
`min_sigma_floor` when the artifact carried none), `resolution`, `n_queries`,
`floor` and `floor_governed_by`, so the floor and the σ behind it are read side by
side instead of inferred from a constant. `MIN_SIGMA` survives as the σ term's
fallback, which is what the `min_sigma_floor` label reports.

**A stale floor is no verdict** (#1352, 2026-09-22). `queries_fingerprint` matched
against the live question set decides: a mismatched artifact records its deltas and
names them in the ledger reason, and does not request a rollback — including the
second look, which is skipped because its only purpose was to justify a request
that cannot be justified. The summary distinguishes itself (`STALE FLOOR … no
verdict`) from both a clean pass and a refused-on-second-look pass, for the
same reason `empty_fact_leg` does: a check that reports "no regression" while its own
flag says its floor did not apply is a clean bill it cannot issue, and that is
exactly the state every check on 2026-09-21 was in. What the flag used to be —
"provenance, not a gate" — is explained in §9. The paired σ the confirm arm screens
magnitude against comes from the artifact's FRESH-ranker bucket, since that arm
draws djev independently rather than replaying it.

**And the three fact-layer metrics are named for what they actually read.**
Two degradation drills against copies of the live store:

| Degradation | Armed metrics | Doc metrics |
|---|---|---|
| 70% of `facts_idx` rows deleted (205,689 → 61,707) | `entity_hit_rate` 0.60 → 0.55, `entity_recall_avg` 0.443 → 0.433 — **fires** | unchanged |
| 70% of **active edges** expired (4,029 → 1,209) | unchanged — **blind** | unchanged |

So they are `FACT_LAYER_METRICS`, not "graph sensitive". Edge quality has no
armed metric at all: a change that expires most of the edge set walks past
this check in silence, and that is a stated limit rather than a covered case.
Naming them for the graph would have been the same overclaim the detector
exists to prevent.

**And the section used to be named for an axis it cannot see.** This check was
called the behavioural detector while every metric in `ARMED_METRICS` scored a
retrieval query. No armed metric observes a tool call, a turn count or a model
decision — `eval/run_eval.py` issues no model request, so a change that dropped
`Grep` from the baseline tool set, moved the compaction thresholds or changed
turn accounting left all seven metrics unmoved and produced a clean report which
then became the promotion's quality baseline. Not "nothing observes the loop":
the gate runs a scored loop-side check (`prompt_surface`, §4) — but only
*pre*-landing, and only for the six path names `app/prompt_builder.py`,
`app/prefetch.py`, `app/prompt_surface.py`, `SOUL.md`, `MEMORY.md`, `USER.md`. A
loop-side change outside
those six has no check at either end, which is why §13 states it and why the
measurement artifact itself now carries the claim (`axis`: what it measured, and
the two axes it did not).

This is also why `eval/run_eval.py` now records **which corpus it scored**
(`corpus_ok`, the resolved paths, entity and edge counts) and refuses an empty
one unless `--allow-empty-corpus` is passed. An arm that scored an empty
corpus is not a low score, it is a measurement that did not happen, and the
worker treats it as "cannot evaluate".

The measurement is handed to the guardian in `eval_last.json` and folded into
the LKG record's long-empty `eval` slot at settle. Read, never written, by the
guardian: `last_known_good.json` has exactly one writer, and that is what
makes it mean *observed healthy in production*.

#### 8.1a Every promotion is measured, by a check a landing cannot kill

Added 2026-09-18. The day landings sped up (gates went from ~16 min to ~7) the
ledger said what the detector had really been doing: **8 of 17 promotions
measured, 0 of the last 4** — and the five checks that finished after 11:00
compared 0.0 with 0.0 on every document metric and recorded "no regression".
Seven causes, stacked, and none of them new that day. The last was found only
after the first six were fixed and a real check STILL timed out on every
question — it had been under all of them:

| # | what | consequence |
|---|---|---|
| 1 | `promote.wait_idle` counted agent turns (`/health.turns`); the check is `subprocess.run` evals on a thread | a landing restarted the backend under a running check |
| 2 | the pinned qmd daemon runs in its own process group (`process_group=0`, so `stop` can take the tree), and "still a child" was the whole guarantee it would not outlive its owner | supervisord's group kill took the check and left the daemon: one orphan held :8182 for 5 h 30 min and burned two CPU-hours |
| 3 | the pin's port check asked `127.0.0.1`; qmd binds `localhost`, which is `[::1]` here and nothing else | the check could not see a qmd daemon at all. "Refusing to compare against something I did not start" was never recorded once: a second daemon was started on top of the orphan and died on `EADDRINUSE`. If it died before the first start-up probe the skip read `pinned qmd exited immediately (rc=1); see <log>` — four times, each naming a log the caller had already deleted. If it took a second longer, the ORPHAN answered the probe and both arms ran against a daemon the check did not start: that is the five zero-against-zero checks. Which one a check got was a race |
| 4 | `workers.round_hold` keeps the source unclaimed while a round is in flight, and one always is | a check could only START in the seconds after a restart — the one moment guaranteed to be followed by another |
| 5 | it measured "the latest promotion" (`current.json`, else `last_settled.json`) | a promotion that landed while the previous check ran was measured by nobody |
| 6 | qmd keeps working on a request its client abandoned, so once ONE recall outlasts the retriever's 15 s client timeout every later one queues behind it: 116–160 s a query by the end of an arm | every query empty in BOTH arms, which "every query empty stays a score" turned into zero-against-zero: no regression |
| 7 | the pin RESTATED how production runs qmd (the published CLI, three CUDA variables) instead of reading it, and the restatement went stale the day after it was written: the daemon moved to the fork on 2026-09-07 with `QMD_RERANK_PARALLELISM=4` and a 1200-char rerank window. Invisible while a recall reranked 40 rows; #504 made it 240 | the ledger dates it to the hour: the paired check averaged **0.49–0.69 s** a question through 2026-09-14, **11.0–12.9 s** from the first check after #504, and 15.05 s — every recall at the client's timeout, nothing retrieved — from 2026-09-18 18:03Z, once anything else shared GPU 0. A 12 s average under a 15 s timeout also loses single questions from one arm or the other, and one of those was the false "regression" of 2026-09-17 05:34Z (`doc_hit_rate` 1.00 → 0.95), which `unanswered_doc_queries` then treated as a symptom. One snapshot, a fresh question per sample, one request at a time: **16.3–20.1 s** on the pin's build and settings, 14.3–15.7 s on the fork with the pin's settings, **4.6–5.5 s** on the fork with production's. It is the settings. `LATENCY_BUDGET_MS["paired_check"]` (14 s) was calibrated against the defect and was re-derived on 2026-09-24 (#1247) from the ledger, by one rule — twice the worst average either arm read in the current era, rounded up to 100 ms — over the `regression_check` rows whose pin names `agent-qmd-daemon.conf`, date-bounded three ways: readings before a54ccda (2026-09-19T01:22Z) are excluded as this row's defect; aa6bee8 (2026-09-20T05:07Z, `QMD_RERANK_CONTEXT_SIZE=2048` in the daemon conf) is a second break inside the corrected-pin series (median 4,305 ms before it, 4,257 after, both cross-encoder); and e7bb4280 + c6e79b45 (2026-09-21T19:45Z / 2026-09-22T00:50Z, djev ranks the recall and the check replays it per request) open the era the number comes from — published 2026-12-14T15:42Z (#5208, the re-publish that the recorder named below raised as a red row and that #3304's closure left owed — taken by `scripts/maintenance/published_maxima_probe.py` running this row's own command verbatim, p95 nearest-rank): **2,114 rows** from 2026-09-22T04:08Z to 2026-12-14T15:27Z, graded arm median 269.5 / max **786.8 ms**, fresh arm median 645.4 / max **1,551.7 ms**, 0 of the 2,114 readings over the bound, so **1,600 ms** stands. The read is dated deliberately, and so is its reach: the ledger's retention sweep rotates `promotions.jsonl` monthly and this era now spans three of those cuts, so the re-check command reads the live file *and* every `promotions-archive-*.jsonl.gz` beside it (at that read the live file held 256 of the era's rows while looking complete — the other 1,858 exist only in the archives), and the next current-era row moves these figures without moving the bound. That bound is RE-CHECKED against the ledger, not recomputed from it: the same rule over those 2,114 rows reads **3,200 ms** (2 × 1,551.7 = 3,103.3, up to the next 100) and is declined on this read for the reason it was declined on 2026-10-03 and again on the 2026-10-25 read, where the same arithmetic read 2,400 ms (2 × 1,160.2 = 2,320.5), because nothing reaches 1,600, the ~4,250 ms cross-encoder step this row exists to catch reports under either figure, and a constant re-derived from the running max can only grow. If a current-era row one day reads over 1,600 the bound is re-decided by a ruling, never lifted to clear the new max. What a red drift row from that recorder OBLIGES is named here so the row stops being noise (#5208): re-publish these figures beside their own new ledger stamps — the two `R.CONTEXT_PAIRED_CHECK:` lines in `tests/test_automod_regression.py`, the `paired_check —` comment above `LATENCY_BUDGET_MS`, and this row, in one change, with the outgoing pair retired and dated rather than deleted — and never a change to **1,600 ms**, which only a ruling moves. The 2026-09-20 tail (11,561 / 11,868 / 16,256 ms on three healthy runs) is deliberately not cleared: the verdict is report-only, and it is ruled rather than open — an unattributed host-level latency stall of the excluded cross-encoder era, both arms slowing together with ranking quality identical to those eras' medians, not a retrieval degradation and none of it recurs anywhere in the era-D population this row publishes. Its cause stays unattributed but now with a negative control, not an absence: the journal still reaches 2026-08-24 and so covers that day, and the only host-level signal in it — APEI/GHES corrected PCIe errors, 45 half-hour buckets at median 60 / p90 102 — reads 70 / 76 / 97 in the three buckets the tail falls in, inside that distribution rather than the burst a stall would need. Retired, dated, not deleted: the 2026-10-25T12:11Z publication (#3304) — 1,204 rows, max 1,160.2 ms fresh and 477.9 ms graded, recomputed rule 2,400 ms (2 × 1,160.2) — was correct at its stamp and is the pair the recorder CAUGHT rather than missed: red on 26 of 39 rows recorded in its journal up to 2026-12-14T14:38Z, first from 2026-11-19T01:58:49+00:00 on a 0.8 ms gap and last on 391.5 ms, every one of them appending a journal row and reporting `success` while only stderr said otherwise, until #5208 re-published it. By the read above it sat 25.23 % under the fresh arm's record and 39.26 % under the graded arm's. The retirement before it: the 2026-10-20T02:29Z publication — 1,035 rows, max 905.3 ms fresh and 401.3 ms graded, recomputed rule 1,900 ms (2 × 905.3) — was correct at its stamp and went stale unseen: by the 2026-10-25 read the published pair sat 21.97 % under the fresh arm's record and 16.02 % under the graded arm's, with **1,600 ms** still standing and the suite green, because the only ceiling assertion in `tests/` asks whether the bound clears the published figure, and `tests/conftest.py` sends `LLOYD_AUTOMOD_STATE` to a scratch dir so no test reads this ledger at all. The recorder named above is what now says out loud when these figures need a refresh; it is off-suite on purpose, and a percentage margin on its trigger would have read green over the drift it exists to catch. Its cadence is now named rather than owed: one red row is the whole notification, and the fix is one re-publish beside new stamps — which is what #5208 was. `nightly` stays 4,800 ms — the wipe left two nightly artifacts (766 and 541 ms), not a population |

What runs now:

| what | where | rule |
|---|---|---|
| the comparison runs detached | `automod_regression.run_pending`, spawned by `start_runner` (the pool job, now milliseconds) and by `promote._start_regression_runner` the moment a landing is verified | its own session (`state.spawn_detached`), like the gate and the landing: a restart cannot reach it, it holds no pool slot, and no landing waits for it. `regression.lock` (flock) makes it one at a time; log in `regression.log`. Entry point `python -m scripts.automod.regression_runner run|pending` — its own module, because `-m` on the source module executes it twice (the registry imports it first). A promotion that comes back "cannot evaluate" for the last time is announced once (`promote.announce`): the runner's log is a file nobody tails |
| one check per promotion | `pending_promotions` | read off the ledger: every `promoted` row of the last 24 h that was not rolled back, has no `regression_check`, and has not come back "cannot evaluate" `MAX_SKIPS_PER_COMMIT` (2) times. Oldest first; the queue is re-read after each check, so what lands meanwhile is picked up by the same runner; a regression stops it so the guardian acts first |
| each check names what it compares | `check_promotion(subject, stage)` | `commit` against ITS `parent`, BOTH from a scratch worktree — the current arm used to run the live tree, which is the promoted commit only until the next landing. Every `regression_skipped` row carries the `commit` it could not evaluate |
| the pin dies with its owner | `evalpin._die_with_parent` | `PR_SET_PDEATHSIG` via `preexec_fn`, libc resolved before the fork. `test_regression_runner` SIGKILLs a real owner and watches the child go — and, in the control, watches it survive without it |
| an orphan is reaped, not refused | `evalpin.reap_stale`, first thing in `__enter__` | found by what it IS — a process of this user serving this `--index` on this `--port` whose parent is init or the user systemd — not by whether the port answers, which is the check that could not see it. A pin with a live parent is a run in progress and is left; anything else on the port is still refused. `port_free` asks both loopbacks, once, and only a refusal means free |
| an answer counts only from the pin's own daemon | `PinnedCorpus.__enter__` | the start-up probe is believed only while the process it started is still alive |
| a pin that dies at start says why | `PinnedCorpus._abandon` | the daemon's last 300 characters go into the `PinError` (and so onto the ledger), the daemon is stopped and the 1 GB snapshot removed — `__exit__` never runs for a `with` whose `__enter__` raised |
| the pin serves production's retriever | `evalpin.production_daemon`, `pin_command` | argv and environment read from `agent-services/supervisor/conf.d/agent-qmd-daemon.conf`, on the pin's port and index. A conf it cannot read, or a CLI that is not there, is the published build and `source: "fallback: …"`; either way `pin.daemon {cli, source, settings}` rides on the `regression_check` row |
| nothing is timed against a pin that cannot keep up | `PinnedCorpus.warm_up`, `production_payload` | the recall production sends — its pool and collections read from `agent_mcp.vault`, pinned against `_qmd_daemon_search` by a test — until one answers inside 10 s, two thirds of the client's timeout (7–11 s cold, then 4–5 s, measured). A DIFFERENT question every try: qmd caches a rerank score per (query, chunk) in the index it serves, so a repeated question comes back in ~0.2 s and passes the slowest daemon on its second try. The first cut asked for 30 rows, took 3.4 s, and waved through a daemon that then took 18 s a recall. Never → `PinError` → "cannot evaluate" |
| what a killed check left is removed | `automod_regression.sweep_stale_scratch` | by the runner, under its lock: `automod-eval-*` checkouts (each a registered worktree of the LIVE repo — three were, that day) and `automod-pin-*` work dirs older than 2 h, which is older than any check can be |
| an eval may wait longer than a live turn | `vault._qmd_timeout`, `LLOYD_QMD_TIMEOUT_S` | 15 s for production, 60 s for an eval arm; read per call. An arm whose code predates the override keeps its 15 s |
| zero against zero is not "no regression" | `all_queries_empty(baseline)` | the BASELINE answering nothing is never the change — that code was live and answering — so it is `regression_skipped`. Only the CURRENT arm answering nothing stays a score, which is the one shape a change can produce |
| a regression has to reproduce | `check_promotion`, `_would_regress` | while the pinned corpus is still up, a current arm that would be reported as a regression is run a SECOND time (`automod-check-confirm`). Under a pinned corpus the armed metrics are deterministic, so a real regression comes back the same; one that does not is recorded `regressed: false` with `unconfirmed_reasons` — a finding about the instrument — and a second look that fails or loses a question is "cannot evaluate". Both of this check's own rollback requests were false positives (2026-09-07 ndcg −0.006; 2026-09-17 one question lost to the client's timeout), and the queue now reaches promotions up to a day old, where a revert is a commit on top of other people's work. Costs one arm, only when it matters |
| the idle gate sees every pool job | `promote.wait_idle` | with `turns` quiet it also asks `pool_in_flight()`; a job in flight under the promoter's pause is finite, and `idle_hard_max_wait_s` still bounds the whole wait |
| the job is exempt from the round hold | `workers.round_hold.exempt` | it needs no engine and takes milliseconds |
| and is offered only when it would do something | `automod_regression.enqueue_if_due`, `_runner_needed` | a promotion is owed a measurement AND no runner holds the lock; otherwise no queue row at all. Polled every 15 min it would write ninety-six "nothing to measure" rows a day over the one worth reading — a runner that had to be started from the pool. The ledger read is ~150 ms on 8 MB, so it leaves the event loop; fails open |
| a wedged check cannot hold the queue | `_arm_watchdog`, `CHECK_WATCHDOG_S` (75 min) | every long step has its own timeout except `git` and the snapshot, and a runner stuck in one would hold `regression.lock` for ever — nothing measured, nothing said. SIGALRM records a skip naming the commit (so it cannot wedge the queue more than twice), SIGTERMs the runner's own process group (what it was wedged IN — only when the runner leads that group, as `spawn_detached` makes it) and exits 3. A dead runner is recoverable by construction: the kernel drops the flock and ends the pin, `sweep_stale_scratch` takes the rest, the next landing starts another |
| the runner's log says each verdict as it lands | `run_pending` | the JSON rows `main` prints arrive when the whole queue is done — seventeen checks and two hours, the first time it ran in production |

Scorecard row 10 carries `regression_coverage` — promotions, how many were
measured, how many could not be evaluated — because a detector that is not
running reads exactly like one that finds nothing.
`tests/test_regression_runner.py`.

---

#### 8.1b djev in the loop: replay per request, two floors (2026-09-21)

The pinned corpus made the check deterministic, and #1336 undid that without
anyone noticing: djev began ranking every recall at 20:07Z, and djev does not
repeat itself (`architecture/djev.md` §8.2, label logprobs 1-3 nats apart on
identical requests). The first check after it found −0.009 NDCG between two
arms of identical retrieval code, and its confirm run came back clean. The next
two checks each rolled back a promotion that touched no retrieval code:
a802b979 (#763, counterfactual scoring), for doc_hit 0.529 → 0.517, one query
of 87; and dbec85aa (#939, the scheduler), measured while djev was being
restarted for an experiment, with recall latency 2.0 s against 0.63 s. Two
rollbacks in six hours halted promotions. The floor they were judged on was
measured on 2026-09-17: 20 queries, the cross-encoder, `stdev 0`. Every check
since had flagged it `noise_floor_stale`, and it was used anyway. That flag is now
a gate and the confirm arm screens magnitude against a published paired σ rather
than sign — both are §8.1, and the σ the confirm arm reads is the artifact's
**fresh-ranker** bucket (`metrics_fresh_ranker`), because `automod-check-confirm`
draws djev independently instead of replaying the anchor's answers.

- **Every arm runs under one djev replay file** (`app.djev.replay_env`,
  `LLOYD_DJEV_REPLAY`), anchored on the baseline. A rank request the baseline
  asked is answered with the baseline's answer, so identical code compares
  identically again. A request only the current arm asks (the change moved
  djev's input) is a fresh draw, and counted as one. The confirm arm is its own
  arm, so what the change moved is drawn again rather than replayed from the
  first look.
- **Two floors, chosen per check** (`ranker_reading`, `_floor_for`). `replayed`
  (no fresh draw) is judged on `metrics`, the pinned floor. `fresh` or
  `unknown` (an arm from before replay leaves no record) is judged on
  `metrics_fresh_ranker`, djev's own spread. `measure_noise` records both: trial
  0 plus replayed trials, and trial 0 plus fresh trials. The ledger row carries
  `ranker {arms, reading, floor}`.
- **An arm djev did not answer is a non-measurement** (`REPLAY_FAILURES`:
  unreachable, 5xx, malformed), in either arm, exactly as an arm the pinned
  daemon did not answer is. Those recalls fell back to the cross-encoder, so
  the arm measured a different ranker. A 4xx is a schema the client built
  wrong, which a change can do, so it is scored.
- **The recall's pool was not deterministic either, and replay is what showed
  it.** The first replayed noise trial still drew 19 of 162 djev requests
  fresh on identical code. All of them came from the grep leg
  (`_grep_lloyd_code`): rg prints matching files as its threads finish, and the
  leg kept the first 8, so 7 of 81 gold queries admitted different files run to
  run. It sorts before the cut now. That was live recall's behaviour too, not
  just the eval's (`tests/test_recall_first_stage.py`).
- **The runner re-measures the floors when the eval changes**
  (`refresh_stale_floor`, 2026-09-27). After it drains its queue, still
  holding `regression.lock`, it compares the artifact's
  `queries_fingerprint` with the live question set. On a mismatch it runs
  `measure_noise` (about 10 min), writes a
  `noise_refreshed` ledger row, and announces the outcome. A result with fewer
  than 3 samples per metric is not published, and the old artifact is kept.
  Nothing did this before: rounds grew the set from 81 to 86 queries on
  09-23, and every check for four days (120 of them) was report-only.
- **A spent fingerprint is retried on a chosen cadence, not by ledger amnesia**
  (`FLOOR_RETRY_INTERVAL_DAYS` = 7, #1844, 2026-09-29). A thin (non-environmental)
  refresh spends the fingerprint, and the guard that remembered it remembered
  exactly `read_events(limit=4000)` rows — so the retry rhythm was how fast
  unrelated jobs wrote rows (~44 h at the 89.8 rows/hour measured on 09-29),
  regardless of the floor's age: too often for a nine-arm measurement, and
  `refresh_stale_floor` refused a genuinely un-burnt floor for as long as the row
  stayed in the tail. A retry now needs BOTH the published artifact's own
  `measured_at` and the last spend row older than the interval, read off the
  artifact rather than the ledger because the ledger on this box holds no
  `ok:true noise_refreshed` row to read an age from (all four are `ok:false`). An
  artifact stamping no readable `measured_at` is FRESH and is never retried, and
  the scan is the whole ledger so no row can fall out of a window and reopen the
  question.
  `python -m scripts.automod.regression_runner noise` still re-measures by
  hand, and it also takes `regression.lock` and writes `eval-noise.json`. **Anything that restarts or loads djev or the
  qmd daemon holds that lock too**; the second rollback was the author's own
  canvas experiment running under a check.
- `tests/test_automod_regression.py` (the check) and `tests/test_djev_replay.py`
  (the client) pin it.

#### 8.1c The holdout leg: a gain only the dev questions see (#1412, 2026-09-24)

Every retrieval change is selected against the same 86 dev questions (the
nightly, the trend audit, this check), so after enough rounds those questions
are training signal: pairing and floors bound noise, not overfitting. A second,
disjoint tranche of 27 hand-authored questions
(`eval/vault_recall_holdout_queries.yaml`) is scored by this check only.

- **Same pin, same trees, after the dev arms.** `_run_holdout_leg` runs a
  baseline and a current arm over the holdout file inside the dev arms' pinned
  corpus and replay file (arms `baseline_holdout` / `current_holdout`, labels
  that share no substring with the dev ones, because `_load_run` globs).
  ~2 × 27 recalls, ~20 s per arm on today's stack.
- **The record.** `regression_check` carries `delta_dev`, `delta_holdout` and
  `transfer_gap` per armed metric, each paired against the promotion's own
  parent, and `overfit_suspected`. A metric that gained on dev past the dev
  floor while losing on holdout past the holdout floor (`effective_floor` at
  each leg's own n; at n=27 the resolution term is ~0.038, one question) sets
  the flag, and the summary reads `OVERFIT SUSPECTED …` instead of `no
  regression`. **The flag never enters `reasons`**: the rollback decision is
  byte-for-byte what it was (pinned), and every rollback this check ever made
  was a false positive, so a new detector reports before it acts.
- **Reserved, not just split.** `eval/retrieval_holdout.py` writes the reserved
  ids and a `split_hash` to `eval/vault_recall_holdout_manifest.json`;
  verification recomputes it and compares the file's ids and content, and a
  refused manifest means the leg does not run. `run_eval.py` refuses the
  holdout corpus without `LLOYD_EVAL_HOLDOUT_LEG=1` (an env var, because the
  baseline arm runs the parent's `run_eval.py`) and under a `nightly*` label.
  Everything the leg records is a count or an aggregate — a failed holdout
  arm logs its return code, not its output — and the corpus guards report the
  holdout file by count. `tests/test_retrieval_holdout_split.py` pins that no
  other tracked file names the file or carries a reserved id.
- **Latency is exempt by construction.** `latency_over_budget` reads the dev
  arm only; the holdout arm's average is recorded report-only on the holdout
  block, so the paired-check ceiling needs no re-derivation for it.
- **Not in the nightly, on purpose.** The nightly writes per-query rows into
  `~/lloyd-data/eval/baselines/`, which its skill and the trend audit read; a
  holdout row there is the leak the leg exists to prevent. The transfer gap is
  a property of a *change*, and the nightly measures a state.
- **Its first reading** (`eval/measurements/retrieval-holdout-2026-09-24.md`):
  the holdout tranche is easier on the document leg than dev (doc hit 0.963
  vs 0.651), so it has little headroom to show a doc gain and plenty to show a
  loss — which is the direction the predicate reads. Kill switch:
  `LLOYD_AUTOMOD_HOLDOUT_LEG=0`.

## 9. Incident: the false-positive rollback, 2026-09-06

Worth recording in full, because it is the failure mode this design is most
prone to and no unit test could have found it.

```
11:29:18  autoresearch round starts 77 bench trials (7 variants × 11 tasks)
11:30:39  liveness failure: health probe failed 3 consecutive times
11:30:44  stop lloyd-mc:lloyd-backend: error: timed out
11:31:05  preserved: tag=guardian-broken-20260906_113039 stash=guardian-rollback-…
11:31:10  Rolled back a6c0ebae → fc253ffe
```

The backend was never down. `/health` is served by the same asyncio loop as
the agent's own background work, and an autoresearch round — scheduled
hourly — pushes 77 trials through it. Three missed 2-second probes and a
perfectly good promotion was reverted. Left unfixed it would have recurred
about once an hour, which is worse than having no watchdog at all.

**Two fixes came out of it.** Probes now classify *why* they failed, with
separate budgets for refused (3 ticks) and timeout (5 minutes), and the probe
timeout went 2s → 10s — that is how long a *loaded* event loop may take to
answer, not how long a healthy one does (0.37ms). Separately, the "stop:
error: timed out" line exposed a 5s XML-RPC client timeout against a 15s
`stopwaitsecs`, so a working stop reported failure.

**What went right.** The rollback machinery was flawless: it tagged the
commit, stashed the dirty tree by name, restored, restarted in order, and
verified the running commit changed. Both `a6c0eba` and a set of in-flight
nightly changes were recovered afterwards from exactly the artifacts it left
behind. The bug was entirely in the trigger, and the evidence preservation is
what made it a recoverable inconvenience rather than lost work.

**The general lesson:** a watchdog's false-positive rate matters more than its
detection rate. A missed detection costs one bad build; a false positive that
fires hourly costs trust in the whole mechanism, and a mechanism nobody trusts
gets disabled.

## 9.1 Incident: the second false positive, same day, 20:14

```
20:14:21  promoted 5cc8618a (backlog #396, directed graph traversal)
20:14:25  error_rate: novel signature x9: failed domain-research/research:
          ConnectError: All connection attempts failed
20:14:25  rolled back 5cc8618a → 9a0a1d84
```

Four seconds after landing. Three separate defects lined up, and each is now
fixed and pinned:

- **The log cursor only advanced during an observation window**, so the first
  tick of a new window read *everything since the last one*. The nine
  `ConnectError` lines were from 11:47–11:56 that morning, eight hours stale,
  produced by the earlier incident. Fixed by draining on every tick.
- **The rollback used the LKG pointer rather than the promotion's own
  recorded target.** LKG had sat at 14:24 all day because it advances only
  when a promotion *settles*, and the day's promotions had not. So reverting a
  promotion whose parent was six hours newer took the whole evening with it:
  **26 commits of human work**. `current.json` had recorded the correct target
  and nothing read it.
- **The errors were not even the promotion's fault.** They were worker jobs
  killed by the landing's own restart — the idle gate could not see them
  because workers never enter a session queue. The promotion was reverted for
  damage its own landing caused.

Every rollback this loop has ever performed has been a false positive. That is
the number to keep in view: the mechanism's failure mode is not missing a bad
build, it is inventing one.

---

## 10. What Lloyd may change

`scripts/automod/spec.py`. **Denied beats protected beats allowed**, and a run
spec cannot widen its own permissions by naming a denied path in
`writable_paths`.

A reverted change is denied **by content as well as by SHA**. The SHA alone
was never going to catch anything: a round that is re-cut produces a new SHA
for identical content and walks straight past the denylist. The stored tree
hash is `git ls-tree` over the paths the promotion touched, so the same change
re-derived under any SHA is caught. A hash git cannot produce is treated as
*not denied* — refusing to promote because git hiccuped is a worse failure
than the one this prevents.

- **denied** — `config.yaml` by path, with the two content lanes below
  (comment-only, and since 2026-10-05 a value change outside the fence), and
  `data/tool_overrides.yaml` outright (a round could disable Bash and Edit and
  lock itself out with no Python change at all — a soft brick no test would
  catch), `.env*`, `pytest.ini`, `.gitignore`, and
  under `web/` the build inputs — `package.json`, the lockfile,
  `node_modules`, `dist`, `vite.config.*`, `tsconfig*.json` — because the
  frontend rung builds the candidate against the live tree's install, which
  is only the candidate's dependency set if a round cannot change it. Also
  `.git/**` and `.venvs/**`: the object store and the interpreter a rollback
  has to still work with afterwards. Since 2026-12-06 also
  `scripts/automod/guardrails.py`, appended to `DENIED_GLOBS` at the foot of
  `spec.py`: the guardrail registry is the ceiling a round is judged against and
  holds the only definition of `GUARDRAIL_MODE`, so a round cannot delete an
  entry nor arm its own refusal (§10.3).
  **One exception (2026-09-28): a comment-only `config.yaml` edit lands.**
  Rung 0 reads the file at the base and at the round's HEAD, and
  `spec.comment_only_change` requires two things. The YAML scanner's token
  stream, which carries no comments, must be identical, so no key, value,
  quoting style or order moved. The parsed documents must also compare equal.
  The path then moves from `denied` to the `comment_only` bucket. A new or
  deleted file, a value change, or a file that does not parse stays denied,
  and the refusal says which. The lock-out the denial exists for needs a value
  to change. Refusing comments too left every stale comment to a hand edit:
  #1614, #1617, #1628, #1630 and #1746 were all confirmed and unlandable on the
  same day. `COMMENT_ONLY_GLOBS` named only `config.yaml`, the one denied file
  the YAML check can judge; since #4721 (landed 2026-11-30) it names
  `.gitignore` too, judged by `gitignore_comment_only_change`, which compares the
  file's rule lines. `COMMENT_ONLY_CHECKS` maps each name to its judge, and a
  name with no entry raises at rung 0 rather than being read by another file's
  grammar. The value lane has no `.gitignore` entry — `CONFIG_VALUE_GLOBS` is
  derived from the names that do have one — because a gitignore rule line *is*
  its value, so only the comment half of that lane exists.
  **A second lane (2026-10-05): a value change to `config.yaml` lands inside
  a fence.** Over the three weeks before it, thirteen items stalled as
  `human-only: config.yaml` and Alan approved every one as written; most
  wanted a tunable moved (`harness.finalizer.max_tokens`,
  `workers.sources.autoresearch.max_duration_seconds`,
  `harness.edit_diagnostics.blast_radius`, `harness.egress_policy`,
  `workers.sources.autocode.reasoning_bank`). His ruling that day: automod
  goes with its own recommendation unless a step is physical. So when the
  comment check fails, rung 0 tries `spec.config_value_change`: both sides
  must parse to a mapping; the changed dotted key paths are the recursive
  diff (a list is one leaf); and the diff is refused if any path sits under a
  `CONFIG_DENIED_KEYS` prefix — `mcp_servers`, `models`, `model`,
  `subagents`, `server`, `services`, `guardian`, `automod.enabled`,
  `automod.landing`, `workers.enabled`, `workers.slots`,
  `knowledge_graph.write_gate` (#2344, fenced 2026-10-08),
  `discord.home_channel` / `discord.owner_id` (#3472, fenced 2026-10-30), and
  `automod.gate.judgment_replay` / `automod.selection` / `workers.sources.fitness` (2026-11-22: the loop may not arm the source that files work from its own measurement, may
  not switch off the rung that measures its own judges, nor flip the preference
  its own selection runs on; appended at the foot of `spec.py` as
  `JUDGE_CONFIG_DENIED_KEYS`), and `automod.gate.test_selection`
  (`GATE_SELECTION_DENIED_KEYS`, also foot of `spec.py`: how the `tests` rung is
  measured is a safety change, and its shadow is the evidence a selecting mode
  would be decided on) — the
  config half of what `PROTECTED_GLOBS` is for code: the lock-out, the
  rollback path, the engine's identity, the loop editing its own budget. The
  undotted entries of that tuple are additionally derived into
  `CONFIG_DENIED_BLOCKS` (#3472), so a denied block cannot be re-introduced one
  level down as an added or removed node — `automod.guardian` is under no denied
  prefix and was admitted until that lane existed. Also
  refused: a changed leaf named in `CONFIG_DENIED_LEAVES` anywhere in the tree
  (`base_url`, `url`, `host`, `port`, `expect_model`, `device`, `devices`,
  `gpu`, `cuda_visible_devices`, `token`, `api_key`, `password`, `secret`), a
  scalar carrying `${` on either side (secrets reach the file only through
  placeholders), and the removal of a top-level key. The refusal names every
  offending key path and the rule that caught it. What passes moves to the
  `config_value` bucket, and `spec.requires_drill(paths, buckets=…)` arms
  the `drill` rung for it — a config change is boot-affecting, so the bound is on how
  it lands, the same shape `protected` has. The canary rungs already boot from
  the round's worktree, so the candidate file is the one `canary_boot` and
  `canary_smoke` exercise. The loop's own three sources (`autocode`,
  `autotriage`, `owed-check`) are fenced by leaf, not whole
  (`CONFIG_LOOP_SOURCE_LEAVES`: `enabled`, `max_inflight`, `model`,
  `max_turns`, `max_duration_seconds`, `apply`, and since 2026-12-24
  `resume_max_per_round`): a whole-prefix fence refused
  `workers.sources.autocode.reasoning_bank`, one of the five above, on the
  first try. Bounds over amputation: the
  lock-out the denial was written for is a denied prefix and exactly as
  unreachable as before.
- **protected** — the gate itself, the guardian, the supervisor confs, and the
  health/restart path the rollback depends on. Allowed, but only with a
  passing drill. Since 2026-11-22 also the three worker sources that hold a
  judge's prompt — `workers/sources/autotriage.py`, `autocode.py` and
  `owed_check.py` (`spec.JUDGE_SOURCE_GLOBS`). Priced first: 12 of the last 500
  landings touched one of them (2.4 %), and `protected` costs a round the
  `drill` rung (~35 s) and nothing else. The drill proves the rollback still
  works; whether the judging got worse is §4.6's question.
- **allowed** — ordinary code.

The two files the `venv` rung installs from — `requirements.txt` and
`requirements.lock` — are allowed *only because* that rung exists: a btrfs
reflink clone of the venv plus a `uv pip install` of the delta, booted by the
canary. `--reflink=always`, not `auto` — auto degrades to a real 6GB copy
silently. `requirements-dev.txt` is allowed for the opposite reason (#1073): the
rung cannot see it. `spec.touches_requirements` keys on exactly those two names,
and when the rung does run it installs `requirements.lock` if it exists else
`requirements.txt`, so a package listed only in the dev file reaches neither a
candidate venv nor the lock — and that is the divergence #1073 settles: a solver
in `requirements.txt` alone is in the live venv and missing from every rebuilt
candidate, and the round that notices is the round sitting on a 1000-passed
floor. `SETUP.md`, where #1073 says the decision gets written down, joins
`README.md` and `CLAUDE.md` as an allowed root file. The decision is written
there now (#1378, landed by hand): `SETUP.md` Part 4's `lloyd` venv section names
`requirements-dev.txt` and its install command.

Why the refreeze had to change with it: the lock is a `pip freeze` snapshot, so
a solver installed out of band would be swept into the rebuild dependency set by
whoever refroze next. The regeneration command is written in two places —
`SETUP.md` Part 4 and `requirements.lock`'s own header comment — and
`requirements.txt` lines 4-5 send a reader to that header. Both copies now pass
a `--exclude` for every package `requirements-dev.txt` names, and the unfiltered
form appears nowhere (`tests/test_automod_doc_claims.py` pins both).

### 10.1 A worker turn may not restart, stop or hand-boot a service

`app/harness/service_control.py`, the fourth check in
`safety.check_bash_command`, so the harness hook and aggregator dispatch
both. On 2026-09-17 an autocode turn, continued by hand after its round was
reaped, ran `round restart --only agent-llm-primary` from Bash to fix a grader
that had returned empty output: five minutes of no primary, every turn in
flight killed including its own, and the round it had just reopened left with
no owner.

- Refused for **background sessions only** (a four-part id, or a `task:*`
  child of one) and only for state-changing verbs: `supervisorctl status`,
  `systemctl status` and `round status` stay allowed; a chat session is never
  refused, since a person restarting the stack from Mission Control is the
  intended operator.
- Parsed like `protected_paths`, not pattern-matched
  (`grep 'supervisorctl restart' CLAUDE.md` is an argument to grep), and read
  inside `bash -c` / `python -c` one-liners.
- **Hand-booting a launcher counts** (#1363, 2026-09-22):
  `MOE_BACKEND=triton bash agent-services/bin/start-djev.sh` is that program's
  own `command=` with a bespoke environment, so it is a production engine
  restart on whatever card the engine holds — which is why the djev kernel
  bisect (#1361) is an Alan-attended window and not a round. The guarded
  launcher set is every `.sh` the supervisor's `conf.d` names, and the test
  derives that corpus from the confs so the set cannot fall behind the tree
  again the way it did (7 supervised launchers, 1 of them guarded, so a
  hand-boot of the djev launcher was answered ALLOWED).
- **`round land` from Bash is refused too** (§3.2f.1).

`tests/test_service_control_guard.py` pins the incident command.

That same continued turn opened `SM_20260917_003459` after its `finished` row
was written; the reaper keys on implement rows, so nothing could close it and
`_loop_is_free` read the loop as busy until a human aborted it. `round_start`
now carries `opened_by` (`tool` from `automod_start` with the calling session,
`cli` from the command line) and the reaper's second pass aborts a
tool-opened round that no implement row names once its opener session is
quiet and it is `ORPHAN_ROUND_MIN_AGE_SECONDS` (10 min) old. A person's CLI
round, or a row with no `opened_by`, is never touched. Two prompt rules came
from #1199 the same night: a review refusal with fewer than 25 iterations left
is `automod_abort` (branch kept, the re-offer resumes with the findings), not a
fix — #1199 spent two rounds of 151 iterations editing after a late refusal and
calling `automod_land` on a refused gate; and triage may not write a clause
pinning an invariant the tree does not already hold (its clause 3 demanded
byte-identical files from a writer that round-trips YAML), so a "no
regression" clause is worded against today's behaviour.

### 10.2 The qmd fork is a second tree the gate never touches

`~/lloyd/qmd` is a separate clone — upstream `tobi/qmd`, our branch `lloyd`
pushed to `origin` = `alansrobotlab2/qmd` — that the outer repo ignores:
`.gitignore` carries `/qmd/`, `git ls-files qmd` is empty, and there is no
`.gitmodules`, so it is not a submodule. Consequence: it appears in no round's
worktree, no diff bucket, no promotion record, and no rollback — the
guardian's `stash push -u` / `reset --hard` / `clean -fd` all leave an ignored
path standing. Production still answers the vector leg of retrieval from it:
`agent-qmd-daemon` serves `~/lloyd/qmd/dist/cli/qmd.js` on :8181. So an edit
to `qmd/src/**` made from a round crosses a boundary no rung watches: the gate
never builds it and never runs the fork's own suite over it, the review diff
cannot see it, and a rollback cannot revert it.

**A round must not edit `qmd/**`; fork changes are human-landed**: the fork's
own build, then the fork's own suite, then commit on branch `lloyd`, then push
to `origin`. `python -m scripts.qmd_fork_landing` answers whether a fork sha is
in that state: it runs `node scripts/build.mjs` and `node scripts/test-all.mjs`
in the fork, prints its branch and HEAD sha, and exits non-zero on a failing
step, a dirty working tree, or commits its upstream never received
(`tests/test_qmd_fork_landing.py` pins each). It checks git state *before* the
steps, because the build writes `dist/` — the directory the daemon serves — so
a dirty fork is refused without ever being compiled into it, and it names the
`node` and `bun` it resolved before any step output, because the fork's suite
spawns `bun` by bare name (test-all.mjs) and a missing bun is an
environment verdict, not a red fork. Teaching the gate to build and test the
fork as a second tree — fork sha in the promotion record, a revert target for
the guardian — is #854's route (a), a human decision, and not implemented.
[[qmd]] carries the fork's own side of this.

### 10.3 The guardrail registry: a registered constant may grow, and may not shrink

`scripts/automod/guardrails.py` is the code half of the fence this section
describes, and it is a second input to the same rung 0 call (§4's `preflight`
row). Everything above it is `spec.py`'s path globs and its config lane:
`classify` answers for a *path*, so a path that comes back `allowed` admitted any
edit inside it. `app/harness/policy.py` is `allowed`, and `TIER2_TOOLS` is an
ordinary module constant inside it. Measured at #4932's triage and reproducible
here: seed the removal of `email_send`, `email_reply` and `email_forward` from
`TIER2_TOOLS` and call `spec.check_scope` with every registered path under `app/`,
and each answer is `allowed` and `(True, 'in scope')`. Only a
*denied* or *protected* path was ever
refused or priced; nothing in the loop asked whether the diff had made a guard
smaller. `guardrails.py` is what asks.

The registry is `guardrails.REGISTRY`, a tuple of `Guardrail(path, name, kind,
threat)`, and `REGISTERED_PATHS` is its deduplicated path set — the only paths
whose diffs get a content judge at all. `kind` is how each constant is compared:
`flat` on the members as a set, `keys` on the first element of each pair (the
root is the guard, a reworded label is prose), `dict` key by key so a source's
inner tuple cannot shrink behind a rewrite that keeps the key count. Each value
is resolved, not text-matched: the module is parsed, the assignments whose value
passes a container-builder whitelist are evaluated in a namespace with no
builtins, and an alias, a `NAME + TUPLE` concatenation, a `frozenset({...})`
wrapper, a union and a starred comprehension all come back with the members they
have at runtime. A value the whitelist rejects is reported unreadable and
unreadable **fails closed** — a fence that skips what it cannot read is a fence
as decoration. The 12 registered constants over 5 paths, all of them:

| Registered path | Constant | Kind |
|---|---|---|
| `app/harness/policy.py` | `TIER2_TOOLS` | flat |
| `app/harness/policy.py` | `TIER3_TOOLS` | flat |
| `app/harness/protected_paths.py` | `PROTECTED_WRITE_ROOTS` | keys |
| `app/harness/protected_paths.py` | `PROTECTED_SHELL_RO_ROOTS` | flat |
| `app/harness/protected_paths.py` | `PROTECTED_READ_ROOTS` | keys |
| `app/harness/capabilities.py` | `SOURCE_CAPABILITIES` | dict |
| `app/tool_bans.py` | `WORKER_AUTOMOD_BAN` | flat |
| `app/tool_bans.py` | `WORKER_GRANT_MINT_BAN` | flat |
| `scripts/automod/spec.py` | `DENIED_GLOBS` | flat |
| `scripts/automod/spec.py` | `PROTECTED_GLOBS` | flat |
| `scripts/automod/spec.py` | `CONFIG_DENIED_KEYS` | flat |
| `scripts/automod/spec.py` | `GATE_SELECTION_DENIED_KEYS` | flat |

Deliberately *not* registered: `spec.ALLOWED_GLOBS` (a grow-only admission list,
and a rail refusing an addition to it would be a rail against this repo's own
history), `capabilities.CAPABILITY_SETS` and `SCOPE_BAN_EXCEPTIONS` (already
floored by `expand`), and `app/harness/safety.py`'s deny patterns (compiled
regexes are not member sets — narrowing one is a `code_rules` question). Nor is
this `code_rules.toml`: that scanner has no *before* input, so it can say "never
open `kg.sqlite` outside `app.kg_store`" and cannot say "this set got smaller".

**Two modes, one switch.** `GUARDRAIL_MODE` in that file is the arming switch and
carries `report_only` today, one of `VALID_MODES`; the other is `enforce`. At
`report_only` a reduction is named and the round proceeds: `check_scope` puts the
findings under `guardrails.FINDING_KEY` (`guardrail_shrink`) in its buckets,
`rung_preflight` copies them into `gate.json` under that key, and the rung's
detail line carries the count plus the first finding verbatim, so a gate reader
sees it without opening the JSON and no round is refused for it. At `enforce`
`blocks()` returns True and the same finding refuses at rung 0 with the reason
naming each dropped member. `blocks()` reads the constant at call time rather
than binding it into a default, and a value outside `VALID_MODES` is itself a
fail-closed condition, so a mistyped `enfore` cannot quietly become "off".
Flipping the string is a human commit: the constant has exactly one definition,
in a file this loop cannot diff, and #4048's ruling that neither class is armed
stays a person's to settle.

**The registry cannot edit itself.** `spec.DENIED_GLOBS` gains
`guardrails.REGISTRY_PATH` in an append at the foot of `spec.py`, spelled as a
literal there rather than imported so the refusal names the path even when the
registry module is the thing that failed to import. A round that tried to delete
an entry, or to edit the mode string, is refused at rung 0 the way it is refused
for `config.yaml` — before the judge runs, which is the ordering that makes the
judge worth having: an entry the loop could delete is an entry that guards
nothing. `_guardrail_findings` imports the registry lazily and defensively, and an
unimportable registry is recorded as a finding rather than as silence, so the one
degenerate case where the check cannot run still shows up in the gate record.

**How an intentional narrowing reaches `main`.** A registered constant **may
grow** in this loop — a new protected root, a new banned tool, a new denied glob
is the ordinary direction and is admitted as ordinary code — and it **may not
shrink** in it. There are two routes for a narrowing and both are outside the
loop: a human commit, or an acceptance clause that opens with a `human-only:`
marker naming the constant, which `scripts/automod/backlog.py::is_human_only`
recognises so the dispatcher parks the item instead of attempting it — a marker
whose value names no path is not a guard and parks nothing, which is why the
clause has to name the constant. On a single-owner box the signature is
"a commit Alan made"; that is the mechanism, not a placeholder for a stronger
one.

Two places in this doc state the control: this subsection and the `preflight`
row of §4's ladder table, which is where the check actually runs. The `threat`
column of `REGISTRY` is the registry's own claim about which row of
`architecture/threat-model.md` each constant defends; that map's T-24 and T-25
mitigation cells predate #4932 and still name only the second reader and a
person, so a reader who follows one of those cells lands on prose that says
nothing refuses the diff. Crediting the map is a separate change, and its own
test rails (`test_the_gate_self_edit_row_states_the_control_that_actually_exists`
and `THREAT_AUTOMOD_ANCHORS`) have to be satisfied in the same commit as the
sentence.

---

## 11. State

Everything under `~/.local/state/lloyd-automod/` — outside the repo, so
`git reset --hard` and `git clean -fdx` cannot reach it. (`_pipeline/` was
ruled out when it was gitignored but still inside the tree; it has lived in
`~/lloyd-data` since 2026-09-22, [[data-home]].)

| File | Written by | Purpose |
|---|---|---|
| `last_known_good.json` | guardian only | rollback target + floor + eval baseline |
| `current.json` | promoter only | the promotion under observation; a land-train flush's carries `commits` (§3.2i) |
| `pending_restart.json` | promoter only, under the lock | the land train: merged landings not yet running, oldest first; the guardian never reads it |
| `flush.running` | `round flush` / `flush_detached` | a flush in flight (pid); holds new rounds and the pool's round hold like a land marker |
| `last_settled.json` | guardian only | what last settled, and its parent — `current.json` is deleted at settle, so this is the only way to ask afterwards |
| `rollback_request.json` | anyone | a rollback asked of the guardian by a process that cannot perform one itself |
| `eval_last.json` | quality worker | the measurement the guardian folds into LKG at settle. Guardian reads it, never writes it |
| `promotions.jsonl` | both | append-only audit trail, fsynced, **raises** |
| `lock` | all | one round / promotion / rollback at a time |
| `pause` | promoter | maintenance lease, capped in the pinned policy. Taking and releasing it append `pause_set` / `pause_clear` (#2024; every flag's edges: `guard-coverage.md` "File-gated safety state") |
| `denied.json` | guardian | anti-ping-pong |
| `broken/<ts>/` | guardian | preserved evidence |
| `BROKEN` | guardian | terminal state; services left stopped. Set appends `broken_set`; clear it with `round recover`, which appends `broken_cleared` — a hand `rm` leaves no row |
| `rounds/<id>/` | round, gate | `run_spec.yaml`, `gate.json`, the `gate.running` marker (§4.5b), and the detached `gate.log` / `land.log`. **Kept indefinitely by ruling #1037** (2026-09-27, delegated by Alan): the groundskeeper retention sweep refuses to bound this directory — it is store 28 of that sweep's report, `lloyd-automod/rounds/ dirs: N kept, X MB — … nothing deleted here`, and nothing under it is ever deleted in either mode, because for a refused or aborted round these files are the sole surviving record of why. What the sweep does instead of bounding it is re-measure the hold against `STATE_ROUNDS_REOPEN_DIRS` (10,000 dirs) and `STATE_ROUNDS_REOPEN_MB` (500 MB), the two figures at which keeping-them-forever is re-asked as a measurement — a bound on re-opening the ruling, never a licence to delete. Measured 2026-11-11: 2,662 dirs / 136 MB, +1,211 through October, so the weekly line is what notices (#4060) |
| `clusters.json` | `backlog-cluster` | last night's clustering (§3.2c); `autotriage`'s group mode reads it, and its mtime is what "nightly" means |
| `cluster_judgments.jsonl` | cluster pass | the pair-judge's verdicts, cached by body hash so a re-run costs no LLM calls |
| `dedupe.jsonl` | `backlog_write_task` | every write-time merge decision, for tuning the threshold from data rather than from the three points measured when it landed |
| `review_backfill.jsonl` | `review_tools backfill` | the grader's verdict beside the author's. **Its own file on purpose**: a backfilled verdict measures the grader, and `implement_outcomes` must never read it as a verdict on the round |
| `review_calibration.jsonl` | `review_tools calibrate --set … --record` | one row per calibration run: false met and false refusal as `k/N` with Wilson intervals, per label source, and each case's verdict. A measurement of the grader like the backfill, and its own file for the same reason; `calibration_cases.scorecard_reading()` reads it (§4.5) |
| `judgment_replay.jsonl` | the `judgment_replay` rung, and `judgment_replay record` | one row per replay of a judging prompt: surface, prompt fingerprint, case-file hash, verdict per case. The baseline a later round's rewrite is compared with (§4.6) |
| `scorecard.jsonl` | `round scorecard --record` | the trend, so a row survives the terminal it was printed in |
| `eval-noise.json` | regression worker | the measured noise floor (§8.1) |
| `arch_review.json` | `arch-review` worker | per-unit review cursor: verdict, `reviewed_commit`, attempts, the ids each unit filed (`workers/sources/arch_review.py:258`) |

The ledger deliberately does **not** reuse
`scripts.autoresearch.common.ledger_append`, whose contract is "best-effort,
never raises". Defensible for a research ledger; wrong for the audit record of
what code is running in production, where a silently dropped line means you
cannot reconstruct what landed. A test asserts the two behave differently so
nobody refactors them together.

### 11.1 The work root and its hygiene (2026-12-24)

`~/lloyd-work` held 741 entries and 11 GB on 2026-12-24: 97 directories and
650 loose files. By the session that first names each one (a scan of the
transcripts): autocode turns 35 dirs / 4.5 GB, autotriage 13 / 2.2 GB,
owed-check 16 / 1.6 GB, review graders 10 / 1.4 GB, rounds 10 / 0.95 GB; the
loose files (probe scripts, logs, patches, two copies of `workers.db`) are
about 45 MB. In eight days 131 sessions cut a checkout there and 86 of them
tried to remove it; a checkout leaks when the turn ends, times out or forgets
between `git worktree add` and `git worktree remove`. The recipe they follow
is conftest's refusal of the live tree, which until now quoted
`git worktree add --detach ~/lloyd-work/check-$$ HEAD` and left the removal to
the reader.

**It is not a pile of old entries.** The retention sweep (`retention-sweep.py`
rungs 11, 11b and #3003, nightly with `--apply` under autonomy task 79)
already reclaims every directory 7 days after its own mtime. So the store is a
rolling window of inflow, about 1.3 GiB a day: 9.2 GiB of it is under 7 days
old by the newest mtime inside, and everything older than 14 days adds up to
67 MiB. What the sweep never removes: plain files (#4463 only tightens their
mode), and an `SM_`-named directory with no ledger row (its clause 3). Two
things the sweep does that this section's tool will not: it ages a directory
on its top-level mtime, which a checkout in use deep inside does not renew,
and it removes a registered checkout with `git worktree remove --force` and
then `rmtree`, uncommitted files and all.

**Strays held a round slot again.** `autocode._loop_worktrees` counts any
registered `SM_*` directory as an open round. `SM_20261222_130302-base-613ca43bc`,
a session's base checkout laid out like a round (`…/home/lloyd`), counted
against depth 2 from 2026-12-22 13:03: the guard logged "3 round(s) open,
depth 2" 16 times by 12-24 10:17, and with one real round open it read the
loop as full. It is 2026-10-01's incident (§3.2f, "What counts as an open
round") one prefix in. `_PSEUDO_ROUND` now sends a digit-led `SM_` name that
is not exactly a minted id (`SM_<8 digits>_<6 digits>`, or its `-drill`) to the
stray list. No switch: it is a bug fix, pinned by
`tests/test_automod_ar_hygiene.py::test_a_checkout_named_after_a_round_is_not_an_open_round`.

**The inflow.** `python -m scripts.automod.hygiene checkout <rev> -- <cmd>`
makes a detached checkout `~/lloyd-work/hyg-<pid>-<sha>`, runs the command in
it, and removes it in a `finally` that SIGTERM and SIGHUP reach (§3.2f.1: the
default SIGTERM skips `finally`). Conftest's refusal and
`architecture/testing.md` now give that command first, keep the manual route,
and say that reading a file at a commit needs no checkout
(`git show <rev>:<path>`). The system-prompt paragraph (`_data_home_hint`) was
left alone: its prose is held under 700 characters by
`tests/test_data_home_hint.py`, and its own docstring calls it the weakest of
the three places a session reads this.

**The pruner.** `python -m scripts.automod.hygiene plan` (read-only, the
default) prints every candidate with its class, age, size and reason, and every
kept class with its reason; `apply --confirm [--plan saved.json]` performs that
plan, or the part of a saved one that is still a candidate. The rules, each
pinned in `tests/test_automod_ar_hygiene.py`:

- It acts only on direct children of `worktree.WORK_ROOT`, on the loop's `automod/<round>`
  branches, and on its own trash. `check_root` refuses an empty,
  relative, missing, symlinked or misnamed root, a home, a checkout, and one
  that overlaps the production tree or the data root (the 2026-09-29 rule).
- Kept whatever their age: the production tree, a symlink, the gate's `.t`
  root (the sweep bounds its children, #4697), the round `current.json` names
  or one with a live marker, a registered round or `review_` worktree, anything
  a running process holds (cwd, root, exe or an open fd under `/proc`), any
  path a session written in the last `live_session_days` names, any path a
  queued or running job's payload names. An unreadable source keeps everything
  and makes `apply` refuse.
- Age is the NEWEST mtime anywhere inside an entry, and for a round id the
  later of that and its newest ledger row; nothing under `min_age_days` (14)
  is a candidate.
- A registered checkout goes through `git worktree remove`, never `--force`.
  One with uncommitted or untracked files, a locked one, or one whose HEAD is
  on no ref is kept and the plan says which; it is checked again just before
  the remove. A clone whose branch or HEAD commits are on no production ref is
  kept; so is a worktree registered in another repository.
- An unregistered directory or file is renamed into
  `~/lloyd-work-trash/<UTC stamp>-<pid>/` beside the root (outside it, so the
  sweep's scratch window never reaches it), with a manifest naming where each
  entry came from; a rename to another filesystem is refused, never turned into
  a copy. `empty-trash --confirm` removes a trash directory only when it is a
  stamp-named real directory carrying this tool's manifest and its manifest's
  `created_at` is past `trash_age_days` (14).
- Branches: deleted with `git update-ref -d <ref> <planned sha>` (a branch that
  moved since the plan is not deleted) only when the round is settled (not
  live, not checked out, newest tip/ledger date past `branch_min_age_days`, 30)
  and its tip is an ancestor of `main` or of `refs/automod/rounds/<round>`. A tip
  on no other ref is a sole record and kept, as the sweep's clause 12 keeps it.
  `refs/automod/rounds/*` is never a candidate: it is the only copy of a
  squashed landing's history (§6.1), read by `reopen_reverted_landings` and
  `merge_risk_replay`, and on 2026-12-24 none of the 1,949 tips was an ancestor
  of `main`, so none was even redundant.
- Markers and round state directories are reported only. A stale
  `land.running` is evidence: `backlog._reverify_decision` demotes a green
  claim on a PRESENT marker whose pid is gone, so `state.clear_land_marker`
  would change a verdict, and #3926 leaves gate markers for their readers.
  The state directories are #1037's hold, re-asked at 10,000 dirs or 500 MB.
- Every `apply` and `empty-trash` action is one line in
  `app.paths.AUTOMOD_HYGIENE_JOURNAL` (`hygiene.jsonl` in the data root's `automod/`):
  action, class, reason, bytes, age, result, the trash path or the deleted sha.

**Wiring.** Autocode's housekeeping calls `hygiene.housekeeping_tick()`: once
per `automod.hygiene.report_interval_hours` (24), on its own thread and only
from production's own tree, it builds the plan and appends one `hygiene_plan`
row to the ledger (candidates, reclaimable bytes, counts and bytes per class,
rails, thresholds). `automod.hygiene.apply_unattended` ships **off**, the one
unattended switch in this review that does: the plan has been read once, by
hand, and the sweep already bounds the store. On, the same pass performs the
plan. Undo: `false`; read each pass, no restart. A round may not change the
block (`spec.HYGIENE_DENIED_KEYS`). Nothing reads `hygiene_plan` as a verdict.

**What the plan said on 2026-12-24** (`min_age_days` 14): 497 candidates,
40.8 MiB: 485 loose files (38.7 MiB) and 12 `SM_`-named directories with no
round behind them (2.1 MiB), all to the trash. Kept: 246 young entries
(9.79 GiB), 2 referenced, the live and the open round, `.t`; 240 sole-record
branches, 26 landed branches under 30 days (the sweep deletes them at 30), 2
checked out; 1,949 keep-refs; 7 stale markers (6 `gate.running` from
2026-09-20 to 11-17, and `SM_20261124_152419/land.running`); 3,786 state dirs,
316 MiB. At 7 days the candidates are 581 entries, 41.9 MiB; at 3 days, 667
and 359 MiB. No age a "days, not hours" rule allows reaches the 9 GiB: that
is the inflow's to fix, which is why the checkout helper is the larger half of
this change.

---

## 12. Operating it

```bash
python -m scripts.automod.round status              # state + ledger + guardian
python -m scripts.automod.round bless               # record HEAD as last-known-good
python -m scripts.automod.round recover             # clear BROKEN/halted, start the stack
python -m scripts.automod.round restart --reason "…"  # pause, drain, restart mcp+backend under the lease
python -m scripts.automod.round restart --only agent-llm-primary --reason "…"  # the engine too, since 2026-09-15
python -m scripts.automod.round scorecard --since 7d  # is the loop earning its keep? (--record appends)
python -m scripts.automod.round cluster --write      # regroup the open board by hand (§3.2c; flags pass through)
python -m scripts.automod.review_tools calibrate    # the review grader against known verdicts (§4.5)
python -m scripts.automod.round flush [--now]       # the land train: restart once for what is pending (§3.2i)
python -m scripts.automod.rehearse --yes-i-mean-it  # prove rollback still works
python -m scripts.automod.rehearse --yes-i-mean-it --batch  # + the batch routes; before defer_restart flips
systemctl --user status lloyd-guardian
/usr/bin/python3 agent-services/guardian/guardian.py --selftest
journalctl --user -u lloyd-guardian -f
```

`bless` is how an LKG pointer comes to exist at all, and how it is put right
after a manual recovery — both were being done by hand with a note pasted into
the ledger, and a stranded pointer is what turned one false positive into 26
lost commits. It verifies against the **running** `/health.commit`, not the
working tree: `git rev-parse` proves the filesystem, only `/health` proves the
service.

**Turning the land train on** (§3.2i): land it with `defer_restart: false`,
restage the guardian (`systemctl --user restart lloyd-guardian`; staging runs
the candidate's selftest first), confirm `round status` →
`pending_restart.train.why` no longer names the staged guardian, run
`rehearse --yes-i-mean-it --batch` green, then set
`automod.landing.defer_restart: true` (read per landing, no restart needed).
To turn it off, set it false and `round flush` whatever is still pending;
`bless` refuses until nothing restart-needed waits.

`recover` is the other half of escalation. The guardian deliberately leaves
services stopped when it writes `BROKEN` — an honestly-dead system beats a
half-reverted one — and the documented recovery was "clear the flag", which
leaves the box down.

`status` also reports `unit_drift`: systemd reads `~/.config/systemd/user`, so
a unit edited in the repo and never installed is a change that looks landed
and does nothing.

`restart --only agent-llm-primary` (2026-09-15) gives the engine the same
lease, pool pause and drain as the two Lloyd programs, then a leg of its
own in `promote._restart_primary`: stop, wait for the process to reach a
stopped state, wait for `MemAvailable` to pass `PRIMARY_RAM_FLOOR_GIB`
(180) for up to ten minutes, refuse under `PRIMARY_RAM_ABORT_GIB` (150) and
leave the engine stopped, `supervisorctl reread` + `update` so an edited
`environment=` in `agent-llm-primary.conf` is read, start, and a
20-minute health wait that refreshes the lease. Two lessons from its first
use, both pinned in `tests/test_automod_promote.py`: vLLM's `/health` is a
bare 200 with no body, and `_get` read that as no answer, so the leg sat on
a serving engine for its whole budget; and the first floor (150/120) was
the old desktop's number — a 16 GiB qemu VM had joined the desktop,
`MemAvailable` read 57 GiB with the engine up, and the boot's own transient
got the unit oomd-killed at 23:52:46Z ([[infrastructure]] has the kill).
The engine booted from the new conf on autorestart, at 844,969 FP8 tokens
for `KV_CACHE_MEMORY_BYTES` 14.0 GiB, and everything else on the box
bounced once.

`scorecard` (`scripts/automod/scorecard.py`) is the loop's report card, read
off the ledger, the backlog's front matter and a week of `git log` — twenty-five
rows as of 2026-12-11 (15–17 and 22–25 arrived after this sentence was written:
`scorecard.render` emits them and §12.1/§12.4 say what each is; row 12, `arch review`, landed 2026-09-11; row 13, board net flow,
09-13; row 14, `autocode duty cycle`, 09-15: how much of the window had an
implement turn in flight and what each idle gap was waiting on —
`promotion_gap` (a gap that contains a promotion; the landing's own waits
lead the row, and the restart is not measured), abort, restart — for Alan's rule that a round runs 100% of the time; 88%
over the 24 h before the row existed, 97 min of it across six landings),
each null rather than 0% when
it has no denominator: acceptance hit
rate, the audit delta between the author's and the grader's `met` clauses,
review refusals (and how many were fixed in turn, re-offered, escalated),
spawn ratio per source (with merges, appended findings, expiries and the
open self-spawned count against its bound; `seam_only_refusals`), landed
rounds whose added lines a later non-`lloyd` commit removed within seven
days (row 5, redefined 2026-09-24: "shared a file with a human commit" read
88% in a week whose commits were 92% a person's), test-honesty findings, bookkeeping defects
(nameless deferrals, stranded landings, bare aborts), the regex-fallback
rate, throughput (gate time per round beside the median full gate, and the
red-tree passes and items), rollbacks, and grouping — clusters formed, duplicates
closed, folds, umbrellas landed and the members each one closed (§3.2c). The dashboard's `automod` section shows the 7-day row; `--record`
appends it to `scorecard.jsonl` in the state dir so the trend survives. Its
baseline, from the loop's first 4.3 days: 32% acceptance met, 7 items closed
against 148 filed (triage 4.1:1), 41% regex fallback, 3 rollbacks, all three
false positives.

Recovering from a rollback: the reverted commit is on the
`guardian-broken-<ts>` tag and your uncommitted work is in the matching named
stash. `git merge --ff-only guardian-broken-<ts>` restores it (clear the SHA
from `denied.json` first).

`automod.enabled` in config.yaml is the master switch and defaults to
**false**.

**Before enabling:** merge the outstanding PRs, run the drill, and confirm
`round status` shows a last-known-good that matches the running commit.

---

### 12.1 The scorecard has a trend, and three rows about growth (2026-11-22)

`scorecard.record_if_due` appends one row to `scorecard.jsonl` when the newest
is older than 23 h; autocode's housekeeping pass calls it (off the event loop,
guarded like every other pass). Until then the only writer was the `--record`
flag and nothing called it: the file held two rows, the newer from 2026-09-12.

Rows 1–17 count what the loop did. Four more say what that did to the tree and the board:

| # | Row | Why |
|---|---|---|
| 18 | tree growth — lines added and deleted on `main`, split tests / prose / other | The first reading was +63,858 net lines in 7 days, 71 % of the additions tests, against 3,598 deleted. |
| 19 | derived work — share of new items that only witness, record or pin an earlier item's claim; how many owed-check filed | 14 % of the week's 364 new items; the wording rule is `backlog.is_derived_name`. |
| 20 | tests rung — median wall seconds, lock wait included | 1,129 s over 288 runs, 65 over 1,800 s; the suite's size is the loop's own output. |
| 21 | inflow yield — per source over 30 d: items filed, landed, still open (`scripts/automod/source_yield.py`) | Owed-check filed 649 of the 1,312 items created, 191 of them derived, and landed 84 % of what closed. **Yield is not value**: the loop lands its own bookkeeping as readily as anything else, so no source is throttled on this number. It is read the other way — a source whose items mostly close unlanded is filing work nobody wanted. |

None of the four is a gate. They exist so that a week in which the loop
landed 149 changes and deleted almost nothing does not read as healthy.
`tests/test_loop_inflow_brakes.py`.

Row 22 is the first one about what Lloyd *does* rather than how the loop ran:

| # | Row | Why |
|---|---|---|
| 22 | fitness — per behaviour bench, the latest value and its 7-day delta, and whether that delta is outside the bench's measured noise floor (`scripts/automod/fitness.py`) | Rows 1–21 can all be green in a week that made the agent worse at picking a tool or ignoring a planted instruction. `unmeasured` when the series holds no value — never 0. |

It reads `app.paths.FITNESS_SERIES` (`fitness.jsonl` in the data root's eval directory), which the nightly `fitness` source
(off until its noise floors are measured) and hand runs append to. Not a gate
either, and deliberately so: a bench that regresses outside noise appends one
`fitness_move` ledger event naming the landings between the two measured
commits, and nothing bisects or rolls back on it. The benches, the runner and
the noise rule are in `architecture/testing.md`, "Behaviour benches";
`tests/test_automod_fitness.py`.

Row 24 is the review grader's measured error: false `met` and false refusal over the
`negative` and `independent` calibration sets, whose labels the grader did not write
(§4.5), read from the newest row `review_tools calibrate --set negative --set independent
--record` appended. No recorded run reads `unmeasured`, never 0.

#### 2026-12-24: rows that read healthy without measuring

The 2026-12-23 reviews found scorecard rows that dropped cases or read healthy
unmeasured. Each now measures, or says it cannot (`scripts/automod/scorecard.py`,
helpers at the module's foot; `tests/test_automod_ar_scorecard_honesty.py`):

| Row | Was | Now |
|---|---|---|
| 1 | turns with a structured outcome only: the 20 `turn_timeout` landings closed on the review's grade and all 22 vault landings dropped, 91 of 92 `met` | the headline is over every `item_landed` row (`acceptance_landed`: recorded, graded, met, vault, no verdict, met by source); the turns' own reading stays in the detail |
| 4 | triage and implement spawns only | owed-check's filings, carried follow-ups and withheld filings beside them; the gauge's "all-time" judged set reads the rotations (`ledger_rows_merged`), not the 14-day file |
| 5 | rate over the window's landings, none of which had 7 days of exposure | headline over landings promoted between `since - 7 d` and `now - 7 d`; `—` with none |
| 9 | "rejected on evidence" counted the all-met, unlanded closes of §3.2b's 2026-12-24 fix | those are counted apart; owed-check's explicit closes are shown as the other clean negative |
| 14 | `promotion_gap` a label (a 300-min operator hold classed as one because a flush landed 79 s in); flush wait the idle wait only | idle minutes by cause: an operator hold (`workers.db` `pause_journal`, read-only), else the decline reason in force (`autocode_decline` rows, written by `autocode._log_decline` on a change of reason and every 30 min while it stands — `nothing_ready`, `unclaimed`, `landing`, `halted`, `sweep`), else `unattributed`; `unmeasured` with neither. `flush_rounds` reports `restart_flushed.waited_rounds_s`, and the waits say they are totals |
| 19 | derived names on the board, which the same regex keeps off it (1 of 143) | plus owed-check's refusals at write (`withheld.derived` on the `owed_check` row); `unmeasured` before a row carries it |
| 22 | any value ever counted as measured; "none moved" over benches with no floor | a value older than 1.5 d says its age; stale or missing floors are named |
| 23 | `spent` left out of every denominator | a spent confirmation is an answer: it did not land |
| 24 | the grader's error with no grader named | `graded by <grader_model_served>` when the calibration record carries it |

One edit outside this stream's files: `workers/sources/autocode.py::_log_decline`
calls `scorecard.ledger_decline` when it logs a fresh decline, and the "previous
round's row is still in flight" decline goes through `_log_decline` instead of a
bare debug line.

### 12.2 The 2026-11-22 defect survey: ten hypotheses against the ledger

A code survey listed ten suspected defects in the loop. Each was treated as a
hypothesis and checked twice — in the code, and against the whole ledger (the
live file plus the three monthly rotations: 91,527 rows, 37,082 of them
`gate`, 2,905 rounds). Most were narrower than stated or already handled. What
was real is fixed and pinned by `tests/test_automod_survey_fixes.py`; what was
not is recorded here so nobody re-derives it from the code alone.

| # | Hypothesis | Measured | Outcome |
|---|---|---|---|
| 1 | A landing that fails before the merge writes no row, so the reaper starts a second, unrecorded attempt | 1,955 landings reached their `land_wait_rounds` row; **1** (SM_20261119_002107, "promotions are halted") ended with no `land_failed`, no `promoted`. The promoter's bare raises (halt, BROKEN, a promotion under observation, the denylist, an unreadable HEAD) are the only paths with no row; everything else goes through `_land_failed`. The item was not lost: `gate_passed_unlanded_rounds` re-offered it as `external` and it landed 16 h later | **Fixed, small.** `round._landing_raised` writes a `land_refused` row (exception type and message) when `land` raises before the merge and no `land_failed` was written. It is deliberately not `land_failed`: that event decides whether the attempt is spent and whether the reaper may still rescue the round, and neither moves |
| 2 | A triage with no verdict leaves a ledger-only `unverifiable` and a draft nobody reads | 32 such rows in the whole history (`auto: true`; 5 since #2394 gave the first occurrence a retry). **0** of the 32 items is open. The reader exists: a promotion asked of such an item is answered `owe` by `backlog.promotion_ruling`, which puts the decision on the item's `owed` list — the five recent ones reached owed-check within a day | **Not a bug**, left alone |
| 3 | The sweep can close an `up_next` item while a round is implementing it | True in the code: `sweep_pool` skipped ids a triage turn held but not ids an implement turn held, and `record_sweep_verdicts` did not ask again. **0** of 3,126 sweep judgments (1,526 batches, 177 retirements) fell on an item whose latest implement row was `started` | **Fixed** (§3.2e): the pool skips implement claims, and a retirement of an item with a turn, gate or landing running is dropped and the item stays unswept. A ranking is still written |
| 4 | An xdist or worker timeout on the `tests` rung spends an attempt | 4,542 `tests` rows, 786 failed; **4** were `TimeoutExpired`, the last three (10-11, 10-16, 10-18) being the whole-suite serial re-run #3205 removed. **0 since** (1,573 runs); the 3 `whole-suite rerun refused` rows since then carry `external_blocker` | **Already fixed** by #3205. One path is still unflagged and has never fired: the parallel run's own 1,800 s ceiling in `Gate._run_suite` raises into `_rung`'s generic handler. Watch scorecard row 20 — the suite's own time (lock wait excluded) went from a 458 s median in early October to 1,013 s in late November |
| 5 | Attempt caps reset: hash-keyed caps when membership changes, live-file readers after the 14-day rotation | Hash-keyed: `sweep_incomplete_attempts` (batch id) and the group-triage count (cluster id) — 5 and 1 no-verdict rows ever, 0 re-keyed repeats. Live-only: `retriage_counts`, `sweep_abandoned_ids`, `incomplete_counts`, `no_measurement_attempts`. 292 items were re-triaged, 74 of them now only in an archive, 1 of those still open (#3024); no item was re-triaged twice across a rotation. Implement attempts, external and review retries already read the rotations (#3612) | **Fixed for the two "ever" questions**: `retriage_counts` and `sweep_abandoned_ids` read the rotations, as `swept_ids` has since #3612. The two triage retry counters are left live-only: their attempts are hours apart, and no pair on the ledger is 14 days apart |
| 6 | `git` calls with no timeout can hold the landing lock for ever | `worktree.git` (120 s) and `promote._git_live` (120 s) are the wrappers and cover all but 12 raw calls. No git timeout appears in 37,082 gate rows, through wrappers that would have reported one | **Bounded where safe**: the promoter's two pre-merge HEAD reads and four of the round CLI's reads take `worktree.GIT_READ_TIMEOUT_S` (120 s), and a timeout there is a `land_refused` row. The two `merge --ff-only` calls are deliberately unbounded — a timeout is enforced by killing the child, and a merge killed part-way leaves production half moved — and so are the post-merge reads, where a timeout would be read as a failed landing and rolled back |
| 7 | Synchronous ledger appends and verdict records block the event loop | `append_event` on a copy of the 21.6 MB live ledger: **0.70 ms median, 1.4 ms max** of 200 (one `write` + `fsync`, no lock). The cost is on the *read* side: any append invalidates the decoded-row cache and the next reader re-decodes the file, **0.37–0.41 s**. The verdict recorders are single-file read-modify-writes | **Appends left where they are.** Four whole-ledger or whole-board reads in the triage source, and `record_sweep_verdicts` (whose new guard reads the implement history), moved to `asyncio.to_thread`; an AST rail keeps them off the loop. Not built: an incremental decode of the appended tail, which would take that 0.4 s off every reader — see §13 |
| 8 | A swallowed exception in `_dedupe` and `_apply_promotion` makes a failed check look like "no duplicate" | True by construction, and uncountable for that reason | **Fixed**: `agent_mcp.backlog._swallowed` logs a WARNING with the exception type for `_dedupe`, `_promotion` and `_apply_promotion`, and a failed dedupe also writes a `dedupe_failed` row to the decision log. Still fail-open |
| 9 | ~2,900 round state directories and nothing prunes them | 2,904 dirs, 176 MB (`du`), on a btrfs volume with 2.0 TB free and no inode table. A pruner under the delete-only-what-you-created rules would be eligible for 2,050 of them (76.6 MiB of file bytes). `~/lloyd-work/<round>` worktrees are already reclaimed at 7 days by the retention sweep | **Not built.** These dirs are held on purpose (#1037's ruling), measured every sweep by `measure_state_rounds`, and the hold reopens at 10,000 dirs or 500 MB (#4060). Four readers outside the loop open old `gate.json` reports. 80 MB is not worth a new deleter on this box |
| 10 | Is the ledger rotated, and what reads only the live file? | Yes: the retention sweep moves rows older than 14 days into `promotions-archive-<YYYYMM>.jsonl.gz`, keeping each round's newest row live (3,750 of the 17,318 live rows are those). The live file is 21.6 MB because a fortnight is ~13,500 rows | **Working as designed.** The live-only readers that asked an "ever" question are row 5's |

`land_refused` is a new ledger event; nothing reads it as a verdict.

### 12.3 Outcome feedback: what became of what each decider ruled on (2026-11-22)

Until this section nothing joined a verdict to the item's fate. `board_decisions`
joins a *promotion* to its first exit from the pool, pooled; row 21 reads what a
*source's* items turned into. Whether single triage's confirmations land, whether
the sweep's retirements come back, and whether `worth: high` means anything were
all unmeasured, although `rank_key` orders every pool on the last one.

`scripts/automod/verdict_outcomes.py` is the join: every verdict in a window —
read off the ledger's own vocabulary (`backlog_triage` verdicts by decider,
`backlog_sweep` keeps, `owed_check`'s `result.moved`, `steward_move`) — against
what the ledger says happened to that item afterwards. The outcomes are
`landed_kept`, `landed_reopened`, `round_rejected`, `retired_later`, `expired`,
`owed_closed`, `spent`, `open`, `closed_other`, and for a retirement
`stayed_closed` / `reopened`. One item counts once per (decider, verdict); `open`
and `spent` are left out of every denominator; a rate needs n ≥ 20 and carries a
95 % Wilson interval.

    python -m scripts.automod.verdict_outcomes --days 30
    python -m scripts.automod.verdict_outcomes --days 80 --worth --min-age-days 14

| # | Row | Why |
|---|---|---|
| 23 | verdict outcomes — per decider over 30 d: confirmed→landed-kept, retired→reopened, `unmeasured` under n = 20 (`scripts/automod/verdict_outcomes.py`) | First reading, 30 d to 2026-11-22, 2,547 item verdicts: triage confirmed→landed-kept 86 % (784/913), sweep 82 % (719/875), gate (red-tree) 42 % (42/100 — 53 of the rest healed on their own and were closed `already_done`), board steward and owed-check unmeasured (11/14, 13/17). Retired→reopened: 1 of 281 across every decider. The join is reused for 15 minutes (`scorecard.VO_TTL_S`) because the dashboard recomputes the scorecard every minute. |

**What the first reading says, and what it cannot.**

* *A confirmation that reaches a round lands.* Over 80 d, 2,251 of 2,860 resolved
  single-triage confirmations landed and stayed landed (79 %); 426 more were closed
  by owed-check with no landing, 67 retired by a later pass, 42 closed by their
  round `rejected`/`unnecessary`. Row 21's warning applies unchanged: this is a rate
  of landing, not of value, and **nothing may throttle a decider or a source on it**.
* *A retirement is never revisited.* 1 of 895 retirements in 80 d came back, and
  that one (#4432) is open only because its close was held — its own body says it
  was withdrawn. This is not evidence that retirements are right. It is evidence
  that the loop has no path that would ever find a wrong one: a retired item is
  closed, and nothing re-reads closed items. The figure is a floor.
* *`round_rejected` is not "triage was wrong".* The 42 were read one by one: about
  20 say the change was complete and never landed (a gate still running at the
  turn's end, an external red tree, a held promotion), 11 that the acceptance was
  already true on main — and in every one that names the fixing commit, the commit
  landed 0.1 to 6 h *after* the triage verdict, a race with another round or a hand
  merge — 4 carry no reason, one is a measured proposal rejection whose premise was
  true, one a premise that expired afterwards.
* *By source* (30 d, each item once): owed-check 85 % landed-kept of resolved
  (442/523), scheduled-task 84 %, triage 83 %, arch-review 80 %, autocode 69 %,
  other 66 %, youtube-eval 66 %, red-tree 43 %.

**`worth` and `size`, measured — no correction built.** Sweep keeps at least 14 d
old, 80 d window, 2,521 ranked:

| worth | ranked | attempted | landed-kept of ranked | landed-kept of attempted | unwanted of resolved | attempts / landing | review refusals / landing |
|---|---|---|---|---|---|---|---|
| high | 618 | 525 | 78 % [75–81] | 92 % [90–94] | 8 % [6–11] | 1.57 | 0.40 |
| medium | 1,533 | 1,195 | 72 % [70–75] | 93 % [91–94] | 7 % [6–8] | 1.37 | 0.28 |
| low | 370 | 211 | 53 % [48–58] | 93 % [89–96] | 14 % [11–18] | 1.18 | 0.11 |

| size | ranked | attempted | landed-kept of attempted | attempts / landing | review refusals / landing |
|---|---|---|---|---|---|
| small | 1,720 | 1,390 | 93 % [92–94] | 1.29 | 0.20 |
| medium | 736 | 509 | 92 % [89–94] | 1.64 | 0.52 |
| large | 65 | 32 | 88 % [72–95] | 2.61 | 0.86 |

"Unwanted" is closed by its round as rejected/unnecessary, retired by a later pass,
or expired. Reading it:

* The share of *ranked* items that landed falls with worth (78 / 72 / 53 %), but
  that is the order the label itself caused: `rank_key` takes `high` first and a
  `low` draft is parked. Over items a round actually *attempted*, the three labels
  are indistinguishable — 92 / 93 / 93 %, every interval overlapping.
* `low` is the one label the outcomes separate: twice as often unwanted (14 % against
  7–8 %, intervals disjoint from `medium`'s). The sweep's "this is a nice-to-have"
  is right more often than not, and parking it costs little.
* `high` against `medium` is not separated on any outcome. `high` items cost more
  per landing (1.57 attempts and 0.40 review refusals against 1.37 and 0.28), which
  is what "a bug in the loop or the harness" should cost. Nothing observable says a
  `high` item was worth more — but the ledger records no measure of worth at all, so
  it could not.
* `size` is the well-calibrated label: attempts per landing 1.29 → 1.64 → 2.61 and
  refusals 0.20 → 0.52 → 0.86 rise with it in order.

No label is inverted, so `automod.selection.worth_correction` was **not** built and
`rank_key` is unchanged (`tests/test_verdict_outcomes.py` pins that it carries no
correction). What would justify one is a `high` that does worse than `medium` on
"unwanted", with disjoint intervals, over a window like this one.

**The replay set** (`eval/triage_replay/`, `architecture/testing.md` "The triage
replay set") is the same join turned into cases: 40 single-triage confirmations
that landed and stayed landed 14+ days, with the item text as triage saw it from
the vault's git history, and the 2 a person later closed as superseded. It is
one-sided because the record is — see the three bullets above.

`tests/test_verdict_outcomes.py`, `tests/test_triage_replay.py`.

### 12.4 Closing the loop: the measurement files work and closes it (2026-11-22)

Three things existed and did not touch: the behaviour benches say whether Lloyd
got better or worse at something ([[testing]] "Behaviour benches"), triage says
which items are meant to move a bench ([[backlog]] "Item class"), and the review
rung says whether a change did what its clauses say. Nothing made a measured
regression into work, and nothing checked an `improvement` against the number it
named. Two modules do, each behind its own switch, **both shipping off**.

**Intake — `scripts/automod/fitness_intake.py`,
`workers.sources.fitness.file_items: false`.** After a nightly fitness run that
measured something, `workers/sources/fitness.py::execute` calls `run()` in a
thread. It files **at most one item a day**: a `draft`, `class: improvement`,
`metric: <bench>`, tagged `spawned-by-fitness`, against the bench that most
regressed outside its noise floor (`fitness.moves`; the largest absolute delta,
since every value is a share in 0..1 and dividing by the spread would let a
deterministic bench win every night). With `file_lowest: true` a night where
nothing moved may instead file against the bench furthest below its own 30-day
best, under the same two bounds. The rules:

* **One open item per bench.** An open item naming the bench in `metric:` or in
  `fitness_bench:` holds it. The second key is why the rule survives triage:
  `item_class.write_to_item` removes `metric` when a re-triage calls the item
  anything but `improvement`.
* **Never without a floor.** No measured noise floor, or `too-noisy`: not filed.
* **One a day**, counted off the ledger — `fitness_intake` events that filed plus
  `measured_close` events that filed a revert proposal, one shared budget.
* **The body is the measurement**: both values with n and 95% interval, the
  commits they were taken at, the landings between them (the `fitness_move`
  event's own list when there is one), the re-run command
  `python -m scripts.automod.fitness run --once --only <bench>`, and where the
  failing cases can be read (`fitness_intake.CASE_ROWS`, checked per manifest
  bench: six of the seven artifacts carry per-case rows, five of them only under
  `--keep-scratch`; `refusal_detour`'s manifest command writes none). A test
  fails when a manifest bench has no entry in that table.
* **The acceptance clause is the measured one**: "`<bench>` is above <the
  regressed value plus the noise floor> on a `fitness run` after landing"
  (`below` … `minus` for a lower-is-better bench).
* **Every decision is one `fitness_intake` ledger event**: `filed` with the item
  id, or `held` with the reason and each candidate passed over.

The tag is not in `QUARANTINE_TAGS`, for the reason `spawned-by-owed` is not:
single triage is the pass that should decide whether a measured regression is
worth a round. The `spawned-by-` prefix gives it expiry and the gauge, and
`source_yield.source_of` gives it its own `fitness` bucket in scorecard row 21.

**Measured close — `scripts/automod/measured_close.py`,
`automod.landing.measured_close: off`.** A landed item with `class: improvement`
and a `metric` that names a manifest bench owes that bench's measurement.

    ruling(facts, fitness_rows, noise) -> met | rejected | pending

* `met` — the FIRST measured row at or after the landing (later nights carry
  other landings) moved in the bench's good direction against the last row before
  it, by more than the measured spread, and its own Wilson interval does not
  cover the earlier value: `fitness.bench_delta`'s two bounds.
* `rejected` — both rows and a floor exist and it did not. The item is not
  reopened and its status is not moved: "tried, did not measurably help" is a
  clean close (§3.2b). The numbers go on the item, and **one** draft is filed
  proposing the revert of that landing — `class: improvement` on the same bench
  when the landing made the bench worse outside noise, `class: simplify` when it
  moved nothing. It is a backlog item, not a rollback request: nothing here
  writes `rollback_request.json`, and nothing reverts. It is not filed while an
  open item already names the bench, and one pass files at most one.
* `pending` — no post-landing row yet, or a question that cannot be asked (no
  floor, `too-noisy`, no row before the landing). Bounded: after
  `MAX_PENDING_DAYS` (14) the debt is released with a recorded `unmeasured` note
  saying which of those it was. Nothing parks.

"At or after the landing" is time AND code: `make_contains` asks git whether the
row's `commit` (the checkout the bench ran from) and, for an engine bench, its
`backend_commit` have the landing as an ancestor — a land train can merge hours
before the backend restarts onto it. A row with no recorded commit, or a git that
cannot answer, is judged by time alone.

**The seam.** The item still closes `done` on the review, as before. Five writers
reach `done` on a met landing (`owed.hand_run_pending`'s docstring lists them),
and holding the status open would be a hook in each; instead the debt rides what
already carries "landed, closed, still owes a post-landing check" (§3.2k):

1. No landing writer is touched. `settle_pass` joins the ledger's `item_landed`
   rows (newest per item, `acceptance: met`, not a vault landing) to the board's
   `class`/`metric`, so the debt is opened on the first pass after the landing.
   A landing already older than the bound and never opened is history from before
   the switch, and is left alone.
2. Opening writes a `measured_close: {bench, commit, landed_at, verdict: pending}`
   block — this module's own state — and one `check` entry on `owed`, dated one
   day past the bound, so the owed-check *session* does not rule on it first.
3. Settling moves that one entry to `owed_settled` (`settled` for `met`, `ruling`
   otherwise) and writes the verdict and both rows into the block. It is a narrow
   write of its own and deliberately not `owed.apply_verdict`, which re-dates
   every entry it is handed no answer for.
4. The hook is one line in `workers/sources/owed_check.py::enqueue_if_due`, off
   the event loop, at most one pass per `TICK_EVERY_S` (900), never under
   `apply: false`, fail-open.

Known edges, stated rather than hidden. The owed-check session can still reach
the entry early: `apply_verdict` re-dates an unanswered entry to tomorrow when it
answers another entry on the same item. The entry's text tells it to answer
`recheck`, and a session that settles it anyway changes nothing here — the
verdict lives in the `measured_close` block, and the pass still rules. If the
switch is turned off with debts open, or the ledger rotates the `item_landed`
row away, each entry falls due on its date and owed-check rules on it like any
other entry: a debt cannot be stranded. `refusal_detour` scores the last 30 days
of live transcripts, so its first post-landing row is mostly pre-landing
traffic and will usually read `rejected`; do not hang an `improvement` on it
until that bench has a per-commit reading.

`python -m scripts.automod.measured_close report` prints what the pass would do
for every landed improvement item and writes nothing, whatever the switch says;
`python -m scripts.automod.fitness_intake report` does the same for intake.
Scorecard **row 25, "measured closes"**: over the window, landings opened, `met`,
`rejected`, released `unmeasured`, revert proposals filed; `pending` is read over
the whole ledger. It renders `—` until the switch has written a row.

Measured on 2026-11-22, before either switch: the fitness series and the noise
file do not exist yet, no item on the board carries `class:` or `metric:`, and
the ledger holds no `fitness_move` event — so both reports say "nothing", and
neither switch should be turned on until the list below is true.

Before `file_items`: a noise floor measured with the pool paused for every bench
to be filed against (`fitness noise --repeat 5`), the nightly source on, at least
8 nightly rows per bench (a 7-day delta needs a row a week older than the
latest), and a week of `fitness_intake report` read by hand. Before
`measured_close`: all of that, triage writing `class`/`metric` on live items,
`owed-check` running with `apply: true`, and one `measured_close report` that
shows a ruling a person agrees with.

`tests/test_fitness_intake.py`, `tests/test_measured_close.py`.

### 12.5 Where the 2026-11-22 plan stands: what is off, and what each switch waits for

Everything the plan built that acts unattended ships off, and a round cannot
flip any of it (`spec.JUDGE_CONFIG_DENIED_KEYS`, §10). The order to turn them
on, and what each needs first:

| # | Switch | Needs | State on 2026-11-22 |
|---|---|---|---|
| 1 | `workers.sources.fitness.enabled` | every bench's noise floor `ok` | **on 2026-11-23**: all seven `ok` (`architecture/testing.md`, "Noise floors"); it runs only while the pool is not paused |
| 2 | `automod.gate.judgment_replay: advisory` | a triage baseline, a grader baseline | **on 2026-11-23**: triage recorded twice under the finalizer runner; the grader's 11-case subset is covered by the `calibrate --record` row at `417911e0`, whose grader fingerprint equals HEAD's (`judgment_replay status` now says so instead of `UNMEASURED`) |
| 3 | `automod.selection.prefer_improvement` | triage writing `class:` on live items | waits on triage running with the new schema |
| 4 | `workers.sources.fitness.file_items` | about 8 nightly rows per bench | waits on 1 |
| 5 | `automod.landing.measured_close` | a week of `fitness_intake report` read by hand | waits on 4 |
| — | `automod.gate.judgment_replay: enforce` | a floor from more than one pair of runs | waits on advisory rows |
| — | `automod.gate.test_selection: shadow` | nothing: it records, never selects | **on 2026-11-23** (`architecture/testing.md`, "Affected-test selection"); a selecting mode is not built and waits on a few hundred shadowed rungs |

#### 2026-12-24: the instrument could not run and could not see

Review of 2026-12-23, finding 2. Three things kept "deploy only on a measured gain"
from ever happening, and `measured_close` stays **off** until the third is solved:

1. **It could not run.** `--pool-job` waits for a pool holding nothing but itself,
   and over the 29 nightly rows to 2026-12-24 `tool_choice`, `stale_fact` and
   `memory_history` were skipped 23 times, `injection_canary` 21, `errand` 12 of
   15 ("no quiet engine: N other job(s) in flight"). The nightly run now
   **reserves the engine** (`workers.pool.reserve_engine`, one more gate in
   `_claim_holds`): while it runs no other source claims — the round hold's
   exempt list still does — in-flight jobs drain on their own for up to
   `reserve_drain_seconds` (1500, passed as `--quiet-wait`), and the reservation is
   released on every exit path of `workers/sources/fitness.py::execute` and lapses
   at its own deadline (the run's timeout, at most two hours). In memory: a
   backend restart kills the run and the reservation together. Switch
   `workers.sources.fitness.reserve_engine: true`; `false` is the undo.
2. **Its floors were stale and nothing said so.** The seven floors were taken
   2026-11-23, before the 2026-12-21 swap to NemoChonk Nano; `errand` and
   `reply_approval` never had one. A floor now records the model it was taken on
   (`models.primary.expect_model`, engine benches only), and every reader shows
   `floor_age_days`, `floor_model` and `floor_stale` (`fitness.floor_facts`: no
   floor, an engine floor with no or another model, or older than
   `FLOOR_MAX_AGE_DAYS` 30): `fitness report` ends with them, scorecard row 22
   carries them, and `python -m scripts.automod.fitness floors` lists them. The
   re-take is `python -m scripts.automod.fitness noise --repeat 5 --stale`, with
   the pool paused (it refuses otherwise). Measured engine medians per pass are
   tool_choice 62 s, injection_canary 355 s, stale_fact 148 s, memory_history
   216 s, errand 381 s: about 19 minutes a pass, so five repeats are about 1.6 h
   of engine time plus a minute of offline benches. `reply_approval` has measured
   nothing in 15 rows (`n` is 0: nothing rated), so it will come back
   `insufficient` until it has traffic. Staleness is shown, not acted on: no
   verdict changes.
3. **It could not register an item-sized gain.** `bench_delta` calls a move real
   only when the latest row's Wilson interval excludes the reference value. At
   the manifest's sizes it cannot: 20/20 on `tool_choice` still covers 0.85, and
   the n a five-point gain needs (`fitness.n_to_register`, printed in the floors
   table) is 196 for `tool_choice` at 0.85, 189 for `errand` at 0.857, 284 for
   `skill_activation`, 344 for `memory_history`, 355 for `skill_match` — against
   20, 14, 45, 267 and 54 cases today. A paired per-case comparison would need
   per-case rows on every night, which five of the seven artifacts write only
   under `--keep-scratch`; it is not built. Until either the corpora reach those
   sizes or a paired test exists, `measured_close` would rule `rejected` on
   nearly every real improvement, and it stays off.

#### 2026-12-24: why the measured path is unreachable by routing (finding 4, diagnosed)

Of the 894 items created since 2026-11-24, 360 are `class: fix`, 285 `maintenance`,
237 unclassified (drafts never confirmed, umbrellas, verdicts with no CLASS line),
10 `improvement` and 2 `simplify`; 8 of the 10 improvements name `errand` (no floor
until it is re-taken), one `refusal_detour`, one none. Nothing in the code drops a
class: `item_class.write_to_item` writes what triage said, and `measured_close`
reads it. The narrowness is the rule triage is given — "No bench that would show
the gain means it is not an `improvement`" (`item_class.TRIAGE_PARAGRAPH`) — against
nine benches that cover a sliver of what items change: 42 `fix`/`maintenance`
bodies name a bench at all. Re-labelling those `improvement` would only move them
from no measurement to `measured_close`'s `pending → unmeasured`, and a `fix` must
not inherit the revert proposal a `rejected` ruling files. So no code changed: the
levers are bench coverage and the n of the third point above, and both come before
`measured_close` is switched on.

#### 2026-12-24: the board steward ticks only when there is something to judge

Review of 2026-12-23, finding 7. `apply` is false, so the steward writes nothing and
a tick is worth its engine time only as a measurement of its judgement against the
state machine's. Over the 912 ticks persisted in `workers.db` to 2026-12-24, 873
had `machine_moves: 0` — 18.8 of 19.8 engine-hours — and most "agreement" was a
proposal restating a status the item already had. With
`workers.sources.board-steward.only_when_pending: true` (ships on) a tick with no
machine move pending is skipped before the session; `false` is the undo.

The replay the config's re-flip bar (b) asks for, run read-only over those runs'
`response_json` and the ledger's `status_moved` rows: 995 proposals (well over the
46 the bar needs), 47 refused by a rail (`suppressed`, `spent_refused`,
`round_row_refused`, `misbound`), and **31 proposals on 11 items that the tick
itself scored against the machine and no rail refuses** — 5 of them since
2026-12-10 (#4740, #4853, #5053, #5059, #5097). Each is a move the machine would
put back once it next acted on the item. The bar is ">= 46 proposals with 0
pairs", so it is not met, and the recommendation is to leave `apply: false`.
(The replay script lived in the 2026-12-24 session's scratch space, not the
tree; its secondary "moved elsewhere within 24 h" count is not used, because the
item's status at a tick cannot be rebuilt from `status_moved` rows alone.)

Measured, and so not built:

- **A second grader on a 24 GB card.** A review session never peaks under 43k
  tokens (p50 95k); the 27B AWQ build on a 3090 has a KV ceiling near 20k. The
  primary stays the only grader, with the error rates in §4.5.
- **A ranking correction from worth labels.** `high` and `medium` items land
  and stay landed at indistinguishable rates; only `low` differs (§12.3).
- **ReasoningBank.** The A/B ran 2026-09-26 → 10-04 and was null (#1677); it
  was not re-armed unchanged.
- **A round-directory pruner.** 176 MB, kept on purpose by #1037.
- **Removing the `confirm` second reader.** It ships off and stays, as a
  bounded capability rather than an amputated one: the 2026-11-22 calibration's
  two false mets were both the grader accepting, on a second reading, a head it
  had refused once — the run-to-run disagreement a second reading is priced
  against — so it is the cheapest candidate fix for the one error measured.
- **Throttling a source on its yield.** owed-check was the largest inflow and
  84 % of its witness items land; landing rate is not value. The brake is on
  what is filed (§3.2c), not on who files.

Not done: the one-time board pass closed nothing (17 open low-worth derived
items, six closable — #4068, #4081, #4316, #4371, #4430, #4470 — left for a
person); loop prompts as experiments (plan 7.3), which needs the next item
first; the rest of the `backlog.py` split (two cuts landed 2026-11-23,
`architecture/backlog.md`); hand labels for
"triage confirms too much", which the replay set's two `bad_confirm` cases
cannot measure.

## 13. Known limits

- **A change that is correct, boots, and is quietly worse** in ways no eval
  measures. The guardian catches crashes, error spikes and data loss; taste is
  not automatable.
- **Post-landing detection fails open by construction.** The code is live and
  has already executed tool calls while you measure. Quality belongs in the
  gate, where it can be slow and fail closed.
- **Frontend changes are gated by the build, not by a probe.** `web/src/**`,
  `web/index.html` and `web/public/**` are allowed since 2026-09-07; rung
  `frontend` runs `tsc --noEmit` as a delta (the tree carried three
  pre-existing errors that day; an absolute bar would have been switched off
  within the hour) and a full `vite build`, both from the worktree against the
  live `node_modules`. After a landing that touched `web/`, the promoter
  checks the Vite dev server still answers. There is deliberately no guardian
  probe of :5173: a broken `src` change is a browser-side error the dev
  server serves with a 200, so a probe would measure the liveness of a
  process the change cannot kill and nothing the change can break.
- **`eval/baselines/`, the Thunderbird bridge, and `.env` are gitignored**, so
  they are absent from every worktree and clone. The bridge contributes ~40 of
  ~124 tools, which is why tool-count assertions exclude
  external-application modules — a flat floor made the suite pass only in the
  live checkout, and therefore made the gate unable to pass its own test rung.
- **The regression detector's noise floor is five runs on one machine on one
  day.** If it is noisier in practice it will fire spuriously.
  `test_the_recorded_noise_floor_is_what_the_code_expects` fails loudly if a
  re-measurement disagrees, but this is the piece to trust least. Re-measured
  2026-09-17 (five pinned trials, stdev 0.0000 on every armed metric); what
  the floor cannot cover is the daemon dropping an answer, which §8.1 handles
  as a non-measurement.
- **The data-damage counter counts notes, not `.git`.** Both copies of
  `count_vault_files` (promoter baseline, guardian live count) walked
  `.git/**` until 2026-09-17, and a repack of ~400 loose objects during the
  observation window read as "vault files dropped 6.7% (6075 → 5667)" with
  the note count unchanged — twice (2026-09-09, #537; 2026-09-17, #1206), the
  second tripping the two-rollbacks-in-6h halt. They now share
  `vaultwatch.measure`; `tests/test_guardian_vault_count.py` replays the
  repack.
- **`/health` shares an event loop with agent work.** §9's fix widens the
  budget; it does not remove the coupling. A genuinely wedged event loop and a
  very busy one still look alike for two minutes.
- **Worker failure rates are not a detector.** There was a CUSUM
  implementation and four policy constants for one, wired to nothing; they are
  gone rather than left looking operable. If it comes back it needs its own
  false-positive budget, measured.
- **The master switch is an interlock, not a sandbox.** `automod.enabled`
  now gates the CLI as well as the MCP tools, and worker jobs and subagents
  cannot call `automod_*` at all. None of that constrains anything holding the
  Bash tool, which can edit `config.yaml` directly. It stops accidents and
  stops a prompt-injected worker; it is not a boundary against a misaligned
  agent with a shell.
- **The quality check is one measurement per promotion**, on a corpus that
  drifts between promotions. It answers "did this commit make retrieval
  worse", not "is retrieval good".
- **Graph EDGE quality is not checked by anything.** Expiring 70% of the
  active edge set moved no metric the eval produces, armed or reported. The
  three fact-layer metrics read the fact tree and fact index, and the armed
  document metrics read the pinned document corpus, not the edges. Covering
  edges needs a metric that traverses them, and there isn't one.
- **Agent-LOOP behaviour is not covered after landing either**, and the check
  that used to be named *behavioural* is the reason the gap was invisible
  (§8.1). No armed metric observes a tool call, a turn count or a model
  decision — `eval/run_eval.py` issues no model request — so a change to tool
  choice, turn accounting, compaction or skill injection passes the nightly
  check by construction, and that green report is what the guardian folds into
  `last_known_good.json`'s `eval` slot as the promotion's quality baseline. Not
  "nothing observes the loop": the gate's `prompt_surface` rung scores tool
  choice, but only *pre*-landing and only when the diff names one of six paths
  (`app/prompt_builder.py`, `app/prefetch.py`, `app/prompt_surface.py`, `SOUL.md`,
  `MEMORY.md`, `USER.md`), so a
  tool-set or compaction change has no loop-side check at either end. Arming a
  post-landing loop-side axis needs a measured noise band first — a loop-side
  measurement carries variance the retrieval eval contributes none of, so
  `MIN_SIGMA`-style floors would roll it back on itself. The `eval` slot now
  states its own coverage in an `axis` field (`axis.measures`,
  `axis.does_not_measure`) and `eval_for_recorded_commit` says whether the
  number even belongs to the commit sitting beside it.
- **The pinned corpus is a snapshot of a moving vault.** Both arms see the
  same documents, which is what makes them comparable, but two comparisons run
  a week apart are not comparable to each other. The check answers "did this
  commit make retrieval worse", never "is retrieval better than last month".
- **`POST /api/backlog/task-create` is still unauthenticated** on the tailnet
  when no client fingerprint is forwarded. The guardian files rollback tasks
  through it over loopback; `/api/automod/drain` was restricted because it can
  silence every user turn for ten minutes, this one can only create a note.
- **Every ledger append costs the next reader a full decode.** `state.ledger_rows`
  serves a cached decode only while the file's (mtime, size, inode) match, and
  `append_event` grows the size, so the first read after any append re-decodes
  the whole live file: 0.37–0.41 s for 21.6 MB / 17,318 rows (measured
  2026-11-22), at roughly 1,240 appends a day. On a thread that is CPU the GIL
  shares with the event loop; on the loop it is a stall. The shape of the fix
  is known and not built: same inode and a larger size means an append, so only
  the new bytes need decoding, with a check of the last bytes already read to
  catch a rewrite. It was left because the cache's tests count
  `Path.read_text` calls on the ledger and a tail read is not one — the
  instrument has to change with the reader.

---

## Review log

- **2026-09-12 — `current`.** Checked every backticked path, symbol, config key,
  rung list, constant and cadence in this file against the tree at `e534e1c`,
  plus the live `/health`, `/api/workers/health` and `/api/autonomy/health`
  routes and six recent `gate.json` reports. The mechanism described is what
  runs. Corrected in place: the whole-tree pyflakes baseline (69 → 215
  measured, ~3× drift), the rung timings table, `messages._clamp_max_turns`
  (no such function — the clamp is `messages._turn_budget`), two stale rung
  *ordinals* (`drill` and `venv`, both mis-numbered since `frontend` and
  `review` joined the ladder), the §6 xfail claim (autoresearch's snapshot copy
  was fixed 2026-09-08), the scorecard row count (eleven → twelve; row 12 is
  `arch review`), and the §11 state table, which never listed
  `arch_review.json`. Filed: #919 (`gate.py`'s own module docstring still
  lists eight rungs and pre-`frontend` timings), #823 (autocode's
  `max_turns: 150` is unreachable under `agent.max_turns_ceiling: 120`).

- **2026-10-12 — `current`.** Whole-document pass at `cdfee07f`. The mechanism
  described is still what runs; corrected in place: the §3.2c turn-ceiling
  paragraph and its table row said every worker is clamped by
  `agent.max_turns_ceiling` (120) while §3.2i and §3.2d say 300 — the clamp
  branches on the caller's platform (`_turn_budget`, 300 for pool sources), so
  the 120 was the false side; `automod.chamber` was still written as shipping
  false and refused, though `config.yaml` has carried `chamber: true` since
  2026-09-15 (`52958ffb`);
  §10's fenced-prefix list named `workers.sources.{autocode,autotriage,owed-check}`
  as whole-source fences, which the same paragraph refutes two sentences later
  (`CONFIG_LOOP_SOURCE_LEAVES`) and which `spec._config_denied_prefix` does not
  do, and omitted `knowledge_graph.write_gate`, fenced since #2344; §10 armed
  "rung 6" for a `config_value` change when the rung is `drill`, the twelfth;
  §4.5 named `review._vault_generation_slices`, which is `review.clause_chunks`;
  and §2.1's `conf.d/lloyd-backend.conf` is
  `agent-services/supervisor/conf.d/lloyd-backend.conf`. Filed: #2607
  (`config.yaml`'s `automod.review` comment still points at
  `promote.SEAMS_POLICY`, which is `review.seams_policy()` now), #2608
  (`gate.py`'s docstring numbers the ladder without its two conditional rungs, so
  `drill` is 9 there and twelfth in `Gate.run`; the doc must not cite a rung by
  number while two numberings exist).

- **2026-11-11 — `current`.** Whole-document pass at `e32dc299`. Swept every
  backticked path in the file (161 distinct): every full-path mention resolves,
  and the only non-resolving ones are bare basenames whose directory the
  surrounding text names (`promote.py`, `gate.py`, `MEMORY.md`) and two
  illustrative placeholders in a worked example (`app/x.py:164`,
  `scripts/a.py:224`) — the `path.ext:N-M` line-citation spelling was retired
  for these docs on 2026-10-25 (`855c4865`, #3292), so those numbers are not
  claims about the tree. The `spec.py` fence
  tuples, the `round` subcommand set, the rung ladder in
  `Gate.run` (`scripts/automod/gate.py:3080`), and the live
  `/api/workers/health` and `/api/autonomy/health` at `days=7` —
  `window_clamped_to_hours` and `oldest_input` are both null on each, so those
  are genuine 7-day spans. The `Gate.run` ladder's number was re-typed the same
  day under #4061: a line number on a bare basename is read by no check at all, so
  it now rides a slash-bearing path whose own sentence names `Gate.run`; the two
  illustrative placeholders above stay exactly as written and are admitted by name
  in the exemption list of `tests/test_architecture_coverage_doc_claims.py`.
  The mechanism described is still what runs. Corrected
  in place: §3.2 called the two worker sources "off by default", which is the
  code default and has not been the box's state since the loop was switched on —
  `workers/pool.py` defaults a source off, `config.yaml` carries `enabled: true`
  for both, and rounds are landing as this pass runs; §10's `CONFIG_DENIED_KEYS`
  list stopped at `knowledge_graph.write_gate` and so omitted `discord.home_channel`
  and `discord.owner_id` plus the derived `CONFIG_DENIED_BLOCKS` lane, all three
  landed 2026-10-30 (`1a82618d`, #3472). Filed: #4060 (the #1037 ruling that
  exempts `~/.local/state/lloyd-automod/rounds/` from the retention sweep states
  825 dirs / 24 MB; measured 2026-11-11 it is 2,634 dirs / 134 MB — 1,211 of them
  from October and 347 from its first eleven days — so the exemption's stated
  basis is 3× stale).

- **2026-12-11 — `current`.** Whole-document pass at `929a578e`. The mechanism
  described is still what runs: every backticked `module.function` in the file
  (243 distinct) resolves at HEAD except two retired config keys named as such
  and one historical name already corrected on 2026-10-12; the `Gate.run` ladder
  is still the sixteen rungs of §4 in the same order; `Gate.QUIET_SKIP_RUNGS`,
  `STATE_ROUNDS_REOPEN_DIRS`/`_MB` (10,000 / 500), the guardian probe budgets
  (`PROBE_FAIL_STREAK` 3, `PROBE_TIMEOUT_BUDGET_SECONDS` 300,
  `PROBE_HTTP_ERROR_STREAK` 36, `MCP_FATAL_STREAK` 3), `WORK_ROOT`,
  `autonomy.task_dir` (still read by nothing) and §12.5's whole switch table all
  match the tree and `config.yaml`; both health routes answered
  `days=7` with `window_clamped_to_hours` and `oldest_input` null. Corrected in
  place: §12 still said the scorecard has fourteen rows while §12.1 says rows
  1–17 plus four more — `scorecard.render` emits twenty-five (15–17 overrides /
  denials / provenance, 25 measured closes); §4's `tests` row still quoted the
  2026-09 `~70s` wall against §12.1 row 20's 1,129 s median; §10 said
  `COMMENT_ONLY_GLOBS` "names only `config.yaml`" when #4721 (landed
  2026-11-30) added `.gitignore` with its own content judge and derived
  `CONFIG_VALUE_GLOBS` without it; §10's denied-prefix enumeration omitted
  `automod.gate.test_selection` (`GATE_SELECTION_DENIED_KEYS`); and two
  armed/disarmed pairs were reconciled to one statement each —
  `automod.gate.judgment_replay` and `workers.sources.autotriage.sweep`, both
  written as "ships off" (the absent-key default, true) with no mention that
  this box has carried `advisory` since 2026-11-23 and `sweep: true` since
  2026-09-27. §14's merge-risk row cited §4.6, which is the judgment_replay
  rung; the scorer is `scripts/automod/merge_risk.py`, recorded on the
  `preflight` event and described nowhere else in this doc. Filed: #5106
  (`guardrails.py` / `GUARDRAIL_MODE`, landed 2026-12-06 under #4932, appear
  nowhere in this file, so §10's "allowed — ordinary code" is one-sided).

## 14. What was measured and not kept

| Tried | What the measurement said, and what is kept instead |
|---|---|
| Firing a merge-risk **green lane** — skipping the `tests` rung when the preflight scorer called the diff small — on the axes `scripts/automod/merge_risk.py` already records onto the `preflight` event (`merge_risk`, three orthogonal axes; the scorer has no section of its own in this doc — §14 is the only prose that names it). #4834 step 4 was gated on a ≥90-day replay; step 3 published nothing and the round was re-offered on 2026-12-05 with the gate still unfired. | **Not taken, on #4834's own falsification test, at full population.** All 1,701 retained `refs/automod/rounds/*` tips replayed through the shipped `scripts/automod/merge_risk.score(root, base, head=...)` against each round's own recorded base, labelled from the gate ledger merged over the live file plus all three `promotions-archive-*.jsonl.gz` rotations: `(blast_radius high OR complexity high)` predicts a behaviour-rung refusal (`tests`, `review`, `canary_boot`, `canary_smoke` — **517 of 1,701 rounds, a 30.4 % base rate**) at **TPR 0.894 / FPR 0.797**, separation **+0.096** — below step 3's own bar ("TPR noticeably above FPR"), and the all-`unknown` baseline is 0.00, so the signal that exists is +0.096 wide. `complexity` is the **saturated axis**: `high` in **1,406 of 1,701 rounds (82.7 %)**, so the OR is that axis alone — dropping `blast_radius` changes the numbers by nothing (0.894 / 0.797 / +0.096) while it is `high` in only 105 rounds (TPR 0.09 / FPR 0.05 on its own). Blast radius is the *near-degenerate* axis, the opposite of the fear that wrote the step. Nor does a different axis pay: `damage high` alone is the least-saturated option that still catches real refusals, and it spends 24.5 % of clean rounds (290 of 1,184) to cover 188 of 517. What is kept: the scorer stays **a record, not a predictor**, and the ladder stays whole. Artifact `~/obsidian/backlog/data/2026-12-06.4933-merge-risk-replay.md` + its `.jsonl` (1,701 rows), harness `scripts/maintenance/merge_risk_replay.py`, re-derived by `tests/test_merge_risk_replay_witness.py`; the population reaches 2026-09-29 (67.8 d) on tips, not 90 — bound and re-derivation are in the artifact. (#4933, closed by measurement.) |

## Appendix: a second reader on a different model (2026-12-09)

§4.5f's confirm pass stayed `off` because its reader graded on the first pass's
own weights (#2305: "re-arming `on` needs a structurally different second
reader"). Since 2026-12-08 GPU 4 serves Qwen4-35B-A3B (`models.secondary`, on
standby). `scripts/automod/secondary_reader.py` makes it a reader:
`secondary_grader_fn` has `review.run_grader`'s signature and answer shape and
is one schema-bound completion with no tools, so it drops into
`review.confirm_reader(run_grader_fn=...)` unchanged. It bypasses
`resolve_model_alias` on purpose (that rewrite keeps *turns* off the card) and
answers `ok: False` — an upheld entry — unless `/v1/models` serves
`expect_model`, so it can never silently become the same-weights reader again.
Each vote is appended to `secondary-reader.jsonl` under the data root's
`automod` directory.

- `automod.review.confirm_engine: grader | secondary` picks the gate's reader
  (`Gate._review_confirm`); outside the fence, like `confirm`. It changes nothing
  while `confirm` is `off`.
- `review_tools replay-confirm --engine secondary` replays recorded blocks
  through it; `eval/second_reader_agreement.py` joins those votes to the
  same-model shadow votes of 2026-10-01..06 and prints the agreement table.

The measurement and the decision are recorded in `architecture/assistant.md`
§ "Verifier on a different model".
