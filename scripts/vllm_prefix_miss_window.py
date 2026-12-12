"""The counted prefix-miss reading of `architecture/vllm.md` §10, re-derivable.

§10's only reading was a spot check dated 2026-09-11, taken off the dashboard
and a five-minute in-memory ring, so nothing could say whether a later day was
better or worse. This joins the three surfaces that do keep history, read-only:

* `usage.db` — one row per turn, `prefix_misses` / `reprefill_tokens`
  (`app/prefix_miss.py`); `ts` is UTC.
* `event_logs/*.events.jsonl` — one `brain1.prefix_miss` per miss iteration,
  stamped UTC at the iteration's END with its `duration_ms`.
* the primary engine's own status lines (`agent-llm-primary.log*`, every 10 s
  while it has work): `GPU KV cache usage` and `Running: N reqs`. They are
  stamped `MM-DD HH:MM:SS` in LOCAL time with no year, so the year and zone are
  parameters, not guesses buried in a regex. The `GPU KV cache size: N tokens`
  boot lines in the same files carry that same stamp, so one decode (`_local_time`)
  puts both on the window's clock — and both are filtered by it, because a pool
  line read outside its own window counts a day against an engine it never ran on
  (#2665).

`engine_pressure`'s ring cannot stand in for the third: it is a deque in the
backend process, gone at every restart. Nothing else records KV over time.

    python -m scripts.vllm_prefix_miss_window --start 2026-09-23 --end 2026-09-24 \\
        [--write-extract tests/fixtures/vllm_prefix_miss_2026-09-23.json]

`extract` reads the live data; `derive` turns an extract into every number §10
quotes, and `tests/test_vllm_doc_claims.py` runs it over the committed extract.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
import statistics
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ENGINE_TZ = "America/Los_Angeles"
# Engine samples kept before the window's start, so the first misses' gaps
# have their lines.
LOOKBACK_S = 3600
STATUS_INTERVAL_S = 10
# §10's criterion (d): a window with at least this many requests resident,
# reading under this many tokens/s, is a stall unless it has an admission in
# flight. 15 tok/s is the bar's own figure (§6.1's chat stall was 1-5).
TWO_REQUEST_MIN = 2
STALL_TOK_S = 15.0
# §6.2's definition of a counted prefix miss, reused as the definition of a
# cold re-admission: a prompt of at least this many tokens, less than this
# fraction of it read from cache.
COLD_PROMPT_MIN = 100_000
COLD_CACHED_FRACTION = 0.5

_STATUS_RE = re.compile(
    r"INFO (\d\d-\d\d \d\d:\d\d:\d\d) \[loggers\.py:\d+\] Engine 000: "
    r"Avg prompt throughput: ([\d.]+) tokens/s, Avg generation throughput: ([\d.]+) tokens/s, "
    r"Running: (\d+) reqs, .*?GPU KV cache usage: ([\d.]+)%")
_POOL_RE = re.compile(r"GPU KV cache size: ([\d,]+) tokens")
#: The boot line's OWN stamp, in the same `INFO MM-DD HH:MM:SS` shape as a status
#: line and with the same missing year:
#: `(EngineCore pid=1314507) INFO 10-12 16:15:48 [kv_cache_utils.py:2320] GPU KV
#: cache size: 484,612 tokens, ...`. Every pool line in the live rotation carries
#: it (measured 2026-10-13: 10 of 10 across 11 files), which is what lets the
#: pool line be window-filtered by the same clock as the status lines instead of
#: by which file it happens to sit in — the distinction #2665 exists for.
_POOL_STAMP_RE = re.compile(r"INFO (\d\d-\d\d \d\d:\d\d:\d\d) \[[\w.]+\.py:\d+\]")


def _local_time(stamp: str, year: int, tz: ZoneInfo) -> float:
    """Decode the engine's year-less LOCAL stamp into a UTC epoch.

    One decode for both engine-line kinds, because a pool line filtered by a
    different clock than the status lines beside it is how a window came to be
    counted against a pool it never ran on (#2665).
    """
    return datetime.strptime(f"{year}-{stamp}", "%Y-%m-%d %H:%M:%S").replace(
        tzinfo=tz).timestamp()


def session_kind(sid: str) -> str:
    sid = str(sid or "")
    if sid.startswith("task:"):
        return "task"
    parts = sid.split("_")
    return parts[2] if len(parts) >= 4 else "chat"


def _epoch(s: str) -> float:
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def extract(start: str, end: str, *, data_root: Path, year: int | None = None,
            engine_tz: str = ENGINE_TZ) -> dict:
    """Everything `derive` needs for [start, end) UTC: turns and misses in
    the window, and engine samples from the earliest miss gap onwards."""
    t0, t1 = _epoch(start), _epoch(end)
    year = year or datetime.fromtimestamp(t0, timezone.utc).year
    db = sqlite3.connect(f"file:{data_root / 'usage.db'}?mode=ro", uri=True)
    turns = [[r[0], session_kind(r[1]), r[2], r[3]] for r in db.execute(
        "SELECT ts, session_id, prefix_misses, reprefill_tokens FROM usage "
        "WHERE ts >= ? AND ts < ? ORDER BY ts",
        (datetime.fromtimestamp(t0, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),
         datetime.fromtimestamp(t1, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")))]
    misses = []
    for path in sorted((data_root / "event_logs").glob("*.events.jsonl")):
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"brain1.prefix_miss"' not in line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                t = _epoch(ev["ts"])
                if t0 <= t < t1:
                    d = ev.get("data") or {}
                    misses.append([round(t, 3), int(d.get("duration_ms") or 0),
                                   int(d.get("iteration") or 0), int(d.get("input_tokens") or 0),
                                   int(d.get("cache_read") or 0), session_kind(ev.get("session_id")),
                                   str(ev.get("turn_id") or "")])
    # The gap a miss's prefix sat unreferenced in: from the previous
    # iteration's last proposed tool call (its request had finished and its
    # blocks were free) to this iteration's request.
    calls: dict[str, list[float]] = {m[6]: [] for m in misses if m[6]}
    for path in sorted((data_root / "event_logs").glob("*.events.jsonl")):
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"brain1.tool_call_proposed"' not in line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if ev.get("turn_id") in calls:
                    calls[ev["turn_id"]].append(_epoch(ev["ts"]))
    for m in misses:
        began = m[0] - m[1] / 1000
        prior = [c for c in calls.get(m[6], ()) if c < began]
        m[6] = round(max(prior), 3) if prior else None
    misses.sort()
    tz = ZoneInfo(engine_tz)
    samples, pools = {}, set()
    lo = min([t0 - LOOKBACK_S] + [m[6] for m in misses if m[6]])

    def in_window(t: float) -> bool:
        """The one test every engine line is read through, pool line included.

        Written once because the two kinds of line used to be read by two
        different rules: the status lines were window-filtered and the
        `GPU KV cache size` lines were not, so a boot on any day still sitting in
        the rotation landed in `pool_tokens` for EVERY window (#2665).
        """
        return lo <= t < t1 + STATUS_INTERVAL_S

    for path in sorted((data_root / "logs" / "services").glob("agent-llm-primary.log*")):
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if (p := _POOL_RE.search(line)):
                    # Only a pool the engine booted with INSIDE this window and its
                    # lookback: the boot line carries its own stamp, so it is
                    # filtered by the same clock as the status lines below. What
                    # more than one surviving size means for the arithmetic is
                    # `derive`'s to say, not this loop's.
                    st = _POOL_STAMP_RE.search(line)
                    if st and in_window(_local_time(st.group(1), year, tz)):
                        pools.add(int(p.group(1).replace(",", "")))
                m = _STATUS_RE.search(line)
                if not m:
                    continue
                t = _local_time(m.group(1), year, tz)
                if in_window(t):
                    # [t, KV %, running, tokens the engine computed in the
                    # 10 s this line reports on: prompt + generated]
                    samples[t] = [int(t), round(float(m.group(5)), 1), int(m.group(4)),
                                  round((float(m.group(2)) + float(m.group(3))) * STATUS_INTERVAL_S)]
    return {"window": [start, end], "engine_tz": engine_tz, "year": year,
            "pool_tokens": sorted(pools), "turns": turns, "misses": misses,
            "kv_samples": [samples[k] for k in sorted(samples)]}


def _pct(values: list[float], q: float) -> float:
    """Nearest-rank percentile: a value that was actually observed."""
    s = sorted(values)
    return s[max(0, min(len(s) - 1, math.ceil(len(s) * q) - 1))] if s else float("nan")


def _cold_re_admissions(ex: dict) -> list[tuple[float, float]]:
    """Intervals spanned by iterations that were re-admitted cold: a prompt of
    at least `COLD_PROMPT_MIN` with less than `COLD_CACHED_FRACTION` of it
    cached (§6.2's own definition of a counted miss). Returns
    [(request_sent_at, iteration_end), ...] — the window the rest of the fleet
    was waiting behind."""
    out = []
    for m in ex["misses"]:
        input_tokens, cache_read = m[3], m[4]
        if input_tokens >= COLD_PROMPT_MIN and cache_read < COLD_CACHED_FRACTION * input_tokens:
            out.append((m[0] - m[1] / 1000, m[0]))
    return out


def two_request_throughput(ex: dict, *, stall_tok_s: float = STALL_TOK_S) -> dict:
    """§10's criterion (d), counted per engine status line.

    Each line reports what the engine computed in the 10 s *before* its stamp,
    prompt plus generation, so the reading is combined tokens/s over the
    interval — a stricter population than the decode speed a person feels, and
    used here only as "was the engine doing anything at all with two requests
    resident". The counted thing is therefore the slow lines that are *not* an
    admission in flight, because a cold prefill is exactly when §6.1 shows the
    other resident requests crawl (one token per step until it lands):

    * an iteration counted as a cold re-admission overlaps the interval, or
    * the interval's KV rose over the previous contiguous line while the engine
      counted under `stall_tok_s` — blocks going to a chunked prefill whose
      tokens land on the *next* line, which is §6.1's episode signature
      ("KV climbing ... with ~0 prompt tokens counted, then 100-360k landing
      afterwards").

    A line with neither is a two-request window that simply ran slowly.

    #5139 publishes the split of that last population rather than leaving it to be re-walked by
    hand: `two_request_under_stall_not_cold` is the union of a line whose KV did NOT climb (a
    genuine (d) failure) and a line whose KV rose but whose previous sample sits more than
    1.5 × STATUS_INTERVAL_S earlier, so the climb test above was never reached (a hole in the
    status tape). `two_request_under_stall_not_cold_gap_veto` counts the second kind only. It is
    additive — no arm moved, so no pre-existing count did — and the 2026-12-10 extract is its
    worked example: 2 not-cold lines, 1 of them gap-produced.
    """
    t0, t1 = _epoch(ex["window"][0]), _epoch(ex["window"][1])
    samples = sorted(ex["kv_samples"], key=lambda s: s[0])
    in_window = [s for s in samples if t0 <= s[0] < t1]
    two = [s for s in in_window if s[2] >= TWO_REQUEST_MIN]
    tok_s = [s[3] / STATUS_INTERVAL_S for s in two]
    cold = _cold_re_admissions(ex)
    in_flight = prefill = gap_veto = 0
    for s in two:
        if s[3] / STATUS_INTERVAL_S >= stall_tok_s:
            continue
        # The line reports [t - interval, t]; an admission that arrived inside
        # it and had not finished by the start of it was being prefilled here.
        if any(arrived <= s[0] and end >= s[0] - STATUS_INTERVAL_S for arrived, end in cold):
            in_flight += 1
            continue
        prev = [p for p in samples if p[0] < s[0]]
        contiguous = prev and s[0] - prev[-1][0] <= STATUS_INTERVAL_S * 1.5
        if contiguous and s[1] > prev[-1][1]:
            prefill += 1
        elif prev and s[0] - prev[-1][0] > STATUS_INTERVAL_S * 1.5 and s[1] > prev[-1][1]:
            # #5139: the line above stays not-cold only because the arm just failed on the GAP,
            # not on the climb — KV did rise across a hole in the status tape longer than
            # 1.5 × STATUS_INTERVAL_S, so the climb test was never reached. Counted additively;
            # the two arms are byte-unchanged (the owed ruling on #5113 keeps them as written).
            # A line with no previous sample (`prev` empty) is neither: the arm was falsy on
            # `prev` itself, not on a gap, so it is not attributable to the tape here.
            gap_veto += 1
    slow = sum(1 for v in tok_s if v < stall_tok_s)
    return {
        "two_request_windows": len(two),
        "two_request_tok_s_p50": round(_pct(tok_s, 0.5), 1) if tok_s else float("nan"),
        "two_request_tok_s_min": round(min(tok_s), 1) if tok_s else float("nan"),
        "two_request_under_stall": slow,
        "two_request_under_stall_cold_in_flight": in_flight,
        "two_request_under_stall_cold_prefill": prefill,
        "two_request_under_stall_cold_admission": in_flight + prefill,
        "two_request_under_stall_not_cold": slow - in_flight - prefill,
        # #5139: the subset of those not-cold lines the status-tape gap produced.
        "two_request_under_stall_not_cold_gap_veto": gap_veto,
    }


def derive(ex: dict, *, gate: float, stall_tok_s: float = STALL_TOK_S) -> dict:
    """Every figure §10 quotes, from one extract.

    The free-pool arithmetic near the end of this function is against a SINGLE
    denominator, and `ex["pool_tokens"]` can hold more than one size: the sizes
    come from the engine's `GPU KV cache size` boot lines inside the window, and a
    window that spans a restart whose boot got less free memory spans two. When it
    does, the churn denominator is the largest of them — the pool such a window
    actually ran on, because the short boot is one restart inside it (the
    2026-10-12 boot at 484,612 tokens covers 181 of that day's 6,622 status lines
    and 2 of its 194 miss events, not the day). `misses_gap_churned_free_pool` is
    therefore a LOWER BOUND on a mixed-pool window, and the size of that bound is
    measured rather than assumed: the same gaps give 65 churned at 844,969 and 92
    at 484,612 on that day's extract. The largest is chosen over the smallest
    because the smallest over-claims churn — the reading that makes a re-prefill
    look unavoidable when it was not — off a boot that covered under 3 % of the
    window.

    A window with no boot line in it or in its lookback has no denominator at all,
    which is the ordinary case for a day the engine was not restarted. Then
    `misses_gap_churned_free_pool` and `pool_tokens` are None: unmeasured, never
    zero. Every other figure in here is computed without the pool and still is.
    """
    t0, t1 = _epoch(ex["window"][0]), _epoch(ex["window"][1])
    turns = ex["turns"]
    measured = [t for t in turns if t[2] is not None]
    missing = [t for t in measured if (t[2] or 0) > 0]
    by_kind: dict[str, list[int]] = {}
    for t in missing:
        k = by_kind.setdefault(t[1], [0, 0])
        k[0] += t[2]
        k[1] += t[3] or 0
    samples = ex["kv_samples"]
    in_window = [s for s in samples if t0 <= s[0] < t1]
    kv = [s[1] / 100 for s in in_window]

    def between(a: float, b: float) -> list[list]:
        return [s for s in samples if a <= s[0] <= b]

    # The window's pool, for the free-pool arithmetic below: `ex["pool_tokens"]`
    # is every size this window booted with, so a window spanning a restart into a
    # smaller KV cache has two. The denominator is then the largest, which makes
    # `misses_gap_churned_free_pool` a lower bound — see this function's docstring,
    # and note that `(pool,) = ex["pool_tokens"]` used to be a hard unpack here, so
    # both a mixed window and an ordinary no-restart window (no boot line, no pool)
    # raised instead of reporting: #2665.
    pools = sorted(ex["pool_tokens"])
    pool = max(pools) if pools else None
    during, gap_kv, gaps = [], [], []
    churned = 0 if pools else None
    for m in ex["misses"]:
        start = m[0] - m[1] / 1000
        d = between(start, m[0] + STATUS_INTERVAL_S)
        if d:
            during.append(max(s[1] for s in d) / 100)
        if m[6] is None:
            continue
        # Status lines report on the 10 s BEFORE their stamp, so the gap's
        # lines run to one interval past its end.
        g = between(m[6], start + STATUS_INTERVAL_S)
        if not g:
            continue
        gaps.append(start - m[6])
        peak = max(s[1] for s in g) / 100
        gap_kv.append(peak)
        # LRU: a freed prefix is reclaimed once new allocations have gone
        # through every free block ahead of it. Tokens computed in the gap
        # against the free pool at its tightest is the most it could need.
        if pool is not None and sum(s[3] for s in g) >= (1 - peak) * pool:
            churned += 1
    chat = [t for t in turns if t[1] == "chat"]
    out = {
        "turns": len(turns),
        "measured": len(measured),
        "chat_turns": len(chat),
        "chat_turns_with_misses": sum(1 for t in chat if (t[2] or 0) > 0),
        "turns_with_misses": len(missing),
        "misses": sum(t[2] for t in missing),
        "reprefill_tokens": sum(t[3] or 0 for t in missing),
        "worst_turn_tokens": max((t[3] or 0 for t in missing), default=0),
        "by_kind": {k: v for k, v in sorted(by_kind.items(), key=lambda kv_: -kv_[1][1])},
        "miss_events": len(ex["misses"]),
        "cold_events": sum(1 for m in ex["misses"] if m[4] == 0),
        "kv_samples": len(kv),
        "kv_p50": _pct(kv, 0.5), "kv_p90": _pct(kv, 0.9), "kv_max": max(kv, default=0.0),
        "running_p50": _pct([s[2] for s in in_window], 0.5),
        "pool_tokens": pool,
        "misses_with_gap": len(gap_kv),
        "gap_s_p50": round(_pct(gaps, 0.5), 1) if gaps else None,
        "miss_kv_during_p50": _pct(during, 0.5), "miss_kv_during_p90": _pct(during, 0.9),
        "miss_kv_gap_p50": _pct(gap_kv, 0.5), "miss_kv_gap_p90": _pct(gap_kv, 0.9),
        "miss_kv_gap_max": max(gap_kv, default=0.0),
        "misses_gap_over_gate": sum(1 for v in gap_kv if v >= gate),
        "misses_gap_over_90": sum(1 for v in gap_kv if v >= 0.9),
        "misses_gap_churned_free_pool": churned,
        "median_turn_misses": statistics.median([t[2] for t in missing]) if missing else 0,
    }
    out.update(two_request_throughput(ex, stall_tok_s=stall_tok_s))
    return out


def main(argv: list[str] | None = None) -> int:
    from app.paths import PRODUCTION_DATA_ROOT
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--start", required=True, help="UTC, inclusive (ISO date or datetime)")
    ap.add_argument("--end", required=True, help="UTC, exclusive")
    ap.add_argument("--data-root", type=Path, default=PRODUCTION_DATA_ROOT)
    ap.add_argument("--gate", type=float, default=0.60)
    ap.add_argument("--write-extract", type=Path)
    a = ap.parse_args(argv)
    ex = extract(a.start, a.end, data_root=a.data_root)
    if a.write_extract:
        a.write_extract.write_text(json.dumps(ex, separators=(",", ":")) + "\n", encoding="utf-8")
    print(json.dumps(derive(ex, gate=a.gate), indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
