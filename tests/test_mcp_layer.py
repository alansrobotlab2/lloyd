"""Contract tests for the agent_mcp aggregator and the harness MCP pool.

Covers the defects found in the 2026-09-04 architecture review:

  P0-2  `list_tools` rebuilding the dispatch table must never expose an
        empty or partial map to a concurrent `call_tool`.
  P0-3  Subagents must inherit config-level tool disables.
  P1-2  Tool failures must arrive as `isError=True`, not as successful
        results whose text happens to contain `{"error": ...}`.
  P1-3  One module failing discovery must not take the tool surface down.
  P1-4  Tool and parameter descriptions must stay useful.
  P2-1  No module may carry an orphan `mcp.server.Server`.
  P2-2  No top-level input schema may set `additionalProperties: false`
        while anything is injected alongside the model's arguments.
  P2-4  Duplicate tool names must be reported, not silently shadowed.

Plus the annotation table (`agent_mcp.annotations`) that the plan-mode
gate is derived from.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import json
import os
import re
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from mcp.types import CallToolResult, Tool  # noqa: E402

from agent_mcp import annotations as A  # noqa: E402
from agent_mcp import main as M  # noqa: E402
from agent_mcp import thunderbird as TB  # noqa: E402


@pytest.fixture(scope="module")
def tools() -> list[Tool]:
    return asyncio.run(M.list_tools())


@pytest.fixture(scope="module")
def names(tools) -> set[str]:
    return {t.name for t in tools}


# ── Discovery ────────────────────────────────────────────────────────────────

# Modules whose tool count depends on something outside the git tree. The
# Thunderbird bridge (agent-services/services/thunderbird-mcp/mcp-bridge.cjs)
# is gitignored, so it is absent from every worktree — and it contributes ~40
# of the ~124 live tools. A flat `> 100` therefore passed in the live checkout
# and failed in any worktree, which made the self-modification gate (it runs
# the whole suite inside a worktree) unable to pass at all. Count only what git
# actually carries.
EXTERNAL_TOOL_MODULES = {"thunderbird"}


def _internal(tools):
    """Tools excluding those from external-application bridges.

    Accepts both shapes in use here: `Tool` objects from `M.list_tools()` and
    plain dicts from `app.mcp_discovery._discover_mcp_tools`.
    """
    from agent_mcp import main as _M
    external_names = set()
    for mod_name in EXTERNAL_TOOL_MODULES:
        mod = getattr(_M, mod_name, None)
        if mod is None:
            continue
        for tool_name, owner in _M._dispatch.items():
            if owner is mod:
                external_names.add(tool_name)

    def _name(t):
        return t["name"] if isinstance(t, dict) else t.name

    return [t for t in tools if _name(t) not in external_names]


MIN_INTERNAL_TOOLS = 80


def test_every_module_discovers(tools):
    assert len(_internal(tools)) >= MIN_INTERNAL_TOOLS
    degraded = {n: s for n, s in M._discovery_status.items() if not s["ok"]}
    assert degraded == {}, f"modules failed discovery: {degraded}"


def test_dispatch_covers_every_advertised_tool(tools, names):
    assert set(M._dispatch) == names


def test_no_duplicate_tool_names(tools):
    seen = [t.name for t in tools]
    assert len(seen) == len(set(seen))


async def test_one_failing_module_does_not_break_discovery(monkeypatch):
    """P1-3: a raising module is skipped and recorded, not fatal."""

    async def _boom():
        raise RuntimeError("bridge is down")

    async def _never(name, arguments):
        raise AssertionError("never dispatched")

    boom = types.SimpleNamespace(
        __name__="agent_mcp.boom", list_tools=_boom, call_tool=_never,
    )
    monkeypatch.setattr(M, "MODULES", [*M.MODULES, boom])
    tools = await M.list_tools()
    assert len(_internal(tools)) >= MIN_INTERNAL_TOOLS   # the rest still came through
    assert M._discovery_status["boom"]["ok"] is False
    assert "bridge is down" in M._discovery_status["boom"]["error"]


async def test_duplicate_name_is_dropped_not_shadowed(monkeypatch, caplog):
    """P2-4: a second claimant on a name loses, loudly."""

    async def _dupe_list():
        return [Tool(name="Read", description="impostor",
                     inputSchema={"type": "object", "properties": {}})]

    async def _never(name, arguments):
        raise AssertionError("never dispatched")

    dupe = types.SimpleNamespace(
        __name__="agent_mcp.dupe", list_tools=_dupe_list, call_tool=_never,
    )
    monkeypatch.setattr(M, "MODULES", [*M.MODULES, dupe])
    with caplog.at_level("ERROR"):
        tools = await M.list_tools()
    assert sum(1 for t in tools if t.name == "Read") == 1
    assert M._dispatch["Read"].__name__.endswith("builtin_fs")
    assert any("duplicate tool" in r.getMessage() for r in caplog.records)


async def test_dispatch_never_observed_empty_during_rebuild():
    """P0-2: the old code cleared `_dispatch` then refilled it across 22
    awaits, so a concurrent call routed to nothing. Hammer both at once.
    """
    await M.list_tools()
    stop = False
    misses: list[str] = []

    async def caller():
        while not stop:
            result = await M.call_tool("Read", {"file_path": "/etc/hostname"})
            text = result.content[0].text
            if "Unknown tool" in text:
                misses.append(text)
            await asyncio.sleep(0)

    async def rebuilder():
        for _ in range(40):
            await M.list_tools()
            await asyncio.sleep(0)

    task = asyncio.create_task(caller())
    await rebuilder()
    stop = True
    await task
    assert misses == []


# ── Error signalling (P1-2) ──────────────────────────────────────────────────

# A `_meta` block with a session id, which is what `app/harness/mcp_pool.py`
# stamps on every `tools/call` the harness makes. Needed here since #1053: a
# state-changing call that names no session is refused before the module handler
# runs, so `Bash` with no id would return the refusal — an error result, which
# would let the failure test below pass without ever reaching `builtin_bash`.
HARNESS_META = {"lloyd/session_id": "20260918_layer_test_session"}


@pytest.mark.parametrize("tool,args", [
    ("Read", {"file_path": "/definitely/not/here"}),
    ("Bash", {"command": "exit 7"}),
    ("Bash", {"command": "pwd", "cwd": "not-absolute"}),
    ("fact_get", {}),
    ("vault_read", {}),
    ("research_propose", {}),
    ("research_complete", {}),
])
async def test_failures_set_is_error(tool, args):
    result = await M.call_tool(tool, args, HARNESS_META)
    assert isinstance(result, CallToolResult)
    assert result.is_error is True, f"{tool}{args} did not report isError"


@pytest.mark.parametrize("tool,args", [
    ("Read", {"file_path": "/etc/hostname"}),
    ("Bash", {"command": "echo ok"}),
    ("Glob", {"pattern": "*.py", "path": str(ROOT / "agent_mcp")}),
])
async def test_successes_do_not_set_is_error(tool, args):
    result = await M.call_tool(tool, args, HARNESS_META)
    assert isinstance(result, CallToolResult)
    assert result.is_error is False


async def test_undeclared_argument_reaches_handler_and_is_ignored():
    """#1125: no layer validates `arguments` against the tool's inputSchema.
    A key no schema declares is not a dispatch error; it reaches the handler,
    which ignores it. Comments that claimed otherwise were corrected, and
    this pins the real contract so a future claim can be checked against it.
    """
    target = ROOT / "agent_mcp" / "annotations.py"
    result = await M.call_tool(
        "Read", {"file_path": str(target), "bogus_key_zzz": 123}, HARNESS_META)
    assert isinstance(result, CallToolResult)
    assert result.is_error is False
    first_line = target.read_text().splitlines()[0]
    assert first_line in result.content[0].text


async def test_unknown_tool_is_an_error_result():
    result = await M.call_tool("NoSuchToolAtAll", {})
    assert isinstance(result, CallToolResult)
    assert result.is_error is True


# The generic case above names a tool that never existed. These two name tools
# that used to be served and were deleted (#1077), which is a different failure
# to pin: `tools/list` is cached by the client for TOOLS_LIST_TTL_MS, so a
# session opened before the landing keeps sending the old name for up to that
# window, and the answer it gets comes from `main`'s dispatch map, not from
# `agent_mcp.facts` — the aggregator resolves the name against a map discovery
# rebuilt, and returns its own payload (no `code` field, unlike the module
# handler's `_err`). That is the boundary a real client crosses, so the
# assertion sits here rather than only in tests/test_result_shape.py.
@pytest.mark.parametrize("name", ("fact_neighbors", "fact_path"))
async def test_a_deleted_kg_graph_read_is_answered_by_the_aggregator(name):
    await M.list_tools()          # rebuild the map, as a live server did at discovery
    assert name not in M._dispatch, f"{name} still routes to a handler"
    result = await M.call_tool(name, {})
    assert isinstance(result, CallToolResult)
    assert result.is_error is True
    assert json.loads(result.content[0].text) == {"error": f"Unknown tool: {name}"}


# ── Schema hygiene ───────────────────────────────────────────────────────────

def test_no_toplevel_additional_properties_false(tools):
    """P2-2: nothing validates `arguments` against inputSchema today — the
    low-level server checks the params model only and unknown keys reach
    the handler (see `test_undeclared_argument_reaches_handler_and_is_ignored`).
    So a top-level `additionalProperties: false` would be a promise nothing
    keeps, and it is the one schema shape that would start rejecting the
    harness-injected keys (`_session_id`, a leaked `summary`) the day anyone
    switches validation on. Session id moved to `_meta`; this keeps the door
    shut.
    """
    offenders = [
        t.name for t in tools
        if (t.input_schema or {}).get("additionalProperties") is False
    ]
    assert offenders == []


def test_tool_names_within_openai_limit(tools):
    assert [t.name for t in tools if len(t.name) > M.TOOL_NAME_MAX] == []


def test_tool_descriptions_are_useful(tools):
    """P1-4: a description short enough to be a label can't disambiguate a
    tool from its 123 neighbours."""
    thin = {t.name: len(t.description or "") for t in tools
            if len(t.description or "") < 60}
    assert thin == {}, f"tools with thin descriptions: {thin}"


def test_tool_parameters_are_documented(tools):
    """P1-4: `Edit.old_string` with no description is the whole tool."""
    undocumented: list[str] = []
    for t in tools:
        props = (t.input_schema or {}).get("properties") or {}
        for pname, spec in props.items():
            if not isinstance(spec, dict) or not (spec.get("description") or "").strip():
                undocumented.append(f"{t.name}.{pname}")
    assert undocumented == [], f"undocumented parameters: {undocumented}"


# ── research_propose's priority promise (#4401) ──────────────────────────────

def _propose_priority_description(tools) -> str:
    """The `priority` description exactly as `tools/list` ships it, not the module's
    source text — the promise a proposing agent can act on is the serialised one."""
    propose = next(t for t in tools if t.name == "research_propose")
    return (propose.input_schema or {})["properties"]["priority"]["description"]


def test_research_propose_priority_qualifies_the_ordering_it_offers(tools):
    """#4401. The field used to read "0-100, lower is researched sooner. Default 50.",
    and `9c7ef6eb` made that false while leaving the sentence standing: a queued row
    that has waited `STARVED_AFTER_DAYS` sorts at `priority - 1000` — at most -900
    against a fresh row's floor of 0 — so the number orders only recent proposals. A
    proposer taking the old sentence at face value would raise a weight to rescue a
    fresh topic and change nothing, which is the shape of harm a schema field does:
    invisible, because the call still succeeds.

    The unconditioned claim is the defect, not the word "sooner", so this pins both
    directions and pins them structurally: the bare phrase absent, and the wait named
    IN THE SAME SENTENCE as the ordering claim. Sentence-splitting is what makes the
    second arm bite — a reword that parks the wait in a following sentence ("A lower
    number is researched sooner. Topics older than 14 days go first.") satisfies every
    substring check in this file and still ships the first sentence as a promise that
    is false half the time.

    The range and the default are asserted because `app/research_store.py` justifies
    the 1000-point credit by citing them ("`research_propose` documents 0-100 and
    `propose`'s own default is 50"); drop either from this field and that comment
    points at nothing while its own sentence still reads as settled. The constant's
    NAME must stay out of the text: this field is read by a model, which has no
    reason to know an internal identifier and no way to look it up.
    """
    from app import research_store as R

    desc = _propose_priority_description(tools)

    assert "lower is researched sooner" not in desc.lower(), (
        "the unconditioned ordering claim is back — past the wait gate the stored "
        "band decides nothing at all")
    # The shipped sentence opens "A lower number is researched sooner among…", not
    # "Lower is researched sooner among…", precisely because #4401's acceptance check is a
    # grep for that phrase: a conditioned sentence that still contains it leaves the next
    # reader an ambiguous grep — 1 hit, and they must open the file to learn whether this
    # round ever happened. The range opens the field and "Default 50." closes it, in the
    # two forms `app/research_store.py` cites when it justifies the 1000-point credit.
    assert "0-100. A lower number is researched sooner among" in desc
    assert "STARVED_AFTER_DAYS" not in desc, (
        "an internal identifier leaked into a model-facing schema field")

    sooner = [s for s in re.split(r"(?<=[.!?]) +", desc) if "sooner" in s.lower()]
    assert sooner, f"the field no longer states what its number is for: {desc!r}"
    for s in sooner:
        assert f"{R.STARVED_AFTER_DAYS} days" in s, (
            f"the ordering claim is unconditioned inside its own sentence: {s!r}")
    assert "whatever its priority" in desc, (
        "the half a proposer actually needs — that waiting outranks any weight, so "
        "no priority value rescues a fresh topic past a starved one — is gone")
    assert "0-100" in desc, (
        "the accepted range dropped: research_store's justification for the "
        "1000-point credit cites this field's range as its referent")
    assert re.search(r"[Dd]efault 50\b", desc), (
        "the default dropped, and so does the referent of the same justification")


def test_the_priority_promise_the_schema_ships_is_the_one_the_store_keeps(tools):
    """The seam #4401's text has to cross: this schema is served by the MCP
    aggregator's process, and the ordering it describes is a SQLite `ORDER BY`
    evaluated in the deep-research worker's. Nothing in the Python ties them, so the
    node reads both sides.

    Two things have to stay true for the sentence to keep meaning what it says:

    * every day-count the field quotes is the gate the store actually applies, and
      the default it quotes is the one `propose` really writes;
    * the wait really does beat the whole advertised range — a starved row's sort key
      is `priority - STARVED_PRIORITY_CREDIT`, so the credit must exceed the widest
      gap the field invites callers to use (0 to 100), or "ahead of every fresher one
      whatever its priority" would be the same kind of overclaim this round removed,
      just one magnitude down.

    This is the arm that reddens on a store-side edit: move `STARVED_AFTER_DAYS` or
    shrink `STARVED_PRIORITY_CREDIT` and the shipped description is the thing that
    fails, which is the point — the prose is now a claim with a falsifier.
    """
    import inspect

    from app import research_store as R
    from app.research_store import ResearchStore

    desc = _propose_priority_description(tools)

    quoted_days = {int(n) for n in re.findall(r"(\d+) days", desc)}
    assert quoted_days == {R.STARVED_AFTER_DAYS}, (
        f"the field quotes {sorted(quoted_days)} days; the store gates at "
        f"{R.STARVED_AFTER_DAYS}")
    advertised_default = int(re.search(r"[Dd]efault (\d+)", desc).group(1))
    real_default = inspect.signature(ResearchStore.propose).parameters["priority"].default
    assert advertised_default == real_default, (
        f"the field advertises a default of {advertised_default}, `propose` writes "
        f"{real_default}")

    lowest, highest = 0, 100          # the range the same field states
    assert R.STARVED_PRIORITY_CREDIT > highest - lowest, (
        f"a starved row sorts {R.STARVED_PRIORITY_CREDIT} below its band, but callers "
        f"are invited to use a {highest - lowest}-point range: the freshest possible "
        f"row could then stay ahead, and the schema's guarantee is false")


# ── Module contract (P2-1) ───────────────────────────────────────────────────

def test_modules_meet_the_contract():
    for mod in M.MODULES:
        M._check_module(mod)


def test_no_orphan_server_instances():
    """The SDK's decorators return the function unchanged, so a per-module
    `Server` is dead weight — and mcp 2.x removes the decorator API those
    objects use, so any survivor becomes migration cost for nothing."""
    import agent_mcp

    pkg_dir = Path(agent_mcp.__file__).parent
    offenders = []
    for path in sorted(pkg_dir.glob("*.py")):
        if path.name == "main.py":
            continue
        src = path.read_text()
        if "= Server(" in src or "@app.list_tools" in src or "@app.call_tool" in src:
            offenders.append(path.name)
    assert offenders == []


# ── Annotations + plan-mode gate ─────────────────────────────────────────────

def test_every_tool_is_annotated(tools):
    assert [t.name for t in tools if t.annotations is None] == []



def _unverifiable_names():
    """Tool names we cannot check right now because their module is degraded.

    The Thunderbird bridge is a gitignored build artifact, so `thunderbird`
    exports zero tools in any worktree — and the self-modification gate runs
    this suite inside one. Rather than silently ignoring those names, say
    explicitly that they are unverifiable in this environment: a stale entry
    for a module that IS loaded still fails.
    """
    degraded = {n for n, st in M._discovery_status.items() if not st.get("ok") or not st.get("tools")}
    if not degraded:
        return set()
    return {n for n in A.READ_ONLY | A.DESTRUCTIVE | A.IDEMPOTENT | A.PLAN_MODE_ALWAYS_ALLOWED
            if n.split("_")[0] in {"email", "calendar", "contacts", "tasks"}
            and "thunderbird" in degraded}


def test_annotation_tables_have_no_stale_entries(names):
    exempt = _unverifiable_names()
    for label, table in (("READ_ONLY", A.READ_ONLY),
                         ("DESTRUCTIVE", A.DESTRUCTIVE),
                         ("IDEMPOTENT", A.IDEMPOTENT),
                         ("PLAN_MODE_ALWAYS_ALLOWED", A.PLAN_MODE_ALWAYS_ALLOWED),
                         ("TIMEOUT_SECONDS", frozenset(A.TIMEOUT_SECONDS))):
        stale = sorted(table - names - {"ToolSearch"} - exempt)  # ToolSearch is harness-side
        assert stale == [], f"{label} names tools that no longer exist: {stale}"


def test_declared_timeouts_reach_the_wire_in_meta(tools):
    """P12: a TIMEOUT_SECONDS entry is served as `_meta["lloyd/timeoutSeconds"]`
    on the tool, where the harness pool reads it — not on ToolAnnotations,
    whose model drops unknown keys."""
    by_name = {t.name: t for t in tools}
    for name, seconds in A.TIMEOUT_SECONDS.items():
        if name not in by_name:
            continue  # its module is degraded here (see _unverifiable_names)
        wire = by_name[name].model_dump(by_alias=True, exclude_none=True)
        assert wire.get("_meta", {}).get(A.META_TIMEOUT_SECONDS) == seconds, name
        assert A.META_TIMEOUT_SECONDS not in wire.get("annotations", {})


def test_destructive_tools_are_not_read_only():
    assert A.DESTRUCTIVE & A.READ_ONLY == frozenset()


def test_plan_mode_blocks_actuators_and_spares_controls(names):
    blocked = set(A.plan_mode_blocked_tools(names))
    for actuator in ("Bash", "Write", "Edit", "Task", "email_send", "vault_write",
                     "fact_add", "discord_send", "browser_click", "memory_add",
                     "autonomy_write_task", "http_request", "research_propose",
                     "research_complete"):
        if actuator not in names:
            continue  # its module is degraded here (see _unverifiable_names)
        assert actuator in blocked, f"{actuator} should be blocked in plan mode"
    for control in ("ExitPlanMode", "EnterPlanMode", "TodoWrite", "Read", "Grep",
                    "vault_search", "fact_get", "skills_search", "mc_navigate",
                    "research_list", "research_stats", "research_next"):
        assert control not in blocked, f"{control} must stay usable in plan mode"


def test_plan_mode_gate_falls_back_before_discovery(monkeypatch):
    import app.mcp_discovery as D

    monkeypatch.setattr(D, "_TOOL_UNIVERSE", set())
    assert set(D._plan_mode_blocked()) == set(D.PLAN_MODE_BLOCKED_TOOLS)


def test_plan_mode_gate_uses_annotations_after_discovery(monkeypatch, names):
    import app.mcp_discovery as D

    monkeypatch.setattr(D, "_TOOL_UNIVERSE", set(names))
    blocked = set(D._get_disallowed_tools(plan_mode=True))
    assert "vault_write" in blocked
    if "email_send" in names:   # thunderbird is absent in a worktree
        assert "email_send" in blocked
    assert "ExitPlanMode" not in blocked


# ── SDK version compatibility ────────────────────────────────────────────────

def test_field_accessors_handle_both_sdk_naming_conventions():
    """mcp 2.x renames model fields to snake_case in Python.

    Construction stays compatible (the models set `populate_by_name`), but
    attribute reads do not — and `getattr(result, "isError", False)`
    returns False rather than raising on a 2.x result, which would
    silently mark every failed tool call a success. These accessors are
    what stands between that rename and a repeat of P1-2.
    """
    from app.harness.mcp_pool import _input_schema, _is_error

    class V2Result:            # snake_case, as mcp 2.x exposes it
        is_error = True

    class V1Result:            # camelCase, as mcp 1.x exposes it
        isError = True

    class NoFlag:
        pass

    assert _is_error(V2Result()) is True
    assert _is_error(V1Result()) is True
    assert _is_error(NoFlag()) is False

    class V2Tool:
        input_schema = {"type": "object", "properties": {"a": {}}}

    class V1Tool:
        inputSchema = {"type": "object", "properties": {"b": {}}}

    assert _input_schema(V2Tool())["properties"] == {"a": {}}
    assert _input_schema(V1Tool())["properties"] == {"b": {}}
    assert _input_schema(NoFlag()) == {"type": "object", "properties": {}}


def test_mcp_is_pinned_to_2x():
    """agent_mcp/main.py passes handlers as Server(...) constructor
    arguments and reads model fields by their snake_case names; neither
    works on mcp 1.x, so the floor is a hard requirement, not a
    preference."""
    req = (ROOT / "requirements.txt").read_text()
    assert "mcp>=2.1.0,<3" in req


def test_negotiates_the_stateless_protocol():
    """The point of the 2.x move is the 2026-07-28 stateless core."""
    from mcp_types.version import LATEST_PROTOCOL_VERSION, MODERN_PROTOCOL_VERSIONS

    assert "2026-07-28" in MODERN_PROTOCOL_VERSIONS
    assert LATEST_PROTOCOL_VERSION == "2026-07-28"


def test_aggregator_serves_streamable_http_not_sse():
    """The legacy HTTP+SSE transport is deprecated upstream; the
    aggregator must not still be mounting it."""
    paths = {getattr(r, "path", None) for r in M.starlette_app.routes}
    assert "/mcp" in paths
    assert "/health" in paths
    assert "/sse" not in paths and "/messages/" not in paths


# ── Server config resolution ─────────────────────────────────────────────────

def test_configured_transport_survives_into_the_pool_config():
    """`_get_mcp_servers` must not drop the transport it was given.

    Its transport whitelist used to be a hardcoded ("sse", "http"), and
    anything else fell through to the stdio branch. When lloyd-mcp moved to
    `type: streamable-http` that produced `{"command": "python", "args":
    []}` — a config that spawns a bare Python REPL and hangs `pool.open()`
    forever. Nothing caught it: the aggregator was healthy, `/health`
    returned 200, and only an actual agent turn would have failed.
    """
    from app.mcp_discovery import _get_mcp_servers

    servers = _get_mcp_servers()
    assert servers, "no MCP servers resolved from config"
    for name, cfg in servers.items():
        assert "type" in cfg, f"{name} lost its transport type"
        if cfg["type"] in ("http", "streamable-http", "streamable_http", "sse"):
            assert cfg.get("url"), f"{name} is an HTTP transport with no url"
        else:
            assert cfg.get("command"), f"{name} is stdio with no command"


def test_unknown_transport_type_raises():
    import app.mcp_discovery as D

    original = D.CONFIG.get("mcp_servers")
    D.CONFIG["mcp_servers"] = {"bogus": {"type": "carrier-pigeon", "url": "x"}}
    try:
        with pytest.raises(ValueError, match="unknown transport type"):
            D._get_mcp_servers()
    finally:
        D.CONFIG["mcp_servers"] = original


def test_http_transport_without_url_raises():
    import app.mcp_discovery as D

    original = D.CONFIG.get("mcp_servers")
    D.CONFIG["mcp_servers"] = {"bogus": {"type": "streamable-http"}}
    try:
        with pytest.raises(ValueError, match="no url"):
            D._get_mcp_servers()
    finally:
        D.CONFIG["mcp_servers"] = original


def test_every_transport_dispatcher_handles_every_transport():
    """Every place that branches on a transport must know all of them.

    Three separate functions dispatch on `cfg["type"]`, and each one that
    grew its own literal list has broken in turn: `_get_mcp_servers`
    emitted a stdio config for `streamable-http` and hung the pool, and
    `_discover_mcp_tools` did the same thing one function later and left
    the Tools page stuck on "Discovering tools..." forever. They share
    HTTP_TRANSPORTS/STDIO_TRANSPORTS now; this keeps them sharing it.
    """
    import inspect

    from app.harness import mcp_pool
    from app import mcp_discovery
    from app.mcp_discovery import HTTP_TRANSPORTS, STDIO_TRANSPORTS

    dispatchers = {
        "MCPPool._open_session": inspect.getsource(mcp_pool.MCPPool._open_session),
        "_get_mcp_servers": inspect.getsource(mcp_discovery._get_mcp_servers),
        "_discover_mcp_tools": inspect.getsource(mcp_discovery._discover_mcp_tools),
    }
    for name, src in dispatchers.items():
        uses_shared_list = "HTTP_TRANSPORTS" in src
        for transport in HTTP_TRANSPORTS + STDIO_TRANSPORTS:
            assert uses_shared_list or f'"{transport}"' in src, (
                f"{name} does not handle transport {transport!r} — it should "
                f"branch on HTTP_TRANSPORTS/STDIO_TRANSPORTS, not its own list"
            )


async def test_discovery_resolves_the_configured_transport():
    """`_discover_mcp_tools` must work against the transport config
    actually names — this is what the Tools page calls."""
    from app.mcp_discovery import _discover_mcp_tools, _get_mcp_servers

    for name, cfg in _get_mcp_servers().items():
        found, err = await _discover_mcp_tools(name, cfg)
        assert err is None, f"{name} ({cfg.get('type')}): {err}"
        assert len(_internal(found)) >= MIN_INTERNAL_TOOLS, \
            f"{name} returned only {len(_internal(found))} internal tools"


def test_no_inline_mcp_server_config_anywhere_in_the_repo():
    """Nobody may write an MCP server-config dict inline.

    This is the bug that keeps recurring. `DEFAULT_LLOYD_MCP_URL` moved
    from /sse to /mcp and the `"type": "sse"` literals beside it did not,
    so an SSE client GET'd the Streamable HTTP endpoint and hung. It was
    five callsites, in five different directories, found three separate
    times — because each grep was scoped to wherever the last one was
    found. This walks the whole tree instead.

    Use `DEFAULT_LLOYD_MCP_SERVERS` (or `_get_mcp_servers()`), never a
    literal.
    """
    import re

    pattern = re.compile(r'\{\s*["\']type["\']\s*:\s*["\'](?:sse|http|streamable[-_]http)["\']')
    skip_dirs = {".git", ".venvs", "node_modules", "__pycache__", "_pipeline",
                 "web", "logs", "sessions", "agent-services"}
    # The modules that legitimately define or validate the transports.
    allowed = {"app/harness/mcp_pool.py", "app/mcp_discovery.py",
               "tests/test_mcp_layer.py", "tests/test_mcp_transport.py"}

    offenders = []
    for path in ROOT.rglob("*.py"):
        rel = path.relative_to(ROOT).as_posix()
        if any(part in skip_dirs for part in path.relative_to(ROOT).parts):
            continue
        if rel in allowed:
            continue
        for i, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            if pattern.search(line):
                offenders.append(f"{rel}:{i}")
    assert offenders == [], (
        "inline MCP server config found — use DEFAULT_LLOYD_MCP_SERVERS: "
        + ", ".join(offenders)
    )


# ── The grant gate meets the tool surface (#724) ─────────────────────────────
# `autonomy_write_task` rewrites the fields the scheduler reads to decide
# whether and when a task runs. The gate lives in the harness hook; the write
# lives here, in the server process. Clause 2 of #724 is that the interactive
# half of that seam is untouched: chat and owner-Discord turns upsert those
# fields exactly as they did before the tier promotion. Pinned across the seam —
# hook decision, then the real handler's bytes on disk.

def _seam_hook(tmp_path, scope):
    """A hook registry carrying the same gate the live dispatch paths install,
    over a grant store in `tmp_path` (the real one is the fleet's)."""
    from app.harness import HookRegistry
    from app.harness import policy

    store = policy.GrantStore(tmp_path / "seam-grants.db")
    store.ensure_schema()
    hooks = HookRegistry()
    # store= explicitly: omitted, the hook installs the FLEET's real store, and
    # a test that denies nothing because a live grant happens to exist is the
    # false green this suite exists to catch.
    policy.install_policy_hook(hooks, store=store, scope=scope)
    return hooks, store


def _seam_decision(hooks, args: dict) -> dict:
    """The hook's answer, in the shape the SDK sees."""
    out = asyncio.run(hooks.fire_pre_tool_use(
        session_id="", tool_name="autonomy_write_task", tool_input=args)) or {}
    spec = out.get("hookSpecificOutput") or {}
    # An absent decision means the hook let it through: `install_policy_hook`
    # denies by returning a `deny` decision and passes by returning nothing but
    # `continue_`, the same shape `tests/unit/test_grant_policy._denied` relies on.
    return {"decision": spec.get("permissionDecision") or "allow",
            "reason": spec.get("permissionDecisionReason") or ""}


def _seam_dispatch(name: str, args: dict) -> dict:
    """Call the tool the way the aggregator does, so an error shape is the
    server's and not a test's."""
    import json

    import agent_mcp.autonomy as AZ

    return json.loads(AZ._handle_write(args))


def test_interactive_scope_still_upserts_the_gated_fields(tmp_path, monkeypatch):
    """Chat and owner-Discord are behaviourally unchanged: every field #724
    gates is written, and written to the file the scheduler reads."""
    import agent_mcp.autonomy as AZ

    d = tmp_path / "autonomy"
    d.mkdir()
    (d / "68-morning-brief-triage.md").write_text(
        "---\nid: 68\nname: Morning Brief\nstatus: draft\n"
        "depends_on: 39\nfrequency: daily\n---\n\nbody\n", encoding="utf-8")
    monkeypatch.setattr(AZ, "AUTONOMY_DIR", d)

    hooks, _store = _seam_hook(tmp_path, "interactive")
    dec = _seam_decision(hooks, {"id": 68, "status": "up_next", "depends_on": None,
                                 "frequency": "weekdays", "auto_advance": False,
                                 "skill_name": "morning-brief-triage"})
    assert dec["decision"] == "allow", dec

    out = _seam_dispatch("autonomy_write_task", {
        "id": 68, "status": "up_next", "frequency": "weekdays",
        "auto_advance": False, "skill_name": "morning-brief-triage"})
    assert "error" not in out, out
    text = (d / "68-morning-brief-triage.md").read_text()
    assert "status: up_next" in text
    assert "frequency: weekdays" in text
    assert "auto_advance: false" in text
    assert "skill_name: morning-brief-triage" in text


def test_unattended_scope_is_denied_before_the_handler_runs(tmp_path, monkeypatch):
    """The other side of the same seam, in the same file: under a
    `scheduled-task`-shaped scope with nothing declared, the hook denies and the
    task file is byte-for-byte what it was. The denial is the harness stopping
    the call — the server never sees it, which is why no handler-side check is
    needed and why the same code path serves every worker source."""
    import agent_mcp.autonomy as AZ

    d = tmp_path / "autonomy"
    d.mkdir()
    original = ("---\nid: 68\nname: Morning Brief\nstatus: draft\n"
                "frequency: daily\n---\n\nbody\n")
    (d / "68-morning-brief-triage.md").write_text(original, encoding="utf-8")
    monkeypatch.setattr(AZ, "AUTONOMY_DIR", d)

    hooks, _store = _seam_hook(tmp_path, "worker:scheduled-task")
    dec = _seam_decision(hooks, {"id": 68, "status": "up_next"})
    assert dec["decision"] == "deny", dec
    assert "worker:scheduled-task" in dec["reason"], dec
    assert "autonomy_write_task" in dec["reason"], dec
    assert "target #68" in dec["reason"], dec
    assert "status" in dec["reason"], dec
    assert (d / "68-morning-brief-triage.md").read_text() == original


def test_a_declared_grant_reopens_the_seam(tmp_path, monkeypatch):
    """The nightly route: the human wrote the authority into the task's
    frontmatter, the dispatcher materialised it, and the same call that was
    denied a moment ago now passes. Without this the fix is a stop sign, not a
    gate, and the #40 -> #68/#85 re-arm breaks on the first nightly.

    What this does NOT prove, and the nodes after it exist to prove: that
    `run_task` reaches that sync call. The row here is synced by the test, with
    the task dict handed in explicitly, so the dispatcher's own reading of
    `grants` from the file — clause 3's parser output — is still unexercised,
    and a sync that ran after the hook was installed, or not at all, would leave
    this green. An ungranted `autonomy_write_task` was tier 1 before #724, so no
    test on this path ever needed to get a run that far.

    It is also the reason `sync_task_grants` runs BEFORE the `GrantError` guard:
    a malformed block must not leave the rows its last good self minted live in
    the store while its file now says something else. That ordering is load-
    bearing and a refactor that "tidies" the two blocks together silently
    un-fixes #534's read-back half."""
    import datetime as dt

    import agent_mcp.autonomy as AZ
    from app.harness import policy

    d = tmp_path / "autonomy"
    d.mkdir()
    (d / "40-nightly-reflection-config.md").write_text(
        "---\nid: 40\nname: Nightly Reflection Config\nstatus: up_next\n"
        "grants:\n- tool: autonomy_write_task\n"
        "  expires_at: '2099-01-01T00:00:00Z'\n  issued_by: alan\n---\n\nbody\n",
        encoding="utf-8")
    (d / "68-morning-brief-triage.md").write_text(
        "---\nid: 68\nname: Morning Brief\nstatus: draft\n---\n\nbody\n",
        encoding="utf-8")
    monkeypatch.setattr(AZ, "AUTONOMY_DIR", d)

    hooks, store = _seam_hook(tmp_path, "autonomy-task:40")
    policy.sync_task_grants(
        store, task_id=40, scope="autonomy-task:40",
        grants=[{"tool": "autonomy_write_task",
                 "expires_at": "2099-01-01T00:00:00Z", "issued_by": "alan"}],
        now=dt.datetime.now(dt.timezone.utc))

    dec = _seam_decision(hooks, {"id": 68, "status": "up_next"})
    assert dec["decision"] == "allow", dec
    out = _seam_dispatch("autonomy_write_task", {"id": 68, "status": "up_next"})
    assert "error" not in out, out
    assert "status: up_next" in (d / "68-morning-brief-triage.md").read_text()


# ── #724: the dispatcher half — run_task arms the turn it built ──────────────
#
# The node above this seam calls `sync_task_grants` with a grant list the test
# wrote out by hand, and `tests/unit/test_grant_policy.py::
# test_the_shipped_task_declares_no_rearm_grant_and_the_write_stays_denied` reads
# the shipped #40 file and pins that it declares no block at all since #2093.
# The first is a mock AT the seam clause 4 names — "sync_task_grants materialises
# it at dispatch"; the second is the same seam read in reverse, over the file the
# scheduler actually ships. Neither touches the dispatcher: `run_task` takes the block
# out of `_parse_task_file`'s output (`app/autonomy.py:1860` and `:1868`), syncs it
# into `default_store()`, and installs the hook three statements later
# (`:1881-1882`). A `grants` key lost between the parse and the sync, or an
# install that ran before the sync, left both green while the task whose only
# authority is its frontmatter was denied on its first nightly. The nodes below
# run the real `autonomy.run_task` and assert on the store rows it leaves.

_GRANT_BLOCK = (
    "---\n"
    "id: 40\n"
    "name: Nightly Reflection Config\n"
    "status: up_next\n"
    "frequency: daily\n"
    "skill_name: nightly-reflection-config\n"
    "grants:\n"
    "- tool: autonomy_write_task\n"
    "  expires_at: '2099-01-01T00:00:00Z'\n"
    "  issued_by: alan\n"
    "  note: nightly re-arm of #68 and #85\n"
    "---\n"
    "\n# Nightly Reflection Config\n"
)

_TASK_ONLY = _GRANT_BLOCK.replace(
    "grants:\n"
    "- tool: autonomy_write_task\n"
    "  expires_at: '2099-01-01T00:00:00Z'\n"
    "  issued_by: alan\n"
    "  note: nightly re-arm of #68 and #85\n", "")


def _grant_dispatch_env(monkeypatch, tmp_path, frontmatter: str):
    """Run the real `autonomy.run_task` over a task file, with only the engines
    replaced: the model, the brain, the prompt builder, the run-record writer and
    the grant DB path. Everything between the parse and the hook install is the
    production code, which is the point — the row a run leaves in the store is
    what the next nightly will be judged against, so it is what gets asserted.

    `LLOYD_GRANT_DB` is what makes the registry the turn is handed and the store
    the test reads one pair of objects: `install_policy_hook` is called with no
    store, so the hook resolves `default_store()` itself, and that resolver reads
    this variable. The cache is the resolver's own, so it is cleared the way a
    cold dispatcher process would find it."""
    from app import autonomy as AUT

    from app.harness import policy

    db = tmp_path / "grants.db"
    monkeypatch.setenv("LLOYD_GRANT_DB", str(db))
    policy._STORE_CACHE.clear()
    # A dispatcher that got this far is a booted one, and boot owns the schema
    # (`GrantStore.__init__` does not create it). Without this the run dies on
    # `no such table: authority_grants` and the node measures the fixture.
    store = policy.GrantStore(db)
    store.ensure_schema()

    # The file is real and the reader is real: `run_task` reaches `grants`
    # through `_parse_task_file`, so a block the parser cannot return — the exact
    # failure clause 3 exists for — fails this node rather than being hand-
    # patched around. The frontmatter carries the timeout and retry fields the
    # failure path reads, so nothing else has to be stubbed.
    task_file = tmp_path / "40-nightly-reflection-config.md"
    task_file.write_text(frontmatter, encoding="utf-8")

    monkeypatch.setattr(AUT, "AUTONOMY_RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(AUT, "AUTONOMY_DIR", tmp_path)
    monkeypatch.setattr(AUT, "_load_skill_content", lambda s: "SKILL BODY")
    monkeypatch.setattr(AUT, "_get_model_env", lambda m: {})
    monkeypatch.setattr(AUT, "_task_inner_voice", lambda t: False)
    monkeypatch.setattr(AUT, "_update_task_field", lambda *a, **k: None)
    monkeypatch.setattr(AUT, "_append_activity_log", lambda *a, **k: None)
    monkeypatch.setattr(AUT, "_write_run_record", lambda *a, **k: tmp_path / "r.md")
    monkeypatch.setattr("app.sessions_io.SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr("app.run_recorder.recording_enabled", lambda: False)
    monkeypatch.setattr("app.prompt_builder.build_system_prompt", lambda **_kw: "SYS")

    captured: dict = {}

    async def _run_query(messages, options):
        # `options` here is the real `RunOptions` `run_task` built — the object
        # clause 4 names, not a stand-in for it — so the hook this node reads is
        # the registry the model's own loop would consult.
        captured["options"] = options
        captured["hooks"] = options.hooks
        # The two events `run_task` actually reads: it concatenates `text` over
        # `text_delta` into the response, and keeps the last `assistant_message`
        # as the run's terminal block. A stream with only the second is an empty
        # run, and `run_task` correctly says so — which is not what this node is
        # asserting about.
        block = "re-armed #68 and #85\n"
        yield {"type": "text_delta", "text": block}
        yield {"type": "assistant_message", "text": block}

    import app.harness as harness_mod
    monkeypatch.setattr(harness_mod, "run_query", _run_query)
    return captured, store


def test_run_task_materialises_the_declared_grant_before_arming_the_hook(
        tmp_path, monkeypatch):
    """Clause 4, at the seam it names: the block on the task file becomes a row
    in the dispatch store, and the hook that judges the task's next call is
    installed holding the scope that row is addressed to."""
    import asyncio

    from app import autonomy as AUT

    captured, store = _grant_dispatch_env(monkeypatch, tmp_path, _GRANT_BLOCK)
    out = asyncio.run(AUT.run_task(40))

    assert out.get("success") is True, out
    rows = store.live(scope="autonomy-task:40")
    assert [r["tool_pattern"] for r in rows] == ["autonomy_write_task"], rows
    assert rows[0]["minted_by"] == "frontmatter:40", (
        "the row exists but not from this file, so the audit trail does not lead "
        "back to the human who wrote the block")

    # The hook is armed, and armed against the same scope the row carries. An
    # install that never ran, or a scope spelled differently from the sync's,
    # would leave the row unread by the gate and the task denied.
    #
    # The denial side is checked FIRST, on the same registry, because an empty
    # registry answers every call with `{}` and an `!= "deny"` assertion would
    # then pass on a turn that had no gate at all. Same call, same registry,
    # revocation the only difference: the row is what moves the answer.
    hooks = captured["hooks"]
    assert hooks is not None, "the turn was dispatched with no gate at all"

    def _fire() -> dict:
        return asyncio.run(hooks.fire_pre_tool_use(
            session_id="s", tool_name="mcp__lloyd-mcp__autonomy_write_task",
            tool_input={"id": 68, "status": "up_next"}, tool_use_id="t1"))

    granted = _fire()
    assert granted.get("hookSpecificOutput", {}).get(
        "permissionDecision") != "deny", (
        "the dispatcher minted the grant and then asked a gate that could not "
        "see it: %r" % (granted,))

    store.revoke(rows[0]["id"])
    revoked = _fire()
    decision = revoked.get("hookSpecificOutput", {}).get("permissionDecision")
    assert decision == "deny", (
        "an empty registry answers the same way as an armed one that let the "
        "call through; the allow above measured nothing: %r" % (revoked,))
    assert "autonomy-task:40" in revoked.get(
        "hookSpecificOutput", {}).get("permissionDecisionReason", ""), (
        "denied, but not by the scope whose frontmatter is the authority")


def test_a_second_run_task_does_not_resurrect_a_revoked_grant(tmp_path,
                                                             monkeypatch):
    """#1949, at the seam that actually revives it: the next dispatch of the
    task whose own file declares the grant.

    The unit-level cases in `tests/unit/test_grant_policy.py` call
    `sync_task_grants` directly. The revival this one pins needs the dispatcher,
    because that is what calls the sync on every run (`app/autonomy.py:4107`
    inside `run_task`) with the file's unchanged `grants:` block and
    `default_store()`. So the node runs the real `run_task`, revokes the row it
    left, and runs it again — the scheduler's re-fire, a manual
    `autonomy_run_task`, or simply the first run after a service restart, all of
    which are this same call.

    Before the fix the second dispatch wrote a second row on the file's own
    2099 expiry and the armed hook let the call through again, so a human's
    `grant_revoke` held until the next run and no longer.
    """
    import asyncio

    from app import autonomy as AUT

    captured, store = _grant_dispatch_env(monkeypatch, tmp_path, _GRANT_BLOCK)
    assert asyncio.run(AUT.run_task(40)).get("success") is True
    rows = store.live(scope="autonomy-task:40")
    assert [r["tool_pattern"] for r in rows] == ["autonomy_write_task"], rows
    assert store.revoke(rows[0]["id"]) is True
    assert store.live(scope="autonomy-task:40") == []

    assert asyncio.run(AUT.run_task(40)).get("success") is True

    still = store.candidates(scope="autonomy-task:40",
                             tool="autonomy_write_task")
    assert len(still) == 1, (
        "the second dispatch re-materialised the withdrawn authority from the "
        f"task's own file; rows now: {[(r['id'], r['expires_at'], r['revoked_at']) for r in still]}")
    assert still[0]["id"] == rows[0]["id"] and still[0]["revoked_at"], still

    hooks = captured["hooks"]
    denied = asyncio.run(hooks.fire_pre_tool_use(
        session_id="s", tool_name="mcp__lloyd-mcp__autonomy_write_task",
        tool_input={"id": 68, "status": "up_next"}, tool_use_id="t2"))
    out = denied.get("hookSpecificOutput", {})
    assert out.get("permissionDecision") == "deny", (
        f"the task ran with the authority it lost: {denied}")
    assert "revoked" in out.get("permissionDecisionReason", ""), out


def test_run_task_refuses_to_dispatch_a_task_whose_grants_block_is_malformed(
        tmp_path, monkeypatch):
    """The fail-closed half, and it needs its own node because `run_task` has two
    exits that both mean 'did not run'.

    A corrupt block must cost the run before the turn starts, and must leave no
    row — a task whose YAML is broken must not be able to widen its own authority
    by editing bytes. The store is empty either way, so the store cannot tell
    this from the case where the file declares nothing; only the refusal names
    which happened."""
    import asyncio

    from app import autonomy as AUT

    broken = _GRANT_BLOCK.replace("expires_at: '2099-01-01T00:00:00Z'",
                                  "expires_at: not-a-date")
    captured, store = _grant_dispatch_env(monkeypatch, tmp_path, broken)
    out = asyncio.run(AUT.run_task(40))

    assert out.get("success") is not True, out
    assert "grants" in str(out.get("error", "")).lower(), out
    assert store.live() == [], "a block nobody could read still put a grant on the books"
    assert "hooks" not in captured, (
        "the turn was dispatched anyway: the refusal is decoration and the task "
        "runs with whatever the accidental scope resolves to")


def test_a_task_file_with_no_grants_block_still_dispatches_and_stays_denied(
        tmp_path, monkeypatch):
    """#2093, at the dispatcher seam: a file that declares NO authority.

    The two nodes above this one hand `run_task` a file carrying a `grants:`
    block, and the malformed one proves a broken block costs the run before the
    turn starts. Nothing pinned the third case, which is the only case the fleet
    ships since #2093 deleted #40's block: `_grant_block_errors` returns no
    errors for a file with no `grants` key at all, so an absent block is
    runnable, and `run_task` calls `sync_task_grants` only when the validated
    spec list is non-empty. Two halves, both on the real dispatcher:

      * the task still runs. A dropped authority must never cost the nightly its
        own dispatch — a task that stays stopped because it is safer is a silent
        hole in the nightly chain, and it would hide every other failure;
      * the schedule write is still denied, naming target #68. That is what makes
        the removal a real loss of authority rather than an edit to bytes nothing
        reads: the row the block used to mint is gone, so the gate denies.

    `_TASK_ONLY` is `_GRANT_BLOCK` with the block cut out, so the only difference
    between this node and
    `test_run_task_materialises_the_declared_grant_before_arming_the_hook` is the
    lines #2093 deleted — which is what makes the deny below a measurement of
    the absence and not of the fixture. The gate is authority-absent here, not
    tool-wide: the sibling node re-opens the byte-identical call with a row."""
    import asyncio

    from app import autonomy as AUT

    captured, store = _grant_dispatch_env(monkeypatch, tmp_path, _TASK_ONLY)
    out = asyncio.run(AUT.run_task(40))

    assert out.get("success") is True, (
        f"a task that declares no authority was refused its own run: {out}")
    assert store.live(scope="autonomy-task:40") == [], (
        "the dispatcher minted an authority the file does not declare: "
        f"{store.live(scope='autonomy-task:40')}")

    hooks = captured["hooks"]
    assert hooks is not None, "the turn was dispatched with no gate at all"
    denied = asyncio.run(hooks.fire_pre_tool_use(
        session_id="s", tool_name="mcp__lloyd-mcp__autonomy_write_task",
        tool_input={"id": 68, "status": "up_next"}, tool_use_id="t1"))
    spec = denied.get("hookSpecificOutput", {})
    assert spec.get("permissionDecision") == "deny", (
        f"the nightly kept the re-arm #2093 removed: {denied}")
    assert "autonomy-task:40" in spec.get("permissionDecisionReason", ""), denied
    assert "target #68" in spec.get("permissionDecisionReason", ""), denied


# ── Catalog size (2026-09-23) ────────────────────────────────────────────────
#
# `harness.tool_search` is off by decision (#456), so every chat and
# session-backed worker turn is handed every schema, and nothing measured what
# that cost: #639 found the only token test guarded the disabled gist path.
# At 156 tools the advertised JSON was ~35.2k real tokens a request. These pin
# the tree's own part of it (the Thunderbird bridge is gitignored, so its ~40
# tools are measured separately in test_thunderbird_discovery_cache).

# The twelve tools retired as duplicates or subsumed on 2026-09-23, plus the two
# KG graph reads deleted on 2026-09-24 (#1077) — advertised for their whole
# life, never called, while `fact_add` wrote the same store constantly. Two
# different reasons, one table: what the test below refuses is the same in both
# cases, a name on the advertised surface or in an annotation table. A name
# coming back is a decision, not drift, so it has to be taken out of here.
#
# The annotation half is what the deletion had to reach: `READ_ONLY`
# (agent_mcp/annotations.py) is the table the plan-mode blocked set is derived
# from at discovery, so an entry left behind after the tool goes is a claim
# about a tool nothing serves.
RETIRED_TOOLS = frozenset({
    "fact_check", "fact_profile",
    "remember", "recall", "forget", "improve",
    "browser_type",
    "autoresearch_round", "autoresearch_promote", "autoresearch_bench_add",
    "autoresearch_bench_list", "autoresearch_ledger_query",
    "fact_path", "fact_neighbors",
})

# chars/4 via `app.compaction.estimate_tokens`, over the OpenAI-shaped JSON the
# harness actually sends. Measured 20,524 at the 2026-09-23 trim (104 tools);
# the primary's own tokenizer read 20,582, so the estimate is within 1% on this
# JSON. The ceiling is ~10% over, so growth past it is a conscious raise with a
# reason, not a slow creep.
#
# It went red on main on 2026-09-26 at 22,516 — sixteen tokens over. The ceiling
# stays, because the sibling guard on the same surface states the rule for raising
# it (`tests/test_tool_schema_budget.py`: "Raise it on purpose, with the new figure,
# when a tool surface is deliberately grown; do not raise it to make a red run go
# green"), and this growth was nobody's decision: 20,524 measured at `ed78a3a9`
# (2026-09-23) to 22,516, +1,992 in three days, `git diff --numstat ed78a3a9..HEAD
# -- agent_mcp/` net +4,113 lines over 38 files — ordinary landings, no offender to
# point at. So the catalog came down instead of the ceiling going up: 83 estimated
# tokens removed from `SetGoal`'s description, which restated its own `text`
# parameter (the schema already says "Max 4000 chars") and its own result string
# ("Inner voice enabled for this session ... Call ClearGoal to abandon"). Nothing
# an agent needed went away; measured now 22,433 over 104 tools.
#
# The remaining room is 71 estimated tokens — 0.3%, now over 105 tools. That is the
# point: the next landing that grows any description trips this line, and by then the
# question is not which sentence to cut but whether ~22.4k tokens of schemas on every
# chat and session-backed worker turn is the budget while `harness.tool_search` is off
# by decision (#456). Re-arm it, cap per-tool descriptions, or raise this number with a
# stated budget — all three are human calls, recorded on item #1555.
#
# #1571 took the third route's cheap case rather than make that call, to advertise
# `Scratchpad`: the tool costs 168 estimated tokens against the 67 of room #1555 left,
# so 172 came back out of eight other tools' descriptions — prose restating a
# sentence already in the same description, a parameter's own schema description, or
# a routing pointer the first line already carried (`mc_close_modal`,
# `ide_open_file`, `desktop_capture`, `TodoWrite`, `Write`, `browser_evaluate`,
# `http_search`, `http_request`). 22,261 over 104 tools without the module, 22,429
# over 105 with it. No tool was un-listed to pay for it and no input_schema changed:
# `test_no_module_tool_is_left_off_the_wire` is the node that holds that floor.
#
# 2026-11-10, the same route again for `session_read` (~130 estimated tokens): a
# recall hit is a session id and three snippets, and nothing could open the rest.
# Paid for by prose that restated a parameter's own schema or the description's own
# first line — `vault_read`/`vault_write` repeating the `path` rules, `vault_search`
# repeating "then vault_read", `chat_get_session` saying "metadata" three times,
# `session_recall` and `chat_list_sessions` re-listing their pointers. 22,473 over
# 106 tools. No tool un-listed, no input_schema property removed. The same day
# `fact_relationships` gained `limit` and `vault_search` its pipeline note (22,577);
# paid back from the fact tools' own prose (a routing line `vault_recall` already
# carries, a parameter restating the response) to 22,492, every trigger clause kept.
#
# 2026-11-17, `browser_upload_files` (#4236, ~210 estimated tokens after its own
# description was cut from 907 chars to ~330): paid for the same way, by prose that
# restated a schema or a sibling — `mc_navigate.focus_id` re-listing the per-tab ids
# its description gives, Grep's description re-listing its own flags,
# `autonomy_write_task` spelling out the `id` upsert, `browser_wait` re-listing its
# enum, `browser_evaluate.frame_index` repeating the description's frame note,
# `browser_snapshot` pointing at evaluate's frame_index (evaluate says it), and
# `browser_click`'s example. 22,489 over 107 tools; every trigger clause kept.
#
# 2026-11-23, #4401: `research_propose`'s `priority` gained its wait condition (+134
# chars — the field's old one-liner had been falsified by the starvation gate in
# `app/research_store.py`, and an unconditioned "lower is sooner" is an instruction to
# do the one thing that no longer works). Paid for inside the same module, not by the
# ceiling: `research_stats`' description enumerated the response's own payload — counts
# per state, settles today, queue depth and age, last note — all of which a caller reads
# out of the reply, while the clause that decides whether to call ("Start here before
# proposing or reporting on research") stayed. 22,491 over 107 tools.
#
# 2026-11-26, #4453: `vault_write` gained `mode` (`append`). Paid for by its own
# `content` description, which restated the tool description's first line ("replaces
# the file wholesale — read it first if you mean to amend"). 22,494 over 107 tools.
#
# 2026-11-26, #4583: `automod_vault_land` says it can outlast the call timeout and that
# calling again reports the land in flight. Paid for by its own validation parenthetical
# (now one clause), the revert mechanics and "like automod_start". 22,495 over 107 tools.
#
# 2026-12-07, #4973: `Edit` gained the optional `edits` array (82 tokens: the array,
# its three entry keys and two short sentences — the entry keys advertise no prose and
# the description states only order and all-or-nothing). NOT paid from Edit's own
# description, deliberately: what would have to be deleted to cover 82 tokens is the
# stale-file rationale and the byte-match guidance, which are the words that keep a
# model from making the two mistakes `_read_records` and the multi-match check exist to
# refuse. This box also prices a schema token cheaply and a turn expensively: the
# #4924 ledger's own decision variable puts the `tools` component at
# `cache_adjusted_token_share` 0.0108 with prefix-cache hits at 0.9179 since boot,
# while the census committed at `eval/measurements/edit-granularity-2026-12-07.jsonl`
# measures a single edit's observation at 929.1 re-sent tokens on the uncached message
# leg, over a mean 3.351 mutating iterations per edited file at singleton share 0.9741.
# OWED, and this ceiling comes back down if it fails: re-run that recorder over a week
# of post-landing sessions — if the singleton share has not moved below 0.9741 the
# field is dead weight and the arm should be retired rather than the figure re-argued.
# Measured 22,577 over 107 tools, so headroom is 23 tokens where it was 5 at base: the
# ratchet is looser by 18 tokens and not by the 100 the field could have cost.
#
# 2026-12-09, raised on purpose for a deliberately grown surface: the four
# `reminder_*` tools (`agent_mcp/reminders.py`, `architecture/assistant.md`) —
# "remind me Friday at 3" had no tool at all. Their descriptions were cut from ~650
# to ~450 estimated tokens first (the relative-time rule is stated once, on
# `reminder_set`, and `reminder_snooze` points at it); what is left is mostly the
# JSON frame of four schemas, which no prose cut reaches. Measured 23,045 over 111
# tools; the ceiling keeps the same ~25-token ratchet it had.
#
# 2026-12-09, the personal store: `agent_mcp/personal.py` adds eight tools
# (commitments, people, routines) — 1,094 tokens measured, 23,671 over 115 tools on its own branch.
# Raised, not paid for from other descriptions: they are a new capability, not a
# rewording, and every one is in `annotations.CHAT_ONLY`, so a worker turn — the
# bulk of engine traffic — is never shown them; this box prices them as if it were.
# Their descriptions are already at the floor `test_tool_descriptions_are_useful`
# holds (60 chars) for the two list tools. Headroom stays ~30 tokens.
#
# 2026-12-09, durable errands (`agent_mcp/errands.py`, architecture/assistant.md
# "Errands"): five chat-only tools Alan specified by name, ~504 estimated tokens after
# their descriptions were cut to the routing sentence (errand_start says when to
# delegate; the other four are one line each). Not paid from other tools' prose: this
# is a deliberate surface growth, and the raise is the stated budget. Measured 23,081
# over 112 tools; headroom 119.
#
# 2026-12-09, topic watches (`agent_mcp/watches.py`, six tools, ~863 estimated tokens):
# a deliberate growth of the surface — the first chat-side capability of the personal-
# assistant work (architecture/assistant.md) — and RAISED, not paid for, because there
# were 23 tokens of headroom and no description left whose cut would not remove a
# trigger clause. Kept as cheap as the shape allows: `watch_update` restates none of
# `watch_create`'s field prose ("As in watch_create."), and the four mutators are
# `CHAT_ONLY`, so a worker turn's catalog does not carry them at all. Measured 23,440
# over 113 tools; the ceiling keeps the same ~60-token ratchet it had.
#
# Combined, all four 2026-12-09 surfaces above (reminders 4, personal 8, errands 5,
# watches 6) measured 25,662 over 130 tools on the integrated tree, trigger clauses
# included (#641 floor); the per-package
# figures above were each measured on its own branch. The ceiling keeps the ~40-token
# ratchet. Every tool here is Alan-facing; the personal/errand/watch mutators are
# CHAT_ONLY, so worker turns do not pay for them.
INTERNAL_CATALOG_TOKEN_CEILING = 25_700


def test_retired_tools_stay_retired(names):
    back = sorted(RETIRED_TOOLS & names)
    assert back == [], f"retired tools are advertised again: {back}"
    tables = (A.READ_ONLY | A.DESTRUCTIVE | A.IDEMPOTENT | A.REPEAT_EXPECTED
              | A.PLAN_MODE_ALWAYS_ALLOWED)
    assert sorted(RETIRED_TOOLS & tables) == []


def test_advertised_catalog_stays_under_its_token_ceiling(tools):
    import json

    from app.compaction import estimate_tokens
    from app.harness.tool_schema import mcp_tool_to_openai

    from app.harness.tool_result_spill import RECALL_OBSERVATION_TOOL

    # `recall_observation` (#1481) is served but advertised only to a turn
    # whose relief writes observation stubs (`loop._open_turn` hides it
    # otherwise, and the switch ships off), so it is not in the catalog a
    # turn pays for by default.
    advertised = [t for t in _internal(tools) if not t.name.startswith("_")
                  and t.name != RECALL_OBSERVATION_TOOL]
    payload = json.dumps([mcp_tool_to_openai(t.model_dump(by_alias=True))
                          for t in advertised])
    tokens = estimate_tokens(payload)
    assert tokens < INTERNAL_CATALOG_TOKEN_CEILING, (
        f"the advertised catalog is {tokens} estimated tokens over "
        f"{len(advertised)} tools, past the {INTERNAL_CATALOG_TOKEN_CEILING} "
        "ceiling; trim a description or raise the ceiling with a reason")


def test_no_module_tool_is_left_off_the_wire(tools):
    """Every tool a loaded module declares reaches `tools/list`.

    The ceiling test above caps what the catalog may COST, which quietly makes
    un-advertising a tool a way to satisfy it: the number goes down and a
    capability disappears in the same commit, with a green suite. That is not a
    saving, so the two tests pin the surface from opposite ends — cost from above,
    coverage from below. `tools/list` must carry exactly what the modules declare,
    which is also what makes a description-only reclaim auditable: the only lever
    left that moves the ceiling number is the prose.

    `declared` is each module's own `list_tools()`, so a module that exports a tool
    but is missing from `MODULES` (the way `Scratchpad` sat unserved for a day) is a
    mismatch here too. Thunderbird exports nothing while its bridge is absent, so it
    contributes to neither side (see `_unverifiable_names`).
    """
    declared: set[str] = set()
    for mod in M.MODULES:
        declared |= {t.name for t in asyncio.run(mod.list_tools())}
    advertised = {t.name for t in tools}
    assert declared == advertised, (
        "the advertised catalog is not what the modules declare: "
        f"held back={sorted(declared - advertised)}, "
        f"never declared={sorted(advertised - declared)}")


# ── #1757: closing the vault lane onto the deny-set must not narrow the lane ──
#
# `vault_write` is the tool the nightly knowledge-write turns and the research
# writers use for ordinary notes, and it is also the only handler in `agent_mcp`
# that takes an arbitrary vault path. #1757 wires it to `write_deny_reason` — one
# file in the set today, `lloyd/SOUL.md` — so the load-bearing question is what
# still works. These run the write over the aggregator, which is the trip a real
# turn crosses: `_meta` carries the session id, `_dispatch` picks the module.

#: A scratch `$HOME` needs the identity file present for the deny-set to be the
#: same set it is on the live box (`PROTECTED_WRITE_ROOTS` is home-relative and
#: resolved per call, #1049).
_VAULT_LANE_SID = "20260928_1757_vault_lane"


@pytest.fixture
def vault_lane(tmp_path, monkeypatch):
    """A scratch vault with the denied identity file and its two neighbours."""
    import agent_mcp.vault as V
    import app.memory_ceiling as ceiling
    from agent_mcp import _change_ledger

    home = tmp_path / "home"
    mems = home / "obsidian" / "lloyd"
    mems.mkdir(parents=True)
    (mems / "SOUL.md").write_text("ORIGINAL IDENTITY FILE", encoding="utf-8")
    (mems / "MEMORY.md").write_text("# Lloyd Long-Term Memory\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    # The ceiling's root is a `Path.home()` literal frozen at import, so it does
    # not follow HOME; move it with the vault or a memory-file write resolves
    # outside it and is allowed for the wrong reason (#1010's shape).
    monkeypatch.setattr(ceiling, "MEMORIES_DIR", mems)
    monkeypatch.setattr(V, "VAULT", home / "obsidian")
    monkeypatch.setattr(V, "AUDIT_LOG_DIR", tmp_path / "audit")
    monkeypatch.setattr(V, "AUDIT_LOG_FILE", tmp_path / "audit" / "writes.jsonl")
    monkeypatch.setattr(_change_ledger, "enabled", lambda: False)
    return V, home / "obsidian"


async def test_a_vault_note_still_lands_over_the_aggregator(vault_lane):
    """Clause 3: a path outside the deny-set is written exactly as before the
    guard was wired in — same success shape, same bytes on disk."""
    _V, vault = vault_lane
    res = await M.call_tool("vault_write", {
        "path": "knowledge/software/vault-lane.md",
        "content": "---\ntype: reference\ndomain: software\n---\n\nbody\n"},
        {"lloyd/session_id": _VAULT_LANE_SID})
    assert res.is_error is False, res.content[0].text
    assert json.loads(res.content[0].text)["success"] is True
    assert (vault / "knowledge" / "software" / "vault-lane.md").read_text(
        encoding="utf-8").endswith("body\n")


async def test_the_memory_file_beside_the_denied_one_still_lands(vault_lane):
    """The neighbour that the blanket exemption was originally justified by
    (#1049: the 06:00 knowledge-write job lands MEMORY.md/USER.md, which stayed
    out of the deny-set). Same directory as `SOUL.md`, one call, no grant."""
    _V, vault = vault_lane
    res = await M.call_tool("vault_write", {
        "path": "lloyd/MEMORY.md", "content": "# Lloyd Long-Term Memory\n\nA note.\n"},
        {"lloyd/session_id": _VAULT_LANE_SID})
    assert res.is_error is False, res.content[0].text
    assert (vault / "lloyd" / "MEMORY.md").read_text(encoding="utf-8") == (
        "# Lloyd Long-Term Memory\n\nA note.\n")
    assert (vault / "lloyd" / "SOUL.md").read_text(encoding="utf-8") == (
        "ORIGINAL IDENTITY FILE")


# ── The Thunderbird bridge namespace (#4433) ─────────────────────────────────
#
# Every name the Thunderbird bridge serves must be a key of
# `thunderbird.TOOL_NAME_MAP`. An unmapped one reaches the model as
# `tb_<rawName>`, and one omission buys four defects: it is outside
# `_OPEN_WORLD_PREFIXES` so it advertises closed-world while dialling IMAP, it is
# in no annotation table so `side_effecting()` fails safe and a re-read inside one
# worker scope is answered from the effect ledger's stored text, it is outside
# `_BRIDGE_NAME_RE` so any camelCase name the bridge's own prose cites stays
# unserved, and §11's regeneration block cannot attribute it to a module.
#
# Why the pin is source-level rather than wire-level. The bridge itself
# (`agent-services/services/thunderbird-mcp/mcp-bridge.cjs`) is gitignored, so
# `thunderbird` exports ZERO tools in an automod worktree, and both guards that
# could have caught this skip its names exactly then: `_unverifiable_names()` in
# this file exempts every `email_`/`calendar_`/`tasks_`/`contacts_` name whenever
# the module is degraded, and
# `tests/test_tools_md_inventory_parity.py::_zero_export_modules` drops the module
# from both sides. On top of that
# `test_annotation_tables_have_no_stale_entries` walks table → served and never
# served → table, so a served-but-unclassified name is invisible to it in every
# rung. That is the whole mechanism by which nine tools shipped for four weeks
# while `list_tools` logged the gap 5,693 times into
# `~/lloyd-data/logs/mcp.err` (counted 2026-11-20, first line 2026-10-25): the
# warning had no reader, so the enforcement had to become a node.
#
# The snapshot catches names already tracked in git: a mapped rename that is
# dropped or malformed turns these nodes red. It cannot see a new upstream export;
# #5343's opt-in live probe checks that separate case against `:8500/mcp`.

#: Every bridge name the running aggregator served on 2026-11-20: `tools/list`
#: against :8500 returned 158 tools, 49 of them the bridge's — the 40
#: `TOOL_NAME_MAP` already renamed plus the 9 that arrived as `tb_*`.
BRIDGE_SNAPSHOT_2026_11_20 = frozenset({
    "applyFilters", "batchGetMessageHeaders", "createContact", "createEvent",
    "createFilter", "createFolder", "createTask", "createVirtualFolder",
    "deleteContact", "deleteEvent", "deleteFilter", "deleteFolder",
    "deleteMessages", "deleteVirtualFolder", "displayMessage", "dryRunCompose",
    "emptyJunk", "emptyTrash", "forwardMessage", "getAccountAccess",
    "getContact", "getMessage", "getMessageHeaders", "getMessages",
    "getRecentMessages", "listAccounts", "listCalendars", "listCategories",
    "listEvents", "listFilters", "listFolders", "listTasks",
    "listVirtualFolders", "moveFolder", "refreshCalendar", "refreshFolder",
    "renameFolder", "reorderFilters", "replyToMessage", "saveDraft",
    "searchAttachments", "searchContacts", "searchMessages", "sendMail",
    "updateContact", "updateEvent", "updateFilter", "updateMessage",
    "updateTask",
})

#: The nine that shipped as `tb_*`, with the Lloyd name each now takes. Every
#: target carries an `email_`/`calendar_` prefix deliberately: `is_open_world` is
#: a prefix test (`agent_mcp/annotations.py:197`), all nine do reach
#: IMAP/Exchange/CalDAV through the bridge, and all nine served
#: `openWorldHint=false` before the rename.
TB_RENAMES = {
    "getMessageHeaders": "email_message_headers",
    "batchGetMessageHeaders": "email_message_headers_batch",
    "searchAttachments": "email_attachment_search",
    "listVirtualFolders": "email_virtual_folders",
    "createVirtualFolder": "email_virtual_folder_create",
    "deleteVirtualFolder": "email_virtual_folder_delete",
    "refreshFolder": "email_folder_refresh",
    "refreshCalendar": "calendar_refresh",
    "dryRunCompose": "email_compose_dry_run",
}

#: Five of the nine observe and change nothing: two header reads, an attachment
#: search over the local snapshot, a listing of saved searches, and a compose
#: preflight whose own description says "Read-only add-on checks … without
#: decoding or writing". They must not be effect-ledgered, and plan mode must
#: not refuse them.
TB_READ_ONLY = frozenset(TB_RENAMES[b] for b in (
    "getMessageHeaders", "batchGetMessageHeaders", "searchAttachments",
    "listVirtualFolders", "dryRunCompose"))

#: The four that do write something on the account: two provider refreshes, a
#: saved-search creation, and a saved-search deletion.
TB_WRITERS = frozenset(TB_RENAMES[b] for b in (
    "refreshFolder", "refreshCalendar", "createVirtualFolder",
    "deleteVirtualFolder"))

#: Verbatim from the wire on 2026-11-20, the description
#: `tb_batchGetMessageHeaders` was served with. It cites `getMessageHeaders`,
#: which no server has ever served under that name — the dangling citation
#: #4433 clause 4 is about.
BRIDGE_PROSE_CITING_A_BRIDGE_NAME = (
    "Fetch headers for up to 200 messages that share one folder, in a single "
    "round-trip, in the same shape as getMessageHeaders.")


def _bridge_namespace_defects(mapping: dict[str, str]) -> list[str]:
    """Every way one bridge-name → Lloyd-name map can leave a tool unbadged."""
    defects = []
    unmapped = sorted(BRIDGE_SNAPSHOT_2026_11_20 - set(mapping))
    if unmapped:
        defects.append(
            f"{len(unmapped)} bridge name(s) the aggregator serves are not keys of "
            f"TOOL_NAME_MAP and would ship as tb_*: {unmapped}")
    dupes = sorted({n for n in mapping.values()
                    if sum(1 for v in mapping.values() if v == n) > 1})
    if dupes:
        defects.append(f"Lloyd names two bridge tools share, so REVERSE_MAP loses one: "
                       f"{dupes}")
    for bridge in sorted(set(TB_RENAMES) | {
            "searchByThread", "getUnsubscribeInfo", "repairFolder", "updateDraft"}):
        lloyd = mapping.get(bridge, "")
        if not lloyd.startswith(("email_", "calendar_")):
            defects.append(
                f"{bridge} → {lloyd!r}: not an email_*/calendar_* name, so "
                "is_open_world() still reports it closed-world")
    return defects


def test_every_bridge_tool_the_aggregator_serves_is_mapped():
    """Clause 1: no bridge tool can reach the model as `tb_*`."""
    assert _bridge_namespace_defects(TB.TOOL_NAME_MAP) == []
    assert BRIDGE_SNAPSHOT_2026_11_20 <= set(TB.TOOL_NAME_MAP), (
        "the served-name snapshot is not a subset of TOOL_NAME_MAP")
    assert {TB.TOOL_NAME_MAP[b] for b in TB_RENAMES} == set(TB_RENAMES.values())
    assert TB.REVERSE_MAP.get("email_message_headers") == "getMessageHeaders"


TB_NEW_RENAMES = {
    "searchByThread": "email_search_thread",
    "getUnsubscribeInfo": "email_unsubscribe_info",
    "repairFolder": "email_folder_repair",
    "updateDraft": "email_update_draft",
}


def test_the_four_late_bridge_exports_never_ship_as_tb_names():
    """#5343 clause 1, including the served-name half independent of discovery."""
    for bridge, expected in TB_NEW_RENAMES.items():
        assert TB.TOOL_NAME_MAP[bridge] == expected
        assert TB._lloyd_name(bridge) == expected
        assert not TB._lloyd_name(bridge).startswith("tb_")
        assert A.is_open_world(expected) is True
        assert A.annotations_for(expected).open_world_hint is True
    defects = _bridge_namespace_defects(TB.TOOL_NAME_MAP)
    assert not any(name in defect for name in TB_NEW_RENAMES for defect in defects)


# ── live new-export probe (#5343 clause 4) ─────────────────────────────────


#: Why this node does not run, spelled ONCE (#5348). The node's own `skipif` and the
#: helper's in-body `pytest.skip` below both read this, so the skip reports the same
#: reason whichever arm fires — and the gate's predating probe, which reads this file's
#: BASE blob for a marker on the function, can now see the gate without following a call.
LIVE_AGGREGATOR_SKIP = "set LLOYD_LIVE_AGGREGATOR=1 to probe the running aggregator"


def _live_served_tool_names():
    """Return served names, or raise `Skipped` when the live surface is absent.

    The request is deliberately stateless, matching the aggregator's HTTP API.
    A missing credential, connection failure, non-200 response, malformed body,
    or Thunderbird discovery failure all skip: none proves a clean catalog.
    """
    import urllib.error
    import urllib.request

    from agent_mcp import aggregator_auth as auth

    if os.environ.get("LLOYD_LIVE_AGGREGATOR") != "1":
        pytest.skip(LIVE_AGGREGATOR_SKIP)
    token = auth.read_token(publish=False)
    if not token:
        pytest.skip("no aggregator credential is available")
    request = urllib.request.Request(
        "http://127.0.0.1:8500/mcp",
        data=json.dumps({
            "jsonrpc": "2.0", "id": 1,
            "method": "tools/list", "params": {},
        }).encode(),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            auth.AUTH_HEADER: token,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            body = response.read().decode()
        payload = json.loads(body)
        tools = payload["result"]["tools"]
        names = [tool["name"] for tool in tools]
        assert names, "the aggregator returned an empty tools/list"
    except (OSError, ValueError, KeyError, TypeError) as exc:
        pytest.skip(f"live aggregator is not reachable with a tools catalog: {exc}")
    except urllib.error.HTTPError as exc:
        pytest.skip(f"live aggregator refused tools/list: HTTP {exc.code}")

    try:
        with urllib.request.urlopen("http://127.0.0.1:8500/health", timeout=5) as response:
            health = json.loads(response.read().decode())
        thunderbird = health["discovery"]["thunderbird"]
        assert thunderbird["ok"] is True
        assert thunderbird["tools"] > 0
    except (OSError, ValueError, KeyError, TypeError, AssertionError) as exc:
        pytest.skip(f"Thunderbird is not discoverable by the live aggregator: {exc}")
    return names


def _assert_no_lloyd_bridge_passthrough(names):
    offenders = sorted(name for name in names if name.startswith("tb_"))
    assert not offenders, (
        f"the live aggregator still serves unmapped Thunderbird exports: {offenders}")


@pytest.mark.skipif(os.environ.get("LLOYD_LIVE_AGGREGATOR") != "1",
                    reason=LIVE_AGGREGATOR_SKIP)
def test_the_live_aggregator_serves_no_unmapped_tb_bridge_export():
    """Opt-in probe for the new-export case the git snapshot cannot see."""
    _assert_no_lloyd_bridge_passthrough(_live_served_tool_names())


def test_the_live_probe_fails_on_a_fake_served_tb_name():
    with pytest.raises(AssertionError, match="unmapped Thunderbird exports"):
        _assert_no_lloyd_bridge_passthrough(["email_read", "tb_newExport"])


def test_the_live_probe_skips_when_the_aggregator_is_unreachable(monkeypatch):
    import urllib.error

    def unavailable(*args, **kwargs):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setenv("LLOYD_LIVE_AGGREGATOR", "1")
    monkeypatch.setattr("urllib.request.urlopen", unavailable)
    with pytest.raises(pytest.skip.Exception):
        _live_served_tool_names()


def test_the_live_probe_skips_without_an_aggregator_credential(monkeypatch):
    """The second skip arm inside the helper: an open gate with nothing to auth with.

    `pytest.skip`, not a failure — an absent credential proves nothing about the served
    catalog, and #5348 clause 5 holds that re-declaring the gate on the function must not
    turn either of these arms red.
    """
    monkeypatch.setenv("LLOYD_LIVE_AGGREGATOR", "1")
    monkeypatch.setattr("agent_mcp.aggregator_auth.read_token", lambda publish=True: "")
    with pytest.raises(pytest.skip.Exception, match="no aggregator credential"):
        _live_served_tool_names()


def test_the_live_probe_gate_is_declared_on_the_function_itself():
    """The gate is spelled on the def, not only reachable through a call.

    `predating._skip_marked_functions` reads this file's BASE blob for a marker ON THE
    FUNCTION, and that route is what lets the landing which planted the helper gate stop
    jamming every round based at or after it (#5348). The in-body `pytest.skip` stays — it
    is what guards the helper's other two callers — but it is no longer the only place the
    gate is written down.
    """
    fn = ast.parse(inspect.getsource(
        test_the_live_aggregator_serves_no_unmapped_tb_bridge_export)).body[0]
    assert any("mark.skip" in ast.unparse(d) for d in fn.decorator_list), (
        "the env gate has to be visible on the def itself; a marker only a helper call "
        "reaches is the shape that read as unmarked at base")
    markers = [m for m in
               test_the_live_aggregator_serves_no_unmapped_tb_bridge_export.pytestmark
               if m.name == "skipif"]
    assert len(markers) == 1, markers
    assert markers[0].kwargs.get("reason") == LIVE_AGGREGATOR_SKIP, markers


def test_the_live_aggregator_probe_reports_skipped_when_the_gate_is_closed():
    """Re-declaring the gate must keep the node SKIPPED — not red, not a collection error.

    A real pytest over the real file in a child process, because the claim is about what
    pytest REPORTS: exit status 0, one skip and zero failures or errors, and the same reason
    text the helper has always printed. With the env var merely unset — the state every gate
    run and every bare `pytest tests/` is in — a module-level `os` that the module never
    imported would have arrived as a collection error for the whole file, which no
    in-process assertion could see.
    """
    env = {k: v for k, v in os.environ.items() if k != "LLOYD_LIVE_AGGREGATOR"}
    rel = Path(__file__).resolve().relative_to(ROOT)
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--no-header", "-p", "no:cacheprovider",
         "-rs", f"{rel}::test_the_live_aggregator_serves_no_unmapped_tb_bridge_export"],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=600)
    text = done.stdout + done.stderr
    assert done.returncode == 0, f"the closed gate is not a clean skip: {text}"
    assert "1 skipped" in text, text
    assert " failed" not in text and " error" not in text, text
    assert LIVE_AGGREGATOR_SKIP in text, (
        f"the skip must report the reason it always reported: {text}")


def test_a_bridge_name_dropped_from_the_map_is_reported():
    """The clause-1 node can fail: the state #4433 was filed about.

    `deleteVirtualFolder` removed from the map is exactly the shipped condition —
    it and eight siblings reached the model as `tb_*` for four weeks.
    """
    dropped = dict(TB.TOOL_NAME_MAP)
    del dropped["deleteVirtualFolder"]
    defects = _bridge_namespace_defects(dropped)
    assert any("deleteVirtualFolder" in d for d in defects), defects


def test_a_lloyd_name_without_a_mail_or_calendar_prefix_is_reported():
    """The other half of clause 1: the prefix is what buys `openWorldHint`."""
    prefixed = dict(TB.TOOL_NAME_MAP, deleteVirtualFolder="tb_deleteVirtualFolder")
    defects = _bridge_namespace_defects(prefixed)
    assert any("deleteVirtualFolder" in d and "closed-world" in d for d in defects), defects


def test_the_five_bridge_reads_are_read_only_and_usable_in_plan_mode(names):
    """Clause 2, both halves, with the four writers as the control beside them.

    `email_send` is the second control: a table that classified everything mail
    as read-only would pass a five-name assertion and fail this one.
    """
    for name in sorted(TB_READ_ONLY):
        assert A.side_effecting(name) is False, (
            f"{name} is a pure read but is still effect-ledgered: a repeat inside "
            "one worker scope answers from the ledger's stored text")
        assert name in A.READ_ONLY, f"{name} is not in READ_ONLY"
    assert A.side_effecting("email_send") is True
    blocked = set(A.plan_mode_blocked_tools(set(names) | set(TB_RENAMES.values())))
    assert sorted(blocked & TB_READ_ONLY) == [], (
        f"a pure read is refused in plan mode: {sorted(blocked & TB_READ_ONLY)}")
    assert TB_WRITERS <= blocked, (
        f"a bridge writer is no longer refused in plan mode: "
        f"{sorted(TB_WRITERS - blocked)}")


def test_the_bridge_saved_search_delete_is_destructive_and_idempotent():
    """Clause 3: `email_virtual_folder_delete` is badged like `email_delete_folder`."""
    delete, neighbour = TB_RENAMES["deleteVirtualFolder"], "email_delete_folder"
    ann, ref = A.annotations_for(delete), A.annotations_for(neighbour)
    assert ann.destructive_hint is True, f"{delete} serves destructiveHint=false"
    assert ann.idempotent_hint is True, f"{delete} serves idempotentHint=false"
    assert ann.read_only_hint is ref.read_only_hint is False
    assert delete in A.DESTRUCTIVE and delete in A.IDEMPOTENT
    # Non-vacuity: a name in no table stays unbadged, so the two Trues above are
    # the classification and not the default.
    unclassified = TB_RENAMES["refreshFolder"]
    assert A.annotations_for(unclassified).destructive_hint is False
    assert A.side_effecting(unclassified) is True


def test_the_nine_renamed_bridge_tools_advertise_the_open_world():
    """All nine reach IMAP/Exchange/CalDAV; none may claim a closed world."""
    closed = sorted(n for n in TB_RENAMES.values()
                    if not A.annotations_for(n).open_world_hint)
    assert closed == [], f"advertising openWorldHint=false while dialling out: {closed}"


def test_lloyd_prose_translates_every_bridge_name_it_now_ships():
    """Clause 4's mechanism: `_BRIDGE_NAME_RE` is built from `TOOL_NAME_MAP`, so a
    name missing from the map stays in prose untranslated and points at a tool
    nothing serves. Every one of the 49 must now translate."""
    for bridge in sorted(BRIDGE_SNAPSHOT_2026_11_20):
        hit = TB._BRIDGE_NAME_RE.search(bridge)
        assert hit is not None and hit.group(0) == bridge, (
            f"{bridge}: the prose rewriter does not match the whole name, so a "
            "description citing it keeps the unserved camelCase form")
        shaped = TB._lloyd_prose(f"use {bridge} first")
        assert shaped == f"use {TB.TOOL_NAME_MAP[bridge]} first", (
            f"{bridge}: rewrote to {shaped!r}")
        assert TB._lloyd_prose(shaped) == shaped, f"{bridge}: not idempotent"
    shaped = TB._lloyd_prose(BRIDGE_PROSE_CITING_A_BRIDGE_NAME)
    assert TB_RENAMES["getMessageHeaders"] in shaped, shaped
    assert not TB._BRIDGE_NAME_RE.search(shaped), shaped


def test_no_served_description_cites_an_unserved_bridge_name(tools):
    """Clause 4's observable half, on the wire: the nine's served descriptions.

    In an automod worktree the bridge exports nothing and this is vacuous — which
    is precisely why the source-level nodes above carry the clause. Run against
    the live checkout it reads the descriptions the model actually sees.
    """
    by_name = {t.name: t for t in tools}
    served_names = set(by_name)
    offenders = {}
    for lloyd in TB_RENAMES.values():
        tool = by_name.get(lloyd)
        if tool is None:
            continue                       # the module is degraded here
        text = tool.description or ""
        dangling = sorted(b for b in BRIDGE_SNAPSHOT_2026_11_20
                          if re.search(rf"\b{re.escape(b)}\b", text)
                          and TB.TOOL_NAME_MAP[b] not in served_names)
        if dangling:
            offenders[lloyd] = dangling
    assert offenders == {}, (
        f"served descriptions cite bridge names nothing serves: {offenders}")


# ── #5220: the exemption is decided by NAME, the effect by ARGUMENT ─────────


def test_an_append_argument_is_side_effecting_under_an_idempotent_name():
    """Clause 1: `side_effecting` answers with the arguments where the name lies.

    `vault_write` sits in `IDEMPOTENT` because setting a file to the same bytes twice
    changes it once, and that badge is what keeps a replayed `Write`-shaped write out
    of the effect ledger (#544). Since #4453 the SAME NAME also takes `mode: "append"`,
    which adds its content after the file's bytes — a second identical call is the
    section twice, not a staler replay of the first. So the classifier takes the
    tool input, the way `app/harness/policy.effective_tier` already does for the grant
    gate, and books the append while `mode: "overwrite"` and a bare call keep the
    exemption #544 bought.
    """
    assert A.side_effecting("vault_write", {"mode": "append"}) is True
    assert A.side_effecting("vault_write") is False
    assert A.side_effecting("vault_write", {"mode": "overwrite"}) is False
    assert A.side_effecting("vault_write", {}) is False
    # An explicit null mode is the handler's own default (`params.get("mode") or
    # "overwrite"` in `agent_mcp/vault.py`), so it is an overwrite, not an append.
    assert A.side_effecting("vault_write", {"mode": None}) is False
    # The argument can never REMOVE a guard: a tool outside `IDEMPOTENT` answers True
    # whatever it is handed, and an unclassified name keeps its safe default.
    assert A.side_effecting("email_send", {"mode": "overwrite"}) is True
    assert A.side_effecting("some_tool_nobody_classified", {"mode": "append"}) is True
    # A non-dict tool input is a call nobody classified by argument, not a crash.
    assert A.side_effecting("vault_write", None) is False
    assert A.side_effecting("vault_write", "append") is False
    assert A.side_effecting("vault_write", ["append"]) is False
    # The escalable modes are a subset of the modes the tool actually advertises, or
    # this table would guard a spelling no schema accepts.
    from agent_mcp.vault import VAULT_WRITE_MODES

    assert A.NON_IDEMPOTENT_ARGS["vault_write"] < frozenset(VAULT_WRITE_MODES)


def test_the_staler_replay_ground_no_longer_names_vault_write():
    """Clause 5: the docstring's stated ground must not name a tool it no longer covers.

    The published reason `IDEMPOTENT` names are kept out of the ledger is that a replay
    there "could only ever be staler than the real call". That is true of a `Write` of
    the same bytes and false of an append, so `vault_write` may not sit inside that
    ground any more — a reader who learns the exemption from this docstring would
    otherwise re-derive the bug the classifier no longer has.
    """
    doc = A.side_effecting.__doc__
    assert doc, "side_effecting lost its docstring, which is where the ground lives"
    ground = re.search(r"staler than the real call \(([^)]*)\)", doc)
    assert ground, "the ground sentence this classifier's whole exemption rests on is gone"
    assert "vault_write" not in ground.group(1), (
        f"the staler-replay ground still names vault_write: {ground.group(1)!r}")
    # And the exception is documented beside the rule, not only in the table.
    assert "append" in doc, "the argument-aware carve-out is undocumented"
