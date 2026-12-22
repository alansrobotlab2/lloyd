"""NemoChonk Nano on the primary slot: the proxy, the launcher, and the pairing.

Since 2026-12-21 `agent-llm-primary` runs `start-nemochonk-primary.sh`: the vLLM
engine on :8098 and `nemochonk-compat-proxy.py` on :8096, in one process group.
Three things can go wrong without any request failing loudly, and each has a
node here:

* the proxy stops rewriting something the Mistral tokenizer path refuses (the
  engine answers 400 to the whole request, and one bad tool name in history
  killed a round on 2026-12-20);
* the launcher leaves half the pair running (a proxy that outlives its engine
  holds :8096 against the next boot, which is how a Qwen boot ended in a spawn
  error the same day);
* the conf, config.yaml and the two scripts stop agreeing on ports or on which
  model answers, which serves perfectly well while the identity check cries wolf.

Nothing here needs a GPU, a network port chosen in advance, or the engine: the
proxy is driven in-process against a fake engine through httpx's ASGI transport,
and the launcher is run against stub children.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
import yaml
from starlette.applications import Starlette
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "agent-services" / "bin"
PROXY = BIN / "nemochonk-compat-proxy.py"
LAUNCHER = BIN / "start-nemochonk-primary.sh"
ENGINE_LAUNCHER = BIN / "start-nemochonk.sh"
CONF = ROOT / "agent-services" / "supervisor" / "conf.d" / "agent-llm-primary.conf"


@pytest.fixture()
def px(tmp_path):
    """A fresh copy of the proxy module, logging to a file under tmp_path."""
    spec = importlib.util.spec_from_file_location("nemochonk_compat_proxy_under_test", PROXY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.LOG_PATH = str(tmp_path / "requests.jsonl")
    mod.DEFAULT_EFFORT = None
    mod.MAX_TOKENS_DEFAULT = 32768
    mod.NOTHINK_ALLOWANCE = 2048
    mod.THINK_BUDGETS = False
    return mod


def _rows(px) -> list[dict]:
    return [json.loads(line) for line in Path(px.LOG_PATH).read_text().splitlines()]


# --------------------------------------------------------------------------- translate

def test_no_think_becomes_low_effort_with_room_to_answer(px):
    body, applied, _ = px.translate({
        "messages": [{"role": "user", "content": "hi"}], "max_tokens": 64,
        "chat_template_kwargs": {"enable_thinking": False}})
    assert "chat_template_kwargs" not in body
    assert body["reasoning_effort"] == "low"
    assert body["max_tokens"] == 64 + px.NOTHINK_ALLOWANCE
    assert applied == ["ctk-drop", "nothink->low", "nothink-budget"]


def test_effort_is_mapped_onto_the_three_the_engine_accepts(px):
    assert px.translate({"messages": [], "reasoning_effort": "medium"})[0]["reasoning_effort"] == "high"
    assert px.translate({"messages": [], "reasoning_effort": "xhigh"})[0]["reasoning_effort"] == "max"
    body, applied, _ = px.translate({"messages": [], "reasoning_effort": "none", "max_tokens": 10})
    assert body["reasoning_effort"] == "low" and body["max_tokens"] == 10 + px.NOTHINK_ALLOWANCE
    body, applied, _ = px.translate({"messages": [], "reasoning_effort": "high", "max_tokens": 100})
    assert applied == [] and body["max_tokens"] == 100
    # thinking left on names no effort: the engine's own default (high) applies
    body, applied, _ = px.translate({"messages": [], "max_tokens": 5,
                                     "chat_template_kwargs": {"enable_thinking": True}})
    assert "reasoning_effort" not in body and applied == ["ctk-drop"]


def test_a_request_naming_no_max_tokens_gets_the_runaway_bound(px):
    body, applied, _ = px.translate({"messages": [{"role": "user", "content": "a"}]})
    assert body["max_tokens"] == 32768 and "max-tokens-default" in applied
    body, _, _ = px.translate({"messages": [], "max_completion_tokens": 50})
    assert "max_tokens" not in body


def test_history_is_made_acceptable_without_touching_the_callers_objects(px):
    msgs = [
        {"role": "system", "content": "s"}, {"role": "user", "content": "u"},
        {"role": "assistant", "content": "", "reasoning": "r", "reasoning_content": "r",
         "tool_calls": [
             {"id": "call_abc_123456", "type": "function",
              "function": {"name": "Bash", "arguments": "{}"}},
             {"id": "Ab3dE6gH9", "type": "function",
              "function": {"name": "Read", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_abc_123456", "content": [
            {"type": "text", "text": "shot"},
            {"type": "image_url", "image_url": {"url": "data:x"}}]},
        {"role": "tool", "tool_call_id": "Ab3dE6gH9", "content": "ok"},
        {"role": "assistant", "content": "done"},
    ]
    body, _, facts = px.translate({"messages": msgs})
    out = body["messages"]
    assert "reasoning" not in out[2] and "reasoning_content" not in out[2]
    new_id = out[2]["tool_calls"][0]["id"]
    assert px._ID_OK.match(new_id) and out[3]["tool_call_id"] == new_id
    assert out[2]["tool_calls"][1]["id"] == "Ab3dE6gH9" and out[4]["tool_call_id"] == "Ab3dE6gH9"
    assert out[3]["content"] == [{"type": "text", "text": "shot"}]
    assert out[5]["role"] == "user" and out[5]["content"][1]["type"] == "image_url"
    assert out[6]["role"] == "assistant" and facts["roles"] == "suattua"
    assert msgs[2]["reasoning"] == "r", "the caller's message was edited in place"


def test_an_empty_assistant_message_is_dropped(px):
    body, applied, _ = px.translate({"messages": [
        {"role": "user", "content": "a"}, {"role": "assistant", "content": ""},
        {"role": "assistant", "content": None, "tool_calls": []},
        {"role": "user", "content": "b"}]})
    assert [m["role"] for m in body["messages"]] == ["user", "user"]
    assert "empty-assistant-drop" in applied


def test_a_malformed_replayed_tool_call_is_repaired(px):
    """The 2026-12-20 round killer: a degenerate name sat in every later request."""
    tools = [{"type": "function", "function": {"name": n, "parameters": {}}}
             for n in ("Read", "ReadMany", "Bash")]
    bad = 'Readfile_path" type="string" : /home/x/tests/t.py", "limit": 40'
    msgs = [{"role": "user", "content": "u"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "abcdefghi", "type": "function",
                 "function": {"name": bad, "arguments": '{"file_path": "/x"'}},
                {"id": "bcdefghij", "type": "function",
                 "function": {"name": "Bash", "arguments": '{"command": "ls"}'}},
                {"id": "cdefghijk", "type": "function",
                 "function": {"name": "?? weird", "arguments": ""}}]},
            {"role": "tool", "tool_call_id": "abcdefghi", "content": "err"},
            {"role": "tool", "tool_call_id": "bcdefghij", "content": "ok"},
            {"role": "tool", "tool_call_id": "cdefghijk", "content": "err"}]
    body, applied, _ = px.translate({"messages": msgs, "tools": tools})
    calls = body["messages"][1]["tool_calls"]
    assert calls[0]["function"]["name"] == "Read"            # longest declared prefix
    assert json.loads(calls[0]["function"]["arguments"]) == {"_unparsed": '{"file_path": "/x"'}
    assert calls[1]["function"] == {"name": "Bash", "arguments": '{"command": "ls"}'}
    assert calls[2]["function"]["name"] == "invalid_tool_call"
    assert {"toolname-fix", "toolargs-fix"} <= set(applied)
    assert all(px._NAME_OK.match(c["function"]["name"]) for c in calls)


def test_think_budgets_ship_off_and_follow_their_rules_when_on(px):
    body, applied, _ = px.translate({"messages": [], "max_tokens": 100})
    assert "thinking_token_budget" not in body and "think-budget" not in applied
    px.THINK_BUDGETS = True
    nothink = px.translate({"messages": [], "max_tokens": 1500,
                            "chat_template_kwargs": {"enable_thinking": False}})[0]
    assert nothink["thinking_token_budget"] == px.NOTHINK_ALLOWANCE
    assert px.translate({"messages": [], "max_tokens": 2048})[0]["thinking_token_budget"] == 1536
    assert px.translate({"messages": []})[0]["thinking_token_budget"] == px.THINK_BUDGET
    assert px.translate({"messages": [], "thinking_token_budget": 7})[0]["thinking_token_budget"] == 7


def test_the_reasoning_cap_is_higher_for_a_request_that_declares_tools(px):
    """A tool turn may plan a large write before its first call (2026-12-21: the
    812-line task needed ~21k tokens of reasoning and was cut three times at 16,384)."""
    tools = [{"type": "function", "function": {"name": "Write", "parameters": {}}}]
    assert px.reasoning_cap_for({"messages": []}) == px.REASONING_CAP == 16384
    assert px.reasoning_cap_for({"messages": [], "tools": []}) == px.REASONING_CAP
    assert px.reasoning_cap_for({"messages": [], "tools": tools}) == px.REASONING_CAP_TOOLS == 49152
    assert px.REASONING_CAP_TOOLS > 21000, "the measured case would be cut again"


# ------------------------------------------------------------------ against a fake engine

class _FakeEngine:
    """Answers `/v1/chat/completions` by the request's `mode`; records what it saw."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.app = Starlette(routes=[
            Route("/v1/chat/completions", self.chat, methods=["POST"]),
            Route("/health", self.health), Route("/metrics", self.metrics)])

    @staticmethod
    def _ok(content="ans", finish="stop", reasoning="r"):
        return JSONResponse({
            "choices": [{"message": {"content": content, "reasoning": reasoning},
                         "finish_reason": finish}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3}})

    async def health(self, _req):
        return JSONResponse({"engine": "fake"})

    async def metrics(self, _req):
        return JSONResponse({"metrics": "from the engine"})

    async def chat(self, req):
        body = await req.json()
        self.calls.append(body)
        mode = body.get("mode")
        nth = sum(1 for c in self.calls if c.get("mode") == mode)
        if "chat_template_kwargs" in body:
            return JSONResponse({"error": {"message": "chat_template is not supported"}}, 400)
        if mode == "flaky500":
            return JSONResponse({"error": {"message": "grammar rejected tokens"}}, 500) \
                if nth <= 2 else self._ok()
        if mode == "always500":
            return JSONResponse({"error": {"message": "internal error"}}, 500)
        if mode == "reason_out":
            return self._ok("", "length", "x" * 100) if nth == 1 else self._ok("answer after retry")
        if mode == "longthink":
            async def gen():
                for i in range(300):          # 6,600 characters of reasoning, then an answer
                    delta = {"reasoning": "thinking about it %03d. " % i}
                    yield ("data: " + json.dumps({"id": "x", "model": "m",
                                                  "choices": [{"delta": delta}]}) + "\n\n").encode()
                yield ("data: " + json.dumps({"id": "x", "model": "m", "choices": [
                    {"delta": {"content": "done"}, "finish_reason": "stop"}]})
                    + "\n\ndata: [DONE]\n\n").encode()
            return StreamingResponse(gen(), media_type="text/event-stream")
        return self._ok()


def _drive(px, requests: list[dict | str]) -> tuple[list[httpx.Response], _FakeEngine]:
    """Send each request (a chat body, or a GET path) through the proxy in-process."""
    engine = _FakeEngine()

    async def main() -> list[httpx.Response]:
        px.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=engine.app), timeout=None)
        out = []
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=px.app),
                                         base_url="http://proxy") as client:
                for item in requests:
                    if isinstance(item, str):
                        out.append(await client.get(item))
                    else:
                        out.append(await client.post("/v1/chat/completions", json=item))
        finally:
            await px.client.aclose()
            px.client = None
        return out

    return asyncio.run(main()), engine


USER = [{"role": "user", "content": "q"}]
TOOLS = [{"type": "function", "function": {"name": "Write", "parameters": {}}}]


def test_every_other_path_reaches_the_engine_untouched(px):
    """The health wait, the identity check and the KV gate read the engine itself."""
    (health, metrics), _ = _drive(px, ["/health", "/metrics"])
    assert health.status_code == 200 and health.json() == {"engine": "fake"}
    assert metrics.json() == {"metrics": "from the engine"}


def test_the_engine_never_sees_chat_template_kwargs(px):
    (resp,), engine = _drive(px, [{"messages": USER, "max_tokens": 10,
                                   "chat_template_kwargs": {"enable_thinking": False}}])
    assert resp.status_code == 200, resp.text
    seen = engine.calls[0]
    assert "chat_template_kwargs" not in seen and seen["reasoning_effort"] == "low"


def test_a_5xx_is_retried_twice_and_no_more(px):
    (flaky, dead), engine = _drive(px, [{"messages": USER, "mode": "flaky500"},
                                        {"messages": USER, "mode": "always500"}])
    assert flaky.status_code == 200 and dead.status_code == 500
    assert sum(1 for c in engine.calls if c.get("mode") == "flaky500") == 3
    assert sum(1 for c in engine.calls if c.get("mode") == "always500") == 3   # 1 + 2 retries
    assert any(r.get("retries") == 2 and r["status"] == 200 for r in _rows(px))


def test_a_reply_that_ran_out_while_reasoning_is_asked_again_at_low_effort(px):
    (resp,), engine = _drive(px, [{"messages": USER, "mode": "reason_out", "max_tokens": 1500}])
    assert resp.json()["choices"][0]["message"]["content"] == "answer after retry"
    first, second = [c for c in engine.calls if c.get("mode") == "reason_out"]
    assert second["reasoning_effort"] == "low"
    assert second["max_tokens"] == first["max_tokens"] + max(px.NOTHINK_ALLOWANCE, first["max_tokens"])
    assert any("reasoning-retry" in r["rewrites"] for r in _rows(px))


def test_a_reasoning_only_stream_is_cut_at_the_cap_its_request_earns(px):
    """6,600 characters of reasoning: over the no-tools cap set here, under the tools cap."""
    px.REASONING_CAP, px.REASONING_CAP_TOOLS = 500, 5000      # 2,000 and 20,000 characters
    (plain, tooled), _ = _drive(px, [
        {"messages": USER, "mode": "longthink", "stream": True},
        {"messages": USER, "mode": "longthink", "stream": True, "tools": TOOLS}])
    assert '"finish_reason": "length"' in plain.text and plain.text.endswith("data: [DONE]\n\n")
    assert '"finish_reason": "length"' not in tooled.text and '"finish_reason": "stop"' in tooled.text
    cut, kept = _rows(px)
    assert cut["finish"] == "length" and cut["reasoning_cap"]["cap_tokens"] == 500
    assert kept["finish"] == "stop" and "reasoning_cap" not in kept and kept["tools"] == 1


def test_the_request_log_holds_two_files_at_most(px):
    px.LOG_MAX_BYTES = 200
    for i in range(6):
        px._log({"n": i, "pad": "x" * 150})
    log = Path(px.LOG_PATH)
    assert log.exists() and Path(px.LOG_PATH + ".1").exists()
    assert sorted(p.name for p in log.parent.iterdir()) == ["requests.jsonl", "requests.jsonl.1"]
    assert json.loads(log.read_text().splitlines()[-1])["n"] == 5


# ------------------------------------------------------------------------- the launcher

def _stub_bin(tmp_path: Path, *, engine: str, proxy: str) -> Path:
    """A copy of the launcher beside stub children, so it runs them and nothing real."""
    stub = tmp_path / "bin"
    stub.mkdir()
    (stub / LAUNCHER.name).write_text(LAUNCHER.read_text())
    (stub / ENGINE_LAUNCHER.name).write_text("#!/usr/bin/env bash\n" + engine + "\n")
    (stub / PROXY.name).write_text(proxy + "\n")   # run by PROXY_PY, which is bash here
    return stub


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _launch(stub: Path, tmp_path: Path, **env) -> subprocess.Popen:
    full = {**os.environ, "PROXY_PY": "/bin/bash", "ENGINE_PORT": str(_free_port()),
            "PROXY_PORT": str(_free_port()), "STUB_DIR": str(tmp_path), **env}
    full.pop("DRY_RUN", None)
    return subprocess.Popen(["/bin/bash", str(stub / LAUNCHER.name)], env=full,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            start_new_session=True)


def _wait_for(path: Path, what: str) -> int:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if path.exists() and path.read_text().strip():
            return int(path.read_text())
        time.sleep(0.05)
    raise AssertionError(f"the stub {what} never started")


def _gone(pid: int) -> bool:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


# Each stub records its pid and then sleeps in the SAME process (exec), so a
# signal to that pid is a signal to the child the launcher is waiting on.
_LIVES = 'echo $$ > "$STUB_DIR/{name}.pid"; exec sleep 300'
_DIES = 'echo $$ > "$STUB_DIR/{name}.pid"; sleep 0.3; exit 7'


def test_dry_run_prints_both_commands_and_starts_nothing():
    out = subprocess.run(["/bin/bash", str(LAUNCHER)], env=dict(os.environ, DRY_RUN="1"),
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    engine, proxy = out.stdout.strip().splitlines()
    assert engine.startswith("engine: PORT=8098 ") and ENGINE_LAUNCHER.name in engine
    assert "NEMO_PROXY_PORT=8096" in proxy and "NEMO_UPSTREAM=http://127.0.0.1:8098" in proxy
    assert PROXY.name in proxy


def test_when_the_proxy_dies_the_engine_is_stopped_and_the_launcher_fails(tmp_path):
    """Half a pair is the failure: supervisord must see an exit and restart both."""
    stub = _stub_bin(tmp_path, engine=_LIVES.format(name="engine"), proxy=_DIES.format(name="proxy"))
    proc = _launch(stub, tmp_path)
    engine_pid = _wait_for(tmp_path / "engine.pid", "engine")
    out, _ = proc.communicate(timeout=60)
    assert proc.returncode == 7, out
    assert "a child exited" in out
    assert _gone(engine_pid), "the engine outlived the launcher"


def test_when_the_engine_dies_the_proxy_is_stopped_too(tmp_path):
    stub = _stub_bin(tmp_path, engine=_DIES.format(name="engine"), proxy=_LIVES.format(name="proxy"))
    proc = _launch(stub, tmp_path)
    proxy_pid = _wait_for(tmp_path / "proxy.pid", "proxy")
    out, _ = proc.communicate(timeout=60)
    assert proc.returncode == 7, out
    assert _gone(proxy_pid), "a proxy that outlives its engine holds :8096 against the next boot"


def test_a_stop_takes_both_children_down(tmp_path):
    stub = _stub_bin(tmp_path, engine=_LIVES.format(name="engine"), proxy=_LIVES.format(name="proxy"))
    proc = _launch(stub, tmp_path)
    pids = [_wait_for(tmp_path / f"{name}.pid", name) for name in ("engine", "proxy")]
    proc.send_signal(signal.SIGTERM)          # the launcher alone, not its group
    proc.communicate(timeout=60)
    assert proc.returncode == 143
    assert all(_gone(pid) for pid in pids)


def test_a_port_already_held_refuses_the_boot_before_anything_starts(tmp_path):
    stub = _stub_bin(tmp_path, engine=_LIVES.format(name="engine"), proxy=_LIVES.format(name="proxy"))
    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        held.listen(1)
        proc = _launch(stub, tmp_path, PROXY_PORT=str(held.getsockname()[1]))
        out, _ = proc.communicate(timeout=60)
    assert proc.returncode == 1 and "already in use" in out
    assert not (tmp_path / "engine.pid").exists(), "the engine was started over a held port"


# ----------------------------------------------------------- conf, config and the scripts

def _conf_line(key: str) -> str:
    lines = [ln for ln in CONF.read_text().splitlines() if ln.startswith(key + "=")]
    assert len(lines) == 1, f"{CONF.name} has {len(lines)} live `{key}=` lines"
    return lines[0][len(key) + 1:]


def _conf_env() -> dict[str, str]:
    return dict(re.findall(r'([A-Z_]+)="([^"]*)"', _conf_line("environment")))


def _primary() -> dict:
    return yaml.safe_load((ROOT / "config.yaml").read_text())["models"]["primary"]


def test_the_slot_runs_the_pair_launcher_and_both_scripts_exist():
    command = _conf_line("command")
    assert command.endswith("/agent-services/bin/" + LAUNCHER.name), command
    for script in (LAUNCHER, ENGINE_LAUNCHER, PROXY):
        assert script.is_file(), f"{script.name} is not in the tree"


def test_the_ports_agree_from_config_to_engine():
    env = _conf_env()
    base_url = _primary()["base_url"]
    assert base_url.endswith(":" + env["PROXY_PORT"]), "Lloyd must talk to the proxy"
    assert env["ENGINE_PORT"] != env["PROXY_PORT"]
    proxy_text, engine_text = PROXY.read_text(), ENGINE_LAUNCHER.read_text()
    assert f'"NEMO_UPSTREAM", "http://127.0.0.1:{env["ENGINE_PORT"]}"' in proxy_text
    assert f'"NEMO_PROXY_PORT", "{env["PROXY_PORT"]}"' in proxy_text
    assert f'PORT="${{PORT:-{env["ENGINE_PORT"]}}}"' in engine_text, (
        "a hand run of the engine launcher would bind the proxy's port")


def test_the_environment_carries_nothing_from_the_previous_occupant():
    """start-nemochonk.sh reads VLLM_VENV, MAX_NUM_SEQS and friends from its
    environment: a Qwen value left on the live line would boot the wrong venv."""
    env = _conf_env()
    leftovers = {"VLLM_VENV", "KV_CACHE_DTYPE", "KV_CACHE_MEMORY_BYTES", "LM_HEAD_FP8",
                 "MAX_NUM_BATCHED_TOKENS", "LONG_PREFILL_TOKEN_THRESHOLD",
                 "LANGUAGE_MODEL_ONLY", "MM_IMAGES_PER_PROMPT"} & set(env)
    assert not leftovers, f"the live environment= still sets {sorted(leftovers)}"
    assert env["MAX_MODEL_LEN"] == str(_primary()["context_length"])


def test_the_identity_check_names_the_model_the_launcher_serves():
    expect = _primary()["expect_model"].lower()
    model_dir = re.search(r'llm/models/([^"}]+)\}"', ENGINE_LAUNCHER.read_text()).group(1)
    assert expect in model_dir.lower(), (
        f"models.primary.expect_model={expect!r} is not in the model directory {model_dir!r}: "
        "vLLM reports that path as /v1/models `root`, which is what the check reads")
    assert _primary()["expect_kv_pool_tokens_min"] <= 3_758_610, (
        "the pool measured on four boots would fail its own floor")
    assert "fp8_ds_mla".startswith(_primary()["expect_kv_cache_dtype"]), (
        "the engine reports cache_dtype=fp8_ds_mla; the check matches a prefix of it")


def test_the_rollback_lines_are_kept_and_name_a_launcher_still_in_the_tree():
    text = CONF.read_text()
    kept = re.findall(r"^;\s+(command|environment)=(.*)$", text, re.M)
    assert [k for k, _ in kept] == ["command", "environment"], kept
    script = kept[0][1].rsplit("/", 1)[-1]
    assert (BIN / script).is_file(), f"the rollback command names {script}, which is gone"
    assert 'VLLM_VENV="' in kept[1][1] and 'KV_CACHE_DTYPE="fp8"' in kept[1][1]


def test_a_background_session_may_not_hand_boot_either_half():
    sys.path.insert(0, str(ROOT))
    from app.harness import service_control
    assert {LAUNCHER.name, ENGINE_LAUNCHER.name} <= service_control._LAUNCHERS
