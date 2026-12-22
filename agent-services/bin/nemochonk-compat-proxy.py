#!/usr/bin/env python3
"""OpenAI-compat translation proxy between Lloyd and a NemoChonk (Mistral 5 Nano)
engine served through vLLM's Mistral tokenizer path.

Lloyd was written against Qwen-on-vLLM, whose HF chat template takes
`chat_template_kwargs`. The Mistral path refuses several things Lloyd sends, so
this proxy sits on the primary's port and rewrites only `POST
/v1/chat/completions` bodies. Every other path, `/health`, `/v1/models`,
`/metrics` and `/tokenize` among them, passes through byte for byte, so the KV gate,
Mission Control and the identity check see the real engine.

Rewrites (each one is named in the request log as it is applied):

  ctk-drop        `chat_template_kwargs` / `chat_template` removed — the Mistral
                  path answers 400 to either ("chat_template is not supported").
  nothink->low    `enable_thinking: false` (or `thinking: false`) becomes
                  `reasoning_effort: low`. Reasoning cannot be switched off on this
                  model (tekken.json `model_settings_builder.reasoning_effort`:
                  low|high|max, default high); low is the nearest.
  nothink-budget  ...and, when the caller set `max_tokens`/`max_completion_tokens`
                  sized for a no-think answer, adds NEMO_NOTHINK_ALLOWANCE tokens
                  (2048) so the reasoning does not eat the answer.
  think-budget    (NEMO_THINK_BUDGETS=1, default OFF) `thinking_token_budget` set
                  when the caller named none: no-think -> NEMO_NOTHINK_ALLOWANCE, a
                  small caller `max_tokens` M -> M - max(512, M/4), none ->
                  NEMO_THINK_BUDGET. Off because this engine ignores the field: vLLM
                  derives the think-marker ids by encoding "[THINK]"/"[/THINK]" as
                  text, and the Mistral tokenizer returns 4 plain-text tokens for
                  each, not control tokens 34/35, so `reasoning_config` never enables
                  (measured 2026-12-20: budgets 16 and 400 both reasoned 373
                  tokens). Turn it on once the engine is patched. An upstream 400
                  naming the field turns it off for the process.
  reasoning-retry (non-streaming) a reply that ran out of `max_tokens` while still
                  reasoning — finish `length`, no content, no tool call — is sent
                  once more with low effort and the budget raised by
                  max(NEMO_NOTHINK_ALLOWANCE, the caller's max_tokens). 2026-12-20
                  autocode trial: low effort still spent a whole 1,024-token
                  allowance on 28 of 100 no-think 1,500-token calls, and Inner
                  Voice's 2,048-token thinking calls lost 6 of 192 answers.
  reasoning-cap   (streaming) a response still reasoning — no content, no tool
                  call — past its cap (estimated at 4 chars a token) is cut like the
                  loop guard, `finish_reason: length`. Two caps, chosen per request:
                  NEMO_REASONING_CAP (16384) for a request that declares no `tools`,
                  NEMO_REASONING_CAP_TOOLS (49152) for one that does. One
                  board-steward judgment on 2026-12-20 reasoned 32,767 tokens (218 s)
                  without answering, which is what the cap is for. But a tool turn
                  can need more than 16k before a large Write: on 2026-12-21 the
                  hard coding set's 812-line task was cut three responses running at
                  16,384 and never wrote the file, and passed in 278 s at 49,152
                  after about 21,000 tokens of reasoning. At the default `max_tokens`
                  (32,768) the tool cap is never reached first — the token bound is
                  what stops a tool turn that only reasons.
  toolname-fix    a replayed assistant tool call whose function name is not
                  `[A-Za-z0-9_-]{1,64}` is renamed — to the longest declared tool
                  its name starts with, else `invalid_tool_call` — and arguments
                  that are not JSON are wrapped as {"_unparsed": ...}
                  (`toolargs-fix`). The engine answers 400 to the whole request
                  otherwise ("Function name must be a-z, A-Z, 0-9…"), which killed
                  autocode round SM_20261221_022547 two minutes in: one degenerate
                  call (`Readfile_path" type="string" : /home/…`, the tail of a
                  loop-guard cut) sat in the history of every later iteration.
  toolid          tool-call ids that are not 9 alphanumerics are mapped to a
                  stable 9-char id (assistant `tool_calls[].id` and the matching
                  `tool` message's `tool_call_id` alike). vLLM's own fallback keeps
                  the last 9 characters, which can collide or carry `_`/`-`.
  max-tokens-default  a request naming no `max_tokens` gets
                  NEMO_MAX_TOKENS_DEFAULT (32768; 0 = off). The harness names none,
                  so the engine's bound is the context window: on 2026-12-20 one
                  injection-canary turn streamed 191,052 tokens into a single tool
                  call's arguments (15 min at ~214 tok/s — fast enough that
                  `stream_chunk_timeout_seconds` never fires).
  loop-guard      (streaming, NEMO_LOOP_GUARD=1 default) a response whose last 256
                  chars recur 10 times in its last 12k chars, past 8k generated, is
                  cut: the engine request is aborted and the client gets
                  `finish_reason: length` + [DONE]; logged as `loop_guard`, and the
                  request is saved to NEMO_LOOP_DUMP_DIR when set. Not reproduced in
                  ~90 canary episodes and 12 copy-stress runs after the 191k one,
                  so this is the backstop that catches the next one with evidence.
  empty-assistant-drop  an assistant message with no tool_calls and empty
                  content is dropped — the engine answers 400 ("must have
                  either content or tool_calls"), and Lloyd's history can hold
                  one (a reply that was all reasoning, a stopped turn).
  tool-image      image parts inside a `tool` message are moved into a user
                  message right after the tool results (NEMO_TOOL_IMAGES=move,
                  default) — set `keep` if the engine accepts them in place.

A 5xx from the engine before any byte has reached the client is retried up to
NEMO_RETRY_5XX times (2): ~5% of JSON-mode calls died on "grammar rejected tokens"
(scheduler terminates the request, HTTP 500) and an immediate resend succeeds.

One JSON line per chat request goes to NEMO_PROXY_LOG (status, ms, stream,
rewrites, effort, prompt/completion/reasoning tokens when reported, roles, the
upstream error text on a non-2xx). No message content is logged.

Under supervisord this file is started by `start-nemochonk-primary.sh`, beside the
engine, as the one program `agent-llm-primary`.

Env: NEMO_PROXY_HOST (127.0.0.1) NEMO_PROXY_PORT (8096) NEMO_UPSTREAM
(http://127.0.0.1:8098) NEMO_PROXY_LOG NEMO_DEFAULT_EFFORT NEMO_NOTHINK_ALLOWANCE
(2048) NEMO_THINK_BUDGETS (0) NEMO_THINK_BUDGET (16384) NEMO_REASONING_CAP (16384)
NEMO_REASONING_CAP_TOOLS (49152) NEMO_RETRY_5XX (2) NEMO_KEEP_REASONING (0)
NEMO_TOOL_IMAGES (move) NEMO_PROXY_LOG_MAX_BYTES (67108864; the request log is
renamed to `<log>.1` past it, replacing the previous `.1`, so it holds two files).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from typing import Any

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route

UPSTREAM = os.environ.get("NEMO_UPSTREAM", "http://127.0.0.1:8098").rstrip("/")
LOG_PATH = os.environ.get("NEMO_PROXY_LOG", "")
DEFAULT_EFFORT = os.environ.get("NEMO_DEFAULT_EFFORT", "").strip() or None
NOTHINK_ALLOWANCE = int(os.environ.get("NEMO_NOTHINK_ALLOWANCE", "2048"))
THINK_BUDGETS = os.environ.get("NEMO_THINK_BUDGETS", "0") == "1"
REASONING_CAP = int(os.environ.get("NEMO_REASONING_CAP", "16384"))
REASONING_CAP_TOOLS = int(os.environ.get("NEMO_REASONING_CAP_TOOLS", "49152"))
LOG_MAX_BYTES = int(os.environ.get("NEMO_PROXY_LOG_MAX_BYTES", str(64 * 1024 * 1024)))
THINK_BUDGET = int(os.environ.get("NEMO_THINK_BUDGET", "16384"))
RETRY_5XX = int(os.environ.get("NEMO_RETRY_5XX", "2"))
_budget_rejected = False   # set once if the engine refuses thinking_token_budget
KEEP_REASONING = os.environ.get("NEMO_KEEP_REASONING", "0") == "1"
MAX_TOKENS_DEFAULT = int(os.environ.get("NEMO_MAX_TOKENS_DEFAULT", "32768"))
# Diagnostics only: when set, every chat request's translated body and the head
# and tail of what came back (content, reasoning, tool-call arguments) are written
# to one JSON file per request here. Message content IS written — never leave it on.
DUMP_DIR = os.environ.get("NEMO_PROXY_DUMP_DIR", "")
DUMP_KEEP = 8000   # chars kept from each end of a generated field
# Loop guard (streaming only): once a response has generated LOOP_MIN_CHARS, if the
# last LOOP_BLOCK chars of its output occur LOOP_REPEATS times in the last
# LOOP_WINDOW chars, the upstream request is aborted and the client gets a clean
# `finish_reason: length` + [DONE]. The request is saved to LOOP_DUMP_DIR (if set) so
# the next loop can be diagnosed — the 2026-12-20 one could not be.
LOOP_GUARD = os.environ.get("NEMO_LOOP_GUARD", "1") == "1"
LOOP_MIN_CHARS, LOOP_BLOCK, LOOP_WINDOW, LOOP_REPEATS = 8000, 256, 12000, 10
LOOP_DUMP_DIR = os.environ.get("NEMO_LOOP_DUMP_DIR", "")
TOOL_IMAGES = os.environ.get("NEMO_TOOL_IMAGES", "move")

EFFORTS = ("low", "high", "max")
EFFORT_MAP = {"none": "low", "minimal": "low", "low": "low", "medium": "high",
              "high": "high", "xhigh": "max", "max": "max"}
_ID_OK = re.compile(r"^[A-Za-z0-9]{9}$")
_NAME_OK = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_B62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
HOP_HEADERS = {"host", "content-length", "connection", "keep-alive", "transfer-encoding",
               "te", "trailer", "upgrade", "proxy-authorization", "proxy-authenticate",
               "content-encoding"}

_log_lock = threading.Lock()


def _log(row: dict) -> None:
    if not LOG_PATH:
        return
    line = json.dumps(row, separators=(",", ":"), default=str)
    with _log_lock:
        try:
            if LOG_MAX_BYTES > 0 and os.path.getsize(LOG_PATH) > LOG_MAX_BYTES:
                os.replace(LOG_PATH, LOG_PATH + ".1")
        except OSError:   # no log yet, or a rename that lost a race: keep writing
            pass
        with open(LOG_PATH, "a") as f:
            f.write(line + "\n")


DUMP_MIN_TOKENS = int(os.environ.get("NEMO_PROXY_DUMP_MIN_TOKENS", "0"))


def _dump(row: dict, body: dict, response: Any) -> None:
    if (row.get("completion_tokens") or 0) < DUMP_MIN_TOKENS and row.get("finish") != "length":
        return
    try:
        name = f"{row['ts']:.3f}-{row.get('status')}-{row.get('completion_tokens') or 0}.json"
        with open(os.path.join(DUMP_DIR, name), "w") as f:
            json.dump({"row": row, "request": body, "response": response}, f)
    except Exception:  # noqa: BLE001 — diagnostics never break a request
        pass


def _short_id(raw: str) -> str:
    n = int.from_bytes(hashlib.sha1(raw.encode()).digest()[:8], "big")
    out = []
    for _ in range(9):
        n, r = divmod(n, 62)
        out.append(_B62[r])
    return "".join(out)


def _fix_id(raw: Any, applied: set) -> Any:
    if isinstance(raw, str) and not _ID_OK.match(raw):
        applied.add("toolid")
        return _short_id(raw)
    return raw


def _repair_name(name: Any, declared: list[str]) -> str:
    text = name if isinstance(name, str) else ""
    for cand in sorted(declared, key=len, reverse=True):
        if cand and text.startswith(cand) and _NAME_OK.match(cand):
            return cand
    return "invalid_tool_call"


def _fix_call(c: Any, declared: list[str], applied: set) -> Any:
    if not isinstance(c, dict) or not isinstance(c.get("function"), dict):
        return c
    fn = c["function"]
    new = dict(fn)
    if not (isinstance(fn.get("name"), str) and _NAME_OK.match(fn["name"])):
        new["name"] = _repair_name(fn.get("name"), declared)
        applied.add("toolname-fix")
    args = fn.get("arguments")
    if isinstance(args, str) and args.strip():
        try:
            json.loads(args)
        except ValueError:
            new["arguments"] = json.dumps({"_unparsed": args[:4000]})
            applied.add("toolargs-fix")
    return dict(c, function=new) if new != fn else c


def _ran_out_reasoning(data: bytes) -> bool:
    try:
        ch = json.loads(data)["choices"][0]
        msg = ch.get("message") or {}
    except (ValueError, KeyError, IndexError, TypeError):
        return False
    return (ch.get("finish_reason") == "length" and not (msg.get("content") or "").strip()
            and not msg.get("tool_calls"))


def reasoning_cap_for(body: dict) -> int:
    """The reasoning cap, in tokens, for one request: a turn that declares tools may
    plan a large write before its first call; a judgment call has no such reason."""
    return REASONING_CAP_TOOLS if body.get("tools") else REASONING_CAP


def _is_image_part(part: Any) -> bool:
    return isinstance(part, dict) and part.get("type") in ("image_url", "image", "input_image")


def translate(body: dict) -> tuple[dict, list[str], dict]:
    """The rewritten body, the rewrites applied, and facts for the log."""
    applied: set[str] = set()
    facts: dict[str, Any] = {}
    nothink = False
    caller_max = next((body[k] for k in ("max_tokens", "max_completion_tokens")
                       if isinstance(body.get(k), int)), None)

    ctk = body.pop("chat_template_kwargs", None)
    if body.pop("chat_template", None) is not None:
        applied.add("ctk-drop")
    if ctk is not None:
        applied.add("ctk-drop")
        if isinstance(ctk, dict):
            flag = ctk.get("enable_thinking", ctk.get("thinking"))
            if flag is False:
                nothink = True
            facts["ctk_keys"] = sorted(ctk)

    effort = body.get("reasoning_effort")
    if effort is not None:
        mapped = EFFORT_MAP.get(str(effort).lower())
        if mapped is None:
            mapped = "high"
        if mapped != effort:
            applied.add(f"effort:{effort}->{mapped}")
        body["reasoning_effort"] = mapped
        if str(effort).lower() in ("none", "minimal"):
            nothink = True
    elif nothink:
        body["reasoning_effort"] = "low"
        applied.add("nothink->low")
    elif DEFAULT_EFFORT:
        body["reasoning_effort"] = DEFAULT_EFFORT
        applied.add("effort-default")

    if nothink and NOTHINK_ALLOWANCE > 0:
        for key in ("max_tokens", "max_completion_tokens"):
            if isinstance(body.get(key), int):
                body[key] = body[key] + NOTHINK_ALLOWANCE
                applied.add("nothink-budget")
    if MAX_TOKENS_DEFAULT > 0 and not any(
            isinstance(body.get(k), int) for k in ("max_tokens", "max_completion_tokens")):
        body["max_tokens"] = MAX_TOKENS_DEFAULT
        applied.add("max-tokens-default")
    facts["effort"] = body.get("reasoning_effort") or "default"
    if THINK_BUDGETS and not _budget_rejected and body.get("thinking_token_budget") is None:
        if nothink:
            budget = NOTHINK_ALLOWANCE
        elif caller_max is not None:
            budget = max(256, caller_max - max(512, caller_max // 4))
        else:
            budget = THINK_BUDGET
        if budget > 0:
            body["thinking_token_budget"] = budget
            applied.add("think-budget")
            facts["think_budget"] = budget

    msgs = body.get("messages")
    if isinstance(msgs, list):
        out: list[dict] = []
        pending_images: list[Any] = []
        declared = [((t or {}).get("function") or {}).get("name") or "" for t in body.get("tools") or []
                    if isinstance(t, dict)]

        def flush_images() -> None:
            if pending_images:
                out.append({"role": "user", "content": [
                    {"type": "text", "text": "[images returned by the tool calls above]"},
                    *pending_images]})
                pending_images.clear()

        for m in msgs:
            if not isinstance(m, dict):
                out.append(m)
                continue
            role = m.get("role")
            if role != "tool":
                flush_images()
            if role == "assistant":
                if not KEEP_REASONING:
                    for k in ("reasoning", "reasoning_content"):
                        if k in m:
                            m = {kk: vv for kk, vv in m.items() if kk != k}
                            applied.add("reasoning-strip")
                content = m.get("content")
                if not m.get("tool_calls") and (
                        content is None or (isinstance(content, str) and not content.strip())):
                    # "Assistant message must have either content or tool_calls"
                    # (400). An empty reply carries nothing the model can use.
                    applied.add("empty-assistant-drop")
                    continue
                if m.get("tool_calls"):
                    calls = []
                    for c in m["tool_calls"]:
                        if isinstance(c, dict) and "id" in c:
                            c = dict(c, id=_fix_id(c["id"], applied))
                        calls.append(_fix_call(c, declared, applied))
                    m = dict(m, tool_calls=calls)
            elif role == "tool":
                if "tool_call_id" in m:
                    m = dict(m, tool_call_id=_fix_id(m["tool_call_id"], applied))
                content = m.get("content")
                if TOOL_IMAGES == "move" and isinstance(content, list) and any(
                        _is_image_part(p) for p in content):
                    imgs = [p for p in content if _is_image_part(p)]
                    text = [p for p in content if not _is_image_part(p)]
                    pending_images.extend(imgs)
                    m = dict(m, content=text or [{"type": "text", "text": "[image attached below]"}])
                    applied.add("tool-image")
            out.append(m)
        flush_images()
        body["messages"] = out
        facts["roles"] = "".join((m.get("role") or "?")[0] for m in out if isinstance(m, dict))[-40:]
        facts["n_msgs"] = len(out)
    facts["tools"] = len(body.get("tools") or [])
    if body.get("tool_choice") not in (None, "auto"):
        facts["tool_choice"] = body["tool_choice"] if isinstance(body["tool_choice"], str) else "named"
    if body.get("response_format"):
        facts["response_format"] = (body["response_format"] or {}).get("type")
    return body, sorted(applied), facts


client: httpx.AsyncClient | None = None


def _client() -> httpx.AsyncClient:
    global client
    if client is None:
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(None, connect=10.0),
            limits=httpx.Limits(max_connections=256, max_keepalive_connections=64))
    return client


def _fwd_headers(req: Request) -> dict:
    return {k: v for k, v in req.headers.items() if k.lower() not in HOP_HEADERS}


def _resp_headers(h: httpx.Headers) -> dict:
    return {k: v for k, v in h.items() if k.lower() not in HOP_HEADERS}


def _usage_from(obj: dict | None) -> dict:
    u = (obj or {}).get("usage") or {}
    out = {"prompt_tokens": u.get("prompt_tokens"), "completion_tokens": u.get("completion_tokens")}
    det = u.get("completion_tokens_details") or {}
    if det.get("reasoning_tokens") is not None:
        out["reasoning_tokens"] = det["reasoning_tokens"]
    ptd = u.get("prompt_tokens_details") or {}
    if ptd.get("cached_tokens") is not None:
        out["cached_tokens"] = ptd["cached_tokens"]
    return out


async def chat(req: Request) -> Response:
    t0 = time.time()
    raw = await req.body()
    try:
        body = json.loads(raw)
    except ValueError:
        return await passthrough(req, raw=raw)
    body, applied, facts = translate(body)
    stream = bool(body.get("stream"))
    row = {"ts": round(t0, 3), "path": "/v1/chat/completions", "stream": stream,
           "rewrites": applied, "priority": body.get("priority"),
           "max_tokens": body.get("max_tokens") or body.get("max_completion_tokens"), **facts}
    global _budget_rejected
    cli = _client()
    headers = _fwd_headers(req)
    retries = 0
    reasoning_retried = False
    while True:
        upstream_req = cli.build_request("POST", f"{UPSTREAM}/v1/chat/completions",
                                         headers=headers, content=json.dumps(body).encode())
        try:
            up = await cli.send(upstream_req, stream=True)
        except httpx.HTTPError as exc:
            row.update(status=502, ms=int((time.time() - t0) * 1000), error=f"{type(exc).__name__}: {exc}")
            _log(row)
            return Response(json.dumps({"error": {"message": f"nemochonk proxy: upstream {exc}"}}),
                            status_code=502, media_type="application/json")
        if up.status_code < 400 and stream:
            break
        data = await up.aread()
        if up.status_code < 400:
            await up.aclose()
            small = (body.get("max_tokens") or body.get("max_completion_tokens") or 0) < 16384
            if not reasoning_retried and small and _ran_out_reasoning(data):
                # Out of max_tokens mid-reasoning: no answer reached the caller.
                reasoning_retried = True
                body["reasoning_effort"] = "low"
                for key in ("max_tokens", "max_completion_tokens"):
                    if isinstance(body.get(key), int):
                        body[key] = body[key] + max(NOTHINK_ALLOWANCE, body[key])
                row["rewrites"] = row["rewrites"] + ["reasoning-retry"]
                continue
            break
        await up.aclose()
        if (up.status_code == 400 and "thinking_token_budget" in body
                and b"thinking_token_budget" in data):
            # The engine was started without --reasoning-config and says so: stop
            # sending the field for the life of this process, resend without it.
            _budget_rejected = True
            body.pop("thinking_token_budget", None)
            row["rewrites"] = [r for r in row["rewrites"] if r != "think-budget"] + ["think-budget-refused"]
            continue
        if up.status_code >= 500 and retries < RETRY_5XX:
            retries += 1
            row["retries"] = retries
            continue
        break

    if up.status_code >= 400 or not stream:
        row.update(status=up.status_code, ms=int((time.time() - t0) * 1000))
        try:
            obj = json.loads(data)
        except ValueError:
            obj = None
        if up.status_code >= 400:
            row["error"] = ((obj or {}).get("error") or {}).get("message") if isinstance(obj, dict) else data[:400].decode(errors="replace")
        else:
            row.update(_usage_from(obj))
            try:
                ch = obj["choices"][0]
                row["finish"] = ch.get("finish_reason")
                msg = ch.get("message") or {}
                row["tool_calls"] = len(msg.get("tool_calls") or [])
                row["content_chars"] = len(msg.get("content") or "")
                row["reasoning_chars"] = len(msg.get("reasoning") or msg.get("reasoning_content") or "")
            except (KeyError, IndexError, TypeError):
                pass
        _log(row)
        if DUMP_DIR:
            _dump(row, body, obj if isinstance(obj, dict) else {"raw": data[:DUMP_KEEP].decode(errors="replace")})
        return Response(data, status_code=up.status_code, headers=_resp_headers(up.headers))

    state = {"tail": b"", "finish": None, "tool_calls": 0, "content": 0, "reasoning": 0,
             "first_ms": None, "done": False}
    gen = {"content": ["", ""], "reasoning": ["", ""], "args": ["", ""]}  # [head, tail]
    loop = {"buf": "", "total": 0, "next_check": LOOP_MIN_CHARS, "fired": False, "model": "", "id": ""}
    cap = reasoning_cap_for(body)

    def watch(text: str) -> None:
        if not LOOP_GUARD or not text:
            return
        loop["buf"] = (loop["buf"] + text)[-LOOP_WINDOW:]
        loop["total"] += len(text)
        if loop["total"] < loop["next_check"]:
            return
        loop["next_check"] = loop["total"] + 1000
        block = loop["buf"][-LOOP_BLOCK:]
        if len(block) == LOOP_BLOCK and loop["buf"].count(block) >= LOOP_REPEATS:
            loop["fired"] = True

    def keep(field: str, text: str) -> None:
        if not DUMP_DIR or not text:
            return
        head, tail = gen[field]
        if len(head) < DUMP_KEEP:
            take = text[:DUMP_KEEP - len(head)]
            gen[field][0] = head + take
            text = text[len(take):]
        if text:
            gen[field][1] = (tail + text)[-DUMP_KEEP:]

    def scan(chunk: bytes) -> None:
        buf = state["tail"] + chunk
        lines = buf.split(b"\n")
        state["tail"] = lines.pop()
        for ln in lines:
            if not ln.startswith(b"data: ") or ln == b"data: [DONE]":
                continue
            try:
                ev = json.loads(ln[6:])
            except ValueError:
                continue
            if ev.get("usage"):
                row.update(_usage_from(ev))
            loop["model"] = ev.get("model") or loop["model"]
            loop["id"] = ev.get("id") or loop["id"]
            for ch in ev.get("choices") or []:
                d = ch.get("delta") or {}
                if state["first_ms"] is None and (d.get("content") or d.get("reasoning")
                                                  or d.get("reasoning_content") or d.get("tool_calls")):
                    state["first_ms"] = int((time.time() - t0) * 1000)
                state["content"] += len(d.get("content") or "")
                state["reasoning"] += len(d.get("reasoning") or d.get("reasoning_content") or "")
                keep("content", d.get("content") or "")
                keep("reasoning", d.get("reasoning") or d.get("reasoning_content") or "")
                watch(d.get("content") or "")
                watch(d.get("reasoning") or d.get("reasoning_content") or "")
                for tc in d.get("tool_calls") or []:
                    watch((tc.get("function") or {}).get("arguments") or "")
                for tc in d.get("tool_calls") or []:
                    if tc.get("id"):
                        state["tool_calls"] += 1
                        keep("args", f"\n<<call {(tc.get('function') or {}).get('name')}>>\n")
                    keep("args", (tc.get("function") or {}).get("arguments") or "")
                if ch.get("finish_reason"):
                    state["finish"] = ch["finish_reason"]
                if (cap > 0 and not loop["fired"] and not state["content"]
                        and not state["tool_calls"] and state["reasoning"] > cap * 4):
                    loop["fired"] = True
                    loop["why"] = "reasoning_cap"

    async def body_iter():
        try:
            async for chunk in up.aiter_raw():
                try:
                    scan(chunk)
                except Exception:  # noqa: BLE001 — logging never breaks the stream
                    pass
                if loop["fired"]:
                    # Forward only the complete lines already scanned, then end the
                    # stream as a length stop. Closing `up` aborts it in vLLM.
                    pending = len(state["tail"])
                    cut = chunk if not pending else (chunk[:-pending] if pending < len(chunk) else b"")
                    if cut:
                        yield cut
                    stop = {"id": loop["id"], "object": "chat.completion.chunk", "model": loop["model"],
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]}
                    yield f"data: {json.dumps(stop)}\n\ndata: [DONE]\n\n".encode()
                    state["finish"] = "length"
                    break
                yield chunk
            state["done"] = True
        finally:
            await up.aclose()

    def finish_log() -> None:
        row.update(status=up.status_code, ms=int((time.time() - t0) * 1000),
                   first_ms=state["first_ms"], finish=state["finish"],
                   tool_calls=state["tool_calls"], content_chars=state["content"],
                   reasoning_chars=state["reasoning"], complete=state["done"])
        if loop["fired"] and loop.get("why") == "reasoning_cap":
            row["reasoning_cap"] = {"reasoning_chars": state["reasoning"], "cap_tokens": cap}
        elif loop["fired"]:
            row["loop_guard"] = {"generated_chars": loop["total"], "tail": loop["buf"][-300:]}
            if LOOP_DUMP_DIR:
                try:
                    os.makedirs(LOOP_DUMP_DIR, exist_ok=True)
                    with open(os.path.join(LOOP_DUMP_DIR, f"loop-{row['ts']:.3f}.json"), "w") as f:
                        json.dump({"row": row, "request": body, "window": loop["buf"]}, f)
                except Exception:  # noqa: BLE001
                    pass
        _log(row)
        if DUMP_DIR:
            _dump(row, body, {k: {"head": h, "tail": t} for k, (h, t) in gen.items()})

    return StreamingResponse(body_iter(), status_code=up.status_code,
                             headers=_resp_headers(up.headers),
                             background=BackgroundTask(finish_log))


async def passthrough(req: Request, raw: bytes | None = None) -> Response:
    t0 = time.time()
    cli = _client()
    path = req.url.path + (f"?{req.url.query}" if req.url.query else "")
    content = raw if raw is not None else await req.body()
    try:
        up = await cli.send(cli.build_request(req.method, f"{UPSTREAM}{path}",
                                              headers=_fwd_headers(req), content=content),
                            stream=True)
    except httpx.HTTPError as exc:
        _log({"ts": round(t0, 3), "path": req.url.path, "status": 502, "error": str(exc)})
        return Response(f"nemochonk proxy: upstream {exc}", status_code=502)
    if up.status_code >= 400:
        data = await up.aread()
        await up.aclose()
        _log({"ts": round(t0, 3), "path": req.url.path, "method": req.method,
              "status": up.status_code, "error": data[:400].decode(errors="replace")})
        return Response(data, status_code=up.status_code, headers=_resp_headers(up.headers))

    async def it():
        try:
            async for chunk in up.aiter_raw():
                yield chunk
        finally:
            await up.aclose()

    return StreamingResponse(it(), status_code=up.status_code, headers=_resp_headers(up.headers))


app = Starlette(routes=[
    Route("/v1/chat/completions", chat, methods=["POST"]),
    Route("/{path:path}", passthrough, methods=["GET", "POST", "PUT", "DELETE", "HEAD", "OPTIONS"]),
])

if __name__ == "__main__":
    uvicorn.run(app, host=os.environ.get("NEMO_PROXY_HOST", "127.0.0.1"),
                port=int(os.environ.get("NEMO_PROXY_PORT", "8096")),
                log_level="warning", access_log=False)
