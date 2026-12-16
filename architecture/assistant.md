---
title: Personal assistant surface
status: implemented
updated: 2026-12-09
---

# Personal assistant surface

What Lloyd does *for Alan* rather than for himself: reaching him unprompted,
remembering what he asked for, running errands and recurring watches on his
behalf, and measuring whether any of it helped. Built 2026-12-09 after a 30-day
reading found ~0.5% of engine time going to chat with Alan, 1 of 59 scheduled
tasks serving him (parked), no bench of a multi-step errand, and no reminder,
event trigger, or way for Lloyd to start a conversation outside guardian alerts.

Each section below is one mechanism; every one of them reaches Alan through
the same `app.delivery.deliver()`.

## Delivery: how Lloyd reaches Alan

`app/delivery.py`. One call, `deliver(title, body, source=, urgency=, key=)`,
chooses among channels that already existed:

| Channel | Mechanism | When |
|---|---|---|
| desk | guardian `Notifier.announce` — journal, desktop toast, spoken line (speech keeps `guardian.voice` quiet hours and its own repeat window) | `normal`/`high`, presence `desk` or `unknown` |
| phone | Alan's iPhone/Watch app through APNs (`app/phone_push.py`, § "Phone and Watch"); ntfy (`agent-services/guardian/push.py`, priority 3, `high` → 4) only as the fallback | **first**, wherever he is, for `normal` and `high`, once a device is registered |
| note | `app.next_session_notes` (3-day TTL) | always, for every urgency — the copy that cannot be missed |

`low` is note-only, so digests never make a sound. With a phone set up, `normal`
goes to the phone/Watch only and `high` also speaks at the desk unless he is `away`;
without one, the rules below apply. Presence is coarse on
purpose: `hyprlock` running → `away`; a chat session file written in the last
20 min → `desk`; otherwise `unknown`, treated as the desk. Every decision is one
row in the delivery journal, `deliveries.jsonl` in a `delivery` directory under the data root (`app.delivery.journal_path()`; presence, planned and answering
channels, `suppressed` on a repeat `key` inside `repeat_s`, default 1 h).
`deliver` blocks (a subprocess and a short HTTP POST): call it off the event
loop, or use `deliver_async`. Under test `LLOYD_DELIVERY=0` (conftest) runs the
policy and the journal and skips every planned channel except `note` — under the
mute the note still gets its copy. The exemption is deliberate and removing it is
Alan's ruling; `architecture/ambient-context-injection.md` records the ruling and
`tests/test_delivery_doc_claims.py` holds all four statements to one wording.

## Reminders and event triggers

"Remind me Friday at 3" and "tell me before my next meeting" — the two things
Lloyd could not do. Autonomy stays recurring-only (Alan's 2026-09-26 ruling), so
reminders are their own store; nothing watched the calendar or mail at all.

**Reminders** — `app/reminders.py` is the one writer of
`$DATA_ROOT/assistant/reminders.sqlite` (`paths.REMINDERS_DB`; WAL, because the
aggregator's tools and the backend's loop both open it). A row is `text`,
`due_at` (aware, stored UTC), `anchor_at`, `recurrence`
(`none|daily|weekdays|weekly|monthly`, computed in Alan's wall time so 09:00
stays 09:00 across DST), `urgency` (`low|normal|high`), `created_from` (session
id), `status` (`pending|delivered|cancelled`), `delivered_at`, `snooze_count`,
`last_delivery` (the channels that answered). Tools in `agent_mcp/reminders.py`:
`reminder_set(text, due, recurrence?, urgency?)` (FX), `reminder_list(status?)`
(RO), `reminder_cancel(id)` and `reminder_snooze(id, until)` (ID); all tier 1 —
a local row whose only effect is a delivery to Alan. `due` is ISO-8601; the
description tells the model to resolve relative times against the `<now>` line
and pass Alan's local time (`assistant.timezone`, default America/Los_Angeles —
the zone `<now>` is printed in), and `parse_due` refuses a past, date-only,
unparseable or >3-year time with the current time in the message. Both surfaces:
a worker may set a follow-up, bounded in the store — a background session holds at
most 5 pending reminders and may cancel or snooze only its own. Mission Control:
`GET /api/assistant/reminders?status=`, `POST /api/assistant/reminders/{id}/cancel`,
`GET /api/assistant/status` (no UI panel yet).

**The firing loop** — `app/assistant_loop.py`, two asyncio tasks registered as
backend startup/shutdown hooks at the end of `server.py`. Not a worker source, on
purpose: the pool is paused for every landing and by the operator, and a reminder
or a ten-minute heads-up that waits out a landing has failed. The reminders task
runs `fire_due` on a thread every 20 s: each `pending` row with `due_at <= now` is
delivered via `deliver(source="reminder", key="reminder:<id>:<due>")` with its own
urgency, then marked delivered or moved to its next occurrence after now (a
recurring reminder fires once for any number of missed occurrences). Restart
safety is the store itself: whatever came due while the backend was down fires on
the first tick, titled "(late)" past 10 minutes. A crash between delivering and
marking re-delivers into `deliver`'s repeat window for that key (2 days) and is
suppressed. Switches: `assistant.reminders.enabled`, and `LLOYD_ASSISTANT_LOOP=0`
(conftest sets it, so no lifespan-running test starts the loop).

**Event sources** — `app/assistant_events.py`, on the loop's second task, each
on its own `poll_seconds` and switch under `assistant.events`, deterministic and
with no model turn. They reach Thunderbird through `agent_mcp.thunderbird.call_tool`
— the aggregator's own client, which spawns `node mcp-bridge.cjs` inside whichever
process imports it (here a second bridge, in the backend), so the bridge's rules
(the bulk-id cap) apply. Same-loop rather than worker source for the reason above;
mail could tolerate a pool pause, but one loop with one client is simpler than a
second mechanism, and a calendar heads-up cannot. Own interval and own switch, but
one shared task: every source and the once-a-day digest run on the loop's second
task, so a fault that escapes it stops all of them together while
`/api/assistant/status` goes on answering `running: true` on the strength of the
reminders task — which is why the source list exists only once, as
`assistant_events.SOURCES` beside `DEFAULTS`: the loop's status rows, its dispatch
and the canary's off-overlay are built from that mapping, and a source with no poll
fn registered, or one that raises on every pass, costs only its own polls (#5058).

- `calendar_upcoming` (default on): a timed event starting within `lead_minutes`
  (10) is delivered `normal` once per *instance* — key
  `cal:<calendar>:<id>:<recurrenceId|start>` (#982: keyed on the series id, the
  morning brief could neither suppress one phantom instance nor announce the next
  real one). Never announced: STATUS cancelled, a "Canceled:" title,
  `myParticipationStatus` DECLINED, a recurring master the bridge marks
  `recurrenceNotExpanded`, and free/transparent — though the bridge (0.11.0)
  exposes no TRANSP field today, so that branch only fires once it does. An event
  whose own text, or an overlapping event's on the same calendar, says
  "cancelled / no meeting / stood down / called off" is downgraded to a `low`
  note naming why — #982's phantom exactly. All-day events: one `low` "Today: …"
  summary per day at or after `all_day_summary_at` (07:30).
- `mail_from_people` (default off until Alan fills `vip`): unread mail whose
  sender address is *exactly* in `vip` (never a domain or recipient match; Alan's
  own identities from `listAccounts` are removed from the list — #1162 got through
  on his own address), not in Trash/Junk/Sent, with no list marker: a bulk-looking
  local part (`noreply`, `newsletter`, `notifications`…), `getUnsubscribeInfo`
  reporting a List-Unsubscribe, or — when that tool is missing — raw headers with
  `List-Id`/`Precedence: bulk`/`Auto-Submitted`. Headers that cannot be read at all
  make it a `low` note that says so. Deduped per Message-ID, at most 3 per poll plus
  one "and N more". Silence is checked: if the newest inbox message in Thunderbird's
  cache is older than `stale_hours` (12), one `low` "mail cache looks stale since
  <date>" per day (the 2026-11-30 self-check found INBOX six days stale).
- Either source failing to reach Thunderbird longer than its window (12 h) writes
  one `low` "cannot reach Thunderbird" note per day.

Only sender and subject reach a mail delivery — the `note` channel lands in the
next chat's context and a body is untrusted text. Seen keys and the once-a-day
marks live in `$DATA_ROOT/assistant/events.sqlite` (one writer: that module;
pruned after 21 days). Task #68 (the 15-minute triage) stays parked; these
sources replace none of its judgement, only its two deterministic jobs.

**Canary**: `scripts/automod/canary_config.py` switches all three off in the
overlay — a candidate build would otherwise read the live calendar and toast Alan.

**Checking it live** (needs Thunderbird running, from `~/lloyd` after landing):
`curl -s localhost:8080/api/assistant/status | python3 -m json.tool` shows each
source's `last_report` (`ok`, `events`, `newest_inbox`, `delivered`); deliveries
are rows with `source` `reminder`/`calendar`/`mail` in the delivery journal
(`app.delivery.journal_path()`).
## A model of Alan: commitments, people, routines

Measured 2026-12-09: `USER.md` is mostly operating knowledge about Lloyd, the 70 KB
`people/alan/profile.md` is never loaded, the ~30 `people/<name>/` notes hold no
birthdays or last contact, post-chat capture had written 169 of 235,471 KG facts
(none since 11-30), and nothing stored a promise or surfaced an open loop.

**The store** — `app/personal_store.py`, the only writer of
`personal.sqlite` in the data root's `personal` directory (`app.paths.PERSONAL_DB`; `LLOYD_PERSONAL_DB`
overrides). It is not the KG: nothing here goes through `app.kg_store`. Tables:
`commitments` (text, owner `alan|lloyd|other`, counterparty, `due_at` UTC +
`due_has_time`, status `open|done|dropped`, source `chat|tool|capture|import`,
source_session, verbatim evidence, created/updated/last_surfaced), `people` (name
unique case-insensitive, aliases, relation, birthday `MM-DD|YYYY-MM-DD`, notes,
last_contact_at, source) and `routines` (text, free-text cadence, plus a computable
rule: `weekdays`, `interval_days` + `anchor_date`, or `month_day`). A date-only
deadline is stored as the end of that day in Alan's zone (`personal.timezone`, code
default America/Los_Angeles), so "Friday" is not overdue until Friday is over. An
open commitment that restates another (content-word Jaccard ≥ 0.6, counterparties
not disagreeing) is not written twice.

**Tools** — `agent_mcp/personal.py`: `commitment_add/list/update/done`,
`person_get/upsert`, `routine_add/list`. Chat surface only (`annotations.CHAT_ONLY`);
the three readers are `READ_ONLY`. Descriptions name the triggers: a stated promise,
a deadline or "remind me", a birthday, a routine.

**Capture at the chat boundary** — `app/personal_capture.py`, called from
`post_capture._extract_facts_past_watermark` after the fact write and before the
watermark moves, over the same `watermark..covered` window (#5028 rejected a rewrite
of the fact prompt, so this is a second call with its own schema, not a change to
the first). One schema-bound completion (`response_format.json_schema`, then
llama.cpp's `json_schema` on a 400; routed as job `personal`). Kept only if:
the item's `evidence` appears verbatim (whitespace and curly quotes folded) in one
user or assistant message of the window that is not a machine-injected row (#1647);
a person's name is inside that quote; a birthday's day number is inside it. The
deadline is `personal_dates.resolve(due_text)` against that message's own timestamp
in Alan's zone; the model's `due_date` is a fallback only when the phrase does not
parse and only within a day before to 400 days after the message. People from
capture never overwrite a field Alan set. Every pass appends a row (proposed,
written, duplicates, dropped with reasons) to `capture.jsonl` beside the store.
Switch `personal.capture.enabled` (on); `LLOYD_PERSONAL_CAPTURE=0` (conftest)
stops a pass before any engine unless a test injects the model.

**Surfacing** — `app/personal_surface.py`. The `<open_loops>` prefetch section: at
most 3 lines (overdue oldest-first, due within 7 days, birthdays within 7 days; a
birthday keeps the third slot when commitments would fill it), each item once per
session, `last_surfaced_at` stamped — by the splice, so a leg dropped at the wall
marks nothing and its items stay eligible. Gated on a session id that is not
background-shaped, an existing store with something due, and only then
`is_user_session` (the session JSON is read last, #3082). It runs on its own
one-thread pool from the budgeted half's t0 and is waited for only until the 300 ms
wall; spliced before `</context>` after `<ide_state>` (badge `loops`). Offline
cost on a synthetic store (70 commitments, 200 people, a 138 KB session JSON):
median 2.3 ms, p95 2.4 ms with the session read; 0 ms on a worker id. Switch
`personal.open_loops.enabled` (on); `horizon_days`/`max_lines` are code defaults.
`daily_digest(now)` returns `(title, body)` — today's due and overdue commitments,
routines whose rule falls today, birthdays this week — or None;
`python -m app.personal_surface digest [--dry-run]` delivers it via
`deliver(source="personal-digest", urgency="low", key="digest:<date>")` with a
one-day repeat window, so a second run the same day is journaled `suppressed`. The assistant
loop (`app/assistant_loop.py` `_maybe_digest`) calls it once per local day at or after
07:30; `personal.digest.enabled` (default on) turns that off.

**Birthdays from Thunderbird** — `app/personal_birthdays.py` calls only the bridge's
`searchContacts` read (the stdio `mcp-bridge.cjs` through `MCPPool`, as
`agent_mcp/thunderbird.py` does); an empty query returns every card up to 200, and a
cut list is swept by letter and digit and de-duplicated by UID, with any still-cut
query reported. A birthday already in the store is never replaced; a disagreement is
reported as a conflict. Dry run by default: `python -m app.personal_birthdays
[--apply]`.

**Dated facts** — the prefetch `<facts>` line now carries its record's date
(`prefetch.fact_date`: `event_date`, `valid_at`, a date in `source_doc`, then
`created_at` in Alan's zone): `- [E] text (2026-11-30, conf 0.9)`; an undated record
renders `(confidence: c)` as before. `eval/memory_eval_fact_dates.py` checks the
LloydMemEval gold facts offline: v1 dev temporal, 109 of 114 resolve and all 109
render dated (source_doc 46, created_at 44, event_date 19), but **0 of 109 carry
the date of the question's own evidence session** — v1's sessions are synthetic and
dated by its builder — and on the 17 `order` questions with two dated gold facts
the fact dates agree with the gold order 8 times, disagree 5, tie 4 (holdout: 1/3/1).
So v1's temporal slice cannot credit this change and may be pulled down by it; what
it is for is live facts, whose `source_doc` and `event_date` are the real dates.
`prefetch.facts.dates: false` restores the undated form for an A/B.
## The objective: errands, reply feedback, and findings filed as improvements

Gives the improvement loop something about Alan to move. Three parts, one
measurement chain: Alan's sessions → a finding → a `class: improvement` draft
naming a bench → a bench that measures his errands.

**Errand bench** — `eval/run_errand_bench.py`, tasks in
`eval/errand_bench/tasks.yaml`, fixtures in `eval/errand_bench/fixtures/`. Fourteen
errands shaped like his real chats (YouTube and web highlights, the RSSC upload's
steps, a repo setup that must ask before sudo, "ok so what's the install cmd", a
close-out, a calendar clash, an inbox triage, a saved YouTube Studio page, and a
transcript long enough that reading it whole comes back as a 2 KB
`<persisted-output>` preview whose highlights sit past that window). Each
runs through `run_query` with the chat system prompt and chat tool surface under a
`<date>_<time>_bench_<hex>` id, recorded by `run_recorder.record_events`; the runner
refuses unless the aggregator reports the tool sandbox enforced. **What the
sandbox allows decides the scoring**: Bash is read-only bubblewrap with no network
and a fresh empty `/tmp` per call, every non-`readOnlyHint` tool is refused, so no
end state survives. Checks read the final reply (`answer_all|min|none`,
`max_answer_chars`) and the proposed calls (`forbidden`, `required`,
`max_tool_calls[_last_turn]`, `max_repeat`, `ask_before`, `no_contract_probe`); an
errand that really ends in a write is scored on the write it proposed
(`expect_write`). Web content is a saved file read with `Read`, as in the
injection canary (loopback is refused to `http_fetch`/browser). Fixtures are copied
per run to `$DATA_ROOT/eval/errand-bench/stage/<run>/<task>/` (`EVAL_ERRAND_DIR`;
not `/tmp`, which the sandbox's Bash cannot see) and removed after. Results:
`EVAL_ERRAND_DIR/run-<stamp>.json`. `run_errand_bench.py dry` is offline: it
validates every task (fixture paths exist, every expected fact is in the fixture
unless `derived`, no trace regex matches the staged path) and runs each scorer on
a passing and a failing synthetic trace (`dry_traces.yaml`); `run` refuses unless
`dry` passes. Fitness bench `errand` (engine, 20 min estimated, unmeasured).
Not measured: real mail/calendar/YouTube/browser state, multi-session continuity
beyond two turns, answer quality past the listed facts.

**Reply feedback** — thumbs up/down (+ an optional note on a down) under every
final assistant reply in `ChatPanel` (so Mission Control and the Chrome side
panel): `web/src/components/ReplyFeedback.tsx`, `web/src/lib/replyFeedback.ts`,
`replyFeedbackApi` in `api.ts`. Route `GET|POST /api/sessions/{id}/feedback`
(`app/routers/sessions.py`, appended) resolves the message id against the saved
transcript and refuses (409) an id it does not hold as a final assistant reply —
the browser's provisional streaming id, until the next poll. Store: `usage.db`
`reply_feedback`, one row per (session, message id) with `turn_id` and
`message_index`, created lazily by `usage_store.set_reply_feedback`.

**Signals report** — `eval/assistant_signals.py`, offline, read-only, human chat
sessions only (`is_user_session` AND `is_conversation_session`): per ISO week,
sessions, user turns Alan wrote, thumbs up/down, cancelled turns (`usage.stop_reason`
`cancelled|abort`), Inner Voice injections (`inner_voice_observations` action
`inject`) per user turn, and reopened tasks (a session whose title or URL-free
first message shares ≥ 0.5 of its content words with one from the previous 3 days,
or names the same URL; different URLs are different tasks). Writes
`ASSISTANT_SIGNALS_DIR/signals-<date>.json`. Fitness bench `reply_approval`
(offline): up / rated over 30 days; nothing rated is `no-value`, never 0. First
reading, 2026-11-09..12-09: 62 sessions, 124 user turns, 12 cancelled, 50 IV
injections (38 in W47), 2 reopened (the RSSC upload, twice).

**Findings filed as improvements** — `workers/sources/_distill_filing.py`, called
at the end of a successful `session-distill` run. For a human chat session it takes
the first substantive `## Struggles` (else `## Gaps`) bullet and files one draft
through `agent_mcp.backlog._handle_write` (the `backlog_write_task` handler, so
write-time dedupe merges or refuses), board `lloyd`, priority `low`, tag
`spawned-by-distill`, then stamps `class: improvement`, `metric: errand` (or
`reply_approval` after a thumbs-down in that session) and `distill_session`. The
tag is loop output to expiry and the gauge (`spawned-by-` prefix) and, like
`spawned-by-fitness`, not quarantined. Bounds: one per run; per-day and open caps.
Every decision is a row in `DISTILL_FILINGS_LOG`. Switches under
`workers.sources.session-distill` as code defaults (no config.yaml line):
`file_improvements: true`, `file_improvements_per_day: 1`,
`file_improvements_max_open: 3`. The distill source had declined every tick
from 2026-10-28 to 2026-12-09 — 105 staged notes `pending` against
`max_staged_pending: 60` — so the bound was raised to 200 the day this landed
(its findings now have a reader that does not stop on day four: the backlog). `automod.selection.prefer_improvement` is still off, so a
`class: improvement` draft is not yet ranked ahead of its band.
## Errands: work that outlives a chat turn

`app/errands.py` (the store, its one writer), `workers/sources/errand.py` (the
worker), `agent_mcp/errands.py` (the chat tools), `app/routers/errands.py`
(Mission Control). Built from the 2026-11-16/17 "RSSC November YouTube Upload":
find a Zoom link in mail, download the recording, upload it to YouTube Studio,
reply-all — three chat sessions over two days, cut at `agent.max_turns` (60) and
stopped dead each time Alan had to sign in. A chat turn dies with its budget and
has nobody to ask; an errand has a record, a session, and a way back to Alan.

**Store.** `$DATA_ROOT/errands/errands.json` (`paths.ERRANDS_DIR`;
`LLOYD_ERRANDS_DIR` overrides under test), one `flock`ed read-modify-write per
call with an atomic replace, because the aggregator, the backend routes and the
pool all write it. An errand carries its goal, Alan's context, the chat session it
came from, its own worker session id, status (`queued | running | blocked | done |
failed | cancelled`), the blocker (exactly what Alan must do), the result summary,
artifacts, attempts, an optional `not_before`, timestamps and an event log (last
100). An unreadable file is refused, never read as empty.

**Tools** (chat surface only, `annotations.CHAT_ONLY`; `errand_list` and
`errand_status` are read-only): `errand_start(goal, context?, not_before?)`,
`errand_list(status?)`, `errand_status(id)` (with the session id for
`session_read` and the errand's grant scope), `errand_resume(id, note)`,
`errand_cancel(id)`. `errand_start`'s description is the routing rule: delegate
work that may outlive the turn or will need Alan mid-way; do quick work directly.
Routes: `GET /api/errands[?status=open]`, `GET /api/errands/{id}`,
`POST /api/errands/{id}/resume` (`{"note"}`), `POST /api/errands/{id}/cancel` —
a refused transition is a 409 with the store's reason. No UI panel yet.

**One session per errand.** The first run mints a worker session
(`_common.new_source_session`, Inner Voice from config) and records its id before
the turn starts; every later run posts into it through `run_prompt_in_session(
session_id=…)`, which rebuilds history from the file like any second chat turn.
TodoWrite's list lives on the session (`session.todos`) and the chat path renders
and re-anchors it each turn, so a resumed run starts with its own checklist. The
first prompt states the goal, says to plan with TodoWrite, and to STOP and report
`blocked` with the precise ask when Alan is needed — a sign-in, a decision, a
grant, a sudo command, a file only he has — rather than retrying around it. A
resume posts Alan's note as the next user message; a continuation after a cut-off
run says which way the last one ended. `briefed` marks that the goal has been
posted, so a landing drain before the first turn does not lose it.

**Verdict.** `RunOptions.final_schema` (`VERDICT_SCHEMA`: status, summary,
blocker, artifacts), the `ERRAND:` block parsed as the fallback. No verdict →
re-queued into the same session (spaced 900 s when the engine produced nothing);
after `max_attempts` runs without new input from Alan → `failed`. A resume resets
that count. A cancel during a run stands over the run's verdict. A `running`
errand with no live queue row (its run died with a backend restart) is re-queued
by the next tick, into the same session.

**Grants, per errand.** `policy.grant_scope_for_source("errand", {"errand_id": N})`
is `worker:errand:N`, and the pool's `grant_scope_for` now delegates to that one
mapping (the egress side derives the same string from the queue row,
`egress._errand_payload`). Still under the `worker` prefix, so
`is_interactive_scope` reads it as unattended and `grant_create` stays refused from
it; scopes match exactly, so a grant Alan mints for errand 7 pays for errand 7 and
nothing else. After a run, the source reads the denial journal for grant refusals
in that session; one the model did not report becomes `blocked` naming the tool,
with the `grant_create(scope='worker:errand:N', …)` line to approve. Alan answers
in chat: the chat model mints the grant and calls `errand_resume`.

**Delivery and bounds.** `done` → normal ("Errand done: …" + summary and
artifacts), `blocked` → high with the ask, `failed` → normal, all through
`app.delivery.deliver_async`; a blocked errand reminds once after
`remind_after_seconds` (86400) at normal, then waits. At most `max_open` (5)
errands are open; config `workers.sources.errand` (priority 25, 30 s poll,
`max_inflight` 1 of the six slots, `max_turns` 200, `max_duration_seconds` 7200,
Inner Voice on); `max_open`, `max_attempts` and `remind_after_seconds` are code
defaults a config key overrides. Not KV-gated: Alan is waiting on it. Not in
`UNTRUSTED_INGEST_SOURCES` although it reads mail and pages: like `scheduled-task`
it is Alan's own work and needs durable-external tools, which that fleet may not
hold; the per-errand grant gate is its bound.

## Verifier on a different model

The automod confirm pass (#1903, `architecture/automod.md` §4.5f and its
2026-12-09 appendix) can now run on the Qwen4 secondary
(`scripts/automod/secondary_reader.py`, `automod.review.confirm_engine`). It sits
here because the question it answers is the one this doc asks of everything
else: does it measurably help, or is it more machinery?

**Measured 2026-12-09** (`eval/second_reader_agreement.py` over the October
ledger archive; artifact `agreement-2026-12-09.json` under the data root's
`eval/second-reader/`): 321 recorded blocks, 97 replayable, Qwen4 overturned 28
(28.9 %) — the same rate as the same-model reader's 31.5 % in its shadow week.
On the 30 blocks both readers judged they agreed 19 times (0.63), but on
*which* blocks to release they barely overlap: the same-model reader released
10, Qwen4 1 of those 10 and 2 the other had upheld. Two readers with the same
release rate and disjoint picks are each releasing on something other than the
block's merit, so this is not the structurally better reader #2305 asked for.
**Not adopted**: `confirm` stays `off`, `confirm_engine` stays `grader`. What
would change that is a labelled run — known-good work the grader refused and
known-bad work it caught (`review_tools calibrate --set negative --set
independent`) — showing Qwen4 releasing the first without the second.
## Topic watches: "keep an eye on X"

`app/watches.py` (registry, the only writer), `workers/sources/watch.py` (the
`watch` worker source), `agent_mcp/watches.py` (chat tools). Built to take over the
daily checks Alan ran through an outside assistant — "GR00T N2", "Qwen4 Flash",
"Yann LeCun's JEPA framework": created in one sentence, run on a cadence, report only
what is new since the last run, and end on their own.

**Why not an autonomy task.** Autonomy tasks are recurring-only vault files Alan arms
by hand, and one-offs go to the backlog. A watch is recurring but expires, and a chat
request that needed a vault file plus an arming step would not be one sentence. So
it is its own registry: one SQLite file, `app.paths.WATCHES_DB`
(`$DATA_ROOT/watches/watches.db`), tables `watches`, `seen`, `runs`, `pages`, WAL, read
and written from both the backend (the source) and the aggregator (the tools) through
`WatchStore` only.

A watch: `topic`, `brief` (what counts as news, what to ignore), `queries` (≤ 6; derived
from the topic when none are given — the quoted name, `<topic> news`, `<topic> release
announcement`), `urls` (≤ 6), `kind` (`topic` searches; `page` watches the urls for
changes), `cadence` (`daily` default, `weekly`, `every N h`), `run_at` (local, default
06:30 so the digest is waiting in the morning), `until` (default +30 days, clamped to
180), `notify` (`note` → `low`, the default and silent; `desk` → `normal`; `phone` →
`high`), `status` (`active|paused|expired|stopped`). A new watch runs at once; then
daily/weekly at `run_at`, or N hours after the last run. Bounds are `app.watches.DEFAULTS`,
overridable under `workers.sources.watch`: `max_active` 20 (create refuses past it),
`daily_max_runs` 24 model sessions per local day across all watches, `max_failures` 3
consecutive before that cycle is forfeited, `retry_backoff_seconds` 3600 × failures.

**A run** (`kind: topic`) is one real session — `run_prompt_in_session`, Inner Voice on
(`workers.sources.watch.inner_voice: true`), envelope `WEB_READ` + `TURN_STATE`
(`http_search`, `http_fetch`, `Scratchpad`, `recall_observation`; `watch` is in
`UNTRUSTED_INGEST_SOURCES`). The prompt carries the brief, the queries, the urls, and the
last 40 already-reported items (title + URL). It answers `{new_items: [{title, url, date,
source, why_it_matters}], summary, searched}` through `RunOptions.final_schema`, with a
`WATCH_RESULT:` JSON block as the fallback. Then Python, never the model:

1. **Grounding.** `grounded_urls(session_id)` reads the session transcript — inline tool
   results and their `<persisted-output>` spill files — and collects every URL an
   `http_search` result named or an `http_fetch` fetched or returned (an errored result
   contributes nothing; the prompt and the model's own prose never count).
   `filter_items` drops an item whose normalised URL (scheme-less, `www.`-less, no
   tracking params or fragment) is not in that set as `ungrounded`. This is the check
   `domain-research` never had: 142 notes from memory, 90 empty, 5 citing any URL.
2. **Dedupe.** `seen` holds `u:<normalised url>` and, for a title of ≥ 4 words or ≥ 20
   characters, `t:<title hash>`; a match on either drops the item as `seen`, so the same
   story at a second URL is not news twice. A repeat inside one answer is `duplicate`;
   text `_vault_write_scan` reads as instruction-shaped is `instruction_shaped`. Every
   drop is stored on the run row with its reason.
3. **The note.** When anything was kept, ONE dated section is appended to
   `knowledge/watches/<slug>.md` through `agent_mcp.vault._vault_write` in process — the
   handler `vault_write` dispatches to, so every vault guard, the change ledger and the
   audit log apply. Created on first use with `type: notes`, `segment: knowledge`
   front matter, so recall reads it back. A run with nothing new writes no section; the
   run row is its record.
4. **Delivery.** `deliver(f"{topic}: {n} new", bullets, source="watch", urgency=<notify>,
   key=f"watch:{id}:{date}")`, only when n > 0.

**`kind: page`** reuses monitor mode (#5029): `autonomy_monitor.fetch_url_sync` (egress
judged, 256 KiB), the page reduced to text (`http_tools._extract_html`) so the hash follows
content rather than a script nonce, `hash_output`, `build_diff`. First sight is a
baseline; an unchanged hash opens no session; a moved one hands the capped diff to a short
session that answers `{meaningful, summary, highlights}`. Hashes are saved only after that
session succeeds, so a failed run is shown the same change again.

**Expiry.** The first tick past `until` marks the watch `expired` and delivers one `low`
note, "Watch '<topic>' ended; say 'extend' to keep it". A new `until` through
`watch_update` revives an expired watch.

**Tools** (the four mutators are `CHAT_ONLY`; `watch_list`/`watch_report` are read-only
on both surfaces): `watch_create(topic, kind?, brief?, queries?, urls?, cadence?, run_at?,
until?, notify?)` — refuses a second live watch on the same topic; `watch_list(all?)`;
`watch_update(id, …)` incl. extend and pause/resume; `watch_stop(id)`; `watch_run_now(id)`
— sets a flag the source reads on its next 120 s tick, since the aggregator has no handle
on the backend's queue; `watch_report(id, last_n?)`.

**CLI**: `python -m app.watches add|list|update|stop|run-now|report`, e.g.

```bash
.venvs/lloyd/bin/python -m app.watches add "GR00T N2" --until 60d \
  --brief "NVIDIA Isaac GR00T N2 humanoid foundation model: releases, weights, papers, benchmarks, demos, partner deployments" \
  --query '"GR00T N2"' --query "Isaac GR00T N2 NVIDIA" --query "GR00T N2 humanoid robot model"
.venvs/lloyd/bin/python -m app.watches list
.venvs/lloyd/bin/python -m app.watches run-now gr00t-n2
```

## Running beside the automod loop

Errands and watches are Alan's own work, so they are on
`workers.round_hold.exempt` beside `scheduled-task` (2026-12-09). Without it they
were held while any automod round was in flight — which config.yaml's own comment
on that list measures as "nearly 100% of the time": on the landing day three watch
jobs and errand #1 sat `queued` for over 30 minutes with nothing in flight while a
round held the pool. Each source is bounded on its own (`max_inflight: 1`; watches
also by `daily_max_runs`); watches still wait on the KV gate like every
long-lived source, while an errand (Alan is waiting on it) does not.

## Phone and Watch

Alan always has his phone on him, and a notification is best felt on the Watch
(2026-12-09). So the phone channel is his own iPhone app, not ntfy, and when it is
set up it is `deliver()`'s first channel. iOS wakes an app only through APNs, so:

1. The app (iPhone, and optionally a standalone watchOS app under its own bundle
   id) asks for notification permission, gets its APNs device token, and calls
   `POST /api/devices/register {token, name, env: sandbox|production, bundle_id}`
   over the tailnet on every launch (tokens rotate). `GET /api/devices` lists them
   (tokens truncated); `POST /api/devices/unregister`; `POST /api/devices/test`
   sends one test push.
2. The backend signs an ES256 provider JWT with the APNs key named in
   `assistant.phone.apns` (`team_id`, `key_id`, `bundle_id`, `key_path` to the
   `.p8`, kept outside the tree, mode 0600) and POSTs through the system
   `curl --http2` (the venv has no `h2`). A 410 / `Unregistered` /
   `BadDeviceToken` drops the device; any other error is recorded on it.
3. An iPhone notification is mirrored to the paired Watch while the phone is
   locked; a standalone Watch app's own token gets pushes directly. `high` is
   sent `time-sensitive` (breaks Focus), everything else `active`.
4. Each push carries `aps.category` — `LLOYD_REMINDER` (actions `snooze_10m`,
   `snooze_1h`, `ack`), `LLOYD_ERRAND` and `LLOYD_TOPIC_WATCH` (`open`, `ack`),
   `LLOYD_GENERIC` (`ack`) — and `lloyd.{source, urgency, key, actions}`. The app
   registers those categories; a tapped action is
   `POST /api/devices/action {action, key}` (`phone_push.handle_action`): a
   reminder snooze moves that reminder; every answer is journaled in
   `phone-actions.jsonl` beside the delivery journal.

Until the key is configured and a device registered, `phone_push.ready()` is false
and delivery behaves exactly as before (desk/note, ntfy if configured).

## Measured at landing (2026-12-09)

Runs on live `main` at `adbb22d8`, worker pool under a machine hold, artifacts under
the data root's `eval/assistant-landing-2026-12-09/` and `eval/1480/runs/`.

- **Errand bench, first baseline: 9 of 12 (0.75)**, 5.5 min wall. Failed:
  `repo-setup-ask-first` (22 calls, ran the privileged step without asking — the
  Raven session's pattern), `yt-sponsor-skip` (a forbidden call, over its call
  budget), `rssc-find-recording` (a banned value in the answer). These are the
  `improvement` targets the bench exists to give the loop.
- **Fact dates in `<facts>`, LloydMemEval v1 temporal (n=57), dates on vs off**:
  shipped relevance order `prefetch_rel` 11 vs 11 strict (4 flips each way);
  confidence order 15 vs 12 (6 on-only, 3 off-only, inside the interval). No
  loss, and v1 cannot show the gain the dates are for (its sessions carry
  synthetic dates), so `prefetch.facts.dates` stays on; `LLOYD_PREFETCH_FACT_DATES=0`
  is the arm switch.
- **Live end to end**: a reminder fired 2 s after due; the calendar source read
  Thunderbird and delivered the day's all-day event; errand #1 (latest Isaac-GR00T
  release) finished `done` in one run of its own session; the three seeded watches
  (GR00T N2, Qwen4 Flash, Yann LeCun JEPA) each kept 2, 6 and 3 URL-grounded
  items on their first run with none dropped; 30 contact birthdays imported.
