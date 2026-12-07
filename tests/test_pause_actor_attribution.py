"""#2655 — every pause call site names its actor, so the journal says who held the fleet.

The sink landed first. `3b438c45` (#2615) put `actor` on the route, carried it into
`WorkerPool.pause`, and had `_journal_pause` append it to `pause_journal`, with
`PAUSE_ACTOR_DEFAULT = "unattributed"` documented as a NAME and not a sentinel. The
store has been saying out loud, on every row, that nobody was passed: on 2026-10-13
`sqlite3 ~/lloyd-data/workers.db "SELECT COUNT(*), SUM(actor='unattributed') FROM pause_journal"`
answered `4|4`, and two of those four rows are `holder_kind = machine`, so even after
#2498 gave a hold its KIND nothing said which process took it.

What was missing is entirely caller-side, and it crosses two boundaries this file has
to reach rather than assert around:

  * the browser — `web/src/api.ts` builds the click's bytes with `JSON.stringify`, and
    vitest stubs `fetch`, so pytest is the only side that can open a socket. The node
    below therefore reads the actor out of the SHIPPED client, rebuilds the bytes
    `JSON.stringify` puts on the wire, and POSTs them at the real route — the seam
    `tests/test_system_revoke_confirm.py` crosses for a revoke.
  * the harnesses — `eval/run_context_rot_eval.py` and `scripts/replay_run_state.py`
    hold the fleet over HTTP from their own processes, so the bytes under test are the
    ones their real code sends, captured off a recording transport and replayed here.
  * the guardian — `agent-services/guardian/guardian.py` posts its pause with
    `urllib.request` from its own systemd unit, so its bytes are captured off a faked
    `urlopen` and replayed here the same way (#2846).

`holder_kind` is deliberately not touched by this change: `person` is the safe default
because it is never auto-released (the 20 h 52 m hold of 2026-10-09 is the reason), so
an unnamed caller still gets a person's hold and still journals `unattributed` — the
half this file cannot pin, because every caller in it names itself, is pinned in
`tests/test_workers_router.py`.

The scan in `test_no_pause_post_a_contracted_machine_caller_omits_the_actor` covers the
three modules whose pause path this item names. It is not the whole corpus, and it
deliberately does not read the guardian: `eval/persistence_arms.py::sync_resume` posts a
bare `{"paused": false}` on purpose, as a last resort with no hold of its own to
attribute, and the guardian's two tripwires post a pause that takes the OPPOSITE half of
this file's rule — a name and NO `holder_kind`, because a trip's hold must never be
auto-released. That is #2846, and its nodes are below the divider rather than inside the
scan, which would demand from the guardian a `holder_kind` that would resume dispatch
mid-incident.

#2846 is the last of the three: the guardian's shared `_pause_workers` helper posted
`{"paused": true}` with no name and journalled `unattributed` for both trips. It now
takes the actor as a required argument and each tripwire names its own trip, so
`VAULT_TRIP_ACTOR` and `DATA_TRIP_ACTOR` are covered by the same rule the console and the
harnesses are — with the one exception that they send no kind.
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import json
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import httpx

import app.routers.workers as router

ROOT = Path(__file__).resolve().parents[1]
WEB_API = "web/src/api.ts"
PAUSE_URL = "/api/workers/pause"

#: The literal `workers/pool.py` journals for a caller that names nobody. Imported
#: rather than retyped so this file cannot pass while the default it is arguing about
#: has moved out from under it.
from workers.pool import PAUSE_ACTOR_DEFAULT  # noqa: E402


# ── the two sides of the seam, both real ──────────────────────────────────────


def _route_client(monkeypatch, tmp_path: Path, *, db: str = "workers.db"):
    """A client whose pool is a real `WorkerPool` over a real `WorkQueue`.

    The claim under test ends in a row that queue writes, so a stub pool would pin
    nothing: `actor` is dropped, defaulted and journalled inside the pool. `db` is a
    parameter because a control that shares a database with its subject reads the
    subject's rows back as its own — every node here that needs a clean journal asks
    for its own file.
    """
    from workers.pool import WorkerPool
    from workers.queue import WorkQueue

    queue = WorkQueue(tmp_path / db)
    pool = WorkerPool(queue, slots=1)
    monkeypatch.setattr(router, "get_pool", lambda: pool)

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(router.router)
    return TestClient(app), pool


def _journal(pool) -> list[tuple[str, str, str]]:
    """Every hold-journal row behind a pool, oldest first."""
    with sqlite3.connect(str(pool.queue.db_path)) as conn:
        return conn.execute(
            "SELECT value, holder_kind, actor FROM pause_journal ORDER BY id"
        ).fetchall()


def _post_raw(client, body: dict, content_type: str = "application/json"):
    """Send a body as BYTES, so what arrives is what a caller serialised.

    `json=` would let httpx re-serialise and re-key the dict, which is the difference
    between testing this route and testing what the client actually puts on the wire.
    """
    return client.post(
        PAUSE_URL,
        content=json.dumps(body, separators=(",", ":")).encode(),
        headers={"content-type": content_type})


def _load(rel_path: str, name: str):
    """One harness module, from THIS tree — the same loader
    `tests/test_context_rot_eval.py` uses, so a rename fails here too."""
    path = ROOT / rel_path
    assert path.is_file(), f"{rel_path} is not a file — the harness moved"
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _pause_stub():
    """`/api/workers/status` and `/api/workers/pause`, plus what was POSTed to them.

    Stateful on purpose: `PoolPause` re-reads status on the way in and again on the
    way out, so a stub that always answers "not paused" would have it resume a hold it
    never took and the capture would be a fiction.
    """
    posted: list[dict] = []
    state = {"paused": False, "paused_by": []}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/workers/status":
            return httpx.Response(200, json={"pool": dict(state)})
        if request.url.path == PAUSE_URL:
            body = json.loads(request.content)
            posted.append(body)
            state["paused"] = bool(body.get("paused"))
            state["paused_by"] = ["operator"] if state["paused"] else []
            return httpx.Response(200, json={"paused": state["paused"],
                                             "paused_by": state["paused_by"]})
        return httpx.Response(404)

    return posted, handler


def _assert_names_a_holder(actor, where: str) -> str:
    """An actor is a non-empty name that is not the default.

    The value that answered "who held the fleet" through the 2026-10-11..12 holds was
    the string `0`, so "present" is not enough: it has to be a name, and a name that
    is `unattributed` is the store's own word for "nobody sent one".
    """
    assert isinstance(actor, str), f"{where} sent actor={actor!r}, not a string"
    assert actor.strip(), f"{where} sent a blank actor — that is naming nobody"
    assert actor != PAUSE_ACTOR_DEFAULT, (
        f"{where} sent the default {PAUSE_ACTOR_DEFAULT!r} as if it were a name")
    return actor


def _replay_at_the_route(client, pool, bodies: list[dict], expected_actor: str) -> None:
    """POST captured bytes at the real route and read the names back out of the journal.

    This is the assertion the two suites leave to each other: the harness's bytes
    arriving, and the row the pool writes for them.
    """
    for body in bodies:
        res = _post_raw(client, body)
        assert res.status_code == 200, res.text
    rows = _journal(pool)
    assert [r[0] for r in rows] == ["1", "0"], (
        f"the captured bodies did not take and lift one hold each: {rows}")
    assert [r[2] for r in rows] == [expected_actor, expected_actor], (
        f"the journal did not keep the name the caller sent: {rows}")


# ── clause 1: the click ───────────────────────────────────────────────────────


def _tracked(rel_path: str) -> str:
    """A repo file, having proved git tracks it and that it has bytes."""
    path = ROOT / rel_path
    assert path.is_file(), f"{rel_path} is not a file — it moved"
    assert path.stat().st_size > 0, f"{rel_path} is empty — nothing to read"
    tracked = subprocess.run(["git", "-C", str(ROOT), "ls-files", "--error-unmatch",
                              rel_path], capture_output=True, text=True)
    assert tracked.returncode == 0, f"{rel_path} is not tracked: {tracked.stderr.strip()}"
    return path.read_text(encoding="utf-8")


def _api_method(rel_path: str, name: str) -> str:
    """One `api` object member, sliced to the next one — so an assertion cannot be
    satisfied by a field another method sends."""
    text = _tracked(rel_path)
    start = re.search(rf"^  {re.escape(name)}:", text, re.M)
    assert start, f"{name} is gone from {rel_path} — the client layer moved"
    nxt = re.search(r"^  [A-Za-z_$][\w$]*:", text[start.end():], re.M)
    return text[start.start():start.end() + (nxt.start() if nxt else len(text))]


def _stringified_body(method_src: str) -> list[tuple[str, str]]:
    """`JSON.stringify`'s object literal as an ordered [(key, value-expression)] list.

    Read rather than hardcoded: a client that renames the field has to change the bytes
    under test, instead of this file asserting on a name the browser stopped sending.
    """
    m = re.search(r"body:\s*JSON\.stringify\(\s*\{([^{}]*)\}\s*\)", method_src)
    assert m, f"the pause client sends no JSON.stringify body: {method_src!r}"
    out: list[tuple[str, str]] = []
    for part in m.group(1).split(","):
        part = part.strip()
        if not part:
            continue
        if ":" in part:
            key, value = part.split(":", 1)
            out.append((key.strip(), value.strip()))
        else:
            out.append((part, part))  # ES6 shorthand: the value is the parameter
    assert out, f"the pause client's body literal is empty: {method_src!r}"
    return out


def _wire_bytes(method_src: str, paused: bool = True) -> tuple[dict, str]:
    """The body the shipped client builds, and its Content-Type, as a browser sends them."""
    fields = _stringified_body(method_src)
    param = re.search(rf"{r'workersPause'}:\s*\(\s*([A-Za-z_$][\w$]*)\s*:\s*boolean",
                      method_src)
    assert param, f"cannot read workersPause's own parameter out of: {method_src!r}"
    body: dict[str, object] = {}
    for key, value in fields:
        if key == param.group(1):
            body[key] = paused
            continue
        assert key == "actor", f"an unexpected field in the pause body: {key}={value!r}"
        lit = re.fullmatch(r"'([^']*)'|\"([^\"]*)\"", value)
        assert lit, f"actor is not a string literal the browser can send: {value!r}"
        body[key] = lit.group(1) if lit.group(1) is not None else lit.group(2)
    assert param.group(1) in body, f"the body does not carry {param.group(1)!r}: {fields}"
    media = re.search(r"'Content-Type':\s*'([^']+)'", method_src)
    assert media, f"the pause client sets no Content-Type: {method_src!r}"
    return body, media.group(1)


def test_the_pause_the_console_builds_journals_the_console(monkeypatch, tmp_path):
    """Clause 1: the exact bytes `workersPause` builds name the console, and the journal
    keeps that name.

    Neither suite could reach this alone. Vitest stubs `fetch` and never opens a socket;
    pytest drives `app/routers/workers.py` and never reads `web/src/api.ts`, so
    "the Pause button on the Workers page says who pressed it" sat in the gap. The actor
    is read out of the shipped client, turned into the bytes `JSON.stringify` puts on the
    wire, and POSTed at the real route over a real pool.

    The control is the body this client built before #2655 — `{"paused":true}`, with no
    actor — which must still journal `unattributed` on its own pool. Without it, the
    first assertion could be satisfied by a server that invented a name for every pause.
    """
    method = _api_method(WEB_API, "workersPause")
    body, content_type = _wire_bytes(method)
    actor = _assert_names_a_holder(body.get("actor"), "web/src/api.ts workersPause")
    assert re.search(r"mission.?control", actor, re.I), (
        f"the click names {actor!r}, which is not the console the click came from")

    client, pool = _route_client(monkeypatch, tmp_path)
    res = _post_raw(client, body, content_type)
    assert res.status_code == 200, res.text
    assert res.json()["paused"] is True, res.json()
    assert _journal(pool) == [("1", "person", actor)], (
        "a click must be a person's hold, and it must carry the name the client sent")

    # The control: the pre-#2655 bytes, on a database of their own.
    client2, pool2 = _route_client(monkeypatch, tmp_path, db="unnamed.db")
    res2 = _post_raw(client2, {"paused": True}, content_type)
    assert res2.status_code == 200, res2.text
    assert _journal(pool2) == [("1", "person", PAUSE_ACTOR_DEFAULT)], (
        "a caller that names nobody must still be journalled as unnamed, or the name "
        "above says nothing about who sent it")


# ── clause 2: the machine harnesses ───────────────────────────────────────────


def test_the_eval_measurement_window_names_itself_on_every_pause_it_posts(
        monkeypatch, tmp_path):
    """Clause 2, executed: the bytes the eval window's own code sends, replayed at the
    route, journalling that name on the take AND the lift.

    The hold is taken by `PoolPause`, which is shared machinery —
    `eval/persistence_arms.py::PersistenceHold` subclasses it for the persistence,
    kv-dtype and egress windows — so the capture below is what ALL of them post. What
    is captured is everything the run sends: the take, the lift, and any lease beat that
    fires while the process is alive.
    """
    E = _load("eval/run_context_rot_eval.py", "run_context_rot_eval_2655")
    posted, handler = _pause_stub()

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            async with E.PoolPause("http://be", c):
                pass
    asyncio.run(go())

    assert posted, "PoolPause posted no pause at all — the capture proves nothing"
    assert [b["paused"] for b in posted] == [True, False], (
        f"expected one take and one lift, got {posted}")
    actors = {_assert_names_a_holder(b.get("actor"), "PoolPause._post")
              for b in posted}
    assert len(actors) == 1, f"a take and a lift named different holders: {actors}"
    assert all(b.get("holder_kind") == "machine" for b in posted), (
        f"an eval window is a machine holder (#2498): {posted}")

    actor = actors.pop()
    client, pool = _route_client(monkeypatch, tmp_path)
    _replay_at_the_route(client, pool, posted, actor)


def test_the_context_rot_run_names_its_own_run_not_just_the_window_family():
    """Clause 2's "says WHICH harness": the rot run passes its own name, and the shared
    default stays the honest generic.

    `PoolPause` is used by four measurement windows. Hardcoding one run's name as the
    shared default would journal a kv-dtype hold as a context-rot hold — an invented
    attribution, which is worse than the `unattributed` #2615 retired. So the default
    names the family and the run overrides it at its one construction site. Two things
    can break that and both are asserted: the constant, and the pass.
    """
    E = _load("eval/run_context_rot_eval.py", "run_context_rot_eval_2655b")
    generic = _assert_names_a_holder(E.PoolPause("http://be", None).actor,
                                     "PoolPause's default actor")
    specific = _assert_names_a_holder(getattr(E, "POOL_HOLD_ACTOR", None),
                                      "run_context_rot_eval.POOL_HOLD_ACTOR")
    assert specific != generic, (
        f"the run's name is the shared default {generic!r}, so a machine row still "
        "cannot tell which window held the fleet")
    assert re.search(r"context.?rot", specific, re.I), (
        f"the context-rot run journals {specific!r}, which does not name it")

    src = _tracked("eval/run_context_rot_eval.py")
    site = re.search(r"PoolPause\(\s*args\.backend,\s*client[^)]*\)", src, re.S)
    assert site, "the run's own PoolPause construction site is gone — re-read this node"
    assert "actor=" in site.group(0), (
        f"the rot run builds its hold without naming itself: {site.group(0)!r}")


def test_the_replay_harness_names_itself_on_every_pause_it_posts(monkeypatch, tmp_path):
    """Clause 2, executed on the other harness: `set_pool_paused`'s real bytes.

    The function builds its own `httpx.AsyncClient`, so the patch is the transport
    rather than the client — the call site, the body dict and the serialiser are the
    shipped ones. A lease keeper and a resume both go through here, so if the actor
    were only added to the take this would catch it.
    """
    R = _load("scripts/replay_run_state.py", "replay_run_state_2655")
    posted, handler = _pause_stub()
    real_client = httpx.AsyncClient

    def build(**kw):
        kw.setdefault("transport", httpx.MockTransport(handler))
        return real_client(**kw)

    monkeypatch.setattr(R.httpx, "AsyncClient", build)
    take = asyncio.run(R.set_pool_paused(True))
    lift = asyncio.run(R.set_pool_paused(False))
    assert "failed" not in take and "failed" not in lift, (
        f"the harness swallowed its own error, so the capture is empty: {take} / {lift}")

    assert [b["paused"] for b in posted] == [True, False], (
        f"expected one take and one lift, got {posted}")
    for body in posted:
        actor = _assert_names_a_holder(body.get("actor"), "set_pool_paused")
        assert body.get("holder_kind") == "machine", (
            f"a replay harness is a machine holder (#2498): {body}")

    client, pool = _route_client(monkeypatch, tmp_path)
    _replay_at_the_route(client, pool, posted, actor)


def test_a_window_that_borrows_another_harnesses_pause_names_itself_too():
    """`eval/run_scratchpad_ab.py` takes its hold through `set_pool_paused`, whose
    default names the REPLAY harness. Inheriting that default would journal a
    scratchpad A/B hold as a replay hold — a name, but the wrong one, which is the
    failure mode #2615's whole docstring warns about.

    Source-level, because reaching this call site means running a full A/B against the
    live engine: both of its calls (the take and the resume) must pass `actor=`.
    """
    src = _tracked("eval/run_scratchpad_ab.py")
    calls = [n for n in ast.walk(ast.parse(src))
             if isinstance(n, ast.Call)
             and getattr(n.func, "id", None) == "set_pool_paused"]
    assert len(calls) == 2, (
        f"expected the take and the resume, found {len(calls)} set_pool_paused call(s) "
        "— re-read this node against the current file")
    actors = []
    for call in calls:
        kw = next((k for k in call.keywords if k.arg == "actor"), None)
        assert kw is not None, (
            f"{call.lineno}: it borrows a pause whose default names another harness")
        assert isinstance(kw.value, ast.Name), (
            f"{call.lineno}: actor must be the module's own named constant, not an "
            "inline string that can silently agree with the replay's")
        name = kw.value.id
        value = ast.literal_eval(
            next(n.value for n in ast.walk(ast.parse(src))
                 if isinstance(n, ast.Assign)
                 for t in n.targets
                 if isinstance(t, ast.Name) and t.id == name))
        actors.append(_assert_names_a_holder(value, f"run_scratchpad_ab.{name}"))
    assert set(actors) == {actors[0]}, f"its take and lift named different holders: {actors}"
    assert "replay" not in actors[0], (
        f"it journaled the harness it borrowed, not itself: {actors[0]!r}")


def test_no_pause_post_a_contracted_machine_caller_omits_the_actor():
    """Clause 2's "no request either function sends omits actor", structurally.

    The two executed nodes above prove the two paths they ran. This one is the guard
    against the third path somebody adds next quarter: every POST to the pause route in
    these modules must carry the key, whatever its body dict otherwise looks like. GETs
    are not bodies, so they are excluded by the verb rather than by a skip.
    """
    scanned = ("eval/run_context_rot_eval.py", "scripts/replay_run_state.py")
    found = 0
    for rel in scanned:
        src = _tracked(rel)
        for node in ast.walk(ast.parse(src)):
            if not isinstance(node, ast.Call):
                continue
            fname = (node.func.attr if isinstance(node.func, ast.Attribute)
                     else getattr(node.func, "id", ""))
            seg = ast.get_source_segment(src, node) or ""
            if "post" not in fname.lower() or PAUSE_URL not in seg:
                continue
            found += 1
            kw = next((k for k in node.keywords if k.arg in ("json", "data", "content")),
                      None)
            assert kw is not None, f"{rel}:{node.lineno} posts a pause with no body"
            assert isinstance(kw.value, ast.Dict), (
                f"{rel}:{node.lineno} builds its pause body somewhere this test cannot "
                "read — update this node rather than deleting it")
            keys = {k.value: v for k, v in zip(kw.value.keys, kw.value.values)
                    if isinstance(k, ast.Constant)}
            assert "actor" in keys, f"{rel}:{node.lineno} sends a pause with no actor"
            value = keys["actor"]
            if isinstance(value, ast.Constant):
                assert isinstance(value.value, str) and value.value.strip(), (
                    f"{rel}:{node.lineno} sends actor={value.value!r}")
            assert "holder_kind" in keys, (
                f"{rel}:{node.lineno} holds the fleet without saying what kind it is")
    assert found >= 2, (
        f"only {found} pause POST(s) found across {scanned} — the harnesses moved, and "
        "this node must be re-read against where they went")


# ── #2846: the guardian's two tripwires ──────────────────────────────────────
#
# The two pauses this file could not reach: `agent-services/guardian/guardian.py`
# posts with `urllib.request` from its own systemd unit, so nothing here had ever
# seen its bytes. It shared one helper between the vault tripwire and the data-root
# tripwire and the helper named NEITHER, so a mass deletion and an eaten data root
# both journalled `unattributed` — the one row a future incident would add.

GUARDIAN_REL = "agent-services/guardian/guardian.py"
GUARDIAN_DIR = ROOT / "agent-services" / "guardian"


def _guardian_module():
    """The guardian, imported the way the suite already imports it
    (`tests/test_guardian_vaultwatch.py:26-31`).

    Lazily and under its real name on purpose: `guardian.py` puts its own directory
    on `sys.path` to reach `policy`, so loading a second copy under a synthetic name
    would put a second `policy` in `sys.modules` and a node patching the guardian's
    `policy.GUARDIAN_STATE` would be patching a module the code never reads. Which is
    also why the pause sink's two inputs (#3154) have to be steered through the
    environment or through a copy of this file, never by a patch on this module's
    globals.
    """
    assert GUARDIAN_DIR.is_dir(), f"{GUARDIAN_DIR} is gone — the guardian moved"
    if str(GUARDIAN_DIR) not in sys.path:
        sys.path.insert(0, str(GUARDIAN_DIR))
    import guardian
    return guardian


class _FakedHTTPResponse:
    """The answer the backend gives a pause: `_pause_workers` reads `.status` off it."""

    def __init__(self, status: int = 200):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _post_bytes(client, raw: bytes, content_type: str = "application/json"):
    """A caller's serialised bytes, unopened and un-re-keyed, at the real route."""
    return client.post(PAUSE_URL, content=raw, headers={"content-type": content_type})


def _watchdog_shape(monkeypatch, tmp_path: Path, name: str):
    """Load a real copy of `guardian.py` as the promoted watchdog and return it.

    Writes the copy into `<tmp_path>/<name>/bin/` — the one directory
    `guardian-stage.sh` promotes into and the directory `lloyd-guardian.service`'s
    `ExecStart` runs from — points `policy.GUARDIAN_STATE` at that state dir, registers
    the copy under `sys.modules["guardian"]`, and hands back the copy module. Run the
    copy's OWN `Guardian` off it: the ownership check compares the calling module's
    `__file__` with the module `import guardian` answers to, and both are the copy only
    if the method itself is the copy's.

    Two of the check's inputs are real and neither verdict is stubbed: the module came
    from a file under a `bin/` inside the state dir it resolves, and it is the module
    `import guardian` answers to. What is not real is that this pytest process is the
    deployed watchdog — it cannot be, and `tests/test_guardian_pause_owner.py` crosses
    that actual boundary with a subprocess. What is never stubbed is the verdict: a copy
    that does not sit under `bin/` is refused by the same call with nothing set at all.

    A helper that left the copy a NON-owner would capture zero requests here, and every
    node in this file would report a green that means "refused", not "posted the right
    body" — clause 4's whole claim is that the deployed shape still pauses the fleet.
    """
    import importlib.util

    state = tmp_path / name
    bin_dir = state / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    copy_path = bin_dir / "guardian.py"
    copy_path.write_bytes(GUARDIAN_DIR.joinpath("guardian.py").read_bytes())
    spec = importlib.util.spec_from_file_location("guardian", copy_path)
    assert spec is not None and spec.loader is not None
    copy_mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "guardian", copy_mod)
    # Set before the loader runs, so the copy's `policy.GUARDIAN_STATE` is this state
    # dir from its first line; monkeypatch's teardown restores the module attribute.
    monkeypatch.setattr(_policy_module(), "GUARDIAN_STATE", state)
    spec.loader.exec_module(copy_mod)
    return copy_mod


def _policy_module():
    """The one `policy` module the guardian code reads, imported lazily.

    Lazily because `sys.path` gets `GUARDIAN_DIR` from `_guardian_module()`: importing
    `policy` at this file's top would depend on the import order of two sibling
    test files, and a second `policy` in `sys.modules` is exactly the failure
    `_guardian_module`'s docstring warns about.
    """
    _guardian_module()
    import policy
    return policy


def _pause_the_guardian_posts(monkeypatch, actor: str, tmp_path: Path,
                              name: str = "watchdog-state") -> dict:
    """Run the REAL `Guardian._pause_workers` and keep the `Request` it built.

    The method is called on a `Guardian.__new__` object — the partial-construction
    pattern the class documents for itself (`guardian.py`, the comment above
    `__init__`, kept for `tests/test_guardian_rollback.py`). Since #3154
    `_pause_workers` reads three things: `actor`, `self.backend_url` (set on the partial
    object below, exactly as `__init__` would set it from `--backend-url`) and the answer
    of the ownership check, which `_watchdog_shape` makes truthful. Only the socket is
    faked, so the bytes below are the bytes a trip puts on the wire.
    """
    G = _watchdog_shape(monkeypatch, tmp_path, name)
    calls: list[tuple[object, object]] = []

    def fake_urlopen(request, timeout=None):
        calls.append((request, timeout))
        return _FakedHTTPResponse()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    subject = G.Guardian.__new__(G.Guardian)
    subject.backend_url = G.policy.BACKEND_HEALTH_URL
    reported = G.Guardian._pause_workers(subject, actor)

    assert len(calls) == 1, (
        f"_pause_workers made {len(calls)} attempts, not one — the capture is empty "
        "or double-counted, and nothing below it can be believed. Since #3154 an empty "
        "capture also means the ownership check refused the call, which is what "
        "tests/test_guardian_pause_owner.py asserts on purpose; here the copy was put "
        "under `bin/` by `_watchdog_shape` precisely so it must not")
    request, timeout = calls[0]
    assert request.get_method() == "POST", (
        f"a trip that PAUSES by {request.get_method()}ting is not this route")
    assert request.full_url.endswith(PAUSE_URL), (
        f"the guardian's pause goes to {request.full_url}, not {PAUSE_URL} — this "
        "node and the route under test have stopped describing the same call")
    assert timeout == 5, (
        f"the trip's pause now waits {timeout}s on the backend; the tick is on a "
        "watchdog, and this node is where that budget is agreed")
    raw = request.data
    assert raw, "the pause POST carried no body at all"
    return {"raw": raw, "body": json.loads(raw),
            "content_type": request.get_header("Content-type"),
            "reported": reported}


def _guardian_trip_calls() -> dict[str, ast.Call]:
    """Every `self._pause_workers(...)` in the guardian, keyed by its tripwire.

    Read off the AST rather than grepped, because the claim being made is about
    WHERE the name comes from: a call site that stopped passing one, or started
    passing the other trip's, is the failure #2846 is about.
    """
    tree = ast.parse(_tracked(GUARDIAN_REL))
    out: dict[str, ast.Call] = {}
    for fn in (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)):
        for node in ast.walk(fn):
            if (isinstance(node, ast.Call)
                    and getattr(node.func, "attr", None) == "_pause_workers"
                    and getattr(node.func.value, "id", None) == "self"):
                assert fn.name not in out, (
                    f"{fn.name} pauses twice — re-read this node against a third action")
                out[fn.name] = node
    return out


def _guardian_pause_helper() -> ast.FunctionDef:
    tree = ast.parse(_tracked(GUARDIAN_REL))
    fns = [n for n in ast.walk(tree)
           if isinstance(n, ast.FunctionDef) and n.name == "_pause_workers"]
    assert len(fns) == 1, (
        f"the guardian has {len(fns)} `_pause_workers`; this node reads one")
    return fns[0]


def test_the_guardians_pause_helper_posts_a_body_that_names_a_holder(monkeypatch,
        tmp_path):
    """Clause 1: the bytes the guardian's REAL helper puts on the wire parse to a
    pause that names a holder, and the trips are named by the guardian itself.

    Nothing restates the actor here: each string handed to the helper is read out of
    the guardian module as the constant its tripwire passes, and the assertion runs on
    what came back out of `request.data`.
    """
    G = _guardian_module()
    for trip, const in (("vault", "VAULT_TRIP_ACTOR"), ("data", "DATA_TRIP_ACTOR")):
        actor = getattr(G, const, None)
        assert isinstance(actor, str) and actor, (
            f"guardian.{const} is gone or empty — the {trip} trip stopped naming itself")
        sent = _pause_the_guardian_posts(monkeypatch, actor, tmp_path)
        body = sent["body"]
        assert body.get("paused") is True, (
            f"the {trip} trip does not pause the fleet: {body}")
        named = _assert_names_a_holder(body.get("actor"), f"Guardian._pause_workers/{trip}")
        assert named == actor, (
            f"the {trip} trip asked to be journalled as {actor!r} and the wire says "
            f"{named!r} — the helper is rewriting, or inventing, the name")
        assert sent["reported"].startswith("paused (HTTP "), (
            f"the trip reports its own pause as {sent['reported']!r}; the alert a "
            "human reads quotes this string")


def test_each_guardian_tripwire_names_its_own_trip_and_the_helper_names_none():
    """Clause 2: the name comes from the CALL SITE, and the shared helper cannot
    supply one — so a data-root halt can never be journalled under the vault's name.

    Three things have to hold together for that, and each is read rather than
    asserted as good intention: the helper takes `actor` with no default (a call site
    cannot forget it), its body literal puts the PARAMETER on the wire (a constant
    hardcoded in the shared code would satisfy every other node in this file), and the
    two tripwires pass two different names that each say which trip it is.
    """
    G = _guardian_module()
    helper = _guardian_pause_helper()
    assert [a.arg for a in helper.args.args] == ["self", "actor"], (
        "the guardian's pause helper no longer takes exactly one actor; re-read this "
        "node against its signature")
    assert not helper.args.defaults, (
        "an actor DEFAULT would let a new tripwire journal a name it never chose — "
        "the invented attribution #2615 exists to prevent")

    built = [d for d in ast.walk(helper) if isinstance(d, ast.Dict)]
    keyed = {tuple(k.value for k in d.keys if isinstance(k, ast.Constant)): d
             for d in built}
    with_actor = [k for k in keyed if "actor" in k]
    assert with_actor, (
        "the pause body carries no `actor` key at all — the trip is unattributed again")
    for keys in with_actor:
        d = keyed[keys]
        value = next(v for k, v in zip(d.keys, d.values)
                     if isinstance(k, ast.Constant) and k.value == "actor")
        assert isinstance(value, ast.Name) and value.id == "actor", (
            f"`actor` is sent as {ast.dump(value)}, not as the parameter: the shared "
            "helper has started naming the trip, and both trips will journal one name")
        assert "holder_kind" not in keys, (
            f"the trip's pause body grew a `holder_kind` ({keys}) — see the next node")

    calls = _guardian_trip_calls()
    assert set(calls) == {"check_vault", "check_data"}, (
        f"the pause is taken by {sorted(calls)}, not by the vault and data tripwires "
        "this item names — a tripwire was added or renamed and its name is unpinned")
    actors: dict[str, str] = {}
    for trip, node in sorted(calls.items()):
        assert len(node.args) == 1 and not node.keywords, (
            f"{trip} calls `_pause_workers` with {len(node.args)} positional and "
            f"{len(node.keywords)} keyword argument(s); one actor, by name, is the rule")
        arg = node.args[0]
        assert isinstance(arg, ast.Name), (
            f"{trip} passes an inline actor instead of the module's own constant: two "
            "trips can then agree on a string with nobody noticing")
        actor = getattr(G, arg.id, None)
        assert isinstance(actor, str) and actor, (
            f"{trip} passes {arg.id}, which the guardian does not define as a name")
        actors[trip] = _assert_names_a_holder(
            actor, f"guardian.{arg.id} ({trip})")
    assert actors["check_vault"] != actors["check_data"], (
        f"both tripwires journal {actors['check_vault']!r}, which is the shared-helper "
        "failure this clause exists to catch")
    assert "vault" in actors["check_vault"] and "data" not in actors["check_vault"], (
        f"the vault trip journals {actors['check_vault']!r}")
    assert "data" in actors["check_data"] and "vault" not in actors["check_data"], (
        f"the data trip journals {actors['check_data']!r}")


def test_a_guardian_pause_names_no_kind_so_the_next_boot_cannot_write_it_off(
        monkeypatch, tmp_path):
    """Clause 3: no `holder_kind` in either trip's body, and the consequence that
    makes its absence load-bearing — a trip's hold outlives the boot that would
    reconcile a machine's away.

    A `machine` hold's take write IS its lease, and a pool starting over a hold whose
    lease passed `MACHINE_LEASE_STALE_SECONDS` releases it as a dead setter's
    (`_release_dead_machine_pause`). Nothing beats a trip's lease once the take is
    written: `vaultwatch.py` prints the resume curl for a human to run and
    `datawatch.py` prints none, so a trip would never refresh a machine lease. Naming
    a kind on a trip's pause would have the next backend restart resume dispatch during
    the incident the halt was taken for, which is why the control below — the SAME
    actor with a kind named — has to be the one that gets released.
    """
    import datetime as dt
    import sqlite3

    from workers.pool import (MACHINE_LEASE_STALE_SECONDS, PAUSE_WM_HOLDER_KEY,
                              PAUSE_WM_SOURCE, WorkerPool)
    from workers.queue import WorkQueue
    G = _guardian_module()

    trips = {}
    for trip, const in (("vault", "VAULT_TRIP_ACTOR"), ("data", "DATA_TRIP_ACTOR")):
        sent = _pause_the_guardian_posts(monkeypatch, getattr(G, const), tmp_path)
        assert "holder_kind" not in sent["body"], (
            f"the {trip} trip now sends holder_kind={sent['body']['holder_kind']!r}; "
            f"a machine hold is auto-released {MACHINE_LEASE_STALE_SECONDS}s after its "
            "last lease beat and dispatch would resume mid-incident")
        trips[trip] = sent

    def _aged_lease(db_path):
        """Wind the holder row's stamp past the lease, as a dead setter's would be."""
        stale = (dt.datetime.now(dt.timezone.utc)
                 - dt.timedelta(seconds=MACHINE_LEASE_STALE_SECONDS + 60)).isoformat()
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("UPDATE watermarks SET updated_at=? WHERE source=? AND key=?",
                         (stale, PAUSE_WM_SOURCE, PAUSE_WM_HOLDER_KEY))
            conn.commit()

    subject = trips["vault"]
    client, pool = _route_client(monkeypatch, tmp_path, db="trip.db")
    res = _post_bytes(client, subject["raw"], subject["content_type"])
    assert res.status_code == 200, res.text
    assert res.json()["holder_kind"] == "person", (
        f"a trip that named no kind was not held to the route's person default: "
        f"{res.json()}")
    assert res.json()["machine_lease_age_s"] is None, (
        "a person's hold must be judged by no lease age at all")
    reborn = WorkerPool(WorkQueue(pool.queue.db_path), slots=1)   # the next boot
    assert reborn.paused is True, (
        "a boot wrote off a halt the guardian took — the hold is not person-durable")
    assert reborn.holder_kind == "person" and reborn.machine_lease_age_s is None

    # The control: the same actor and the same aged lease, with the one key the
    # guardian does not send. If THIS hold survived, the assertion above would be
    # proving nothing about the key's absence.
    named = json.dumps({"paused": True, "actor": subject["body"]["actor"],
                        "holder_kind": "machine"}, separators=(",", ":"))
    client2, pool2 = _route_client(monkeypatch, tmp_path, db="named-kind.db")
    res2 = _post_bytes(client2, named.encode(), subject["content_type"])
    assert res2.status_code == 200 and res2.json()["holder_kind"] == "machine", res2.text
    _aged_lease(pool2.queue.db_path)
    assert WorkerPool(WorkQueue(pool2.queue.db_path), slots=1).paused is False, (
        "a machine hold with an aged lease was NOT released, so the control proves "
        "nothing and the clause above is resting on an unreleased-by-accident database")


def test_the_two_guardian_trips_journal_their_own_trip_at_the_route(
        monkeypatch, tmp_path):
    """Clause 4: each trip's exact captured bytes, POSTed at the real route over a
    real pool, append exactly one row carrying THAT trip's name and no other's.

    One database per trip, because a hold already up appends no second row (a
    re-take is a lease refresh, not a new hold) and a shared journal would read the
    first trip's row as the second trip's. The control is the body the guardian
    posted before #2846 — `{"paused": true}` and nothing else — which has to keep
    journalling `unattributed`, or the two names above say nothing about the caller.
    """
    G = _guardian_module()
    named = {}
    for trip, const in (("vault", "VAULT_TRIP_ACTOR"), ("data", "DATA_TRIP_ACTOR")):
        actor = getattr(G, const)
        sent = _pause_the_guardian_posts(monkeypatch, actor, tmp_path)
        client, pool = _route_client(monkeypatch, tmp_path, db=f"{trip}.db")
        res = _post_bytes(client, sent["raw"], sent["content_type"])
        assert res.status_code == 200, res.text
        assert res.json()["paused"] is True, res.json()
        rows = _journal(pool)
        assert len(rows) == 1, (
            f"the {trip} trip's pause appended {len(rows)} journal rows, not one")
        assert rows == [("1", "person", actor)], (
            f"the {trip} trip held the fleet as {rows[0]}, not as a person's hold "
            f"named {actor!r}")
        named[trip] = rows[0][2]
    assert named["vault"] != named["data"], (
        f"both trips journalled {named['vault']!r}: the journal cannot tell a vault "
        "mass deletion from an eaten data root, which is the whole question #2615 asked")

    control, control_pool = _route_client(monkeypatch, tmp_path, db="unnamed-trip.db")
    res3 = _post_bytes(control, b'{"paused": true}')
    assert res3.status_code == 200, res3.text
    assert _journal(control_pool) == [("1", "person", PAUSE_ACTOR_DEFAULT)], (
        "a pause that names nobody stopped being journalled as unnamed, so the two "
        "names above are not evidence about who sent them")


# ── the pytest-side sanity check on both defaults lives in
#    tests/test_workers_router.py (clause 3), where `_pause_client` is.


# ── #3154: which process may aim at the fleet ────────────────────────────────
#
# `pause_journal` id 21, actor `guardian-vault-trip`, taken `2026-10-21T10:21:48` and
# released by `mission-control` 7 h 01 m later: dispatch stood still that long on a trip
# the deployed unit's journal never logged and whose `vault-incidents/` evidence directory
# does not exist. The trip was real — measured against a sandbox by a COPY of
# `guardian.py` running out of a gate tree — and the POST that halted everything went to a
# literal URL no caller could move. #3149 bounded the alert a copy could WRITE; this is
# the same asymmetry on the sink a copy can STOP, which is the worse of the two.


def test_the_pause_sink_is_built_from_the_process_own_backend_base(monkeypatch):
    """Clause 1: the URL is derived from the backend base the process already resolved,
    and with nothing overridden it is byte-identical to the literal it replaced.

    The point of building it is not tidiness. `guardian.py:397` has held
    `args.backend_url` — the value `:404`, `:437` and `:446` derive other backend URLs
    from — and `_pause_workers` ignored it for a module constant, so the only way a
    caller could aim a trip at a different pool was to edit the shipped file. Now the
    base moves the way `LLOYD_VAULT_ROOT` and `LLOYD_GUARDIAN_STATE` move.
    """
    import policy

    assert not hasattr(policy, "WORKERS_PAUSE_URL"), (
        "the module-level URL literal is back, and with it the address no caller could "
        "move: a copy of the guardian would again halt whatever pool it reaches")
    assert policy.WORKERS_PAUSE_PATH == "/api/workers/pause", (
        "the route changed, so every caller that derives its sink from `backend_url` is "
        "now POSTing somewhere else — including the guardian on this box")

    assert policy.BACKEND_HEALTH_URL == "http://127.0.0.1:8080/health", (
        "with no override the resolved health URL is not the deployed one, so the "
        "watchdog's own probes moved as well as its sink")
    assert policy.workers_pause_url() == "http://127.0.0.1:8080/api/workers/pause", (
        "the deployed shape no longer posts to the URL the literal held")
    # Both shapes the tree already uses for a backend: `--backend-url` is a health URL,
    # and `base_url` (`guardian.py:404`) is what `rsplit("/health", 1)` leaves behind.
    assert policy.workers_pause_url("http://127.0.0.1:9999/health") == (
        "http://127.0.0.1:9999/api/workers/pause")
    assert policy.workers_pause_url("http://127.0.0.1:9999") == (
        "http://127.0.0.1:9999/api/workers/pause")
    assert policy.workers_pause_url("http://127.0.0.1:9999/health/") == (
        "http://127.0.0.1:9999/api/workers/pause")

    monkeypatch.setenv("LLOYD_BACKEND_URL", "http://127.0.0.1:7777")
    assert policy.backend_health_url() == "http://127.0.0.1:7777/health", (
        "`LLOYD_BACKEND_URL` does not reach the resolver the constant is bound from, so "
        "a scratch-HOME process would still be aimed at the live pool")
    monkeypatch.setenv("LLOYD_BACKEND_URL", "http://127.0.0.1:7777/health")
    assert policy.backend_health_url() == "http://127.0.0.1:7777/health", (
        "a whole health URL in the override was mangled — the value the watchdog would "
        "probe is not the value the caller wrote")


def test_a_copy_of_the_guardian_that_is_not_the_watchdog_refuses_the_pause(
        monkeypatch, tmp_path):
    """Clause 2: a non-owner returns a refusal naming what it weighed, and opens no
    socket.

    The recorder is an `urlopen` that would have SUCCEEDED. That is deliberate and it is
    also a rail: no node in this file may un-patch `urlopen` against `127.0.0.1:8080`,
    because a stray real POST from the tests rung would halt the live fleet and journal
    itself as a `person` — the kind nothing auto-releases (`app/routers/workers.py`). The
    positive control below is the same helper run in the owner shape, so a green here is
    evidence about the guard and not about a recorder nothing could reach.
    """
    import policy

    G = _guardian_module()                       # the repo-tree copy: a non-owner
    calls: list[object] = []

    def recording_urlopen(request, timeout=None):
        calls.append(request)
        return _FakedHTTPResponse()

    monkeypatch.setattr("urllib.request.urlopen", recording_urlopen)
    subject = G.Guardian.__new__(G.Guardian)
    subject.backend_url = "http://127.0.0.1:8080/health"
    out = G.Guardian._pause_workers(subject, G.VAULT_TRIP_ACTOR)

    assert calls == [], (
        f"a non-owner's pause reached {getattr(calls[0], 'full_url', '?')} — the guard "
        "is not in the path, which is the 2026-10-21 halt")
    assert isinstance(out, str) and out.startswith("pause refused:"), (
        f"a copy got back {out!r} instead of a refusal; the trip's marker would read as "
        "though the fleet were held")
    assert str(Path(G.__file__).resolve()) in out, (
        f"the refusal does not name the module it refused ({out!r}) — a reader has to be "
        "able to tell the deployed watchdog from the copy that ran")
    assert str(policy.GUARDIAN_STATE) in out, (
        f"the refusal does not name the state dir it weighed against ({out!r})")

    owner = _watchdog_shape(monkeypatch, tmp_path, "owner-control")
    assert not policy.deployed_watchdog_refusal(str(Path(owner.__file__).resolve())), (
        "the control copy is not an owner either, so the empty recorder above proves "
        "nothing about the guard")
    posted = _pause_the_guardian_posts(monkeypatch, G.VAULT_TRIP_ACTOR, tmp_path)
    assert posted["reported"].startswith("paused (HTTP "), (
        f"the owner control did not pause the pool either ({posted['reported']!r})")


def test_a_data_trip_from_a_copy_takes_no_hold_and_says_so_in_its_marker(
        monkeypatch, tmp_path):
    """Clause 3: the data-root trip driven from a copy in a scratch TREE takes no hold,
    and the marker it writes records the refusal rather than a pause.

    The copy is planted the way the 2026-10-21 emitter was found — a gate prefetch tree
    under the throwaway-checkout root, a scratch home, no override of anything — and
    `_pause_workers` is NOT stubbed, unlike the fixture `tests/test_data_home.py` uses.
    The recorder is the one named in the clause and it must stay empty; the marker is
    read back off disk, because `actions["workers"]` is what the next reader of the
    incident sees, and a marker claiming a halt that never took place is how a 7-hour
    hold gets mistaken for a guarded one.
    """
    import types

    import policy

    tdh = _load("tests/test_data_home.py", "data_home_copy_driver")

    home = tmp_path / "home"
    root = tdh._data_root(home / "lloyd-data")
    (home / "obsidian").mkdir()
    monkeypatch.setattr(policy, "VAULT_ROOT", str(home / "obsidian"))
    monkeypatch.setattr(policy, "DATA_ROOT", str(root))
    monkeypatch.setattr(policy, "LOG_FILES", ())
    monkeypatch.setattr(policy, "REPO", str(home / "lloyd"))
    monkeypatch.setattr(policy, "DATA_SNAPSHOTS", str(home / "snaps"))
    tdh._snap_store(home / "snaps", 60.0)
    (home / "lloyd").mkdir()
    # The state dir is a scratch one: a copy whose state dir happened to BE the
    # deployed dir is #3154's other lesson (`worktree.py:65` symlinks `.local` into the
    # live account), and the location check below is what still refuses it.
    monkeypatch.setattr(policy, "GUARDIAN_STATE", home / ".local/state/lloyd-guardian")

    copy_dir = tmp_path / "lloyd-work" / "review-prefetch" / "agent-services" / "guardian"
    copy_dir.mkdir(parents=True)
    shutil.copy2(GUARDIAN_DIR / "guardian.py", copy_dir / "guardian.py")
    spec = importlib.util.spec_from_file_location(
        "guardian_prefetch_copy", copy_dir / "guardian.py")
    assert spec is not None and spec.loader is not None
    copy = importlib.util.module_from_spec(spec)
    added = str(copy_dir)
    try:
        spec.loader.exec_module(copy)
    finally:
        sys.path[:] = [p for p in sys.path if p != added]

    args = types.SimpleNamespace(
        repo=str(home / "lloyd"), state=str(home / "state"),
        guardian_state=str(home / "gstate"), supervisor_sock="/nonexistent",
        backend_url="http://127.0.0.1:8080/health",
        mcp_url="http://127.0.0.1:2/health",
        programs="lloyd-mc:lloyd-backend", interval=5.0)
    g = copy.Guardian(args)
    alerts: list = []
    monkeypatch.setattr(g, "_stop_sync", lambda: "n/a")
    monkeypatch.setattr(g, "alert", lambda level, title, body, **kw:
                        alerts.append((level, title, body)))

    recorder: list[object] = []

    def recording_urlopen(request, timeout=None):
        recorder.append(request)
        return _FakedHTTPResponse()

    monkeypatch.setattr("urllib.request.urlopen", recording_urlopen)
    g.check_data()                                  # arms the watch
    shutil.rmtree(root / "sessions")                # 400 of ~402 files gone
    g.check_data()

    assert alerts, "the copy's data trip did not even alert — nothing below is measured"
    assert recorder == [], (
        f"a copy's data trip paused the pool at "
        f"{getattr(recorder[0], 'full_url', '?')} — the guard is not in the path")
    marker = json.loads(Path(g.data.marker).read_text(encoding="utf-8"))
    recorded = marker["actions"]["workers"]
    assert recorded.startswith("pause refused:"), (
        f"the marker says {recorded!r}: a copy's halt would be recorded as a held fleet")
    assert not recorded.startswith("paused ("), (
        f"the marker claims a pause (`{recorded}`) that no POST ever took")
    assert marker["actions"]["promotions"] == "halted", (
        "the refusal took the promotion halt with it — it must not: the halt is local "
        "state, and losing it would make a copy's trip less safe, not more")


# ═══════ #4594: a lift that names nobody inherits who held ═══════
#
# `pause_journal` id 75 was taken `2026-11-22T21:17:25.840615+00:00` with
# `actor=mission-control`; id 76 closed it 27 h 21 m 24 s later with
# `actor=unattributed`, `hold_id=75`. As at 2026-11-26 the store read `48|24|2`
# for total rows | lifts | lifts journalled `unattributed`. The lift really was
# unnamed by its caller — but the reason the row could not say WHO at all, rather
# than saying "the holder, and the caller did not contradict it", is that the
# take's name was never persisted anywhere a lift could read: the current-state
# rows carry a KIND (`(_pool, operator_pause_holder)`, #2498) and nothing else,
# while `pause(False)` built its journal actor out of its own argument and fell to
# `PAUSE_ACTOR_DEFAULT`. Four notes spent that 27 h attributing an owed-check
# row's age to queue capacity before one named the human hold, and the lift row is
# the first record any later reader reaches.
#
# Every assertion below therefore reads the LIFT ROW back out of `pause_journal`
# and never off `pause()`'s own argument — the value the defect already had in
# hand and threw away is not evidence that it was persisted.


def _journal_pairs(pool) -> list[tuple]:
    """Every journal row as `(id, value, holder_kind, actor, hold_id)`, oldest first.

    `id` and `hold_id` are both in the tuple because the pairing is what makes an
    inherited name checkable as inherited rather than merely present:
    `rows[1][4] == rows[0][0]` says this lift closed THAT take, so the name the lift
    carries is the name the take carries, not a string that happens to repeat.
    """
    import sqlite3
    with sqlite3.connect(str(pool.queue.db_path)) as conn:
        return conn.execute(
            "SELECT id, value, holder_kind, actor, hold_id FROM pause_journal "
            "ORDER BY id"
        ).fetchall()


def test_a_lift_that_names_no_actor_journals_the_name_that_took_the_hold(monkeypatch, tmp_path):
    """Clause 1: a named take, a restart, an unnamed lift — and the lift names the holder.

    Both sides go through the route, because that is the only surface a person's
    click and a resume curl actually arrive at, and the lift goes through a SECOND
    client over the same database file, which is what a backend boot is for this
    state: `WorkerPool.__init__` reloads the hold through `_load_operator_pause`, so
    the new process knows the fleet is halted while nothing inside it has the take's
    argument to hand. An inheritance that lived in the taking pool's memory would
    pass a same-pool test and die here, which is the half the item's "surviving a
    process restart" is for.
    """
    client, pool = _route_client(monkeypatch, tmp_path, db="held.db")
    res = _post_raw(client, {"paused": True, "actor": "mission-control"})
    assert res.status_code == 200, res.text

    client2, pool2 = _route_client(monkeypatch, tmp_path, db="held.db")   # the next boot
    assert pool2.paused is True, (
        "the boot did not inherit the halt, so the lift below proves nothing about "
        "what survives a restart — it only proves a lift in the same process")
    res2 = _post_raw(client2, {"paused": False})
    assert res2.status_code == 200, res2.text
    assert res2.json()["paused"] is False, res2.json()

    rows = _journal_pairs(pool2)
    assert [r[1:4] for r in rows] == [
        ("1", "person", "mission-control"),
        ("0", "person", "mission-control")], (
        "a resume that named nobody journalled something other than the holder whose "
        "hold it ended — that is the pause_journal id 76 reading this item is about")
    assert rows[1][3] != PAUSE_ACTOR_DEFAULT, (
        f"the lift row is back to {PAUSE_ACTOR_DEFAULT!r}: id 76 again")
    assert rows[0][4] is None and rows[1][4] == rows[0][0], (
        "the lift no longer points at the take whose name it now carries, so the "
        "agreement between the two actors is a coincidence a reader cannot check")


def test_a_lift_that_names_itself_is_journalled_under_that_name_not_the_holders(
        monkeypatch, tmp_path):
    """Clause 2, first half: inheritance is the FALLBACK, never the override.

    The journal's named lifts today are `mission-control`, `eval-window` and
    `claude-code-attended-alan: data trip cleared` — a release by a second party who
    says so must keep saying so, or this change would quietly replace attribution
    with assumption wherever both parties are known.
    """
    client, pool = _route_client(monkeypatch, tmp_path, db="two-names.db")
    assert _post_raw(client, {"paused": True,
                              "actor": "mission-control"}).status_code == 200
    assert _post_raw(client, {"paused": False,
                              "actor": "second-party"}).status_code == 200

    rows = _journal_pairs(pool)
    assert [r[1:4] for r in rows] == [
        ("1", "person", "mission-control"),
        ("0", "person", "second-party")], (
        "an actor the caller actually sent was overwritten by the persisted one — the "
        "persisted name may only fill a blank, never edit a statement")


def test_the_startup_reconcile_of_a_dead_machines_hold_still_names_the_reconcile(
        monkeypatch, tmp_path):
    """Clause 2, second half: the release nobody chose keeps its own distinguishing name.

    `_release_dead_machine_pause` passes `actor=PAUSE_ACTOR_RECONCILE` explicitly, and
    that name is how a later reader tells a release that was reconciled from one a
    person clicked — the 20 h 52 m halt of 2026-10-09 is readable only because of it.
    Inheriting `eval-window:4594` here would erase the fact that no human resumed the
    fleet, which is the one thing #2615 clause 2 exists to protect.
    """
    import datetime as dt
    import sqlite3

    from workers.pool import (MACHINE_LEASE_STALE_SECONDS, PAUSE_ACTOR_RECONCILE,
                              PAUSE_WM_HOLDER_KEY, PAUSE_WM_SOURCE, WorkerPool)
    from workers.queue import WorkQueue

    client, pool = _route_client(monkeypatch, tmp_path, db="dead-machine.db")
    assert _post_raw(client, {"paused": True, "holder_kind": "machine",
                              "actor": "eval-window:4594"}).status_code == 200

    stale = (dt.datetime.now(dt.timezone.utc)
             - dt.timedelta(seconds=MACHINE_LEASE_STALE_SECONDS + 60)).isoformat()
    with sqlite3.connect(str(pool.queue.db_path)) as conn:
        conn.execute("UPDATE watermarks SET updated_at=? WHERE source=? AND key=?",
                     (stale, PAUSE_WM_SOURCE, PAUSE_WM_HOLDER_KEY))
        conn.commit()

    reborn = WorkerPool(WorkQueue(pool.queue.db_path), slots=1)   # the next boot
    assert reborn.paused is False, (
        "the boot did not reconcile the aged machine hold, so nothing below was "
        "executed by the path this node is about")

    rows = _journal_pairs(reborn)
    assert [r[1:4] for r in rows] == [
        ("1", "machine", "eval-window:4594"),
        ("0", "machine", PAUSE_ACTOR_RECONCILE)], (
        "the reconcile lifted the hold under the dead setter's name, so the journal "
        "now claims a human resumed dispatch and nobody did")


def test_a_hold_that_named_nobody_journals_nobody_even_after_an_earlier_hold_was_named(
        monkeypatch, tmp_path):
    """Clause 3 (the control): inheritance fills a blank, it does not reach backwards.

    One database, two holds. The first is named, so its lift inherits; the second
    names nobody, and BOTH of its rows must read `unattributed` — otherwise the name
    of whoever held in November gets claimed by a hold taken by nobody in December,
    which is invented attribution of exactly the kind #2615 retired the `0` sentinel
    for. A fix that persisted the actor only when one was sent, and never cleared it,
    passes the nodes above and fails on this line.
    """
    client, pool = _route_client(monkeypatch, tmp_path, db="twice.db")
    assert _post_raw(client, {"paused": True,
                              "actor": "mission-control"}).status_code == 200
    assert _post_raw(client, {"paused": False}).status_code == 200
    assert _post_raw(client, {"paused": True}).status_code == 200
    assert _post_raw(client, {"paused": False}).status_code == 200

    rows = _journal_pairs(pool)
    assert [r[1:4] for r in rows] == [
        ("1", "person", "mission-control"),
        ("0", "person", "mission-control"),
        ("1", "person", PAUSE_ACTOR_DEFAULT),
        ("0", "person", PAUSE_ACTOR_DEFAULT)], (
        f"a hold that named nobody inherited a previous holder's name: {rows}")
    assert rows[2][4] is None and rows[3][4] == rows[2][0], (
        "the second lift does not close the second take, so the two rows above are "
        "not the pair this node claims to be reading")


def test_a_lease_beat_that_names_nobody_leaves_the_standing_name_for_the_lift_to_inherit(
        tmp_path):
    """Clause 3's other edge: a refresh is not a new hold and must not blank the name.

    A machine hold's take write IS its lease (`_load_operator_pause` measures the
    holder row's `updated_at`), so a harness that re-posts its own hold to stay alive
    is calling `pause(True)` repeatedly — and callers that keep a lease without
    repeating their name are exactly the shape #2655 left in place. If a nameless
    beat blanked the persisted actor, the lift would land back on `unattributed` for
    the very holds whose leases beat most often.
    """
    from workers.pool import WorkerPool
    from workers.queue import WorkQueue

    pool = WorkerPool(WorkQueue(tmp_path / "refresh.db"), slots=1)
    pool.pause(True, owner="operator", holder_kind="machine", actor="eval-window:4594")
    pool.pause(True, owner="operator", holder_kind="machine")   # the lease beat
    pool.pause(False, owner="operator")

    rows = _journal_pairs(pool)
    assert [r[1] for r in rows] == ["1", "0"], (
        f"a lease refresh appended a journal row ({rows}): a refresh is not a hold, "
        "and 16 identical INFO lines for one hold is the over-count #2615 removed")
    assert [r[1:4] for r in rows] == [
        ("1", "machine", "eval-window:4594"),
        ("0", "machine", "eval-window:4594")], (
        "a beat that named nobody erased who was holding, and the lift inherited the "
        "blank")


# ── #4938: a hold may declare when it ends ────────────────────────────────────
#
# Every node above answers "who took this hold". These answer the question the hold still
# could not answer: WHEN DOES IT END. That field is not decoration — `agent-services/
# guardian/windowwatch.py`'s `prefire_notice` reasons about it to decide whether a live
# dispatch hold still covers the weekly measurement windows' next fire, and until #4938 wrote
# this producer its only two writers were test seeders, so the arm was production-unreachable
# and every real hold read as declaring nothing. The row's spelling is the contract between
# the two trees: `workers/pool.py`'s `PAUSE_WM_RELEASE_KEY` and windowwatch's own
# `PAUSE_WM_RELEASE_KEY` are the same string, and a node below reads the table with raw SQL
# so a rename on one side fails here rather than silently splitting the seam.


def _release_row(pool):
    """The `_pool|operator_pause_release` row's value, or None if there is NO SUCH ROW.

    Raw SQL, deliberately, and returning None only for an absent row: clauses 1 and 3 are
    about the row existing and being gone, and `pool.paused_release` cannot tell an empty
    value from no row at all. `sqlite3` returns no row for a deleted one, which is the state
    "the fleet declares no end" has to be stored as.
    """
    from workers.pool import PAUSE_WM_RELEASE_KEY, PAUSE_WM_SOURCE

    with sqlite3.connect(str(pool.queue.db_path)) as conn:
        row = conn.execute("SELECT value FROM watermarks WHERE source=? AND key=?",
                           (PAUSE_WM_SOURCE, PAUSE_WM_RELEASE_KEY)).fetchone()
    return None if row is None else row[0]


def _windowwatch():
    """The guardian's `windowwatch.py`, the actual reader of the row these nodes write.

    Imported by path exactly as `tests/test_guardian_window_staleness.py` imports it, because
    clause 2 is a claim about the REAL reader's parser, not about a paraphrase of it. The
    module is stdlib-only and its `load_policy` falls back to sane defaults without a
    config.yaml, so it needs no fixture.
    """
    import importlib.util

    name = "pause_release_windowwatch_reader"
    if name in sys.modules:
        return sys.modules[name]
    path = ROOT / "agent-services" / "guardian" / "windowwatch.py"
    assert path.is_file(), f"{path} is gone, so the reader of the release row moved"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader, f"{path} could not be loaded as a module"
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_a_take_naming_ttl_minutes_persists_the_end_every_surface_reads(monkeypatch, tmp_path):
    """Clause 1, the arm a panel can actually click: a TTL becomes the row and the answer.

    `ttl_minutes` rather than an instant is the field Mission Control's hold button can send
    without a zone hazard, because the interval is resolved server-side. The three surfaces
    that must agree are the POST response (what the click renders), `GET /api/workers/pause`
    (what a later reader renders) and the watermark row (what the guardian reads) — and the
    instant is checked against the clock, not against a fixture, because "30 minutes" is what
    the caller asked for and a stamp that silently means something else is the failure.
    """
    import time

    client, pool = _route_client(monkeypatch, tmp_path, db="ttl.db")
    requested = time.time()
    res = _post_raw(client, {"paused": True, "actor": "mission-control",
                             "ttl_minutes": 30})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["paused"] is True, body
    declared = body["declared_release"]
    assert isinstance(declared, str) and declared, (
        f"a take that named ttl_minutes=30 reported {declared!r}; the field would be a "
        "no-op and the pre-fire notice would keep reading the hold as declaring nothing")

    row = _release_row(pool)
    assert row == declared, (
        f"the POST echoed {declared!r} but the row says {row!r}: the caller was told one "
        "end and the guardian will read another")
    fetched = client.request("GET", PAUSE_URL).json()
    assert fetched["declared_release"] == declared, (
        f"GET /api/workers/pause reports {fetched['declared_release']!r} for the hold the "
        "POST just declared — one hold, one end, every surface")

    placed = _windowwatch()._epoch_of(row)
    assert placed is not None, f"the reader cannot place the value the writer wrote: {row!r}"
    assert abs(placed - (requested + 1800)) <= 1.0, (
        f"a 30-minute hold asked at {requested!r} is readable as firing at {placed!r}, "
        f"{placed - (requested + 1800):+.1f} s off — clause 2's one-second round-trip")


def test_a_take_naming_release_at_persists_that_instant_to_the_second(monkeypatch, tmp_path):
    """Clause 2's first half: the instant written is the instant the guardian places.

    An absolute `release_at` is what a caller with a real deadline sends — the eval window
    that knows its own end, a person leaving for a named appointment. The value below is
    offset-bearing on purpose: it is the reading of "Monday 02:10 UTC" that
    `windowwatch.parse_next_elapse` also gives systemd's stamps, and clause 2 is that the
    caller's instant survives the round trip through `_epoch_of` within a second.
    """
    from datetime import datetime, timezone

    client, pool = _route_client(monkeypatch, tmp_path, db="release-at.db")
    asked = datetime(2026, 12, 7, 2, 10, tzinfo=timezone.utc)
    res = _post_raw(client, {"paused": True, "actor": "mission-control",
                             "release_at": "2026-12-07T02:10:00+00:00"})
    assert res.status_code == 200, res.text
    assert _release_row(pool) == "2026-12-07T02:10:00+00:00", (
        f"the row holds {_release_row(pool)!r}, not the instant the caller named")

    placed = _windowwatch()._epoch_of(_release_row(pool))
    assert placed is not None, "the reader could not place an offset-bearing UTC stamp"
    assert abs(placed - asked.timestamp()) <= 1.0, (
        f"{asked.isoformat()} was read back {placed - asked.timestamp():+.1f} s off its own "
        "instant — the caller's deadline and the guardian's are different instants")


def test_a_naive_release_at_declares_nothing_but_still_takes_the_hold(monkeypatch, tmp_path):
    """Clause 2's other half: an offset-less stamp is refused, and the halt is not.

    `datetime.fromisoformat("2026-12-07T02:10:00")` succeeds, and `windowwatch._epoch_of`
    then places it through `.timestamp()` as THIS box's local time — 10:10 UTC on a UTC-8
    box. A caller who meant UTC is heard 8 hours late (a wider notice, the safe direction);
    one who meant local and wrote it bare is heard 8 hours EARLY, which makes the pre-fire
    notice answer "the hold lifts before that fire" over a window that is about to be
    consumed — #4695's exact failure with a timestamp as the cause. So the write side
    refuses a stamp it cannot place a zone on. It refuses the DECLARATION only: dropping a
    fleet-wide halt over a mistyped string would put the failure on the wrong side.
    """
    client, pool = _route_client(monkeypatch, tmp_path, db="naive.db")
    res = _post_raw(client, {"paused": True, "actor": "mission-control",
                             "release_at": "2026-12-07T02:10:00"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["paused"] is True, (
        f"an unparseable end refused the HOLD: {body} — the declaration is what is dropped")
    assert body["declared_release"] is None, (
        f"a naive stamp was accepted as {body['declared_release']!r}; read back as local "
        "time by the guardian, that is a release its caller never meant")
    assert _release_row(pool) is None, (
        f"the naive stamp is on the row as {_release_row(pool)!r} anyway")


def test_a_take_naming_neither_field_declares_no_release(monkeypatch, tmp_path):
    """Clause 1's tail: naming neither field is the pre-#4938 request, byte for byte.

    Mission Control's existing click sends `{paused, owner, holder_kind, actor}` and nothing
    else, and it is deliberately unchanged. This node is what the frontend's silence is
    pinned to: the hold must be taken, and both surfaces must report no end rather than
    inventing a default (a default end would silently narrow the pre-fire notice for every
    hold nobody timed, which is the opposite of what a default should do).
    """
    client, pool = _route_client(monkeypatch, tmp_path, db="undeclared.db")
    res = _post_raw(client, {"paused": True, "actor": "mission-control",
                             "holder_kind": "person"})
    assert res.status_code == 200, res.text
    assert res.json()["paused"] is True, res.json()
    assert res.json()["declared_release"] is None, (
        f"a hold that named no end reported {_release_row(pool)!r} — a default that "
        "quietly bounds the notice")
    assert _release_row(pool) is None, (
        f"naming neither field still wrote a release row: {_release_row(pool)!r}")
    assert client.request("GET", PAUSE_URL).json()["declared_release"] is None


def test_a_leftover_release_row_is_blanked_by_the_next_take_that_declares_nothing(
        monkeypatch, tmp_path):
    """Clause 3's hazard: a stamp must never reach into a hold whose caller named nothing.

    The state is planted rather than routed, because the current code cannot produce it any
    more — that is the point. Before #4938 the boot reconcile wrote the pause row `0`
    directly and no path ever deleted a release row, so a database can arrive at a take with
    a stamp behind it that belongs to a hold somebody else lifted a week ago.
    `windowwatch.live_hold` consults the release row whenever the pause row reads `1`, so
    that leftover becomes THIS holder's declared end, and an end earlier than the truth is
    the one reading that silences a pre-fire page that should have been sent.
    """
    import time

    from workers.pool import (PAUSE_WM_KEY, PAUSE_WM_RELEASE_KEY, PAUSE_WM_SOURCE,
                              WorkerPool)

    client, pool = _route_client(monkeypatch, tmp_path, db="leftover.db")
    with sqlite3.connect(str(pool.queue.db_path)) as conn:
        conn.execute("INSERT OR REPLACE INTO watermarks (source,key,value,updated_at) "
                     "VALUES (?,?,?,?)",
                     (PAUSE_WM_SOURCE, PAUSE_WM_KEY, "1", time.strftime(
                         "%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())))
        conn.execute("INSERT OR REPLACE INTO watermarks (source,key,value,updated_at) "
                     "VALUES (?,?,?,?)",
                     (PAUSE_WM_SOURCE, PAUSE_WM_RELEASE_KEY, "2025-01-01T00:00:00+00:00",
                      "2025-01-01T00:00:00+00:00"))
        conn.commit()
    # A stamp in the past, which is the aggressive case: read as a declared end it releases
    # the hold before EVERY fire, so the notice would answer "the hold clears before every
    # window fire still ahead" for a hold that has nothing to clear.
    assert _release_row(pool) == "2025-01-01T00:00:00+00:00"

    # A SECOND pool over the same database is the new holder: it inherits the halt from the
    # row (`_load_operator_pause`), so the take below is `paused=True` on a pool that already
    # believes it is holding — the non-transition case where nothing about the request says
    # "new hold", and therefore the case a `wm_set`-only writer gets wrong. The route is
    # re-pointed at it so the POST drives this holder, not the one that was built before the
    # rows were planted.
    holder = WorkerPool(pool.queue, slots=1)
    monkeypatch.setattr(router, "get_pool", lambda: holder)
    assert holder.paused is True, (
        "the planted hold was not inherited, so the take below is not an over-a-leftover")
    res = _post_raw(client, {"paused": True, "actor": "mission-control"})
    assert res.status_code == 200, res.text
    assert _release_row(holder) is None, (
        f"the new holder's undeclared take left {_release_row(holder)!r} standing: the "
        "guardian will read another holder's end as this hold's")
    assert res.json()["declared_release"] is None


def test_a_resume_clears_the_declared_end(monkeypatch, tmp_path):
    """Clause 3, the ordinary route: a lift does not leave an end behind.

    Checked through the row AND both read surfaces, because a resume is the commonest way a
    stamp becomes a lie and the failure is invisible from the response alone: the row would
    say the fleet is not held while a stale instant waits there for the next holder.
    """
    client, pool = _route_client(monkeypatch, tmp_path, db="resume.db")
    assert _post_raw(client, {"paused": True, "actor": "mission-control",
                              "ttl_minutes": 45}).status_code == 200
    assert _release_row(pool), "the take wrote nothing, so the lift below proves nothing"

    res = _post_raw(client, {"paused": False, "actor": "mission-control"})
    assert res.status_code == 200, res.text
    assert res.json()["paused"] is False, res.json()
    assert _release_row(pool) is None, (
        f"a resume left the end on the row as {_release_row(pool)!r}")
    assert res.json()["declared_release"] is None
    assert client.request("GET", PAUSE_URL).json()["declared_release"] is None, (
        "the panel would still render an end for a fleet nobody is holding")


def test_the_startup_reconcile_of_a_dead_machine_hold_clears_its_declared_end(
        monkeypatch, tmp_path):
    """Clause 3's third route, and the one a `pause()` change cannot cover.

    `_release_dead_machine_pause` writes the pause row `0` itself and never enters
    `pause()`, so it is the one path back to no-hold that would keep a stamp even after the
    method learned to clear it — and it is a real producer of exactly that state: a machine
    hold with a declared end whose setter died is the shape the promote path takes when it
    posts a TTL and never comes back. The aged lease is planted the same way the #2615
    reconcile node above plants it, so this is the same boot, one field later.
    """
    import datetime as dt

    from workers.pool import (MACHINE_LEASE_STALE_SECONDS, PAUSE_WM_HOLDER_KEY,
                              PAUSE_WM_SOURCE, WorkerPool)
    from workers.queue import WorkQueue

    client, pool = _route_client(monkeypatch, tmp_path, db="dead-end.db")
    assert _post_raw(client, {"paused": True, "holder_kind": "machine",
                              "actor": "eval-window:4594",
                              "ttl_minutes": 240}).status_code == 200
    declared = _release_row(pool)
    assert declared, "the take named a ttl and wrote no release row"

    stale = (dt.datetime.now(dt.timezone.utc)
             - dt.timedelta(seconds=MACHINE_LEASE_STALE_SECONDS + 60)).isoformat()
    with sqlite3.connect(str(pool.queue.db_path)) as conn:
        conn.execute("UPDATE watermarks SET updated_at=? WHERE source=? AND key=?",
                     (stale, PAUSE_WM_SOURCE, PAUSE_WM_HOLDER_KEY))
        conn.commit()

    reborn = WorkerPool(WorkQueue(pool.queue.db_path), slots=1)   # the boot that reconciles
    assert reborn.paused is False, (
        "the boot did not reconcile the aged machine hold, so the row below was not "
        "cleared by the path this node is about")
    assert _release_row(reborn) is None, (
        f"the reconcile released the fleet and left its end on the row as {declared!r}: "
        "the next holder's undeclared hold would be read as ending then")
    assert reborn.paused_release is None


def test_a_lease_beat_overwrites_a_declared_end_only_when_it_declares_one(tmp_path):
    """The beat arm of the row, decided the same way #4594 decided the actor's.

    A machine hold's take write IS its lease, so a harness keeping itself alive calls
    `pause(True)` every minute. If a beat that repeats nothing blanked the end, a declared
    4-hour deadline would vanish a minute after it was stated and the notice would widen
    back out on a hold that DID say when it ends. A beat that states a new end — a window
    that runs long and re-declares — overwrites, because that is a statement, not a refresh.
    """
    from workers.pool import WorkerPool
    from workers.queue import WorkQueue

    pool = WorkerPool(WorkQueue(tmp_path / "beat.db"), slots=1)
    pool.pause(True, owner="operator", holder_kind="machine",
               actor="eval-window:4594", ttl_minutes=240)
    declared = pool.paused_release
    assert declared, "the take named ttl_minutes=240 and the read surface reports nothing"

    pool.pause(True, owner="operator", holder_kind="machine")            # the lease beat
    assert pool.paused_release == declared, (
        f"a beat that declared nothing rewrote the end to {pool.paused_release!r} — the "
        "deadline is what the pre-fire notice is waiting on")

    pool.pause(True, owner="operator", holder_kind="machine",
               release_at="2026-12-31T00:00:00+00:00")                   # a beat that speaks
    assert pool.paused_release == "2026-12-31T00:00:00+00:00", (
        f"a beat that named a new end was ignored: {pool.paused_release!r}")

    pool.pause(False, owner="operator")
    assert pool.paused_release is None, (
        f"the resume left {pool.paused_release!r} standing")


def test_the_two_declared_end_fields_have_one_reader_and_release_at_wins(tmp_path):
    """`pause_release_stamp` is the single parser, and its precedence is pinned here.

    The route forwards both fields UNPARSED, so precedence, epoch tolerance and the
    garbage arms all live in one function — and a caller that names both must not get a
    reading that depends on which one the pool happened to look at first. `release_at` is
    the specific deadline and wins; a numeric epoch is accepted because that is the shape a
    script with a `time.time()` at hand sends; a non-positive or unparseable TTL declares
    nothing rather than ending the hold immediately, since `ttl_minutes: 0` is far more
    likely a caller that meant "no end" than one that meant "expire now".
    """
    from datetime import datetime, timezone

    from workers.pool import pause_release_stamp

    import workers.pool as pool_module
    real_now = pool_module.datetime

    class _Now(real_now):
        @classmethod
        def now(cls, tz=None):
            return real_now(2026, 12, 6, 12, 0, tzinfo=timezone.utc)

    pool_module.datetime = _Now
    try:
        assert pause_release_stamp("2026-12-07T02:10:00+00:00", 30) == (
            "2026-12-07T02:10:00+00:00"), (
            "naming both fields did not resolve to the absolute deadline")
        assert pause_release_stamp(None, 30) == "2026-12-06T12:30:00+00:00", (
            "a 30-minute TTL from 12:00Z resolved to something other than 12:30Z")
        assert pause_release_stamp(None, "1.5") == "2026-12-06T12:01:30+00:00", (
            "a TTL arriving as a form-encoded string was dropped or mis-scaled")
        assert pause_release_stamp("1764900000", None) == (
            datetime.fromtimestamp(1764900000, timezone.utc).isoformat()), (
            "a numeric epoch was not read as an epoch")
        assert pause_release_stamp(1764900000000, None) == (
            datetime.fromtimestamp(1764900000, timezone.utc).isoformat()), (
            "a millisecond epoch was read as a second one, putting the end 55 years out")
        for junk in (None, "", "   ", "next monday", 0, -5, "abc", False):
            assert pause_release_stamp(None, junk) is None, (
                f"ttl_minutes={junk!r} declared {pause_release_stamp(None, junk)!r} instead "
                "of nothing")
        assert pause_release_stamp("2026-12-07T02:10:00", None) is None, (
            "a naive release_at was placed anyway")
    finally:
        pool_module.datetime = real_now
