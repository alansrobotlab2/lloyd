"""A tool call the model serialized twice is unwrapped before anything reads it (#4698).

The shape. A model that composes its payload, serializes it, and then lets the
serializer serialize the result emits an `arguments` string holding one key:
``{"arguments": "{\\"file_path\\": \\"…\\"}"}``. The outer object is valid JSON, so
``loop._parse_tool_args_tolerant`` returns it unchanged — the tolerant parser's
repair arms and the ``__parse_error__`` sentinel both fire on a *failed* parse,
and this one does not fail. What the handler receives is therefore
``{arguments: "…"}``, and the outcome depends on nothing but which argument that
handler happens to read first:

  * ``Edit`` reads `file_path` and refuses with `file_path is required`
    (`agent_mcp/builtin_fs.py:1371`), which is why the one call in this window
    that got a useful-looking message got it by luck;
  * ``Bash`` reads ``args.get("command", "")`` and refuses with
    `command (string) is required` (`agent_mcp/builtin_bash.py:238-240`) — a
    message that says nothing about what actually happened, because nothing on
    the path knows;
  * a handler whose defaults are permissive does not refuse at all.

Frequency, measured parse-verified over the 17,964 session files with an mtime
in the 30 days to 2026-11-29: **2 calls in 2 files**. The double-encoded literal
appears in 15 files, but the other 13 are prose and echoes — a substring match
is not a tool call, and that is the trap this scan exists to avoid. Both real
calls are under the key `arguments`, and both are reproduced below from the
bytes in those two files: the 559-char `Edit` and the 388-char `Bash`.

The fix is an unwrap rather than a refusal, for the reason in clause 3 (pinned
in `tests/test_secret_read_deny.py`): every argument-inspecting gate between the
provider response and the handler reads the outer dict, so a refusal-only fix
leaves `secret_read_deny` with zero path candidates on a wrapped read of a
credential root and keeps booking a wrapped call as uncaptioned. Unwrapping at
the parse — upstream of `pop_summary`, the pre-dispatch hooks and MCP dispatch —
makes one dict the thing everything reads.

What this fix deliberately does NOT do: add a schema layer (#1125's owed entry
ruled that NO on 2026-10-19 and `tests/test_required_args.py` pins the
absence), or widen the envelope key set past the three names ever measured
here.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent_mcp import builtin_fs as FS
from app.harness.loop import _commit_tool_calls
from app.harness.tool_schema import (ARGUMENT_ENVELOPE_KEYS,
                                     unwrap_nested_arguments)

# ── The two witnesses, inline ─────────────────────────────────────────────
# Verbatim `function.arguments` strings. The first is call
# `chatcmpl-tool-89adc6e90e29dfa7` in session `20261128_142042_autocode_29f2`
# (tool `Edit`, refused `{"error": "file_path is required"}`); the second is
# call `chatcmpl-tool-859b19e42d1a508c` in session `20261111_113214_review_3b72`
# (tool `Bash`, refused `{"error": "command (string) is required"}`). They are
# copied out rather than read from `~/lloyd-data/sessions/` because those files
# are live session stores, not fixtures — and the first is 1,216,400 bytes, over
# the witness ceiling, so it is the two calls that are the evidence and not the
# files holding them.

EDIT_WITNESS = '{"arguments": "{\\"summary\\": \\"Adding quarantine counting to the node loop\\", \\"file_path\\": \\"/home/alansrobotlab/lloyd-work/SM_20261128_222105/home/lloyd/scripts/automod/predating.py\\", \\"new_string\\": \\"    known = set(predating_files) | touched_tests\\\\n    total = passed = authored = failed = quarantined = 0\\\\n    base_names: dict[str, set[str] | None] = {}\\\\n    predating_hit: set[str] = set()\\", \\"old_string\\": \\"    known = set(predating_files) | touched_tests\\\\n    total = passed = authored = failed = 0\\\\n    predating_hit: set[str] = set()\\"}"}'

BASH_WITNESS = '{"arguments": "{\\"summary\\": \\"Checking nodes that read other doc rows\\", \\"command\\": \\"grep -rn \\\\\\"191\\\\\\\\|NAMED_SYMBOL_UNNAMED_CEILING\\\\\\" tests/*.py | grep -v test_architecture_coverage_doc_claims | head -5; echo \'=== threat-model.md cited by workers source? ===\'; grep -rn \\\\\\"191 anchors\\\\\\\\|gate.py:3553\\\\\\\\|gate.py:2648\\\\\\" workers/ scripts/ 2>/dev/null | head -5; echo done\\"}"}'

#: The four keys the `Edit` witness composed before it was double-encoded, and
#: the destination it named. Asserted against, not assumed.
EDIT_PATH = ("/home/alansrobotlab/lloyd-work/SM_20261128_222105/home/lloyd"
             "/scripts/automod/predating.py")
EDIT_OLD = ('    known = set(predating_files) | touched_tests\n'
            '    total = passed = authored = failed = 0\n'
            '    predating_hit: set[str] = set()')
EDIT_NEW = EDIT_OLD.replace("failed = 0", "failed = quarantined = 0").replace(
    "    predating_hit: set[str] = set()",
    "    base_names: dict[str, set[str] | None] = {}\n"
    "    predating_hit: set[str] = set()")
BASH_COMMAND = (
    'grep -rn "191\\|NAMED_SYMBOL_UNNAMED_CEILING" tests/*.py | grep -v '
    'test_architecture_coverage_doc_claims | head -5; echo '
    "'=== threat-model.md cited by workers source? ==='; grep -rn "
    '"191 anchors\\|gate.py:3553\\|gate.py:2648" workers/ scripts/ '
    "2>/dev/null | head -5; echo done")


def _acc(name: str, raw: str, call_id: str = "call_test_1") -> dict[int, dict]:
    """One accumulated stream fragment, as `_commit_tool_calls` receives it."""
    return {0: {"id": call_id, "call_id": call_id, "type": "function",
                "function": {"name": name, "arguments": raw}}}


def _commit(name: str, raw: str, summary_tools: set[str] | None = None):
    return _commit_tool_calls(_acc(name, raw), summary_tools=summary_tools)[0]


# ── The witnesses are the witnesses ───────────────────────────────────────

def test_the_two_inline_witnesses_are_the_measured_length_and_shape():
    """559 and 388 chars, one key each, and that key holds a JSON object.

    These figures are the ones the item quotes, so the fixtures are pinned to
    them: a transcription slip here changes the character count long before it
    changes behaviour, and a "reproduction" that is 560 chars is a different
    call. The two lengths are also what make the pair a pair — the inner string
    of each is itself valid JSON, which is the whole reason the parse-failure
    path never sees either.
    """
    assert len(EDIT_WITNESS) == 559, len(EDIT_WITNESS)
    assert len(BASH_WITNESS) == 388, len(BASH_WITNESS)
    for raw in (EDIT_WITNESS, BASH_WITNESS):
        outer = json.loads(raw)
        assert len(outer) == 1, outer.keys()
        (key, inner), = outer.items()
        assert key in ARGUMENT_ENVELOPE_KEYS
        assert isinstance(json.loads(inner), dict)


def test_the_envelope_key_set_is_the_three_measured_names():
    """`arguments`, `input`, `params` — in that order, and nothing else.

    The set is closed on purpose. Both witnesses in 30 days arrived under
    `arguments`; `input` and `params` are the other two words a serializer's own
    parameter goes by. A wider set is a decision the post-landing count makes
    (#4698's owed check), not a defensive default: every name added is a shape
    that stops reaching a handler as written, so it has to be a shape that was
    observed.
    """
    assert ARGUMENT_ENVELOPE_KEYS == ("arguments", "input", "params")


# ── Clause 1: the inner dict is what the handler is handed ────────────────

def test_the_edit_witness_dispatches_all_four_of_its_own_keys():
    """The 559-char call reaches dispatch with its destination and both strings.

    Nothing is dropped and nothing is invented: `file_path` is the round
    worktree path the model named, and `old_string`/`new_string` are its exact
    values. Before the unwrap the dispatched dict was `{arguments: "<559 chars>"}`
    — one key, and none of these four — so every assertion below is the
    regression, not a description of the fix.
    """
    tc = _commit("Edit", EDIT_WITNESS)
    args = tc["_args_dict"]
    assert "arguments" not in args, list(args)
    assert args["file_path"] == EDIT_PATH
    assert args["old_string"] == EDIT_OLD
    assert args["new_string"] == EDIT_NEW
    assert args["summary"] == "Adding quarantine counting to the node loop"


def test_the_edit_witness_clears_the_handlers_required_argument_guard():
    """Across the `call_tool` seam the same payload performs its edit.

    Not a refusal to check: the witness names a round worktree that no longer
    exists, so only its path is redirected — into a file whose contents are the
    witness's own `old_string`. What the handler then answers is
    `'Edited … (1 replacement)'`, and the point of the node is the pair of
    things that cannot both be true of the pre-fix dict: it either carries
    `file_path`, `old_string` and `new_string` with real values, or `_edit`
    answers `file_path is required` / `old_string is required`
    (`agent_mcp/builtin_fs.py:1371,1395`). Dispatching the envelope took the
    second branch; this asserts the first.
    """
    args = dict(_commit("Edit", EDIT_WITNESS)["_args_dict"])
    args.pop("summary", None)
    target = Path("/tmp") / "nested-arguments-edit-witness.py"
    FS.reset_read_records()
    try:
        args["file_path"] = str(target)
        target.write_text(EDIT_OLD, encoding="utf-8")
        res = asyncio.run(FS.call_tool("Edit", args))
    finally:
        FS.reset_read_records()
        target.unlink(missing_ok=True)
    # `call_tool` answers a `CallToolResult`, and an Edit of a Python file
    # appends the post-edit diagnostics to the text — so the text is the first
    # content part, not the whole object.
    text = res.content[0].text
    assert "is required" not in text, text
    assert "1 replacement" in text, text
    assert not res.is_error, text


def test_the_bash_witness_dispatches_a_command_the_guard_accepts():
    """The 388-char call arrives with a non-empty `command` string.

    `agent_mcp/builtin_bash.py:238-240` reads ``args.get("command", "")`` and
    refuses when the result is falsy or not a string, so this assertion is that
    guard's condition evaluated from the dispatched dict — the handler itself is
    not run, because a test that executes a witness's `grep` over the tree is a
    test that depends on the tree. The second half of the node is the pre-fix
    state: applying that same read to the envelope yields `""`, which is exactly
    the value the guard refuses, and that is why the real call was answered
    `command (string) is required`.
    """
    args = _commit("Bash", BASH_WITNESS)["_args_dict"]
    assert args.get("command", "") == BASH_COMMAND
    assert isinstance(args["command"], str) and args["command"]

    envelope = json.loads(BASH_WITNESS)
    assert envelope.get("command", "") == ""


def test_the_caption_inside_the_envelope_is_lifted_like_a_normal_call():
    """`pop_summary` runs on the inner dict, so `_summary` is the model's caption.

    The unwrap is placed before the lift for this reason. On the pre-fix order
    the caption was inside the string the lift never opened, so
    `_account_captions` booked the call as uncaptioned and appended the
    `[harness] That call carried no summary` line — telling the model something
    false about a call that had named its work.
    """
    tc = _commit("Edit", EDIT_WITNESS, summary_tools={"Edit"})
    assert tc["_summary"] == "Adding quarantine counting to the node loop"
    assert "summary" not in tc["_args_dict"], list(tc["_args_dict"])
    assert tc["_args_dict"]["file_path"] == EDIT_PATH


# ── Clause 2: single-level, shape-gated, and otherwise invisible ──────────

@pytest.mark.parametrize("args", [
    # Two keys: the payload is not recoverable, so it is not ours to guess.
    {"arguments": '{"command": "ls"}', "file_path": "/tmp/x"},
    # One key, but not one of the three names.
    {"path": '{"file_path": "/tmp/x"}'},
    {"file_path": '{"file_path": "/tmp/x"}'},
    # The envelope name with a value that is not a serialized object.
    {"arguments": "grep -rn foo | head -5"},
    {"arguments": ""},
    {"arguments": "[1, 2]"},
    {"arguments": '"just a string"'},
    {"arguments": "5"},
    {"arguments": None},
    {"input": 7},
], ids=["two-keys", "other-key-path", "other-key-file-path", "inner-not-json",
        "inner-empty", "inner-array", "inner-string", "inner-int",
        "inner-none", "input-int"])
def test_every_other_shape_is_returned_as_the_same_dict(args):
    """Nothing added, dropped or renamed — the same object, unchanged.

    Identity, not equality: a pass-through that copies could still be a pass-
    through that later mutation sees, and the clause is that the call dispatches
    exactly as it does today. A wrapped `Bash` whose inner string is plain shell
    (`inner-not-json`) is the case the contract names: it dispatches as
    `{arguments: 'grep -rn foo | head -5'}` with one key, because guessing which
    of several keys is the envelope is the guess this fix refuses to make.
    """
    before = dict(args)
    out, key = unwrap_nested_arguments(args)
    assert out is args
    assert out == before
    assert key == ""


def test_unwrapping_is_single_level():
    """An envelope inside an envelope unwraps once.

    The result is the inner envelope as a value — `{arguments: '{"command": …}'}`
    — which still names a serialized call and is refused by the handler that
    receives it. Recursing would make this a decoder with no bound on what it
    unwraps, and the measured corpus holds exactly one level: both witnesses are
    one deep.
    """
    inner = json.dumps({"command": "echo hi"})
    outer = {"arguments": json.dumps({"arguments": inner})}
    out, key = unwrap_nested_arguments(outer)
    assert key == "arguments"
    assert out == {"arguments": inner}
    assert out is not outer


def test_an_unwrapped_dict_is_a_new_object_the_caller_may_mutate():
    """The envelope dict the loop still holds is not the dispatched dict.

    `_commit_tool_calls` hands `_args_dict` on and `_assistant_message_for_history`
    strips it, while `arguments` keeps the model's own bytes; if the unwrap
    returned the same object, adding or popping a key would silently rewrite the
    outer shape too.
    """
    outer = {"arguments": '{"command": "echo hi"}'}
    out, key = unwrap_nested_arguments(outer)
    assert key == "arguments" and out is not outer
    out["extra"] = 1
    assert list(outer) == ["arguments"]


# ── Clause 5: the shape is countable without a per-tool counter ───────────

LOOP_LOGGER = "lloyd-harness-loop"


def _unwrap_lines(caplog):
    return [r.getMessage() for r in caplog.records if "nested under" in r.getMessage()]


@pytest.mark.parametrize("name,raw", [
    ("Edit", EDIT_WITNESS),
    ("Bash", BASH_WITNESS),
])
def test_each_unwrap_is_logged_once_naming_the_tool_and_the_key(
        name, raw, caplog):
    """One INFO line per unwrapped call, naming both facts a census needs.

    The census is the point of the line, and it is what replaces the per-tool
    failure counter this item declined twice: a later window counts the shape by
    grepping this line and reads the tool and the envelope key out of it, so the
    message has to carry them and carry them once. One, not twice — a log that
    repeats is a census that double-counts.
    """
    with caplog.at_level(logging.INFO, logger=LOOP_LOGGER):
        _commit(name, raw)
    lines = _unwrap_lines(caplog)
    assert len(lines) == 1, lines
    assert name in lines[0], lines[0]
    assert "'arguments'" in lines[0], lines[0]


def test_a_pass_through_call_logs_no_unwrap(caplog):
    """The line is an unwrap counter, not a call counter.

    A wrapped `Bash` whose payload is not JSON, and an ordinary call, are the two
    ways this fires zero — and both must, or the count a later census reads is
    the number of tool calls and the shape stops being measurable.
    """
    with caplog.at_level(logging.INFO, logger=LOOP_LOGGER):
        _commit("Bash", '{"arguments": "grep -rn foo | head -5"}')
        _commit("Read", '{"file_path": "/tmp/x", "summary": "Reading x"}')
    assert _unwrap_lines(caplog) == []


def test_a_wrapped_parse_error_is_left_as_a_parse_error():
    """The two failure paths do not compose into a third.

    A `__parse_error__` sentinel dict is multi-key, so the shape gate never sees
    it as an envelope: the dispatcher's existing parse-failure text is what the
    model gets, and the unwrap stays out of the way of the one mechanism that
    already knows how to explain a bad call.
    """
    tc = _commit("Edit", '{"file_path": "/tmp/x"')
    assert tc["_args_dict"]["__parse_error__"] is True
    assert unwrap_nested_arguments(tc["_args_dict"])[1] == ""
