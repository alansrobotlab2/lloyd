---
segment: architecture
tags: [architecture, lloyd, tools, safety]
type: reference
status: implemented
date: 2026-12-15
---

# Editing safeguards: what stands between a turn and the tree

`~/lloyd` is production and a saved file is a deploy. The self-modification
loop has a worktree, a gate and a rollback ([[automod]]); an ordinary turn
that edits three files has the layers below. The first five live inside the
lloyd-mcp aggregator and switch under `harness:` in `config.yaml`; the last
three are backend-side and have no switch at all. Read the Switch column
before assuming a layer can be turned off — or that it is installed.

This is the editing layers, not the whole guard inventory: the outbound
content gate, the credential-read deny, the deterministic turn guards, the
bench/eval tool sandbox and the dispatch-time desktop refusal also stand
between a turn and a tool call, and the union — with the command that proves
each exclusion — is [[guard-coverage]] and the derived
`app/harness/guard_arm_matrix.py`.

| Layer | Module | Switch | What it prevents |
|---|---|---|---|
| Read-before-edit and stale-file gates | `agent_mcp/builtin_fs.py` (`_read_records`, `_gate_check`) | `harness.edit_gates.enabled` — the switch covers the clobber rules only; the protected-path deny-set `_gate_check` also runs refuses outside it | the edit that **succeeds** over another writer's change and silently reverts it; and, outside any switch, a write whose target is on the deny-set |
| Diagnostics on the edit | `agent_mcp/_edit_diagnostics.py` | `harness.edit_diagnostics.python` | learning about a broken edit minutes later at the gate; reports only *introduced* pyflakes findings |
| Blast radius on the edit | same, via `agent_mcp/code_graph.py` | `harness.edit_diagnostics.blast_radius` | changing an interface without seeing its callers in other files |
| TypeScript diagnostics, later | `agent_mcp/_tsc_runner.py` | `harness.edit_diagnostics.typescript` | a `.tsx` edit that breaks the build; whole-project tsc is ~5 s, so it rides the drain queue |
| The per-turn change ledger | `agent_mcp/_change_ledger.py` (+ `agent_mcp/_bash_change_ledger.py` for Bash) | `harness.change_ledger.enabled`; Bash writes also `harness.change_ledger.bash` | an edit — or a `sed -i`/redirect/`tee`/`cp`/`mv` from foreground Bash — with no record and no undo; `GET /changes`, `POST /changes/revert` |
| The effect ledger | `agent_mcp/_tool_effects.py` | `harness.effect_ledger.enabled` | a requeued worker item re-landing every side effect its first attempt made |
| Destructive-Bash patterns | `app/harness/safety.py` | — no config read at all, so no kill switch | `rm -rf` and friends — on *every* Bash call, because the aggregator's dispatch check runs the same function for every session whatever hooks its caller installed; one label set is still hook-only (below) |
| The grant gate (#534) | `app/harness/policy.py`, `agent_mcp/builtin_grants.py` | armed per session platform | an unattended turn minting its own authority |
| Automod ban on worker turns | `app/tool_bans.WORKER_AUTOMOD_BAN` (re-exported from `workers/sources/_common.py`) | — | a worker driving the self-modification loop |

## The rules that are easy to get wrong

- **The Read's stat is taken before the file is opened**, so a write landing
  in between makes the later Edit refuse as stale — the safe direction.
- **`Write` over an existing file needs a Read too**; creating a new file
  needs nothing. A successful writer *refreshes* the record, so consecutive
  Edits to one file need one Read between them — `sed -i` from Bash does not,
  and the next Edit is refused until the file is re-Read. Intended.
- **Diagnostics are a delta, never absolute**, position-insensitive for
  pyflakes and a multiset for tsc — one shared normaliser,
  `app/lint_findings.py`, so the model is never told about a finding the gate
  will not mind. The tolerated count depends entirely on scope: `app/` alone
  is 30 and every tracked `.py` is 261 (measured 2026-11-14 with
  `python -m pyflakes $(git ls-files '*.py') | wc -l`; pyflakes exits 1 on a
  finding, so read the count off stdout). The "~69" `config.yaml` used to
  carry named neither scope and is gone: as of #4131 (2026-11-15) no code
  comment, config line or test header quotes a count at all, so this pair is
  the only one the tree carries and `tests/test_lint_findings.py` refuses a
  new bare one. A post-image syntax error is
  always reported; a pre-image-only syntax error reports nothing.
- **A foreground Bash command gets the pyflakes delta too** (#695,
  `agent_mcp/_bash_edit_diagnostics.py`). A command carrying a write marker
  (`sed -i`, `patch`/`git apply`, a redirect, `.write_text(`, a formatter)
  has the `.py` files it names — inside a git work tree, outside `_pipeline/`
  and `sessions/` — read before the shell starts; afterwards each file whose
  bytes changed is handed to the same `python_block`. The byte comparison,
  not the extraction, decides what is reported, so a file the command only
  read produces nothing. Background and sandboxed Bash get no block, and the
  blast radius and the tsc rail still see Edit/Write only — the change ledger
  no longer does: since #5035 (2026-12-09) a *foreground* Bash write is
  pre-imaged there too, which the table above and the first-writer bullet
  below both say and this bullet used to contradict.
- **The blast radius reports the module-level symbols the edit touched**
  (`_edit_diagnostics._touched_symbols`, both images, Python only, and a
  created file has no pre-edit callers so it reports nothing) against the
  graph of the tree *before* the edit, drops anything over `FANOUT_CEILING`
  (20) call sites, and runs in a thread the edit abandons after
  `RAIL_BUDGET_S` (90 ms).
  Its switch has had its own line in `config.yaml` since #2141 (2026-10-04),
  `blast_radius: true` beside `python` and `typescript`; an absent key still
  means the default, which is on. Changing the line is a `config.yaml` value
  change, which a round may land since 2026-10-05 (`harness.*` is outside the
  fence).
- **The change ledger's first writer per realpath per turn wins**, so a turn
  that edits a file ten times reverts to where it came in. Revert refuses a
  file whose sha moved since. A subagent's writes land on the parent's turn.
  Two write paths record: `builtin_fs`'s `Write`/`Edit`, and `vault_write`
  (`agent_mcp/vault.py` since 2026-09-20), whose `_ledger_scope` delegates to
  `builtin_fs._ledger_scope` so both honour one switch and one first-writer
  rule. The sentence long read as "`vault_write` is `IDEMPOTENT` and so kept out
  of the effect ledger, so this is its only undo" was false twice over, and the
  correction is worth its wrongness: since #5220 a scoped `mode: "append"` IS
  effect-ledgered, so a re-run of one is answered from that row instead of needing
  an undo; and for a call with no `turn_id` this ledger records nothing either,
  because `_ledger_scope` needs `current_turn_id` — a turn-less in-process writer
  has no undo on either surface, which is the gap that actually bites.
  A third records since #5035 (2026-12-09): a
  foreground Bash command's write targets — `sed -i`, `perl -i`, `>`/`>>`, `tee`,
  the destination of `cp`/`mv`/`install` — are pre-imaged before the shell starts
  and recorded (`op: bash`, or `create`) when their bytes changed, so revert puts
  them back (`agent_mcp/_bash_change_ledger.py`; below, "Bash writes").
  `turn_id` is what switches the whole thing on, so until 2026-09-10 every
  background run left no pre-images and no undo — the gap that made an
  autonomy task both the prime suspect in the vault wipe and impossible to
  clear. Both background paths mint one now (`app/autonomy.py`,
  `workers/sources/_common.py`); a bare `run_query` caller still has none.
  A failed autonomy run's record names the scope and the count read from that
  turn's index, and `autonomy.revert_run_writes(session_id, run_id)` is the
  in-process undo that takes those two ids; the failure path never calls it, so
  a dead run's partial writes stay on disk until someone decides otherwise.
- **The effect ledger writes `unknown` before dispatch** and settles after;
  a second identical call in scope replays, an `unknown` one is refused.
  Idempotent tools are not ledgered — `Write`, `vault_write`'s overwrite, every
  delete and setter, because a replay there could only ever be staler than
  the real call. That ground is a claim about the SHAPE of the call, not about
  its name: since #4453 (2026-11-26) `vault_write` also has `mode: "append"`,
  which adds bytes rather than setting them, so a replay is not stale, it is the
  section twice. So `annotations.side_effecting(name, tool_input)` takes the
  arguments and escalates the modes named in `annotations.NON_IDEMPOTENT_ARGS`
  (#5220) — a scoped append is booked under the item's scope and a requeued
  item's second attempt is replayed, where an overwrite keeps the exemption. Two
  lanes are outside that, and both on purpose: `_APPENDS_BY_CALL`, keyed
  `(session, call_id)`, still answers the transport retry
  `MCPPool._retry_safe` re-sends, which reuses the call id and so is the same
  call rather than the same effect; and a caller that runs the handler
  in-process never reaches `claim` at all — its only live call site is
  `agent_mcp/main.py::call_tool` — so an in-process appender such as
  `app/watches.py::write_note_section` still needs a dedup key of its own rather
  than a classification.
  `Edit` is excluded for the opposite reason: probed A→B,
  B→A, A→B in one scope, the third call was answered from the ledger and the
  file stayed at **A** — a silent non-edit delivered by the guard meant to
  stop duplicates. It is `REPEAT_EXPECTED` instead, where its own
  `old_string` match is the idempotency check the model can see. The scope is
  `item:<source>:<id>`, carried across the loopback POST in the payload and
  honoured only for a non-user platform. A chat turn is handed
  `turn:<session>:<turn>` instead (#767): recorded and counted, never
  replayed or refused, and left out of the suppression counter.
  `_tool_effects.shadow_repeats()` reads the within-turn and across-turn
  repeat counts the replay-vs-re-fire decision (Alan's) is waiting on.
- **The grant gate is not vault protection.** A call answering tier 1 returns
  before the store is even opened, so `Edit`, `Write`, `backlog_write_task` and
  `vault_write` all pass. `Bash` is no longer on that list: since #740
  (2026-09-24) the callback tiers a Bash call by its command *shape* against
  `safety.py`'s durable-external table — the same number `check_grants`
  computes, through `effective_tier` — so a `git push` or a service restart
  from an unattended scope is tier 2 and comes back with the grant to mint.
  `autonomy_write_task` is tier 2 for the shape that re-arms another task and 1
  for appending its own run record (#724). What it gates is the
  durable-external surface — email, calendar, contacts, tasks, scheduler state.
- **`safety.py` is a PreToolUse hook, and the hook is not the whole gate.**
  One builder arms it — `app/routers/turn_options.py::build_turn_options`, for
  all four kinds (stream, ambient, flush, voice) — plus `builtin_task.py` for
  a `Task` child. P13.4-6 (2026-09-24) replaced the three hand-built chat sites
  with that one builder and deleted `POST /api/message`, and #1136 armed the
  floor on a spoken turn, so **voice has it now**, along with the content gate
  the same installer arms. What the hook still misses is the two *direct*
  paths — `autonomy.run_task` and `_worker_run_options` (which
  `run_prompt_on_primary` builds on), each of which makes its own registry
  without it — and the bare `HookRegistry` `attach_observer_for_turn` creates
  when it finds none. That survives only because `agent_mcp/main.py::call_tool`
  runs the same `check_bash_command` with `at_dispatch=True` on every Bash
  dispatch "whatever hooks the caller installed", so `rm -rf` is refused on
  those turns as well. The one asymmetry left is `_HOOK_ONLY_LABELS` — the
  labels the dispatch pass skips and the hook keeps, today only `sudo` — so a
  label added to that set silently stops being enforced on exactly those
  paths (#4129). `builtin_bash.py` deliberately does not self-check, and says
  so in its docstring, which names this file and that dispatch check as the
  gate. Voice is still the shape #534 closed for the *grant* gate, one layer
  down and open: `build_turn_options` arms the gate for every kind but `voice`,
  on the stated reasoning that a spoken turn is always a person's, while
  handing it the chat's tool surface.
- **A gate that raises denies** (review 2026-09-24, D5). `safety.py`, the
  outbound content gate and the grant gate register with
  `add_pre_tool_use(..., fail_closed=True)`: if the callback raises, the call
  is denied with `gate <name> raised <Type>: <msg>`, and that deny beats a
  deliver held from earlier in the walk. Before this every raise was a pass,
  so an import failure inside `_safety_pretool_cb` let every Bash through.
  Observers and the skill deliverer stay fail-open. Every raise, either kind,
  writes one `harness.hook_raised` event (`hook`, `tool`, `error`,
  `fail_closed`, `tool_use_id`). The aggregator's own dispatch check is
  unaffected.

- **A `Task` child inherits its parent's authority, not a fresh one** (review
  2026-09-24, D4). The child's registry is built in the aggregator, so the
  grant gate reaches it only through `_meta`: `lloyd/grant_scope` re-arms
  `install_policy_hook` in the child, and `lloyd/disallowed_tools` carries the
  parent's live deny list (plan mode, worker bans, `grant_create`), unioned
  with `app.tool_bans.WORKER_AUTOMOD_BAN` in both spellings. A chat parent
  sends no scope and its child stays ungated, like the chat route. Before
  this a worker's subagent could call every tier-2 tool unasked.
  `tests/test_task_subagent_authority.py`.

## Mutation granularity: why `Edit` now also takes a batch (measured 2026-12-07)

The turn cost this page defends is per **call**, and the tool took one call per
hunk. A census of the live session store asked whether that is where the turns
actually go, and it is. Decision: **change** — `Edit` accepts an optional
`edits: [{old_string, new_string, replace_all}]` alongside one `file_path`, and
the single-pair form is untouched.

Measured 2026-12-07T20:54:34Z over `~/lloyd-data/sessions`, window 2026-11-16 →
2026-12-07, 6,548 session documents read, 64 `source` values, 11,313 mutating
assistant iterations over 11,696 calls in 969 sessions, grouped at the
`(turn_id, stats.iteration)` unit:

- **singleton share 0.9741** — 11,020 of 11,313 iterations carry exactly one
  `Edit`/`Write`. The distribution is `{1: 11020, 2: 247, 3: 22, 4: 12, 5: 7,
  6: 3, 7: 1, 8: 1}`, so parallel dispatch, which is live, is almost never
  pointed at two mutations. The item's escape clause ("the model already batches")
  is refuted by its own instrument.
- **mean iterations per edited file 3.351** over 3,376 distinct
  (session, file) pairs, and **71.14%** of mutating calls re-touch a file the same
  session had already touched. Multi-hunk work on one file is the shape of the
  work, not an edge case.
- **the observation an edit buys costs ~929 re-sent tokens.** Mean `Edit` result
  is 141.0 B over 11,642 results, and only 1,008 of them (8.66%) carry a
  `<diagnostics>` block at all — `_edit_diagnostics.python_block` returns `''`
  when the delta is empty, which is the rule this page's §Diagnostics already
  states. The #4924 ledger reports the amplification rather than this census
  re-deriving it: `resend_amplification` mean **26.354172854172855**, and the
  row's own arithmetic is `re_sent_tokens_per_observation` **929.1**.

So the prize is not the bytes — 141 B is small — it is the collapsed iteration
leg, 929.1 re-sent tokens of message history per avoided round trip at the mean
amplification. What the batch keeps is the reason the route exists at all: entries
apply through `_gate_check` and `_read_records` exactly as a single edit does, so
a file that changed under the session since the Read is still refused, and one
delta is computed from the batch's pre-image to its final post-image so the
diagnostics do not eat the saving they were meant to pay for. All-or-nothing is
the partial-failure policy, and the refusal names the failing `edits[i]` so the
retry is the right slice.

The run behind every figure above is committed at
`eval/measurements/edit-granularity-2026-12-07.jsonl` — the whole row, window and
sample included, because `$LLOYD_DATA` is deletable scratch and a figure whose only
copy lives there has no history. Re-derive with
`.venvs/lloyd/bin/python -m scripts.context_cost.edit_granularity --root
~/lloyd-data/sessions --data-root ~/lloyd-data --since 2026-11-16 --until
2026-12-07 --json <path>`: the recorder appends one row to the `--json` destination
and reads the amplification multiplier out of
`$LLOYD_DATA/_pipeline/context-cost/token-ledger.jsonl`, the #4924 store, rather
than re-deriving it. `tests/test_edit_granularity_recorder.py` pins the census over
a seeded fixture whose answer is known by construction, so the census itself cannot
rot into an unfalsifiable number.

The paired runtime bench has been run, and neither run clears the bar the arm was
held to. `scripts/autoresearch/edit_batching.py` runs the six `requires_runtime:`
cards under `eval/edit_batching/tasks/` twice — `Edit` advertised with its `edits`
property, and `Edit` advertised with that property withheld from the schema while the
single-pair `old_string`/`new_string` form still applies — through the same SDK runner,
on a disposable copy per trial (#3403's shape), publishing one row per run to
`eval/measurements/edit-batching-bench-<date>.jsonl`. The newest row (2026-12-11, model
`primary`, 3 trials per card per arm = 18 trials per arm, 36 in all, every one scored) is
median turns per task 4.0 advertised against 5.0 withheld with pass rate 1.0 on both arms:
a 25.0% change, so `meets_30pct_reduction` is false and the arm does not reach the ≥30%
it was held to. It supersedes two same-day runs at one trial per card per arm (n = 6)
that disagreed with each other about pass rate — 1.0/1.0 then 1.0/0.8333 — which is the
reason the sample was raised before anything was concluded from it. At the larger n the
two arms agree on pass rate and the direction is stable, so the missing 5 points of
turns is the whole distance between the measured 25.0% and the claimed 30%, not noise:
the honest reading is that batching every hunk into one call did not pay for its 82
catalog tokens on this corpus on this box. That reading is the owed-check job's to make,
not this page's; what this page settles is that the paired comparison now exists, and
passing the observational figure above off as the paired result is what this paragraph
exists to prevent. Each row names the arm each of its trials ran under (twelve in the two n = 6 rows,
thirty-six in the 3-trial row) and whether the property
was in the schema each was offered, and each carries `live_baseline.carried: false`:
the 230 batched calls / 168 applied / 62 refused / 2.8356 iterations-per-edited-file
quoted by #5114 have no committed source — when that row was written,
`scripts/context_cost/edit_granularity.py` recorded no batched applied/refused counters
at all — so the row declines to restate them as measured. They stay uncarried now that
the recorder does count them (#5256): the committed post-landing row below is the figure
to use, and it is a different window, so restating the older one as a baseline would
compare two corpora. Re-run with `.venvs/lloyd/bin/python -m scripts.autoresearch.edit_batching
--trials 3`; the dated `.jsonl` is the default destination, and `--corpus-dir` exists
to point the run at another corpus, which also adds that corpus to the trial read deny
(`app.harness.bench_corpus.register_corpus_root`).

**Whether the model uses the arm is measured, and the test that asked it is withdrawn.**
The test this section published — a post-landing re-run of the singleton share, offered as
the proof of whether the array was ever taken — could not fire, and the widened recorder is
what proves it rather than argues it: the recorder that produced that share appended one
entry per *call* and never read `arguments.edits`, so an iteration applying three hunks
through one array was filed as a singleton, and the figure the test hunted was biased
upward by exactly the traffic the test hunted. Measured at 2026-12-16T20:52:56Z by the
recorder as it then stood, over 2026-12-12 onward, the share had in fact **risen** since the
2026-12-07 census — 0.9741 → 0.9774 — while a fifth of `Edit` calls were taking the array.
That 0.9774 is deliberately not committed anywhere: it is a reading of the recorder as it
stood before this change, and the code that produced it no longer exists to re-run, which is
the one kind of figure this page normally refuses. It is here because it is the evidence that
the withdrawn test was void, and it is refuted by checking out the previous commit and
re-running the command.
Under the old reading that pairing is a verdict of "dead schema weight" about the calls that
were using it, which is why the share is no longer offered as the usage test. The published
reading is now the widened recorder's own committed row,
`eval/measurements/edit-granularity-2026-12-16.jsonl`, same window (`since` 2026-12-12,
`until` open, measured 2026-12-16T21:05:26+00:00): **378 of 1,705 `Edit` calls batched,
batched_share 0.2217**, carrying **965** hunks at **2.553 entries per call**, of which
**295 applied and 83 refused**, with `batched_outcome_unclassified` and
`batched_calls_without_result` both zero. Those two zeros are what license the identity
`batched_applied + batched_refused == batched_calls` (295 + 83 = 378), and the classifier
behind them reads each call's own result, matched on `tool_call_id` — the same match the
`priced_observation` block already uses — because `_edit_steps` settles an array
all-or-nothing, which makes outcome a per-call fact and not a per-entry one. Counting hunks
as the arm's unit, the same window reads singleton share **0.8485** against the 0.9774 the
call-shaped count reported minutes earlier on the same store: that gap is the batching
itself, and both readings are in the row.

Two things the row deliberately leaves to a reader rather than deciding silently. Which
definition of "used" is meant: **119** of the 378 batched calls passed a **single-entry**
`edits` array — the pair form wearing the array's clothes — so excluding them the share is
**0.1519** (259 of 1,705) rather than 0.2217. The row books them, because `_edit_steps`
really did route them, and names that rule in its own `batched_definition` key, so the other
reading is one subtraction away instead of another scan of a scratch store. And whether the
arm hit its own target: `mean_iterations_per_edited_file` is **2.929** over this window
against the **3.351** of the census above — a 12.6% gain, and that pair is comparable,
because widening the recorder counts hunks per iteration and never re-groups the iterations
themselves. **The keep-versus-retire ruling on the 82 advertised catalog tokens is made:
the property is kept.** Ruled by owed-check on 2026-12-16, off exactly the two committed
artifacts this section publishes — the usage row above (window `since` 2026-12-12: **378**
batched calls, batched_share **0.2217**, **295** of them applied) and the paired bench rows
above (newest run: median turns **4.0** advertised against **5.0** withheld, pass rate flat
at 1.0 on both arms). The arm never reached its own target — `meets_30pct_reduction` is
false on all three committed rows — and it is kept anyway, because that target priced one
collapsed iteration while the field's cost is the per-row catalog reading below and a fifth
of `Edit` calls are taking the array. The keep is bounded, not permanent. **Retire the
property** — `edits` out of the advertised schema, its 82 catalog tokens handed back in the
same round — as soon as either test reads true on a committed row. *Usage:* an
`edit-granularity` row over a window of at least 14 days whose
`(batched_calls - batched_calls_one_entry) / edit_call_count` reads `< 0.05`, meaning fewer
than one `Edit` call in twenty takes the array with more than one entry in it; the row above
reads 0.1519 and its four-day window is too short to settle the question either way.
*Bench:* a paired `edit_batching` row of at least 3 trials per card per arm in which the
withheld pass rate exceeds the advertised pass rate by more than 0.05, or the withheld
median turns are at or below the advertised median turns — the arm losing outright rather
than merely under-shooting. What is not a trigger is a reading with no committed row behind
it, the same norm that makes the 0.9774 above an explicitly uncommitted exception. And the
cost half is not the figure it was when the field was bought: retirement hands back the
**82** tokens, which were paid out of the 22,500 catalog ceiling when `fce4e1450` raised it
to 22,600, while that ceiling now stands at 25,700 (`tests/test_mcp_layer.py`) because other
tools have been priced since — so a retirement round lowers the ceiling by the 82, it does
not restore 22,500. The 2026-12-07 row reports no batched usage at all because the
recorder that produced it could not see an array — not because the model abstained. What makes the widened schema cheap-but-not-free is a
per-row reading, not a constant: the #4924 store priced the `tools` component at 0.25
raw / 0.01 cache-adjusted share on 2026-12-06 and at 0.30 raw / 0.032 cache-adjusted
on 2026-12-08, its own `mean_uncached_fraction` going 0.043 → 0.106 — the adjusted
figure is the decision variable and it tripled in two days. And the store is scratch
under `$LLOYD_DATA`, so neither pair is guaranteed to outlive a sweep, unlike the
rows above. The 0.9179 since-boot prefix-cache hit rate quoted beside them is an
engine counter that resets at every boot: that store's 2026-12-08 row carries 0.9212
as its own `prefix_cache_hit_rate`, and the primary's dashboard row read 0.8952 on
2026-12-15. The conclusion stands; the number under it does not repeat.

## The long versions (moved from CLAUDE.md, 2026-09-25)

CLAUDE.md keeps one line per layer and points here.

### Read-before-edit and stale-file gates

`Edit` used to be exact-match against whatever is on disk right now, with no
record of whether this session had ever looked at the file. The failure worth
designing against is not the edit that fails — `old_string not found`
announces itself — it is the edit that **succeeds**: the model Reads a file,
something else rewrites it, the `old_string` still matches, and the edit
silently reverts the other writer. Nothing in the transcript, the tool result
or the logs says so.

`builtin_fs._read_records` is `session_id -> realpath -> (mtime_ns, size)`,
written by a successful Read, Write or Edit and consulted by `_gate_check`.

- **The Read's stat is taken *before* the file is opened.** A write landing in
  between then makes the recorded key older than the bytes returned, so a
  later Edit is refused as stale — the safe direction. Stat'ing afterwards
  would record the other writer's key and wave that Edit through.
- **Keys are `os.path.realpath`**, so a symlink and its target are one file.
- **A writer refreshes the record**, so consecutive edits to one file need one
  Read; `sed -i` from Bash in between does not, and the next Edit is refused
  until it is re-Read. That is the intended cost.
- **Write over an existing file needs a Read too**, which is the rule most
  likely to surprise; creating a new file (including through a dangling
  symlink) needs nothing. Both live behind `harness.edit_gates.enabled`.
- **No bound session means no gate.** Unit tests and legacy callers dispatch
  straight into the handlers with no aggregator context, and refusing them
  protects nothing while breaking `tests/test_mcp_layer.py`.
- Records survive the kill switch: `enabled: false` stops refusing but keeps
  accruing, so flipping it back works immediately rather than after everyone
  re-Reads everything.
- Containers are bounded twice (256 sessions, 2000 paths each, LRU) and
  guarded by a `threading.Lock` — the handlers run on worker threads via
  `asyncio.to_thread`, so two sessions genuinely race.

Editing a binary file is a normal error rather than a `UnicodeDecodeError`
escaping the aggregator as an MCP exception with no path in it.

`app/lint_findings.py` holds the pyflakes/tsc normalisers that `gate.py` used
to own privately. The aggregator cannot import `scripts.automod.gate` — that
pulls the whole self-modification package behind every tool call — and two
private definitions of "is this finding new?" is exactly how the gate and the
model would come to disagree about the same edit.

### Diagnostics on the edit, not on the gate

A successful `Edit`/`Write` on a `.py` file carries a `<diagnostics>` block
listing what it *introduced*. Before this, the model learned about a broken
edit at the automod gate — minutes later, with ten more edits built on top.
`agent_mcp/_edit_diagnostics.py` runs pyflakes in-process against the
pre-image and post-image and reports the difference.

Delta, and the three rules the delta needs, all inherited from the gate:

- **Never absolute.** The tree carries tolerated pyflakes findings (30 in
  `app/`, 261 across every tracked `.py`, measured above). The "~69" CLAUDE.md
  used to quote names neither scope; #4131 removed it on 2026-11-15 from
  `agent_mcp/_edit_diagnostics.py`, `app/lint_findings.py`, `config.yaml` and
  two test headers, so no live comment states a count and the reason does the
  work. Reporting tolerated findings on every edit trains the
  model to skip the block, which is worse than not having one.
- **Position is not identity.** `lint_findings.normalize_pyflakes_line` drops
  line and column, so inserting a line at the top does not report the whole
  file as new. Display still uses post-image positions — that is what the
  model can act on.
- **A multiset, not a set.** A second normalised-identical finding is a second
  finding, and `Counter(post) - Counter(pre)` keeps it visible.

Two asymmetries in pyflakes decide the rest. `check()` calls `syntaxError` and
returns *without* running the checker, so flakes and a syntax error are never
both present; a post-image syntax error is therefore always reported (tagged
`pre_existing="true"` when the pre-image was broken too). And when only the
*pre*-image failed to parse there is no flake baseline at all — reporting the
post-image's findings there would dump every tolerated finding in the file
onto the edit that just *fixed* the syntax, so that case reports nothing.

The block is appended only to a **success** string. `_shared.text_result` sets
`isError` by sniffing a leading JSON object with an `"error"` key, so
appending to an error payload would break the JSON and make a lint finding
read as a failed edit. Nothing in this path may raise: `_append_diagnostics`
swallows everything, because an edit with no diagnostics beats an edit that
failed because the linter did.

**The reach of all of that is one file, because pyflakes is.** So a second
block, `<blast_radius>`, carries what a per-file linter structurally cannot:
when an edit changes a module-level interface — a `def`/`class`/assignment
name, a signature, a base, an assigned value, or a `return`/`yield`
expression — the edit result also names the inbound callers living in *other*
files (`symbol → path.py:88`, advisory, never an error). The store is
`agent_mcp/code_graph.py`, the one the graph tools read; the point is that
this half is **passive**, because the graph was always available and only
ever fired when the model remembered to ask. Three rules keep it worth
reading, all the same shape as the three above: only an *interface* change
fires (a local variable adds nothing); only the **pre**-image's symbols are
queried — the graph describes the tree before the edit, which is the right
source for "who calls this today", so a stale graph is correct here, a name
that exists only afterwards silently does not resolve, and a rename is caught
from the old side; and a symbol above `FANOUT_CEILING` call sites is dropped
rather than listed, because a helper with 62 callers produces a wall of text
that gets skipped. Measured on this tree: `kg_store.store` (62 sites) and
`RunOptions` (70) are both suppressed, which is the rail working, not failing.

`_append_diagnostics` runs off the event loop via `asyncio.to_thread` (#726),
and its graph half runs in a daemon thread it joins for `RAIL_BUDGET_S`
(90 ms) and then abandons. Abandoning is not waste: the thread finishes the
210 ms load and fills a per-root cache, so the next edit in that tree gets its
answer. `RAIL_MAX_SOURCE_BYTES` is 120 KB because the fingerprint pass costs
~0.28 ms/KB and would break the latency promise on its own above that;
pyflakes still runs on bigger files.

`harness.edit_diagnostics.python: false` removes the pyflakes block and
`.blast_radius: false` the cross-file one — separate switches, separate
stores. Both keys are in `config.yaml` (`blast_radius` since #2141), and a
round may change either: `harness.*` is outside the config fence.

### TypeScript diagnostics arrive later, on purpose

pyflakes on one file is milliseconds, so Python diagnostics ride back on the
Edit. tsc cannot: `web/tsconfig.json` includes only `src` and there is no
per-file mode that resolves imports, so it is whole-project and ~5 s. Paying
that on every `.tsx` edit taxes the common case to serve the rare one.

`agent_mcp/_tsc_runner.py` debounces 1.5 s, runs one type-check at a time
process-wide, and delivers the result on a later iteration through the same
drain the background-Bash tool uses. The Edit result says a check was queued
— a model told nothing assumes nothing is coming and either re-checks by hand
or moves on.

- **Cold start seeds, it does not report.** With no baseline the first run
  attributes every pre-existing error in the tree to whoever edited first, so
  the aggregator's lifespan schedules `warm_baseline()` about 20 s after boot
  (its `delay_s` default).
  Without that the first `.tsx` edit of every restart is the one with the
  wrong answer. The baseline persists to `_pipeline/tsc/baseline.json` (under
  the data root, [[data-home]]).
- **A whole-project run becomes a per-session answer** by keeping the
  previous run's per-file counts and reporting `run[f] - baseline[f]` only for
  the files *that session* edited. Somebody else's breakage is somebody else's
  news.
- **The root is derived from the edited path**, not from `LLOYD_HOME`: an
  automod round edits under `~/lloyd-work/…` and the live tree's tsc would say
  nothing about it. No `web/node_modules/.bin/tsc` under that root means no
  run *and no hint* — promising a check that cannot happen is worse than
  silence.
- **Delivery is a `DiagnosticsRecord`, not a `TaskRecord`.** That dataclass
  carries a `process` and a `log_fd`, and `format_notification`, `_task_row`
  and `list_active` are all specific to a background bash child. It rides the
  per-session drain queue and never enters `_records`, so `/state`'s task rows
  are untouched.
- **A `task:*` session's result goes to the parent.** Nothing reads a
  subagent's drain queue once its Task has returned
  (`_subagent_registry.parent_scope`).
- A failed or timed-out run is still reported, for the same reason the hint
  exists.

`/state.tsc` shows the last run and what is pending.

### The per-turn change ledger

The self-modification loop has a worktree, a gate and an automatic rollback;
an ordinary chat turn that edits three files had none of that, no line saying
which three, and no undo.

`agent_mcp/_change_ledger.py` writes one record per (session, turn) under
`sessions/<sid>.changes/<turn_id>/` (under the data root) — an `index.json`
naming every file the turn wrote and a `<sha1(realpath)>.pre` beside it. The
layout follows `app/harness/tool_result_spill.py` for the same reason: per-turn side data
that has to survive an aggregator restart and be findable from a session id
alone.

- **First writer per realpath per turn wins.** The pre-image is what the file
  looked like when *this turn* first touched it, so a turn that edits one file
  ten times reverts to where it came in. `begin` loads the on-disk index on a
  miss, so an aggregator restart mid-turn does not restart the rule.
- **Revert refuses a file that moved since.** If the current sha does not
  match what the turn wrote, something else has written and restoring the
  pre-image would destroy *that* — the exact damage this exists to prevent.
  Refused by name and reported, never silently skipped. Same for a `create`
  whose file was edited afterwards.
- **`turn_id` and `call_id` ride in `_meta`**, like the session id and the
  caption, because `args` is what reaches each tool's handler and is what the
  repetition guard hashes. A caller with no `turn_id` gets no ledger, which
  used to mean every background run: since 2026-09-10 both background paths
  mint one, so an unattended run's writes leave pre-images and are revertable
  ([[background-runs]]). A bare `run_query` caller still has none.
- **A subagent's writes land on the parent's turn.** `ledger.scope()`
  redirects a `task:*` session through `_subagent_registry.parent_scope`; the
  entry carries `via_session` so the row can still say it came from a Task.
  The read-before-edit gate keeps using the raw `task:*` session — the
  subagent must still Read what it edits — and only attribution moves.
- **`prune` only ever walks `*.changes/`.** The sessions directory also holds
  the transcripts and the spilled tool results, and a prune that reached those
  would be deleting the record it exists to protect.
- Known imperfection, documented: a create made *through* a dangling symlink
  reverts by unlinking the symlink path, not the target it pointed at.
- **Bash writes** (#5035, `agent_mcp/_bash_change_ledger.py`, called from
  `builtin_bash._bash`). Before the shell starts, the command's text is parsed for
  write targets: `sed -i`/`--in-place` and `perl -i` file operands, `>` `>>` `>|`
  `&>` (and `N>`) redirection targets, `tee` operands, and the destination of
  `cp`/`mv`/`install` (a destination directory or `-t DIR` names
  `DIR/<basename>`). Each segment resolves against the cwd as moved by the `cd`s
  before it, globs expand the way the shell will, and heredoc bodies are dropped
  so a script's text is never a target. Each existing regular-file target's bytes
  are the pre-image; after the command — exit 0 or not, timed out or cancelled — a
  target whose bytes changed is recorded through the same `begin`/`snapshot_pre`/
  `commit` as `Write`, `op: bash`, and one that did not exist and does now is
  `op: create` (reverts by unlinking). An unchanged target records nothing. The
  rules above hold because they are the ledger's: an `Edit` earlier in the turn
  keeps its pre-image and the Bash write moves the entry's post-image forward;
  revert refuses a file that moved since. Bounds: `bash_max_targets` (16) per
  call and `bash_max_bytes` (2 MiB) per pre-image; a target over the size bound
  is skipped whole — and if the turn already held an entry for it, that entry's
  post-image is now stale, so its revert refuses rather than restoring over the
  Bash write. Not covered: background Bash, sandboxed sessions, writes the text
  does not name (a Python heredoc's `write_text`, `make`, `git checkout`, `xargs
  sed -i`, a `$(…)` target), the source a `mv` removes (the ledger has no delete
  op), and paths under `/dev` `/proc` `/sys` `/run`, the temp directories and the
  ledger's own root. `harness.change_ledger.bash: false` turns this half off.
  Measured over stored sessions before it shipped: see "Bash writes outside git"
  in the review log.

`GET /changes?session=&turn=` and `POST /changes/revert` on the aggregator;
`/state.changes` for the dashboard. `harness.change_ledger.enabled: false`
turns it off.

### The effect ledger (#544): exactly-once effect, not exactly-once scheduling

A worker item cancelled at `max_duration_seconds` is requeued and re-runs its
whole turn, so every side-effecting call the first attempt landed lands again.
`agent_mcp/_tool_effects.py` keeps one row per (tool, canonical arguments,
**queue item**) in `workers.db`, written `unknown` **before** dispatch — the
only record that survives a cancel — and settled `ok`/`error` after. A second
identical call in scope replays the stored result; an `unknown` one is refused
with instructions to read the state back; the ledger fails **open** if the
database is unusable. `harness.effect_ledger.enabled` is the switch. The scope
is `item:<source>:<id>` (`workers/pool.py::effect_scope_for`) and never the
grant scope, which is stable across every future run of a task and would
suppress a legitimate second effect forever.

The first cut landed 2026-09-10 through the unattended loop with every gate
rung green, and a review the same day found four things the tests had not:

- **The scope has to cross two process seams, and it crossed neither.** The
  pool binds `policy.current_effect_scope` in its own task; every
  session-backed source (autocode, autotriage, youtube-digest, deep-research)
  POSTs to `/api/message/stream` and the backend runs the turn in another
  task, so the contextvar read empty — 25 items, 0 rows, in the first sixteen
  hours. It travels in the payload now (`_common.run_prompt_in_session` →
  `messages._effect_scope_for` → `RunOptions.effect_scope`, honoured only for
  `NON_USER_PLATFORMS`), and `loop.py` prefers the option over the
  contextvar. A `Task` subagent re-enters `main.py::call_tool` over loopback
  `/mcp` from a fresh ASGI task; `call_tool` binds the incoming scope around
  the dispatch so the nested loop stamps it on. `e3ff863` had fixed exactly
  this hop for `grant_scope` eight hours after the ledger landed.
- **Classification must honour `IDEMPOTENT`.** `annotations.side_effecting`
  consulted only `READ_ONLY` and `REPEAT_EXPECTED`, leaving 20 idempotent
  tools ledgered for no protective value — `Write` among them. A setter or a
  delete repeated adds nothing, so a replay can only be staler than the call.
- **`Edit` is never replayed.** Probed A→B, B→A, A→B in one scope: the third
  call was answered "Edited (1 replacement)" and the file stayed at A — the
  silent revert the read-before-edit gate exists to prevent, delivered by the
  guard meant to stop duplicates. `Edit` is `REPEAT_EXPECTED`; its own
  `old_string` match is the idempotency check the model can see.
- **A test that asserts `x == [] or True` pins nothing**, and the round that
  wrote it declared its acceptance `deferred` to an empty list. Both are why
  the automod gate grew a review rung ([[automod]] §4.5).

`unknown` rows are pruned on a longer clock than settled ones
(`unknown_retention_days`): they are the only record an effect may have
landed, and pruning them re-arms the duplicate. `tests/test_tool_effects.py`
pins all of it, including the probe.

## The code graph

`agent_mcp/code_graph.py` answers "who calls this" and "what breaks if I
change it" from graphify's AST extraction of a tree
(`~/lloyd-data/code-graph/<tree>/graph.json`, ~15 s to build). Six tools:
`graph_explain`, `graph_affected`, `graph_path`, `graph_hubs`,
`graph_status`, `graph_refresh`. `root` is explicit (`LLOYD_HOME`, an `SM_…`
round id, or a path) and never inferred; staleness is commit mismatch *or* an
uncommitted source newer than the graph. The second rule is not a nicety:
inside an automod round HEAD does not move while the model edits, so a
commit-only rule would call the graph fresh for exactly the window it is most
wrong in. Rebuilds triggered that way are debounced by
`min_refresh_interval_s` (30 s) and a debounced query still answers, saying
`STALE`. It is blind across process seams — no edge from
`run_prompt_in_session` to `run_query`, none from `run_query` into a tool
handler — so keep Grep for string keys and routes.

## Tests

`tests/test_edit_gates.py`, `tests/test_change_ledger.py`,
`tests/test_bash_edit_diagnostics.py`, `tests/test_harness_safety_docstring_pointers.py`,
`tests/test_tool_effects.py`, `tests/test_edit_diagnostics.py`,
`tests/test_tsc_runner.py`, `tests/test_lint_findings.py`,
`tests/test_code_graph.py`, `tests/test_code_graph_doc_claims.py`,
`tests/test_mcp_layer.py`, plus `tests/test_turn_options.py` (every turn kind's
`RunOptions` and hook set, against a fixture recorded off the hand-built sites
that preceded the builder) and `tests/test_task_subagent_authority.py` — which
is why the gates skip an unbound session:
a gate that fired there would fail that file rather than protect anything —
and `tests/test_automod_hardening.py::test_worker_turns_cannot_drive_the_loop`.

## Related

[[harness]], [[automod]], [[tools]], [[background-runs]], [[guard-coverage]].

## Review log

- 2026-09-13 — **stale.** The safety-hook coverage claim was wrong in the
  dangerous direction: voice turns build a `RunOptions` with no `hooks=` and
  `_run_turn` never fills one, so `safety.py` is absent there too (#869);
  `builtin_bash.py`'s docstring still names the deleted
  `app/inner_voice/heuristics.py` (#695; module retired in `4da219fa`); "~69
  tolerated pyflakes findings" is
  `app/`-scoped-34 or whole-tree-~160 depending on scope, so the number now
  names its scope; the symbol-diff helper is `_touched_symbols`, not
  `diff_interfaces`; `config.yaml`'s "workers have no turn id and no reader"
  is half wrong (#963); `safety.py` has no config key, hence no kill switch.
  Code-graph, effect-ledger and read-stat sections checked claim-by-claim and
  held.
- 2026-11-15 — **stale.** (No entry was booked for the 2026-10-13 pass, which
  changed two lines.) The safety-hook coverage bullet was the wrong shape
  again, this time in the direction that invents a hole: the floor is armed by
  one builder, `app/routers/turn_options.py`, for all four kinds including
  voice (#1136), the "three sites in `messages.py`" and its four `path:line`
  anchors died with P13.4-6 (`6a866ae1`, 2026-09-24, which also deleted
  `POST /api/message`), and `agent_mcp/main.py::call_tool` has run the same
  `check_bash_command` on every Bash dispatch since 2026-09-14 — so the two
  direct paths are refused `rm -rf` too, and what is actually left is
  `_HOOK_ONLY_LABELS` (#4129). `Bash` stopped being an unconditional tier 1
  with #740, so the grant-gate bullet's pass-list lost it; `vault_write`
  joined `builtin_fs` as a change-ledger writer on 2026-09-20, so "only
  `builtin_fs` writes are recorded" named one where there are two, and the
  effect ledger's exclusion of `vault_write` now has to be read as
  effect-only. `blast_radius` has had a `config.yaml` line since #2141, which
  contradicted this doc's own later sentence that named it. Tolerated-pyflakes
  counts re-measured (30 `app/`, 261 all tracked `.py`) and the command is
  cited, because the "~69" this doc refutes was still carried by two modules,
  `config.yaml` and two test headers until the entry below removed it (#4131);
  the rail that was supposed to
  catch a drifted anchor grades only "the number is inside the file" (#4130).
  Module list, both ledgers' semantics, the constants (`FANOUT_CEILING`,
  `RAIL_BUDGET_S`, `RAIL_MAX_SOURCE_BYTES`, 256×2000 read records), the tsc
  runner, the code graph's six tools and every file named under Tests verified
  clean; the `kg_store.store`/`RunOptions` fanout figures were not re-measured.
- 2026-11-15 — **#4131: the code stopped quoting the count.** The "~69" this
  page refutes was carried by `agent_mcp/_edit_diagnostics.py`,
  `app/lint_findings.py`, `config.yaml` and two test headers, none of which
  named a scope and none of which this page reached — the doc knew the number
  was scope-less; the comments said it as fact. All five now state the reason
  the rule is a delta and point here for a number, and none states a count,
  because the count is the part that rots: between this item's two
  measurements `agent_mcp` moved 33 → 34 and `tests` 89 → 90 while `app/` held
  at 30 and the tracked tree at 261. `tests/test_lint_findings.py` pins the
  absence, the reason, the pointer, and that the three `eval/uptake/` uptake
  snapshots still carry the turn's own wording of the figure (labelled
  records, not live claims); `tests/test_architecture_coverage_doc_claims.py`
  pins the measured pair and its command on this page. The 30 / 261 pair and
  its 2026-11-14 measurement stand unchanged.
- 2026-12-09 — **Bash writes outside git** (#5035, measured before the Bash half
  of the change ledger shipped). Every foreground `Bash` call in the stored
  sessions from 2026-10-13 (ISO 2026-W42) to 2026-12-08, parsed with
  `_bash_change_ledger.targets` and with `/dev` `/proc` `/sys` `/run` `/tmp`
  `/var/tmp` targets dropped: 400–775 write-looking calls a week out of
  25k–52k `Bash` calls, almost all background (chat: 0–11 a week). Calls with a
  target outside any git work tree, per week W42..W49: 47, 54, 86, 109, 65,
  152, 223, 259 (W50, two days: 38) — `~/lloyd-data/_pipeline` 460 targets,
  `~/lloyd-data/session-cwd` 216, `~/lloyd-data/witness` 112 lead. Those are the
  writes neither `git` nor any ledger could put back. A further 65–586 calls a
  week named only directories that no longer exist (mostly deleted round
  worktrees under `~/lloyd-work`), so whether they were in git is unknown and
  they are counted in neither column. "Inside git" is judged against today's
  tree, not the tree at the time of the call.
- 2026-12-15 — **Classified `stale`: the mechanisms all stand, two of its own
  sentences described code that has moved since. Three corrections, one filing
  (#5220).** The easy-to-miss one was internal: the Bash-diagnostics bullet said
  the change ledger
  "still see[s] Edit/Write only" while this page's own table and its first-writer
  bullet both record foreground Bash writes since #5035 — the bullet was the false
  side and now names only the blast radius and tsc as Edit/Write-only. Second, the
  effect ledger's ground for skipping idempotent tools ("a replay there could only
  ever be staler") stopped covering `vault_write` when #4453 gave it
  `mode: "append"`, and because `agent_mcp/annotations.py` classifies by tool name
  the append inherits the overwrite's exemption: a requeued item appends its section
  twice, and `_APPENDS_BY_CALL` (the entry named a `_APPS_BY_CALL` that does not
  exist) answers only the retry that reuses a call id. Filed with
  the argument-aware shape `effective_tier` already uses. Third, the sentence pricing
  the widened `Edit` schema quoted one since-boot engine reading (0.9179) and one
  store row (0.25 raw / 0.01 cache-adjusted) as constants; the same store's 2026-12-08
  row prices the component at 0.30 raw / 0.032 cache-adjusted and carries
  `prefix_cache_hit_rate` 0.9212, so the prose now says which row a figure came off
  and that the engine counter resets at every boot (0.8952 read 2026-12-15).
  Verified still true, unchanged: the eight-layer table's modules and switches
  (`harness.edit_gates.enabled`, `change_ledger.enabled` with its `bash` child,
  `effect_ledger.enabled`, `edit_diagnostics.python` / `blast_radius` /
  `typescript`), the constants (`FANOUT_CEILING` 20, `RAIL_BUDGET_S` 90 ms,
  `RAIL_MAX_SOURCE_BYTES` 120 KB, 256x2000 read records, tsc debounce 1.5 s,
  `warm_baseline()` ~20 s, `_pipeline/tsc/baseline.json`, code-graph rebuild ~15 s
  and its six tools, `min_refresh_interval_s` 30), `_read_records` / `_gate_check` /
  `_ledger_scope` and `agent_mcp/vault.py` delegating to the last, the Bash write
  markers, `_HOOK_ONLY_LABELS` holding exactly one label, the `at_dispatch` pass in
  `agent_mcp/main.py`, `attach_observer_for_turn`'s bare registry, `fail_closed` on
  the three gates, `app.tool_bans.WORKER_AUTOMOD_BAN` re-exported from
  `workers/sources/_common.py`, `GET /changes` and `POST /changes/revert`,
  `revert_run_writes`, and that `POST /api/message` is still the route P13.4-6
  deleted. The pyflakes pair was NOT re-numbered: the tree measures 31 and 275 with
  `python -m pyflakes $(git ls-files '*.py') | wc -l` on 2026-12-15, but
  `tests/test_architecture_coverage_doc_claims.py` pins this page's 30 / 261 with
  their date and command, so the pair and that rail move in one commit or not at all.
