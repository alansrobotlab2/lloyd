"""The one reading of an unusable MCP tool surface (#4920).

A scheduled run whose EVERY tool call came back ``server '<name>' not open`` was
not a task that failed: it was a dispatch that reached a turn with no working
tools. The shape is ``run_scheduled-task_20261206_130217_7598a3`` (task #94,
referential integrity ledger, 2026-12-06T13:02:17Z): 13.7 s, 2 turns, two calls
(``mcp__lloyd__autonomy_get_task``, ``mcp__lloyd__vault_read``), both results
reading ``server 'lloyd' not open``, terminal text ``Task #94 did not run.``
That run was recorded ``status: success``, ``tool_errors: 2``,
``silent_failure_indicators: 0``, graded ``graded_fail`` score 0.5, and the task
was charged ``false_completion_rate`` 0.1429 — above #623's 10% bar — for a
night it produced nothing.

Three guards exist and none of them reaches this shape, which is why the run has
to classify itself:

* the loop's toolless-turn guard (``app/harness/loop.py`` ``ToolDiscoveryError``)
  fires only when NO server advertised any tool. That catalog advertised
  plenty, so the turn went to the model;
* ``_failure_kind_of`` (``app/autonomy.py``) is reached only through a RAISED
  exception — the #1807 fix covered ``ToolDiscoveryError`` — and this turn
  raised none. The model answered in prose, so there was no ``failure_kind`` at
  all, only ``status: success``;
* the silent-failure detector greps the agent's PROSE for indicator phrases.
  Its own comment at the ``EXIT_SENTINEL_RE`` block in ``app/autonomy.py`` says
  the same thing about script exits: scanning TOOL RESULTS is what works, and
  ``tool_errors`` is already in hand at the record site.

So the predicate is the two facts the runner already holds: how many tool
results came back clean, and what every erroring result said. Stdlib only, so
the runner, ``scripts/autonomy/regrade_runs.py``, ``app/run_acceptance.py``'s
rate and the health rollup all read ONE predicate instead of each keeping a
copy of the rule — a counting guard whose sides are computed twice is the
failure mode this file keeps being asked to avoid.

The marker is a fact about the surface, never a verdict about the task: it
changes no status, no retry, no schedule. What it changes is the denominator of
``false_completion_rate``, so a night the box could not dispatch reads as a
night the box could not dispatch.
"""

from __future__ import annotations

import re

#: The key the marker rides on, in the run record's front matter and in
#: ``runs.meta_json``. Named here so the writer, the regrade script, the rate
#: query and the health rollup cannot spell it four ways.
TOOL_SURFACE_KEY = "tool_surface_unavailable"

#: What the MCP pool answers when a namespaced call names a server it has not
#: opened: ``MCPPool.call_tool`` raises ``ToolDispatchError(name, f"server
#: {server_name!r} not open")`` (``app/harness/mcp_pool.py``), and the harness
#: hands that to the model as an error tool result whose text is the tool name,
#: a colon, then that message —
#: ``mcp__lloyd__vault_read: server 'lloyd' not open``.
#:
#: Searched, not anchored: the result text is prefixed by the tool name, and the
#: server name is the quoted span in the middle of it.
SERVER_NOT_OPEN_RE = re.compile(r"server '(?P<server>[^']*)' not open")


def unusable_tool_surface(tool_errors: list[str],
                          results_succeeded: int) -> list[str] | None:
    """Server names, when this run's whole tool surface was dead; else ``None``.

    ``tool_errors`` is the runner's list of erroring tool-result texts (the same
    list that becomes ``tool_errors:`` on the record and the ``## ⚠ Tool/script
    errors`` section); ``results_succeeded`` counts the tool results that came
    back without ``is_error``.

    ``None`` — NOT the marker — whenever the run is not evidence of a dead
    surface:

    * ``results_succeeded`` is non-zero. One clean result means the surface
      answered at least once, and a run that got an answer and still failed its
      acceptance checks is exactly the row #623's bar exists to catch: it keeps
      counting, unchanged, whatever else errored.
    * ``tool_errors`` is empty. A run that made no tool call at all says nothing
      about a server; that is the empty-response path's business
      (``_INFRA_EMPTY_MAX_SECONDS``), not this marker's.
    * any error text is not a not-open refusal. A run whose calls returned a
      mix — one policy refusal, one traceback, one dead server — had a surface
      that could answer it, and the other shapes each have their own reader
      (``script_alarm``, ``silent_failure_indicators``).

    The whole list must match, so "at least one tool call was attempted and
    every one of them was refused" is the only way to be marked.
    """
    if results_succeeded or not tool_errors:
        return None
    servers: set[str] = set()
    for text in tool_errors:
        match = SERVER_NOT_OPEN_RE.search(text or "")
        if not match:
            return None
        servers.add(match.group("server"))
    return sorted(servers)
