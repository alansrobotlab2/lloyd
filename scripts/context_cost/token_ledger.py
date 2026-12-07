#!/usr/bin/env python3
"""Price the request manifest in tokens: append one row per measured window.

`app/component_manifest.py` (#581) has written one NDJSON line per outgoing model
request since 2026-09-19, and the store is busy — 6,065 lines on 2026-12-06 across
ten `source` values, each line carrying per-component `{name, bytes, sha256}`, a
`tools` block with a digest and byte count per advertised definition, a `prefetch`
leg and an indexed `messages[]`. What the store has never produced is a
**token-denominated** figure. Its three readers (`scripts/meta_review/prompt_diff.py`,
`scripts/maintenance/components_unrecorded_tally.py`, `eval/step_replay_fidelity.py`)
all diff or tally bytes, and `git grep -in
'tool_schema_share|schema_share|tool_definition_token|resend_amplification|crossover_index' -- '*.py' '*.md'`
returned zero on tree `a018562d8`. #4924 closes exactly that gap and nothing else:
this script reads the store, appends one JSON row to
`~/lloyd-data/_pipeline/context-cost/token-ledger.jsonl`, and **changes no dispatch
behaviour, no threshold, no tool set, and no config key**.

Why the number belongs in a file rather than a terminal is #460's argument, copied
from `scripts/iv_metrics_record.py`: a measurement that only exists in a terminal
has no after, so every before/after question has to be re-run by hand.

## What is exact, what is calibrated, what is estimated

The manifest stores **digests and byte counts, never text** — no component's, no
message's. That single fact bounds what can be honest here, and pretending
otherwise is the failure mode this script's field naming exists to prevent. Three
routes, each named on every figure in the row:

* `served_tokenizer` — the three `/tokenize` calls of the probe below, and the only
  numbers in the row the served tokenizer counted itself. `POST {base_url}/tokenize`
  with `messages` + `add_generation_prompt`, the same call
  `eval/run_context_rot_eval.py:771 count_tokens` makes.
* `served_tokenizer_calibration` — the message leg and the advertised-tool-schema
  leg of every sampled request. Neither can be asked of the endpoint directly,
  because the store kept no text for either. `/tokenize` DOES account for a `tools`
  key (measured 2026-12-06 at `http://127.0.0.1:8096`, model `primary`: one fixture
  message counted 59 without and 407 with one definition, delta **348**), so this
  script measures the served tokens-per-byte rate three ways on a fixed fixture and
  multiplies it by the line's own `messages[].bytes` and `tools.bytes`.
  `tools.bytes` is `_size(canonical_json(tools))`
  (`app/component_manifest.py:1066`), and this script serialises its probe arrays
  with the same `canonical_json`, so the two byte counts are the same unit.
* `byte_share_allocation` — each component class's token share, allocating the
  message-leg total across classes by byte share. Proportional, and named as such.

So a share in this artifact is **ratio of two quantities priced the same way**,
which is what makes it usable: the calibration error is common to numerator and
denominator. It is not a served token count of that request, and `token_route`
says so on every row.

`app/prompt_builder.py:50 prompt_token_estimate` (chars/4) appears ONLY in fields
named `est_tokens_chars_over_4`. It is a cross-check and is never a `token_share`.

## Double counting is a finding, not a bug to hide

`messages[0]` is the RENDERED system prompt (44,383 B on the first line of
2026-12-06), and the named components plus `prefetch` are what it is built FROM
(`SOUL.md` 7,130 + `memories` 19,007 + `skills_index` + `harness_hints` + a
26,514-byte `prefetch` leg). So `components + prefetch + tools`, which is the
fixed-prefix definition #4924's crossover clause asks for, overlaps the message
leg by construction. The `residual` leg is where that surfaces: per turn the
script compares the tokenised total against the session JSON's own persisted
per-iteration `input_tokens` and publishes the gap. A negative residual means a
component is double counted; a residual above ~10% means byte and token units
cannot be reconciled at component granularity. Either is the deliverable. Nothing
here tunes to close it, and the row carries `residual.negative_turns` and
`residual.over_10pct_turns` so a reader sees which it is.

## The window, and why a short one exits non-zero

A row is only written for a window of at least `--min-turns` (default 30)
qualifying requests spanning at least `--min-sources` (default 2) distinct
`source` values. A qualifying request has `components`, `tools` and `messages` and
joins, on `(session_id, iteration)`, to a session JSON `stats` dict carrying
`input_tokens` — the join is what makes the cache-adjusted share computable from
the row's own persisted `cache_read` rather than from an engine gauge. Fewer than
that and the script prints why and exits **2** without appending a row: an
artifact that says the instrument "now exists" while reporting nothing is the
failure the acceptance clause names.

`--limit` bounds the engine work (default 48 requests, newest first), because two
`/tokenize` calls per request against a 40k-token prompt is not free. The store is
streamed line by line and never `read_text()` — it held 114 MB across the retained
day files on 2026-12-06 — and `app.component_manifest.read_manifest()` is not
touched, so `eval/step_replay_fidelity.py:179` and
`scripts/maintenance/components_unrecorded_tally.py:71` keep their reader.

Tokens are never converted to dollars: `app/cost_outlier.py:10` records `cost_usd`
as 0.0 on every one of the ~9,700 usage rows, so tokens are the only magnitude this
box carries. And the 20–34× figure in `workers/sources/automod_regression.py:242-243`
is that file's own comment about the **qmd daemon's** query-embedding cache; it is
not a vLLM prefill price and does not appear in this file's output.

## The engine's own reuse rate, beside the share (#4972)

`prefix_cache_hit_rate` is the ONE engine number in a row, read once per run from
`{base_url}/metrics` at the run instant: `vllm:prefix_cache_hits_total /
vllm:prefix_cache_queries_total`, `round(..., 4)`. It is there because the
cache-adjusted share is a *decision* about prefix reuse and until now the row could
not say whether the engine actually reuses: `architecture/context-window.md`
claimed "nearly all of that prefix" with no measurement behind it.

Three things the field is not, and the row says each:

* **Not windowed.** `prefix_cache_counters.scope` is `since_boot` — one GET with no
  earlier sample to difference against, which is what
  `app/vllm_metrics.py:478-486` needs for its `..._hit_rate_recent`. The counters
  carry `boot` (`process_start_time_seconds`, ISO) so "since when" is in the row.
  A windowed rate on one boot read 0.4857 against a since-boot 0.9187, so an
  unscoped figure reads as a regression when it is a window.
* **Not a token-level rate unless parity holds.** `prefix_cache_parity_ratio` is
  `|queries - prompt_tokens| / queries` and `prefix_cache_parity_ok` is that under
  `PREFIX_CACHE_PARITY_TOLERANCE` (0.01). Current boots are exact (22,527,791 vs
  22,527,791 read 2026-12-07), but a boot with a second KV cache group sums queries
  per group — one 60k prompt logged 673,179 queries, an 11.2× amplification
  (`app/vllm_metrics.py:89-99`) — and then hits/queries is not a share of anything.
* **Not a share of the work.** It reaches the row as its own field only.
  `cache_adjustment` keeps deriving from the session's own persisted
  `stats.cache_read / stats.input_tokens`, so asking the engine this question gives
  the same answer twice (#4924's guard, which the amended
  `test_the_cache_adjustment_is_the_sessions_own_persisted_ratio_not_an_engine_gauge`
  now holds by construction instead of by an import ban).

An unreachable or answerless engine yields `prefix_cache_hit_rate: null` plus
`prefix_cache_hit_rate_error` naming the failure — never a remembered figure, and
never a zero: an absence read as a zero would say the prefix is not reused, which is
the opposite of the decision the share feeds.

## Usage

    cd ~/lloyd && .venvs/lloyd/bin/python scripts/context_cost/token_ledger.py --days 1
    cd ~/lloyd && .venvs/lloyd/bin/python scripts/context_cost/token_ledger.py --dry-run

Exit: 0 wrote a row · 2 window too small or no engine answer (nothing written) ·
1 unexpected error.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from app.component_manifest import canonical_json, store_root  # noqa: E402
from app.paths import PIPELINE_DIR, SESSIONS_DIR  # noqa: E402
from app.prompt_builder import prompt_token_estimate  # noqa: E402
# The engine's prefix-cache counters (#4972) are read through the SAME grammar the
# dashboard and `app/engine_pressure.py` use, and through the STATELESS half of it:
# `gauges_from_text` (`app/vllm_metrics.py:627`) parses with these three and touches
# no module state, and its own docstring says why a second caller must not use
# `_snapshot_from_text` — every call to that replaces the per-engine baseline the
# dashboard's rates are measured against, halving its rate window. This file imports
# the readers, not the snapshotter, and the sum of three series is the only thing
# the engine contributes to a row (see `prefix_cache_fields`).
from app.vllm_metrics import (  # noqa: E402
    _sum_all,
    _translate_llamacpp,
    parse_prometheus,
)

#: Where the series lives. A plain JSONL append, following
#: `scripts/iv_metrics_record.py:121`, which opens no database for exactly this reason.
DEFAULT_LEDGER = PIPELINE_DIR / "context-cost" / "token-ledger.jsonl"

#: A window shorter than this reports nothing. 30 is #4924's acceptance floor.
MIN_TURNS = 30

#: Two, because the point of the figure is that it is not one writer's artefact.
#: Today's store supplies ten (`autocode` 1843, `review` 1036, `chat` 962,
#: `autonomy` 890, `owedcheck` 521, `autotriage` 503, `bench` 147, `deepresearch` 93,
#: `youtubediges` 41, `boardsteward` 29, counted 2026-12-06 over 6,065 lines).
MIN_SOURCES = 2

#: The store spells a tool-result message `role: "tool"` (173,865 of them on
#: 2026-12-06); it never writes the literal string `tool_result`. Named here so the
#: prose in the row can say which role it actually filtered on.
TOOL_RESULT_ROLE = "tool"

#: The fixture #4924's probe clause asks for, kept byte-stable so two runs of the
#: probe are comparable and a delta can be cited across rows.
FIXTURE_MESSAGES = [{"role": "user", "content": "Repeat the word harness three times."}]

#: One minimal definition: its cost minus the no-tools baseline is the chat
#: template's tool scaffolding plus one trivial schema, which is the offset the
#: per-byte rate below is measured over.
_MINIMAL_TOOL = {"type": "function", "function": {
    "name": "noop", "description": "x", "parameters": {"type": "object", "properties": {}}}}

#: A definition whose `description` is padded to a known length, so the second
#: probe point differs from the first by a MEASURED number of schema bytes and the
#: differential between them is a tokens-per-byte rate with the scaffolding
#: subtracted out. 4,096 characters is well past any tokenizer's merge noise and
#: well under a request that would be slow to tokenise.
_PAD_CHARS = 4096

#: Residuals at or above this fraction are the "units cannot be reconciled" case
#: the item names as publishable. 0.10 is the item's own "~10%".
RESIDUAL_PUBLISH_FRACTION = 0.10

#: How far `prefix_cache_queries_total` may sit from `prompt_tokens_total` before
#: `hits/queries` stops being a share of prompt tokens. #4972's acceptance names
#: 0.01, and both ends of it are measured: a healthy boot is 2.5e-6 away
#: (queries 22,527,791 against prompt tokens 22,527,791 on 2026-12-07; 373 tokens
#: apart at 148,645,180 on 2026-09-22, `app/vllm_metrics.py:68-72`), while the boot
#: with a second KV cache group that is documented as failing it logged one 60k
#: prompt's queries at 673,179 against 60,005 prompt tokens (`:89-99`, a 11.2×
#: amplification), which is a parity ratio of 0.911 — two orders of magnitude past
#: the tolerance, so one threshold separates the reads that were measured. Nothing
#: in the tree carried a number here before, which is why the check was prose.
PREFIX_CACHE_PARITY_TOLERANCE = 0.01

#: The only honest label for a ratio built from ONE GET: both series are monotonic
#: since the engine process started, and this script keeps no earlier sample to
#: difference them with. `app/vllm_metrics.py:478-486` computes the windowed rate
#: from its saved previous scrape; a one-shot script cannot claim that figure.
PREFIX_CACHE_SCOPE = "since_boot"

#: The `/metrics` GET's bound. Same order as `app/vllm_metrics.SCRAPE_TIMEOUT_S`
#: (2.5 s): the endpoint renders from memory, so a slow answer means a wedged
#: engine, and a recorder that waits on it is a recorder that never reports.
METRICS_TIMEOUT_S = 2.5

#: `token_share` methods, one string each, so the row can be filtered on route.
ROUTE_SERVED = "served_tokenizer"
ROUTE_CALIBRATED = "served_tokenizer_calibration"
ROUTE_ALLOCATED = "byte_share_allocation"

_SCHEMA = "lloyd-context-cost-token-ledger/1"


# ── reading the store and the sessions ─────────────────────────────────────


def day_files(store: Path, days: int) -> list[Path]:
    """The dated day files to read, newest first, bounded by NAME not mtime.

    Same rule as `app/component_manifest.prune_store`: the date is in the name, so
    a restored or skewed mtime cannot make an old file look young. Only
    `YYYY-MM-DD.ndjson` is this store's file — `POLICY.md` and anything a human
    drops beside it are never opened here.
    """
    manifests = Path(store) / "manifests"
    if not manifests.is_dir():
        return []
    dated = sorted((p for p in manifests.glob("*.ndjson")
                    if _day_key(p.name) is not None),
                   key=lambda p: _day_key(p.name) or "", reverse=True)
    return dated[:max(1, days)]


def _day_key(name: str) -> Optional[str]:
    """`2026-12-06` from `2026-12-06.ndjson`, None for anything else."""
    stem = name[: -len(".ndjson")] if name.endswith(".ndjson") else ""
    parts = stem.split("-")
    if len(parts) == 3 and len(parts[0]) == 4 and all(q.isdigit() for q in parts):
        return stem
    return None


def iter_lines(paths: Iterable[Path]) -> "list[dict[str, Any]]":
    """Stream every line of the named files in newest-first order.

    Line by line, never `read_text()`: today's file alone is over the 1 MiB witness
    ceiling and the retained store was 114 MB on 2026-12-06. A line that is not
    valid JSON is skipped, which is what `read_manifest()` does too, so this reader
    and the two existing ones agree on what a line is.
    """
    out: list[dict[str, Any]] = []
    for path in paths:
        if not path.is_file():
            continue
        with open(path, encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    line = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(line, dict):
                    out.append(line)
    return out


def session_stats(session_root: Path, session_ids: Iterable[str]) -> dict:
    """`{session_id: {iteration: {input_tokens, cache_read}}}` from session JSON.

    The per-iteration truth is the session file's own persisted `stats`, and the
    join key is `(session_id, iteration)` — `request_id` identifies a request, but
    `stats` carries no `request_id`, only `iteration`. The list is under
    `messages`; an implementer reading `d["entries"]` gets an empty list and a
    false zero (measured 2026-12-06: 564 messages carry `stats.input_tokens` across
    the 12 newest session files, 12–254 per file). Not every `stats` dict has
    `input_tokens`, so this keys on the ones that do.

    A session file that is absent or unreadable yields nothing, which costs the
    join and therefore the window — never a guessed number.
    """
    wanted = {s for s in session_ids if s}
    out: dict[str, dict[Any, dict[str, int]]] = {}
    for sid in sorted(wanted):
        path = Path(session_root) / f"{sid}.json"
        if not path.is_file():
            continue
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        messages = doc.get("messages") if isinstance(doc, dict) else None
        if not isinstance(messages, list):
            continue
        per_iter: dict[Any, dict[str, int]] = {}
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            stats = msg.get("stats")
            if not isinstance(stats, dict) or "input_tokens" not in stats:
                continue
            it = stats.get("iteration")
            try:
                input_tokens = int(stats.get("input_tokens") or 0)
            except (TypeError, ValueError):
                continue
            if input_tokens <= 0:
                continue
            try:
                cache_read = int(stats.get("cache_read") or 0)
            except (TypeError, ValueError):
                cache_read = 0
            # `app/turn_usage.py:83` clamps `cache_read_sum = min(sum_cache,
            # sum_prompt)`; the per-iteration share inherits the same clamp so a
            # provider that over-reports a read cannot make the adjusted share
            # negative.
            cache_read = max(0, min(cache_read, input_tokens))
            row = {"input_tokens": input_tokens, "cache_read": cache_read}
            # Several messages carry the same iteration (assistant, then its tool
            # results). First write wins; they report the same request.
            per_iter.setdefault(it, row)
        if per_iter:
            out[sid] = per_iter
    return out


# ── the tokeniser seam ─────────────────────────────────────────────────────


def make_poster(timeout: float = 300.0) -> Callable[[str, dict], dict]:
    """A `post(url, payload) -> json dict` over one pooled HTTP client.

    Kept as an injected callable because the whole point of the tests is to cross
    this boundary: `tests/test_manifest_token_ledger.py` hands in a fake that
    records the payloads and asserts the `tools` key is really sent. The endpoint
    answers `{"count": N}`; nothing here re-implements a tokenizer.
    """
    import httpx

    client = httpx.Client(timeout=timeout)

    def post(url: str, payload: dict) -> dict:
        resp = client.post(url, json=payload)
        resp.raise_for_status()
        return resp.json()

    return post


# ── the engine's own prefix-cache counters (#4972) ──────────────────────────


def make_metrics_getter(timeout: float = METRICS_TIMEOUT_S) -> Callable[[str], str]:
    """A `get(base_url) -> /metrics body text` over one GET. The CLI's dialer.

    Built exactly like `make_poster` above — a client, a request, `raise_for_status`,
    so the two HTTP seams of this script are told apart by one shape rather than by
    two spellings, and `tests/test_manifest_token_ledger.py` can assert that no third
    one exists. Injected for the reason `make_poster` is: every test hands in a fake,
    so the socket is crossed only from `main`. ONE call per run, at the run instant —
    the pair is monotonic since engine boot, so reading it again per request would
    price nothing and put a round trip on a script whose engine work is already the
    slow part. Raises whatever `httpx` raises; the caller names it in the row.
    """
    import httpx

    client = httpx.Client(timeout=timeout)

    def get(base_url: str) -> str:
        resp = client.get(base_url.rstrip("/") + "/metrics")
        resp.raise_for_status()
        return resp.text

    return get


def _boot_instant(parsed: dict) -> Optional[str]:
    """When this engine's process started, from its OWN counter, or None.

    `process_start_time_seconds` is a Prometheus gauge in unix seconds that a live
    vLLM body carries (`1.79667194643e+09` read 2026-12-07). The row needs it because
    the scope of these counters IS that instant: a bare since-boot ratio does not say
    how much engine history it summarises, and the same pair read windowed on one boot
    was 0.4857 against a since-boot 0.9187. llama.cpp serves no such series, so the
    answer there is None and not a zero.
    """
    start = _sum_all(parsed, "process_start_time_seconds")
    if not start or start < 0:
        return None
    try:
        return datetime.fromtimestamp(start, timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return None


def prefix_cache_fields(read: "Callable[[str], str] | None", base_url: str,
                        *, read_at: Optional[str] = None) -> dict:
    """The row's prefix-cache block, out of ONE injected `/metrics` read.

    `read` is `make_metrics_getter()`'s product or a test's fake — `read(base_url)`
    returns the body — or None when no read was configured, which is a state the row
    has to carry rather than paper over. `read_at` defaults to now; it is the read's
    instant, not the window's, because these counters say nothing about the window.

    What the block can and cannot claim:

    * **Rate.** `vllm:prefix_cache_hits_total / vllm:prefix_cache_queries_total`,
      rounded to 4 dp, over the engine's lifetime since the boot named in
      `prefix_cache_counters.boot`. It is the ENGINE's rate over everything it has
      served, not this window's and not this caller's.
    * **Parity.** `hits/queries` is a share of prompt tokens only while queries
      track `prompt_tokens_total`, so the block carries that distance
      (`prefix_cache_parity_ratio`) and the verdict against
      `PREFIX_CACHE_PARITY_TOLERANCE` (`prefix_cache_parity_ok`). A KV-group
      multiplier makes queries an arbitrary multiple of prompt tokens and the rate
      meaningless, which is exactly the state parity_ok false reports: a llama.cpp
      body is one, because `llamacpp:prompt_tokens_total` EXCLUDES cached tokens and
      the translated denominator is their sum, so the two series can never be equal
      there (#1083).
    * **Nothing else.** `cache_adjustment` is assembled in `measure()` and this block
      is merged after it, so no figure here can reach the cache-adjusted share. The
      engine answers one question in this artifact; the discount it applied to each
      priced request stays the session's own persisted ratio.

    A missing denominator, an answerless body or a raising read yields a null rate
    and `prefix_cache_hit_rate_error` naming it — never zero (zero would tell the
    reader the prefix is NOT reused, the opposite of the decision the share feeds)
    and never a number remembered from an earlier row.
    """
    fields: dict[str, Any] = {
        "prefix_cache_hit_rate": None,
        "prefix_cache_hit_rate_error": None,
        "prefix_cache_counters": None,
        "prefix_cache_parity_ratio": None,
        "prefix_cache_parity_ok": False,
        "prefix_cache_parity_tolerance": PREFIX_CACHE_PARITY_TOLERANCE,
    }
    if read is None:
        fields["prefix_cache_hit_rate_error"] = (
            "no /metrics read was configured for this run, so the engine's "
            "prefix-cache rate was not measured")
        return fields

    when = read_at or _utc_now()
    try:
        body = read(base_url)
    except Exception as exc:  # noqa: BLE001 - any failure is the row's error string
        fields["prefix_cache_hit_rate_error"] = f"{type(exc).__name__}: {exc}"
        return fields

    parsed = parse_prometheus(body)
    if any(k.startswith("llamacpp:") for k in parsed):
        parsed = _translate_llamacpp(parsed)
    hits = _sum_all(parsed, "vllm:prefix_cache_hits_total")
    queries = _sum_all(parsed, "vllm:prefix_cache_queries_total")
    prompt_tokens = _sum_all(parsed, "vllm:prompt_tokens_total")
    fields["prefix_cache_counters"] = {
        "hits": None if hits is None else int(hits),
        "queries": None if queries is None else int(queries),
        "prompt_tokens": None if prompt_tokens is None else int(prompt_tokens),
        "read_at": when,
        "scope": PREFIX_CACHE_SCOPE,
        "boot": _boot_instant(parsed),
    }

    if hits is None or queries is None:
        absent = ", ".join(name for name, value in (
            ("vllm:prefix_cache_hits_total", hits),
            ("vllm:prefix_cache_queries_total", queries)) if value is None)
        fields["prefix_cache_hit_rate_error"] = (
            f"series absent from {base_url}/metrics: {absent}")
        return fields
    if queries <= 0:
        fields["prefix_cache_hit_rate_error"] = (
            f"vllm:prefix_cache_queries_total is {queries:g}; a rate over a "
            "zero denominator is not a measurement")
        return fields

    fields["prefix_cache_hit_rate"] = round(hits / queries, 4)
    if prompt_tokens is not None and queries > 0:
        gap = abs(queries - prompt_tokens) / queries
        fields["prefix_cache_parity_ratio"] = gap
        fields["prefix_cache_parity_ok"] = gap <= PREFIX_CACHE_PARITY_TOLERANCE
    return fields


def tokenize_count(post: Callable[[str, dict], dict], base_url: str, model: str,
                   messages: list[dict], tools: "list[dict] | None" = None,
                   *, no_think: bool = True) -> int:
    """One `/tokenize` call, with a `tools` array when one is given.

    `no_think` carries the same `NO_THINK` body `eval/run_context_rot_eval.py:771`
    posts; that call site has never sent a `tools` key, which is why the answer had
    to be measured rather than assumed.
    """
    payload: dict[str, Any] = {"model": model, "messages": messages,
                               "add_generation_prompt": True}
    if no_think:
        payload["chat_template_kwargs"] = {"thinking": False}
    if tools is not None:
        payload["tools"] = tools
    body = post(f"{base_url.rstrip('/')}/tokenize", payload)
    return int(body["count"])


def probe_tools_pricing(post: Callable[[str, dict], dict], base_url: str,
                        model: str) -> dict:
    """Tokenise one fixture three times and turn the deltas into a per-byte rate.

    Three points, because the two-point version cannot separate the chat template's
    tool scaffolding from the schema's own cost:

      * `without_tools_tokens` — the fixture alone;
      * `minimal_tools_*` — the fixture plus one trivial definition. Its delta
        includes the scaffolding the template inserts around ANY tools array;
      * `padded_tools_*` — the fixture plus that same definition with its
        `description` padded by `_PAD_CHARS` characters.

    The rate is `(padded − minimal) / (padded_bytes − minimal_bytes)`, both byte
    counts `len(canonical_json(array.encode())` — the writer's own unit
    (`app/component_manifest.py:1066`). Scaffolding is then reported separately as
    `scaffolding_tokens`, not folded silently into the schema's price.

    The `with − without` delta the item's clause names is `padded_tools_delta`, and
    all three readings go into the row so the arithmetic is re-derivable.
    """
    arrays = {
        "minimal": [_clone_minimal()],
        "padded": [_clone_minimal(padded=True)],
    }
    without = tokenize_count(post, base_url, model, FIXTURE_MESSAGES)
    out: dict[str, Any] = {"fixture_messages": FIXTURE_MESSAGES,
                           "without_tools_tokens": without}
    for name, array in arrays.items():
        with_tools = tokenize_count(post, base_url, model, FIXTURE_MESSAGES, array)
        out[f"{name}_tools_tokens"] = with_tools
        out[f"{name}_tools_delta"] = with_tools - without
        out[f"{name}_tools_array_bytes"] = len(
            canonical_json(array).encode("utf-8"))
        out[f"{name}_tools_array"] = array
    span_bytes = (out["padded_tools_array_bytes"]
                  - out["minimal_tools_array_bytes"])
    span_tokens = out["padded_tools_delta"] - out["minimal_tools_delta"]
    out["schema_tokens_per_byte"] = (span_tokens / span_bytes) if span_bytes > 0 else 0.0
    # The scaffolding is what a tools array costs before any schema does: the
    # minimal delta minus that one trivial definition's own calibrated cost.
    out["scaffolding_tokens"] = out["minimal_tools_delta"] - int(
        out["schema_tokens_per_byte"] * out["minimal_tools_array_bytes"])
    out["fixture_with_minus_without_delta"] = out["padded_tools_delta"]
    out["probe_calls"] = 3
    return out


def _clone_minimal(*, padded: bool = False) -> dict:
    """The probe's definition, optionally with a `_PAD_CHARS`-character description."""
    tool = json.loads(json.dumps(_MINIMAL_TOOL))
    if padded:
        tool["function"]["description"] = "describe" * (_PAD_CHARS // 8)
    return tool


# ── the four measured figures ──────────────────────────────────────────────


def prefix_bytes(line: dict) -> dict:
    """The fixed prefix, its legs, and the overlap that the residual exists to show.

    `crossover_index` is defined on the item's prefix — `components + tools +
    prefetch` — so that is what `total` carries. But `messages[0]` is the RENDERED
    system prompt those components build, so `rendered_system_bytes` is reported
    beside it and `overlap_bytes` names how much the two definitions share. A
    reader must be able to see the double count, not have it removed quietly.
    """
    comp = sum(int(c.get("bytes") or 0) for c in line.get("components") or []
               if isinstance(c, dict))
    tools = int((line.get("tools") or {}).get("bytes") or 0)
    # `prefetch` is `{}` or absent on lines whose send site prefetched nothing —
    # the first line of 2026-12-06 carries `null`, another carries
    # `{"bytes": 26514, …}` — so every leg has to tolerate a missing key.
    prefetch = int((line.get("prefetch") or {}).get("bytes") or 0)
    messages = sum(int(m.get("bytes") or 0) for m in line.get("messages") or []
                   if isinstance(m, dict))
    rendered = 0
    for msg in line.get("messages") or []:
        if isinstance(msg, dict) and msg.get("role") == "system":
            rendered += int(msg.get("bytes") or 0)
    return {"components_bytes": comp, "tools_bytes": tools,
            "prefetch_bytes": prefetch, "messages_bytes": messages,
            "rendered_system_bytes": rendered,
            "total": comp + tools + prefetch,
            "overlap_bytes": min(comp + prefetch, rendered)}


def p95(values: list[float]) -> Optional[float]:
    """The 95th percentile by nearest rank, None for an empty window.

    Explicit rather than `statistics.quantiles`, which needs 3+ points and returns
    4 cut points — a figure quoted in an artifact should be one the reader can
    recompute by hand.
    """
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, -(-len(ordered) * 95 // 100))
    return float(ordered[min(rank, len(ordered)) - 1])


def resend_amplification(lines: list[dict]) -> dict:
    """How many request lines each tool-result digest was sent in, per session.

    Within one `session_id`, a `messages[]` digest that appears in N request lines
    was re-sent N times: the first send plus N−1 re-sends. A digest appearing once
    counts as **1**, not 0 — the multiplier is the count of sends, so an
    all-singleton window yields a mean of exactly 1.0 and that is a real result,
    not an absence. Filtered to `role == "tool"` (the store's spelling of a
    tool-result message); the system prompt's digest would trivially appear in
    every line of a session and is not the question.
    """
    per_session: dict[str, Counter] = defaultdict(Counter)
    for line in lines:
        sid = str(line.get("session_id") or "")
        if not sid:
            continue
        for msg in line.get("messages") or []:
            if not isinstance(msg, dict) or msg.get("role") != TOOL_RESULT_ROLE:
                continue
            sha = str(msg.get("sha256") or "")
            if sha:
                per_session[sid][sha] += 1
    factors = [n for counts in per_session.values() for n in counts.values()]
    return {"mean": (sum(factors) / len(factors)) if factors else None,
            "p95": p95(factors),
            # Sends counted, which is more than the number of distinct results when
            # one result was re-sent — 4 tool_result messages holding 2 distinct
            # digests is the fixture case.
            "tool_result_messages": len(factors) and sum(factors),
            "distinct_tool_results": len(set(
                (s, sha) for s, counts in per_session.items() for sha in counts)),
            "sessions": len(per_session),
            "singleton_counts_as": 1,
            # Whole-window, not the priced sample: amplification asks how often a
            # result was re-sent across a session's ENTIRE run, which a 48-request
            # sample cut mid-session would under-report.
            "scope": "every request line in the window, grouped by session_id"}


def crossover_indices(lines: list[dict]) -> dict:
    """Per session, the iteration at which the growing message leg overtakes the prefix.

    The message leg is the request's own cumulative history bytes — it only grows
    within a session — and the prefix is that session's fixed `components + tools +
    prefetch`. Index is the first `iteration` where the message leg is strictly
    larger, i.e. the call from which the conversation, not the standing prompt, is
    the larger half of the request. A session that never crosses reports None and
    is excluded from the mean, and `never_crossed_sessions` says how many.
    """
    by_session: dict[str, list[tuple[int, int, int]]] = defaultdict(list)
    for line in lines:
        sid = str(line.get("session_id") or "")
        if not sid:
            continue
        sizes = prefix_bytes(line)
        try:
            iteration = int(line.get("iteration") or 0)
        except (TypeError, ValueError):
            iteration = 0
        by_session[sid].append((iteration, sizes["messages_bytes"], sizes["total"]))
    indices: list[float] = []
    never = 0
    for sid, rows in by_session.items():
        rows.sort(key=lambda r: r[0])
        crossed = next((float(it) for it, msgs, pre in rows if msgs > pre), None)
        if crossed is None:
            never += 1
        else:
            indices.append(crossed)
    return {"mean": (sum(indices) / len(indices)) if indices else None,
            "median": (statistics.median(indices) if indices else None),
            "p95": p95(indices),
            "sessions": len(indices), "never_crossed_sessions": never,
            "scope": "every request line in the window, grouped by session_id",
            "prefix_definition": "components + tools + prefetch, per item #4924; "
                                 "see prefix_overlap_bytes for what that shares "
                                 "with the rendered system message"}


def tool_schema_tokens(line: dict, rate: float, scaffolding: int) -> int:
    """What the advertised schema costs this request, from the line's own bytes."""
    tools_bytes = int((line.get("tools") or {}).get("bytes") or 0)
    if tools_bytes <= 0:
        return 0
    return int(round(scaffolding + rate * tools_bytes))


def measure(lines: list[dict], stats: dict, post: Callable[[str, dict], dict],
            *, limit: int, min_turns: int, min_sources: int) -> dict:
    """One ledger row for the window, or a row-shaped refusal with `error` set.

    Every `/tokenize` call here is a call to the injected `post`, so a test can
    count them and assert the payloads; nothing in this function writes.
    """
    candidates = [ln for ln in lines
                  if ln.get("components") and ln.get("tools") and ln.get("messages")
                  and (stats.get(str(ln.get("session_id") or "")) or {}).get(
                      ln.get("iteration")) is not None]
    sources = Counter(str(ln.get("source") or "") for ln in candidates)
    sample = candidates[:limit]
    insufficient = None
    if len(sample) < min_turns:
        insufficient = (f"only {len(sample)} qualifying request(s) in the window; "
                        f"need >= {min_turns}")
    elif len({str(ln.get('source') or '') for ln in sample}) < min_sources:
        insufficient = (f"only {len({str(ln.get('source') or '') for ln in sample})} "
                        f"source(s) in the sample; need >= {min_sources}")
    if insufficient:
        return {"schema": _SCHEMA, "error": insufficient,
                "qualifying_requests": len(candidates),
                "sampled_requests": len(sample),
                "source_counts": dict(sources),
                "min_turns": min_turns, "min_sources": min_sources}

    base = str(sample[0].get("base_url") or "")
    model = str(sample[0].get("model") or "")
    probe = probe_tools_pricing(post, base, model)
    rate, scaffold = probe["schema_tokens_per_byte"], probe["scaffolding_tokens"]

    shares: list[float] = []
    adjusted: list[float] = []
    residuals: list[float] = []
    uncached: list[float] = []
    class_bytes: Counter = Counter()
    class_requests: Counter = Counter()
    class_tools_bytes = 0
    class_prefetch_bytes = 0
    prompt_bytes_total = 0
    schema_tokens_total = 0
    message_tokens_total = 0
    tokenize_calls = probe["probe_calls"]
    overlap_total = 0

    for line in sample:
        sizes = prefix_bytes(line)
        # The manifest carries no message TEXT, so the message leg cannot be
        # tokenised from the line itself. This is the honest consequence: the leg
        # is priced at the calibrated rate over the line's own message bytes, and
        # the row says `route` for every figure so no reader takes it for a
        # served count of that request.
        messages_tokens = int(round(rate * sizes["messages_bytes"]))
        schema_tokens = tool_schema_tokens(line, rate, scaffold)
        total_tokens = messages_tokens + schema_tokens
        denom = float(total_tokens) or 1.0
        share = schema_tokens / denom
        shares.append(share)
        schema_tokens_total += schema_tokens
        message_tokens_total += messages_tokens
        prompt_bytes_total += sizes["messages_bytes"] + sizes["tools_bytes"]
        overlap_total += sizes["overlap_bytes"]
        class_tools_bytes += sizes["tools_bytes"]
        class_prefetch_bytes += sizes["prefetch_bytes"]

        row_stats = (stats.get(str(line.get("session_id") or "")) or {})[
            line.get("iteration")]
        input_tokens = row_stats["input_tokens"]
        cache_read = row_stats["cache_read"]
        gap = (input_tokens - float(cache_read)) / float(input_tokens)
        uncached.append(gap)
        adjusted.append(share * gap)
        residuals.append((total_tokens - input_tokens) / float(input_tokens))

        for comp in line.get("components") or []:
            if isinstance(comp, dict):
                name = str(comp.get("name") or "")
                class_bytes[name] += int(comp.get("bytes") or 0)
                class_requests[name] += 1

    mean_uncached = (sum(uncached) / len(uncached)) if uncached else 0.0
    mean_share = (sum(shares) / len(shares)) if shares else None

    components = []
    for name in sorted(class_bytes, key=lambda k: -class_bytes[k]):
        byte_share = (class_bytes[name] / float(prompt_bytes_total)
                      if prompt_bytes_total else 0.0)
        components.append({
            "name": name,
            "bytes": class_bytes[name],
            "requests": class_requests[name],
            "byte_share": byte_share,
            "token_share": byte_share,
            "token_share_method": ROUTE_ALLOCATED,
            "cache_adjusted_token_share": byte_share * mean_uncached,
            # Cross-check only, and named for the function it came from
            # (`app/prompt_builder.py:50`, chars/4) so that no reader mistakes it
            # for a token figure this script measured. The only place the
            # estimator's arithmetic appears in this row.
            "est_tokens_chars_over_4": prompt_token_estimate(class_bytes[name]),
        })
    # The advertised schema and the prefetch leg are component classes too, and the
    # schema row is the one this artifact exists to price. Its `token_share` is the
    # calibrated figure and so does NOT equal its `byte_share` — the divergence is
    # the whole point of pricing it — whereas every text class above has
    # `token_share == byte_share` because a byte-share allocation carries no more
    # information than the bytes. Stated rather than hidden.
    for name, legs, tokens, method in (
            ("tools", class_tools_bytes, schema_tokens_total, ROUTE_CALIBRATED),
            ("prefetch", class_prefetch_bytes, None, ROUTE_ALLOCATED)):
        alloc_tokens = (tokens if tokens is not None else
                        int(round((legs / float(prompt_bytes_total or 1))
                                  * (message_tokens_total + schema_tokens_total))))
        # The schema row carries the mean of the per-request shares, so the headline
        # `tool_schema_share` and this row are the SAME number; the text classes
        # allocate over the window aggregate. Both routes are named per row.
        share = (mean_share if name == "tools" else
                 (alloc_tokens / float(message_tokens_total + schema_tokens_total)
                  if (message_tokens_total + schema_tokens_total) else 0.0))
        components.append({
            "name": name,
            "bytes": legs,
            "requests": len(sample),
            "byte_share": legs / float(prompt_bytes_total or 1),
            "token_share": share,
            "token_share_method": method,
            "cache_adjusted_token_share": share * mean_uncached,
            "est_tokens_chars_over_4": prompt_token_estimate(legs),
        })

    row: dict[str, Any] = {
        "schema": _SCHEMA,
        "measured_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "min_turns": min_turns, "min_sources": min_sources,
        "turns": len(sample),
        "qualifying_requests": len(candidates),
        "sources": sorted({str(ln.get("source") or "") for ln in sample}),
        "source_counts": dict(Counter(str(ln.get("source") or "") for ln in sample)),
        "sessions": len({str(ln.get("session_id") or "") for ln in sample}),
        "base_url": base, "model": model,

        # ── the four figures the acceptance names ─────────────────────────────
        "tool_schema_share": mean_share,
        "resend_amplification": resend_amplification(lines),
        "crossover_index": crossover_indices(lines),
        "residual": {
            "mean": (sum(residuals) / len(residuals)) if residuals else None,
            "p95": p95(residuals),
            "negative_turns": sum(1 for r in residuals if r < 0),
            "over_10pct_turns": sum(1 for r in residuals
                                    if abs(r) >= RESIDUAL_PUBLISH_FRACTION),
            "publish_fraction": RESIDUAL_PUBLISH_FRACTION,
            "reading": "component total minus the session's own persisted "
                       "per-iteration input_tokens, over that input_tokens. "
                       "Negative = a component is double counted; |r| >= 0.10 = "
                       "byte and token units are not reconcilable at component "
                       "granularity, which is the finding, not a defect to tune "
                       "away. Never forced closed.",
        },

        # ── how the tokens were obtained ─────────────────────────────────────
        "token_route": {
            "name": "vllm POST /tokenize with a tools key sent",
            "message_leg": ROUTE_CALIBRATED,
            "tool_schema_leg": ROUTE_CALIBRATED,
            "component_leg": ROUTE_ALLOCATED,
            "fixture_probe": probe,
            "note": "The manifest stores digests and byte counts and NEVER text, "
                    "so no per-request message or schema token count can be asked "
                    "of the served tokenizer from the store alone. The served "
                    "tokenizer prices a known tools array three times on one "
                    "fixture, and the store's byte counts are multiplied by that "
                    "measured tokens-per-byte rate. /tokenize does account for a "
                    "tools key: that was measured, not assumed.",
        },
        "components": components,
        "decision_variable": "cache_adjusted_token_share",
        "decision_variable_why": "byte_share overstates marginal work because the "
                                "prefix is mostly prefix-cached; token_share is a "
                                "unit this box can price; only the share "
                                "multiplied by the uncached fraction of that "
                                "request is what prefill actually re-did. The "
                                "adjustment is the row's own persisted "
                                "cache_read/input_tokens, never an engine gauge; "
                                "the engine's own since-boot reuse rate is the "
                                "separate prefix_cache_hit_rate field and reaches "
                                "no share in this row.",
        "cache_adjustment": {
            "mean_uncached_fraction": mean_uncached,
            "tool_schema_share_uncached": (
                (sum(adjusted) / len(adjusted)) if adjusted else None),
            "source": "session JSON stats.cache_read / stats.input_tokens, clamped "
                      "to cache_read <= input_tokens as app/turn_usage.py:83 does",
        },
        "totals": {
            "message_tokens": message_tokens_total,
            "tool_schema_tokens": schema_tokens_total,
            "tokenize_calls": tokenize_calls,
            "prompt_bytes_no_double_count": prompt_bytes_total,
            "prefix_overlap_bytes": overlap_total,
        },
        # The engine's own prefix-cache block goes here, merged by `record()` once
        # this row's base_url is known: `prefix_cache_fields` names the fields, their
        # scope and their error string. Not computed in this function, because an
        # engine read is not part of pricing a window and `measure()`'s whole
        # contract with its tests is that it asks the injected `post` and nothing
        # else. Nothing in `cache_adjustment` above reads it: the discount stays the
        # session's persisted ratio, and the engine answers only its own question.
        "money": None,
        "money_note": "never converted: app/cost_outlier.py:10 records cost_usd as "
                      "0.0 on every usage row, so tokens are the only magnitude "
                      "this box carries",
    }
    return row


# ── the recorder ───────────────────────────────────────────────────────────


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def record(*, store: "Path | str | None" = None, days: int = 1,
           out: "Path | str" = DEFAULT_LEDGER, session_root: "Path | str" = SESSIONS_DIR,
           limit: int = 48, min_turns: int = MIN_TURNS, min_sources: int = MIN_SOURCES,
           post: Optional[Callable[[str, dict], dict]] = None,
           metrics: Optional[Callable[[str], str]] = None,
           write: bool = True) -> "tuple[int, dict]":
    """Measure one window and append its row. Returns `(exit_code, row)`.

    Read-only over the store and the sessions: the only write is the append to
    `out`, whose parent is created on demand and which `--out` can point anywhere,
    so a test never touches the live series.

    Two seams, both injected, and neither is dialed from here. `post` is the
    `/tokenize` call the price is calibrated on. `metrics(base_url) -> body` is the
    engine's `/metrics` read (#4972), taken ONCE for the row after the window is
    priced and passed to `prefix_cache_fields`; `main` passes `make_metrics_getter()`,
    and a test passes a fixture or a raiser. Left as None it records a null rate with
    an error saying no read was configured — the default is the honest absence, not a
    silent GET to whatever base_url the store happens to name, which is what a
    default-on read would mean for every caller and every test.
    """
    paths = day_files(Path(store) if store else store_root(), days)
    lines = iter_lines(paths)
    stats = session_stats(Path(session_root), (ln.get("session_id") for ln in lines))
    poster = post or make_poster()
    row = measure(lines, stats, poster, limit=limit,
                  min_turns=min_turns, min_sources=min_sources)
    row.setdefault("window", {"store": str(store or store_root()),
                              "days": days,
                              "day_files": [p.name for p in paths],
                              "store_lines": len(lines),
                              "sessions_with_stats": len(stats)})
    if row.get("error"):
        return 2, row
    # After `measure`, because the engine to ask is the one this row's requests were
    # served by, and only the row knows that. Merged, not read: see the field's
    # docstring — this is the only place an engine number enters a row.
    row.update(prefix_cache_fields(metrics, str(row.get("base_url") or "")))
    row["artifact"] = str(out)
    if write:
        dest = Path(out).expanduser()
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
    return 0, row


def main(argv: "list[str] | None" = None, *, _dry: bool = False) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--store", default=None,
                    help="manifest store root; default app.component_manifest.store_root()")
    ap.add_argument("--days", type=int, default=1,
                    help="how many dated day files to read, newest first (default 1)")
    ap.add_argument("--limit", type=int, default=48,
                    help="max requests to price, newest first — bounds the "
                         "/tokenize work (default 48)")
    ap.add_argument("--min-turns", dest="min_turns", type=int, default=MIN_TURNS,
                    help=f"refuse the window below this many qualifying requests "
                         f"(default {MIN_TURNS})")
    ap.add_argument("--min-sources", dest="min_sources", type=int, default=MIN_SOURCES,
                    help=f"refuse the window below this many distinct sources "
                         f"(default {MIN_SOURCES})")
    ap.add_argument("--session-root", dest="session_root", default=str(SESSIONS_DIR),
                    help="where <session_id>.json lives")
    ap.add_argument("--out", default=str(DEFAULT_LEDGER),
                    help="the series file (never hardcoded so tests can repoint it)")
    ap.add_argument("--dry-run", dest="dry_run", action="store_true",
                    help="measure and print, append nothing")
    args = ap.parse_args(argv)

    dry_run = args.dry_run
    # The ONLY /metrics dial on this path, and only on this one: `record()` takes the
    # getter as its `metrics` seam so a test can hand in a body or a failure.
    code, row = record(store=args.store, days=args.days, out=args.out,
                       session_root=args.session_root, limit=args.limit,
                       min_turns=args.min_turns, min_sources=args.min_sources,
                       metrics=make_metrics_getter(),
                       write=not args.dry_run)
    if code:
        # Loud, and no row: an artifact that reports the instrument "now exists"
        # without the four numbers is what the acceptance refuses.
        print(f"REFUSED: {row.get('error')}", file=sys.stderr)
        print(f"  qualifying={row.get('qualifying_requests')} "
              f"sources={sorted(row.get('source_counts') or {})}", file=sys.stderr)
        return code

    amp = row["resend_amplification"]["mean"]
    cross = row["crossover_index"]["mean"]
    adj = row["cache_adjustment"]["tool_schema_share_uncached"]
    print(f"turns={row['turns']} sources={len(row['sources'])} "
          f"({','.join(s for s in row['sources'] if s)}) "
          f"route={row['token_route']['name']}")
    print(f"  tool_schema_share            {row['tool_schema_share']:.6f}  "
          f"cache-adjusted {adj:.6f}")
    print(f"  resend_amplification  mean={amp:.4f} p95={row['resend_amplification']['p95']}")
    print(f"  crossover_index       mean={cross:.4f} "
          f"over {row['crossover_index']['sessions']} session(s)")
    print(f"  residual              mean={row['residual']['mean']:+.6f} "
          f"negative={row['residual']['negative_turns']} "
          f"over={row['residual']['over_10pct_turns']}")
    # The reuse rate the cache-adjusted share is a decision about, printed with its
    # scope and its parity state so the figure cannot be lifted out of either. A null
    # prints WHY, not a blank: an unreachable engine must be visible at the terminal,
    # not inferable from a missing line.
    rate = row["prefix_cache_hit_rate"]
    counters = row["prefix_cache_counters"] or {}
    gap = row["prefix_cache_parity_ratio"]
    if row["prefix_cache_parity_ok"]:
        parity = "parity_ok"
    elif gap is not None:
        parity = f"PARITY_FAILED(ratio={gap:.6g})"
    else:
        parity = "PARITY_UNMEASURABLE(prompt_tokens_series_absent)"
    print(f"  prefix_cache_hit_rate "
          f"{('%.4f' % rate) if rate is not None else 'NOT MEASURED'} "
          f"scope={counters.get('scope') or 'none'} "
          f"hits={counters.get('hits')} queries={counters.get('queries')} "
          f"boot={counters.get('boot') or 'unknown'} {parity}"
          + ("" if rate is not None
             else f" — {row['prefix_cache_hit_rate_error']}"))
    print(f"  {'wrote 1 row' if not dry_run else 'dry run: nothing written'}"
          f" -> {row['artifact']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
