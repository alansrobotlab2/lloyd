"""A second reader on a DIFFERENT model: the Qwen4 secondary (`models.secondary`).

Why it exists. The #1903 confirm reader (`review.confirm_reader`) asks the
grader a second time about one blocking entry, and #2305 switched it off
because "the second reader grades the same weights as the first pass, so a
31.5 % overturn rate is indistinguishable from noise" — re-arming it "needs a
structurally different second reader". The 2026-11-22 review found the same
for false `met`s (both were same-model second-reading flips) and ruled out a
second grader on a 24 GB card at ~20k tokens. Since 2026-12-08 GPU 4 serves
Qwen4-35B-A3B with a 179K-token pool: a different model family, trained apart,
with room for a review's diff. This module makes it available as a reader;
whether it is *used* is `automod.review.confirm_engine` (default `grader`,
outside the fence like `confirm` itself) plus the existing `automod.review.confirm`
switch, and both stay where they are until `review_tools replay-confirm
--engine secondary` / `calibrate --confirm-engine secondary` say otherwise.

Shape. `secondary_grader_fn` has `review.run_grader`'s keyword signature and
answer shape (`{"ok", "structured", "session_id", "error"}`), so it drops into
`review.confirm_reader(run_grader_fn=...)` and `review_tools.live_replay_reader`
unchanged. It is one schema-bound chat completion — no tools, no session — so
the reader sees exactly what `build_confirm_prompt` gives it (the entry, the
clauses, the diff) and nothing it could go and fetch. Every call is appended to
`$DATA_ROOT/automod/secondary-reader.jsonl` (prompt hash, answer, seconds) so
a vote can be audited after the fact even though it has no transcript.

Routing. `app.config.resolve_model_alias` rewrites `secondary` to `primary`
while `secondary_enabled` is false, which is what keeps every *turn* off the
card (Alan, 2026-12-08: not for Lloyd's use yet). This module deliberately
does not go through it: it reads `models.secondary.base_url` itself and
refuses — `ok: False`, which every confirm path reads as "upheld" — unless
`/v1/models` serves `models.secondary.expect_model`. A reader that silently
fell back to the primary would be the same-weights reader this exists to
replace.
"""

from __future__ import annotations

import hashlib
import json
import time
import urllib.error
import urllib.request
from pathlib import Path

ENGINE_GRADER = "grader"
ENGINE_SECONDARY = "secondary"
ENGINES = (ENGINE_GRADER, ENGINE_SECONDARY)
DEFAULT_TIMEOUT_S = 240.0
MAX_TOKENS = 6000


def _slot() -> dict:
    from app.config import CONFIG
    return dict(((CONFIG.get("models") or {}).get("secondary")) or {})


def log_path() -> Path:
    from app.paths import DATA_ROOT
    return DATA_ROOT / "automod" / "secondary-reader.jsonl"


def serving(slot: dict | None = None, *, timeout: float = 5.0) -> tuple[bool, str]:
    """(True, served id) when the secondary endpoint serves `expect_model`."""
    slot = slot if slot is not None else _slot()
    base = str(slot.get("base_url") or "").rstrip("/")
    expect = str(slot.get("expect_model") or "").strip()
    if not base:
        return False, "models.secondary.base_url is unset"
    try:
        with urllib.request.urlopen(f"{base}/v1/models", timeout=timeout) as r:
            ids = [m.get("id", "") for m in json.load(r).get("data", [])]
    except Exception as exc:  # noqa: BLE001
        return False, f"secondary unreachable ({type(exc).__name__})"
    hit = next((i for i in ids if expect and expect in i), "")
    if not hit:
        return False, f"secondary serves {ids}, not {expect!r}"
    return True, hit


def _log(row: dict) -> None:
    try:
        p = log_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 — the audit row never decides a vote
        pass


def _post(url: str, body: dict, timeout: float) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def secondary_grader_fn(*, prompt: str, final_schema: dict | None = None,
                        final_schema_prompt: str = "", timeout: float = DEFAULT_TIMEOUT_S,
                        item_id: int = 0, round_id: str = "", post=None, slot=None,
                        check_serving=None, **_ignored) -> dict:
    """`review.run_grader`-shaped: one schema-bound completion on the secondary."""
    slot = slot if slot is not None else _slot()
    started = time.monotonic()
    phash = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]
    ok, served = (check_serving or serving)(slot)
    if not ok:
        _log({"ts": time.time(), "round_id": round_id, "item_id": item_id,
              "prompt_sha": phash, "ok": False, "error": served})
        return {"ok": False, "error": served, "session_id": "", "structured": None}
    user = prompt + ("\n\n" + final_schema_prompt if final_schema_prompt else "")
    body = {
        "model": "secondary",
        "messages": [{"role": "user", "content": user}],
        "max_tokens": MAX_TOKENS,
        "temperature": 0.2,
        # A reader that is asked one narrow question; medium thinking is enough
        # and keeps a vote under a minute on the 3090.
        "chat_template_kwargs": {"enable_thinking": True},
        "reasoning_effort": "medium",
    }
    if final_schema:
        body["response_format"] = {"type": "json_schema", "json_schema": {
            "name": str(final_schema.get("title") or "verdict"), "schema": final_schema,
            "strict": True}}
    base = str(slot.get("base_url") or "").rstrip("/")
    try:
        resp = (post or _post)(f"{base}/v1/chat/completions", body, timeout)
        msg = (resp.get("choices") or [{}])[0].get("message") or {}
        text = (msg.get("content") or "").strip()
        structured = parse_answer(text, final_schema)
        out = {"ok": isinstance(structured, dict), "structured": structured,
               "session_id": "", "error": "" if isinstance(structured, dict)
               else "the secondary returned no JSON object", "model": served}
    except (urllib.error.URLError, TimeoutError, ValueError, KeyError, IndexError) as exc:
        out = {"ok": False, "structured": None, "session_id": "",
               "error": f"{type(exc).__name__}: {str(exc)[:160]}", "model": served}
    _log({"ts": time.time(), "round_id": round_id, "item_id": item_id, "prompt_sha": phash,
          "ok": out["ok"], "structured": out["structured"], "error": out["error"],
          "model": served, "seconds": round(time.monotonic() - started, 1)})
    return out


def confirm_engine() -> str:
    """`automod.review.confirm_engine`; anything unrecognised is `grader`."""
    from app.config import CONFIG
    raw = (((CONFIG.get("automod") or {}).get("review") or {}).get("confirm_engine"))
    raw = str(raw or ENGINE_GRADER).strip().lower()
    return raw if raw in ENGINES else ENGINE_GRADER


def confirm_engine_fn():
    """The `run_grader_fn` the gate's confirm step should use: None = the grader."""
    return secondary_grader_fn if confirm_engine() == ENGINE_SECONDARY else None


def parse_answer(text: str, schema: dict | None = None) -> dict | None:
    """The JSON object in a secondary answer, read defensively. Never raises.

    `secondary_grader_fn` used to `json.loads` the whole `content`, and the slot's
    current occupant does not enforce `response_format: json_schema` on a plain
    answer (config.yaml `automod.review.confirm_engine`; architecture/vllm.md
    §1.2), so an answer wrapped in a ```json fence, led by a sentence, or carrying a
    stray `<think>` block raised `ValueError` and came back `ok: False` — which every
    confirm path reads as "upheld". Every vote would then have been a silent
    abstention (automod review, finding 11, 2026-12-24; read from code, the
    endpoint was not called). Order: the whole text, then each fenced block, then
    each balanced `{…}`; among candidates the first carrying every key the schema
    requires wins, else the first object. None when nothing parses.
    """
    import re
    body = re.sub(r"<think>.*?</think>", "", str(text or ""), flags=re.S).strip()
    if not body:
        return None
    candidates: list[dict] = []

    def _take(blob: str) -> None:
        try:
            obj = json.loads(blob)
        except (ValueError, TypeError):
            return
        if isinstance(obj, dict) and obj not in candidates:
            candidates.append(obj)

    _take(body)
    for blob in re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", body, re.S):
        _take(blob)
    for start in [i for i, ch in enumerate(body) if ch == "{"][:64]:
        depth = 0
        for j in range(start, len(body)):
            if body[j] == "{":
                depth += 1
            elif body[j] == "}":
                depth -= 1
                if depth == 0:
                    _take(body[start:j + 1])
                    break
    if not candidates:
        return None
    required = [str(k) for k in ((schema or {}).get("required") or [])]
    for obj in candidates:
        if all(k in obj for k in required):
            return obj
    return candidates[0]
