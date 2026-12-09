"""Scrub every stored credential VALUE out of every text tool result (#5024).

`app/harness/credential_store.py` keeps a vaulted credential out of a Bash
child's environment and swaps it in at the egress gate, but neither half looks at
what comes BACK from a tool. A turn that reads a file a secret was pasted into
(a log, a saved config, a support transcript), or a chat turn on the
`secret_read_deny` carve-out, puts the value in the tool result — and from there
in `sessions/<id>.json`, every compaction summary and the qmd session index.
This module closes that lane at the one place every tool result passes:
`agent_mcp/main.call_tool` calls `scrub_result_async` right after the module
returns, BEFORE the effect ledger stores the result for a replay, so neither the
model, the transcript nor the ledger ever holds the bytes.

The idea is hermes-agent's exact-value scrub (`agent/redact_secret_sources.py`,
applied in `agent/tool_dispatch_helpers.py:418-427`, MIT), recreated over the
stores this box already has rather than a registry of its own:

- **What is a stored credential**: every name `credential_store.vaulted_names()`
  returns (the registry, the secret-shaped names in `~/lloyd/.env`, the
  secret-shaped names in this process's environment), with its live value from
  `credential_store.real_value`, plus the aggregator's own credential
  (`aggregator_auth.read_token(publish=False)`, under `LLOYD_MCP_TOKEN`).
- **Exact substring, never a shape**: shapes are `outbound_content`'s job. A value
  is replaced wherever it occurs, as written, stripped, and in its JSON-string
  form (what `http_fetch` and every JSON-returning tool carry). Longest first, so
  a value inside another never leaves the longer one half-scrubbed.
- **What is NOT registered** (each would scrub ordinary text from every result):
  a value under `MIN_VALUE_CHARS`; a `lloyd:vaulted:` placeholder; an absolute or
  home-relative path; and — except under a `*PASSWORD*`/`*PASSWD*`/`*PASSPHRASE*`
  name — a single dictionary-style word or a lowercase hostname (hermes's
  `_PLAIN_WORD_OR_HOST_RE`, for the same reason: a name like `API_KEY_HEADER`
  holds configuration, not a credential).
- **The placeholder names the credential**: `[redacted credential NAME]`. The
  name is already public (it is in the tool schema's placeholder env, the census
  and the egress row); the value is not.

Cheap: the table of exact forms is built once and rebuilt only when its inputs
move — the `stat` of `.env`, the registry and the token file, and a hash of this
process's secret-shaped environment entries. Reading those inputs costs ~1 ms
(the environment walk dominates), so they are re-read at most once per
`INPUTS_TTL_S`: a credential added or rotated is scrubbed within that bound. A
call with no hit costs one `in` test per registered form (C substring search); a
text result over `THREAD_CHARS` is scrubbed in a worker thread so the event loop
never waits on it.

Never logs, journals or persists a value: a hit logs the credential NAME, the
tool and a count, and writes one `harness.secret_scrubbed` event with the same
three fields to the session's event log. Fails open — any failure of its own
returns the result it was given and costs one warning naming the exception type,
never a dispatch. `harness.secret_scrub.enabled` (default true) is the kill
switch, read at call time.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger("lloyd-mcp.secret-scrub")

CONFIG_SECTION = "secret_scrub"
EVENT = "harness.secret_scrubbed"

#: Below this a value is a common substring (a digit run, a short word) and every
#: occurrence of it in later output would be masked. hermes uses 8 for the same
#: reason; a short secret echoed bare is left to `outbound_content`'s shapes.
MIN_VALUE_CHARS = 8

#: A text result longer than this is scrubbed in a worker thread.
THREAD_CHARS = 1_000_000

#: How long a read of the table's inputs is trusted before they are re-read.
INPUTS_TTL_S = 2.0

#: The aggregator's own credential, by the env name `aggregator_auth` reads.
AGGREGATOR_TOKEN_NAME = "LLOYD_MCP_TOKEN"

# Adapted from hermes-agent agent/redact_secret_sources.py `_PLAIN_WORD_OR_HOST_RE` (MIT).
_PLAIN_WORD_OR_HOST_RE = re.compile(r"[A-Za-z][a-z]*|[a-z0-9-]+(?:\.[a-z0-9-]+)+")
_PASSWORD_NAME_RE = re.compile(r"PASSWORD|PASSWD|PASSPHRASE|_PWD$", re.IGNORECASE)


def placeholder(name: str) -> str:
    """What a scrubbed value reads as in the result."""
    return f"[redacted credential {name}]"


def worth_registering(name: str, value: str) -> bool:
    """Whether `value` (stored under `name`) is scrubbed wherever it appears."""
    stripped = str(value or "").strip()
    if len(stripped) < MIN_VALUE_CHARS:
        return False
    try:
        from app.harness.credential_store import is_placeholder
        if is_placeholder(stripped):
            return False
    except Exception:  # noqa: BLE001 — the prefix check is an optimisation
        if stripped.startswith("lloyd:vaulted:"):
            return False
    if stripped.startswith(("/", "~/")):
        return False
    if _PASSWORD_NAME_RE.search(str(name or "")):
        return True
    return not _PLAIN_WORD_OR_HOST_RE.fullmatch(stripped)


def exact_forms(value: str) -> list[str]:
    """Every spelling of one value a tool result can carry it in."""
    forms = {value, value.strip(),
             json.dumps(value)[1:-1],
             json.dumps(value, ensure_ascii=False)[1:-1]}
    return [f for f in forms if len(f) >= MIN_VALUE_CHARS]


# ── the table ────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class _Table:
    key: tuple
    #: (exact form, placeholder) pairs, longest form first.
    forms: tuple[tuple[str, str], ...]
    names: int


_lock = threading.Lock()
_table: _Table | None = None
_checked_at = 0.0


def _stat_key(path: "Path | None") -> tuple:
    if path is None:
        return ()
    try:
        st = path.stat()
    except OSError:
        return (str(path), None)
    return (str(path), st.st_mtime_ns, st.st_size, st.st_ino)


def _inputs_key() -> tuple:
    """What the table was built from. Changes when any credential source does."""
    from app.harness import credential_store as CS
    try:
        from agent_mcp.aggregator_auth import token_path
        tok = token_path()
    except Exception:  # noqa: BLE001
        tok = None
    env = hash(frozenset((k, v) for k, v in os.environ.items()
                         if CS.secret_shaped(k)))
    return (_stat_key(CS.env_file_path()), _stat_key(CS.store_path()),
            _stat_key(tok), env, str(Path.home()))


def _collect() -> dict[str, str]:
    """`{name: value}` for every stored credential this process can resolve."""
    from app.harness import credential_store as CS
    out: dict[str, str] = {}
    for name in sorted(CS.vaulted_names()):
        try:
            value = CS.real_value(name)
        except Exception:  # noqa: BLE001 — one unreadable name is not a failed scrub
            value = None
        if value:
            out[name] = value
    if AGGREGATOR_TOKEN_NAME not in out:
        try:
            from agent_mcp.aggregator_auth import read_token
            token = read_token(publish=False)
        except Exception:  # noqa: BLE001
            token = None
        if token:
            out[AGGREGATOR_TOKEN_NAME] = token
    return out


def _build(key: tuple) -> _Table:
    values = _collect()
    pairs: dict[str, str] = {}
    registered = 0
    for name, value in values.items():
        if not worth_registering(name, value):
            continue
        registered += 1
        for form in exact_forms(value):
            # Two names holding one value: the first (sorted) name wins, so the
            # placeholder is stable across rebuilds.
            pairs.setdefault(form, placeholder(name))
    forms = tuple(sorted(pairs.items(), key=lambda kv: len(kv[0]), reverse=True))
    return _Table(key=key, forms=forms, names=registered)


def table() -> _Table:
    """The current table, rebuilt only when its inputs moved (checked at most
    once per `INPUTS_TTL_S`)."""
    global _table, _checked_at
    cur = _table
    now = time.monotonic()
    if cur is not None and now - _checked_at < INPUTS_TTL_S:
        return cur
    key = _inputs_key()
    if cur is not None and cur.key == key:
        _checked_at = now
        return cur
    with _lock:
        if _table is None or _table.key != key:
            _table = _build(key)
        _checked_at = now
        return _table


def reset_for_tests() -> None:
    global _table, _checked_at
    with _lock:
        _table = None
        _checked_at = 0.0


def enabled() -> bool:
    """`harness.secret_scrub.enabled`, default true; read at call time."""
    try:
        from app.config import CONFIG
        raw = ((CONFIG.get("harness") or {}).get(CONFIG_SECTION) or {}).get("enabled", True)
    except Exception:  # noqa: BLE001 — a config that cannot be read keeps the scrub on
        return True
    if isinstance(raw, str):
        return raw.strip().lower() not in ("0", "false", "no", "off")
    return bool(raw)


# ── the scrub ────────────────────────────────────────────────────────────────

def scrub_text(text: str, forms: "tuple[tuple[str, str], ...] | None" = None
               ) -> tuple[str, dict[str, int]]:
    """`(scrubbed text, {placeholder: occurrences})`."""
    if not isinstance(text, str) or not text:
        return text, {}
    if forms is None:
        forms = table().forms
    hits: dict[str, int] = {}
    for form, ph in forms:
        if form in text:
            n = text.count(form)
            text = text.replace(form, ph)
            hits[ph] = hits.get(ph, 0) + n
    return text, hits


def _scrub_obj(obj: Any, forms, hits: dict[str, int]) -> Any:
    """Scrub every string leaf of a JSON-shaped value (`structuredContent`)."""
    if isinstance(obj, str):
        out, h = scrub_text(obj, forms)
        for k, v in h.items():
            hits[k] = hits.get(k, 0) + v
        return out
    if isinstance(obj, dict):
        return {k: _scrub_obj(v, forms, hits) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_scrub_obj(v, forms, hits) for v in obj]
    return obj


def _scrub_block(block: Any, forms, hits: dict[str, int]) -> Any:
    text = getattr(block, "text", None)
    if getattr(block, "type", "") == "text" and isinstance(text, str):
        out, h = scrub_text(text, forms)
        if not h:
            return block
        for k, v in h.items():
            hits[k] = hits.get(k, 0) + v
        return block.model_copy(update={"text": out})
    resource = getattr(block, "resource", None)
    rtext = getattr(resource, "text", None)
    if getattr(block, "type", "") == "resource" and isinstance(rtext, str):
        out, h = scrub_text(rtext, forms)
        if not h:
            return block
        for k, v in h.items():
            hits[k] = hits.get(k, 0) + v
        return block.model_copy(update={"resource": resource.model_copy(update={"text": out})})
    return block


def scrub_result(result: Any) -> tuple[Any, dict[str, int]]:
    """`(result with every stored value replaced, {placeholder: count})`.

    Accepts both shapes a module may return: a `CallToolResult` or a list of
    content blocks. The input is never mutated; an untouched result is returned
    as the same object.
    """
    forms = table().forms
    if not forms:
        return result, {}
    hits: dict[str, int] = {}
    from mcp.types import CallToolResult
    if isinstance(result, CallToolResult):
        blocks = list(result.content or [])
        new = [_scrub_block(b, forms, hits) for b in blocks]
        # The field's spelling moved between mcp releases (`structuredContent`
        # → `structured_content`); whichever this model declares is the one.
        field = next((f for f in ("structured_content", "structuredContent")
                      if f in type(result).model_fields), None)
        update: dict[str, Any] = {"content": new}
        if field is not None:
            structured = getattr(result, field, None)
            if structured is not None:
                update[field] = _scrub_obj(structured, forms, hits)
        if not hits:
            return result, {}
        return result.model_copy(update=update), hits
    if isinstance(result, (list, tuple)):
        new = [_scrub_block(b, forms, hits) for b in result]
        return (new if hits else result), hits
    return result, {}


def _text_size(result: Any) -> int:
    content = getattr(result, "content", result)
    total = 0
    try:
        for b in content or []:
            t = getattr(b, "text", None)
            if isinstance(t, str):
                total += len(t)
    except TypeError:
        return 0
    return total


def _log_hits(session_id: str, tool: str, hits: dict[str, int]) -> None:
    """Names and counts only — never a value, never a digest of one."""
    names = sorted(ph[len("[redacted credential "):-1] for ph in hits)
    count = sum(hits.values())
    logger.info("secret_scrub: replaced %d occurrence(s) of %s in a %s result for %s",
                count, ",".join(names), tool, session_id or "<no session>")
    if not session_id:
        return
    try:
        from app import event_log
        event_log.log_event(session_id, EVENT,
                            {"tool": tool, "names": names, "count": count})
    except Exception as exc:  # noqa: BLE001
        logger.debug("secret_scrub: event log failed: %s", type(exc).__name__)


async def scrub_result_async(name: str, result: Any, *, session_id: str = "") -> Any:
    """`call_tool`'s entry point. Never raises; returns `result` on any failure."""
    try:
        if not enabled():
            return result
        if _text_size(result) > THREAD_CHARS:
            scrubbed, hits = await asyncio.to_thread(scrub_result, result)
        else:
            scrubbed, hits = scrub_result(result)
        if hits:
            try:
                await asyncio.to_thread(_log_hits, session_id, name, hits)
            except Exception:  # noqa: BLE001
                pass
        return scrubbed
    except Exception as exc:  # noqa: BLE001 — a scrub is never worth a dispatch
        logger.warning("secret_scrub: skipped a %s result (%s); the result is "
                       "returned unscrubbed", name, type(exc).__name__)
        return result
