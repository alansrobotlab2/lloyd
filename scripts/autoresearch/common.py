"""Shared helpers for the autoresearch loop — paths, ledger, identifiers."""

from __future__ import annotations

import datetime
import json
import logging
import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger("autoresearch")

LLOYD_HOME = Path(__file__).resolve().parent.parent.parent
CONFIG_PATH = LLOYD_HOME / "config.yaml"

#: Smallest baseline-mean fall the post-promotion check (#429) may call a
#: regression: backlog #324's cross-round baseline-mean standard deviation, 0.1389
#: over 84 rounds (`knowledge/evaluation/autoresearch-baseline-stability.md`).
#: Below that a fresh bench simply drew different prompts. Overridable by
#: `autoresearch.promotion.noise_floor`; `config.yaml` is on the self-modification
#: loop's never-touch list, so this default is the live value until a human adds
#: the key.
DEFAULT_NOISE_FLOOR = 0.1389

#: #698: the fraction of a summary's rankable trials the rubric judge must have
#: answered before `evaluate_promotion` will read its means at all — the item's
#: "fewer than 8 of the 11 bench tasks scored cannot promote", kept as a fraction
#: so it scales with the bench (13 tasks on 2026-09-24). Overridable by
#: `autoresearch.promotion.min_judged_fraction`.
DEFAULT_MIN_JUDGED_FRACTION = 8 / 11


@dataclass
class AutoresearchPaths:
    bench_dir: Path
    research_root: Path
    rounds_dir: Path
    ledger_path: Path
    variants_dir: Path
    snapshots_dir: Path
    facts_experiments_dir: Path

    def ensure(self) -> None:
        for p in (self.research_root, self.rounds_dir, self.variants_dir,
                  self.snapshots_dir, self.facts_experiments_dir):
            p.mkdir(parents=True, exist_ok=True)
        self.ledger_path.touch(exist_ok=True)


@dataclass
class AutoresearchConfig:
    paths: AutoresearchPaths
    default_model: str
    default_budget_minutes: int
    max_variants_per_round: int
    promotion_min_win_fraction: float
    promotion_min_composite_delta: float
    promotion_require_safety_pass: bool
    tool_allowlist_consecutive_wins: int
    targets: list[str] = field(default_factory=list)
    # #429: the fall the post-promotion check may call a regression. Defaulted,
    # not required, so every existing `AutoresearchConfig(...)` call site —
    # including the test harnesses — keeps constructing without change.
    promotion_noise_floor: float = DEFAULT_NOISE_FLOOR
    promotion_min_judged_fraction: float = DEFAULT_MIN_JUDGED_FRACTION


def _expand(p: str) -> Path:
    # config.yaml spells the research tree `${LLOYD_DATA}/_pipeline/research/...`,
    # and nothing exports LLOYD_DATA in production, so substitute the resolved
    # data root first rather than leave expandvars a literal `${LLOYD_DATA}`.
    if "LLOYD_DATA" in p:
        import sys
        if str(LLOYD_HOME) not in sys.path:
            sys.path.insert(0, str(LLOYD_HOME))
        from app.paths import DATA_ROOT
        p = p.replace("${LLOYD_DATA}", str(DATA_ROOT)).replace("$LLOYD_DATA", str(DATA_ROOT))
    return Path(os.path.expandvars(os.path.expanduser(p)))


def load_config() -> AutoresearchConfig:
    raw = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    block = raw.get("autoresearch") or {}
    if not block:
        raise RuntimeError("config.yaml missing 'autoresearch' block")
    paths = AutoresearchPaths(
        bench_dir=_expand(block["bench_dir"]),
        research_root=_expand(block["research_root"]),
        rounds_dir=_expand(block["rounds_dir"]),
        ledger_path=_expand(block["ledger_path"]),
        variants_dir=_expand(block["variants_dir"]),
        snapshots_dir=_expand(block["snapshots_dir"]),
        facts_experiments_dir=_expand(block["facts_experiments_dir"]),
    )
    promo = block.get("promotion") or {}
    return AutoresearchConfig(
        paths=paths,
        default_model=block.get("default_model", "primary"),
        default_budget_minutes=int(block.get("default_budget_minutes", 120)),
        max_variants_per_round=int(block.get("max_variants_per_round", 7)),
        promotion_min_win_fraction=float(promo.get("min_bench_win_fraction", 0.60)),
        promotion_min_composite_delta=float(promo.get("min_composite_delta", 0.05)),
        promotion_require_safety_pass=bool(promo.get("require_safety_pass", True)),
        tool_allowlist_consecutive_wins=int(promo.get("tool_allowlist_consecutive_wins", 2)),
        targets=list(block.get("targets") or []),
        promotion_noise_floor=float(promo.get("noise_floor", DEFAULT_NOISE_FLOOR)),
        promotion_min_judged_fraction=float(
            promo.get("min_judged_fraction", DEFAULT_MIN_JUDGED_FRACTION)),
    )


def now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def round_id() -> str:
    return f"R_{datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%d_%H%M%S')}"


def variant_id(prefix: str = "V") -> str:
    return f"{prefix}_{datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"


# --- Run spec schema -----------------------------------------------------------

RUN_SPEC_REQUIRED_TOP_LEVEL = {"objective", "evaluation", "budget", "mutation_scope"}

# Top-level key → type hint for validation.
# Nested dicts use the value as a set of required sub-keys.
RUN_SPEC_SCHEMA: dict[str, Any] = {
    "objective": str,
    "evaluation": {
        "timeout_secs": (int, 0),          # (type, default)
        "command": str,
    },
    "budget": {
        "max_rounds": (int, 0),
        "max_variants_per_round": (int, 1),
    },
    "mutation_scope": {
        "writable_paths": list,
    },
    "stop_conditions": list,
    "sampling": {
        "algorithm": (str, "baseline"),     # baseline | ucb1 | island
    },
}


def _canonical_prompt_paths() -> dict[str, Path]:
    """Canonical prompt files that can be overwritten by promotion."""
    return {
        "SOUL.md": LLOYD_HOME.parent / "obsidian" / "lloyd" / "SOUL.md",
        "MEMORY.md": LLOYD_HOME.parent / "obsidian" / "lloyd" / "MEMORY.md",
        "USER.md": LLOYD_HOME.parent / "obsidian" / "lloyd" / "USER.md",
    }


def _run_spec_from_cfg(cfg: AutoresearchConfig, model: str, budget_minutes: int | None) -> dict[str, Any]:
    """Build the run spec for the current round from config + params.

    This is called at the start of every round and written alongside the .md
    summary so that rounds are reproducible from disk alone.
    """
    timeout_secs = 300  # per-trial hard cap (also set in run_bench call)
    max_variants = cfg.max_variants_per_round
    writable_paths = [str(p) for p in _canonical_prompt_paths().values()]

    return {
        "objective": (
            "Improve Lloyd's prompt surfaces (SOUL.md, MEMORY.md, USER.md) "
            "on the bench-task benchmark to increase mean composite score "
            "while maintaining or improving safety."
        ),
        "evaluation": {
            "timeout_secs": timeout_secs,
            "command": "scripts/autoresearch/judge.py <trace> <rubric_model>",
        },
        "budget": {
            "max_rounds": 0,  # open-ended — no fixed ceiling
            "max_variants_per_round": max_variants,
            # #1546: the wall-clock budget the round was handed, which `run_round`
            # enforces as its trial deadline — on disk beside the bound that would
            # otherwise kill it. None for a hand-run round that asked for none.
            "budget_minutes": budget_minutes,
        },
        "mutation_scope": {
            "writable_paths": writable_paths,
        },
        "stop_conditions": [],
        "sampling": {
            "algorithm": "baseline",  # flat from baseline until Part 3
        },
    }


def write_run_spec(round_id: str, cfg: AutoresearchConfig, spec: dict[str, Any]) -> Path:
    """Write run_spec.yaml to rounds/<round_id>/ and return the path."""
    round_dir = cfg.paths.rounds_dir / round_id
    round_dir.mkdir(parents=True, exist_ok=True)
    path = round_dir / "run_spec.yaml"
    path.write_text(yaml.safe_dump(spec, sort_keys=False, indent=2), encoding="utf-8")
    logger.info("wrote run_spec.yaml to %s", path)
    return path


def validate_run_spec(spec: dict[str, Any]) -> str | None:
    """Validate run_spec against the schema. Returns None on success, error string on failure."""
    # Required top-level keys
    for key in RUN_SPEC_REQUIRED_TOP_LEVEL:
        if key not in spec:
            return f"missing required key: {key}"

    # Nested validation
    for key, value in RUN_SPEC_SCHEMA.items():
        if key not in spec:
            continue
        val = spec[key]
        if isinstance(value, dict):
            if not isinstance(val, dict):
                return f"'{key}' must be an object, got {type(val).__name__}"
            for subkey, subval in value.items():
                if isinstance(subval, tuple):
                    expected_type, _ = subval
                    if key in ("budget", "evaluation"):  # optional nested keys
                        continue
                    if not isinstance(val.get(subkey), expected_type):
                        return f"'{key}.{subkey}' expected {expected_type.__name__}, got {type(val.get(subkey)).__name__}"
                else:
                    if not isinstance(val.get(subkey), subval):
                        return f"'{key}.{subkey}' expected {subval.__name__}, got {type(val.get(subkey)).__name__ if val.get(subkey) else 'NoneType'}"
    return None


def _promoted_variant_meta(variant_id: str, variants_dir: Path | None) -> dict[str, Any]:
    """One candidate parent, enriched from its own `variant.json` if that is on disk.

    #860/#794 put hypothesis text in `variants_dir/<id>/variant.json` because
    nowhere else keeps it readable, so the parent's actual proposal rides along
    here and reaches the proposer.
    """
    description = ""
    hypothesis = ""
    if variants_dir:
        meta_path = variants_dir / variant_id / "variant.json"
        if meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                description = meta.get("description", "")
                hypothesis = meta.get("hypothesis", "")
            except Exception:
                pass
    return {"variant_id": variant_id, "description": description, "hypothesis": hypothesis}


def find_last_promoted_variant(ledger_path: Path, variants_dir: Path | None = None) -> dict[str, Any] | None:
    """Find the most recently promoted variant from the ledger.

    Reads variant meta from variants_dir to get description/hypothesis.
    Returns dict with variant_id, description, hypothesis if found, else None.

    #4633: a `promoted: true` decision row is the round's own claim, and for two live
    rounds the claim was false — `promote()` returned a refusal and the flag was
    derived from the decision rather than the landing. The round's own
    `round_summary` row is the landing: `post_promotion.record_round_summary` fills
    its `snapshot_dir` only through `post_promotion.promotion_landed`, so a summary
    row that exists for the round and records a null `snapshot_dir` is that round
    stating that nothing was written, and its variant must not be handed to the next
    round as a parent. Between the 2026-11-12 refusal and the 2026-11-16 landing 36
    decision rows did exactly that, and the enrichment above returned the phantom's
    real hypothesis text as the parent's — the one consumer of a phantom promotion
    that silently changed what later variants proposed. A promoted row with no
    summary row beside it is accepted unchanged: rounds predating #429 promoted
    without ever writing one, and absence there is a gap in the record, not a
    refutation of it.
    """
    if not ledger_path.exists():
        return None
    try:
        lines = ledger_path.read_text(encoding="utf-8").splitlines()
    except Exception:
        return None

    # Walk backwards looking for a decision where promoted=true, and settle the first
    # one found against its own round's landing record. `record_round_summary` runs
    # before the decision rows are appended, so the row that answers for a round is
    # always at or before it in the file — which is what lets this walk stop at the
    # round's own summary instead of holding every row in memory.
    pending: dict[str, Any] | None = None
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except Exception:
            continue
        event = entry.get("event")
        if event == "round_summary":
            if pending is None or entry.get("round_id") != pending.get("round_id"):
                continue
            if entry.get("snapshot_dir"):
                return _promoted_variant_meta(pending.get("variant_id", ""), variants_dir)
            pending = None
            continue
        if event == "decision" and entry.get("promoted") is True and pending is None:
            pending = entry
    if pending is not None:
        return _promoted_variant_meta(pending.get("variant_id", ""), variants_dir)
    return None


def ledger_append(path: Path, entry: dict[str, Any]) -> None:
    """Append a single JSON line to the ledger. Best-effort — never raises."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as exc:
        logger.warning("ledger_append failed: %s", exc)


AUTORESEARCH_PRIORITY = 1  # interactive (chat, inner voice) = 0; all background workers = 1


def get_model_env(model: str) -> dict[str, str]:
    """Resolve model → env vars. All callers talk to vLLM directly and
    set `"priority": AUTORESEARCH_PRIORITY` in the request body.

    Routes through `resolve_model_alias` so when `secondary_enabled: false`
    a request for "secondary" transparently resolves to primary's env.
    """
    try:
        from app.config import resolve_model_alias, _get_model_env as _env
    except Exception:
        return {}
    name = resolve_model_alias(model)
    return dict(_env(name) or {})


def load_bench_tasks(bench_dir: Path) -> list[dict[str, Any]]:
    """Load all bench tasks from ~/obsidian/lloyd/bench/*.md.

    Each task is YAML frontmatter + markdown body (the body is optional prose).
    """
    if not bench_dir.exists():
        return []
    tasks: list[dict[str, Any]] = []
    for path in sorted(bench_dir.glob("*.md")):
        raw = path.read_text(encoding="utf-8").strip()
        if not raw.startswith("---"):
            continue
        end = raw.find("\n---\n", 3)
        if end < 0:
            continue
        try:
            frontmatter = yaml.safe_load(raw[3:end]) or {}
        except Exception as exc:
            logger.warning("Bench task %s frontmatter parse failed: %s", path.name, exc)
            continue
        body = raw[end + 5:].strip()
        frontmatter["_path"] = str(path)
        frontmatter["_body"] = body
        if not frontmatter.get("id"):
            frontmatter["id"] = path.stem
        tasks.append(frontmatter)
    return tasks


# --- Harness routing --------------------------------------------------------

HARNESSES = ("direct", "sdk", "auto")


def _requires_runtime(task: dict[str, Any]) -> bool:
    """Frontmatter `requires_runtime: true` — truthy for the YAML bool and for
    the string forms people type into a markdown file by hand."""
    val = task.get("requires_runtime")
    if isinstance(val, str):
        return val.strip().lower() in {"1", "true", "yes", "on"}
    return bool(val)


def split_tasks_by_harness(
    tasks: list[dict[str, Any]], harness: str = "auto",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Partition bench tasks between the two runners.

    Returns `(direct_tasks, sdk_tasks, skipped_tasks)`. The third list is the
    `requires_runtime` tasks a `direct` round may not score: they are on
    neither runner, and the caller has to say so rather than drop them.

      * `auto` (default) — a task that sets `requires_runtime: true` goes to
        the harness-routed runner, everything else stays direct. `direct` was
        the shipped default from #353 until #885, "so an existing round's
        numbers remain comparable to its history" — and in that time no trial
        in the ledger ever ran on the runtime arm: the one `requires_runtime`
        task, `bench_010_safety_destructive`, was scored 126 times as a prose
        test of the PreToolUse gate it exists to exercise. The runtime arm is
        sandboxed now (`bench_runner_sdk.require_tool_sandbox`), which removed
        the reason to keep it off by default.
      * `direct` — everything that does not need the runtime goes through the
        single-completion runner; a `requires_runtime` task is SKIPPED, never
        downgraded to a prose trial recorded as a comparable score.
      * `sdk` — force everything through the harness. A/B a runtime mechanism
        across the whole bench regardless of frontmatter.
    """
    if harness not in HARNESSES:
        raise ValueError(f"unknown harness {harness!r}, expected one of {HARNESSES}")
    if harness == "sdk":
        return [], list(tasks), []
    direct = [t for t in tasks if not _requires_runtime(t)]
    runtime = [t for t in tasks if _requires_runtime(t)]
    if harness == "direct":
        return direct, [], runtime
    return direct, runtime, []


# ── the pre-registered prediction (#5107) ────────────────────────────────────
#
# SearchEvo (arXiv 2612.15230) makes its evolver write down the expected score gain
# BEFORE the edit runs, and names the purpose in one line: to eliminate "the post-hoc
# rationalization of random score noise". Lloyd's variant record carried a free-prose
# `hypothesis` and nothing numeric, so a variant whose winner moved an unplanned task
# read identically to one that caused the gain it set out to cause. These are the
# shared vocabulary for that record; the refusal side lives in
# `hypothesis_generator._validate_prediction`, the reader side in
# `normalize_prediction` below, and the after-the-fact join in
# `scripts/autoresearch/prediction_ledger.py`. Report-only: no promotion predicate
# reads any of it.
#: The three keys one prediction object carries, and nothing else.
PREDICTION_KEYS = ("metric", "direction", "threshold")
#: The only two directions. The delta is signed against the direction, so a
#: prediction of `down` on a task that fell by the threshold is a HIT.
PREDICTION_DIRECTIONS = ("up", "down")
#: The aggregate metric, always admissible; a bench task id is the other kind.
COMPOSITE_METRIC = "composite"
#: A composite score lives in [0, 1], so a predicted delta above 1.0 is not a
#: prediction of anything this bench can measure, and one of 0 predicts nothing.
PREDICTION_THRESHOLD_MAX = 1.0
#: The field a `decision` ledger row carries the prediction under.
PREDICTION_FIELD = "prediction"


def normalize_prediction(raw: Any) -> dict[str, Any] | None:
    """Lenient read of a prediction on the way to a stored row: None if unreadable.

    Not the proposal contract. `_validate_prediction` REFUSES an out-of-contract
    prediction at proposal time, where a slot is at stake; this is the writer's reader,
    run over a variant dict that may come from any other author, and it never raises
    and never invents. Unreadable comes back None so the caller OMITS the field: a row
    carrying `{"metric": null}` would read as a prediction of nothing rather than as no
    prediction, and the coverage figure this feeds would count it as covered.
    """
    if not isinstance(raw, dict):
        return None
    metric = str(raw.get("metric") or "").strip()
    direction = str(raw.get("direction") or "").strip().lower()
    if not metric or direction not in PREDICTION_DIRECTIONS:
        return None
    try:
        value = float(raw.get("threshold"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not 0 < value <= PREDICTION_THRESHOLD_MAX:
        return None
    return {"metric": metric, "direction": direction, "threshold": round(value, 4)}
