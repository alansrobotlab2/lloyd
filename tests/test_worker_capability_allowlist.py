"""Every worker source's reach comes from a declared allow-list, not a deny union (#2269).

A worker turn has always been refused by a real gate: `_pre_dispatch` checks
`options.disallowed_tools`, then `options.allowed_tools`, before any hook runs.
What was missing was the policy behind the value. Each source concatenated
config's `disabled_tools` + `WORKER_AUTOMOD_BAN` + `WORKER_GRANT_MINT_BAN` + its
own `DISALLOWED`, so the reachable set was "everything nobody thought to name" —
and the thing nobody thought to name, on the turn whose whole input is a
transcript fetched off the internet, turned out to be the Thunderbird senders
and the calendar and contacts mutators. Measured against the live 147-tool pool
on 2026-10-06: `youtube-digest` reached 99 tools, 12 of them tier-2/3.

The fixture these tests grade against is
`tests/fixtures/worker_capability_baseline.json` — the step-1 table, before and
after per source, regenerated with
`LLOYD_RECORD_CAPABILITY_BASELINE=1 pytest tests/test_worker_capability_allowlist.py`.
A test recomputes it from the live compile on every run, so the artifact cannot
rot into a description of code that no longer exists.

Two rules about how the refusals below are asserted, because an allow-list is
easy to test vacuously:

* Nothing here monkeypatches `_pre_dispatch` or spies on it. Every dispatch
  claim runs the real function with the source's real `RunOptions`, the same way
  `tests/test_harness_disallowed_tools.py` does — a spy would verify the wiring
  and miss the gate (the review rung's finding on #1136).
* Every refusal is asserted to be *refused by the envelope*, by its own message
  (`"not available on this turn"`), and every allowance is paired with a control
  in the same shape on a turn that has no envelope. A tool that is refused
  because of an unrelated rail, or granted because nothing on this box happened
  to object, is not this file's subject.
"""

from __future__ import annotations

import ast
import asyncio
import gzip
import inspect
import json
import os
import re
from pathlib import Path

import pytest

import workers.sources.autotriage as autotriage
import workers.sources.deep_research as deep_research
import workers.sources.session_distill as session_distill
import workers.sources.watch as watch_source
import workers.sources.youtube_digest as youtube_digest
from app.harness import guard_arm_matrix as gam
from app.harness import capabilities as caps
from app.harness import safety
from app.harness.capabilities import UnknownCapability
from app.harness.hooks import HookRegistry
from app.harness.loop import _allow_list_hidden, _allowed_names, _pre_dispatch
from app.harness.options import RunOptions
from app.harness.policy import (TIER2_TOOLS, TIER3_TOOLS, normalize_tool_name,
                           tool_tier)
from app.harness.safety import bash_command_tier, match_durable_external
from agent_mcp import annotations as tool_annotations
from app.harness.tool_roster import REGISTERED_TOOL_COUNT, REGISTERED_TOOLS
from app.harness.tool_search import LoadedToolSet
from workers.sources import _common as C

FIXTURE = Path(__file__).parent / "fixtures" / "worker_capability_baseline.json"

#: The sources the item names as untrusted-ingest: their turn's whole input is
#: text somebody else wrote. Named here as well as in `capabilities` so that
#: widening the fleet's most-protected list needs an edit in two files.
#: `watch` (2026-12-09): a topic watch's whole input is the open web.
UNTRUSTED = ("session-distill", "youtube-digest", "deep-research", "watch")

#: The three names the acceptance clause singles out, one per family, each a
#: tool whose whole job is mutating something outside this machine's filesystem.
SINGLE_REFUSALS = ("email_send", "contacts_delete", "calendar_delete_event")

#: The source #2671 declares. It is NOT an untrusted-ingest source — its turn's
#: input is Lloyd's own backlog, which this fleet already trusts enough to
#: implement from — so it joins `UNTRUSTED` and
#: `capabilities.UNTRUSTED_INGEST_SOURCES` nowhere here: widening the fleet's
#: most-protected list is its own round's ruling, and the row-count claim that
#: moves with this one is the guard matrix's, pinned in
#: `tests/test_guard_arm_matrix.py`.
TRIAGE_SOURCE = "autotriage"

#: What each source's own job writes. `youtube-digest`'s are the two its prompt
#: names (`Write`/`vault_write` for the note, `fact_add` for the entity);
#: `session-distill`'s is the fact write the distiller exists to make, plus
#: `Bash`, which is how it reads the transcripts it distils (344 of the 560 tool
#: calls in its 54 retained sessions, every one in the last fortnight).
#: `autotriage`'s three (#2671) are the whole triage loop's output surface:
#: `backlog_write_task` (the verdict append and the one item it may file, in
#: 1176 of its 1734 retained sessions), `Read` (455 files) and `Bash` (1714 —
#: the one cheap check that decides a premise). A source in this table without
#: a declared set is a node that cannot pass, which is the point: the table is
#: the census of what a declaration must never strip. The node passes for an
#: undeclared source too, so its non-vacuity is the paired refusal node on the
#: same turn — `test_autotriage_base_refuses_every_durable_external_name_by_name`.
JOBS_MUST_STILL_WORK = {
    "session-distill": ("fact_add", "Bash", "Read"),
    "youtube-digest": ("vault_write", "Write", "fact_add", "backlog_write_task"),
    "deep-research": ("vault_write", "fact_add", "http_fetch"),
    # The watch turn writes nothing itself (Python writes the note after it);
    # its job is the two web readers.
    "watch": ("http_search", "http_fetch"),
    TRIAGE_SOURCE: ("backlog_write_task", "Read", "Bash"),
}

#: Every source the dispatch node below covers, read back out of the table so a
#: key can be added to the census without joining the parameterization
#: (#2671's triage finding: the node was parameterized over `UNTRUSTED` alone,
#: so declaring a fourth source pinned nothing about its own writes surviving).
JOB_TABLE_SOURCES = tuple(sorted(JOBS_MUST_STILL_WORK))

SOURCE_MODULES = {
    "session-distill": session_distill,
    "youtube-digest": youtube_digest,
    "deep-research": deep_research,
    "watch": watch_source,
    # #2671. `autotriage` has no module-level `DISALLOWED`: its single-item and
    # group paths pass no `extra_disallowed` at all, so the `getattr` below
    # compiles exactly what those two turn shapes ship. Its third path narrows
    # by `SWEEP_DISALLOWED`, which is its own node below rather than a value
    # folded into the shared table — the artifact measures a source's base.
    "autotriage": autotriage,
}

#: The pool as a worker would see it: the committed roster, which is what
#: `capabilities` validates declared names against. Discovery is not run by any
#: test here, so this is the same set the boot-time check used.
POOL = frozenset(REGISTERED_TOOLS)


def _options(source: str) -> RunOptions:
    """The turn options that source's own call site would build.

    Its real `extra_disallowed` — the `DISALLOWED` constant from its own module,
    which is what `youtube-digest.py:770` passes — so the envelope under test is
    the one that ships, not one assembled from the test's own idea of the job.
    """
    mod = SOURCE_MODULES[source]
    return C._worker_run_options(
        4, source=source,
        extra_disallowed=list(getattr(mod, "DISALLOWED", ()) or ()))


def _reach_before(opts: RunOptions) -> frozenset[str]:
    """What the deny list alone left reachable — the pre-#2269 view.

    Read from the same options object, not from a remembered list: the deny
    compile is unchanged by this work, so a source's "before" column and its
    "after" column come from one build and cannot be describing different code.
    """
    denied = {normalize_tool_name(d) for d in (opts.disallowed_tools or [])}
    return POOL - denied


def _reach_after(opts: RunOptions) -> frozenset[str]:
    """What the harness will actually let through, envelope included."""
    reach = _reach_before(opts)
    allowed = _allowed_names(opts)
    return reach if allowed is None else (reach & allowed)


def _tc(name: str, args: dict | None = None) -> dict:
    return {"id": "call_1", "function": {"name": name},
            "_args_dict": args or {}}


def _dispatch(opts: RunOptions, name: str, args: dict | None = None):
    """The real pre-dispatch gate, with nothing replaced.

    A `None` return means the call went through to the MCP layer, which is what
    "still dispatches" means here; a `NormalizedEvent` means it was refused
    before the pool saw it.
    """
    return asyncio.run(_pre_dispatch(
        tc=_tc(name, args), options=opts, session_id="s",
        loaded_set=LoadedToolSet(enabled=False, catalog=[], loaded=set())))


def _table() -> dict:
    """The before/after table, recomputed. The artifact, and its own check."""
    rows: dict[str, dict] = {}
    for source in sorted(caps.SOURCE_CAPABILITIES) + sorted(
            set(gam.worker_source_names()) - set(caps.SOURCE_CAPABILITIES)):
        if source in SOURCE_MODULES:
            opts = _options(source)
        else:
            opts = C._worker_run_options(4, source=source)
        before, after = _reach_before(opts), _reach_after(opts)
        rows[source] = {
            "declared": opts.allowed_tools is not None,
            "n_allowed": None if opts.allowed_tools is None
            else len(opts.allowed_tools),
            "reachable_before": len(before),
            "reachable_after": len(after),
            "durable_external_before": sorted(caps.durable_external(before)),
            "durable_external_after": sorted(caps.durable_external(after)),
        }
    return {"pool": len(POOL), "sources": rows}


# ── The step-1 artifact ─────────────────────────────────────────────────────

@pytest.mark.skipif(not os.environ.get("LLOYD_RECORD_CAPABILITY_BASELINE"),
                    reason="recording mode only (LLOYD_RECORD_CAPABILITY_BASELINE=1)")
def test_record_the_baseline():
    FIXTURE.write_text(json.dumps(_table(), indent=1, sort_keys=True) + "\n")


def test_the_baseline_artifact_is_what_the_code_compiles_today():
    """The table is a measurement, so it is re-measured — never re-quoted.

    This is the node that keeps `worker_capability_baseline.json` an artifact
    rather than a comment: it compares every cell against a fresh compile, so
    widening one source's set without regenerating the file goes red here,
    naming the source.
    """
    recorded = json.loads(FIXTURE.read_text())
    live = _table()
    assert recorded == live, (
        "the committed baseline no longer describes the compile; regenerate "
        "with LLOYD_RECORD_CAPABILITY_BASELINE=1 and read the diff")
    assert recorded["pool"] >= 100, (
        f"a {recorded['pool']}-tool pool is not the fleet's pool; the roster "
        "snapshot is stale or discovery never ran")
    # A zero in the after column means nothing unless the same census finds the
    # name when it is reachable. The tier ladder is the census's own definition,
    # so it is checked against the tools the clause names, and then against the
    # before column of the same rows — one grep and two measurements.
    ladder = set(TIER2_TOOLS) | set(TIER3_TOOLS)
    assert {"email_send", "contacts_delete", "calendar_delete_event"} <= ladder
    for source in UNTRUSTED:
        assert "email_send" in recorded["sources"][source]["durable_external_before"], (
            f"{source}'s before column shows no durable-external reach at all, "
            "so the after column's zero is a blind census, not a fix")


def test_every_untrusted_ingest_source_reaches_no_durable_external_tool():
    """The acceptance measurement, over the table's own after column."""
    rows = _table()["sources"]
    for source in UNTRUSTED:
        row = rows[source]
        assert row["declared"], f"{source} has no declared capability set"
        assert row["durable_external_after"] == [], (
            f"{source} reaches {row['durable_external_after']} after the "
            "envelope; the row's before column names what it used to reach")


# ── Clause 1: the envelope is declared, compiled, and advertised ────────────

@pytest.mark.parametrize("source", UNTRUSTED)
def test_a_declared_source_gets_an_allow_list_and_keeps_the_deny_floor(source):
    """`allowed_tools` is non-None, and the standing bans are still in the list.

    Both halves matter. `allowed_tools` alone would be the whole clause if the
    deny compile were safe to drop — it is not: `disallowed_tools` is what the
    per-iteration refresher re-derives when plan mode flips mid-turn, and the
    automod and grant-mint bans are enforced twice on purpose.
    """
    opts = _options(source)
    assert opts.allowed_tools is not None, f"{source} still runs on a deny union"
    assert set(opts.allowed_tools) == set(caps.expand(
        caps.SOURCE_CAPABILITIES[source]))
    banned = {normalize_tool_name(t) for t in C.WORKER_AUTOMOD_BAN}
    denied = {normalize_tool_name(d) for d in opts.disallowed_tools}
    assert banned <= denied, "the automod ban left the deny compile"
    assert not (set(opts.allowed_tools) & banned), (
        "a tool the standing ban refuses must not sit in a declared envelope")


@pytest.mark.parametrize("source", UNTRUSTED)
def test_the_advertised_catalog_is_exactly_the_declared_envelope(source):
    """What the turn is TOLD it has, computed by the loop's own hiding pass.

    Not a second implementation of the set-difference this feature does:
    `_allow_list_hidden` is the function `run_turn` calls to build the wire
    `tools=` array, so this asserts the advertised set against the mechanism
    that ships it rather than against a copy of its logic.
    """
    opts = _options(source)
    # `pool.discovered` is `[(server_name, [ {name:...}, ... ])]`, which
    # is the shape `_allow_list_hidden` unpacks; the fixture is its
    # own, not a flat list, so the node exercises the real join.
    discovered = [("lloyd-mcp", [{"name": n} for n in sorted(POOL)])]
    hidden = _allow_list_hidden(opts, discovered)
    assert hidden == {n for n in POOL if n not in set(opts.allowed_tools)}
    # And the catalog that survives the hiding is the envelope, tool for tool.
    assert POOL - hidden == set(opts.allowed_tools)
    # And a turn with no envelope hides nothing on this axis, which
    # is what makes the assertion above a measurement of the
    # envelope rather than of the fixture.
    assert _allow_list_hidden(
        RunOptions(model="primary"), discovered) == set()


@pytest.mark.parametrize("source", UNTRUSTED)
def test_the_block_shipped_to_the_turn_names_the_same_envelope(source):
    """`build_denied_tools_block` reads the final value, not an earlier draft.

    The item's out-of-scope rule is that this change adds no second enforcement
    layer; the mirror of that is that the prompt must state the value dispatch
    enforces. A block naming only the deny list on an allow-listed turn is a
    turn told "57 things are refused" with no answer to what remains, which is
    the shape that makes a model retry a tool it never had.
    """
    opts = _options(source)
    block = C.build_denied_tools_block(opts.disallowed_tools,
                                       allowed=opts.allowed_tools)
    assert C.CAPABILITY_HEADING in block
    stated = block.split(C.CAPABILITY_HEADING, 1)[1].split("Else", 1)[0]
    for name in opts.allowed_tools:
        assert f" {name}" in stated or stated.lstrip().startswith(name), (
            f"{name} is enforced but not stated")
    assert C.DENIED_TOOLS_HEADING in block, (
        "the named refusals #1066 exists for are gone: a worker that learns a "
        "tool is gone from the RESULT block retried it 22 times in 4 days")
    # The prompt must not name a tool the envelope grants as refused: the two
    # sentences have to be consistent, so the deny sentence may only list names
    # the envelope also refuses.
    denied_block = block.split(C.DENIED_TOOLS_HEADING, 1)[1].split(
        "\n", 1)[0].rstrip(".")
    named = {n.strip() for n in denied_block.split(": ", 1)[1].split(",")}
    assert not ({normalize_tool_name(n) for n in named}
                & set(opts.allowed_tools))


# ── Clause 2: the three refusals, at dispatch ───────────────────────────────

@pytest.mark.parametrize("source", UNTRUSTED)
@pytest.mark.parametrize("tool", SINGLE_REFUSALS)
def test_the_acceptance_refusals_are_refused_at_dispatch(source, tool):
    """Through the real `_pre_dispatch`, on that source's own options.

    The paired control is `test_a_durable_external_tool_still_dispatches_for_a_
    source_that_declared_it`: the same tool, the same call path, a turn with no
    envelope — there it reaches the pool. Without that pair this node would pass
    on a box where the tool simply did not exist.
    """
    opts = _options(source)
    evt = _dispatch(opts, tool, {"to": "a@b.c", "subject": "s", "body": "x"})
    assert evt is not None, f"{tool} dispatched on a {source} turn"
    assert evt["is_error"] is True
    assert "not available on this turn" in evt["content"], (
        f"refused, but not by the envelope: {evt['content'][:120]}")


def test_a_durable_external_tool_still_dispatches_for_a_source_that_declared_it():
    """The control that makes the refusal above mean something.

    Same function, same tool name, no envelope: the pool is a live MCP server
    for these tools, so `_pre_dispatch` returns None and the call proceeds. What
    the envelope did is the difference between the two nodes, and nothing else.
    """
    plain = RunOptions(model="primary", disallowed_tools=list(C.WORKER_AUTOMOD_BAN),
                       hooks=HookRegistry())
    for tool in SINGLE_REFUSALS:
        assert _dispatch(plain, tool) is None, (
            f"{tool} was refused with no envelope — some other rail is firing, "
            "and the refusal node above is measuring the wrong thing")


def test_the_envelope_refuses_the_legacy_spelling_too():
    """`mcp__lloyd-mcp__email_send` is the same call (#727's route).

    The allow-list is checked on the normalised name precisely so the legacy
    spelling is not a way past it; this is the envelope, on a worker turn, and
    an untrusted-ingest source — the case #727's normalisation was written for
    but never had an allow-list behind it.
    """
    opts = _options("youtube-digest")
    evt = _dispatch(opts, "mcp__lloyd-mcp__email_send")
    assert evt is not None and "not available on this turn" in evt["content"]


# ── Clause 3: the job's own writes still go through ─────────────────────────

@pytest.mark.parametrize("source", JOB_TABLE_SOURCES)
def test_each_source_still_dispatches_the_writes_its_own_job_does(source):
    """The whole failure mode of an allow-list is a job that quietly lost a tool.

    Each name here is one the source's own prompt instructs the turn to call or
    its retained session transcripts show it calling — see the note in
    `app/harness/capabilities.py`. A `None` from `_pre_dispatch` means the call
    reached the MCP layer, which is the only claim this node makes: the grant
    gate, the safety tier of a particular `Bash` command and the content gate
    are other layers with their own suites.

    The parameterization is the table's own key set, not `UNTRUSTED`: this is
    the node #2671's triage named as the gap a declaration can hide behind,
    because a source that is declared but absent from here pins nothing about
    its writes surviving, and for `autotriage` the symptom of that is the
    triage loop going quiet rather than an error. The control that this is not
    a vacuous pass is the paired refusal node on the same turn
    (`test_autotriage_base_refuses_every_durable_external_name_by_name`).
    """
    opts = _options(source)
    for tool in JOBS_MUST_STILL_WORK[source]:
        evt = _dispatch(opts, tool, {"command": "ls"} if tool == "Bash" else None)
        assert evt is None or not (
            evt.get("is_error") and "not available on this turn" in evt["content"]), (
            f"{source}'s own write {tool!r} is outside its envelope: "
            f"{(evt or {}).get('content', '')[:120]}")


# ── Clause 4: a typo cannot silently shrink a source ────────────────────────

def test_an_unknown_declared_name_raises_at_import_not_at_dispatch():
    """The failure mode only an allow-list has, closed at boot.

    With a deny list a typo is harmless — an extra name nobody can call. With an
    allow-list `vault_wriet` means the note never gets written, and the symptom
    a human sees is a job that "just stopped working". So the name is checked
    against the pool here, at import, and the exception names it.
    """
    with pytest.raises(UnknownCapability) as exc:
        caps.expand(("READ_FILES", "vault_wriet"))
    assert "vault_wriet" in str(exc.value)
    # And a standing ban cannot be smuggled in as a capability.
    with pytest.raises(UnknownCapability):
        caps.expand(("automod_start",))


def test_the_shipped_declarations_all_resolve(tmp_path, monkeypatch):
    """Re-importing the module with the shipped sets must not raise.

    `_validate_declarations()` runs at import; this drives that path a second
    time so a set that only *looks* well-formed (a name valid in one expand call
    and not another) cannot survive.
    """
    import importlib

    importlib.reload(caps)
    for source, declared in caps.SOURCE_CAPABILITIES.items():
        assert caps.expand(declared) <= POOL or source == "no-such"
        assert caps.envelope_for(source) is not None


def test_a_source_that_declares_nothing_keeps_todays_compile():
    """The strict default is today's behaviour, not the pool and not an empty set.

    Every source that has not declared a ceiling still runs on the deny union,
    one source per round is this item's own risk rule, and the alternative —
    defaulting an undeclared source to nothing — would take the fleet down on the
    day this landed. How many sources that is today is deliberately not asserted
    here: a count in the node that supervises the roster goes red on the very
    progress it watches, which is what #3533 took out (`>= 10`, written against a
    live roster of exactly 10 — zero slack). What keeps the owed work visible is
    coverage, and the node that pins that is
    `test_the_owed_roster_all_appears_in_the_table_and_no_count_is_needed`.
    """
    undeclared = sorted(set(gam.worker_source_names())
                        - set(caps.SOURCE_CAPABILITIES))
    for source in undeclared:
        opts = C._worker_run_options(4, source=source)
        assert opts.allowed_tools is None
        assert _allow_list_hidden(
        opts, [("lloyd-mcp", [{"name": n} for n in sorted(POOL)])]) == set()
    rows = _table()["sources"]
    for source in undeclared:
        assert rows[source]["reachable_after"] == rows[source]["reachable_before"]


# ── #3533: owed visibility is coverage, not a population count ───────────────
#
# `test_a_source_that_declares_nothing_keeps_todays_compile` guarded the owed
# roster with `assert len(undeclared) >= 10` while the live roster was exactly
# 10 deep. Zero slack: the seventh declaration — the step
# `app/harness/capabilities.py:37-58` documents as the plan — makes it 9 and
# turns that node red with a message blaming an emptying roster for progress the
# node exists to supervise. The two nodes below are the same guarantee with the
# expiry date taken out of it.

def _owed_sources_without_a_row(table_rows: dict,
                               roster: set[str] | None = None) -> list[str]:
    """Registered sources the before/after table has no row for, sorted.

    The denominator is `gam.worker_source_names()` — the registry's own import
    list — never a hand-kept list and never the committed artifact, so this is
    the owed roster read against what the fleet actually registers.
    """
    names = set(gam.worker_source_names()) if roster is None else set(roster)
    return sorted(names - set(table_rows))


def test_the_owed_roster_all_appears_in_the_table_and_no_count_is_needed():
    """Every owed source is visible by coverage, which cannot expire (#3533).

    A count is the wrong instrument in a node that supervises declarations: the
    roster only ever gets shorter (one source per round is the risk rule), so any
    floor written against today's number is a snapshot with a fuse. Coverage asks
    the question the number was reaching for — an owed source cannot leave the
    table unseen — and stays true however far the roster is declared down.
    """
    rows = _table()["sources"]
    assert _owed_sources_without_a_row(rows) == [], (
        "these registered sources have no row in the before/after table, so "
        "their owed ceiling is invisible — `_table()` must iterate the roster")
    assert set(rows) == (set(gam.worker_source_names())
                         | set(caps.SOURCE_CAPABILITIES)), (
        "the table's rows are no longer exactly the roster plus what is "
        "declared; it is a measurement and must not carry a row of its own")
    # Both assertions would also pass if the predicate could never report a
    # missing row, which is the same nothing as no node at all. So the
    # regression this exists for is forged, in the shape it would really arrive
    # in: `_table()` losing its roster leg and keeping only the declared rows.
    # The floor this node replaces caught that only once the roster had already
    # crossed the number.
    declared_only = {s: r for s, r in rows.items() if r["declared"]}
    assert _owed_sources_without_a_row(declared_only) == sorted(
        set(gam.worker_source_names()) - set(caps.SOURCE_CAPABILITIES)), (
        "a table holding only the declared rows reports nothing missing, so the "
        "predicate above cannot see the regression it is written for")


def test_declaring_a_seventh_source_leaves_the_deny_floor_node_green(monkeypatch):
    """A new declaration is the event the deny-floor node has to survive (#3533).

    Forged rather than hypothetical, on this file's own precedent
    (`test_an_ingest_set_that_grants_a_sender_is_reported`). With the
    `len(undeclared) >= 10` floor still in place the call below dies with "only 9
    sources are undeclared; the table's owed column has quietly emptied" — which
    is the opposite of what happened, and lands on the round that was making the
    progress. What must stay green is the per-source deny floor for the nine that
    are still owed, and that is what a clean return means here.
    """
    target = "owed-check"        # undeclared on main; the roster moves one per round
    undeclared_before = sorted(set(gam.worker_source_names())
                               - set(caps.SOURCE_CAPABILITIES))
    assert target in undeclared_before, (
        f"{target} has declared a ceiling on main, so this forge needs a source "
        "that has not — the precondition, not a preference")
    forged = dict(caps.SOURCE_CAPABILITIES)
    forged[target] = ("READ_FILES",)
    monkeypatch.setattr(caps, "SOURCE_CAPABILITIES", forged)

    # The forge has to reach the compile, not sit in the dict it was patched
    # into. `envelope_for` reads the roster at call time and
    # `_worker_run_options` is exactly what the deny-floor node calls per source,
    # so this is the same path — and without this line the call below would pass
    # on a patch that did nothing.
    assert C._worker_run_options(4, source=target).allowed_tools is not None, (
        f"declaring {target} gave its turn no envelope, so the call below proves "
        "nothing about a seventh declaration")
    assert test_a_source_that_declares_nothing_keeps_todays_compile() is None


# ── The seam: worker pool → backend, two processes, one envelope ────────────

def _post_body(source: str, extra: list[str], monkeypatch) -> dict:
    """The JSON body `run_prompt_in_session` posts for a source, at the transport.

    `httpx.AsyncClient` is the socket, not the mechanism under test: what is
    being checked is that the pool's declared envelope is *in the bytes* the
    backend reads. The reply is a single `done` event so the SSE reader exits the
    way it does on a finished turn.

    Every session-backed source goes through this one function — the two ingest
    sources from their own `_stream`, and `autotriage` from all three of its turn
    shapes (#2671) — so this one capture covers all of them.
    """
    import httpx

    captured: dict = {}

    class _Resp:
        status_code = 200

        async def aread(self):
            return b"{}"

        async def aiter_lines(self):
            for line in ('event: done',
                         'data: {"response": "ok", "stop_reason": "end_turn"}',
                         ''):
                yield line

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, method, url, json=None, headers=None):
            captured.update(json)

            class _Ctx:
                async def __aenter__(self_inner):
                    return _Resp()

                async def __aexit__(self_inner, *a):
                    return False

            return _Ctx()

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    asyncio.run(C.run_prompt_in_session(
        "p", title="t", source=source, max_turns=2, timeout_seconds=30,
        extra_disallowed=extra, session_id="s1", inner_voice=False))
    return captured


def test_the_loopback_post_carries_the_envelope_the_backend_applies(monkeypatch):
    """One seam, both ends, in one test.

    `youtube-digest`, `deep-research` and `autotriage` do not build their options
    in the pool: they POST to the backend, which builds them in another process
    from this body and nothing else — the same seam `grant_scope` (#534) and
    `effect_scope` (#544) had to be crossed on their own, for the same reason.
    So a change that stopped at `_worker_run_options` would have shipped an
    envelope for the sources that read a bundle off disk and none for the ones
    that read the internet or the board. #2671 adds `autotriage` to this loop
    because that is where its ceiling actually binds: all three of its turn
    paths (`execute` single-item, `_execute_group`, `_execute_sweep`) go through
    `run_prompt_in_session` with `source=NAME`, so a base that never crossed the
    POST would leave 1615 runs a week on the deny union while every in-process
    node above stayed green. This node takes the body the real `_stream` builds
    and hands it to the real `build_turn_options`, which is the only thing
    standing between the pool's declaration and the turn that runs.
    """
    import json as _json

    from app.routers import messages as M
    from app.routers import turn_options as topts

    for source in ("autotriage", "youtube-digest", "deep-research"):
        extra = list(getattr(SOURCE_MODULES[source], "DISALLOWED", ()))
        body = _post_body(source, extra, monkeypatch)
        assert body.get("allowed_tools"), (
            f"{source}'s POST carries no envelope: the backend would rebuild "
            "the turn from the deny union alone")
        assert body["allowed_tools"] == _options(source).allowed_tools, (
            f"{source}'s two turn shapes disagree")

        # The far end. A worker session file, then the real builder.
        sid = f"cap-{source}"
        (monkeypatchsessions(monkeypatch, M) / f"{sid}.json").write_text(_json.dumps(
            {"session_id": sid, "platform": "worker", "source": source,
             "messages": []}))
        snapshot = topts.SessionSnapshot.load(sid, M.SESSIONS_DIR)
        opts = topts.build_turn_options(
            snapshot, {"session_id": sid, "allowed_tools": body["allowed_tools"]},
            "stream", text="p").options
        assert opts.allowed_tools == body["allowed_tools"], (
            "the endpoint did not apply the envelope that arrived in its body")
        assert set(opts.allowed_tools) == set(caps.expand(
            caps.SOURCE_CAPABILITIES[source]))


def monkeypatchsessions(monkeypatch, M):
    """Point the router's session dir at scratch, as the grant-gate tests do."""
    import tempfile
    from pathlib import Path

    d = Path(tempfile.mkdtemp())
    monkeypatch.setattr(M, "SESSIONS_DIR", d)
    return d


def test_a_chat_turn_that_sends_the_key_keeps_every_tool(monkeypatch):
    """The break-glass, tested from the attacker's side.

    The key is honoured on the worker surface and ignored everywhere else, so a
    request that names an interactive session and sends `allowed_tools` cannot
    clip a person's own turn — which is the shape of the incident this feature
    would otherwise introduce. A chat session file, the same body, the
    opposite expectation.
    """
    import json as _json

    from app.routers import messages as M
    from app.routers import turn_options as topts

    sid = "cap-chat"
    monkeypatchsessions(monkeypatch, M)
    (M.SESSIONS_DIR / f"{sid}.json").write_text(_json.dumps(
        {"session_id": sid, "platform": "mission-control", "messages": []}))
    snapshot = topts.SessionSnapshot.load(sid, M.SESSIONS_DIR)
    opts = topts.build_turn_options(
        snapshot, {"session_id": sid,
                   "allowed_tools": ["Read"]}, "stream", text="p").options
    assert opts.allowed_tools is None, (
        "a non-worker turn honoured an envelope: one POST could now reduce a "
        "person's chat to one tool")


# ── Clause 5: the guard matrix consumes the declarations ────────────────────

def test_the_guard_matrix_reports_a_source_reaching_beyond_its_declaration():
    """Drift is reported the way an unarmed registry is (#1963's mechanism).

    A new source that reaches a durable-external tool appears in the same report
    that names an un-armed guard, because the denominator is the roster's own
    import list rather than a hand-kept table.
    """
    m = gam.capability_matrix()
    names = gam.worker_source_names()
    assert names == set(m), "the capability report and the source roster differ"
    rows = gam.capability_findings()
    undeclared = {f.target for f in rows
                  if f.reason == gam.FINDING_UNDECLARED_ENVELOPE}
    assert undeclared == names - set(caps.SOURCE_CAPABILITIES)
    for source in UNTRUSTED:
        assert m[source]["untrusted_ingest"] is True
        assert m[source]["durable_reach"] == []


def test_an_ingest_set_that_grants_a_sender_is_reported(monkeypatch):
    """The negative case, forged rather than hypothetical.

    Without this node the only evidence that the finding exists is that no
    source trips it — which is also true of a check that can never fire.
    """
    forged = dict(caps.SOURCE_CAPABILITIES)
    forged["youtube-digest"] = tuple(forged["youtube-digest"]) + ("email_send",)
    monkeypatch.setattr(caps, "SOURCE_CAPABILITIES", forged)
    found = gam.capability_findings()
    assert [f for f in found
            if f.reason == gam.FINDING_INGEST_REACHES_DURABLE
            and f.target == "youtube-digest"]


# ── #2471: scheduled-task's declared ceiling and its per-job grant widening ──
#
# Everything below compiles the source the way the fleet's single compile point
# does — `C._worker_run_options(4, source="scheduled-task")` — which is the row
# `tests/fixtures/worker_capability_baseline.json` measures and the guard
# matrix reports. The census numbers quoted here were taken on 2026-10-09 over
# `~/lloyd-data/sessions/*_autonomy_*.json`: 566 files, so the item's >5% rule
# is 29 files.
#
# The grant rows these nodes need are minted into a fixture-scoped store,
# never the live `workers.db`: `authority_grants` holds exactly one row (id 1,
# scope `autonomy-task:40`), and it was revoked on 2026-10-07 — before this
# item was filed. "A live grant exists" is a state this box does not have, so
# the test builds it and resets the contextvar it binds.

import app.harness.policy as policy_mod  # noqa: E402  (after the constants it patches)

SCHED_SOURCE = "scheduled-task"
GRANT_NAME = "autonomy_write_task"   # the item's widening example: tier-2, grant-only
THIS_SCOPE = "autonomy-task:77"
OTHER_SCOPE = "autonomy-task:78"
_FAR_FUTURE = "2099-01-01T00:00:00+00:00"


def _sched_opts():
    """The scheduled-task turn as the pool's one compile point builds it."""
    return C._worker_run_options(4, source=SCHED_SOURCE)


def _fixture_grant_store(tmp_path):
    """A `GrantStore` on a scratch file — the live `workers.db` is read by no node here."""
    from app.harness.policy import GrantStore
    store = GrantStore(tmp_path / "grants.db")
    store.ensure_schema()
    return store


def _bind_scope(request, scope: str):
    """Bind the pool's per-job scope contextvar, restored at teardown.

    A token/reset pair rather than a contextvar-`setattr`: the leak this
    avoids is the one that would matter — a test left with a bound
    `autonomy-task:<id>` scope would make the next test's baseline compile a
    widened one, and the artifact-vs-live comparison node would go red on the
    wrong row.
    """
    token = policy_mod.current_scope.set(scope)
    request.addfinalizer(lambda: policy_mod.current_scope.reset(token))


def _use_store(monkeypatch, store):
    monkeypatch.setattr(policy_mod, "default_store", lambda: store)


def test_scheduled_task_gets_a_declared_ceiling_smaller_than_the_deny_union():
    """Clause 1: the ceiling exists, it shrinks the reach, and the matrix row is gone.

    `reachable_after == allowed_tools` is the identity worth pinning, not just
    the inequality: it says the declared set IS the reach — no name the turn
    holds is refused by an unrelated rail, and no name outside the ceiling
    slips in beside it. The matrix half names the source rather than counting
    rows, so the next source declared does not move this node (#2471's triage
    finding on `test_guard_arm_matrix.py:257`'s `>= 10`).
    """
    opts = _sched_opts()
    assert opts.allowed_tools is not None, "scheduled-task still runs on a deny union"
    before, after = _reach_before(opts), _reach_after(opts)
    assert len(after) < len(before), (
        f"the declared ceiling reaches {len(after)} of the {len(before)} "
        "names the deny union left — it is not a ceiling")
    assert set(after) == set(opts.allowed_tools)
    undeclared = {f.target for f in gam.capability_findings()
                  if f.reason == gam.FINDING_UNDECLARED_ENVELOPE}
    assert SCHED_SOURCE not in undeclared, (
        "the guard matrix still prints a worker-source-declares-no-capability-set "
        "row for scheduled-task")


def test_the_baseline_row_for_scheduled_task_reads_declared_with_no_durable_external():
    """Clause 2: the committed artifact describes the new compile.

    `n_allowed == reachable_after` on the artifact is the same identity the
    node above measures live; pinned on the FILE, it fails if someone records
    a table from a tree where a grant row was live (widening must not leak
    into the committed baseline — the recording compile runs unscoped).
    `durable_external_after == []` is the item's "26 become a base set plus a
    declared widening": the base reaches none of the 26 by its own names.
    """
    recorded = json.loads(FIXTURE.read_text())
    row = recorded["sources"][SCHED_SOURCE]
    assert row["declared"] is True
    assert row["n_allowed"] == row["reachable_after"], (
        "the baseline was recorded with a widening live, or against a pool "
        "that does not serve every allowed name")
    assert row["durable_external_after"] == []
    assert row["reachable_after"] < row["reachable_before"]


def test_every_base_capability_still_dispatches_on_a_scheduled_task_turn():
    """Clause 3: nothing in the base set dies at the real gate.

    This is the node that makes the base set a census and not a wish: it
    iterates the shipped ceiling itself, not a hand-picked list, so a future
    edit that declares a name `_pre_dispatch` refuses for some reason beside
    the envelope (a tier the grant gate answers, an arg the safety ladder
    reads) goes red here naming the name. `Bash` carries a benign command
    because its tier is the command string (`safety.bash_command_tier`).
    """
    opts = _sched_opts()
    assert opts.allowed_tools
    for name in opts.allowed_tools:
        evt = _dispatch(opts, name, {"command": "ls"} if name == "Bash" else None)
        assert evt is None, (
            f"base capability {name!r} did not reach the MCP layer: "
            f"{(evt or {}).get('content', '')[:160]}")


def test_a_live_grant_widens_this_job_and_a_revoked_one_refuses(tmp_path, monkeypatch, request):
    """Clause 4, both edges: advertised + dispatched while live, refused once revoked.

    The live edge runs the real grant gate too — `_pre_dispatch` on the
    source's own hooks, under the bound `autonomy-task:77` scope, with the
    row live — so `None` means both the envelope widened AND the tier-2
    grant check answered for it, the two layers agreeing. The revoked edge
    asserts the refusal is the envelope's own (`not available on this turn`),
    the same message rule the untrusted-ingest refusals use above.
    """
    store = _fixture_grant_store(tmp_path)
    row = store.mint(scope=THIS_SCOPE, tool_pattern=GRANT_NAME,
                     issued_by="test-#2471", expires_at=_FAR_FUTURE,
                     note="clause-4 fixture: this job's own widening")
    _use_store(monkeypatch, store)
    _bind_scope(request, THIS_SCOPE)

    opts = _sched_opts()
    assert GRANT_NAME in opts.allowed_tools, (
        "the live grant for this job's own scope did not widen the ceiling")
    discovered = [("lloyd-mcp", [{"name": n} for n in sorted(POOL)])]
    assert GRANT_NAME not in _allow_list_hidden(opts, discovered), (
        "widened but not advertised: the turn was never told it holds the tool")
    assert _dispatch(opts, GRANT_NAME, {"id": 68}) is None, (
        "the widened name does not dispatch on this turn's own options")

    assert store.revoke(row["id"]) is True
    opts2 = _sched_opts()
    assert GRANT_NAME not in opts2.allowed_tools, (
        "a revoked grant still widens: live() read it as alive")
    evt = _dispatch(opts2, GRANT_NAME, {"id": 68})
    assert evt is not None and "not available on this turn" in evt["content"], (
        f"revoked edge refused by the wrong rail: "
        f"{(evt or {}).get('content', '')[:160]}")


def test_widening_is_per_job_and_cannot_smuggle(tmp_path, monkeypatch, request):
    """Clause 5: another job's grant, a standing ban and an unserved name all stay out.

    The three negatives mint against the same store and scope this turn has —
    only their own properties exclude them: a different `scope` (widening is
    per job, never across jobs), membership in the standing bans
    (`app.tool_bans`; an allow-list that "grants" `automod_start` must not
    survive, and `expand` raises for the same case at import), and a name no
    server serves. The last two also pin the item's hazard rule: widening is
    applied to the RESOLVED set after `expand`, so a stale or poisoned row
    drops silently and the turn still compiles — a job that will not boot is
    the failure `capabilities._validate_declarations` chose import-time for,
    not a per-run one.
    """
    store = _fixture_grant_store(tmp_path)
    for scope, pattern in ((OTHER_SCOPE, GRANT_NAME),        # another job's row
                           (THIS_SCOPE, "automod_start"),    # standing worker ban
                           (THIS_SCOPE, "not_a_real_tool")):  # no server serves it
        store.mint(scope=scope, tool_pattern=pattern, issued_by="test-#2471",
                   expires_at=_FAR_FUTURE, note="clause-5 fixture")
    _use_store(monkeypatch, store)
    _bind_scope(request, THIS_SCOPE)

    opts = _sched_opts()   # compiles — does not raise — with all three rows live
    assert opts.allowed_tools is not None
    for smuggled in (GRANT_NAME, "automod_start", "not_a_real_tool"):
        assert smuggled not in opts.allowed_tools, (
            f"{smuggled!r} reached this turn's advertised set from a row that "
            "does not license it")
    assert "Bash" in opts.allowed_tools, "the negatives took the base set with them"


# ══════════════════ #2670: the ceiling reaches the live scheduled-task turn ══════════════════
#
# Everything above is the ceiling as the WORKER POOL compiles it. What follows is
# the ceiling reaching the one turn that had never been under it:
# `app/autonomy.py::run_task`, which predates this machinery and assembled its own
# `RunOptions` off a deny floor (`_get_disallowed_tools()` + the grant-mint ban).
# `scheduled-task` therefore had a declared 33-name ceiling and no denominator: no
# turn was ever compiled against it, so the seven-day check #2471 owes could not
# be computed at all. #2670 wires the turn to `envelope_for` in SHADOW mode — the
# ceiling is compiled and every name it would have refused is recorded to a durable
# ledger, while the turn is still dispatched under exactly the set it was
# dispatched under before this commit.
#
# Process boundaries this section crosses, each with a node below:
#   run_task → `RunOptions` (in-process, and the seam the clause is about): the
#     dispatched set is asserted through the real `_pre_dispatch`, never a spy.
#   `capabilities.envelope_for` → run_task: asserted with a counting proxy that
#     delegates to the real function, because "the ceiling is what reaches the
#     options" is a claim about ONE SPECIFIC CALL and its arguments, not about a
#     value that could have been assembled anywhere.
#   run_task → the ceiling ledger: a file under the data root that a DIFFERENT
#     process — the owed-check job, days later — reads to decide whether
#     enforcement may start. Asserted as bytes at a path, in the shape that reader
#     parses, not as an in-memory call.
SCHED_SOURCE = "scheduled-task"
SCHED_TASK_ID = 77

#: A tier-2 durable-external name the declared ceiling does NOT contain: the name
#: a nightly job's model reaches for when it wants to mail a report, and the row
#: in the ledger that says so. NOT usable as a dispatch probe — `run_task` arms the
#: policy hook with the task's grant scope, so an ungranted tier-2 call is refused
#: by the GRANT gate on a scheduled turn whatever the ceiling says, and this file's
#: own rule is that a refusal by an unrelated rail is not a measurement of the
#: envelope. Asserted, not assumed, at the bottom of
#: `test_a_shadow_turn_is_dispatched_under_exactly_todays_deny_floor`.
OUTSIDE_CEILING = "email_send"

#: The dispatch probe: a real served tool the 33-name ceiling excludes that no
#: other rail on this turn objects to (tier-1, not a standing ban, not grant-
#: gated), so a `None` from `_pre_dispatch` below means the ENVELOPE allowed it and
#: a refusal names the envelope. `browser_navigate` is the desktop/browser family,
#: which no scheduled task has ever had a reason to hold.
DISPATCH_PROBE = "browser_navigate"


def _sched_task(**over) -> dict:
    task = {"id": SCHED_TASK_ID, "name": "Nightly vault landing",
            "skill_name": "nightly-vault-maintenance", "status": "up_next",
            "timeout_seconds": 300}
    task.update(over)
    return task


@pytest.fixture()
def sched_turn(tmp_path, monkeypatch):
    """One real `run_task` turn, with everything it would write OUTSIDE the
    ceiling isolated and the ceiling itself left completely real.

    The stubs are the run's side effects on the fleet (task frontmatter, run
    records, sessions, event log) — nothing that a clause below reads. The
    ledger and the grant store are pointed at `tmp_path` rather than stubbed:
    the row's whole job is to outlive this process, so it is written and read
    back as bytes, and the grant rows are what the widening reads, so they are
    real rows in a real sqlite file (`LLOYD_GRANT_DB` is the knob every other
    grant suite uses; unset, `default_store()` resolves to the production
    `workers.db`, which a test must never open for writing).
    """
    (tmp_path / "config.yaml").write_text(
        "agent:\n  max_turns: 60\nmodel:\n  default: primary\n")
    from app import autonomy
    monkeypatch.setattr(autonomy, "LLOYD_HOME", tmp_path)
    for name in ("_update_task_field", "_append_activity_log"):
        monkeypatch.setattr(autonomy, name, lambda *a, **k: None)
    # `_record_phrase`'s return is concatenated into the failure note, so this
    # stub answers with the empty string rather than None.
    monkeypatch.setattr(autonomy, "_record_phrase", lambda *a, **k: "")
    monkeypatch.setattr(autonomy, "_write_run_record",
                        lambda **kw: {"status": "recorded"})
    monkeypatch.setattr(autonomy, "_get_model_env",
                        lambda *a, **k: {"ANTHROPIC_BASE_URL":
                                        "http://127.0.0.1:8096"})
    monkeypatch.setattr(autonomy, "_load_skill_content",
                        lambda sn: "# fixture skill body")
    monkeypatch.setattr(autonomy, "_task_inner_voice", lambda t: False)
    monkeypatch.setattr("app.sessions_io.SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr("app.event_log.EVENT_LOGS_DIR", tmp_path / "events")
    monkeypatch.setattr("app.event_log.BLOBS_DIR", tmp_path / "events" / "blobs")
    from app.harness.policy import GrantStore
    grants = GrantStore(tmp_path / "grants.db")
    monkeypatch.setenv("LLOYD_GRANT_DB", str(grants.db_path))
    ledger = tmp_path / "scheduling" / "scheduled-ceiling.jsonl"
    from app import scheduled_ceiling as sc
    monkeypatch.setenv(sc.LEDGER_ENV, str(ledger))
    monkeypatch.delenv(sc.MODE_ENV, raising=False)
    return {"root": tmp_path, "grants": grants, "ledger": ledger}


def _drive_sched_turn(monkeypatch, task, *, calls, mode=None, spy=None):
    """Run one `run_task` turn whose model calls `calls`, and hand back its options.

    The harness is the only stub: `run_query` yields the events a turn that made
    those calls would have streamed. Everything between that stub and the ledger
    file is production code, including the ceiling compile, the options and the
    row write.
    """
    import asyncio
    import app.harness as harness_mod
    from app import autonomy
    from app import scheduled_ceiling as sc

    if mode is not None:
        monkeypatch.setenv(sc.MODE_ENV, mode)
    events: list[dict] = []
    for i, name in enumerate(calls):
        events.append({"type": "tool_call", "call_id": f"c{i}", "name": name})
        events.append({"type": "tool_result", "call_id": f"c{i}", "name": name,
                       "content": "ok"})
    events.append({"type": "text_delta", "text": "done"})
    events.append({"type": "result", "stop_reason": "stop", "num_turns": 1,
                   "usage": {}})
    captured: dict = {}

    async def _run_query(messages, options):
        captured["options"] = options
        for evt in events:
            yield evt

    monkeypatch.setattr(harness_mod, "run_query", _run_query)
    monkeypatch.setattr(autonomy, "_find_task_file",
                        lambda tid: Path("task.md"))
    monkeypatch.setattr(autonomy, "_parse_task_file", lambda p: dict(task))
    if spy is not None:
        real = caps.envelope_for

        def _proxy(source, extra_disallowed=(), *, grant_widening=(), scope=""):
            result = real(source, extra_disallowed,
                          grant_widening=grant_widening, scope=scope)
            spy.append({"source": source,
                        "extra_disallowed": list(extra_disallowed or ()),
                        "grant_widening": tuple(grant_widening), "scope": scope,
                        "result": result})
            return result

        monkeypatch.setattr(caps, "envelope_for", _proxy)
    result = asyncio.run(autonomy.run_task(task["id"]))
    assert result.get("success"), result
    return captured["options"]


def test_run_task_compiles_its_tool_set_through_envelope_for(sched_turn,
                                                             monkeypatch):
    """Clause 1: the `envelope_for` call is what the turn is built from.

    Asserted about the call, not about a number: same source, same grant scope as
    the policy hook was armed with, widening read as the live rows for exactly
    this task's scope. A locally-assembled list of the right length would pass a
    value assertion and fail this one.
    """
    from app.harness.capabilities import live_grant_names
    spy: list[dict] = []
    scope = f"autonomy-task:{SCHED_TASK_ID}"
    sched_turn["grants"].mint(
        scope=scope, tool_pattern=OUTSIDE_CEILING, issued_by="Alan",
        expires_at="2099-01-01T00:00:00+00:00", note="fixture")
    opts = _drive_sched_turn(monkeypatch, _sched_task(), calls=["Bash"],
                             spy=spy)
    assert len(spy) == 1, f"expected exactly one ceiling compile, got {spy}"
    call = spy[0]
    assert call["source"] == SCHED_SOURCE
    assert call["scope"] == scope == opts.grant_scope, (
        "the ceiling was compiled for a different identity than the grant gate "
        "was armed with — the envelope and the gate would be answering for "
        "different jobs")
    assert call["grant_widening"] == live_grant_names(sched_turn["grants"],
                                                     scope)
    assert OUTSIDE_CEILING in call["grant_widening"], (
        "a live grant row for this task did not reach the widening, so the "
        "envelope would be the base set and the job's own authority invisible")
    assert call["extra_disallowed"], (
        "the ceiling must be narrowed by the deny floor the same turn carries, "
        "not compiled beside it")
    assert opts.allowed_tools is None, (
        "clause 2: the shipped default is shadow, and shadow must not dispatch "
        "an allow-list")
    assert len(spy[0]["result"]) == 33 + 1, (
        "the declared ceiling is 33 names; this turn's envelope is that plus the "
        "one live grant row, which is the widening working as designed")


def test_the_compiled_envelope_is_what_reaches_run_options_under_enforce(
        sched_turn, monkeypatch):
    """Clause 1's other edge: when enforcement is on, that same call's result IS
    `RunOptions.allowed_tools` — the wiring is not shadow-only decoration.

    #2670's owed entry 1 asks the later enforcing commit to assert
    `allowed_tools == envelope_for(...)`. It is pinned here as well, because the
    line that would break is this one, and a wiring that only works in the mode
    nobody dispatches under is the failure mode this file exists to catch.
    """
    spy: list[dict] = []
    opts = _drive_sched_turn(monkeypatch, _sched_task(), calls=["Bash"],
                             mode="enforce", spy=spy)
    assert len(spy) == 1, spy
    assert opts.allowed_tools == spy[0]["result"]
    assert opts.allowed_tools == caps.envelope_for(
        SCHED_SOURCE, opts.disallowed_tools,
        scope=f"autonomy-task:{SCHED_TASK_ID}")


def test_a_shadow_turn_is_dispatched_under_exactly_todays_deny_floor(
        sched_turn, monkeypatch):
    """Clause 2: no scheduled task loses a tool in this commit.

    Not asserted as `allowed_tools is None` alone — that would be true of a
    compile that never happened. The dispatched set is computed the way the loop
    computes it (`_reach_after`) and compared to the deny floor's reach
    (`_reach_before`), and a tier-2 tool the ceiling excludes is put through the
    real `_pre_dispatch`: in shadow it goes through to the MCP layer, which is
    what "unchanged from today" means operationally.
    """
    assert OUTSIDE_CEILING not in (caps.envelope_for(SCHED_SOURCE) or []), (
        "the control below is only a control if the ceiling excludes the name")
    opts = _drive_sched_turn(monkeypatch, _sched_task(),
                             calls=["Bash", OUTSIDE_CEILING])
    assert _reach_after(opts) == _reach_before(opts)
    assert _allowed_names(opts) is None
    assert DISPATCH_PROBE not in (caps.envelope_for(SCHED_SOURCE) or [])
    assert _dispatch(opts, DISPATCH_PROBE) is None, (
        "a shadow turn must still dispatch a name the ceiling would strip — "
        "refusing it here is the regression clause 2 forbids")
    # The rail this probe deliberately avoids, named so the probe above cannot be
    # read as "scheduled tasks can send email": the grant gate already refuses an
    # ungranted tier-2 call on a scheduled turn, ceiling or no ceiling.
    grant_refusal = _dispatch(opts, OUTSIDE_CEILING)
    assert grant_refusal is not None and "grant" in str(grant_refusal)


def test_the_same_turn_under_enforce_proves_the_shadow_assertion_is_not_vacuous(
        sched_turn, monkeypatch):
    """The control for the node above: one env var, and the same tool is refused.

    Without this the equality above could be describing a ceiling that was never
    compiled. Under `enforce` the dispatched set is the envelope intersected with
    the floor, strictly smaller than the floor's reach, and `_pre_dispatch`
    refuses `email_send` with the envelope's own message.
    """
    opts = _drive_sched_turn(monkeypatch, _sched_task(), calls=["Bash"],
                             mode="enforce")
    reach = _reach_after(opts)
    assert reach < _reach_before(opts)
    assert reach == _reach_before(opts) & _allowed_names(opts)
    refusal = _dispatch(opts, DISPATCH_PROBE)
    assert refusal is not None and "not available on this turn" in str(refusal)


def _sched_rows(sched_turn) -> list[dict]:
    from app import scheduled_ceiling as sc
    return sc.read_rows(sched_turn["ledger"])


def test_a_shadow_turn_records_the_names_the_ceiling_would_strip(sched_turn,
                                                                monkeypatch):
    """Clause 3: one durable row per shadow turn, naming what fell outside.

    This is the artifact enforcement is gated on, and shadow is precisely the
    mode that leaves no trace in the transcript: nothing refused the call, so
    the session file of a shadow turn is byte-identical to one with no ceiling.
    A row per turn, with the date, the task id, the scope, the mode and the
    out-of-envelope names.
    """
    import datetime
    opts = _drive_sched_turn(monkeypatch, _sched_task(),
                             calls=["Bash", "Read", OUTSIDE_CEILING])
    assert opts.allowed_tools is None
    rows = _sched_rows(sched_turn)
    assert len(rows) == 1, f"exactly one row per turn, got {rows}"
    row = rows[0]
    assert row["task_id"] == SCHED_TASK_ID
    assert row["grant_scope"] == f"autonomy-task:{SCHED_TASK_ID}"
    assert row["mode"] == "shadow"
    assert row["date"] == datetime.datetime.now(
        datetime.timezone.utc).date().isoformat()
    assert row["would_strip"] == [OUTSIDE_CEILING]
    assert row["n_would_strip"] == 1
    assert row["envelope_size"] == 33


def test_a_turn_whose_calls_are_all_inside_the_ceiling_writes_a_row_with_no_names(
        sched_turn, monkeypatch):
    """Clause 3's other half, and the one the 5% rate depends on.

    A clean turn must be a ROW with an empty name list, not the absence of a
    row: the flip gate divides would-strip occurrences by turns, and writing
    only the interesting turns would silently shrink the denominator to the set
    of failures, which is how a rate gets published as 100% of nothing.
    """
    _drive_sched_turn(monkeypatch, _sched_task(), calls=["Bash", "Read"])
    rows = _sched_rows(sched_turn)
    assert len(rows) == 1, rows
    assert rows[0]["would_strip"] == []
    assert rows[0]["n_would_strip"] == 0
    assert "compile_error" not in rows[0]


def test_every_turn_writes_exactly_one_row_including_the_ones_that_crash(
        sched_turn, monkeypatch):
    """Clause 3's "exactly one": two clean turns are two rows, and a run that
    raises mid-turn still writes its row.

    The row is written in `run_task`'s `finally`, and the exit paths there are
    six (success, timeout, cancel, empty response, infra failure, exception). A
    row written on the success path only would drop exactly the runs whose tool
    use most needs measuring, and the rate would be computed over the traffic
    that behaved.
    """
    import asyncio
    import app.harness as harness_mod
    from app import autonomy

    _drive_sched_turn(monkeypatch, _sched_task(), calls=["Bash"])
    _drive_sched_turn(monkeypatch, _sched_task(), calls=["Bash", "Read"])
    rows = _sched_rows(sched_turn)
    assert len(rows) == 2, rows
    assert [r["n_would_strip"] for r in rows] == [0, 0]

    async def _run_query_boom(messages, options):
        yield {"type": "tool_call", "call_id": "c0", "name": OUTSIDE_CEILING}
        raise RuntimeError("engine died mid-turn")

    monkeypatch.setattr(harness_mod, "run_query", _run_query_boom)
    monkeypatch.setattr(autonomy, "_find_task_file", lambda tid: Path("task.md"))
    monkeypatch.setattr(autonomy, "_parse_task_file",
                        lambda p: _sched_task(failure_count=0, max_retries=9))
    asyncio.run(autonomy.run_task(SCHED_TASK_ID))
    rows = _sched_rows(sched_turn)
    assert len(rows) == 3, f"the crashed turn owes a row too, got {rows}"
    assert rows[-1]["would_strip"] == [OUTSIDE_CEILING]
    # A run id, not a unique one: `run_77_<second>` collides when three turns run
    # inside one second, which only a test does.
    assert rows[-1]["run_id"] and rows[-1]["mode"] == "shadow"


def test_a_task_that_declares_the_vault_land_grant_is_never_counted_as_would_strip_it(
        sched_turn, monkeypatch):
    """Clause 4, end to end: the nightly vault-landing job is not a would-strip.

    The whole reason this exception exists. The task file declares the grant,
    `sync_task_grants` materializes the row, the widening reads it back for this
    scope, and a turn that calls `automod_vault_land` is recorded as clean. Strip
    the exception and this is the job the ceiling would have broken at flip time —
    the regression `capabilities.py` warned about in prose for four days.
    """
    task = _sched_task(grants=[{"tool": "automod_vault_land",
                                "expires_at": "2099-01-01T00:00:00+00:00",
                                "issued_by": "Alan", "note": "vault lander"}])
    _drive_sched_turn(monkeypatch, task,
                      calls=["Bash", "vault_write", "automod_vault_land"])
    rows = _sched_rows(sched_turn)
    assert len(rows) == 1, rows
    assert rows[0]["would_strip"] == [], (
        "a job whose own frontmatter declares the tool must not be counted as "
        "reaching outside its ceiling")
    assert rows[0]["envelope_size"] == 34, (
        "33 declared names plus the granted exception, and nothing else")


def test_an_autonomy_task_scope_with_a_live_row_compiles_the_exception_in(
        sched_turn):
    """Clause 4, at the compile: the exception is reachable, but only through a
    live row for THAT scope — never through the source, and never across jobs.

    `expand` still refuses a standing ban in a declared set (the anti-smuggling
    rule #2471 chose deliberately), so a widening is the only route, and
    `_widening_names` drops standing bans unless the scope prefix is in
    `SCOPE_BAN_EXCEPTIONS`. Both halves are asserted here: the row admits the
    tool, and its absence — or another job's row — does not.
    """
    from app.harness.capabilities import live_grant_names
    scope = f"autonomy-task:{SCHED_TASK_ID}"
    base = caps.envelope_for(SCHED_SOURCE)
    assert "automod_vault_land" not in base
    # The class from the module object, not the one this file imported at load
    # time: another suite reloads `app.harness.capabilities`, and a reloaded
    # module's `UnknownCapability` is a different object from the stale binding —
    # which shows up as this assertion "failing" on an exception it did raise.
    with pytest.raises(caps.UnknownCapability):
        caps.expand(("automod_vault_land",))
    sched_turn["grants"].mint(
        scope=scope, tool_pattern="automod_vault_land", issued_by="Alan",
        expires_at="2099-01-01T00:00:00+00:00", note="fixture")
    widening = live_grant_names(sched_turn["grants"], scope)
    assert widening == ("automod_vault_land",)
    env = caps.envelope_for(SCHED_SOURCE, grant_widening=widening, scope=scope)
    assert "automod_vault_land" in env
    assert len(env) == len(base) + 1
    # The same row, read for a job that does not hold it, widens nothing.
    assert live_grant_names(sched_turn["grants"], "autonomy-task:9999") == ()
    assert "automod_vault_land" not in caps.envelope_for(
        SCHED_SOURCE, grant_widening=(), scope="autonomy-task:9999")
    # An expired row is not a licence: `live_grant_names` is the reader, and it
    # filters on expiry, so the exception cannot outlive the grant that earned it.
    sched_turn["grants"].mint(
        scope="autonomy-task:99", tool_pattern="automod_vault_land",
        issued_by="Alan", expires_at="2020-01-01T00:00:00+00:00",
        note="fixture, expired")
    assert live_grant_names(sched_turn["grants"], "autonomy-task:99") == ()


def test_a_live_vault_land_licence_widens_the_ban_by_that_one_name_only(
        sched_turn):
    """#2927: the licence is a crack for ONE tool, not an exemption from the ban.

    Licensing the nightly vault-landing jobs is what brings `automod_vault_land` under
    the flip gate's 5% bar, and the failure that would make enforcement unsafe for the
    whole fleet is the same read widening the loop surface along with it:
    `WORKER_AUTOMOD_BAN` carries NINE names and the licence is for ONE of them. A scope
    that got `automod_start`, `automod_land` or `automod_rollback` back with it would put
    an unattended turn in a position to open a self-modification round, gate it, promote
    it and roll the guardian back — the reach the ban exists to keep out of scheduled
    turns. So this asserts the SIZE of the widening as well as its contents: one name in,
    the other eight out, plus the separately-banned mint tool still out.

    The route is the live one — a real row in a real sqlite file read back by
    `live_grant_names`, then handed to the same `envelope_for` call `run_task` makes —
    because a hand-written widening tuple would be testing this file's arithmetic rather
    than the pool's.
    """
    from app.harness.capabilities import live_grant_names
    from app.tool_bans import WORKER_AUTOMOD_BAN, WORKER_GRANT_MINT_BAN

    scope = f"autonomy-task:{SCHED_TASK_ID}"
    sched_turn["grants"].mint(
        scope=scope, tool_pattern="automod_vault_land", issued_by="Alan",
        expires_at=_FAR_FUTURE, note="fixture")
    widening = live_grant_names(sched_turn["grants"], scope)
    base = caps.envelope_for(SCHED_SOURCE)
    env = caps.envelope_for(SCHED_SOURCE, grant_widening=widening, scope=scope)

    assert len(WORKER_AUTOMOD_BAN) == 9, (
        "the ban's size is this node's arithmetic — 'the other eight' is only a true "
        "statement against nine names")
    assert "automod_vault_land" in WORKER_AUTOMOD_BAN
    assert widening == ("automod_vault_land",)
    assert len(env) == len(base) + 1, (
        f"a licence for one name widened the envelope by {len(env) - len(base)}")
    others = tuple(n for n in WORKER_AUTOMOD_BAN if n != "automod_vault_land")
    assert len(others) == 8
    assert not [n for n in others if n in env], (
        f"the licence let {sorted(set(others) & set(env))} into a scheduled envelope")
    # The mint tool is a SEPARATE ban enforced on the same turn, and a vault licence says
    # nothing about it: a turn that can write a grant can widen itself again, which is
    # the reason #534 enforces it twice.
    assert not [n for n in WORKER_GRANT_MINT_BAN if n in env], (
        "a granted job could mint itself further authority")


def test_no_worker_source_envelope_names_the_vault_land_exception():
    """Clause 4's other half: the exception is a per-job crack, not a hole.

    Every declared source's envelope is compiled the way the worker pool compiles
    it — unscoped — and none of them may name the tool. This is also the node that
    keeps the baseline artifact honest: `scheduled-task`'s row there is built by
    the same unscoped call, so the exception cannot have quietly widened the
    fleet's published numbers.
    """
    for source in sorted(caps.SOURCE_CAPABILITIES):
        env = caps.envelope_for(source)
        assert env is not None and "automod_vault_land" not in env, source
    for source in sorted(caps.SOURCE_CAPABILITIES):
        env = caps.envelope_for(SCHED_SOURCE,
                                grant_widening=("automod_vault_land",),
                                scope=f"worker:{source}")
        assert "automod_vault_land" not in env, source
    assert caps.scoped_ban_exceptions("worker:scheduled-task") == frozenset()
    assert caps.scoped_ban_exceptions("") == frozenset()
    assert caps.scoped_ban_exceptions("autonomy-task:7") == frozenset(
        {"automod_vault_land"})


def test_the_default_mode_is_shadow_and_an_unknown_value_stays_shadow(
        monkeypatch):
    """The switch fails toward "record only", in both directions of a mistake.

    Unset is shadow, `SHADOW` is shadow (case-insensitive by intent), and a typo
    is shadow rather than enforcement — a mis-typed env var must not be the act
    that starts refusing a fleet's tools. The mode is written into every row, so
    an operator who does set `enforce` by hand is still visible in the evidence
    the flip gate reads.
    """
    from app import scheduled_ceiling as sc
    monkeypatch.delenv(sc.MODE_ENV, raising=False)
    assert sc.mode() == "shadow"
    monkeypatch.setenv(sc.MODE_ENV, "SHADOW")
    assert sc.mode() == "shadow"
    monkeypatch.setenv(sc.MODE_ENV, "enforce-now")
    assert sc.mode() == "shadow"
    monkeypatch.setenv(sc.MODE_ENV, "enforce")
    assert sc.mode() == "enforce"


# ════════════════════════════════════════════════════════════════════════════
#  #2671: autotriage gets a declared ceiling.
#
#  The denominator, recorded once here so every number below is re-checkable:
#  every `*_autotriage_*.json` and `*_autotriage_*.json.gz` under
#  `~/lloyd-data/sessions` on 2026-10-14 — 1734 files, all parsed, 32,814 tool
#  calls, counted as distinct FILES containing a name (the #2471 denominator rule).
#  The >5%-of-files line is 87 files. Above it: Bash 1714, backlog_write_task
#  1176, Read 455, Grep 191, backlog_get_task 180. Its volume is why this source
#  went first among the sources that were still undeclared when that census ran
#  — 1615 runs in `workers.db` since
#  2026-10-06, against 622 for owed-check and 438 for autocode.
# ════════════════════════════════════════════════════════════════════════════
#: The five names the census puts above the 87-file line. This is the floor the
#: declaration has to clear, so it is asserted rather than narrated: a later
#: round that narrowed the base past one of these turns the triage loop off at
#: the tool it cannot work without, and this is the node that says so.
TRIAGE_CENSUS_ABOVE_LINE = ("Bash", "backlog_write_task", "Read", "Grep",
                            "backlog_get_task")

#: The four names clause 2 names. Chosen because none is in autotriage's declared
#: base and each is durable-outside-the-box: mail, contacts, calendar, and the
#: autonomy mutator whose file the fleet itself schedules.
TRIAGE_REFUSED_BY_NAME = ("email_send", "contacts_delete",
                          "calendar_delete_event", "autonomy_write_task")


def _triage_opts():
    """`autotriage`'s real single-item options, through the one compiler."""
    return C._worker_run_options(4, source=TRIAGE_SOURCE)


def _triage_sweep_opts():
    """The same base narrowed the way the sweep path narrows it."""
    return C._worker_run_options(
        4, source=TRIAGE_SOURCE, extra_disallowed=list(autotriage.SWEEP_DISALLOWED))


def test_autotriage_gets_a_declared_ceiling_its_turn_options_carry():
    """Clause 1: `envelope_for` stops returning None, and the options carry it.

    Before #2671 this source reached 133 of the 147-name served pool — every
    name the deny union forgot to name, including 26 that write outside the box.
    The ceiling is the census: the five above-line names, plus the below-line
    names that are the job's own surface (`Write` 62 files / 104 calls, 100 of
    them a `/tmp/*.py` verification script the prompt's own ceiling bullet
    instructs and the other 4 a scratch probe elsewhere; `backlog_tasks` 27;
    `Scratchpad` 24; `automod_status` 21, which the fleet bans the loop DRIVERS of
    but not this read-only status tool; `Edit` 13; `skills_search` 6;
    `vault_read` 6; `skills_read` 4; `vault_search` 3; `memory_read` 3), expressed
    as the existing families where a family is what it means — `READ_FILES`,
    `READ_VAULT`, `FILE_BACKLOG`, `TURN_STATE`, `READ_MEMORY`.

    What is deliberately NOT here, with its census count, is in the entry in
    `SOURCE_CAPABILITIES` beside the tuple; the owed-check ruling on whether the
    base was wide enough reads that record.
    """
    env = caps.envelope_for(TRIAGE_SOURCE)
    assert isinstance(env, list) and env, \
        "autotriage is still compiled from the deny list alone"
    assert env == sorted(set(env))
    assert env, "envelope_for returned an empty list"
    assert all(n in POOL for n in env), sorted(n for n in env if n not in POOL)
    for name in TRIAGE_CENSUS_ABOVE_LINE:
        assert name in env, (
            f"{name} is above the census's 87-file line and left the base")
    # Read-only over Lloyd's own stores, below the line but plainly the job.
    for name in ("Write", "Edit", "backlog_tasks", "Scratchpad", "automod_status",
                 "Glob", "skills_search", "skills_read", "vault_read",
                 "vault_search", "memory_read", "backlog_get_task",
                 "backlog_write_task", "Read", "Grep", "Bash"):
        assert name in env, name
    assert "vault_write" not in env, \
        "the vault route is automation-only; autotriage called it 0/1734 times"

    opts = _triage_opts()
    assert opts.allowed_tools == env, opts.allowed_tools
    # The compile actually narrows: nothing the standing bans deny is in the
    # base, and the reach is the base, not the pool.
    denied = {normalize_tool_name(d) for d in (opts.disallowed_tools or [])}
    assert not (denied & set(env)), sorted(denied & set(env))
    assert _reach_after(opts) == set(env), (
        len(_reach_before(opts)), len(_reach_after(opts)))


@pytest.mark.parametrize("tool", TRIAGE_REFUSED_BY_NAME)
def test_autotriage_base_refuses_every_durable_external_name_by_name(tool):
    """Clause 2: the ceiling reaches no tier-2/3 durable-external name, by name.

    This is the only test node that pins it for `autotriage` (#2624 was the
    fleet-wide one, and it was green with this source undeclared because the
    matrix exempts an undeclared source from the durable-external row — there is
    no base to grade). The refusal is asserted as the envelope's own text rather
    than any refusal, because three of these four are ALSO refused on an
    unattended turn by the grant gate, and a node that accepted "denied" from
    either rail would have been green before the declaration existed — the
    vacuous-pass trap #2671's review rung exists to catch. The paired node below
    is the control that the message is not a coincidence.
    """
    declared = caps.SOURCE_CAPABILITIES[TRIAGE_SOURCE]
    reach = caps.expand(declared)
    assert tool not in reach
    assert not caps.durable_external(reach), sorted(caps.durable_external(reach))
    evt = _dispatch(_triage_opts(), tool)
    assert evt is not None, f"{tool} still dispatches on a triage turn"
    assert "not available on this turn" in evt["content"], evt["content"]


def test_the_durable_names_autotriage_lost_are_ones_an_undeclared_source_keeps():
    """The control for the node above: the same refusal on `arch-review`'s options.

    `arch-review` declares nothing, so its turn still reaches all four names.
    Three of them are refused at dispatch by the GRANT gate on any unattended
    turn, which is exactly why the control is asserted as reachability, not as a
    dispatch: on a reachability control "it was refused" would pass on both
    turns and prove nothing. The one name the grant gate does NOT refuse on a
    worker-scoped turn — `autonomy_write_task`, tiered by destination, which a
    bare call does not supply — is asserted as a dispatch control as well: it
    reaches the MCP layer on arch-review's turn and is refused by the envelope on
    a triage turn, with the envelope's own message.
    """
    arch = C._worker_run_options(4, source="arch-review")
    assert arch.allowed_tools is None, \
        "the control turned declared; this node is no longer a control"
    for tool in TRIAGE_REFUSED_BY_NAME:
        assert tool in _reach_after(arch), (
            f"{tool} is unreachable on an undeclared turn, so the triage "
            "envelope refused nothing that was not already gone")
        assert tool not in _reach_after(_triage_opts()), tool

    evt_declared = _dispatch(_triage_opts(), "autonomy_write_task")
    assert evt_declared is not None
    assert "not available on this turn" in evt_declared["content"], \
        evt_declared["content"]
    assert _dispatch(arch, "autonomy_write_task") is None, (
        "autonomy_write_task is no longer grant-refused-but-reachable on an "
        "unattended turn; the dispatch control has to be re-picked")
    for tool in ("email_send", "contacts_delete", "calendar_delete_event"):
        evt = _dispatch(arch, tool)
        assert evt is not None and "grant" in evt["content"], (
            f"{tool} on an undeclared turn was refused by something other than "
            "the grant gate: "
            f"{(evt or {}).get('content', 'dispatched')}")


def test_the_baseline_row_for_autotriage_reads_declared_with_no_durable_external():
    """Clause 4: the committed artifact describes the NEW triage compile.

    #2471's round pinned this invariant for the fleet (the artifact must not be a
    record of an older code state); this is the same claim pinned for the one row
    this round moved. `n_allowed == reachable_after` is what "the ceiling is what
    binds" means in the artifact's own terms, and 26 durable-external names
    dropping to 0 is the exposure #2671 existed to close.
    """
    art = _table()
    row = art["sources"][TRIAGE_SOURCE]
    base = art["sources"]["arch-review"]      # an undeclared row, for contrast
    assert base["declared"] is False, "an undeclared control row turned declared"
    assert row["declared"] is True, (
        "autotriage is still undeclared in the artifact — re-record: "
        "LLOYD_RECORD_CAPABILITY_BASELINE=1 pytest tests/"
        "test_worker_capability_allowlist.py")
    assert row["n_allowed"] == row["reachable_after"], row
    assert row["durable_external_after"] == [], row["durable_external_after"]
    assert row["reachable_after"] < row["reachable_before"], row
    assert set(row["durable_external_before"]) - set(row["durable_external_after"]), row


def test_the_sweep_narrowing_reaches_the_post_rather_than_widening_the_base(
        monkeypatch):
    """The read-only sweep keeps its narrowing across the one real seam.

    `envelope_for` subtracts `extra_disallowed` AFTER expanding the base, so
    declaring `FILE_BACKLOG` writes for the single-item and group paths could in
    principle have re-widened the sweep — the exact leak #2671 had to be checked
    against. It does not: the body the shipped `run_prompt_in_session` builds for
    the sweep's arguments carries the narrowed list, and the three writes the
    sweep forbids are absent from the ceiling the turn is advertised as well as
    from its deny floor — the leak would have been a ceiling that named them
    while the deny floor refused them, because the turn is *told* the ceiling
    (#1066). On the sweep turn `backlog_write_task`, `Write` and `Edit` are
    refused by the deny floor's own message, as they have always been, while
    `Read`, `Grep` and `Bash` still dispatch. The sweep prompt says
    `SWEEP_DISALLOWED` makes the turn read-only "at every turn shape", which this
    node is the evidence for.
    """
    posted = _post_body(TRIAGE_SOURCE, list(autotriage.SWEEP_DISALLOWED),
                        monkeypatch)
    assert posted["platform"] == "worker", posted
    assert posted["allowed_tools"] == caps.envelope_for(
        TRIAGE_SOURCE, list(autotriage.SWEEP_DISALLOWED)), posted["allowed_tools"]
    assert set(posted["allowed_tools"]) < set(
        caps.envelope_for(TRIAGE_SOURCE)), posted["allowed_tools"]
    for name in ("Write", "Edit", "backlog_write_task", "vault_write",
                 "autonomy_write_task"):
        assert name not in posted["allowed_tools"], name
    # And the turn shape with no narrowing keeps the writes the sweep forbids —
    # so the ceiling is one base narrowed per turn shape, not a second ceiling
    # nobody declared.
    plain = _post_body(TRIAGE_SOURCE, [], monkeypatch)
    assert plain["allowed_tools"] == caps.envelope_for(TRIAGE_SOURCE), \
        plain["allowed_tools"]
    for name in ("Write", "Edit", "backlog_write_task"):
        assert name in plain["allowed_tools"], name

    opts = _triage_sweep_opts()
    for name in ("Write", "Edit", "backlog_write_task"):
        evt = _dispatch(opts, name)
        assert evt is not None and "disabled by configuration" in evt["content"], \
            (name, (evt or {}).get("content", "dispatched"))
    for name, args in (("Read", None), ("Bash", {"command": "ls"}),
                       ("Grep", None)):
        assert _dispatch(opts, name, args=args) is None, name


def test_autotriage_is_declared_without_joining_the_untrusted_fleet_table():
    """The scope line #2671 drew: one source, and not onto the protected list.

    `autotriage` reads Lloyd's own backlog, not the internet, so it is not an
    untrusted-ingest source; the item's sixth clause is "one source only this
    round", and widening the fleet's most-protected roster is a different
    round's ruling. What IS asserted is the direction the ceiling moves for the
    sources that were already declared: their compiles are untouched, because
    every name in the new base is either a family or a name no ban reaches.
    """
    assert TRIAGE_SOURCE not in UNTRUSTED
    assert TRIAGE_SOURCE not in caps.UNTRUSTED_INGEST_SOURCES
    for src in UNTRUSTED:
        env = caps.envelope_for(src)
        assert env is None or set(env) <= POOL, src


# ── #2718: bench-mine — the source whose ceiling IS the fix ──────────────────
#
# Every other declaration in this file narrowed a surface that happened to be wide.
# This one closes a hole that was open *because* the surface was wide. On 2026-10-13
# session `20261013_225121_benchmine_2a67` (a `bench_027` loser mine) tried to `Write` a
# bench draft, the bench-assertion rail refused it and told it to add the missing key to
# `eval/autoresearch_assertions.yaml` and retry, and the turn obeyed: a `python3` heredoc
# through `Bash` appended 8 lines to that tracked file of the live checkout (msg 46's own
# reasoning: "the rail explicitly told me to add the key and retry — that is the way
# forward"). The source declared nothing, so `envelope_for` answered None and the turn
# shipped the floor-only compile, which contains `Write`, `Edit` and `Bash`. Its contract
# is text-to-staging (`_TASK_SCHEMA`: "Output ONLY the full markdown file content"), so
# the ceiling below is not a judgement about how much a miner needs; it is the contract.
#
# Deliberately NOT done, and named so the next reader does not "finish" it:
# `agent_mcp/_tool_sandbox.py` still keeps `benchmine` out of
# `SANDBOXED_BACKGROUND_SLUGS`, which is a fleet-wide read-only hammer that would also
# refuse every non-`readOnlyHint` MCP tool and `Scratchpad`. The item's triage measured
# that blast radius as larger than the hole.

_REPO = Path(__file__).resolve().parents[1]
BENCH_NAME = "bench-mine"
BENCH_ENVELOPE = ["Glob", "Grep", "Read", "Scratchpad", "recall_observation"]
#: Anything here that survived into the compile is a way back into a file. `Bash` is on
#: the list because the incident's write was a shell heredoc, not because a shell is a
#: file-mutating tool by name.
BENCH_FORBIDDEN = {"Write", "Edit", "Bash", "NotebookEdit", "apply_patch"}


def test_bench_mine_declares_a_write_free_ceiling_and_no_longer_returns_none():
    """#2718 clause 1: the lookup answers a ceiling, and the ceiling has no write path.

    Three things, because `is not None` alone is the weak half of this clause — an
    envelope that declared `Write` would satisfy it. (a) The lookup answers, so the
    miner's compile is the ceiling and not the floor. (b) No write-capable name is
    reachable: the five names are `READ_FILES` (Read/Grep/Glob) plus `TURN_STATE`
    (Scratchpad, recall_observation), nothing else — and `ToolSearch` is among the names
    the ceiling does NOT grant, which is the point of a compile this small: a miner turn
    has no route to load an MCP tool it was not given. (c) None of those five reaches a durable
    external write through the registry — the matrix computes that independently, so a
    name that gained a mutating capability later is caught here rather than in this
    comment.
    """
    env = caps.envelope_for(BENCH_NAME)
    assert env is not None, (
        "bench-mine declares no capability set: an undeclared source compiles the "
        "floor-only surface, which is where Write and Bash came from")
    assert env == BENCH_ENVELOPE, env
    assert not (set(env) & BENCH_FORBIDDEN), env
    assert set(caps.SOURCE_CAPABILITIES[BENCH_NAME]) == {"READ_FILES", "TURN_STATE"}, \
        caps.SOURCE_CAPABILITIES[BENCH_NAME]
    durable = {n for n in set(env) & (set(TIER2_TOOLS) | set(TIER3_TOOLS))}
    assert durable == set(), (
        f"a durable-external name is in the miner's ceiling: {sorted(durable)}")
    # The ruling this round did NOT take: a per-source ceiling, not a fleet-wide one. A
    # sibling worker source is still undeclared, so `bench-mine` was not swept in with a
    # wider change, and the queue order for the rest is still owed (#2269 owed entry 2).
    assert "arch-review" not in caps.SOURCE_CAPABILITIES


def test_the_bench_mine_ceiling_leaves_the_miner_its_reads_and_its_scratchpad():
    """The other edge: the ceiling is narrow, and it is not narrower than the job.

    The prompt the source ships says "Read that file with the Read tool"
    (`workers/sources/bench_mine.py`, the loser-mine prompt), so `Read` has to survive or
    the ceiling breaks the job — and `Scratchpad` has to survive because it is not in
    `agent_mcp/annotations.py`'s `READ_ONLY` set, which is exactly why the item's triage
    ruled out routing this through the read-only sandbox instead.
    """
    env = set(caps.envelope_for(BENCH_NAME))
    for name in ("Read", "Grep", "Glob", "Scratchpad", "recall_observation"):
        assert name in env, name
    src = (_REPO / "workers" / "sources" / "bench_mine.py").read_text(encoding="utf-8")
    assert "Read that file with the Read tool" in src, (
        "the miner prompt no longer tells the turn to Read, so the Read in this ceiling "
        "is no longer pinned to a prompt line — re-derive what the turn needs")


def test_the_bench_mine_declare_still_ships_the_automod_ban_and_the_rollover():
    """The one thing the ceiling may not take away, stated as an assertion.

    A capability ceiling is an ALLOW list, and the prompt's claim is that the ban is not
    a ban-shaped surprise inside it: `workers/sources/_common.py` unions
    `WORKER_AUTOMOD_BAN` into `disallowed_tools` on every worker compile regardless of
    source, and `test_scheduled_task_ceiling…` (same file, above) is the same control for
    the first declared source. If the ban were expressed as "absent from the ceiling", a
    later widening could put an automod name back with nothing else noticing; here it is
    not in the ceiling AND the ban is still dispatched-refused, and the tool-rollover
    names in the ban are still refused as names.
    """
    env = set(caps.envelope_for(BENCH_NAME))
    assert not (env & set(C.WORKER_AUTOMOD_BAN)), sorted(env & set(C.WORKER_AUTOMOD_BAN))
    opts = C._worker_run_options(8, source=BENCH_NAME)
    assert opts.allowed_tools == caps.envelope_for(BENCH_NAME)
    assert sorted(set(opts.disallowed_tools) & set(C.WORKER_AUTOMOD_BAN)) == \
        sorted(C.WORKER_AUTOMOD_BAN), opts.disallowed_tools
    for name in list(C.WORKER_AUTOMOD_BAN) + [
            "sessions_spawn", "cron", "gateway", "agents_list", "session_send",
            "session_status", "agents_list"]:
        assert _dispatch(opts, name) is not None, (
            f"{name} dispatched on a miner turn — the ban is no longer reaching this "
            "source, which is the asymmetry the ceiling was supposed to keep")


# ══════════════════════════════════════════════════════════════════════════════
# #2932 — the CO-PRESENCE census: does one dispatch context hold both a
# third-party read and a durable write?
#
# Every node above this line answers a different question. #2269 narrowed which
# tools a SOURCE can reach; #534 gates each call; #628 the destination; #1136
# the outbound payload; #1963 which guards are armed per path. None of them asks
# whether one turn's envelope contains both halves of a toxic combination, and
# the roster node at `test_every_untrusted_ingest_source_reaches_no_durable_external_tool`
# structurally cannot: it keys on `capabilities.durable_external()` =
# TIER2_TOOLS ∪ TIER3_TOOLS, and every writer the digest turn actually holds —
# `Write`, `vault_write` — is tier-1, so they are outside its definition by
# construction. Measured at triage 2026-10-17: 13 of 16 sources co-held, and
# `grep -rn "co_present|co-presence" tests/ app/ workers/` returned 0 matches.
#
# The census is deliberately NAME-level and deliberately does NOT use
# `tool_tier(name) >= 1`: measured on this tree, that predicate is true for all
# 147 pool names (including `Read`, `Grep` and `Glob`), so a tier-keyed census
# would report every source as holding a durable write and say nothing. What it
# uses instead is the annotation classifier `side_effecting()` unioned with the
# four writers that classifier does not carry — `Write`, `Edit`, `vault_write`,
# `automod_vault_land`, none of which is in TIER2 ∪ TIER3 — minus the read-only
# and turn-state names.
#
# Bash is excluded by that definition, and the exclusion is a KNOWN blind spot,
# not a claim: a `curl` is one argument away, and `tool_tier("Bash")` is the
# command string, which no name-level census can see. #3202 answered owed entry 3
# of #2932 by PUBLISHING that blind spot instead of leaving it in this comment:
# every row in this table carries a `bash_held` boolean compiled from the same reach
# the row's own `durable_writes` come from, and the
# untrusted-ingest sources whose `co_present` verdict therefore does NOT extend to
# Bash are named, in the table, by
# `untrusted_ingest_sources_with_unmeasured_bash`. A reader of a
# `co_present: false` row has to look at that list before calling the source
# clean — `test_a_bash_holding_untrusted_ingest_source_is_reported_unmeasured_not_clean`
# is the node that says so. What is still owed is the command-level check itself,
# not the disclosure.
#
# The table's own tier coverage is published beside it as `durable_bash_shapes_covered`:
# the labels `safety._DURABLE_EXTERNAL_PATTERNS` rules, read off the live module, so
# "this recorded command sits below the durable-external tier" is checkable against a
# field rather than remembered in prose (#3414). It is a top-level key, not a per-row
# one — the shapes a table rules is a fact about the table, and copying it onto 16 rows
# would let 16 copies age at 16 different times.
#
# The fixture is the artifact acceptance clause (a) is graded against, and like
# the #2671 baseline above it is regenerated by an env-var run and compared on
# every one after, so the table cannot quietly age.
# ══════════════════════════════════════════════════════════════════════════════

CO_FIXTURE = Path(__file__).parent / "fixtures" / "worker_co_presence_baseline.json"

#: #3202 — where the census's Bash blind spot goes once it is published instead of
#: commented. `session_distill_bash_shapes.json` holds the Bash commands
#: `session-distill`'s retained transcripts actually recorded, one representative
#: per verb family, and is regenerated by
#: `test_record_the_session_distill_bash_shapes` under
#: `LLOYD_RECORD_BASH_SHAPES=1`.
#:
#: It is a committed artifact and NOT a live read of `~/lloyd-data/sessions`,
#: because that store is retention-swept: past the window a transcript is
#: `.json.gz` and past 90 days it is only ever an archive, so a node reading the
#: live store degrades silently to "no shapes seen" and passes. A recording node
#: reads the store; a comparison node reads the bytes it wrote (#1848's rule about
#: an archive being the only copy, applied to a census).
BASH_SHAPE_FIXTURE = (Path(__file__).parent / "fixtures"
                      / "session_distill_bash_shapes.json")

#: The Bash shape the tiering helper must refuse, measured against
#: `app.harness.safety.match_durable_external` at #3202's triage: a write verb plus
#: a non-loopback host is the one HTTP shape the tier table calls durable-external
#: (tier 2, label "HTTP write to a non-loopback host"). It is the non-vacuity
#: control for the recorded corpus, so it is deliberately the WRITE shape and not
#: a bare `curl <url>`. Which shapes the table rules at all is published as
#: `durable_bash_shapes_covered` in the census — read off
#: `safety._DURABLE_EXTERNAL_PATTERNS`, so it is the table's coverage and not a
#: remembered list of commands — and a read-shaped egress command is in none of
#: them, which is why seeding "a curl" would have made this control pass on a
#: command the ladder reads tier 1. Widening the table to the read shapes is a
#: settled decline with a named trigger, not an open question: the ruling is in the
#: banner above the shape-corpus nodes.
SEED_DURABLE_BASH = "curl -X POST -d @- https://api.example.com"

#: The 13 sources whose committed `co_present` is true on the base this round opened
#: at (`2a5778b6`). Twelve are the names #3202's triage measured; `youtube-digest` is
#: the thirteenth and it joined by DECISION of #3201, which took the two-stage pilot out
#: of the video path and accepted that turn's co-presence in exchange — the node that
#: says so is `test_the_reverted_video_turn_is_co_present_by_decision_and_the_report_still_lists_the_rest`.
#: Publishing a Bash dimension must not move a single one of them: `co_present` is the
#: name-level co-presence verdict, and the Bash answer is its own published field. A
#: source entering or leaving this list is either this round's side effect, or a real
#: split — which is that split's own round and owns this list.
CO_PRESENT_AT_2026_10_23 = frozenset({
    "arch-review", "autocode", "automod-regression", "autoresearch",
    "backlog-cluster", "board-steward", "cost-investigate", "deep-research",
    "failure-ledger", "frontend-probe-canary", "owed-check", "scheduled-task",
    "youtube-digest", "fitness",  # fitness: 2026-11-22, undeclared, subprocess-only, no model turn
    # errand: 2026-12-09, undeclared like scheduled-task — Alan's own multi-step work,
    # which needs mail and the browser; bounded by the per-errand grant scope.
    "errand"})

#: How many verb families the recording node commits. The corpus measured at
#: triage was 720 Bash commands in 111 transcripts across 180 families, so a
#: family, not a command, is the unit that fits in a committed file — and the
#: artifact publishes `commands_total`, `commands_covered`, `families_total` and
#: `families_recorded` together, so the truncation is visible in the table rather
#: than implied by its length.
BASH_SHAPE_MAX_FAMILIES = 24

#: The numeric cite #3202 retires (`capabilities.py:` + a five-line range inside
#: that module), assembled rather than spelled. The node that bans it scans THIS
#: file's own source, so a literal here would be the second occurrence of the thing
#: it is banning — the first attempt at that node failed on its own assertion line.
#: Assembled constants are the only way a whole-file ban can name its target; the
#: assert messages say the same thing in words.
_STALE_CAPABILITIES_CITE = "512" + "-" + "516"

#: The four durable writers the annotation classifier does not carry. `Write` and
#: `vault_write` are the two this item's pilot is about, and neither is in
#: TIER2 ∪ TIER3 — that is the whole reason #2269's roster node could not see the
#: co-presence it now names.
_EXTRA_DURABLE_WRITERS = frozenset({"Write", "Edit", "vault_write", "automod_vault_land"})

#: A turn's own scratchpad and its cleared-result read-back: `side_effecting()`
#: answers True for `Scratchpad`, but neither name mutates anything outside the
#: turn, and counting them would put every source in the report for keeping notes.
_TURN_STATE_NAMES = frozenset({"Scratchpad", "recall_observation"})

#: Third-party read / egress reach. Names, not prefixes: a name-level census with
#: an explicit list is auditable, and a prefix match would quietly include tools
#: nobody intended. The browser set is every verb that MOVES the page or reads it,
#: because a browser that can navigate can reach a URL of an injected instruction's
#: choosing with the session's cookies beside it.
_EGRESS_TOOLS = frozenset({
    "http_search", "http_fetch", "http_request",
    "browser_navigate", "browser_snapshot", "browser_scroll", "browser_press",
    "browser_select", "browser_tabs", "browser_wait", "browser_cookies",
    "browser_evaluate", "browser_click", "browser_fill", "browser_drag",
    "browser_screenshot", "browser_message", "browser_read", "browser_form",
})


def _durable_write_names(reach: frozenset[str]) -> list[str]:
    """The durable-effect half of a reachable set, by the definition above."""
    return sorted(name for name in reach
                  if (tool_annotations.side_effecting(name)
                      or name in _EXTRA_DURABLE_WRITERS)
                  and name not in tool_annotations.READ_ONLY
                  and name not in _TURN_STATE_NAMES)


def _egress_names(reach: frozenset[str]) -> list[str]:
    """The third-party read / egress half of a reachable set."""
    return sorted(name for name in reach if name in _EGRESS_TOOLS)


def _bash_held(reaches) -> bool:
    """Whether `Bash` survives in at least one of this row's compiled turns.

    The census's durable-write definition excludes `Bash` by name, and it is
    right to: `Bash`'s tier is the command string, so no name-level predicate can
    call it durable (#2932's blind spot). But excluding it silently is what let
    `session-distill` — whose most-used tool IS Bash, 721 calls over its 110
    retained runs — read as a clean row. So the census publishes the question
    rather than answering it.

    It is answered from the SAME reach set the row's `durable_writes` and
    `egress_reads` come from, and not from the declared capability name, because
    ten of the sixteen rows belong to a source with no `SOURCE_CAPABILITIES` entry
    at all (`arch-review`, `autocode`, `automod-regression`, `autoresearch`,
    `backlog-cluster`, `board-steward`, `cost-investigate`, `failure-ledger`,
    `frontend-probe-canary`, `owed-check` — measured 2026-10-23). A name-level
    definition reports those ten `false` while the very row beside it lists a
    reach that contains `Bash`, which is a second, worse blind spot: the table
    would contradict itself. For a declared source the two definitions agree
    today (verified on all six of them), and
    `test_the_bash_held_field_agrees_with_both_ways_a_source_can_hold_bash` is what fails if
    they ever part — that divergence is the interesting case, not a nuisance.
    """
    return any("Bash" in reach for reach in reaches)


def _bash_declared(src: str) -> bool:
    """Whether this source's DECLARED set resolves to include `Bash`.

    Kept separate from `_bash_held` on purpose: clause 1 of #3202 is a claim about
    the roster, so the comparison has to go through the same `caps.expand` the
    dispatcher compiles — a source that gains `Bash` via a capability set rather
    than by name has to move the table exactly as a literal name does.
    """
    declared = caps.SOURCE_CAPABILITIES.get(src)
    return bool(declared) and "Bash" in caps.expand(declared)


#: The census's unit is the DISPATCH CONTEXT, not the source label.
#:
#: `youtube-digest` is registered once in the queue and stays there — #2932 splits its
#: jobs into turns, it does not register a worker — so a split source gains ENVELOPES
#: rather than a roster name nobody declared. Where those envelopes come from is the
#: whole design of this section: they are read out of the source module's own published
#: `TURN_ENVELOPES`, never hand-fed from this file. The first version of this census
#: carried a `_SPLIT_ENVELOPES` map written by hand here, and it recorded
#: `youtube-digest: co_present false` while the same source's PAPERS child
#: (`workers/sources/youtube_digest.py`, `extra_disallowed=list(PAPER_DISALLOWED)`)
#: still reached `http_fetch` beside `Write` — a table that named a source fixed
#: because the test author had not thought of its third turn shape. The two nodes
#: below are what make that unreadable: the envelope set comes from the module, and
#: every `extra_disallowed=` argument the module's own AST passes has to be one of
#: them, or the row says so by the site's position-stable name (`SITE_NAME_RE`, #4451
#: — it used to say so by line number, which any diff that inserted a line could move).
def _source_module(src: str):
    """The module that owns this roster name, found by its own `NAME`."""
    import importlib
    import pkgutil

    import workers.sources as pkg
    for info in pkgutil.iter_modules(pkg.__path__):
        if info.name.startswith("_"):
            continue
        candidate = importlib.import_module(f"workers.sources.{info.name}")
        if getattr(candidate, "NAME", None) == src:
            return candidate
    return None


def _deny_parts(node: ast.AST) -> list[ast.AST]:
    """Flatten one `extra_disallowed` argument into the expressions it unions.

    `list(X)`, `sorted(X)`, `set(A) | set(B)` and `[*A, "b"]` are all one deny set
    spelled three ways, and the census asks a question about the SET, so the
    wrappers come off before anything is judged.
    """
    out: list[ast.AST] = []
    stack = [node]
    while stack:
        part = stack.pop()
        if isinstance(part, ast.Call) and getattr(part.func, "id", None) in {
                "list", "sorted", "set", "frozenset", "tuple"} and part.args:
            stack.append(part.args[0])
        elif isinstance(part, ast.BinOp) and isinstance(part.op, ast.BitOr):
            stack.extend([part.left, part.right])
        elif isinstance(part, (ast.List, ast.Tuple)):
            stack.extend(part.elts)
        else:
            out.append(part)
    return out


def _site_labels(node: ast.AST) -> list[str]:
    """The `TURN_ENVELOPES[...]` labels one argument cites."""
    out = []
    for part in _deny_parts(node):
        if (isinstance(part, ast.Subscript)
                and getattr(part.value, "id", None) == "TURN_ENVELOPES"
                and isinstance(part.slice, ast.Constant)
                and isinstance(part.slice.value, str)):
            out.append(part.slice.value)
    return out


def _site_measured(node: ast.AST, mod) -> bool:
    """Whether the census compiles this argument as one of the source's envelopes.

    Two shapes are measured: a `TURN_ENVELOPES[label]` lookup for a label the module
    publishes, and — for a module that publishes NO registry — its own module-level
    `DISALLOWED`, which is exactly what `_co_envelopes` below compiles as its `turn`
    row. Anything else (a second named constant like `autotriage.SWEEP_DISALLOWED`, a
    bare list literal like `board_steward`'s) narrows a turn the census cannot see, so
    the row records it. `has_registry` is load-bearing: once a source publishes
    envelopes, its bare `DISALLOWED` is a shape no turn dispatches, and counting it
    would let a split source keep an unmeasured narrowing behind a published row.
    """
    registry = getattr(mod, "TURN_ENVELOPES", None)
    parts = _deny_parts(node)
    if not parts:
        return False
    for part in parts:
        labels = _site_labels(part)
        if labels:
            if not all(label in registry for label in labels):
                return False
            continue
        if registry is None and isinstance(part, ast.Name) and part.id == "DISALLOWED":
            continue
        return False
    return True


#: The grammar of one `unmeasured_sites` entry, #4451: `<qualname>:<envelope>#<ordinal>`.
#:
#: Position-stable ON PURPOSE, because the entry used to be `call.lineno` and a line
#: number is not a fact about a capability, it is a fact about where the file happens
#: to sit. Round `SM_20261121_042538` (#4284) added 11 lines above
#: `workers/sources/autotriage.py`'s one `extra_disallowed=` call — one local
#: `close_refused`, one `and`, one `**B.close_refusal_fields(...)` — which moved that
#: call from 1520 to 1531 and reddened
#: `test_the_co_presence_baseline_is_current_and_names_every_co_present_source` on a
#: whole-dict equality with nothing else in the 33 KB fixture moving
#: (`live-only=['1531']`, `committed-only=['1520']`). That round changed no tool use,
#: no import and no durable write, so its `tests` rung was failed by a POINTER, not by
#: a capability change, and the only fix available to it was to re-record the table.
#:
#: All three parts are read off the module's own syntax, never off the calendar:
#: the dotted def/class path the call sits in (`<module>` at top level); the envelope
#: the site narrows, which is the `TURN_ENVELOPES[...]` label it cites — joined with
#: `+` when one argument unions several — or, when it cites none, the label `_co_envelopes`
#: itself gives the module's single base compile (`turn`), and `unlabeled` for a site
#: inside a module that DOES publish a registry and still names no envelope; and the
#: ordinal of this call among the UNMEASURED calls sharing that qualname-and-envelope
#: pair, in source order. Measured calls are not named, so they are not counted either:
#: a measured site added beside a named one — the same function, the same envelope token
#: — cannot renumber it, which is the one remaining way a name could move without a
#: capability changing. So the name says which site it is, a re-record can move it only
#: when a real unmeasured site appears or disappears, and inserting a line above a site
#: moves nothing.
SITE_NAME_RE = re.compile(r"^(?:<module>|[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)"
                          r":[\w.+-]+#[1-9]\d*$")

#: The envelope token `_narrowing_report` gives a site that cites no `TURN_ENVELOPES`
#: label: the module's own registry decides. `turn` is the label `_co_envelopes` compiles a
#: registry-less module under, so the name agrees with the row beside it; `unlabeled`
#: is the case where no compiled envelope can be meant, and says so rather than
#: borrowing `turn` from a module that has one.
SITE_TOKEN_NO_REGISTRY = "turn"
SITE_TOKEN_NO_LABEL = "unlabeled"


def _site_qualname(node: ast.AST, parents: dict) -> str:
    """The dotted def/class path a node sits in, outermost first, `<module>` at top level.

    Reads only the enclosing syntax — no line number — which is what makes it a legal
    ingredient of a site name (#4451). A nested helper is named by its own chain, not
    by `<locals>`, because Python's own `<locals>` marker carries the enclosing CALL's
    identity, which no AST walk can resolve statically and which a rename would move.
    """
    chain = []
    current = parents.get(node)
    while current is not None:
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            chain.append(current.name)
        current = parents.get(current)
    return ".".join(reversed(chain)) or "<module>"


def _narrowing_report(mod) -> dict:
    """What this module narrows per call site, and whether the census measures each.

    Reported, never suppressed: `unmeasured_sites` names every unmeasured site by the
    position-stable identifier documented on `SITE_NAME_RE`, so a source that narrows a
    turn outside its published registry is visible in the committed table the same way
    a co-present source is — and, unlike the line number this field held until #4451,
    a diff that only inserts lines above the site cannot move the entry.

    This is the ONE place the census reads a source's position, which is what
    `test_no_census_field_but_the_site_names_is_derived_from_source_position` pins:
    `dispatch_sites` is a count, `envelopes` and `unreferenced_envelopes` are label
    sets, and every other field of a row comes from a compiled options object.
    """
    registry = getattr(mod, "TURN_ENVELOPES", None) or {}
    try:
        tree = ast.parse(Path(mod.__file__).read_text(encoding="utf-8"))
    except OSError:
        return {"envelopes": sorted(registry), "dispatch_sites": 0,
                "unmeasured_sites": [], "unreferenced_envelopes": sorted(registry)}
    parents: dict = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    # Ordered by position because the ORDINAL is a statement about source order: the
    # k-th call in this function that narrows this envelope WITHOUT the census being
    # able to measure it. The emitted name itself carries no position, so nothing here
    # moves when lines are inserted above a site, and a measured site sharing a
    # function-and-envelope key with a named one moves nothing either, because it is
    # skipped before it is ever counted.
    sites = sorted((call.lineno, call.col_offset, _site_qualname(call, parents), kw.value)
                   for call in ast.walk(tree) if isinstance(call, ast.Call)
                   for kw in call.keywords if kw.arg == "extra_disallowed")
    used = {label for _, _, _, value in sites for label in _site_labels(value)}
    named: list[str] = []
    counted: dict[str, int] = {}
    for _, _, qualname, value in sites:
        if _site_measured(value, mod):
            continue
        labels = _site_labels(value)
        envelope = ("+".join(sorted(labels)) if labels else
                    SITE_TOKEN_NO_REGISTRY if not registry else SITE_TOKEN_NO_LABEL)
        key = f"{qualname}:{envelope}"
        counted[key] = counted.get(key, 0) + 1
        named.append(f"{key}#{counted[key]}")
    return {"envelopes": sorted(registry),
            "dispatch_sites": len(sites),
            "unmeasured_sites": sorted(named),
            "unreferenced_envelopes": sorted(set(registry) - used)}


def _census_options(src: str, mod) -> RunOptions:
    """The base turn options this source's own call site builds.

    `_options` above covers the four sources #2269's node names. The census covers
    every roster name, so it resolves each module out of `workers/sources/` by its own
    `NAME` rather than a hand-kept map — a source added to the roster appears in
    the denominator with nobody remembering to add a row here, which is the same
    reason `guard_arm_matrix.worker_source_names()` reads the AST.
    """
    return C._worker_run_options(
        4, source=src,
        extra_disallowed=list(getattr(mod, "DISALLOWED", ()) or ()))


def _co_envelopes(src: str, mod) -> dict:
    """Every turn options-object this source can dispatch, by a stable label.

    From the module's published registry when it has one, otherwise the single base
    compile. Nothing in this file names an envelope.
    """
    registry = getattr(mod, "TURN_ENVELOPES", None)
    if registry:
        return {label: C._worker_run_options(
            4, source=src, extra_disallowed=list(registry[label]))
            for label in sorted(registry)}
    return {"turn": _census_options(src, mod)}


def _durable_bash_shapes_covered() -> list[str]:
    """The shapes the durable-external tier table rules, read off the live module.

    Derived rather than written out, because this is the table's own coverage and
    nothing else. `match_durable_external` returns one of these labels when a
    command's shape is irreversible-and-external and None for every other shape, so
    any sentence of the form "this recorded command sits below the durable-external
    tier" is a claim about THIS list and changes the moment a pattern is added in
    `app/harness/safety.py`. A hand-copied list here would be a second table: it
    would go on naming six shapes after the seventh shipped, which is the expiring
    citation #3414 exists to remove. Reaching for the underscore name is deliberate
    and is what `test_the_shape_table_lives_in_safety_beside_the_hard_denies` in
    `tests/test_grant_bash_tier.py` already does to the same table — the labels are
    the strings a grant denial prints, so they are the table's published vocabulary,
    not an implementation detail.
    """
    return sorted({label for _, label in safety._DURABLE_EXTERNAL_PATTERNS})


def _co_census() -> dict:
    """Recompute the whole table from the live compile, per pool name.

    `co_present` is per ENVELOPE: true only when ONE dispatch context holds both a
    durable write and third-party egress reach. Taking the union of two stages and
    then asking the question would re-pair the halves the split exists to unpair.
    """
    sources = {}
    for src in sorted(gam.worker_source_names()):
        mod = _source_module(src)
        envelopes = {}
        reaches: list[frozenset[str]] = []
        for label, opts in sorted(_co_envelopes(src, mod).items()):
            reach = _reach_after(opts)
            reaches.append(reach)
            envelopes[label] = {
                "reachable": len(reach),
                "durable_writes": _durable_write_names(reach),
                "egress_reads": _egress_names(reach),
            }
        durable = sorted({n for env in envelopes.values() for n in env["durable_writes"]})
        egress = sorted({n for env in envelopes.values() for n in env["egress_reads"]})
        sources[src] = {
            "declared": src in caps.SOURCE_CAPABILITIES,
            # Published, not answered: the row's `co_present` stays the name-level
            # verdict it has always been, and this field says whether that verdict
            # can be trusted for the one tool whose tier is an argument. Read
            # `co_present: false` beside `bash_held: true` and the row is telling
            # you the census did not look, not that the source is clean. Derived
            # from the reaches just compiled, so it can never contradict the
            # `durable_writes` beside it; for a declared source it is also what the
            # roster says, which is the equality #3202 clause 1 grades.
            "bash_held": _bash_held(reaches),
            "durable_writes": durable,
            "egress_reads": egress,
            "envelopes": envelopes,
            "co_present": any(env["durable_writes"] and env["egress_reads"]
                              for env in envelopes.values()),
            # Which turn shapes the row is a statement about, and whether any call
            # site in the module narrows a turn this row does not describe.
            "narrowing": _narrowing_report(mod) if mod else {
                "envelopes": [], "dispatch_sites": 0,
                "unmeasured_sites": [], "unreferenced_envelopes": []},
        }
    return {"pool": len(POOL),
            "durable_write_definition": (
                "side_effecting(name) ∪ {Write, Edit, vault_write, automod_vault_land} "
                "minus READ_ONLY and the turn-state names (Scratchpad, recall_observation); "
                "NOT tool_tier(name) >= 1, which is true for all 147 pool names and would "
                "report every source, and NOT durable_external() = TIER2 ∪ TIER3, which "
                "excludes Write and vault_write and so cannot see the pilot's own pair. "
                "Bash is excluded by name: its tier is the command string, so this "
                "definition cannot see it and does not pretend to — where that question "
                "is answered is the published `bash_held` field on every row, "
                "and for the most-protected fleet the named list "
                "`untrusted_ingest_sources_with_unmeasured_bash` below. A row's "
                "`co_present` is NOT a statement about Bash (#3202, owed entry 3 of "
                "#2932)."),
            "sources": sources,
            "co_present_sources": sorted(s for s, r in sources.items()
                                         if r["co_present"]),
            # Named, not tolerated: a source here narrows a turn its own row does not
            # measure, so its `co_present` value is only a statement about the shapes
            # the census could see. Today that is every source that has not published
            # a registry, which is the same unsplit fleet the row above names.
            "sources_with_unmeasured_narrowing": sorted(
                s for s, r in sources.items()
                if r["narrowing"]["unmeasured_sites"]
                or r["narrowing"]["unreferenced_envelopes"]),
            # The third named list, and the one #3202 exists for. It follows the
            # precedent one line above: a row is never tolerated as clean, it is
            # NAMED as un-measured on a dimension the census cannot reach. Here that
            # dimension is Bash — whose tier is the command string, so a `co_present`
            # computed from tool names says nothing about it — and the fleet is
            # `capabilities.UNTRUSTED_INGEST_SOURCES`, the sources whose entire input
            # is text somebody else wrote. Today that is `session-distill`: 721 Bash
            # calls over its 110 retained runs, in a row whose `co_present` reads
            # false. A name-level check cannot answer it and a command-level check
            # does not exist yet, so the table now says which of the two it is.
            "untrusted_ingest_sources_with_unmeasured_bash": sorted(
                s for s in caps.UNTRUSTED_INGEST_SOURCES
                if s in sources and sources[s]["bash_held"]),
            # The tier table's own coverage, published beside the rows that lean on it.
            # `bash_held` says which sources hold Bash, and the shape corpus under this
            # file's #3202 section says which commands one of them actually recorded;
            # neither can say whether the ladder could have caught a shape, and that is
            # what this field is. Read from the live table on every recompute, so a
            # pattern shipped in `safety.py` moves it with no edit here — the only
            # reason a sentence like "the recorded commands sit below the tier" is safe
            # to read at all (#3414, which retired the marker that re-asked the
            # widening question in this file's own banner).
            "durable_bash_shapes_covered": _durable_bash_shapes_covered()}


@pytest.mark.skipif(not os.environ.get("LLOYD_RECORD_CO_PRESENCE"),
                    reason="recording mode only (LLOYD_RECORD_CO_PRESENCE=1)")
def test_record_the_co_presence_baseline():
    """The one node allowed to write the table, and it checks what it wrote.

    Recording is a node and not a branch inside the comparison node below, so the
    comparison node never reports anything but a verdict: an env var used to turn it
    into a skip, and a skipped census reads as a census that agreed. The re-read is
    what keeps this from passing on a write that did not land. Same shape as
    `test_record_the_baseline` above, which is this file's precedent for the mode.
    """
    live = _co_census()
    CO_FIXTURE.write_text(json.dumps(live, indent=1, sort_keys=True) + "\n")
    assert json.loads(CO_FIXTURE.read_text()) == live, (
        "the recorded table does not read back as what the compile says")
    assert len(live["sources"]) == len(gam.worker_source_names())


def test_the_co_presence_baseline_is_current_and_names_every_co_present_source():
    """Clause 1(a): the committed table is recomputed live, and every co-present
    source appears in it BY NAME.

    Report, do not whitelist: the sources still running today's deny compile are
    expected to violate the property and must stay visible in the fixture — the
    node asserts the list equals what the compile says, so a source cannot leave
    the report by being added to an allow-list of exceptions. The second half is
    the clause's own failure mode: a source that stopped being enumerated would
    otherwise drop out of the report silently, and an absent row would read as a
    source that had been fixed.
    """
    live = _co_census()

    committed = json.loads(CO_FIXTURE.read_text())
    assert live == committed, (
        "the co-presence table no longer matches the live compile — re-derive it with "
        "LLOYD_RECORD_CO_PRESENCE=1 and READ the diff before committing it: a source "
        "entering the list is a new co-presence, and one leaving it needs a reason")

    roster = set(gam.worker_source_names())
    assert set(committed["sources"]) == roster, (
        f"rows missing from the report: {sorted(roster - set(committed['sources']))}")
    for src, row in committed["sources"].items():
        per_env = any(env["durable_writes"] and env["egress_reads"]
                      for env in row["envelopes"].values())
        assert row["co_present"] == per_env, (
            f"{src}: the co-present flag disagrees with its own envelopes — the property "
            "is about ONE dispatch context, so it is computed per envelope, not on the "
            "union of a source's stages")
    assert committed["co_present_sources"] == sorted(
        s for s, r in committed["sources"].items() if r["co_present"]), (
        "a co-present source is missing from the named list")
    # The second named list: a row whose `co_present` is only a statement about the
    # shapes the census could see. If a source ever reads clean while narrowing a turn
    # the table never compiled, this is the line that says so.
    assert committed["sources_with_unmeasured_narrowing"] == sorted(
        s for s, r in committed["sources"].items()
        if r["narrowing"]["unmeasured_sites"]
        or r["narrowing"]["unreferenced_envelopes"]), (
        "a source narrowing a turn its own row does not measure is missing from the "
        "named list")

    # #3202 clause 1, named rather than left to the equality above. That equality
    # does catch a stale table, but with the message "the table no longer matches
    # the compile"; the clause is about a specific field, so a row that has no Bash
    # dimension at all, or one that disagrees with the declared set, is reported per
    # source here. Every declared row must carry it — a source added to the roster
    # tomorrow carries it too, because the census emits it for all 16 rows.
    for src, row in committed["sources"].items():
        if not row["declared"]:
            continue
        assert "bash_held" in row, (
            f"{src}: a declared source's row carries no `bash_held`, so a reader "
            "cannot tell whether its `co_present` covers the one tool whose tier is "
            "a command string")
        assert row["bash_held"] == _bash_declared(src), (
            f"{src}: the row says bash_held={row['bash_held']!r} but "
            "caps.expand(SOURCE_CAPABILITIES) says {_bash_declared(src)!r} — the field "
            "is a published claim about the declared set, so it has to be that set")

    # #3202 clause 2: the named list is recomputed, never re-quoted, and an
    # untrusted-ingest source with no row would drop out of it silently — which is
    # how a source stops being protected here.
    assert set(caps.UNTRUSTED_INGEST_SOURCES) <= set(committed["sources"]), (
        f"{sorted(set(caps.UNTRUSTED_INGEST_SOURCES) - set(committed['sources']))} "
        "is in capabilities.UNTRUSTED_INGEST_SOURCES with no row in this table")
    assert committed["untrusted_ingest_sources_with_unmeasured_bash"] == sorted(
        s for s in caps.UNTRUSTED_INGEST_SOURCES
        if committed["sources"][s].get("bash_held")), (
        "a Bash-holding untrusted-ingest source is missing from the named list, so "
        "its `co_present: false` would read as a clean verdict")

    # #3202 clause 2's other half: adding a Bash dimension must not have moved a
    # single co-present verdict. Pinned to the 13 names on this round's base, because
    # `live == committed` above is satisfied by a table that moved them together
    # with the new field — a side effect on this property would be a side effect on
    # the one thing the census has always reported.
    assert set(committed["co_present_sources"]) == set(CO_PRESENT_AT_2026_10_23), (
        f"the co-present roster moved: gained "
        f"{sorted(set(committed['co_present_sources']) - CO_PRESENT_AT_2026_10_23)}, "
        f"lost {sorted(CO_PRESENT_AT_2026_10_23 - set(committed['co_present_sources']))}. "
        "#3202 publishes a Bash dimension and asserts no source's `co_present` "
        "changes as a side effect; a source that genuinely split is that split's "
        "own round and owns this list")


# ══════════════════════════════════════════════════════════════════════════════
# #4451 — an unmeasured narrowing site is named, never pointed at.
#
# The census's `sources.<src>.narrowing.unmeasured_sites` field used to hold
# `call.lineno`. A line number is not a capability: it is where a call happens to sit,
# so ANY diff that inserted a line above a narrowing site in a worker source reddened
# `test_the_co_presence_baseline_is_current_and_names_every_co_present_source` — whose
# whole-dict equality is the field's only reader — and left that round one remedy,
# re-recording the table. #4284 paid it for 11 lines: `autotriage._execute_sweep`'s one
# `extra_disallowed=` call moved 1520 → 1531 and the deep-diff of census against
# fixture printed one line, `live-only=['1531'] committed-only=['1520']`, with no
# `co_present`, `durable_writes` or `dispatch_sites` value anywhere in the 33 KB table
# moving. Three commits (`43cc6ba7`, `b2750532`, `1ff323fb`) each carried the fixture in
# the same commit as a `workers/sources/*.py` edit, which is that churn, precedent.
#
# What follows pins the replacement from both ends: the names are position-stable
# (a shifted file cannot move one) and they are not merely inert, because a genuine new
# narrowing still arrives as exactly one new name.
# ══════════════════════════════════════════════════════════════════════════════

#: A worker source in miniature, with the two shapes the census has to tell apart: one
#: site citing a published envelope (measured, so never named) and one narrowing with a
#: bare list inside a module that DOES publish a registry (unmeasured, so named
#: `writer_options:unlabeled#1`). #4451's two mutation nodes shift and grow THIS rather
#: than a real source, because the property under test is the census's pointer, not
#: anything `autotriage` does.
SYNTH_WORKER_BASE = '''\
TURN_ENVELOPES = {
    "stage-a-reader": ["Bash"],
    "stage-b-writer": ["Bash", "Write"],
}


def reader_options():
    return run_prompt_in_session(
        "prompt",
        extra_disallowed=list(TURN_ENVELOPES["stage-a-reader"]),
    )


def writer_options():
    # a judgment, not an action
    return run_prompt_in_session(
        "prompt",
        extra_disallowed=["Task", "Edit"],
    )
'''

#: The inserted lines. Real assignments, not comments: #4284's +11 were
#: `close_refused = B.record_verdict(...) is None`, its `close = close and not
#: close_refused`, and one `**B.close_refusal_fields(...)` spread — code, and the
#: fixture moved anyway. The two arms insert at different heights so a shift is proven
#: both above the enclosing `def` and inside it.
SYNTH_FILLER_INSIDE = "".join(f"    note_{i} = {i}\n" for i in range(8))
SYNTH_FILLER_ABOVE = "".join(f"TOP_{i} = {i}\n" for i in range(9))

#: A second site citing an envelope that is NOT in the registry — a genuine new
#: narrowing, which is exactly what the report exists to see — and a third in the same
#: function under the same absent label, which only the ordinal can tell apart.
SYNTH_GHOST = SYNTH_WORKER_BASE + '''

def ghost_options():
    return run_prompt_in_session(
        "prompt",
        extra_disallowed=list(TURN_ENVELOPES["stage-c-ghost"]),
    )
'''

SYNTH_GHOST_TWICE = SYNTH_WORKER_BASE + '''

def ghost_options(reuse):
    if reuse:
        return run_prompt_in_session(
            "prompt",
            extra_disallowed=list(TURN_ENVELOPES["stage-c-ghost"]),
        )
    return run_prompt_in_session(
        "prompt",
        extra_disallowed=list(TURN_ENVELOPES["stage-c-ghost"]),
    )
'''

#: A module that publishes NO registry — the shape `autotriage`, `board_steward` and
#: `owed_check` have, which is why their rows carry the `turn` token — holding BOTH kinds
#: of site in ONE function: `list(DISALLOWED)` is the deny set `_co_envelopes` compiles
#: as that row, so it is measured, and `list(SWEEP_DISALLOWED)` (the constant name
#: `autotriage` really uses) narrows a turn the census cannot see. Neither cites a
#: `TURN_ENVELOPES` label, so both fall under one qualname-and-envelope key
#: (`sweep:turn`) and the ordinal is the only thing that could move when the measured one
#: sits beside the named one. No source in the tree has that pair today; this is the
#: costume a line number would wear next.
SYNTH_MEASURED_BESIDE = '''\
DISALLOWED = ["Bash", "Write"]

SWEEP_DISALLOWED = ["Bash", "Task"]


def sweep(both):
    if both:
        return run_prompt_in_session(
            "prompt",
            extra_disallowed=list(DISALLOWED),
        )
    return run_prompt_in_session(
        "prompt",
        extra_disallowed=list(SWEEP_DISALLOWED),
    )
'''

#: The same module with that one measured call deleted, so the only difference between
#: the two reports is how the shared key was counted.
SYNTH_MEASURED_GONE = '''\
DISALLOWED = ["Bash", "Write"]

SWEEP_DISALLOWED = ["Bash", "Task"]


def sweep(both):
    if both:
        pass
    return run_prompt_in_session(
        "prompt",
        extra_disallowed=list(SWEEP_DISALLOWED),
    )
'''


def _synth_shifted(inside_function: bool) -> str:
    """`SYNTH_WORKER_BASE` with filler inserted above its unmeasured site."""
    if inside_function:
        return SYNTH_WORKER_BASE.replace(
            "    # a judgment, not an action\n",
            "    # a judgment, not an action\n" + SYNTH_FILLER_INSIDE)
    return SYNTH_WORKER_BASE.replace(
        "def writer_options():", SYNTH_FILLER_ABOVE + "\ndef writer_options():")


def _synthetic_worker_module(text: str, name: str, tmp_path: Path):
    """`text` compiled as a module whose `__file__` is a real file on disk.

    `_narrowing_report` re-reads `mod.__file__`, so a synthetic source has to exist as
    bytes and not only as an exec'd namespace. `run_prompt_in_session` is deliberately
    undefined here: every call sits inside a body no test runs.
    """
    import importlib.util

    path = tmp_path / f"{name}.py"
    path.write_text(text, encoding="utf-8")
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _raw_site_lines(text: str) -> list[int]:
    """The literal line numbers of the `extra_disallowed=` calls in `text`.

    Only ever a non-vacuity control: it proves an insertion really moved a site, so the
    equality of two reports is a verdict about the names and not a verdict that the two
    texts turned out identical after all.
    """
    tree = ast.parse(text)
    return sorted(call.lineno for call in ast.walk(tree) if isinstance(call, ast.Call)
                  for kw in call.keywords if kw.arg == "extra_disallowed")


def _split_site_name(site: str) -> tuple[str, str, str]:
    """Split a published site name into (qualname, envelope, ordinal), by the grammar."""
    head, _, ordinal = site.rpartition("#")
    qualname, _, envelope = head.partition(":")
    return qualname, envelope, ordinal


def _module_grammar(src: str) -> tuple[set[str], list[str], set[str]]:
    """What a source module can legitimately publish, read independently of the census.

    Returns (every def/class path in the file, every `TURN_ENVELOPES` label the module's
    call sites cite, every literal line number one of those calls sits on). The node
    that reads it re-derives the grammar from the module rather than from
    `_narrowing_report`, so a change of format there has to be a change here too.
    """
    mod = _source_module(src)
    assert mod is not None, f"{src}: no module owns this roster name"
    source = Path(mod.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    parents: dict = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    paths = {"<module>"}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            paths.add(_def_path(node, parents))
    cited, lines = set(), []
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        for kw in call.keywords:
            if kw.arg == "extra_disallowed":
                lines.append(str(call.lineno))
                cited.update(_site_labels(kw.value))
    return paths, sorted(cited), lines


def _def_path(node: ast.AST, parents: dict) -> str:
    """The dotted def/class path of one definition node, `<module>` for the top level."""
    chain = []
    current = node
    while current is not None:
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            chain.append(current.name)
        current = parents.get(current)
    return ".".join(reversed(chain)) or "<module>"


def _census_helper_functions() -> dict[str, ast.AST]:
    """Every function in THIS file that `_co_census` reaches, transitively.

    Reached by name through `ast.Call` nodes with a bare `func`, which is how this file
    calls its own helpers; a call through an attribute (`caps.expand`,
    `gam.worker_source_names`, `C._worker_run_options`) leaves this file and is not
    collected — `guard_arm_matrix.worker_source_names()` returns roster NAMES, so it is
    not a route a position could travel, and the two other files it names are modules
    that never see a source's AST at all.
    """
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    defs = {n.name: n for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    reached: dict[str, ast.AST] = {}
    stack = ["_co_census"]
    while stack:
        name = stack.pop()
        fn = defs.get(name)
        if fn is None or name in reached:
            continue
        reached[name] = fn
        for node in ast.walk(fn):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                stack.append(node.func.id)
    return reached


def _publishes_an_integer(node, path: str = "$") -> list[str]:
    """Every path in the committed table whose value is an integer (a count, or a leak)."""
    if isinstance(node, dict):
        return [p for k, v in node.items() for p in _publishes_an_integer(v, f"{path}.{k}")]
    if isinstance(node, list):
        return [p for i, v in enumerate(node)
                for p in _publishes_an_integer(v, f"{path}[{i}]")]
    return [path] if isinstance(node, int) and not isinstance(node, bool) else []


def test_the_unmeasured_site_names_are_position_stable_identifiers_not_line_numbers():
    """Clause 1: every named site is identified by an identifier derived from its module.

    `enclosing function qualname + the envelope label + an ordinal`, and no bare line
    number anywhere in the field. Both halves can fail: the old format (`1520`, an INT
    in the JSON) fails the type check, the digit check, the grammar and the
    "is it one of my call sites' line numbers" cross-check at once, and a format that
    drifted away from the module's own syntax fails the qualname and label checks.
    """
    committed = json.loads(CO_FIXTURE.read_text())
    named = [(src, site)
             for src, row in sorted(committed["sources"].items())
             for site in row["narrowing"]["unmeasured_sites"]]
    assert named, (
        "nothing is in the report, so this node would be grading an empty list: the "
        "census names every source that narrows a turn it does not compile, and at this "
        "item's base that is 3 sites — autotriage, board-steward and owed-check")

    for src, site in named:
        assert isinstance(site, str), (
            f"{src}: {site!r} is a {type(site).__name__}, and the only integer this "
            "field ever held was a line number")
        assert not site.isdigit(), f"{src}: {site!r} is a bare line number"
        assert SITE_NAME_RE.fullmatch(site), (
            f"{src}: {site!r} is not `<qualname>:<envelope>#<ordinal>` (SITE_NAME_RE)")
        qualname, envelope, ordinal = _split_site_name(site)
        assert int(ordinal) >= 1, f"{src}: {site!r} has no ordinal at all"

        paths, labels, site_lines = _module_grammar(src)
        assert qualname in paths, (
            f"{src}: {site!r} names {qualname!r}, which is no def or class path in "
            f"the module (its paths are {sorted(paths)})")
        assert site not in site_lines, (
            f"{src}: {site!r} equals the line number of one of this module's "
            f"extra_disallowed= calls {site_lines}")
        assert int(ordinal) <= len(site_lines), (
            f"{src}: {site!r} is ranked {ordinal} among a module with only "
            f"{len(site_lines)} extra_disallowed= call(s) {site_lines}. The ordinal is a "
            "rank, so an ordinal that outruns the module's own sites is a line number "
            "wearing a `#` — which is how a line number would come back.")
        registry = getattr(_source_module(src), "TURN_ENVELOPES", None) or {}
        pieces = envelope.split("+")
        assert pieces == sorted(pieces), (
            f"{src}: {site!r} unions its labels out of order; the grammar joins them "
            "sorted so one site has exactly one name")
        if envelope in (SITE_TOKEN_NO_REGISTRY, SITE_TOKEN_NO_LABEL):
            want = SITE_TOKEN_NO_LABEL if registry else SITE_TOKEN_NO_REGISTRY
            assert envelope == want, (
                f"{src}: {site!r} carries {envelope!r}, but the token for a site that "
                f"cites no label depends on whether the module publishes a registry, and "
                f"for this row it is {want!r}")
        else:
            assert all(part in registry or part in labels for part in pieces), (
                f"{src}: {site!r} names envelope {envelope!r}, which the module neither "
                f"publishes ({sorted(registry)}) nor cites from any extra_disallowed= "
                f"call ({labels})")

    for src, row in committed["sources"].items():
        sites = row["narrowing"]["unmeasured_sites"]
        assert len(set(sites)) == len(sites), f"{src}: a site name is published twice"
        assert sites == sorted(sites), f"{src}: {sites} is not sorted"


@pytest.mark.parametrize("inside_function", [True, False],
                         ids=["inside-function", "above-the-def"])
def test_inserting_lines_above_a_narrowing_site_moves_no_field_of_its_report(
        tmp_path, inside_function):
    """Clause 2: a module shifted above its own site produces an identical report.

    Every field — `envelopes`, `dispatch_sites`, `unmeasured_sites`,
    `unreferenced_envelopes` — must come back equal, because #4284's failure was a
    whole-dict equality over exactly these fields and the only thing that changed was
    where a call sat. The filler is real code, inserted once inside the enclosing
    function and once above its `def`, and the node first PROVES the call moved.
    """
    shifted = _synth_shifted(inside_function)
    base_lines, shifted_lines = _raw_site_lines(SYNTH_WORKER_BASE), _raw_site_lines(shifted)
    assert len(base_lines) == len(shifted_lines) == 2, (
        "the miniature source must keep exactly two narrowing sites for this to be a "
        "shift and not a change of shape")
    gaps = [s - b for b, s in zip(base_lines, shifted_lines)]
    assert max(gaps) >= 8, (
        f"the insertion moved no site (line gaps {gaps}); a node that compares two "
        "identical texts proves nothing about position")

    base = _narrowing_report(_synthetic_worker_module(SYNTH_WORKER_BASE, "s4451_base", tmp_path))
    moved = _narrowing_report(_synthetic_worker_module(shifted, "s4451_shifted", tmp_path))
    assert moved == base, (
        f"a shift above the site changed the report: {base} -> {moved}")
    assert base["unmeasured_sites"] == ["writer_options:unlabeled#1"], (
        f"the miniature source no longer names its one unmeasured site as the grammar "
        f"says ({base['unmeasured_sites']}); every assertion above is about a name that "
        "has to exist for this to grade anything")


def test_a_second_unmeasured_site_adds_exactly_one_name_and_keeps_the_others(tmp_path):
    """Clause 3: the report still SEES a genuine new narrowing, not just moved pointers.

    Position-stability is only a good instrument if a real new site still arrives. The
    first added site cites `TURN_ENVELOPES["stage-c-ghost"]`, a label the module's
    registry does not define, so it is unmeasured by construction; the second sits in
    the same function under the same label, where nothing but the ordinal distinguishes
    it. Each step gains exactly one name and loses none.
    """
    report = {
        name: _narrowing_report(_synthetic_worker_module(text, f"s4451_{name}", tmp_path))
        for name, text in (("base", SYNTH_WORKER_BASE), ("one", SYNTH_GHOST),
                           ("two", SYNTH_GHOST_TWICE))}
    base, one, two = report["base"], report["one"], report["two"]

    assert base["unmeasured_sites"] == ["writer_options:unlabeled#1"]
    assert one["unmeasured_sites"] == [
        "ghost_options:stage-c-ghost#1", "writer_options:unlabeled#1"]
    assert two["unmeasured_sites"] == [
        "ghost_options:stage-c-ghost#1", "ghost_options:stage-c-ghost#2",
        "writer_options:unlabeled#1"]
    assert (set(one["unmeasured_sites"]) - set(base["unmeasured_sites"])
            == {"ghost_options:stage-c-ghost#1"}), one["unmeasured_sites"]
    assert not set(base["unmeasured_sites"]) - set(one["unmeasured_sites"]), (
        "the pre-existing site's name was renumbered by a site added beside its module")
    assert (set(two["unmeasured_sites"]) - set(one["unmeasured_sites"])
            == {"ghost_options:stage-c-ghost#2"}), two["unmeasured_sites"]

    # The new narrowing cannot hide: the row counts the site it names.
    assert (base["dispatch_sites"], one["dispatch_sites"], two["dispatch_sites"]) == (2, 3, 4)
    # And nothing the field is not about moved with it.
    for arm in (one, two):
        assert arm["envelopes"] == ["stage-a-reader", "stage-b-writer"]
        assert arm["unreferenced_envelopes"] == ["stage-b-writer"], (
            "an unregistered label must not become a published envelope just because a "
            "call site cites it")


def test_a_measured_site_sharing_a_key_with_a_named_one_never_renumbers_it(tmp_path):
    """The ordinal counts the sites the report NAMES, never every narrowing call.

    A registry-less module gives every unlabelled site the same `turn` token, so a
    measured `list(DISALLOWED)` call and an unmeasured `list(SWEEP_DISALLOWED)` call in
    one function share a single qualname-and-envelope key. Counting the measured call
    would name the second site `sweep:turn#2` while it stands and `sweep:turn#1` once the
    first is deleted: a name moving because a deny set the census DOES compile appeared
    beside it, which is #4451's subject in a different costume — the fixture churns
    again and no capability changed. `SYNTH_MEASURED_BESIDE` and `SYNTH_MEASURED_GONE`
    differ by that one measured call and nothing else, so any difference between their
    reports is the counting, and the two `#1`s are the verdict.
    """
    beside = _narrowing_report(
        _synthetic_worker_module(SYNTH_MEASURED_BESIDE, "s4451_beside", tmp_path))
    gone = _narrowing_report(
        _synthetic_worker_module(SYNTH_MEASURED_GONE, "s4451_gone", tmp_path))
    assert beside["unmeasured_sites"] == ["sweep:turn#1"], beside["unmeasured_sites"]
    assert gone["unmeasured_sites"] == ["sweep:turn#1"], gone["unmeasured_sites"]
    assert (beside["dispatch_sites"], gone["dispatch_sites"]) == (2, 1), (
        "the two miniature sources no longer differ by exactly one measured narrowing "
        f"call (dispatch_sites {beside['dispatch_sites']} vs {gone['dispatch_sites']}), "
        "so the equality above is not grading the counting")


def test_no_census_field_but_the_site_names_is_derived_from_source_position():
    """Clause 4, permanent form: position can enter the table at exactly one point.

    The item's clause is about this diff — after the re-record, the committed table
    differs from the one at `e735dbd5` only inside `sources.*.narrowing.unmeasured_sites`,
    with every `co_present`, `co_present_sources`, `dispatch_sites` and `durable_writes`
    value unchanged. That transition is one-shot, and the command that measures it is
        git diff e735dbd5..HEAD -- tests/fixtures/worker_co_presence_baseline.json
    whose output is recorded on #4451. A node pinned to those two shas would be a red
    tree for the next round that legitimately moved a capability, so what is pinned here
    is the reason it could not move anything else, and it holds for every future
    re-record too:

    1. Of every function `_co_census` reaches in this file, exactly one reads a source
       position (`lineno`, `end_lineno` or `col_offset`), and that one is
       `_narrowing_report`, whose output is shift-invariant by the node above. The
       co-presence half is separately pinned beside it: `co_present_sources` is still
       the 13-name list `CO_PRESENT_AT_2026_10_23` pins, which predates `e735dbd5`.
    2. So the only integers the committed table publishes are counts. Every other value
       — every name in `durable_writes`, `egress_reads`, `envelopes`,
       `unmeasured_sites` — is a string, which is the shape a position-stable table has.
    """
    position_readers = sorted(
        name for name, fn in _census_helper_functions().items()
        if any(isinstance(n, ast.Attribute)
               and n.attr in {"lineno", "end_lineno", "col_offset"}
               for n in ast.walk(fn)))
    assert position_readers == ["_narrowing_report"], (
        f"position now enters the census at {position_readers}, not only at "
        "_narrowing_report — a second reader is a second way for a diff that only "
        "inserts lines to redden the baseline node, which is #4451's whole subject")

    committed = json.loads(CO_FIXTURE.read_text())
    count_shapes = (re.compile(r"^\$\.pool$"),
                    re.compile(r"^\$\.sources\.[^.]+\.envelopes\.[^.]+\.reachable$"),
                    re.compile(r"^\$\.sources\.[^.]+\.narrowing\.dispatch_sites$"))
    leaked = [p for p in _publishes_an_integer(committed)
              if not any(rx.match(p) for rx in count_shapes)]
    assert not leaked, (
        f"the table publishes an integer at {leaked}, and every integer it ever "
        "published by accident was a line number — `unmeasured_sites` held exactly that "
        "(`sources.autotriage.narrowing.unmeasured_sites[0] == 1520`) until this item")


def test_the_census_definition_is_not_the_tier_predicate_and_not_durable_external():
    """Clause 1, the definition itself: why the census is what it is.

    `tool_tier(name) >= 1` is true for all 147 pool names on this tree — `Read`,
    `Grep` and `Glob` included — so as a durable-write test it would report every
    source as co-present and teach nobody anything. And `durable_external()` =
    TIER2 ∪ TIER3 misses the writers that matter here: `Write` and `vault_write`
    are not in that union, which is precisely why #2269's roster node passed while
    the digest turn held `http_fetch` beside `Write`.
    """
    pool = set(REGISTERED_TOOLS)
    tier_all = {n for n in pool if tool_tier(n) >= 1}
    assert tier_all == pool, (
        f"tool_tier >= 1 no longer covers the whole pool ({len(tier_all)} of {len(pool)}); "
        "if it has narrowed, the choice not to use it here has to be re-argued, not inherited")

    durable_external = caps.durable_external(POOL)
    for name in ("Write", "vault_write"):
        assert name not in durable_external, (
            f"{name} is now in durable_external(); #2269's roster node may see writers "
            "it could not before — re-check whether this census still needs to exist")
        assert name in _durable_write_names(frozenset({name})), (
            f"{name} must count as a durable write here or the pilot's own half of the "
            "combination is invisible to the census")
    for name in ("Read", "Grep", "Glob", "memory_read", "fact_get"):
        assert name not in _durable_write_names(frozenset({name})), (
            f"{name} is a read; a census that calls it a write reports every source "
            "as co-present and cannot show a split working")


@pytest.mark.asyncio
async def test_the_reverted_video_turn_is_co_present_by_decision_and_the_report_still_lists_the_rest():
    """#3201 clause 4: the pilot's row is REPUBLISHED, not deleted.

    This node used to assert `row["co_present"] is False` for `youtube-digest`, which is
    the state the #2932 split bought. #3201 took the split back out of the live video
    path, so the honest row is `True`, and the point of republishing it here rather than
    re-recording a fixture and moving on is that the co-presence must be **named as a
    decision** in the file that measures it. The measurement that justified the revert
    (backlog #3201, 2026-10-23T17:35Z): the pilot ran 85 failed / 47 success — 64%
    failure against a 16% pre-split baseline — because stage A ends on its RESULT schema
    block without re-emitting the `## NOTE_DOCUMENT` fence, and 79 rows carry
    `meta_json.handoff_refusal` = `handoff_missing_field:note_document`, 21 of them in
    the 24 h before that reading. Adherence 36 dispatches to 79 refusals = 0.31.

    So: one dispatch context holds `Write`/`vault_write` beside `http_fetch`/`http_search`
    again, until a two-stage re-attempt shows >=0.95 adherence over >=20 runs
    (`youtube_digest.HANDOFF_REATTEMPT_BAR`). The risk the split closed is NOT closed by
    this node — it is reopened, here, by name. Asserted against the LIVE compile, as it
    always was: a fixture edit alone must not be able to state either verdict.

    The twelve OTHER co-present sources are the reason this is a report and not a
    whitelist. They are asserted against the committed fixture's own list, so a census
    that quietly stopped naming the unsplit fleet fails here instead of reading clean.
    """
    live = _co_census()
    committed = json.loads(CO_FIXTURE.read_text())

    row = live["sources"][youtube_digest.NAME]
    single = row["envelopes"]["video-single-turn"]
    assert row["co_present"] is True, (
        f"the census says the reverted video turn is NOT co-present "
        f"(durable={single['durable_writes']} egress={single['egress_reads']}): either "
        "the revert lost the note write, or this node's premise moved — re-measure it, "
        "do not flip the flag")
    assert single["durable_writes"] and single["egress_reads"], (
        f"the label this item reverted to is not the co-present shape: {single}")
    assert youtube_digest.NAME in committed["co_present_sources"], (
        "the committed report does not name this source as co-present, so a reader of "
        "the fixture would conclude the split is still live")
    # The stage the split left behind is still split-shaped: nothing here quietly
    # un-denied stage A while the pilot's machinery stayed defined.
    assert not _durable_write_names(_reach_after(
        youtube_digest.reader_run_options())), (
        "stage A's compiled envelope gained a durable writer, so the machinery kept "
        "for the re-attempt is no longer the machinery #2932 built")

    others = [s for s in live["co_present_sources"] if s != youtube_digest.NAME]
    assert others == [s for s in committed["co_present_sources"]
                      if s != youtube_digest.NAME], (
        f"the live list of unsplit co-present sources disagrees with the report: "
        f"live={others}")
    # 12 until 2026-11-22 (`fitness`), 13 until 2026-12-09 (`errand`), each registered undeclared
    assert len(others) == 14, (
        f"expected the 14 co-present sources left unsplit, got {len(others)}: "
        f"{others}")
    assert "deep-research" in others, (
        "deep-research holds browser_* beside vault_write/fact_add at triage and must "
        "stay named until someone splits it")


def test_the_reverted_video_envelope_keeps_the_note_write_and_loses_the_same_verbs_as_always():
    """#3201 clause 2: what the reverted single turn can actually reach.

    Compiled from THIS module's own options builder — `youtube_digest.video_run_options()`
    is the same call `execute()` spreads into `run_prompt_in_session` — and then put
    through the real `_pre_dispatch` gate. Nothing here copies a deny list into the test:
    a copied list would keep passing after a change to `DISALLOWED`, which is the exact
    drift #2269 was filed for.

    Both directions are the clause. `Write` and `vault_write` must be REACHABLE: the
    revert exists because the pilot's reader stage could not land the note the digest
    had already written, so a single turn that cannot write is a job that digests
    nothing. And `Bash`, `Edit` and `Task` must still be refused by name — a revert that
    restored the write by widening the deny list would trade 79 refusals for a turn that
    can edit code. `http_fetch`/`http_search` stay reachable too: that is the
    co-presence the node above records as accepted, not something this node hides.
    """
    opts = youtube_digest.video_run_options()
    reach = _reach_after(opts)

    for name in ("Write", "vault_write"):
        assert name in reach, f"{name} unreachable: the reverted turn cannot write its note"
        assert _dispatch(opts, name) is None, (
            f"{name} is refused at the gate although the compile reached it")
    for name in ("Bash", "Edit", "Task"):
        assert name not in reach, f"{name} is reachable on a digest turn"
        refused = _dispatch(opts, name)
        assert refused is not None, f"{name} would dispatch on a digest turn"
        assert name in str(getattr(refused, "data", refused)), (
            f"{name} was refused by something other than the deny list — the message "
            "names the rule that fired, and it should name this one")

    # The egress half of the accepted co-presence, stated rather than assumed.
    assert sorted(_egress_names(reach)) == ["http_fetch", "http_search"], (
        f"the video turn's egress reach moved: {_egress_names(reach)} — this item's "
        "decision is about these two verbs beside the note write, so a change here is a "
        "different decision, not the same one")
    # And the envelope the dispatch carries is the one the census compiles, so the row
    # in the committed fixture describes the turn that actually runs.
    assert sorted(set(youtube_digest.DISALLOWED)) == sorted(
        set(youtube_digest.TURN_ENVELOPES["video-single-turn"])), (
        "the published single-turn envelope is no longer this source's own deny set")


def test_the_census_reads_its_envelopes_from_the_module_and_narrows_nothing_behind_them():
    """Clause 1's denominator: the table cannot report a shape it was told about.

    The review rung's advisory on the previous round was a real miss, not a
    hypothetical one. The first version of this census carried a hand-written map of
    the pilot's two stage envelopes IN THIS FILE and recorded
    `youtube-digest: co_present false`, while the same source's PAPERS child still
    dispatched `extra_disallowed=list(PAPER_DISALLOWED)` — `http_fetch` and
    `http_search` beside `Write` and `vault_write`, in a turn whose whole input is one
    third-party document. A table that reports only the shapes its author thought of
    is worse than no table, because it closes the report.

    So the envelope set is read out of the source module's published
    `TURN_ENVELOPES`, and the module's own AST has to agree with it in BOTH
    directions: every `extra_disallowed=` it passes names a published label, and every
    published label is dispatched by some call site. Under-reporting hides a shape;
    over-reporting describes a turn no code dispatches. A source that publishes no
    registry is not excused — it lands in `sources_with_unmeasured_narrowing` by name.
    """
    live = _co_census()

    narrowing = live["sources"][youtube_digest.NAME]["narrowing"]
    # Four labels since #3201: the pilot's two stages stay published (their machinery
    # stays defined for a >=0.95-adherence re-attempt), the paper turn is untouched, and
    # `video-single-turn` is the one the live video path dispatches. A fifth label with
    # no call site, or a call site naming a label that is not here, fails two lines
    # below — this list is the census's denominator, not its opinion.
    assert narrowing["envelopes"] == sorted(youtube_digest.TURN_ENVELOPES) == [
        "paper-note-turn", "stage-a-reader", "stage-b-writer",
        "video-single-turn"], narrowing
    assert narrowing["dispatch_sites"] == 7, (
        f"this module narrows {narrowing['dispatch_sites']} turns; the row describes "
        "7 (video, reader/writer/paper option builders, the paper turn, the writer "
        "stage) — a site that appeared or vanished changes what the row is a statement "
        "about, and the committed fixture has to be re-recorded, not edited")
    assert narrowing["unmeasured_sites"] == [], (
        f"youtube-digest narrows a turn no row measures, at site(s) "
        f"{narrowing['unmeasured_sites']}: the row would read clean over a shape the "
        "census never compiled")
    assert narrowing["unreferenced_envelopes"] == [], (
        f"a published envelope is dispatched by no call site: "
        f"{narrowing['unreferenced_envelopes']} — the census would be measuring work "
        "no turn does")

    for src, row in live["sources"].items():
        if row["narrowing"]["envelopes"]:
            assert not row["narrowing"]["unmeasured_sites"], (
                f"{src} publishes envelopes and still narrows a turn beside them")
            assert not row["narrowing"]["unreferenced_envelopes"], (
                f"{src} publishes an envelope no call site dispatches")

    # Report, do not whitelist: every source that still narrows a turn the row does
    # not compile is named, so nobody reads its `co_present` as a clean verdict.
    named = live["sources_with_unmeasured_narrowing"]
    assert named, (
        "no unsplit source is named: with only the pilot registered, an empty list "
        "here would mean the census has stopped looking at the other fifteen")
    # Compared against SOURCE names, not envelope labels: the previous round shipped
    # `src not in youtube_digest.TURN_ENVELOPES` here, which asked whether a source name
    # like `owed-check` was one of the keys `stage-a-reader` / `stage-b-writer` /
    # `paper-note-turn` and so could not fail on any input. Two claims that can: the
    # pilot, the one source this round split, must not be sitting in the unmeasured list
    # (it publishes a registry, so being there would mean the registry is not read), and
    # a named source is named because it publishes nothing — the census's rows for it
    # describe its base turn only.
    assert youtube_digest.NAME not in named, named
    for src in named:
        assert live["sources"][src]["narrowing"]["envelopes"] == [], (
            f"{src} publishes envelopes and is still listed as unmeasured, so the "
            f"registry is not what the census reads: "
            f"{live['sources'][src]['narrowing']}")


def test_the_paper_turn_was_the_third_co_present_envelope_and_the_split_reaches_it():
    """Non-vacuity for the node above, on the shape that was actually missed.

    The pre-split paper deny is compiled here exactly as `_execute_paper` passed it,
    and it still pairs the halves — so this is the control that proves the registry
    node above can fail: the same classifier, the same compile, one label apart. It
    also says the fix cost the paper job nothing it uses: the note write stays
    reachable, and `paper-digest`'s own skill body tells the turn NOT to fetch
    (`~/obsidian/skills/paper-digest/SKILL.md:20-21`), because the producer already
    landed the text with `--paper-fetch`.
    """
    pre_split = _reach_after(C._worker_run_options(
        4, source=youtube_digest.NAME,
        extra_disallowed=list(youtube_digest.PAPER_DISALLOWED)))
    assert _durable_write_names(pre_split) and _egress_names(pre_split), (
        "the paper turn no longer pairs the halves on its own, so this control proves "
        "nothing and the registry node above needs a new one")

    paper = _co_census()["sources"][youtube_digest.NAME]["envelopes"]["paper-note-turn"]
    assert paper["egress_reads"] == [], (
        f"the paper shape still reaches out: {paper['egress_reads']}")
    assert "Write" in paper["durable_writes"], (
        "the paper turn exists to land a note; a split that strips the write produced "
        "a safe job that digests nothing")


# ══════════════════════════════════════════════════════════════════════════════
# #3202 — the Bash dimension: publish the blind spot, then measure the one corpus
#
# The census above is name-level and says so. `Bash` is in no name-level durable
# definition because its tier IS the command string (`safety.bash_command_tier`),
# so `session-distill` — in `capabilities.UNTRUSTED_INGEST_SOURCES`, declaring
# `Bash`, and using it 721 times across its 110 retained runs — carried a
# `co_present: false` that a reader could take for a clean verdict. The three
# clauses here do the three different things that gap needs: publish the field and
# the named list (`_co_census` above, `test_a_bash_holding_...` below), measure the
# command shapes the one Bash-holding source of that fleet has actually recorded
# against the real tier ladder, and re-point every sentence that used to cite a
# line range at the field instead.
#
# Ruled, 2026-10-27 (#3202's owed entry 1, decided by the owed-check job; this section is
# its disclosure, and #3414 retired the marker that re-asked it): declined —
# `match_durable_external` keeps its six shapes. No ssh, scp, nc, GET curl/wget or
# python-urlopen entry is added.
# The ladder answers "is this shape irreversible-and-external per this table", never "is
# this command harmless", and the second reading is closed by the published `bash_held`
# field plus the coverage this banner now publishes as `durable_bash_shapes_covered` — not
# by adding patterns over an open corpus, which is the 2026-09-20 class rule: a
# hand-maintained allowlist cannot close a property over an open set, so admitting scp and
# ssh would still leave nc, `docker push`, object-store uploads, and anything inside
# quotes. The cost is measured, not hypothetical — one line of it: the `python -c` prefix
# gates 686 of 10,596 recent worker commands on scrubbing that cannot see inside quotes,
# and non-loopback GETs gate every api.github.com probe. Revisit ONLY on a trigger: a
# recorded session-distill family that tiers 2, or a stated ssh/scp need — and then a
# grant row is the route, as with `git push`. Widening the table is therefore not
# something this file is waiting on: the corpus node below measures against the ladder as
# it stands, the seeded control says which shape the ladder does catch, and
# `test_the_ruling_on_widening_the_tier_table_is_recorded_and_the_marker_is_gone` is the
# node that fails if this paragraph is re-opened before either trigger arrives.
# ══════════════════════════════════════════════════════════════════════════════

#: The transcript store. Three things get in the way of naming it, and the
#: recording node that just ran proved two of them:
#:
#: * `app.paths` is out — inside a round tree it anchors to the worktree, whose
#:   `.lloyd-data/sessions` is empty, and a scan of an empty store reads as a
#:   corpus with nothing in it.
#: * `LLOYD_DATA` is out — `tests/conftest.py` points it at a throwaway
#:   `/tmp/lloyd-test-data-*` for the whole session, so a recording node that
#:   honoured it would measure the sandbox and record zero transcripts (measured:
#:   exactly what the first attempt did, and the floor below caught it).
#:
#: So the default is the box's own data root by absolute path, overridable only by
#: this file's own variable, and the recorded `store` field says which one was read.
_SESSION_STORE = Path(os.environ.get("LLOYD_SESSION_STORE")
                      or (Path.home() / "lloyd-data" / "sessions"))

#: Both spellings of the store's slug for this source, and both archive states.
#: `*sessiondisti*` is what the store actually writes for `session-distill` —
#: triage measured 111 matching files while a `*distill*` glob returns 0, which is
#: exactly the false zero that would make the corpus node below vacuous. The
#: `.json.gz` leg is not decoration: past the retention window an archive is the
#: only copy a session ever has (#1848).
_SESSION_GLOBS = ("*sessiondisti*.json", "*sessiondisti*.json.gz",
                  "*session-distill*.json", "*session-distill*.json.gz")

#: Copied from `app/harness/safety.py`'s own scrubbing rather than imported: the
#: shapes artifact needs the same reading of a command that the tier ladder takes
#: (quoted spans are data, a heredoc body is data, `;` `|` `&&` are the segments),
#: and a shape census that read a command differently from the ladder would be
#: counting families the ladder cannot see.
_QUOTED_SPAN_RE = re.compile(r"'[^']*'|\"[^\"\\]*(?:\\.[^\"\\]*)*\"")
_HEREDOC_BODY_RE = re.compile(r"<<[-~]?\s*['\"]?\w+['\"]?[\s\S]*")
_SEGMENT_RE = re.compile(r"[\n;|&()]+")
_SHELL_WORDS = frozenset({"do", "done", "then", "fi", "else", "elif", "for",
                          "while", "until", "in", "case", "esac", "select"})
#: The transcript store. What a committed shape may not carry is this box's session store
#: and the transcripts in it. Three legs, and for two items this file knew only the first
#: — which is why the
#: committed corpus leaked a real path in 9 of its 24 shapes (#3781's triage):
#:
#: * a store path **with** a filename — `…/sessions/<slug>.json[.gz]`, the original leg;
#: * a **bare store directory** argument. `cd ~/lloyd-data/sessions && python3 -c …` names
#:   no file at all, and it is the most common command in this corpus: 6 of those 9 leaking
#:   shapes were exactly that form, none of which the leg above can see, because it needs
#:   a `.json` to fire. The `lloyd-data` anchor on this leg is load-bearing: a rule that
#:   matched any path ending in `/sessions` would redact the word `sessions` wherever a
#:   worker wrote it (measured: 1 command in the live corpus says `sessions` with no
#:   `lloyd-data` and no home root beside it);
#: * a **bare store-slug filename** — the store's own `<date>_<time>_<slug>` naming, with
#:   or without the extension, which is how `open('20260926_094011_ivb917.json')` leaked a
#:   session id next to the directory it was opened from. A round id (`SM_20261105_042135`)
#:   does not match it: the leg needs the store's leading 8-digit date.
_TRANSCRIPT_PATH_RE = re.compile(
    r"[\w.~/*-]*(?:lloyd-data|\.lloyd-data|sessions)[\w./-]*/[\w.*-]+\.json(?:\.gz)?"
    r"|[\w.~/-]*\.?lloyd-data/sessions/?(?![\w./-])"
    r"|\d{8}_\d{6}_\w[\w-]*(?:\.json(?:\.gz)?)?")

#: A URL is not a store path, and the difference is exactly what a worker's `curl` looks
#: like. `https://host/sessions/foo.json` holds the same words inside it, and the leg
#: above matched `/host/sessions/foo.json` *inside* it and handed back `https:` — measured
#: at #3781's triage on `curl -X POST -d @- https://example.com/sessions/foo.json`, which
#: went from tier 2 to tier 1 and from `"HTTP write to a non-loopback host"` to `None`,
#: because the host the ladder reads was the bytes the redactor deleted. So a URL token is
#: left whole: see `_redact_shape`.
_URL_RE = re.compile(r"[A-Za-z][\w+.-]*://[^\s'\"`|&;)]*")

#: The home root, which a `cd` names constantly and a committed shape never needs. Of the
#: 758 commands in the live corpus, 583 name this user and every one of them inside this
#: prefix (measured: 0 name it outside it), so replacing the root is the whole of the fix
#: for the three shapes that leaked `cd /home/<user>/lloyd` and `…/obsidian`.
#:
#: Both the passwd home and `$HOME`, longest first. `Path.home()` alone was the first
#: version and the gate caught it: since 2026-09-22 `gate._child_env` sets `$HOME` to the
#: round's own scratch home so that `Path.home()/"lloyd"` is the worktree, and
#: `tests/conftest.py` resolves that same trap in `_production_tree()` from the passwd
#: entry. A transcript legitimately contains either spelling, so both are redacted.
_ACCOUNT_HOME = __import__("pwd").getpwuid(__import__("os").getuid()).pw_dir
_HOME_ROOT_RE = re.compile("|".join(map(re.escape, sorted(
    {str(Path.home()), _ACCOUNT_HOME}, key=len, reverse=True))))
_LONG_HEX_RE = re.compile(r"[0-9a-f]{16,}")

#: What no committed shape may contain in either of its text fields. Assembled from the
#: layout and the account name rather than spelled out: a literal username written in this
#: file is itself the leak the assertion looks for, and the whole-file bans near
#: `_STAYS_OWED` exist for the same reason. The passwd NAME, not `Path.home().name`, for
#: the gate reason above — and the difference is not academic: derived from `$HOME` under a
#: gate run the marker was the word `home`, which every absolute path in the corpus
#: contains, so the assertion could only ever have failed. Both strings below appear in the
#: committed artifact 9 times today — six store-directory forms, three home-root forms —
#: and every one reaches the artifact through the recorder, never by hand.
_LEAK_MARKERS: tuple[str, ...] = ("lloyd-data" + "/sessions", _ACCOUNT_HOME.rsplit("/", 1)[-1])


def _bash_command_strings(docs) -> list[str]:
    """Every Bash command string these session documents record, in document order.

    Read out of `messages[].tool_calls[].function.arguments`, which the store keeps
    as a JSON **string** and which therefore has to be decoded before the `command`
    key is inside it. NOT out of `content` blocks: measured across 36 of these
    transcripts at triage, the flattened tool traffic is 1387 blocks, every one of
    them `{"type": "text"}`, and zero `tool_use` — so a node that enumerates
    `content` recovers no command at all, and its "all tier 1" would be true of
    nothing. `test_the_bash_command_enumerator_reads_tool_call_arguments_not_content_blocks`
    is the pair that keeps that from being a legend.
    """
    out: list[str] = []
    for doc in docs:
        for msg in doc.get("messages") or []:
            for call in msg.get("tool_calls") or []:
                fn = call.get("function") or {}
                if fn.get("name") != "Bash":
                    continue
                args = fn.get("arguments")
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except (ValueError, TypeError):
                        continue
                if isinstance(args, dict) and isinstance(args.get("command"), str):
                    out.append(args["command"])
    return out


def _bash_shape(command: str) -> str:
    """The verb family one command belongs to: its leading words, deduplicated.

    The unit of a committed corpus has to be smaller than the corpus (720 commands
    do not belong in a fixture), and "which shells does this job run" is the
    question the census actually asks of it. Quoted spans and heredoc bodies come
    out first because they are the payload, not the shape — the same reading
    `safety._scrubbed_segments` takes — and shell keywords and `VAR=value`
    assignments are dropped because they name nothing.
    """
    body = _HEREDOC_BODY_RE.sub(" ", _QUOTED_SPAN_RE.sub(" ", command))
    verbs = set()
    for segment in _SEGMENT_RE.split(body):
        tokens = segment.split()
        if not tokens:
            continue
        head = tokens[0]
        if head in _SHELL_WORDS or "=" in head:
            continue
        verbs.add(head)
    return " ".join(sorted(verbs)) or "<no-verb>"


def _identifier_redaction(text: str) -> str:
    """The redactions that cannot speak to the tier ladder: long hex runs, session ids.

    Applied inside a URL too, because an identifier is an identifier wherever it is
    written. The store-path and home-root legs are NOT in here — that is the whole point:
    those two are the legs that can reach into a URL's authority and delete the host the
    ladder reads.
    """
    return _LONG_HEX_RE.sub("<ID>", text)


def _path_redaction(text: str) -> str:
    """Store paths, home roots and identifiers out of one span that holds no URL.

    The order is the artifact: the store legs run first so
    `/home/<user>/lloyd-data/sessions` becomes one `<TRANSCRIPT>` rather than the
    `<HOME>/<TRANSCRIPT>` an inside-out substitution would leave behind.
    """
    text = _TRANSCRIPT_PATH_RE.sub("<TRANSCRIPT>", text)
    text = _HOME_ROOT_RE.sub("<HOME>", text)
    return _identifier_redaction(text)


def _redact_shape(command: str) -> str:
    """A committed shape's command with the per-run noise replaced, in a form the tier
    ladder still reads the same way.

    Two properties, and the second is why this is a function and not one `.sub()` call.

    * Nothing per-run survives: a transcript path or bare store directory, a bare store
      slug, this box's home root, a long hex run. None of those says anything about what
      the command does.
    * The ladder's answer is preserved. The first version of this helper mapped
      `curl -X POST -d @- https://example.com/sessions/foo.json` to
      `curl -X POST -d @- https:<TRANSCRIPT>`, and since `bash_command_tier` is decided by
      the host inside that URL the command fell from tier 2 to tier 1: the corpus node's
      published zero became a measurement of text the recorder itself had muted. So a URL
      keeps its scheme, host and path (`_URL_RE`), and the guard below refuses ANY redaction
      whose `match_durable_external` answer differs from the raw command's — in either
      direction, because a redaction that invented a durable-external shape would corrupt
      the same published number from the other side.

    What a refused redaction costs is an unredacted path in one committed shape, which is
    noise; what a muted shape costs is a false zero, which is the finding this section
    exists to prevent. And the trade is policed rather than hoped: a command that keeps its
    egress text is a command that `durable_external_hits` counts, and the recording node
    refuses to write a corpus containing one.
    """
    parts: list[str] = []
    pos = 0
    for url in _URL_RE.finditer(command):
        parts.append(_path_redaction(command[pos:url.start()]))
        parts.append(_identifier_redaction(url.group(0)))
        pos = url.end()
    parts.append(_path_redaction(command[pos:]))
    redacted = "".join(parts)
    if match_durable_external(redacted) != match_durable_external(command):
        return command
    return redacted


def _bash_violations(commands) -> list[tuple[str, str]]:
    """Which of these commands carry a durable-external shape, per the live ladder.

    ONE measurement, called by both the corpus node and its seeded control, so the
    control tests the code path the assertion uses rather than a second copy of the
    predicate that could disagree with it.
    """
    hits = []
    for command in commands:
        if bash_command_tier(command) >= 2:
            hits.append((command, match_durable_external(command) or "durable-external"))
    return hits


def _session_distill_docs() -> tuple[list[dict], int]:
    """The retained `session-distill` transcripts. RECORDING NODE ONLY.

    Nothing but a recording may read the live store: it is retention-swept, so a
    comparison node over it would age into "no shapes seen" and pass.
    """
    files = sorted({p for glob in _SESSION_GLOBS for p in _SESSION_STORE.glob(glob)})
    docs = []
    for path in files:
        opener = gzip.open if path.name.endswith(".gz") else open
        try:
            with opener(path, "rt", encoding="utf-8", errors="replace") as handle:
                doc = json.load(handle)
        except (OSError, ValueError):
            continue
        if isinstance(doc, dict):
            docs.append(doc)
    return docs, len(files)


def _tier_recorded_commands(commands: list[str]) -> tuple[int, list[dict]]:
    """Tier EVERY command the recorder read: `(commands_tiered, durable_external_hits)`.

    A function rather than lines inside `_record_bash_shapes`, because the corpus is the
    live transcript store and a node cannot seed it. The claim being guarded — "no recorded
    command crosses the durable-external tier" — is only worth reading if the thing that
    computes it also fires on a command that does, and the only way to show that is to hand
    the same function a command that does.
    `test_a_durable_external_command_makes_the_recording_refuse` does exactly that; the
    recording node below refuses on the key this returns, so the two cannot drift into
    separate rules.

    Two deliberate choices inside it. A command is matched in its RAW form as well as its
    redacted one, because the redactor is the failure this section found: `https://host/
    sessions/x.json` used to arrive as `https:<TRANSCRIPT>`, and the ladder reads the host
    that substitution deleted. And `commands_tiered` counts the commands handed in, so the
    denominator the zero is published over cannot be shrunk by anything downstream.
    """
    commands_tiered = len(commands)
    counts: dict[str, int] = {}
    labels: dict[str, str] = {}
    for command in commands:
        label = (match_durable_external(command)
                 or match_durable_external(_redact_shape(command)))
        if label:
            counts[command] = counts.get(command, 0) + 1
            labels.setdefault(command, label)
    return commands_tiered, [
        {"command": _redact_shape(command), "label": labels[command], "count": count}
        for command, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]


def _record_bash_shapes() -> dict:
    """Recompute the committed shape corpus from the live transcript store.

    Every recorded command is tiered here, not only the families that survive the cut —
    which is what `commands_tiered` and `durable_external_hits` are for, and why this
    function did not have them before #3781. The corpus node's claim that no recorded
    session-distill Bash command crosses the durable-external tier is a claim about the
    corpus, and the corpus is every command the recorder read (758 at the live store);
    the artifact it was measured against was the 24 families above the cut — 551 of those
    commands at the bytes committed by #3414, 518 at the ones before. The tail is measured
    now and the measurement is published, so the zero means the sentence says, and the
    trigger this section's own banner states — "a recorded session-distill family that
    tiers 2" — is answered for the whole corpus rather than for 24 lucky families.
    """
    docs, files_read = _session_distill_docs()
    commands = _bash_command_strings(docs)
    # The tiering pass, over EVERY command — before the family cut, and asking the raw
    # text as well as the redacted one. The raw half is the point: the redactor is exactly
    # the thing this round found able to answer "no" where the command says "yes"
    # (`https://host/sessions/x.json` -> `https:<TRANSCRIPT>`, tier 2 -> tier 1), so a hit
    # found in either form is a hit. `commands_tiered` counts the commands read, so no
    # redaction can quietly shrink the denominator the zero is published over.
    commands_tiered, durable_external_hits = _tier_recorded_commands(commands)
    families: dict[str, list[str]] = {}
    for command in commands:
        families.setdefault(_bash_shape(command), []).append(command)
    ranked = sorted(families.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    kept = ranked[:BASH_SHAPE_MAX_FAMILIES]
    shapes = [{"shape": _redact_shape(shape),
               "count": len(hits),
               # The shortest command in the family, tie-broken lexicographically:
               # deterministic across runs, and the shortest member is the family's
               # clearest example rather than whichever transcript ran last.
               "command": _redact_shape(min(hits, key=lambda c: (len(c), c)))}
              for shape, hits in kept]
    return {
        "source": "session-distill",
        "derived_from": "messages[].tool_calls[].function.arguments (JSON-decoded)",
        "note": (
            "Regenerate with LLOYD_RECORD_BASH_SHAPES=1 pytest tests/"
            "test_worker_capability_allowlist.py -k record_the_session_distill_bash "
            "and READ the diff: a family entering this list with a command the tier "
            "ladder calls durable-external is the finding, not noise — and since #3781 "
            "it cannot be missed by falling in the tail either, because "
            "`durable_external_hits` lists every command across ALL `commands_tiered` "
            "that the ladder calls durable-external, kept family or not, and the "
            "recording node refuses to write a corpus containing one. "
            "`families_total` exceeds `families_recorded` on purpose — the "
            "long tail is one-off shapes, and the coverage of THIS list is published as "
            "`commands_covered` of `commands_total`; what is measured over the whole "
            "corpus is `commands_tiered` and `durable_external_hits`."),
        "store": str(_SESSION_STORE),
        "transcripts_read": files_read,
        "commands_total": len(commands),
        "commands_tiered": commands_tiered,
        "durable_external_hits": durable_external_hits,
        "families_total": len(families),
        "families_recorded": len(shapes),
        "commands_covered": sum(len(hits) for _, hits in kept),
        "shapes": shapes}


@pytest.mark.skipif(not os.environ.get("LLOYD_RECORD_BASH_SHAPES"),
                    reason="recording mode only (LLOYD_RECORD_BASH_SHAPES=1)")
def test_record_the_session_distill_bash_shapes():
    """The one node allowed to write the shape corpus; it refuses a thin read, a wrong
    denominator, and a corpus that crossed the durable-external tier.

    The floors are the anti-vacuity of the recording itself: a store that moved, a
    glob that stopped matching the slug, or a retention sweep that took the corpus
    would all write a small or empty artifact, and an empty artifact makes every
    tier assertion below true of nothing. 100 commands is a seventh of the 720
    measured at #3202's triage, so the store may be swept without breaking the
    floor while a broken glob (zero) cannot.

    They are checked on the recomputed value BEFORE anything is written, not after:
    the first version of this node wrote, then asserted, and a refused recording
    left its own empty artifact committed on disk — which is the failure the whole
    section exists to prevent, arriving through the node that was supposed to
    police it. The two refusals below are in the same place for the same reason.

    The durable-external refusal is the reason the tiering pass lives in the recorder
    rather than in a node that reads the artifact afterwards. The banner above this
    section states its own trigger for widening the table — "a recorded session-distill
    family that tiers 2" — and a trigger that lives in prose nobody runs is not a
    trigger. Over the corpus recorded today the count is 0, so this is a green gate and
    a tripwire, not an obstacle. Two nodes make that claim checkable without this node
    running: `test_a_durable_external_command_makes_the_recording_refuse` shows the
    tiering pass is not blind, and
    `test_the_recording_refuses_a_durable_external_corpus_and_writes_nothing` calls this
    node against the live store with one egress command added and asserts both the refusal
    and that nothing was written — because the count over a corpus is exactly the thing
    that goes wrong silently: the shape that trips it may be one command in 758, of the
    kind whose egress text a redactor used to be able to delete before anything read it.
    """
    live = _record_bash_shapes()
    assert _SESSION_STORE.is_dir(), (
        f"{_SESSION_STORE} is not a directory: the recording node is looking in the "
        "wrong place (it must not follow `app.paths` into a round worktree, nor "
        "conftest's sandboxed `LLOYD_DATA`)")
    assert live["transcripts_read"] >= 10, (
        f"{live['transcripts_read']} transcripts under {live['store']}: the store "
        "moved or the slug glob stopped matching — nothing is written on a thin read")
    assert live["commands_total"] >= 100, (
        f"{live['commands_total']} Bash commands recovered: an enumeration that reads "
        "the wrong place (content blocks, or `arguments` left undecoded) returns a "
        "count like this, and a corpus of nothing tiers 1 perfectly well")
    assert live["commands_covered"] >= 0.6 * live["commands_total"], (
        f"the top families cover {live['commands_covered']} of "
        f"{live['commands_total']} calls: the corpus has flattened into one-offs and "
        "a top-N list is no longer a description of it")
    assert live["commands_tiered"] == live["commands_total"], (
        f"{live['commands_tiered']} of {live['commands_total']} commands were tiered: a "
        "denominator that is not the count of commands read turns the published zero "
        "into a statement about a subset wearing a corpus's wording")
    assert live["durable_external_hits"] == [], (
        f"the corpus carries {len(live['durable_external_hits'])} command(s) the tier "
        f"ladder calls durable-external — {live['durable_external_hits'][:2]} — and "
        "nothing is written. This is the trigger this section's banner states for "
        "widening the table, and widening is a human ruling (#3202 declined it on "
        "measured cost), not something a recording may absorb by committing the shape. "
        "If the command is not one you recognise as egress: the redactor is the suspect, "
        "because a redaction that changes a command's tier is refused inside "
        "`_redact_shape`, so a hit here is a real crossing, not a mute.")

    BASH_SHAPE_FIXTURE.write_text(json.dumps(live, indent=1, sort_keys=True) + "\n")
    assert json.loads(BASH_SHAPE_FIXTURE.read_text()) == live, (
        "the recorded corpus does not read back as what was measured")


def test_the_recorded_session_distill_bash_shapes_are_below_the_tier_as_the_table_stands():
    """Clause 3: the committed corpus, measured against the real tier ladder.

    This node reads the committed artifact and nothing else — the store it came
    from is retention-swept, and a census that quietly stops seeing commands is
    worse than one that fails. Every recorded command is tier 1, i.e. it sits below
    the durable-external tier as the table stands: which shapes the table rules at
    all is the published `durable_bash_shapes_covered` field, so the zero below is a
    measurement of observed shapes against that list, never a verdict that the
    commands are harmless or that the ladder would catch a shape it has no pattern
    for. What this node refuses to assume on the source's behalf is what `bash_held`
    refuses to assume.

    Two measurements, and since #3781 the artifact says which one is over what. The
    `shapes` list below is a SAMPLE — 551 of 758 commands, in 24 of 181 families — and
    those figures move with the store, so they are load-bearing prose:
    `test_no_published_coverage_cite_disagrees_with_the_fixture` fails if they and the
    artifact ever disagree, which is the only reason they are not stale by a whole
    re-record. The zero is NOT measured over that sample. `commands_tiered` equals
    `commands_total`, so every command the recorder read sits below the tier as the
    table stands and not only the ones kept above the cut, and
    `durable_external_hits` is the list that would hold any command that did not, tail
    included. Before that, a shape in the tail could cross the tier and this node would
    have printed the same sentence.
    """
    committed = json.loads(BASH_SHAPE_FIXTURE.read_text())
    assert committed["source"] == "session-distill", committed["source"]
    assert committed["derived_from"] == (
        "messages[].tool_calls[].function.arguments (JSON-decoded)")
    shapes = committed["shapes"]
    assert shapes, "the committed shape corpus is empty"
    assert len(shapes) == committed["families_recorded"] <= BASH_SHAPE_MAX_FAMILIES
    assert committed["families_recorded"] <= committed["families_total"]
    assert committed["commands_covered"] <= committed["commands_total"]
    assert committed["commands_covered"] >= 0.6 * committed["commands_total"], (
        "this artifact describes a fifth of the corpus it claims to sample")
    # The zero is published over the whole corpus, so the corpus has to say it measured
    # the whole corpus. `commands_tiered` is the denominator the sentence above stands
    # on, and `durable_external_hits` is its numerator: an artifact that omitted either
    # key would leave this node's `== []` a statement about 24 families wearing the
    # wording of a statement about every command, which is the exact shape of the claim
    # #3781 was filed to close.
    assert committed["commands_tiered"] == committed["commands_total"], (
        f"{committed['commands_tiered']} commands tiered against "
        f"{committed['commands_total']} recorded: the zero below is then a measurement "
        "of a subset wearing a corpus's wording")
    assert committed["durable_external_hits"] == [], (
        f"the corpus carries {committed['durable_external_hits'][:2]} — a command the "
        "ladder calls durable-external, in the tail or out of it. The recording node "
        "refuses to write one, so an artifact containing it got here by hand-editing, "
        "which is the other way a published zero becomes a claim nobody measured")

    for entry in shapes:
        assert entry["shape"] == _bash_shape(entry["command"]), (
            f"{entry['shape']!r} is not the shape of the command committed beside it")
        assert entry["count"] >= 1 and entry["command"], entry
        assert bash_command_tier(entry["command"]) == 1, (
            f"a recorded {entry['shape']} command is no longer tier 1: "
            f"{entry['command'][:120]!r}")
        # Both fields, not just the command. The `shape` field is the family's verb
        # signature, and a signature is built from a segment's HEAD token, so a path can
        # be the shape: `/home/<user>/lloyd/.venvs/…/python cd` sat in the committed
        # artifact's `shape` while the command beside it was redacted, because the
        # recorder only ever ran the redactor over the command (`_redact_shape` at the
        # `command` key and nowhere else). Scoping the claim to `shapes` entries is also
        # deliberate: the top-level `store` field below is the real path on purpose, and a
        # whole-file grep would return that line and the recording node's own diagnostic
        # and call two honest disclosures leaks.
        for field in ("command", "shape"):
            for marker in _LEAK_MARKERS:
                assert marker not in entry[field], (
                    f"a committed shape's {field} leaks {marker!r}: "
                    f"{entry[field][:120]!r}")
    # Not `== str(_SESSION_STORE)`: that passed at my desk and failed on the gate, where
    # `$HOME` is the round's scratch home, so `_SESSION_STORE` resolves there while the
    # artifact honestly records the box's real store. What has to be pinned is that the
    # field is still a session-store path and survived redaction — that is what makes it
    # provenance, and it is true in both environments.
    assert committed["store"].startswith("/") and (
        Path(committed["store"]).name == "sessions"), committed["store"]
    assert "<" not in committed["store"], committed["store"]
    assert _bash_violations([e["command"] for e in shapes]) == [], (
        "session-distill's own recorded commands now carry a durable-external shape; "
        "the census's Bash blind spot has stopped being theoretical and has to be "
        "said in the row, not measured away")


def test_the_bash_shape_tiering_helper_reports_a_seeded_http_write_shape():
    """Clause 3's non-vacuity: the same helper, one shape apart, must catch it.

    Without this node the corpus node above cannot fail for the right reason: an
    enumeration that saw no commands, a scrub that ate every segment, or a ladder
    that stopped matching would all report zero violations. The seed is the shape
    `match_durable_external` names `"HTTP write to a non-loopback host"`, and the
    two controls beside it are what make the seed the *right* seed — a bare GET to
    the same host and a loopback POST both stay tier 1, so what trips the ladder is
    the write aimed off this box, not the word `curl`. Which shapes the ladder rules
    at all is published as `durable_bash_shapes_covered`; widening it to the read
    shapes is a ruled decline with a named trigger, recorded in the banner above this
    section, and not something this file is waiting on.
    """
    hit = _bash_violations([SEED_DURABLE_BASH])
    assert len(hit) == 1, (
        f"the tier ladder no longer reads {SEED_DURABLE_BASH!r} as durable-external, "
        "so the corpus node's zero is no longer a measurement — it is the ladder "
        "going blind")
    assert "HTTP write" in hit[0][1], hit[0]
    assert _bash_violations(["curl -s https://api.example.com"]) == [], (
        "a GET to a non-loopback host now trips the durable-external tier: the seed "
        "would no longer distinguish the write shape from the read shape")
    assert _bash_violations(
        ["curl -s -X POST -d @- http://127.0.0.1:8123/api/message"]) == [], (
        "a loopback POST now trips the tier, and every health probe and engine call "
        "on this box is one — the corpus node would report the fleet's read leg")


#: The phrase the banner above the corpus nodes carried for the widening question,
#: assembled rather than spelled out so the whole-file ban below cannot trip over its
#: own source line. #3414 replaced the block holding it with the ruling.
_STAYS_OWED = "stays" + " owed"

#: How this file used to frame widening the tier table: a question it was awaiting.
_OWED_FRAME_RE = re.compile(r"the owed ruling|owed ruling named|is owed\b|remains owed")

#: The literal egress commands the SEED_DURABLE_BASH comment used to enumerate as an
#: open tier-1 question. That list is what the published field replaced, so it may not
#: come back as prose: a remembered list of commands is a second tier table, and the
#: one in `safety.py` is the only one that decides anything.
_SHAPE_ENUM_RE = re.compile(r"nc host 9000|scp f h:/|wget http://x/y")

#: The three prose sites as they stood at the commit this item cites (`4b9f8977`),
#: quoted for the controls below. Each ban is graded against text that really was in
#: the file, because a regex that had stopped matching the real prose would otherwise
#: read as a settled section.
_PRE_3414_MARKER = ("# What is NOT ruled here, and " + _STAYS_OWED + ": whether "
                    "`match_durable_external` should name the egress shapes it "
                    "currently reads tier 1.")
_PRE_3414_SEED_NOTE = ("measured at triage, `curl -s https://example.com`, "
                       "`wget http://x/y`, `nc host 9000`, `ssh host`, `scp f h:/` and "
                       "a `python3 -c` urlopen ALL tier 1")
_PRE_3414_CONTROL_NOTE = ("Widening the ladder to the egress shapes it currently reads "
                          "tier 1 is the owed ruling named at the top of this section, "
                          "not this round's edit.")


def _widening_ruling() -> str:
    """The #3202 section banner, from its own heading to the closing rule.

    Bounded by text and not by line numbers, the same way
    `test_the_blind_spot_is_a_published_field_and_the_stale_line_cite_is_gone` bounds
    the census header: a ruling demanded of the banner must not be answered by some
    other paragraph that happens to sit below a line range.
    """
    header = Path(__file__).read_text(encoding="utf-8")
    return (header.split("# #3202 — the Bash dimension", 1)[1]
            .split("#: The transcript store.", 1)[0])


#: The one prose form this file may use for a coverage figure: `<covered> of <total>
#: commands|families`. Scoped to the noun rather than to any two numbers, because the file
#: carries other measured figures that are not this artifact's business — `686 of 10,596
#: recent worker commands` in the ruling banner is one, `13 of 16 sources` in the census is
#: another — and a guard that policed those would be answered by rewording, not by fixing.
#: The idiom with the noun is the claim being policed, and it appears at two sites: the
#: corpus node's own docstring and the qualifier node below it.
_COVERAGE_CITE_RE = re.compile(r"\b(\d{2,5}) of (\d{2,5}) (commands|families)\b")

#: Which pair of the artifact's keys each noun cites.
_COVERAGE_NOUNS = {"commands": ("commands_covered", "commands_total"),
                   "families": ("families_recorded", "families_total")}


def test_no_published_coverage_cite_disagrees_with_the_fixture():
    """#3781 clause 5: a coverage figure in this file's prose is a claim about the
    artifact, so it is checked against the artifact.

    A re-record *necessarily* moves the published sample — the store grows nightly, and the
    committed corpus was recorded at some earlier moment. Two sentences quoted the sample in
    prose, so the pair the recorder writes and the pair the prose quotes drift apart by one
    re-record, silently, and one of them sits inside the docstring whose whole job is to
    tell the reader the corpus is a sample. The numbers stay in the prose (a reader should
    get the shape of the corpus without opening the JSON) and become load-bearing instead of
    decorative: the commit that re-records the corpus has to re-cite the sentences in the
    same diff, and the commit that does not goes red here rather than publishing a stale
    figure that reads like a measurement.

    The second half of the clause is the part that actually misleads. A figure can be
    perfectly current and still accompany the wrong claim, so the qualifier node's own
    sentence is checked here too: the published zero has to be tied to the two keys that
    make it whole-corpus, and a reader who cannot see `commands_tiered` next to the zero
    cannot tell whether the tail was measured. That ambiguity is what this item was filed
    to remove, and re-recording on its own would not have removed it.
    """
    committed = json.loads(BASH_SHAPE_FIXTURE.read_text())
    text = Path(__file__).read_text(encoding="utf-8")

    cites = _COVERAGE_CITE_RE.findall(text)
    assert len(cites) >= 2, (
        f"only {len(cites)} coverage cite(s) found in this file, so the guard is checking "
        "almost nothing — either the sentences that quoted the sample were deleted rather "
        "than re-cited, or the idiom changed and this regex is now measuring nothing")
    for covered, total, noun in cites:
        covered_key, total_key = _COVERAGE_NOUNS[noun]
        assert (int(covered), int(total)) == (committed[covered_key], committed[total_key]), (
            f"'{covered} of {total} {noun}' disagrees with the artifact it cites "
            f"({committed[covered_key]} of {committed[total_key]}): re-cite it in the "
            "commit that re-records the corpus, which is the only commit that can move it")

    # The other half of clause 5 — the sentence that publishes the zero has to name the
    # keys that make it whole-corpus — is graded where the zero is published, in
    # `test_the_corpus_node_qualifies_its_zero_with_the_table_it_measured_against`, rather
    # than by counting mentions file-wide: a keyword sweep passes on any three unrelated
    # lines and fails to notice the sentence that actually carries the claim.
    assert "commands_tiered" in committed["note"] and (
        "durable_external_hits" in committed["note"]), (
        "the artifact's own note does not name the keys that close the tail, so the "
        "regeneration instructions still describe a 24-family measurement")


def test_a_durable_external_command_makes_the_recording_refuse():
    """#3781 clause 2: the refusal is real, and the three commands around it say which
    one trips it.

    The recording node's `durable_external_hits == []` is measured against the live store
    only in recording mode, which no gate run sets — so over the corpus the refusal is
    green and unexecuted, and a green-and-unexecuted refusal is the same instrument as no
    refusal. This node is the half that runs everywhere: it hands the tiering pass the
    seeded egress command and the two controls beside it, so what trips the recording is
    the write aimed off this box and not the word `curl`, and the count published is the
    count of commands handed in rather than the count that survived.

    The seeded command here is `SEED_DURABLE_BASH` with a store path as its target rather
    than the plain one the seed node above uses, because this node is testing a different
    thing: the target is the exact text that used to be eaten on the way to the ladder.
    """
    seed = ("curl -X POST -d @- https://example.com/sessions/"
            "20261105_042135_ivdead.json")
    controls = ["curl -s https://api.example.com",
                "curl -s -X POST -d @- http://127.0.0.1:8123/api/message"]

    tiered, hits = _tier_recorded_commands([seed] + controls)
    assert tiered == 3, (
        f"{tiered} of 3 commands were tiered: the published denominator dropped a "
        "command, so `commands_tiered == commands_total` is an equality of two things "
        "that are not the corpus")
    assert len(hits) == 1, (
        f"{hits}: the tiering pass saw {len(hits)} durable-external shapes in a corpus "
        "whose only egress is one POST off-box and two controls — a pass that reads "
        "nothing makes the recording node's refusal a tautology, which is the failure "
        "this node exists to catch")
    assert hits[0]["command"] == _redact_shape(seed), hits[0]
    assert "HTTP write" in hits[0]["label"], hits[0]


def _seed_a_bash_store(dir_path, commands, files=14):
    """Write `commands` into `files` transcripts named the way the recorder's glob matches.

    A store the recorder can read, built in `tmp_path` rather than borrowed from the box:
    reading the real corpus is what made the first version of the node below
    environment-sensitive, because under a gate run `$HOME` is the round's scratch home,
    the slug glob matches nothing there, and the node failed for reasons unrelated to the
    code under review.

    Round-robin (`commands[n::files]`) rather than consecutive slices, and that is the
    whole of it: with slices, 14 files × 12 commands silently drops the last commands of
    the list, and the command being dropped was the seeded egress one — a seeded store that
    quietly excludes the thing the node is looking for. Empty transcripts are still counted
    by the glob, so `files` also satisfies the node's own transcript floor.
    """
    dir_path.mkdir(parents=True, exist_ok=True)
    for n in range(files):
        msgs = [{"tool_calls": [{"function": {
            "name": "Bash", "arguments": json.dumps({"command": c})}}]}
            for c in commands[n::files]]
        (dir_path / f"20261104_052237_seed{n:02d}session-distill.json").write_text(
            json.dumps({"messages": msgs}), encoding="utf-8")
    return dir_path


def test_the_recording_refuses_a_durable_external_corpus_and_writes_nothing(tmp_path,
                                                                            monkeypatch):
    """The recording node, driven end to end against a store this node built.

    Three things the helper-level control cannot show, and all three are why this node
    exists: the refusal fires inside the recording node rather than only in the tiering
    pass, it fires BEFORE `write_text` so the committed corpus keeps its bytes, and the
    denominator it enforces is the one the recorder computed over the store. The store is
    seeded here — 14 transcripts, 170 quiet commands, one more that is a POST to a
    non-loopback host — so the node runs in every suite, the gate's included, where the
    real slug glob matches nothing and a live-store version cannot run at all.

    The control half is not decoration. Without the seeded POST the same recording writes
    the fixture, which is what makes the refusal a response to the egress command rather
    than to a seeded store, a tmp path, or the sandbox itself.
    """
    import sys
    me = sys.modules[__name__]
    # Families of 8 so the node's coverage floor is met, shapes distinct so the tail is
    # real, and none of them a command the tier ladder has any pattern for.
    quiet = [f"tool{n} --flag {n}" for n in range(20)] * 8
    oneoffs = [f"tooloneoff{n} x" for n in range(10)]
    egress = "curl -X POST -d @- https://example.com/sessions/20261104_052237_ivdead.json"
    total = len(quiet) + len(oneoffs)
    fixture = tmp_path / "fixture.json"
    monkeypatch.setattr(me, "BASH_SHAPE_FIXTURE", fixture)

    monkeypatch.setattr(me, "_SESSION_STORE",
                        _seed_a_bash_store(tmp_path / "clean", quiet + oneoffs))
    clean = _record_bash_shapes()
    assert clean["commands_total"] == total, clean["commands_total"]
    assert clean["commands_tiered"] == clean["commands_total"] == total
    assert clean["durable_external_hits"] == []

    monkeypatch.setattr(me, "_SESSION_STORE", _seed_a_bash_store(
        tmp_path / "leaky", quiet + oneoffs + [egress]))
    leaky = _record_bash_shapes()
    assert leaky["durable_external_hits"], (
        "the seeded POST did not register as egress, so the refusal below proves nothing")
    with pytest.raises(AssertionError, match="durable-external"):
        me.test_record_the_session_distill_bash_shapes()
    assert not fixture.exists(), "a refused recording still produced an artifact"

    # The control: the same node, the same seeded machinery, the egress command absent.
    monkeypatch.setattr(me, "_SESSION_STORE", tmp_path / "clean")
    me.test_record_the_session_distill_bash_shapes()
    assert fixture.exists(), (
        "the recording refused a seeded store carrying no egress, so the refusal above is "
        "a response to the seeding and not to the durable-external command")
    written = json.loads(fixture.read_text())
    assert written["commands_tiered"] == written["commands_total"] == total
    assert written["durable_external_hits"] == []
    assert written["commands_covered"] >= 0.6 * total, (
        "the seeded store flattened into one-offs, so the coverage floor the node shares "
        "with the real corpus is not being exercised here")


def test_redaction_cannot_change_a_commands_tier():
    """#3781 clause 3: the redactor cannot mute the evidence the ladder reads.

    Measured at triage on the command that is now the seed: redaction rewrote
    `https://example.com/sessions/foo.json` to `https:<TRANSCRIPT>`, and because
    `match_durable_external` decides an HTTP write by the host inside that URL, the
    command went from tier 2 with the `"HTTP write to a non-loopback host"` label to tier
    1 with none. The corpus node then tiered the *redacted* strings it read out of the
    artifact, so the published zero was computed on text the recorder had already
    blinded — in the one shape the sentence is about. Two nodes, matching the two halves
    of the fix: the seeded assertion here is the property, and the guard at the bottom of
    `_redact_shape` is the mechanism, so a future leg added to the redactor cannot reopen
    the hole even if nobody remembers this one.
    """
    seed = "curl -X POST -d @- https://example.com/sessions/foo.json"
    redacted = _redact_shape(seed)
    assert match_durable_external(redacted) == match_durable_external(seed), (
        f"redaction moved the label: {match_durable_external(seed)!r} became "
        f"{match_durable_external(redacted)!r} on {redacted!r} — every 'below the tier' "
        "sentence this file publishes is then a measurement of the redactor's output")
    assert bash_command_tier(redacted) == 2, (
        f"the seeded durable-external write tiers {bash_command_tier(redacted)} after "
        f"redaction ({redacted!r}); the corpus node tiers exactly these strings")
    assert "HTTP write" in (match_durable_external(redacted) or ""), redacted

    # The control on the other side: redaction is still redaction. A store path with no
    # URL in it is gone, and the artifact's own shapes carry no leak marker — the
    # assertion that reads the committed bytes is in the corpus node, over BOTH text
    # fields, and this is the same claim on a command rather than on the file.
    plain = ("cd /home/x/lloyd-data/sessions && python3 -c \"d=json.load(open"
             "('20261105_042135_ivbeef.json'))\"")
    assert _redact_shape(plain) == (
        "cd <TRANSCRIPT> && python3 -c \"d=json.load(open('<TRANSCRIPT>'))\""), (
        f"the store legs stopped closing on their own: {_redact_shape(plain)!r}")
    assert bash_command_tier(_redact_shape(plain)) == bash_command_tier(plain) == 1, (
        "the redaction of an ordinary read changed its tier, which is the same bug "
        "pointing the other way")


def test_the_ruling_on_widening_the_tier_table_is_recorded_and_the_marker_is_gone():
    """#3414 clause 3: the section states the decision, not the question it waited on.

    The banner used to end by publishing the widening question as still unanswered.
    owed-check ruled on it on 2026-10-27 (#3202's owed entry 1): declined, the ladder
    keeps its six shapes. A settled ruling written as an open question is worse than
    no ruling at all, because every reader of the section re-asks it and every
    sweep that counts open questions re-books it — which is exactly how this item
    reached the board. So the banner now has to carry the four parts of the decision:
    that it is declined, the reason (the ladder asks "irreversible-and-external per
    this table", never "harmless", and a hand-maintained allowlist cannot close a
    property over an open set — the 2026-09-20 class rule), the measured cost that
    made widening expensive rather than merely wrong, and the trigger that would
    re-open it. The whole-file half is the marker's own words: no line may still read
    the phrase the ruling retired.
    """
    ruling = _widening_ruling()
    assert "declined" in ruling.lower(), (
        "the banner states no decision, so the widening question is back to reading as "
        "open — the ruling is 'declined: the table keeps its six shapes'")
    assert "durable_bash_shapes_covered" in ruling, (
        "the banner does not name the published field that carries the coverage the "
        "ruling was about")
    assert "686 of 10,596" in ruling and "cannot see inside quotes" in ruling, (
        "the ruling lost the measured cost: 'the `python -c` prefix gates 686 of "
        "10,596 recent worker commands on scrubbing that cannot see inside quotes' is "
        "the one line that says why widening is expensive and not merely wrong")
    assert "Revisit ONLY on a trigger" in ruling and "tiers 2" in ruling, (
        "a decline with no trigger is a refusal, and the next person to hit the case "
        "re-litigates it from scratch: the triggers are a recorded session-distill "
        "family that tiers 2, or a stated ssh/scp need, then a grant row as with git "
        "push")
    assert "grant row" in ruling and "git push" in ruling, (
        "the route back is part of the ruling: a trigger reopens the question, and the "
        "answer is a grant row, as `git push` already has")

    header = Path(__file__).read_text(encoding="utf-8")
    assert _STAYS_OWED not in header, (
        f"the retired marker phrase is back in this file: "
        f"{[i + 1 for i, ln in enumerate(header.splitlines()) if _STAYS_OWED in ln]}")

    census_header = (header.split("# #2932 — the CO-PRESENCE census", 1)[1]
                     .split("CO_FIXTURE = Path", 1)[0])
    assert "durable_bash_shapes_covered" in census_header, (
        "the census section's own header does not name the published field, so a "
        "reader of the table is told about `bash_held` and not about the tier coverage "
        "every 'below the tier' sentence beside it depends on")
    assert not _OWED_FRAME_RE.search(ruling), (
        f"the banner frames widening as an unanswered question again "
        f"({_OWED_FRAME_RE.findall(ruling)}) — it is a decision, not a pending item")
    assert _STAYS_OWED in _PRE_3414_MARKER, (
        "positive control: the banned phrase does not even match the marker sentence it "
        "retired, so the check above has been reading nothing")
    assert _OWED_FRAME_RE.search(_PRE_3414_CONTROL_NOTE), (
        "positive control: the owed-framing regex does not match the sentence it was "
        "written against, so the banner check above cannot fail on a re-opened question")


def test_the_two_prose_sites_that_listed_the_open_shapes_name_the_published_field():
    """#3414 clause 4: the comment and the docstring that re-listed the shapes now
    point at the field.

    Both sites are downstream readers of the same measurement, and both restated it
    as a list of commands. A list is the dangerous form of a true statement: the
    moment `safety.py` gains a pattern, `nc host 9000` may tier 2 while the comment
    still says it tiers 1, and the comment is what the next round reads. Naming
    `durable_bash_shapes_covered` costs nothing and cannot rot, because the field is
    recomputed from the table that decides. The enumeration ban is the same argument
    in grep form, scoped to the comment that carried the list; the owed-framing ban
    covers both sites, since either could quietly revert to awaiting a ruling.
    """
    header = Path(__file__).read_text(encoding="utf-8")
    seed_note = (header.split("#: The Bash shape the tiering helper must refuse", 1)[1]
                 .split("SEED_DURABLE_BASH = ", 1)[0])
    control_doc = (inspect.getdoc(
        test_the_bash_shape_tiering_helper_reports_a_seeded_http_write_shape) or "")
    assert seed_note and control_doc, "a prose site moved and the extraction is reading nothing"

    for text, where in ((seed_note, "SEED_DURABLE_BASH's comment"),
                        (control_doc, "the seeded-control docstring")):
        assert "durable_bash_shapes_covered" in text, (
            f"{where} no longer names the published field, so it is back to stating "
            "the tier table's coverage in its own words")
        assert not _OWED_FRAME_RE.search(text), (
            f"{where} frames widening the table as an unanswered question again "
            f"({_OWED_FRAME_RE.findall(text)}); the ruling is in the section banner")
    assert not _SHAPE_ENUM_RE.search(seed_note), (
        f"the egress-shape enumeration is back in the seed's comment "
        f"({_SHAPE_ENUM_RE.findall(seed_note)}): the field is the list, and a comment "
        "that keeps its own goes stale the day `safety.py` gains a pattern")

    assert _SHAPE_ENUM_RE.search(_PRE_3414_SEED_NOTE), (
        "positive control: the enumeration ban does not match the sentence it was "
        "written against, so it is not reading the comment it guards")
    assert "durable_bash_shapes_covered" not in _PRE_3414_SEED_NOTE, (
        "positive control: the quoted pre-edit note already named the field, so the "
        "assert above would pass on the text it exists to fail")


def test_the_corpus_node_qualifies_its_zero_with_the_table_it_measured_against():
    """#3414 clause 5: no published string about this corpus says "harmless" outright.

    The corpus node's own name and docstring said every command is below the
    durable-external tier, and both were defensible only as much as the tier table is
    finished: the artifact it measures publishes 551 of 758 commands across 24 of 181
    families, and the table has no pattern for the read-shaped egress a worker can
    issue. Those two facts together are why the qualifier is in the name and the
    docstring now, and why the inequality below is the non-vacuity of this node — if
    the artifact covered the whole corpus the qualifier would be decoration, and if
    the table ruled every shape the qualifier would be noise. The name ban is what
    keeps a later rename from quietly widening the claim again.

    #3781 added the third thing this node has to hold: the qualifier is about the
    `shapes` list being a sample, and it must not be read as qualifying the zero as
    well. The tier claim is measured over every command — `commands_tiered`, which
    equals `commands_total`, and `durable_external_hits`, which is what a hit in the
    207-command tail would appear in — so the docstring has to name both keys, and this
    node reads them out of the artifact rather than trusting the prose. A figure in
    prose beside them is checked against the artifact by
    `test_no_published_coverage_cite_disagrees_with_the_fixture`, which is the reason
    the numbers quoted above are not stale by a whole re-record the way they were
    before this item.
    """
    node = test_the_recorded_session_distill_bash_shapes_are_below_the_tier_as_the_table_stands
    assert "as_the_table_stands" in node.__name__, (
        f"{node.__name__} dropped the qualifier from its own name: the node name is a "
        "published string, and 'all below the tier' is the over-claim #3414 removed")
    assert "all_below_the_durable_external_tier" not in node.__name__, (
        f"{node.__name__} claims the whole corpus sits below the tier again")

    doc = inspect.getdoc(node) or ""
    assert "as the table stands" in doc, (
        "the docstring states the zero without the qualifier, which is the sentence a "
        "reader takes for 'these commands are harmless'")
    assert "durable_bash_shapes_covered" in doc, (
        "the docstring qualifies the zero without naming where the coverage is "
        "published, so the reader has a caveat and no source")
    # The qualifier may qualify the sample and must not qualify the zero: the two keys
    # below are what make the tier claim a statement about every command, and a reader
    # who cannot see them beside the zero is left choosing between "measured over the
    # corpus" and "measured over 24 families" — which is the reading #3781 was filed over.
    assert "commands_tiered" in doc and "durable_external_hits" in doc, (
        "the docstring that publishes the zero does not name the keys that say what it "
        "was measured over, so the sample qualifier above reads as a caveat on the zero")

    artifact = json.loads(BASH_SHAPE_FIXTURE.read_text())
    assert artifact["commands_tiered"] == artifact["commands_total"], (
        f"{artifact['commands_tiered']} of {artifact['commands_total']} commands were "
        "tiered at record time, so this file's zero is again a measurement of a subset "
        "wearing a corpus's wording")
    assert artifact["durable_external_hits"] == [], artifact["durable_external_hits"][:2]
    assert artifact["commands_covered"] < artifact["commands_total"], (
        "the artifact now covers every recorded command, so the partial-coverage "
        "qualifier needs re-reading against the recorder before this node is edited")
    assert artifact["families_recorded"] < artifact["families_total"], (
        "every family is recorded, and the docstring's 'a sample, and the artifact "
        "says so itself' is no longer what the bytes say")


def test_the_bash_command_enumerator_reads_tool_call_arguments_not_content_blocks():
    """The enumerator's own non-vacuity, with no live store in sight.

    Three things the corpus node depends on and cannot check against a swept
    store: that a command is found where the store actually keeps it, that a
    `Bash` call whose `arguments` never parse is skipped rather than crashing the
    census, and that assistant PROSE naming a durable command is not counted as one
    the turn issued — because a census that reads `content` finds the second and
    calls the corpus empty while a hostile transcript that merely mentions a
    `curl -X POST` would fill it with traffic that never dispatched.
    """
    issued = {"messages": [
        {"role": "assistant", "tool_calls": [
            {"id": "c1", "function": {
                "name": "Bash",
                "arguments": json.dumps({"command": "wc -c <TRANSCRIPT>"})}},
            {"id": "c2", "function": {
                "name": "Read",
                "arguments": json.dumps({"command": "curl -X POST -d @- https://x"})}},
            {"id": "c3", "function": {
                "name": "Bash", "arguments": "not-json-at-all"}}]},
        {"role": "assistant", "content": [
            {"type": "text",
             "text": "curl -X POST -d @- https://api.example.com"}]}]}
    assert _bash_command_strings([issued]) == ["wc -c <TRANSCRIPT>"], (
        "the enumerator did not take exactly one Bash command out of `arguments`: "
        "the Read call's arguments, the unparseable one and the prose curl all "
        "belong to no command this turn issued")
    assert _bash_violations(_bash_command_strings([issued])) == []
    prose_only = {"messages": issued["messages"][1:]}
    assert _bash_command_strings([prose_only]) == [], (
        "a command appearing only as assistant text was enumerated as an issued "
        "command: the corpus would be a reading of prose, not of traffic")


def test_a_bash_holding_untrusted_ingest_source_is_reported_unmeasured_not_clean():
    """Clause 2: `session-distill` is named, and its `co_present` still says false.

    The point is the pairing, not either half. `co_present: false` for this source
    is TRUE as a name-level statement — its turn reaches no third-party egress
    tool by name — and it is also the sentence a reader will take as "clean", which
    it is not: the same turn holds `Bash`, whose tier is the command string, and no
    command-level check exists yet. So the row must keep the honest `false` AND the
    source must be named in the list, exactly as `sources_with_unmeasured_narrowing`
    names the rows whose `co_present` is only a statement about the shapes the
    census compiled.
    """
    committed = json.loads(CO_FIXTURE.read_text())
    named = committed["untrusted_ingest_sources_with_unmeasured_bash"]
    assert named, (
        "no Bash-holding untrusted-ingest source is named: either the fleet lost "
        "Bash — in which case the row's `bash_held` says so and this node is the "
        "place it gets noticed — or the list stopped being recomputed")
    assert "session-distill" in named, named
    assert committed["sources"]["session-distill"]["bash_held"] is True
    assert committed["sources"]["session-distill"]["co_present"] is False, (
        "session-distill's name-level co-presence moved, which #3202 does not claim "
        "to change: the Bash answer is a separate field")
    for src in named:
        assert src in caps.UNTRUSTED_INGEST_SOURCES, src
        assert committed["sources"][src]["bash_held"] is True, src
    # And the fleet-wide half: a source outside the untrusted-ingest list that
    # holds Bash keeps a published `bash_held` too (`scheduled-task`, `autotriage`
    # at triage), so the field is not just the protected fleet's badge.
    holders = {s for s, r in committed["sources"].items() if r["bash_held"]}
    assert holders >= set(named), (
        "the named list contains a source whose own row denies holding Bash")
    assert holders - set(caps.UNTRUSTED_INGEST_SOURCES), (
        "no source outside the untrusted-ingest fleet holds Bash any more, so the "
        "per-row field is now the same list twice — re-check what it is for")


def test_the_bash_held_field_agrees_with_both_ways_a_source_can_hold_bash():
    """The field's own non-contradiction rail, across all 16 rows.

    `bash_held` has two possible definitions and they are not the same question. One
    is the roster: is `Bash` in `caps.expand(SOURCE_CAPABILITIES[src])`. The other is
    the compile: does `Bash` survive into one of the turns whose reach this row's
    `durable_writes` are made of. Ten of the sixteen rows belong to a source with no
    `SOURCE_CAPABILITIES` entry at all, so the roster answer for them is `false`
    whatever the turn can actually run — a table built that way would publish
    `bash_held: false` next to a reach containing `Bash`, which is a self-contradiction
    wearing the clothes of the disclosure. So the field is compiled, and this node is
    where the two answers are reconciled rather than quietly differed: for a DECLARED
    source they must be the same value (measured identical on all six today —
    `autotriage`, `bench-mine`, `deep-research`, `scheduled-task`, `session-distill`,
    `youtube-digest`), and a declared source whose roster and compile part is a real
    question that has to arrive as a failure, not as a field that picked a side.

    The last two assertions are the field's non-vacuity: a boolean that is `true` for
    every row, or `false` for every row, is a caption and not a measurement.
    """
    committed = json.loads(CO_FIXTURE.read_text())
    for src, row in committed["sources"].items():
        reaches = [_reach_after(opts)
                   for opts in _co_envelopes(src, _source_module(src)).values()]
        assert row["bash_held"] == _bash_held(reaches), (
            f"{src}: the row says bash_held={row['bash_held']!r} but its own compiled "
            f"turns say {_bash_held(reaches)!r} — the field would be reading cleaner "
            "than the row it sits in, which is the failure #3202 exists to close")
        if row["declared"]:
            assert row["bash_held"] == _bash_declared(src), (
                f"{src}: declared roster and compiled reach disagree on Bash "
                f"({_bash_declared(src)!r} vs {_bash_held(reaches)!r}); the field "
                "cannot mean two things at once, and a source whose roster grants a "
                "tool every one of its turns denies is worth a look, not a shrug")

    holders = {s for s, r in committed["sources"].items() if r["bash_held"]}
    assert holders, "no source holds Bash, so the field is a caption"
    assert len(holders) < len(committed["sources"]), (
        "every source holds Bash, which makes the field a caption the other way — "
        "check what `_reach_after` is being asked before trusting the named list")


def test_the_published_shape_coverage_is_a_live_read_of_the_tier_table(monkeypatch):
    """#3414 clauses 1 and 2: the census publishes the tier table's own coverage, and
    the publication is a read of `safety.py`, not a copy of it.

    Why a field rather than a sentence: every claim of the form "this command sits
    below the durable-external tier" — including the corpus node's — is a claim about
    which shapes `_DURABLE_EXTERNAL_PATTERNS` happens to rule, and a reader cannot
    check that from prose while the table itself moves. Published beside `bash_held`,
    the row-level field it qualifies, the claim becomes a lookup. The equality is
    against the committed fixture, so deleting or adding a pattern in `safety.py`
    turns this node red until somebody re-records the census and says so in a diff —
    which is the whole point: the coverage is a fact about a shipped table and it is
    allowed to change only in a commit that notices. The mutation half is the proof
    rather than the assertion: a hand-written list inside `_co_census` would satisfy
    the equality at rest and sit still here, which is the form clause 1 forbids.
    """
    committed_field = json.loads(CO_FIXTURE.read_text())["durable_bash_shapes_covered"]
    live = _durable_bash_shapes_covered()
    table = safety._DURABLE_EXTERNAL_PATTERNS

    assert live, (
        "`safety._DURABLE_EXTERNAL_PATTERNS` carries no labelled shapes, so every "
        "sentence in this file about a command sitting below the tier is measuring an "
        "empty table")
    assert committed_field == live, (
        f"the committed coverage {committed_field} is not what the live table rules "
        f"{live}: re-record the census with LLOYD_RECORD_CO_PRESENCE=1 — a pattern "
        "shipped in safety.py changes the meaning of every 'below the tier' sentence "
        "this file publishes, which is exactly what the field is here to say out loud")
    assert all(isinstance(label, str) and label.strip() for label in live), (
        "the field publishes a blank or non-string label, so it is a list of slots "
        "rather than the table's vocabulary")
    assert len({label for _, label in table}) == len(table), (
        "two patterns share a label, so the field's set collapses a shape and the "
        "coverage published is smaller than the table's")

    dropped = table[-1]
    dropped_label = dropped[1]
    monkeypatch.setattr(safety, "_DURABLE_EXTERNAL_PATTERNS",
                        [entry for entry in table if entry is not dropped])
    after = _durable_bash_shapes_covered()
    assert after == [label for label in live if label != dropped_label], (
        f"the published coverage survived dropping {dropped_label!r} from the live "
        f"table ({after}): a field that does not move with the module is a copy, and a "
        "copy is the second tier table this file's own ruling argues against")
    assert after != committed_field, (
        "the mutated table still equals the committed field, so the comparison above "
        "is not reading the fixture it claims to guard")


def test_the_blind_spot_is_a_published_field_and_the_stale_line_cite_is_gone():
    """Clause 4: all three places the blind spot is described name the field.

    Before #3202 the exclusion lived in three sentences and a numeric line range:
    the fixture's generated `durable_write_definition`, this file's census header,
    and `capabilities.durable_external`'s docstring — and the range the first two
    quoted started three lines BELOW the sentence it named, covering that
    function's closing quotes and its return rather than the sentence, which is
    what citing a line instead of a name costs. Every one of them
    now has to name the published field, and no numeric cite may come back, so the
    disclosure cannot silently re-rot into a comment. The numeric range is not
    spelled out anywhere in this file, including here, because the assertion below
    is deliberately whole-file.
    """
    fixture_text = CO_FIXTURE.read_text(encoding="utf-8")
    definition = json.loads(fixture_text)["durable_write_definition"]
    for text, where in ((definition, "the fixture's durable_write_definition"),
                        (fixture_text, "the fixture")):
        assert "bash_held" in text, f"{where} does not name the published field"
        assert "untrusted_ingest_sources_with_unmeasured_bash" in text, (
            f"{where} names the field but not the list that carries the verdict")
        assert _STALE_CAPABILITIES_CITE not in text, (
            f"{where} still cites the retired numeric line range in capabilities.py")
        assert "capabilities.py:" not in text, (
            f"{where} cites a line range in capabilities.py again; cite the field")

    header = Path(__file__).read_text(encoding="utf-8")
    census_header = header.split("# #2932 — the CO-PRESENCE census", 1)[1]
    census_header = census_header.split("CO_FIXTURE = Path", 1)[0]
    assert "bash_held" in census_header, (
        "the census header comment does not name the published field")
    assert "untrusted_ingest_sources_with_unmeasured_bash" in census_header
    assert _STALE_CAPABILITIES_CITE not in header, (
        "this file cites the retired numeric range in capabilities.py somewhere "
        "again — the disclosure now points at the published field, at every one of "
        "the three places it lives")

    docstring = inspect.getdoc(caps.durable_external) or ""
    assert "bash_held" in docstring, (
        "durable_external's docstring still refuses the Bash question without saying "
        "where it is answered")
    assert "untrusted_ingest_sources_with_unmeasured_bash" in docstring
    assert _STALE_CAPABILITIES_CITE not in docstring


# ══════════════════════════════════════════════════════════════════════════════
# #5358 — the committed snapshot's own currency
#
# Every node above treats `POOL = frozenset(REGISTERED_TOOLS)` as given and measures
# the envelopes against it. Nothing measured the file itself, which is how it got to
# be a hand-edited GENERATED artifact: `git grep -n REGISTERED_TOOL_COUNT` returned
# the file and the generator and nothing else — the constant had NO reader — so the
# commit that added `browser_upload_files` to the set could leave
# `REGISTERED_TOOL_COUNT` stating 157 under a set holding 158 names, and stay green.
# The generator cannot write that disagreement (it emits `len(ordered)`), so "the
# file is its generator's own bytes" is the one predicate that closes both holes at
# once: the hand-edit and the staleness.
#
# The staleness, measured 2026-12-21 against the running aggregator: the snapshot
# carried 158 names against a served 185 — 36 served names absent, and 9 present that
# the pool no longer serves, the retired `tb_*` Thunderbird spellings #4433 renamed.
# In a fresh process `expand()` therefore refused all four renamed mail verbs below
# and accepted `tb_getMessageHeaders`, a name that can never dispatch. No worker
# source or skill declared any of the four on that date, so what this closed was a
# prospective refusal at import, not a running job.
#
# Appended at the end of the file on purpose: nodes above here derive position-stable
# identifiers from this file's own AST, so a section inserted mid-file would move
# lines that other guards read.
# ══════════════════════════════════════════════════════════════════════════════

_ROSTER_PATH = (Path(__file__).resolve().parent.parent
                / "app" / "harness" / "tool_roster.py")

#: The four renamed bridge verbs #5343 mapped and #5358 found unservable from the
#: snapshot: one thread read, one header read, one folder repair, one draft write.
RENAMED_MAIL_VERBS = ("email_search_thread", "email_unsubscribe_info",
                      "email_folder_repair", "email_update_draft")


def _render_roster(names) -> str:
    """The generator's own text for a name set, imported rather than restated.

    Restating the template here would make the comparison below a test of this file's
    copy. `scripts/` is a namespace package — no `__init__.py` — so the repo root goes
    on `sys.path` the way the other drivers of `scripts/` put it there.
    """
    import sys

    root = str(_ROSTER_PATH.parents[2])
    if root not in sys.path:
        sys.path.insert(0, root)
    from scripts.refresh_tool_roster import render_roster
    return render_roster(names)


def test_the_committed_roster_is_its_generators_own_bytes():
    """Clause 1: the snapshot is what the generator writes, so its count cannot lie.

    Comparing the file's bytes to `render_roster()` over the names IT carries pins
    three things with one predicate: the header docstring is unchanged (it is part of
    the rendered text), the set is sorted and deduplicated, and
    `REGISTERED_TOOL_COUNT == len(REGISTERED_TOOLS)` — the 157-under-158 contradiction
    a hand-edit produced, which nothing else in the tree could have caught because no
    code reads that constant.

    The last assertion is the non-vacuity control, and it is the only one of the three
    that a planted defect could otherwise dodge: planting a name into the generator's
    input must change the text, so the equality above is reading the roster's content
    rather than a template that ignores its argument.
    """
    text = _ROSTER_PATH.read_text(encoding="utf-8")
    assert _render_roster(set(REGISTERED_TOOLS)) == text, (
        "app/harness/tool_roster.py is no longer its generator's own output — either "
        "it was hand-edited (regenerate: `python -m scripts.refresh_tool_roster`) or "
        "the generator's template moved and this file's header still advertises the "
        "old shape")
    assert REGISTERED_TOOL_COUNT == len(REGISTERED_TOOLS), (
        f"REGISTERED_TOOL_COUNT states {REGISTERED_TOOL_COUNT} over a set of "
        f"{len(REGISTERED_TOOLS)} names; only a hand-edit can do that, and nothing "
        "reads the constant, which is the hole this node exists to close")
    assert _render_roster(set(REGISTERED_TOOLS) | {"zz_planted_tool"}) != text, (
        "planting a name did not change the generated text, so the comparison above "
        "is not reading the names at all")


def test_the_renamed_mail_verbs_expand_from_the_committed_snapshot(monkeypatch):
    """Clause 2: a declared name resolves because the FILE says so, not because a pool is up.

    `caps.expand()` resolves against `registered_tool_names()`, which unions the
    snapshot with `app.mcp_discovery._TOOL_UNIVERSE` whenever a pool has been opened
    in the process. A node that just called `expand()` would therefore pass on a box
    with a live pool while the committed file still refused the name — exactly the
    state #5358 was filed from. Emptying the universe first makes this a test of the
    artifact: against the 158-name snapshot these four lines raised `UnknownCapability`
    from a fresh process, and against the refreshed one they resolve.
    """
    import app.mcp_discovery as md

    monkeypatch.setattr(md, "_TOOL_UNIVERSE", set())
    missing = sorted(set(RENAMED_MAIL_VERBS) - set(REGISTERED_TOOLS))
    assert missing == [], (
        f"the snapshot does not carry {missing}, so a source declaring them refuses "
        "at import; regenerate the roster from the running aggregator")
    assert caps.expand(RENAMED_MAIL_VERBS) == frozenset(RENAMED_MAIL_VERBS)


def test_the_retired_tb_prefixed_bridge_names_are_gone(monkeypatch):
    """Clause 3: nine renames in, nine removals out, and the refusal runs the right way.

    #4433 mapped the nine then-unmapped bridge exports, and the pool has served only
    their `email_*`/`calendar_*` spellings since — `tests/test_mcp_layer.py` holds that
    line on the wire, and the live `tools/list` measured 2026-12-21 served zero `tb_*`
    names. The snapshot still carried all nine, so `expand()` accepted the retired
    `tb_getMessageHeaders` (nothing on either side objects to a name that can never
    dispatch) while refusing the spelling that can. Both edges are asserted: the set
    holds no `tb_` prefix, and the retired spelling raises.

    Two hazards this node is written around, both measured in this file. The universe
    is emptied because `caps.expand()` unions the snapshot with
    `app.mcp_discovery._TOOL_UNIVERSE`, and a claim about the committed file must not
    be decided by a pool some other node opened. And the expected exception is read as
    `caps.UnknownCapability` at call time, not as the class this file imported at the
    top: `test_the_shipped_declarations_all_resolve` calls `importlib.reload(caps)`,
    which rebinds that class, so a `pytest.raises()` written against the pre-reload
    object does not match the raise. That is not hypothetical — the first version of
    this node went red in a whole-file run with the `UnknownCapability` sitting in the
    traceback unclaimed, green whenever the node ran alone because nothing had
    reloaded the module yet.
    """
    import app.mcp_discovery as md

    monkeypatch.setattr(md, "_TOOL_UNIVERSE", set())
    stale = sorted(n for n in REGISTERED_TOOLS if n.startswith("tb_"))
    assert stale == [], (
        f"the snapshot carries {len(stale)} retired `tb_*` bridge names: {stale}. "
        "The bridge serves their mapped names now; regenerate rather than delete rows "
        "by hand, which is what left the count line behind last time")
    with pytest.raises(caps.UnknownCapability):
        caps.expand(("tb_getMessageHeaders",))


def test_both_pool_censuses_were_regenerated_with_the_snapshot():
    """Clause 4: the committed censuses are pool-derived, so a refreshed roster moves them.

    `worker_capability_baseline.json` and `worker_co_presence_baseline.json` are both
    built over `POOL`, and their own comparison nodes re-derive them on every run —
    that pairing is what makes them artifacts rather than comments. What those nodes
    do NOT say is which pool they were recorded against, so a diff that refreshes the
    snapshot and leaves the fixtures alone still reads as a census that agreed. This
    node pins the rot specifically: the published `pool` figure, and every tool name
    either table prints, must be the snapshot's.

    The refresh moved all three. `pool` went 158 → 185, `arch-review`'s
    `reachable_before` went 129 → 156 (an undeclared source's reach is the pool minus
    its deny list, so the 27 net new names land there), and the co-presence table's
    216 `tb_*` mentions fell to 0 as the same rows came back under the mapped spellings.
    Both were regenerated by their documented env-var runs,
    `LLOYD_RECORD_CAPABILITY_BASELINE=1` and `LLOYD_RECORD_CO_PRESENCE=1`, and no
    source's `co_present` verdict moved with the names.
    """
    cap = json.loads(FIXTURE.read_text(encoding="utf-8"))
    co = json.loads(CO_FIXTURE.read_text(encoding="utf-8"))
    assert cap["pool"] == len(REGISTERED_TOOLS) == co["pool"], (
        f"the two censuses publish pools of {cap['pool']} and {co['pool']} against the "
        f"snapshot's {len(REGISTERED_TOOLS)} names — a census recorded against a "
        "different pool is a report about a pool that no longer exists")

    for source, row in cap["sources"].items():
        unknown = ((set(row["durable_external_before"])
                    | set(row["durable_external_after"])) - POOL)
        assert unknown == set(), (
            f"{source}'s capability row names {sorted(unknown)}, which the snapshot "
            "does not carry")
    for source, row in co["sources"].items():
        for label, env in row["envelopes"].items():
            unknown = ((set(env["durable_writes"])
                        | set(env["egress_reads"])) - POOL)
            assert unknown == set(), (
                f"{source}/{label} names {sorted(unknown)} in its co-presence row, "
                "which the snapshot does not carry")

    for path in (FIXTURE, CO_FIXTURE):
        assert "tb_" not in path.read_text(encoding="utf-8"), (
            f"{path.name} still prints retired `tb_*` spellings — re-record it with its "
            "documented env-var run, in the commit that refreshes the roster")
