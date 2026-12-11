#!/usr/bin/env python3
"""Take and score the paired quiet-window A/B for the eval-only `--djev-scan` arm (#5110).

The arm itself is on main (9303df8ac, `--djev-scan` registered in `add_djev_scan_arg`
in `eval/run_eval.py`), and it has never had an ON draw: no `djevscan-*` artifact exists
under the data root, the vault or the automod state dir. What was missing is this — a
runner that takes the four draws #4888 specifies and publishes their verdict in one
invocation:

    cd ~/lloyd && .venvs/lloyd/bin/python -m scripts.djev_scan_ab            # gates, draws, scores
    cd ~/lloyd && .venvs/lloyd/bin/python -m scripts.djev_scan_ab --dry-run  # print the four commands only
    cd ~/lloyd && .venvs/lloyd/bin/python -m scripts.djev_scan_ab --score-only --day 20261211

Four draws, one pair per condition: `off`, `off_b`, `on_a`, `on_b`, labelled
`djevscan-<YYYYMMDD>-<side>`. Never `nightly-*`: a draw that joined the nightly series
would be read as a nightly by every trend reader that globs `nightly-*.json`, and the
replicates exist to measure the draw-to-draw spread, not to extend the trend. `run_eval`
appends a `%Y%m%d-%H%M%S` stamp to `--label` when it names the file, so a label is a
PREFIX, and finding a draw globs the prefix and then trusts the artifact's own `label`
field, never the bare label as a filename.

The four invariants this file exists to hold:

* **It shells `eval/run_eval.py`; it never imports it.** `scripts/eval_trend_stats.py:210`
  carries the standing reason — a `run_eval` import "drags the engine's whole config with
  it" — so this is a subprocess caller and a JSON reader. The two in-tree imports are
  `mcmemar_exact` (the one McNemar implementation, `scripts/eval_trend_stats.py:429`) and
  `LATENCY_BUDGET_MS` (the one latency budget,
  `workers/sources/automod_regression.py:416`); the class-(a) join reuses
  `eval/entity_seed_headroom.classify`, so no figure here has a second implementation it
  could disagree with.
* **A contended host cannot book a draw.** Both fire-gates read through the one existing
  reader each: the 1-min load average through `app.host_metrics._load_average`, and "an
  automod round is live" through `scripts.automod.backlog.live_rounds_by_item`. Neither is
  re-implemented here, because a hand-rolled `os.stat` of a marker directory or an inline
  `psutil` call is a second reader that can disagree with the first while the draws it
  let through load a live gate.
* **Pairing is by `records[].id`, and a delta is refused rather than imputed.** Each side
  is the mean of its two replicate draws taken per query, so an id missing from even one
  replicate would silently turn a mean-of-two into a mean-of-one, and an id sitting on one
  side only would be a query the other side never answered. Both are errors, not gaps to
  average over.
* **Every published figure is re-derived from the artifacts it scores** — including the
  class-(a) `n` and its id set, which #4888's owed entry rules must come from the OFF
  artifact being scored and not from any earlier count. `unlabelled`, `dropped` and
  `answered` are what stop an unreachable engine reading as a scan that found nothing, so
  they are published beside the p-values rather than under them.
"""
from __future__ import annotations

import argparse
import json
import shlex
import statistics
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from app.paths import EVAL_BASELINES_DIR  # noqa: E402
from scripts.eval_trend_stats import mcmemar_exact  # noqa: E402
from workers.sources.automod_regression import (  # noqa: E402
    CONTEXT_NIGHTLY, LATENCY_BUDGET_MS)

# ── the shape of the A/B ────────────────────────────────────────────────────

EVAL_SCRIPT = REPO / "eval" / "run_eval.py"
#: Every label this runner writes starts with this, so `djevscan-*.json` is the whole
#: family and a nightly glob can never pick one up by accident.
LABEL_PREFIX = "djevscan"
#: OFF first: the two unperturbed draws bracket the two scanned ones in time, and the
#: order below is the order the draws are taken in.
OFF_SIDES: tuple[str, ...] = ("off", "off_b")
ON_SIDES: tuple[str, ...] = ("on_a", "on_b")
SIDES: tuple[str, ...] = OFF_SIDES + ON_SIDES
#: The label family a draw must never write. Checked on the label we generate AND on the
#: `label` field of every artifact we agree to score, because booking a nightly as an OFF
#: draw would compare a different corpus against itself and report a delta.
FORBIDDEN_LABEL_PREFIXES: tuple[str, ...] = ("nightly",)
#: The ON cap. A RESTATEMENT of `DJEV_SCAN_DEFAULT_N` (`eval/run_eval.py:4021`), restated
#: rather than imported for the module-level reason in this file's docstring: importing
#: `run_eval` drags the engine's config. `tests/test_djev_scan_ab.py` pins the two
#: constants to each other by reading the eval source, so a drift fails a test rather than
#: silently widening or narrowing every future A/B.
ON_DRAW_N = 64
#: Restatement of `DJEV_SCAN_CHUNK` (`eval/run_eval.py:4032`) — the #1345 packing, one
#: decide-shaped question per candidate, 32 candidates to a canvas request. It is the
#: divisor in the budget extrapolation below, which is why it lives here too.
SCAN_CHUNK = 32
#: The contention ceiling, 1-min load average. Above it a draw's latency is somebody
#: else's work, and the latency delta against the nightly budget is the measurement the
#: A/B is half made of.
MAX_LOADAVG_1MIN = 4.0
#: Pooling rule for the binary outcome: a query counts as a hit on a side when at least
#: half its replicate draws hit. The count of queries sitting exactly on the line is
#: published beside it, because that count is how much of the verdict the rule decides.
MAJORITY = 0.5
BUDGET_CONTEXT = CONTEXT_NIGHTLY
BUDGET_MS = LATENCY_BUDGET_MS[CONTEXT_NIGHTLY]
#: The item this A/B discharges. Passed to the liveness reader, whose item-keyed arm is
#: the vault-land marker; rounds bound to any item show up in its result either way.
AB_ITEM_ID = 5110
#: Per-query wall clock: the nightly's own per-query figure is `records[].latency_ms`, so
#: the A/B reads that and never a run-level average, which would divide a different n.
LATENCY_KEY = "latency_ms"
#: The arm's per-query record, written by `attach_djev_scan_arm` under this key.
DJEV_SCAN_KEY = "djev_scan"
#: One draw is one full 88-query retrieval run; the nightly's own measured cost is in the
#: same order, so this is generous headroom rather than an estimate.
DRAW_TIMEOUT_S = 1800.0

EXIT_OK = 0
EXIT_DRAW_FAILED = 1
EXIT_GATE = 2
EXIT_SCORE = 3


class AbScoreError(RuntimeError):
    """The artifacts cannot be scored as this A/B. Refusing is the product."""


class UnpairableIds(AbScoreError):
    """An `id` does not sit on both sides (or in every replicate of one side)."""

    def __init__(self, missing: Mapping[str, Sequence[str]]):
        self.missing = {k: list(v) for k, v in missing.items()}
        parts = "; ".join(f"{side}: {', '.join(ids)}" for side, ids in sorted(self.missing.items()))
        super().__init__(
            "refusing the delta rather than imputing it — ids that do not sit on every "
            f"draw of both sides: {parts}")


class DrawMislabelled(AbScoreError):
    """An artifact is not the draw its side claims: a nightly label, or an ON side whose
    recorded `djev_scan` is zero, or an OFF side whose recorded scan is not zero."""


# ── the four commands ───────────────────────────────────────────────────────

def label_for(day: str, side: str) -> str:
    return f"{LABEL_PREFIX}-{day}-{side}"


def draw_argv(label: str, *, on: bool, python: str | None = None) -> list[str]:
    """One draw's argv. Every other knob is left at `run_eval`'s default, because the
    defaults ARE production's (`build_parser`'s docstring) and an A/B whose two sides
    differ in anything but the scan flag measures the wrong thing."""
    argv = [str(python or sys.executable), str(EVAL_SCRIPT),
            "--label", label,
            "--notes", f"djev-scan A/B draw {label} (arm #4888, runner #5110)"]
    if on:
        argv += ["--djev-scan", str(ON_DRAW_N)]
    return argv


def draw_commands(day: str, *, python: str | None = None) -> list[list[str]]:
    """The four paired commands, in draw order: off, off_b, on_a, on_b."""
    return [draw_argv(label_for(day, side), on=side in ON_SIDES, python=python)
            for side in SIDES]


def render_commands(commands: Sequence[Sequence[str]]) -> str:
    return "\n".join(shlex.join(cmd) for cmd in commands)


# ── the two fire-gates, one reader each ─────────────────────────────────────

def loadavg_1min() -> float | None:
    """1-min load average, from `app.host_metrics._load_average` — the only reader."""
    from app import host_metrics
    reading = host_metrics._load_average()
    if not reading:
        return None
    return float(reading[0])


def live_rounds(item_id: int = AB_ITEM_ID) -> dict:
    """What is live, from `scripts.automod.backlog.live_rounds_by_item` — the only reader.

    Its result is keyed by item and covers EVERY round with a live gate or land marker and
    a named item, not just the one asked about (the `item_ids` argument gates only the
    vault-land arm), so a non-empty answer is "a round is live on this box" whichever item
    it is bound to. A round whose spec names no item contributes nothing to it, and is the
    known limit of this gate; the load average is the backstop for that case.
    """
    from scripts.automod import backlog
    return backlog.live_rounds_by_item([item_id])


def gate_failures(item_id: int = AB_ITEM_ID) -> list[str]:
    """Every fire-gate that is not satisfied, each naming its own condition.

    Both are evaluated, never short-circuited: a host that is both loaded and mid-gate has
    two reasons not to take a draw, and the operator gets both rather than a queue of
    surprises.
    """
    failures: list[str] = []
    avg = loadavg_1min()
    if avg is None:
        failures.append(
            "loadavg: no reading from app.host_metrics._load_average, so contention "
            f"cannot be ruled out and the A/B will not fire (need under {MAX_LOADAVG_1MIN})")
    elif not avg < MAX_LOADAVG_1MIN:
        failures.append(
            f"loadavg: 1-min load average {avg:.2f} is not under {MAX_LOADAVG_1MIN}")
    try:
        live = live_rounds(item_id)
    except Exception as exc:  # noqa: BLE001 — an unreadable liveness read is a hold
        live = {}
        failures.append(
            "round-live: the liveness reader scripts.automod.backlog.live_rounds_by_item "
            f"raised {type(exc).__name__}: {exc}, so a live round cannot be ruled out")
    if live:
        detail = "; ".join(f"item {iid}: {what}" for iid, what in sorted(live.items()))
        failures.append(f"round-live: an automod round is live ({detail})")
    return failures


# ── reading the artifacts ───────────────────────────────────────────────────

def find_artifact(baselines_dir: Path, label: str) -> Path:
    """Newest artifact whose NAME starts with `label-`.

    `run_eval` stamps the filename with its own `%Y%m%d-%H%M%S` after the label, so the
    label is a prefix and the bare label is never a filename. The trailing hyphen is what
    keeps `…-off` from globbing up `…-off_b-<stamp>`, and `require_real_labels` is the
    second lock on it.
    """
    hits = sorted(Path(baselines_dir).glob(f"{label}-*.json"),
                  key=lambda p: p.stat().st_mtime)
    if not hits:
        raise AbScoreError(f"no artifact labelled {label}-*.json under {baselines_dir}")
    return hits[-1]


def load_artifact(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def load_draws(baselines_dir: Path, day: str) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for side in SIDES:
        label = label_for(day, side)
        art = load_artifact(find_artifact(baselines_dir, label))
        art.setdefault("label", label)
        out[side] = art
    return out


def require_real_labels(draws: Mapping[str, dict]) -> None:
    """Cross-check each artifact against the side it is being booked as.

    Three ways an artifact is not the draw it claims, each fatal rather than noted: a
    nightly label; an `label` field that is not the side's own label (the prefix glob
    matched a neighbour); and a recorded `djev_scan` that does not match the side — an ON
    draw taken without the flag, or an OFF draw that secretly had it, is an A/B of one
    condition against itself.
    """
    for side in SIDES:
        art = draws[side]
        label = str(art.get("label") or "")
        for banned in FORBIDDEN_LABEL_PREFIXES:
            if label.startswith(banned):
                raise DrawMislabelled(
                    f"{side}: the artifact is labelled {label!r}, and a {banned}-* draw "
                    "belongs to the nightly series, not to this A/B")
        if not label.endswith(f"-{side}"):
            raise DrawMislabelled(
                f"{side}: artifact label {label!r} is not this side's own draw — the "
                f"prefix glob matched an artifact that does not end in '-{side}'")
        recorded = art.get(DJEV_SCAN_KEY)
        recorded = 0 if recorded is None else int(recorded)
        want_scan = 0 if side in OFF_SIDES else ON_DRAW_N
        if recorded != want_scan:
            raise DrawMislabelled(
                f"{side}: the artifact records {DJEV_SCAN_KEY}={recorded}, but this side "
                f"is {'the scan OFF pair' if side in OFF_SIDES else f'the scan ON pair at {ON_DRAW_N}'} "
                "— the four draws are not a paired A/B as taken")


def records_by_id(side: str, artifact: dict) -> dict[str, dict]:
    """`records[]` keyed by `id`, in artifact order. An absent or duplicate id is fatal:
    the pairing has no other key, and a silently overwritten record is a query that
    vanishes from the delta."""
    out: dict[str, dict] = {}
    for rec in artifact.get("records") or []:
        rid = str(rec.get("id") or "")
        if not rid:
            raise AbScoreError(f"{side}: a record carries no `id`, so it cannot be paired")
        if rid in out:
            raise AbScoreError(f"{side}: record id {rid!r} appears twice, so the pairing "
                               "is not one row per query")
        out[rid] = rec
    if not out:
        raise AbScoreError(f"{side}: the artifact carries no records at all")
    return out


def pair_by_query(draws: Mapping[str, dict]) -> list[str]:
    """The query ids present in every draw of both sides, in OFF-draw artifact order.

    Raises `UnpairableIds` rather than dropping anything: a delta over an id set that
    differs between the sides is not a paired comparison, and the nightly scorer's own
    `join_ids` refuses the same thing for the same reason ("dropping the unmatched query
    in silence would let a *changed benchmark* be reported as a *changed score*").
    """
    per = {side: records_by_id(side, draws[side]) for side in SIDES}
    ids: list[str] = list(per[OFF_SIDES[0]])
    for side in SIDES:
        seen = set(ids)
        ids.extend(rid for rid in per[side] if rid not in seen)
    missing = {side: [rid for rid in ids if rid not in per[side]] for side in SIDES}
    missing = {side: v for side, v in missing.items() if v}
    if missing:
        raise UnpairableIds(missing)
    return ids


def _entity_hit(rec: dict) -> float:
    return float(bool(((rec.get("scoring") or {}).get("entity_hit"))))


def side_means(per: Mapping[str, Mapping[str, dict]], ids: Sequence[str],
               sides: Sequence[str], value: Callable[[dict], float]) -> dict[str, float]:
    """Per query, the mean of `value` over that side's replicate draws."""
    return {rid: statistics.fmean(value(per[side][rid]) for side in sides) for rid in ids}


def _bits(rates: Mapping[str, float], ids: Sequence[str]) -> list[int]:
    return [int(rates[rid] >= MAJORITY) for rid in ids]


def ties_at_majority(rates: Mapping[str, float]) -> int:
    """Queries sitting exactly on the pooling rule's line — the ones the rule decides."""
    return sum(1 for v in rates.values() if v == MAJORITY)


# ── the class-(a) subset, re-derived ────────────────────────────────────────

def derive_class_a(off_artifact: dict, *, store: Any = None) -> dict:
    """The class-(a) id set of `off_artifact`, re-derived by the step-1 classifier.

    `eval/entity_seed_headroom.classify` is the ONE implementation of the class-(a)
    definition — the union of the two ACTIVE doc joins and the 1-hop seed scope over the
    artifact's own entity misses — so it is called, not restated. The join runs against
    `app.kg_store.store()` unless a store is handed in, and the joined store's path is
    published beside the result: the graph moves nightly, so a reader has to be able to
    ask which graph produced this set.

    A failure to join says so and publishes nothing. It does not fall back to "all entity
    misses" and it does not carry an earlier count: the subset is a mechanism check, and a
    mechanism check with an untraceable denominator is worse than an absent one.
    """
    try:
        if store is None:
            from app import kg_store
            store = kg_store.store()
        from eval import entity_seed_headroom as headroom
        rep = headroom.classify(off_artifact, store)
    except Exception as exc:  # noqa: BLE001 — the honest output here is "not derived"
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}",
                "n": 0, "ids": [], "miss_ids": [], "miss_n": 0,
                "kg_path": None, "definition": None}
    ids = sorted(rep["class_a_ids"])
    return {"ok": True, "reason": None,
            "n": len(ids), "ids": ids,
            "definition": rep["definition"],
            "miss_n": rep["n_misses"],
            "miss_ids": sorted(row["id"] for row in rep["rows"]),
            "kg_path": rep.get("kg_path"),
            "arm_shares": {a: rep["arm_shares"][a] for a in rep["arm_shares"]}}


# ── the scan's own counters, and the latency leg ────────────────────────────

def scan_stats(draws: Mapping[str, dict]) -> dict:
    """Per-query `asked_n`/`dropped`/`answered`/`unlabelled` over the ON draws' records.

    Averaged over every ON record, replicate draws included, because the cap and the pool
    are per query per draw. `answered_share` is the fail-open number: an ON run whose
    engine never answered has `yes: 0` like a scan that found nothing, and this share is
    what separates the two.
    """
    recs = [rec for side in ON_SIDES for rec in (draws[side].get("records") or [])]
    scans = [(rec.get(DJEV_SCAN_KEY) or {}) for rec in recs]
    n = len(scans)

    def mean(key: str) -> float | None:
        vals = [float(scan.get(key) or 0) for scan in scans if scan]
        return statistics.fmean(vals) if vals else None

    return {
        "n_on_records": n,
        "asked_n_mean": mean("asked_n"),
        "candidates_mean": mean("candidates"),
        "dropped_mean": mean("dropped"),
        "unlabelled_mean": mean("unlabelled"),
        "yes_mean": mean("yes"),
        "requests_mean": mean("requests"),
        "answered_share": (sum(1 for scan in scans if scan.get("answered")) / n) if n else None,
        "cross_chunk_count": sum(1 for scan in scans if scan.get("cross_chunk")),
        "no_response_total": int(sum(int(scan.get("no_response") or 0) for scan in scans)),
        "error_count": sum(1 for scan in scans if scan.get("error")),
        "missing_scan_count": sum(1 for scan in scans if not scan),
        "cap_seen": sorted({int(scan["cap"]) for scan in scans
                            if scan and scan.get("cap") is not None}),
    }


def side_latency(per: Mapping[str, Mapping[str, dict]], ids: Sequence[str],
                 sides: Sequence[str]) -> dict:
    """Per-query mean wall clock over a side, with its own denominator published.

    A record with no `latency_ms` is not skipped in silence: it is named, because a mean
    over 87 of 88 queries printed under "mean over 88" is how a partial leg becomes a
    published number.
    """
    vals: dict[str, float] = {}
    missing: list[str] = []
    for rid in ids:
        draws = [(per[side][rid]).get(LATENCY_KEY) for side in sides]
        if any(not isinstance(v, (int, float)) for v in draws):
            missing.append(rid)
            continue
        vals[rid] = statistics.fmean(float(v) for v in draws)  # type: ignore[arg-type]
    return {"mean_ms": (statistics.fmean(vals.values()) if vals else None),
            "n": len(vals), "n_expected": len(ids),
            "missing_ids": sorted(missing),
            "per_query": vals}


def budget_break_candidates(*, off_ms: float | None, on_ms: float | None,
                            requests_per_query: float | None,
                            budget_ms: float = BUDGET_MS,
                            chunk: int = SCAN_CHUNK) -> dict:
    """The candidate count at which an ON draw stops fitting the nightly budget.

    Derived, not asserted: the ON/OFF latency means give the scan's cost per query, the
    recorded per-query request count turns that into a cost per canvas request, and a cap
    of `k * chunk` candidates is `k` requests. So the answer is the whole request count
    that still fits, and the first count past it. Anything missing from those inputs
    returns `None` with a reason rather than an extrapolation from nothing.
    """
    if off_ms is None or on_ms is None:
        return {"value": None, "reason": "a per-query latency mean is missing"}
    if not requests_per_query or requests_per_query <= 0:
        return {"value": None, "reason": "the ON draws recorded no engine requests per query"}
    cost_per_request = (on_ms - off_ms) / requests_per_query
    if cost_per_request <= 0:
        return {"value": None,
                "reason": f"the ON draws are not slower than OFF ({on_ms - off_ms:+.1f} ms "
                          "per query), so no cost per request can be derived",
                "cost_per_request_ms": cost_per_request}
    room = budget_ms - off_ms
    if room <= 0:
        return {"value": 0, "reason": "OFF is already at or over the budget",
                "cost_per_request_ms": cost_per_request}
    requests_inside = int(room / cost_per_request)
    return {"value": requests_inside * chunk + 1,
            "last_inside": requests_inside * chunk,
            "requests_inside": requests_inside,
            "cost_per_request_ms": cost_per_request,
            "budget_ms": budget_ms, "chunk": chunk,
            "off_ms": off_ms, "on_ms": on_ms, "reason": None}


# ── the score ───────────────────────────────────────────────────────────────

def score_draws(draws: Mapping[str, dict], *, store: Any = None) -> dict:
    """The paired A/B's verdict over four artifacts, every figure read off them."""
    require_real_labels(draws)
    per = {side: records_by_id(side, draws[side]) for side in SIDES}
    ids = pair_by_query(draws)

    off_rate = side_means(per, ids, OFF_SIDES, _entity_hit)
    on_rate = side_means(per, ids, ON_SIDES, _entity_hit)
    off_bits = _bits(off_rate, ids)
    on_bits = _bits(on_rate, ids)
    full = mcmemar_exact(off_bits, on_bits)

    class_a = derive_class_a(draws[OFF_SIDES[0]], store=store)
    ca_set = set(class_a["ids"])
    ca_ids = [rid for rid in ids if rid in ca_set]
    ca_subset = None
    if class_a["ok"] and ca_ids:
        idx = [ids.index(rid) for rid in ca_ids]
        ca_subset = mcmemar_exact([off_bits[i] for i in idx], [on_bits[i] for i in idx])
    off_latency = side_latency(per, ids, OFF_SIDES)
    on_latency = side_latency(per, ids, ON_SIDES)
    scan = scan_stats(draws)
    # The extrapolation needs every query's latency: a cost per request derived from 5 of
    # 6 queries and then multiplied out to a candidate count is the imputation this file
    # refuses everywhere else, so a short leg is a reason to say nothing, not a smaller n.
    legs_complete = (off_latency["n"] == len(ids) and on_latency["n"] == len(ids))
    budget = (budget_break_candidates(
        off_ms=off_latency["mean_ms"], on_ms=on_latency["mean_ms"],
        requests_per_query=scan["requests_mean"]) if legs_complete else
        {"value": None,
         "reason": "at least one record carries no "
                   f"`{LATENCY_KEY}`, so the per-request cost would be derived over a "
                   "short denominator"})

    return {
        "n_paired": len(ids),
        "ids": ids,
        "entity_hit": {
            "off_mean": statistics.fmean(off_rate.values()),
            "on_mean": statistics.fmean(on_rate.values()),
            "off_rate": sum(off_bits) / len(off_bits),
            "on_rate": sum(on_bits) / len(on_bits),
            "off_hits": sum(off_bits), "on_hits": sum(on_bits),
            "ties_off": ties_at_majority(off_rate),
            "ties_on": ties_at_majority(on_rate),
            "majority": MAJORITY,
        },
        "mcnemar_full": full,
        "class_a": class_a,
        "class_a_paired_ids": ca_ids,
        "mcnemar_class_a": ca_subset,
        "latency": {"off": off_latency, "on": on_latency,
                    "budget_context": BUDGET_CONTEXT, "budget_ms": BUDGET_MS,
                    "delta_ms": ((on_latency["mean_ms"] - off_latency["mean_ms"])
                                 if off_latency["mean_ms"] is not None
                                 and on_latency["mean_ms"] is not None else None),
                    "off_over_budget": (None if off_latency["mean_ms"] is None
                                        else off_latency["mean_ms"] > BUDGET_MS),
                    "on_over_budget": (None if on_latency["mean_ms"] is None
                                       else on_latency["mean_ms"] > BUDGET_MS)},
        "budget_break": budget,
        "scan": scan,
        "labels": {side: draws[side].get("label") for side in SIDES},
        "artifact_files": {side: draws[side].get("_ab_file") for side in SIDES},
    }


# ── the written verdict ─────────────────────────────────────────────────────

def render_verdict(score: Mapping[str, Any], *, day: str) -> str:
    """The verdict, in the shape the item's clause 6 asks for.

    Nothing carried: the class-(a) `n`, its ids, the latency means, the pool widths and
    every p-value are read out of `score`, which read them out of the four artifacts.
    """
    e = score["entity_hit"]
    full = score["mcnemar_full"]
    ca = score["class_a"]
    ca_sub = score["mcnemar_class_a"]
    lat = score["latency"]
    scan = score["scan"]
    brk = score["budget_break"]

    def num(v: Any, spec: str = ".1f") -> str:
        """A counter the artifacts cannot answer is printed as `n/a`, not crashed on. Every
        per-query scan counter is None exactly when no ON record carries a `djev_scan` block
        at all — a shape `require_real_labels` accepts, because the cap it checks lives at the
        artifact's top level — and the p-values above are still derivable without it."""
        return "n/a" if v is None else format(v, spec)

    lines = [
        f"# djev-scan paired A/B — {day} (arm #4888, runner #5110)",
        "",
        "Draws (label, file):",
    ]
    for side in SIDES:
        lines.append(f"  {side:<6s} {score['labels'].get(side)}  "
                     f"{score['artifact_files'].get(side) or '-'}")
    lines += [
        f"Paired by `records[].id`: n = {score['n_paired']}. An id on one side only is a "
        "refusal, never an imputation.",
        "",
        "## The claim: the full paired delta",
        f"  entity_hit, majority-pooled per query: OFF {e['off_rate']:.3f} "
        f"({e['off_hits']}/{score['n_paired']})  ON {e['on_rate']:.3f} "
        f"({e['on_hits']}/{score['n_paired']})",
        f"  mean of the per-query replicate rates: OFF {e['off_mean']:.4f}  "
        f"ON {e['on_mean']:.4f}  (delta {e['on_mean'] - e['off_mean']:+.4f})",
        f"  each side is built from its two draws per query; ties at the "
        f"{e['majority']} pooling line: OFF {e['ties_off']}, ON {e['ties_on']}",
        f"  mcmemar_exact (exact, two-sided): b={full['b']} c={full['c']} m={full['m']} "
        f"n={full['n']} delta={full['delta']:+.4f} p={full['p']:.6g} "
        f"significant={full['significant']}",
        "",
        "## The mechanism check: the class-(a) subset",
    ]
    if not ca["ok"]:
        lines += [
            f"  NOT DERIVED — {ca['reason']}",
            "  No p-value is published for this subset, and no earlier count stands in "
            "for it: the subset is re-derived from the scored OFF artifact or not at all.",
        ]
    else:
        lines += [
            f"  re-derived from the scored OFF artifact's own records by "
            f"eval/entity_seed_headroom.classify — definition: {ca['definition']}",
            f"  entity misses in that artifact: {ca['miss_n']}; derived class-(a) "
            f"n = {ca['n']}",
            f"  derived id set: {', '.join(ca['ids']) or '-'}",
            f"  paired onto this A/B: n = {len(score['class_a_paired_ids'])} "
            f"({', '.join(score['class_a_paired_ids']) or '-'})",
            f"  joined store: {ca['kg_path']}",
        ]
        if ca_sub is None:
            lines.append("  No class-(a) query is in the paired set, so no p-value is "
                         "published for this subset.")
        else:
            lines += [
                f"  mcmemar_exact over the paired subset: b={ca_sub['b']} c={ca_sub['c']} "
                f"m={ca_sub['m']} n={ca_sub['n']} delta={ca_sub['delta']:+.4f} "
                f"p={ca_sub['p']:.6g} significant={ca_sub['significant']}",
                "  `b` is zero by construction here: the subset is re-derived from the "
                "OFF artifact's entity MISSES, so every one of its OFF bits is a zero and "
                "the exact test is a sign test on the gains. That is why this subset is a "
                "mechanism check and the full paired delta above is the claim.",
            ]
    lines += ["", "## The cost: per-query wall clock against the nightly budget"]
    if lat["off"]["mean_ms"] is None or lat["on"]["mean_ms"] is None:
        lines.append("  NOT DERIVED — a per-query latency mean is missing from the draws, "
                     "so no budget verdict is published.")
    else:
        lines += [
            f"  OFF {lat['off']['mean_ms']:.1f} ms (n={lat['off']['n']}"
            f"/{lat['off']['n_expected']})  "
            f"ON {lat['on']['mean_ms']:.1f} ms (n={lat['on']['n']}/{lat['on']['n_expected']})  "
            f"delta {lat['delta_ms']:+.1f} ms",
            f"  vs LATENCY_BUDGET_MS[{lat['budget_context']!r}] = {lat['budget_ms']:,.0f} ms "
            f"— OFF {'OVER' if lat['off_over_budget'] else 'inside'}, "
            f"ON {'OVER' if lat['on_over_budget'] else 'inside'}",
        ]
        for side_key, side_missing in (("OFF", lat["off"]["missing_ids"]),
                                       ("ON", lat["on"]["missing_ids"])):
            if side_missing:
                lines.append(f"  no `{LATENCY_KEY}` on {side_key} for: "
                             f"{', '.join(side_missing)}")
    if brk.get("value") is None:
        lines.append(f"  the candidate count at which ON breaks the budget cannot be "
                     f"derived: {brk['reason']}")
    else:
        lines += [
            f"  ON stops fitting the budget at {brk['value']} candidates "
            f"({brk['requests_inside']} engine requests, i.e. up to {brk['last_inside']} "
            f"candidates inside it)",
            f"  derived from: OFF {brk['off_ms']:.1f} ms, ON {brk['on_ms']:.1f} ms, "
            f"{brk['cost_per_request_ms']:.1f} ms per engine request, "
            f"{brk['chunk']} candidates per request, budget {brk['budget_ms']:,.0f} ms",
        ]
    lines += [
        "", "## What the scan actually asked (per query, over the ON draws)",
        f"  records {scan['n_on_records']}  cap seen {scan['cap_seen'] or '-'}  "
        f"candidates {num(scan['candidates_mean'])}  asked_n {num(scan['asked_n_mean'])}  "
        f"dropped {num(scan['dropped_mean'])}  unlabelled {num(scan['unlabelled_mean'])}",
        f"  answered {num(scan['answered_share'], '.3f')}  "
        f"requests {num(scan['requests_mean'], '.2f')}  "
        f"yes {num(scan['yes_mean'])}  cross_chunk {scan['cross_chunk_count']}  "
        f"no_response {scan['no_response_total']}  scan errors {scan['error_count']}",
        "  `answered` is the fail-open half: an ON draw whose engine never answered has "
        "`yes: 0` exactly like a scan that found nothing, and a run with a low answered "
        "share is an A/B that measured an outage, not an arm.",
    ]
    if scan["missing_scan_count"]:
        lines.append(
            f"  no `{DJEV_SCAN_KEY}` block on {scan['missing_scan_count']} of "
            f"{scan['n_on_records']} ON records, so every mean above is over the records "
            "that carry one, and `n/a` means the record count was zero — the artifact's own "
            f"`{DJEV_SCAN_KEY}` cap is what `require_real_labels` checks, and it can be "
            "recorded while the per-query blocks are not.")
    lines += [
        "", "## What this A/B is, and what it is not",
        f"  The scan is a DECIDE ask, #1345's distinction: each candidate goes out as one "
        f"yes/no question, {SCAN_CHUNK} questions to a canvas request, ceil(N/{SCAN_CHUNK}) "
        "requests per query. It is NOT a widened rank pool — `djev.RANK_MAX_N` is 16 and "
        "`rank()` refuses past the derived canvas split, so nothing here asks the engine "
        "to order a larger pool, and scores from different canvas passes do not compare.",
        "  Every figure above is re-derived from the four artifacts this run scored, "
        "including the class-(a) `n` and its id set. No count carried from an earlier "
        "artifact, an earlier ruling or an earlier write-up is published here.",
    ]
    return "\n".join(lines) + "\n"


def publish(score: Mapping[str, Any], *, day: str, out: Path,
            verdict: str | None = None) -> dict[str, Path]:
    """Write the verdict and its machine-readable twin next to the artifacts."""
    text = verdict if verdict is not None else render_verdict(score, day=day)
    md = Path(out) if out.suffix else Path(out) / f"{LABEL_PREFIX}-{day}-verdict.md"
    js = md.with_suffix(".json")
    md.parent.mkdir(parents=True, exist_ok=True)
    md.write_text(text, encoding="utf-8")
    js.write_text(json.dumps({"day": day, "sides": list(SIDES), "on_draw_n": ON_DRAW_N,
                              **score}, indent=2, default=str), encoding="utf-8")
    return {"markdown": md, "json": js}


# ── the run ─────────────────────────────────────────────────────────────────

def run_draws(commands: Sequence[Sequence[str]], *, runner: Callable | None = None,
              cwd: Path = REPO, timeout: float = DRAW_TIMEOUT_S) -> None:
    """Take the four draws in order. A draw that fails stops the A/B: the pair it belongs
    to is gone, and three artifacts do not make a paired comparison.

    `runner` defaults to None and is resolved to `subprocess.run` HERE, at call time, never
    in the signature. A `runner: Callable = subprocess.run` default is bound once at def
    time, so a test that patches `subprocess.run` leaves the real launcher in place and the
    test's recorder unreachable — which silently turns every "launched nothing" assertion in
    `tests/test_djev_scan_ab.py` into one that cannot fail. Resolving it per call is what
    makes the recorder the very launcher production would have called, and
    `test_the_recorder_a_test_installs_is_the_launcher_the_runner_reaches` is what catches it
    if a future edit moves the default back."""
    run = runner or subprocess.run
    for cmd in commands:
        res = run(list(cmd), cwd=str(cwd), capture_output=True, text=True,
                  timeout=timeout, check=False)
        if getattr(res, "returncode", 1) != 0:
            tail = str(getattr(res, "stdout", "") or "")[-500:] + \
                str(getattr(res, "stderr", "") or "")[-500:]
            raise AbScoreError(
                f"draw {shlex.join(cmd)} exited {getattr(res, 'returncode', '?')}: {tail}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="scripts/djev_scan_ab.py",
        description="Take and score the four-draw quiet-window --djev-scan A/B (#4888's "
                    "off/off_b/on_a/on_b, labelled djevscan-<YYYYMMDD>-*)")
    p.add_argument("--dry-run", action="store_true",
                   help="print the four draw commands and exit 0 without invoking eval")
    p.add_argument("--score-only", action="store_true",
                   help="score the four artifacts already on disk for --day; takes no "
                        "draw, so the fire-gates do not apply to a read")
    p.add_argument("--day", default=None,
                   help="YYYYMMDD stamp for the labels (default: today, local)")
    p.add_argument("--baselines-dir", default=str(EVAL_BASELINES_DIR),
                   help="where the four artifacts are READ from. Default: the eval baselines "
                        "dir, which is also the ONLY place a draw is written — the child "
                        "takes no output-directory knob, so a different directory here is "
                        "only meaningful with --score-only")
    p.add_argument("--item-id", type=int, default=AB_ITEM_ID,
                   help="the item the liveness reader is asked about")
    p.add_argument("--python", default=None,
                   help="interpreter for the draw commands (default: this one)")
    p.add_argument("--timeout", type=float, default=DRAW_TIMEOUT_S,
                   help="wall clock per draw, seconds")
    p.add_argument("--out", default=None,
                   help="verdict path (default: <baselines-dir>/djevscan-<day>-verdict.md)")
    return p


def main(argv: Sequence[str] | None = None, *, runner: Callable | None = None,
         printer: Callable[[str], None] = print,
         store: Any = None) -> int:
    args = build_parser().parse_args(argv)
    day = args.day or datetime.now().strftime("%Y%m%d")
    baselines = Path(args.baselines_dir)
    commands = draw_commands(day, python=args.python)

    if args.dry_run:
        printer(f"# djev-scan paired A/B — four draws for {day}, ON pair at "
                f"--djev-scan {ON_DRAW_N}, OFF pair without the flag")
        printer(render_commands(commands))
        return EXIT_OK

    if not args.score_only and baselines.resolve() != Path(EVAL_BASELINES_DIR).resolve():
        # Refused before the fire-gates, because it is not a contention question: the child
        # composes its own filename inside the eval baselines dir, so a run reading anywhere
        # else would draw four artifacts it never looks at and then score whatever stale
        # same-labelled files that other directory happens to hold.
        printer(f"REFUSED — the A/B was not drawn. Reads are set to {baselines}, but a draw "
                f"lands only where `out_path` is composed, inside {EVAL_BASELINES_DIR} "
                "(eval/run_eval.py:3097): the child takes no output-directory flag, so this "
                "run would draw into a directory it never reads. Score a copied set with "
                "--score-only, or drop --baselines-dir.")
        return EXIT_GATE

    if not args.score_only:
        failures = gate_failures(args.item_id)
        if failures:
            printer(f"REFUSED — the A/B was not drawn. {len(failures)} fire-gate(s) "
                    "not satisfied:")
            for failure in failures:
                printer(f"  - {failure}")
            return EXIT_GATE
        try:
            run_draws(commands, runner=runner, cwd=REPO, timeout=args.timeout)
        except AbScoreError as exc:
            printer(f"DRAW FAILED — {exc}")
            return EXIT_DRAW_FAILED

    try:
        draws = load_draws(baselines, day)
        for side in SIDES:
            draws[side]["_ab_day"] = day
            draws[side]["_ab_file"] = find_artifact(baselines, label_for(day, side)).name
        score = score_draws(draws, store=store)
        verdict = render_verdict(score, day=day)
        paths = publish(score, day=day,
                        out=Path(args.out) if args.out else baselines, verdict=verdict)
    except AbScoreError as exc:
        printer(f"CANNOT SCORE — {exc}")
        return EXIT_SCORE

    printer(verdict.rstrip("\n"))
    printer(f"[info] verdict: {paths['markdown']}")
    printer(f"[info] figures: {paths['json']}")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
