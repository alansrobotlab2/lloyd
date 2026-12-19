---
segment: architecture
tags: [architecture, lloyd, frontend, dashboard]
type: reference
status: implemented
date: 2026-12-19
---

# Mission Control

The React (Vite + Tailwind) frontend in `web/`, served by the `lloyd-frontend`
dev server on `:5173` — which proxies `/api` to the backend on `:8080`, that
direction and not the other one: nothing in `server.py` mounts or serves the
frontend, so a dead Vite is a dead UI against a perfectly healthy API. Seventeen
tabs in the `Page` union, sixteen of them buttons on the one sidebar (`desktop`
joined the union with the Desktop tab; `graph` is the one tab with no button),
each backed by a router under `app/routers/`.

| Tab | Backed by | Notes |
|---|---|---|
| `dashboard` | `GET /api/dashboard` (`app/routers/dashboard.py`) | one aggregated snapshot every 2 s; sections degrade independently |
| `chat` | `/api/message/stream` (SSE, read with `fetch` + `ReadableStream`, not `EventSource`), `/api/sessions` | the primary conversation; thinking rows, tool bubbles with captions |
| `background` | `GET /api/background/sessions`, `GET /api/workers/health` | every session the machine ran for itself, apart from chat history |
| `inner_voice` | `app/routers/inner_voice.py` | the observer's timeline for any IV-enabled session |
| `workers` | `app/routers/workers.py` | queue depth, slots, runs, pause/enable, pending review |
| `autonomy` | `app/routers/autonomy.py` | the scheduled fleet, overdue vs held |
| `backlog` | `app/routers/backlog.py` | the markdown kanban in `~/obsidian/backlog/` |
| `memory`, `graph` | `app/routers/memory.py`, `entities.py` | facts, and the entity graph — which renders *inside* `memory`; the `graph` tab itself is still a stub page, with no sidebar button, reachable only by `mc_navigate` |
| `skills`, `tools` | `skills.py`, `tools.py` | vault skills; tool toggles persisted to `$LLOYD_DATA/data/tool_overrides.yaml` (`app/paths.py::TOOL_OVERRIDES_PATH`) |
| `services` | `services.py` → `app/supervisor_client.py` | supervisord status, and the GPU power switch (`GET`/`POST /api/services/gpu-power`) that pauses the pool, stops every GPU program and brings them back |
| `settings` | `system.py`, `models.py` | config view, model identity |
| `architecture` | `architecture.py` | a **source import-graph browser** for `.py`/`.ts`, not these docs |
| `ide` | `ide.py`, `lsp.py` | file view with LSP diagnostics |
| `browser` | `browser.py` | mirrors the agent's Chromium; the URL bar and the frame (click, keys, paste, wheel) are the controls |
| `desktop` | `desktop.py`, `app/desktop_lease.py` | mirrors the real desktop over SSE `GET /api/desktop/state`; the lease's grant/revoke buttons live here — see [[desktop]] |

Six lists name the tabs and one file keeps them equal:
`tests/test_mc_tab_parity.py`, over `Page` in
`web/src/components/Sidebar.tsx`, `mc_state.VALID_TABS`,
`mission_control_ui._VALID_TABS`, `VALID_TABS` in `useMcNavigationEvents.ts`,
and `mc_ui._SUMMARIZERS` in `app/routers/mc_ui.py` — the registry behind the
per-tab brief `mc_navigate` hands back. A tab
missing from one of the first four fails in the quietest direction: the state
mirror keeps serving the previous tab and `mc_get_state` answers wrongly. A
tab absent from the summarizer registry is not an error either:
`_summarize_tab` returns `{}` and the agent learns nothing about where it just
sent the user, which is why `architecture`, `settings` and `graph` register an
explicit `lambda: {}` rather than being left out.
The sixth list is the one that decides whether the tab draws anything:
`const PAGES` in `web/src/components/Layout.tsx`, the map
`PageComponent = PAGES[page]` looks up and the `{PageComponent && …}`
guard renders. Its failure is the loudest-looking and the most
silent-actual: `mc_navigate` returns 200, the brief comes back, the frontend
switches `page`, and the pane stays empty — the same "nothing moves" symptom as
the hook list, one level deeper, and until #1274 `tests/test_mc_tab_parity.py`
parsed none of it. It parses the map now: the keys must satisfy
`PAGES ∪ STICKY_PAGES == Page` in both directions. The exemption is a declared
constant — `STICKY_PAGES = {chat, ide, memory}` in the test file itself, not in
`Layout.tsx` — because those three tabs are
absent from the map on purpose: they are mounted elsewhere in `Layout.tsx` and
deliberately kept mounted there — the desktop chat header, the `ideEverActive`
IDE pane and the `memoryEverActive` memory pane — so Monaco, the LiveKit room
and the memory graph survive a tab switch. A fourth sticky tab has to be
declared in that constant *and* really mounted — the same test refuses a
declaration with no `page === '<name>'` guard behind it. Folding the three
into `PAGES` with their sticky wrappers, so the map alone is render truth and
the exception list can go away, is the follow-on this item leaves to a person.

## The dashboard

The `dashboard` tab is first in the sidebar and the desktop landing tab.
One endpoint rather than one per panel, because the page is open all day —
twelve requests per tick times however many tabs are open is real load on a box
whose job is holding a 262k-token KV cache steady — and `DashboardPage` polls
it every `POLL_MS` (2 s). Sections are gathered concurrently and **degrade
independently**: a wedged supervisord turns one panel into an error string and
leaves the rest live. A dashboard is most useful when something is broken, so
it must not be the second thing to break.

The sections and their sources — twelve of them (the twelfth, `network`, is
#628's egress destination inventory) — are the table below. CLAUDE.md
§ "Mission Control dashboard" carries a copy with shortened source cells, and
`tests/test_dashboard_doc_claims.py` asserts that copy's section names (and a
non-empty source for each, `_automod` in `dashboard.py` for `automod`) against
the `_gather(...)` call in `app/routers/dashboard.py`, so the count here and the
table are one fact a run can re-measure.

| Section | Source |
|---|---|
| `host` | `app/host_metrics.py` — psutil + `nvidia-smi` (2s cache) |
| `vllm` | `app/vllm_metrics.py` — scrapes `<base_url>/metrics` per configured model |
| `primary` | `sessions_io.active_sessions_snapshot()` + `session_titles` |
| `recent` | the last chats to stop talking — bounded scan of `sessions/` |
| `agents` | **the lloyd-mcp process**, over loopback (`GET :8500/state`) |
| `services` | `app/supervisor_client.py` |
| `workers` | `workers.queue` + `workers.pool` — pool slots, per-source depth, recent runs |
| `autonomy` | `~/obsidian/autonomy/*.md` frontmatter + the pool's in-flight `scheduled-task` jobs |
| `backlog` | `~/obsidian/backlog/*.md` frontmatter |
| `automod` | `app/routers/dashboard.py::_automod` — the loop's scorecard (`scripts/automod/scorecard.py`) over the last 7 days plus its live round state, cached at `_SCORECARD_TTL_S`; the land train's `pending_restart` rides on it OUTSIDE the cache (§ "Pending restarts and the chat drain") |
| `network` | `agent_mcp/egress.py::network_report` — where `http_fetch`/`http_request`/`http_search`/`browser_navigate` went over 7 days, per destination, per scope and per via (#628; the table is `egress_events` in `workers.db`, which since #4044 also carries the Bash arm's `via: bash_proxy` rows — read them separately, because `total`/`per_destination`/`per_scope`/`would_deny` cover only the four guarded tools, and an env-var proxy never sees Node's `fetch`, a Go binary or a raw TCP connect) |
| `usage` | `usage_store` |

Rules that keep the endpoint honest:

- the expensive sections are cached and the live ones never are: the vault
  walks (`autonomy`, `backlog`) at `_VAULT_SCAN_TTL_S` 10 s, the
  session-directory scan at its own `_RECENT_TTL_S` 10 s — `recent` reads
  `sessions/`, not the vault — and the automod scorecard at
  `_SCORECARD_TTL_S` 60 s, since its numbers move per round, not per poll;
- the recent-chats scan opens only the newest files by mtime and stops at
  `_RECENT_KEPT` (8) conversation rows or `sessions_io.SESSION_SCAN_CEILING` (400)
  files opened — the walk and the ceiling it shares with both Mission Control
  briefs since #4267, no longer its own `_RECENT_CEILING` —
  background sessions (four-part ids) are skipped unread, and `_RECENT_SHOWN`
  (2) survive the live filter, which is applied *outside* the cache so a chat
  that just started never reads as finished for ten seconds;
- "overdue" and "held" are different words: `autonomy.hold_reason` mirrors
  `_is_task_due`'s gates in their order — skill, `up_next`, frequency,
  elapsed-due, the infra-rest ceiling (#1085), failure cooldown, `depends_on`,
  `preferred_hours`, and last the run-record gate (#1296), which asks the
  completion a disk record reports rather than the task file's `last_run` —
  and a past-due task is overdue only when nothing holds it. `classifier` reports `naive` when
  `autonomy` could not be imported and every past-due task is being called
  overdue, because a downgrade that looks like success is the failure this
  split exists to prevent;
- subagents and background bash live in the lloyd-mcp process, read over
  loopback from `GET :8500/state` — which also carries the tsc runner's and
  the change ledger's stats;
- a section can be *missing*, not merely failed, after a backend restart:
  test with `sectionOk(section)` and render `sectionError(section)` from
  `api.ts`, never `section.error`, which throws on an undefined section and
  blanks the very page this design exists to keep up. Every `ErrorPanel` in
  `DashboardPage.tsx` derives its message that way, and
  `tests/test_dashboard_doc_claims.py` fails if a raw `error={x.error}`
  dereference or a `!== undefined` wrapper around a section comes back —
  the rule is held by that test, not by prose.
- the state the agent reads is now credentialed: `GET :8500/state` and
  `POST :8500/browser/navigate` refuse a request without the aggregator's
  boot credential, and both the URL and the header come from
  `app/aggregator_config.py` (`route` / `auth_headers_for`) rather than from
  a hand-written origin (#1053).

### What the dashboard costs the backend

The sections run on threads inside the backend, and a thread there holds the
GIL against the event loop that answers every request. On 2026-11-05 a py-spy
profile put 62% of the backend's samples in `_backlog` (47% in `board_health`,
~10-13 s a call; the rest re-parsing 3,760 items' front matter every 10 s) and
14% in `_autonomy`, while `/health` stalled for up to 5 s. Two changes, both
at the end of `app/routers/dashboard.py` so no cited line moved:
`_frontmatter` is memoised per (path, mtime, size) — the store is
`app/frontmatter.py::FM_MEMO`, shared with the scorecard's own walk of the same
board, and `dashboard.py` keeps the `_frontmatter` binding so the anchors hold
(a pass went from 1.5 s to 16 ms) — and on production data `board_health` runs
in a child process (`app/board_health_offload.py`), the same CPU on another
core. Off production data (tests, the gate) it stays in-process, where
fixtures can patch it. A third shape arrived on 2026-11-12 for the slow 60 s
halves: `board_health` and the automod scorecard are read through
`_cached_swr`, which serves an expired entry as it stands and recomputes it on
a background thread, so the ~14 s cold `board_health` call no longer sets the
render time of a page that has sat unpolled for a minute (an EMPTY entry still
computes inline — a backend that just booted has nothing to serve). A new
heavy section belongs in one of those three shapes, not on a thread of its
own.

### The traps behind those rules

Moved here from CLAUDE.md on 2026-09-25, when that file went back to being an
index; the wording is the incident record, kept whole.

**`recent` is the cached section with a trap.** A session JSON carries its
whole transcript (100 files, 7.5 MB when this was written), so the scan is
bounded twice: it walks `sessions_io.scan_session_heads`, the ONE newest-first
whole-file enumeration of the directory (#4267), which keeps a microcompact
reduction sidecar out of the walk and out of the read budget altogether (#3815) and
takes the ceiling as a parameter — `SESSION_SCAN_CEILING` (400), the same value the
Chat brief and the Background brief budget themselves with, where this used to be
`_RECENT_CEILING`, there `_CHAT_SCAN_CEILING`, and in the Background brief a bare
`400`; the walk stops at `_RECENT_KEPT` (8) conversation rows or that ceiling —
background ids are skipped by name without opening them, and a
three-part name that survives is judged by
`sessions_io.is_conversation_session`, not by `is_user_session` — and the
parse is cached for 10 s. (The flat `_RECENT_CANDIDATES` mtime slice this section once
named was replaced by that two-sided bound; the rules above always described
the newer shape.) The mtime ordering is safe only because
mtime is never *earlier* than `last_active` — background writers (the titler,
post-session capture, TodoWrite) push a file's mtime later than its last real
message, so mtime can promote a stale chat but never demote a fresh one out of
the window. The rows are then sorted on `last_active`, which is what
`GET /api/sessions` sorts on too. The live filter — dropping sessions with a
running or queued turn, which the panel beside it already shows — is applied
outside that cache: cache the expensive scan, never the cheap freshness.

**Overdue is not "next up."** `_autonomy` splits scheduled tasks on `next_run`
vs now and returns them as separate lists. Sorting them together ascending and
labelling the head "next up" is how a fleet whose ticker is months behind
renders as a healthy schedule — the most overdue task lands exactly where the
soonest one belongs. Likewise `completed` is excluded from worker "open" counts
(`_OPEN_STATES`): it dominates the depth table and would bury the handful of
items actually waiting.

**And overdue is not "held."** `hold_reason` returns the first gate that bites
(`"paused"`, `"waiting on #42"`, `"outside hours 00-04,23"`, `"no skill"`) or
`None`, and both `_autonomy` and `GET /api/autonomy/tasks` call that one
function rather than restating the gates — a second private definition of
"due" is what this fixed. On 2026-09-06 the dashboard showed six overdue while
the scheduler considered none of them late: four nightly jobs outside their
window and two paused. A nightly task is past due for the eighteen hours a day
it is not allowed to run, so the counter was never zero and therefore said
nothing. The dependency gate resolves `depends_on` against whatever set it is
handed, and since #558 an id with no task file behind it, or an upstream
dispatch would not run, is *not met* — so it must always be handed the
**whole** board. Handed a status-filtered list
(`/api/autonomy/tasks?status=up_next`) the gate cannot see an upstream that is
`paused`, `in_progress` or `failed`, so every such row reads as `waiting on #N`
and the board invents a hold that does not exist.

**Front matter is bounded by its closing `---`, not by a byte count.**
`_frontmatter` reads in 4 KB chunks up to a 64 KB ceiling and stops at a
line-anchored `^---$`. The previous flat 3000-byte prefix silently dropped five
backlog items, and the selection was causal rather than random: an item grows
its `activity_log` precisely by being worked on, so the two it hid were the two
that were `in_progress` — the board reported zero. A cap that hides whatever is
most active is the worst possible reading of "bounded". Splitting on bare
`"---"` is the matching trap: it also fires inside quoted log prose and
truncates the block somewhere plausible. A block that parses to a list or a
string returns `{}`, since the caller's first move is `.get`.

**The aggregator owns the agent-side panels.** It owns the `Task` tool and
spawns `Bash(run_in_background=true)` children, so the backend has no handle on
either; `agent_mcp/main.py` exposes `GET :8500/state` beside `/health`, and
adding a new agent-side live panel means extending that route, not the backend.
`background_tasks` there carries `active` **and** `recent`. `list_active`
filters on `status == "running"`, so before that a background bash left the
dashboard the instant it exited — a task that died three seconds in was
indistinguishable from one that never started. `list_recent` is bounded by its
limit rather than by eviction: `_records` is kept whole so a later
`get(task_id)` can still hand the model an output path to Read. A finished
row's `elapsed_s` is measured against `finished_at`, not `now`, or a task that
ran for two seconds reads as hours old by evening.

**Workers are not in that panel.** The worker pool lives in the backend
(`workers.queue` + `workers.pool`, rendered by `WorkersPage`). A worker job
whose prompt calls `Task` does put subagent rows in the agents panel — via
`workers/sources/_common.py::run_prompt_on_primary` — but anonymously: nothing
on the row says which worker source it came from.

**A subagent row opens before the run.** `agent_mcp/_subagent_registry.py`
opens it before the Task run loop starts — a `Task` blocks its caller for
minutes, so a row created on completion would only ever describe runs that no
longer need watching. Closing it is the subtle part: `finish` is idempotent and
first-writer-wins, so a blanket `finally: finish("cancelled")` runs *before* the
success path and silently stamps every completed run cancelled. Each exit path
closes the row with its own real status; `tests/test_task_registry_wiring.py`
pins that.

**Not every engine is vLLM.** A llama.cpp slot publishes `llamacpp:`
Prometheus names; `vllm_metrics._translate_llamacpp` renames them into the vLLM
vocabulary so one snapshot path and one dashboard card serve both, reports KV
occupancy and TTFT as `None` rather than `0`, treats a reachable server as
`awake`, and names the model from a `/props` probe cached per engine lifetime —
[[infrastructure]] § "The secondary is single-tenant by design" is the long
version.

**Counters vs. gauges.** vLLM exposes both. Gauges (`num_requests_running`,
`kv_cache_usage_perc`) are read straight. Counters (`prompt_tokens_total`,
`prefix_cache_hits_total`) are monotonic since engine boot and their absolute
value says nothing useful, so `vllm_metrics` keeps the previous scrape per
engine and reports a rate. A counter that goes backwards (engine restarted)
yields `None`, never a number — otherwise a restart renders as a one-second
spike of the engine's entire history. An unreachable engine drops its baseline
for the same reason.

## Pending restarts and the chat drain

With the land train on (`automod.landing.defer_restart`,
`architecture/automod.md` §3.2i), landings merge without restarting and wait
on `pending_restart.json` for a flush. Two surfaces make that state — and the
minute or two when the flush's drain refuses chat — visible instead of
confusing (2026-09-26: Alan hit a silent 503 wall mid-conversation and had no
way to know a restart was queued):

- **The dashboard**: `_pending_restart()` in `app/routers/dashboard.py` rides
  on the `automod` section on every 2 s poll, deliberately OUTSIDE the
  scorecard's 60 s cache — "chat is paused" lagging a minute is useless for
  an event that lasts one or two. It carries the pending entries (round, title,
  short sha, age, whether each needs a restart), the flush marker,
  `flush_due`'s why, the live drain flag, and a derived `stage`
  (`chat-paused` > `flushing` > `pending`). It is file-cheap by construction:
  `flush_due` is "two small files and a marker", and the git-walking
  `_live_pending` belongs to the flush itself, never to a 2 s poll. It
  degrades to the drain flag plus an `error` field, never the section — the
  flag is in-process and cannot fail with the state dir.
  `PendingRestartLine` in `DashboardPage.tsx` renders it: amber pulse and
  "chat paused" while draining, otherwise the pending count and oldest age.
- **Chat holds the message instead of erroring.** The 503 the drain puts in
  front of `/api/message/stream` is minted by
  `app/routers/automod.py::landing_refusal` — its detail string is a contract
  (three parsers read it: `DrainActive` in `workers/sources/_common.py`, the
  review grader's `_is_unavailable` and `_retry_delay`), so the
  machine-readable form for the web client is the `X-Lloyd-Landing` header,
  plus `Retry-After`. `api.ts::streamMessage` keys on the header, tells the
  UI once through `onLandingWait` (ChatPanel renders a status bubble, not an
  error), then polls `GET /api/automod/drain` every 2.5 s until
  `draining: false` and re-POSTs the identical request. A poll the backend
  does not answer is the reboot itself, so a failed fetch means keep waiting;
  a no-restart flush clears the flag without a reboot, so the flag — never a
  new `boot_id` — is the resend condition. The 503 fires before the turn
  exists, so a resend can never double-send; a stream that died mid-turn is
  NOT retried. Stop aborts the hold through the same `AbortController`, and
  the whole hold gives up after 10 minutes. `GET /api/automod/drain` carries
  `pending`/`restart_needed`/`flushing` beside the flag, best-effort — the
  flag must answer even when the state dir cannot.
  `tests/test_pending_restart_visibility.py` pins the refusal's shape to all
  of its parsers; `web/src/api.test.ts` pins the hold, the mid-reboot wait,
  the plain-503 non-hold, and the abort.

The refusal window itself shrank on the same day: `wait_idle` arms the drain
only once the paused pool is empty (`architecture/automod.md` § "The drain is
armed once the pool is empty"), so the hold is normally the quiet polls plus
the reboot, not the pool wait.

## The composer while a turn runs: next message or steer (#5032)

The chat input stays live during a turn (it used to be disabled). **Enter holds
the text as the next message** — a chip above the input, discardable, sent the
moment the turn ends (a second Enter appends to it). **Ctrl/Cmd+Enter, or the
Steer button beside Stop, steers the running turn**: `api.steerSession` posts to
`POST /api/sessions/{id}/steer`, and the turn's own stream answers with
`steer_delivered` (a user bubble at the point the model saw it),
`steer_followup` (it arrived during the final answer and went out as the next
turn) or `steer_returned` (Stop dropped it; the text goes back in the box). A 409
— the turn ended between click and POST — falls back to the held next message.
Slash commands never steer and are not held. The decision is
`web/src/lib/composerAction.ts`; the backend half (buffer, delivery through the
notification drain, the turn-end handoff) is `architecture/harness.md`
"Steering a running turn".

## Sessions, titles, activity

`app/sessions_io.py` is the only session writer (`create_session`) and the one
home of "is a human reading this" — which is **two** predicates, not one:
`is_user_session` is the DELIVERY deny-list (`NON_USER_PLATFORMS = {autonomy,
worker}`, deliberately a deny-list so a client it has never heard of keeps its
briefs), and `is_conversation_session` is the LISTINGS' allow-list
(`INTERACTIVE_PLATFORMS = {mission-control, browser}` *and* a chat-shaped id),
which is what the chat history, the `recent` panel and the markdown export
apply. Answering the listing question with the delivery bool is how
`e2e-harness` and the gate's `canary` turns came to sit in the user's chat
history and export into the embedded corpus.
`POST /api/sessions/create` validates a caller's `platform` against
`known_platforms()`, the union of the two, rather than a copy of one. `POST /api/sessions/create` used to
mint its stub JSON itself — a bare `write_text` with a field set missing `id`,
`title` and `source`, a third session shape on disk — but since #1275 it calls
`sessions_io.create_session` like every other path, so the superset field set
lands atomically through the one door. Titles come from the secondary
on a geometric schedule (`app/session_titles.py`) and every surface shares
the fallback chain in `web/src/lib/sessionLabel.ts`. The live activity line is
six kinds — `starting → prefill → thinking`/`responding` → `tool` →
`working`, worded for the screen by `ACTIVITY_TEXT` in the same file — stamped
by the turn runner through `sessions_io.set_turn_activity`. It is display
state the loop never reads back, so an unchanged state is dropped and the
streaming path can call it per token; it is read off the pure in-memory queue
snapshot, which is also the automod promoter's idle gate.

The long version, moved from CLAUDE.md on 2026-09-25:

- **Every surface that names a session renders its title** — the chat history
  list, the chat header, the dashboard's agent panel, the Inner Voice picker —
  and the timestamp id survives as the element's `title=` tooltip.
  `app/session_titles.py` owns it end to end.
- **Titles are written off the primary's path.** `_sync_secondary_title`
  (`app/secondary_models.py`) is fired and forgotten off turn completion
  beside `_post_session_capture`. It was written for the single-tenant
  llama.cpp secondary (`--parallel 1`), where agent turns already queued;
  since `secondary_enabled: false` (2026-09-20) `secondary_models` routes it to
  the primary. Either way `should_title` re-titles on a **geometric** schedule
  — after the 1st real user message, then the 3rd, the 9th, the 27th —
  recorded in `title_at_count`, because a per-turn title call would put a model
  call in a shared queue for a label nobody asked to be refreshed.
- **`clean_title` is strict on purpose and `""` is a normal outcome.** A bad
  title is worse than none: the id at least identifies the row, while
  `Here is a title for the conversation` just looks like a bug. Consumers share
  one fallback chain — `web/src/lib/sessionLabel.ts`, title → preview → id — so
  a session never reads as two different sessions in two panels.
- **`title_for` caches on a TTL, not on mtime.** The session JSON is rewritten
  on every appended message, so an mtime-keyed cache would re-parse a
  multi-megabyte transcript on every 2-second dashboard poll — the exact cost
  the cache exists to avoid. `invalidate` closes the staleness window when a
  title is written.
- **Live activity** is `SessionTurn.activity` (`{kind, label, detail, at}`),
  surfaced through `active_sessions_snapshot`. "Busy" is equally true of a turn
  prefilling 160k tokens, one four minutes into a `Bash` build, and one wedged
  on a dead engine; this line is what tells them apart. Writing it is a no-op
  when nothing is running and again when the state is unchanged.
- **The snapshot stays pure in-memory queue state** — as the promoter's idle
  gate, a disk read there would put the filesystem in front of a restart
  decision. Titles are joined on in `_primary_state`, off the loop via
  `asyncio.to_thread`.
- **Each row on the agent panel opens the session in the Inner Voice tab**,
  through the same `setPendingFocus` + `setCurrentTab` pair the agent's
  `mc_navigate` uses, so `InnerVoicePage` never has to know who asked. Two
  things that panel taught:
  - *A page that applies incoming focus must not race its own list fetch.*
    `loadSessions` used to read `selectedSession` out of its closure to decide
    whether to default to the newest session. On mount that closure captures
    `null`, the fetch resolves *after* the focus has been applied, and the
    stale `null` overwrites it — so every row on the dashboard opened the same
    chat. Use the functional updater
    (`setSelectedSession(prev => prev ?? list[0].session_id)`) and keep the
    callback's deps empty; anything else reintroduces the race.
  - *The Inner Voice picker holds only IV-enabled sessions*, but focus can
    point anywhere. A `Select` whose value matches no option renders an empty
    trigger, so the picker carries an out-of-list selection in as its own
    option and names it from `/api/sessions/{id}/meta`.

## The agent's view of the UI

`agent_mcp/mission_control_ui.py` lets a turn navigate the user
(`mc_navigate`) and read where they are (`mc_get_state`); the frontend
reports through `POST /api/mc/state`. `_summarize_browser` never carries the
screenshot or the accessibility tree — the summary goes into the model's
context on every move. `screenshot_b64` and `snapshot` are ~124 KB of base64
plus 8 KB of accessibility tree; it reads
`browser_router.latest_frame_summary()`, which exists to make leaving them out
the default rather than a thing each caller remembers.

**A brief must count what its tab shows.** `_summarize_background` was a second
walk over `sessions/` with no bench filter, so it put bench trials — which
`GET /api/background/sessions` withholds by default (#2648) and reports under
`bench_hidden` — into the `sessions_total` and `by_source` it handed the model:
measured on the live store 2026-11-18, `sessions_total: 395` with `'bench': 40`
there against `count 150, total 9143, bench_hidden 8` from the endpoint over the
SAME directory. The brief now omits `sessions_io.is_bench_source` rows and reports
them beside its total, and the identity that survives one surface being a bounded
window and the other a pass over the store is
`brief.sessions_total + brief.bench_hidden == envelope.total` — pinned against
`total` and never against `count` (rows returned) by
`tests/test_mc_background_brief_parity.py`. It is a fixture-pinned invariant, not a
live bug: `mc_navigate` appears 0 times in the 9,514 retained sessions (2026-09-22 to
2026-11-18; control `Bash` 181,379), and `GET /api/background/sessions` 2 times across
11 rotated server logs. What the same consolidation does reach in traffic is the walk
itself — see the `recent` trap below.

Why the tab lists are tested (the incident, from CLAUDE.md): until
`tests/test_mc_tab_parity.py` nothing made them agree, and drift is silent in
the worst direction. `browser` was in the `Page` union and in none of the other
three, so a user sitting on that tab made `POST /api/mc/state` return 400 — and
`useMcStateSync` swallows the failure *after* recording the payload as sent.
The mirror kept serving whichever tab they came from, so `mc_get_state`
answered confidently and **wrongly** for as long as they stayed there; not
"Lloyd doesn't know", which he could have said. `dashboard` was missing from
two of the three, the quieter half: the backend had carried a
`_summarize_dashboard` all along for a tab the agent was refused and the
frontend would have ignored.

## The Browser tab, and the guard that was never called

The panel mirrors the agent's Chromium (`app/routers/browser.py` + the frames
`agent_mcp/browser.py` pushes), and its **URL bar** is the one
control: `POST /api/browser/navigate`, which the backend proxies to the
aggregator's own `/browser/navigate` — Playwright runs in that process, the
same seam the dashboard crosses to read `/state`. Deliberately not an MCP
call, because the user typing a URL is not the agent using a tool, and
dispatching it as one would write a `browser_navigate` into the transcript
that the model never made. The frame it pushes is tagged `url_bar` so the tab
can say who drove it. `navigate_from_ui` completes a scheme-less host to
`https://`, detecting the scheme by `://` rather than by the bare colon — the
colon alone reads the whole of `localhost:8080` as a scheme, and on this box
that is the first thing anybody types. `browser_navigate` stays strict, because
an agent omitting the scheme has made a mistake worth seeing.

### Pointer and keyboard, and the password mask (2026-11-16)

With the URL bar as the only control, a page that wanted a login could be
watched and never answered. The frame is now the second control:
`POST /api/browser/input` → aggregator `POST /browser/input` →
`browser.input_from_ui`, one event per request — `click {x, y, button, count}`,
`type {text}`, `key {key}`, `scroll {x, y, dx, dy}`. Coordinates are frame
pixels, which are the viewport's CSS pixels (a viewport screenshot at device
scale 1), clamped to it. The tab sends a click on the image, keystrokes while
the frame has focus (printables batched into one `type` per 120 ms; named keys
and Ctrl/Cmd shortcuts as Playwright names, Cmd and Ctrl both `ControlOrMeta`),
paste as `type`, and the wheel through a non-passive listener so Mission
Control does not scroll underneath. A "type into the page" row sends the same
`type` event from a phone, whose keyboard a focused `<div>` never opens. Events
go out in a strict queue — a password then Enter must not arrive as Enter then
the password — and the aggregator serialises them under one lock across tabs.

It is the URL bar's seam for the URL bar's reason — a route, never an MCP call,
so a human's input is not written into the transcript as something the model
did — and it inherits that path's guards: no event launches a browser (input
with no page open is refused, as the state mirror refuses to revive one), and a
click or key that navigates goes through the connection gate and then
`_enforce_landing`. A click that opens a tab moves `_active_page` to it, or the
viewer is left on the page they clicked away from. An event answers as soon as
it is delivered (~30 ms measured, against ~400 ms when each one awaited a settle,
the landing check and a full frame under the input lock): the tab switch, the
landing check and the `user_input` frame are paid by one settle task per burst
(`_schedule_ui_settle`), which a newer event supersedes, with one trailing frame
a second later for the menu that animates open or the route that fetches late. A
double-click arrives as the two clicks it is, the second with `count: 2`, and is
applied as one press at that count — `mouse.click(click_count=2)` would press
twice more.

**The view is live** (2026-11-17). Chromium's screencast pushes a frame whenever
the pixels change and `browser._live_loop` forwards the newest as a light frame
(`live: true`, pixels only, at most ~8 a second — the screencast ack is the
throttle). The backend keeps the merge (`_publish`: tree, title and `tool` stay
from the last full frame) and fans out the light frame; the tab merges the same
way. The answer to each post carries the subscriber count, so with nobody
watching the screencast stops and the loop takes one screenshot every 3 s. Live
frames pass the same fail-closed host check as `_capture_state`. Kill switch:
`browser.live_view: false` or `LLOYD_BROWSER_LIVE=0`.

**What is typed here is a credential, so nothing on this path writes it
down.** No log line or returned error carries the text or a Playwright message
(those quote their arguments): the aggregator and the backend both log the
exception's type only. And the accessibility tree had to be masked, because
Chromium carries a password field's value in it in plain text —
`- textbox "Password": hunter2`, measured on `/usr/bin/chromium` on 2026-11-16,
while the screenshot shows dots — and that tree is what `browser_snapshot`
hands the model (then the session transcript, then recall) and what the frame
hands this tab. Every aria read in `agent_mcp/browser.py` goes through
`_aria_snapshot_masked`: it reads the values of `input[type=password]` in that
document (page or frame) and replaces any textbox value that contains one, or
is contained in one — the tree and the DOM are two reads and a keystroke can
land between them. When the DOM cannot be asked, every textbox value in that
read is masked: not knowing which fields are passwords is a reason to hide them
all. `tests/test_browser_input.py` pins the three reads to that helper and logs
in through a real Chromium, page and iframe, asserting the value reaches
neither the frame, the snapshot nor a log line. The mask predates nothing the
agent could not already do — `browser_evaluate` can still read `.value` — it
closes the passive path, where a human's secret would otherwise reach the
model just because the agent looked at the page after.

The session itself is not persisted: the context is created fresh at launch
with no storage state, so a login lasts until Chromium or `lloyd-mcp` restarts
— and a landing that touches `agent_mcp/` restarts it.

The ref overlay is not a control: refs come from an a11y tree that is gone by
render time.

`_is_private_host` was defined on 2026-04-11 and called from nowhere until
2026-09-09 (`b7e2f69`, "wire the SSRF guard that was never called"). #278's
acceptance required that the `_is_private_host` call site in
`agent_mcp/browser.py` be "intact" at the line number it named — the predicate
itself moved to `agent_mcp/egress.py` under #2584, so no line here resolves to
it any more — and its triage verdict called that line the only network-shaped
code in the module, and the test written to satisfy both asserted the predicate returned
the right booleans. All three statements were true and none of them was about
a guard. **An acceptance criterion that names a symbol at a line number
certifies only that the symbol is still there.**

The policy mirrors `http_tools.http_request`: block the network the machine is
on, allow the machine itself. Loopback stays reachable because the agent
browses Lloyd's own dashboard, and an injected prompt that wants loopback
holds Bash already; the LAN is what this closes — the router, the NAS, the
printer. The check is on **resolved** addresses (`_resolve_addrs`,
`lru_cache`d, which also blunts DNS rebinding by holding the first answer, and
the proxy dials exactly the tuple `egress.dial_refusal` judged — #5025), so
`2130706433`, `0x7f000001` and `::ffff:127.0.0.1` are classified the way
`getaddrinfo` — and Chromium — sees them (all 127.0.0.1), which is every
encoding that beat the old regex list, and a name like `router.local` is
classified at all. The policy mirrors `http_request` rather than `http_fetch`,
and the browser is not the weak link for loopback: an injected prompt that
wants it has Bash and the whole MCP surface already. The per-request guard is a
**connection gate**: Chromium's only route out is a loopback forward proxy
(`agent_mcp/_browser_proxy.py`), which asks `browser._guard_connect` before it
dials and then dials the address that was judged, never the name again. It
covers a clicked link, a subresource, a websocket and a redirect's next hop.
Until 2026-11-17 this was a Playwright route interceptor, which never saw a
redirect and — the reason it was replaced — made Chromium ship every request
body over the automation pipe before the request could leave: a 600 MiB upload
to a loopback sink ran at 771-927 MiB/s without it and 1-15 MiB/s with it, and
a 3.48 GB YouTube upload was projected at 2.5 hours (through the proxy the same
600 MiB runs at 870-1240 MiB/s). An interceptor also switches the HTTP cache
off. **Never add a `context.route` to this browser.** Behind the gate,
`_enforce_landing` asks where the page actually ended up and blanks it on a
hit, which needs no enumeration of lanes and so also catches a meta-refresh and
a `window.location`; leaving the page parked would let the next
`browser_snapshot` read it and the state mirror push a screenshot of it. `_browser_snapshot` and `_browser_evaluate`
call it; `_capture_state` checks directly, or a screenshot of a LAN device
would be pushed to Mission Control. That path's check **fails closed** (#3043):
when `_host_block_reason_async` itself raises, `_capture_state` logs
`browser: state guard failed closed on <url>: <ExcType>: <message>` and returns
no frame, so a bug in the guard costs the Browser tab one stale thumbnail until
the next tool call instead of publishing a LAN device's UI that nobody checked
and nothing can un-push. It is the opposite of the connection gate above, and
deliberately: that one fails open and says so because it sits *behind* the
entry-point checks, so its failure should cost depth rather than the browser,
while for a screenshot this check is the entry point — the same call
`_frame_sections` makes for a frame of this same push, which also refuses to
read a host it could not check. `browser.block_private_hosts: false` or
`LLOYD_BROWSER_BLOCK_PRIVATE=0` turns it off, the env winning.

The two checks that hand content to the model **refuse the same way** (#3294).
`None` from the predicate means "checked, and clean", so the exception these two
used to swallow made a guard bug — or a page object that could not answer for its
own URL — read as permission, and `browser_snapshot` served the private page it
had just failed to check. A fault now returns a message beginning `Guard fault —`
naming the check, the URL, and the exception's type and message, and each fault
logs exactly one warning in the shape above with `landing` or `frame` where that
one says `state`. Two things follow from a fault being a *different answer*
rather than the same one. A fault neither blanks the page nor records a block:
the check never learned where the page is, and `_block_since` reports a recorded
block as a redirect that happened, so navigating on a fault would be a second
guess and recording one would be a claim nobody observed. And `browser_navigate`
drops its redirect suffix for a fault while a genuine private-host landing keeps
its reason string, its blank and that suffix — the suffix is a claim about an
event only a real block observed. An empty or `about:blank` frame url is not a
fault: the predicate answers None for those, so a child frame the page created is
still read.
`tests/test_browser_panel.py` asserts the entry points *invoke* it, which is
the property that was missing, and since #3043 two more nodes pin what the
frame path does when the check cannot answer — no screenshot taken, no POST
sent, one warning — so the direction is no longer a refactor's silent choice.

## Remote access

Vite serves HTTPS from `agent-services/cert/`, preferring the publicly trusted
Tailscale cert for `goliath.taile37041.ts.net` when it has been provisioned
and falling back to the private `lloyd.crt` signed by the CA that
`scripts/gen-cert.sh` makes once; `scripts/mint-client-cert.sh <device>`
enrolls a device into `clients.json`.

**That certificate machinery is still wired, and it is inert.** Vite's
`plugins` still carry `clientCertHeaders()`, but `httpsConfig` holds `key` and
`cert` alone — no `requestCert`, no `ca` — so the TLS server never asks a
connecting browser for a client certificate, the plugin's own
`if (cert && cert.subject)` guard cannot pass, and browser traffic sets neither
`x-client-cn` nor `x-client-fingerprint`: it injects no header. Enrolling a
device therefore changes a file no browser request can populate, and the only
way a fingerprint still reaches the backend is a client that writes the header
itself, which `ApiPeerGate` then tests against `clients.json` — empty today,
`{}` — and refuses with 403. What Vite *does* still do to every proxied request
is `xfwd: true`; that is the half of the old claim that stayed true. See
[[infrastructure]] for the exact shape of the check.

**mTLS was dropped on 2026-06-14** because iOS Chrome and the other
third-party iOS browsers cannot present keychain identities for mutual TLS —
only Safari can — so Vite no longer requests a client cert and any browser on
the tailnet works. Tailscale was then documented as the access boundary while
nothing on the backend enforced it: `server._require_client_cert` checked the
per-device allowlist *only* when `x-client-fingerprint` was present, so a
request that carried nothing — the whole LAN, since the backend binds
`0.0.0.0:8080` — went straight through. Since 2026-09-20 it fails closed. The
middleware now refuses every `/api/*` request with 403 unless the ASGI peer is
loopback or inside `server.trusted_networks` (default Tailscale's CGNAT
`100.64.0.0/10`), and reads no header to decide, because uvicorn's
`proxy_headers` plus Vite's `xfwd: true` mean `X-Forwarded-For` rewrites the
peer rather than evidencing it. `/health` and `/health/deep` are the only
pre-auth paths, matched exactly. The allowlist still runs after that for a peer
already inside the gate, so an unknown or revoked fingerprint is still refused
and revocation still works; what a fingerprint can no longer do is buy a client
network reach it did not have. Loopback (`127.0.0.1`, `::1`) stays trusted —
the LiveKit worker, the autonomy ticker and the self-mod promoter POST straight
to the `:8080` port without crossing Vite's TLS layer at all — and the self-mod drain
keeps its own loopback-only guard on top of the network rule, so a tailnet
browser still cannot arm a drain. Binding the backend to `127.0.0.1` as well
(#683's open half) remains a person's edit: `config.yaml` is boot-read-only.
`ApiPeerGate` is a plain ASGI middleware rather than
`@app.middleware("http")`, so the IDE tab's language-server socket is covered
too: `@router.websocket("/api/lsp/{language}")` is an `/api/*` path an
HTTP-scope decorator cannot see at all, and a refused upgrade is closed before
it is accepted. See [[infrastructure]].

## The Memory graph

The Memory tab's 3D graph (`web/src/components/EntityGraph.tsx`, data from
`/api/entity-graph`) took 3–9 s to its first frame and then ~7 s of visible
settling at ~22 fps (measured 2026-11-05, headless Chromium on the 3090). Five
causes, each with its fix:

- **Its chunk queued behind the IDE preload.** Under Vite dev the idle IDE
  preload is ~2,000 separate Monaco module requests; a Memory click in that
  window waited ~5 s for `EntityGraph.tsx`. The idle preload now loads the
  graph chunk first and the IDE's only after it, and hovering the Memory nav
  item starts the chunk, the graph and its layout
  (`web/src/lib/entityGraphData.ts`, `preloadMemoryGraph`).
- **The cold build was 1.5 s and every store write made one.** The cache keys
  on the store version, and the KG takes ~1,100 edges a day. The build reads
  six columns through `edges.active_endpoints()` instead of shaping all 58k
  active edges into dicts (~300 ms), one build runs per parameter set at a
  time, and after a write the last payload is answered at once with
  `stale: true` while the rebuild runs; the page refetches it in the
  background.
- **The layout was thrown away whenever the node set changed.** It lived in
  localStorage keyed on an exact node-set digest. It is now stored per entity
  on the server (`ENTITY_GRAPH_LAYOUT_PATH`, `GET`/`PUT
  /api/entity-graph/layout`): a load pins every node with a stored position
  and seeds newcomers beside their neighbours (`placeNodes`), so a changed
  graph settles only its newcomers and an unchanged one does not simulate.
  Below half the nodes known, nothing is pinned and the whole graph settles.
- **Every node was a transparent material of its own**, depth-sorted every
  frame. Nodes share an opaque and a dimmed material per colour; links are
  straight (a curved one rebuilt a 30-point bezier per link per tick); the
  label pass runs only when the camera, the highlight or the layout moves.
- **The backend's event loop was blocked by `/api/sessions/active-procs`**,
  which MC polls every 3 s: it stat'ed all 12k session files and parsed 200 on
  the loop, and every py-spy sample of a backend at 100% CPU was there. It now
  looks for the (legacy, normally absent) `claude` child first, off the loop.

With a stored layout the sandbox measured 715 ms from click to canvas at a
steady 60 fps.

## Related

[[harness]], [[background-runs]], [[workers]], [[inner-voice]], [[desktop]] (the Desktop tab and its lease), [[infrastructure]] (model slots, llama.cpp metrics).

## Review log

- 2026-12-19 — **stale, corrected in place.** Re-checked the tab lists, the
  twelve `_gather` sections with their TTLs and bounds, the drain hold, the
  browser guard section, the peer gate and the Memory graph constants against
  `fbf75f7b`; `/api/workers/health` and `/api/autonomy/health` both returned
  `window_clamped_to_hours` and `oldest_input` as `null`, so the 7-day figures
  really span 7 days. What had moved: the dashboard's per-panel counterfactual
  still read *eight* requests per tick two lines above a table this file states
  has twelve sections and `tests/test_dashboard_doc_claims.py` grades as twelve;
  the `network` section gained the Bash egress arm and `per_via` (#4044, #4294),
  whose point is that the headline counts cover only the four guarded tools; the
  three sticky mounts were still cited by three bare line numbers into
  `Layout.tsx`, which #3041 retires by ruling and its reader cannot see because
  the pattern wants the digit glued to the filename (filed #5309); and the line
  number #278's acceptance named in `agent_mcp/browser.py` is
  `_is_loopback_host`'s docstring now, not the private-host check.
  Holding: the 17-tab `Page` union with 16 sidebar buttons, 14 `PAGES` keys and
  the 3 sticky tabs, `SESSION_SCAN_CEILING` 400 with `_RECENT_KEPT` 8 and
  `_RECENT_SHOWN` 2, the 10 s / 60 s TTLs and `_cached_swr`, `POLL_MS` 2000, the
  2.5 s drain poll under a 10-minute hold, the six activity kinds,
  `_LIVE_MIN_INTERVAL_S` and `_LIVE_IDLE_POLL_S`, the 3 s `active-procs` poll,
  `DEFAULT_TRUSTED_NETWORKS` with `PRE_AUTH_PATHS`, `MIN_PINNED_SHARE`, and the
  `GraphPage` "Coming soon" stub.
- 2026-11-19 — **current, corrected in place.** Re-checked the paths, counts,
  cadences, config keys and routes against `a638b1a2` and the live `:8080` port
  routes: `/api/workers/health` and `/api/autonomy/health` both returned
  `window_clamped_to_hours` and `oldest_input` as `null`, so the 7-day figures
  really did span 7 days. What had moved under the doc: `_cached_swr`
  (2026-11-12) now serves the two slow halves stale-and-refreshing, so the cost
  section's two shapes became three and its cold-render sentence is dated; the
  front-matter memo's store left this module for `app/frontmatter.py::FM_MEMO`,
  with only the `_frontmatter` binding kept here so the anchors hold; the
  `recent` walk enumerates `session_head_files` (#3815) and classifies by
  `is_conversation_session`, so the doc's one definition of "is a human reading
  this" is now two predicates (#2649) and `is_user_session` is the delivery
  bool; the Services tab gained the GPU power switch; and the `Layout.tsx`
  cites moved again (+4 on the map, +11 on the guard and the sticky mounts) —
  the reason #3041 says retire them rather than re-point. The tab lists (17 in
  `Page`, 16 buttons counting `BOTTOM_ITEMS`, 14 `PAGES` keys, 3 sticky), the
  twelve `_gather` sections with every TTL and bound, the drain hold (2.5 s
  poll, 10-minute ceiling, `X-Lloyd-Landing`), the connection-gate section and
  its live-view constants, the inert `clientCertHeaders`, `PRE_AUTH_PATHS`, and
  the Memory graph's `MIN_PINNED_SHARE` and `active_endpoints` all hold. Filed
  #4267 #4268; appended today's re-measurement to #3041.
- 2026-10-19 — **stale, corrected in place.** Re-checked every path, line
  number, count, cadence and route against `641cf23a` and the live `:8080` port
  routes (the twelve dashboard sections and `/api/workers/health`'s clamp
  fields re-measured live: `oldest_input`/`window_clamped_to_hours` both
  `null`, the 7-day window really was covered). What had moved: the `desktop`
  tab (`265d597d`) makes the `Page` union seventeen with sixteen sidebar
  buttons, so the table gained its row; #1275 was fixed, so `sessions_io` is
  now genuinely the only session writer; `_is_task_due` grew the infra-rest
  gate (#1085) and the run-record gate (#1296), so "six gates" became the list
  in order; `_RECENT_CANDIDATES` no longer exists — the scan is bounded by
  `_RECENT_KEPT`/`_RECENT_CEILING`, which the rules bullet already said and the
  trap section did not; `tool_overrides.yaml` lives under DATA_ROOT, not the
  repo's `data/`; `WorkersPanel` is `WorkersPage`; and the `Layout.tsx` cites
  moved (+1 on the map, +2 on the sticky mounts — `STICKY_PAGES` itself is the
  test's constant, now named as such). The summarizer registry was pinned as
  `app/routers/mc_ui.py::_SUMMARIZERS`, whose `desktop` entry the registry has
  carried since `265d597d`. Everything else — TTLs, the drain/`X-Lloyd-Landing`
  hold (2.5 s poll, 10-minute ceiling), `_frontmatter`'s 4 KB chunks under a
  64 KB cap, the SSRF section's resolved-address policy, `PRE_AUTH_PATHS`,
  `xfwd: true` and the inert `clientCertHeaders` — holds, with
  `agent_mcp/egress.py` (#2794) now owning `_resolve_addrs`/`_is_private_host`
  that the section describes. Filed #3041 #3042 #3043.
- 2026-09-20 — **current for Remote access.** #683 closed the fail-open that
  section described, so its prose is rewritten rather than annotated. What was
  re-read rather than inherited: the `/api` proxy runs with `xfwd: true` and
  `clientCertHeaders()` is still in `plugins` (`web/vite.config.ts`) — but the
  claim this entry posted beside them, that the plugin read
  `x-client-cn`/`x-client-fingerprint` off the peer's TLS certificate and set
  them on every request, was false the day it was written: `5e1351f3`
  (2026-06-15) had already taken `ca` and `requestCert` out of `httpsConfig`, so
  it never receives a peer certificate and sets neither header. #2208 corrected
  this entry and the section above it; `tests/test_stale_mtls_comment_claims.py`
  now bans the claim shape outright. uvicorn 0.44.0
  defaults `proxy_headers=True` and `forwarded_allow_ips="127.0.0.1"`, which is
  the mechanism by which the rewrite reaches `request.client`; the drain's
  loopback-only guard is `app/routers/automod.py::_is_loopback`, asserted
  present by `tests/test_automod_hardening.py`. `config.yaml` still binds
  `0.0.0.0` — unchanged by this round, still Alan's to set. The 2026-09-19 pass
  below holds for every other section.
- 2026-09-19 — **current.** Checked every path, line number, route, count and
  cadence against `c55a501` and the live `:8080` port's routes; the tab lists, the
  dashboard TTLs and section set, the `hold_reason`/`_is_task_due` mirror and
  the whole SSRF section (including navigate's remaining landing hole) hold.
  Corrected three things the prose asserted that the tree does not: that
  `sessions_io` is the only session writer, that no sixth tab list exists, and
  that the `sectionOk` rule is in force. Filed #1273 #1274 #1275.
