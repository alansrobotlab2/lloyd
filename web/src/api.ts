/** One file a turn wrote, as recorded by the aggregator's change ledger. */
export interface ChangedFile {
  path: string
  op: 'edit' | 'write' | 'create' | string
  /** Epoch seconds when this file was put back, or null. */
  reverted_at: number | null
}

export interface FilesChanged {
  turn_id: string
  files: ChangedFile[]
}

export interface RevertResult {
  path: string
  op: string
  status: 'restored' | 'deleted' | 'refused' | 'skipped' | string
  reason?: string
}

export interface TurnStats {
  input_tokens: number
  output_tokens: number
  cache_create: number
  cache_read: number
  cost_usd: number | null
  duration_ms: number | null
  num_turns: number | null
  model: string
  peak_input_tokens?: number
  // Tool-result messages reuse this `stats` slot with a different shape:
  // `{ result_chars, is_error }`. Keeping these optional avoids a union split.
  is_error?: boolean
  result_chars?: number
  /** Present when this turn wrote files. Persisted, so a reload keeps it. */
  files_changed?: FilesChanged
}

export interface QueueState {
  current: {
    turn_id: string
    source: 'user' | 'ambient' | 'system'
    started_at: string | null
  } | null
  pending_user: number
  pending_ambient: number
  depth: number
}

/** #5032: `POST /api/sessions/{id}/steer` accepted the text (202). */
export interface SteerAccepted {
  accepted: true
  steer_id: string
  turn_id: string
  /** Steers now waiting on the running turn, this one included. */
  pending: number
}

/** #5032: a refused steer. 409 = no user turn is running (send it as a
 *  message), 403 = a machine session, 413/429/400/503 = the other refusals. */
export class SteerError extends Error {
  readonly status: number
  constructor(status: number, detail: string) {
    super(detail)
    this.name = 'SteerError'
    this.status = status
  }
}

/** A screenshot a tool returned, as the harness persisted it — a file under
 *  the session's `<sid>.tool-results/` directory, never base64. */
export interface ToolImageRef {
  path: string
  name?: string
  sha256?: string
  mime?: string
  width?: number
  height?: number
  bytes?: number
  orig_width?: number
  orig_height?: number
  scale?: number
  route?: 'native' | 'aux' | 'drop'
  described?: boolean
  deduped_from?: string
  evicted?: boolean
}

/** URL the backend serves a tool image from, derived from its path. */
export function toolImageUrl(ref: ToolImageRef): string | null {
  const parts = (ref.path || '').split('/')
  const name = ref.deduped_from || ref.name || parts[parts.length - 1]
  const dir = parts[parts.length - 2] || ''
  if (!name || !dir.endsWith('.tool-results')) return null
  const sid = dir.slice(0, -'.tool-results'.length)
  return `/api/sessions/${encodeURIComponent(sid)}/tool-results/${encodeURIComponent(name)}`
}

export interface MessageEntry {
  id: string
  role: 'user' | 'assistant' | 'tool' | 'subliminal' | 'thinking'
  content: Array<{ type: 'text'; text: string }>
  timestamp: string
  session_key?: string
  model?: string
  reasoning?: string
  /** Wall time the model spent reasoning, in milliseconds: first
   *  reasoning chunk to last. Absent on sessions that predate the field
   *  and on turns where the harness reported nothing. */
  reasoning_ms?: number
  /** Present only on `role: 'thinking'` rows — one reasoning phase of one
   *  agent-loop iteration, rendered on the timeline as "Thought for Xs".
   *  The text itself rides in `reasoning`; `content` is empty, which is
   *  what keeps these rows out of every transcript generated from the
   *  session logs. */
  thinking?: {
    chars: number
    iteration: number
    turn_id: string
    /** Set only on the provisional row the browser shows while a phase is
     *  still streaming, and replaced when `thinking_done` lands with the
     *  harness's own measurement. Never persisted. */
    live?: boolean
  }
  stats?: TurnStats
  context_tokens?: number
  /** Screenshots on a `role: 'tool'` row. */
  images?: ToolImageRef[]
  tool_calls?: Array<{
    id: string
    call_id: string
    type: string
    function: {
      name: string
      arguments: string
    }
    // Model-written one-liner describing what this call is doing, rendered
    // beside the tool name in the collapsed tool bubble. Absent on every
    // session that predates the field, and on any call where the model
    // skipped it — render the tool name alone in that case.
    summary?: string
  }>
  tool_call_id?: string
  // #306: ephemeral context injection captured per turn (prefetch block,
  // ambient envelope, or 20-turn memory-preservation nudge). Only present
  // when role === 'subliminal'.
  subliminal?: {
    kind: 'prefetch' | 'ambient_envelope' | 'memory_nudge' | 'other'
    sources: string[]
    chars: number
    turn_id: string
  }
}

/** The tab a chrome side-panel session was launched from (#4688).
 *
 * Written by `PATCH /api/sessions/{id}/metadata` (`app/routers/sessions.py`)
 * and shipped per row by `_collect_chat_sessions`. The renderer is
 * `SessionRow` inside `web/src/components/SessionsPanel.tsx`, which reads it
 * through `browserPageLabel` (`web/src/lib/sessionLabel.ts`). */
export interface BrowserMetadata {
  url?: string | null
  title?: string | null
}

export interface Session {
  id: string
  session_key: string
  display_name?: string
  // Few-word label written by the secondary model after a turn completes.
  // Empty until a session has been titled — render `preview`, then the id.
  title?: string
  preview?: string
  last_active: string
  platform?: string
  // Inner Voice: A/B linkage tag and critic opt-in flag.
  experiment_id?: string | null
  inner_voice?: boolean
  // Absent on every surface but the chrome side panel.
  browser_metadata?: BrowserMetadata | null
}

export interface SessionMeta {
  session_id: string
  title: string
  preview: string
  platform: string
  model: string
  message_count: number
  inner_voice: boolean
}

// ── Inner Voice types (thin observer) ───────────────────────────────

// One observation = one decision the observer made on one significant
// event in the primary's stream. action enumerates the lever pulled.
//
// v4 (current) levers: noop | inject | cancel | ambient | clarify, plus
// noop_* variants for guarded/skipped decisions. Pre-v4 rows may also
// contain `deny_tool` and `allow` — kept in the union for historical
// render fidelity. New rows never use them.
export type InnerVoiceObservationAction =
  | 'noop'
  | 'inject'
  | 'cancel'
  | 'ambient'
  | 'clarify'
  | 'noop_budget_exhausted'
  | 'noop_empty_content'
  | 'noop_no_ambient_channel'
  | 'noop_ambient_failed'
  | 'noop_no_clarify_channel'
  | 'noop_clarify_failed'
  | 'noop_inject_on_result'
  | 'noop_cancel_on_result'
  | 'noop_clarify_on_result'
  | 'noop_pretool_after_cancel'
  // historical (v3-only) — render with a v3 affix
  | 'deny_tool'
  | 'allow'

export type InnerVoiceObservationTrigger =
  | 'assistant_message'
  | 'tool_call'
  | 'tool_result'
  | 'result'
  | 'pretool'

export interface InnerVoiceObservation {
  id: number
  session_id: string
  turn_id: string
  sequence_in_turn: number
  trigger: InnerVoiceObservationTrigger
  action: InnerVoiceObservationAction
  reason: string | null
  content: string | null
  related_tool: string | null
  input_tokens: number | null
  output_tokens: number | null
  cache_read: number | null
  cache_create: number | null
  latency_ms: number | null
  model: string | null
  error: string | null
  created_at: string
  /** The deterministic rule that decided; null = the model (#770). */
  safeguard?: string | null
  /** A human's thumbs on this row (IV plan R3); null = unlabelled. */
  verdict?: 'up' | 'down' | null
  verdict_at?: string | null
}

export interface InnerVoiceGoalCard {
  success_criteria?: string[]
  out_of_scope?: string[]
  completion_signals?: string[]
}

export interface InnerVoiceState {
  session_id: string | null
  inner_voice_enabled: boolean
  evaluate_user_turns: boolean
  observations_count_by_action: Record<string, number>
  last_observation_at: string | null
  // Most recent goal-card extraction for this session (logged on each turn
  // start). Null when IV hasn't run yet, or when extraction failed. The UI
  // renders the user_request on the left and goal_card on the right.
  latest_goal_card: InnerVoiceGoalCard | null
  latest_user_request: string | null
  latest_turn_id: string | null
}

export interface InnerVoiceSession {
  session_id: string
  experiment_id: string | null
  title: string
  preview?: string
  created_at: string | null
  updated_at: string | null
  message_count: number
  evaluate_user_turns?: boolean
}

// A run nobody was watching: an autonomy task or a worker job. `title` is
// written when the session is created rather than by the LLM titler, so
// unlike a chat row it is never empty and never waited on the secondary.
export interface BackgroundSession {
  id: string
  session_key: string
  title: string
  preview: string
  platform: string
  source: string
  model: string
  inner_voice: boolean
  message_count: number
  last_active: string
}

// #3089: the gate the board-steward `apply` flip waits on, published instead of
// hand-queried. `judged` is summed over ticks whose ledger row carried a judged
// count, so `ticks_with_judged` beside `ticks_in_window` is what tells a source
// that ran and judged nothing from one that never ran; `rate` is null when
// nothing was judged, never 1.0. `truncated` says the scan hit its row ceiling,
// which makes the counts a floor rather than a total. Thresholds live in
// config.yaml's board-steward comment, not here.
export interface WorkerJudgement {
  window_days: number
  window_since: string
  ticks_in_window: number
  ticks_with_judged: number
  judged: number
  agree: number
  disagree: number
  rate: number | null
  scanned_limit: number
  truncated: boolean
}

export interface WorkerSourceHealth {
  name: string
  // Absent on every other source: the judgement gate is board-steward's, and a
  // zero-filled copy elsewhere would read as a judged week that source never had.
  judgement?: WorkerJudgement | null
  configured: boolean
  enabled: boolean
  // null = the source does not set it. For a source that never runs
  // through the chat path that is not "off", it is "not observable".
  inner_voice: boolean | null
  interval_seconds?: number | null
  max_inflight?: number | null
  priority?: number | null
  depth: Record<string, number>
  // #3530: the notes this source staged for a human that are still
  // `review_status: pending` — the figure its own `max_staged_pending` bound is
  // compared against, so the pile a producer is stopped by is readable without
  // a hand-run `find` over pending-research. `depth` above counts rows waiting
  // for a GPU slot; this counts notes waiting for a person, and on 2026-10-28
  // the first read 9 while the second was 519.
  //
  // Optional exactly like `judgement`, and for the same reason: the route emits
  // it only for a source that declares a pile bound (bench-mine,
  // session-distill), so a required field would lie about every other row.
  // `null` is the failed read, not an empty pile.
  staged_pending?: { pending_count: number; cap: number; over_cap: boolean } | null
  // The queue's WAIT, not only its depth: how old the oldest row sitting in
  // state 'queued' is (from enqueued_at; a row parked by retry back-off does not
  // count; held or not), how many of that source's waiting rows are past the bound
  // AND CLAIMABLE, how many more are past it behind an engaged claim gate, and the
  // bound itself — 3600 s. Nothing queued is 0, 0 and 0, never null. Both of the
  // outages this exists for (#1526's four days, #24's two lost 6x-daily slots)
  // were diagnosed by hand-running this over workers.db; the age of a claim that
  // never came is a field now, so a recurrence is a reading.
  //
  // #3713 splits the two counts because one number had three readers: a round hold
  // takes a source out of the claim query in SQL, so on 2026-11-02 `owed-check` was
  // published as 8 h 53 m of pool starvation while the pool was neither paused nor
  // saturated, and the thing causing the wait was the pool's own gate. Read
  // `pending_wait_over_bound_count` to ask "is the pool failing to claim work"; read
  // the held key to ask "how much of this wait is a gate we opened on purpose". The
  // age spans both, so a held lane never renders as an idle one.
  pending_wait_max_seconds: number
  pending_wait_over_bound_count: number
  pending_wait_held_over_bound_count: number
  pending_wait_bound_seconds: number
  // null when the source has no runs in the window. A rate over zero runs is
  // unknown, not 0% — rendering "0% failing" for a source that has never run
  // is the reading this panel exists to prevent.
  health: {
    total: number
    ok: number
    failed: number
    skipped: number
    fail_rate: number | null
    gpu_hours: number
    last_completed: string | null
    // #3527, and the pair that makes `fail_rate` readable: WHERE inside the window
    // its numerator sits. `last_failure` is the newest failed/interrupted stamp and is
    // null when the window holds no failure at all. Without them a rate is a property
    // of a source rather than an event — youtube-digest read 51 % over 100 runs on
    // 2026-10-28 with every failure five days behind a fresh success, and #3523 was
    // filed at `high` off that payload because dating it meant a hand-run aggregate
    // over `workers.db` that nobody in front of a dashboard is going to do.
    last_failure: string | null
    // The tail streak: how many of this source's most recent runs were failures in a
    // row, so 0 means its newest run succeeded and the burst is behind it. Optional
    // for the one reason `judgement` and `staged_pending` are optional — a backend
    // older than `b22a1b3c` sends no such key, and a required field there would make
    // those rows a type error rather than an undated tail.
    consecutive_failures?: number
    // #1857's split of the runs that ended with part of a matrix unrun (#1970).
    // Optional on purpose: a backend older than the split sends none of them,
    // and `undefined` must stay hidden rather than render as a healthy 0.
    // `deadline_cut` is the failure (#1687: the clock cut the run);
    // `matrix_shrunk` is the projection working as designed; `unfinished_matrix`
    // is their non-trigger union and is declared here only so the wire shape is
    // whole — it is never rendered.
    unfinished_matrix?: number
    deadline_cut?: number
    matrix_shrunk?: number
    // #3526: the same window partitioned by `runs.kind`, one entry per kind. Optional for
    // `consecutive_failures`' reason exactly — a backend older than `64ff6c01` sends no
    // such key, and the honest render of a payload that cannot say which half of a source
    // failed is the blended rate alone, not an empty partition that reads as "no kinds".
    // Each entry is that kind's OWN `total`/`failed`/`fail_rate`: the rate divides by the
    // kind's total, never the source's, which is the blend this field exists to look
    // through. `__none__` is the key for a run whose row carries no kind, and it is absent
    // rather than zeroed for a source whose every run is classified.
    by_kind?: { [kind: string]: { total: number; failed: number; fail_rate: number | null } }
  } | null
  recent: Array<{
    run_id: string
    source: string
    status: string
    started_at: string
    completed_at: string
    duration_seconds: number
    summary: string
    task_id?: string | null
    meta_json?: string
    // The transcripts this run produced, parsed by the endpoint out of
    // `meta_json` — the union of the collected list the pool binds and a
    // session-backed source's singular `session_id`. `[]` means the run created
    // no session at all. Read it through `runTranscriptIds`, which also covers a
    // payload that predates the field.
    session_ids?: string[]
  }>
}

export interface InnerVoiceEventLogEntry {
  ts: string
  session_id: string
  turn_id?: string
  event: string
  // `data` is event-specific; large fields may be `{$blob: <sha>}` references
  // when expand_blobs=false (the default).
  data: Record<string, unknown>
}

export interface ModelInfo {
  name: string
  alias: string
  provider: string
  base_url: string
  context_length: number
}

export interface ApiResponse {
  success: boolean
  response?: string
  session_id?: string
  detail?: string
  messages?: MessageEntry[]
  sessions?: Session[]
  model?: string
}

export interface SkillInfo {
  name: string
  description: string
  category?: string
  requires?: {
    bins?: string[]
    env?: string[]
    config?: string[]
    anyBins?: string[]
  }
  os?: string[]
  enabled: boolean
  configured: boolean
  location: string
}

export interface SkillsData {
  workspace: SkillInfo[]
  bundled: SkillInfo[]
}

export interface BacklogTask {
  id: number
  name: string
  /** The head of the item's body, capped at 300 characters. Every **list** row
   *  carries this and nothing else of the body — 1,122 whole bodies was 8.3 MB
   *  of a 9.2 MB response for the two lines a card renders (item #1199). */
  description_snippet: string
  /** The **complete** body, and only ever on `GET /api/backlog/task/{id}`.
   *  Optional because a list row does not have it: a value here means this
   *  object came from the detail route, which is the only acceptable editing
   *  source — `task-update` replaces the whole body with what it is sent. */
  description?: string
  priority: string
  status: string
  blocked: boolean
  tags: string[]
  completed: boolean
  due_date: string | null
  position: number
  assigned_to_agent: boolean
  /** Board name — the stable identity. `board_id` is the compatibility filter
   *  handle: a configured board's id comes from the server's board list and not
   *  from the corpus (`app/backlog_boards.board_ids`), so a stray board name
   *  appearing on disk no longer renumbers it (#2659). */
  board: string
  board_id: number
  url: string
  created_at: string
  updated_at: string
}

export interface BacklogBoard {
  id: number
  name: string
  icon: string
  color: string
  tasks_count: number
}

export interface ServiceStatus {
  id: string
  name: string
  unit: string
  port: number
  systemdState: 'active' | 'inactive' | 'failed' | 'unknown'
  portHealthy: boolean
  health: 'healthy' | 'degraded' | 'stopped' | 'unknown'
}

export interface ServicesData {
  services: ServiceStatus[]
  timestamp: string
}

/**
 * One frame of the agent's live browser session (backlog #278).
 *
 * `refs` carries the accessibility refs the agent sees (`e1`, `e2`, …).
 * `x`/`y`/`w`/`h` are optional because the MCP server only knows geometry
 * when Playwright reported a bounding box; a frame with no geometry is still
 * a valid frame — the overlay just has nothing to draw.
 */
export interface BrowserRef {
  ref: string
  role: string
  name: string
  x?: number
  y?: number
  w?: number
  h?: number
}

export interface BrowserFrame {
  /** Frame JSON as delivered by GET /api/browser/frame carries `active`; the
   *  SSE `state` event does not. Both shapes arrive here. */
  active?: boolean
  /** Pixels only, from the aggregator's screencast: merge over the last full frame. */
  live?: boolean
  tool?: string
  url?: string
  title?: string
  ts?: number
  mime?: string
  snapshot?: string
  screenshot_b64?: string
  refs?: BrowserRef[]
}

/** Who may drive the real desktop (app/desktop_lease.py). */
export interface DesktopLease {
  holder: 'human' | 'agent'
  agent_holds: boolean
  remaining_s?: number | null
  epoch?: number
  reason?: string | null
  granted_by?: string | null
  expired?: boolean | null
}

export interface DesktopElement {
  index: number
  role: string
  name: string
  /** [x, y, w, h] in the frame's image pixels, or null when unknown. */
  bounds: number[] | null
}

/** One desktop_capture, as the aggregator publishes it. */
export interface DesktopFrame {
  active?: boolean
  tool?: string
  ts?: number
  capture_id?: string
  kind?: 'window' | 'screen'
  window?: { title?: string; class?: string; address?: string; workspace?: string; focused?: boolean }
  width?: number
  height?: number
  scale?: number
  mime?: string | null
  image_b64?: string | null
  elements?: DesktopElement[]
  summary?: string
  lease?: DesktopLease
}

/** Result of driving the shared browser from the URL bar. `ok` and `error`
 *  are mutually exclusive; a 404 or a timeout arrives as `error`. */
export interface BrowserNavigateResult {
  ok?: boolean
  url?: string
  title?: string
  status?: number
  error?: string
}

/** One event from the Browser tab's pointer or keyboard. Coordinates are frame
 *  pixels (= the agent browser's viewport CSS pixels). */
export type BrowserInputEvent =
  | { kind: 'click'; x: number; y: number; button?: 'left' | 'right' | 'middle'; count?: number }
  | { kind: 'type'; text: string }
  | { kind: 'key'; key: string }
  | { kind: 'scroll'; x: number; y: number; dx: number; dy: number }

export interface BrowserInputResult {
  ok?: boolean
  kind?: string
  error?: string
}

export interface GpuPowerStatus {
  /** `on` / `off` at rest; `stopping` / `starting` while a transition runs. */
  phase: 'on' | 'off' | 'stopping' | 'starting'
  detail: string
  error: string | null
  since: string | null
  /** The programs the switch stopped, and will start again. */
  stopped: string[]
  programs: { id: string; state: string }[]
}

export interface ServiceDetail {
  id: string
  name: string
  unit: string
  port: number
  pid: number | null
  memory: string | null
  cpu: string | null
  tasks: string | null
  activeSince: string | null
  logLines: string[]
  rawStatus: string
}

export interface LloydServiceUnit {
  id: string
  unit: string
  name: string
  activeState: 'active' | 'inactive' | 'failed' | 'unknown'
  subState: string
  port: number | null
  portHealthy: boolean | null
  uptime: string | null
  health: 'healthy' | 'degraded' | 'stopped' | 'unknown'
}

export interface LloydServicesData {
  services: LloydServiceUnit[]
  timestamp: string
}

export interface McpTool {
  name: string
  description: string
  enabled: boolean
  category?: string
}

export interface McpServer {
  name: string
  label: string
  description: string
  enabled: boolean
  tools: McpTool[]
  error?: string
}

export interface ToolDiscoverySettings {
  enabled: boolean
  threshold_tools: number
  baseline_tools: string[]
  max_results_default: number
  max_results_cap: number
  total_tools: number
  active: boolean
}

export interface ToolsData {
  servers: McpServer[]
}

export interface LloydServiceDetail {
  unit: string
  name: string
  pid: number | null
  memory: string | null
  cpu: string | null
  tasks: string | null
  activeSince: string | null
  logLines: string[]
  rawStatus: string
}

// ── Memory types ──────────────────────────────────────────────────────

export interface MemoryStats {
  docCount: number;
  tagCount: number;
  types: Record<string, number>;
  topTags: TagEntry[];
  lastRefresh: string;
}

export interface TagEntry {
  tag: string;
  count: number;
}

export interface MemorySearchResult {
  query: string;
  results: Array<{ path: string; title: string; score: number; snippet: string; summary: string }>;
}

export interface MemoryBrowseEntry {
  name: string;
  type: "file" | "dir";
  size?: number;
  title?: string;
  children?: number;
}

export interface MemoryBrowseResult {
  path: string;
  entries: MemoryBrowseEntry[];
}

export interface MemoryReadResult {
  path: string;
  frontmatter: Record<string, any>;
  content: string;
  lineCount: number;
}

/** One of app/entity_kind.py KINDS. Drives node colour and the legend. */
export type EntityKind =
  | "person" | "project" | "system" | "concept" | "skill" | "task" | "doc" | "entity";

export interface EntitySummary {
  name: string;
  factCount: number;
  kind: EntityKind;
  categories: string[];
}

export interface EntitiesListData {
  entities: EntitySummary[];
  /** Matches for the current query, not the page length. */
  total: number;
  offset: number;
  limit: number;
  returned: number;
  query: string | null;
}

export interface EntityFact {
  fact: string;
  confidence: number;
  category: string;
  event_date?: string | null;
  id?: string;
  created_at?: string | null;
  source_doc?: string | null;
  provenance?: string | null;
  expired_at?: string | null;
  invalid_at?: string | null;
}

export interface EntityRelationship {
  source: string;
  target: string;
  type: string;
  score: number;
  /** The endpoint that is NOT the entity being viewed. */
  other: string;
  provenance?: string | null;
  created_at?: string | null;
  source_doc?: string | null;
  evidence?: string | null;
}

export interface EntityAlias {
  surface: string;
  kind: string;
  origin: string;
  created_at: string;
  report_path?: string | null;
}

export interface EntityDetailData {
  name: string;
  kind: EntityKind;
  facts: EntityFact[];
  factCount: number;
  relationships: EntityRelationship[];
  outbound: EntityRelationship[];
  inbound: EntityRelationship[];
  aliases: EntityAlias[];
  definition?: string | null;
  summary?: string | null;
  includeExpired: boolean;
}

export interface EntityGraphNode {
  id: string;
  label: string;
  /** EntityKind. Was the entity's first fact category, which made a legend
   *  out of `state` and `goal` and called it a node type. */
  type: EntityKind;
  factCount?: number;
  /** Always null from /api/entity-graph — fetch via entityDetail on select. */
  definition?: string | null;
}

export interface EntityGraphEdge {
  source: string;
  target: string;
  type: string;
  weight: number;
  bidirectional?: boolean;
  provenance?: string | null;
  created_at?: string | null;
}

export interface EntityGraphData {
  nodes: EntityGraphNode[];
  edges: EntityGraphEdge[];
  nodeCount: number;
  edgeCount: number;
  includeIsolated: boolean;
  minConfidence: number;
  /** The previous build, answered while a rebuild runs after a store write.
   *  Fetch again shortly to get the fresh one. */
  stale?: boolean;
}

/** The Memory graph's settled layout, entity id → [x, y, z]. */
export type EntityGraphPositions = Record<string, [number, number, number]>;

// ── Autonomy types ──────────────────────────────────────────────────────

export interface AutonomyTask {
  id: number;
  name: string;
  description: string;
  status: string;
  priority: string;
  scheduled_at: string | null;
  next_run: string | null;
  auto_advance: boolean;
  preemptible: boolean;
  pipeline_mode: boolean;
  notify_on_complete: boolean;
  created_at: string;
  updated_at: string;
  created?: string;
  updated?: string;
  runs_per_day: number | null;
  depends_on: number | null;
  pipeline: string | null;
  agent_id: string | null;
  skill_name: string | null;
  model: string | null;
  timeout_seconds: number | null;
  max_retries: number | null;
  preferred_hours: string | null;
  frequency: string | null;
  cron_id: string | null;
  last_run: string | null;
  last_attempt: string | null;
  failure_count: number | null;
  stale_bypass_hours: number | null;
  expected_error_patterns: string[] | null;
  tags?: string[];
  /** Why the scheduler will not dispatch this task right now, computed
   *  server-side by `autonomy.hold_reason` — "paused", "waiting on #42",
   *  "outside hours 00-04,23". Null means nothing is holding it. */
  blocked?: string | null;
}

export interface AutonomyHealthTask {
  task_id: string;
  name: string | null;
  status: string | null;
  frequency?: string | null;
  runs: number;
  successes: number;
  failures: number;
  timeouts: number;
  empty: number;
  silent: number;
  silent_indicator_runs?: number;
  max_turns_runs?: number;
  tool_error_runs?: number;
  /** #5029: monitor-mode runs whose source was unchanged (no session opened). */
  no_change_runs?: number;
  fail_rate: number;
  silent_rate: number;
  gpu_hours: number;
  wasted_hours: number;
  avg_seconds: number;
  max_seconds: number;
  consecutive_failures: number;
  last_success: string | null;
  failure_count?: number;
  /** The #525 evidence verifier's verdict on this task's runs. The server has
   *  sent these since #525 and this file never declared them, which is why the
   *  autonomy tab could not show a rising refutation rate at all (#713).
   *  `refuted_or_insufficient_rate` is null when the window holds no checked
   *  claim — unevaluable, which is not the number 0. `runs_without_bundle` is
   *  the count that explains a null, and read beside `runs_with_bundle` it says
   *  whether the rate describes the task or only a slice nobody chose. */
  runs_with_bundle?: number;
  runs_without_bundle?: number;
  claims_checked?: number;
  claims_verified?: number;
  claims_refuted?: number;
  claims_insufficient?: number;
  gap_runs?: number;
  refuted_or_insufficient_rate?: number | null;
}

/** One task's claim tally, as it appears inside an artifact entry (`per_task`)
 *  and inside the rollup's `per_task` map (#713). Same fields as the evidence
 *  block on `AutonomyHealthTask`, so a per-artifact number and a per-task one
 *  are the same measurement read through two doors. */
export interface AutonomyHealthClaimTally {
  runs_with_bundle: number;
  runs_without_bundle: number;
  claims_checked: number;
  claims_verified: number;
  claims_refuted: number;
  claims_insufficient: number;
  refuted_or_insufficient_rate: number | null;
}

/** One artifact in the #713 rollup: every claim the fleet made about one
 *  `check.path`, and which tasks made them. */
export interface AutonomyHealthArtifactEntry {
  path: string;
  claims_checked: number;
  claims_verified: number;
  claims_refuted: number;
  claims_insufficient: number;
  refuted_or_insufficient: number;
  refuted_or_insufficient_rate: number | null;
  /** Every task that claimed something about this artifact — the pair no
   *  per-task row can show: the job that asserted it, and the job whose run
   *  proved it false. */
  task_ids: string[];
  per_task: Record<string, AutonomyHealthClaimTally>;
}

/** `health.artifacts`: refuted-or-insufficient claims grouped by the artifact
 *  they were made about, most-misreported first (#713). */
export interface AutonomyHealthClaimRollup {
  entries: AutonomyHealthArtifactEntry[];
  artifacts_checked: number;
  artifacts_with_refutations: number;
  runs_with_bundle: number;
  runs_without_bundle: number;
  claims_checked: number;
  claims_verified: number;
  claims_refuted: number;
  claims_insufficient: number;
  /** Claims whose check named no path: in every total, on no entry. */
  claims_without_path: number;
  refuted_or_insufficient_rate: number | null;
  unevaluable: boolean;
  unevaluable_reason: string | null;
  per_task: Record<string, AutonomyHealthClaimTally>;
}

/** An `idle_tasks` row: a task file with no run row inside the requested window.
 *
 * The two rates are null here and numeric on `tasks` (#1401). Over zero runs
 * there is no rate to report, and the 0.0 this row used to carry from a
 * hard-coded literal was byte-identical to a task that ran and passed. Nothing
 * renders `idle_tasks` today, so this split is what keeps the declared shape
 * from claiming a measurement the server no longer sends. */
export interface AutonomyHealthIdleTask
  extends Omit<AutonomyHealthTask, "fail_rate" | "silent_rate"> {
  fail_rate: number | null;
  silent_rate: number | null;
  unobserved_in_window?: boolean;
}

export interface AutonomyHealth {
  days: number;
  generated_at: string;
  fleet: {
    runs: number;
    failures: number;
    fail_rate: number;
    gpu_hours: number;
    wasted_hours: number;
    empty_runs: number;
    timeout_runs: number;
    /** #5029: monitor-mode runs whose source was unchanged (no session opened). */
    no_change_runs?: number;
    active_tasks: number;
    failed_tasks: string[];
    paused_tasks: string[];
    /** Present only when `workers.db` holds less history than `days` asks for
     * (#1401): the stamp of the oldest run row the verdict read, and the hours
     * of the requested window it actually rests on. `days` is a request; these
     * two are the measurement. */
    oldest_input?: string | null;
    window_clamped_to_hours?: number | null;
    /** Fleet-wide evidence-verifier totals (#525), undeclared until #713. */
    claims_checked?: number;
    claims_verified?: number;
    claims_refuted?: number;
    claims_insufficient?: number;
    runs_with_bundle?: number;
    runs_without_bundle?: number;
    refuted_or_insufficient_rate?: number | null;
    /** Why that rate is null, or null when it isn't (#713). A null the consumer
     *  cannot explain is the trap #1401 exists to close, so the sentence ships
     *  with the number. */
    evidence_unevaluable_reason?: string | null;
  };
  tasks: AutonomyHealthTask[];
  /** Refuted-or-insufficient claims grouped by artifact, most-misreported first
   *  (#713). Present on every response the current server sends; optional here
   *  so a cached pre-#713 payload cannot fail the page. */
  artifacts?: AutonomyHealthClaimRollup;
  idle_tasks: AutonomyHealthIdleTask[];
}

export interface TodoItem {
  content: string
  status: 'pending' | 'in_progress' | 'completed'
  activeForm: string
  stage?: number
}

export interface PlanStage {
  n: number
  title: string
  summary?: string
}

export interface SessionPlan {
  plan_mode: boolean
  plan_md_path?: string
  stages?: PlanStage[]
  created_at?: string
  drafted_at?: string
  committed_at?: string
  cancelled_at?: string
}

export interface SessionGoal {
  text?: string
  set_at?: string
  achieved_at?: string | null
  attempts?: number
}

export interface ActiveProc {
  pid: number
  sdk_session_id: string | null
  session_id: string | null
  model: string | null
  preview: string
  created_at: string | null
  streaming: boolean
}

// The chrome side-panel build sets VITE_API_BASE='http://127.0.0.1:8080/api'.
// It gets through because `server.py` gates /api/* on the ASGI peer address:
// `ApiPeerGate` asks `_is_trusted_peer` about `scope["client"]` alone — never a
// `Host` or `X-Forwarded-For` header — and loopback is inside the trusted set,
// so a loopback call needs no client certificate. The main web app keeps the
// relative '/api' default and reaches the backend through the Vite proxy, whose
// xfwd forwarding *replaces* that peer address with the browser's own; what
// admits the browser is its address sitting inside the trusted network set.
const API_BASE = (import.meta.env.VITE_API_BASE as string | undefined) || '/api'

export const api = {
  streamMessage(
    text: string,
    clientId: string,
    sessionId: string | undefined,
    callbacks: {
      onSession?: (sessionId: string) => void
      onToolStart?: (callId: string, name: string, args: string, contextTokens?: number, summary?: string) => void
      onToolComplete?: (callId: string, name: string, result: string, images?: ToolImageRef[]) => void
      onToolProgress?: (name: string, preview: string) => void
      onTextDelta?: (text: string) => void
      onThinkingDelta?: (text: string) => void
      /** The loop discarded the iteration whose deltas were just streamed
       *  (`iteration_retry`); take `discarded_*_chars` back off the live bubble. */
      onRetry?: (frame: RetryFrame) => void
      /** One reasoning phase ended. `seq` orders phases within the turn and
       *  `iteration` names the agent-loop iteration, matching the
       *  `role: 'thinking'` row the backend persists for the same phase. */
      onThinkingDone?: (fullText: string, durationMs?: number, seq?: number, iteration?: number) => void
      onDone?: (response: string, sessionId: string, stats?: TurnStats, reasoning?: string, cancelled?: boolean, reasoningMs?: number) => void
      onError?: (detail: string) => void
      onAborted?: () => void
      onQueueState?: (state: QueueState) => void
      /** The backend refused the turn with 503 + `X-Lloyd-Landing`: it is
       *  applying a code update (automod landing/flush). streamMessage holds
       *  the message and resends it itself once the drain clears — this
       *  callback only exists so the UI can say so instead of erroring.
       *  It may fire more than once per message (the resend can meet the
       *  restart's own drain); dedupe in the handler. */
      onLandingWait?: (detail: string) => void
      /** #5032: a steer reached the model, after the tool batch in flight.
       *  `messageId` is the persisted user row's id. */
      onSteerDelivered?: (text: string, messageId: string, steerIds: string[]) => void
      /** #5032: a steer arrived after the turn's last iteration head; the
       *  backend queued it as the next user turn. */
      onSteerFollowup?: (text: string, followupTurnId: string) => void
      /** #5032: a steer the turn never placed was dropped (Stop, landing,
       *  shutdown); its text comes back so the composer can restore it. */
      onSteerReturned?: (text: string, reason: string) => void
    },
    model?: string,
    think?: string,
  ): AbortController {
    const controller = new AbortController()
    // How long a message refused during a landing is held before giving up.
    // The drain-late promoter keeps the refusal window to roughly the quiet
    // polls plus the reboot, but an eager landing (venv, agent-services/)
    // still drains up to its idle budget, so hold generously.
    const landingDeadline = Date.now() + 10 * 60_000
    const sleep = (ms: number) => new Promise<void>((resolve) => {
      const t = setTimeout(resolve, ms)
      controller.signal.addEventListener('abort', () => { clearTimeout(t); resolve() }, { once: true })
    })
    const attempt = (): Promise<void> => fetch(`${API_BASE}/message/stream`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text, client_id: clientId, session_id: sessionId, ...(model ? { model } : {}), ...(think ? { think } : {}) }),
      signal: controller.signal,
    }).then(async (response) => {
      if (!response.ok || !response.body) {
        if (response.status === 503 && response.headers.get('X-Lloyd-Landing')) {
          // Hold the message and poll the drain flag until it clears. A
          // no-restart flush clears it without a reboot, so the flag — not
          // a new boot — is the resend condition; a poll the backend does
          // not answer is the reboot itself, so a failed fetch means keep
          // waiting. The 503 fired before the turn existed, so a resend
          // can never double-send.
          let detail = ''
          try { detail = String((await response.json())?.detail ?? '') } catch { /* body optional */ }
          callbacks.onLandingWait?.(detail)
          while (Date.now() < landingDeadline && !controller.signal.aborted) {
            await sleep(2500)
            if (controller.signal.aborted) break
            try {
              const poll = await fetch(`${API_BASE}/automod/drain`, { signal: controller.signal })
              if (poll.ok && !(await poll.json()).draining) return attempt()
            } catch { /* backend mid-restart: keep waiting */ }
          }
          if (controller.signal.aborted) callbacks.onAborted?.()
          else callbacks.onError?.(detail || 'Lloyd is still applying a code update; try again in a minute.')
          return
        }
        try {
          const errData = await response.json()
          callbacks.onError?.(errData.detail || `HTTP ${response.status}`)
        } catch {
          callbacks.onError?.(`HTTP ${response.status}`)
        }
        return
      }
      const reader = response.body.getReader()
      const decoder = new TextDecoder()
      let buffer = ''

      while (true) {
        const { done, value } = await reader.read()
        if (done) break
        buffer += decoder.decode(value, { stream: true })

        // Parse SSE events from buffer
        const parts = buffer.split('\n\n')
        buffer = parts.pop() || ''

        for (const part of parts) {
          const lines = part.split('\n')
          let eventType = ''
          let data = ''
          for (const line of lines) {
            if (line.startsWith('event: ')) eventType = line.slice(7)
            else if (line.startsWith('data: ')) data = line.slice(6)
          }
          if (!eventType || !data) continue
          try {
            const payload = JSON.parse(data)
            switch (eventType) {
              case 'session': callbacks.onSession?.(payload.session_id); break
              case 'tool_start': callbacks.onToolStart?.(payload.call_id, payload.name, payload.args, payload.context_tokens, payload.summary); break
              case 'tool_complete': callbacks.onToolComplete?.(payload.call_id, payload.name, payload.result, payload.images); break
              case 'tool_progress': callbacks.onToolProgress?.(payload.name, payload.preview); break
              case 'text_delta': callbacks.onTextDelta?.(payload.text); break
              case 'thinking_delta': callbacks.onThinkingDelta?.(payload.text); break
              case 'retry': callbacks.onRetry?.(payload as RetryFrame); break
              case 'thinking_done': callbacks.onThinkingDone?.(payload.text, payload.duration_ms, payload.seq, payload.iteration); break
              case 'done': callbacks.onDone?.(payload.response, payload.session_id, payload.stats, payload.reasoning, payload.cancelled, payload.reasoning_ms); break
              case 'error': callbacks.onError?.(payload.detail); break
              case 'queue_state': callbacks.onQueueState?.(payload as QueueState); break
              case 'steer_delivered': callbacks.onSteerDelivered?.(payload.text, payload.message_id, payload.steer_ids ?? []); break
              case 'steer_followup': callbacks.onSteerFollowup?.(payload.text, payload.followup_turn_id); break
              case 'steer_returned': callbacks.onSteerReturned?.(payload.text, payload.reason); break
            }
          } catch { /* skip malformed */ }
        }
      }
    }).catch((err) => {
      if (err.name === 'AbortError') callbacks.onAborted?.()
      else callbacks.onError?.(err.message)
    })
    attempt()
    return controller
  },

  async loadMessages(sessionKey: string, limit = 50): Promise<ApiResponse> {
    // Try the new endpoint first
    try {
      const response = await fetch(`${API_BASE}/messages/${encodeURIComponent(sessionKey)}`)
      if (response.ok) {
        const data = await response.json()
        return { success: true, messages: data.messages, session_id: data.session_key, model: data.model }
      }
    } catch (err) {
      console.warn('Failed to load messages via new endpoint, trying old:', err)
    }
    // Fallback to old endpoint
    const response = await fetch(`${API_BASE}/messages?session_key=${encodeURIComponent(sessionKey)}&limit=${limit}`)
    return response.json()
  },

  async getSessionStatus(sessionId: string): Promise<{ streaming: boolean }> {
    const response = await fetch(`${API_BASE}/sessions/${encodeURIComponent(sessionId)}/status`)
    return response.json()
  },

  async getSessionTodos(sessionId: string): Promise<TodoItem[]> {
    const response = await fetch(`${API_BASE}/sessions/${encodeURIComponent(sessionId)}/todos`)
    if (!response.ok) return []
    const data = await response.json()
    return Array.isArray(data?.todos) ? data.todos : []
  },

  async getSessionPlan(sessionId: string): Promise<SessionPlan> {
    const response = await fetch(`${API_BASE}/sessions/${encodeURIComponent(sessionId)}/plan`)
    if (!response.ok) return { plan_mode: false }
    const data = await response.json()
    return (data?.plan as SessionPlan) || { plan_mode: false }
  },

  async getSessionPlanDocument(sessionId: string): Promise<{ plan_md_path: string; plan_md: string }> {
    const response = await fetch(`${API_BASE}/sessions/${encodeURIComponent(sessionId)}/plan/document`)
    if (!response.ok) return { plan_md_path: '', plan_md: '' }
    return response.json()
  },

  async enterPlanMode(sessionId: string): Promise<{ plan_mode: boolean; session_id: string }> {
    const response = await fetch(
      `${API_BASE}/sessions/${encodeURIComponent(sessionId)}/plan_mode/enter`,
      { method: 'POST' },
    )
    return response.json()
  },

  async exitPlanMode(sessionId: string): Promise<{ plan_mode: boolean; session_id: string }> {
    const response = await fetch(
      `${API_BASE}/sessions/${encodeURIComponent(sessionId)}/plan_mode/exit`,
      { method: 'POST' },
    )
    return response.json()
  },

  async getSessionGoal(sessionId: string): Promise<SessionGoal> {
    const response = await fetch(`${API_BASE}/sessions/${encodeURIComponent(sessionId)}/goal`)
    if (!response.ok) return {}
    const data = await response.json()
    return (data?.goal as SessionGoal) || {}
  },

  async setSessionGoal(sessionId: string, text: string): Promise<{ goal: SessionGoal; session_id: string }> {
    const response = await fetch(
      `${API_BASE}/sessions/${encodeURIComponent(sessionId)}/goal`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text }),
      },
    )
    if (!response.ok) {
      const err = await response.json().catch(() => ({ detail: `HTTP ${response.status}` }))
      throw new Error(err.detail || `HTTP ${response.status}`)
    }
    return response.json()
  },

  async clearSessionGoal(sessionId: string): Promise<{ session_id: string; cleared: boolean }> {
    const response = await fetch(
      `${API_BASE}/sessions/${encodeURIComponent(sessionId)}/goal`,
      { method: 'DELETE' },
    )
    if (!response.ok) {
      const err = await response.json().catch(() => ({ detail: `HTTP ${response.status}` }))
      throw new Error(err.detail || `HTTP ${response.status}`)
    }
    return response.json()
  },

  async cancelSession(
    sessionId: string,
    options: { drainPending?: boolean } = {},
  ): Promise<{ cancelled: boolean; drained: number; detail?: string }> {
    const qs = options.drainPending ? '?drain_pending=true' : ''
    const response = await fetch(
      `${API_BASE}/sessions/${encodeURIComponent(sessionId)}/cancel${qs}`,
      { method: 'POST' },
    )
    return response.json()
  },

  /** Put back the files a turn wrote. Omit `paths` for all of them. */
  async revertTurn(
    sessionId: string,
    turnId: string,
    paths?: string[],
  ): Promise<{ session_id: string; turn_id: string; results: RevertResult[] }> {
    const response = await fetch(
      `${API_BASE}/sessions/${encodeURIComponent(sessionId)}/turns/${encodeURIComponent(turnId)}/revert`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(paths ? { paths } : {}),
      },
    )
    if (!response.ok) {
      throw new Error(`revert failed: ${response.status} ${await response.text()}`)
    }
    return response.json()
  },

  /** #5032: steer the turn running on `sessionId`. The text is delivered as
   *  a user message after the tool batch in flight; the turn's own stream
   *  reports it (`onSteerDelivered`). Throws `SteerError` with the backend's
   *  status and reason on a refusal — 409 when no turn is running. */
  async steerSession(sessionId: string, text: string): Promise<SteerAccepted> {
    const response = await fetch(
      `${API_BASE}/sessions/${encodeURIComponent(sessionId)}/steer`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text }),
      },
    )
    if (!response.ok) {
      let detail = `HTTP ${response.status}`
      try { detail = String((await response.json())?.detail ?? detail) } catch { /* body optional */ }
      throw new SteerError(response.status, detail)
    }
    return response.json()
  },

  async getSessionQueue(sessionId: string): Promise<QueueState> {
    const response = await fetch(`${API_BASE}/sessions/${encodeURIComponent(sessionId)}/queue`)
    return response.json()
  },

  async injectAmbient(
    sessionId: string,
    text: string,
    dedupKey?: string,
  ): Promise<{ turn_id: string; source: string; preempted: boolean; dropped: string[]; deduped: boolean; queue: QueueState }> {
    const response = await fetch(`${API_BASE}/sessions/${encodeURIComponent(sessionId)}/inject`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text, ...(dedupKey ? { dedup_key: dedupKey } : {}) }),
    })
    return response.json()
  },

  async listSessions(): Promise<ApiResponse> {
    const response = await fetch(`${API_BASE}/sessions`)
    return response.json()
  },

  // Every run that is not a conversation: autonomy tasks and worker jobs.
  // The other half of the history bifurcation — `listSessions` is chats and
  // excludes these, and the Background tab is the only page that reads this.
  //
  // The ENVELOPE is returned rather than `sessions` alone, because two of its numbers
  // are only readable there and the Runs panel needs both (#2648): `count` so
  // "Showing 150 runs" can say what it is a window of, and `bench_hidden` so the panel
  // can offer to reveal transcripts it knows are being withheld instead of guessing.
  // `includeBench` is the explicit opt-in that puts the bench family back — a class
  // filter only; it does not resize the `limit` window, which is why the panel can
  // toggle it without moving the non-bench rows (`app/routers/sessions.py`).
  listBackgroundSessions: (
    limit = 100,
    includeBench = false,
  ): Promise<{
    sessions: BackgroundSession[]; count: number; scanned?: number;
    bench_hidden?: number;
  }> => {
    const params = new URLSearchParams({ limit: String(limit) })
    if (includeBench) params.set("include_bench", "true")
    return fetch(`${API_BASE}/background/sessions?${params}`).then(r => {
      if (!r.ok) throw new Error(`background sessions: ${r.status}`)
      return r.json()
    })
  },

  // Display metadata for one session, without pulling the whole list.
  // The chat header uses this to name the session it is showing.
  getSessionMeta: (sessionId: string): Promise<SessionMeta> =>
    fetch(`${API_BASE}/sessions/${encodeURIComponent(sessionId)}/meta`).then(r => {
      if (!r.ok) throw new Error(`session meta ${sessionId}: ${r.status}`)
      return r.json()
    }),

  async clearSession(sessionKey: string): Promise<ApiResponse> {
    const response = await fetch(`${API_BASE}/clear`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_key: sessionKey }),
    })
    return response.json()
  },

  async getModels(): Promise<{ models: ModelInfo[] }> {
    const response = await fetch(`${API_BASE}/models`)
    return response.json()
  },

  async switchModel(model: string, sessionId?: string): Promise<{ success: boolean; model: string; session_id?: string }> {
    const response = await fetch(`${API_BASE}/model/switch`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model, session_id: sessionId }),
    })
    return response.json()
  },

  backlogBoards(): Promise<BacklogBoard[]> {
    return fetch(`${API_BASE}/backlog/boards`).then(r => r.json()).then(d => Array.isArray(d) ? d : [])
  },

  backlogTasks(params?: Record<string, string>): Promise<BacklogTask[]> {
    const qs = params ? '?' + new URLSearchParams(params).toString() : ''
    return fetch(`${API_BASE}/backlog/tasks${qs}`).then(r => r.json()).then(d => Array.isArray(d) ? d : [])
  },

  // One item with its **complete** body. The list route ships a 300-character
  // snippet (`description_snippet`) because 1,122 rows carrying whole bodies was
  // 9 MB of a 9.2 MB response for two rendered lines; the body is here instead.
  // This is the modal's only acceptable source for `description` — see
  // TaskModal, which refuses to post a description it did not read from here.
  backlogTask(id: number): Promise<BacklogTask> {
    return fetch(`${API_BASE}/backlog/task/${id}`).then(r => {
      if (!r.ok) throw new Error(`task ${id} fetch failed: ${r.status}`)
      return r.json()
    })
  },

  // These three threw away the response. `fetch` does not reject on 4xx, so a
  // refused write — a malformed-frontmatter 409, an invalid status, an
  // unresolvable board — resolved successfully and the task modal closed as
  // though it had saved. Raise so the caller can say what happened.
  async backlogUpdateTask(id: number, updates: Record<string, any>): Promise<void> {
    const r = await fetch(`${API_BASE}/backlog/task-update`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id, ...updates }),
    })
    if (!r.ok) {
      const err = await r.json().catch(() => ({}))
      throw new Error(err?.detail || `task-update failed: ${r.status}`)
    }
  },

  async backlogDeleteTask(id: number): Promise<void> {
    const r = await fetch(`${API_BASE}/backlog/task-delete`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id }),
    })
    if (!r.ok) {
      const err = await r.json().catch(() => ({}))
      throw new Error(err?.detail || `task-delete failed: ${r.status}`)
    }
  },

  // Skills are read-only here (#1293): no toggle, save or refresh route
  // exists, and a skill is retired or edited in the vault, not by a flag.
  skills(): Promise<SkillsData> {
    return fetch(`${API_BASE}/skills`).then(r => r.json()).then(d => ({
      workspace: Array.isArray(d?.workspace) ? d.workspace : [],
      bundled: Array.isArray(d?.bundled) ? d.bundled : [],
    }))
  },

  skillContent(name: string): Promise<{ content: string; location: string }> {
    return fetch(`${API_BASE}/skill-content?name=${encodeURIComponent(name)}`).then(r => r.json())
  },

  tools(): Promise<ToolsData> {
    return fetch(`${API_BASE}/tools`).then(r => r.json()).then(d => ({
      servers: Array.isArray(d?.servers) ? d.servers : [],
    }))
  },

  async toolToggle(
    payload:
      | { type: 'server'; server: string; enabled: boolean }
      | { type: 'tool'; server: string; tool: string; enabled: boolean }
      | { type: 'baseline'; tool: string; enabled: boolean }
  ): Promise<void> {
    await fetch(`${API_BASE}/tool-toggle`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    })
  },

  // Progressive tool discovery (config knobs under harness.tool_search).
  toolDiscovery(): Promise<ToolDiscoverySettings> {
    return fetch(`${API_BASE}/tool-discovery`).then(r => r.json())
  },

  async setToolDiscovery(
    patch: Partial<Pick<ToolDiscoverySettings,
      'enabled' | 'threshold_tools' | 'baseline_tools' |
      'max_results_default' | 'max_results_cap'>>,
  ): Promise<void> {
    await fetch(`${API_BASE}/tool-discovery`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch),
    })
  },

  async backlogCreateTask(data: {
    name: string
    description?: string
    /** Board name. Preferred over `board_id`; see BacklogTask.board. */
    board?: string
    board_id?: number
    status?: string
    tags?: string[]
    priority?: string
  }): Promise<void> {
    const r = await fetch(`${API_BASE}/backlog/task-create`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(data),
    })
    if (!r.ok) {
      const err = await r.json().catch(() => ({}))
      throw new Error(err?.detail || `task-create failed: ${r.status}`)
    }
  },

  services(): Promise<ServicesData> {
    return fetch(`${API_BASE}/services`).then(r => r.json())
  },

  serviceDetail(id: string): Promise<ServiceDetail> {
    return fetch(`${API_BASE}/services/detail?id=${encodeURIComponent(id)}`).then(r => r.json())
  },

  async serviceAction(serviceId: string, action: 'start' | 'stop' | 'restart'): Promise<void> {
    await fetch(`${API_BASE}/services/action`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ serviceId, action }),
    })
  },

  gpuPower(): Promise<GpuPowerStatus> {
    return fetch(`${API_BASE}/services/gpu-power`).then(r => r.json())
  },

  async setGpuPower(on: boolean): Promise<GpuPowerStatus> {
    const r = await fetch(`${API_BASE}/services/gpu-power`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ on }),
    })
    if (!r.ok) {
      const err = await r.json().catch(() => ({}))
      throw new Error(err?.detail || `gpu-power failed: ${r.status}`)
    }
    return r.json()
  },

  lloydServices(): Promise<LloydServicesData> {
    return fetch(`${API_BASE}/agent-services`).then(r => r.json())
  },

  lloydServiceDetail(unit: string): Promise<LloydServiceDetail> {
    return fetch(`${API_BASE}/agent-services/detail?unit=${encodeURIComponent(unit)}`).then(r => r.json())
  },

  async lloydServiceAction(serviceId: string, action: 'start' | 'stop' | 'restart'): Promise<void> {
    await fetch(`${API_BASE}/services/action`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ serviceId, action }),
    })
  },

  // Memory / Vault
  memoryStats: (): Promise<MemoryStats> =>
    fetch(`${API_BASE}/memory/stats`).then(r => r.json()),
  memorySearch: (q: string, limit = 10): Promise<MemorySearchResult> =>
    fetch(`${API_BASE}/memory/search?q=${encodeURIComponent(q)}&limit=${limit}`).then(r => r.json()),
  memoryBrowse: (path = ''): Promise<MemoryBrowseResult> =>
    fetch(`${API_BASE}/memory/browse?path=${encodeURIComponent(path)}`).then(r => r.json()),
  memoryRead: async (path: string): Promise<MemoryReadResult> => {
    const r = await fetch(`${API_BASE}/memory/read?path=${encodeURIComponent(path)}`)
    if (!r.ok) throw new Error(`memory_read failed (${r.status}): ${path}`)
    return r.json()
  },
  async memorySave(path: string, content: string, frontmatter?: Record<string, unknown>): Promise<{ ok: boolean }> {
    const res = await fetch(`${API_BASE}/memory/save`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path, content, frontmatter }),
    })
    return res.json()
  },

  // Entity / knowledge graph
  entityList: (limit = 200, opts: { q?: string; offset?: number } = {}): Promise<EntitiesListData> => {
    const p = new URLSearchParams({ limit: String(limit), offset: String(opts.offset ?? 0) });
    if (opts.q) p.set("q", opts.q);
    return fetch(`${API_BASE}/entities?${p}`).then(r => r.json());
  },
  entityDetail: (name: string, opts: { includeExpired?: boolean } = {}): Promise<EntityDetailData> => {
    const p = new URLSearchParams({ name });
    if (opts.includeExpired) p.set("include_expired", "1");
    return fetch(`${API_BASE}/entity?${p}`).then(r => r.json());
  },
  entityGraph: (opts: { includeIsolated?: boolean; limit?: number; minConfidence?: number } = {}): Promise<EntityGraphData> => {
    const p = new URLSearchParams();
    if (opts.includeIsolated) p.set("include_isolated", "1");
    if (opts.limit) p.set("limit", String(opts.limit));
    if (opts.minConfidence) p.set("min_confidence", String(opts.minConfidence));
    const qs = p.toString();
    return fetch(`${API_BASE}/entity-graph${qs ? "?" + qs : ""}`).then(r => r.json());
  },
  entityGraphLayout: (): Promise<{ positions: EntityGraphPositions }> =>
    fetch(`${API_BASE}/entity-graph/layout`).then(r => r.json()),
  saveEntityGraphLayout: (positions: EntityGraphPositions): Promise<{ ok: boolean; count: number }> =>
    fetch(`${API_BASE}/entity-graph/layout`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ positions }),
    }).then(r => r.json()),

  // Autonomy
  autonomyTasks: (): Promise<{ tasks: AutonomyTask[] }> =>
    fetch(`${API_BASE}/autonomy/tasks`).then(r => r.json()),
  autonomyHealth: (days = 7): Promise<AutonomyHealth> =>
    fetch(`${API_BASE}/autonomy/health?days=${days}`).then(r => r.json()),
  autonomyWriteTask: async (data: Record<string, any>): Promise<any> => {
    const res = await fetch(`${API_BASE}/autonomy/task-write`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(data),
    })
    return res.json()
  },
  autonomyDeleteTask: async (id: number): Promise<any> => {
    const res = await fetch(`${API_BASE}/autonomy/task-delete`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id }),
    })
    return res.json()
  },
  autonomyRuns: (taskId: number, limit = 20): Promise<{ runs: any[] }> =>
    fetch(`${API_BASE}/autonomy/runs?task_id=${taskId}&limit=${limit}`).then(r => r.json()),

  // Workers (unified work queue)
  workersStatus: (): Promise<{
    initialized: boolean
    workers_enabled?: boolean
    pool?: { running: boolean; paused: boolean; slots: number; in_flight: Record<string, any>; in_flight_count: number
             kv_gate?: KvGateState }
    depth?: Record<string, Record<string, number>>
    sources?: Array<{ name: string; enabled: boolean; interval_seconds?: number; max_inflight?: number; depth?: Record<string, number> }>
  }> => fetch(`${API_BASE}/workers/status`).then(r => r.json()),
  // Per-source health: config, queue depth, outcome rollup, recent runs.
  // `workersStatus` reports only what a source is allowed to do; this is
  // whether it works.
  // #4108: the top-level pair is kept, not dropped. `days` below is the REQUEST;
  // when `workers.db` holds less history than it asks for the whole payload spans
  // only `window_clamped_to_hours`, so a rollup that rests on 257.8 h of runs has
  // to be able to say so (#2127, mirroring #1401's `AutonomyHealth.fleet`). Both
  // optional because a backend older than #2127 sends neither key, and nullable
  // because the route emits `null` for a store that does cover its window. `0.0` is
  // a clamp, not an absence. Fleet-wide: `oldest_input` is `MIN(completed_at)` over
  // every source, never one source's own history.
  workersHealth: (
    days = 7, runs = 10,
  ): Promise<{
    initialized: boolean
    days: number
    oldest_input?: string | null
    window_clamped_to_hours?: number | null
    sources: WorkerSourceHealth[]
  }> =>
    fetch(`${API_BASE}/workers/health?days=${days}&runs=${runs}`).then(r => {
      if (!r.ok) throw new Error(`workers health: ${r.status}`)
      return r.json()
    }),

  workersQueue: (opts: { state?: string; source?: string; limit?: number } = {}): Promise<{ items: any[] }> => {
    const q = new URLSearchParams()
    if (opts.state) q.set('state', opts.state)
    if (opts.source) q.set('source', opts.source)
    if (opts.limit) q.set('limit', String(opts.limit))
    return fetch(`${API_BASE}/workers/queue?${q.toString()}`).then(r => r.json())
  },
  workersRuns: (opts: { source?: string; task_id?: string; limit?: number } = {}): Promise<{ runs: any[] }> => {
    const q = new URLSearchParams()
    if (opts.source) q.set('source', opts.source)
    if (opts.task_id) q.set('task_id', opts.task_id)
    if (opts.limit) q.set('limit', String(opts.limit))
    return fetch(`${API_BASE}/workers/runs?${q.toString()}`).then(r => r.json())
  },
  workersEnqueue: (data: { source: string; kind: string; payload?: Record<string, unknown>; priority?: number; dedup_key?: string }): Promise<{ id?: number; coalesced?: boolean }> =>
    fetch(`${API_BASE}/workers/enqueue`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(data),
    }).then(r => r.json()),
  workersPause: (paused: boolean): Promise<{ paused: boolean }> =>
    fetch(`${API_BASE}/workers/pause`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      // #2655: the hold journal records WHO named a pause, and the row it wrote for
      // every click was `unattributed`. There is no signed-in user to send here, so
      // the console names itself; a caller that says nothing still journals as unnamed.
      body: JSON.stringify({ paused, actor: 'mission-control' }),
    }).then(r => r.json()),
  workersEnable: (enabled: boolean): Promise<{ enabled: boolean }> =>
    fetch(`${API_BASE}/workers/enable`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled }),
    }).then(r => r.json()),
  /** The review lane's list (#3548). `status` narrows SERVER-SIDE, before the cap:
   * `pending` is the only way to reach the whole pile the producer's
   * `max_staged_pending` bound counts, because the newest-mtime window used to be
   * shared with notes that need no review — 300 rows reached 167 of 325 pending on
   * 2026-10-29 and dropped 158 back to 2026-09-22. `dropped_by_limit` is what stops a
   * capped list reading as an empty pile; `pending_count` is the figure
   * /api/workers/health publishes for the same pile. */
  workersPending: (opts: { source?: string; limit?: number; status?: string } = {}): Promise<{
    items: Array<{
      path: string
      source: string
      date: string
      filename: string
      size_bytes: number
      mtime: string
      frontmatter: Record<string, any>
      preview: string
      status?: string
    }>
    sources: string[]
    pending_count?: number
    matched_count?: number
    dropped_by_limit?: number
    cap?: number
  }> => {
    const q = new URLSearchParams()
    if (opts.source) q.set('source', opts.source)
    q.set('limit', String(opts.limit ?? 200))
    if (opts.status) q.set('status', opts.status)
    return fetch(`${API_BASE}/workers/pending?${q.toString()}`).then(r => r.json())
  },
  workersPendingRead: (path: string): Promise<{
    path: string
    source: string | null
    frontmatter: Record<string, any>
    body: string
    raw: string
  }> => fetch(`${API_BASE}/workers/pending/read?path=${encodeURIComponent(path)}`).then(r => r.json()),
  workersPendingPromote: (data: { path: string; destination?: string; filename?: string }): Promise<{ promoted: boolean; from: string; to: string }> =>
    fetch(`${API_BASE}/workers/pending/promote`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(data),
    }).then(async r => {
      if (!r.ok) throw new Error((await r.json()).detail || `HTTP ${r.status}`)
      return r.json()
    }),
  workersPendingReject: (path: string): Promise<{ rejected: boolean; from: string; to: string }> =>
    fetch(`${API_BASE}/workers/pending/reject`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path }),
    }).then(r => r.json()),

  // Active SDK session subprocesses
  // Live browser session mirror (#278) — the frame that was current when the
  // agent last touched the browser. SSE /api/browser/state delivers the
  // updates; this is the cold-start read so a fresh tab isn't blank.
  getBrowserFrame: (): Promise<BrowserFrame> =>
    fetch(`${API_BASE}/browser/frame`).then(r => r.json()),

  // The Browser tab's URL bar. A failed navigation (bad host, timeout) comes
  // back as a 200 carrying `error` — it is an answer for the user to read,
  // not a broken request — so callers must check the body, not the status.
  browserNavigate: (url: string): Promise<BrowserNavigateResult> =>
    fetch(`${API_BASE}/browser/navigate`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url }),
    }).then(r => r.json()),

  // The Browser tab's pointer and keyboard. Like the URL bar, a failure the
  // page caused comes back 200 with `error`. A `type` body can be a password:
  // never log the event.
  browserInput: (event: BrowserInputEvent): Promise<BrowserInputResult> =>
    fetch(`${API_BASE}/browser/input`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(event),
    }).then(r => r.json()),

  // Desktop computer use: the last capture, and the lease only a human grants.
  getDesktopFrame: (): Promise<DesktopFrame> =>
    fetch(`${API_BASE}/desktop/frame`).then(r => r.json()),
  setDesktopLease: (op: 'grant' | 'revoke', minutes?: number): Promise<DesktopLease> =>
    fetch(`${API_BASE}/desktop/lease`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ op, minutes }),
    }).then(r => r.json()),

  getActiveProcs: (): Promise<{ procs: ActiveProc[] }> =>
    fetch(`${API_BASE}/sessions/active-procs`).then(r => r.json()),
  killSessionProc: (sessionId: string): Promise<{ killed: boolean; session_id: string }> =>
    fetch(`${API_BASE}/sessions/${encodeURIComponent(sessionId)}/kill-proc`, { method: 'POST' }).then(r => r.json()),

  // ── Task subagents (P8) ──
  // Live rows from the aggregator; cancel/steer act FOR `sessionId`, which the
  // aggregator checks against the session that spawned the child.
  getSubagents: (): Promise<AgentState['subagents'] & { error?: string }> =>
    fetch(`${API_BASE}/subagents`).then(r => r.json()),
  cancelSubagent: (taskId: string, sessionId: string, reason = ''): Promise<SubagentControlResult> =>
    fetch(`${API_BASE}/subagents/${encodeURIComponent(taskId)}/cancel`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: sessionId, reason }),
    }).then(r => r.json()),
  steerSubagent: (taskId: string, sessionId: string, text: string): Promise<SubagentControlResult> =>
    fetch(`${API_BASE}/subagents/${encodeURIComponent(taskId)}/steer`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: sessionId, text }),
    }).then(r => r.json()),

  // ── Inner Voice ──
  // Patch session metadata: experiment tag + critic opt-in flag +
  // user-turn evaluation flag. All optional — caller sends only what changed.
  patchSession: (
    sessionId: string,
    patch: {
      experiment_id?: string | null
      inner_voice?: boolean
      inner_voice_evaluate_user_turns?: boolean
    },
  ): Promise<{
    session_key: string
    experiment_id: string | null
    inner_voice: boolean
    inner_voice_evaluate_user_turns?: boolean
  }> =>
    fetch(`${API_BASE}/sessions/${encodeURIComponent(sessionId)}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch),
    }).then(r => r.json()),

  // Pre-create a session with Inner Voice flags set so the critic fires
  // on turn 1. The Inner Voice tab uses this for the "+ new chat" button
  // — regular Chat sessions are still created lazily via the
  // streamMessage path.
  createSession: (
    body: {
      model?: string
      platform?: string
      inner_voice?: boolean
      inner_voice_evaluate_user_turns?: boolean
      experiment_id?: string | null
    } = {},
  ): Promise<{
    session_key: string
    session_id: string
    model: string
    platform: string
    inner_voice: boolean
    inner_voice_evaluate_user_turns: boolean
    experiment_id: string | null
  }> =>
    fetch(`${API_BASE}/sessions/create`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }).then(r => {
      if (!r.ok) throw new Error(`createSession failed: ${r.status}`)
      return r.json()
    }),

  innerVoiceState: (sessionId?: string): Promise<InnerVoiceState> => {
    const params = sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : ''
    return fetch(`${API_BASE}/inner_voice/state${params}`).then(r => r.json())
  },

  innerVoiceObservations: (
    sessionId?: string,
    turnId?: string,
    limit = 200,
  ): Promise<{ observations: InnerVoiceObservation[]; count: number }> => {
    const p = new URLSearchParams()
    if (sessionId) p.set('session_id', sessionId)
    if (turnId) p.set('turn_id', turnId)
    p.set('limit', String(limit))
    return fetch(`${API_BASE}/inner_voice/observations?${p}`).then(r => r.json())
  },

  innerVoiceSetVerdict: (
    obsId: number,
    verdict: 'up' | 'down' | null,
  ): Promise<{ id: number; verdict: 'up' | 'down' | null }> =>
    fetch(`${API_BASE}/inner_voice/observations/${obsId}/verdict`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ verdict }),
    }).then(r => {
      if (!r.ok) throw new Error(`verdict failed: ${r.status}`)
      return r.json()
    }),

  innerVoiceEventLog: (
    sessionId: string,
    offset = 0,
    limit = 200,
    expandBlobs = false,
  ): Promise<{
    session_id: string
    events: InnerVoiceEventLogEntry[]
    offset: number
    limit: number
    returned: number
    total: number
  }> => {
    const p = new URLSearchParams({
      session_id: sessionId,
      offset: String(offset),
      limit: String(limit),
      expand_blobs: String(expandBlobs),
    })
    return fetch(`${API_BASE}/inner_voice/event_log?${p}`).then(r => r.json())
  },

  // List sessions opted into Inner Voice (sessions whose JSON has
  // `inner_voice: true`). Used by the InnerVoicePage session picker.
  innerVoiceSessions: (
    limit = 50,
  ): Promise<{ sessions: InnerVoiceSession[]; count: number }> =>
    fetch(`${API_BASE}/inner_voice/sessions?limit=${limit}`).then(r => r.json()),

  // Resolve a single blob hash to its content. Returns 404 on miss.
  innerVoiceEventLogBlob: (
    sha: string,
  ): Promise<{ sha: string; content: string; size: number }> =>
    fetch(`${API_BASE}/inner_voice/event_log/blob/${encodeURIComponent(sha)}`)
      .then(r => {
        if (!r.ok) throw new Error(`blob ${sha} not found (${r.status})`)
        return r.json()
      }),

  // ── LiveKit (Phase 3) ──────────────────────────────────────────────
  // Mint a room-scoped JWT for the browser client. The session_id maps
  // 1:1 to a room (`lloyd-${session_id}`); the agent-worker watches
  // RoomService and joins the same room once a participant connects.
  livekitToken: (
    sessionId: string,
    identity?: string,
  ): Promise<{ url: string; token: string; room: string; identity: string }> =>
    fetch(`${API_BASE}/livekit/token`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: sessionId, identity }),
    }).then(r => {
      if (!r.ok) throw new Error(`livekit/token failed: ${r.status}`)
      return r.json()
    }),

  // ── Voiceprint enrollment ──────────────────────────────────────────
  voiceSpeakersList: (): Promise<{
    profiles: Array<{ name: string; embedding_dim: number; path: string }>
  }> =>
    fetch(`${API_BASE}/voice/speakers`).then(r => {
      if (!r.ok) throw new Error(`voice/speakers failed: ${r.status}`)
      return r.json()
    }),

  voiceSpeakersEnroll: async (
    name: string,
    audio: Blob,
  ): Promise<{ name: string; path: string; duration_s: number; sample_rate: number }> => {
    const fd = new FormData()
    fd.append('name', name)
    fd.append('audio', audio, `${name}.wav`)
    const r = await fetch(`${API_BASE}/voice/speakers/enroll`, { method: 'POST', body: fd })
    if (!r.ok) {
      const err = await r.json().catch(() => ({}))
      throw new Error(err?.detail || `enroll failed: ${r.status}`)
    }
    return r.json()
  },

  voiceSpeakersDelete: async (name: string): Promise<{ deleted: string }> => {
    const r = await fetch(`${API_BASE}/voice/speakers/${encodeURIComponent(name)}`, {
      method: 'DELETE',
    })
    if (!r.ok) {
      const err = await r.json().catch(() => ({}))
      throw new Error(err?.detail || `delete failed: ${r.status}`)
    }
    return r.json()
  },

  // ── LAN access / client cert enrolment ───────────────────────────────
  getLanInfo: async (): Promise<{
    lan_ip: string | null
    hostname: string
    https_url: string | null
    ca_available: boolean
  }> => {
    const r = await fetch(`${API_BASE}/system/lan-info`)
    if (!r.ok) throw new Error(`lan-info failed: ${r.status}`)
    return r.json()
  },

  // `verified` is the server saying whether it attested this caller or merely
  // read a header the caller chose. It is false for every caller today, because
  // nothing in front of this API asks for a client certificate since 5e1351f3;
  // it is optional in the type because a backend older than #2207 omits the key,
  // and an absent claim reads as unverified — which is the honest default.
  getIdentity: async (): Promise<{
    name: string | null
    fingerprint: string | null
    verified?: boolean
  }> => {
    const r = await fetch(`${API_BASE}/system/identity`)
    if (!r.ok) throw new Error(`identity failed: ${r.status}`)
    return r.json()
  },

  getCABlob: async (): Promise<Blob> => {
    const r = await fetch(`${API_BASE}/system/cert/ca`)
    if (!r.ok) {
      const err = await r.json().catch(() => ({}))
      throw new Error(err?.detail || `CA download failed: ${r.status}`)
    }
    return r.blob()
  },

  listClients: async (): Promise<{
    clients: Array<{ name: string; fingerprint: string; issued_at: string }>
  }> => {
    const r = await fetch(`${API_BASE}/system/clients`)
    if (!r.ok) throw new Error(`list clients failed: ${r.status}`)
    return r.json()
  },

  mintClient: async (name: string, passphrase?: string): Promise<{
    name: string
    fingerprint: string
    issued_at: string
    passphrase: string
    p12_url: string
  }> => {
    const r = await fetch(`${API_BASE}/system/clients`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, ...(passphrase ? { passphrase } : {}) }),
    })
    if (!r.ok) {
      const err = await r.json().catch(() => ({}))
      throw new Error(err?.detail || `mint failed: ${r.status}`)
    }
    return r.json()
  },

  downloadClientP12: async (name: string): Promise<Blob> => {
    const r = await fetch(`${API_BASE}/system/clients/${encodeURIComponent(name)}/p12`)
    if (!r.ok) {
      const err = await r.json().catch(() => ({}))
      throw new Error(err?.detail || `p12 download failed: ${r.status}`)
    }
    return r.blob()
  },

  // The `confirm` body is the server's check, not a formality: the backend has no
  // verified identity for this caller to authorise against (see `getIdentity`), so
  // a bodyless DELETE would leave the browser's confirm() dialog as the only thing
  // between a stray tab and a revoked device. A backend older than #2207 ignores
  // the field; a newer one answers 400 without it.
  revokeClient: async (name: string): Promise<void> => {
    const r = await fetch(`${API_BASE}/system/clients/${encodeURIComponent(name)}`, {
      method: 'DELETE',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ confirm: name }),
    })
    if (!r.ok) {
      const err = await r.json().catch(() => ({}))
      throw new Error(err?.detail || `revoke failed: ${r.status}`)
    }
  },

  // ── IDE tab ─────────────────────────────────────────────────────────

  ideList: async (path: string): Promise<IdeListResponse> => {
    const r = await fetch(`${API_BASE}/ide/list?path=${encodeURIComponent(path)}`)
    if (!r.ok) {
      const err = await r.json().catch(() => ({}))
      throw new Error(err?.detail || `ide list failed: ${r.status}`)
    }
    return r.json()
  },

  ideRead: async (path: string): Promise<IdeFileResponse> => {
    const r = await fetch(`${API_BASE}/ide/file?path=${encodeURIComponent(path)}`)
    if (!r.ok) {
      const err = await r.json().catch(() => ({}))
      throw new Error(err?.detail || `ide read failed: ${r.status}`)
    }
    return r.json()
  },

  ideWrite: async (
    path: string,
    content: string,
    expected_mtime?: number,
  ): Promise<IdeWriteResponse> => {
    const r = await fetch(`${API_BASE}/ide/file`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path, content, expected_mtime }),
    })
    if (!r.ok) {
      const err = await r.json().catch(() => ({}))
      const e = new Error(err?.detail || `ide write failed: ${r.status}`)
      ;(e as Error & { status?: number }).status = r.status
      throw e
    }
    return r.json()
  },

  ideCreate: async (path: string, type: 'file' | 'dir'): Promise<{ path: string; type: string }> => {
    const r = await fetch(`${API_BASE}/ide/create`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path, type }),
    })
    if (!r.ok) {
      const err = await r.json().catch(() => ({}))
      throw new Error(err?.detail || `ide create failed: ${r.status}`)
    }
    return r.json()
  },

  ideRename: async (from: string, to: string): Promise<{ from: string; to: string }> => {
    const r = await fetch(`${API_BASE}/ide/rename`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ from, to }),
    })
    if (!r.ok) {
      const err = await r.json().catch(() => ({}))
      throw new Error(err?.detail || `ide rename failed: ${r.status}`)
    }
    return r.json()
  },

  ideDelete: async (path: string): Promise<{ path: string; deleted: boolean }> => {
    const r = await fetch(`${API_BASE}/ide/delete`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path }),
    })
    if (!r.ok) {
      const err = await r.json().catch(() => ({}))
      throw new Error(err?.detail || `ide delete failed: ${r.status}`)
    }
    return r.json()
  },

  ideGlob: async (root: string, limit = 4000): Promise<{ root: string; files: string[]; truncated: boolean }> => {
    const r = await fetch(`${API_BASE}/ide/glob?root=${encodeURIComponent(root)}&limit=${limit}`)
    if (!r.ok) {
      const err = await r.json().catch(() => ({}))
      throw new Error(err?.detail || `ide glob failed: ${r.status}`)
    }
    return r.json()
  },

  ideGitDiff: async (path: string): Promise<{ path: string; hunks: GitHunk[] }> => {
    const r = await fetch(`${API_BASE}/ide/git/diff?path=${encodeURIComponent(path)}`)
    if (!r.ok) return { path, hunks: [] }
    return r.json()
  },

  ideAiHover: async (
    args: { path: string; code: string; symbol: string; line: number; language?: string },
  ): Promise<{ markdown: string }> => {
    const r = await fetch(`${API_BASE}/ide/ai/hover`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(args),
    })
    if (!r.ok) return { markdown: '' }
    return r.json()
  },

  ideAiAction: async (
    args: { path: string; code: string; range_code: string; action: string; language?: string },
  ): Promise<{ result?: string; edit?: string }> => {
    const r = await fetch(`${API_BASE}/ide/ai/action`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(args),
    })
    if (!r.ok) {
      const err = await r.json().catch(() => ({}))
      throw new Error(err?.detail || `ide ai action failed: ${r.status}`)
    }
    return r.json()
  },

  ideAiComplete: async (
    args: { prefix: string; suffix: string; language?: string },
    onChunk: (chunk: string) => void,
    signal?: AbortSignal,
  ): Promise<void> => {
    const r = await fetch(`${API_BASE}/ide/ai/complete`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(args),
      signal,
    })
    if (!r.ok || !r.body) return
    const reader = r.body.getReader()
    const decoder = new TextDecoder()
    while (true) {
      const { done, value } = await reader.read()
      if (done) break
      onChunk(decoder.decode(value, { stream: true }))
    }
  },
}

export interface GitHunk {
  type: 'add' | 'modify' | 'delete'
  new_start: number
  new_count: number
}

export interface IdeEntry {
  name: string
  isDir: boolean
  size: number
  mtime: number
}

export interface IdeListResponse {
  path: string
  entries: IdeEntry[]
  truncated: boolean
}

export interface IdeFileResponse {
  path: string
  size: number
  mtime: number
  binary: boolean
  too_large: boolean
  content: string | null
}

export interface IdeWriteResponse {
  path: string
  size: number
  mtime: number
}

// ── Dashboard ────────────────────────────────────────────────────────────
//
// Every section is gathered independently by the backend, so any one of
// them can come back as `{error}` while the rest hold real data. The
// `| SectionError` unions are load-bearing: the page renders a degraded
// panel rather than blanking when, say, supervisord is wedged.

export interface SectionError { error: string }

export interface VllmEngine {
  alias: string
  base_url: string
  reachable: boolean
  error?: string
  // Which server produced this snapshot. The secondary slot is llama.cpp
  // (Qwen3.6-35B-A3B GGUF); everything else is vLLM. llama.cpp reports no
  // KV-occupancy gauge and no TTFT, so those come back null there.
  engine?: 'vllm' | 'llama.cpp'
  model_name?: string
  awake?: boolean
  requests_running?: number | null
  requests_waiting?: number | null
  requests_waiting_by_reason?: Record<string, number>
  kv_cache_usage?: number | null
  prompt_tokens_per_s?: number | null
  generation_tokens_per_s?: number | null
  preemptions_per_s?: number | null
  ttft_s?: number | null
  itl_s?: number | null
  prompt_tokens_total?: number | null
  generation_tokens_total?: number | null
  preemptions_total?: number | null
  finished_by_reason?: Record<string, number>
  prefix_cache_hit_rate?: number | null
  prefix_cache_hit_rate_recent?: number | null
  spec_decode_hit_rate?: number | null
  spec_decode_hit_rate_recent?: number | null
  /** Primary only: KV pressure from the backend's background sampler
   *  (app/engine_pressure.py) — a p90 over the window, which one 2-second
   *  reading cannot show. Absent on other engines and on an older backend. */
  pressure?: EnginePressure
}

export interface EnginePressure {
  alias: string
  base_url: string
  sampling: boolean
  window_s: number
  samples: number
  kv_now: number | null
  /** The middle is residents; the tail is cold prefills, which reference
   *  ~2.5x their resident footprint while they build. */
  kv_p50: number | null
  kv_p90: number | null
  kv_max: number | null
  warn_line: number
  stale: boolean
  error: string | null
}

export interface GpuInfo {
  index: number
  name: string
  gpu_util: number | null
  mem_util: number | null
  memory_used_mb: number | null
  memory_total_mb: number | null
  memory_pct: number | null
  temperature_c: number | null
  power_draw_w: number | null
  power_limit_w: number | null
}

export interface HostMetrics {
  cpu: { percent: number; count: number; physical_count: number; load_average: number[] | null }
  memory: { used_bytes: number; total_bytes: number; percent: number }
  swap: { used_bytes: number; total_bytes: number; percent: number }
  disks: Array<{ path: string; used_bytes: number; total_bytes: number; percent: number }>
  gpus: GpuInfo[]
  uptime_seconds: number
  boot_time: number
}

// One live snapshot of what a running turn is doing. `kind` is the state
// machine; `label`/`detail` carry the tool name and its headline argument.
export interface TurnActivity {
  kind: 'starting' | 'prefill' | 'thinking' | 'responding' | 'tool' | 'working'
  label: string
  detail: string
  at: string
}

export interface PrimaryState {
  model: string
  base_url: string
  context_length: number | null
  max_turns: number | null
  permission_mode: string
  preserve_thinking_iterations: number | null
  sessions: Array<{
    session_id: string
    title?: string
    running: boolean
    turn_id: string | null
    source: string | null
    started_at: string | null
    enqueued_at: string | null
    preempted: boolean
    // What the turn is doing right now. Null before the first event of a
    // turn, and on every queued (not yet running) session.
    activity: TurnActivity | null
    pending_user: number
    pending_ambient: number
  }>
  running_count: number
  queued_count: number
  busy: boolean
}

/** A chat that has stopped talking — nothing running or queued on it. */
export interface RecentSession {
  session_id: string
  title: string
  preview: string
  /** ISO 8601 with an explicit `Z`; safe to hand straight to `new Date()`. */
  last_active: string
  message_count: number
  platform: string
  inner_voice: boolean
  model: string
  goal: string
  goal_achieved: boolean
  todo_counts: Record<string, number>
  /** Newest turn's tool-caption rate. `null` for a session that predates the
   *  counters — which must not render as 0/0, since that reads as a failure. */
  captions: { total: number; captioned: number } | null
}

export interface RecentSessions {
  sessions: RecentSession[]
}

export interface SubagentControlResult {
  ok?: boolean
  task_id?: string
  cancelled?: boolean
  error?: string
}

export interface SubagentRun {
  run_id: string
  // Stable across continuations; what cancel/steer address. Optional because
  // an older aggregator build may not send the control fields.
  task_id?: string
  steerable?: boolean
  cancellable?: boolean
  subagent_type: string
  description: string
  prompt_preview: string
  parent_session_id: string
  session_id: string
  model: string
  max_turns: number
  started_at: number
  finished_at: number | null
  elapsed_s: number
  status: string
  turns: number
  stop_reason: string
  error: string
  response_chars: number
  tool_call_count: number
  tool_counts: Record<string, number>
  last_tool: string
}

export interface BackgroundTask {
  task_id: string
  session_id: string
  description: string
  command: string
  // running | completed | failed | killed
  status: string
  started_at: number
  finished_at: number | null
  exit_code: number | null
  // Time since start while running; total duration once finished.
  elapsed_s: number
  output_path: string
}

export interface AgentState {
  subagents: { active: SubagentRun[]; active_count: number; recent: SubagentRun[] }
  background_tasks: {
    active: BackgroundTask[]
    active_count: number
    // Finished tasks, most recently finished first. Older builds of the
    // aggregator don't send this — treat it as optional.
    recent?: BackgroundTask[]
  }
  tools: number
}

export interface ServiceRow {
  id: string
  name: string
  group: 'infra' | 'lloyd'
  port: number | null
  state: string
  sub_state: string
  port_healthy: boolean | null
  health: 'healthy' | 'degraded' | 'stopped' | string
  uptime: string | null
}

export interface UsageBucket {
  bucket: string
  requests: number
  input_tokens: number
  output_tokens: number
  cache_create: number
  cache_read: number
  cost_usd: number
}

export interface DashboardUsage {
  last_hour: Record<string, number>
  last_24h: Record<string, number>
  last_7d: Record<string, number>
  daily: UsageBucket[]
  by_model_24h: Array<{ model: string } & Record<string, number>>
  /** Prefix-cache misses on long re-admissions (app/prefix_miss.py). Absent
   *  on a backend that predates them. */
  prefix_misses_1h?: PrefixMissSummary
  prefix_misses_24h?: PrefixMissSummary
  /** Harness telemetry (P11, app/usage_store.py). Each counts only rows that
   *  carry the measurement. Absent on a backend that predates them. */
  stop_reasons_24h?: StopReasonRow[]
  tool_errors_24h?: ToolErrorSummary
  ttft_24h?: TtftSummary
  reasoning_tokens_24h?: ReasoningTokensSummary
}

export interface StopReasonRow {
  stop_reason: string
  /** The unsplit total — what this row meant before #2663, and still the
   *  denominator the strip draws. */
  turns: number
  wrapped_up: number
  /** #2663: the same rows split by population, because a bench trial and a
   *  production worker turn share the `worker` platform and `usage.db` has no
   *  source column. Optional: a backend that predates the split sends only the
   *  three keys above. */
  bench_turns?: number
  production_turns?: number
  bench_wrapped_up?: number
  production_wrapped_up?: number
}

export interface ToolErrorSummary {
  turns_measured: number
  tool_calls: number
  tool_errors: number
  tool_ms_total: number
  /** error class → count; classes are app/harness/events.py TOOL_ERROR_CLASSES */
  by_class: Record<string, number>
}

export interface TtftSummary {
  turns_measured: number
  first_p50_ms: number | null
  first_p90_ms: number | null
  max_ms: number | null
}

export interface ReasoningTokensSummary {
  turns_measured: number
  reasoning_tokens: number
  output_tokens: number
}

export interface PrefixMissSummary {
  turns: number
  /** Rows that carry the measurement at all. Older rows, and turns whose
   *  cache_read never read non-zero, are NULL and not counted here. */
  turns_measured: number
  turns_with_misses: number
  prefix_misses: number
  reprefill_tokens: number
  worst_turn_reprefill: number
}

/** The worker pool's KV budget gate (workers/pool.py). */
export interface KvGateState {
  enabled: boolean
  max_kv_usage: number
  engaged: boolean
  engaged_since: string | null
  engagements: number
  kv_usage: number | null
  held_sources: string[]
}

export interface WorkersState {
  enabled: boolean
  // #544: duplicate side effects the effect ledger has refused, read off the
  // ledger file. null = unreadable (distinct from 0); absent on an older backend.
  duplicate_effects_suppressed?: number | null
  pool: { running: boolean; paused?: boolean; slots?: number; in_flight_count?: number
          in_flight?: Record<string, { source: string; kind: string; started_at: string }>
          kv_gate?: KvGateState }
  // Queue depth: rows in the `queue` table, lifetime. `by_state` keys are queue
  // states, so `by_state.failed` is a count of abandoned queue rows — not run
  // outcomes. Read `run_outcomes` for failures (#1092).
  depth_by_source: Record<string, Record<string, number>>
  by_state: Record<string, number>
  open_total: number
  poisoned_total: number
  quarantined_total: number
  /** Run outcomes from the `runs` table over the stated window. */
  run_outcomes: {
    window_hours: number; window_start: string
    total: number; ok: number; failed: number; skipped: number
    fail_rate: number | null; sources_failing: number
    by_source: Record<string, {
      total: number; ok: number; failed: number; skipped: number
      fail_rate: number | null; gpu_hours?: number; last_completed?: string | null
    }>
  }
  /** Last poison sweep, or null if one has never run. */
  maintenance: {
    at: string; scanned: number; revived: number; quarantined: number
    escalations: Array<{ source: string; signature: string; count: number }>
    report_path: string | null
  } | null
  sources: Array<{
    name: string; enabled: boolean; open: number; running: number
    completed: number; queue_failed: number; poisoned: number; quarantined: number
    run_total: number; run_failed: number; run_fail_rate: number | null
  }>
  recent_runs: Array<{
    run_id: string; source: string; status: string; started_at: string
    duration_seconds: number | null; summary: string
  }>
}

export interface AutonomyTaskRow {
  name: string
  status: string
  frequency: string
  next_run: string
  last_run: string
  /** Why the scheduler will not dispatch this task right now — "paused",
   *  "outside hours 00-04,23", "waiting on #42". Null means nothing is holding
   *  it, so a past-due task really is late. A non-null reason does NOT by itself
   *  put the row in `held`: since #3016 an undeclared `draft`/`paused` hold more
   *  than one own-period old is a miss and keeps its reason here, because a
   *  status records that nobody armed the job, not that someone decided not to. */
  blocked: string | null
}

export interface AutonomyState {
  total: number
  by_status: Record<string, number>
  /** Past due with nothing holding them back — and, since #3016, past due with a
   *  hold nobody declared: an undeclared `draft`/`paused` row more than one
   *  own-period old is a real miss, so this bucket is not only `blocked: null`. */
  overdue: AutonomyTaskRow[]
  overdue_count: number
  /** Past due, but held for a reason that still holds: a `draft`/`paused` whose
   *  own file declares `parked:`, outside preferred hours, waiting on a
   *  dependency, or inside the task's own period. Normal, and separated so it
   *  cannot drown `overdue`. */
  held: AutonomyTaskRow[]
  held_count: number
  upcoming: AutonomyTaskRow[]
  failing: AutonomyTaskRow[]
  running: Array<{ job_id: string; kind: string; started_at: string; elapsed_s: number | null }>
  running_count: number
  /** "autonomy" when the split used the scheduler's own predicates,
   *  "naive" when it could not be imported and everything past due is
   *  reported as overdue. A downgrade must never look like success. */
  classifier?: 'autonomy' | 'naive'
}

export interface BacklogState {
  total: number
  by_status: Record<string, number>
  by_board: Array<{ board: string; open: number; total: number }>
  open_total: number
  recent_open: Array<{ name: string; status: string; board: string; mtime: number }>
  umbrellas?: number
  grouped?: number
  // scripts/automod/backlog.py board_health, the lloyd board only. Absent from
  // an older backend and null when the computation failed — `by_status` above
  // stays the raw count either way.
  health?: BacklogHealth | null
}

export interface BacklogFlowWindow { created: number; closed: number; net: number }

export interface BacklogHealth {
  open: Record<string, number>
  // `held` is optional: a tab left open across the backend restart that added it reads a snapshot without it.
  draft: { pool: number; quarantined: number; grouped: number; needs_human: number; held?: number; parked?: number; triaged: number; total: number }
  up_next: { total: number; umbrellas: number; singles: number; never_attempted: number; ready: number; unready: number }
  flow: { '24h': BacklogFlowWindow; '7d': BacklogFlowWindow }
  self_spawned_open: number
  landed_items_7d: number
  implement_pool: { ready: number; bound: number; floor: number }
  // #904, `scripts/automod/board_decisions.summary`. Optional: absent on an older
  // snapshot, null when the join failed.
  decisions?: BoardDecisions | null
  // scripts/automod/owed.py: what items still owe, settled by the owed-check
  // job; `outside` is what only Alan's hands can do. Optional on an older snapshot.
  owed?: BacklogOwed | null
}

export interface BacklogOwed {
  items: number
  entries: number
  due: number
  outside: { item_id: number; name: string; what: string; needs: string; since: string }[]
  // #3017: a decision that is RULED but not EXECUTED, with the one command an
  // attended session has to run by hand. Listed while the block's own receipt
  // command still exits non-zero — `scripts/automod/owed.py`'s `hand_runs()`,
  // which is why this list cannot be answered away the way `outside` can.
  // Optional: absent on a snapshot written before the field existed.
  hand_runs?: { item_id: number; name: string; set: string[]; cmd: string; since: string }[]
}

/** #904: what the queue decisions produced over the window. `outcome` carries
 *  no rate below its minimum — "insufficient" with the count, never a guess. */
export interface BoardDecisions {
  window: { days: number; since: string; until: string }
  promotions: {
    count: number
    by_decider: Record<string, number>
    outcome: { verdict: 'insufficient' | 'measured'; promotions: number; min?: number
               done_rate?: number; landed_rate?: number; dwell_h_median?: number | null
               terminal?: Record<string, number> }
  }
  per_day: { day: string; promotions: number; by_decider: Record<string, number> }[]
  zero_streak: { longest: number; current: number }
  retire_reopen: { retired: number; reopened: number; ids: number[]
                   by_kind: Record<string, { retired: number; reopened: number; after_retriage: number; by_reopen_item: number }> }
}

// scripts/automod/scorecard.py, last 7 days. Every rate is null when its
// denominator is zero — "0%" for a loop that has not run is the reading the
// panel exists to prevent.
/** One merged-but-not-yet-running landing on the land train. */
export interface PendingRestartEntry {
  round_id?: string | null
  title?: string | null
  commit?: string
  restart?: boolean
  age_s?: number
}

/** The land train + chat drain, live on every dashboard poll (never behind
 *  the scorecard's 60 s cache). `stage`: 'chat-paused' = the drain is
 *  refusing turns right now; 'flushing' = a flush process is running;
 *  'pending' = landings are waiting for a restart. Degrades to the drain
 *  fields plus `error` when the automod state dir cannot be read. */
export interface PendingRestart {
  draining: boolean
  drain_remaining_s: number
  entries?: PendingRestartEntry[]
  restart_needed?: number
  oldest_age_s?: number | null
  flushing?: boolean
  flush_due?: boolean
  flush_why?: string
  stage?: 'chat-paused' | 'flushing' | 'pending' | null
  error?: string
}

export interface AutomodState {
  computed_at: string
  since_days: number
  events: number
  enabled?: boolean | null
  current?: { round_id?: string | null; state?: string | null }
  halted?: boolean
  broken?: boolean
  // Absent on a backend older than this field: render nothing, never throw.
  pending_restart?: PendingRestart
  acceptance: { landed: number; with_outcome: number; met: number; hit_rate: number | null }
  audit: { rounds_compared: number; author_met: number; grader_met: number; delta: number | null }
  review: { rounds_graded: number; refusals: number; rounds_refused: number; fixed_in_turn: number
            premise_unsound: number; escalated: number; refusal_rate: number | null
            grader_unavailable: number }
  spawn: { triage_filed: number; triage_closed: number; triage_ratio: number | null
           implement_filed: number; implement_closed: number; implement_ratio: number | null }
  human_touch: { landed: number; touched_within_7d: number; rate: number | null; rounds: string[] }
  test_honesty: { grader_findings: number; landed_with_or_true: number; per_gated_round: number | null }
  bookkeeping: { nameless_deferrals: number; stranded_landings: number; bare_aborts: number }
  verdict_plumbing: { verdicts_with_source: number; regex: number; regex_rate: number | null
                      truncated: number; finalizer_tokens_median: number | null }
  throughput: { items_closed: number; items_closed_per_day: number; rounds_finished: number
                rounds_landed: number; median_turns_landed: number | null
                median_gate_seconds: number | null }
  rollbacks: { count: number; triggers: string[]; true_positives: number | null }
}

/** #628: where the four egress tools went, from `agent_mcp.egress.network_report`.
 *
 *  #4044 added the second instrument and #4292 gives the reader its two keys. Every
 *  figure above except `per_via` counts `via='tool'` rows only — egress.py's own
 *  docstring says so, and its `total`/`hosts`/`by_decision` queries all bind
 *  `VIA_TOOL` — so `total` is the tool arm's count and the Bash recorder's rows never
 *  join it. `per_via` is where the other arm lives, and `policy.bash_record` is
 *  whether that arm is switched on at all: without the two of them the headline is a
 *  tool-only denominator wearing no label, which is exactly the number an operator
 *  must not arm `harness.egress_policy.enforce` on. */
export interface NetworkState {
  window_days: number
  total: number
  distinct_hosts: number
  by_decision: { allow: number; deny: number; 'grant-required': number }
  per_destination: { destination: string; host: string; count: number; denied: number;
                     grant_required: number; scopes: number; last_at: string }[]
  per_scope: { scope: string; total: number; denied: number; grant_required: number;
               distinct_hosts: number }[]
  // One row per instrument that has recorded anything in the window, newest-heavy
  // order. Inline like the two lists above, so the block IS the contract: the six
  // keys are what egress.py:1327-1337 writes over the query closing at :1349, and
  // `scopes` is that arm's own attribution (egress.py:1326), not the tool-only
  // `per_scope` above. Optional because a backend older than the split sends no such
  // key — read it `?? []`, never `.length` on the bare field.
  per_via?: { via: string; count: number; distinct_hosts: number; denies: number;
              last_at: string; scopes: { scope: string; count: number }[] }[]
  database_present: boolean
  policy: { telemetry: boolean; enforce: boolean; bash_record: boolean;
            allow_entries: number; permanent_allow_entries: number }
}

export interface DashboardSnapshot {
  host: HostMetrics | SectionError
  vllm: VllmEngine[] | SectionError
  primary: PrimaryState | SectionError
  recent: RecentSessions | SectionError
  agents: AgentState | SectionError
  services: { services: ServiceRow[]; unhealthy: string[]; total: number } | SectionError
  workers: WorkersState | SectionError
  autonomy: AutonomyState | SectionError
  backlog: BacklogState | SectionError
  // Absent on an older backend: read it through sectionOk, never `.error`.
  automod?: AutomodState | SectionError
  // Absent on a backend older than #628: read it through sectionOk.
  network?: NetworkState | SectionError
  usage: DashboardUsage | SectionError
  timestamp: number
}

export function sectionOk<T>(section: T | SectionError | undefined): section is T {
  return !!section && !(typeof section === 'object' && 'error' in (section as object))
}

/**
 * The message to render when `sectionOk` said no.
 *
 * A section can be missing outright, not just failed: a tab left open
 * across a backend restart polls the new build with the old snapshot
 * shape, and `section.error` on an undefined section throws inside
 * render — which blanks the whole page. A dashboard is most useful when
 * something is broken, so it must not be the second thing to break.
 */
export function sectionError(section: unknown): string {
  if (section && typeof section === 'object' && 'error' in section) {
    return String((section as SectionError).error)
  }
  return 'no data — is the backend running this build?'
}

export const dashboardApi = {
  get: (): Promise<DashboardSnapshot> =>
    fetch(`${API_BASE}/dashboard`).then(r => {
      if (!r.ok) throw new Error(`dashboard ${r.status}`)
      return r.json()
    }),
}

/** The `retry` stream frame — `iteration_retry` in app/harness/events.py. The loop
 *  threw away the iteration whose deltas were just streamed and requests it again
 *  (or, for `runaway_repetition`, ends the turn); the counts are what that attempt
 *  streamed, to be trimmed off the live bubble (web/src/lib/retryTrim.ts). */
export interface RetryFrame {
  reason?: string
  attempt?: number
  discarded_text_chars?: number
  discarded_thinking_chars?: number
}

/** Alan's thumb on one assistant reply (`usage.db` `reply_feedback`, written by
 *  `POST /api/sessions/{id}/feedback` in app/routers/sessions.py). Keyed by the
 *  transcript's persisted message id; `eval/assistant_signals.py` reads it. */
export type ReplyRating = 'up' | 'down'

export interface ReplyFeedbackRow {
  session_id: string
  message_id: string
  turn_id?: string | null
  message_index?: number | null
  rating: ReplyRating
  note?: string | null
  created_at: string
  updated_at: string
}

/** 409 from the route: the id is the browser's provisional one for a reply the
 *  transcript has not saved yet. The next transcript poll replaces it. */
export class ReplyNotSavedYet extends Error {}

export const replyFeedbackApi = {
  list: (sessionId: string): Promise<Record<string, ReplyFeedbackRow>> =>
    fetch(`${API_BASE}/sessions/${encodeURIComponent(sessionId)}/feedback`)
      .then(r => {
        if (!r.ok) throw new Error(`feedback list ${r.status}`)
        return r.json()
      })
      .then((body: { feedback?: Record<string, ReplyFeedbackRow> }) => body.feedback ?? {}),

  set: (
    sessionId: string,
    messageId: string,
    rating: ReplyRating | null,
    note?: string,
  ): Promise<ReplyFeedbackRow | null> =>
    fetch(`${API_BASE}/sessions/${encodeURIComponent(sessionId)}/feedback`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ message_id: messageId, rating, note: note ?? null }),
    }).then(async r => {
      if (r.status === 409) throw new ReplyNotSavedYet('reply not saved yet')
      if (!r.ok) throw new Error(`feedback failed: ${r.status}`)
      const body = await r.json() as { feedback?: ReplyFeedbackRow | null }
      return body.feedback ?? null
    }),
}
