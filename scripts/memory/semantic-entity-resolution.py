#!/usr/bin/env python3
"""Semantic entity resolution — LLM-backed clustering pass.

Complements the string-based `entity-resolution-sweep.py` by catching
duplicates that string rules cannot:
- Name differs by a non-safe suffix: `Knowledge` vs `Knowledge Library`
- Name differs by a qualifier: `Idler` vs `Idler Agent` (handled by string)
  vs  `Idler` vs `Sleep Mode` (same concept, unrelated names — this catches it)
- Abbreviation vs expansion: `SDK` vs `Software Development Kit`

Pipeline:
1. Load entities (fact dirs) + existing aliases + edge graph
2. Generate candidate pairs via multiple signals:
   - Name-token Jaccard ≥ 0.4
   - Normalized stem match (shared prefix ≥ 5 chars after normalize_full)
   - Shared-neighbor count ≥ 3 in edge graph
3. Dedupe candidates (skip already-aliased pairs)
4. Per pair: LLM judgment call — "same / related / distinct" with confidence
5. Apply per verdict:
   - `same` + conf ≥ 0.85: auto-merge (dir move + edge rewrite + alias)
   - `same` + conf 0.65-0.85: alias-only (no destructive move)
   - `related` or `distinct`: skip, log
6. Write merge log + candidate log to `_pipeline/memory-graph/`

Idempotent: re-runs skip pairs already resolved (either aliased or merged).
Safe: never deletes an entity dir, only moves content; always backs up
_relationships.json and entity-aliases.json before mutation.

Usage:
    # Dry run (default) — generate candidates + judge + print plan, no mutations
    .venvs/lloyd/bin/python scripts/memory/semantic-entity-resolution.py

    # Apply
    .venvs/lloyd/bin/python scripts/memory/semantic-entity-resolution.py --apply

    # Limit LLM calls (dev / sampling)
    .venvs/lloyd/bin/python scripts/memory/semantic-entity-resolution.py --limit 50

    # Selection floor: candidates scoring below this are never judged.
    # Default 4.0 is where the weekly `--limit 2000` slice already lands;
    # 0 reopens the tail (which is 98.8 % of the pool — budget accordingly).
    .venvs/lloyd/bin/python scripts/memory/semantic-entity-resolution.py --min-score 0

    # Custom confidence thresholds
    .venvs/lloyd/bin/python scripts/memory/semantic-entity-resolution.py \\
        --merge-threshold 0.85 --alias-threshold 0.65
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import re
import shutil
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
# entity_semantic_gate lives beside this file, not under the repo root above,
# and `_definition` imports it lazily. Add the sibling dir ONCE, guarded: the
# insert used to sit inside `_definition`, one duplicate entry per call, ~4000
# a weekly run (#745).
_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(1, _HERE)
from app.paths import VAULT_FACTS_ROOT as FACTS_ROOT
from app.paths import PIPELINE_DIR  # noqa: E402

from app.kg_store import store as _kg_store  # noqa: E402
from app.entity_naming import is_ellipsis_truncated_name  # noqa: E402  (#4782)

PIPELINE_ROOT = PIPELINE_DIR / "memory-graph"
# The UTC date, like every `judged_at`/`proposed_at` written into these files.
# A naive local date named the 09-09 run's judgments `…-2026-09-08.jsonl` on a
# Pacific box, so the skill's dated success check failed on any run crossing
# local midnight (#1176). The skill checks `date -u +%F` to match.
RUN_DATE = datetime.now(timezone.utc).strftime('%Y-%m-%d')
CANDIDATE_LOG = PIPELINE_ROOT / f"semantic-entity-candidates-{RUN_DATE}.jsonl"
JUDGMENT_LOG = PIPELINE_ROOT / f"semantic-entity-judgments-{RUN_DATE}.jsonl"
PROPOSAL_LOG = PIPELINE_ROOT / f"semantic-proposals-{RUN_DATE}.jsonl"
# The accumulated record, deduped by (canonical, variant). `semantic-proposals-
# latest.jsonl` — the ONLY path the sweep reads — points at THIS file, not at one
# run's dated file. This pass is propose-only, so a proposal the sweep had not
# reached vanished whenever the next run overwrote its dated file (#744).
PROPOSAL_CUMULATIVE = PIPELINE_ROOT / "semantic-proposals-cumulative.jsonl"
PROPOSAL_LATEST = PIPELINE_ROOT / "semantic-proposals-latest.jsonl"
# Verdicts keyed on the pair plus a hash of both definitions, the same shape
# `entity_semantic_gate.SemanticGate._key` uses. This pass writes no aliases, so
# a pair stays in the pool after it is judged and every weekly run would
# re-judge what it had already settled; with this it only pays for pairs whose
# definitions actually changed.
VERDICT_CACHE = PIPELINE_ROOT / "semantic-verdicts-pairs.jsonl"

CLASSIFIER_V2 = Path(__file__).resolve().parent / "classify-relationships.py"  # this tree's, never the live one
_spec = importlib.util.spec_from_file_location("classifier_v2", str(CLASSIFIER_V2))
_v2 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_v2)

DEFAULT_ENDPOINT = _v2.DEFAULT_ENDPOINT
DEFAULT_MODEL = _v2.DEFAULT_MODEL
DEFAULT_TIMEOUT_SEC = 45

JACCARD_THRESHOLD = 0.4
STEM_MIN_CHARS = 5
SHARED_NEIGHBOR_THRESHOLD = 3
MAX_CANDIDATES_PER_ENTITY = 20  # cap fanout

# Selection floor (#879). Measured on the live store the same way a run measures
# it: 567,123 candidate pairs, of which 5,235 score ≥ 4.0 — so 98.8 % of the pool
# is tail the run must not be charged for. `--limit 2000` cut at exactly 4.0
# before the floor existed, which means the line was already being drawn, just
# not stated, and a run whose head drained would have walked into the tail. The
# floor makes it a knob and makes the remaining work countable; `--min-score 0`
# reopens the tail on purpose.
DEFAULT_MIN_SCORE = 4.0

# Name shapes that are a note filename or a date-prefixed note rather than an
# entity (#729). Measured 2026-09-11 over the pre-filter pool: 48,771 pairs
# (8.61 %) had a `.md`-suffixed side, 19,421 (3.43 %) a date-shaped one, and
# 2,348 of the 6,863 pairs above the floor (34.2 %) were one of the two —
# `out.sort` put them at the very top, so they dominated every `--limit` slice
# and 40 of the 221 proposals the sweep was handed. A fresh generation with this
# filter drops 50,547 such pairs and yields 0. #537 attacks the same shapes on
# the write side; this is the read-side triage that stops paying for them
# meanwhile.
MD_SUFFIX = ".md"
DATE_NAME_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}")

# Merge guards — if violated, downgrade proposed merge to alias-only.
# Rationale: LLM at conf ≥ 0.85 tends to conflate specific task instances with
# parent concepts, or SDK/component with parent project. Safer to alias than
# destructively merge a high-value entity.
MERGE_VARIANT_MAX_FACTS = 3          # smaller side must have ≤ this many facts
MERGE_VARIANT_MAX_DEGREE = 15        # smaller side must have ≤ this many edges
MERGE_COMBINED_FACTS_CAP = 25        # combined facts total above this → alias only
TASK_NUMBER_PATTERN = re.compile(
    r"#\d+|Task\s*\d+|\b(task|issue|backlog|run|session|ticket|item)[-_\s]?\d+\b",
    re.IGNORECASE,
)
# Timestamped session IDs (session_20260331_130709, run_YYYYMMDD_HHMMSS)
ID_PATTERN = re.compile(r"\d{8}[T_]\d{4,}", re.IGNORECASE)
# Possessive/descriptive artifact names that shouldn't merge into a person/project entity
ARTIFACT_PATTERN = re.compile(r"'s\s|'s\b", re.IGNORECASE)
# Role nouns a suffixed instance hangs off a bare concept (#1175): `Browser` vs
# `Browser Tool`, `OpenClaw Cron` vs `OpenClaw Cron System`, `alfie_vr` vs
# `Alfie VR System`. A `same` verdict at merge confidence on such a pair is the
# conflation this guard list exists for even with no task number and no
# possessive in either name: one row is a recurring system, the other one of
# its task instances. `pick_canonical` breaks a facts+degree tie on the SHORTER
# name, so a merge here silently adopts whichever row happens to be terser —
# usually the bare concept absorbing the instance, and the reverse whenever the
# instance row carries more facts.
# Measured on the 2026-09-16 run's own proposals (183 merge rows): 39 (21 %)
# have this shape with `guard_reason: null`; 6 of those carry a role noun on the
# short side as well and are genuine aliases (`Tool MCP` vs `Tool MCP Service`),
# so 33 are guardable. Reproduced on 2026-09-08 at 41 of 156 (26 %).
MERGE_ROLE_TOKENS = {
    "system", "service", "agent", "sdk", "pipeline", "task", "loop", "app",
    "tool", "toolkit", "framework", "module", "component", "version",
}

# Release-suffix words that mean "this name is a edition of the other one"
# (#1894). Deliberately NOT a downgrade list — see `name_shape_review_flag`.
# `alpha`/`beta`/`rc` are absent on purpose: they are stage words riding on a
# project's own name rather than identifiers of a release, and `Voice Mode` vs
# `Voice Mode Alpha` is the non-fire example #1175 clause 4 pins.
MERGE_RELEASE_CODA_TOKENS = {
    "vl", "lm", "plus", "pro", "max", "ultra", "mini", "lite", "turbo",
}
# Roman numerals up to the range a product line actually reaches.
MERGE_ROMAN_NUMERALS = {
    "i", "ii", "iii", "iv", "v", "vi", "vii", "viii", "ix", "x",
}
# A bare number (`Mythos 5`, `ISO 13849-1`) or an explicit version marker
# (`Parakeet v3`). `name_tokens` already splits on `-`, `_` and `.`, so
# `Mamba-1` leaves `1` and `v3` arrives whole.
VERSION_TOKEN_PATTERN = re.compile(r"(?:\d+|v\d+)", re.IGNORECASE)
# The two spellings of ONE release, for the comparison in `release_tokens`
# (#4269): `v3` and `3` are the same release written by two authors, so a raw
# set comparison would call `Depth Anything 3` / `Depth Anything V3` a version
# disagreement. Only a `v` GLUED to digits reduces — the roman numerals `v` and
# `vi` in `MERGE_ROMAN_NUMERALS` are release tokens too and are not the numbers
# five and six, and folding them would be the very conflation this reads for.
V_PREFIXED_NUMBER = re.compile(r"v(\d+)", re.IGNORECASE)
# Codas `name_tokens` cannot see at all: `[a-z0-9]+` makes `BrowseComp+` and
# `BrowseComp` tokenize identically, so the release marker in these two rows
# lives only in the raw text and needs its own scan. `-` and `_` are NOT here —
# they are separators the rest of this file crosses on purpose (`alfie_vr` vs
# `Alfie VR System`, #1175), and reading one as a version would flag half the
# hyphenated vocabulary.
RELEASE_SYMBOL_CHARS = set("+∞")
# A trailing `(<digits>)` is a man-page section (`fanotify(7)`, `auditctl(8)`): it
# says where a page lives in the manual, never which release a thing is (#4568).
# `name_tokens` drops the parentheses, so the section would otherwise arrive as a
# bare number and read as `fanotify` version 7. It is decided from the RAW name
# and stripped before either release reading, so `is_release_token("5")` stays
# True for `Mythos 5`, and both the containment and the disagreement shapes lose it.
MAN_SECTION_SUFFIX = re.compile(r"\s*\(\d+\)\s*$")
# The role→product class: `orchestrator` vs `Orchestrator AI`. Declined, by
# the owed-check ruling on #1894 (2026-10-01, recorded by #1991): the flag
# class is not widened to it. Measured on the committed witness
# (`backlog/data/semantic-proposals-2026-09-30.jsonl` in the vault), the
# containment-remainder class adds 15 merge-action rows of which 13 are the
# same referent (`Voyage` / `Voyage AI`), and a label wrong 13 times out of 15
# trains a reviewer to ignore the column. So an expansion whose extra token is
# one of these words is declined rather than flagged.
NAME_EXPANSION_PRODUCT_SUFFIXES = {
    "ai", "inc", "io", "co", "labs", "tech", "cloud", "hub",
}
# Flag names, as they land in `review_flag` on a proposal row.
REVIEW_FLAG_VERSION_SUFFIX = "version_suffix_mismatch"
REVIEW_FLAG_BARE_NAME = "bare_name_expansion"

# Stopwords in entity names — skip during tokenization for Jaccard
NAME_STOPWORDS = {
    "the", "a", "an", "of", "for", "to", "in", "on", "by", "and", "or",
    "system", "service", "pipeline", "app", "tool", "task", "loop",
    "agent", "sdk",
}


# ---------------------------------------------------------------------------
# Normalization & candidate generation
# ---------------------------------------------------------------------------


def normalize_full(name: str) -> str:
    """Aggressive: lowercase + strip punct/whitespace/separators."""
    return re.sub(r"[-_./\s]+", "", name.lower())


def tokenize(name: str) -> set[str]:
    """Tokens for Jaccard — splits on non-alpha, drops stopwords and short tokens."""
    toks = re.findall(r"[a-z0-9]+", name.lower())
    return {t for t in toks if len(t) > 2 and t not in NAME_STOPWORDS}


def token_jaccard(a: str, b: str) -> float:
    ta, tb = tokenize(a), tokenize(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def shares_stem(a: str, b: str, min_chars: int = STEM_MIN_CHARS) -> bool:
    """Do normalized names share a prefix of at least min_chars?"""
    na, nb = normalize_full(a), normalize_full(b)
    if len(na) < min_chars or len(nb) < min_chars:
        return False
    # Either one contains the other's first min_chars
    return na.startswith(nb[:min_chars]) or nb.startswith(na[:min_chars])


def is_artifact_name(name: str) -> bool:
    """Is this 'entity' actually a note filename or a date-prefixed note?

    Extraction writes an entity for the note it came from, so the store holds
    both `knowledge-library` and `knowledge-library.md`, and both
    `2026-09-08-daily-note` and its sibling. A pair of those is not a duplicate
    claim about the world — it is one thing and a rendering of it — so judging
    it is a wasted LLM call and merging it is a wrong alias.
    """
    n = (name or "").strip()
    return n.endswith(MD_SUFFIX) or bool(DATE_NAME_PATTERN.match(n))


def is_artifact_pair(a: str, b: str) -> bool:
    """Either side artifact-shaped → drop at generation, before any LLM call.

    Dropping on EITHER side (not only the exact `X` vs `X.md` shape) is what the
    acceptance check measures, and it is the honest rule: an entity whose name is
    a filename should not be in a resolution pool at all.
    """
    return is_artifact_name(a) or is_artifact_name(b)


# ---------------------------------------------------------------------------
# Data loading
# ---------------------------------------------------------------------------


def list_entities() -> list[str]:
    """All directories under facts/ that are entity stores."""
    return sorted(
        d.name for d in FACTS_ROOT.iterdir()
        if d.is_dir() and not d.name.startswith("_")
    )


def load_aliases() -> dict[str, str]:
    """Lowercased surface → canonical, from the store. Read-only: this pass
    proposes, the sweep merges (see the skill; `--apply` retired 2026-09-04)."""
    return _kg_store().aliases.all_lower()


def load_graph() -> dict:
    return {"edges": _kg_store().edges.all()}


def build_neighbors(graph: dict) -> dict[str, set[str]]:
    """entity -> set of its graph neighbors (across active edges)."""
    n: dict[str, set[str]] = defaultdict(set)
    for e in graph["edges"]:
        if e.get("expired_at"):
            continue
        src, tgt = e.get("source"), e.get("target")
        if src and tgt and src != tgt:
            n[src].add(tgt)
            n[tgt].add(src)
    return n


def entity_degree(entity: str, neighbors: dict[str, set[str]]) -> int:
    return len(neighbors.get(entity, ()))


def count_facts(entity: str) -> int:
    d = FACTS_ROOT / entity
    if not d.exists():
        return 0
    return sum(1 for _ in d.glob("*.md"))


def load_fact_snippets(entity: str, max_chars: int = 500) -> str:
    """Concatenate first few fact files for context."""
    d = FACTS_ROOT / entity
    if not d.exists():
        return ""
    pieces = []
    total = 0
    for f in sorted(d.glob("*.md"))[:3]:
        try:
            txt = f.read_text("utf-8").strip()
        except Exception:
            continue
        if not txt:
            continue
        # Strip YAML frontmatter if present
        if txt.startswith("---"):
            end = txt.find("\n---", 3)
            if end > 0:
                txt = txt[end + 4:].strip()
        snippet = txt[: max_chars - total]
        pieces.append(f"[{f.name}]\n{snippet}")
        total += len(snippet) + 20
        if total >= max_chars:
            break
    return "\n\n".join(pieces)


# ---------------------------------------------------------------------------
# Candidate generation
# ---------------------------------------------------------------------------


def generate_candidates(
    entities: list[str],
    aliases: dict[str, str],
    neighbors: dict[str, set[str]],
) -> list[dict]:
    """Return candidate pairs with signal scores."""
    # Build alias resolution map
    alias_canonical = {k.lower(): v for k, v in aliases.items()}

    def already_aliased(a: str, b: str) -> bool:
        # Same canonical via table?
        ca = aliases.get(a) or aliases.get(a.lower()) or a
        cb = aliases.get(b) or aliases.get(b.lower()) or b
        return ca == cb

    # Bucketize by normalize_full prefix (5 chars) — only compare entities
    # within same prefix bucket OR with shared neighbors.
    buckets: dict[str, list[str]] = defaultdict(list)
    for e in entities:
        nf = normalize_full(e)
        if len(nf) >= STEM_MIN_CHARS:
            buckets[nf[:STEM_MIN_CHARS]].append(e)

    # Build inverse: entity → buckets it belongs to (first 5, first 6 chars)
    pair_keys: set[tuple[str, str]] = set()
    for bucket_ents in buckets.values():
        if len(bucket_ents) < 2:
            continue
        for i, a in enumerate(bucket_ents):
            for b in bucket_ents[i + 1:]:
                pair_keys.add((min(a, b), max(a, b)))

    # Shared-neighbor candidates: any pair sharing ≥ threshold neighbors
    # To keep O(|E|), iterate edges and count pair-co-occurrence per shared third
    cooccur: dict[tuple[str, str], int] = defaultdict(int)
    for third, nset in neighbors.items():
        ents = sorted(nset)
        # cap — don't explode on high-degree entities
        if len(ents) > 40:
            continue
        for i, a in enumerate(ents):
            for b in ents[i + 1:]:
                cooccur[(a, b)] += 1
    for pair, count in cooccur.items():
        if count >= SHARED_NEIGHBOR_THRESHOLD:
            pair_keys.add(pair)

    # Score each pair
    out = []
    dropped_artifacts = 0
    for (a, b) in pair_keys:
        if already_aliased(a, b):
            continue
        if a == b:
            continue
        # #729: artifact name shapes are dropped HERE, not judged. They also used
        # to sort to the very top (a `.md` twin is a near-perfect Jaccard match),
        # which is how they came to dominate every `--limit` slice.
        if is_artifact_pair(a, b):
            dropped_artifacts += 1
            continue
        jacc = token_jaccard(a, b)
        stem = shares_stem(a, b)
        shared = len(neighbors.get(a, set()) & neighbors.get(b, set()))

        # Require at least one strong signal
        strong = (jacc >= JACCARD_THRESHOLD) or stem or (shared >= SHARED_NEIGHBOR_THRESHOLD)
        if not strong:
            continue

        # Score for ordering — higher = more likely duplicate
        score = jacc * 3.0 + (1.0 if stem else 0.0) + min(shared, 10) * 0.3

        out.append({
            "a": a,
            "b": b,
            "jaccard": round(jacc, 3),
            "shares_stem": stem,
            "shared_neighbors": shared,
            "score": round(score, 3),
            "deg_a": entity_degree(a, neighbors),
            "deg_b": entity_degree(b, neighbors),
            "facts_a": count_facts(a),
            "facts_b": count_facts(b),
        })

    out.sort(key=lambda x: -x["score"])
    if dropped_artifacts:
        print(f"[info] dropped {dropped_artifacts} artifact-shaped pair(s) "
              f"({MD_SUFFIX}-suffixed or date-named) before the judge")
    return out


def select_candidates(
    candidates: list[dict],
    min_score: float = DEFAULT_MIN_SCORE,
    limit: int | None = None,
    cache: dict[str, dict] | None = None,
    served: list[tuple[dict, str]] | None = None,
) -> tuple[list[dict], int, int]:
    """What this run may judge, and how much eligible work is left.

    Four rules, all applied BEFORE the budget is spent, so that `--limit N` buys
    N NEW judgments:

    - the score floor — `--min-score`, default 4.0;
    - the artifact-name filter, re-applied here. Generation already drops those
      pairs, but `--from-candidates` loads a file written by an older run, and
      re-judging a stale pool is exactly how the budget goes back to being spent
      on `.md` twins.
    - the stale-key reuse, `reusable_verdict`: a pair whose key has moved only
      because a definition was reworded, and whose stored verdict is `related`
      or `distinct`, is served here and never reaches the judge. It goes through
      `cached_skipped`, so it neither charges the budget nor counts as backlog,
      and the caller gets the record to append plus the miss class in `served`
      (#5248). Screening it here rather than in the loop is what keeps the
      budget promise: 922 such pairs on 2026-12-16 would otherwise have eaten
      every slot of a `--limit` slice and the run would have judged nothing new.
    - the verdict cache, consulted *during* selection whenever a `limit` is set —
      `cache` is the loaded cache, or `None` for an empty one. It used to be
      consulted only inside the judgment loop, where a hit `continue`d while still
      occupying one of the N slots, so every already-judged pair at the head of the
      pool consumed budget, the slice never advanced, and the backlog drained at the
      rate definitions happened to change rather than at the rate the limit claims
      (#535).

    Returns `(selected, above_floor_total, cached_skipped)`. Eligible pairs left
    for later runs is `above_floor_total - len(selected) - cached_skipped`:
    `cached_skipped` comes off because those pairs are already judged, not still
    queued. Each selected pair carries the `_cache_key` computed here, so the
    judgment loop never reads either definition a second time.

    A caller that passes a `served` list gets `(record, miss_reason)` appended
    to it for every pair the stale-key rule served — the judgment record to
    write and the `attribute_miss` class it would have been charged as. That
    list, plus what the loop serves itself, is the run's
    `reused_definition_changed` figure; nothing else counts it, so the number
    cannot be double-counted or missed.

    With no `limit` the cache is not consulted while selecting: there is no budget
    to protect, and dropping cached pairs from an unlimited slice would silently
    remove their verdicts from this run's proposal record. The stale-key reuse then
    happens inside the judgment loop instead, which is why both paths call the one
    predicate `reusable_verdict` rather than each carrying its own rule.
    """
    eligible = [c for c in candidates
                if float(c.get("score", 0.0)) >= min_score
                and not is_artifact_pair(str(c.get("a") or ""), str(c.get("b") or ""))]
    if not limit:
        return eligible, len(eligible), 0

    cache = cache or {}  # one path whether a cache was supplied or not
    by_pair = verdicts_by_pair(cache)  # what a key miss is attributed and served against
    served_out: list[tuple[dict, str]] = [] if served is None else served
    read_definition = _definition  # resolved per call, so a caller can stub it
    memo: dict[str, str] = {}

    def _def(name: str) -> str:
        # One definition read per entity, not per pair: a definition is a file
        # read, and the same names recur all the way down the list. Measured
        # 2026-09-15T23:20Z over the live 2026-09-08 pool: the 2,580 pairs a
        # `--limit 2000` selection walks (2,000 new + 580 cached) name 1,643
        # distinct entities, so this memo costs 1,643 reads where one per pair
        # side costs 5,160. Re-measure by counting `_definition` calls across
        # one selection — against the LIVE facts root. `app.paths` resolves
        # VAULT_FACTS_ROOT through LLOYD_DATA, which the gate and conftest point
        # at a scratch root with no facts in it; there every definition is ""
        # and the count is a count of nothing.
        if name not in memo:
            memo[name] = read_definition(name)
        return memo[name]

    selected: list[dict] = []
    taken_keys: set[str] = set()
    cached_skipped = 0
    for cand in eligible:
        if len(selected) >= limit:
            break
        a, b = str(cand.get("a") or ""), str(cand.get("b") or "")
        da, db = _def(a), _def(b)
        key = _cache_key(a, b, da, db)
        if key in cache or key in taken_keys:
            # `taken_keys` covers a pool that names the same pair twice, which is
            # likewise not new work (the 2026-09-08 pool has 0 such rows).
            cached_skipped += 1
            continue
        hash_a, hash_b = definition_hash(da), definition_hash(db)
        prior = by_pair.get(frozenset((a, b)))
        stale = reusable_verdict(prior, a, b, hash_a, hash_b)
        if stale is not None:
            # Served, not queued: an abstention verdict is already in hand, so
            # the pair is neither budget nor backlog. Same one predicate the
            # judgment loop applies, so the two cannot disagree about who is
            # free (#5248).
            cached_skipped += 1
            served_out.append((served_record(cand, stale),
                               attribute_miss(prior, a, b, hash_a, hash_b)))
            continue
        taken_keys.add(key)
        selected.append({**cand, "_cache_key": key})
    return selected, len(eligible), cached_skipped


def above_floor_remaining(above_floor_total: int | None, selected: int,
                          cached_skipped: int = 0) -> int | None:
    """Eligible pairs still queued after this run, or None when there was no pool.

    `None` is a replay, which never touches the pool: the summary prints that as
    `unknown` instead of inventing a backlog (#730). `cached_skipped` is not
    backlog — the verdict cache already holds those pairs — so it comes off here
    as well as out of `from_cache` (#535).
    """
    if above_floor_total is None:
        return None
    return max(above_floor_total - selected - cached_skipped, 0)


def run_summary(newly_judged: int, from_cache: int, above_floor_total: int | None,
                selected: int, min_score: float, cached_skipped: int = 0,
                compact: dict | None = None,
                reused_definition_changed: int = 0) -> str:
    """One line: judged newly, judged free from cache, and eligible pairs left.

    Without the third number a run read as an unbounded backlog over a
    566,170-pair pool when what is actually left is a countable set just above
    the floor (#730). `None` means the run had no pool to measure — `--replay`.
    `cached_skipped` is the count of pairs selection passed over as already
    judged, or as a pair the pool named twice (#535): they are served from cache,
    so `from_cache` includes them, and they are not backlog, so the remainder
    subtracts them. `compact` is `compact_verdict_cache`'s result, so the
    store's real size is on the same line as the cache hit rate it explains
    (#746); `None` on a replay, which judges nothing and compacts nothing.
    `reused_definition_changed` is the part of `from_cache` that was served from
    a record whose definition has since moved (#5248) — the recall this run bought
    with, and the figure the weekly report is judged on. It is printed at zero too:
    a number that vanishes when it is zero cannot be told from a missing feature.
    """
    remaining = above_floor_remaining(above_floor_total, selected, cached_skipped)
    line = (f"[summary] newly_judged={newly_judged} from_cache={from_cache} "
            f"above_floor_remaining={'unknown' if remaining is None else remaining} "
            f"(min_score={min_score}) "
            f"reused_definition_changed={reused_definition_changed}")
    if compact is not None:
        line += f" compact: kept {compact['kept']} dropped {compact['dropped']}"
    return line


def report_selection(above_floor_total: int, selected: int, cached_skipped: int,
                     limit: int | None, min_score: float) -> None:
    """The slice line: what was eligible, what this run will pay for, what it skipped.

    With `--limit` the line has to count UNcached pairs, since that is what the
    budget bought. `limited to first N candidates` over a list that had already
    been judged could not tell a new pair from a spent one, which is what hid
    #535: the run printed a full slice and bought 1,420 judgments with a
    2,000-judgment budget.
    """
    if limit:
        print(f"[info] {above_floor_total} candidates at or above min_score={min_score}; "
              f"limited to first {selected} uncached candidates (--limit {limit} = new "
              f"judgments; {cached_skipped} already-judged-or-duplicate pairs "
              f"skipped, not charged to the budget)")
    else:
        print(f"[info] {above_floor_total} of them at or above min_score={min_score}; "
              f"judging {selected} of those")


# ---------------------------------------------------------------------------
# LLM judgment
# ---------------------------------------------------------------------------


SYSTEM_PROMPT = (
    "You are a precise entity-resolution judge. Given two entity names and "
    "their stored facts, decide whether they refer to the SAME real-world "
    "entity, are RELATED but distinct, or are DISTINCT. Respond with JSON only."
)

USER_PROMPT = """Two entities from a knowledge graph. Decide whether they refer to the same real thing.

ENTITY A: {a}
Facts (A):
{facts_a}

ENTITY B: {b}
Facts (B):
{facts_b}

Graph signals:
  - shared neighbors: {shared}
  - name Jaccard: {jaccard}
  - shares stem: {stem}

Guidance:
- SAME: the two names refer to the same real entity (e.g., "Knowledge" and "Knowledge Library" when both describe the same library)
- RELATED: they are connected but distinct (e.g., "Claude" the model vs "Claude Code" the CLI)
- DISTINCT: unrelated things that happen to share tokens (e.g., "Research Agent" vs "Research Library")

Respond with strict JSON:
{{"verdict": "same" | "related" | "distinct", "confidence": 0.0-1.0, "reason": "one sentence citing concrete evidence"}}
"""


def _definition(entity: str) -> str:
    """The entity's own definition line, or its first facts as a stand-in."""
    try:
        import entity_semantic_gate
        return entity_semantic_gate.entity_definition(entity, FACTS_ROOT) or ""
    except Exception:
        return load_fact_snippets(entity, 300)


# The definition line comes from `<entity>-overview.md`, which the nightly
# extractor rewrites; keyed on the raw text, 0 of 40 verdicts written on
# 2026-09-23 still matched their key a day later (#728). Case, spacing and the
# long tail of the line are what the rewrite churns, so the key sees none of
# them; a substantively different definition still moves it.
DEFINITION_KEY_CHARS = 200


def canonical_definition(text: str) -> str:
    """The part of a definition the verdict-cache key is allowed to see."""
    return " ".join((text or "").lower().split())[:DEFINITION_KEY_CHARS]


def definition_hash(text: str) -> str:
    """Short hash of the canonical definition, stored on the verdict record so
    a later miss can say which side's definition moved."""
    return hashlib.sha256(canonical_definition(text).encode("utf-8")).hexdigest()[:8]


def _cache_key(a: str, b: str, da: str, db: str) -> str:
    """Pair + canonical definitions. Re-judged only when a definition changes."""
    lo, hi = sorted((a, b))
    da, db = (da, db) if lo == a else (db, da)
    da, db = canonical_definition(da), canonical_definition(db)
    return hashlib.sha256(f"{lo}\x00{hi}\x00{da}\x00{db}".encode("utf-8")).hexdigest()[:32]


def verdicts_by_pair(cache: dict[str, dict]) -> dict[frozenset, dict]:
    """The newest record per name pair, whatever its key — what a key miss is
    attributed against."""
    by_pair: dict[frozenset, dict] = {}
    for rec in cache.values():
        if rec.get("a") and rec.get("b"):
            by_pair[frozenset((rec["a"], rec["b"]))] = rec
    return by_pair


def attribute_miss(prior: dict | None, a: str, b: str, hash_a: str, hash_b: str) -> str:
    """Why a pair is being judged again.

    `new_pair` — never judged; `pre_728_record` — judged under the raw-text
    key, which carried no hashes; otherwise which definition(s) changed.
    A `reworded` verdict cannot arise: a rewording the canonical form absorbs
    is a cache hit, so it never reaches this function.
    """
    if prior is None:
        return "new_pair"
    prior_hashes = {prior.get("a"): prior.get("def_a"), prior.get("b"): prior.get("def_b")}
    if not (prior_hashes.get(a) and prior_hashes.get(b)):
        return "pre_728_record"
    changed = [name for name, now in ((a, hash_a), (b, hash_b)) if prior_hashes[name] != now]
    if len(changed) == 2:
        return "both_changed"
    return "a_changed" if changed == [a] else "b_changed"


#: The two verdicts that may be served from a record whose definition has since
#: moved. Measured over the 922 definition-churn misses of the 2026-12-16 run:
#: the stored verdict was `related` 621 times, `distinct` 223 and `same` 78 — and
#: only `same` can ever reach a proposal row, so re-judging the other 844 bought
#: a rewording and nothing else (84 % of that run's 1,113 calls, #5248).
REUSABLE_VERDICTS = frozenset({"related", "distinct"})


def reusable_verdict(prior: dict | None, a: str, b: str,
                     hash_a: str, hash_b: str) -> dict | None:
    """The prior record a key miss may be served from without an LLM call.

    Three conditions, all required:

    - The pair holds a prior verdict and it is one of `REUSABLE_VERDICTS`. A
      stored `same` is NEVER served: it is the only verdict that can produce a
      merge, so a definition that moved under it goes back to the judge queue —
      that re-examination is the thing #728's key existed to buy, and it is the
      78 of 922 this change deliberately still pays for.
    - The record carries both definition hashes. A pre-#728 record carries
      none, and with no hashes there is no evidence the definition did NOT move.
    - A hash actually differs. Under identical hashes a differing key cannot
      happen for a real pair (the key hashes the same canonical text); when the
      hashes agree the pair is an ordinary cache hit, not a reuse, and must not
      be counted as one.

    Returns the record to serve, or None when the pair must be judged.
    """
    if prior is None:
        return None
    if str(prior.get("verdict") or "") not in REUSABLE_VERDICTS:
        return None
    prior_hashes = {prior.get("a"): prior.get("def_a"), prior.get("b"): prior.get("def_b")}
    if not (prior_hashes.get(a) and prior_hashes.get(b)):
        return None
    if prior_hashes[a] == hash_a and prior_hashes[b] == hash_b:
        return None
    return prior


def served_record(pair: dict, prior: dict) -> dict:
    """The judgment record for a pair served from a stale-key verdict.

    Shaped like the record an ordinary cache hit writes (`cached: True`) plus
    `reused_definition_changed: True`, so the two kinds of free verdict stay
    tellable apart in the same file. The stored `key` is dropped — it is the key
    that no longer matches, which is the whole reason this is a reuse.
    """
    rec = {**pair, **{k: v for k, v in prior.items() if k != "key"},
           "cached": True, "reused_definition_changed": True}
    rec.pop("_cache_key", None)
    return rec


def definition_churn_report(candidates: list[dict], cache: dict[str, dict],
                            min_score: float = DEFAULT_MIN_SCORE) -> dict:
    """Offline: of the pairs at or above the floor, what would a run pay for?

    The pair-level split comes from `attribute_miss` over REAL definition
    hashes. `attribute_miss` tests `prior_hashes[name] != now`, so handing it
    empty strings makes `a_changed` and `b_changed` unreachable and the split
    collapses into `both_changed` — which is how the block published on
    2026-12-16 came to quote a split it could not print (#5248).

    `judge` is what costs a call; `reused` is what `reusable_verdict` serves
    instead. Nothing here calls the judge, and nothing reads the live cache
    unless handed it: point `cache` at the run's pre-compaction `.bak` and the
    reading outlives the run that consumed it.
    """
    by_pair = verdicts_by_pair(cache)
    judge: Counter[str] = Counter()
    reused: Counter[str] = Counter()
    head = hits = artifacts = 0
    for cand in candidates:
        a, b = str(cand.get("a") or ""), str(cand.get("b") or "")
        if float(cand.get("score", 0.0)) < min_score:
            continue
        head += 1
        if is_artifact_pair(a, b):
            # The same filter selection applies, so this report says what a run
            # would actually be charged, not what the pool nominally contains.
            artifacts += 1
            continue
        da, db = _definition(a), _definition(b)
        hash_a, hash_b = definition_hash(da), definition_hash(db)
        if _cache_key(a, b, da, db) in cache:
            hits += 1
            continue
        prior = by_pair.get(frozenset((a, b)))
        reason = attribute_miss(prior, a, b, hash_a, hash_b)
        target = reused if reusable_verdict(prior, a, b, hash_a, hash_b) else judge
        target[reason] += 1
    return {"head": head, "artifacts": artifacts, "cache_hit": hits,
            "judge": dict(judge), "reused": dict(reused),
            "judge_total": sum(judge.values()), "reused_total": sum(reused.values())}


def report_definition_churn(candidates: list[dict], cache: dict[str, dict],
                            cache_path: Path, min_score: float) -> dict:
    """Print `definition_churn_report` over one named cache file. See it there."""
    r = definition_churn_report(candidates, cache, min_score)
    print(f"[miss-report] {cache_path}: {len(cache)} verdict records")
    print(f"[miss-report] {r['head']} candidates at or above min_score={min_score} "
          f"({r['artifacts']} artifact-named, not judged); {r['cache_hit']} exact-key hits")
    print(f"[miss-report] would judge {r['judge_total']}: {r['judge']}")
    print(f"[miss-report] reused across a definition change {r['reused_total']}: {r['reused']}")
    return r


def load_verdict_cache(path: Path = VERDICT_CACHE) -> dict[str, dict]:
    cache: dict[str, dict] = {}
    if not path.exists():
        return cache
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
            if rec.get("key"):
                cache[rec["key"]] = rec
        except json.JSONDecodeError:
            continue
    return cache


#: The eight per-pair numbers `select_candidates` computes for a pair, which are
#: also the eight the judge was shown before it ruled. #4876 stores them on the
#: verdict row under `feats`. The names are duplicated, not imported, from
#: `scripts/memory/eval_merge_matcher.py` (that side cannot import this file: the
#: module name has hyphens), and `tests/test_semantic_verdict_features.py` pins the
#: two tuples against each other so they cannot drift apart silently.
PAIR_FEATURE_KEYS = ("jaccard", "shares_stem", "shared_neighbors",
                     "deg_a", "deg_b", "facts_a", "facts_b", "score")


def pair_feature_vector(pair: dict) -> dict | None:
    """The pair's feature vector in `PAIR_FEATURE_KEYS` order, or None.

    None means the candidate row did not carry every key, and then NO `feats` is
    written rather than a partial one: the eval's reader refuses an incomplete
    vector and falls back to the dated-log join, which is the honest outcome. A
    partial vector stored as if it were complete would let a missing `deg_b` score
    as a zero.
    """
    if not all(k in pair for k in PAIR_FEATURE_KEYS):
        return None
    return {k: pair[k] for k in PAIR_FEATURE_KEYS}


def append_verdict(rec: dict, path: Path = VERDICT_CACHE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")


#: How many `.bak` files a rewrite this module owns keeps. One name, because the
#: verdict cache compactor and the durable proposal record back up with the same two
#: steps and must not drift to two different depths while pretending to be one
#: discipline (#4063).
VERDICT_CACHE_KEEP_BACKUPS = 5


def _sweep_prune_old_backups():
    """The sweep's `prune_old_backups`, loaded on demand (hyphenated filename).

    One definition of the `.bak` discipline, not a second copy of it. Loaded
    only when a compaction has written a backup, so the weekly run does not
    import the sweep (and its store) just to judge pairs.
    """
    path = Path(__file__).resolve().parent / "entity-resolution-sweep.py"
    spec = importlib.util.spec_from_file_location("entity_resolution_sweep", str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.prune_old_backups


def compact_verdict_cache(path: Path = VERDICT_CACHE,
                          keep: int = VERDICT_CACHE_KEEP_BACKUPS) -> dict:
    """Rewrite the verdict cache keeping the newest row per unordered pair (#746).

    `append_verdict` only ever appends and `load_verdict_cache` reads the whole
    file, so since #535 made the slice advance the store grew by up to
    `--limit` rows a week with nothing giving space back — and a pair whose
    definition changed was appended again under a new key while the row under
    the old key stayed forever. The file is append-only, so file order is
    judgment order and the LAST row for a pair is the newest; the kept rows are
    written back in their original order, which keeps that true across
    compactions.

    Keyed on the pair, never on the definition hash: #728 (a key that hashes
    rewritten prose) is open, and a compaction that dropped rows whose
    recomputed key no longer matched would delete verdicts that are only stale
    because of that churn. A row that no key can ever hit again is dropped only
    when a newer verdict for the same pair exists. Called once at the end of a
    real run, never from the read path — a loader must not rewrite its input.

    A rewrite copies the file to `<name>.<stamp>.bak` first and prunes to
    `keep` backups the way the sweep does; nothing to drop means nothing is
    rewritten and no backup is taken. Returns ``{"kept", "dropped", "backup"}``.
    """
    if not path.exists():
        return {"kept": 0, "dropped": 0, "backup": None}
    rows: list[tuple[str, dict]] = []
    unreadable = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            unreadable += 1
            continue
        if not (isinstance(rec, dict) and rec.get("key") and rec.get("a") and rec.get("b")):
            unreadable += 1
            continue
        rows.append((line, rec))
    newest: dict[frozenset, int] = {}
    for i, (_line, rec) in enumerate(rows):
        newest[frozenset((rec["a"], rec["b"]))] = i
    survivors = set(newest.values())
    dropped = (len(rows) - len(survivors)) + unreadable
    if dropped == 0:
        return {"kept": len(rows), "dropped": 0, "backup": None}
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = path.with_name(f"{path.name}.{stamp}.bak")
    shutil.copy2(path, backup)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("".join(line + "\n" for i, (line, _rec) in enumerate(rows)
                           if i in survivors), encoding="utf-8")
    tmp.replace(path)
    _sweep_prune_old_backups()(path, keep=keep)
    return {"kept": len(survivors), "dropped": dropped, "backup": backup}


def judge_pair(pair: dict, endpoint: str, model: str, timeout: int) -> dict | None:
    facts_a = load_fact_snippets(pair["a"], 500) or "(no facts)"
    facts_b = load_fact_snippets(pair["b"], 500) or "(no facts)"
    prompt = USER_PROMPT.format(
        a=pair["a"], b=pair["b"],
        facts_a=facts_a, facts_b=facts_b,
        shared=pair["shared_neighbors"],
        jaccard=pair["jaccard"],
        stem=pair["shares_stem"],
    )
    # Reuse v2's _call_llm with a custom system prompt.
    import urllib.request
    import urllib.error

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.1,
        "max_tokens": 300,
        "response_format": {"type": "json_object"},
        "chat_template_kwargs": {"enable_thinking": False},
        # vLLM --scheduling-policy priority (lower = sooner): chat sends 0,
        # autonomy runs 1. Batch classification is the lowest-value traffic on
        # the box and must yield to both, or a long batch starves the fleet.
        "priority": 2,
    }
    try:
        req = urllib.request.Request(
            endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        return {"error": str(exc)[:200]}

    try:
        content = data["choices"][0]["message"]["content"]
        parsed = json.loads(content)
    except Exception as exc:
        return {"error": f"parse failed: {exc}"}

    verdict = str(parsed.get("verdict", "")).strip().lower()
    if verdict not in ("same", "related", "distinct"):
        verdict = "distinct"
    return {
        "verdict": verdict,
        "confidence": float(parsed.get("confidence", 0)),
        "reason": str(parsed.get("reason", ""))[:300],
    }


# ---------------------------------------------------------------------------
# Merge / alias application
# ---------------------------------------------------------------------------


def name_tokens(name: str) -> set[str]:
    """Every alphanumeric token, ROLE WORDS INCLUDED.

    Deliberately NOT `tokenize`: that one drops `NAME_STOPWORDS` — which is
    exactly where `system`/`tool`/`task` live — because Jaccard must not be
    diluted by them. This guard reads those words, so it needs its own
    tokenizer; sharing `tokenize` would make both names tokenize identically
    and the guard could never see the suffix it exists to catch.
    """
    return set(re.findall(r"[a-z0-9]+", (name or "").lower()))


def is_suffix_asymmetric(a: str, b: str) -> bool:
    """Is one name just the other plus role nouns? (#1175)

    Token-set containment, not `str.find`: the item's examples cross separators
    (`alfie_vr` vs `Alfie VR System`, `trajectory-extraction` vs
    `trajectory-extraction-system`), which no substring test normalises. Both
    orientations are tested, so the answer never depends on which name the
    proposal lists first; equal token sets are not a proper containment, so an
    identical pair is not asymmetric.
    """
    ta, tb = name_tokens(a), name_tokens(b)
    for small, big in ((ta, tb), (tb, ta)):
        if not small or not small < big:
            continue
        # The short side carries a role noun too → the suffix is part of BOTH
        # names' identity (`Tool MCP` vs `Tool MCP Service`, `Claude SDK Hooks`
        # vs `Claude Agent SDK Hooks`): a genuine alias, and the six rows the
        # non-fire clause of #1175 exists to protect.
        if small & MERGE_ROLE_TOKENS:
            continue
        if (big - small) <= MERGE_ROLE_TOKENS:
            return True
    return False


def merge_allowed(a: str, b: str, neighbors: dict[str, set[str]]) -> tuple[bool, str]:
    """Return (allow_merge, reason). False → downgrade to alias-only."""
    # Task/issue number in either name → never merge, alias only
    if TASK_NUMBER_PATTERN.search(a) or TASK_NUMBER_PATTERN.search(b):
        return False, "task_number_in_name"
    # Timestamp-shaped ID → never merge (specific event instance)
    if ID_PATTERN.search(a) or ID_PATTERN.search(b):
        return False, "timestamp_id_in_name"
    # Possessive form ("Alan's X") is an artifact, not the entity itself
    if ARTIFACT_PATTERN.search(a) or ARTIFACT_PATTERN.search(b):
        return False, "possessive_artifact"
    # Bare concept vs its role-suffixed instance (#1175): `Browser` vs
    # `Browser Tool`. The two NAMES are the only evidence — no number, no
    # possessive, and facts/edges on both sides can be tiny — so this sits with
    # the other name-shape guards and ahead of the store reads below, which
    # makes the downgrade independent of what the facts root holds today.
    if is_suffix_asymmetric(a, b):
        return False, "suffix_asymmetry"

    facts_a = count_facts(a)
    facts_b = count_facts(b)
    deg_a = entity_degree(a, neighbors)
    deg_b = entity_degree(b, neighbors)

    # Combined mass cap
    if facts_a + facts_b > MERGE_COMBINED_FACTS_CAP:
        return False, "combined_facts_over_cap"

    # Smaller-side-must-be-tiny rule
    variant_facts = min(facts_a, facts_b)
    variant_deg = min(deg_a, deg_b) if facts_a == facts_b else (
        deg_b if facts_a > facts_b else deg_a
    )
    if variant_facts > MERGE_VARIANT_MAX_FACTS:
        return False, "variant_too_many_facts"
    if variant_deg > MERGE_VARIANT_MAX_DEGREE:
        return False, "variant_too_many_edges"
    return True, "ok"


# ---------------------------------------------------------------------------
# Review-only name-shape flags (#1894) — NOT part of `merge_allowed`
# ---------------------------------------------------------------------------
#
# Why a flag and not a seventh guard. The 2026-09-30 run's 48 merge-action rows
# hold eleven pairs where one name is the other plus a release token — `Mythos 5`,
# `Mamba-1`, `Medusa-1`, `Parakeet v3`, `Cosmos Reason 1`, `SeeDance 2`,
# `PRISM-VL`, `ISO 13849-1`, `BrowseComp+`, `RobotArena∞`, and `Megatron-LM` via
# the `lm` coda word — all of them `guard_reason: null`, so the plan reads "48
# merges cleared every guard" while a fifth of it is base-vs-release. The item's
# own scan counted ten because it looked for digit/`v3`/`+`/`∞` shapes and not for
# a release WORD; `Megatron-LM` is the extra row, and it is the case that settles
# the design: #1175 clause 4 forbids the GUARD from firing on it because it is
# conventionally the SAME referent as `Megatron`, so a label a person can dismiss
# is the half that is defensible and a downgrade would be the noise #1175 refused.
# The classes genuinely differ the other way too — `ISO 13849` vs `ISO 13849-1` are
# two different standards — which is the other half of the proof. These functions
# are therefore called from the emitter only. Wiring one into `merge_allowed` would
# be exactly the change #1175 clause 4 forbids.


def is_release_token(token: str) -> bool:
    """Does this leftover token name a release rather than a thing?"""
    tok = (token or "").lower()
    return (bool(VERSION_TOKEN_PATTERN.fullmatch(tok))
            or tok in MERGE_ROMAN_NUMERALS
            or tok in MERGE_RELEASE_CODA_TOKENS)


def has_release_symbol(name: str) -> bool:
    """Does the raw name carry a release marker `name_tokens` throws away?"""
    return bool(RELEASE_SYMBOL_CHARS & set(name or ""))


def without_man_section(name: str) -> str:
    """The raw name with a trailing man-page section (`(7)`) removed (#4568)."""
    return MAN_SECTION_SUFFIX.sub("", name or "")


def release_tokens(name: str) -> set[str]:
    """The name's release tokens, with `v3`-style spellings reduced to `3`.

    The reduction is what lets two authors' spellings of ONE release compare
    equal: read raw, `Depth Anything 3` and `Depth Anything V3` hold `3` and `v3`,
    `is_release_token` accepts both, and the pair — a `merge` row in the committed
    2026-09-30 witness — would be labelled a version disagreement. Only a `v`
    glued to digits reduces; the roman numerals of `MERGE_ROMAN_NUMERALS` stay
    themselves, or `Cosmos Reason V` would fold into `Cosmos Reason 5`.
    """
    reduced = set()
    for tok in name_tokens(without_man_section(name)):
        if not is_release_token(tok):
            continue
        marked = V_PREFIXED_NUMBER.fullmatch(tok)
        reduced.add(marked.group(1) if marked else tok)
    return reduced


def is_version_suffix_asymmetry(a: str, b: str) -> bool:
    """Is one name the other plus release tokens, and nothing else? (#1894)

    Three shapes, because the marker is visible in three different places:

    * Token containment with a version-only remainder — `Mythos` / `Mythos 5`,
      `ISO 13849` / `ISO 13849-1`. Every extra token must be a release token, so
      `Voice Mode` / `Voice Mode Alpha` (`alpha`) and `Knowledge` / `Knowledge
      Library` (`library`) stay unflagged; `Knowledge Library` is this file's own
      known-good duplicate, and flagging it would train a reader to ignore the
      column. Nothing is required of the SHORT side's tokens: `13849` is itself
      a number, and demanding a version-free short side would drop the one pair
      that proves a version suffix can mean two different entities.
    * Equal tokens with a release symbol on one side — `BrowseComp+`,
      `RobotArena∞`. Both tokenise identically, so only the raw text can tell
      them apart, and the alphanumerics have to match for this to fire at all.
    * A release token on BOTH sides and the two disagreeing (#4269) —
      `DeepSeek-V4-Flash` ({4}) / `DeepSeek 4.1 Flash` ({4, 1}). Each of the two
      shapes above reads whole token sets, so a pair that spells a version on
      both names escapes them both: neither set contains the other, and the sets
      are not equal. That is the case where "same base name" should raise a hand
      rather than lower one — the row the item caught proposed a 0.95 `same`
      between a 4 and a 4.1, its own reason reading "minor version naming
      variations (4.1 vs 4)". Both sides are required: one number against one
      ordinary word (`Mythos 5` / `Mythos Five`) is a naming difference, and the
      comparison goes through `release_tokens` so `v3` against `3` is agreement,
      not disagreement.

    Both orientations are tested, so the answer never depends on which name the
    proposal lists first, and equal tokens with no symbol on either side are not
    an asymmetry. A trailing man-page section is stripped from both names first
    (#4568): `fanotify` / `fanotify(7)` is one facility and its manual page, and
    `capabilities(7)` / `capabilities(2)` are two sections, not two releases.
    """
    a, b = without_man_section(a), without_man_section(b)
    ta, tb = name_tokens(a), name_tokens(b)
    for small, big, raw_small, raw_big in ((ta, tb, a, b), (tb, ta, b, a)):
        if not small:
            continue
        if small < big:
            extra = big - small
            if extra and all(is_release_token(t) for t in extra):
                return True
        elif small == big and has_release_symbol(raw_big) != has_release_symbol(raw_small):
            return True
    rel_a, rel_b = release_tokens(a), release_tokens(b)
    if rel_a and rel_b and rel_a != rel_b:
        return True
    return False


def is_bare_name_expansion(a: str, b: str) -> bool:
    """Is one name a single token and the other that token plus one more word?

    `Jason` vs `Jason Ma`: a one-token name is not a name identity, so a `same`
    verdict here can quietly fold every `Jason` in the graph into one person.
    The class is stated as an expansion rather than as a given name because
    nothing on this box can tell a surname from a common noun without a
    dictionary — `Knowledge` / `Knowledge Library` therefore does get flagged,
    which a flag can afford and a guard could not, and the test pins it so the
    cost stays visible.

    Declined, in this order of preference: a role noun or stopword extra token
    (`Browser` / `Browser Tool` — #1175 owns that row and already labels it), a
    release token (`Parakeet v3` — the version flag is the more specific word),
    and a product suffix (`orchestrator` / `Orchestrator AI` — declined under
    #1894's ruling: 13 of the 15 rows that class would add are the same
    referent). Two names of two tokens each, distinct (`Jason Ma` / `Kim Ma`),
    share no containment and cannot fire.
    """
    ta, tb = name_tokens(a), name_tokens(b)
    for small, big in ((ta, tb), (tb, ta)):
        if len(small) != 1 or len(big) != 2 or not small < big:
            continue
        extra = next(iter(big - small))
        if (is_release_token(extra) or extra in MERGE_ROLE_TOKENS
                or extra in NAME_STOPWORDS or extra in NAME_EXPANSION_PRODUCT_SUFFIXES):
            continue
        return True
    return False


def name_shape_review_flag(a: str, b: str) -> str | None:
    """The one word for which name-shape class this `same` pair is in, or None.

    Review labelling only: no caller of this may treat a non-None answer as a
    reason to withhold a merge (#1894 clause 3, and #1175 clause 4 before it).
    Version first because it is the more specific reading of the same pair.
    """
    if is_version_suffix_asymmetry(a, b):
        return REVIEW_FLAG_VERSION_SUFFIX
    if is_bare_name_expansion(a, b):
        return REVIEW_FLAG_BARE_NAME
    return None


def pick_canonical(a: str, b: str, neighbors: dict[str, set[str]]) -> tuple[str, str]:
    """Return (canonical, variant).

    #4782 clause 1: a clipped table cell is never the durable name. When exactly
    one side is refused by `is_ellipsis_truncated_name`, that side is the variant,
    decided BEFORE the score arms — the score is what put `Eyal Bl...` in
    `canonical` over `Eyal Bl` on 2026-12-02, because `facts + degree` favoured the
    7-fact truncated dir over the 3-fact prefix dir. The ordering below contains no
    name-shape test at all (`Kay Malcolm` is even LONGER than `Kay Malco...`, so
    the shorter-name arm could not choose it either), which is how approving such a
    row became approving a rename of a real person to a truncation of them.
    """
    ell_a = is_ellipsis_truncated_name(a)
    ell_b = is_ellipsis_truncated_name(b)
    if ell_a != ell_b:
        return (b, a) if ell_a else (a, b)
    deg_a = entity_degree(a, neighbors)
    deg_b = entity_degree(b, neighbors)
    facts_a = count_facts(a)
    facts_b = count_facts(b)
    # Prefer higher (facts + degree), then shorter, then alpha
    score_a = facts_a + deg_a
    score_b = facts_b + deg_b
    if score_a > score_b:
        return a, b
    if score_b > score_a:
        return b, a
    if len(a) < len(b):
        return a, b
    if len(b) < len(a):
        return b, a
    return (a, b) if a < b else (b, a)


# ---------------------------------------------------------------------------
# Proposal emission — the durable record the sweep reads
# ---------------------------------------------------------------------------


def _proposal_key(rec: dict) -> tuple[str, str]:
    return (str(rec.get("canonical") or ""), str(rec.get("variant") or ""))


def filter_artifact_proposals(proposals: list[dict]) -> list[dict]:
    """#729 on the output side: never hand the sweep an artifact-named row.

    Generation already drops these, so a nonzero count here means proposals came
    in through `--from-candidates` or `--replay`, which bypass candidate
    generation — and the sweep would have acted on them.
    """
    kept: list[dict] = []
    dropped = 0
    for p in proposals:
        if is_artifact_pair(*_proposal_key(p)):
            dropped += 1
            continue
        kept.append(p)
    if dropped:
        print(f"[info] withheld {dropped} artifact-shaped proposal(s) from the record")
    return kept


def is_both_truncated_pair(a: str, b: str) -> bool:
    """Do BOTH names of this pair end in an ellipsis? (#4782 clause 2)

    `pick_canonical` fixes the direction when one side is clean; here there is no
    clean side to fix it with. `'Kathryn Grayson Na...' <- 'Kathryn Grayson N...'`
    at conf 0.98 is two clipps of one person, so every arm of the ordering keeps an
    ellipsis whichever way the row points. Such a pair is withheld, not redirected.
    """
    return is_ellipsis_truncated_name(a) and is_ellipsis_truncated_name(b)


def filter_both_truncated_proposals(proposals: list[dict]) -> list[dict]:
    """Withhold a `same` pair whose two names are both ellipsis-truncated.

    Same route and same reporting as `filter_artifact_proposals`: it runs over
    proposals that were actually emitted, and `main` calls it before any of the
    three output files is opened, so a withheld pair lands in none of them — the
    dated run log, the cumulative record, or the `latest` pointer.
    """
    kept: list[dict] = []
    dropped = 0
    for p in proposals:
        if is_both_truncated_pair(*_proposal_key(p)):
            dropped += 1
            continue
        kept.append(p)
    if dropped:
        print(f"[info] withheld {dropped} both-names-truncated proposal(s) from the record")
    return kept


def load_cumulative_proposals(path: Path) -> dict[tuple[str, str], dict]:
    """The accumulated record as (canonical, variant) → most recent proposal."""
    out: dict[tuple[str, str], dict] = {}
    path = Path(path)
    if not path.exists():
        return out
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        key = _proposal_key(rec)
        if all(key):
            out[key] = rec
    return out


def merge_proposals(existing: dict[tuple[str, str], dict],
                    new: list[dict], now_iso: str) -> list[dict]:
    """Union by (canonical, variant) — a re-stated proposal refreshes, never duplicates.

    `first_seen_at` is the run that surfaced it and `last_seen_at` the most
    recent: that gap is what tells a reader the same proposal has been shown to
    the sweep for six weeks without being acted on.
    """
    merged = dict(existing)
    for rec in new:
        key = _proposal_key(rec)
        if not all(key):
            continue
        rec = dict(rec)
        prior = merged.get(key) or {}
        rec["first_seen_at"] = (prior.get("first_seen_at") or prior.get("proposed_at")
                               or rec.get("proposed_at") or now_iso)
        rec["last_seen_at"] = rec.get("proposed_at") or now_iso
        merged[key] = rec
    return sorted(merged.values(),
                  key=lambda r: (-float(r.get("confidence") or 0), _proposal_key(r)))


def accumulated_record_lost(cumulative: Path, existing: dict, run_log: Path) -> Path | None:
    """The one sound signal that the accumulated record was wiped (#1410).

    Every run writes its dated `semantic-proposals-<date>.jsonl` beside the
    cumulative file, so a dated file with rows next to a cumulative that is
    absent or holds none can only mean the record was lost: the first-ever run
    has no dated file, and a healthy record is at least as old as the newest
    one. Judged BEFORE this run writes its own dated file, which is excluded
    by name in case it already exists from an earlier run today — after the
    write, a wipe and a first run look identical. Returns the dated file that
    proves the loss, or None.
    """
    if cumulative.exists() and existing:
        return None
    dated = sorted(p for p in cumulative.parent.glob("semantic-proposals-????-??-??.jsonl")
                   if p.name != run_log.name and p.stat().st_size > 0)
    return dated[-1] if dated else None


def canonicals_by_variant(rows: list[dict]) -> dict[str, list[str]]:
    """Every canonical each `variant` is proposed under, across `rows`.

    The scope must be the whole record, not one invocation: the reviewer loads the
    ACCUMULATED file (`emit_proposals` re-points `latest` at it, and the sweep's
    `load_semantic_proposals` follows that link), so a collision formed across two
    separate runs is as live as one emitted together — the two in
    `semantic-proposals-2026-09-30.jsonl` (`Claude Code CLI`, `RTX 6000 Blackwell`) are
    exactly that case, and a one-invocation scope would leave them unlabelled forever.
    """
    by_variant: dict[str, list[str]] = {}
    for row in rows:
        seen = by_variant.setdefault(str(row.get("variant") or ""), [])
        canon = str(row.get("canonical") or "")
        if canon and canon not in seen:
            seen.append(canon)
    return by_variant


def mark_multi_canonical(rows: list[dict],
                         by_variant: dict[str, list[str]]) -> int:
    """Label each row from `canonicals_by_variant`; return how many variants collide.

    `multi_canonical` is the whole canonical list on a colliding row and `False` on the
    others, so the field's ABSENCE in a record written before #3536 cannot be read as
    "checked and clean". Labelling only: no action, guard, flag or confidence moves, no
    row is withheld and no pair is re-judged — the guard that exists is `merge_allowed`
    and it sees one pair, so nothing in this script can see two rows about one variant.

    Why a row cannot carry this in the flag column instead: for `RTX 6000 Blackwell` the
    existing `review_flag` is set on ONE of its two rows, so a reader sees a flag on one
    row, nothing on the other, and no row names the pair. And widening
    `is_version_suffix_asymmetry` would not catch this pair either — its token sets
    {deepseek, flash, v4} and {1, 4, deepseek, flash} are incomparable, so both of its
    branches fall through. That is #1894's settled ruling, which this does not reopen:
    the collision is computable from the rows exactly as emitted.
    """
    colliding = {v for v, c in by_variant.items() if len(c) > 1}
    for row in rows:
        variant = str(row.get("variant") or "")
        row["multi_canonical"] = (sorted(by_variant[variant])
                                  if variant in colliding else False)
    return len(colliding)


# Field naming the row whose REVERSED pair is also live. Its value is that reversed
# pair, spelled in the same `canonical <- variant` notation the item and the section
# headings use, so the reviewer sees WHICH row contradicts this one and not only that
# something does.
MUTUAL_PROPOSAL_FIELD = "mutual_proposal"


def proposal_pairs(rows: list[dict]) -> set[tuple[str, str]]:
    """Every live `(variant, canonical)` pair in `rows`, each in the direction it proposes.

    The scope is the same union `canonicals_by_variant` needs — the accumulated record
    plus this run's rows — for the same reason. A two-cycle whose two directions were
    emitted in separate runs is as live as one written together: measured 2026-11-25, the
    205-row `semantic-proposals-cumulative.jsonl` holds 9 such pairs (18 rows), and all
    nine were formed by rows first seen on different days.
    """
    pairs: set[tuple[str, str]] = set()
    for row in rows:
        variant = str(row.get("variant") or "")
        canon = str(row.get("canonical") or "")
        if variant and canon:
            pairs.add((variant, canon))
    return pairs


def mark_mutual_proposals(rows: list[dict],
                          pairs: set[tuple[str, str]]) -> int:
    """Label each row whose reversed pair is also live; return how many rows are marked.

    A row reads `canonical <- variant`; its reversed pair is the live row reading
    `variant <- canonical`. When both are in the record the reviewer is being asked twice
    about one pair, in opposite directions, and nothing on either row says so. `Isaac Lab
    <- IsaacLab` beside `IsaacLab <- Isaac Lab` is one of the nine on the live record.

    Why this is not already covered by `multi_canonical`. That marker asks how many
    canonicals ONE variant is proposed under, so a two-cycle — where each of the two
    variants maps to exactly one canonical — cannot satisfy it. Measured 2026-11-25: 0 of
    the 18 cycle rows carry `multi_canonical`. The two questions are independent (a
    variant can in principle be both), so neither marker substitutes for the other and
    this function neither reads nor writes that field.

    Labelling only, in `mark_multi_canonical`'s shape: the field is the reversed pair's
    notation on a marked row and `False` on every other, so its ABSENCE in a record
    written before #4567 cannot be read as "checked and clean". No `action`,
    `guard_reason`, `review_flag` or `confidence` moves, no row is withheld, no pair is
    re-judged. Whether the sweep should ever REFUSE a two-cycle row instead of labelling
    it is the reviewer decision #3536 deferred, and this does not make it: the destructive
    case in today's record is one pair — `Joseph E. Gonzalez` / `Joseph Gonzalez`, `action:
    merge` on both sides at conf 0.95 each — and approving both as offered would write
    `A->B` and `B->A` into the alias table.
    """
    marked = 0
    for row in rows:
        variant = str(row.get("variant") or "")
        canon = str(row.get("canonical") or "")
        # `canon != variant` stops a row being its own reverse: a pair whose two sides
        # carry the same name reverses onto itself, and "the other direction is also
        # live" would then be a claim about the only row that exists.
        if canon and variant and canon != variant and (canon, variant) in pairs:
            # Spelled the other way round on purpose: the value IS the reversed row, so
            # the reader of `Isaac Lab <- IsaacLab` is handed the string to search for.
            row[MUTUAL_PROPOSAL_FIELD] = f"{variant} <- {canon}"
            marked += 1
        else:
            row[MUTUAL_PROPOSAL_FIELD] = False
    return marked

# Field naming the guard that fires TODAY on a row whose stored `action` predates it.
# Separate from `guard_reason`, which stays the answer of the day the pair was judged.
STALE_GUARD_FIELD = "stale_guard_reason"


def downgrade_outgrown_merges(rows: list[dict],
                              neighbors: dict[str, set[str]]) -> tuple[int, "Counter[str]"]:
    """Re-ask `merge_allowed` for every `merge` row in `rows`; downgrade the stale ones.

    Why this exists. `action` is decided on emission day by `merge_allowed`, which reads
    `count_facts` and `entity_degree` — the store AS IT STANDS then. The row then lives
    in `semantic-proposals-cumulative.jsonl`, where `merge_proposals` refreshes
    `last_seen_at` on a re-statement but never re-asks the guard, and the retention sweep
    holds that file (`MEMORY_GRAPH_HELD_NAMES`), so it can never age out. Measured
    2026-11-04: 2 of the record's 73 `action: merge` rows no longer pass the function
    that produced them — `Best-of <- Best-of-N` (first seen 2026-10-21) and
    `Jason <- Jason Ma` (2026-09-30), both refused today by `variant_too_many_facts`,
    7 fact files on the smaller side against `MERGE_VARIANT_MAX_FACTS = 3` — while that
    day's own run re-emitted the first pair the OTHER way round as `alias_only` with
    exactly that guard. So the reviewer's file held "merge this" and "too big to merge,
    alias only" for one pair with no row saying which reading is current, and
    `kg_hygiene.merge_queue_report` was ageing the destructive-merge queue off the
    `Jason` row: 35 days, anchored on a merge the guard would refuse.

    The direction of harm is one-way, which is what makes re-asking enough: `count_facts`
    and `entity_degree` grow monotonically, so a pair leaves merge eligibility and never
    re-enters it. A stale row can therefore only ever over-offer a merge, never withdraw
    one that is still safe.

    Labelling, like `mark_multi_canonical`, and for the same reasons. `action` becomes
    `alias_only` — the answer of the very guard that chose it in the first place — and
    `stale_guard_reason` names that guard. Nothing else moves: not `guard_reason`, which
    is the record of the day the pair was judged (`null` on a merge row, and overwriting
    it would erase the fact the row ever passed, leaving an alias-only row with no
    reason at all), not the verdict or confidence behind it, not either date, and no row
    is dropped — #1410's record-integrity reason: the row is the only surviving evidence
    the pair was judged. Whether an outgrown row should leave the queue entirely is a
    reviewer's ruling, not this pass's.
    """
    downgraded = 0
    reasons: Counter[str] = Counter()
    for row in rows:
        if row.get("action") != "merge":
            continue
        ok, reason = merge_allowed(str(row.get("canonical") or ""),
                                   str(row.get("variant") or ""), neighbors)
        if ok:
            continue
        row["action"] = "alias_only"
        row[STALE_GUARD_FIELD] = reason
        reasons[reason] += 1
        downgraded += 1
    return downgraded, reasons


#: Reason for the label #5054 puts on a merge row whose canonical is gone. Shaped
#: like every other guard reason so a reader greps one field for all of them.
UNREACHABLE_CANONICAL_REASON = "canonical_unreachable"


def label_unreachable_canonicals(rows, root=None, store=None) -> int:
    """Label the durable merge rows whose canonical exists nowhere. **Count only.**

    The third write-time pass over the merged record, beside
    `downgrade_outgrown_merges`, and deliberately NOT an arm of `merge_allowed`:
    for this class the existing guard is structurally blind, because a canonical
    with no directory counts 0 facts (`count_facts`) and the cap compares
    `variant_facts = min(facts_a, facts_b)` — the GHOST's 0 wins the `min()`, so
    the real variant's 5 or 6 files never meet `MERGE_VARIANT_MAX_FACTS` and
    `merge_allowed` answers `(True, 'ok')`. Measured on the live 2026-12-09
    record: `(True, 'ok')` for all six of these pairs. A predicate that re-ran
    the existing guard could therefore never fire on exactly the rows it is for;
    existence is asked separately, of the store.

    Asks two things of the canonical half ONLY, because that is the direction of
    the harm — approving one of these aliases a live, retrieval-serving `variant`
    name onto a name nothing serves: no directory under `root` (`count_facts`'
    own join) and no live row in `facts_idx` (`active_only=True`, which also
    drops `invalid_at`; measured today it agrees with the item's
    `expired_at IS NULL` reading at exactly 6 rows, so the stricter reading costs
    nothing). The variant half is not judged: the two clipped-**variant** rows in
    that record (`Vlad Luz...`, `Dmitry P...`) have a live canonical and are inert
    — a second, separate decision, not this one (#5054 triage).

    **Labelling only.** #4567/#1894: no `action` changes, no pair is re-judged, no
    row is removed — `STALE_GUARD_FIELD` is written on rows that do not already
    carry a reason, which is the only field this pass touches. The point is
    #48's review count, not the verdict.

    Never asks whether the name is CLIPPED. Ellipsis is how these six arrived
    (#4782 fixed the emit side), not what makes one harmful: an unclipped
    canonical that a later apply deleted carries the identical defect, and adding
    an `endswith('...')` test here would re-add the predicate #4782 removed.

    Returns the number labelled. Opens the store through `_kg_store()` — the
    sanctioned opener — and if the store cannot be opened it labels NOTHING and
    returns 0: a probe that failed proves no absence, and 0 on a silent report
    means unmeasured (see `downgrade_outgrown_merges`). A name whose count cannot
    be read is held at `-1`, never at 0, for the same reason.
    """
    rows = [r for r in (rows or []) if isinstance(r, dict)]
    named = [r for r in rows
             if str(r.get("action") or "merge") == "merge"
             and str(r.get("canonical") or "").strip()
             and not str(r.get(STALE_GUARD_FIELD) or "").strip()]
    if not named:
        return 0
    # Read at CALL time, never as a default argument: a default binds the value
    # `FACTS_ROOT` had when this module was first imported, which is the live vault for
    # every test that redirects it (#1369's shape, where 40 files landed in the real tree
    # from exactly this mistake). Same reason `store` is resolved below rather than here.
    root = Path(str(FACTS_ROOT if root is None else root)).expanduser()
    try:
        store = store or _kg_store()
    except Exception as exc:
        # No store means no measurement, and an unmeasured name is not a ghost — the
        # same rule `downgrade_outgrown_merges` reaches for a count it cannot take
        # (#3758: 2,092 rows were downgraded off a `Path.exists()` that read False for
        # every name because the data root was not deployed). Label nothing.
        print(f"  [unreachable-canonical] fact store unreachable ({exc}); nothing "
              "measured", file=sys.stderr)
        return 0
    if store.facts_idx.count() == 0:
        # An EMPTY index says nothing about any name, because `facts_idx` is derived
        # from the markdown and can always be rebuilt (`kg_store.reindex`). A brand-new
        # or not-yet-indexed store would otherwise answer 0 for every canonical in the
        # record and label the whole thing unreachable — which is #3758's failure
        # inverted: there, an unreadable root made every name look dead to the guard;
        # here an empty index would make every name look dead to this pass. Absence of
        # the index is not evidence of absence of the entity, so: measure nothing.
        print("  [unreachable-canonical] the fact index holds no rows at all; nothing "
              "measured", file=sys.stderr)
        return 0
    counts: dict[str, int] = {}
    labelled = 0
    for row in named:
        canonical = str(row["canonical"]).strip()
        if (root / canonical).is_dir():
            continue                       # a directory is existence: never a ghost
        if canonical not in counts:
            try:
                counts[canonical] = int(store.facts_idx.count(entity=canonical,
                                                              active_only=True))
            except Exception:
                counts[canonical] = -1     # unreadable, so unproven — do not label
        if counts[canonical] == 0:
            row[STALE_GUARD_FIELD] = UNREACHABLE_CANONICAL_REASON
            labelled += 1
    return labelled


def _back_up_durable_record(path: Path) -> Path | None:
    """Copy the OUTGOING durable record to `<name>.<UTC stamp>.bak` beside it, then
    prune the rotation — the two steps `compact_verdict_cache` takes before its own
    replace, applied here for the same reason (#4063).

    `emit_proposals` replaces the cumulative record with `os.replace`, and since
    #3758 that rewrite is not content-preserving: `downgrade_outgrown_merges` re-asks
    the guard against the LIVE fact store and flips a stored row's `action` from
    `merge` to `alias_only`. That field decides whether a destructive merge reaches a
    human's review list, and the only number that reports it is
    `outgrown_merge_rows` — how many, never which. The 2026-11-11 weekly run (#67)
    counted 3 and the record it wrote carries `stale_guard_reason` on 2, because
    `merge_proposals` replaces a re-emitted row wholesale; the third row's previous
    `action` existed in no other artifact, since the file that held it had just been
    replaced in place. The same asymmetry is visible in the data directory itself:
    `compact_verdict_cache` had left 5 `.bak` files there and this record had left
    zero.

    No copy means no revert path either. The groundskeeper's `sweep_memory_graph`
    holds `semantic-proposals-cumulative.jsonl` BY NAME and ages only the dated files,
    so nothing outside this module keeps a version of it, and restoring
    `~/.lloyd-data-snapshots` would answer "what was this row" only by also reverting
    every proposal merged since. A no-op when the record does not exist yet: a first
    write has nothing to back up, and raising there would take the proposal write down
    with it (#1410's rebuild path). The rotation is handed to the sweep's own
    `prune_old_backups` — the function `compact_verdict_cache` calls, with the keep
    count it uses — because the groundskeeper ruling is that the writer owns its
    rotation and two owners for one rotation is a bug, so this new `.bak` pattern
    needs no sweep edit and must not be given one.
    """
    if not path.exists():
        return None
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    bak = path.with_name(f"{path.name}.{stamp}.bak")
    shutil.copy2(path, bak)
    prune = _sweep_prune_old_backups()
    prune(path, keep=VERDICT_CACHE_KEEP_BACKUPS)
    return bak


def emit_proposals(proposals: list[dict], *, run_log: Path, cumulative: Path,
                   latest: Path, now_iso: str | None = None,
                   neighbors: dict[str, set[str]] | None = None) -> dict:
    """Append this invocation's proposals to the dated file, refresh the
    cumulative record, point `latest` at it.

    `latest` used to be re-pointed at the run's dated file, which is how an
    unconsumed proposal disappeared without a trace (#744). It now names the
    cumulative record, so the sweep's single loader path sees every proposal that
    is still open. Returns counts for the run report.

    The dated file is opened "a", not "w" (#3122): the skill's own recipe runs
    the judging as two or more invocations of one date (a `--limit 20`
    calibration, then the derived slice), each of which calls this, and "w" left
    only the LAST invocation's proposals in the dated file — the 2026-10-21 run
    reported 68 proposals and the file held 26 rows. The dated filename pattern
    is unchanged, so #1410's accumulated-record-loss witness
    (`accumulated_record_lost` globbing `semantic-proposals-????-??-??.jsonl`)
    still sees the file. Per-pair dedupe belongs to the cumulative record, which
    is what the sweep actually loads.

    A cumulative record that is missing is merged into as an empty one and the
    result is a healthy-looking total; on 2026-09-23 the data-root move had
    taken the record with it and the run reported 4 total as if that were the
    history (#1410). The merge still goes ahead — the run's proposals are
    real — but `reset` in the counts and the warning are what let the run
    report, and a human, know to restore from a snapshot rather than trust
    the total.
    """
    now_iso = now_iso or datetime.now(timezone.utc).isoformat()
    run_log, cumulative, latest = Path(run_log), Path(cumulative), Path(latest)
    run_log.parent.mkdir(parents=True, exist_ok=True)
    existing = load_cumulative_proposals(cumulative)
    lost_proof = accumulated_record_lost(cumulative, existing, run_log)
    if lost_proof is not None:
        print(f"[warn] accumulated record {cumulative} is absent or empty while "
              f"{lost_proof.name} holds earlier proposals — rebuilding it from "
              f"{len(existing)} rows; restore the record from a data snapshot "
              f"before the sweep acts on a partial one")
    merged = merge_proposals(existing, proposals, now_iso)
    # `merged` is the union the label needs — the prior accumulated rows plus this
    # run's, deduped on (canonical, variant) — so it is read before anything is
    # written and the dated file, the cumulative record, the `latest` link and the
    # count returned below are all one pass over one set (#3536).
    by_variant = canonicals_by_variant(merged)
    marked_variants = mark_multi_canonical(merged, by_variant)
    # The reversed pairs are read off the same union, immediately after the variant
    # collision is marked, so both markers describe the one set that is about to be
    # written and neither can be computed against a stale record (#4567).
    pairs = proposal_pairs(merged)
    mutual_rows = mark_mutual_proposals(merged, pairs)
    # The accumulated rows were guarded on the day each was emitted and the store has
    # grown since (#3758), so the guard is re-asked over `merged` — the same set the
    # marker walks, read before anything is written, so the dated file, the record, the
    # `latest` link and the count below are still one pass over one set. This run's own
    # rows are in that set and are re-asked harmlessly: `main` judged them against the
    # same `neighbors` moments earlier and `merge_allowed` is symmetric in the pair, so
    # the only rows that can move here are ones this run did not judge. Skipped when no
    # graph was handed in, because `merge_allowed` cannot answer without `neighbors` and
    # `emit_proposals` has no graph of its own — a graph-free caller gets the record
    # written as emitted rather than a guess, which is what leaves the ~15 existing
    # graph-free calls to this function (and #744/#1410/#3122/#3536's tests) untouched.
    outgrown: int = 0
    outgrown_reasons: Counter[str] = Counter()
    if neighbors is not None:
        outgrown, outgrown_reasons = downgrade_outgrown_merges(merged, neighbors)
    # The second label over the same set, for the class the guard above is blind to
    # (#5054): a row whose `canonical` is a ghost PASSES `merge_allowed`, so no
    # re-asking of that guard can ever catch it — see
    # `label_unreachable_canonicals` for the measurement and for why labelling is all
    # it does. Deliberately NOT inside the `neighbors` branch: the predicate reads the
    # fact store, never the graph, so gating it on a graph would leave ghosts in the
    # record for every graph-free caller of this function, and a failed store open
    # already costs those callers nothing (the pass labels nothing and returns 0).
    unreachable = 0
    try:
        unreachable = label_unreachable_canonicals(merged)
    except Exception as exc:
        print(f"WARN: the unreachable-canonical label pass could not run: {exc}",
              file=sys.stderr)
    # The dated file is this run's rows, which `merged` may have dropped as duplicates
    # of rows already in the record; labelling them from the same map is what makes
    # "every row in the dated file carries the marker" true rather than accidental.
    mark_multi_canonical(proposals, by_variant)
    mark_mutual_proposals(proposals, pairs)
    with run_log.open("a") as f:
        for rec in proposals:
            f.write(json.dumps(rec) + "\n")
    # The replace below retires the outgoing record, and since #3758 it is not a
    # content-preserving rewrite: `downgrade_outgrown_merges` may have flipped a stored
    # row's `action` from `merge` to `alias_only` on the strength of a live store count
    # nobody else recorded. Copy what is being replaced so that decision stays readable
    # in bytes, and let the sweep's own rotation bound how many copies that costs. Here,
    # not at the top of the function, because it is the replace that needs a witness and
    # nothing between the two touches `cumulative` (#4063).
    _back_up_durable_record(cumulative)
    tmp = cumulative.with_name(cumulative.name + ".tmp")
    with tmp.open("w") as f:
        for rec in merged:
            f.write(json.dumps(rec) + "\n")
    tmp.replace(cumulative)
    try:
        if latest.is_symlink() or latest.exists():
            latest.unlink()
        latest.symlink_to(cumulative.name)
    except OSError:
        pass
    return {"run": len(proposals), "cumulative": len(merged),
            # Variants this record proposes under more than one canonical. A count of
            # the SET, not of rows: two rows of one collision is one thing to fix, and
            # counting rows would make a three-canonical variant look like two problems.
            "multi_canonical_variants": marked_variants,
            # Rows of the merged RECORD that carry the reversed-pair label. A count of
            # ROWS, not of pairs, because the reviewer opens a row: nine pairs is eighteen
            # rows to notice, and a pair count would halve what the section is asking of
            # them. Rows, where `multi_canonical_variants` above is variants.
            "mutual_proposal_rows": mutual_rows,
            # Merge rows the store has outgrown, counted over the merged RECORD rather
            # than this run's rows, because the rows that matter are the ones this run
            # never re-judged (#3758). The Counter is the reason a human acts on: two
            # rows refused for `variant_too_many_facts` and one for a name shape are two
            # different follow-ups.
            "outgrown_merge_rows": outgrown,
            "outgrown_guard_reasons": outgrown_reasons,
            # Merge rows whose `canonical` exists in no store at all (#5054). Its OWN
            # figure, never folded into `outgrown_merge_rows` above: those rows had
            # their `action` MOVED by a guard that could see them, these were labelled
            # by a predicate that guard structurally cannot be (`merge_allowed` answers
            # ok precisely because the ghost wins `min(facts_a, facts_b)`) and their
            # action did not move. The two numbers answer different questions — how
            # many verdicts changed, versus how many rows the reviewer is being shown
            # that no apply can carry out. Like the outgrown count, this is the number
            # the pass CHANGED: once a row carries the label a later run reports 0 for
            # it and stays silent, which is the same shape #3758's figure has.
            "unreachable_canonical_rows": unreachable,
            "reset": lost_proof is not None, "reset_from": len(existing)}


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser()
    p.add_argument("--limit", type=int, default=None,
                   help="Budget of NEW judgments: takes the first N eligible "
                        "candidates whose verdict-cache key is absent, so cached "
                        "pairs do not consume the budget (#535).")
    p.add_argument("--merge-threshold", type=float, default=0.85,
                   help="confidence ≥ this + verdict==same triggers full merge")
    p.add_argument("--alias-threshold", type=float, default=0.65,
                   help="confidence ≥ this (below merge) + verdict==same triggers alias-only")
    p.add_argument("--endpoint", default=DEFAULT_ENDPOINT)
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SEC)
    p.add_argument("--skip-judge", action="store_true",
                   help="Stop after candidate generation (for tuning thresholds)")
    p.add_argument("--from-candidates", type=Path, default=None,
                   help="Skip candidate generation; load candidates from existing JSONL file")
    p.add_argument("--replay", type=Path, default=None,
                   help="Skip candidate gen + judging; replay apply plan from existing judgments JSONL")
    p.add_argument("--min-score", type=float, default=DEFAULT_MIN_SCORE,
                   help=f"candidate score floor for selection "
                        f"(default {DEFAULT_MIN_SCORE}; 0 reopens the tail)")
    p.add_argument("--miss-report", action="store_true",
                   help="Offline only: read the candidate file and the verdict cache, "
                        "print what a run would pay for and what it would serve, and "
                        "stop. Calls no judge and writes nothing (the #67 budget check).")
    p.add_argument("--cache-snapshot", type=Path, default=None,
                   help="Verdict-cache file for --miss-report: name the run's "
                        "pre-compaction `<name>.<stamp>.bak` so the reading survives "
                        "the run that consumed the live cache (default: the live cache).")
    return p


def main() -> int:
    args = build_arg_parser().parse_args()

    # The offline churn reading, answered before anything is loaded or written:
    # it is the check a weekly run does AFTER judging, against the backup that
    # run's own compaction left behind. The block published on 2026-12-16 read
    # the live cache instead, so every reading after a run was zero (#5248).
    if args.miss_report:
        pool_path = args.from_candidates or CANDIDATE_LOG
        if not pool_path.exists():
            print(f"[miss-report] no candidate file at {pool_path}: run --skip-judge "
                  f"first, or pass --from-candidates")
            return 1
        cache_path = args.cache_snapshot or VERDICT_CACHE
        pool = [json.loads(line)
                for line in pool_path.read_text(encoding="utf-8").splitlines()
                if line.strip()]
        report_definition_churn(pool, load_verdict_cache(cache_path), cache_path,
                                args.min_score)
        return 0

    # --replay short-circuit handled below by setting judgments from file
    # and skipping candidate gen + LLM calls.

    print(f"[info] loading entities from {FACTS_ROOT}")
    entities = list_entities()
    print(f"[info] {len(entities)} entity directories")

    aliases = load_aliases()
    graph = load_graph()
    neighbors = build_neighbors(graph)
    active_count = sum(1 for e in graph["edges"] if not e.get("expired_at"))
    print(f"[info] {len(aliases)} aliases, {active_count} active edges")

    PIPELINE_ROOT.mkdir(parents=True, exist_ok=True)

    cache_hits = 0
    newly_judged = 0
    above_floor_total: int | None = 0
    candidates: list[dict] = []
    # Budget bookkeeping for `--limit`: pairs passed over because the verdict
    # cache already holds them, and the cache itself, loaded once here so
    # selection and the judgment loop read the same snapshot.
    cached_skipped = 0
    cache: dict[str, dict] | None = None
    # #5248: what the stale-key rule served instead of spending a call. Selection
    # and the loop both fill these through `reusable_verdict`/`served_record`, so
    # one pair can only ever be counted once: selection hands a served pair to
    # `selection_served` and never puts it in `candidates`, so the loop cannot
    # also serve it.
    selection_served: list[tuple[dict, str]] = []
    loop_served = 0
    reuse_reasons: Counter[str] = Counter()
    reused_total = 0

    if args.replay:
        judgments = []
        with args.replay.open() as f:
            for line in f:
                if line.strip():
                    judgments.append(json.loads(line))
        print(f"[info] replay: {len(judgments)} judgments from {args.replay}")
        verdict_counts = Counter(r["verdict"] for r in judgments)
        print(f"[info] verdicts: {dict(verdict_counts)}")
        candidates = []  # not used in replay
        above_floor_total = None  # a replay has no pool to measure
    elif args.from_candidates:
        pool = []
        with args.from_candidates.open() as f:
            for line in f:
                if line.strip():
                    pool.append(json.loads(line))
        print(f"[info] loaded {len(pool)} candidates from {args.from_candidates}")

        if args.skip_judge:
            return 0

        if args.limit:
            cache = load_verdict_cache()
        candidates, above_floor_total, cached_skipped = select_candidates(
            pool, args.min_score, args.limit, cache, served=selection_served)
        report_selection(above_floor_total, len(candidates), cached_skipped,
                         args.limit, args.min_score)
    else:
        print("[info] generating candidates…")
        candidates = generate_candidates(entities, aliases, neighbors)
        print(f"[info] {len(candidates)} candidate pairs after filtering")

        # "w" and NOT "a" (#3122 scope guard): step 3 of the skill's recipe
        # feeds this file back via `--from-candidates`, so appending here would
        # double the pool and charge `--limit` for the same slice twice. This
        # file is the one dated output that is legitimately per-invocation.
        with CANDIDATE_LOG.open("w") as f:
            for c in candidates:
                f.write(json.dumps(c) + "\n")
        print(f"[info] candidates → {CANDIDATE_LOG}")

        if args.skip_judge:
            return 0

        if args.limit:
            cache = load_verdict_cache()
        candidates, above_floor_total, cached_skipped = select_candidates(
            candidates, args.min_score, args.limit, cache, served=selection_served)
        report_selection(above_floor_total, len(candidates), cached_skipped,
                         args.limit, args.min_score)

    # Judgment loop (skipped in replay mode)
    t_start = time.perf_counter()
    compact: dict | None = None
    if not args.replay:
        judgments = []
        verdict_counts = Counter()
        if cache is None:
            cache = load_verdict_cache()
        miss_reasons = Counter()
        # Selection's served pairs ride into the judgment record here, and are
        # counted in the same classes the miss report uses — the point of the
        # reuse line is that a class shows up there instead of in `miss_reasons`.
        for rec, reason in selection_served:
            reuse_reasons[reason] += 1
            judgments.append(rec)
        by_pair = verdicts_by_pair(cache)
        for i, pair in enumerate(candidates, 1):
            t0 = time.perf_counter()
            # The key selection computed, when it computed one — re-deriving it
            # would read both definitions again for every pair.
            key = pair.pop("_cache_key", None)
            da = db = None
            if key is None:
                da, db = _definition(pair["a"]), _definition(pair["b"])
                key = _cache_key(pair["a"], pair["b"], da, db)
            cached = cache.get(key)
            if cached is not None:
                cache_hits += 1
                judgments.append({**pair, **{k: v for k, v in cached.items() if k != "key"},
                                  "cached": True})
                verdict_counts[cached.get("verdict", "?")] += 1
                continue
            if da is None:
                # Selection keyed this pair; the miss attribution needs the
                # definitions themselves (memoised, so this is not a re-read).
                da, db = _definition(pair["a"]), _definition(pair["b"])
            hash_a, hash_b = definition_hash(da), definition_hash(db)
            prior = by_pair.get(frozenset((pair["a"], pair["b"])))
            miss_reason = attribute_miss(prior, pair["a"], pair["b"], hash_a, hash_b)
            stale = reusable_verdict(prior, pair["a"], pair["b"], hash_a, hash_b)
            if stale is not None:
                # Only reachable for a pair selection did not screen — no
                # `--limit`, so the cache was never consulted while selecting.
                # Same predicate, so the two cannot disagree about who is free.
                reuse_reasons[miss_reason] += 1
                loop_served += 1
                judgments.append(served_record(pair, stale))
                verdict_counts[stale.get("verdict", "?")] += 1
                continue
            miss_reasons[miss_reason] += 1
            j = judge_pair(pair, args.endpoint, args.model, args.timeout)
            dt_ms = (time.perf_counter() - t0) * 1000
            if j is None or "error" in j:
                verdict_counts["error"] += 1
                print(f"  [{i}/{len(candidates)}] ERROR  {pair['a']!r} vs {pair['b']!r}: {j}")
                continue
            judged_at = datetime.now(timezone.utc).isoformat()
            verdict_row = {"key": key, "a": pair["a"], "b": pair["b"],
                           "def_a": hash_a, "def_b": hash_b,
                           "judged_at": judged_at, **j}
            # #4876: the feature vector the judge was shown rides into the cache
            # row, snapshotted HERE. The judgment is the expensive artifact — one
            # LLM call per pair, and the only reason any label exists — and its
            # evidence used to survive only in the dated candidate log, which the
            # retention sweep deletes at 30 days while holding this very file
            # (`MEMORY_GRAPH_HELD_NAMES`). Every Sept/Oct verdict was already
            # unjoinable by the time #4876 measured it: the cache spans judged_at
            # 2026-09-30 → 2026-12-02 and the oldest surviving log is 2026-11-04.
            # `scripts/memory/eval_merge_matcher.py` reads `feats` first and joins
            # the dated log only for rows written before this line existed.
            feats = pair_feature_vector(pair)
            if feats is not None:
                verdict_row["feats"] = feats
            append_verdict(verdict_row)
            cache[key] = j
            verdict = j["verdict"]
            conf = j["confidence"]
            verdict_counts[verdict] += 1
            flag = ""
            if verdict == "same" and conf >= args.merge_threshold:
                flag = "[MERGE]"
            elif verdict == "same" and conf >= args.alias_threshold:
                flag = "[ALIAS]"
            print(
                f"  [{i:>4}/{len(candidates)}] {verdict:<8} c={conf:.2f} {dt_ms:5.0f}ms "
                f"{pair['a'][:28]!r:<32}<->{pair['b'][:28]!r:<32} {flag}"
            )
            # `judged_at` rides along with the verdict (#3122): the dated file
            # is appended to across invocations, and the stamp is what keeps
            # every row attributable to the judging that wrote it.
            record = {**pair, **j, "judged_at": judged_at}
            judgments.append(record)
            newly_judged += 1

        reused_total = len(selection_served) + loop_served

        # Append, not truncate (#3122): the skill's recipe runs two judging
        # invocations of one date (SKILL.md §Scheduling posture steps 1 and 3)
        # and "w" made the second erase the first's rows — 594 pairs judged on
        # 2026-10-21, 274 rows on disk. Each row carries its own `judged_at`;
        # a row count over the date is an upper bound on distinct pairs (a
        # no-limit re-run also writes cache-hit rows, tagged "cached").
        with JUDGMENT_LOG.open("a") as f:
            for r in judgments:
                f.write(json.dumps(r) + "\n")
        print(f"\n[info] judgments → {JUDGMENT_LOG}")
        print(f"[info] elapsed: {time.perf_counter() - t_start:.1f}s")
        print(f"[info] verdicts: {dict(verdict_counts)}  "
              f"({cache_hits + loop_served} from cache)")
        # A miss on a pair judged before is the cache decaying, and the report
        # says on which side the definition moved (#728).
        print(f"[info] cache misses by reason: {dict(miss_reasons)}")
        if reused_total:
            # The churn this run did NOT pay an LLM call for, in the same four
            # classes as the line above it: a class landing here rather than
            # there is the whole effect of the change (#5248). Silent at zero so
            # that a line's absence means "nothing was reused", the same reason
            # the guard-downgrade and review-flag blocks below are silent.
            print(f"[info] reused across a definition change by reason: "
                  f"{dict(reuse_reasons)} ({reused_total} pairs)")
        # After the appends, outside the loader: one row per pair from here on.
        compact = compact_verdict_cache()
        if compact["backup"] is not None:
            print(f"[info] verdict cache compacted: kept {compact['kept']} "
                  f"dropped {compact['dropped']} (backup {compact['backup'].name})")

    # Apply plan — split by confidence AND guard rails.
    # A merge-threshold pair is only truly merged if merge_allowed() passes;
    # otherwise it's downgraded to alias-only.
    to_merge: list[dict] = []
    to_alias: list[dict] = []
    guard_downgrades = Counter()
    for r in judgments:
        if r["verdict"] != "same":
            continue
        conf = r["confidence"]
        if conf < args.alias_threshold:
            continue
        allow_merge = False
        guard_reason = "below_merge_threshold"
        if conf >= args.merge_threshold:
            allow_merge, guard_reason = merge_allowed(r["a"], r["b"], neighbors)
        if allow_merge:
            to_merge.append(r)
        else:
            r["guard_reason"] = guard_reason
            guard_downgrades[guard_reason] += 1
            to_alias.append(r)

    print("\nProposal summary:")
    print(f"  merge candidates:  {len(to_merge)}")
    print(f"  alias-only:        {len(to_alias)}")
    if guard_downgrades:
        print("  merge→alias downgrades by guard:")
        for k, n in guard_downgrades.most_common():
            print(f"    {k:<30} {n}")

    # This pass proposes; `entity-resolution-sweep.py --apply` merges. Its
    # own apply path was retired on 2026-09-04 because it bypassed the
    # sweep's degraded-graph gate, its invocation ledger, its fact retagging
    # and its revert path — the four things that made the 2026-09-03
    # 151-merge mistake recoverable.
    proposals = []
    review_flags: Counter[str] = Counter()
    for r, action in [(x, "merge") for x in to_merge] + [(x, "alias_only") for x in to_alias]:
        canonical, variant = pick_canonical(r["a"], r["b"], neighbors)
        # Labelling only. `action` above is already decided — by the guards in
        # `merge_allowed` — and nothing below reads this field, so a flagged row
        # reaches the sweep as exactly the action it earned (#1894 clause 3).
        flag = name_shape_review_flag(r["a"], r["b"])
        if flag:
            review_flags[flag] += 1
        proposals.append({
            "canonical": canonical, "variant": variant, "action": action,
            "verdict": r["verdict"], "confidence": r["confidence"],
            "reason": r.get("reason", ""), "guard_reason": r.get("guard_reason"),
            "review_flag": flag,
            "cached": r.get("cached", False),
            "proposed_at": datetime.now(timezone.utc).isoformat(),
        })
    if review_flags:
        # Beside the guard-downgrade block above and in the same shape, because
        # the question a future run asks of either is "did the clause fire at
        # all" — a flag nobody counts is a flag nobody can prove is alive.
        print("  review flags (labelling only, no merge withheld):")
        for k, n in review_flags.most_common():
            print(f"    {k:<30} {n}")
    # No artifact-named row may reach the sweep from any path, including
    # `--from-candidates` / `--replay`, which skip candidate generation (#729).
    proposals = filter_artifact_proposals(proposals)
    proposals = filter_both_truncated_proposals(proposals)
    proposals.sort(key=lambda p: -p["confidence"])
    counts = emit_proposals(proposals, run_log=PROPOSAL_LOG,
                            cumulative=PROPOSAL_CUMULATIVE, latest=PROPOSAL_LATEST,
                            neighbors=neighbors)
    # The count of variants the record proposes under more than one canonical — the
    # set-level reading no per-pair guard can produce (#3536). Same two-space, labelled
    # shape as the guard-downgrade and review-flag blocks above it, and silent when zero
    # for the same reason they are: it is a thing to notice, not a statistic. It sits
    # beside the emit counts rather than above them because the number describes the
    # merged RECORD, and until `emit_proposals` has merged this run into that record
    # there is no honest value to print — printing this run's rows alone would report 0
    # for the 2026-09-30 shape, a collision formed across two runs.
    marked_variants = counts.get("multi_canonical_variants", 0)
    if marked_variants:
        print("  variants proposed under >1 canonical (labelling only, both rows "
              "kept):")
        print(f"    {'multi_canonical':<30} {marked_variants}")
    mutual = counts.get("mutual_proposal_rows", 0)
    if mutual:
        # Two rows about one pair, pointing opposite ways — the reviewer-visible
        # contradiction no per-pair guard can see (#4567). Same two-space label over
        # four-space padded entries as the `multi_canonical` block above, and silent at 0
        # for the same reason: a line printed on every run is decor. It reads the count
        # from `counts` rather than rescanning the file, because the number describes the
        # merged RECORD and only `emit_proposals` has that set in hand.
        print("  rows whose reversed pair is also live (labelling only, both rows "
              "kept):")
        print(f"    {MUTUAL_PROPOSAL_FIELD:<30} {mutual}")
    outgrown = counts.get("outgrown_merge_rows", 0)
    if outgrown:
        # The same two-space label over four-space padded entries as the guard-downgrade,
        # review-flag and `multi_canonical` blocks, and silent at 0 for the reason they
        # are: a line printed on every run is decor and gets skipped. The count is of the
        # RECORD, not of this run's rows — the rows it counts are precisely the ones this
        # run never re-judged — which is why it can only be printed once
        # `emit_proposals` has merged. Before #3758 a run that outgrew two merge rows
        # said nothing at all, and finding them meant re-implementing `merge_allowed`
        # against the file by hand.
        print("  merge rows the record has outgrown (row kept, action downgraded to "
              "alias_only):")
        print(f"    {'total':<30} {outgrown}")
        for k, n in counts["outgrown_guard_reasons"].most_common():
            print(f"    {k:<30} {n}")
    unreachable = counts.get("unreachable_canonical_rows", 0)
    if unreachable:
        # The same label-and-padded-entry shape as the block above, silent at 0 for the
        # same reason (a line printed on every run is decor). Its OWN line, not a second
        # entry under the outgrown total: that block's rows had their `action` downgraded
        # and these did not, so one number covering both would tell a reader verdicts
        # moved when none did (#4567/#1894 — labelling only). Keyed by the reason, as the
        # block above keys its entries by guard reason.
        print("  merge rows whose canonical exists in no store (row kept, action "
              "unchanged, not counted as awaiting review):")
        print(f"    {UNREACHABLE_CANONICAL_REASON:<30} {unreachable}")
    print(f"[info] {counts['run']} proposals → {PROPOSAL_LOG}")
    print(f"[info] {counts['cumulative']} total in the accumulated record; "
          f"{PROPOSAL_LATEST.name} → {PROPOSAL_CUMULATIVE.name}, so a proposal the "
          f"sweep has not reached cannot be lost by the next run")
    if counts.get("reset"):
        # Not an exit status: task #67 would go `failed` for a condition a
        # snapshot restore fixes. The run record has to say it, though — the
        # "total" line above reads healthy at 4 and at 4,000.
        print(f"[warn] the accumulated record was rebuilt from zero this run: that "
              f"total is this run's {counts['run']} proposals, not the history "
              f"(#1410). Restore {PROPOSAL_CUMULATIVE.name} from ~/.lloyd-data-snapshots "
              f"(scripts/backup/restore-data.sh) and re-run.")
    print("[info] no changes made. The sweep reads these as review input; "
          "run `entity-resolution-sweep.py` to see them in its plan.")
    # #535's three reports, in the words the item uses, printed beside #879's
    # `[summary]` line rather than replacing it. `cached` is every pair this run
    # did NOT pay an LLM call for — passed over while filling the slice plus any
    # hit inside the loop — and the split beside it is what shows the budget went
    # to new work instead of to pairs already judged.
    remaining = above_floor_remaining(above_floor_total, len(candidates), cached_skipped)
    print(f"[info] run: judged={newly_judged} "
          f"cached={cache_hits + cached_skipped + loop_served} "
          f"({cached_skipped} skipped while filling the slice, "
          f"{cache_hits + loop_served} served "
          f"in-loop) remaining-above-floor="
          f"{'unknown' if remaining is None else remaining}")
    print(run_summary(newly_judged, cache_hits + cached_skipped + loop_served,
                      above_floor_total,
                      len(candidates), args.min_score, cached_skipped,
                      compact=compact, reused_definition_changed=reused_total))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
