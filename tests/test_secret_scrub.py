"""#5024 — every stored credential value is scrubbed from every text tool result.

`agent_mcp/_secret_scrub.py`, applied in `agent_mcp/main.call_tool` before the
effect ledger. Every node runs against the `credential_vault` fixture's scratch
`$HOME` (never this box's `.env`), with this process's other secret-shaped
environment names removed so the table holds exactly what the node wrote.
"""

from __future__ import annotations

import json
import logging
import os

import pytest
from mcp.types import CallToolResult, EmbeddedResource, TextContent, TextResourceContents

import agent_mcp.main as M
from agent_mcp import _secret_scrub as S
from app.harness import credential_store as CS

ALPHA = "alpha-real-value-0123456789"     # LLOYD_TEST_ALPHA_SECRET
BETA = "beta-real-value-0123456789"       # LLOYD_TEST_BETA_KEY
CHAT = "20260924_120000_ab12"
BG = "20260924_120000_autocode_9f2a"


def _bare_env(monkeypatch, tmp_path, keep=()):
    """Drop every secret-shaped name this process carries except `keep`, and point
    the aggregator token at a file that does not exist."""
    for name in list(os.environ):
        if CS.secret_shaped(name) and name not in keep:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LLOYD_MCP_TOKEN_FILE", str(tmp_path / "no-token"))
    monkeypatch.setattr(S, "INPUTS_TTL_S", 0.0)     # every node re-reads its inputs
    S.reset_for_tests()


@pytest.fixture()
def vault(credential_vault, monkeypatch, tmp_path):
    _bare_env(monkeypatch, tmp_path, keep={"LLOYD_TEST_ALPHA_SECRET", "LLOYD_TEST_BETA_KEY",
                                           "LLOYD_TEST_GAMMA_TOKEN"})
    yield credential_vault
    S.reset_for_tests()


@pytest.fixture()
def empty_store(tmp_path, monkeypatch):
    home = tmp_path / "empty-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    _bare_env(monkeypatch, tmp_path)
    yield home
    S.reset_for_tests()


class _Fixed:
    def __init__(self, result):
        self.result = result

    async def call_tool(self, name, arguments):
        return self.result


def _serve(monkeypatch, tool, result):
    table = dict(getattr(M, "_dispatch", None) or {})
    table[tool] = _Fixed(result)
    monkeypatch.setattr(M, "_dispatch", table)


def _texts(result) -> list[str]:
    return [c.text for c in getattr(result, "content", result)]


# ── the four shapes the clause names ─────────────────────────────────────────

async def test_a_plain_text_result_is_scrubbed_through_call_tool(vault, monkeypatch):
    _serve(monkeypatch, "Read", [TextContent(type="text", text=f"key={ALPHA}\nok")])
    result = await M.call_tool("Read", {"file_path": "/x"}, {"lloyd/session_id": CHAT})
    (text,) = _texts(result)
    assert ALPHA not in text
    assert text == "key=[redacted credential LLOYD_TEST_ALPHA_SECRET]\nok"


async def test_a_list_of_blocks_result_scrubs_every_text_block(vault, monkeypatch):
    blocks = [TextContent(type="text", text=f"one {ALPHA}"),
              TextContent(type="text", text="clean"),
              TextContent(type="text", text=f"{BETA} and {ALPHA} again {ALPHA}")]
    _serve(monkeypatch, "http_fetch", CallToolResult(content=blocks, isError=False))
    result = await M.call_tool("http_fetch", {"url": "https://x"}, {"lloyd/session_id": BG})
    texts = _texts(result)
    assert all(ALPHA not in t and BETA not in t for t in texts)
    assert texts[1] == "clean"
    assert texts[2].count("[redacted credential LLOYD_TEST_ALPHA_SECRET]") == 2
    assert "[redacted credential LLOYD_TEST_BETA_KEY]" in texts[2]
    assert not M._result_is_error(result)


def test_a_value_shorter_than_the_minimum_is_not_scrubbed(vault, monkeypatch):
    monkeypatch.setenv("LLOYD_TEST_SHORT_TOKEN", "ab12cd")        # 6 chars
    S.reset_for_tests()
    out, hits = S.scrub_result([TextContent(type="text", text="ab12cd is in the log")])
    assert out[0].text == "ab12cd is in the log" and hits == {}
    assert not S.worth_registering("LLOYD_TEST_SHORT_TOKEN", "ab12cd")


async def test_an_empty_store_returns_the_result_untouched(empty_store, monkeypatch):
    assert S.table().forms == ()
    original = [TextContent(type="text", text=f"nothing vaulted: {ALPHA}")]
    _serve(monkeypatch, "Read", original)
    result = await M.call_tool("Read", {"file_path": "/x"}, {"lloyd/session_id": CHAT})
    assert _texts(result) == [f"nothing vaulted: {ALPHA}"]


# ── the forms a value travels in ─────────────────────────────────────────────

def test_the_json_string_form_is_scrubbed(vault, monkeypatch):
    weird = 'q"uo\\te-secret-0123'
    monkeypatch.setenv("LLOYD_TEST_WEIRD_SECRET", weird)
    S.reset_for_tests()
    body = json.dumps({"content": f"value: {weird}"})
    assert weird not in body          # it travels escaped
    out, hits = S.scrub_result([TextContent(type="text", text=body)])
    assert json.dumps(weird)[1:-1] not in out[0].text
    assert "[redacted credential LLOYD_TEST_WEIRD_SECRET]" in out[0].text
    assert hits


def test_structured_content_and_embedded_resources_are_scrubbed(vault):
    res = EmbeddedResource(type="resource", resource=TextResourceContents(
        uri="file:///x", text=f"r {ALPHA}"))
    result = CallToolResult(content=[res], structuredContent={"a": [ALPHA, {"b": BETA}]},
                            isError=False)
    out, _ = S.scrub_result(result)
    assert ALPHA not in out.content[0].resource.text
    dumped = out.model_dump_json()
    assert ALPHA not in dumped and BETA not in dumped


def test_non_text_blocks_and_untouched_results_pass_as_the_same_object(vault):
    clean = [TextContent(type="text", text="nothing here")]
    out, hits = S.scrub_result(clean)
    assert out is clean and hits == {}


@pytest.mark.parametrize("name,value,registered", [
    ("API_KEY_HEADER", "Authorization", False),         # a word: configuration
    ("SERVICE_TOKEN", "api.example.com", False),         # a hostname
    ("SSL_PRIVATE_KEY", "/etc/ssl/private/k.pem", False),  # a path
    ("X_TOKEN", CS.placeholder_for("X_TOKEN"), False),   # already a placeholder
    ("DB_PASSWORD", "correcthorse", True),               # a password may be a word
    ("X_TOKEN", "ghp_abcdefghijklmnop", True),
])
def test_what_is_registered(name, value, registered):
    assert S.worth_registering(name, value) is registered


def test_the_longest_value_is_scrubbed_first(vault, monkeypatch):
    monkeypatch.setenv("LLOYD_TEST_LONG_SECRET", ALPHA + "-suffix")
    S.reset_for_tests()
    out, _ = S.scrub_text(f"{ALPHA}-suffix")
    assert out == "[redacted credential LLOYD_TEST_LONG_SECRET]"


def test_the_aggregator_token_is_scrubbed(vault, monkeypatch, tmp_path):
    token = "Wt5HnJd9Q8-k2Lp7Rg4Y1B_SxCe6ToZuAfCiKlPwUrG"
    path = tmp_path / "agg-token"
    path.write_text(token)
    monkeypatch.setenv("LLOYD_MCP_TOKEN_FILE", str(path))
    out, _ = S.scrub_text(f"X-Lloyd-Aggregator-Token: {token}")
    assert token not in out and "LLOYD_MCP_TOKEN" in out


# ── refreshed when the store changes; cheap when it does not ─────────────────

def test_the_table_is_rebuilt_only_when_a_source_moves(vault, monkeypatch):
    calls = []
    real = S._collect
    monkeypatch.setattr(S, "_collect", lambda: calls.append(1) or real())
    S.reset_for_tests()
    S.table(); S.table(); S.table()
    assert len(calls) == 1
    monkeypatch.setenv("LLOYD_TEST_NEW_TOKEN", "fresh-token-value-987")
    assert any(f == "fresh-token-value-987" for f, _ in S.table().forms)
    assert len(calls) == 2
    env = CS.env_file_path()
    env.write_text(env.read_text() + "LLOYD_TEST_FILE_ONLY_SECRET=file-only-value-555\n")
    os.utime(env, ns=(1, 1))
    assert any(f == "file-only-value-555" for f, _ in S.table().forms)


# ── never logs a value; fails open ───────────────────────────────────────────

async def test_a_hit_logs_names_and_counts_never_the_value(vault, monkeypatch, caplog):
    rows = []
    from app import event_log
    monkeypatch.setattr(event_log, "log_event",
                        lambda sid, ev, data=None, **kw: rows.append((sid, ev, data)))
    _serve(monkeypatch, "Read", [TextContent(type="text", text=f"{ALPHA} {ALPHA}")])
    with caplog.at_level(logging.DEBUG, logger="lloyd-mcp.secret-scrub"):
        await M.call_tool("Read", {"file_path": "/x"}, {"lloyd/session_id": CHAT})
    assert rows == [(CHAT, S.EVENT, {"tool": "Read", "names": ["LLOYD_TEST_ALPHA_SECRET"],
                                     "count": 2})]
    assert ALPHA not in caplog.text and "LLOYD_TEST_ALPHA_SECRET" in caplog.text
    assert ALPHA not in json.dumps(rows)


async def test_a_broken_store_costs_a_warning_never_the_dispatch(vault, monkeypatch, caplog):
    def _boom():
        raise RuntimeError(f"store exploded near {ALPHA}")
    monkeypatch.setattr(S, "_collect", _boom)
    S.reset_for_tests()
    _serve(monkeypatch, "Read", [TextContent(type="text", text="payload")])
    with caplog.at_level(logging.WARNING, logger="lloyd-mcp.secret-scrub"):
        result = await M.call_tool("Read", {"file_path": "/x"}, {"lloyd/session_id": CHAT})
    assert _texts(result) == ["payload"]
    assert "secret_scrub: skipped" in caplog.text
    assert ALPHA not in caplog.text        # the exception's message is not logged


async def test_the_kill_switch(vault, monkeypatch):
    from app.config import CONFIG
    harness = dict(CONFIG.get("harness") or {})
    harness["secret_scrub"] = {"enabled": False}
    monkeypatch.setitem(CONFIG, "harness", harness)
    _serve(monkeypatch, "Read", [TextContent(type="text", text=ALPHA)])
    result = await M.call_tool("Read", {"file_path": "/x"}, {"lloyd/session_id": CHAT})
    assert _texts(result) == [ALPHA]


def test_config_ships_the_scrub_on():
    from app.config import CONFIG
    assert ((CONFIG.get("harness") or {}).get("secret_scrub") or {}).get("enabled") is True
    assert S.enabled() is True


async def test_the_effect_ledger_stores_the_scrubbed_text(vault, monkeypatch):
    stored = []

    class _Claim:
        may_dispatch = True
        key = "k" * 32

    async def _claim(*a, **kw):
        return _Claim()

    async def _finish(key, text, is_error):
        stored.append(text)

    monkeypatch.setattr(M._tool_effects, "claim", _claim)
    monkeypatch.setattr(M._tool_effects, "finish", _finish)
    _serve(monkeypatch, "Read", [TextContent(type="text", text=f"x {ALPHA}")])
    await M.call_tool("Read", {"file_path": "/x"}, {"lloyd/session_id": BG})
    assert stored and ALPHA not in stored[0]


def test_inputs_are_re_read_at_most_once_per_ttl(vault, monkeypatch):
    reads = []
    real = S._inputs_key
    monkeypatch.setattr(S, "_inputs_key", lambda: reads.append(1) or real())
    monkeypatch.setattr(S, "INPUTS_TTL_S", 3600.0)
    S.reset_for_tests()
    for _ in range(50):
        S.scrub_text(f"x {ALPHA}")
    assert len(reads) == 1
    assert S.scrub_text(ALPHA)[0] == "[redacted credential LLOYD_TEST_ALPHA_SECRET]"
