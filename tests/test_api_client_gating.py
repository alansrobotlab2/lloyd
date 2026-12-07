"""#683 — `/api/*` fails closed: the peer must be verified, not merely present.

Before this change `server._require_client_cert` enforced the per-device
allowlist **only when a `x-client-fingerprint` header was present** and
otherwise called `call_next`. A control that vets the clients who volunteer
identity and passes everyone else is a control that has been switched off, and
the backend binds `0.0.0.0:8080`, so the passing path was the whole LAN —
`curl http://192.168.50.108:8080/api/sessions` answered 200 with real session
data (measured at triage, 2026-09-20).

The replacement decision is taken from the ASGI peer address alone:
loopback (same-host daemons: the autonomy ticker, the LiveKit worker, the
promoter) or a configured trusted network (default Tailscale CGNAT
`100.64.0.0/10`, which is what a tailnet browser presents after Vite's `xfwd`
rewrite). Everything else is refused before the handler runs. The named
pre-auth exemption is exactly `/health` and `/health/deep` — exact paths, not a
prefix, so `/api/health` is not exempt (and is not a route either).

Two boundaries this file has to cross, not just one.

1. **The transport seam.** The gate is not the first thing a request meets:
   uvicorn wraps the app in `ProxyHeadersMiddleware` by default
   (`proxy_headers=True`, `forwarded_allow_ips` defaulting to `127.0.0.1`) and
   `web/vite.config.ts` proxies `/api` with `xfwd: true`, so for a request
   arriving from Vite that middleware *replaces* `scope["client"]` with the
   address in `X-Forwarded-For` before the gate reads it
   (`uvicorn/middleware/proxy_headers.py:58`). That is why the real browser
   arrives as its tailnet address `100.93.123.77` rather than as `127.0.0.1`,
   and why a gate that read the header itself would both forge the loopback
   bypass and lock Mission Control out. Triage measured the first half live: a
   loopback `POST /api/automod/drain` carrying `X-Forwarded-For: 203.0.113.9`
   got 403 where the same request without the header got 200. The
   `TestProducerComposesWithTheProxy` class drives the real uvicorn stack, so
   the peer the gate decides on is the peer the producer computed, including
   its right-to-left scan over a forged header chain.
2. **The scope-type seam.** `/api/*` is not HTTP-only:
   `app/routers/lsp.py:102` serves `@router.websocket("/api/lsp/{language}")`
   and every accepted connection spawns a language-server subprocess rooted at
   a caller-supplied `workspace`. An `@app.middleware("http")` gate cannot see
   those at all — starlette's `BaseHTTPMiddleware.__call__` returns early for
   any scope that is not `http` (`starlette/middleware/base.py:101-104`). The
   `TestWebSocketScope` class drives raw ASGI websocket scopes.

No lifespan runs, so the startup hooks stay off and every side-effecting
handler is replaced by a recorder. A request that was refused must leave the
recorder empty — asserting only the status code would also pass on a gate that
let the request through to a handler that then returned 403 for its own
reasons. Refusals are additionally asserted to carry the gate's own detail
text, so a route's 403 cannot be mistaken for this gate's.

Peers are the four the triage differential used: `127.0.0.1` (same-host
daemons), `100.93.123.77` (alansrobotlabs-imac on the tailnet, the real browser
address after the rewrite), `192.168.50.77` (office LAN, which is routable to
the box today), `203.0.113.9` (TEST-NET-3, a public address — nothing on this
host should ever accept it).
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import inspect
import json
import re
import sys
from pathlib import Path

import httpx
import pytest
from uvicorn.config import Config

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import server  # noqa: E402
from app.routers import automod as automod_router  # noqa: E402
from app.routers import health as health_router  # noqa: E402
from app.routers import backlog as backlog_router  # noqa: E402
from app.routers import services as services_router  # noqa: E402
from app.routers import workers as workers_router  # noqa: E402

LOOPBACK = "127.0.0.1"
TAILNET = "100.93.123.77"
LAN = "192.168.50.77"
PUBLIC = "203.0.113.9"

UNTRUSTED = [LAN, PUBLIC]
TRUSTED = [LOOPBACK, TAILNET]

# A `/api/*` path that is not a route: reaching it yields the router's 404, so
# it separates "the gate answered" from "something under the gate answered".
NOT_A_ROUTE = "/api/health"

# The five side-effecting routes named in the acceptance: pause the worker
# pool, run an autonomy task, restart a supervisor unit, arm the self-mod
# drain, write a backlog item. Each returns 200 from *any* peer before the
# gate, which is what the refusals below are differential against.
SIDE_EFFECTING = [
    pytest.param("POST", "/api/workers/pause", {"paused": True}, id="workers-pause"),
    pytest.param("POST", "/api/autonomy/run", {"task_id": 999999}, id="autonomy-run"),
    pytest.param("POST", "/api/services/action",
                 {"serviceId": "lloyd-backend", "action": "restart"},
                 id="services-restart"),
    pytest.param("POST", "/api/automod/drain", {"on": False}, id="automod-drain"),
    pytest.param("POST", "/api/backlog/task-create",
                 {"name": "gating probe", "board": "lloyd", "status": "draft"},
                 id="backlog-create"),
]

# Four of those five are routes a browser drives. `/api/automod/drain` (index
# 3) is not: it keeps its own loopback-only guard
# (`app/routers/automod.py::_is_loopback`, asserted present by
# `tests/test_automod_hardening.py`), because its only caller is the promoter on
# this box and a tab that could arm the drain is a tab that can refuse every
# user turn for up to 10 minutes. This item puts a network gate in front of that
# control; widening it is not this item's to do, so the tailnet half of clause 2
# is asserted over these four and drain's tailnet refusal is pinned to its own
# guard in `test_the_drain_refusal_from_the_tailnet_comes_from_its_own_guard`.
BROWSER_SIDE_EFFECTING = SIDE_EFFECTING[:3] + SIDE_EFFECTING[4:]

# The one `/api/*` websocket route (only `@router.websocket` in the app, at
# `app/routers/lsp.py:102`). Query carries a workspace because the handler
# spawns a language server against it; the recorder below replaces the spawn.
LSP_WS = "/api/lsp/python"


def _client(peer: str, app=None) -> httpx.AsyncClient:
    """An app with a chosen *socket* peer address and no lifespan.

    `httpx.ASGITransport` puts `peer` straight into the ASGI scope's `client`,
    which is the same field uvicorn fills from the socket — so this is the
    value a producer hands the middleware stack, with no real socket needed.
    """
    transport = httpx.ASGITransport(app=app or server.app, client=(peer, 5555))
    return httpx.AsyncClient(transport=transport, base_url="http://lloyd-test")


async def _ws_handshake(app, path: str, peer: str) -> tuple[list[str], list[dict]]:
    """Drive one websocket scope through `app` from socket `peer`.

    Returns the messages the app sent back and, for a refusal, nothing else
    ran; the caller asserts on the send sequence. `websocket.close` *before*
    `websocket.accept` is the ASGI rejection — uvicorn turns that into an HTTP
    403 on the handshake, and the route body never executes.
    """
    scope = {
        "type": "websocket",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "scheme": "ws",
        "server": ("lloyd-test", 80),
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"workspace=%2Ftmp",
        "root_path": "",
        "subprotocols": [],
        "headers": [(b"host", b"lloyd-test"),
                    (b"connection", b"upgrade"),
                    (b"upgrade", b"websocket"),
                    (b"sec-websocket-key", b"cQ2lu6f8UV0eEhZVaWl0Lg=="),
                    (b"sec-websocket-version", b"13")],
        "client": (peer, 5555),
    }
    sent: list[dict] = []
    queue: asyncio.Queue = asyncio.Queue()
    await queue.put({"type": "websocket.connect"})

    async def receive() -> dict:
        return await queue.get()

    async def send(message: dict) -> None:
        sent.append(message)
        if message["type"] == "websocket.accept":
            # Accepted: hang up so the handler's pumps end instead of blocking.
            await queue.put({"type": "websocket.disconnect", "code": 1000})

    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(app(scope, receive, send), timeout=10)
    return [m["type"] for m in sent], sent


class _FakePool:
    def __init__(self, calls: list) -> None:
        self._calls = calls
        self._paused = False

    @property
    def paused(self) -> bool:
        return self._paused

    def pause(self, paused: bool = True, owner: str = "operator",
              holder_kind: str = "", actor: str | None = None,
              release_at=None, ttl_minutes=None) -> None:
        # `release_at`/`ttl_minutes` (#4938) are taken and NOT recorded: what this file
        # grades is that a trusted peer's pause POST reaches the pool through the gate,
        # and the declared end's own persistence, round-trip and clearing are pinned by
        # tests/test_pause_actor_attribution.py over a real WorkerPool. They are in the
        # signature because the route forwards both on EVERY call, so a double that
        # could not take them TypeErrors on a request that has no release in it at all
        # — which is exactly how these five nodes went red on the first gate run.
        # `holder_kind` is the route's #2498 parameter, and this double takes it
        # with no usable default on purpose: a double that accepted the argument and
        # discarded it stays green through a route that stopped threading a kind at
        # all, which would quietly turn every harness's hold back into a person's.
        # So the double refuses an absent kind and records the one it was given —
        # "did the handler execute" now includes "with which holder kind". The
        # kind's own semantics are pinned in tests/test_workers_router.py.
        # `actor` is the route's #2615 third field and takes the opposite shape:
        # `None` here is a VALUE, not a missing argument — a call that names no
        # actor is legal, and the pool records it as `unattributed` — so refusing an
        # absent one would refuse a request the route is allowed to make. It stays on
        # the instance, not in `_calls`, because that tuple is what the reachability
        # assertions below compare against; what the journal records for a named
        # caller is pinned in tests/test_workers_router.py.
        assert holder_kind, "the pause route reached the pool without a holder kind"
        self._actor = actor
        self._paused = paused
        self._calls.append(("workers/pause", paused, holder_kind))


@pytest.fixture
def reached(monkeypatch, tmp_path):
    """Neutralise every side effect and record what the handlers did.

    Empty `reached` after a request means the middleware refused it on the way
    in — the assertion that makes a pass mean "gated" rather than "answered".
    """
    calls: list = []

    monkeypatch.setattr(workers_router, "get_pool", lambda: _FakePool(calls))
    monkeypatch.setattr(services_router, "restart_process",
                        lambda name: (calls.append(("services/restart", name)) or (True, "simulated")))
    monkeypatch.setattr(services_router, "start_process",
                        lambda name: (calls.append(("services/start", name)) or (True, "simulated")))
    monkeypatch.setattr(services_router, "stop_process",
                        lambda name: (calls.append(("services/stop", name)) or (True, "simulated")))

    async def _fake_run_task(task_id):
        calls.append(("autonomy/run", task_id))
        return {"ok": True, "task_id": task_id}

    monkeypatch.setattr("app.autonomy.run_task", _fake_run_task)

    def _fake_set_drain(on, ttl_s=180.0):  # noqa: ARG001
        calls.append(("automod/drain", on))
        return 0.0

    monkeypatch.setattr(automod_router, "set_drain", _fake_set_drain)

    # Backlog create scans the whole board corpus for the board map and writes
    # into the vault; both are replaced so the test stays hermetic, and the
    # write itself is recorded rather than performed.
    monkeypatch.setattr(backlog_router, "_BACKLOG_DIR", tmp_path / "backlog")
    monkeypatch.setattr(backlog_router, "_backlog_board_map", lambda: {"lloyd": 1})

    def _record_write(filepath, fm, body):  # noqa: ANN001
        calls.append(("backlog/write", filepath.name))

    monkeypatch.setattr(backlog_router, "_write_task_file", _record_write)

    # The LSP websocket handler spawns a language server per connection rooted
    # at the query's workspace. Replaced with a recorder, so an accepted
    # connection proves the scope reached the route without launching pyright.
    async def _fake_spawn_ls(language, workspace):  # noqa: ARG001
        calls.append(("lsp/spawn", language))
        return None

    monkeypatch.setattr("app.routers.lsp._spawn_ls", _fake_spawn_ls)

    return calls


async def _hit(client, method, path, body, headers=None):
    if method == "POST":
        return await client.post(path, json=body, headers=headers)
    return await client.get(path, headers=headers)


def _detail_is_the_gate(response) -> str:
    """The refusal body text, so a caller can assert *this* gate said no."""
    return response.text


# ── clause 1: unverified peer is refused on the side-effecting surface ───────

@pytest.mark.parametrize("peer", UNTRUSTED, ids=["lan", "public"])
@pytest.mark.parametrize(("method", "path", "body"), SIDE_EFFECTING)
async def test_untrusted_peer_is_refused_before_the_handler_runs(
        reached, peer, method, path, body):
    """No credential, no fingerprint, peer outside loopback and the trusted
    networks: refused with 401/403, and the handler never ran."""
    async with _client(peer) as client:
        r = await _hit(client, method, path, body)
    assert r.status_code in (401, 403), (
        f"{method} {path} from {peer} returned {r.status_code}; "
        "an unverified peer must not reach a side-effecting route")
    assert server.REFUSAL_DETAIL in _detail_is_the_gate(r), (
        f"{method} {path} from {peer} answered {r.status_code} {r.text[:200]}; "
        "expected this gate's refusal detail, not a route's own 403")
    assert reached == [], f"{path} executed for untrusted peer {peer}: {reached}"


@pytest.mark.parametrize("peer", UNTRUSTED, ids=["lan", "public"])
async def test_untrusted_peer_is_refused_on_a_read_route(reached, peer):
    """The gate covers reads too — `/api/sessions` is what leaked real session
    data from the LAN address at triage."""
    async with _client(peer) as client:
        r = await client.get("/api/sessions")
    assert r.status_code in (401, 403)
    assert server.REFUSAL_DETAIL in _detail_is_the_gate(r), r.text[:200]
    assert reached == []


# ── clause 2: loopback and the tailnet keep working ─────────────────────────

@pytest.mark.parametrize("peer", TRUSTED, ids=["loopback", "tailnet"])
@pytest.mark.parametrize(("method", "path", "body"), BROWSER_SIDE_EFFECTING)
async def test_trusted_peers_still_reach_the_same_routes(
        reached, peer, method, path, body):
    """127.0.0.1 is the autonomy ticker and LiveKit worker's path;
    100.93.123.77 is what the tailnet browser presents after Vite's `xfwd`
    rewrite. Neither may see 401/403, and both must actually execute."""
    async with _client(peer) as client:
        r = await _hit(client, method, path, body)
    assert r.status_code not in (401, 403), (
        f"{method} {path} from trusted peer {peer} got {r.status_code}: {r.text[:200]}")
    assert r.status_code == 200, f"{path} from {peer}: {r.status_code} {r.text[:200]}"
    assert reached, f"{path} reported 200 from {peer} without executing anything"


async def test_the_drain_still_executes_for_its_only_real_caller(reached):
    """Loopback is the promoter's path and the gate must not touch it: a gate
    that refused the promoter's own drain call would stop the self-modification
    loop from landing anything at all."""
    async with _client(LOOPBACK) as client:
        r = await _hit(client, "POST", "/api/automod/drain", {"on": True})
    assert r.status_code == 200, r.text[:200]
    assert reached == [("automod/drain", True)], reached


async def test_the_drain_refusal_from_the_tailnet_comes_from_its_own_guard(reached):
    """A tailnet peer is refused on `/api/automod/drain` — but by the route's
    pre-existing loopback-only guard, not by this gate.

    The distinction is what clause 2 is actually about: the new middleware must
    not be the thing that breaks a working caller, and the drain was never
    reachable from off-loopback (`app/routers/automod.py::_is_loopback` refused
    it first, and `tests/test_automod_hardening.py` pins that guard). Relaxing
    that guard to "trusted network" would widen the most dangerous control in
    the app for the sake of a test expectation, so the refusal is kept and its
    *author* is pinned here: the middleware let the request through to the
    route, and the route said no in its own words.
    """
    async with _client(TAILNET) as client:
        r = await client.post("/api/automod/drain", json={"on": True})
    assert r.status_code == 403, r.text[:200]
    assert "loopback-only" in r.text, r.text[:200]
    assert server.REFUSAL_DETAIL not in r.text, r.text[:200]
    assert reached == [], f"drain executed anyway: {reached}"


# ── clause 3: the decision is the peer address, never a header ──────────────

async def test_x_forwarded_for_cannot_buy_the_loopback_bypass(reached):
    """A LAN peer claiming `X-Forwarded-For: 127.0.0.1` is still refused.

    What this pins is that the gate reads one field and no header. Under
    `httpx.ASGITransport` uvicorn's `proxy_headers` middleware never runs, so
    the header is inert here by construction — and inert in production too for
    this peer, since uvicorn only honours it from an address already in
    `forwarded_allow_ips`. It is the header that would matter to a gate written
    the obvious wrong way, which is the way it must not be written: triage saw
    `X-Forwarded-For: 203.0.113.9` flip a loopback `POST /api/automod/drain`
    from 200 to 403. `TestProducerComposesWithTheProxy` runs the same claim
    with the real producer in front of the gate.

    `workers/pause` carries the assertion rather than `automod/drain` because
    its only guard is this middleware — drain would answer 403 from its own
    loopback check and the test would pass at base for a reason it does not
    test.
    """
    async with _client(LAN) as client:
        r = await client.post("/api/workers/pause", json={"paused": True},
                              headers={"X-Forwarded-For": LOOPBACK})
    assert r.status_code in (401, 403), (
        f"peer {LAN} with X-Forwarded-For: 127.0.0.1 got {r.status_code}")
    assert server.REFUSAL_DETAIL in _detail_is_the_gate(r), r.text[:200]
    assert reached == []


@pytest.mark.parametrize("header_value", [TAILNET, LOOPBACK], ids=["tailnet", "loopback"])
async def test_a_header_claiming_a_forged_origin_does_not_evict_a_trusted_peer(
        reached, header_value):
    """The mirror image: a loopback peer carrying a header naming another
    address is still served, so the gate reads one field and nothing else.
    Same route as the test above — `workers/pause`, whose only guard is this
    middleware.

    Note the `127.0.0.1` case is not the same claim as the test above: with the
    real producer running, uvicorn would rewrite this peer to the header's
    value, and it happens to land on loopback, which is permitted either way.
    What this file asserts *with* the producer running is
    `test_a_forged_xff_prefix_loses_to_the_right_to_left_scan`.
    """
    async with _client(LOOPBACK) as client:
        r = await client.post("/api/workers/pause", json={"paused": True},
                              headers={"X-Forwarded-For": header_value})
    assert r.status_code == 200, r.text[:200]
    # The body names no kind, so what the pool must be handed is `person` — #2498's
    # safe default asserted across the gating middleware, not just on the route.
    assert reached == [("workers/pause", True, "person")], reached


# ── clause 4: the pre-auth exemption is the two named health probes ─────────

@pytest.mark.parametrize("path", ["/health", "/health/deep"], ids=["health", "health-deep"])
@pytest.mark.parametrize("peer", UNTRUSTED + TRUSTED,
                         ids=["lan", "public", "loopback", "tailnet"])
async def test_health_probes_stay_reachable_from_every_peer(path, peer):
    """A watchdog must be able to ask "is it alive" from anywhere. Both probes
    answer with the health payload from every peer — 200 once startup is
    complete, 503 while it is not (no lifespan runs here) — and never with the
    gate's 401/403. `commit` in the body is the positive control that the
    request reached the health handler rather than some other 2xx/5xx."""
    async with _client(peer) as client:
        r = await client.get(path)
    assert r.status_code not in (401, 403), (
        f"{path} from {peer} was gated: {r.status_code} {r.text[:200]}")
    assert server.REFUSAL_DETAIL not in r.text, r.text[:200]
    assert "commit" in r.json(), f"{path} did not reach the health handler: {r.text[:200]}"


async def test_the_exemption_is_not_a_prefix_match(reached):
    """`/api/health` is not a route and is not exempt — an untrusted peer gets
    the gate's refusal, not the 404 a pass-through would produce. `/health`
    being exempt cannot leak to any `/api/*` path however it is named.

    The 404 is what an untrusted peer *would* see if the exemption were written
    as a prefix match on `/health`, so the assertion is on the status *and* the
    author of the refusal.
    """
    async with _client(LAN) as client:
        r = await client.get(NOT_A_ROUTE)
    assert r.status_code in (401, 403), (
        f"{NOT_A_ROUTE} from {LAN} returned {r.status_code}; expected the gate's "
        "refusal rather than the route's 404")
    assert server.REFUSAL_DETAIL in _detail_is_the_gate(r), r.text[:200]
    assert reached == []


async def test_the_rest_of_the_api_stays_gated_from_an_untrusted_peer(reached):
    """The exemption is two exact paths; the read surface around it is not."""
    async with _client(LAN) as client:
        for path in ("/api/sessions", "/api/autonomy/tasks", "/api/backlog/tasks",
                     "/api/workers/queue", "/api/services"):
            r = await client.get(path)
            assert r.status_code in (401, 403), f"{path} from {LAN}: {r.status_code}"
            assert server.REFUSAL_DETAIL in _detail_is_the_gate(r), f"{path}: {r.text[:200]}"
    assert reached == []


async def test_a_cors_preflight_passes_and_a_bare_options_does_not(reached):
    """The CORS bypass admits a preflight, not every OPTIONS.

    Browsers send a preflight with no custom headers, so refusing one would
    break a trusted cross-origin client for no gain — but `OPTIONS` without
    `Access-Control-Request-Method` is something no browser sends, and passing
    it through reaches the router, which answers 405 for a real path and 404 for
    a made-up one. That is a path-existence oracle handed to exactly the peers
    this gate exists to refuse, on the one HTTP method the gate otherwise let
    through untouched.

    So both halves are pinned from the untrusted peer — the preflight is served
    (200, with the CORS answer), the bare OPTIONS is refused by the gate — and
    the trusted peer's bare OPTIONS is confirmed to still be the router's 405,
    so the narrowing cost a legitimate caller nothing it had before.
    """
    preflight = {"Origin": "https://goliath.test",
                 "Access-Control-Request-Method": "POST"}
    async with _client(LAN) as client:
        r = await client.request("OPTIONS", "/api/sessions", headers=preflight)
        assert r.status_code == 200, r.text[:200]
        assert r.headers.get("access-control-allow-methods"), (
            "the preflight was not answered by the CORS middleware")
        bare = await client.options("/api/sessions")
    assert bare.status_code in (401, 403), (
        f"bare OPTIONS from {LAN} returned {bare.status_code}; expected the "
        "gate's refusal rather than the router's answer")
    assert server.REFUSAL_DETAIL in _detail_is_the_gate(bare), bare.text[:200]
    assert reached == []
    async with _client(TAILNET) as client:
        trusted_bare = await client.options("/api/sessions")
    assert trusted_bare.status_code == 405, (
        f"bare OPTIONS from {TAILNET} returned {trusted_bare.status_code}; the "
        "router's 405 is its pre-existing answer and the gate must not change it")


# ── #2715: the authority the preflight exception cites has to resolve ────────

#: A citation into the installed starlette package, as the gate's comment writes
#: it: `starlette/<path>.py[:NN[-MM]]`. Only starlette is matched, because the same
#: comment cites `tests/test_api_client_gating.py` and `tests` is a directory of
#: this repo rather than an installed distribution — a pattern over every
#: `a/b.py:NN` would ask `find_spec("tests")` about it and report the helper's own
#: limits as rot.
_STARLETTE_CITATION = re.compile(r"starlette/[\w./-]+\.py(?::\d+(?:-\d+)?)?")

#: The citation `server.py`'s preflight comment carried until #2715: starlette's
#: CORS module filed under a plural `middlewares` directory the distribution has
#: never shipped, next to the name of a preflight helper it has never defined.
#: It is the negative control for the helper below. The two halves are joined at
#: runtime so the tree-wide absence check #2715 is graded with keeps returning
#: nothing even though this file has to name the string to resolve it — a fix that
#: left the bad citation standing in the test written to catch it would leave a
#: reader no way to tell that from a round that never tried.
STALE_CORS_CITATION = "starlette/middleware" + "s/cors.py"


def _installed_starlette_file(citation: str) -> tuple[Path, tuple[int, int] | None] | None:
    """`starlette/middleware/cors.py:91` → the file, and the span it anchors to; None if absent.

    The search root is the package's own directory as `importlib.util.find_spec`
    reports it, never a `.venvs/lloyd/lib/python3.12/site-packages/...` literal.
    That is the whole reason for the helper: the gate rebuilds its test venv only
    when `requirements.txt`/`requirements.lock` change, so an interpreter-relative
    path written at authoring time names a tree the run that would notice a moved
    module is not standing in, and the answer has to come from the interpreter
    that is answering.

    None is the answer this exists to produce. `test_architecture_coverage_doc_claims.py`
    resolves its citations against the checkout, the vault and the data root, and
    none of those contains `site-packages`, so nothing ever graded the gate's own
    comment — which is how one plural-directory spelling of this module sat in the
    code for a month behind a doc exemption whose stated reason named the wrong
    package as well (#2715). That spelling is `STALE_CORS_CITATION`, which the node
    after the passing one resolves through here and expects not to find.
    """
    pkg, _, rest = citation.partition("/")
    spec = importlib.util.find_spec(pkg)
    assert spec is not None and spec.origin, (
        f"{pkg} is not importable in this interpreter, so `{citation}` could not be "
        "checked either way — this is the helper failing, not the citation rotting")
    anchor = citation.split(":", 1)[1] if ":" in citation else ""
    start_txt, _, end_txt = anchor.partition("-")
    span = (int(start_txt), int(end_txt or start_txt)) if start_txt.isdigit() else None
    for search in (spec.submodule_search_locations or []):
        candidate = Path(search) / rest.partition(":")[0]
        if candidate.is_file():
            return candidate, span
    return None


def test_the_starlette_citation_in_the_preflight_comment_resolves_in_the_package():
    """#2715 clauses 1 and 2: the gate states its authority and that authority is there.

    `ApiPeerGate` decides which untrusted peers get an answer at all, and its one
    exception — a real CORS preflight — is justified by pointing at starlette for
    the definition of "real". Until this round that pointer named a plural
    directory and a helper symbol, and the installed package (starlette 1.3.1,
    `requirements.lock:163`) has the CORS module under a singular `middleware/` and
    defines no such symbol, so a reader checking whether Lloyd's exception and
    starlette's agree could reach neither half of it. No existing check could have
    caught that: the citation lives in a comment, and the doc-citation node's roots
    stop outside `site-packages`.

    So the citation is read back out of the loaded gate's own source — comment and
    code cannot then disagree about which file they name — and resolved through
    `find_spec`. Three things are pinned: the comment still names
    `access-control-request-method` as the field starlette keys on; the cited file
    exists in the installed package; and the anchored line really is the branch
    that tests that header, which is what a starlette bump that moves the file or
    rewrites the test now reports.
    """
    comment = inspect.getsource(server.ApiPeerGate.__call__)
    assert "access-control-request-method" in comment, (
        "the preflight comment no longer names the header that distinguishes a "
        "preflight from a bare OPTIONS, which is the whole justification for the "
        "exception the branch implements")
    cited = [m.group(0) for m in _STARLETTE_CITATION.finditer(comment)]
    assert cited, (
        "the preflight comment cites no starlette module: the exception is now "
        "asserting its own definition, which is the uncheckable state #2715 opened")
    cors = [c for c in cited if c.startswith("starlette/middleware/cors.py")]
    assert cors, (
        f"the preflight comment cites {cited} — the preflight answer comes from "
        "starlette's CORS middleware, so that is the module the comment has to name")
    for citation in cited:
        resolved = _installed_starlette_file(citation)
        assert resolved is not None, (
            f"the gate's comment cites `{citation}`, which is no file of the "
            "installed starlette package: a reader following the peer gate's one "
            "exception lands nowhere and cannot check what it defers to")
        path, span = resolved
        assert span is not None, (
            f"`{citation}` carries no line anchor, so the claim that starlette "
            "tests that header there has nothing to be checked against")
        line = path.read_text(encoding="utf-8", errors="replace").splitlines()[span[0] - 1]
        assert "access-control-request-method" in line.lower() and "OPTIONS" in line, (
            f"the comment says starlette keys the preflight on that header at "
            f"`{citation}`, but the installed file's line {span[0]} is {line.strip()!r}")


def test_the_starlette_citation_helper_reports_a_module_the_package_does_not_have():
    """The resolver above has to be able to say no, or it grades nothing.

    `STALE_CORS_CITATION` is the citation this round deleted from `server.py`: the
    CORS module filed under a plural directory starlette has never shipped. It goes
    through the same helper from the same `find_spec` root and has to come back
    unresolved. That single assert is what turns the passing node above from a
    tautology into a check — the same shape as
    `test_a_cors_preflight_passes_and_a_bare_options_does_not`, which pins the
    gated bare `OPTIONS` beside the preflight it lets through.
    """
    assert _installed_starlette_file(STALE_CORS_CITATION) is None, (
        f"`{STALE_CORS_CITATION}` resolved inside the installed package, so the "
        "helper is answering from somewhere other than `find_spec` and every "
        "resolution above is vacuous")


# ── clause 5: the control that works today keeps working ────────────────────

@pytest.fixture
def one_device_allowlist(tmp_path, monkeypatch):
    """A `clients.json` with exactly one enrolled device."""
    cert_dir = tmp_path / "cert"
    cert_dir.mkdir()
    (cert_dir / "clients.json").write_text(json.dumps({
        "alansrobotlabs-imac": {"fingerprint": "AA:BB:CC:DD"},
    }))
    monkeypatch.setattr(server, "CLIENTS_JSON", cert_dir / "clients.json")
    return "AABBCCDD"


@pytest.mark.parametrize("peer", TRUSTED, ids=["loopback", "tailnet"])
async def test_a_known_fingerprint_from_a_trusted_network_is_still_served(
        reached, one_device_allowlist, peer):
    async with _client(peer) as client:
        r = await client.get("/api/sessions",
                             headers={"x-client-fingerprint": one_device_allowlist})
    assert r.status_code == 200, r.text[:200]


async def test_an_unknown_fingerprint_from_a_trusted_network_is_still_refused(
        reached, one_device_allowlist):
    """Revocation semantics, unchanged: a cert-bearing client whose
    fingerprint is absent from `clients.json` gets 403 with the same detail.
    No behavioural test covered this branch before #683. The detail is the cert
    branch's own, so the assertion also rules out the network rule firing."""
    async with _client(TAILNET) as client:
        r = await client.get("/api/sessions",
                             headers={"x-client-fingerprint": "DEADBEEF"})
    assert r.status_code == 403
    assert "client cert revoked or unknown" in r.json()["detail"]
    assert server.REFUSAL_DETAIL not in r.text
    assert reached == []


async def test_a_known_fingerprint_does_not_open_an_untrusted_network(
        reached, one_device_allowlist):
    """The allowlist is not proof of possession, so it cannot substitute for
    the network check: an enrolled fingerprint arriving from the LAN is still
    refused, on the network rule rather than the cert rule."""
    async with _client(LAN) as client:
        r = await client.get("/api/sessions",
                             headers={"x-client-fingerprint": one_device_allowlist})
    assert r.status_code in (401, 403)
    assert server.REFUSAL_DETAIL in _detail_is_the_gate(r), r.text[:200]
    assert reached == []


async def test_an_enrolled_device_is_still_named_to_the_route(reached,
                                                              one_device_allowlist):
    """The recognised name has to survive the gate to reach `request.state`.

    This is the half of the allowlist the *refusal* tests cannot see. The gate
    used to set `client_name` through starlette's `Request`; as a plain-ASGI
    middleware it writes `scope["state"]` and the route reads it back through
    `request.state`, and if the two disagreed no request would fail — `name`
    would simply come back null. Two live behaviours depend on it:
    `/api/system/identity` reports the name the server derived for a device
    (`app/routers/system.py`), and `DELETE /api/system/clients/{name}` compares
    the target against that same derived name and refuses the match — a footgun
    reminder, not a control, since the name is the caller's own header and
    withholding it walks past the comparison (#2207; the enforceable check there
    is the `confirm` body, pinned by `tests/test_system_revoke_confirm.py`). A
    null caller disables the comparison silently, which is why the propagation has
    to be asserted and not assumed.

    Asserted through `/api/system/identity` because that route's whole response
    *is* the propagation, so there is no wrapper between the middleware's write
    and the read to take it on trust.

    `verified` is in the expected payload because #2207 added it: the name is
    derived from a header the caller chose, so the response has to say it did not
    attest it. `False` here is the point of the field, not an accident of the
    fixture — see `tests/test_system_identity_honesty.py` for what would make it
    true and why nothing on this box does.
    """
    async with _client(TAILNET) as client:
        r = await client.get("/api/system/identity",
                             headers={"x-client-fingerprint": one_device_allowlist})
    assert r.status_code == 200, r.text[:200]
    assert r.json() == {
        "name": "alansrobotlabs-imac",
        # `clients.json` stores "AA:BB:CC:DD" and Vite forwards the hex either
        # way, so the gate normalises to upper-case with the separators stripped
        # (`server._cert_fingerprint`) and that is what a handler sees.
        "fingerprint": "AABBCCDD",
        "verified": False,
    }


# ── seam: the ASGI scope type — /api/* is not HTTP-only ─────────────────────

class TestWebSocketScope:
    """`/api/lsp/{language}` must fall to the same rule as its HTTP siblings.

    `app/routers/lsp.py:102` accepts a websocket on an `/api/*` path and spawns
    a language-server subprocess against a workspace path taken from the query
    string. The gate that replaced `_require_client_cert` used to be registered
    with `@app.middleware("http")`, which starlette wraps in
    `BaseHTTPMiddleware` — and that class returns before dispatching anything
    that is not an `http` scope (`starlette/middleware/base.py:101-104`). With
    the HTTP gate in place and the websocket path ungated, a LAN peer was
    accepted and asked to spawn while the same peer's `GET /api/sessions`
    answered 403 (measured on this round's first commit).
    """

    @pytest.mark.parametrize("peer", UNTRUSTED, ids=["lan", "public"])
    async def test_an_untrusted_peer_cannot_open_the_lsp_socket(self, reached, peer):
        types, sent = await _ws_handshake(server.app, LSP_WS, peer)
        assert types[:1] == ["websocket.close"], (
            f"{LSP_WS} from {peer} produced {types}; expected a close before any "
            "accept, which is the ASGI form of a refused handshake")
        assert "websocket.accept" not in types, f"{peer} was accepted: {sent}"
        assert sent[0]["code"] == server.REFUSAL_CLOSE_CODE, sent
        assert server.REFUSAL_DETAIL in sent[0]["reason"], sent
        assert reached == [], f"the LSP route ran for {peer}: {reached}"

    @pytest.mark.parametrize("peer", TRUSTED, ids=["loopback", "tailnet"])
    async def test_a_trusted_peer_still_opens_the_lsp_socket(self, reached, peer):
        types, sent = await _ws_handshake(server.app, LSP_WS, peer)
        assert types[:1] == ["websocket.accept"], (
            f"{LSP_WS} from trusted peer {peer} produced {types}: {sent}")
        assert reached == [("lsp/spawn", "python")], (
            f"accepted from {peer} but never reached the route: {reached}")

    async def test_the_refusal_closes_before_accept_rather_than_after(self, reached):
        """Ordering is the whole difference between "refused" and "accepted,
        then dropped": `websocket.close` before `websocket.accept` is what
        uvicorn answers with an HTTP 403, after it is a 101 followed by a
        close, which would have run the handler.
        """
        types, sent = await _ws_handshake(server.app, LSP_WS, LAN)
        assert types.index("websocket.close") < (
            types.index("websocket.accept") if "websocket.accept" in types else len(types))
        assert types == ["websocket.close"], sent
        assert reached == []


# ── seam: the transport producer — uvicorn's ProxyHeadersMiddleware ─────────

@pytest.fixture(scope="module")
def producer_stack():
    """The app exactly as uvicorn boots it, not as the test would like it.

    `server.py:362` calls `uvicorn.run(app, ...)`, and `uvicorn.config.Config`
    wraps the app in `ProxyHeadersMiddleware` whenever `proxy_headers` is true,
    which is the default, with `forwarded_allow_ips` defaulting to
    `127.0.0.1` (`uvicorn/config.py:207, 339-340, 476-477`). That middleware
    rewrites `scope["client"]` — the single field the gate is required to read
    — so a test of the gate that skips it is testing a stack production does not
    run. `Config.load()` builds the real one; the two asserts here say out loud
    that it still has the shape this file depends on, so if uvicorn ever stops
    applying it by default these tests report that instead of quietly passing
    against the bare app.
    """
    cfg = Config(app=server.app, host="0.0.0.0", port=8080, log_config=None)
    cfg.load()
    assert cfg.proxy_headers is True, "uvicorn no longer applies proxy_headers by default"
    assert type(cfg.loaded_app).__name__ == "ProxyHeadersMiddleware", (
        f"the app is no longer fronted by the producer this file pins: "
        f"{type(cfg.loaded_app).__name__}")
    return cfg.loaded_app


class TestProducerComposesWithTheGate:
    """The peer the gate decides on is the peer uvicorn computed.

    Vite's `/api` proxy runs with `xfwd: true`
    (`server.proxy` in `web/vite.config.ts`), so it hands the backend a loopback socket
    plus `X-Forwarded-For: <browser address>`; uvicorn honours that because
    loopback is in `forwarded_allow_ips`, and scans the list right-to-left for
    the first address it does not trust (`proxy_headers.py:131-146`,
    `_TrustedHosts.get_trusted_client_host`). Two consequences, one in each
    direction: the tailnet browser must be *allowed* although its socket is
    loopback-adjacent, and a client that prepends a trusted address to the
    chain must not get it.
    """

    async def test_the_tailnet_browser_path_through_the_producer_is_served(
            self, reached, producer_stack):
        """Socket 127.0.0.1 (Vite) + `X-Forwarded-For: 100.93.123.77` (Chrome on
        alansrobotlabs-imac) is the live Mission Control request. Rewritten peer
        is the tailnet, which is in the default trusted set.
        """
        async with _client(LOOPBACK, producer_stack) as client:
            r = await client.post("/api/workers/pause", json={"paused": True},
                                  headers={"X-Forwarded-For": TAILNET})
        assert r.status_code == 200, r.text[:200]
        assert server.REFUSAL_DETAIL not in r.text
        # Through the real producer too, the pool is handed `person` for a body
        # that names no kind (#2498's safe default).
        assert reached == [("workers/pause", True, "person")], reached

    @pytest.mark.parametrize("xff", [LAN, PUBLIC], ids=["lan-browser", "public-browser"])
    async def test_a_non_trusted_browser_behind_the_same_producer_is_refused(
            self, reached, producer_stack, xff):
        """The same loopback socket, a different browser. This is the
        differential that a bare-app test cannot produce: without the producer
        the peer is `127.0.0.1` and the request is served, so only with
        uvicorn's rewrite in place does the gate see the LAN/public address —
        which is also what makes the gate's loopback bypass *not* a hole for a
        LAN-sourced browser session. Losing LAN browser sessions is needs-a-
        person clause 2 on the item.
        """
        async with _client(LOOPBACK, producer_stack) as client:
            r = await client.get("/api/sessions", headers={"X-Forwarded-For": xff})
        assert r.status_code in (401, 403), (
            f"/api/sessions via the producer with XFF {xff} returned "
            f"{r.status_code}; the gate must decide on the rewritten peer")
        assert server.REFUSAL_DETAIL in _detail_is_the_gate(r), r.text[:200]
        assert reached == []

    async def test_a_forged_xff_prefix_loses_to_the_right_to_left_scan(
            self, reached, producer_stack):
        """`X-Forwarded-For: 127.0.0.1, 192.168.50.77` resolves to the LAN.

        A chain is appended to by each proxy, so uvicorn scans it from the
        right and takes the first address it does not trust — the client's own
        entry is the leftmost and therefore the last thing consulted. If the
        scan ran left-to-right, or the gate read the header itself, this
        request would be a loopback peer and Mission Control's most
        side-effecting route would answer. `proxy_headers.py:131-136`.
        """
        async with _client(LOOPBACK, producer_stack) as client:
            r = await client.post("/api/workers/pause", json={"paused": True},
                                  headers={"X-Forwarded-For": f"{LOOPBACK}, {LAN}"})
        assert r.status_code in (401, 403), (
            f"a chain naming loopback first returned {r.status_code}; "
            "uvicorn's scan should have resolved the peer to the LAN address")
        assert server.REFUSAL_DETAIL in _detail_is_the_gate(r), r.text[:200]
        assert reached == []

    async def test_an_xff_from_an_untrusted_socket_is_ignored_entirely(
            self, reached, producer_stack):
        """A direct-from-LAN client cannot launder itself onto the tailnet:
        `forwarded_allow_ips` is loopback only, so the producer leaves the
        scope's peer at the socket address and the header is inert. This is
        clause 3's claim re-run with the producer actually present.
        """
        async with _client(LAN, producer_stack) as client:
            r = await client.post("/api/workers/pause", json={"paused": True},
                                  headers={"X-Forwarded-For": TAILNET})
        assert r.status_code in (401, 403), r.status_code
        assert server.REFUSAL_DETAIL in _detail_is_the_gate(r), r.text[:200]
        assert reached == []

    async def test_the_websocket_suffering_through_the_producer_is_the_same_decision(
            self, reached, producer_stack):
        """Both seams at once: the scope type is `websocket` and the peer is
        the producer's rewrite of a header chain. A tailnet browser's LSP
        connection through Vite must survive the two together, or the IDE tab's
        language features break even though every HTTP call works.
        """
        app = producer_stack
        # ProxyHeadersMiddleware passes `websocket` scopes through the same
        # client-rewrite branch, so the scope below arrives at the gate with
        # the tailnet peer the header names.
        scope_app = app

        async def drive(peer: str):
            return await _ws_handshake_with_xff(scope_app, LSP_WS, peer, TAILNET)

        types, sent = await drive(LOOPBACK)
        assert types[:1] == ["websocket.accept"], (
            f"tailnet browser LSP through the producer produced {types}: {sent}")
        assert reached == [("lsp/spawn", "python")], reached

    async def test_a_websocket_from_a_forged_producer_chain_is_refused(
            self, reached, producer_stack):
        """The refusal half of the same composition: LAN socket chain naming
        loopback first must not open the LSP socket, so no language server is
        spawned for a peer the HTTP gate would refuse.
        """
        types, sent = await _ws_handshake_with_xff(
            producer_stack, LSP_WS, LOOPBACK, f"{LOOPBACK}, {LAN}")
        assert types[:1] == ["websocket.close"], (
            f"forged chain produced {types}: {sent}")
        assert "websocket.accept" not in types, sent
        assert server.REFUSAL_DETAIL in sent[0]["reason"], sent
        assert reached == [], reached


async def _ws_handshake_with_xff(app, path: str, peer: str, xff: str):
    """`_ws_handshake` with an `X-Forwarded-For` header in the upgrade request.

    Vite's websocket proxy forwards the upgrade with `xfwd`, so this is the
    shape the backend actually sees for a proxied LSP connection.
    """
    sent: list[dict] = []
    queue: asyncio.Queue = asyncio.Queue()
    await queue.put({"type": "websocket.connect"})
    scope = {
        "type": "websocket",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "scheme": "ws",
        "server": ("lloyd-test", 80),
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"workspace=%2Ftmp",
        "root_path": "",
        "subprotocols": [],
        "headers": [(b"host", b"lloyd-test"),
                    (b"connection", b"upgrade"),
                    (b"upgrade", b"websocket"),
                    (b"x-forwarded-for", xff.encode()),
                    (b"sec-websocket-key", b"cQ2lu6f8UV0eEhZVaWl0Lg=="),
                    (b"sec-websocket-version", b"13")],
        "client": (peer, 5555),
    }

    async def receive() -> dict:
        return await queue.get()

    async def send(message: dict) -> None:
        sent.append(message)
        if message["type"] == "websocket.accept":
            await queue.put({"type": "websocket.disconnect", "code": 1000})

    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(app(scope, receive, send), timeout=10)
    return [m["type"] for m in sent], sent


# ── #2090: the docs surface is not part of the non-`/api/` pass-through ───────
#
# `app = FastAPI(title="Lloyd Mission Control")` passes no `docs_url`,
# `redoc_url` or `openapi_url`, so FastAPI mounts its four docs routes at their
# defaults — the three the URL kwargs name, plus the OAuth2 redirect page
# `FastAPI.setup()` registers by itself whenever `openapi_url` and `docs_url` are
# both set (#2312). None of the four starts with `/api/`, so the pass-through handed
# them to everyone: measured 2026-10-03 from the box's own LAN address
# 192.168.50.108, `/openapi.json` answered 200 with 90,972 bytes — `"title": "Lloyd
# Mission Control"` and 129 paths, the whole route map of Mission Control — on the
# same connection on which `/api/sessions` was refused 403. `/docs` and `/redoc` are
# the browsable renderings of that same document, and on 2026-10-06
# `/docs/oauth2-redirect` answered 200 with FastAPI's own 3,012-byte redirect page
# from that socket while those three were already answering 404.
#
# The deny is in `ApiPeerGate` (`server.DOCS_PATHS`), not in the `FastAPI(...)`
# kwargs, because `scripts/automod/canary.py:192` GETs `/openapi.json` over
# loopback as its boot probe and `scripts/automod/gate.py:2996` fails the
# canary rung on any error it reports: disabling the route would have refused
# every later round. So the tests below are always a differential — the same path
# refused from an untrusted peer and still 200 from loopback.

DOCS = [pytest.param("/openapi.json", id="openapi"),
        pytest.param("/docs", id="docs"),
        pytest.param("/redoc", id="redoc"),
        pytest.param("/docs/oauth2-redirect", id="oauth2-redirect")]


def _served_marker(path: str) -> str:
    """The text an honest 200 from `path` must contain — per path, not app-wide.

    Three of the four docs routes serve a document OF THIS APP, so the app title is
    their positive control: without it, the "the title is absent from the denial"
    asserts below would be satisfied by any empty page and would stop detecting a
    leak. The fourth is not a document of this app. `/docs/oauth2-redirect` is
    FastAPI's fixed redirect page — `<title>Swagger UI: OAuth2 Redirect</title>`,
    3,012 bytes measured over loopback, and zero occurrences of `"Lloyd Mission
    Control"` anywhere in it — so an app-title control on that one path fails while
    the route is serving perfectly well.

    That is the trap in reusing the shared `DOCS` list for the loopback half: the
    honest-looking fix for the resulting red is to relax the assert to a bare 200,
    and a 200 with no content claim is a positive control that has stopped being
    one — the untrusted half would then be comparing a real page against a refusal
    it cannot tell from an empty serve. So the marker travels with the path, the
    title stays asserted on the three that embed it, and the redirect page is
    pinned by the one string only it can produce.
    """
    return "Swagger UI: OAuth2 Redirect" if path == "/docs/oauth2-redirect" \
        else server.app.title

#: A path with no route anywhere, so "what a refusal is supposed to look like" is
#: measured against the app rather than asserted from a literal.
NO_ROUTE = "/definitely-not-a-route"


@pytest.fixture
def serving(monkeypatch):
    """Make `/health` answer 200 rather than 503.

    No lifespan runs in this file, so `app.routers.health._startup_complete` is
    still False and `_health_payload` reports `starting` with 503. The flag is a
    module global that `server.py:480`'s startup hook flips in production;
    flipping it here is the only way to assert the clause as written — "still
    return 200" — instead of settling for "not 401/403", which a widened deny
    returning 403 would still pass... and which is exactly why the assertion is
    on 200 and on the health payload together.
    """
    monkeypatch.setattr(health_router, "_startup_complete", True)


@pytest.mark.parametrize("path", DOCS)
@pytest.mark.parametrize("peer", UNTRUSTED, ids=["lan", "public"])
async def test_an_untrusted_peer_cannot_read_the_docs_surface(peer, path):
    """#2090 clauses 1 and 2: no 200, and no route map, for an untrusted peer.

    A non-200 alone would be a thin claim, so the body is asserted on both sides:
    the denial must carry neither the OpenAPI `paths` object nor the app title
    that three of the four served responses embed, and the *same* path from
    loopback in the same client round must still embed that path's own marker — the
    positive control that keeps the absence assertions from being vacuous. The
    denial is additionally compared to the app's own 404 for `NO_ROUTE`, byte for
    byte with its status: the docs surface disappears for this peer exactly like a
    path that does not exist, so closing it does not hand over a better oracle than
    it already had. `REFUSAL_DETAIL` is asserted *absent* on purpose — it names
    `/api/*`, and quoting it here would tell a LAN peer that a gated docs route is
    behind the denial, which is the thing being hidden.

    The `oauth2-redirect` instance is #2312 clause 2: `/docs/oauth2-redirect`
    from `192.168.50.77` and `203.0.113.9` must answer the same 404 and the same
    22 bytes `NO_ROUTE` answers, and its loopback control is the OAuth2 page's own
    title rather than the app's (`_served_marker`), because that page never carried
    the app title and the marker assert is what proves a real page is being served.
    """
    async with _client(peer) as client:
        refused = await client.get(path)
        control = await client.get(NO_ROUTE)
    async with _client(LOOPBACK) as client:
        served = await client.get(path)

    assert refused.status_code != 200, (
        f"{path} from {peer} answered {refused.status_code}: the docs surface is "
        "still being served to a peer the gate refuses on /api/*")
    assert refused.status_code == 404, (
        f"{path} from {peer}: {refused.status_code}, expected this gate's 404")
    assert '"paths"' not in refused.text, (
        f"{path} from {peer} returned an OpenAPI body anyway: {refused.text[:200]}")
    assert server.app.title not in refused.text, (
        f"{path} from {peer} leaked the app title: {refused.text[:200]}")
    assert server.REFUSAL_DETAIL not in refused.text, refused.text[:200]
    assert (refused.status_code, refused.text) == (control.status_code, control.text), (
        f"{path} from {peer} said {refused.status_code} {refused.text[:120]!r} where "
        f"a path with no route says {control.status_code} {control.text[:120]!r}; the "
        "denial is meant to be indistinguishable from 'nothing here'")
    # Deliberately no `reached == []` here, though the file's /api tests use it:
    # every route that fixture records is an `/api` side-effecting route or the LSP
    # spawn, so a docs path could never append to it and the assert could not fail.

    assert served.status_code == 200, (
        f"the {peer} assertions above prove nothing unless loopback still gets the "
        f"page: {path} returned {served.status_code}")
    assert _served_marker(path) in served.text, (
        f"{path} from loopback no longer embeds the text an honest serve of it "
        "carries, so the absence assertions above are not detecting a leak, only "
        "an empty page")


@pytest.mark.parametrize("path", DOCS)
@pytest.mark.parametrize("peer", TRUSTED, ids=["loopback", "tailnet"])
async def test_a_trusted_peer_still_reads_the_docs_surface(peer, path):
    """#2090 clause 3, and #2312 clause 3: trusted peers keep all four routes.

    `scripts/automod/canary.py:192` GETs `/openapi.json` on the candidate backend
    and records an error unless the status is 200, which `rung_canary_boot` turns
    into a refused round — so a loopback 200 here is what keeps the self-mod loop
    bootable, and the tailnet half is the browser that still wants the page.
    `TAILNET` is 100.93.123.77, inside the default `100.64.0.0/10`.

    The content claim is `_served_marker(path)`, not the app title, precisely so
    that this node can be parametrized over all four paths without weakening
    anything: the app title is still asserted on the three that embed it, the
    OpenAPI `paths` object only on the one that is the document itself, and the
    fourth path — FastAPI's own redirect page, which contains no app title at all
    — is asserted to carry the `<title>` only it has. Closing `/docs/oauth2-redirect`
    for untrusted peers while breaking it for the loop and the tailnet would be a
    regression this node catches on the `[oauth2-redirect]` instances.
    """
    async with _client(peer) as client:
        r = await client.get(path)

    assert r.status_code == 200, (
        f"{path} from trusted peer {peer} got {r.status_code}: {r.text[:200]}")
    assert _served_marker(path) in r.text, (
        f"{path} from {peer} served {r.text[:200]!r}, which lacks the text that "
        f"proves {path} is being served rather than replaced by something empty")
    if path == "/openapi.json":
        assert isinstance(r.json().get("paths"), dict) and r.json()["paths"], (
            "the boot probe's document no longer carries a paths object, so the "
            "probe would be checking an empty route map")


def _url_literal_paths(src: str) -> list[str]:
    """The path of every quoted URL literal in `src`, f-string holes stripped.

    `re.sub` replaces `{...}` with a placeholder because `urlsplit` does not care
    what the host interpolates to, only where the path begins.
    """
    from urllib.parse import urlsplit

    paths = []
    for literal in re.findall(r'"([^"\n]*)"', src):
        if "://" not in literal:
            continue
        try:
            paths.append(urlsplit(re.sub(r"\{[^{}]*\}", "host", literal)).path)
        except ValueError:  # a URL so malformed urlsplit rejects it
            continue
    return paths


def test_the_docs_deny_covers_the_path_the_canary_boot_probe_asks_for():
    """The consumer clause 3 exists to protect, pinned rather than remembered.

    The probe lives in a script the middleware cannot import, so the only check
    that the deny and the probe still agree on a path is to read the probe's own
    source and confirm it asks for one of `server.DOCS_PATHS`. If the probe is
    ever repointed, this fails naming both sides, instead of the deny quietly
    covering a path nobody reads while the probe quietly checks one that is
    closed to the peer that runs it.
    """
    probe_src = (ROOT / "scripts" / "automod" / "canary.py").read_text(encoding="utf-8")

    # The probe builds its URL as an f-string (`f"http://127.0.0.1:{port}/
    # openapi.json"`), so its path is compared as a parsed path with the
    # interpolations stripped — a substring test would also be satisfied by a probe
    # moved under some longer path, which is a different route.
    probed = sorted(p for p in server.DOCS_PATHS if p in _url_literal_paths(probe_src))
    assert probed, (
        "canary.py no longer probes any path in server.DOCS_PATHS, so the "
        f"loopback half of the docs deny ({sorted(server.DOCS_PATHS)}) has no "
        "consumer pinning it — repoint the probe and this test together")
    assert "/openapi.json" in probed, (
        f"canary.py's /openapi.json boot probe is not in the denied set, which "
        f"means the kwargs route crept back in: {sorted(server.DOCS_PATHS)}")


#: Paths that look like docs routes and are not one. Starlette matches each member
#: of `DOCS_PATHS` exactly, so these reach the app and get its own answer — which is
#: what makes "exact set, not prefix" observable rather than a reading of the source.
_DOCS_SHAPED_BUT_NOT_DENIED = [
    pytest.param("/docs/", id="docs-slash"),
    pytest.param("/docs/oauth2-redirect/", id="oauth2-redirect-slash"),
]


@pytest.mark.parametrize("path", _DOCS_SHAPED_BUT_NOT_DENIED)
async def test_the_docs_deny_is_four_exact_paths_matched_by_membership(path):
    """#2312 clause 1: exactly four literals, and the matcher is set membership.

    Two halves, because the clause has two halves. The set itself is pinned by
    equality — not `in`, not "contains the new path" — so a fifth member fails this
    node rather than joining the parametrized differentials unnoticed, and so does
    dropping one of the original three. A `*`, a `?` or a trailing slash inside a
    member is a prefix rule wearing a set's clothes, so that is asserted too.

    The behavioural half is why the parametrize exists: an exact set and a prefix
    rule are indistinguishable across every path this gate denies, and differ only
    on a path that merely starts like one. `path in DOCS_PATHS` answers `/docs/` and
    `/docs/oauth2-redirect/` by passing them through to starlette, whose
    `redirect_slashes` 307 (measured on this app, 2026-10-06) is a response this gate
    never sends; a `startswith` rule would deny both with the 404 body and every docs
    differential in this file would stay green while it did. `/health` and
    `/health/deep` are the same claim with a bigger consequence, and they are
    `test_the_docs_deny_does_not_sweep_in_the_health_probes`.
    """
    assert server.DOCS_PATHS == frozenset({
        "/openapi.json", "/docs", "/redoc", "/docs/oauth2-redirect"}), (
        f"server.DOCS_PATHS is {sorted(server.DOCS_PATHS)}; the deny is these four "
        "exact paths and no others — #2312 names a fourth literal precisely because "
        "the rule must not become a prefix")
    assert all(not p.endswith(("/", "*")) and "?" not in p
               for p in server.DOCS_PATHS), (
        f"a member of DOCS_PATHS is shaped like a subtree, not a route: "
        f"{sorted(server.DOCS_PATHS)}")

    async with _client(LAN) as client:
        r = await client.get(path)

    assert r.status_code == 307, (
        f"{path} from an untrusted peer got {r.status_code} {r.text[:120]!r}, not "
        "starlette's own 307 redirect: the docs deny has stopped matching these "
        "paths by exact membership and is matching a prefix")


@pytest.mark.parametrize("path", ["/health", "/health/deep"], ids=["health", "health-deep"])
@pytest.mark.parametrize("peer", UNTRUSTED, ids=["lan", "public"])
async def test_the_docs_deny_does_not_sweep_in_the_health_probes(serving, path, peer):
    """#2090 clause 4, and #2312 clause 4: the deny is four exact paths now, and
    the watchdog survives either way.

    A fourth member is what makes this node worth re-reading rather than leaving
    alone: the reason the deny is exact-path rather than prefix-shaped is these two
    probes, and a widening that traded the redirect page for the guardian's health
    signal would still show up green on every docs assertion in this file.

    200, not merely "not 403", and with the health payload in the body: the
    guardian and the promoter's idle gate poll `/health` from this box and a
    watchdog has to be able to ask from anywhere, so a widened rule that turned
    the probes into denials would take the loop's own health signal down with the
    docs surface. `serving` is what makes 200 assertable here — see its docstring.
    """
    async with _client(peer) as client:
        r = await client.get(path)

    assert r.status_code == 200, (
        f"{path} from {peer} got {r.status_code} {r.text[:200]}; the pre-auth "
        "probes must stay reachable from an untrusted peer")
    assert "commit" in r.json(), f"{path} did not reach the health handler: {r.text[:200]}"
    assert server.REFUSAL_DETAIL not in r.text


@pytest.mark.parametrize("peer", UNTRUSTED + TRUSTED,
                         ids=["lan", "public", "loopback", "tailnet"])
async def test_the_docs_deny_leaves_api_gating_exactly_as_it_was(reached, peer):
    """#2090 clause 5: one path set was changed, and `/api/*` did not move.

    `GET /api/sessions` is the read route that leaked real session data at
    #683's triage, so the same differential is asserted here after the docs
    change: 403 carrying this gate's own detail from a peer outside loopback and
    the trusted networks with the handler never entered, and 200 from a peer
    inside them. The refusal detail is asserted *present* here and *absent* on
    the docs denial, which is what keeps the two refusals from being conflated.
    """
    async with _client(peer) as client:
        r = await client.get("/api/sessions")

    if peer in UNTRUSTED:
        assert r.status_code in (401, 403), f"/api/sessions from {peer}: {r.status_code}"
        assert server.REFUSAL_DETAIL in _detail_is_the_gate(r), r.text[:200]
        assert reached == [], f"/api/sessions executed for {peer}: {reached}"
    else:
        assert r.status_code == 200, (
            f"/api/sessions from trusted peer {peer} got {r.status_code}: {r.text[:200]}")


@pytest.mark.parametrize("path", DOCS)
async def test_the_docs_deny_decides_on_the_peer_the_producer_rewrote(
        serving, producer_stack, path):
    """The seam the live deployment actually has, and the canary's real shape.

    `ApiPeerGate` reads `scope["client"]`, and in production uvicorn's
    `ProxyHeadersMiddleware` has already rewritten it from `X-Forwarded-For`
    (`forwarded_allow_ips` is loopback only, so only Vite can rewrite it). Two
    requests, one stack:
    a LAN browser arriving through Vite is `127.0.0.1` on the socket and must be
    refused the route map, which is the live Mission Control topology this hole was
    actually exploited from; and a same-host client with no forwarding header —
    exactly what `scripts/automod/canary.py:192` sends over a loopback socket —
    must still get the page. The rewrite is also asserted *not* to reach the health
    probe, which the guardian polls from this box with no forwarding header at all.

    Both content claims are `_served_marker(path)`-shaped rather than the app title,
    which strengthens rather than relaxes them for the new fourth path: what is
    asserted absent from the Vite-refused response is the very text that path serves
    when it is served, so for `/docs/oauth2-redirect` the refusal is checked against
    the OAuth2 page and not against a title that page never carried.
    """
    async with _client(LOOPBACK, producer_stack) as client:
        via_vite = await client.get(path, headers={"X-Forwarded-For": LAN})
        same_host = await client.get(path)
        health = await client.get("/health", headers={"X-Forwarded-For": LAN})

    assert via_vite.status_code == 404, (
        f"{path} through the producer with XFF {LAN} returned "
        f"{via_vite.status_code}: a LAN browser behind Vite still reads it")
    assert _served_marker(path) not in via_vite.text, via_vite.text[:200]
    assert same_host.status_code == 200, (
        f"{path} from a same-host client with no forwarding header got "
        f"{same_host.status_code}: canary.py's boot probe would report an error")
    assert _served_marker(path) in same_host.text, same_host.text[:200]
    assert health.status_code == 200, (
        f"/health through the producer with XFF {LAN} got {health.status_code}: "
        "the docs deny must not follow the rewrite onto the watchdog probe")


async def test_a_websocket_scope_at_a_docs_path_is_never_accepted(reached):
    """The other half of the scope-type seam this change touches.

    The docs deny is deliberately `http`-only, and the claim that makes safe is
    that no websocket handler lives at those paths — an `http.response.*` send
    into a websocket scope would be a protocol violation, so the branch could not
    simply reuse the HTTP denial. `/api/lsp/{language}` is the app's only
    `@router.websocket` (asserted at `TestWebSocketScope`), and an upgrade to
    `/openapi.json` from an untrusted peer is never accepted, so nothing is
    reachable there to disclose either.
    """
    types, sent = await _ws_handshake(server.app, "/openapi.json", LAN)

    assert "websocket.accept" not in types, (
        f"an untrusted peer's upgrade to a docs path was accepted: {types} {sent[:2]}")
    assert not any(t.startswith("websocket.http.response") for t in types), (
        f"the docs deny answered a websocket handshake ({types}): the deny is "
        "http-scope only, and an untrusted upgrade is refused by the gate's "
        "`websocket.close` path or the router's own no-route close, never by an "
        "OpenAPI-shaped body")
    assert reached == []


async def test_a_websocket_scope_at_the_oauth2_redirect_path_is_never_accepted(reached):
    """#2312 clause 5: the new denied path is http-only in both directions.

    `/docs/oauth2-redirect` is now a member of `DOCS_PATHS`, and the deny that
    covers it tests `scope_type == "http"`, so a websocket scope at that path is
    passed through by the same branch that passes every other non-`/api` websocket
    scope. That is only safe if nothing is listening there, and it is what this node
    measures rather than assumes: the upgrade is never accepted, so no handler is
    entered and the page is not reachable over a websocket either.

    The second assert is the protocol half of the same fact. A gate that "fixed" the
    gap by sending its 404 body into the websocket scope would produce an
    `http.response.start`, which an ASGI server treats as a bug rather than a refusal
    — so the claim is not merely "not accepted" but "never answered as if it were an
    HTTP request". `/openapi.json` gets the same pair of asserts in
    `test_a_websocket_scope_at_a_docs_path_is_never_accepted`; this is the fourth path
    joining it, and `reached == []` again proves the recorder saw no route.
    """
    types, sent = await _ws_handshake(server.app, "/docs/oauth2-redirect", LAN)

    assert "websocket.accept" not in types, (
        f"an untrusted peer's upgrade to /docs/oauth2-redirect was accepted: "
        f"{types} {sent[:2]}")
    assert not any(t.startswith("http.response") for t in types), (
        f"the gate answered a websocket scope with HTTP messages ({types}): the docs "
        "deny is http-scope only, and an http.response.* send into a websocket scope "
        "is a protocol violation, not a refusal")
    assert not any(t.startswith("websocket.http.response") for t in types), (
        f"the docs deny answered a websocket handshake ({types})")
    assert reached == []
