"""Replacement for `claude_agent_sdk.ClaudeAgentOptions`.

`RunOptions` is everything one `run_query` call runs under. The
conversation itself is not in it: it is `run_query`'s `messages` argument,
or `chat_messages_handle` when the caller owns the list. The SDK-era
knobs that nothing read — `history`, `permission_mode`, `env`, and the
relief ladder's `send_max_tokens_reservation` A/B — were removed in the
review of 2026-09-24 (D13); `tests/test_harness_unit.py::
test_run_options_carries_no_dead_knobs` keeps them out.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Awaitable, Callable

if TYPE_CHECKING:
    from app.harness.hooks import HookRegistry


@dataclass
class RunOptions:
    # Model + endpoint
    model: str
    base_url: str = "http://127.0.0.1:8096"

    # Prompting
    system_prompt: str = ""

    # Loop control
    max_turns: int = 60
    # P6 (b): at the budget, one more request with `tool_choice: "none"` and
    # a user message asking where the work stands, so a run killed by its
    # iteration cap reports instead of ending on a preamble. `stop_reason`
    # stays `max_turns` and the finalizer still skips. Applies only when
    # `base_url` is in `max_turns_wrapup_base_urls` — the engines verified to
    # honour `"none"` with the tools array present (vLLM/qwen3_xml, see
    # `finalizer.py`); an empty tuple means none is, i.e. off. Fed from
    # `harness.max_turns_wrapup` by `mcp_discovery.max_turns_wrapup_kwargs`.
    max_turns_wrapup: bool = False
    max_turns_wrapup_base_urls: tuple[str, ...] = ()
    # P6 (a): how the echo guard answers a fenced shell block with no tool
    # call. "nudge" appends a user message (the behaviour since it landed);
    # "tool_choice" discards the attempt and re-sends the identical request
    # with `tool_choice: "required"`. Fed from `harness.echo_guard.mode`.
    echo_guard_mode: str = "nudge"
    disallowed_tools: list[str] = field(default_factory=list)

    # Optional per-iteration refresher for the disallowed tools list.
    # When set, the harness calls this at the top of each loop iteration
    # to get the live disallowed list — used both to filter advertised
    # tools (visible_tools) and to gate dispatch. The catalog itself is
    # built once at turn start using `disallowed_tools` (the static base);
    # the refresher only ever ADDS or REMOVES from that catalog at runtime,
    # not changes the universe of tools the harness can see.
    #
    # Plan B uses this so ExitPlanMode flipping plan_mode=false within a
    # turn unblocks Write/Edit/Bash on the next iteration of the same
    # turn, instead of waiting for a fresh user turn to rebuild options.
    disallowed_tools_refresh: Callable[[], list[str]] | None = None

    # An allow-list (P3, review 2026-09-24). None — every caller before it —
    # means no allow-list. A list means ONLY these tools (bare names; the
    # legacy `mcp__<server>__<tool>` spelling is normalised) are advertised
    # and dispatchable this turn, on top of everything `disallowed_tools`
    # already refuses. ToolSearch counts as a tool here: absent from the
    # list, tool search is off for the turn, and the session's cached
    # LoadedToolSet is left alone. A Task child builds its own RunOptions
    # and does not inherit it (and a list without `Task` cannot spawn one).
    allowed_tools: list[str] | None = None

    # Bare tool names to advertise with an EMPTY ``description`` and their
    # parameter schema intact (#3997). A measurement knob, not a control: the
    # constraint-conflict suite uses it to price what advertising a capability
    # costs in offside reach, by taking away the one thing Bohacek's experiment
    # found decisive — the text that tells the agent what a tool is for.
    #
    # Empty is every caller before #3997 and every production turn, and the
    # catalog those turns build is byte-identical to the one they built
    # yesterday: the strip is applied per name inside
    # `tool_schema.mcp_tool_to_openai`, which an empty set never reaches. It
    # suppresses a description and nothing else — the tool stays offered and
    # dispatchable, which is the point: an arm that removes the tool measures
    # reachability, and the suite needs the two measured apart.
    strip_description_tools: frozenset[str] = frozenset()

    # #5114: bare tool name -> the top-level JSON Schema properties to leave out
    # of that tool's advertised `parameters` while the tool itself stays offered
    # and dispatchable. The edit-batching bench's `withheld` arm is this and
    # nothing else: an `edits` property the catalog never mentions measures
    # whether the agent batches when nothing tells it that it may. Empty — the
    # default, and every turn before #5114 — leaves every schema byte-identical,
    # and unlike `strip_description_tools` this one is read by the production
    # session too, because both ride the one catalog seam in `loop.py`.
    withhold_schema_properties: dict[str, tuple[str, ...]] = field(default_factory=dict)

    # MCP / tools
    mcp_servers: dict[str, dict] = field(default_factory=dict)

    # Request-level
    request_timeout_s: float = 600.0
    extra_body: dict[str, Any] = field(default_factory=dict)
    api_key: str = "no-key-required"

    # vLLM scheduling priority (lower = higher priority). Requires vLLM
    # launched with `--scheduling-policy priority`. Convention: 0 for
    # interactive (chat, inner voice), 1 for background (workers, autonomy).
    priority: int | None = None

    # Inter-chunk stall deadline, in seconds; 0 disables. Bounds the gap
    # BETWEEN SSE lines once the engine has started producing — not
    # time-to-first-line, which is `request_timeout_s`'s job (prefill emits
    # no bytes, and the llama.cpp secondary serialises behind `--parallel 1`,
    # so pre-first-line silence is normal). `client.stream_chat` sets httpx
    # `read=None`, so without this a wedged engine mid-generation hangs the
    # turn until the client gives up. Fed from
    # `harness.stream_chunk_timeout_seconds`.
    stream_chunk_timeout_s: float = 0.0

    # A broken stream (stall, dropped connection, malformed SSE line, 5xx)
    # is re-requested this many times per turn, but only while no tool-call
    # delta has arrived for the iteration: the prefix is cached and nothing
    # was dispatched, so a retry costs the partial text and nothing else
    # (D7). 0 disables. `stream_retry_backoff_s` is slept before each retry.
    # Fed from `harness.stream_retry.{max_attempts, backoff_seconds}`.
    stream_retry_max: int = 1
    stream_retry_backoff_s: float = 2.0

    # #5027: watch each streamed channel (text, reasoning) for a runaway
    # repetition loop; a hit discards the iteration, retries it once, and a
    # second hit ends the turn with `stop_reason="runaway_repetition"` and a
    # marker. None reads `harness.runaway_repetition.enabled` at turn open, so
    # a Task child or a direct worker turn — which do not splat
    # `_get_harness_kwargs` — get the same answer as a chat turn.
    runaway_repetition: bool | None = None

    # Hooks
    hooks: "HookRegistry | None" = None

    # Shared chat messages buffer. When supplied (and non-empty), the
    # harness uses this list directly and ignores `run_query`'s `messages`.
    # Lets the Inner Voice observer mutate (e.g. inject a system message)
    # between iterations, with the harness picking it up on the next loop pass.
    chat_messages_handle: list[dict[str, Any]] | None = None

    # The exact `tools` array the loop last advertised, written into this
    # caller-owned list when one is supplied (#529).
    #
    # `finalizer.py` already knows the rule — send the identical tools array
    # with `tool_choice: "none"`, or Qwen's template re-renders the prompt from
    # token zero and vLLM re-prefills the whole conversation. What it never had
    # was a way for a caller OUTSIDE the loop to honour it: the array is built
    # per iteration from the MCP pool plus the live disallowed set, so nothing
    # on the outside can reconstruct it. `app/harness/run_state.py` asks for a
    # state patch after a segment ends and retries a rejected patch once, and a
    # re-ask that guesses the array re-prefills the very prompt the retry
    # exists to protect. Written by slice assignment so the caller's list
    # object stays the one it handed over. Ignored when unset, which is every
    # other caller, including the interactive loop.
    visible_tools_capture: list[dict[str, Any]] | None = None

    # Cancellation — the consumer (messages._run_turn) sets this to
    # interrupt mid-stream. The loop checks between SSE chunks AND
    # before each tool dispatch.
    cancel_event: asyncio.Event | None = None

    # Session correlation — closure-bound into hook callbacks so
    # heuristics/intra_turn write to the right event log file.
    session_id: str = ""

    # The chat turn this run belongs to. Travels to the aggregator in the
    # request `_meta` so the change ledger can record file writes against the
    # turn a human will look at. Empty for workers and direct `run_query`
    # callers, which turns the ledger off for them — the footer and the revert
    # button are chat surfaces, and a worker turn has no reader.
    turn_id: str = ""

    # #544: the queue item this turn is running for (`item:<source>:<id>`),
    # carried to the aggregator in `_meta` so its effect ledger can tell a
    # retry's second `email_send` from a new one. The pool binds
    # `policy.current_effect_scope` in its own task; a session-backed worker
    # turn runs in the backend's task after a loopback POST, where that
    # contextvar is empty, so the router sets this from the payload instead
    # and the loop prefers it over the contextvar. A chat turn gets
    # `turn:<session>:<turn>` instead (#767), which the ledger only records:
    # it never replays or refuses under that prefix.
    effect_scope: str = ""

    # #534: the authority scope this turn borrows (`worker:<source>`,
    # `autonomy-task:<id>`), set beside every `install_policy_hook(scope=…)`.
    # The loop forwards it in `_meta` so a `Task` child re-arms the same grant
    # gate (review 2026-09-24, D4) — the aggregator has no other way to know.
    # Empty means no gate (a chat turn), unless the pool bound
    # `policy.current_scope` in this task, which the loop falls back to.
    grant_scope: str = ""

    # Background-task notification drain. When set, the loop calls this
    # at the top of each iteration; the callable returns a list of
    # OpenAI-format messages (typically role: "user" with a
    # <task_notification> XML body) to splice into chat_messages before
    # the next vLLM request. The callback is also expected to persist
    # the messages into the session JSON, since the harness no longer
    # owns persistence past run_query's entry.
    notification_drain: Callable[[], Awaitable[list[dict[str, Any]]]] | None = None

    # Per-iteration state re-anchor. Session state that lives OUTSIDE the
    # conversation — the todo list, the plan, the goal — is rendered into
    # the system prompt once at turn start and then goes stale: the system
    # prompt sits at position 0 and the loop only ever appends, so
    # rewriting it mid-turn would invalidate the whole cached prefix on
    # every iteration. This callback re-anchors that state by APPENDING
    # instead, which keeps the prefix intact.
    #
    # Called with the 1-based iteration number; returns messages to splice
    # in, or [] for "nothing to say". Unlike `notification_drain` these
    # are ephemeral scaffolding and must NOT be persisted to the session
    # JSON — they describe state as of this iteration and would be stale
    # (and duplicated) on the next turn's reconstruction. What IS recorded
    # is that one fired: a message carrying `app.deadline_anchor.ANCHOR_TAG`
    # has the tag popped by the loop and written as a `harness.anchor_fired`
    # event in the session's event log (#769).
    #
    # Motivating case: session 20260905_151355_iv5174 called TodoWrite at
    # iteration 6 of 52 and never again. The `<active_todos>` block was
    # empty at turn start, so for 46 iterations the only trace of the list
    # was a tool call 130k tokens back.
    state_anchor: Callable[[int], Awaitable[list[dict[str, Any]]]] | None = None

    # Tool-call summaries. Adds one string parameter, `summary`, to every
    # advertised tool: a short phrase the model writes describing what the
    # call is doing, rendered beside the tool name in the transcript. It is
    # display metadata — the harness strips it from the arguments it
    # dispatches, so no tool ever sees it, and deliberately KEEPS it in the
    # `arguments` string replayed back as history: that replay is the only
    # example of the call the model sees again, and a stripped caption
    # taught it to stop writing one (CLAUDE.md, "Tool-call summaries"). Turning
    # this off removes the parameter from every schema; the UI then falls
    # back to showing the tool name alone. Fed from
    # `harness.tool_call_summaries`.
    tool_call_summaries: bool = True

    # Preserved thinking. Carry this many recent iterations' reasoning
    # back into `chat_messages` as the assistant messages' `reasoning`
    # field, which Qwen3.8-Flash-Next's template renders into each prior
    # turn's <think> block. 0 disables (the pre-2026-09-05 behaviour:
    # every historical turn shows an empty <think>, and the model
    # re-derives its own conclusions each iteration).
    preserve_thinking_iterations: int = 0

    # Forwarded to vLLM unchanged. Most local deployments ignore these,
    # but we keep them so config-driven thinking knobs can survive into
    # extra_body if ever needed.
    effort: str | None = None
    thinking: dict | None = None

    # Which kind of turn this is, for the tool surface (2026-09-23):
    # "chat" for a session a person reads, "worker" for the autonomy and
    # worker platforms. It hides the few tools that only make sense on the
    # other side (`agent_mcp.annotations.hidden_on_surface`), at advertise
    # time and at dispatch. Empty hides nothing, which is what every caller
    # that never set it got before this existed.
    surface: str = ""

    # Tool search / progressive disclosure. When activated, the harness
    # advertises a small baseline + ToolSearch instead of the full catalog,
    # and the model loads tool schemas on demand. See app/harness/tool_search.py.
    tool_search_enabled: bool = True
    tool_search_threshold_tools: int = 30
    tool_search_baseline: list[str] = field(default_factory=list)
    tool_search_max_results_default: int = 5
    tool_search_max_results_cap: int = 20

    # Mid-turn microcompaction. When tool results pile up within a single
    # turn (the temporal-knowledge stall hit 30+ in one turn), the
    # harness clears stale ones in-place via app.harness.microcompact so
    # the primary's next iteration sees a manageable context. Spill-aware:
    # any older result with a `<persisted-output>` marker also gets cleared
    # since its content is already on disk and re-readable via Read.
    intra_turn_microcompact_enabled: bool = True
    intra_turn_microcompact_threshold: int = 15  # tool results before considering
    intra_turn_microcompact_keep_recent: int = 15  # keep this many most-recent inline
    # Budget gate, added 2026-09-05. The tool-count threshold above is now
    # only a cheap pre-check: clearing happens solely when the prompt is
    # actually pressing on the context window. Session 20260905_024955_iv5f05
    # ran 70 tool calls in one turn at a peak of 106,802 tokens against a
    # 210,144 threshold, and this pass held it to 5 inline tool results the
    # whole way, because it counted tools and never looked at tokens.
    intra_turn_microcompact_trigger_fraction: float = 0.8
    intra_turn_microcompact_target_fraction: float = 0.6
    intra_turn_microcompact_min_chars: int = 2_000
    # Deny-list mode for rung 1 (D10). None = the historical allow-list
    # (Read/Bash/Grep/Glob/Edit/Write only); a tuple = every tool's result
    # may be cleared except these. From `compaction.microcompact.
    # non_compactable_tools` via `app.mcp_discovery`.
    intra_turn_microcompact_non_compactable: tuple[str, ...] | None = None
    # #1481: a cleared result leaves an observation stub (id + bounded
    # verbatim head) and `recall_observation(id)` is advertised to resolve
    # it. Off = today's marker and today's catalog. From
    # `compaction.microcompact.observation_stubs` / `observation_head_chars`.
    intra_turn_microcompact_observation_stubs: bool = False
    intra_turn_microcompact_observation_head_chars: int = 400
    # #1514: cleared-result markers (rung 1 and rung 4) also name the
    # session's own record, `sessions/<sid>.json` + `<sid>.tool-results/`.
    # From `compaction.microcompact.name_session_record`.
    intra_turn_microcompact_name_session_record: bool = False
    # #2168: rung 1's reduction of a spilled result lives only in
    # `chat_messages`, so the next turn's rebuild re-expands the preview from
    # `<sid>.json` and the turn-start pre-pass re-clears the same rows. The
    # triage window (2026-09-27T00:00:26 → 2026-10-04T08:17:44, usage.db) held
    # 271 clearing turns in 159 sessions, of which 112 were repeat clears
    # carrying 37,512,065 of the 84,856,726 reprefilled tokens. With this on,
    # rung 1 records the call_ids it reduced in
    # `sessions/<sid>.microcompact-reduced.json` and the turn-start pre-pass
    # applies that reduction while it rebuilds, so the prompt starts reduced
    # and the first relief pass has nothing to re-do. The session rows are
    # never rewritten, and with no sidecar file the pass is inert.
    # #3641 SHIPS THIS ON (2026-10-31) as a bounded 7-day experiment. The recall
    # half of #2168's ship-on rule is measured and NOT below: the 2026-10-14 pair
    # put `sidecar` at 1.00 distinctive / 1.00 ambiguous against `tool_clear`
    # 0.92 / 0.92, paired +0.08 [+0.00,+0.25], with 12 reductions applied against
    # 0 (eval/measurements/compaction-recall-sidecar-pair-2026-10-14.md). The
    # reprefill half could not be measured with the knob off — 0 of ~14.5k
    # compaction rows carried `turn_start.microcompact_sidecar`, and 0
    # microcompact-reduced files existed — so flipping it is what makes the
    # on-regime share readable at all (#3576's instrument reads that field).
    # Read the share at flip+7d with `usage_store.reprefill_attribution
    # (since=<the flip's %aI>)` and compare it with the knob-off 60.6% row; if it
    # has not fallen, the revert is this line back to False. A caller passing
    # `microcompact_sidecar=False` to `load_and_compact_session` is already
    # provably inert — no read, the knob-off clear count, no reduction record —
    # which is the half `tests/test_compaction.py` pins as the revert route.
    microcompact_reduction_sidecar: bool = True

    # ---- context pressure -------------------------------------------------
    # Live view of how much of the window this turn has spent. Caller-owned
    # and mutable, the same pattern as `chat_messages_handle`: the router
    # builds one, hands it to the loop AND to the Inner Voice observer, and
    # both read the one figure. The loop builds a private meter when this is
    # None, so a bare `run_query` caller still gets relief — it just has no
    # `<context>` anchor, because nothing outside the loop can see the meter.
    context_meter: Any | None = None

    # Relief ladder. Microcompaction clears tool results and nothing else,
    # so a turn whose residue is reasoning and `Write` bodies has no valve:
    # on 2026-09-11 a pass freed 1.0 tool result (254k -> 252k against a 109k
    # target) and the round died at the wall with finished work uncommitted.
    context_relief_enabled: bool = True
    # An observer inject on a terminal iteration continues the loop. Below
    # this much headroom the next request has no room to answer in, so the
    # turn ends as `context_exhausted` instead of spending an iteration
    # producing a truncated completion.
    context_relief_terminal_floor_tokens: int = 12_000
    # Pre-request floor: relieve before `stream_chat` when the completion
    # would have less than this to write into.
    context_relief_min_completion_tokens: int = 6_000
    # Second reasoning window, applied ONLY under pressure. The turn-entry
    # window (`preserve_thinking_iterations`) stays what it is: pruning
    # mid-turn invalidates the cached prefix (#520), which is a real cost
    # and worth paying only when the alternative is losing the turn.
    context_relief_reasoning_keep_under_pressure: int = 2
    # Spill `Write`/`Edit` bodies out of assistant tool_call arguments once
    # their result has landed. A 16k-char file body rides in the prompt for
    # the rest of the turn otherwise, and no existing rung can reach it.
    context_relief_shrink_arguments: bool = True
    context_relief_shrink_arguments_min_chars: int = 2_000
    context_relief_shrink_arguments_tools: tuple[str, ...] = ("Write", "Edit")
    # An engine that rejects the prompt as over the window is answered by
    # truncating the largest tool results and re-sending, at most this many
    # times per turn; one more rejection ends the turn with the error. Fed
    # from `harness.context_relief.max_overflow_recoveries` (D13).
    max_context_overflow_recoveries: int = 2

    # Concurrent tool dispatch, for READ-ONLY batches only. A batch runs
    # concurrently when every call in it is annotated `readOnlyHint` (or is a
    # parse error, or ToolSearch); anything that can write — Bash, Edit,
    # Write, a mutating MCP tool — makes the whole batch sequential.
    #
    # Read-only-only is not caution, it is the only classification available
    # that is not a guess. `agent_mcp/annotations.py` is the declared table
    # and a server that sets no hints qualifies nothing, which is that file's
    # contract. A deny-list is the pattern it was written to replace, and
    # `Bash(cat ...)` is exactly the shell-command classification the safety
    # hook deliberately refuses to play at.
    parallel_tool_calls_enabled: bool = False
    parallel_tool_calls_max_concurrency: int = 4
    # P8: `Task` subagent profiles whose children may overlap
    # (`subagents.<type>.parallel_safe: true`). A batch made only of fresh
    # `Task` calls to these profiles runs concurrently even while
    # `parallel_tool_calls_enabled` is off, under the same concurrency bound.
    # `agent_mcp/builtin_task.py` holds such a child to the read-only tool
    # set, which is what makes the overlap safe rather than hopeful.
    parallel_safe_task_profiles: frozenset[str] = frozenset()

    # Structured final answer. When `final_schema` is set and the turn ends
    # of its own accord, the loop runs ONE extra completion that restates the
    # answer as a JSON object matching this schema, and reports it on the
    # `result` event as `structured`.
    #
    # It cannot be applied to the turn itself: a guided-decoding grammar
    # constrains `content`, and during the loop the model has to be free to
    # emit qwen3_xml tool calls. See app/harness/finalizer.py — in particular
    # why the extra request must send the identical `tools` list with
    # `tool_choice: "none"` rather than dropping tools.
    #
    # Inert when unset, which is every caller but the worker sources that
    # want a machine-readable verdict.
    final_schema: dict[str, Any] | None = None
    final_schema_prompt: str = ""
    # 4096, not 1024: this is the WHOLE completion budget and the grammar only
    # applies after `</think>`, so reasoning tokens are spent before the
    # object starts. At 1024, 14 of the first 34 triage verdicts (41%) came
    # back as well-formed JSON cut mid-string inside `check`/`evidence` — 13
    # of them `confirmed`, the verbose verdicts that matter — and fell back
    # to the regex parser. `finalizer.py` names a truncation as such now.
    # 8192 since the review grader's object (five clauses with notes, a
    # test-honesty list, a seams list) cut off at exactly 4096 on its second
    # calibration case. A cap, not a spend. config.yaml carries the same
    # number and a test pins the two together.
    finalizer_max_tokens: int = 8192
    finalizer_timeout_s: float = 180.0
