"""Recording is universal; being watched is a per-job opt-in.

Two axes, and conflating them is the mistake this pins against. Every
background run is *recorded* — a session, a transcript, an event log, for a
few file appends. Being *observed* by the Inner Voice critic costs a
goal-extraction call plus a critique per turn on the PRIMARY at priority 1, in
front of whatever a human is typing, so it is off unless the job asked.

The autonomy half is the interesting one. `run_task` calls `run_query`
directly and installs the #534 authority gate on its own `HookRegistry`, so
the observer has to attach to that same registry rather than replacing it —
`attach_observer_for_turn` creates one only when none exists, which is what
makes passing `task_hooks` work at all. Losing the gate to gain the observer
would be a bad trade made silently.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from app import autonomy


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr("app.sessions_io.SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr("app.event_log.EVENT_LOGS_DIR", tmp_path / "events")
    monkeypatch.setattr("app.event_log.BLOBS_DIR", tmp_path / "events" / "blobs")
    return tmp_path


def _session(store_dir):
    files = sorted((store_dir / "sessions").glob("*.json"))
    assert len(files) == 1
    return json.loads(files[0].read_text())


# ── The per-task switch ────────────────────────────────────────────────

@pytest.fixture
def fleet_off(monkeypatch):
    """`autonomy.inner_voice: false` in the live config, read through
    `app.config.CONFIG` — the loader, not a raw file read, so a canary
    resolves its own overlay rather than production's answer."""
    monkeypatch.setattr("app.config.CONFIG", {"autonomy": {"inner_voice": False}})


def test_frontmatter_beats_the_fleet_default(monkeypatch, fleet_off):
    """A single task can be watched on a fleet that is off, which is the
    whole reason the two levels exist."""
    assert autonomy._task_inner_voice({}) is False
    assert autonomy._task_inner_voice({"inner_voice": True}) is True

    monkeypatch.setattr("app.config.CONFIG", {"autonomy": {"inner_voice": True}})
    assert autonomy._task_inner_voice({}) is True
    # And off on a fleet that is on — the switch has to work both ways or it
    # is a master switch, not a default.
    assert autonomy._task_inner_voice({"inner_voice": False}) is False


def test_a_yaml_string_is_read_as_the_boolean_it_looks_like(fleet_off):
    """Task files go through a graduated parser whose regex fallback yields
    strings. `inner_voice: true` recovered that way must not read as the
    truthy string `"true"` in one path and a bool in the other."""
    assert autonomy._task_inner_voice({"inner_voice": "true"}) is True
    assert autonomy._task_inner_voice({"inner_voice": "false"}) is False
    # Anything else falls through to the fleet default rather than guessing.
    assert autonomy._task_inner_voice({"inner_voice": "maybe"}) is False


def test_the_frontmatter_key_survives_the_degraded_parser():
    """`_parse_task_file` falls back to regex field extraction when the YAML
    is broken, and only listed fields survive. A task whose file needed that
    repair must not silently lose its opt-in.

    This used to grep the field tuple out of app/autonomy.py's source. #1014 moved
    the list into `agent_mcp._shared.AUTONOMY_TASK_FIELDS`, the one list all
    three readers pass, so the assertion is on that constant — the object the
    extractor actually receives — plus that the scheduler still passes it."""
    from agent_mcp._shared import AUTONOMY_TASK_FIELDS

    assert "inner_voice" in AUTONOMY_TASK_FIELDS, \
        "a task file whose YAML is broken would lose its IV opt-in"
    assert "fallback_fields=AUTONOMY_TASK_FIELDS" in open(autonomy.__file__).read(), \
        "the scheduler must pass the shared constant, not a list of its own"


# ── The observer on the direct path ────────────────────────────────────

def _stub(monkeypatch, tmp_path, task, stream):
    captured: dict = {}
    monkeypatch.setattr(autonomy, "_find_task_file", lambda tid: tmp_path / "x.md")
    monkeypatch.setattr(autonomy, "_parse_task_file", lambda p: task)
    monkeypatch.setattr(autonomy, "_load_skill_content", lambda s: "SKILL")
    monkeypatch.setattr(autonomy, "_update_task_field", lambda *a, **k: None)
    monkeypatch.setattr(autonomy, "_append_activity_log", lambda *a, **k: None)
    monkeypatch.setattr(autonomy, "_get_model_env", lambda m: {})
    monkeypatch.setattr(autonomy, "_write_run_record", lambda **kw: None)

    async def _run_query(messages, options):
        captured["options"] = options
        for evt in stream:
            yield evt

    class Opts:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    import app.harness as harness
    import app.harness.mcp_pool as mcp_pool
    monkeypatch.setattr(harness, "run_query", _run_query)
    monkeypatch.setattr(harness, "RunOptions", Opts)
    monkeypatch.setattr(mcp_pool, "DEFAULT_LLOYD_MCP_SERVERS", {}, raising=False)
    monkeypatch.setattr("app.prompt_builder.build_system_prompt", lambda **_kw: "SYS")
    return captured


_DONE = [{"type": "text_delta", "text": "done"},
         {"type": "result", "stop_reason": "stop", "num_turns": 1, "usage": {}}]


def test_an_unwatched_task_creates_an_unwatched_session(store, monkeypatch):
    monkeypatch.setattr(autonomy, "_task_inner_voice", lambda t: False)
    captured = _stub(monkeypatch, store,
                     {"id": 12, "name": "Nightly", "skill_name": "s",
                      "status": "up_next", "timeout_seconds": 300}, _DONE)
    asyncio.run(autonomy.run_task(12))
    assert _session(store)["inner_voice"] is False
    # No observer means no cancel lever, and no lever is better than a knob
    # nothing reads.
    assert getattr(captured["options"], "cancel_event", None) is None


def test_a_watched_task_keeps_its_grant_gate_and_gains_the_observer(
        store, monkeypatch):
    """The load-bearing one. `attach_observer_for_turn` creates a registry
    only if none exists, so passing `run_task`'s own `task_hooks` adds the
    observer to the registry the #534 policy hook is already on. If it
    replaced it, an observed task would be an ungated one."""
    monkeypatch.setattr(autonomy, "_task_inner_voice", lambda t: True)
    captured = _stub(monkeypatch, store,
                     {"id": 13, "name": "Watched", "skill_name": "s",
                      "status": "up_next", "timeout_seconds": 300}, _DONE)

    seen: dict = {}

    async def _attach(**kw):
        seen.update(kw)
        # The real one installs onto `options.hooks`; what matters here is
        # which registry it was handed.
        class _State:
            closed = False
        return _State()

    monkeypatch.setattr(
        "app.routers._messages_inner_voice.attach_observer_for_turn", _attach)
    monkeypatch.setattr(
        "app.routers._messages_inner_voice.close_observer", lambda s: None)

    asyncio.run(autonomy.run_task(13))

    assert _session(store)["inner_voice"] is True
    options = captured["options"]
    # Same registry object, carrying the grant hook `run_task` installed.
    assert seen["options"] is options
    assert options.hooks is not None
    assert options.hooks._pre, "the policy hook is gone from the registry"
    # Ambient, not user: the observer's own gate fires for `ambient` when the
    # session opted in, and there is no user turn here to evaluate.
    assert seen["turn_source"] == "ambient"
    assert seen["producer_source"] == "autonomy"
    # Nobody is reading, so the two levers that exist to reach a human are
    # deliberately absent.
    assert seen.get("enqueue_ambient_callback") is None
    assert seen.get("clarify_callback") is None
    # The cancel lever reaches the loop, or it is a knob nothing reads.
    assert options.cancel_event is seen["cancel_event"]


def test_the_observer_is_closed_however_the_run_ends(store, monkeypatch):
    """A turn that ends any way other than through the `result` event leaves
    non-terminal judgments running against a dead turn."""
    monkeypatch.setattr(autonomy, "_task_inner_voice", lambda t: True)
    _stub(monkeypatch, store,
          {"id": 14, "name": "Boom", "skill_name": "s", "status": "up_next",
           "timeout_seconds": 300}, _DONE)

    closed: list = []

    async def _attach(**kw):
        class _State:
            closed = False
        return _State()

    monkeypatch.setattr(
        "app.routers._messages_inner_voice.attach_observer_for_turn", _attach)
    monkeypatch.setattr(
        "app.routers._messages_inner_voice.close_observer",
        lambda s: closed.append(s))

    async def _boom(messages, options):
        raise RuntimeError("engine went away")
        yield  # pragma: no cover — makes this an async generator

    import app.harness as harness
    monkeypatch.setattr(harness, "run_query", _boom)
    monkeypatch.setattr(autonomy, "_record_failure",
                        _fail_stub := _make_fail_stub())

    out = asyncio.run(autonomy.run_task(14))
    assert out["status"] == "failed"
    assert len(closed) == 1


def _make_fail_stub():
    async def _record(task, task_id, run_id, started_at, started_dt, **kw):
        return {"success": False, "status": "failed", "task_id": task_id}
    return _record


def test_an_observer_that_cannot_attach_does_not_stop_the_run(store, monkeypatch):
    """Watching is not the run. A broken observer costs the second opinion,
    never the work."""
    monkeypatch.setattr(autonomy, "_task_inner_voice", lambda t: True)
    _stub(monkeypatch, store,
          {"id": 15, "name": "Fine", "skill_name": "s", "status": "up_next",
           "timeout_seconds": 300}, _DONE)

    async def _explode(**kw):
        raise RuntimeError("goal extraction is down")

    monkeypatch.setattr(
        "app.routers._messages_inner_voice.attach_observer_for_turn", _explode)
    out = asyncio.run(autonomy.run_task(15))
    assert out["success"] is True


# ── The per-source switch ──────────────────────────────────────────────

def test_a_source_reads_its_switch_from_config(monkeypatch):
    from workers.sources import _common as C

    monkeypatch.setattr(
        "workers.sources.get_sources_config",
        lambda: {"autocode": {"inner_voice": True},
                 "deep-research": {"inner_voice": False},
                 "quiet": {}})
    assert C.source_inner_voice("autocode") is True
    assert C.source_inner_voice("deep-research") is False
    # #1015: a source with no key reads as the fleet default, off. It used to
    # read True, which is how board-steward came to be observed by nobody's
    # decision.
    assert C.source_inner_voice("quiet") is False
    assert C.source_inner_voice("never-heard-of-it") is False
    # The `default` keyword stays, for a caller that means to name one.
    assert C.source_inner_voice("quiet", default=True) is True


def test_an_unreadable_config_resolves_to_off(monkeypatch):
    from workers.sources import _common as C

    def _boom():
        raise RuntimeError("config import failed")

    monkeypatch.setattr("workers.sources.get_sources_config", _boom)
    assert C.source_inner_voice("autocode") is False


def test_an_unkeyed_session_source_gets_an_unobserved_session(monkeypatch, tmp_path,
                                                               worker_turn_post):
    """#1015 clause 2: `inner_voice=None` on a source with no key creates the
    session with both observer flags off.

    `worker_turn_post` is here because the node calls the real
    `run_prompt_in_session` on purpose -- it patches `create_session` to record the flags
    and asserts the created session, so stubbing the runner would test nothing -- and
    #4816's suite-wide guard refuses an unstubbed call that still holds a production
    transport. The fixture takes the transport (`httpx.AsyncClient`), which is the sanctioned
    way to run that function for real: the mint and the flag bookkeeping are the code under
    test, the backend POST is a collaborator.
    """
    import asyncio
    from app import sessions_io
    from workers.sources import _common as C

    monkeypatch.setattr("workers.sources.get_sources_config",
                        lambda: {"quiet": {}})
    made = {}
    real_create = sessions_io.create_session

    class _Stop(Exception):
        pass

    def _create(session_id, **kw):
        kw["sessions_dir"] = tmp_path
        real_create(session_id, **kw)
        made["id"] = session_id
        raise _Stop()

    monkeypatch.setattr(sessions_io, "create_session", _create)
    with pytest.raises(_Stop):
        asyncio.run(C.run_prompt_in_session("hi", title="t", source="quiet",
                                            inner_voice=None, timeout_seconds=5))
    data = json.loads((tmp_path / f"{made['id']}.json").read_text())
    assert data["inner_voice"] is False
    assert data["inner_voice_evaluate_user_turns"] is False


def _session_backed_sources():
    """Every registered source whose module runs a turn through
    `run_prompt_in_session`, discovered from `workers/sources/*.py` — never a
    hand-named list, which is how a sixth observable source (board-steward)
    shipped with no key while the old test still named five."""
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent / "workers" / "sources"
    found = {}
    for path in sorted(root.glob("*.py")):
        if path.name.startswith("_"):
            continue
        tree = ast.parse(path.read_text())
        calls = any(isinstance(n, ast.Call)
                    and getattr(n.func, "attr", getattr(n.func, "id", None))
                    == "run_prompt_in_session"
                    for n in ast.walk(tree))
        if not calls:
            continue
        name = next((n.value.value for n in tree.body
                     if isinstance(n, ast.Assign)
                     and any(getattr(t, "id", None) == "NAME" for t in n.targets)
                     and isinstance(n.value, ast.Constant)), None)
        assert name, f"{path.name} runs a session turn but declares no NAME"
        found[name] = path
    # The out-of-tree half (#5162). Producers that mint a background session
    # from `scripts/` are invisible to the walk above — that is the gap class
    # #1064 closed for platform words and this sweep never closed for
    # observability — so they are DECLARED, in `app/background_sources.py`.
    # The two asserts are what stop the declaration being a wish: the module
    # must exist on disk and the mint it names must be a real `def` in it, so a
    # renamed or deleted mint fails here instead of quietly dropping a source
    # out of the sweep.
    from app.background_sources import OUT_OF_TREE_SOURCES

    for declared, spec in OUT_OF_TREE_SOURCES.items():
        path = _mint_file(spec.mint)
        fn = spec.mint.partition("::")[2]
        tree = ast.parse(path.read_text())
        assert any(isinstance(n, ast.FunctionDef) and n.name == fn
                   for n in ast.walk(tree)), (
            f"{declared}: declares {spec.mint} but {path} has no such def")
        found[declared] = path
    return found


def _mint_file(mint: str):
    """The file behind a declared `path.py::function` mint, resolved off disk.

    No import machinery: `scripts` has no `__init__.py`, so a namespace lookup
    can fail on the very question this has to answer — is the file there.
    """
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    path = root / mint.partition("::")[0]
    assert path.exists(), f"declared mint file {path} is not on disk"
    return path


def _mint_module(mint: str) -> str:
    """The importable module name for a declared `path.py::function` mint."""
    return mint.partition("::")[0][:-3].replace("/", ".")


#: `inner_voice` passed as a call argument with a bare boolean: a caller
#: deciding its own observability. A pool source passes `source_inner_voice(name)`
#: (resolved from `config.yaml`); an out-of-tree mint passes
#: `shipped_inner_voice(name)` (read out of the registry that `config.yaml`'s
#: block is pinned to). Either lookup is a reader; a typed boolean is the thing
#: #1393 ruled out.
_BAKED_SWITCH = __import__("re").compile(r"inner_voice\s*=\s*(True|False)\b")


#: Session-backed sources the observer watches in the shipped config. Off for
#: all of them from cut 1 of senses-not-supervision (2026-09-12) — #874
#: abandoned at iteration 38 on an invented premise, sixteen false repetition
#: fires in a day — and back on for these two on 2026-09-25, after the causes
#: were fixed in Inner Voice rather than by switching it off: the round-id and
#: polling exemptions in the repetition guard (09-11), the terminal-only review
#: that reads the whole trajectory (R2), and the worker note and report-ask
#: rail (`observer._worker_note`, `_apply_decision_guards`).
#: `errand` (2026-12-09, architecture/assistant.md "Errands"): work Alan handed
#: over and will read, observed by his decision when the source was specified.
#: `watch` (2026-12-09) shipped observed: it is judging work Alan asked for, and
#: his rule is that such work runs as a visible, watched session.
OBSERVED_SOURCES = {"autocode", "autotriage", "errand", "watch"}


def test_only_the_named_session_backed_sources_are_observed_in_the_shipped_config():
    """Resolved through `source_inner_voice` against the real config, so a new
    session source with no key fails here rather than opting itself in.
    Recording is untouched either way: every one of these is a real session
    in the Background tab."""
    from workers.sources import _common as C

    sources = _session_backed_sources()
    assert {"autocode", "autotriage", "board-steward"} <= set(sources), sources
    for name in sources:
        assert C.source_inner_voice(name) is (name in OBSERVED_SOURCES), name


def test_no_call_site_bakes_its_own_answer_in():
    """`deep-research` passed `inner_voice=False` as a literal, which is to
    say it was not a setting. One reader, or the config is decoration.

    A regex on `inner_voice=<bare bool>` rather than the old substring test, and
    it had to become one for the out-of-tree half: the grader mint now passes
    `inner_voice=shipped_inner_voice(name)`, which contains the substring and is
    precisely NOT a baked answer — the only way to tell the two apart is to read
    the value. Nothing is loosened for the pool sources on the strength of it:
    the `inner_voice=False` literals under `workers/sources/` are all in
    `_common.py`, which the underscore rule excludes. Verify the swept root:
    `git grep -n "inner_voice=" -- scripts/automod/` names the registry lookups
    and no boolean. Two `inner_voice=False` literals do survive outside this
    sweep, and both are decided rather than missed: `_common.py` is the resolver
    itself, and `scripts/autoresearch/bench_runner_sdk.py` mints through
    `create_session` with the bench-observability ruling #4786 behind its `False`."""
    for name, path in _session_backed_sources().items():
        offenders = [m.group(0) for m in
                     _BAKED_SWITCH.finditer(path.read_text(encoding="utf-8"))]
        assert not offenders, f"{name}: {offenders}"


def test_the_switch_is_ui_mutable_without_dirtying_the_tracked_config(tmp_path,
                                                                     monkeypatch):
    """config.yaml is tracked, and a UI click that rewrote it would leave the
    live tree dirty and stop the self-modification loop — which is the whole
    reason the override file exists."""
    import app.config as cfgmod

    monkeypatch.setattr(cfgmod, "TOOL_OVERRIDES_PATH", tmp_path / "o.yaml")
    (tmp_path / "o.yaml").write_text(
        "workers:\n  sources:\n    autocode:\n      inner_voice: false\n"
        "    not-a-real-source:\n      inner_voice: true\n"
        "    autocode2:\n      enabled: true\n")
    base = {"workers": {"sources": {"autocode": {"inner_voice": True,
                                                 "enabled": True}}}}
    out = cfgmod._merge_tool_overrides(base)
    assert out["workers"]["sources"]["autocode"]["inner_voice"] is False
    # An override may not introduce a source…
    assert "not-a-real-source" not in out["workers"]["sources"]
    # …and only this one key per source is honoured.
    assert out["workers"]["sources"]["autocode"]["enabled"] is True


def test_an_override_may_not_introduce_inner_voice_on_an_unobservable_source(
        tmp_path, monkeypatch):
    """#1464: backlog-cluster's tracked block carries no `inner_voice` key on
    purpose (#1015) — it has no turn to observe, and /api/workers/health
    renders it null. The override file re-added `inner_voice: false`, which
    made the unobservable source read as one that had been switched off.
    The merge must refuse to introduce the key, and the next save must drop
    it from the file."""
    import yaml

    import app.config as cfgmod

    path = tmp_path / "o.yaml"
    monkeypatch.setattr(cfgmod, "TOOL_OVERRIDES_PATH", path)
    path.write_text(
        "workers:\n  sources:\n"
        "    autocode:\n      inner_voice: false\n"
        "    backlog-cluster:\n      inner_voice: false\n")
    base = {"workers": {"sources": {
        "autocode": {"inner_voice": True},
        "backlog-cluster": {"enabled": True, "threshold": 0.75},
    }}}
    out = cfgmod._merge_tool_overrides(base)
    assert "inner_voice" not in out["workers"]["sources"]["backlog-cluster"]
    # A source that does carry the key is still adjustable.
    assert out["workers"]["sources"]["autocode"]["inner_voice"] is False

    monkeypatch.setattr(cfgmod, "CONFIG", out)
    cfgmod.save_tool_overrides()
    saved = yaml.safe_load(path.read_text())
    assert "backlog-cluster" not in saved["workers"]["sources"]
    assert saved["workers"]["sources"]["autocode"] == {"inner_voice": False}


def test_backlog_cluster_tracked_block_has_no_inner_voice_key():
    """The half of #1015's guarantee that config.yaml owns."""
    import yaml

    from app.paths import LLOYD_HOME

    cfg = yaml.safe_load((LLOYD_HOME / "config.yaml").read_text())
    assert "inner_voice" not in cfg["workers"]["sources"]["backlog-cluster"]


# ── #2648: the bench family is hidden by default, opt-in, and counted ─────────


def _bg_dir(tmp_path, *, bench=5, benchmine=3, others=2):
    """A sessions directory with each class present and named the way the writers name it."""
    d = tmp_path / "sessions"
    d.mkdir()
    import json as _json

    def write(sid, source):
        (d / f"{sid}.json").write_text(_json.dumps({
            "session_id": sid, "platform": "worker" if source != "autonomy-task:39"
            else "autonomy", "source": source, "title": f"t {sid}",
            "messages": [{"role": "user", "content": "hi"}],
        }), encoding="utf-8")
    for i in range(bench):
        write(f"20261013_0400{i}_bench_a23a{i}", "bench")
    for i in range(benchmine):
        write(f"20261013_0401{i}_benchmine_a6ed", "bench-mine")
    for i in range(others):
        write(f"20261013_0402{i}_autonomy_3c5d", "autonomy-task:39")
    return d


def test_the_listing_hides_the_bench_family_by_default_and_shows_it_on_request(tmp_path):
    """Clause 2: a grid cannot spend the tab's row window without being asked.

    One day of one detached grid wrote 273 transcripts on 2026-10-07 — more than the
    150 rows the Background tab requests — so a default-on listing let a machine decide
    which runs a human could see. Both names of the family are covered: a rule matching
    `bench` alone would leave the 424 live `bench-mine` transcripts doing exactly what
    the filter exists to stop.
    """
    from app.routers import sessions as SR

    d = _bg_dir(tmp_path)
    hidden = SR._collect_background_sessions(d, 10)
    got = {r["source"] for r in hidden["sessions"]}
    assert got == {"autonomy-task:39"}, sorted(got)

    shown = SR._collect_background_sessions(d, 10, include_bench=True)
    assert {r["source"] for r in shown["sessions"]} == {
        "bench", "bench-mine", "autonomy-task:39"}


def test_the_bench_filter_does_not_move_the_other_rows(tmp_path):
    """`include_bench` decides WHICH class is eligible, not which runs are visible.

    The failure this pins is the plausible-looking fix: a grid's rows pushing the
    non-bench runs out of the window. Same limit, same non-bench rows in both modes,
    and the opt-in only ADDS — so the toggle in the Runs panel cannot hide an incident
    run by asking for trials alongside it.
    """
    from app.routers import sessions as SR

    d = _bg_dir(tmp_path, bench=40, benchmine=20, others=6)
    off = SR._collect_background_sessions(d, 8)
    on = SR._collect_background_sessions(d, 8, include_bench=True)
    non_bench = lambda res: sorted(r["id"] for r in res["sessions"]
                                   if r["source"] not in ("bench", "bench-mine"))
    assert non_bench(off) == non_bench(on), "the opt-in moved a non-bench row"
    assert len(on["sessions"]) >= len(off["sessions"])
    # Additive, so the page can exceed `limit` — the cap is per class (non-bench keeps
    # #1064's `keep`, the opt-in trials are capped at the same `keep`), never a sum.
    # What must never happen is the non-bench half exceeding its own window.
    assert len(off["sessions"]) <= 8 and len(non_bench(on)) <= 8
    assert sum(1 for r in on["sessions"]
               if r["source"] in ("bench", "bench-mine")) <= 8


def test_the_response_reports_how_many_bench_rows_it_hidden(tmp_path):
    """Clause 3: `count: 8` must be distinguishable from `8 rows, 60 of them bench`.

    The count is the server's, and it is a field of its own rather than folded into
    `count` or `total` — those already mean "rows returned" and "what the pass settled"
    to their callers. It is 0 on the request that asked for the trials, because then
    nothing was withheld: a field that stays at 60 after being answered would let a
    caller conclude the panel is still hiding something when it is not.
    """
    from app.routers import sessions as SR

    d = _bg_dir(tmp_path, bench=7, benchmine=5, others=1)
    assert SR._collect_background_sessions(d, 10)["bench_hidden"] == 12
    assert SR._collect_background_sessions(
        d, 10, include_bench=True)["bench_hidden"] == 0
    # The rows it sent are not bench rows, so the count is not a count of the response.
    assert not [r for r in SR._collect_background_sessions(d, 10)["sessions"]
                if r["source"] in ("bench", "bench-mine")]


def test_the_endpoint_passes_the_query_parameter_through(tmp_path, monkeypatch):
    """The HTTP boundary: `?include_bench=true` is what a browser actually sends.

    A parameter the collector honours but the route never forwards is a filter that
    exists only in tests, so this drives the real handler over ASGI.
    """
    import httpx
    from fastapi import FastAPI

    from app.routers import sessions as SR
    d = _bg_dir(tmp_path)
    monkeypatch.setattr(SR, "SESSIONS_DIR", d)
    app = FastAPI()
    app.include_router(SR.router)

    async def go():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://test") as client:
            default = (await client.get(
                "/api/background/sessions?limit=10")).json()
            opted = (await client.get(
                "/api/background/sessions?limit=10&include_bench=true")).json()
            return default, opted
    default, opted = asyncio.run(go())
    assert [r["source"] for r in default["sessions"]] == ["autonomy-task:39"] * 2, (
        "the fixture writes two non-bench runs; both must survive the default page")
    assert default["bench_hidden"] == 8
    assert {r["source"] for r in opted["sessions"]} == {
        "bench", "bench-mine", "autonomy-task:39"}
    assert opted["bench_hidden"] == 0


# ── The out-of-tree mints (#5162) ───────────────────────────────────

def _run_mint(source: str) -> dict:
    """Call one declared mint for real into a tmp dir; hand back its record.

    Running the producer is the point: a dict compared key-for-key against a
    hand-written expectation says what the author thought, while the record a
    mint writes says what the shipped code does.
    """
    import importlib
    import json
    import tempfile
    from pathlib import Path

    from app.background_sources import OUT_OF_TREE_SOURCES

    spec = OUT_OF_TREE_SOURCES[source]
    fn = getattr(importlib.import_module(_mint_module(spec.mint)),
                 spec.mint.partition("::")[2])
    with tempfile.TemporaryDirectory() as td:
        if source == "automod-review":
            sid = fn(Path(td), item_id=0, round_id="SM_PIN", model="primary")
        else:
            sid = fn(Path(td), model="primary")
        path = Path(td) / f"{sid}.json"
        assert path.exists(), f"{source}: {spec.mint} wrote no {path.name}"
        return json.loads(path.read_text(encoding="utf-8"))


def test_an_out_of_tree_mint_ships_the_observability_it_declares():
    """Run each declared producer and compare its record to the declaration.

    These two mint outside `workers/sources/`, so until #5162 no sweep saw them
    and their shipped state was a hand-typed literal compared to nothing. Only
    the observability half is checked here: the platform word and the minted id
    shape are already pinned as a set by `tests/test_session_platform_checks.py`
    (`_scripts_session_minters`), and a second copy of that assertion would
    drift the same way the dicts did.
    """
    from app.background_sources import OUT_OF_TREE_SOURCES

    for source, spec in OUT_OF_TREE_SOURCES.items():
        assert spec.keyed is (source == "automod-review"), (
            f"{source}: keyed={spec.keyed} — only the grader has a "
            f"`workers.sources` block; the canary stays unkeyed so Mission "
            f"Control cannot offer a switch on a probe (#1464)")
        shipped = _run_mint(source)
        assert shipped["inner_voice"] is spec.observed, (
            f"{source} mints inner_voice={shipped['inner_voice']!r} but "
            f"declares observed={spec.observed!r}")


def test_the_declared_name_is_the_name_the_server_stamps():
    """One string per source, not two.

    `automod-review` reaches `/api/workers/health` at all because it is a
    distinct `source` in the queue's run rows and the route unions run-table
    names into its row set — which is how a source that demonstrably drives
    chat-endpoint turns can answer `configured: false, inner_voice: null`. The
    server already had its own literal (`app/routers/automod.py::
    REVIEW_SESSION_SOURCE`, which the backend cannot import from the automod CLI
    package on a chat path); the registry is now the thing it imports, so the
    name the health route reports, the name the mint stamps and the name this
    sweep checks cannot be three different words.
    """
    from app.background_sources import AUTOMOD_REVIEW, OUT_OF_TREE_SOURCES
    from app.routers.automod import REVIEW_SESSION_SOURCE

    assert AUTOMOD_REVIEW == "automod-review"
    assert set(OUT_OF_TREE_SOURCES) == {AUTOMOD_REVIEW, "canary"}
    assert REVIEW_SESSION_SOURCE == AUTOMOD_REVIEW
    # …and the grader mint stamps that same word on the session it writes.
    assert _run_mint(AUTOMOD_REVIEW)["source"] == REVIEW_SESSION_SOURCE


def test_the_declared_config_value_is_the_value_the_grader_mints():
    """Declared state and shipped state, read out of both files and compared.

    The grader's mint does NOT consult `config.yaml`. Its only reader,
    `workers.sources._common.source_inner_voice`, imports `app.paths`, and
    importing that inside the gate process is the exact isolation
    `scripts/automod/review.py::write_session` exists to keep. So the block is not
    wired to the mint, it is PINNED to it — the same guarantee, with a test where
    the import cannot go: read the record the shipped mint really writes, read the
    `workers.sources.automod-review` block out of the tracked config, and require
    the two to agree. Flipping one side without the other reddens this node, which
    is what the caller-baked literal used to make impossible.

    The agreed answer is `False`, and False for the reason it has always been
    False: an unattended gate turn ships unobserved. Opting the grader in is now a
    two-file act — `OUT_OF_TREE_SOURCES["automod-review"].observed` and the block
    in `config.yaml` — and this node refuses the one-file version.

    `canary` and `queue-maintenance` are the other half of the clause, and neither
    may carry an `inner_voice` key. The canary is a gate probe whose whole value is
    that it fails if and only if the build is broken; a switch on it is the #1464
    decoy shape. `queue-maintenance` runs no agent turn at all — it lives in
    `workers/maintenance.py`, and `/api/workers/health` reports its `session_ids`
    empty — so a key on it would mean nothing while reading like a decision. Its
    null is the honest answer, and this node is what keeps it null.
    """
    import yaml

    from app.paths import LLOYD_HOME

    cfg = yaml.safe_load((LLOYD_HOME / "config.yaml").read_text(encoding="utf-8"))
    sources = cfg["workers"]["sources"]
    declared = sources["automod-review"]["inner_voice"]
    assert declared is False, f"shipped block says {declared!r}, not False"
    assert _run_mint("automod-review")["inner_voice"] is declared, (
        "config.yaml and the grader mint disagree on observability")
    for name in ("canary", "queue-maintenance"):
        block = sources.get(name) or {}
        assert "inner_voice" not in block, f"{name} declares an observability key"


def test_a_new_scripts_producer_that_drives_a_turn_must_be_declared():
    """The declaration's own completeness check, over the root the sweep can't.

    `workers/sources/*.py` is discovered from the filesystem, so a pool source
    cannot escape the rule; a producer in `scripts/` could, and did. This walks
    `scripts/**/*.py` for the two signals that make something a background
    session source — it mints a session record and it drives a turn on the chat
    endpoint — and requires each to be declared. A third such module joins the
    sweep the day it is added, which is the property the pool half always had.

    Deliberately scoped to `scripts/`: `agent_mcp/discord_bot.py` also posts to
    `/api/message/stream`, but it is a user channel adapting someone's message,
    not an unattended producer, and `eval/measure_session_io_stalls.py` writes
    synthetic fixtures for a bench. Both were checked for this round and neither
    has an observability setting to declare (#4786 closed bench observation).
    """
    import subprocess

    from app.background_sources import OUT_OF_TREE_SOURCES

    root = __import__("pathlib").Path(__file__).resolve().parent.parent
    posted = set(subprocess.run(
        ["git", "grep", "-l", "/api/message/stream", "--", "scripts/"],
        cwd=root, capture_output=True, text=True).stdout.split())
    minting = {p for p in posted
               if "session_record(" in (root / p).read_text(encoding="utf-8")}
    declared = {str(_mint_file(spec.mint).relative_to(root))
                for spec in OUT_OF_TREE_SOURCES.values()}
    assert minting == declared, (
        f"out-of-tree producers on disk {sorted(minting)} are not the declared set "
        f"{sorted(declared)} — a new module that drives a turn is undeclared, or "
        f"one that stopped driving it is still declared")


def test_the_sweep_sees_the_producers_that_live_outside_workers_sources():
    """The gap this item was filed for, closed as a set membership.

    `_session_backed_sources` used to answer "which sources run a turn in a
    session" by AST-walking `workers/sources/*.py` and nothing else. Both
    out-of-tree producers run real turns on the chat endpoint
    (`scripts/automod/review.py::_grade_once` POSTs `/api/message/stream` with a
    `grant_scope`, and the canary probe posts one too), and neither was in the
    walked root — measured at base `5875dd132` by importing this very module from
    a pristine copy of that commit: the swept set came back as nine names,
    `arch-review, autocode, autotriage, board-steward, deep-research, errand,
    owed-check, watch, youtube-digest`, with neither of them among them. So a new
    platform word, a renamed mint, or somebody opting the grader into observation
    reddened nothing.

    They are in the swept set now, through one registry module that is NOT under
    `workers/sources/` — `app/background_sources.py` — and the second assert is
    what stops that module becoming a second place to spell the grader's name:
    the swept key for the review producer is the same string the backend reports
    (`app/routers/automod.py::REVIEW_SESSION_SOURCE`), which is itself an alias of
    the registry's constant rather than a copy of it.
    """
    from pathlib import Path

    from app.background_sources import AUTOMOD_REVIEW, CANARY, OUT_OF_TREE_SOURCES
    from app.routers.automod import REVIEW_SESSION_SOURCE

    swept = _session_backed_sources()
    assert {AUTOMOD_REVIEW, CANARY} <= set(swept), (
        f"the sweep still does not see the out-of-tree producers: swept {sorted(swept)}")
    root = Path(__file__).resolve().parent.parent
    registry = root / "app" / "background_sources.py"
    assert registry.exists(), "the registry module is gone"
    assert registry.relative_to(root).parts[:2] != ("workers", "sources"), (
        "the registry has to sit outside the walked root, or the walk and the "
        "declaration become one mechanism and neither catches the other")
    # The swept entries name the mints themselves, in `scripts/` — the files a
    # walk over `workers/sources/*.py` never opens, which is the whole gap.
    assert swept[AUTOMOD_REVIEW] == root / "scripts" / "automod" / "review.py", swept
    assert swept[CANARY] == root / "scripts" / "automod" / "canary_smoke.py", swept
    # One spelling of the grader's name, shared with the backend's report.
    assert REVIEW_SESSION_SOURCE == AUTOMOD_REVIEW == "automod-review"
    assert set(OUT_OF_TREE_SOURCES) == {AUTOMOD_REVIEW, CANARY}
