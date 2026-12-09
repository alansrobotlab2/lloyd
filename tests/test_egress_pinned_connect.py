"""#5025 — the address the egress check judged is the address the socket dials.

`egress._is_private_host` judges a NAME before a fetch; until #5025 httpx then ran
its own `getaddrinfo` when the socket opened, so a resolver answering public at the
check and 127.0.0.1 at the connect (DNS rebinding) reached a local service.
`egress.pinned_transport` installs a network backend on httpcore's pool that
resolves at connect time, refuses the connection if any answer is private, and dials
a judged address by address while Host and TLS SNI stay the name.

The rebinding tests use a REAL listening socket on loopback and a deterministic
resolver stub (`socket.getaddrinfo` itself, so the pre-flight check, httpx's own
dial in the control case, and the pinned connect all ask the same stub): public on
the first lookup, 127.0.0.1 on every later one. The control proves the stub
reproduces the gap on an unpinned client; the pinned run proves the listener is
never reached. Nothing here touches the network.
"""

from __future__ import annotations

import http.server
import json
import socket
import ssl
import threading

import httpcore
import httpx
import pytest

from agent_mcp import _shared, browser as browser_module, egress, http_tools

PUBLIC_ADDR = "93.184.216.34"
REBIND = "rebind.test"
_real_getaddrinfo = socket.getaddrinfo


class _Listener:
    """A loopback HTTP server that records every request it answers."""

    def __init__(self, host: str = "127.0.0.1", redirect_to: str = ""):
        hits: list[dict] = []
        self.hits = hits

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                hits.append({"path": self.path, "host": self.headers.get("Host", "")})
                if redirect_to:
                    self.send_response(302)
                    self.send_header("Location", redirect_to)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = b"<html><body>LOCAL SERVICE SECRET</body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.server = http.server.ThreadingHTTPServer((host, 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def listener():
    made: list[_Listener] = []

    def make(**kw) -> _Listener:
        lst = _Listener(**kw)
        made.append(lst)
        return lst

    yield make
    for lst in made:
        lst.close()


def _gai(addr: str, port):
    fam = socket.AF_INET6 if ":" in addr else socket.AF_INET
    sockaddr = (addr, int(port or 0), 0, 0) if fam == socket.AF_INET6 else (addr, int(port or 0))
    return [(fam, socket.SOCK_STREAM, 6, "", sockaddr)]


@pytest.fixture
def rebinding_resolver(monkeypatch):
    """`REBIND` answers public on its FIRST lookup and 127.0.0.1 on every later one.

    Every other name in `table` answers its fixed address; anything else goes to the
    real resolver (only loopback literals reach it here). Both egress caches are
    cleared so the first lookup really is the pre-flight check's.
    """
    lookups: list[tuple] = []
    table: dict[str, str] = {}

    def fake(host, port, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else str(host)
        if name == REBIND:
            lookups.append((name, port))
            return _gai(PUBLIC_ADDR if len(lookups) == 1 else "127.0.0.1", port)
        if name in table:
            return _gai(table[name], port)
        return _real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    egress._resolve_addrs.cache_clear()
    egress._is_private_host.cache_clear()
    yield lookups, table
    egress._resolve_addrs.cache_clear()
    egress._is_private_host.cache_clear()


@pytest.fixture
def dialled(monkeypatch):
    """Every host httpcore's own SyncBackend was asked to open a socket to."""
    from httpcore._backends.sync import SyncBackend

    seen: list[str] = []
    real = SyncBackend.connect_tcp

    def recording(self, host, port, *a, **k):
        seen.append(host)
        return real(self, host, port, *a, **k)

    monkeypatch.setattr(SyncBackend, "connect_tcp", recording)
    return seen


def _private(addr: str) -> bool:
    try:
        return egress.address_is_private(addr)
    except Exception:  # noqa: BLE001
        return True


# ── the seam exists in the installed httpx/httpcore ────────────────────────

def test_the_installed_httpcore_exposes_the_pool_backend_seam():
    t = egress.pinned_transport()
    assert isinstance(t._pool, httpcore.ConnectionPool)
    assert isinstance(t._pool._network_backend, egress._PinnedBackend)
    assert httpx.__version__.startswith("0.28"), httpx.__version__
    assert httpcore.__version__.startswith("1."), httpcore.__version__


# ── clause 2: public at check, 127.0.0.1 at connect ────────────────────────

def test_control_an_unpinned_client_is_rebound_onto_loopback(
        monkeypatch, listener, rebinding_resolver, dialled):
    """The stub models the attack: with the pre-#5025 client the check passes and
    the socket lands on the local listener. Without this, the pinned test below
    could pass because the stub never rebinds."""
    lst = listener()
    real = _shared.make_sync_http_client

    def unpinned(**kw):
        kw.pop("transport", None)
        return real(**kw)

    monkeypatch.setattr(http_tools, "make_sync_http_client", unpinned)
    raw = http_tools._http_fetch(f"http://{REBIND}:{lst.port}/secret", max_chars=1000)
    assert "LOCAL SERVICE SECRET" in raw, raw
    assert len(lst.hits) == 1


def test_http_fetch_never_connects_to_the_rebound_private_address(
        listener, rebinding_resolver, dialled):
    lookups, _ = rebinding_resolver
    lst = listener()

    raw = http_tools._http_fetch(f"http://{REBIND}:{lst.port}/secret", max_chars=1000)
    err = json.loads(raw).get("error", "")

    assert lookups[0][1] is None, "the first (public) answer was not the pre-flight check's"
    assert len(lookups) >= 2, "the connect never asked the resolver"
    assert "answered 127.0.0.1 at connect" in err, raw
    assert lst.hits == [], f"the local listener was reached: {lst.hits}"
    assert not any(_private(h) for h in dialled), f"a private address was dialled: {dialled}"
    assert REBIND not in dialled, "the name was handed to the socket layer, unpinned"


def test_http_request_never_connects_to_the_rebound_private_address(
        listener, rebinding_resolver, dialled):
    lst = listener()
    raw = http_tools._http_request("GET", f"http://{REBIND}:{lst.port}/api")
    assert "answered 127.0.0.1 at connect" in json.loads(raw).get("error", ""), raw
    assert lst.hits == [] and not any(_private(h) for h in dialled), (lst.hits, dialled)


def test_a_redirect_hop_is_pinned_too(monkeypatch, listener, rebinding_resolver, dialled):
    """Hop 1 is a 'public' host (127.0.0.2 reclassified public for this test only)
    that 302s to the rebinding name; the second hop is judged at its own connect and
    the listener behind it is never reached."""
    lookups, table = rebinding_resolver
    target = listener()
    hop1 = listener(host="127.0.0.2",
                    redirect_to=f"http://{REBIND}:{target.port}/secret")
    table["public.test"] = "127.0.0.2"
    real = egress.address_is_private
    monkeypatch.setattr(egress, "address_is_private",
                        lambda a: False if a == "127.0.0.2" else real(a))
    # The rebinding name's first lookup is spent as a check would spend it.
    assert egress._is_private_host(REBIND) is False

    with httpx.Client(transport=egress.pinned_transport(), follow_redirects=True,
                      timeout=5) as client:
        with pytest.raises(httpx.ConnectError, match="answered 127.0.0.1 at connect"):
            client.get(f"http://public.test:{hop1.port}/start")

    assert [h["host"] for h in hop1.hits] == [f"public.test:{hop1.port}"], \
        "Host header must stay the name, not the dialled address"
    assert target.hits == [], target.hits
    assert dialled == ["127.0.0.2"], dialled


# ── Host and SNI stay the name; the address is what is dialled ─────────────

class _StopAtTLS(Exception):
    pass


def test_tls_keeps_the_name_as_sni_while_dialling_the_address(monkeypatch):
    seen: dict = {"dial": [], "sni": []}

    class Stream:
        def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            seen["sni"].append(server_hostname)
            raise httpcore.ConnectError("stop after SNI")

        def close(self):
            pass

    class Inner:
        def connect_tcp(self, host, port, timeout=None, local_address=None,
                        socket_options=None):
            seen["dial"].append((host, port))
            return Stream()

        def sleep(self, s):
            pass

    monkeypatch.setattr(egress, "_resolve_at_connect", lambda h, p: (PUBLIC_ADDR,))
    t = egress.pinned_transport()
    t._pool._network_backend._inner = Inner()
    with httpx.Client(transport=t) as client:
        with pytest.raises(httpx.ConnectError):
            client.get("https://public.test/")
    assert seen["dial"] == [(PUBLIC_ADDR, 443)]
    assert seen["sni"] == ["public.test"]


def test_every_answer_is_judged_and_the_next_one_is_tried_on_a_connect_error(monkeypatch):
    tried: list[str] = []

    class Inner:
        def connect_tcp(self, host, port, **kw):
            tried.append(host)
            raise httpcore.ConnectError("unreachable")

        def sleep(self, s):
            pass

    backend = egress._PinnedBackend(Inner())
    monkeypatch.setattr(egress, "_resolve_at_connect", lambda h, p: ("2001:db8::1", PUBLIC_ADDR))
    # 2001:db8::/32 is documentation space: reserved, so private by the rule.
    with pytest.raises(egress.PinnedConnectRefused):
        backend.connect_tcp("mixed.test", 80)
    assert tried == []
    monkeypatch.setattr(egress, "_resolve_at_connect", lambda h, p: ("1.1.1.1", PUBLIC_ADDR))
    with pytest.raises(httpcore.ConnectError, match="unreachable"):
        backend.connect_tcp("two.test", 80)
    assert tried == ["1.1.1.1", PUBLIC_ADDR]


# ── connect_addrs: the rule ─────────────────────────────────────────────────

@pytest.mark.parametrize("answers", [("127.0.0.1",), ("10.0.0.7",), ("::1",),
                                     ("::ffff:127.0.0.1",), ("169.254.169.254",),
                                     (PUBLIC_ADDR, "192.168.1.1"), ()])
def test_connect_addrs_refuses_any_private_or_missing_answer(monkeypatch, answers):
    monkeypatch.setattr(egress, "_resolve_at_connect", lambda h, p: answers)
    with pytest.raises(egress.PinnedConnectRefused):
        egress.connect_addrs("name.test", 80)


def test_connect_addrs_literals_and_the_loopback_allowance(monkeypatch):
    monkeypatch.setattr(egress, "_resolve_at_connect",
                        lambda h, p: pytest.fail(f"literal {h} was resolved"))
    assert egress.connect_addrs(PUBLIC_ADDR, 80) == (PUBLIC_ADDR,)
    for host in ("127.0.0.1", "[::1]", "10.1.2.3", "localhost"):
        with pytest.raises(egress.PinnedConnectRefused):
            egress.connect_addrs(host, 80)
    # http_request's allowance: localhost / 127.* / ::1 by text, dial set loopback only.
    assert egress.connect_addrs("localhost", 80, loopback_ok=True) == ("127.0.0.1", "::1")
    assert egress.connect_addrs("127.0.0.5", 80, loopback_ok=True) == ("127.0.0.5",)
    assert egress.connect_addrs("[::1]", 80, loopback_ok=True) == ("::1",)
    with pytest.raises(egress.PinnedConnectRefused):
        egress.connect_addrs("10.1.2.3", 80, loopback_ok=True)
    # A NAME resolving to loopback is not in the allowance (it is a text match).
    monkeypatch.setattr(egress, "_resolve_at_connect", lambda h, p: ("127.0.0.1",))
    with pytest.raises(egress.PinnedConnectRefused):
        egress.connect_addrs("localhost.localdomain", 80, loopback_ok=True)


def test_http_request_loopback_allowance_still_reaches_the_local_service(listener, dialled):
    lst = listener()
    out = json.loads(http_tools._http_request("GET", f"http://localhost:{lst.port}/state"))
    assert out.get("status_code") == 200, out
    assert lst.hits == [{"path": "/state", "host": f"localhost:{lst.port}"}]
    assert dialled and dialled[0] == "127.0.0.1", dialled


# ── proxies: a pinned client goes direct ───────────────────────────────────

def test_env_proxies_are_not_honoured_and_an_explicit_proxy_is_refused(monkeypatch):
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.setenv(var, "http://127.0.0.1:9")
    with _shared.make_sync_http_client(transport=egress.pinned_transport()) as client:
        assert not any(t is not None for t in client._mounts.values()), client._mounts
    with pytest.raises(ValueError):
        egress.pinned_transport(proxy="http://127.0.0.1:9")
    with pytest.raises(ValueError):
        egress.pinned_transport(uds="/tmp/x.sock")


def test_unix_sockets_are_refused():
    with pytest.raises(egress.PinnedConnectRefused):
        egress._PinnedBackend(None).connect_unix_socket("/run/x.sock")


# ── the browser lane: the proxy dials exactly the tuple that was judged ─────

def test_browser_guard_connect_judges_the_dial_set_not_a_separate_cache(monkeypatch):
    """`_is_private_host` and `_resolve_addrs` are two LRUs. A stale 'public' in the
    first while the second re-resolved to a LAN address used to let the proxy dial
    the LAN; the dial set is now judged itself."""
    monkeypatch.setenv("LLOYD_BROWSER_BLOCK_PRIVATE", "1")
    monkeypatch.setattr(egress, "_is_private_host", lambda h: False)
    monkeypatch.setattr(egress, "_resolve_addrs", lambda h: ("10.0.0.7",))
    before = browser_module._block_log["seq"]
    reason, addrs = browser_module._guard_connect("stale.test", 443)
    assert reason and "10.0.0.7" in reason and addrs == ()
    assert browser_module._block_log["seq"] == before + 1
    monkeypatch.setattr(egress, "_resolve_addrs", lambda h: (PUBLIC_ADDR,))
    assert browser_module._guard_connect("stale.test", 443) == (None, (PUBLIC_ADDR,))
    # The block switch off means no judgement at all, as before.
    monkeypatch.setenv("LLOYD_BROWSER_BLOCK_PRIVATE", "0")
    monkeypatch.setattr(egress, "_resolve_addrs", lambda h: ("10.0.0.7",))
    assert browser_module._guard_connect("stale.test", 443) == (None, ("10.0.0.7",))


def test_ssl_module_is_the_real_one():
    # A guard against a test double leaking: the pinned transport verifies TLS by default.
    t = egress.pinned_transport()
    assert isinstance(t._pool._ssl_context, ssl.SSLContext)
    assert t._pool._ssl_context.verify_mode == ssl.CERT_REQUIRED


# ── the CGNAT / tailnet floor ───────────────────────────────────────────────
# `ipaddress` calls 100.64.0.0/10 neither private nor global, so until 2026-12-09
# every lane judged a tailnet peer — and this machine's own tailnet address — public.

@pytest.mark.parametrize("addr", ["100.64.0.1", "100.105.113.88", "100.127.255.254",
                                  "::ffff:100.105.113.88", "::ffff:10.0.0.1",
                                  "fd7a:115c:a1e0::1"])
def test_a_tailnet_or_mapped_private_address_is_floored(addr):
    assert egress.address_is_private(addr)
    assert egress._is_private_host(addr)


@pytest.mark.parametrize("addr", ["100.63.255.255", "100.128.0.1", PUBLIC_ADDR,
                                  "::ffff:93.184.216.34"])
def test_the_neighbours_of_the_shared_range_stay_public(addr):
    assert not egress.address_is_private(addr)


def test_a_name_that_resolves_into_the_tailnet_is_refused_at_check_and_dial(
        monkeypatch, rebinding_resolver):
    _, table = rebinding_resolver
    table["peer.taile00000.ts.net"] = "100.105.113.88"
    assert egress._is_private_host("peer.taile00000.ts.net")
    monkeypatch.setattr(egress, "_resolve_at_connect", lambda h, p: ("100.105.113.88",))
    with pytest.raises(egress.PinnedConnectRefused):
        egress.connect_addrs("peer.taile00000.ts.net", 443)


# ── the browser lane's loopback exemption never asks DNS (#5025) ─────────────────

def test_a_rebinding_name_answering_only_loopback_is_not_the_machine(
        monkeypatch, rebinding_resolver):
    """Until 2026-12-09 the browser exempted a name whose EVERY answer was loopback, so
    a rebinding name that answered 127.0.0.1 alone opened the box's own services to a
    fetched page. The exemption is now decided from the text; the name is judged as
    private and refused at decision and at dial."""
    _, table = rebinding_resolver
    table["rebind.attacker.test"] = "127.0.0.1"
    assert browser_module._is_loopback_host("rebind.attacker.test") is False
    monkeypatch.setattr(browser_module, "_resolve_block_private", lambda: True)
    reason = browser_module._host_block_reason("http://rebind.attacker.test:8080/")
    assert reason and "private" in reason
    refused, addrs = browser_module._guard_connect("rebind.attacker.test", 8080)
    assert refused and addrs == ()


@pytest.mark.parametrize("host,expected", [
    ("localhost", True), ("127.0.0.1", True), ("[::1]", True), ("::ffff:127.0.0.1", True),
    ("2130706433", True), ("0x7f000001", True), ("127.1", True),
    ("localhost.localdomain", False), ("3232235777", False), ("10.0.0.1", False),
    ("example.com", False), ("abc", False), ("", False)])
def test_the_browser_loopback_exemption_is_textual(monkeypatch, host, expected):
    monkeypatch.setattr(egress, "_resolve_addrs",
                        lambda h: pytest.fail(f"the exemption resolved {h!r}"))
    assert browser_module._is_loopback_host(host) is expected
