"""The guardian's phone push channel (#5038, `agent-services/guardian/push.py`).

Every node publishes to a real HTTP server bound on localhost by the test, so the
request that leaves `urllib` is the one an ntfy server would receive. Speech stays
muted (`LLOYD_VOICE_ALERTS=0`, conftest); the push mute conftest sets is lifted only
by the tests that need dispatch to proceed, and the desktop/journal mutes stay on.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
GUARDIAN_DIR = ROOT / "agent-services" / "guardian"
sys.path.insert(0, str(GUARDIAN_DIR))

import notify  # noqa: E402
import push  # noqa: E402


class _Stub:
    def __init__(self, status: int = 200, delay: float = 0.0):
        self.status, self.delay = status, delay
        self.requests: list[dict] = []
        stub = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n)
                stub.requests.append({"path": self.path, "headers": dict(self.headers),
                                      "json": json.loads(body or b"{}")})
                if stub.delay:
                    time.sleep(stub.delay)
                self.send_response(stub.status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                try:
                    self.wfile.write(b'{"id":"abc"}')
                except Exception:
                    pass

            def log_message(self, *a):
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def stub():
    s = _Stub()
    yield s
    s.close()


@pytest.fixture
def live_push(monkeypatch):
    assert os.environ.get("LLOYD_VOICE_ALERTS") == "0"       # conftest: speech stays muted
    monkeypatch.setenv("LLOYD_PUSH_ALERTS", "1")
    monkeypatch.delenv(push.TOKEN_ENV, raising=False)


def _configure(state_dir: Path, server: str, **extra) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / push.CONFIG_NAME).write_text(json.dumps(
        {"server": server, "topic": "lloyd-alerts", "timeout": 2.0, **extra}))


def _notifier(state_dir: Path, external: bool = True) -> notify.Notifier:
    n = notify.Notifier(ledger=state_dir / "ledger.jsonl", state_dir=state_dir,
                        vault_root=str(state_dir / "vault"), backend_url="http://127.0.0.1:1",
                        external=external, voice=False)
    # Channels this file is not about: keep them off the vault and the board.
    n._vault_note = lambda *a, **k: True
    n._backlog_task = lambda *a, **k: True
    return n


def test_critical_alert_posts_to_the_topic(tmp_path, stub, live_push):
    _configure(tmp_path, stub.url)
    results = _notifier(tmp_path).alert("critical", "Rollback escalated", "services left stopped")
    assert results["push"] is True
    assert len(stub.requests) == 1
    req = stub.requests[0]
    assert req["path"] == "/"
    assert req["json"]["topic"] == "lloyd-alerts"
    assert req["json"]["title"] == "Lloyd: Rollback escalated"
    assert "services left stopped" in req["json"]["message"]
    assert req["json"]["priority"] == 5
    assert "Authorization" not in req["headers"]


@pytest.mark.parametrize("level", ["error", "warn", "info"])
def test_a_non_critical_alert_never_pushes(tmp_path, stub, live_push, level):
    _configure(tmp_path, stub.url)
    results = _notifier(tmp_path).alert(level, "Service down", "body")
    assert "push" not in results
    assert stub.requests == []


def test_announce_never_pushes_even_at_critical(tmp_path, stub, live_push):
    _configure(tmp_path, stub.url)
    results = _notifier(tmp_path).announce("STILL BROKEN", "nag", level="critical")
    assert "push" not in results
    assert stub.requests == []


def test_the_drill_cannot_page_a_phone(tmp_path, stub, live_push):
    _configure(tmp_path, stub.url)
    _notifier(tmp_path, external=False).alert("critical", "drill rollback", "x")
    assert stub.requests == []


@pytest.mark.parametrize("cfg", [None, {"server": "", "topic": "t"},
                                 {"server": "http://127.0.0.1:1", "topic": ""}])
def test_off_until_a_server_and_topic_are_configured(tmp_path, live_push, cfg):
    if cfg is not None:
        (tmp_path / push.CONFIG_NAME).write_text(json.dumps(cfg))
    assert push.dispatch("critical", "t", "b", tmp_path) is False
    assert not (tmp_path / push.SENT_NAME).exists()


def test_the_token_comes_from_the_environment_never_the_file(tmp_path, stub, live_push,
                                                             monkeypatch):
    _configure(tmp_path, stub.url, token="tk_from_file")
    assert push.load_config(tmp_path).get("token") is None
    push.dispatch("critical", "a", "b", tmp_path)
    assert "Authorization" not in stub.requests[-1]["headers"]

    monkeypatch.setenv(push.TOKEN_ENV, " tk_from_env\n")
    push.dispatch("critical", "b", "b", tmp_path)
    assert stub.requests[-1]["headers"]["Authorization"] == "Bearer tk_from_env"

    monkeypatch.setenv(push.TOKEN_ENV, "alan:secret")
    push.dispatch("critical", "c", "b", tmp_path)
    assert stub.requests[-1]["headers"]["Authorization"].startswith("Basic ")


def test_the_mute_wins(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("LLOYD_PUSH_ALERTS", "0")
    _configure(tmp_path, stub.url)
    assert push.dispatch("critical", "t", "b", tmp_path) is False
    assert stub.requests == []


def test_a_repeat_inside_the_window_is_suppressed_across_instances(tmp_path, stub, live_push):
    _configure(tmp_path, stub.url)
    assert _notifier(tmp_path).alert("critical", "same", "1")["push"] is True
    assert _notifier(tmp_path).alert("critical", "same", "2")["push"] is False
    assert _notifier(tmp_path).alert("critical", "other", "3")["push"] is True
    assert [r["json"]["message"] for r in stub.requests] == ["1", "3"]


def test_a_refused_server_fails_open_and_does_not_spend_the_window(tmp_path, live_push):
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()                                              # bound and closed: a real ECONNREFUSED
    _configure(tmp_path, f"http://127.0.0.1:{port}")
    results = _notifier(tmp_path).alert("critical", "down", "b")
    assert results["push"] is False
    assert results["ledger"] is True and results["alert_file"] is True
    assert "FAILED" in (tmp_path / push.LOG_NAME).read_text()
    assert "push:down" not in json.loads((tmp_path / push.SENT_NAME).read_text() or "{}")


def test_an_http_error_fails_open(tmp_path, live_push):
    s = _Stub(status=403)
    try:
        _configure(tmp_path, s.url)
        assert push.dispatch("critical", "t", "b", tmp_path) is False
        assert "HTTP 403" in (tmp_path / push.LOG_NAME).read_text()
    finally:
        s.close()


def test_a_slow_server_is_bounded_by_the_timeout(tmp_path, live_push):
    s = _Stub(delay=4.0)
    try:
        _configure(tmp_path, s.url, timeout=0.5)
        t0 = time.monotonic()
        assert push.dispatch("critical", "t", "b", tmp_path) is False
        assert time.monotonic() - t0 < 2.0
    finally:
        s.close()


def test_a_non_latin1_title_still_publishes(tmp_path, stub, live_push):
    _configure(tmp_path, stub.url)
    assert push.dispatch("critical", "Vault tripwire — 48 % gone", "b", tmp_path) is True
    assert stub.requests[0]["json"]["title"].endswith("48 % gone")


def test_the_stage_sync_projects_guardian_push_and_never_a_token():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "sync_voice_config", ROOT / "agent-services" / "bin" / "sync-voice-config.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    out = mod.build_push({"push": {"ntfy": {"server": "http://h:2586", "topic": "t",
                                            "token": "tk_leak", "priority": 4}}})
    assert out == {"server": "http://h:2586", "topic": "t", "priority": 4}
    assert mod.build_push({}) == {}


def test_config_yaml_ships_the_channel_off_and_holds_no_token():
    import yaml
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text())
    ntfy = cfg["guardian"]["push"]["ntfy"]
    assert not ntfy.get("server") and not ntfy.get("topic")
    assert "token" not in ntfy
