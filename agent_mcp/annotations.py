"""Tool annotations — declarative behaviour hints for every Lloyd tool.

MCP's `ToolAnnotations` (spec revision 2025-03-26, carried forward into
2026-07-28) let a tool declare what it does rather than having every
consumer maintain its own list of names:

    readOnlyHint     does not modify any state
    destructiveHint  may irreversibly destroy data
    idempotentHint   calling it twice with the same args changes nothing more
    openWorldHint    touches systems outside this machine

Why a central table rather than annotations on each `Tool(...)`:
the classification is security-relevant — `app.mcp_discovery` derives the
plan-mode block list from `readOnlyHint` — and reviewing one ordered file
is far easier than auditing 124 constructor calls spread over 20 modules.
A tool missing from this table is treated as NOT read-only, which is the
safe default: it gets blocked in plan mode until someone classifies it.

Sets are explicit rather than pattern-matched on purpose. A regex over
tool names gets `email_apply_filters` and `autonomy_get_task` wrong in
opposite directions, and a misclassification here silently widens what
the agent may do while drafting a plan.
"""

from __future__ import annotations

from typing import Any

from mcp.types import Tool, ToolAnnotations

# ---------------------------------------------------------------------------
# Read-only: observation with no state change anywhere.
# ---------------------------------------------------------------------------
READ_ONLY: frozenset[str] = frozenset({
    # Filesystem
    "Read", "Grep", "Glob",
    # A cleared tool result, back by its observation id (#1481): opens one
    # file in the calling session's own spill directory.
    "recall_observation",
    # Internal
    "_BackgroundTaskDrain",
    # Polls a detached gate; observes, never starts one.
    "automod_gate_wait",
    # Knowledge graph
    # `fact_resolve` is a report since #1326: `auto_resolve` is gone and the
    # marking lives in `fact_resolve_apply`, deliberately in no table.
    # `fact_path` and `fact_neighbors` left this table with the tools that
    # carried them (#1077): a name here describes a served tool, and an
    # un-served one is a claim nothing can check.
    "fact_get", "fact_resolve",
    "fact_relationships",
    # Vault + memory + sessions
    "vault_read", "vault_overview", "vault_search", "vault_recall",
    "memory_read", "session_recall", "session_read", "chat_list_sessions",
    "chat_get_session",
    # Skills
    "skills_search", "skills_read",
    # Autonomy / backlog / research — inspection halves
    # `autonomy_config` stopped writing on #1326: it takes no `value` any more,
    # and `autonomy_config_set` — in no table at all, which is the safe default —
    # is the write.
    "autonomy_tasks", "autonomy_get_task", "autonomy_config", "autonomy_health",
    "backlog_boards", "backlog_tasks", "backlog_get_task",
    "autoresearch_status",
    # research_next is read-only by construction: it peeks, the worker claims.
    "research_list", "research_stats", "research_next",
    # Topic watches (`agent_mcp/watches.py`): list and report read the registry.
    "watch_list", "watch_report",
    # Mission control
    "mc_get_state", "commitment_list", "person_get", "routine_list",  # + personal store reads
    # Code graph. These may fill the graph cache (`<data root>/code-graph/`) on
    # first use, which is derived state and not part of the tree — and plan
    # mode is exactly when a blast-radius question needs answering, so
    # classifying them as writers would put the map behind the gate that
    # exists to let you draw one.
    "graph_explain", "graph_affected", "graph_path", "graph_hubs",
    "graph_status",
    # djev, the structured-decision engine on GPU 2. A decision is one
    # stateless read off a diffusion canvas: nothing on this machine changes,
    # the engine keeps no conversation, and the same call twice returns the
    # same answer (the canvas is seeded). Read-only also buys two things that
    # are right here and would be wrong for a writer — `MCPPool._retry_safe`
    # may re-send a call the transport dropped, and the harness's
    # parallel-tool-dispatch batch may overlap it with other reads.
    "djev_rank", "djev_decide", "djev_status",
    # Web + browser observation
    "http_search", "http_fetch",
    "browser_snapshot", "browser_screenshot",
    # Desktop observation: a screenshot + accessibility list, nothing moves.
    "desktop_capture",
    # Mail / calendar / contacts — read halves
    "email_accounts", "email_account_access", "email_folders", "email_search",
    "email_read", "email_messages", "email_recent", "email_list_filters",
    "calendar_list", "calendar_events", "calendar_categories",
    "tasks_list", "contacts_search", "contacts_get",
    "discord_list_channels", "discord_get_home_channel",
    # The five reads among the nine Thunderbird bridge tools that shipped
    # unclassified until 2026-11-20 (#4433). Two header reads and an attachment
    # search are observation of state Thunderbird already holds; the saved-search
    # listing reads the folder tree; and the compose preflight's own description
    # says it "Counts effective recipients and inspects caller attachments
    # without decoding or writing". Unclassified they took the fail-safe default,
    # which made a re-read inside one worker scope answer from the effect ledger's
    # stored text — a stale answer served as a fresh one — and refused a header
    # read in plan mode. All five dial out through the bridge, and the `email_`
    # prefix is what makes `is_open_world` say so; unclassified, all nine of the
    # bridge's late arrivals served `openWorldHint=false` to every consumer.
    "email_message_headers", "email_message_headers_batch",
    "email_attachment_search", "email_virtual_folders", "email_compose_dry_run", "errand_list", "errand_status",
    # These two Thunderbird bridge exports only parse or return stored headers.
    # They must not take the unclassified side-effecting default (#5343).
    "email_search_thread", "email_unsubscribe_info",
})

# ---------------------------------------------------------------------------
# Destructive: may irreversibly destroy data. A strict subset of "not
# read-only" — used for UI badging and for reasoning about blast radius,
# not for the plan-mode gate (which keys off readOnlyHint).
# ---------------------------------------------------------------------------
DESTRUCTIVE: frozenset[str] = frozenset({
    "Write",                      # truncates an existing file
    "Bash",                       # arbitrary command execution
    "fact_invalidate",
    "memory_remove",
    "autonomy_delete_task",
    "autoresearch_rollback",
    "email_delete", "email_delete_filter", "email_delete_folder",
    "email_empty_trash", "email_empty_junk",
    # Removes a saved-search view. The bridge refuses to delete messages with it,
    # but the view is gone and Thunderbird does not keep a trash for it — the same
    # blast radius as `email_delete_folder` beside it, which was badged and this
    # one was not while it shipped as `tb_deleteVirtualFolder` (#4433).
    "email_virtual_folder_delete",
    "calendar_delete_event",
    "contacts_delete",
})

# ---------------------------------------------------------------------------
# Idempotent: repeating the call with identical arguments adds no further
# change. Setters and deletes qualify; appenders and senders do not.
# ---------------------------------------------------------------------------
IDEMPOTENT: frozenset[str] = frozenset({
    "Write", "SetGoal", "ClearGoal", "TodoWrite",
    "EnterPlanMode", "ExitPlanMode",
    # `vault_write` qualifies in its overwrite shape only — see
    # `NON_IDEMPOTENT_ARGS` below for the mode that does not.
    "vault_write", "memory_replace", "memory_remove",
    "autonomy_delete_task", "autonomy_write_task",
    "email_delete", "email_delete_filter", "email_delete_folder",
    "email_empty_trash", "email_empty_junk",
    # A second identical call removes nothing further: the view is either gone or
    # the bridge says so. Its creator is absent on purpose — what a re-issued
    # create with the same name does is not something this table has measured, and
    # an unmeasured create does not get an idempotent badge.
    "email_virtual_folder_delete",
    "calendar_delete_event", "calendar_update_event",
    "contacts_delete", "contacts_update",
    "tasks_update", "fact_invalidate",
    "research_complete",
    # Setters on one watch row: a second identical call changes nothing more.
    "watch_update", "watch_stop", "watch_run_now",
    "ide_open_file", "ide_open_folder", "ide_close_tab",
    "mc_navigate", "mc_close_modal",
    # Rebuilding an up-to-date graph writes the same graph again.
    "graph_refresh",
})

# ---------------------------------------------------------------------------
# The one place a name in `IDEMPOTENT` does not answer for the call: the
# exemption is decided by NAME, the effect is decided by ARGUMENT (#5220).
# ---------------------------------------------------------------------------
#: A badged-idempotent name, mapped to the mode that forfeits the badge.
#: `vault_write` sets a file to given bytes, so replaying it changes the file
#: once; since #4453 the same tool also takes `mode: "append"`, which ADDS its
#: content after the file's bytes, so a second identical call is the section
#: twice and a replayed answer is a lie about the file. Only the modes listed
#: here lose the exemption, which is what keeps `mode: "overwrite"` — the row
#: #544 bought for `Write`-shaped writes — out of the ledger.
#: `agent_mcp.vault.VAULT_WRITE_MODES` is the schema's own list and
#: `tests/test_mcp_layer.py` pins this one to be a strict subset of it, so a new
#: mode is a decision made here rather than an exemption inherited by silence.
NON_IDEMPOTENT_ARGS: dict[str, frozenset[str]] = {
    "vault_write": frozenset({"append"}),
}

# ---------------------------------------------------------------------------
# Repeat-expected (#544): tools an agent legitimately calls twice with
# byte-identical arguments inside one scope, so the effect ledger must not
# treat the second call as a duplicate.
#
# The exclusion is about what a REPLAY would cost, not about whether the tool
# writes. Suppression returns the stored result of the first call, and for
# these tools that is strictly worse than firing: their meaning depends on
# state outside their own arguments, so a stored answer is a stale answer
# delivered as a fresh one. Three shapes live here:
#
#   * poll loops — `Bash("sleep 30 && supervisorctl status")`, an
#     `http_request` GET of a status endpoint. Identical command, genuinely
#     new observation each time; a worker's whole idea of waiting is repeating
#     one command until it says something different.
#   * mutable-external-state verbs — the automod round controls. `automod_gate`
#     run twice with the same `round_id` is the normal fix-then-regate move,
#     and the second call means something different because the tree changed
#     in between.
#   * turn-local or view state — plan mode, goal, todo list, Mission Control
#     and IDE focus, browser page verbs. No durable effect exists to duplicate;
#     a ledger row for these would be noise in the one metric that has to show
#     the guard firing on real traffic.
#
# Adding a name here weakens #544 for every scope. It is deliberately a short
# list of tools whose repeat is normal, not a general escape hatch.
# ---------------------------------------------------------------------------
REPEAT_EXPECTED: frozenset[str] = frozenset({
    "Bash", "Task", "http_request",
    # `Edit` carries its own idempotency check — `old_string` must be present
    # — so the second identical call in a retry fails with "not found", which
    # the model can see and act on. A REPLAY cannot be seen: probed A→B, B→A,
    # A→B in one scope, the third call was answered "Edited (1 replacement)"
    # and the file stayed at A — the silent revert the read-before-edit gate
    # exists to prevent, delivered by the guard meant to stop duplicates.
    "Edit",
    "automod_start", "automod_gate", "automod_land", "automod_abort",
    "automod_amend_clause", "automod_status", "automod_rollback",
    "automod_vault_land", "automod_vault_revert",
    "EnterPlanMode", "ExitPlanMode", "SetGoal", "ClearGoal", "TodoWrite",
    "mc_navigate", "mc_close_modal",
    "ide_open_file", "ide_open_folder", "ide_close_tab",
    "browser_navigate", "browser_click", "browser_fill",
    "browser_press", "browser_scroll", "browser_select", "browser_drag",
    "browser_tabs", "browser_cookies", "browser_wait", "browser_evaluate",
    # A second identical click is a second click; the lease and the verdict are
    # its guards, not the effect ledger.
    "desktop_act",
})

# ---------------------------------------------------------------------------
# Open world: reaches systems beyond this machine. Everything mail,
# calendar and contacts touches an IMAP/CalDAV account; browser and http
# reach the internet; Discord reaches a gateway; Task spawns a subagent
# with the full tool pool.
# ---------------------------------------------------------------------------
_OPEN_WORLD_PREFIXES = ("http_", "browser_", "email_", "calendar_",
                        "contacts_", "tasks_", "discord_",
                        # Every app on the desktop, and every web page in them.
                        "desktop_")
_OPEN_WORLD_EXTRA: frozenset[str] = frozenset({"Task", "Bash"})


def is_open_world(name: str) -> bool:
    return name.startswith(_OPEN_WORLD_PREFIXES) or name in _OPEN_WORLD_EXTRA


def annotations_for(name: str) -> ToolAnnotations:
    """Build the ToolAnnotations for one tool name.

    Unlisted names default to read_only=False / destructive=False — the
    safe end for the gate, the conservative end for the badge.
    """
    return ToolAnnotations(
        readOnlyHint=name in READ_ONLY,
        destructiveHint=name in DESTRUCTIVE,
        idempotentHint=name in IDEMPOTENT or name in READ_ONLY,
        openWorldHint=is_open_world(name),
    )


# ---------------------------------------------------------------------------
# Per-tool call budget (review 2026-09-24, P12)
# ---------------------------------------------------------------------------
#
# The harness pool gives every tools/call one ceiling,
# `app.harness.mcp_pool.CALL_TIMEOUT_SECONDS` (660 s), sized for the longest
# legitimate call. A tool listed here declares a shorter one, so a wedged
# fetch fails at its own bound instead of holding the turn for eleven minutes.
# The client clamps to the ceiling, so a number here can only shorten a wait.
#
# Each value sits above the tool's OWN internal bound, never at it: the tool
# should always be the one to time out and say why; this is the backstop for
# when it cannot (a hung socket, a wedged handler).
#
# Emitted as `lloyd/timeoutSeconds` in the Tool's `_meta`, NOT on
# `ToolAnnotations`: mcp 2.1's ToolAnnotations is a pydantic model with the
# default `extra="ignore"`, so an extra key there is dropped at construction
# and never reaches the wire. `_meta` is the field the spec reserves for
# implementation metadata and round-trips through tools/list.
META_TIMEOUT_SECONDS = "lloyd/timeoutSeconds"

TIMEOUT_SECONDS: dict[str, float] = {
    # builtin_bash hard-caps a command at 600 s and kills its process group.
    "Bash": 630.0,
    # http_tools: one request is 15 s (WEB_TIMEOUT_S); a search may try
    # several providers.
    "http_fetch": 120.0,
    "http_search": 120.0,
    # http_request clamps its own `timeout` argument to 1-120 s.
    "http_request": 180.0,
    # automod._gate_wait clamps `wait_seconds` to 540.
    "automod_gate_wait": 600.0,
}


def annotate(tool: Tool) -> Tool:
    """Return `tool` with annotations attached, preserving any it already has.

    A module that sets its own annotations wins — the table is a default
    for the 124 tools that don't, not an override. The declared timeout is
    applied either way (into `_meta`, without overwriting a module's own).
    """
    if tool.annotations is None:
        tool.annotations = annotations_for(tool.name)
    timeout = TIMEOUT_SECONDS.get(tool.name)
    if timeout is not None:
        meta = dict(tool.meta or {})
        meta.setdefault(META_TIMEOUT_SECONDS, timeout)
        tool.meta = meta
    return tool


def read_only_tool_names() -> frozenset[str]:
    """The canonical read-only set, for consumers deriving gates from it."""
    return READ_ONLY


def side_effecting(name: str, tool_input: Any = None) -> bool:
    """Would a second call with these arguments be able to cause a second
    durable effect? (#544, consumed by `agent_mcp.tool_effects`.)

    Three named exclusions, all owned by this file rather than by the caller:
    `READ_ONLY` because observing twice observes; `IDEMPOTENT` because the
    table's own definition is "repeating the call with identical arguments
    adds no further change", so there is no second effect to prevent and a
    replay could only ever be staler than the real call (`Write` of the same
    bytes, a delete, a setter); and `REPEAT_EXPECTED` because a
    repeat of those tools is normal operation whose replay would be stale.
    Everything else — senders, creators, appenders, task writers — is a
    candidate for the effect ledger. An unlisted tool counts as
    side-effecting, which is the same safe default `annotations_for` gives
    plan mode: a tool nobody classified gets guarded, not waved through.

    `tool_input` is what makes that answer about THIS call rather than about
    the name (#5220). One table needs it: `NON_IDEMPOTENT_ARGS`, whose entries
    are badged idempotent by their setter shape but not by the mode the call
    carries — `vault_write` with `mode: "append"` adds bytes instead of setting
    them, so a replay is not stale, it is the section twice. The argument can
    only ever ADD a guard: a name outside `IDEMPOTENT` answers True whatever it
    is handed, and a name inside it keeps the exemption when the arguments do
    not match, which is the `Write`-shaped row #544 bought.

    The first cut of #544 consulted only `READ_ONLY` and `REPEAT_EXPECTED`,
    which left 20 idempotent tools ledgered for no protective value — and
    `Write` among them, replaying "File written" over a file that may have
    moved since.
    """
    if name in READ_ONLY:
        return False
    if name in IDEMPOTENT:
        return _mode_forfeits_idempotence(name, tool_input)
    return name not in REPEAT_EXPECTED


def _mode_forfeits_idempotence(name: str, tool_input: Any) -> bool:
    """Does this call carry the mode that gives up its idempotent exemption?

    A tool input that is not a mapping (a malformed call, a caller with no
    arguments to hand) is not an argument-aware escalation: an unparseable
    argument forfeits nothing, and the name's own badge stands.
    """
    modes = NON_IDEMPOTENT_ARGS.get(name)
    if not modes or not isinstance(tool_input, dict):
        return False
    value = tool_input.get("mode")
    return isinstance(value, str) and value in modes


# ---------------------------------------------------------------------------
# Plan-mode gate
# ---------------------------------------------------------------------------
#
# Plan mode exists so primary can draft a plan without mutating anything.
# It used to block exactly three tools — Write, Edit, Bash — which left
# `email_send`, `vault_write`, `fact_add`, `discord_send`, `browser_click`
# and every other actuator wide open. Deriving the gate from readOnlyHint
# closes that, but two corrections are needed before it is usable:
#
#   1. Session bookkeeping and the plan-mode control tools are technically
#      "not read-only" and must stay allowed, or plan mode blocks its own
#      exit. `ExitPlanMode` being unreachable is a deadlock, not a guard.
#   2. Tools that only move the local UI around (mission control panes, IDE
#      tabs) mutate no user data and reach nothing outside this machine.
#      Blocking them degrades how a plan is presented and guards nothing.
#
# Everything else that can write, send, spawn or click is blocked.
PLAN_MODE_ALWAYS_ALLOWED: frozenset[str] = frozenset({
    # Plan-mode control + session bookkeeping
    "EnterPlanMode", "ExitPlanMode", "TodoWrite", "SetGoal", "ClearGoal",
    "ToolSearch",
    # Local UI navigation — presentation, not mutation
    "mc_navigate", "mc_close_modal",
    "ide_open_file", "ide_open_folder", "ide_close_tab",
    # Ambient routing decision: records a routing choice for the current
    # turn, reaches nothing outside the process.
    "ambient_decide",
})


def plan_mode_blocked_tools(all_tool_names: frozenset[str] | set[str]) -> list[str]:
    """Tools primary may not call while plan mode is active.

    Derived from the annotation table rather than a hardcoded list, so a
    new actuator tool is gated the day it is added instead of the day
    someone remembers to update `mcp_discovery`.
    """
    return sorted(
        n for n in all_tool_names
        if n not in READ_ONLY
        and n not in PLAN_MODE_ALWAYS_ALLOWED
        and not n.startswith("_")
    )


# ---------------------------------------------------------------------------
# Surfaces (2026-09-23): which kind of turn a tool is advertised to.
#
# Every turn used to be handed every tool. A few only make sense on one side:
# a background worker has nobody looking at Mission Control or the IDE, so
# moving "the user's" view from one is a surprise at best, and grants are
# minted by a human in a chat (`grant_create` already refuses a worker turn).
# `session_inject_context` is the other direction: it is how a background job
# reaches the user, and a chat turn reaches the user by replying.
#
# Exceptions only; a tool in neither set is advertised everywhere. The set is
# deliberately small. Mail, calendar and the browser stay on both surfaces:
# #534's grants exist to let a worker send mail under a bound, the
# email-monitoring skills are background jobs, and deep-research reads pages.
#
# `RunOptions.surface` names the turn: "chat" for a session a person reads,
# "worker" for the autonomy and worker platforms, and a Task subagent inherits
# its parent's through `_meta` (`lloyd/surface`). An empty or unknown surface
# hides nothing, so a caller that never set one behaves as it did before.
# ---------------------------------------------------------------------------
CHAT_ONLY: frozenset[str] = frozenset({
    "mc_get_state", "mc_navigate", "mc_close_modal",
    "ide_open_file", "ide_open_folder", "ide_close_tab",
    "grant_create", "grant_list", "grant_revoke",
    # Alan's commitments, people and routines (`agent_mcp/personal.py`).
    "commitment_add", "commitment_list", "commitment_update", "commitment_done",
    "person_get", "person_upsert", "routine_add", "routine_list",
    # Durable errands are Alan's to start and answer, never a worker turn's —
    # an errand's own run included (agent_mcp/errands.py).
    "errand_start", "errand_list", "errand_status", "errand_resume", "errand_cancel",
    # A watch is a request a person makes; a background turn reads them, never starts one.
    "watch_create", "watch_update", "watch_stop", "watch_run_now",
})

WORKER_ONLY: frozenset[str] = frozenset({
    "session_inject_context",
})

SURFACE_CHAT = "chat"
SURFACE_WORKER = "worker"


def hidden_on_surface(surface: str) -> frozenset[str]:
    """Tool names a turn on `surface` is neither shown nor allowed to call."""
    if surface == SURFACE_WORKER:
        return CHAT_ONLY
    if surface == SURFACE_CHAT:
        return WORKER_ONLY
    return frozenset()


# ---------------------------------------------------------------------------
# Reminders (`agent_mcp/reminders.py`). Appended rather than written into the
# tables above because this file's line numbers are cited (`:55`, `:82`, `:84`,
# `:110`, `:197`); every reader looks these names up at call time, so a rebind
# here is the same table. `reminder_set` is deliberately in none of them: it
# creates a row, so it is side-effecting (effect-ledgered in a worker scope,
# blocked in plan mode). Cancel and snooze converge on the same state when
# repeated; list observes.
# ---------------------------------------------------------------------------
READ_ONLY = READ_ONLY | frozenset({"reminder_list"})
IDEMPOTENT = IDEMPOTENT | frozenset({"reminder_cancel", "reminder_snooze"})
