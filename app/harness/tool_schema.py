"""MCP tool definitions ↔ OpenAI tool definitions.

vLLM's `/v1/chat/completions` expects the OpenAI tools schema:

    [{"type": "function",
      "function": {"name": "Bash",
                   "description": "...",
                   "parameters": {<JSON Schema>}}}]

MCP `tools/list` returns:

    [{"name": "Bash", "description": "...", "inputSchema": {<JSON Schema>}}]

Tools are advertised under their bare MCP name. The historical
`mcp__<server>__<tool>` prefix was a Claude Agent SDK artifact — with the
in-process harness we control naming, and skill docs / SOUL.md / persisted
sessions all reference tools by bare name. ``build_tool_list`` raises
``ToolDiscoveryError`` if two MCP servers ever export the same bare name;
today only ``lloyd-mcp`` exists, but we want fail-loud rather than silent
shadowing.

OpenAI's spec caps tool names at 64 chars. ``mcp_tool_to_openai`` refuses a
longer one; ``build_tool_list`` leaves that tool out of the catalog and logs
a warning naming it, so the rest of the catalog still ships.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from app.harness.errors import ToolDiscoveryError

logger = logging.getLogger(__name__)

OPENAI_TOOL_NAME_MAX = 64

# ---------------------------------------------------------------------------
# The `summary` display parameter
# ---------------------------------------------------------------------------

# Every advertised tool carries one extra string parameter the model fills
# in with a short phrase describing what the call is doing. It is display
# metadata only: `_commit_tool_calls` lifts it off the parsed arguments and
# onto the `tool_call` event, and it never reaches the MCP server. Nothing
# validates `arguments` against a tool's inputSchema — the pool coerces
# top-level primitives only (`mcp_pool._coerce_args`) and unknown keys reach
# the handler — so keeping it out is the harness's job, not the server's:
# a leaked caption would land in the handler's arguments unannounced.
SUMMARY_ARG = "summary"

SUMMARY_PROPERTY: dict[str, Any] = {
    "type": "string",
    "description": (
        "Short present-tense summary of what this call is doing, for the "
        "human watching the transcript — e.g. \"Reading server.py\", "
        "\"Restarting the backend\", \"Searching the vault for voice notes\". "
        "Under ~8 words, no trailing period, and don't repeat the tool name. "
        "Display only: stripped before the tool runs."
    ),
}


def add_summary_param(tools: list[dict[str, Any]]) -> set[str]:
    """Add the `summary` display parameter to each advertised tool.

    Returns the set of tool names that actually received it, which is what
    the loop uses to decide whether a `summary` key in a model's arguments
    is ours to strip. Two tools must never be treated the same way here:

      * A tool that already declares its own top-level ``summary`` —
        ``session_inject_context`` does, and it is *required* — keeps it untouched
        and is left out of the returned set. Popping that value before
        dispatch would silently delete a real argument.
      * Everything else gets the injected copy and is stripped on the way
        out.

    The `parameters` object is replaced rather than mutated. It arrives as
    the very ``inputSchema`` dict held in ``MCPPool.discovered``, which is
    process-shared and reused for the life of the pool: mutating it in
    place would leave `summary` in the pool's own copy, so the *second*
    call would read it as the tool's own parameter, skip injection, and
    stop stripping it — handing the aggregator an argument no tool
    declares.
    """
    injected: set[str] = set()
    for tool in tools:
        fn = tool.get("function") or {}
        name = fn.get("name") or ""
        params = fn.get("parameters") or {"type": "object", "properties": {}}
        props = params.get("properties") or {}
        if SUMMARY_ARG in props:
            continue
        # First, not last, in both lists. Property order is the order the
        # schema is rendered to the model and the order it tends to emit
        # arguments in, so a caption placed after Bash's `command` is a
        # caption written after a 40-line heredoc. Cheap to state up front,
        # easy to trail off at the end.
        new_props = {SUMMARY_ARG: dict(SUMMARY_PROPERTY), **props}
        new_params = dict(params)
        new_params["properties"] = new_props
        required = list(new_params.get("required") or [])
        if SUMMARY_ARG not in required:
            required.insert(0, SUMMARY_ARG)
        new_params["required"] = required
        fn["parameters"] = new_params
        injected.add(name)
    return injected


def pop_summary(args: dict[str, Any]) -> str:
    """Remove and return the injected `summary` argument, if the model sent one.

    Non-string values are dropped rather than coerced: a model that emits
    ``summary: {...}`` has misunderstood the field, and rendering
    ``[object Object]`` beside a tool name is worse than rendering nothing.
    """
    value = args.pop(SUMMARY_ARG, None)
    if not isinstance(value, str):
        return ""
    return value.strip()


# ---------------------------------------------------------------------------
# A doubly-serialized `arguments` envelope
# ---------------------------------------------------------------------------

#: The key names a nested envelope arrives under. Exactly these three, because
#: they are the words a serializer's own parameter is called — and because the
#: only shape ever measured on this box is `arguments`: two calls in 17,964
#: session files over the 30 days to 2026-11-29, both under `arguments`
#: (#4698). Widening the set is a decision that measurement makes later, not a
#: defensive default now.
ARGUMENT_ENVELOPE_KEYS = ("arguments", "input", "params")


def unwrap_nested_arguments(args: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """Return ``(args_to_dispatch, envelope_key)`` for one parsed tool call.

    A model that serializes its payload and then lets the serializer serialize
    it again emits an `arguments` string holding a JSON object with one key:
    ``{"arguments": "{\\"file_path\\": \\"…\\", …}"}``. That outer object parses
    cleanly, so ``loop._parse_tool_args_tolerant`` returns it untouched and the
    parse-failure path — the one place the harness notices a bad call — never
    sees it. The handler then gets ``{arguments: "…"}``: `Edit` refuses it only
    because it happens to read `file_path` first, `Bash` does
    ``args.get("command", "")`` and answers `command (string) is required`, and
    the call is dispatched as an empty one either way.

    What matters more than the two refusals is that every argument-inspecting
    gate between the provider response and the handler judges the envelope
    rather than the call. ``secret_read_deny.target_paths`` collects its path
    candidates with ``args.get("path")`` and friends, so a wrapped `Read` of a
    denied credential root yields zero candidates — and the module's own
    docstring says an empty candidate list is the common case, not a denial.
    ``pop_summary`` runs on the outer dict, so a wrapped call that does carry a
    caption is booked as uncaptioned and earns the model a false nudge.

    Unwrap therefore, and do it upstream of both. Single-level and strictly
    shape-gated: exactly one key, one of ``ARGUMENT_ENVELOPE_KEYS``, whose
    value is a string that parses to a JSON *object*. Every other shape comes
    back as the same object it went in as — no key added, dropped or renamed —
    because those shapes dispatch correctly today and a second `arguments` key
    beside a real one is a call whose intent is not recoverable here. One
    level only: a nested envelope inside an envelope unwraps once, leaving the
    inner envelope as the value, which is what the caller's own bytes asked
    for.

    The second slot carries the envelope key on a unwrap and ``""`` otherwise,
    so the caller can log the two facts a census of this shape needs (which
    tool, which key). No `inputSchema` is consulted: #1125 ruled a
    schema-validation layer on this path NO on 2026-10-19, and this reads
    nothing but the dict it was handed.
    """
    if len(args) != 1:
        return args, ""
    ((key, value),) = args.items()
    if key not in ARGUMENT_ENVELOPE_KEYS or not isinstance(value, str):
        return args, ""
    try:
        inner = json.loads(value)
    except (json.JSONDecodeError, RecursionError):
        # RecursionError is the shape of a string whose content is thousands of
        # unescaped open braces: a valid JSON *string* as far as the outer parse
        # is concerned, and a stack overflow as far as this one is. Both answers
        # are the same — it is not a serialized call — so neither dispatches an
        # empty dict.
        return args, ""
    if not isinstance(inner, dict):
        # `[1,2]` / `"text"` / `5`: a value under an envelope-shaped name that
        # is not a call. A list or a scalar cannot be arguments, so leaving the
        # envelope in place is the honest outcome — the handler sees exactly
        # what the provider sent.
        return args, ""
    return inner, key


def withhold_schema_properties(
    parameters: dict[str, Any],
    names: "list[str] | tuple[str, ...] | None",
) -> dict[str, Any]:
    """A copy of `parameters` with the named top-level properties unpromised (#5114).

    The edit-batching bench needs an arm in which `Edit`'s batched form is not
    advertised while `Edit` itself stays offered and dispatchable. Three ways look
    available and only one of them measures what the item asks:

    * leave the field in the schema and say in the description that it is off —
      measures nothing, because the schema still tells the model it may batch;
    * remove the tool — that measures reachability, which #3997 already separated;
    * remove the property from the advertised JSON Schema and change nothing else.

    This does the third. It returns the SAME object when there is nothing to
    remove, so the default path stays byte-identical and no tool's schema is
    rebuilt per turn; when something is removed it returns a shallow copy with a
    rebuilt `properties` and never mutates the discovered tool — `pool.discovered`
    is shared by every iteration of the turn and by every later trial in the
    process, so a mutation here would take the field out of production's catalog
    for good and leave the withheld arm measured against a broken default.

    `required` is deliberately untouched: `Edit` requires only `file_path`, so the
    single-pair `old_string`/`new_string` form stays fully valid under the withheld
    schema. That is what makes the two arms a comparison of one advertised field
    rather than of two different tools.
    """
    if not names:
        return parameters
    props = parameters.get("properties")
    if not isinstance(props, dict):
        return parameters
    drop = {str(n) for n in names}
    if not (drop & set(props)):
        return parameters
    out = dict(parameters)
    out["properties"] = {k: v for k, v in props.items() if k not in drop}
    return out


def mcp_tool_to_openai(tool: dict[str, Any], *,
                       strip_description: bool = False,
                       withhold_properties: "list[str] | tuple[str, ...] | None" = None,
                       ) -> dict[str, Any]:
    """Translate one MCP tool definition into the OpenAI tools schema.

    ``strip_description`` (#3997) advertises the tool with its ``description``
    set to the empty string and its ``parameters`` untouched — the
    name-only condition the Bohacek experiment measured, where an agent has to
    infer what a tool does from its bare name. It is a suppression of one field
    and nothing else: the entry stays in the catalog, reachable, with the full
    schema, so a rate that moves under it is about what the model was *told*,
    not about a tool it could not find. ``False`` — the default, and every
    caller before #3997 — returns the shipped description byte-for-byte.

    This is the one place the strip happens. Doing it here rather than in each
    caller means the measured arm is the same surface production advertises
    through, and an empty set upstream (every existing caller) cannot reach it.

    `withhold_properties` (#5114) names top-level schema properties to drop from
    this entry — the batched-edit arm. It lives in `withhold_schema_properties`
    beside this function rather than inline, because the rule is about a schema and
    a test wants to exercise it without building a tool dict, and because a
    description strip and a property withholding are different statements: the
    strip leaves `parameters` intact on purpose, and this is the one argument that
    does not.
    """
    name = tool["name"]
    if len(name) > OPENAI_TOOL_NAME_MAX:
        raise ValueError(
            f"tool name '{name}' exceeds OpenAI's {OPENAI_TOOL_NAME_MAX}-char limit"
        )
    parameters = withhold_schema_properties(
        tool.get("inputSchema") or {"type": "object", "properties": {}},
        withhold_properties)
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": "" if strip_description else (tool.get("description") or ""),
            "parameters": parameters,
        },
    }


def resolve_tool_name(advertised_name: str) -> tuple[str | None, str]:
    """Map a name the model emitted back to (server_name | None, bare_name).

    The advertised form is bare. The legacy ``mcp__server__tool`` form is
    still parsed so historical session JSON replays cleanly. Returns
    ``(server_name | None, bare_name)``; ``server_name`` is informational
    only — dispatch always goes through the single aggregator pool.
    """
    if advertised_name.startswith("mcp__"):
        rest = advertised_name[len("mcp__"):]
        sep = rest.find("__")
        if sep > 0:
            return rest[:sep], rest[sep + 2:]
    return None, advertised_name


def build_tool_list(
    discovered: list[tuple[str, list[dict[str, Any]]]],
    disallowed: set[str],
    strip_description_for: set[str] | frozenset[str] = frozenset(),
    withhold_properties_for: "dict[str, Any] | None" = None,
) -> list[dict[str, Any]]:
    """Build the OpenAI ``tools=[...]`` payload from MCP discovery output.

    ``discovered`` is a list of ``(server_name, tools_list)`` pairs.
    ``disallowed`` is the set of bare tool names to skip; the legacy
    ``mcp__server__tool`` form is also accepted so old config can be
    rolled forward.

    ``strip_description_for`` (#3997) is the set of bare tool names to advertise
    with an empty ``description`` and an intact schema — the name-only arm of the
    constraint-conflict visibility experiment. Empty (the default, and every
    caller before #3997) is today's catalog byte for byte; the strip itself
    lives in ``mcp_tool_to_openai``, so this function only decides which names it
    applies to. A name in BOTH sets is removed, not described-and-stripped:
    ``disallowed`` is the stronger statement, and the `absent` arm reaches the
    harness through `disallowed_tools` rather than through here.

    ``withhold_properties_for`` (#5114) maps a bare tool name to the top-level
    schema properties to leave out of its advertised ``parameters`` — the
    edit-batching bench's ``withheld`` arm, which needs ``Edit`` offered without its
    ``edits`` property. It is a third suppression, narrower than the other two and
    applied last: the tool is still in the catalog, still dispatchable, and still
    described, and only one promised field is gone. ``None`` (the default, and
    every caller before #5114) passes every schema through untouched, and a name
    mapped to an empty list is the same no-op, so an arm that spells a tool wrong
    measures the advertised condition rather than silently withholding a
    neighbour's field.

    Raises ``ToolDiscoveryError`` if two servers export the same bare tool
    name — bare-name advertise gives us no way to disambiguate, and we want
    a loud error rather than silent shadowing. It is a discovery failure,
    named as one, so `run_query`'s caller sees the same error class as for
    an empty catalog (D13). A tool whose name is over the 64-char limit is
    left out with a warning, not silently.
    """
    # Both spellings the `disallowed` checks below honour: the bare advertised
    # name, and the legacy ``mcp__<server>__<tool>`` form old config and old
    # transcripts carry. Normalised here, at the one seam that decides what is
    # advertised, rather than by every caller — the #3997 arm hands this function
    # `RunOptions.strip_description_tools` verbatim, and a name that missed on a
    # spelling would quietly measure the described condition under `name_only`.
    strip_for = {resolve_tool_name(str(n))[1] for n in (strip_description_for or ())}
    # #5114: the same bare-name normalisation the strip gets. An arm that spelled
    # its tool `mcp__lloyd-mcp__Edit` has to land on the same entry, or the run
    # measures the advertised arm twice and files the difference as the effect.
    withhold_for = {resolve_tool_name(str(n))[1]: tuple(v or ())
                    for n, v in (withhold_properties_for or {}).items()}
    tools: list[dict[str, Any]] = []
    seen: dict[str, str] = {}  # bare_name -> server_name
    for server_name, mcp_tools in discovered:
        for mcp_tool in mcp_tools:
            bare = mcp_tool["name"]
            # Internal-only tools — harness can dispatch them via direct
            # pool.call_tool, but we never advertise them to the model.
            # Background-task drain is the first user (#async-bash).
            if bare.startswith("_"):
                continue
            if bare in disallowed:
                continue
            if f"mcp__{server_name}__{bare}" in disallowed:
                continue
            if bare in seen and seen[bare] != server_name:
                raise ToolDiscoveryError(
                    f"tool name collision: {bare!r} exported by both "
                    f"{seen[bare]!r} and {server_name!r}",
                    servers=[seen[bare], server_name],
                )
            try:
                openai_tool = mcp_tool_to_openai(
                    mcp_tool, strip_description=bare in strip_for,
                    withhold_properties=withhold_for.get(bare))
            except ValueError as exc:
                logger.warning(
                    "tool_schema: not advertising %r from %r: %s",
                    bare, server_name, exc,
                )
                continue
            seen[bare] = server_name
            tools.append(openai_tool)
    return tools
