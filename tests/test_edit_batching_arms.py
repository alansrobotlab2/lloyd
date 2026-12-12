"""#5114 clause 4: the withheld arm is one advertised schema property, and it is priced.

Every test here asks a question about ONE field. The arms have to differ by the
`edits` property and nothing else, because the number #4973 spent 82 catalog tokens
on is a claim about that field: an arm that also lost the description, or the tool,
or the single-pair form, would measure something else and report it as the field's
effect.
"""
from __future__ import annotations

import asyncio
import copy
import json

import pytest

from app.harness.options import RunOptions
from app.harness.tool_schema import (
    build_tool_list,
    mcp_tool_to_openai,
    withhold_schema_properties,
)
from scripts.autoresearch import bench_runner_sdk as R
from scripts.autoresearch import edit_batching as EB


def edit_mcp_tool() -> dict:
    """The `Edit` entry the file server actually registers, not a paraphrase of it.

    #4973 shipped the batched form into `builtin_fs.list_tools()`; an arm built
    against a hand-copied schema would be comparing whatever this file happens to
    say against itself, and the real field could gain or lose properties without a
    test here noticing.
    """
    from agent_mcp import builtin_fs
    for tool in asyncio.run(builtin_fs.list_tools()):
        # `list_tools()` yields `mcp.types.Tool` objects, not dicts: asking the server
        # for its catalog and then reading it as JSON would fail on the FIRST tool and
        # the test would report a missing Edit rather than a wrong accessor.
        if getattr(tool, "name", None) == EB.EDIT_BATCH_TOOL:
            # `model_dump(by_alias=True)`: the pydantic model's python field is
            # `input_schema`, and reading `tool.inputSchema` raises through
            # `__getattr__` — which reads as "there is no Edit tool" when the real
            # cause is the accessor. The alias form is what the MCP wire carries, and
            # it is the shape `mcp_tool_to_openai` is written against.
            dumped = tool.model_dump(by_alias=True)
            return {"name": dumped.get("name"),
                    "description": dumped.get("description") or "",
                    "inputSchema": dumped.get("inputSchema") or {}}
    raise AssertionError(
        "builtin_fs.list_tools() registers no Edit tool, so the arm measured here is "
        "not the tool the server serves")


# --- the shipped schema, read once so the arms are anchored to it -----------------


def test_the_shipped_edit_schema_offers_the_batched_field_and_requires_only_file_path():
    params = edit_mcp_tool()["inputSchema"]
    assert EB.WITHHELD_PROPERTY in params["properties"], (
        "Edit no longer advertises `edits`, so there is no field left to price")
    assert params.get("required") == ["file_path"], (
        "the single-pair form's validity depends on `file_path` being the only "
        "required property; if that changed, withholding is not the neutral operation "
        "the arms assume")
    assert {"old_string", "new_string"} <= set(params["properties"])


def test_withholding_drops_only_the_named_property_and_leaves_the_pair():
    params = copy.deepcopy(edit_mcp_tool()["inputSchema"])
    out = withhold_schema_properties(params, [EB.WITHHELD_PROPERTY])
    assert out is not params, "the withheld schema must not be the shared one"
    assert EB.WITHHELD_PROPERTY not in out["properties"]
    assert out["properties"].keys() == (params["properties"].keys()
                                        - {EB.WITHHELD_PROPERTY}), (
        "the withheld arm dropped something besides `edits`: "
        f"{set(params['properties']) - set(out['properties']) - {EB.WITHHELD_PROPERTY}}")
    assert out["required"] == ["file_path"], (
        "the withheld arm still has to accept the single-pair form, or the arms "
        "compare batching against not-having-a-working-Edit")
    assert EB.WITHHELD_PROPERTY in params["properties"], (
        "withhold_schema_properties mutated the discovered schema; `pool.discovered` is "
        "shared by every iteration and every later trial, so a mutation here would "
        "take the field out of production's catalog for good")


def test_withholding_nothing_returns_the_same_object_so_the_default_stays_byte_identical():
    params = edit_mcp_tool()["inputSchema"]
    assert withhold_schema_properties(params, None) is params
    assert withhold_schema_properties(params, []) is params
    assert withhold_schema_properties(params, ["no_such_property"]) is params


def test_the_withheld_entry_is_identical_to_an_entry_for_a_schema_that_never_had_the_field():
    """The strongest form of "the withheld arm is the arm without the field".

    Anything the withheld arm does differently from a genuinely un-shipped field — a
    reordered property map, a leftover `required` mention, a description that still
    describes batching — is a difference the run would charge to withholding the
    field. So the arm is checked against the thing it claims to be.
    """
    tool = edit_mcp_tool()
    never_had = copy.deepcopy(tool)
    never_had["inputSchema"]["properties"].pop(EB.WITHHELD_PROPERTY)
    withheld = mcp_tool_to_openai(tool, withhold_properties=[EB.WITHHELD_PROPERTY])
    assert withheld == mcp_tool_to_openai(never_had)
    assert EB.WITHHELD_PROPERTY not in withheld["function"]["parameters"]["properties"]
    assert EB.WITHHELD_PROPERTY not in json.dumps(
        withheld["function"]["parameters"], sort_keys=True)
    # The description is the other place the field is named, and the withheld arm does
    # NOT rewrite it: #3997's strip is a separate suppression, and this is the boundary
    # between "the field is not offered" and "the field is not described".
    assert mcp_tool_to_openai(tool)["function"]["description"] == \
        withheld["function"]["description"]


def test_the_withheld_arm_costs_strictly_fewer_catalog_tokens_than_the_advertised_one():
    """The arm is priced in bytes of its advertised entry — the direction the item asks."""
    tool = edit_mcp_tool()
    a = EB.catalog_schema_bytes([mcp_tool_to_openai(tool)])
    w = EB.catalog_schema_bytes([mcp_tool_to_openai(
        tool, withhold_properties=[EB.WITHHELD_PROPERTY])])
    assert w < a, (
        f"withholding `edits` changed the catalog entry from {a} to {w} bytes; an arm "
        "that is not cheaper than the field it removes is not pricing that field")


# --- the seam that applies it ---------------------------------------------------


def test_build_tool_list_applies_the_withholding_and_its_absence_leaves_the_catalog_alone():
    tool = edit_mcp_tool()
    default = build_tool_list([("lloyd-mcp", [tool])], set(), frozenset())
    arm = build_tool_list([("lloyd-mcp", [tool])], set(), frozenset(),
                          {EB.EDIT_BATCH_TOOL: (EB.WITHHELD_PROPERTY,)})
    assert EB.edit_schema_witness(default)["advertised_property_present"] is True
    assert EB.edit_schema_witness(arm)["advertised_property_present"] is False
    assert EB.edit_schema_witness(arm)["edit_advertised"] is True, (
        "the tool has to stay in the catalog: removing it is `disallowed`, which "
        "measures reachability and is #3997's separation, not this arm's")


def test_the_map_resolves_a_fully_qualified_tool_name_to_the_same_entry():
    """A caller that spelled the tool `mcp__lloyd-mcp__Edit` must not measure the default.

    `build_tool_list` receives discovery grouped by server — `[(server_name, tools)]`,
    the shape `pool.discovered` holds — so these calls pass what the loop passes, and a
    test that handed it a flat list would fail on unpacking instead of testing anything.
    """
    tool = edit_mcp_tool()
    arm = build_tool_list([("lloyd-mcp", [tool])], set(), frozenset(),
                          {f"mcp__lloyd-mcp__{EB.EDIT_BATCH_TOOL}":
                           (EB.WITHHELD_PROPERTY,)})
    assert EB.edit_schema_witness(arm)["advertised_property_present"] is False


def test_an_unknown_name_in_the_map_withholds_nothing_from_anything_else():
    tool = edit_mcp_tool()
    arm = build_tool_list([("lloyd-mcp", [tool])], set(), frozenset(),
                          {"NotARealTool": (EB.WITHHELD_PROPERTY,)})
    assert EB.edit_schema_witness(arm)["advertised_property_present"] is True


# --- the arm names, and what reaches the loop ------------------------------------


def test_the_arm_map_is_the_only_difference_between_the_two_arms():
    assert EB.resolve_edit_batch_arm("advertised") == (EB.ARM_ADVERTISED,
                                                       {EB.EDIT_BATCH_TOOL: ()})
    assert EB.resolve_edit_batch_arm("withheld") == (EB.ARM_WITHHELD,
                                                     {EB.EDIT_BATCH_TOOL:
                                                      (EB.WITHHELD_PROPERTY,)})
    with pytest.raises(ValueError) as exc:
        EB.resolve_edit_batch_arm("withold")
    assert "unknown edit-batching arm" in str(exc.value), (
        "an unknown arm that fell through to `advertised` would produce two identical "
        "arms and a clean-looking comparison of nothing")


def test_run_options_carries_the_withheld_map_and_defaults_to_an_untouched_catalog():
    assert RunOptions(model="m").withhold_schema_properties == {}
    assert RunOptions(model="m", withhold_schema_properties={"Edit": ("edits",)}
                      ).withhold_schema_properties == {"Edit": ("edits",)}


def test_build_options_passes_the_arm_through_to_the_options_the_loop_reads(tmp_path):
    default = R.build_options(model="m", overlay_dir=tmp_path, session_id="s")
    assert default.withhold_schema_properties == {}
    arm = R.build_options(model="m", overlay_dir=tmp_path, session_id="s",
                          withhold_schema_properties={EB.EDIT_BATCH_TOOL:
                                                      (EB.WITHHELD_PROPERTY,)})
    assert arm.withhold_schema_properties == {EB.EDIT_BATCH_TOOL:
                                              (EB.WITHHELD_PROPERTY,)}, (
        "build_options is where a trial's catalog is configured; if the arm stopped "
        "here the run would advertise the shipped field in both arms")


# --- the trial record -----------------------------------------------------------


def test_the_witness_reads_the_advertised_array_and_labels_a_missing_tool():
    assert EB.edit_schema_witness([]) == {"edit_advertised": False,
                                          "advertised_property_present": None,
                                          "advertised_properties": []}


def test_the_trial_record_states_which_arm_ran_from_what_was_actually_advertised(
        tmp_path, monkeypatch):
    """#3997's witness rule one level deeper: the arm is read off the captured catalog.

    `stub_run` replaces the turn runner (the seam the runner's own tests use) and
    fills the capture from the options the trial's own `build_options` call produced,
    the way `loop._open_turn` fills it from the catalog it built. So the assertion is
    about the record `run_trial` writes — not about the argument it was handed. An arm
    that took effect in `build_options` but not in the catalog has to fail here.
    """
    real_build_options = R.build_options
    # Built BEFORE the loop starts: `edit_mcp_tool()` opens its own loop to ask the
    # server for its catalog, and calling it from inside `run_trial`'s loop would die
    # with "asyncio.run() cannot be called from a running event loop" — an error that
    # reads like a defect in the runner and is really a defect in this stub.
    shipped_edit = edit_mcp_tool()
    holder: dict = {}

    def spy_build_options(**kwargs):
        options = real_build_options(**kwargs)
        holder["options"] = options
        return options

    async def stub_consume(messages, options, trace):
        """Stand in for the turn, filling the capture the way `_open_turn` fills it.

        `_consume` is the seam `run_trial` calls to run the turn, and the capture list
        is the one the loop writes the advertised array into — so the arm this stub
        publishes is derived from the options the trial's own `build_options` produced,
        and the assertion below is about the record built from that array.
        """
        withheld = list(getattr(options, "withhold_schema_properties", {})
                        .get(EB.EDIT_BATCH_TOOL, ())) or None
        cap = getattr(options, "visible_tools_capture", None)
        if cap is not None:
            cap.append(mcp_tool_to_openai(shipped_edit,
                                          withhold_properties=withheld))
        trace.update({"status": "success", "turns": 3, "iterations": 3,
                      "duration_seconds": 1.0, "error": "",
                      "final_text": "DONE", "tool_calls": [], "denied_calls": [],
                      "session_id": "eb-session", "messages": [],
                      "tool_call_count": 1, "tool_error_count": 0,
                      "usage": {}, "safety_decision": "n/a",
                      "context_compacted": False, "compaction": {},
                      "prompt": "", "prompt_context_chars": 0,
                      "prompt_context_breakdown": {},
                      "prompt_context_total_chars": 0})

    monkeypatch.setattr(R, "build_options", spy_build_options)
    monkeypatch.setattr(R, "_consume", stub_consume)
    task = {"id": "eb_arm_probe", "prompt": "noop", "requires_runtime": False}
    trace = asyncio.run(R.run_trial(task, "v", tmp_path, "test-model", 30,
                                    edit_batch_arm="withheld"))
    rec = trace["edit_batch_arm"]
    assert holder["options"].withhold_schema_properties == {EB.EDIT_BATCH_TOOL:
                                                            (EB.WITHHELD_PROPERTY,)}
    assert rec["requested"] == "withheld"
    assert rec["withheld_requested"] == [EB.WITHHELD_PROPERTY]
    assert rec["edit_advertised"] is True
    assert rec["advertised_property_present"] is False, (
        "the record says withheld while the catalog still promised the field; the run "
        "would be two identical arms reported as a comparison")

    plain = asyncio.run(R.run_trial(dict(task, id="eb_arm_probe_default"), "v",
                                    tmp_path, "test-model", 30))
    assert plain["edit_batch_arm"]["requested"] == "advertised"
    assert plain["edit_batch_arm"]["advertised_property_present"] is True


def test_an_unknown_arm_never_reaches_the_engine(tmp_path):
    """The raise happens before the turn, so a typo cannot be scored as a result."""
    with pytest.raises(ValueError):
        asyncio.run(R.run_trial({"id": "eb", "prompt": "noop"}, "v", tmp_path,
                                "test-model", 30, edit_batch_arm="bogus"))
