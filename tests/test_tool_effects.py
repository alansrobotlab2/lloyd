"""#544 — the effect ledger: exactly-once *effect*, not exactly-once scheduling.

Two shapes are pinned here.

The first is the one the pool makes real: an item is cancelled at
`max_duration_seconds`, recorded failed, requeued, and re-run from zero, so
every write the first attempt landed would land again. The forced-timeout test
below drives that loop for three attempts and asserts the effect happened once.

The second is the state a cancel leaves behind. `unknown` is not a synonym for
`error`: `error` means the tool answered that it failed and a retry is safe,
while `unknown` means nobody knows, and firing again is how a duplicate email
gets sent. The refusal branch is asserted to fire nothing at all.

A note on what the tests deliberately do NOT do: the ledger database is the
work queue's own file, so the fixtures point `LLOYD_EFFECT_LEDGER_DB` at the
same tmp file as `WorkQueue` rather than a second one — that shared-file
property is part of the design (the backend reads the suppression counter off
the file the aggregator writes) and a fixture that quietly splits them would
test a system that does not exist.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import agent_mcp.main as M
from agent_mcp import _tool_effects as TE
from agent_mcp import annotations as A
from app.harness import policy
from app.harness import mcp_pool
from workers.pool import WorkerPool, effect_scope_for, grant_scope_for
from workers.queue import QueueItem, WorkQueue
import logging

SCOPE = "item:scheduled-task:7"
ARGS = {"to": "someone@example.com", "subject": "digest", "body": "hello"}

#: Every `_meta` block here carries a session id as well as a scope, and #1053 is
#: why: a state-changing call that names no session is now refused before the
#: ledger is consulted, so a meta carrying only the scope would make every test
#: below pass by being refused rather than by being ledgered. The pair is what a
#: real harness call puts on the wire — `app/harness/mcp_pool.py` stamps
#: `lloyd/session_id` and `lloyd/effect_scope` into the same `_meta`.
SESSION = "20260918_ledger_test_session"
META: dict = {M.META_SESSION_ID: SESSION, M.META_EFFECT_SCOPE: SCOPE}


class FakeWriter:
    """A side-effecting tool module: counts how many times it actually ran."""

    def __init__(self, effects: list, *, mode: str = "ok"):
        self.effects = effects
        self.mode = mode

    async def call_tool(self, name, arguments):
        self.effects.append(dict(arguments))
        if self.mode == "raise":
            raise RuntimeError("handler died mid-effect")
        if self.mode == "is_error":
            return M.CallToolResult(
                content=[M.TextContent(type="text", text=json.dumps(
                    {"error": "upstream said no"}))],
                isError=True,
            )
        return [M.TextContent(type="text", text=json.dumps({"filed": 42}))]


@pytest.fixture
def q(tmp_path) -> WorkQueue:
    return WorkQueue(tmp_path / "workers.db")


@pytest.fixture(autouse=True)
def ledger(tmp_path, monkeypatch):
    """Point the ledger at this test's own file.

    `_init_done` caches resolved paths so a process-wide test run does not
    re-create the table per call; it must be cleared when the path moves.
    """
    db = tmp_path / "workers.db"
    monkeypatch.setenv("LLOYD_EFFECT_LEDGER_DB", str(db))
    TE._init_done.clear()
    yield db
    TE._init_done.clear()


def _register(monkeypatch, mod) -> None:
    base = dict(getattr(M, "_dispatch", None) or {})
    base["fake_writer"] = mod
    monkeypatch.setattr(M, "_dispatch", base)


def _rows(db) -> list[sqlite3.Row]:
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        return list(conn.execute(
            "SELECT tool, scope, status, suppress_count FROM tool_effects"))
    finally:
        conn.close()


def _rows_or_nothing(db) -> list[sqlite3.Row]:
    """`_rows`, but a database with no table yet reads as no rows.

    A call that never reaches the ledger does not create the table, so the plain
    reader raises `OperationalError` on exactly the case a caller most wants to
    assert. Only the missing table is forgiven; a malformed one still raises.
    """
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        return list(conn.execute(
            "SELECT tool, scope, status, suppress_count FROM tool_effects"))
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return []
        raise
    finally:
        conn.close()


def _err(result) -> bool | None:
    """`isError` across the mcp 1.x/2.x split — same reason as
    `agent_mcp.main._result_is_error`: a camelCase read on a 2.x
    `CallToolResult` raises rather than returning False."""
    for attr in ("is_error", "isError"):
        value = getattr(result, attr, None)
        if value is not None:
            return bool(value)
    return None


def _texts(result) -> str:
    blocks = result.content if hasattr(result, "content") else (result or [])
    return "\n".join(b.text for b in blocks)


# ── the ledger is not on the read-only path ────────────────────────────────


async def test_a_read_only_call_never_touches_the_ledger(ledger):
    """`vault_read` twice is two reads. No row, no key, not even a file.

    The acceptance check is that the ledger is off their path entirely, so the
    assertion is about the database file's non-existence, not about a row count.
    """
    claim = await TE.claim("vault_read", {"path": "a.md"}, SCOPE)
    assert claim.key == "" and claim.may_dispatch
    assert not ledger.exists(), "a read created a ledger file"


async def test_a_repeat_expected_tool_is_not_ledgered(ledger):
    """`Bash("sleep 30 && supervisorctl status")` repeated IS the job.

    Replaying a stored observation there would hand a worker a stale answer
    dressed as a fresh one, which is worse than the duplicate this guards.
    """
    claim = await TE.claim("Bash", {"command": "ls"}, SCOPE)
    assert claim.key == "" and claim.may_dispatch


def test_the_classification_comes_from_annotations_not_a_second_list():
    assert not A.side_effecting("vault_read")
    assert not A.side_effecting("email_read")
    assert A.side_effecting("email_send")
    assert A.side_effecting("backlog_write_task")
    assert A.side_effecting("fact_add")
    # An unclassified tool is guarded, not waved through — the same default
    # `annotations_for` gives plan mode.
    assert A.side_effecting("some_tool_nobody_classified")


def test_the_four_new_thunderbird_exports_have_their_effects_classified():
    """#5343 clause 2: two reads, two writes, and no destructive export."""
    from agent_mcp import thunderbird as TB

    reads = [TB.TOOL_NAME_MAP[name] for name in
             ("searchByThread", "getUnsubscribeInfo")]
    writes = [TB.TOOL_NAME_MAP[name] for name in ("updateDraft", "repairFolder")]

    for name in reads:
        assert name in A.READ_ONLY
        assert A.annotations_for(name).read_only_hint is True
        assert A.side_effecting(name) is False
    for name in writes:
        assert name not in A.READ_ONLY
        assert A.annotations_for(name).read_only_hint is False
        assert A.side_effecting(name) is True
    assert all(name not in A.DESTRUCTIVE for name in reads + writes)


def test_idempotent_tools_remain_non_side_effecting():
    # A tool may not be in both lists; REPEAT_EXPECTED would silently win.
    assert not (A.READ_ONLY & A.REPEAT_EXPECTED)
    # Acceptance clause (d): IDEMPOTENT is the classification source too. A
    # setter or a delete repeated adds no further change, so there is nothing
    # for the ledger to prevent and a replay can only be staler than the call.
    for name in ("Write", "vault_write", "graph_refresh", "email_delete",
                 "calendar_update_event", "memory_replace"):
        assert name in A.IDEMPOTENT and not A.side_effecting(name), name
    # And `Edit` is repeat-expected: its own `old_string` match is the check.
    assert "Edit" in A.REPEAT_EXPECTED and not A.side_effecting("Edit")


async def test_an_edit_that_flips_a_file_back_and_forth_is_never_replayed(
        monkeypatch, ledger, tmp_path):
    """The A→B→A→B probe that found the first cut's worst defect.

    Run against the live aggregator with a scratch ledger, the third call — an
    exact repeat of the first — was answered "Edited … (1 replacement)" while
    the file stayed at A. A replayed success is a silent revert the model
    cannot see; the handler's own "old_string not found" it can. So `Edit`
    dispatches every time and the ledger never has a row for it.
    """
    target = tmp_path / "probe.txt"
    target.write_text("colour = A\n")

    class EditLike:
        async def call_tool(self, name, arguments):
            text = target.read_text()
            if arguments["old_string"] not in text:
                return M.CallToolResult(content=[M.TextContent(
                    type="text", text=json.dumps({"error": "old_string not found"}))],
                    isError=True)
            target.write_text(text.replace(arguments["old_string"],
                                           arguments["new_string"], 1))
            return [M.TextContent(type="text", text=f"Edited {target} (1 replacement)")]

    base = dict(getattr(M, "_dispatch", None) or {})
    base["Edit"] = EditLike()
    monkeypatch.setattr(M, "_dispatch", base)
    meta = META
    for old, new in (("A", "B"), ("B", "A"), ("A", "B")):
        await M.call_tool("Edit", {"file_path": str(target), "old_string": f"colour = {old}",
                                   "new_string": f"colour = {new}"}, meta)
    assert target.read_text() == "colour = B\n", "the third edit was replayed, not applied"
    assert not ledger.exists() or _rows(ledger) == []


async def test_the_kill_switch_turns_the_ledger_off_without_breaking_a_call(
        monkeypatch, ledger):
    """`harness.effect_ledger.enabled: false` is the lever for the day a
    legitimate second call is refused. Off means no row and no replay — the
    call dispatches like a pre-#544 call did."""
    from app.config import CONFIG
    effects: list = []
    _register(monkeypatch, FakeWriter(effects))
    harness = dict(CONFIG.get("harness") or {})
    harness["effect_ledger"] = {"enabled": False}
    monkeypatch.setitem(CONFIG, "harness", harness)
    assert not TE.enabled()
    for _ in range(2):
        await M.call_tool("fake_writer", dict(ARGS), META)
    assert len(effects) == 2
    assert not ledger.exists()
    assert TE.config()["retention_days"] == 14, "defaults survive a partial block"


def test_prune_keeps_unknown_rows_on_the_longer_clock(ledger, monkeypatch):
    """An `unknown` row is the only record that an effect may have landed.
    Pruning it on the settled rows' clock silently re-arms the duplicate."""
    from datetime import datetime, timedelta, timezone
    TE._ensure(TE._connect())
    old = (datetime.now(timezone.utc) - timedelta(days=20)).isoformat(timespec="seconds")
    ancient = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat(timespec="seconds")
    conn = TE._connect()
    for key, status, ts in (("k_ok_old", "ok", old), ("k_unknown_old", "unknown", old),
                            ("k_unknown_ancient", "unknown", ancient),
                            ("k_ok_fresh", "ok", TE._now())):
        conn.execute("INSERT INTO tool_effects (effect_key, tool, scope, status, created_at,"
                     " updated_at) VALUES (?,?,?,?,?,?)", (key, "t", SCOPE, status, ts, ts))
    conn.close()
    out = TE.prune()
    assert out == {"settled": 1, "unknown": 1}
    left = {r[0] for r in sqlite3.connect(str(ledger)).execute(
        "SELECT effect_key FROM tool_effects")}
    assert left == {"k_unknown_old", "k_ok_fresh"}


async def test_a_suppression_is_logged_with_the_arguments_that_produced_it(
        monkeypatch, ledger, caplog):
    """A key prefix names nothing a human can grep for. The docstring promised
    the arguments; the first cut logged the prefix only."""
    effects: list = []
    _register(monkeypatch, FakeWriter(effects))

    # Pin the emitting logger rather than trusting the ambient config. caplog only
    # sees a record that propagates to the root handler at a level it admits, and
    # both are process-global: under `-n 8` another file sharing this worker had
    # already raised "lloyd-mcp" or cleared its propagate flag, so `lines` came back
    # empty and this read as "no suppression was logged". It passes alone and with
    # its own file, which is the signature of leaked logging state, not of the code.
    emitter = logging.getLogger("lloyd-mcp")
    monkeypatch.setattr(emitter, "propagate", True)
    monkeypatch.setattr(emitter, "disabled", False)
    with caplog.at_level(logging.WARNING, logger="lloyd-mcp"):
        for _ in range(2):
            await M.call_tool("fake_writer", dict(ARGS), META)

    lines = [r.getMessage() for r in caplog.records if "suppressed duplicate" in r.getMessage()]
    assert lines and "someone@example.com" in lines[-1]


async def test_a_module_imported_earlier_cannot_blind_this_capture(
        monkeypatch, ledger, caplog):
    """#824: the suppression line must survive another module's import.

    `eval/run_prefetch_eval.py` ran `logging.disable(logging.CRITICAL)` at import
    time. That writes `Logger.manager.disable` — process-global, never restored,
    and consulted before any handler runs — so one import anywhere in the process
    made every `caplog` record below CRITICAL unobtainable, this one included. The
    eval script now scopes its quiet to its own import and run, so importing it is
    inert here.

    `caplog` deliberately WITHOUT `at_level`, unlike the test above:
    `_pytest/logging.py` `set_level` → `_force_enable_logging` calls
    `logging.disable(max(level - 10, NOTSET))` when the logger is not enabled for
    `level`, which un-disables precisely enough for that one test to capture again
    and then restores the previous disable in `_finalize`. That papers over exactly
    this bug — it is what `404250f0` did for this one test, and why the pair #824
    named reads green at its own commit. A bare `caplog` is the shape of the
    capture sites that carry no such immunity (29 files use `caplog` at base
    `ed12261e`, 63 read lines, 3 files with no `at_level`/`set_level` anywhere),
    and it can only be trusted if an unrelated import leaves logging enabled.
    """
    effects: list = []
    _register(monkeypatch, FakeWriter(effects))

    prev_disable = logging.Logger.manager.disable
    sys.modules.pop("eval.run_prefetch_eval", None)
    pkg = sys.modules.get("eval")
    if pkg is not None:
        pkg.__dict__.pop("run_prefetch_eval", None)  # else the parent's attr answers it
    try:
        from eval import run_prefetch_eval  # the import IS the fixture

        assert Path(run_prefetch_eval.__file__).resolve() == (
            Path(__file__).resolve().parent.parent
            / "eval" / "run_prefetch_eval.py"), (
            "`eval.run_prefetch_eval` resolved to "
            f"{run_prefetch_eval.__file__}, not this repo's script")
        assert logging.Logger.manager.disable == logging.NOTSET, (
            "importing the prefetch eval disabled logging for the whole process "
            f"(manager.disable={logging.Logger.manager.disable})")

        emitter = logging.getLogger("lloyd-mcp")
        monkeypatch.setattr(emitter, "propagate", True)
        monkeypatch.setattr(emitter, "disabled", False)
        monkeypatch.setattr(emitter, "level", logging.WARNING)

        for _ in range(2):
            await M.call_tool("fake_writer", dict(ARGS), META)

        assert len(effects) == 1, (
            "the duplicate was not suppressed, so an empty `caplog` would mean "
            "the code path never ran rather than that the log was lost")
        lines = [r.getMessage() for r in caplog.records
                 if "suppressed duplicate" in r.getMessage()]
        assert lines and "someone@example.com" in lines[-1]
    finally:
        logging.disable(prev_disable)


async def test_no_scope_means_no_ledger(ledger):
    """An interactive turn is unguarded in this first cut, by decision."""
    claim = await TE.claim("email_send", ARGS, "")
    assert claim.key == ""
    assert not ledger.exists()


# ── the key ────────────────────────────────────────────────────────────────


def test_the_key_survives_argument_ordering_and_changes_with_scope():
    a = TE.effect_key("email_send", {"to": "x", "body": "y"}, SCOPE)
    b = TE.effect_key("email_send", {"body": "y", "to": "x"}, SCOPE)
    assert a == b, "dict ordering must not make a fresh effect"
    assert a != TE.effect_key("email_send", {"to": "x", "body": "z"}, SCOPE)
    assert a != TE.effect_key("email_send", {"to": "x", "body": "y"},
                            "item:scheduled-task:8")
    assert a != TE.effect_key("calendar_create", {"to": "x", "body": "y"}, SCOPE)


def test_the_meta_keys_agree_on_both_sides_of_the_seam():
    """The two halves ship together and talk over HTTP: a renamed key does not
    error, it just silently un-guards every effect in the fleet."""
    assert M.META_EFFECT_SCOPE == mcp_pool.META_EFFECT_SCOPE == "lloyd/effect_scope"
    assert policy.current_effect_scope.get() == ""


# ── the ok / error / unknown state machine ─────────────────────────────────


async def test_a_second_identical_effect_is_replayed_not_refired(monkeypatch, ledger):
    effects: list = []
    _register(monkeypatch, FakeWriter(effects))

    first = await M.call_tool("fake_writer", dict(ARGS), META)
    assert len(effects) == 1 and '"filed": 42' in _texts(first)

    second = await M.call_tool("fake_writer", dict(ARGS), META)
    assert len(effects) == 1, "the effect fired twice inside one scope"
    body = _texts(second)
    assert '"filed": 42' in body, "the replay must carry the original result"
    assert "already fired in this scope" in body, "and say so"
    assert _err(second) is False
    assert TE.suppressed_total() == 1
    rows = _rows(ledger)
    assert [r["status"] for r in rows] == ["ok"]
    assert rows[0]["suppress_count"] == 1


async def test_a_different_call_in_the_same_scope_still_fires(monkeypatch, ledger):
    """Over-suppression is the failure that bites: one scope, many effects."""
    effects: list = []
    _register(monkeypatch, FakeWriter(effects))
    for body in ("first", "second", "third"):
        await M.call_tool("fake_writer", {**ARGS, "body": body},
                          META)
    assert len(effects) == 3
    assert len(_rows(ledger)) == 3
    assert TE.suppressed_total() == 0


async def test_a_failed_answer_leaves_the_effect_retriable(monkeypatch, ledger):
    """`error` is the state where a retry is exactly right: the tool answered,
    and answered that it did not do the thing."""
    effects: list = []
    _register(monkeypatch, FakeWriter(effects, mode="is_error"))
    await M.call_tool("fake_writer", dict(ARGS), META)
    assert [r["status"] for r in _rows(ledger)] == ["error"]
    await M.call_tool("fake_writer", dict(ARGS), META)
    assert len(effects) == 2, "an answered failure must not wedge the scope"


async def test_a_handler_that_dies_leaves_the_effect_unknown(monkeypatch, ledger):
    effects: list = []
    _register(monkeypatch, FakeWriter(effects, mode="raise"))
    with pytest.raises(RuntimeError):
        await M.call_tool("fake_writer", dict(ARGS), META)
    # `error` would license a retry to fire a second effect. The true state is
    # unknown: the handler may have written before it died.
    assert [r["status"] for r in _rows(ledger)] == ["unknown"]


async def test_an_unknown_effect_refuses_and_fires_nothing(monkeypatch, ledger):
    """The whole reason the pre-write exists.

    A prior attempt was cancelled with this effect in flight — the case Munaf
    calls out by name: the server may have written while the caller was handed
    an error. Nothing may fire until somebody looks.
    """
    effects: list = []
    _register(monkeypatch, FakeWriter(effects, mode="raise"))
    # Establish the unknown row the only way it happens in production: a
    # handler that dies.
    with pytest.raises(RuntimeError):
        await M.call_tool("fake_writer", dict(ARGS), META)
    assert len(effects) == 1

    refused = await M.call_tool("fake_writer", dict(ARGS), META)
    # Zero effects from the refused call: the count did not move past the one
    # the dying handler may or may not have landed.
    assert len(effects) == 1, "an unknown effect was re-fired"
    assert _err(refused) is True
    payload = json.loads(_texts(refused))
    assert payload["effect_state"] == "unknown"
    assert "do_not" in payload and "next_step" in payload
    assert "re-fire" in payload["do_not"]
    assert TE.suppressed_total() == 1


async def test_the_ledger_fails_open_when_the_database_is_unusable(monkeypatch, tmp_path):
    """A ledger that can brick every write in the fleet is a worse outage than
    the duplicate email it exists to prevent."""
    effects: list = []
    _register(monkeypatch, FakeWriter(effects))
    monkeypatch.setenv("LLOYD_EFFECT_LEDGER_DB", "/proc/cannot/write/this.db")
    out = await M.call_tool("fake_writer", dict(ARGS), META)
    assert len(effects) == 1, "the guard blocked a call it could not record"
    assert '"filed": 42' in _texts(out)
    assert TE.suppressed_total() == 0


# ── the pool: the retry that motivated all of this ─────────────────────────


def _release_backoff(q: WorkQueue) -> None:
    """Let the item be claimable again now.

    `mark_failed` backs off 30s then 60s; that is a clock, not the mechanism
    under test, and a 90-second unit test is not worth its wall time.
    """
    with q._lock, q._connect() as conn:
        conn.execute("UPDATE queue SET not_before=NULL")
        conn.commit()


def test_the_effect_scope_is_the_queue_item_not_the_run_or_the_grant():
    item = QueueItem(id=7, source="scheduled-task", kind="k", priority=50,
                     payload={"task_id": 39}, dedup_key=None, state="queued",
                     attempts=0, enqueued_at="", claimed_at=None, claimed_by=None,
                     completed_at=None, error=None)
    assert effect_scope_for(item) == "item:scheduled-task:7"
    assert effect_scope_for(item) != grant_scope_for(item) == "autonomy-task:39"
    # The run id is minted per attempt, which is exactly why it cannot be key
    # on: attempt 2 would look like a brand-new effect.
    assert "run" not in effect_scope_for(item)


async def test_a_timed_out_retry_fires_the_effect_once(q, tmp_path, monkeypatch):
    """The reproducer the acceptance check names: a source that fires one
    side-effecting tool and then overruns `max_duration_seconds`, run through a
    real pool until the item is poisoned.

    53 `scheduled-task` items reached `attempts>=2` in the 8 days before this
    was filed, and every one of them re-ran its writes from zero.
    """
    import workers.sources as sources

    effects: list = []
    _register(monkeypatch, FakeWriter(effects))

    async def execute(item):
        # Exactly what `app/harness/loop.py` does: read the scope the pool
        # bound for this job and hand it to the aggregator in `_meta`, together
        # with the session id `pool.call_tool` stamps into the same block
        # (#1053 refuses a write that names no session, and `fake_writer` is a
        # write by construction).
        meta = {M.META_SESSION_ID: SESSION,
                M.META_EFFECT_SCOPE: policy.current_effect_scope.get()}
        await M.call_tool("fake_writer", dict(ARGS), meta)
        await asyncio.sleep(30)     # overrun the 1s cap below

    monkeypatch.setattr(sources, "SOURCE_REGISTRY",
                        {"s": SimpleNamespace(NAME="s", execute=execute)},
                        raising=False)
    monkeypatch.setattr(sources, "get_sources_config",
                        lambda: {"s": {"max_duration_seconds": 1}}, raising=False)

    q.enqueue("s", "k")
    pool = WorkerPool(q, slots=1, poll_idle_seconds=0.01)
    await pool.start()
    try:
        for _ in range(300):
            state = q.get(1).state
            if state == "poisoned":
                break
            if state == "queued":
                _release_backoff(q)
            await asyncio.sleep(0.02)
    finally:
        await pool.stop()

    row = q.get(1)
    assert row.state == "poisoned", f"item never exhausted its attempts: {row.state}"
    assert row.attempts == 3, "the retry the acceptance check names"
    assert len(q.list_runs(limit=10)) == 3
    assert len(effects) == 1, (
        f"the effect fired {len(effects)} times across 3 attempts")
    assert [r["status"] for r in _rows(tmp_path / "workers.db")] == ["ok"]
    assert TE.suppressed_total() == 2, "attempts 2 and 3 were both refused"


async def test_a_caller_without_a_scope_gets_no_ledger(monkeypatch, ledger):
    """A caller outside the pool — a bare `run_query`, an old harness that
    sends no `_meta` scope — must not find its writes swallowed by an
    empty-scope key collision. Two identical calls with **no** scope both
    fire and leave no row.

    Both legs carry a session id, because #1053 refuses a state-changing call
    that names none and this tool is state-changing by construction: the thing
    under test here is the missing *scope*, and a missing session id would have
    replaced the assertion with a refusal.

    (The first cut of this test ran the call through a real pool — which
    binds a scope, so it tested the opposite path — and then asserted
    `_rows(...) == [] or True`.)
    """
    effects: list = []
    _register(monkeypatch, FakeWriter(effects))
    for _ in range(2):
        await M.call_tool("fake_writer", dict(ARGS), {M.META_SESSION_ID: SESSION})
        await M.call_tool("fake_writer", dict(ARGS),
                          {M.META_SESSION_ID: SESSION, "other_meta": True})
    assert len(effects) == 4
    assert not ledger.exists()
    assert TE.suppressed_total() == 0


async def test_a_task_subagents_writes_inherit_the_items_scope(monkeypatch, ledger):
    """A `Task` re-enters `call_tool` over loopback `/mcp` from a fresh ASGI
    task, so only `_meta` crosses — and the subagent's own loop stamps `_meta`
    from `policy.current_effect_scope`. The aggregator therefore binds the
    incoming scope around the dispatch. Modelled here by a `Task` handler that
    does what the nested loop does: read the contextvar and hand it on."""
    effects: list = []
    writer = FakeWriter(effects)

    class TaskLike:
        async def call_tool(self, name, arguments):
            inner_meta = {M.META_SESSION_ID: SESSION,
                          M.META_EFFECT_SCOPE: policy.current_effect_scope.get()}
            await M.call_tool("fake_writer", dict(ARGS), inner_meta)
            return [M.TextContent(type="text", text="subagent done")]

    base = dict(getattr(M, "_dispatch", None) or {})
    base["fake_writer"] = writer
    base["Task"] = TaskLike()
    monkeypatch.setattr(M, "_dispatch", base)

    await M.call_tool("Task", {"prompt": "go"}, META)
    await M.call_tool("Task", {"prompt": "go"}, META)
    assert len(effects) == 1, "the subagent's second identical write fired"
    rows = _rows(ledger)
    assert [(r["tool"], r["scope"]) for r in rows] == [("fake_writer", SCOPE)]
    # And the bind is scoped to the dispatch: nothing leaks to the caller.
    assert policy.current_effect_scope.get() == ""


def test_the_router_hands_a_scope_only_to_a_non_user_session(tmp_path, monkeypatch):
    """The loopback half of the seam. `_effect_scope_for` is the one reader
    of the payload key, and it refuses a chat session: a user re-asking for
    the same email in a new turn is a legitimate second effect, and a scope
    on that turn would have it replayed from the ledger instead."""
    from pathlib import Path
    from app.routers import messages as R

    monkeypatch.setattr(R, "SESSIONS_DIR", tmp_path)
    (tmp_path / "worker.json").write_text(json.dumps({"platform": "worker"}))
    (tmp_path / "auto.json").write_text(json.dumps({"platform": "autonomy"}))
    (tmp_path / "chat.json").write_text(json.dumps({"platform": "mission-control"}))
    (tmp_path / "bare.json").write_text(json.dumps({}))

    assert R._effect_scope_for("worker", {"effect_scope": SCOPE}) == SCOPE
    assert R._effect_scope_for("auto", {"effect_scope": SCOPE}) == SCOPE
    assert R._effect_scope_for("chat", {"effect_scope": SCOPE}) == ""
    assert R._effect_scope_for("bare", {"effect_scope": SCOPE}) == ""
    assert R._effect_scope_for("missing", {"effect_scope": SCOPE}) == ""
    assert R._effect_scope_for("worker", {}) == ""
    assert "NON_USER_PLATFORMS" in inspect.getsource(R._effect_scope_for)

    # The one RunOptions builder that serves a payload sets it, on the stream
    # kind (P13.4; the sync route that was the second builder is deleted); the
    # loop prefers the option over the contextvar. Read the file, not the live
    # attribute (see test_structured_verdict for why).
    src = Path(R.__file__).with_name("turn_options.py").read_text()
    assert src.count("_m._effect_scope_for(session_id, body, identity=identity)") == 1
    loop_src = Path(policy.__file__).with_name("loop.py").read_text()
    assert 'getattr(options, "effect_scope", "")' in loop_src


def test_the_session_backed_worker_payload_carries_the_effect_scope():
    """Same hop as `grant_scope`, same reason, same guard: the pool binds the
    contextvar in its own task and the backend handles the POST in another.
    Without this line every session-backed source ran unledgered."""
    src = (policy.__file__.rsplit("/app/", 1)[0] + "/workers/sources/_common.py")
    text = open(src).read()
    assert '"effect_scope": current_effect_scope.get()' in text


# ── the counter someone has to be able to see ──────────────────────────────


async def test_the_suppression_counter_is_readable_without_a_database(tmp_path,
                                                                      monkeypatch):
    monkeypatch.setenv("LLOYD_EFFECT_LEDGER_DB", str(tmp_path / "nothing.db"))
    TE._init_done.clear()
    assert TE.suppressed_total() == 0
    assert not (tmp_path / "nothing.db").exists(), "reporting a zero created a store"


async def test_the_dashboard_reports_suppressions_next_to_the_workers(monkeypatch,
                                                                      ledger):
    from app.routers import dashboard

    assert dashboard._duplicate_effects_suppressed() == 0
    effects: list = []
    _register(monkeypatch, FakeWriter(effects))
    for _ in range(3):
        await M.call_tool("fake_writer", dict(ARGS), META)
    assert len(effects) == 1
    assert dashboard._duplicate_effects_suppressed() == 2


# ── #767: a chat turn is recorded, never guarded ───────────────────────────
#
# The replay-vs-re-fire question for chats is Alan's, and it could not be
# answered because no interactive call was ever written down. These pin the
# half a round may build: a `turn:` scope records and counts, and structurally
# cannot replay or refuse.

CHAT = "20260924_101500_chat"
T1 = TE.shadow_scope(CHAT, "turn-1")
T2 = TE.shadow_scope(CHAT, "turn-2")

#: Ledgered writers a chat actually calls, plus one nobody classified (guarded
#: by default, so it takes the same path).
CHAT_WRITERS = ("backlog_write_task", "fact_add", "remember", "forget",
                "memory_add", "email_send", "email_reply", "email_forward",
                "calendar_create", "tasks_create", "contacts_create",
                "session_inject_context", "research_propose",
                "some_tool_nobody_classified")


def _chat_meta(scope: str) -> dict:
    return {M.META_SESSION_ID: CHAT, M.META_EFFECT_SCOPE: scope}


def _shadow_rows(db) -> list[sqlite3.Row]:
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        return list(conn.execute(
            "SELECT tool, scope, status, suppress_count, call_digest"
            " FROM tool_effects ORDER BY scope"))
    finally:
        conn.close()


async def test_a_chat_turns_write_is_recorded_under_its_turn_and_fires(
        monkeypatch, ledger):
    """Clause 1: a row under `turn:<session>:<turn>`, and the real result."""
    assert T1 == f"turn:{CHAT}:turn-1"
    effects: list = []
    _register(monkeypatch, FakeWriter(effects))
    result = await M.call_tool("fake_writer", dict(ARGS), _chat_meta(T1))
    assert len(effects) == 1
    assert _texts(result) == json.dumps({"filed": 42}), "the result was rewritten"
    rows = _shadow_rows(ledger)
    assert [(r["tool"], r["scope"], r["status"]) for r in rows] == [
        ("fake_writer", T1, "ok")]
    assert rows[0]["call_digest"] == TE.call_digest("fake_writer", ARGS)


async def test_a_repeat_inside_one_chat_turn_fires_again_and_is_counted(
        monkeypatch, ledger):
    """Clause 2: the same call twice in one turn runs twice. In an item scope
    the second would be replayed (see the test above that pins that); here it
    only bumps the would-have-been-suppressed counter."""
    effects: list = []
    _register(monkeypatch, FakeWriter(effects))
    first = await M.call_tool("fake_writer", dict(ARGS), _chat_meta(T1))
    second = await M.call_tool("fake_writer", dict(ARGS), _chat_meta(T1))
    assert len(effects) == 2, "a chat repeat was replayed instead of fired"
    assert _texts(first) == _texts(second) == json.dumps({"filed": 42})
    assert "already fired" not in _texts(second)
    assert not _err(second)
    rows = _shadow_rows(ledger)
    assert len(rows) == 1 and rows[0]["suppress_count"] == 1
    # A repeat that was not refused is not a suppression.
    assert TE.suppressed_total() == 0
    assert TE.shadow_repeats() == {"calls": 1, "within_turn": 1, "across_turn": 0}


async def test_a_repeat_in_a_later_turn_is_counted_apart(monkeypatch, ledger):
    """Clause 3: per-turn and per-session are two different numbers."""
    effects: list = []
    _register(monkeypatch, FakeWriter(effects))
    await M.call_tool("fake_writer", dict(ARGS), _chat_meta(T1))
    await M.call_tool("fake_writer", dict(ARGS), _chat_meta(T1))
    await M.call_tool("fake_writer", dict(ARGS), _chat_meta(T2))
    # Another session asking for the same thing is not a repeat of this one.
    other = TE.shadow_scope("20260924_111111_else", "turn-1")
    await M.call_tool("fake_writer", dict(ARGS),
                      {M.META_SESSION_ID: "20260924_111111_else",
                       M.META_EFFECT_SCOPE: other})
    assert len(effects) == 4
    assert sorted(r["scope"] for r in _shadow_rows(ledger)) == sorted([T1, T2, other])
    assert TE.shadow_repeats() == {"calls": 3, "within_turn": 1, "across_turn": 1}


async def test_no_writer_can_be_replayed_or_refused_in_a_chat_turn(ledger):
    """Clause 4: whatever state the row is in — fresh, settled ok, left
    unknown by a cancel, settled error — a `turn:` claim answers dispatch.
    That is the property that makes the shadow incapable of over-suppressing
    a chat, so it is asserted for every writer and every state."""
    for name in CHAT_WRITERS:
        assert A.side_effecting(name), name
        for state in ("fresh", "ok", "unknown", "error"):
            args = {"n": name, "s": state}
            first = await TE.claim(name, args, T1, CHAT)
            assert first.may_dispatch and first.key, (name, state)
            if state in ("ok", "error"):
                await TE.finish(first.key, "done", state == "error")
            # "unknown": the first call never settles, exactly as a cancel leaves it.
            for _ in range(2):
                again = await TE.claim(name, args, T1, CHAT)
                assert again.may_dispatch, (name, state)
                assert not again.unknown and not again.replay_text, (name, state)
    assert TE.suppressed_total() == 0


async def test_a_chat_call_whose_handler_dies_is_not_refused_next_time(
        monkeypatch, ledger):
    """The item-scope twin of this refuses (test above). A chat's does not."""
    effects: list = []
    _register(monkeypatch, FakeWriter(effects, mode="raise"))
    with pytest.raises(RuntimeError):
        await M.call_tool("fake_writer", dict(ARGS), _chat_meta(T1))
    _register(monkeypatch, FakeWriter(effects))
    result = await M.call_tool("fake_writer", dict(ARGS), _chat_meta(T1))
    assert len(effects) == 2 and not _err(result)
    assert "effect_state" not in _texts(result)


def test_the_worker_contract_and_the_key_are_unchanged():
    """Clause 5: no attempt or run component entered the key."""
    assert list(inspect.signature(TE.effect_key).parameters) == [
        "tool", "arguments", "scope"]
    assert not TE.is_shadow_scope(SCOPE)
    assert TE.shadow_scope(CHAT, "") == "" == TE.shadow_scope("", "t")


def test_a_ledger_file_from_before_the_shadow_gains_the_column(ledger):
    conn = sqlite3.connect(str(ledger))
    conn.executescript(
        "CREATE TABLE tool_effects (effect_key TEXT PRIMARY KEY, tool TEXT NOT NULL,"
        " scope TEXT NOT NULL, session_id TEXT NOT NULL DEFAULT '', status TEXT NOT NULL,"
        " result_digest TEXT NOT NULL DEFAULT '', result_text TEXT NOT NULL DEFAULT '',"
        " result_truncated INTEGER NOT NULL DEFAULT 0, suppress_count INTEGER NOT NULL"
        " DEFAULT 3, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);"
        "INSERT INTO tool_effects (effect_key, tool, scope, status, created_at, updated_at)"
        " VALUES ('k', 'email_send', 'item:x:1', 'ok', 'a', 'a');")
    conn.close()
    assert TE.suppressed_total() == 3
    conn = sqlite3.connect(str(ledger))
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(tool_effects)")}
    finally:
        conn.close()
    assert "call_digest" in cols
    assert TE.shadow_repeats() == {"calls": 0, "within_turn": 0, "across_turn": 0}


def test_the_router_gives_a_chat_turn_a_shadow_scope_and_a_worker_its_item(
        tmp_path, monkeypatch):
    from app.routers import messages as R

    monkeypatch.setattr(R, "SESSIONS_DIR", tmp_path)
    (tmp_path / "worker.json").write_text(json.dumps({"platform": "worker"}))
    (tmp_path / "chat.json").write_text(json.dumps({"platform": "mission-control"}))

    assert R._shadow_effect_scope("chat", "t9", "") == "turn:chat:t9"
    assert R._shadow_effect_scope("missing", "t9", "") == "turn:missing:t9"
    # One RunOptions serves several turns: last turn's shadow is replaced.
    assert R._shadow_effect_scope("chat", "t9", "turn:chat:t8") == "turn:chat:t9"
    # A worker keeps its enforcing item scope, and without one gets nothing.
    assert R._shadow_effect_scope("worker", "t9", SCOPE) == SCOPE
    assert R._shadow_effect_scope("worker", "t9", "") == ""
    src = Path(R.__file__).read_text()
    assert "options.effect_scope = _shadow_effect_scope(" in src


# ── #4236: a file attach is an effect, on the browser's own surface ──────────
#
# Every other node above drives a fake writer, because what they are testing is
# the ledger's bookkeeping and a fake is the honest instrument for that. These
# two nodes need more: `browser_upload_files` arrives with the browser module's
# 13 other tools, and the claim is about a real file landing in a real page. So
# this drives the real handler against real Chromium and asserts the page's own
# `files.length` — the same witness that a page would show if a second file were
# attached twice.
#
# The interesting risk is specific to this tool. The other browser verbs live in
# `REPEAT_EXPECTED`, which exempts a name from the ledger entirely because their
# repeats converge. An attach does not converge: replayed after an item's
# timeout it puts a second recording in the form, and a second upload at the
# publishing site is not a benign repeat. Whether a name lands in that set is
# therefore a ledger question, and it is asked below of the real annotations.

import importlib.util as _ilu
from playwright.async_api import async_playwright as _async_playwright

requires_chromium = pytest.mark.skipif(
    not (Path("/usr/bin/chromium").is_file() and _ilu.find_spec("playwright")),
    reason="needs playwright and /usr/bin/chromium")

UPLOAD_PAGE = (
    "<!doctype html><html><body>"
    "<input id=f type=file multiple style='display:none'>"
    "<script>const f=document.getElementById('f');"
    "f.addEventListener('change',()=>{document.title=f.files.length+':'+Array.from("
    "f.files).map(x=>x.name).join(',');});</script></body></html>"
)
FILES_LEN = "document.getElementById('f').files.length"
ATTACH_ARGS = {"selector": "input[type=file]",
               "paths": ["/tmp/does-not-matter.bin"]}


@pytest.fixture
async def attach_page(tmp_path, monkeypatch):
    """Real Chromium on a page with a hidden file input, wired into `agent_mcp.browser`.

    The input is hidden for the same reason the tool has a `selector` parameter:
    that is the input a real upload control uses. The approved directory is this
    test's own, so an attach here is inside the policy by construction and a
    refusal would be a bug rather than a fixture accident.
    """
    from agent_mcp import browser as bm
    from app.config import CONFIG

    root = tmp_path / "uploads"
    root.mkdir()
    # Pin HOME so the default roots the policy falls back to live under THIS
    # test. Under a TMPDIR inside ~/lloyd-data — what the gate's round data root
    # does — pytest's temp tree is genuinely inside the defaults, and a path
    # meant to be "outside browser.upload_roots" stops being outside it.
    monkeypatch.setenv("HOME", str(tmp_path))
    browser_cfg = dict(CONFIG.get("browser") or {})
    browser_cfg["upload_roots"] = [str(root)]
    monkeypatch.setitem(CONFIG, "browser", browser_cfg)

    pw = await _async_playwright().start()
    chrome = await pw.chromium.launch(
        executable_path="/usr/bin/chromium", headless=True,
        args=["--no-sandbox", "--disable-dev-shm-usage"])
    context = await chrome.new_context()
    page = await context.new_page()

    async def _answer(route):
        await route.fulfill(status=200, body=UPLOAD_PAGE,
                            content_type="text/html; charset=utf-8")

    await page.route("**/*", _answer)
    await page.goto("http://127.0.0.1:45173/upload", wait_until="domcontentloaded")

    async def _page():
        return page

    monkeypatch.setattr(bm, "_context", context)
    monkeypatch.setattr(bm, "_active_page", page)
    monkeypatch.setattr(bm, "_get_page", _page)
    monkeypatch.setattr(bm, "_push_browser_state", lambda tool_name: asyncio.sleep(0))
    base = dict(getattr(M, "_dispatch", None) or {})
    base["browser_upload_files"] = bm
    monkeypatch.setattr(M, "_dispatch", base)
    try:
        yield page, root
    finally:
        await context.close()
        await chrome.close()
        await pw.stop()


@requires_chromium
async def test_one_file_attach_writes_one_row_before_dispatch_and_a_replay_attaches_nothing(
        attach_page, tmp_path, monkeypatch, ledger):
    from agent_mcp import browser as bm

    page, root = attach_page
    probe = root / "recording.bin"
    probe.write_bytes(b"\0" * 4096)
    args = {"selector": "input[type=file]", "paths": [str(probe)]}

    # What the ledger looked like at the moment the handler ran. `claim()` opens
    # the row before dispatch for exactly this reason: the browser attaches the
    # file and then the process dies, and a row written after a successful
    # return would describe nothing.
    seen: list[int] = []
    real = bm._browser_upload_files

    async def _spy(*a, **k):
        seen.append(len(_rows(ledger)))
        return await real(*a, **k)

    monkeypatch.setattr(bm, "_browser_upload_files", _spy)

    first = await M.call_tool("browser_upload_files", args, META)
    assert not _err(first), _texts(first)
    assert seen == [1], f"rows open at dispatch: {seen}"
    assert await page.evaluate(FILES_LEN) == 1, "the file never reached the page"

    rows = _rows(ledger)
    assert len(rows) == 1, rows
    assert rows[0]["tool"] == "browser_upload_files"
    assert rows[0]["scope"] == SCOPE
    assert rows[0]["status"] == "ok"
    assert rows[0]["suppress_count"] == 0

    # The replay: the item re-ran, the pool re-issued the same call, and the
    # page must not gain a second copy of the file.
    # The replay answers with the FIRST call's result plus the #544 line, and
    # `isError` stays False because the original was a success — so the witness
    # that nothing ran again is the handler spy and the page, not a flag.
    second = await M.call_tool("browser_upload_files", args, META)
    assert "already fired" in _texts(second), _texts(second)
    assert await page.evaluate(FILES_LEN) == 1, "the replay attached a second file"
    assert len(seen) == 1, "the replay reached the handler at all"
    after = _rows(ledger)
    assert len(after) == 1 and after[0]["suppress_count"] == 1, after


@requires_chromium
async def test_a_different_file_is_a_different_effect_and_an_unscoped_call_attaches_nothing(
        attach_page, ledger):
    """The guard keys on the arguments, not on the tool name.

    Attaching the next recording is a real second effect and must run; asking for
    the same one again is the repeat that gets suppressed. Both edges matter for
    this tool: name-only suppression would break a multi-file publish, and
    argument-blind firing would re-send the one file that already uploaded.
    """
    page, root = attach_page
    one, two = root / "one.bin", root / "two.bin"
    one.write_bytes(b"a")
    two.write_bytes(b"b")

    nobody = await M.call_tool("browser_upload_files",
                               {"selector": "input[type=file]", "paths": [str(one)]})
    assert _err(nobody) is True, _texts(nobody)
    assert await page.evaluate(FILES_LEN) == 0, "an unscoped call attached a file"
    # No row at all — and here that means the table itself was never opened,
    # because an empty scope takes the call out of the ledger before dispatch.
    assert _rows_or_nothing(ledger) == []

    assert not _err(await M.call_tool(
        "browser_upload_files",
        {"selector": "input[type=file]", "paths": [str(one)]}, META))
    assert await page.evaluate(FILES_LEN) == 1

    # A second attach REPLACES the input's file list — that is what
    # `set_input_files` does — so the witness that a different file ran is the
    # name the page reports, not a count.
    assert not _err(await M.call_tool(
        "browser_upload_files",
        {"selector": "input[type=file]", "paths": [str(two)]}, META))
    assert "two.bin" in await page.title(), await page.title()
    assert [r["status"] for r in _rows(ledger)] == ["ok", "ok"]

    replay = await M.call_tool(
        "browser_upload_files",
        {"selector": "input[type=file]", "paths": [str(one)]}, META)
    assert "already fired" in _texts(replay), _texts(replay)
    assert "one.bin" not in await page.title(), "the repeat re-attached one.bin"


def test_a_file_attach_is_not_exempted_from_the_ledger_by_the_browser_family():
    """`REPEAT_EXPECTED` is where a browser verb goes to be excused.

    Every other `browser_*` name lives there because its repeat converges — a
    re-click lands on the same page. An attach does not converge: it puts a
    second file in the form. If the name is ever added to that set, the ledger
    stops seeing this tool, so the absence is asserted here rather than left to
    the reader of a frozenset.
    """
    assert "browser_click" in A.REPEAT_EXPECTED, "the family is the exempt one"
    assert "browser_upload_files" not in A.REPEAT_EXPECTED
    assert A.side_effecting("browser_upload_files") is True


# ── Edit's batched arm (#4973) ───────────────────────────────────────────────
#
# Priced by scripts/context_cost/edit_granularity.py over 10,870 mutating
# iterations (2026-11-16 → 2026-12-07): 97.45% of them carry exactly one edit,
# and a file takes a mean 3.338 edit iterations to finish. Each of those
# iterations re-sends the whole message leg — the #4924 ledger row measures that
# amplification at mean 26.35 — so the batch arm's whole claim is that six hunks
# cost one iteration instead of six. These tests cross the real MCP dispatch
# (`M.call_tool`, which binds the session from `_meta` and so fires the
# read-before-edit gate) rather than calling `_edit` with a session-less
# `_Mutation`, because a session-less mutation skips the gate entirely and a
# batch that is only correct without the gate proves nothing.

async def _read_first(tmp_path, name="chain.py", text="alpha\n"):
    target = tmp_path / name
    target.write_text(text)
    res = await M.call_tool("Read", {"file_path": str(target)}, meta=META)
    assert not _err(res), res
    return target


async def test_a_batched_edit_applies_each_entry_to_the_image_its_predecessor_left(tmp_path):
    """Two entries naming the same text: entry 2 must match entry 1's output.

    `alpha` → `beta` → `gamma` in one call is the clause: an implementation that
    matched every entry against the bytes on disk would refuse entry 2 with
    'old_string not found', and one that applied them in the other order would
    leave `beta`.
    """
    target = await _read_first(tmp_path)

    res = await M.call_tool("Edit", {
        "file_path": str(target),
        "edits": [
            {"old_string": "alpha", "new_string": "beta"},
            {"old_string": "beta", "new_string": "gamma"},
        ],
    }, meta=META)

    assert not _err(res), res.content[0].text
    assert target.read_text() == "gamma\n"
    out = res.content[0].text
    assert out.startswith(f"Edited {target} (2 replacements)"), out
    assert " across 2 edits" in out, out


async def test_a_batch_with_one_unmatched_entry_writes_nothing_and_names_the_index(tmp_path):
    """All-or-nothing, and the refusal says which slice to retry.

    Entry 1 is applicable and entry 2 is not, so an apply-what-fits policy would
    leave `beta` on disk and answer with a success-looking count. The clause is
    that nothing is written and the error names `edits[1]`, because a model
    holding a six-entry batch cannot otherwise tell which hunk to fix.
    """
    target = await _read_first(tmp_path)

    res = await M.call_tool("Edit", {
        "file_path": str(target),
        "edits": [
            {"old_string": "alpha", "new_string": "beta"},
            {"old_string": "does-not-exist", "new_string": "delta"},
        ],
    }, meta=META)

    assert _err(res), res.content[0].text
    assert target.read_text() == "alpha\n", "a partial batch was written"
    out = res.content[0].text
    assert "edits[1]" in out, out
    assert "old_string not found" in out, out

import os
from agent_mcp import builtin_fs as FS


async def test_a_batch_refuses_whole_when_the_file_changed_under_the_session(tmp_path):
    """The stale-file gate refuses the batch before entry 0, so nothing is written.

    This is the guard `architecture/editing-safeguards.md` prices as an
    intentional turn cost: a writer outside the session (here, a bare
    `write_text`, standing in for the `sed -i` the page names) moves the file, and
    every one of the six hunks must then be re-decided against the new bytes. A
    batch that carried on into entries 2..N after that refusal would re-open the
    silent-revert failure the page exists to prevent, which is the failure #4932
    refuses a diff for.
    """
    import time

    target = await _read_first(tmp_path, text="alpha\n")
    time.sleep(1.1)  # the staleness comparison is mtime-based, like the rest
    target.write_text("alpha and a line nobody wrote through a Read\n")

    res = await M.call_tool("Edit", {
        "file_path": str(target),
        "edits": [
            {"old_string": "alpha", "new_string": "beta"},
            {"old_string": "beta", "new_string": "gamma"},
        ],
    }, meta=META)

    assert _err(res), res.content[0].text
    assert "has not been Read" in res.content[0].text or "changed" in res.content[0].text, (
        res.content[0].text)
    assert target.read_text() == "alpha and a line nobody wrote through a Read\n"


async def test_a_call_carrying_both_the_pair_and_a_batch_is_refused(tmp_path):
    """Two spellings of one ask, so there is no honest precedence to invent.

    Silently preferring one would make the result unpredictable: the file ends up
    either one hunk or the batch, and the model has no way to tell from the
    answer which rule fired.
    """
    target = await _read_first(tmp_path)

    res = await M.call_tool("Edit", {
        "file_path": str(target),
        "old_string": "alpha",
        "new_string": "beta",
        "edits": [{"old_string": "alpha", "new_string": "gamma"}],
    }, meta=META)

    assert _err(res), res.content[0].text
    assert target.read_text() == "alpha\n"
    assert "not both" in res.content[0].text, res.content[0].text


@pytest.mark.parametrize("args", [
    # An `edits` array with nothing in it and no pair to fall back on: the
    # single-pair presence checks are what answer it, so the refusal is the words
    # the tool has always used rather than a success that changed no bytes. And
    # an array whose entry is not an object at all, which has no `old_string` key
    # to match and so cannot be applied to any image.
    {"edits": []},
    {"edits": ["alpha"]},
], ids=["empty-batch", "batch-entry-not-an-object"])
async def test_a_call_carrying_neither_complete_form_is_refused(tmp_path, args):
    target = await _read_first(tmp_path)

    res = await M.call_tool("Edit", {"file_path": str(target), **args}, meta=META)

    assert _err(res), res.content[0].text
    assert target.read_text() == "alpha\n", "a call that asked for nothing wrote"


async def test_a_batch_entry_missing_a_key_names_the_entry_and_the_key(tmp_path):
    """`edits[2].new_string is required`, not a bare `new_string is required`.

    Presence, never truthiness, and inherited per entry: an entry that arrives
    with only `old_string` is the same mistake the single pair already refuses
    (`Edit({"file_path": p, "old_string": "x"})` deleting the matched text and
    answering `Edited … (1 replacement)`), one level in.
    """
    target = await _read_first(tmp_path, text="one\ntwo\nthree\n")

    res = await M.call_tool("Edit", {
        "file_path": str(target),
        "edits": [
            {"old_string": "one", "new_string": "ONE"},
            {"old_string": "two", "new_string": "TWO"},
            {"old_string": "three"},
        ],
    }, meta=META)

    assert _err(res), res.content[0].text
    assert target.read_text() == "one\ntwo\nthree\n", "entries 0-1 were applied anyway"
    out = res.content[0].text
    assert "edits[2].new_string is required" in out, out


async def test_a_batch_entry_that_would_clobber_is_refused_by_index(tmp_path):
    """The multi-match rule is per entry, and so is its refusal.

    Entry 1's `old_string` is unique in the file as it stands and appears twice in
    the image entry 0 left, so the batch stops at index 1 — which is the same
    fact as clause 1 seen from the other side: entries are matched against the
    predecessor's post-image, including when that image is what makes a match
    ambiguous. Without the index the model gets `old_string occurs 2 times` for a
    six-entry call and has to bisect it by hand.
    """
    target = await _read_first(tmp_path, text="alpha\n")

    res = await M.call_tool("Edit", {
        "file_path": str(target),
        "edits": [
            {"old_string": "alpha", "new_string": "dup\ndup"},
            {"old_string": "dup", "new_string": "solo"},
        ],
    }, meta=META)

    assert _err(res), res.content[0].text
    assert target.read_text() == "alpha\n", "the ambiguous entry was applied"
    assert "edits[1]" in res.content[0].text, res.content[0].text
    assert "occurs 2 times" in res.content[0].text, res.content[0].text


async def test_a_successful_batch_leaves_one_read_record_that_the_next_edit_trusts(tmp_path):
    """The record holds the image the LAST entry left, so the next Edit needs no Read.

    Three entries, each leaving a different-sized file. A record written per
    entry, or one captured before the write, would carry an intermediate size, and
    the gate's
    staleness comparison would then refuse the very next Edit on the file this
    tool itself just changed — the cost the page documents is for an external
    writer, not for the tool's own work. This asserts both halves: exactly one
    record key is touched by a batch against one file, and its `(mtime_ns, size)`
    equals the final bytes.
    """
    FS.reset_read_records()
    target = await _read_first(tmp_path, text="a\n")

    res = await M.call_tool("Edit", {
        "file_path": str(target),
        "edits": [
            {"old_string": "a", "new_string": "aa"},
            {"old_string": "aa", "new_string": "aaa"},
            {"old_string": "aaa", "new_string": "SENTINEL"},
        ],
    }, meta=META)
    assert not _err(res), res.content[0].text

    real = os.path.realpath(str(target))
    records = FS._read_records.get(SESSION, {})
    assert list(records) == [real], f"a batch on one file touched {list(records)}"
    st = os.stat(target)
    assert records[real] == (st.st_mtime_ns, st.st_size), (
        "the record holds an intermediate image, not the final one")

    follow = await M.call_tool("Edit", {
        "file_path": str(target), "old_string": "SENTINEL", "new_string": "b",
    }, meta=META)
    assert not _err(follow), follow.content[0].text
    assert "has not been Read" not in follow.content[0].text


async def test_two_batches_on_two_files_leave_one_record_each(tmp_path):
    """Per-file records: a batch spanning work on two files refreshes both, once.

    `file_path` is top-level and required, so one call is one file and a
    multi-file change is two calls. What has to hold is that each file's record is
    its own and that neither batch disturbs the other — otherwise the second
    batch's write would make the first file's record stale and refuse an
    unrelated follow-up edit.
    """
    FS.reset_read_records()
    one = await _read_first(tmp_path, name="one.txt", text="alpha\n")
    two = await _read_first(tmp_path, name="two.txt", text="alpha\n")

    for p in (one, two):
        res = await M.call_tool("Edit", {
            "file_path": str(p),
            "edits": [
                {"old_string": "alpha", "new_string": "beta"},
                {"old_string": "beta", "new_string": "gamma"},
            ],
        }, meta=META)
        assert not _err(res), res.content[0].text

    records = FS._read_records.get(SESSION, {})
    assert sorted(records) == sorted(
        [os.path.realpath(str(one)), os.path.realpath(str(two))]), sorted(records)
    for p in (one, two):
        follow = await M.call_tool("Edit", {
            "file_path": str(p), "old_string": "gamma", "new_string": "delta",
        }, meta=META)
        assert not _err(follow), follow.content[0].text
        assert p.read_text() == "delta\n"


# ── #5220: the append is an effect, the overwrite is not ───────────────────

#: The shape `workers/sources/watch.py` step 3 writes: one dated section added to the
#: watch's own note, through `vault_write`'s append mode.
NOTE = "memory/watch-example/2026-12-14.md"
PRE_IMAGE = "# Watch — example\n\n## Run 1\n- kept 3 urls\n"
SECTION = "\n## Run 2\n- kept 2 urls\n"


@pytest.fixture
def vault_scratch(tmp_path, monkeypatch):
    """The real `vault_write` handler over a scratch vault, reachable through dispatch.

    A stub writer here would prove only that `claim` was consulted; the clause is about
    the section not appearing twice in a file, so the tool that runs has to be the tool
    the worker calls. Same containment as `tests/test_vault_write_append_mode.py`:
    never `~/obsidian`.
    """
    import agent_mcp.vault as V
    from agent_mcp import _change_ledger as CL
    from app import memory_ceiling as MC

    root = tmp_path / "vault"
    root.mkdir()
    monkeypatch.setattr(V, "VAULT", root)
    monkeypatch.setattr(V, "AUDIT_LOG_DIR", tmp_path / "audit")
    monkeypatch.setattr(V, "AUDIT_LOG_FILE", tmp_path / "audit" / "writes.jsonl")
    monkeypatch.setattr(V, "get_bound_session", lambda: "")
    monkeypatch.setattr(V, "_notify_prompt_surface_write", lambda path: None)
    monkeypatch.setattr(CL, "CHANGES_ROOT", tmp_path / "sessions")
    (tmp_path / "sessions").mkdir()
    (tmp_path / "lloyd").mkdir()
    monkeypatch.setattr(MC, "MEMORIES_DIR", tmp_path / "lloyd")
    base = dict(getattr(M, "_dispatch", None) or {})
    base["vault_write"] = V
    monkeypatch.setattr(M, "_dispatch", base)
    (root / NOTE).parent.mkdir(parents=True, exist_ok=True)
    (root / NOTE).write_text(PRE_IMAGE, encoding="utf-8")
    return SimpleNamespace(root=root, mod=V)


async def test_a_requeued_items_identical_append_is_replayed_not_appended_again(
        monkeypatch, ledger, vault_scratch):
    """Clause 2: the second attempt of one item appends once, across the RPC seam.

    The re-run that matters is the pool's: an item cancelled at `max_duration_seconds`
    is requeued and re-runs its whole turn, so attempt 2 re-issues the same
    `vault_write(mode: "append")` — with a NEW `lloyd/call_id`, which is why
    `_APPENDS_BY_CALL`, keyed `(session, call_id)`, cannot catch it. `META` here carries
    no call id at all, the reading `_append_call_key()` returns `None` for, so the only
    thing that can stop the second copy is the effect scope, which IS stable across
    attempts (`workers/pool.py::effect_scope_for` → `item:<source>:<id>`). One
    `tool_effects` row, and the file still holds one section.
    """
    args = {"path": NOTE, "content": SECTION, "mode": "append"}

    first = await M.call_tool("vault_write", dict(args), META)
    assert _err(first) is False, _texts(first)
    assert (vault_scratch.root / NOTE).read_text(encoding="utf-8") == \
        PRE_IMAGE + SECTION

    second = await M.call_tool("vault_write", dict(args), META)
    assert _err(second) is False, _texts(second)
    on_disk = (vault_scratch.root / NOTE).read_text(encoding="utf-8")
    assert on_disk == PRE_IMAGE + SECTION, "the section landed twice"
    assert "already fired in this scope" in _texts(second), (
        "the replay has to say where its answer came from")
    rows = _rows(ledger)
    assert [r["tool"] for r in rows] == ["vault_write"] and len(rows) == 1, rows
    assert rows[0]["status"] == "ok" and rows[0]["suppress_count"] == 1, rows
    assert TE.suppressed_total() == 1

    # Over-suppression is still the failure that bites: the same item, a different
    # section, appends — a new row, and the bytes go on.
    third = await M.call_tool("vault_write",
                             {**args, "content": SECTION + "- kept 1 more\n"}, META)
    assert _err(third) is False, _texts(third)
    assert (vault_scratch.root / NOTE).read_text(encoding="utf-8") == \
        PRE_IMAGE + SECTION + SECTION + "- kept 1 more\n"
    assert len(_rows(ledger)) == 2


async def test_two_vault_write_overwrites_in_one_scope_are_still_not_ledgered(
        monkeypatch, ledger, vault_scratch):
    """Clause 3: the #544 exemption for `Write`-shaped writes did not move.

    A re-run that re-sets a file to the same bytes is the case #544 deliberately leaves
    alone — replaying "File written" over a file that may have moved since is the worse
    failure — so making the classifier read `mode` may only ever ADD the append, never
    extend the ledger to an overwrite. Both spellings are checked: no `mode`, and
    `mode: "overwrite"` explicitly. The second write must actually apply, which is what
    "not ledgered" means at the seam rather than in a unit.
    """
    body_v1 = PRE_IMAGE + "## Replaced by the second attempt\n"
    body_v2 = PRE_IMAGE + "## Replaced by the third attempt\n"

    first = await M.call_tool("vault_write", {"path": NOTE, "content": body_v1}, META)
    assert _err(first) is False, _texts(first)
    second = await M.call_tool("vault_write",
                               {"path": NOTE, "content": body_v2,
                                "mode": "overwrite"}, META)
    assert _err(second) is False, _texts(second)
    assert (vault_scratch.root / NOTE).read_text(encoding="utf-8") == body_v2, (
        "an overwrite was answered from the ledger instead of written")
    assert _rows_or_nothing(ledger) == [], "an overwrite was booked in the ledger"
    assert TE.suppressed_total() == 0
    # `Write` itself: the row #544 was protecting, unchanged by this classifier.
    claim = await TE.claim("Write", {"file_path": "/tmp/x.py", "content": "a"}, SCOPE)
    assert claim.key == "" and claim.may_dispatch
