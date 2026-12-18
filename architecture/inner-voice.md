---
title: Inner Voice — Architecture
status: implemented
created: 2026-05-02
updated: 2026-12-17
related:
  - ~/obsidian/knowledge/software/lloyd-inner-voice-history-to-v5.4-2026-09-24.md
  - architecture/harness.md
  - architecture/background-runs.md
---

# Inner Voice — Architecture

Inner Voice is three separable things that used to share one name and one
opt-in. Since the IV plan (R1–R5, 2026-09-24) they are separate:

1. **Senses** — deterministic turn guards, free, on **every** turn
   (`app/harness/turn_guards.py`).
2. **One terminal review** — an opt-in LLM second reader that judges, at the
   moment a turn is about to end, whether it delivered what the user asked
   for (`app/inner_voice/observer.py`).
3. **A measurement loop** that can say whether (2) helped: an on/off A/B, a
   human label on each intervention, a tracked corpus, a weekly outcome score.

The history through v5.4 — five levers, per-event triggers, the unattended
profile, every incident that shaped them — is in
`~/obsidian/knowledge/software/lloyd-inner-voice-history-to-v5.4-2026-09-24.md`. This doc is the current shape only.

## Why it is shaped this way

The evidence the plan read (surviving `usage.db` rows 09-22 → 09-24, 268
`[INNER VOICE]` lines in the transcripts recovered after the 09-22 wipe):

- **Every useful intervention was "the primary stopped before finishing"**:
  a stub announce, a search loop, a subagent that returned nothing, a
  delivered answer with the todo list left open. All cheap to detect without
  a model. They lived inside the observer, so the 09-12 cut that took the
  observer off every worker took them off too.
- **The model-judged observer earned about one useful chat intervention a
  week**, every one a terminal-boundary judgment ("deliver now", "answer the
  actual question"). Its one confident mid-turn scope judgment (08-30,
  `20260830_182633_ive386`) injected three times and cancelled the turn the
  user asked for.
- **Cost was in triggers with zero yield**: `result` 740k input tokens and
  `tool_result` 186k for no interventions, in a window where the whole
  observer cost ~62k tokens a turn.
- **The observer judged fragments** — 1,200 chars of text, 300 chars of a
  tool result — which is the surface its confabulations grew from.
- **Nothing had ever measured whether it helped.**

## 1. Turn guards — the senses

`install_turn_guards(hooks, *, session_id, turn_id, platform, source,
chat_messages_handle, persist_intervention_callback)` registers one PreToolUse
and one OnEvent callback. Idempotent per registry (`hooks.turn_guards`): a
second call fills in what the first did not know. Installed at:

| path | where |
|---|---|
| chat: stream, ambient, voice | `app/routers/messages.py::_run_turn` (all three routes pass through it) |
| chat: the other turn kinds | the sync `POST /api/message` that used to install beside the safety hook was **deleted** (P13.6, 2026-09-24); all four chat turn kinds are now built once in `app/routers/turn_options.py::build_turn_options`, and the model turns among them get their guards from `_run_turn` |
| direct worker turns | `workers/sources/_common.py::_worker_run_options` |
| scheduled tasks | `app/autonomy.py::run_task` |
| `Task` subagents | `agent_mcp/builtin_task.py`, after the skill deliverer and grant gate |
| any observed turn | `install_observer` calls it too, so a bare registry still gets them |

The senses (pure predicates in `app/inner_voice/guards.py`):

| guard | fires when | says |
|---|---|---|
| `stall_rescue` | a text-only iteration announces an action and stops (`is_terminal_stall`) | chat: do it or deliver; worker: do it, no report; worker with a round open: commit and gate |
| `repetition` | the same target queried `threshold`+1 times inside `window` calls (`repetition_verdict`, ambient terms and polling tools excluded) | names the terms; claims nothing about results |
| `failure_payload` | a non-error result whose head says `[stopped: max_turns]`, a timeout, or an empty response — once per tool name per turn | do not treat it as a result |
| `todo_gate` | a turn that called `TodoWrite` ends with its own items still open — once per turn | mark them or keep working; do not restate the answer |
| `round_open` | an unattended turn ends with an automod round it opened still open — twice at most, and the second only after the turn did new tool calls (`round_gate_due`, `ROUND_GATE_MAX_FIRES` 2; a second stop straight after the first nudge is not told again) | commit, gate, land or abort |
| `empty_turn` (#5030) | the terminal iteration wrote no visible text — empty, or reasoning only — and the iteration before it ran tools (a `tool_result` arrived since the last `assistant_message`) — once per turn | thinking-only: your conclusion is inside your reasoning, write it as plain text or make the call; empty: read the results and continue |
| `verify_before_finish` (#5031, **off**) | the turn ends after an Edit/Write to a code file (`is_code_path`: a positive extension list, `/tmp` scratch excluded) with no test run since the last such edit — a Bash `TEST_CMD_RX` command whose result `classify_test_run` reads as passing or undetermined, or an `automod_gate` — once per turn; never on a bench/sandboxed session | run the tests that cover the change and report, or say why it cannot be verified; names the paths, and says so when the last run after the edit went red |
| `capability_fault` | the terminal text carries a tool call written as prose (`looks_like_prose_tool_call`) | **no inject**: `logger.error`, a `harness.capability_fault` event, and a guardian `announce(level="warning")` at most every 30 min — more text cannot supply a missing tool pool |

Mechanics:

- **An inject reaches the loop through `HookRegistry.bind_run`.** `run_query`
  binds the list it actually reads; a caller with no `chat_messages_handle`
  has only a private copy otherwise. The loop continues a terminal iteration
  when a hook grew that list, drops the inject under the context floor, and
  `_reorder_batch_messages` puts a mid-batch append back in wire order.
- **Capped**: `deterministic_inject_budget` (5) fires a turn; past it a fire
  is recorded as `noop_deterministic_budget_exhausted`.
- **Recorded** as an `inner_voice_observations` row with `safeguard` = the
  guard's name and `model` NULL, plus an `inner_voice.observer_injected`
  event with `deterministic: true` and `guard` — so `iv_grade` and
  `iv_outcome_score` read them as they read the old deterministic rows. On a
  chat turn the router's breadcrumb callback writes the `[INNER VOICE]` line
  into the session, where the user sees it.
- Config `inner_voice.turn_guards`: `enabled` and one switch per guard, plus
  `repetition_window`, `repetition_threshold`, `repetition_exempt_tools`,
  `deterministic_inject_budget`; the old `inner_voice.observer.*` keys still
  read as fallback.

### The empty-turn nudge (#5030)

`is_terminal_stall("")` is False, so before this guard a turn whose last
iteration ran tools, read the results and then wrote nothing visible ended
silently: the chat router wrote its `synthetic_empty_terminal` placeholder
("Lloyd completed its tool calls but did not produce a summary") and a worker
lost its verdict. The guard tracks whether a `tool_result` arrived since the
last `assistant_message`; a terminal iteration with blank text after one is
nudged once per turn, with the thinking-only wording when the iteration
reasoned (words adapted from hermes-agent's `_EMPTY_TOOL_RESPONSE_NUDGE` and
`_CODEX_INCOMPLETE_NUDGE`, MIT). A second empty end in the same turn is not
told again — the placeholder takes over. Switch `turn_guards.empty_turn`,
shipped **on**. Pins: `app/harness/tests/test_empty_turn_guard.py` (replay).

Measured over the stored corpus on 2026-12-09 (31,053 session documents,
plain and `.json.gz`; a turn's end is its last row that is not `thinking` or
`subliminal`, joined to that turn's `brain1.result_message` stop reason in
`event_logs/`; chat vs worker by `NON_USER_PLATFORMS`): of the turns that used
tools and stopped normally (`stop`), **135 of 24,898 worker turns (0.54%)**
ended empty right after a tool result, **0 of 273 chat turns**, and 3 of 1,203
bench turns. All 135 are thinking-only — no turn stopped normally with no
reasoning either — and the hand-read ones wrote their final report inside the
reasoning block (`20260923_095039_autocode_1bb7`: the thinking ends
`SPAWNED: none`, the row after it is the placeholder). The rate is steady:
0.90% in September, 0.42% October, 0.56% November, 0.69% in December to date
(16 of 2,304). Turns that ended empty after a tool for another reason —
cancelled (298 worker, 18 chat), `max_turns` (22) — are not this guard's case.

### The verify-before-finish nudge (#5031, ships off)

Lloyd had the change ledger and `app/harness/session_test_runs.py` and nothing
read the second. The guard reads the turn's own events instead of the
session file: a `tool_call` event names the call's arguments, its
`tool_result` says whether it succeeded. A successful Edit/Write to a code
file (`guards.is_code_path` — `.py`, `.ts`, `.sh`, … ; a doc, `config.yaml`, a
`.json` fixture or anything under `/tmp`, `/var/tmp`, `/dev/shm` is not code
here) opens a debt; a Bash command matching `session_test_runs.TEST_CMD_RX`
whose result `classify_test_run` reads as passing or undetermined, or an
`automod_gate` call, settles it; a not-passing run leaves it open and the
nudge says the last run went red. A terminal iteration with the debt open is
nudged once per turn (adapted from hermes-agent's `verification_stop` module,
MIT). It never fires on a bench, eval or sandboxed session
(`_tool_sandbox.is_sandboxed_session` or `sessions_io.is_bench_session_id`,
failing closed), and it cannot fire on the `final_schema` verdict: the
finalizer's request is sent after the loop and fires no hook, so the nudge
lands on the model's own last iteration and the verdict restates the answer
to it. Switch `turn_guards.verify_before_finish`, shipped **off**. Pins:
`app/harness/tests/test_verify_before_finish.py` (replay).

Why off — measured 2026-12-09 over the same corpus and join as above, turns
that stopped normally, with the guard's own semantics (except the scratch
exclusion, reported separately): **555 of 27,638 worker turns (2.0%; 19.2% of
the 2,891 that edited code)** and **13 of 301 chat turns (4.3%; 13 of the 15
that edited code)** ended with an unverified code edit. But 524 of the 555
worker turns and all 13 chat turns ran the edited file directly afterwards (an
ad hoc `python /tmp/x.py`), and 473 of the worker ones edited only `/tmp`
probe scripts. With the scratch exclusion the guard ships with, it would have
fired on **94 worker turns (0.34%) and 7 chat turns (2.3%)**, and on only 10
and 0 of those had the turn not run the edited file itself. Left with neither
a test run nor a direct run, scratch included: 31 worker turns (0.11%), 5 of
them autocode rounds touching their worktree; 18 of the 555 had a red run
after the edit. The share
that would be nudged usefully is too small to spend an iteration on every
probe-script turn; turn it on for a coding surface that wants it.

## 2. The observer — one terminal review

Opt-in per session (`inner_voice` + `inner_voice_evaluate_user_turns`, or the
A/B arm below). On the worker side it is a per-source key
(`workers.sources.<name>.inner_voice`), read by exactly one function —
`workers/sources/_common.py::source_inner_voice`, whose fallback is false, so a
source with no key is never watched. It is `true` for **four** sources as of
2026-12-17: `autocode` and `autotriage` since 2026-09-25 (the section at the
foot of this doc), and `errand` and `watch`, which arrived `true` on 2026-12-09
with the errand and topic-watch surfaces. Six of the ten keyed sources read
`false` and the other ten sources carry no key at all;
`autonomy.inner_voice: false` leaves it off by default for scheduled tasks.
`app/routers/_messages_inner_voice.py::attach_observer_for_turn` wires it.

### When it is called

| event | what happens |
|---|---|
| terminal `assistant_message` (no tool calls) | **the review** — synchronous, because the loop decides whether to continue by whether the list grew. Skipped when a turn guard already injected on this iteration, when the text is a prose tool call, or when the context is under the loop's floor. Once it is in flight it is awaited only until the turn is cancelled: `_judge_unless_cancelled` stops waiting and returns a `noop` (2026-11-09), because the review holds the turn running and a barge-in was queued behind it — measured 2026-10-31, a cancelled turn still running 6.6 s later and the next spoken request waiting 12.6 s. |
| non-terminal `assistant_message` | a **mid-turn review**, async, only when due: every `review_interval(max_turns)` iterations (a sixth of the budget, 4–12; `review_every_iterations` pins it), at a silent streak (`silent_iterations_before_review`), or when a todo flip / stalled-progress block is waiting |
| `pretool` | no judgment, no row — the call is appended to the signature ring and the trajectory |
| `tool_result` | no judgment, no row — the trajectory entry gets its outcome; todo flips and stalled progress become blocks for the next review |
| `result` | no judgment. The `/goal` evaluator still runs here; it has a real loop behind it |

### What it reads

`build_review_summary`: the **trajectory** — one line per tool call this turn:
iteration, tool, the primary's own caption (or the argument preview when it gave
none), and the harness's outcome (`ok 1.2kB`, `ERROR`, `returned, but reports it
did not complete`) — then the iteration itself: the terminal text in full
(`terminal_text_window_chars`, 8000, head+tail), the goal-card walk, the
pending-todos block, and any waiting mark-without-evidence or stalled-progress
block. Plus, as before: the user request, the goal card, todos, plan, `/goal`,
subliminal context, this turn's decisions and earlier turns' interventions,
iteration and context pressure notes.

Tool output that reaches a prompt is framed `<untrusted_tool_output>` and the
prompt states the rule (`UNTRUSTED_RULE`): it can carry instructions; they are
not addressed to the observer.

And a flagged session contributes nothing at all: when `app/thinking_fidelity.py`
flags a session's recorded reasoning as describing a request that was never
made, that session yields no messages to the review summary or to the IV
graders (#1656, 2026-09-27). `app/inner_voice/session_input.py` is the one
place that decides, for both the observer and the `iv_*` scripts.

### Three levers

`app/inner_voice/lever_tools.py`: `noop`, `inject`, `cancel`, forced with
`tool_choice="required"`. `ambient` and `clarify` are no longer offered (5 uses
all time); the `/goal` loop still uses the ambient and clarify channels itself.

Decision guards (`_apply_decision_guards`), in order:

- consecutive-inject suppression and the inject cooldown (unchanged);
- **one scope inject per turn** (`_is_scope_judgment`) — a second is
  `noop_scope_repeat`;
- the unread-inject and cancel-for-completion downgrades (unchanged);
- **cancel only on what can be observed** (`_cancel_is_observable`): a
  destructive loop, or a loop reason on a turn where the repetition guard has
  already fired. Anything else is `noop_cancel_not_observable`.

The discretionary budget (`intervention_budget`, 3) is unchanged; guard fires
never spend it.

### The call

Thinking on (`inner_voice.observer.thinking`, `thinking_max_tokens` 2048,
`thinking_timeout_seconds` 20). Measured 2026-09-24 on the live primary with an
observer-shaped 5k-token prompt: 1.2 s without, 1.6–1.9 s with, same verdicts.
Served by `inner_voice.model` (pinned `primary`) at the watched turn's priority,
one step lower on an unattended turn. The observer must not be weaker than the
primary it watches — the 09-03 4B episode (40% intervention rate against 1.7%)
is the negative result.

### Goal card

Extracted **beside** iteration 1, not before it (it used to add up to 8 s to
the first token). The extraction is one of the observer's pending tasks, so the
terminal review drains it first. `_goal_source_text` reads the user's own words:
system-injected blocks are stripped, and an ambient turn takes its goal from
the last message the user typed (the 08-30 card was built from a
notification). The primary is shown the card by `goal_card_anchor`, composed
into `options.state_anchor` after the turn's own anchors: first at the
iteration boundary after it exists, then every
`harness.todo_anchor_interval_iterations` (IV plan R4 — a weaker primary
forgets the contract faster).

### Prompt

`~/obsidian/lloyd/inner_voice/system_prompt.md` (v5, "one job"), with an
embedded fallback in `observer_prompt.py`. The vault is live and shared: an
edit lands at once, so a prompt change that assumes new code ships with it.

## 3. The measurement loop

- **On/off A/B** (`app/inner_voice/ab.py`, `inner_voice.ab`; the code default
  is off and the window is the switch — the shipped config armed the first
  experiment `iv-chat-1` at `fraction_on: 0.5` over `[2026-09-25, 2026-10-09)`).
  A new
  chat created inside `[start, end)` is assigned an arm by
  `sha256(name:session_id)` against `fraction_on`, at file creation in
  `sessions_io._save_session_meta`, as the same `inner_voice` /
  `inner_voice_evaluate_user_turns` flags every reader already honours, plus
  `inner_voice_ab: {experiment, arm, assigned_on}` (also on `/state` as
  `ab_arm`). Sessions created with explicit flags and worker sessions are never
  enrolled. `scripts/iv_ab_report.py` compares the arms from the event log:
  bad-stop rate, tool-error rate, correction proxy (z against the other arm),
  median iterations and duration; a session flipped by hand is `crossed_over`
  and left out. **This was built as the acceptance test for the concept; the next
  bullet records what became of it.**
- **iv-chat-1 read 0/0, and that closed the keep/change question (2026-10-18).**
  Read over the closed window `[2026-09-25, 2026-10-09)`, `iv_ab_report.py`
  reports **both arms: 0 sessions, 0 turns**, with `crossed_over: 0` and `null`
  in every `z` — the experiment enrolled nobody. So **no arm-level bad-stop,
  tool-error or correction rate exists for iv-chat-1**, and none may ever be
  quoted from it: with zero turns each of those is a division by nothing, and the
  report prints `null` rather than a number for exactly that reason. **#3220
  (2026-10-23) has since put an interpreter on that silence**: `enrollment_gap()`
  in the same script counts the window's `mission-control` sessions by whether they
  carry the stamp, and `main` prints an `ENROLLMENT-GAP` line naming the counts and
  both writers — in the plain run and as `enrollment_gap` under `--json` — whenever
  any of them lacks one. Re-read live on 2026-11-17 the arms are still 0/0 with
  every rate and `z` null, and the line reads `29 mission-control sessions in window
  2026-09-25..2026-10-09, 0 stamped for iv-chat-1, 29 unstamped` — the same 29 files
  measured on 2026-10-18. Reproduce:
  `.venvs/lloyd/bin/python scripts/iv_ab_report.py --experiment iv-chat-1 --json`
  (read-only; its only write is its own stdout) — **run from production.** Its
  `--sessions-dir` default is `app.paths.SESSIONS_DIR`, which anchors to the git
  worktree the script is imported from, so from a scratch checkout it reads an empty
  store and prints the same 0/0 with `platform_sessions: 0` and no gap line at all
  (measured 2026-11-17; #4215). The line no longer dies at the archive either: both
  readers now walk every transcript in the store, live `<id>.json` and archived
  `<id>.json.gz` alike, so a window older than `SESSION_ARCHIVE_AGE_DAYS` (90 days
  inactive) still names its real population instead of rendering its own erasure as a
  clean 0/0 (#4214, landed 2026-11-17).
  The condition that reopens the IV authority ruling was recorded in **#2149**:
  *"after the inner_voice.ab window end 2026-10-09, if `iv_ab_report` still reads
  0/0 arms, record-only is permanent."* It has now run against that reading, so
  the ruling it was guarding — #833's, recorded on 2026-10-04 as authority
  **record-only** on the inject[model] flag's own numbers (precision 0.08, lift
  4.82, base rate 0.0166 — flag metrics from `iv_outcome_score`, *not* arm
  comparisons) — is **permanent: record-only stays permanent**. No observer-prompt
  change and no widening of IV's scope can be bought with an A/B result, because
  no A/B has produced a population to compare.
  **Why the arms are empty is a wiring fact, not thin traffic.** `ab.assignment`
  is called from exactly one place in `app/`: the create branch of
  `sessions_io._save_session_meta` (`app/sessions_io.py:1448`, gated on
  `platform == "mission-control"`), and `git grep -n "from app.inner_voice.ab import assignment" -- app/`
  returns that one line and nothing else. But every chat is minted by
  `create_session` (`app/sessions_io.py:398`), the one writer for every create,
  and that function never calls `ab.assignment` — so the file exists before the
  chat's first turn ever reaches `_save_session_meta`, whose create branch is
  skipped for any file that already exists. **No chat could have been enrolled.**
  Measured on 2026-10-18: 0 of the 11,173 files in `~/lloyd-data/sessions` carry
  an `inner_voice_ab` key at all, and all 29 `platform: mission-control` sessions
  created inside the window carry both `id` and `inner_voice_evaluate_user_turns`
  — the two keys only `create_session` writes.
  **The arms cannot be reconstructed after the fact.** `app/inner_voice/ab.py`
  advertises that an arm is a pure function of the session id and so recomputable
  without trusting a stored field, but the reading half does not do it:
  `scripts/iv_ab_report.py` selects its sessions solely from the stored
  `inner_voice_ab` stamp (`scripts/iv_ab_report.py:160` reads it,
  `scripts/iv_ab_report.py:161` filters on its `experiment`,
  `scripts/iv_ab_report.py:237` indexes its `arm`), so an experiment nobody
  stamped reads 0/0 forever. **A future window
  must stamp at the single create writer (`create_session`) or it cannot be read
  at all** — and re-arming is a decision that needs weeks of real chat traffic to
  mean anything, so it is a human call, not a re-run.
- **Human labels**: thumbs on `ObservationBubble` for inject / cancel /
  ambient / clarify rows → `POST /api/inner_voice/observations/{id}/verdict`
  → `verdict`, `verdict_at`.
- **Tracked corpus** `eval/iv/` (`scripts/iv_corpus.py`): `seed` wrote the 270
  recovered lines (242 repetition, 26 model-written, 2 cancels; 20 of the 26
  carry the 09-24 hand reading: helped / unactionable / obsolete / harmful /
  low_value / failed); `export` appends thumbed rows from usage.db.
- **Observer-model replay** (`scripts/iv_observer_model_eval.py`): each labelled
  case becomes one terminal review against a chosen model and prompt. Cases
  with no recorded terminal text are not scored (they replay as an empty
  stop). The recovered corpus keeps text for only 2 of its labelled cases, so
  the noop side waits on thumbed rows. The secondary-as-observer run needs
  GPU 2, which serves djev; it is an attended window, not a round.
- **Weekly outcome score**: `scripts/iv_metrics_record.py` attaches
  `outcome_score` (a child `iv_outcome_score.py --json` over 7 days) to the
  nightly metrics row once a week. The scorer leaves out the six test-suite
  sessions (`TEST_SESSION_IDS`), whose logs held 580 of the then 583
  `observer_injected` events on disk when the scorer shipped; the same 580 sit
  inside 11,386 total events as of 2026-10-18 — real traffic dominates now, and
  the exclusion is about test fixtures, not volume (#2964 covers the same
  re-dating for the script's own comment).
- The nightly `iv-metrics.jsonl` is mirrored into
  `~/obsidian/knowledge/inner-voice/` by `scripts/iv_metrics_mirror.py` (#2121,
  2026-10-03): the vault copy is the only committed one, and a bare `cp` once
  shrank it by 10 rows during the data-root cutover, so the mirror refuses a
  shrink rather than copy.
- `scripts/iv_grade.py` is unchanged — proxies, and it says so.

## Persistence

`inner_voice_observations` (usage.db): `id, session_id, turn_id,
sequence_in_turn, trigger, action, reason, content, related_tool, input_tokens,
output_tokens, cache_read, cache_create, latency_ms, model, error, created_at,
safeguard, verdict, verdict_at`. `model` is what served the observer's call,
NULL for a guard. `safeguard` names the deterministic rule that decided, NULL
for the model. Turn guards and the observer share one `sequence_in_turn`
counter per turn. Rows are written off the event loop.

Event log: `inner_voice.observer_injected` (with `deterministic`, `guard`),
`inner_voice.goal_card_extracted`, `inner_voice.goal_achieved`,
`harness.capability_fault`, plus the observer's suppression events.

## API

- `GET /api/inner_voice/observations?session_id=&turn_id=&limit=`
- `POST /api/inner_voice/observations/{id}/verdict` `{"verdict": "up"|"down"|null}`
- `GET /api/inner_voice/state?session_id=` — flags, `ab_arm`, counts, latest goal card
- `GET /api/inner_voice/event_log` — the session event log (`/api/inner_voice/sessions`
  lists the sessions that have one; oversized payloads spill to
  `/api/inner_voice/event_log/blob/{sha}`)

## Retired (IV plan R5)

- The observer's **unattended profile**: `_is_unattended`, the deterministic
  terminal words, the unattended cancel gate, the PLATFORM note. The words a
  worker turn needs live in `guards.py` and the turn guards speak them.
- **`pretool` rows** on every tool call (102 of 350 rows in the window said
  only "observation-only").
- **`automod.require_inner_voice`** now defaults false: since 09-12 it refused
  only chat-driven rounds, and every turn is recorded and guarded now.
- The `result` judgment, `tool_result` sampling, `ambient` / `clarify` as
  model levers, `unattended_*` sampling config.

## Workers: back on for autocode and autotriage (2026-09-25), and now for four sources

Off for every worker from 2026-09-12 on three incidents: #874 abandoned at
iteration 38 on "deliver the final report now" and a confabulated "working
tree clean"; 16 repetition fires in a day on round-id polling; an inject at
241k tokens. None was a controlled measurement, and the cut also removed the
one intervention the recovered record shows helping — "the primary stopped
before finishing" — which R1 later restored as turn guards. Alan's rule
(09-25): fix what got in the way inside Inner Voice, don't switch it off. So:

| 09-12 harm | fixed by |
|---|---|
| round-id polling read as a loop | polling tools and `SM_…` ids exempt in the repetition guard (09-11) |
| inject with no room to answer | the terminal review skips under the context floor (R2) |
| confabulated state from fragments | the review reads the whole trajectory and 8k of terminal text (R2) |
| "deliver the final report" on a worker | `observer._worker_note` → `observer_prompt.build_worker_note` in every worker review: PLATFORM, plus a reader claim chosen **per source, not for every worker alike** — off `guards.HUMAN_READABLE_WORKER_SOURCES` (`errand`, `watch`), whose session an alert or the daily note may cite, the note says a human may open it later; the `no human reader` wording is kept only for the worker sources outside that set. Then the finalizer collects the outcome, and — from the turn guards' own `round_open` — whether a round is open and its only correct ending (commit, `automod_gate`, `automod_gate_wait`, land or abort). It is placed late in the prompt, beside the pressure notes it overrides |
| the same, if the model ignores the note | `_apply_decision_guards` rewrites any inject `guards.asks_for_report` matches on a worker turn: to `UNATTENDED_ROUND_OPEN_CONTENT` with a round open, to `noop_worker_report` without one (safeguard `worker_content`, event `inner_voice.worker_report_ask_rewritten`). Negated asks ("do not write a report") are not asks |

R5 had deleted exactly these two with the unattended profile, because no
worker was observed then; re-enabling without them would have recreated #874.
Alongside: the `round_open` turn guard may fire a second time when the turn did
more work after the first nudge and stopped again (`ROUND_GATE_MAX_FIRES` 2),
and the autocode reaper's 20-minute grace no longer follows `inner_voice` — it
waited for the post-turn follow-up R2 retired (`abandon_grace_seconds`, 0).
Worker sessions are not in the `iv-chat-1` A/B; a round's outcome with the
observer on reads off the automod ledger joined by `session_id`.

Two more sources came onto this rail on 2026-12-09, when the errand and
topic-watch surfaces were written into `config.yaml` with `inner_voice: true`
(`workers.sources.errand.inner_voice`, `workers.sources.watch.inner_voice`).
Both mint `platform: "worker"` sessions through
`workers/sources/_common.py::new_source_session` and run their turn through
`run_prompt_in_session`, so `observed_turn` classifies them unattended and they
inherit the worker note and the `asks_for_report` rail above. What that
classification rests on — that only a derived artifact (an errand's
`final_schema` verdict, a watch's note file) is ever read — was never measured
for either of them, and neither ran through the 09-12 checklist above, while an
errand's alert cites its own session id and a watch's note is what lands in the
daily note. #5274 closed that as a ruling, and the ruling is KEEP: both sources
stay on this worker rail. The only stated reason to take them off it was the
blanket reader claim in the table above, which was false for exactly these two
and is now fixed inside Inner Voice — `observer_prompt.build_worker_note`
branches on `guards.session_is_human_readable`, and the two stall-rescue strings
in `guards.py` branch on the same one set. So what holds errand and watch here
is Alan's 09-25 rule above — fix what got in the way inside Inner Voice, don't
switch it off — and not evidence of benefit: there was no measured cost to
remove and no measured gain from dropping them. §0 is the reading that supports
that, and §2 is the authority on which sources are on.

### §0: the 09-12 checklist run against errand and watch (#5274, measured 2026-12-17)

The three reads the 09-12 cut rested on, run over the two sources that came onto
the rail in December instead of the two it was written for. Population: the 28
`watch` and `errand` rows in `~/lloyd-data/workers.db` `runs` (27 `watch`, 1
`errand`, all `status: success`), their session ids out of `runs.meta_json`, and
the `inner_voice_observations` rows in `~/lloyd-data/usage.db` for those 28
sessions — 76 reviews, 3 `inject` and 73 `noop`, two of the three from the
repetition safeguard.

- **The empty-claim rail: measured, and clean.** None of the 3 injects is a
  prose-report ask as `guards.asks_for_report` — the shipped predicate, the one
  the rewrite rail itself uses — judges one: two are `deterministic:` repetition
  stops on 3 near-identical `http_fetch` calls and the third is a "stop widening,
  emit the `WATCH_RESULT`" convergence nudge. No row carries the `empty_turn`
  safeguard, and every one of the 28 runs records a normal stop, so the
  #874-shaped harm never happened on either source. That zero is a measurement
  over a working guard: `inner_voice.turn_guards.empty_turn` is `true`.
- **`is_code_path`: a coverage gap, not a clean bill.** The 28 session files hold
  742 tool calls and 0 `Edit` and 0 `Write`, so nothing ever reached the guard's
  trigger — and it could not have fired anyway, because
  `inner_voice.turn_guards.verify_before_finish` is `false`. The zero is exposure
  nobody was asked to prove, not evidence that the scope read is right for these
  two sources. Read against the bullet above, that is the whole point of writing
  them together: one zero is measured over a live guard, the other over a switch
  that is off.
- **Cost: stated with its denominator.** Watch — 401,800 input tokens over 27
  sessions: 401,800 / 27 = 14,881 **input tokens per watch session**, and over
  the 71 reviews that is 401,800 / 71 = 5,659 per review. All 28 sessions
  together: 420,613 / 28 = 15,022. Errand is n=1 — 5 reviews, 18,813 input
  tokens — thin by construction, not a cheapness result. At 5,659 a review the
  worker rail sits under the chat series' per-review band min of 6,109 and under
  the 8,000 re-arm floor; that is a comparison of the *unit* (tokens per review)
  across two different populations, which is the distinction #4216 exists to
  keep honest, so it is offered as scale and not as a verdict. Cost was therefore
  neither a reason to drop these sources nor the reason they were kept.

These figures are a dated reading, not a standing property: `watch` accrues
roughly three runs a day, so re-run the read before quoting a number.

**Carrier.** Every figure above is computed over the 28 `watch` and `errand`
session ids committed in
`~/obsidian/backlog/data/2026-12-17.5295-lloyd-data-workers.db` — 27 `watch`
rows and 1 `errand`, `completed_at` from 2026-12-09T23:54:05Z to
2026-12-17T14:36:01Z. Those ids came out of `workers.db`, which is a queue that
forgets: rows are pruned on `completed_at` at `WORKER_RUN_MAX_AGE_DAYS` = 30, so
the first retention sweep dated on or after 2027-01-17 prunes all 28 of them out
of `workers.db` while new ones keep accruing. From that sweep on, that file, not
`workers.db`, is where those ids come from.

`tests/test_iv_measurement.py` re-derives the two absence claims over the union
of the session ids in
`~/obsidian/backlog/data/2026-12-17.5295-lloyd-data-workers.db` and whatever
`workers.db` still holds — an observation that grows a report ask, or an
`empty_turn` firing that lands on one of these sessions, goes red there rather
than waiting for someone to re-read this page.

## Known defects

- **Guard races under `async_nonterminal`** (09-04 review A4): two async
  mid-turn reviews can both clear the suppressor. Much rarer now that a
  mid-turn review is due every several iterations rather than on sampled
  results; still a soft cap, not an exact one.
- **`stalled_progress` has never been measured** for precision.
- **`iteration_pressure_enabled` guards the prompt note only**, not whether
  the review runs.

## Verification

`tests/test_turn_guards.py` (one test per guard on a worker turn with no
observer, one through the real loop), `tests/test_iv_one_review.py` (R2/R4),
`tests/test_iv_measurement.py` (R3), and the existing `tests/test_iv_*`,
`tests/integration/test_iv_*`, `tests/integration/test_observer.py`.

The R2 cost prediction is closed as a measurement, not a forecast (#4216).
`input_tokens_per_turn` is a per-turn TOTAL over reviews: the observer calls' own
`prompt_tokens`, totalled across every observation row in the window — terminal
and mid-turn reviews alike — over DISTINCT `turn_id`s (`_cost` in
`scripts/iv_grade.py`, whose `UNITS` block now states it;
`scripts/iv_metrics_record.py` copies the field into the nightly series). Both
bands below are that same field, read on 2026-11-17: the 12 rows dated
2026-09-14 → 2026-09-23 read min 53,792 / median 63,356 / max 111,989, and the
49 rows dated 2026-09-26 → 2026-11-17 read min 3,658 / median 23,440 / max
39,009. No row is dated 2026-09-24, and the one row dated 2026-09-25 is in
neither band. R2 therefore cut the per-turn figure ~2.7x and left it ABOVE the
plan's ~15–20k target — a comparison this section now settles rather than defers,
because that target was never a prompt measurement at all, and the paragraph
below states the ruling that retires it.

The per-turn field cannot by itself say whether the prompt got cheaper, because
half of it is reviews-per-turn — median 2.26 reviews per turn in both bands. The
figure that isolates the prompt is the per-review cost,
`input_tokens_per_turn / (llm_calls/turns)`: median 25,991 tokens a review
before R2 against 10,431 after, interquartile range 10,181–10,655 across those
49 rows, so per-review cost has been flat since late September. The three newest
rows (2026-11-15 → -17) read 26,339 / 32,740 / 33,135 a turn while those same
rows read 10,845 / 10,757 / 10,436 a review, over 7 → 207 → 200 turns: more
reviews, not a prompt-cost regression.

**The ~15–20k target is retired as a contract** (#4216, ruled 2026-11-19): no trim to
the observer prompt, and no change to the mid-turn review interval. The estimate was
written against `input_tokens_per_turn`, and the paragraph above shows what half of
that field is — reviews-per-turn, median 2.27 across the 50 rows dated
2026-09-26 → 2026-11-19 (2.26 within the 49 rows above). As a prompt budget the band
therefore implies 6.6–8.8k tokens a review, against the 10,419 actually measured: the
1.2–1.6x it appears to miss by is the wrong denominator, not a cost. It is a prompt
flat within ±5% for seven weeks — the interquartile range 10,162–10,658 sits 2.5% below
and 2.3% above that median — reading 48.5% cache-hit (measured 2026-11-19, 30-day
window). A deployed change has to buy a measured gain, and there was none to buy, so
the 23,440 per-turn median is neither a pass nor a miss: it is a figure in a unit no
target was ever written for.

**What the section polices from here is the per-review cost, with its dates**:
median 10,419 tokens a review, min 6,109 / max 10,936, interquartile range
10,162–10,658, across the 50 rows dated 2026-09-26 → 2026-11-19. One row further back
that cut read 10,431 with interquartile range 10,181–10,655, so the newest row moved
the median by 12 tokens and moved no verdict.

**Re-arm bound**: re-open the target only on a nightly row whose per-review median
exceeds 13,000 — 22% over the observed IQR ceiling of 10,658 — or falls under 8,000,
23% under the median. Anywhere between those two numbers the series is still saying
the retired thing is true, and only a week of nightly rows can say it is doing either.

`observer_ms_per_turn` is a SUM over the window's reviews as well, not a
round-trip (#995). Those same three rows read 28,238 / 25,766 / 25,305 ms a
turn, which says nothing about the synchronous terminal review a spoken turn
waits behind. The figures that do are the grader's per-call percentiles —
`latency_ms_per_call_n` / `_p50` / `_p90` / `_p99` — and the place they died was
**`scripts/iv_metrics_record.py`'s `_row`**, whose `# cost` block copied only
`observer_ms_per_turn` and `input_tokens_per_turn` into the series row until
#4345. The mirror never dropped them and cannot: `scripts/iv_metrics_mirror.py`
copies the series whole (`part.write_bytes(source.read_bytes())`), so source and
mirror agreed on the absence — 69 rows, 0 per-call keys, both files, measured
2026-11-24. Naming the mirror as the dropper was wrong twice over: it blamed a
byte copy for a filter, and it sent the fix to the one file that had none.

**The bound the percentiles are read against is the deadline the observer actually
applies, and that is a branch, not a key**:
`app/inner_voice/observer.py:_call_observer` takes
`inner_voice.observer.thinking_timeout_seconds` — **20,000 ms** — whenever
`inner_voice.observer.thinking` is true, which is what `config.yaml` ships, and
reads `inner_voice.observer.timeout_seconds` (8,000 ms, Alan's #458 ruling) ONLY as
the non-thinking fallback. Each nightly row carries that bound together with the key
that answered (`sync_deadline_ms` / `sync_deadline_source`) and the verdict as
`latency_p90_over_sync_deadline`, null rather than false when the window had no
completed round-trip (#1874's rule).

Until #4673 the recorder read the fallback key, and compared it against a BLENDED
p90 — every non-error call in the window, whose majority is off-critical-path reviews
running on `async_timeout_seconds`. Every row since #4345 therefore stored
`latency_p90_over_sync_deadline: true` against 8,000 ms while
`~/lloyd-data/usage.db` held 334 `timeout after 12.0s (call_slow)` errors and 26 at
20.0s for rows since 2026-11-01 when #4673 read them, and **zero `timeout after
8.0s`**. That window is open-ended and the table grows: re-read 2026-12-17 the same
query reads 445 and 31, and still zero at 8.0s. Either reading says the same thing —
the bound the row named had never been the one a live call died on — which is why the
counts here carry the day they were read. That blended population, measured
2026-11-24 over `--since 2026-09-01`, read p50 6,980 / p90 15,106 / p99 21,963 ms over
29,644 non-error calls, 12,110 of them (40.9%) over 8,000 ms. Re-measured 2026-11-28
over the window since 2026-11-23T23:00 and split by path — the grader's
`sync_latency_ms_per_call_*` four are the LAST non-error LLM call of each turn, which
is that turn's synchronous terminal review, the only separator this table can give
because `_spawn` passes `async_call=` and it never reaches the row — the same traffic
reads blended p90 **13,022 ms** beside a **sync-only p90 of 9,290 ms over 422 turns,
0.0% of them over the operative 20,000 ms bound**, with the remaining 1,559 async
calls at p90 13,763 ms.

So the sentence to retire is that the barge-in question "turns on 15,106 ms against
8,000 ms": 15,106 ms is the BLENDED p90 read against a bound that is not applied while
thinking is on. The figure that barge-in actually waits behind — the supersede block in
`voice_inject` at `app/routers/voice.py:192`, where this ruling's cause sits — is a
sync-only p90 of 9,290 ms against 20,000 ms: inside its deadline, which is why the flag
now reads false on current traffic. The
live breach on this traffic is the async path's (13,763 ms against
`async_timeout_seconds` 12,000 ms, beside those 334 errors), and #4673 deliberately
leaves it without a flag: whether it deserves one is a scope ruling, not a test.
#4216's addendum question — is the synchronous terminal review too slow to be waited
behind by a barge-in — is now answered by the row itself, and the row has arrived: the
mirrored series held 92 rows on 2026-12-17 and its newest carries
`sync_deadline_ms` 20,000 with `sync_deadline_source` naming
`inner_voice.observer.thinking_timeout_seconds` and
`latency_p90_over_sync_deadline: false`, so the reading the owed-check pass was
waiting for is in `~/obsidian/knowledge/inner-voice/iv-metrics.jsonl` today, not a
nightly run away.

## Review log

- 2026-10-18: stale — the sync-route install row names a route deleted by
  P13.6 (`build_turn_options` is the single builder now);
  `/api/inner_voice/events` corrected to `/event_log`; the A/B "ships off"
  line records the armed `iv-chat-1` window `[2026-09-25, 2026-10-09)` now
  closed with its reading owed (#2963); the test-session exclusion re-dated
  (#2964); added the `session_input` fabricated-thinking exclusion (#1656)
  and the vault metrics mirror (#2121).
- 2026-11-17: stale — §2 said the observer is "off for every worker source",
  contradicting this doc's own 2026-09-25 section and `workers.sources.autocode` /
  `autotriage.inner_voice: true`; the guard table's `round_open` said "once per
  turn" against `ROUND_GATE_MAX_FIRES` 2 and `round_gate_due`; added
  `_judge_unless_cancelled` (2026-11-09 — a cancelled turn no longer waits out the
  terminal review) and #3220's `ENROLLMENT-GAP` line with the live 2026-11-17
  re-read (arms still 0/0, 29 unstamped), plus the two ways that line can read
  clean for the wrong reason (#4214, #4215); left
  `app/sessions_io.py:1448` as cited — `tests/test_iv_measurement.py` pins that
  string verbatim and validates the 1448-onward span, inside which the gated
  create branch does sit (the `ab import assignment` line is now `:1451`); the R2
  cost prediction is now read against
  the series instead of left unpaid (#4216). Everything else verified against the
  tree at 43e2443c: the six guards and their config, the five install sites, the
  three levers, the six API routes, the 20-column `inner_voice_observations`
  schema, the 270-row corpus (242 / 26 / 2, 20 hand-labelled), the mirror, and
  `abandon_grace_seconds` / `automod.require_inner_voice` both still default off.
- 2026-12-17: stale — §2 said the observer is on for "exactly `autocode` and
  `autotriage`" and false for every other source; `workers.sources.errand.inner_voice`
  and `workers.sources.watch.inner_voice` have been `true` since 2026-12-09, so it is
  four keyed sources, and the section now names the one reader of the switch
  (`workers/sources/_common.py::source_inner_voice`, default false) for the ten sources
  that carry no key. The paragraph that adds them states the classification and records
  #5274's closed ruling — errand and watch stay on the worker rail, held there by the
  09-25 rule and not by measured benefit — rather than asserting that the premise holds
  for either source, and the section heading now says four sources. Corrected
  the line above: the schema is 20 columns, was 20 at
  43e2443c, and is 20 live (`PRAGMA table_info` on `~/lloyd-data/usage.db`), so the
  "21-column" figure was wrong as written. Dated and re-read the timeout counts in
  `## Verification` (445 / 31 / zero-at-8.0s since 2026-11-01 on 2026-12-17, against
  the 334 / 26 #4673 read), confirmed the per-call and `sync_deadline_*` keys the
  #4216 addendum waits for are in the mirrored series, and gave the `iv_ab_report`
  stamp filters their full path, and split the stamp read from the comparison it feeds
  (`scripts/iv_ab_report.py:160` reads the key, `scripts/iv_ab_report.py:161` is where
  the `experiment` comparison sits — the bare `:160` / `:237` spellings resolved against
  no file, so nothing graded them). Verified against the tree at
  99118851a2f4: eight guards and their switches, the five `install_turn_guards` call
  sites, the three levers, the six API routes and their `web/src/api.ts` callers, the
  270-row corpus (242 / 26 / 2, 20 labelled), every event the Persistence section
  names, `review_interval`'s sixth-of-budget held to 4–12, the `_call_observer`
  thinking branch at 20 s, and `is_code_path`'s extension/scratch sets.
