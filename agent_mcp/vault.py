#!/usr/bin/env python3
"""
Lloyd MCP Server: Vault — obsidian vault read/write/search and hybrid recall.

Tools:
    vault_read, vault_write, vault_overview, vault_search, vault_recall (5 tools)

Vault root: ~/obsidian/
QMD daemon: http://localhost:8181/query

Split out of agent_mcp/memory.py as part of Task #340 PR 5. Owns:
    - Vault file read/write with case-insensitive resolution
    - Audit log for writes (~/obsidian/memory/audit/writes.jsonl)
    - QMD daemon hybrid search (BM25 + vector) with stopword cleanup
    - vault_recall, the parallel doc + fact retrieval entry point

Imports from agent_mcp.retrieval for the fact-side of vault_recall
(entity extraction, graph expansion, fact ranking) — the shared core
also used by agent_mcp.facts.
"""

import asyncio
import concurrent.futures
import datetime
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Optional

from app.atomic_io import commit_lock, write_text_durable
from app.config import service_url
# The loaded-memory byte ceiling, shared with `memory_add`/`memory_replace` and
# Write/Edit. Stdlib-only module, number and wording owned by `prompt_surface`
# (#1010).
from app.memory_ceiling import memory_write_error, memory_write_warning
from mcp.types import Tool

from agent_mcp._shared import (
    VAULT,
    ErrorCode,
    _QUERY_STOPWORDS,
    _err,
    _wrap,
    get_bound_session,
)
from agent_mcp.retrieval import (
    FACT_GODNODE_THRESHOLD,
    FACT_RANK_CAP_SEED,
    FACT_RANK_CAP_GRAPH,
    _edge_counts_or_empty,
    extract_entities_from_query,
    fact_matches_tokens,
    fact_query_tokens,
    fact_score,
    get_facts_sync,
    graph_weighted_neighbors,
    recall_seeds,
    semantic_seed_k,
)
import math

logger = logging.getLogger("lloyd-vault")

# ── Constants ────────────────────────────────────────────────────────────────

AUDIT_LOG_DIR = VAULT / "memory" / "audit"
AUDIT_LOG_FILE = AUDIT_LOG_DIR / "writes.jsonl"
QMD_DAEMON_URL = service_url("qmd", "http://localhost:8181/query")

# The qmd collections vault_search fans out over and vault_recall filters on.
# `facts` is deliberately absent: qmd's `facts` collection points at
# ~/obsidian/facts, which exists and is empty — the real fact tree is
# _pipeline/vault-derived/facts and reaches retrieval through the knowledge
# graph and fact layer, not qmd. Until 2026-09-07 it was listed anyway, so one
# of every twelve fan-out requests went to an empty collection. Indexing the
# real fact tree in qmd (61k files, ~3x the index) is a separate, measurable
# decision; see qmd/GAMEPLAN.md item 4.
VAULT_SEGMENTS = [
    "memory", "knowledge", "projects", "personal", "work", "skills",
    "architecture", "lloyd", "autonomy", "backlog", "people", "plans",  # plans: indexed 2026-11-26 (#4276)
]
#: The vault's own top-level directories, for the counters (`vault_overview`, the
#: Memory page). Not the search fan-out: since 2026-11-10 `VAULT_SEGMENTS` may name
#: a collection that is not a vault directory (below), so the two lists are kept
#: apart rather than having a counter walk `~/obsidian/lloyd-architecture`.
VAULT_DIR_SEGMENTS = list(VAULT_SEGMENTS)

# ── Lloyd's own architecture docs (#1662 option (a), 2026-11-10) ─────────────
#
# The qmd `architecture` collection is `~/obsidian/architecture`: April-era copies
# of a few docs (`tools.md` 6 KB against the checkout's 89 KB) and docs
# `architecture/index.md` lists as retired, holding guaranteed floor slots in every
# recall. The current docs, `~/lloyd/architecture/*.md`, were indexed by nothing.
# `lloyd-architecture` is the collection over the checkout's docs; which of the two
# the fan-out names is `vault_search.architecture` (`vault` | `repo` | `both`).
# `architecture_collections` below is the one export of that decision:
# `apply_architecture_collection` edits this module's fan-out from it and
# `app.prefetch` splices it into its own narrower list, so a reader of either list
# is reading the same switch rather than a second copy of it. `vault_read` serves
# `lloyd-architecture/<doc>.md` from the checkout, read-only — the docs are code,
# edited and landed like code.
REPO_ARCHITECTURE_COLLECTION = "lloyd-architecture"
REPO_ARCHITECTURE_DIR = Path(__file__).resolve().parent.parent / "architecture"
#: The two spellings of "the architecture docs", in the order mode `both` names
#: them: the vault's clone, which is the slot `VAULT_SEGMENTS` ships with, then the
#: checkout's live docs. `architecture_collections("both")` returns it whole.
_ARCH_PAIR = ("architecture", REPO_ARCHITECTURE_COLLECTION)
# Over-request factor for the unrestricted path in `_qmd_daemon_search`, and the
# ceiling on it. `limit` is the size of the *answer*; these size the *pool* it is
# ranked out of.
#
# The factor used to be 2, for two reasons that are now both on the other side of
# the argument. (1) `subliminal` re-indexes the whole vault, so every hit arrived
# twice — that duplication is gone now the unrestricted path names its segments
# (#504). (2) qmd derives its retrieval width from `limit`, so a bigger ask widens
# the pool — true, and now the whole point: for the eval query
# `kg-maintenance-tasks` a 40-row pool yields 0 of its 5 expected documents, 60
# yields 1, and 240 yields all five (measured 2026-09-14 on the live daemon, named
# segments, rerank on). 3x keeps a small caller's pool a real pool (limit 5 -> 15)
# and `QMD_POOL_MAX` stops the factor running away for a caller already asking for
# hundreds — `vault_search`'s `max_results` reaches it, and so does the doc leg's
# own `RECALL_DOC_POOL`.
#
# "Measured free" was true of the *global* arm. On the named arm — the one #504
# switches to — the ask is the only thing that decides how much qmd does. What it
# costs was quoted here for a while as a pair of ~100-200 ms figures labelled
# "rerank on, warm"; they were CACHED REPEATS. `_qmd_daemon_search` warns two
# screens below that the daemon caches query embeddings so a sequential A/B
# measures arm order, and the figures priced here had been taken off exactly that
# cache. Re-priced 2026-09-18 by two rounds, 3 and 5 samples per cell, live
# daemon, named segments, a fresh never-seen query text per sample, rerank ON:
# 2,161-2,291 ms FRESH at a 40-row pool, 3,672-4,027 ms FRESH at 240. The
# identical repeat of a query the daemon had already run at 240 came back in
# 119-183 ms, CACHED — which is the shape those old figures had, and it understates
# the same unseen request by 20-34x. The rerank is the whole difference: the same
# 240-row ask with the cross-encoder skipped returns in 150-210 ms FRESH, so what
# the widening bought is roughly 1.5-1.7 s of cross-encoding rows 41-240 per named
# recall.
#
# So the widening is not free, and the number that governs it is no longer a
# sample in a comment: `LATENCY_BUDGET_MS` in
# `workers/sources/automod_regression.py` sets the ceiling this shape is read
# against (nightly 4,800 ms, set over the worst nightly run on disk at 4,408.0 ms,
# which is `nightly-20260904-20260904-060219.json` — nine days before #504) and
# reports one that crosses it (#1129).
QMD_POOL_FACTOR = 3
QMD_POOL_MAX = 240
# The ask `vault_search` makes for a scope nested below a collection
# (`knowledge/youtube/X`), whose prefix is applied after qmd answers (#670).
# Every row of the collection outside the prefix competes for the same slots,
# so the ask is widened and then trimmed back to `max_results`. It is a guess at
# how much of a collection a subfolder is outranked by, not a measurement;
# `QMD_POOL_MAX` bounds what it can cost.
SCOPED_POOL_FACTOR = 10
SCOPED_POOL_MIN = 100
# The size of the pool `_vault_recall`'s document leg ranks its answer out of,
# asked for by name because it is the recall path's decision, not a property of the
# search: `vault_search` and the entity lookup ask for a document list and take
# `QMD_POOL_FACTOR` times it, which is right for them and not nearly deep enough
# here. The value is `QMD_POOL_MAX` for one reason — for the query this replaced,
# "which autonomy tasks maintain the knowledge graph?", the daemon returned 1 of the
# 5 expected files at a 60-row pool, 3 at 120 and all 5 at 240 (live daemon, named
# segments, rerank on, measured 2026-09-14). Asking for the whole pool also means
# `QMD_POOL_FACTOR` has nothing left to widen, so the ask, the fold and the
# pre-rank slice are one number stated once.
RECALL_DOC_POOL = QMD_POOL_MAX

# ── Global fusion (2026-09-19): rank 40 well-chosen rows instead of 240 ───────
#
# Why the pool above had to be 240 is a fusion artefact, not a property of the
# corpus. qmd handed RRF one list per search per collection, and RRF reads ranks
# only: every collection's #1 ties with every other's, so a document ranked fifth
# in the one relevant collection lands near fused position 50 of an eleven-
# collection request. #504 kept it by ranking everything, and the cross-encoder
# is compute-bound on the 3090 (~56 rows/s; 4, 8 and 16 ranking contexts measure
# 4.03 / 3.98 / 4.16 s) — so a recall cost ~4.2 s alone, and at loop depth 4
# several of them queue on one daemon: 20-60 s each, past the 15 s client timeout
# (p99 20.4 s over 13,852 recalls; 1.3% timed out).
#
# The fork's `fusion: "global"` runs each search ONCE across the named
# collections and merges by score (BM25 and cosine are comparable inside one
# index), so the fused head is the best documents anywhere. What a global ranking
# costs is a small collection outscored wholesale: `autonomy` (36 task files —
# front matter and an activity log, poor lexical AND semantic matches for a
# natural question) lost every expected file, ranks 116-352. `collectionFloor`
# guarantees that collection's best five per search a look from the reranker.
#
# Pinned eval, 20 queries, full `_vault_recall`, rerank cache cleared per arm
# (qmd/WORKLOG.md 7.4 has every arm):
#
#     fusion      pool  floor        doc_hit  doc_recall  MRR    NDCG@10  recall
#     collection  240   -            1.00     0.610       0.497  0.582    ~4.7 s   <- was
#     collection   40   -            0.80     0.525       0.477  0.515
#     global       40   -            0.95     0.558       0.512  0.588    ~1.3 s
#     global       40   autonomy=5   1.00     0.578       0.532  0.603    ~1.4 s   <- deployed 09-19
#     global       60   autonomy=5   1.00     0.546 MRR, 0.602 NDCG — inside the noise of 40
#
# n=20, so read 0.02 as noise: hit rate is at parity, MRR and NDCG are up, and
# doc_recall is down 0.03 (about one expected document across the set). The
# floor was chosen by reading this eval's misses, which is a fitting risk stated
# here rather than hidden; what justifies it is the structure of that collection,
# and the durable fix is making task files retrievable (index their
# `description`), after which the floor can go.
#
# **Re-measured on the 87-query set (2026-09-21, #1335), and the autonomy-only
# floor did NOT hold.** One pinned snapshot per comparison, paired per query
# against collection-240, 95% bootstrap intervals; p50 is per-query recall on the
# pin beside the live daemon:
#
#     arm                               doc_hit                doc_recall             MRR     p50
#     collection 240 (was)              0.563                  0.411                  0.166   7.5 s
#     global 40, autonomy=5             -0.115 [-0.195,-0.034] -0.085 [-0.158,-0.018] +0.025  1.9 s
#     global 40, autonomy/arch/skills=5 -0.069 [-0.138,+0.000] -0.050 [-0.110,+0.008] +0.035  2.2 s  <- deployed
#     global 40, every collection=2     -0.092 [-0.172,-0.023] -0.071 [-0.138,-0.008] +0.024  2.1 s
#     global 60, autonomy/arch/skills=5 -0.057 [-0.115,+0.000] -0.041 [-0.091,+0.004] +0.039  2.8 s
#     global 80, autonomy=5             -0.103 [-0.172,-0.046] -0.083 [-0.144,-0.029] +0.029  3.1 s
#
# NDCG@10 is inside +-0.06 of zero on every arm. What global fusion loses is HITS,
# and it loses them the way it lost autonomy's: the small collections are
# outscored wholesale. `skills/retrieval-eval/SKILL.md` alone was four of the
# twelve queries global-40 lost (global rank 78 or past 240, where per-collection
# fusion had it at 13-50). A wider pool barely helps (80 is no better than 40);
# floors on the small collections do. `architecture` (36 docs) and `skills` (249)
# join `autonomy` (36). The remaining gap is -0.07 on doc_hit with an interval
# that only just reaches zero: the best FAST setting measured, not a proven
# equivalent. The 7.5 s per recall that buys the rest is not on offer (Alan,
# 2026-09-21); a deep pool at speed is #1336's route (djev on GPU 2).
#
# `RECALL_QMD_FUSION = "collection"` is the kill switch: it restores the old
# request exactly, 240-row pool included. An older daemon ignores the two new
# keys, which would mean per-collection fusion at a 40-row pool — the worst arm
# above — so `recall_doc_pool()` is what the doc leg asks for, never the
# constant directly.
RECALL_QMD_FUSION = "global"
RECALL_GLOBAL_DOC_POOL = 40
RECALL_COLLECTION_FLOOR = {"autonomy": 5, "architecture": 5, "skills": 5}


# ── djev ranks the recall (#1336, 2026-09-21) ────────────────────────────────
#
# qmd's cross-encoder is compute-bound on the 3090 it shares with TTS, the
# desktop and the regression pin (~2.2 s p50 for the 40-row pool above, 5-8 s
# under the pin). djev (GPU 2) ranks listwise in one read. Measured on the
# 87-query pinned eval, every arm reordering EXACTLY the same candidates:
#
#     same <=32-row pool, ordered by     doc_hit  MRR    NDCG@10  recall p50
#     qmd cross-encoder                  0.425    0.193  0.214    1.04 s
#     djev, 160 chars, one read          0.471    0.249  0.274    0.51 s
#     djev, full candidates, one read    0.437    0.226  0.251    0.87 s
#     fusion order, nothing              0.414    0.155  0.179    0.15 s
#
# djev beat the cross-encoder on the same pool (doc_hit +0.046 [+0.011,+0.092],
# NDCG +0.060 [+0.004,+0.114]), and shorter candidates beat longer ones. The
# shape then chosen, against the cross-encoder path above on the same pin:
#
#     global 40 + floors 5 + cross-encoder     0.494  0.201  0.234    2.18 s
#     head 20 + floors 2/2/2, djev 160 x1      0.517  0.256  0.275    0.52 s  <- deployed
#       paired: doc_hit +0.023 [-0.057,+0.103]  doc_recall -0.005 [-0.067,+0.058]
#               MRR +0.055 [-0.011,+0.122]      NDCG +0.041 [-0.028,+0.109]
#
# Equivalent on every metric and 4x faster, which is a win by Alan's rule. A
# repeat of one read gave the same outcome on 87/87 queries, though its scores
# do not repeat exactly (`architecture/djev.md` §8.2); `samples:
# "auto"` cost 200 ms and ranked worse; 100 chars lost hits and 240 ranked
# worse. The ceiling is the pool, not djev: no ~32-row pool holds as many
# findable documents as collection-240 did, and djev cannot rank more than the
# 32 rows one 128-token canvas holds (`djev.CANVAS_CHUNK_QUESTIONS`).
#
# `RECALL_RERANKER = "qmd"` is the kill switch: the request above, byte for
# byte. A djev that does not answer (down, timed out, a split canvas) sends the
# recall down that same path, counted and announced by `app/qmd_health.py`, so
# an outage costs speed, never quality. `djev.enabled` false means "qmd".
RECALL_RERANKER = "djev"

# ── The keyword leg ORs its terms (2026-09-21) ───────────────────────────────
#
# qmd's lex leg used to AND every non-stopword term, so a natural-language
# question matched only documents holding every one of its words: over the
# 87-query set the lex leg alone had an expected document within its top 32
# for 11% of them (AND) against 36% (OR), and within its top 240 for 13%
# against 54%. End to end on one pin, djev ranking, paired against AND:
#
#     doc_hit +0.011  doc_recall +0.033  MRR +0.028  NDCG +0.042 [-0.005,+0.094]
#     p50 510 ms against 494 ms
#
# and on the cross-encoder fallback path doc_hit +0.046, doc_recall +0.050.
# `lexWeight` 0.5 and 2 measured inside the noise of 1, so it stays unset. The
# fork's `lexMode` is opt-in (qmd fork, `buildFTS5Query`); a daemon that predates
# it ignores the key and ANDs, which is exactly the old request.
RECALL_LEX_MODE = "or"
RECALL_DJEV_HEAD = 20
RECALL_DJEV_FLOOR = {"autonomy": 2, "architecture": 2, "skills": 2}


def architecture_collection_mode() -> str:
    """`vault_search.architecture`: `repo` (the checkout's docs), `vault` (the
    qmd `architecture` collection) or `both`. Anything else reads as `vault`, and
    `architecture_collections` is what turns the answer into collection names."""
    try:
        from app.config import CONFIG
        mode = str(((CONFIG or {}).get("vault_search") or {}).get("architecture", "vault"))
    except Exception:  # noqa: BLE001
        mode = "vault"
    return mode if mode in ("vault", "repo", "both") else "vault"


def architecture_collections(mode: str | None = None) -> list[str]:
    """The architecture collection name(s) `vault_search.architecture` names:
    `["architecture"]` for `vault`, `["lloyd-architecture"]` for `repo`, and both
    for `both`, in `_ARCH_PAIR`'s order. `mode` defaults to the config's value.

    This is the only place that turns that setting into a collection name. It
    exists because the mapping used to be written twice — here, and as a
    `== "repo"` ternary in `app/prefetch.py` — and the second copy honoured one of
    the three modes, so the deployed `both` reached the explicit tools' fan-out and
    never reached the leg that injects `<vault-context>` into every turn, which
    kept serving the vault's stale clone of these docs (#4392). An importer that
    needs a narrower list than `VAULT_SEGMENTS` splices *this* into it, as prefetch
    does; anything that maps mode→name itself is the same bug returning."""
    mode = architecture_collection_mode() if mode is None else mode
    if mode == "both":
        return list(_ARCH_PAIR)
    if mode == "repo":
        return [_ARCH_PAIR[1]]
    return [_ARCH_PAIR[0]]


def apply_architecture_collection(mode: str) -> None:
    """Name the collections `architecture_collections(mode)` returns in the search
    fan-out and the recall floors. In place, so `from agent_mcp.vault import
    VAULT_SEGMENTS` elsewhere (the memory router, the eval) follows.

    The fan-out's architecture slot keeps its position and takes the first returned
    name — `architecture`, except under `repo`, where it is the checkout's — and a
    second name (`both`) is appended, which is where the fan-out has always carried
    it. The recall floors follow the slot, never the second name: under `both` the
    checkout copy is searched with no floor, which is what the #1662 A/B measured."""
    wanted = architecture_collections(mode)
    head, *added = wanted
    rebuilt: list[str] = []
    slot_taken = False
    for seg in VAULT_SEGMENTS:
        if seg in _ARCH_PAIR:
            if not slot_taken:
                rebuilt.append(head)          # the slot keeps its position
                slot_taken = True
            continue                          # a second slot from a prior `both`
        rebuilt.append(seg)
    rebuilt.extend(name for name in added if name not in rebuilt)
    VAULT_SEGMENTS[:] = rebuilt
    # The floored quota belongs to the slot, not to the spelling that held it, so
    # it moves with `head` and never lands on the appended `both` name.
    for floors in (RECALL_COLLECTION_FLOOR, RECALL_DJEV_FLOOR):
        quota = 0
        for name in _ARCH_PAIR:
            if name in floors:
                quota += floors.pop(name)
        if quota:
            floors[head] = quota


apply_architecture_collection(architecture_collection_mode())
# The pool this ranker orders is deliberately NOT a number written here. It is
# derived from the canvas the engine is served with — `recall_djev_pool()`,
# reading `app/djev.py` at call time (#2112) — so the width lives in exactly one
# place and a narrower engine moves the pool with no second constant to edit. At
# the declared 128 that is 32 rows, which head + floors can never pass:
# 20 + (2+2+2) x 2 searches, or 18 + (2+2+2+1) x 2 with the episodic floors on.
RECALL_DJEV_CHARS = 160
RECALL_DJEV_SAMPLES = 1
RECALL_DJEV_TIMEOUT_S = 4.0


# ── Episodic floors (#1485, ON since 2026-09-25 via config) ──────────────────
#
# Chat transcripts (qmd `sessions`) are indexed but outside `VAULT_SEGMENTS`, so
# no recall could reach "what did we decide about X last week". On, the doc leg
# names `sessions` as an extra collection with a floor of 1, and the djev head
# shrinks 20 -> 18 so head + floors still fit one 32-row canvas:
# 18 + (2+2+2+1) x 2 = 32. A floored transcript that echoes the query, or is the
# caller's own session, is dropped (`agent_mcp/transcript_self_hit.py`, #1511).
#
# Measured 2026-09-25 (`eval/measurements/episodic-recall-2026-09-25.md`), arms
# interleaved on the live daemon + djev: on 33 paraphrased recall questions about
# past chats, doc_hit 0.000 -> 0.697 [+0.55, +0.85]; on the 79-query doc gold set
# doc_hit +0.000 [-0.063, +0.076], MRR -0.014 [-0.059, +0.032] (an A/A of today's
# recall moved MRR -0.016: djev does not repeat itself); p50 +30 ms. Adding
# `autonomy-runs` too (head 16) cost doc MRR -0.041 [-0.082, -0.004].
#
# Flipped on the second pass (same write-up), once the pin sent the request
# (below) and only chat transcripts survive (`RECALL_EPISODIC_CHAT_ONLY`): on the
# pinned 79-query gold set, both arms fresh djev, doc_hit +0.000 [-0.051, +0.051],
# MRR +0.031 [-0.001, +0.066], +9.5 ms p50 (unfiltered, the background exports
# had cost doc_hit -0.025 [-0.076, +0.025]); on LloydMemEval v1 dev with its
# sessions indexed, correct_strict +0.288 [+0.232, +0.348] (n=267), multi_session
# +0.271 [+0.146, +0.396] (n=48); 33 real past-chat questions 0 -> 0.727.
#
# The switch is `retrieval.recall.episodic_floors` in config.yaml, read by
# `recall_episodic_floors()` — the one reader the doc leg and
# `scripts/automod/evalpin.production_payload` share, so the regression pin
# warms and judges exactly the request production sends. The pin's snapshot is
# a VACUUM INTO of the whole live index, so it carries the `sessions` documents,
# and `PinnedCorpus` refuses a snapshot missing any collection the request names.
# `RECALL_EPISODIC_FLOORS` is a test/eval override (None = read config);
# `LLOYD_RECALL_EPISODIC=0` forces it off (tests/conftest.py sets it).
RECALL_EPISODIC_FLOORS: Optional[bool] = None
RECALL_EPISODIC_KILL_ENV = "LLOYD_RECALL_EPISODIC"
RECALL_EPISODIC_FLOOR = {"sessions": 1}
RECALL_EPISODIC_DJEV_HEAD = 18


def recall_episodic_floors() -> bool:
    """Whether the recall doc leg names the episodic floors (#1485). Fails closed."""
    if RECALL_EPISODIC_FLOORS is not None:
        return bool(RECALL_EPISODIC_FLOORS)
    if os.environ.get(RECALL_EPISODIC_KILL_ENV, "").strip() == "0":
        return False
    try:
        from app.config import CONFIG
        block = (((CONFIG or {}).get("retrieval") or {}).get("recall") or {})
        return bool(block.get("episodic_floors", False)) if isinstance(block, dict) else False
    except Exception:  # noqa: BLE001 — no config means today's request
        return False


def recall_reranker() -> str:
    """Who orders the recall's document pool: "djev" or "qmd"."""
    if RECALL_RERANKER != "djev":
        return "qmd"
    try:
        from app import djev
        return "djev" if djev.enabled() else "qmd"
    except Exception:  # noqa: BLE001 — no djev client means the cross-encoder
        return "qmd"


def recall_djev_pool() -> int:
    """Rows the djev ranker orders: what one served canvas holds (#2112).

    Read through `djev.canvas_rows()` at CALL time, never copied into a constant
    here. An import-time product of another module's constant is frozen at import
    — so the two numbers agree only until someone edits one, and nothing in the
    running system would ever say so: `GET /health` on the engine answers only
    `{"status": "ok"}` and has no width to report. Re-reading it is also what
    makes the width testable at all: a fixture that declares a narrower canvas
    moves this and the recall's request with it, with no second constant to edit.

    The head and the floors are NOT derived and must not become derived. They
    are measured numbers — 18 + (2+2+2+1) x 2 = 32 with the episodic floors on —
    and `tests/test_episodic_recall.py` checks that arithmetic against this
    function's value, which is why it reads a function and not a literal.
    """
    from app import djev
    return djev.canvas_rows()


def recall_doc_leg_shape(reranker: str | None = None) -> dict:
    """What the recall's document leg asks qmd for. The one definition the doc
    leg and `scripts/automod/evalpin.production_payload` both read."""
    episodic = recall_episodic_floors()
    # Off, the shape is today's dict exactly — no `extra` key at all.
    extra = {"extra": list(RECALL_EPISODIC_FLOOR)} if episodic else {}
    if (reranker or recall_reranker()) == "djev":
        return {"limit": recall_djev_pool(),
                "candidateLimit": RECALL_EPISODIC_DJEV_HEAD if episodic else RECALL_DJEV_HEAD,
                "rerank": False,
                "floor": {**RECALL_DJEV_FLOOR, **(RECALL_EPISODIC_FLOOR if episodic else {})},
                "lexMode": RECALL_LEX_MODE, **extra}
    pool = RECALL_GLOBAL_DOC_POOL if RECALL_QMD_FUSION == "global" else RECALL_DOC_POOL
    return {"limit": pool, "candidateLimit": pool, "rerank": RECALL_QMD_RERANK,
            "floor": {**RECALL_COLLECTION_FLOOR, **(RECALL_EPISODIC_FLOOR if episodic else {})},
            "lexMode": RECALL_LEX_MODE, **extra}


def recall_doc_pool() -> int:
    """Rows the recall doc leg asks qmd to return: the pool its ranker orders."""
    return recall_doc_leg_shape()["limit"]

VAULT_EXCLUDE_DIRS = {"templates", "images"}
VAULT_EXCLUDE_FILES = {"tags.md"}

# Demotion patterns for auto-generated "memory churn" files. These all
# lexically contain whatever the user was discussing recently and crowd
# out canonical knowledge sources. Covers:
#  - `memory/YYYY-MM-DD.md` — daily session transcripts
#  - `memory/pipeline/**` — auto-generated pipeline state / skill candidate files
# Other memory/ subdirs (learnings, alan, autonomy-pipeline) NOT demoted —
# they tested as containing genuinely-useful aggregate content.
# Tunable via `demote_daily_logs` + `demote_factor` params on _vault_recall.
_DAILY_LOG_RE = re.compile(
    r"(?:^|/)memory/(\d{4}-\d{2}-\d{2}\.md|pipeline/)"
)
DAILY_LOG_DEMOTE_FACTOR = 0.4

# vault_recall's production defaults, named so eval/run_eval.py can import
# them instead of restating them. The nightly eval ran with graph_rerank
# False and alpha 0.5 while production ran True and 0.3 — it was measuring a
# configuration nothing serves (2026-09-03 review).
# graph_rerank went default-on 2026-05-12 for a measured +6-13% MRR. That
# measurement was never repeated after the graph was rebuilt, and the eval
# that would have caught it ran with rerank OFF — it was scoring a
# configuration production did not serve.
#
# Measured 2026-09-04 on the 20-query set, with the god-node penalty fixed
# (it had been a no-op: the degree map was cased, the voter keys lowercased,
# so every lookup missed and every voter was divided by the same constant):
#
#     rerank off              MRR 0.500   NDCG@10 0.601   3445 ms
#     rerank on, alpha 0.30   MRR 0.386   NDCG@10 0.497   4297 ms
#     rerank on, alpha 0.50   MRR 0.411   NDCG@10 0.503
#     rerank on, alpha 0.70   MRR 0.402   NDCG@10 0.520
#     rerank on, alpha 0.85   MRR 0.419   NDCG@10 0.539
#     rerank on, alpha 0.30, penalty still broken  MRR 0.436  NDCG@10 0.535
#
# Off wins at every alpha and is faster. The knob stays; the default flips.
# That was n=20. Scaled from the 87-query set, where a paired MRR difference
# carries a 95% interval of about +-0.06 (#1335, 2026-09-21), a paired gap at
# n=20 is uncertain to about +-0.11: "off wins" rests on off winning at all five
# alphas, not on any single gap being clear of noise.
RECALL_GRAPH_RERANK = False
RECALL_RERANK_ALPHA = 0.3      # only consulted when rerank is explicitly on

# djev re-ranking of the head of the pool, on GPU 2's idle decision engine.
# OFF, and the constant is what makes flipping it an adoption decision with an
# eval result behind it rather than a default that drifted on.
#
# Measured 2026-09-20 by inverse-cloze over 14 trials of 16 candidates: djev
# MRR 0.766 / recall@1 0.64, against 0.498 / 0.29 for lexical Jaccard and
# 0.146 / 0.00 for random, at 662 ms for 16. But Jaccard is a WEAK baseline
# and the comparison that decides adoption is against qmd's own reranker on
# the labelled set — `eval/run_eval.py --djev-rerank`, which is the only
# reason this arm exists in the handler at all. A shadow log has no labels
# and cannot answer it.
#
# 12 rather than 16: listwise `label_mass` measured 0.446, 0.807 and 0.965 at
# n=16 on three corpora, so 16 is the edge of the safe window. `app/djev.py`
# carries the numbers.
#
# Re-measured on the 87-query set over global fusion (#1335, 2026-09-21, one
# pinned snapshot, two runs per arm, paired per query against the baseline):
# top 12 is +0.053/+0.055 MRR, 95% interval [-0.002,+0.112] and [-0.001,+0.107],
# 15-16 queries better against 7-8 worse; top 8 is +0.048/+0.050 with intervals
# down to -0.007. Consistent in sign, half the n=20 step, never clear of zero, and
# +0.4-0.5 s on every recall. A change that is slower has to show a gain, so the
# arm stays off; a djev that REPLACES the cross-encoder only has to match it
# (#1336).
RECALL_DJEV_RERANK = False
RECALL_DJEV_RERANK_TOP = 12

# ── Saying so when a knob the caller set cannot take effect (#1372) ─────────
#
# #1336 made djev the recall's RANKER, so the first arm of the dispatch takes
# every production call and the `elif` below it that reads `djev_rerank` runs
# zero times — the knob is now inert twice over, once from `RECALL_DJEV_RERANK`
# and once from the ranker. It was still advertised in `vault_recall`'s own tool
# schema when #1372 was filed, and the triage probe confirmed what a caller
# learned from sending it: nothing. Zero shadow rows, zero `_djev_rerank_pool`
# calls, a normal-looking recall — djev-as-ranker when djev-as-reranker was
# asked for, a different decision, reported as silence.
#
# So a result that was not shaped by a knob the caller set names the knob and
# why. A log line is not the fix: the caller reads the result, and the
# alternative — refusing the call — would make an eval harness that passes the
# knob unconditionally unable to recall at all.
RECALL_UNUSED_KNOBS_KEY = "recall_knobs_ignored"
RECALL_ARM_UNUSED_NOTE = (
    "djev_rerank / djev_rerank_top took no effect: the djev rerank arm applies "
    "only when qmd is the recall's ranker, and djev ranked this recall, so the "
    "ordering you got is djev-as-ranker, not djev-as-reranker")
RECALL_KNOB_STRIPPED_NOTE = ("stripped at the tool boundary: eval-only knob, "
                             "and production holds its measured value")
#: The two eval knobs whose inertness has a second cause besides the strip.
_RECALL_ARM_KNOBS = frozenset({"djev_rerank", "djev_rerank_top"})

# Evaluation knobs: read out of `params` by `_vault_recall` for its in-process
# callers (`eval/run_eval.py`, the retrieval tests), and deliberately NOT
# settable by a tool call. Until 2026-09-23 the `vault_recall` schema declared
# all seven, which cost every turn their descriptions for knobs that 0 of 98
# recorded calls ever passed and that production holds at measured values.
# Dropping them from the schema alone would have left them readable from the
# wire under names no schema declares, the surface the #843 review refused for
# `seed_top_k`, so `call_tool` strips them before the handler sees the
# arguments. tests/test_retrieval.py pins both halves.
RECALL_EVAL_KNOBS = frozenset({
    "expand_graph", "graph_rerank", "rerank_alpha", "graph_top_k", "graph_hops",
    "djev_rerank", "djev_rerank_top",
})
RECALL_DEMOTE_DAILY_LOGS = True
RECALL_GRAPH_TOP_K = 5
RECALL_GRAPH_HOPS = 1
# Production's default for graph-expanded recall, named so a claim about it can
# be checked against something. `_vault_recall` reads exactly this when the
# caller omits `expand_graph`, and `eval/run_eval.py` compares its own run
# against it. The eval runs the graph expanded as a deliberate measurement
# choice, so production-match for this knob is false on every default eval run —
# it used to be asserted true by a conjunction term that compared a `store_true`
# flag with itself (#1000).
RECALL_EXPAND_GRAPH = False
# How many of the query's ranked entities become seeds. Raised from 5 to 10 in
# the graph-consistency work: ties at low scores can knock out the canonical
# entity — "Knowledge Graph Consistency" and "Knowledge Graph System" both
# score 0.27 for one query, and with k=5 the canonical one is cut off — so the
# wider slice won and stayed. What did NOT win was the number itself: it lived
# here as the literal `[:10]` inside `_vault_recall` and in `eval/run_eval.py`
# as two literal `[:5]`s, so from 2026-09-11 the nightly eval scored entity
# metrics against a seed set production never assembles (#843). `entity_hit` is
# a union with seeds FIRST and largest, and the error is one-directional: a
# query whose 6th-to-10th seed is the gold entity is a miss in the eval and a
# hit in production. One name, imported by the eval, is the whole fix.
# Deliberately NOT in the `vault_recall` tool schema, and — unlike `demote_factor`,
# `grep_code` and `graph_lookup`, which the schema also omits but this module
# still reads out of `params` — deliberately NOT readable from `params` either.
# `_vault_recall` is registered as the `vault_recall` handler (vault.py:1430) and
# `call_tool` hands it the client's argument dict raw, so a width taken from
# `params` would be an agent-settable retrieval knob under a name no schema
# declares — the "stray key changes retrieval" surface the review of #843
# refused. It is a keyword-only argument instead, so only an in-process caller
# can set it, and the only one that does is the eval, whose job is measuring a
# width. tests/test_retrieval.py pins that a raw MCP call ignores the key.
RECALL_SEED_TOP_K = 10

# qmd's own cross-encoder reranker, distinct from graph_rerank above. This
# client sent `skipRerank: true` on every request from the day it was
# written, and published qmd 2.8.3 silently ignored that key — it only
# reads `rerank` — so vault_recall has been reranked all along. The fork
# in ~/lloyd/qmd honours the flag, which is how the cost of skipping was
# finally measured, 2026-09-07, corpus pinned on identical index snapshots:
#
#     qmd rerank on    MRR 0.484   NDCG@10 0.590   doc_hit 0.95
#     qmd rerank off   MRR 0.323   NDCG@10 0.450   doc_hit 0.85
#
# n=20; at that size a paired MRR gap is uncertain to about +-0.11 (scaled from
# the +-0.06 measured at n=87, #1335), so 0.16 is clear of it, if not by much. The old docstring's "rarely changes top-1"
# was measured against a daemon that never turned it off. Prefetch still
# skips it explicitly (app/prefetch.py) because it runs inside a latency budget.
RECALL_QMD_RERANK = True

# Canonical-source prefixes for graph_lookup boost. When a graph-derived
# entity name resolves to a file under one of these prefixes, treat it as
# a strong signal — the user almost certainly wants this file, not the
# memory log that mentions it.
_CANONICAL_PREFIXES = (
    "autonomy/", "skills/", "backlog/", "architecture/", "lloyd-architecture/",
    "knowledge/", "facts/",
)

# Source-code grep fallback. QMD's index covers `~/obsidian/` only, so
# questions about Lloyd internals (`vault_recall`, `FACT_GODNODE_THRESHOLD`,
# etc.) return nothing relevant. When the query mentions identifier-like
# tokens AND QMD's hit count is thin, fall back to ripgrep over the
# code roots and merge results.
LLOYD_HOME = Path(__file__).resolve().parent.parent
# `LLOYD_CODE_ROOT` repoints the grep corpus, the way `LLOYD_FACTS_ROOT` and
# `LLOYD_KG_DB` repoint the fact tree and the knowledge graph.
#
# It exists because this retriever searches the repository it ships in, which
# makes the code both the thing under test and part of the corpus. The paired
# quality comparison checks the previous commit out into a worktree and runs
# both arms against the live vault — and each arm then grepped ITS OWN source.
# Measured 2026-09-07 on a promotion that touched only an inject string:
# `lloyd-vllm-rel` returned six different files per arm, and ndcg10 and mrr_doc
# each moved 0.0060 with the qmd corpus pinned and no retrieval code changed at
# all. Any commit large enough to add prose to `app/` or `scripts/` moves the
# document metrics, for reasons that have nothing to do with retrieval quality.
#
# Pointing both arms at one tree makes the document corpus identical across
# them. Unset, behaviour is exactly as before: grep this checkout.
_CODE_ROOT = Path(os.environ["LLOYD_CODE_ROOT"]).resolve() \
    if os.environ.get("LLOYD_CODE_ROOT") else LLOYD_HOME
# The same tree, named. `eval/run_eval.py` records it in its artifact (#1374)
# because it is the second half of the document corpus: two runs whose qmd
# vector counts agree but whose keyword leg grepped different checkouts did not
# score the same thing. It is a public name so the recorder reads THE value the
# grep below uses rather than re-deriving it from the env a second way.
LLOYD_CODE_ROOT = _CODE_ROOT
LLOYD_CODE_ROOTS = [
    _CODE_ROOT / "agent_mcp",
    _CODE_ROOT / "app",
    _CODE_ROOT / "scripts",
    _CODE_ROOT / "workers",
]
LLOYD_CODE_PREFIX = str(_CODE_ROOT) + "/"
# Match Python-style identifiers >=4 chars that look code-like:
#   - have an underscore (vault_recall, _relationships)
#   - OR have 2+ uppercase chars (FACT_GODNODE, KGMentionClassifier)
#   - OR have a dot-extension (vault.py, relationships.json)
_IDENT_RE = re.compile(r"\b[a-zA-Z_][a-zA-Z0-9_]{3,}\b")
_DOTTED_FILE_RE = re.compile(r"\b[a-zA-Z_][a-zA-Z0-9_]{2,}\.(?:py|json|md|yaml|yml|toml|sh)\b")


def _identifier_tokens(query: str) -> list[str]:
    """Pull identifier-like tokens from a query for the grep fallback.
    Returns dedup'd list preserving order; bounded to 4 to cap subprocess work.
    """
    out, seen = [], set()
    for m in _DOTTED_FILE_RE.finditer(query):
        t = m.group(0)
        if t.lower() not in seen:
            seen.add(t.lower()); out.append(t)
    for m in _IDENT_RE.finditer(query):
        t = m.group(0)
        if "_" in t or sum(1 for c in t if c.isupper()) >= 2:
            if t.lower() not in seen:
                seen.add(t.lower()); out.append(t)
    return out[:4]


def _grep_lloyd_code(query: str, limit: int = 8, timeout: float = 2.0) -> list[dict]:
    """Ripgrep the Lloyd code roots for identifier-like tokens in `query`.
    Returns QMD-shaped result dicts so they merge cleanly. Empty if no
    identifier tokens or rg fails."""
    idents = _identifier_tokens(query)
    if not idents:
        return []
    roots = [str(r) for r in LLOYD_CODE_ROOTS if r.exists()]
    if not roots:
        return []
    found: dict[str, dict] = {}
    for rank, ident in enumerate(idents):
        try:
            proc = subprocess.run(
                ["rg", "--files-with-matches", "--type-add=src:*.{py,ts,tsx,js,sh,yaml,yml,toml,json}",
                 "--type", "src", "-F", ident, *roots],
                capture_output=True, text=True, timeout=timeout,
            )
        except (subprocess.TimeoutExpired, FileNotFoundError):
            continue
        # Sorted before the `limit` cut. rg searches in parallel and prints
        # files as its threads finish, so the same query on the same tree
        # admitted a different 8 files from run to run (7 of 81 gold queries
        # on 2026-09-21). That made the recall's pool, and so djev's input,
        # vary, and the regression check read the difference as a change.
        for path in sorted((proc.stdout or "").splitlines()):
            if not path:
                continue
            rel = path.removeprefix(LLOYD_CODE_PREFIX)
            if rel in found:
                continue
            # Score: 0.5 for top match per ident, decaying; behind QMD rank-1 (1.0)
            # but ahead of QMD rank-3 (0.33). Multiple-ident match files rise.
            base_score = 0.5 / (1 + 0.15 * rank)
            found[rel] = {
                "file": rel,
                "title": Path(path).name,
                "snippet": f"[code match: {ident}]",
                "score": round(base_score, 4),
            }
            if len(found) >= limit:
                break
        if len(found) >= limit:
            break
    return list(found.values())

CONSOLIDATION_MIN_RESULTS = 4
CONSOLIDATION_TIMEOUT = 10


def _consolidation_endpoint() -> tuple[str, str]:
    """Resolve (chat_completions_url, model_name) for vault consolidation.

    Uses the alias resolver so when `secondary_enabled: false` the call
    routes to primary instead of the dead :8091 endpoint.
    """
    try:
        from app.config import resolve_model_alias, _get_model_cfg
    except Exception:
        return ("", "")
    name = resolve_model_alias("secondary")
    cfg = _get_model_cfg(name) or {}
    base = cfg.get("base_url") or cfg.get("env", {}).get("ANTHROPIC_BASE_URL", "")
    if not base:
        return ("", name)
    return (f"{base.rstrip('/')}/v1/chat/completions", name)

CONSOLIDATION_SYSTEM_PROMPT = (
    "You are a memory consolidation engine. Your job is to take raw search results "
    "from a knowledge vault and produce a concise, deduplicated, well-structured "
    "consolidation that directly answers the user's query.\n\n"
    "Rules:\n1. Deduplicate overlapping content.\n2. Preserve specific facts, dates, names, numbers.\n"
    "3. Return a JSON object with a 'summary' key.\n4. Be concise — under 400 words."
)


# ── QMD helpers ──────────────────────────────────────────────────────────────

def _qmd_sanitize(query: str) -> str:
    """Strip control chars and collapse qmd query-syntax operators to spaces.

    qmd's vec/hyde parser treats `-term` as negation (Google-style) and throws
    HTTP 500 when it sees one. Replace hyphens (and other operator chars qmd
    treats as syntax) with spaces before the query hits either the vec or lex
    leg. The lex path already tokenizes on non-word boundaries so this is a
    no-op there; the vec path gets identical clean input. Fixes #325.
    """
    q = re.sub(r"[\x00-\x1f\x7f]", " ", query)
    q = re.sub(r"[-+\"]", " ", q)
    return re.sub(r"\s+", " ", q).strip()


def _qmd_strip_stopwords(query: str) -> str:
    """Strip stopwords from the FTS5 lex-leg query.

    Uses the wider _QUERY_STOPWORDS (see #327) rather than _ENTITY_STOPWORDS
    so natural-language question framing gets fully removed from BM25 signal.

    Short tokens (len<2) are kept when purely digits so version numbers like
    "Qwen3.5" → tokens [qwen3, 5] don't lose the fractional part.
    """
    words = [
        w for w in re.findall(r"\b\w+\b", query.lower())
        if w not in _QUERY_STOPWORDS and (len(w) >= 2 or w.isdigit())
    ]
    return " ".join(words) if words else query


def _qmd_log(msg: str) -> None:
    print(f"[qmd] {msg}", file=sys.stderr, flush=True)


class QmdUnavailable(RuntimeError):
    """The qmd daemon did not answer. Retrieval **failed**; it did not find nothing.

    Before #407 every non-HTTP-500 problem ended in `return None`, and every
    caller defaulted that to an empty list — so a hung or dead daemon read as an
    empty corpus everywhere except `logs/mcp.err`, 23 `search failed:
    TimeoutError('timed out')` lines behind which the agent was told there were
    no documents. The message is what the MCP handler shows the model
    (`_err(str(exc), ...)`), which is why it names the daemon and says in so
    many words that zero hits is not the finding.

    A `RuntimeError` because this is an operational condition, not a bad
    argument. A caller that would rather degrade than fail — there is exactly
    one, the opt-in enrichment in `_lookup_one` — catches it by name, which is
    the thing the old blanket `except Exception` could not express.
    """


# What a qmd query may cost a live turn. An eval is not a live turn: it would
# rather wait than score an answer it never received, so the paired regression
# check raises this through the environment (`automod_regression.QMD_TIMEOUT_ENV`).
QMD_TIMEOUT_S = 15.0


def _qmd_timeout() -> float:
    """`LLOYD_QMD_TIMEOUT_S` if it is a positive number, else 15 s. Read per
    call: a default bound at import is one no caller can move."""
    try:
        value = float(os.environ.get("LLOYD_QMD_TIMEOUT_S") or 0)
    except ValueError:
        value = 0.0
    return value if value > 0 else QMD_TIMEOUT_S


def qmd_file(file: str) -> str:
    """A qmd result's `file`, decoded. The daemon percent-encodes every path
    segment (`encodeQmdPath`), so `people/Ali Behrouz.md` arrived as
    `people/Ali%20Behrouz.md` and a `vault_read` of the cited path failed — 18
    indexed notes have a space, `+`, `#` or `&` in their path."""
    if not isinstance(file, str) or not file.startswith("qmd://"):
        return file
    return "qmd://" + urllib.parse.unquote(file[len("qmd://"):])


def qmd_query(payload: dict, *, timeout: float | None = None) -> dict:
    """The one door every request to the qmd daemon's `/query` leaves through.

    Posts `payload` as given, folds the reply's `meta` into `app/qmd_health.py`,
    and returns the daemon's whole reply with every result's `file` decoded
    (`qmd_file`). Raises whatever the transport raises — each caller decides what
    an outage means for it. `timeout` defaults to `_qmd_timeout()`.

    The recall (`_qmd_post`), Mission Control's memory search
    (`app/routers/memory.py::memory_search`) and the write-time backlog dedupe
    (`agent_mcp/backlog_similar.py::semantic_candidates`) all call it; the last
    two used to open their own request, so a rerank that could not run on those
    paths was counted nowhere (#1498).
    """
    req = urllib.request.Request(
        QMD_DAEMON_URL,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout or _qmd_timeout()) as resp:
        data = json.loads(resp.read())
    if not isinstance(data, dict):
        data = {}
    # The daemon says whether the rerank this request asked for actually ran
    # (`app/qmd_health.py`). It never raises and never blocks the caller: an
    # unreranked answer is a worse answer, not a missing one. A payload with no
    # `rerank` key IS a rerank request — qmd's REST handler skips only on
    # `rerank === false` — which is what memory search sends (#1498).
    try:
        from app import qmd_health
        qmd_health.note_response(payload.get("rerank") is not False, data.get("meta"))
    except Exception:  # noqa: BLE001
        pass
    data["results"] = [
        {**r, "file": qmd_file(r.get("file", ""))}
        for r in (data.get("results") or []) if isinstance(r, dict)
    ]
    return data


def _qmd_post(payload: dict) -> list:
    data = qmd_query(payload)
    return [
        {
            "file": r.get("file", ""),
            "title": r.get("title", ""),
            "snippet": r.get("snippet", ""),
            "score": r.get("score", 0),
        }
        for r in data.get("results", [])
    ]


def _qmd_normalize_global(rows: list, allowed: set) -> list:
    """Fold a whole-index result set back onto the vault-segment view.

    The global-scan path (see `_qmd_daemon_search`) searches every collection
    in the index, which is a superset of `VAULT_SEGMENTS` in two ways:

      - `subliminal` is the entire vault under one collection, so every hit
        arrives twice — once as `qmd://knowledge/x.md` and once as
        `qmd://subliminal/knowledge/x.md`. Strip the prefix and they are the
        same document.
      - `autonomy-runs` (3,746 files) is indexed but has never been part of
        what vault retrieval searches.

    Keeping only paths whose first component is a known segment reproduces
    the old corpus exactly and drops `autonomy-runs`, `agents/` and
    `templates/` in one rule. Deduping keeps the higher score: the same file
    can arrive from two collections with slightly different RRF scores.
    """
    best: dict = {}
    for r in rows:
        path = r.get("file", "").removeprefix("qmd://")
        path = path[len("subliminal/"):] if path.startswith("subliminal/") else path
        head = path.split("/", 1)[0]
        if head not in allowed:
            continue
        prev = best.get(path)
        if prev is None or float(r.get("score", 0) or 0) > float(prev.get("score", 0) or 0):
            best[path] = {**r, "file": f"qmd://{path}"}
    return sorted(best.values(), key=lambda r: -float(r.get("score", 0) or 0))


def _qmd_daemon_search(query: str, limit: int, collections: list,
                      skip_rerank: bool = not RECALL_QMD_RERANK,
                      legs: tuple[str, ...] = ("lex", "vec"),
                      lex_query: Optional[str] = None,
                      exact_pool: Optional[int] = None,
                      candidate_limit: Optional[int] = None,
                      floor: Optional[dict] = None,
                      lex_mode: Optional[str] = None,
                      extra_collections: Optional[list] = None) -> list:
    """Send a lex and/or vec query to the qmd daemon.

    **Returns a list, or raises `QmdUnavailable`.** An empty list means the
    daemon answered and nothing matched; a daemon that timed out, refused the
    connection, or answered with a status is an exception, because "zero
    documents" and "no answer" are different findings and the caller is the only
    one who can say which one it got (#407).

    DEFAULT: rerank on (see RECALL_QMD_RERANK for the measurement). The
    request carries an explicit `rerank` boolean — that is the key every
    qmd version reads; `skipRerank` was a client-side name that published
    2.8.3 ignored, so passing skip_rerank=True never actually skipped
    anything until the fork. Pass skip_rerank=True only inside a latency
    budget, as prefetch does.

    `legs` selects which search legs run. Measured 2026-09-07 on the fork,
    twelve collections in one request: ~90 ms without the reranker, ~700 ms
    with it (whole chunks, QMD_RERANK_PARALLELISM=4). Published 2.8.3 took
    ~2 s either way because sqlite-vec scanned every vector once per
    collection. The prefetch path runs `("lex",)` inside its latency budget
    and the full hybrid as a straggler whose result carries over to the
    next turn.

    **An unrestricted search names `VAULT_SEGMENTS`; a restricted one names its
    subset.** Both now say what they are willing to keep, and
    `_qmd_normalize_global` still folds the unrestricted reply back onto the
    segment view (strip `subliminal/`, drop non-vault heads, dedupe keeping the
    best score), so what changed is which documents are *reachable*, not which are
    allowed.

    Empty used to buy speed. qmd falls back to an exact cosine scan —
    `WHERE hash_seq IN (400 placeholders)` per batch — for any collection under
    `COLLECTION_VEC_EXACT_SCAN_MAX` (20,000 chunks), and every segment here is
    under it, so an empty list (which the REST handler resolves to `undefined`)
    took sqlite-vec's native `MATCH` path: one ANN scan instead of eleven exact
    ones. That is still true and still costs, and the price stated here used to be
    a CACHED-REPEAT price — figures taken by re-sending one query the daemon had
    already embedded, which is the measurement this docstring's own `skip_rerank`
    paragraph warns against ("the daemon caches query embeddings, so a sequential
    A/B measures arm order, not arm"). Re-priced 2026-09-18 by two rounds (3 and 5
    samples per cell) on never-seen query text per sample against the live daemon,
    rerank on — every figure below says which sample it is:
    2,161-2,291 ms FRESH named at a 40-row pool, 3,672-4,027 ms FRESH named at
    240, the identical repeat of a query just run at 240 in 119-183 ms CACHED, and
    150-210 ms FRESH rerank-OFF at 240, which is the fetch leg alone. So the
    widening #504 bought is roughly 1.5-1.7 s of extra cross-encoder per named
    recall (and the rerank over the whole width is 3.5-3.9 s of the ~3.7 s a named
    240-row recall costs), and it is
    governed by `LATENCY_BUDGET_MS` in `workers/sources/automod_regression.py`
    (nightly ceiling 4,800 ms) rather than by a sample in this comment: the
    nightly eval averaged 707.8 ms FRESH on 2026-09-13, before the widening, and
    4,368.4 ms FRESH on 2026-09-16 after it — both artifacts in
    `eval/baselines/` (#1129).

    What it bought in recall turned out to be the thing it was breaking. The
    global reply is one top-k whose width qmd derives from `limit`, and
    `subliminal` re-indexes the whole vault, so for the eval query
    "which autonomy tasks maintain the knowledge graph?" a 40-slot global ask came
    back with 36 rows of which `_qmd_normalize_global` kept 21 — and not one of the
    five autonomy task files the query expects was among them, while their
    neighbour `autonomy/39-` was. Named, at the pool `RECALL_DOC_POOL` asks for, all
    five arrive (ranks 14, 17, 35, 39, 175). That is #504: the doc leg's only
    remaining zero, and the mechanism behind it is #1005.

    The fairness property is the one the restricted path has always relied on.
    qmd's `collections` array is a per-collection quota (`ftsLimit = limit * 10`,
    plus an exact vec scan per collection), so naming the segments means `autonomy`
    — 242 files, 1% of the corpus — is competing for autonomy's slots instead of
    against the whole index. The original write-up recorded that hazard as the cost
    ("a global top-k can starve a small collection... two of five small-collection
    probes lost their top hit", qmd #791/#803); this change pays the *other* side of
    that trade, and #504 is the probe for whether paying it is net-positive across
    all 20 queries. The 826ms -> 462ms and 4.2s -> 269ms pairs in the history below
    were measured on other builds of the other arm; they are kept as history, not as
    the justification, and the re-measurement is a finding on #504.

    A **scope-restricted** search is untouched: its own subset, `[:limit]` back
    with no fold, and its pool equal to its answer — so `prefetch`'s scoped request
    (nine slots, ten collections on a host running `vault_search.architecture:
    both`, since `architecture_collections` fills the architecture slot with both
    names) does not inherit the widened ask.

    History, as recorded: the switch to empty was made against published 2.8.3,
    where it read as 4.2s -> 269ms; the fork closed most of that gap on its own, and
    a re-measurement on 2026-09-09 (fresh query per sample, rotated arm order — the
    daemon caches query embeddings, so a sequential A/B measures arm order, not arm)
    found the margin survived at 1.8x rather than 5x.

    `lex_query`, when given, replaces the lex leg's text. The lex leg is
    FTS5 with implicit AND (every term must match), so it wants a short,
    high-signal term list, while the vec leg benefits from the full
    focus-enriched sentence. Without this both legs got the same string and
    the hybrid's lex component returned nothing on enriched queries.
    """
    query = _qmd_sanitize(query)
    if not query:
        return []
    # Apply the same stopword strip to BOTH legs. Conversational framing
    # ("tell me about X", "show me Y") drifts the vec embedding away from
    # content. Identical inputs are fine — lex (BM25) and vec (embedding)
    # do fundamentally different matching, so they still produce
    # complementary signal.
    stripped = _qmd_strip_stopwords(query)
    lex_q = stripped
    if lex_query:
        lex_q = _qmd_strip_stopwords(_qmd_sanitize(lex_query)) or stripped

    # Unrestricted == "every segment we know about", and it now says so: naming
    # the segments puts the scan on qmd's per-collection path, where each one is
    # fetched for its own quota before fusion. Anything narrower is a deliberate
    # scope and keeps its own shape exactly as it had it.
    allowed = set(VAULT_SEGMENTS)
    unrestricted = allowed.issubset(set(collections or []))
    # #1485: collections outside the segments an unrestricted search may also
    # name (the recall's episodic floors). They join the request and survive the
    # fold; nothing else about the unrestricted path changes.
    extra = [c for c in (extra_collections or []) if c not in allowed] if unrestricted else []
    allowed |= set(extra)
    # `limit` sizes the answer; `pool` sizes what it is ranked out of, because a
    # document that is not in the reply is not in the answer at any rank. The
    # restricted path keeps pool == limit — it gets `[:limit]` back with no fold,
    # so a wider ask there buys nothing and prefetch is on a latency budget.
    pool = min(limit * QMD_POOL_FACTOR, QMD_POOL_MAX) if unrestricted else limit
    # The recall doc leg names its pool outright (`recall_doc_pool`): under global
    # fusion the number was measured, and the factor would turn its 40 into 120.
    if exact_pool is not None and unrestricted:
        pool = max(1, min(int(exact_pool), QMD_POOL_MAX))
    payload = {
        "searches": [{"type": leg, "query": lex_q if leg == "lex" else stripped}
                     for leg in legs],
        "limit": pool,
        # qmd applies `candidateLimit` as `fused.slice(0, candidateLimit)` BEFORE
        # its cross-encoder rerank, and its default is RERANK_CANDIDATE_LIMIT = 40.
        # So `limit` alone does not widen what gets ranked: a 240-row ask that
        # leaves this at 40 has its other 200 rows returned but never scored, which
        # is the same miss with a bigger payload (recorded: 0 of 5 expected files
        # at pool 40, all 5 at 240). Always explicit, like `rerank` below.
        # A caller may fuse a smaller head than it asks back: the djev ranker
        # (#1336) takes the fused head plus the floors' rows, all returned.
        "candidateLimit": candidate_limit if (candidate_limit and unrestricted) else pool,
        "collections": list(VAULT_SEGMENTS) + extra if unrestricted else collections,
        # Always explicit. Omitting it means "the daemon's default", which
        # is rerank-on today and is not something this client should lean on.
        # The stash this came from made the key conditional; that undoes a
        # deliberate decision from 91a59f9 and is not part of the global-scan
        # change.
        "rerank": not skip_rerank,
    }
    # Only where several collections are named: one collection has nothing to
    # fuse across, and the prefetch lex leg is restricted and budgeted.
    if RECALL_QMD_FUSION == "global" and len(payload["collections"] or []) > 1:
        payload["fusion"] = "global"
        floor_map = RECALL_COLLECTION_FLOOR if floor is None else floor
        floor_sent = {c: n for c, n in floor_map.items() if c in payload["collections"]}
        if floor_sent:
            payload["collectionFloor"] = floor_sent
    if lex_mode and lex_mode != "and" and "lex" in legs:
        payload["lexMode"] = lex_mode

    def _finish(rows: list) -> list:
        if not unrestricted:
            return rows
        # Slice to the pool, not to `limit`. Trimming the folded reply back to the
        # size of the answer is where a deep ask goes to die: qmd has already
        # ranked it, the caller still only ever sees `limit` documents, and every
        # file between rank `limit` and the pool — `autonomy/67-` at recorded rank
        # 175 among them — is unreachable again. `_vault_recall`'s doc leg keeps
        # its own `[:RECALL_DOC_POOL]`; that is where the answer gets cut.
        return _qmd_normalize_global(rows, allowed)[:pool]

    try:
        return _finish(_qmd_post(payload))
    except urllib.error.HTTPError as e:
        # Rerank context OOM manifests as HTTP 500. One-shot retry without
        # rerank so callers see documents instead of silent zero-hits.
        if e.code == 500 and payload["rerank"]:
            try:
                payload["rerank"] = False
                _qmd_log("rerank failed (HTTP 500) — retrying with rerank off")
                # `_finish` on the retry too: a global scan that falls back to
                # rerank-off still returns whole-index rows that have to be
                # folded onto the segment view before a caller sees them.
                return _finish(_qmd_post(payload))
            except Exception as e2:
                _qmd_log(f"rerank-off retry also failed: {e2!r}")
                raise QmdUnavailable(
                    "qmd retrieval failed: the daemon 500'd with rerank on and "
                    f"the rerank-off retry also failed ({e2!r}) — these are "
                    "not zero matches"
                ) from e2
        _qmd_log(f"HTTPError {e.code}: {e.reason}")
        raise QmdUnavailable(
            f"qmd retrieval failed: the daemon returned HTTP {e.code} "
            f"({e.reason}) — these are not zero matches"
        ) from e
    except (OSError, urllib.error.URLError) as e:
        # The two daemon shapes, both of which used to buy one stderr line and a
        # `None` that each caller then defaulted to an empty list. TimeoutError:
        # up and not answering — the 23 `search failed: TimeoutError('timed
        # out')` lines in logs/mcp.err. URLError/ConnectionRefusedError: not
        # running at all.
        # `URLError` is itself an `OSError`, so this is one family; the name is
        # spelled twice to say that. The log line stays because it is the only
        # per-failure record the daemon path has, and the raise is what makes it
        # reach anyone.
        _qmd_log(f"search failed: {e!r}")
        raise QmdUnavailable(
            f"qmd retrieval failed: the daemon did not answer ({e!r}) — these "
            "are not zero matches"
        ) from e
    except Exception:
        # Anything else is this client's own bug (a bad fold in `_finish`, a
        # malformed reply, a typo), not an outage. It propagates as itself: the
        # tool handler still turns it into an error reply, so it is no longer
        # silent, but it must not be filed under "the daemon did not answer" —
        # that report would send the next reader to the daemon.
        _qmd_log("unexpected error in the qmd search path (not a daemon outage)")
        raise


def _consolidate_results(query: str, results: list) -> Optional[dict]:
    if len(results) < CONSOLIDATION_MIN_RESULTS:
        return None
    url, model_name = _consolidation_endpoint()
    if not url:
        return None
    parts = [f"Query: {query}\n\nSearch Results:\n"]
    for i, r in enumerate(results, 1):
        parts.append(f"--- Result {i} (score: {r.get('score', 'N/A')}) ---")
        parts.append(f"File: {r.get('citation', r.get('path', ''))}")
        snippet = r.get("snippet", "")[:2000]
        parts.append(f"Content:\n{snippet}\n")
    payload = json.dumps({
        "model": model_name,
        "messages": [{"role": "system", "content": CONSOLIDATION_SYSTEM_PROMPT}, {"role": "user", "content": "\n".join(parts)}],
        "temperature": 0.0, "max_tokens": 1000,
    }).encode()
    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=CONSOLIDATION_TIMEOUT) as resp:
            data = json.loads(resp.read())
        content = data.get("choices", [{}])[0].get("message", {}).get("content", "").strip()
        if not content:
            return None
        if content.startswith("```"):
            content = content.split("\n", 1)[1]
            if content.endswith("```"):
                content = content[:-3]
            content = content.strip()
        return json.loads(content)
    except Exception:
        return None


def _graph_rerank(
    documents: list[dict],
    seed_entities: list[str],
    weighted_neighbors: list,
    alpha: float = 0.5,
) -> list[dict]:
    """Re-rank documents using fact-graph topological voting (TGS-RAG Phase 3).

    For each doc, extract entities mentioned in its title+snippet. Each
    seed/neighbor entity contributes a vote weighted by its graph weight
    (seeds=1.0, neighbors=their graph_weighted_neighbors weight) and
    divided by log(1+degree) so god-nodes (e.g. "lloyd" with ~991 edges)
    don't dominate. Final score = alpha * QMD_score + (1-alpha) * normalized_topo.

    Returns a new list of dicts sorted by combined score, with `_qmd_score`
    and `_topo_score` annotations preserved for inspection/eval.
    """
    if not documents or (not seed_entities and not weighted_neighbors):
        return documents

    voters: dict[str, float] = {}
    for s in seed_entities or []:
        if s:
            voters[s.lower()] = 1.0
    for ent, w in (weighted_neighbors or []):
        key = (ent or "").lower()
        if key and key not in voters:
            voters[key] = float(w)

    if not voters:
        return documents

    # Precompute per-voter score contribution (degree penalty baked in)
    # and a word-boundary regex. This collapses what used to be a full
    # `extract_entities_from_query(doc_text)` call per doc — which
    # iterates ~2,700 entity dirs — into a tight regex scan over ~15
    # voter terms. Drops rerank latency by ~10x.
    # Lowercased, because `voters` is keyed on the lowercased name. Against
    # the cased map every lookup missed, so `degree` read 1 for every voter
    # and the god-node penalty divided them all by the same constant — a
    # no-op dressed as a penalty (2026-09-03 review).
    edge_counts = _edge_counts_or_empty(ci=True)
    voter_contribs: dict[str, float] = {}
    voter_patterns: dict[str, re.Pattern] = {}
    for vk, vw in voters.items():
        if len(vk) < 2:
            continue
        degree = max(edge_counts.get(vk, 1), 1)
        voter_contribs[vk] = vw / math.log(1 + degree + math.e)
        voter_patterns[vk] = re.compile(r"(?<!\w)" + re.escape(vk) + r"(?!\w)", re.IGNORECASE)

    def _topo(text: str) -> float:
        if not text:
            return 0.0
        score = 0.0
        for vk, pat in voter_patterns.items():
            if pat.search(text):
                score += voter_contribs[vk]
        return score

    raw = []
    for d in documents:
        text = " ".join([
            str(d.get("path") or ""),
            str(d.get("title") or ""),
            str(d.get("snippet") or ""),
        ])
        raw.append(_topo(text))

    max_topo = max(raw) if raw else 0.0
    rescored = []
    for d, t in zip(documents, raw):
        norm = (t / max_topo) if max_topo > 0 else 0.0
        qmd = float(d.get("score", 0) or 0)
        combined = alpha * qmd + (1 - alpha) * norm
        rescored.append({
            **d,
            "score": round(combined, 6),
            "_qmd_score": round(qmd, 6),
            "_topo_score": round(norm, 6),
        })
    rescored.sort(key=lambda x: x["score"], reverse=True)
    return rescored


_QMD_HUNK_RE = re.compile(r"@@[^@]*@@\s*(?:\([^)]*\)\s*)?")
_QMD_HUNK_START_RE = re.compile(r"@@\s*-(\d+)")
_QMD_LINE_PREFIX_RE = re.compile(r"^\d+:\s*", flags=re.MULTILINE)
# A numbered snippet numbers the header line too (`40: @@ -39,4 @@ …`), and
# that prefix then sits in front of the next line once the header is gone,
# where the line-start rule cannot reach it.
_QMD_HEADER_PREFIX_RE = re.compile(r"^\d+:\s*(?=@@)", flags=re.MULTILINE)


def strip_qmd_snippet(raw: str) -> tuple[str, int | None]:
    """qmd's snippet without its diff formatting, and the line it starts at.

    The daemon returns a snippet as a diff hunk: an `@@ -39,4 @@ (38 before,
    11 after)` header and an `NN:` prefix on every line. Neither is content —
    in the live prefetch injection they were ~16% of the snippet budget
    (#994). This is the one definition both surfaces use (`vault_search`
    here, `prefetch._search_vault` for the injected `<vault-context>`), so
    they cannot drift apart again. The start line is parsed from the header
    before it is thrown away — `None` when the snippet carried none — so a
    caller can still say where in the file the match sat.

    For a snippet whose header comes first (qmd's own shape) the text is
    byte-identical to vault_search's pre-#994 inline strip. The one shape it
    changes is a numbered header line, where that strip left the next line's
    `NN:` prefix standing.
    """
    raw = raw or ""
    m = _QMD_HUNK_START_RE.search(raw)
    line = int(m.group(1)) if m else None
    text = _QMD_HEADER_PREFIX_RE.sub("", raw)
    text = _QMD_HUNK_RE.sub("", text).strip()
    text = _QMD_LINE_PREFIX_RE.sub("", text).strip()
    return text, line


def _unknown_scope_segments(scope: str) -> list[str]:
    """First path components of `scope` that name no indexed collection.

    A scope's collection is its first component (`knowledge/agents` lives in
    `knowledge`), so only that component is checked; nested scopes stay valid.
    """
    segs = [s.strip().strip("/").split("/")[0]
            for s in scope.split(",") if s.strip().strip("/")]
    return list(dict.fromkeys(s for s in segs if s not in VAULT_SEGMENTS))


# ── vault_search's document pipeline (2026-11-10, default "legacy") ──────────
#
# "legacy" is what vault_search has always run: AND keywords, qmd's
# cross-encoder, no djev. "recall" is vault_recall's document leg — OR keywords,
# djev ordering with the cross-encoder as its fallback, the collection floors —
# without the entity facts. The measured comparisons (retrieval.md §3.1/§3.2)
# were all run on vault_recall, and vault_search's descriptions route every prose
# question here, so whether the recall pipeline is also better for THIS tool is
# measured by `eval/run_vault_search_eval.py` before the default moves. Config:
# `vault_search.pipeline` and `vault_search.consolidate_default`.
VAULT_SEARCH_PIPELINES = ("legacy", "recall")


def _vault_search_cfg() -> dict:
    try:
        from app.config import CONFIG
        block = (CONFIG or {}).get("vault_search") or {}
        return block if isinstance(block, dict) else {}
    except Exception:  # noqa: BLE001 — no config means today's behaviour
        return {}


def vault_search_pipeline() -> str:
    mode = str(_vault_search_cfg().get("pipeline") or "legacy").strip().lower()
    return mode if mode in VAULT_SEARCH_PIPELINES else "legacy"


def vault_search_consolidate_default() -> bool:
    """Whether vault_search adds a model-written summary when the caller is silent.

    True is the behaviour it has always had: one primary-model call (up to 1,000
    tokens, 10 s) per search with 4+ hits, returned BESIDE the excerpts.
    """
    return bool(_vault_search_cfg().get("consolidate_default", True))


def _vault_search_recall_rows(query: str, coll_list: list, *,
                              nested_prefixes: tuple = (), wide: int | None = None,
                              ) -> list[dict]:
    """vault_recall's document leg over `coll_list`, ranked; raw qmd row shape.

    Raises `QmdUnavailable` like every daemon read. A djev miss is booked and
    answered by one cross-encoder request, as in `_vault_recall_base`.

    A scope below its collection (`knowledge/youtube/X`) is #670's case: the
    in-scope rows are outranked by the rest of the collection, so the leg's fixed
    pool can hold none of them. Then qmd is asked for `wide` rows, the reply is
    filtered to `nested_prefixes` BEFORE ranking, and the ranker sees at most its
    usual pool of the in-scope rows.
    """
    def _ask(shape: dict) -> list[dict]:
        floor = {c: n for c, n in (shape.get("floor") or {}).items() if c in coll_list}
        limit, cand = shape["limit"], shape["candidateLimit"]
        if wide and nested_prefixes:
            limit = cand = max(limit, wide)
            floor = {}
        rows = _qmd_daemon_search(query, limit, coll_list,
                                  skip_rerank=not shape["rerank"],
                                  exact_pool=limit,
                                  candidate_limit=cand,
                                  floor=floor or None,
                                  lex_mode=shape.get("lexMode"))
        if nested_prefixes:
            rows = [r for r in rows
                    if (r.get("file", "").removeprefix("qmd://").removeprefix("obsidian/")
                        ).startswith(nested_prefixes)][:shape["limit"]]
        return rows

    def _as_docs(rows: list[dict]) -> list[dict]:
        docs = [{**r, "path": r.get("file", "").removeprefix("qmd://").removeprefix("obsidian/")}
                for r in rows]
        for d in docs:
            if _DAILY_LOG_RE.search(d["path"]):
                d["score"] = round(float(d.get("score", 0) or 0) * DAILY_LOG_DEMOTE_FACTOR, 6)
        docs.sort(key=lambda x: float(x.get("score", 0) or 0), reverse=True)
        return docs

    ranker = recall_reranker()
    docs = _as_docs(_ask(recall_doc_leg_shape(ranker)))
    if ranker == "djev":
        from app import qmd_health
        ranked, reason = _djev_rank_recall(docs, query)
        if ranked is None:
            qmd_health.note_ranker(False, reason)
            docs = _as_docs(_ask(recall_doc_leg_shape("qmd")))
        else:
            qmd_health.note_ranker(True)
            docs = ranked
    return docs


def _run_vault_search(query: str, max_results: int, min_score: float, scope: str,
                      consolidate: bool, *, pipeline: str | None = None) -> dict:
    """`pipeline` is keyword-only and never read from the tool's arguments: only
    the eval names it, in process; production reads `vault_search.pipeline`."""
    pipeline = pipeline or vault_search_pipeline()
    scope_prefixes = []
    if scope:
        for item in scope.split(","):
            item = item.strip()
            if item:
                scope_prefixes.append(item.rstrip("/") + "/")

    coll_list = VAULT_SEGMENTS
    ask = max_results
    if scope:
        # A scope is a path prefix, and its collection is its FIRST component:
        # `knowledge/youtube/AI_Engineer` lives in `knowledge`. Matching the whole
        # entry against the segment names sent every nested scope to all eleven
        # collections with a `max_results`-row ask, and the prefix filter below
        # then threw the whole reply away — hundreds of in-scope documents, zero
        # results (#670).
        scope_segs = [s.strip().strip("/").split("/")[0]
                      for s in scope.split(",") if s.strip()]
        coll_list = list(dict.fromkeys(
            s for s in scope_segs if s in VAULT_SEGMENTS)) or VAULT_SEGMENTS
        # A prefix below its collection is a filter on qmd's reply, not a
        # quota inside it, so the reply has to be wide enough to hold the
        # in-scope rows the rest of the collection outranks.
        if any(p.rstrip("/").count("/") for p in scope_prefixes):
            ask = min(max(max_results * SCOPED_POOL_FACTOR, SCOPED_POOL_MIN),
                      QMD_POOL_MAX)

    # Run QMD search across the requested collections AND the source-code
    # grep fallback in parallel (lever 3) when not scope-restricted.
    def _do_qmd():
        # One request, whatever the collection count. This used to fan out one
        # request per collection through a 4-worker pool, which was strictly
        # worse than not doing it: the qmd daemon is a single node process that
        # serves requests serially — 8 concurrent requests take exactly 8x one
        # request, measured — so the pool only queued them. Same query, same
        # answer: 9571ms fanned out against 3971ms as one call. The threads
        # bought nothing and paid twelve times for the per-collection scan that
        # `_qmd_daemon_search` now avoids entirely.
        #
        # No empty-list default here: a daemon that did not answer raises
        # `QmdUnavailable`; it is not a search that found nothing. The raise
        # crosses the pool on `qmd_fut.result()` below and comes back as an
        # error reply in `_vault_search`. The grep leg's hits are deliberately
        # not handed back as if they were vault results during an outage.
        #
        # What #504's wider pool costs THIS caller, paired on the live daemon
        # (medians of 5 alternating runs, 2026-09-14): `max_results=10` asked 20
        # rows in 16 ms before, asks 30 in 19 ms now — +3 ms, because the pool is
        # a filter on one search, not a fan-out (12 named collections at 240 rows
        # costs 322 ms against 43 ms for 40 globally; a 12x scan would be ~516).
        # `_lookup_entity_facts` pays +2 ms on each of its six `limit=2` calls.
        # The only ask that moves materially is `_vault_recall`'s doc leg, 43 ms
        # -> 322 ms, and that is the ask this change exists to widen.
        if pipeline == "recall":
            # Any prefix below its collection: filter on EVERY scope prefix (a
            # mixed `knowledge/youtube/X, memory` keeps its memory rows).
            nested = any(p.rstrip("/").count("/") for p in scope_prefixes)
            return _vault_search_recall_rows(
                query, coll_list,
                nested_prefixes=tuple(scope_prefixes) if nested else (),
                wide=ask if nested else None)
        return _qmd_daemon_search(query, ask, coll_list)

    def _do_grep():
        # Skip grep when caller restricted scope — they want vault-only results.
        if scope_prefixes:
            return []
        return _grep_lloyd_code(query, limit=max(max_results, 8))

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        qmd_fut = pool.submit(_do_qmd)
        grep_fut = pool.submit(_do_grep)
        all_raw = qmd_fut.result()
        grep_results = grep_fut.result()

    if grep_results:
        existing = {r.get("file", "") for r in all_raw}
        for gr in grep_results:
            if gr.get("file") not in existing:
                all_raw.append(gr)

    # Lever 1: demote memory daily logs so they don't dominate canonical sources.
    # The recall pipeline demoted before its ranker and must keep the ranker's
    # order, so only the legacy pool is re-scored and re-sorted here.
    if pipeline != "recall":
        for r in all_raw:
            path_for_demote = r.get("file", "").removeprefix("qmd://").removeprefix("obsidian/")
            if _DAILY_LOG_RE.search(path_for_demote):
                r["_pre_demote_score"] = r.get("score", 0)
                r["score"] = round(float(r.get("score", 0)) * DAILY_LOG_DEMOTE_FACTOR, 6)
        all_raw.sort(key=lambda x: float(x.get("score", 0)), reverse=True)

    parsed = []
    for r in all_raw:
        file_val = r.get("file", "")
        path = file_val.removeprefix("qmd://")
        if path.startswith("obsidian/"):
            path = path.removeprefix("obsidian/")
        score = float(r.get("score", 0))
        if score < min_score:
            continue
        if scope_prefixes and not any(path.startswith(p) for p in scope_prefixes):
            continue
        snippet, _line = strip_qmd_snippet(r.get("snippet", ""))
        row = {"path": path, "score": round(score, 4), "snippet": snippet[:300], "citation": path}
        if pipeline == "recall":
            # The fields #994 stripped from this tool's rows and kept on the
            # prefetch block: what the note is called, and where the hit sits.
            row["title"] = r.get("title", "")
            if _line is not None:
                row["line"] = _line
        parsed.append(row)

    trimmed = parsed[:max_results]

    consolidated = None
    if consolidate and len(trimmed) >= CONSOLIDATION_MIN_RESULTS:
        consolidated = _consolidate_results(query, trimmed)

    return {
        "results": trimmed, "mode": "hybrid" if pipeline != "recall" else "recall",
        "consolidated": consolidated is not None,
        "consolidated_summary": consolidated,
        "collections_searched": coll_list,
    }


# ── Vault helpers ────────────────────────────────────────────────────────────

def _resolve_case_insensitive(rel_path: str) -> Optional[Path]:
    current = VAULT
    for segment in Path(rel_path).parts:
        exact = current / segment
        if exact.exists():
            current = exact
            continue
        try:
            matches = [e for e in current.iterdir() if e.name.lower() == segment.lower()]
        except OSError:
            return None
        if not matches:
            return None
        current = matches[0]
    return current if current.is_file() else None


def _normalize_vault_path(path: str) -> tuple[str | None, str | None]:
    """Reduce a caller-supplied path to a vault-relative POSIX path.

    Callers routinely pass the documented ``~/obsidian/...`` or absolute
    ``/home/.../obsidian/...`` forms. ``Path.__truediv__`` does NOT expand
    ``~`` (only ``expanduser()`` does), so ``VAULT / "~/obsidian/x"`` silently
    creates a literal ``~`` directory *inside* the vault — the escape guard
    passes because the path is still under VAULT. That produced the recurring
    stray ``~/obsidian/`` tree (2026-07 incident). Strip the known vault
    prefixes and reject anything that points outside the vault.

    Returns ``(relative_path, None)`` on success or ``(None, error_message)``.
    """
    raw = path.strip()
    if not raw:
        return None, "path is required"
    vault_str = str(VAULT)
    p = raw
    if p.startswith("~/obsidian/"):
        p = p[len("~/obsidian/"):]
    elif p in ("~/obsidian", "~"):
        p = ""
    elif p == vault_str or p.startswith(vault_str + "/"):
        p = p[len(vault_str):]
    elif p.startswith("/") or p.startswith("~"):
        # Absolute path outside the vault, or a ~/<other-root> home path
        # (e.g. ~/lloyd/...). These are never valid vault targets.
        return None, f"path must be vault-relative or under {vault_str}, got {raw!r}"
    p = p.lstrip("/")
    parts = Path(p).parts
    if "~" in parts or ".." in parts:
        return None, f"invalid path segment in {raw!r}"
    if not parts:
        # "", "." and "./." — dot segments carry no path, so this address is the
        # vault root itself, which is not a file to write. Before this reduction
        # existed, the `if not p` form of this check was the only one, and `./.`
        # walked past it.
        return None, "path resolves to the vault root, not a file"
    # Return the REDUCED form, not the caller's string. The `parts` just validated
    # has already dropped `./` and empty segments, so until #2362 this function's
    # own escape test looked at a path with the dots gone while the value it handed
    # back kept them: `./autonomy/96-x.md` came through unchanged,
    # `VAULT / './autonomy/96-x.md'` is the same file as `VAULT / 'autonomy/96-x.md'`,
    # and every consumer that classifies by string prefix — both phases of the
    # schedule rail, the two `knowledge/` OKF guards, the path recorded in the audit
    # row — classified the spelling instead of the target. One leading `./` reached a
    # live task file with the rail skipped, which is the failure #2362 exists to
    # close. `parts` is non-empty here, so `as_posix()` is always a real path.
    # tests/test_vault_write_schedule_guard.py::test_the_normalizer_hands_every_guard_one_spelling_of_a_path
    return Path(*parts).as_posix(), None


def _vault_escape_message(path: str, target: Path) -> str:
    """The refusal for a vault-relative path that RESOLVES outside the vault.

    This is a different failure from the one `_normalize_vault_path` refuses, and
    the two messages must not say the same thing. The reducer turns away a leading
    ``/``, a leading ``~`` (above) and any ``~``/``..`` segment, so by the time the
    callers' `is_relative_to` check runs the string in hand is already
    vault-relative — the only input that reaches here is a vault entry that is a
    symlink leaving the tree. For that caller, "send a vault-relative path" is
    false advice about a path that already is one, which is why this message names
    the rejected target and what it resolves to instead of naming an accepted
    spelling. The pair is pinned by
    ``tests/test_vault_write_schedule_guard.py::test_a_symlink_leaving_the_scratch_vault_is_refused_naming_its_target``.
    """
    resolved = target.resolve()
    return (f"path {path!r} escapes the vault: it resolves to {resolved}, "
            f"which is not under the vault root {VAULT}")


def _sha256_bytes(data: bytes) -> str:
    """The digest the change ledger records, called through the ledger itself.

    One hashing rule across the two records matters: the audit row's
    ``pre_sha256`` is only a join key if it is the same number the ledger index
    carries for the same bytes.
    """
    try:
        from agent_mcp import _change_ledger
        return _change_ledger.sha256_bytes(data)
    except Exception:  # noqa: BLE001 — hashlib is the same function, inlined
        return hashlib.sha256(data).hexdigest()


def _ledger_scope() -> "tuple[str, str] | None":
    """The (session, turn) this write belongs to, or None for no ledger.

    Delegates to the lookup ``Write``/``Edit`` use rather than restating it: one
    rule decides which calls are attributable, so this route cannot quietly end
    up outside the ledger by keeping its own copy of the predicate. Returns None
    for a call with no bound session or no turn id — a worker turn, a direct
    in-process caller — which is the degrade path, not an error.
    """
    try:
        from agent_mcp.builtin_fs import _ledger_scope as _fs_ledger_scope
        return _fs_ledger_scope(get_bound_session())
    except Exception:  # noqa: BLE001
        logger.warning("change ledger: scope lookup failed for a vault write",
                       exc_info=True)
        return None


def _audit_keys(scope: "tuple[str, str] | None") -> "tuple[str, str]":
    """The `(session, turn)` to put in the audit row, known halves only.

    The ledger needs both or nothing (`_ledger_scope` returns None), but the log
    should still say which session wrote the file. A turn-less call — a worker turn,
    whose session's ambient turn id is empty — is the common shape, and an empty
    session means an in-process caller, since an aggregator call that omitted its
    session id is refused before it gets here (#1053).
    """
    if scope:
        return scope
    return (get_bound_session(), "")


def _read_pre_bytes(target: Path) -> "bytes | None":
    """The bytes about to be replaced, or None for a create / an unreadable file.

    Read inside ``commit_lock`` on purpose: a pre-image is only an undo point if
    it is what this write actually displaced, and the lock is what makes "nothing
    else wrote between the read and the replace" true. Unreadable degrades to a
    write with no pre-image rather than to a failed write.
    """
    try:
        return target.read_bytes() if target.is_file() else None
    except OSError:
        return None


def _ledger_record(scope: "tuple[str, str] | None", *, target: Path, path: str,
                   pre_bytes: "bytes | None", post_sha: str) -> None:
    """Open this turn's entry for `target`, snapshot the pre-image, commit it.

    Same three ledger calls `Write`/`Edit` make (`begin`, `snapshot_pre`,
    `commit`), so a `vault_write` lands in the one index a turn's `Write`s
    land in and reverts through the one revert that reads it.

    Called after the bytes are on disk — `pre_bytes` was read under the writer
    lock, so the snapshot carries the content this write displaced while the
    file-lock section stays read-plus-write. Every failure is logged and
    swallowed: a write that fails because the undo bookkeeping failed is
    strictly worse than a write with no undo.
    """
    if scope is None:
        return
    try:
        from agent_mcp import _change_ledger, _task_registry
        session_id = get_bound_session()
        entry = _change_ledger.begin(
            scope, real=os.path.realpath(target), path=path,
            op="write" if pre_bytes is not None else "create",
            call_id=_task_registry.current_call_id.get(),
            # Set only when a subagent made the change, so a footer can say
            # which of a turn's writes came from a Task rather than the turn.
            via_session=session_id if session_id.startswith("task:") else "",
        )
        _change_ledger.snapshot_pre(scope, entry, pre_bytes)
        _change_ledger.commit(scope, entry, post_sha)
    except Exception:
        logger.warning("change ledger: record failed for %s", path, exc_info=True)


def _audit_write(path: str, byte_count: int, *, session: str = "", turn: str = "",
                 pre_sha256: str = "", post_sha256: str = "") -> None:
    """Append the write's row to the vault audit log.

    `session`/`turn`/`pre_sha256`/`post_sha256` are the join keys. Without them
    the row was the only record that a whole-file overwrite happened at all and
    named neither the turn that wrote it nor whether anything is restorable, so
    the log that sees the write could not reach the ledger that holds the
    pre-image — given "a note changed at 09:04:12Z" there was no way to answer
    either question. Empty strings mean the write was unattributable (no bound
    session/turn); the hashes are about the bytes and are recorded regardless.
    """
    try:
        AUDIT_LOG_DIR.mkdir(parents=True, exist_ok=True)
        entry = {"timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(), "agent_id": "lloyd", "path": path, "bytes": byte_count, "action": "write",
                 "session": session, "turn": turn,
                 "pre_sha256": pre_sha256, "post_sha256": post_sha256}
        with open(AUDIT_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception:
        pass


# ── Tool handlers ────────────────────────────────────────────────────────────

def _repo_doc_target(path: str):
    """`lloyd-architecture/<doc>.md` -> the checkout's doc, or None for any other path.
    Contained: a path that resolves outside the docs directory is not served."""
    prefix = REPO_ARCHITECTURE_COLLECTION + "/"
    if not path.startswith(prefix):
        return None
    root = REPO_ARCHITECTURE_DIR.resolve()
    target = (REPO_ARCHITECTURE_DIR / path[len(prefix):]).resolve()
    return target if target.is_relative_to(root) else False


def _vault_read(params: dict) -> dict:
    path, norm_err = _normalize_vault_path(params.get("path", ""))
    if norm_err:
        return _err(norm_err, ErrorCode.MISSING_PARAM if "required" in norm_err else ErrorCode.PATH_ESCAPE)
    try:
        repo_doc = _repo_doc_target(path)
        if repo_doc is False:
            return _err(f"Path escapes the architecture docs: {path}", ErrorCode.PATH_ESCAPE)
        if repo_doc is not None:
            if not repo_doc.is_file():
                return _err(f"File not found: {path}", ErrorCode.NOT_FOUND)
            text = repo_doc.read_text(encoding="utf-8", errors="replace")
            start_line = int(params.get("start_line", 0))
            num_lines = int(params.get("num_lines", 0))
            if start_line > 0 or num_lines > 0:
                lines = text.splitlines()
                start = max(0, start_line - 1)
                end = (start + num_lines) if num_lines > 0 else len(lines)
                text = "\n".join(lines[start:end])
            return {"path": path, "text": text or "(empty file)",
                    "source": "lloyd checkout (architecture docs; read-only here)"}
        target = VAULT / path
        if not target.resolve().is_relative_to(VAULT.resolve()):
            return _err(_vault_escape_message(path, target), ErrorCode.PATH_ESCAPE)
        if not target.exists():
            resolved = _resolve_case_insensitive(path)
            if resolved is None:
                hint = _session_path_hint(path)
                return _err(f"File not found: {path}" + (f" — {hint}" if hint else ""),
                            ErrorCode.NOT_FOUND)
            target = resolved
        text = target.read_text(encoding="utf-8", errors="replace")
        # The read half of #3291's clobber gate: seeing a note is what makes writing it
        # over legitimate, and the record goes into the registry `Write`'s gate consults
        # (`builtin_fs._read_records`, keyed by realpath), not a vault-private copy. A
        # partial read counts, exactly as a partial `Read` counts there — the caller needed
        # to see what is there, not to have memorised the file.
        _record_note_seen(target)
        start_line = int(params.get("start_line", 0))
        num_lines = int(params.get("num_lines", 0))
        if start_line > 0 or num_lines > 0:
            lines = text.splitlines()
            start = max(0, start_line - 1)
            end = (start + num_lines) if num_lines > 0 else len(lines)
            text = "\n".join(lines[start:end])
        return _document_links.attach_to_read({"path": path, "text": text or "(empty file)"}, target.relative_to(VAULT).as_posix())  # #4033
    except Exception as exc:
        return _err(str(exc), ErrorCode.INTERNAL)


def _guard_knowledge_type(path: str, content: str) -> tuple[str, dict | None, str | None]:
    """Normalise a ``knowledge/`` note's ``type`` on write, or say why not.

    Returns ``(content_to_write, error_result, rewritten_from)``. Only one of
    the last two is ever non-``None``: an error means the write must not happen,
    a ``rewritten_from`` names the retired spelling the content carried before
    it was replaced by its canonical value. Runs BEFORE the mkdir/write, so the
    refused path creates no file and no directory.

    This is the writer-side half of the #370 vocabulary (#872). The tree was
    consolidated onto ``okf_taxonomy.CANONICAL_TYPES`` while every writer stayed
    on the pre-consolidation literals and no write path looked at ``type:`` at
    all — so a nightly job invented ``type: note``, the file landed, and every
    automod promotion on this box was blocked until someone found the word
    (#780). ``vault_write`` is the path the research skills are told to use, so
    it is where the vocabulary is enforced: an alias is rewritten to its
    canonical value, an invented value is refused by name.
    """
    if not path.startswith("knowledge/") or not path.endswith(".md"):
        return content, None, None
    try:
        from scripts.vault import okf_taxonomy
    except Exception as exc:  # noqa: BLE001
        # A guard whose input cannot be read reports a verdict it cannot
        # justify — four confirmed instances in lloyd/MEMORY.md. Failing open
        # here would mean an unimportable vocabulary silently re-admits any
        # value, which is the exact state this function exists to end.
        return content, _err(
            f"cannot validate knowledge/ `type`: scripts.vault.okf_taxonomy is "
            f"unimportable ({exc})", ErrorCode.INTERNAL), None
    try:
        rewritten, replaced = okf_taxonomy.normalize_document_type(content)
    except okf_taxonomy.KnowledgeTypeError as exc:
        return content, _err(str(exc), ErrorCode.INVALID_PARAM,
                             invalid_type=exc.value, path=path), None
    except Exception as exc:  # noqa: BLE001
        return content, _err(f"cannot validate knowledge/ `type`: {exc}",
                             ErrorCode.INTERNAL), None
    return rewritten, None, replaced


def _guard_knowledge_domain(path: str, content: str) -> tuple[str, dict | None, str | None]:
    """The ``domain`` half of ``_guard_knowledge_type`` (#949), same contract.

    ``domain`` names the ``knowledge/<domain>/`` directory, and a writer that
    could mint one is how 138 directories came to exist, 90 of them holding two
    notes or fewer. An alias is rewritten to its canonical value; an invented
    value is refused by name; a note with no ``domain:`` stays writable.
    """
    if not path.startswith("knowledge/") or not path.endswith(".md"):
        return content, None, None
    try:
        from scripts.vault import okf_taxonomy
    except Exception as exc:  # noqa: BLE001
        # Fail closed, for the reason the type guard gives.
        return content, _err(
            f"cannot validate knowledge/ `domain`: scripts.vault.okf_taxonomy is "
            f"unimportable ({exc})", ErrorCode.INTERNAL), None
    try:
        rewritten, replaced = okf_taxonomy.normalize_document_domain(content)
    except okf_taxonomy.KnowledgeDomainError as exc:
        return content, _err(str(exc), ErrorCode.INVALID_PARAM,
                             invalid_domain=exc.value, path=path), None
    except Exception as exc:  # noqa: BLE001
        return content, _err(f"cannot validate knowledge/ `domain`: {exc}",
                             ErrorCode.INTERNAL), None
    return rewritten, None, replaced


def _guard_research_route(path: str, content: str) -> dict | None:
    """Refuse a ``pipeline: research`` note landing outside ``knowledge/research/``.

    The write half of #3190, and the same predicate the Write/Edit lane asks
    (`agent_mcp/builtin_fs.py::_research_route_refusal`), read from
    ``scripts.vault.research_route`` so the two lanes cannot disagree about one
    card. Returns an error payload — write nothing — or None to proceed.

    Why a route and not a vocabulary: the two OKF guards above are scoped to
    ``knowledge/`` and no-op everywhere else, which is exactly how a card carrying
    ``pipeline: research`` + ``source: research-topic-1937`` came to be written at
    ``projects/ecep/…`` — past every check on this lane, with no registry row
    behind it, because the registry only ever hands the worker a path under
    ``knowledge/research/`` (``deep_research.note_path_for``) and only that path
    shape lets ``research_complete`` verify the note is really on disk (#1276). An
    off-route research card is an unregistered one, and an unregistered card that
    later vanished could not be reported by anything: #3190's card was gone in under
    two hours with no row, no commit and no tripwire that sees a one-file loss.

    Unlike the two guards beside it this one is NOT scoped to ``knowledge/`` — the
    off-route path IS the finding, so scoping it there would leave it unfired.
    """
    try:
        from scripts.vault import research_route
    except Exception as exc:  # noqa: BLE001
        # Fail closed, for the reason the type guard gives: a guard that cannot
        # read its own rule reports a verdict it cannot justify.
        return _err(f"cannot validate the research route: "
                    f"scripts.vault.research_route is unimportable ({exc})",
                    ErrorCode.INTERNAL)
    try:
        declared = research_route.research_route_refusal(path, content)
    except Exception as exc:  # noqa: BLE001
        return _err(f"cannot validate the research route: {exc}", ErrorCode.INTERNAL)
    if declared is None:
        return None
    route = f"{research_route.RESEARCH_NOTE_DIR}/"
    return _err(
        f"vault_write refused: {path} declares `pipeline: {declared}`, which routes "
        f"a research card to `{route}<slug>.md` — nothing was written. A card that "
        f"leaves that directory has no registry row, so `research_complete`'s "
        f"on-disk check never runs on it and its loss is unreportable (#3190). "
        f"Write it under `{route}` — or, if this is not a research card, drop the "
        f"`pipeline: {declared}` key rather than routing it here.",
        ErrorCode.INVALID_PARAM, off_route_pipeline=declared,
        required_dir=route, path=path)


def _protected_write_refusal(path: str) -> dict | None:
    """The write deny-set's answer for this vault-relative path, or None to allow.

    The third lane onto the identity file (#1757). The write deny-set names
    `~/obsidian/lloyd/SOUL.md` — its one entry that is a vault path — and the other
    two lanes that reach it ask the same predicate: Write/Edit
    (`agent_mcp/builtin_fs.py`, `_protected_path_refusal`) and Bash
    (`app/harness/protected_paths.py`). This lane asked nothing at all: its gates
    were normalisation, containment under `VAULT`, the two `knowledge/`-only OKF
    guards and `memory_write_error`, which maps only MEMORY.md/USER.md/
    `topics/<slug>`. So a turn refused `Write` on the identity file could land the
    same bytes one call later through here, and the refusal text told it to.

    Runs ahead of every other check here, including the OKF guards: this is a rule
    about *where* a write may land, not about what is in it, and the file it refuses
    is not a `knowledge/` note. It calls `write_deny_reason` rather than restating
    the set — one module decides, everyone else calls it — so this lane refuses
    exactly what the `Write`/`Edit` lane and the Bash lane refuse, with no answer
    short of that predicate able to differ between them. Nothing lifts it: the
    lift that used to sit behind the predicate had no caller and is gone (#3563),
    and the only route that writes a deny-set file is `automod_vault_land`, which
    validates the path against the prompt-surface contract and commits it with a
    `git` subprocess instead of asking this function.

    Fails closed, like the fs lane: a deny-set that cannot load is not a deny-set
    that passed, and "every write silently proceeded while the checker was broken"
    is the hole #1049 exists to close.
    """
    try:
        from app.harness.protected_paths import write_deny_reason
        label = write_deny_reason(str(VAULT / path))
    except Exception:  # noqa: BLE001 — an unloadable checker must not read as a pass
        logger.exception("protected-path check unavailable for vault path %s", path)
        return _err(f"vault_write refused: the protected-path check could not run, "
                    f"so {path} is not being written. Report this rather than "
                    f"working around it.", ErrorCode.PROTECTED_PATH)
    if label is None:
        return None
    try:  # one durable row per refusal (app/harness/denial_journal.py); never decides
        from app.harness import denial_journal
        denial_journal.record(guard="protected_write", where="dispatch",
                              session_id=get_bound_session(), tool="vault_write",
                              reason=f"protected path ({label})", excerpt=str(path),
                              label=str(label))
    except Exception:  # noqa: BLE001
        pass
    return _err(f"vault_write refused: {path} is protected ({label}). This lane "
                f"refuses it for every session, like `Write` and `Edit`. Land the "
                f"change through the route that validates it — `automod_vault_land` "
                f"for vault and prompt surfaces, an automod round for code — or ask "
                f"Alan.", ErrorCode.PROTECTED_PATH)


def _bench_assertion_refusal(path: str, content: str) -> dict | None:
    """Refuse a bench task the judge cannot grade, or None to allow (#2286).

    The `vault_write` lane of the bench assertion rail — the property, why it is a
    refusal rather than a skill instruction, and the lane enumeration are in
    `app/harness/bench_authoring.py`. Same shape as `_protected_write_refusal` beside it:
    one predicate from one module, a journal row, `_err` with `PROTECTED_PATH`, and
    fail-closed on an unloadable rail.

    This is the only lane that sees the BYTES, so it is the only lane that can honour a
    frontmatter `id` differing from the filename — and `load_bench_tasks` keys on that
    id, so checking the stem alone here would let
    `vault_write("lloyd/bench/bench_029_x.md", id: bench_999_sneaky)` through with the
    judge none the wiser. Absolute path, because this tool's argument is vault-RELATIVE
    and `corpus_target` resolves a bare relative path against this process's own cwd —
    the lloyd tree, where `lloyd/bench/` exists as a directory name but holds no corpus.
    """
    try:
        from app.harness.bench_authoring import bench_write_defect, record_refusal
        defect = bench_write_defect(str(VAULT / path), content=content)
    except Exception as exc:  # noqa: BLE001 — an unloadable rail is not a rail that passed
        logger.exception("bench assertion rail unavailable for vault path %s", path)
        record_refusal("dispatch", "vault_write", path,
                       f"the rail itself could not run ({exc})")
        return _err("vault_write refused: the bench assertion rail could not run, so "
                    f"{path} is not being written. Report this rather than working "
                    "around it.", ErrorCode.PROTECTED_PATH)
    if not defect:
        return None
    record_refusal("dispatch", "vault_write", path, defect)
    return _err(f"vault_write refused: {defect}", ErrorCode.PROTECTED_PATH)


def _is_autonomy_task_path(path: str) -> bool:
    """True when this path addresses a file the scheduler could dispatch.

    A predicate, not a string test, and it reduces before it compares:
    `Path("./autonomy/96-x.md").parts` is `('autonomy', '96-x.md')` while
    `"./autonomy/96-x.md".startswith("autonomy/")` is False, and `VAULT /` either
    spelling is the SAME file. The first round of #2362 gated both phases on that
    prefix over the string `_normalize_vault_path` handed back — which, until the
    reduction added in this round's fixup, still carried the caller's dots — so one
    leading `./` reached a live task file with both phases returning None. The
    normalizer is now the root fix; this is the second line, so a phase reached
    through any other caller, or a path that never went through the normalizer,
    cannot reintroduce the bypass.

    The subtree counts, not just the live directory: `AUTONOMY_DIR.glob("*.md")` is
    non-recursive (`app/autonomy.py:101`), which is how retirement works — the 14
    files in `autonomy/_archived/` are invisible to that walk while still carrying
    `status: up_next` on disk, so restoring one is a write of the same bytes one
    level up. A prefix rule over the subtree covers that; a name list over the live
    directory would be a second decision, made here, about what dispatches.
    """
    try:
        parts = Path(path).parts
    except (TypeError, ValueError):  # a path this cannot even name is not a pass
        return True
    return bool(parts) and parts[0] == "autonomy" and path.endswith(".md")


def _record_schedule_refusal(path: str, reason: str) -> None:
    """One durable row per schedule-rail refusal; never a decision of its own.

    Same convention as the protected-path and bench refusals in this module
    (`app/harness/denial_journal.py`): the journal is how anyone finds out a writer
    was stopped, and a journal that is down must not become a second verdict.
    """
    try:
        from app.harness import denial_journal
        from agent_mcp._shared import get_bound_session
        denial_journal.record(guard="autonomy_schedule_rail", where="dispatch",
                              session_id=get_bound_session() or "", tool="vault_write",
                              reason=reason[:600], excerpt=str(path),
                              label="dispatch-affecting field on an autonomy task file")
    except Exception:  # noqa: BLE001
        pass


def _record_body_refusal(path: str, reason: str) -> None:
    """Journal a refused autonomy body. Never raises: a refusal the journal cannot
    see is still a refusal, and losing the journal row is the lesser failure.

    One guard name for both phases of this lane and for the Write/Edit lane's body
    rule too, so the owed-check over the denial journal is one grep
    (`guard="autonomy_body_rail"`) and every row it finds names the path and the
    offending tool names in its own `excerpt`.
    """
    try:
        from app.harness import denial_journal
        from agent_mcp._shared import get_bound_session
        denial_journal.record(guard="autonomy_body_rail", where="dispatch",
                              session_id=get_bound_session() or "", tool="vault_write",
                              reason=f"{path}: {reason}"[:600], excerpt=str(path),
                              label="body orders a tool its built prompt never names")
    except Exception:  # noqa: BLE001 — journaling must never become why a write failed
        logger.debug("autonomy body rail: denial journal unavailable", exc_info=True)


def _record_contract_refusal(path: str, reason: str) -> None:
    """Journal a refused contract line, beside the body-row recorder above.

    Its OWN guard name, `autonomy_contract_rail`, because the owed check after this
    lands is "did the new rail cry wolf at a real write", and a grep that has to
    separate two rules by reading prose is a grep that gets answered wrong. Same
    never-raises discipline: a refusal the journal cannot see is still a refusal.
    """
    try:
        from app.harness import denial_journal
        from agent_mcp._shared import get_bound_session
        denial_journal.record(guard="autonomy_contract_rail", where="dispatch",
                              session_id=get_bound_session() or "", tool="vault_write",
                              reason=f"{path}: {reason}"[:600], excerpt=str(path),
                              label="numbered task body missing TASK_BODY_CONTRACT")
    except Exception:  # noqa: BLE001 — journaling must never become why a write failed
        logger.debug("autonomy contract rail: denial journal unavailable", exc_info=True)


def _autonomy_contract_refusal(path: str, content: str) -> dict | None:
    """Refuse a numbered task body that does not open with `TASK_BODY_CONTRACT` (#3658).

    The lane the incident took: `autonomy/104-scheduled-ceiling-flip-gate-daily-record.md`
    went in through a vault land carrying the RETIRED wording of the line (`d46cdd257`,
    2026-10-31 22:29), nothing refused it, and the file's corpus node went red on an
    unrelated round's base probe — which cost a `high` item and a 21-turn implement round
    (`SM_20261101_054543`) to heal five words of prose (`469a146f9`).

    The decision is `agent_mcp._shared.body_contract_violation`, the same call
    `tests/test_research_doc_claims.py::test_task_body_opens_by_saying_it_is_not_delivered`
    makes, so this lane cannot refuse a body the pin would pass nor land one it would
    redden. It answers None for every path the pin does not grade — `autonomy/_config.md`,
    the dated reports, `autonomy/_archived/*` — which is what keeps a benign write landing.
    Fail-closed like the rail beside it: a predicate that cannot run is a refusal that
    says which, not a pass.

    Returns None to let the write through; a refusal changes no bytes, and both callers
    reach it ahead of the ledger, the audit row and the write itself.
    """
    try:
        from agent_mcp._shared import body_contract_line, body_contract_violation
        violation = body_contract_violation(path, content)
    except Exception as exc:  # noqa: BLE001 — an unloadable rail is not a rail that passed
        logger.exception("autonomy contract rail unavailable for vault path %s", path)
        _record_contract_refusal(path, f"the predicate itself could not run ({exc})")
        return _err("vault_write refused: the autonomy contract rail could not run, so "
                    f"{path} is not being written. Report this rather than working "
                    "around it.", ErrorCode.PROTECTED_PATH)
    if violation is None:
        return None
    _record_contract_refusal(path, violation)
    return _err(
        # The line goes FIRST and alone after one short sentence, because `_err` caps the
        # message at 500 characters and the violation text is 610 on its own: the first
        # draft of this rail spent its whole budget quoting the offending line's opening
        # and truncated the constant mid-word, which is the half of clause 2 an author
        # otherwise pays a grep of `agent_mcp/_shared.py` to recover. The observed line and
        # the reasoning ride along uncapped, in fields a JSON reader sees in full.
        f"vault_write refused: {path} is a numbered autonomy task file with no contract "
        f"line. Add this as the body's first line:\n\n{body_contract_line()}",
        ErrorCode.PROTECTED_PATH, path=path, rule="body_missing_contract",
        guard="autonomy_contract_rail",
        observed=violation,
        why=("That line is what says a body is documentation plus the machine-written "
             "activity log rather than an instruction channel: `_build_task_prompt` "
             "delivers the `skill_name` SKILL.md and the front-matter `description` and "
             "never reads below it, so prose here reaches no run while every later reader "
             "takes it for an order."),
        graded_by=("tests/test_research_doc_claims.py::"
                   "test_task_body_opens_by_saying_it_is_not_delivered"))


def _autonomy_body_refusal(path: str, content: str) -> dict | None:
    """Refuse a task body that orders a tool the task's own built prompt never names.

    THE COST THIS PAYS FOR, measured rather than imagined. `autonomy/97-landed-outcomes-daily-record.md`
    arrived in the graded corpus with an "Arming" section backticking two tools its
    delivered prompt does not contain. Nothing refused it: the predicate lived only
    inside the corpus guard's file, and the guard is graded at automod vault-land, so
    the red surfaced hours later as another round's base probe (`1 failed, 113 passed`
    at base `e2ce15a5`) and was repaired by an unrelated item's vault land (`9cc48cee`,
    #2587). That is a red tree, a `high` item and a spent round on the price of a
    five-word body edit — which is why this refuses rather than warns.

    The predicate is `agent_mcp._shared.body_undelivered_tools`, the same call
    `tests/test_research_doc_claims.py`'s corpus node makes, so a write can never be
    refused for something the guard would pass, nor land something the guard would
    redden. Fail-closed like the rails beside it: a predicate that cannot run (the
    tool universe failing its own floor, the task's skill unreadable) is a refusal
    that says which, not a pass. Writes onto `autonomy/*.md` are rare and the fix is a
    retry; a hole here is what this item is filed about.

    Returns None for a body with nothing to report — which includes a file that is not
    a task at all (no `id` in its front matter), so `autonomy/_config.md` and the
    drafts beside it keep landing.
    """
    try:
        from agent_mcp._shared import body_undelivered_tools
        offenders = body_undelivered_tools(content)
    except Exception as exc:  # noqa: BLE001 — an unloadable rail is not a rail that passed
        logger.exception("autonomy body rail unavailable for vault path %s", path)
        _record_body_refusal(path, f"the predicate itself could not run ({exc})")
        return _err("vault_write refused: the autonomy body rail could not run, so "
                    f"{path} is not being written. Report this rather than working "
                    "around it.", ErrorCode.PROTECTED_PATH)
    if not offenders:
        return None
    named = ", ".join(f"`{name}`" for name in offenders)
    _record_body_refusal(path, f"body orders {named}")
    return _err(
        f"vault_write refused: {path}'s body orders {named}, and that task's built "
        "prompt never names it. What a run is actually delivered is `silent_hint`, "
        "the SKILL.md its `skill_name` points at and the front-matter `description` — "
        "never the body — so this line reaches no run: it is documentation claiming an "
        "instruction that was never delivered, and every later reader takes it as one. "
        "Put the tool in the `description` (or in that SKILL.md) if the run is meant to "
        "call it, or drop the instruction from the body. "
        "`tests/test_research_doc_claims.py::test_no_task_body_orders_a_tool_its_"
        "prompt_never_names` grades this rule over the whole corpus, so landing this "
        "write would have reddened the next round that touched the file.",
        ErrorCode.PROTECTED_PATH)


def _autonomy_schedule_refusal(path: str, content: str) -> dict | None:
    """Refuse a `vault_write` that would ARM a task by creating it (#2362), phase A.

    The rail was written for the tool that asks (#724, `app/harness/policy.py`: an
    unattended `autonomy_write_task` may not move a field the scheduler dispatches
    on) and #2190 extended it to the vault round's landing route. The third lane
    onto the same files was left open, and it is the one with nothing in front of
    it: `vault_write` is tier 1 and consults only the protected-path deny-set,
    whose five entries (`app/harness/protected_paths.py`) do not include
    `~/obsidian/autonomy/`, the directory the scheduler reads
    (`app.autonomy.AUTONOMY_DIR`). So a call the rail denied could be spelled one
    tool later and land in the same file: on 2026-10-05 a turn created
    `autonomy/96-djev-name-prior-probe.md` `status: up_next` through here at
    06:27:38.866Z and `run_scheduled-task_20261005_062825_b3ceb1` started 47
    seconds later, while the same turn's `autonomy_write_task` for that target was
    refused at 06:38:16Z. 17 of the 2514 rows in `memory/audit/writes.jsonl` are
    `vault_write` onto `autonomy/`, across 7 sessions.

    The rule is the landing route's rule, read from the rail's own frozenset and
    its helpers in `app/harness/policy.py`, never copied: a write that moves a
    VALUE is refused, one that rewrites the description or an Activity Log line is
    not, a re-quoted timestamp is not, and a CREATE is judged only on whether it
    arms. Fail-closed in both directions: front matter this cannot turn into a
    mapping is a refusal, and a rail that cannot be imported stops the write.

    The body has exactly one exception (#2589): `_autonomy_body_refusal` below
    applies the #2265 corpus guard's predicate — a backticked tool name in the
    instruction region that the task's own built prompt never names — so the write
    that would have joined the graded corpus unrefused is refused at the write. The
    guard and the rails call the same shipped function, because a rule with two
    definitions is a rule whose rails drift from the corpus they guard.

    SPLIT ACROSS THE LOCK, BECAUSE THE WRITER'S OWN INVARIANT SAYS SO. Reading a
    target outside `commit_lock` is what
    `tests/test_memory_writer_lane.py::test_commit_site_writes_atomically_under_the_shared_lock`
    refuses for this function, and `_vault_write` reads its pre-image only inside
    the lock — so the diff against existing bytes happens in
    `_autonomy_schedule_move_refusal`, in that critical section, while this phase
    handles what needs no pre-image: a create, which has none by definition, and
    the rail's health. A file that appears between the two is judged by phase B on
    the bytes the commit block actually read, which is the narrower window phase A
    would have opened itself.

    Because phase A runs before `_vault_write`'s `mkdir`, a refusal on the create
    path returns before any directory is made — the wart `_vault_edit`'s comment
    avoids by checking ahead of its `mkdir` is not present here, and
    `test_an_up_next_create_is_refused_wherever_the_directory_already_sits` pins it
    on the two shapes that make it non-obvious: a box whose `autonomy/` does not
    exist yet, and a create one level down inside the task dir. That second shape is
    covered because the test is on the PREFIX, not on one filename — and it is
    deliberate depth, not a claim about what runs: the scheduler's walk is
    `AUTONOMY_DIR.glob("*.md")`, non-recursive (`app/autonomy.py:101`), so a file in
    `autonomy/_archived/` is invisible to it today. What a subdir create still is, is
    the half-step of a RESTORE: retirement moves a file into `_archived/` without
    changing its `status` (`_archived/25-memory-capture.md:27` still reads
    `up_next`), so bringing a retired task back is a create of those same bytes one
    level up, and that is arming.
    """
    if not _is_autonomy_task_path(path):
        return None  # `status` is a backlog item's field too; the scheduler reads only these
    try:
        # The field set is read here for the refusal text: a lane that cannot load
        # the rule says WHICH fields it could not verify, spelled from the set
        # rather than from a sentence this module maintains.
        from app.harness.policy import (DISPATCHING_STATUS, SCHEDULE_STATE_FIELDS,
                                       create_arms_a_task, create_declares_grants,
                                       front_matter_map, grants_rail_refusal,
                                       GRANTS_CREATE_REASON)
    except Exception as exc:  # noqa: BLE001 — an unloadable rail is not a rail that passed
        _record_schedule_refusal(path, f"the rail itself could not run ({exc})")
        return _err("vault_write refused: the autonomy schedule rail could not run, "
                    f"so {path} is not being written. Report this rather than working "
                    "around it.", ErrorCode.PROTECTED_PATH)
    held = ", ".join(f"`{f}`" for f in sorted(SCHEDULE_STATE_FIELDS))
    if (VAULT / path).is_file():
        return None  # phase B has the diff, under the lock, on the writer's pre-image
    new_fm = front_matter_map(content)
    if new_fm is None:
        _record_schedule_refusal(path, "no parseable front matter on a create")
        return _err(f"vault_write refused: {path} would be created with no front "
                    f"matter this rail can read, so none of the dispatch fields the "
                    f"scheduler reads ({held}) can be checked. Refusing rather than "
                    "guessing.", ErrorCode.PROTECTED_PATH)
    if create_declares_grants(new_fm):
        # #4155's create arm, asked BEFORE the arming question: a created task that
        # declares its own licence is refused whatever its `status` says, because
        # `create_arms_a_task` reads `status` alone and the licence is the half that
        # outlives the create — `sync_task_grants` mints it into `authority_grants` on
        # the task's first run, whether or not that run was this write's doing.
        _record_schedule_refusal(path, "create declaring a `grants:` block")
        return _err(f"vault_write refused: {path}: "
                    + grants_rail_refusal(path, [GRANTS_CREATE_REASON]),
                    ErrorCode.PROTECTED_PATH)
    if create_arms_a_task(new_fm):
        _record_schedule_refusal(path, f"create with status: {DISPATCHING_STATUS}")
        return _err(f"vault_write refused: {path} would be created `status: "
                    f"{DISPATCHING_STATUS}`, which arms a task — the #724 grant rail "
                    "refuses that unattended on autonomy_write_task and this lane "
                    "holds to the same rule. Create it `status: draft` and let a "
                    "human, or a granted call, arm it.", ErrorCode.PROTECTED_PATH)
    # The dispatch fields are clean; the body is the other thing this file can carry
    # that nothing else checks on a create (#2589). Ordered after the arming check so
    # a create that is both armed and badly worded is refused for the dangerous half.
    # The contract line is the first of the two body rules (#3658): it is the shorter
    # question, and a create missing it is the exact shape `d46cdd257` landed.
    refusal = _autonomy_contract_refusal(path, content)
    if refusal is not None:
        return refusal
    return _autonomy_body_refusal(path, content)


def _autonomy_schedule_move_refusal(path: str, content: str,
                                    pre_bytes: "bytes | None") -> dict | None:
    """Refuse a `vault_write` that MOVES a dispatch field (#2362), phase B.

    Called from inside `_vault_write`'s `commit_lock` block on the same pre-image
    bytes the change ledger is about to record, before that entry is opened and
    before the write: a refusal here changes no bytes, records no ledger entry and
    appends no audit row, and it cannot be overtaken by a concurrent write to the
    same file, because the read and the replace are one critical section.

    Same rule, same frozenset, same fail-closed as phase A. An existing file whose
    bytes could not be read is a refusal: a rail that cannot see the value it
    protects cannot say nothing moved.
    """
    if not _is_autonomy_task_path(path):
        return None
    try:
        from app.harness.policy import (SCHEDULE_STATE_FIELDS, first_arm_allowed,
                                       front_matter_map, grants_rail_refusal,
                                       grants_widenings, schedule_value_moves,
                                       shown_schedule_value)
    except Exception as exc:  # noqa: BLE001 — see phase A
        _record_schedule_refusal(path, f"the rail itself could not run ({exc})")
        return _err("vault_write refused: the autonomy schedule rail could not run, "
                    f"so {path} is not being written. Report this rather than working "
                    "around it.", ErrorCode.PROTECTED_PATH)
    held = ", ".join(f"`{f}`" for f in sorted(SCHEDULE_STATE_FIELDS))
    if pre_bytes is None:
        if not (VAULT / path).is_file():
            # No pre-image and no file: it is a CREATE, so judge it as one — do not
            # assume phase A did. Phase A returns None for an existing file precisely
            # so this section holds the diff, and if that file went away between the
            # two phases (a retirement moving it out of the live set does exactly
            # that), the assumption would wave an armed create through the one branch
            # with no pre-image to compare against. Re-running phase A costs one
            # front-matter parse and is the same rule, not a second copy of it.
            return _autonomy_schedule_refusal(path, content)
        _record_schedule_refusal(path, "the on-disk task file could not be read")
        return _err(f"vault_write refused: {path} exists and could not be read to "
                    "compare its dispatch state, so nothing is being written.",
                    ErrorCode.PROTECTED_PATH)
    old_fm = front_matter_map(pre_bytes.decode("utf-8", errors="replace"))
    new_fm = front_matter_map(content)
    if old_fm is None or new_fm is None:
        which = "the incoming" if new_fm is None else "the on-disk"
        _record_schedule_refusal(path, "front matter unreadable on one side")
        return _err(f"vault_write refused: {which} front matter of {path} cannot be "
                    f"read as a mapping, so none of the dispatch fields ({held}) can "
                    "be checked against it. Repair the front matter rather than "
                    "writing past it.", ErrorCode.PROTECTED_PATH)
    widens = grants_widenings(old_fm, new_fm)
    if widens:
        # #4155, and asked before the dispatch comparison below: `grants:` is not a
        # dispatch field, so `schedule_value_moves` cannot see it, yet it is the field
        # that MINTS the authority to move them — `sync_task_grants` turns this block
        # into an `authority_grants` row scoped `autonomy-task:<id>` on the task's next
        # run. A block parsing equal to the pre-image's, or smaller than it, returns no
        # reasons and lands: the eight jobs licensed at vault `60b3f2c3` rewrite these
        # files every cycle through `yaml.dump`, and #2313's withdrawal pass is a round
        # that must still be able to delete one.
        _record_schedule_refusal(path, "; ".join(widens))
        return _err(f"vault_write refused: {path}: {grants_rail_refusal(path, widens)}",
                    ErrorCode.PROTECTED_PATH)
    moves = schedule_value_moves(old_fm, new_fm)
    if not moves or first_arm_allowed(path, old_fm, new_fm):
        # Nothing dispatch-affecting moved, but the body still came through this
        # branch, and #2589 is the write that rewrote a task's body with no dispatch
        # field in sight. The dispatch comparison stays first: a write that both moves
        # `status` and orders an undelivered tool is refused for the field, because
        # that is the half that could run.
        #
        # An allowed FIRST ARM (#3464) falls through here too, and only here: whether
        # `draft -> up_next` on a never-run, unparked task is the one move this lane may
        # land is `policy.first_arm_allowed`'s answer, not a condition restated in this
        # file, and the body check still runs over it — so a write that both arms a task
        # and orders a tool its prompt never names is refused for the body, the same
        # dangerous-half-first order every other case on this lane keeps.
        #
        # The contract line rides the same call site (#3658): rewriting a body without
        # moving a dispatch field is precisely how `d46cdd257`'s stale line reached
        # `autonomy/104-…`, and a rule on the create phase alone never sees it.
        refusal = _autonomy_contract_refusal(path, content)
        if refusal is not None:
            return refusal
        return _autonomy_body_refusal(path, content)
    field, old, new = moves[0]
    _record_schedule_refusal(path, f"{field}: {old!r} -> {new!r}")
    return _err(
        f"vault_write refused: {path} would move `{field}` "
        f"{shown_schedule_value(old)} -> {shown_schedule_value(new)}"
        + (f" (and {len(moves) - 1} other dispatch field(s): "
           f"{', '.join(f for f, _, _ in moves[1:])}" if len(moves) > 1 else "")
        + f" — a dispatch-affecting field, which the #724 grant rail refuses unattended "
        f"on autonomy_write_task, and this lane holds to the same rule. Land the rest, "
        f"and let a human or a granted call move `{field}`.", ErrorCode.PROTECTED_PATH)


#: The one path segment whose wholesale overwrite is gated (#3291). Chosen by count, not
#: by feel: of the 5402 rows in `~/obsidian/memory/audit/writes.jsonl`, 2875 carry a
#: non-empty `pre_sha256` (an overwrite of an existing file), and by first segment those
#: are `lloyd` 2714, `knowledge` 52, `memory` 50, `skills` 26, `backlog` 17, `autonomy` 9.
#: The `lloyd/` population is the nightly loaded-memory lane, which rewrites `MEMORY.md`
#: and its ledger whole without reading them first — a gate on every overwrite would
#: refuse the memory writer every night. On `knowledge/` it covers the class that was
#: actually clobbered, at ~2% of overwrite traffic.
_CLOBBER_GUARDED_SEGMENT = "knowledge/"


def _record_note_seen(target: Path) -> None:
    """Say that THIS session has now seen `target`, in the registry `Write` consults.

    One registry, not a second one. `agent_mcp/builtin_fs.py` keys `_read_records` by
    `os.path.realpath`, holds the read-before-overwrite rule for `Write`/`Edit`, and
    records both after a `Read` (:883) and after its own write (:1506). If this lane kept
    its own copy the two would answer "has this session looked at that file?" differently
    for the same file — and the lane with the weaker answer is the one callers end up on,
    which is how #3291's overwrite happened on the lane the skills are told to use.

    Never raises: a write that fails because its own bookkeeping failed would be worse
    than an unrecorded one, and the guard degrades to asking for one read.
    """
    try:
        from agent_mcp.builtin_fs import _record_seen, _stat_key
        _record_seen(get_bound_session(), os.path.realpath(target), _stat_key(str(target)))
    except Exception:  # noqa: BLE001
        logger.warning("vault clobber guard: read-record failed for %s", target,
                       exc_info=True)


def _note_clobber_refusal(path: str, target: Path, pre_bytes: "bytes | None",
                          session_id: str) -> "dict | None":
    """Refuse a wholesale overwrite of a `knowledge/` note this session never read (#3291).

    Returns an error payload — nothing written, no ledger entry, no audit row — or None to
    proceed. The rule is the sibling lane's, transplanted: `_gate_check` asks
    `_seen(session_id, realpath)` and refuses `Write` over a file the session has not Read.
    `vault_write` had every other guard on that lane — protected-path, bench-assertion,
    autonomy dispatch, research route, both OKF vocabulary guards, the memory ceiling —
    and not that one, so the note an interactive session had never opened was replaced by
    `write_text_durable` with `{"success": true}` as the only signal. The 2026-10-24 case:
    `knowledge/papers/2610.14224-harness2-…md`, over a `digest: full` note the
    youtube-digest worker authored 2026-10-15.

    Four exemptions, each one a lane that would break without it:
      * outside `knowledge/` (see `_CLOBBER_GUARDED_SEGMENT`), and non-`.md` — the two OKF
        guards beside this take the same shape, and a binary under `knowledge/` has no
        `vault_read` half to clear the gate with, so a refusal there would be a dead end;
      * a create (`pre_bytes is None`): nothing is being clobbered, exactly `Write`'s
        `mut.kind == "write" and not mut.existed`;
      * no bound session — the 2703 turn-less rows are the in-process nightly writers, and
        there is no caller standing there to instruct;
      * `harness.edit_gates.enabled` false: one switch for both lanes, or `vault_write`
        becomes the route around a switch an operator has already thrown.

    A recorded read whose stat no longer matches is refused too, which is the second half
    of the sibling's rule and the same reasoning: the file moved under the caller after it
    looked, so the bytes it is about to write were composed against something gone.
    """
    if not path.startswith(_CLOBBER_GUARDED_SEGMENT) or not path.endswith(".md"):
        return None
    if pre_bytes is None:
        return None
    if not session_id:
        return None
    try:
        from agent_mcp.builtin_fs import _gates_enabled, _seen, _stat_key
    except Exception as exc:  # noqa: BLE001
        # Fail open, and say so: this guard protects a note, and the same failure in the
        # module it borrows from means the whole Write/Edit lane is down too. A guard that
        # cannot read its rule reports a verdict it cannot justify — but unlike a
        # vocabulary guard, refusing every knowledge write over a rule that failed to
        # import would break the digest and research lanes to protect one file.
        logger.warning("vault clobber guard: builtin_fs unimportable (%s), allowing", exc)
        return None
    if not _gates_enabled():
        return None

    real = os.path.realpath(target)
    rec = _seen(session_id, real)
    if rec is None:
        reason = (f"{path} already exists ({len(pre_bytes)} B) and has not been read in "
                  f"this session")
    else:
        current = _stat_key(str(target))
        if current is None or current == rec:
            return None
        reason = (f"{path} changed on disk since this session read it "
                  f"({len(pre_bytes)} B now)")

    try:  # one durable row per refusal; never a second verdict
        from app.harness import denial_journal
        denial_journal.record(guard="vault_note_clobber", where="dispatch",
                              session_id=session_id, tool="vault_write",
                              reason=reason[:600], excerpt=str(path),
                              label="unread wholesale overwrite of a knowledge/ note")
    except Exception:  # noqa: BLE001
        pass
    return _err(
        f"vault_write refused: {reason}. Nothing was written — the file on disk is the "
        f"version someone else authored. Call `vault_read` on `{path}` (a partial read "
        f"with start_line/num_lines is enough), read what is actually there, then write "
        f"again — and if what is there is a finished note another job wrote, merging "
        f"into it is usually the right answer, not replacing it. #962's change ledger "
        f"holds the pre-image of any write this lane does land.",
        # INVALID_PARAM, not PROTECTED_PATH: PROTECTED_PATH tells the caller the target is
        # un-writable by policy for every session, which is false here — the file becomes
        # writable the moment the session reads it.
        ErrorCode.INVALID_PARAM, path=path)


#: `vault_write`'s write modes (#4453). `overwrite` is the default and the only
#: shape the tool had before; `append` adds `content` after the file's bytes.
VAULT_WRITE_MODES = ("overwrite", "append")


def _append_prospective(path: str, params: dict) -> "tuple[str, bytes | None, dict | None]":
    """``(mode, pre_image, error)`` for a `vault_write` call (#4453).

    For ``mode: "append"`` the pre-image is read here, after the same containment
    check the write itself makes, so every content guard can be handed pre-image +
    fragment — the bytes that would actually land. ``_vault_write`` re-reads the
    pre-image inside ``commit_lock`` and refuses when it moved in between, so what
    the guards priced is what is written. A pre-image that is not UTF-8 cannot be
    appended to as text and is refused rather than guessed at.
    """
    mode = params.get("mode") or "overwrite"
    if mode not in VAULT_WRITE_MODES:
        return mode, None, _err(f"vault_write: unknown mode {mode!r}; expected one of "
                                f"{', '.join(VAULT_WRITE_MODES)}", ErrorCode.INVALID_PARAM)
    if mode != "append":
        return mode, None, None
    target = VAULT / path
    if not target.resolve().is_relative_to(VAULT.resolve()):
        return mode, None, _err(_vault_escape_message(path, target), ErrorCode.PATH_ESCAPE)
    pre = _read_pre_bytes(target)
    if pre is not None:
        try:
            pre.decode("utf-8")
        except UnicodeDecodeError:
            return mode, None, _err(f"vault_write refused: {path} is not UTF-8 text, so "
                                    f"it cannot be appended to.", ErrorCode.INVALID_PARAM,
                                    path=path)
    return mode, pre, None


#: The last append each tool call landed, keyed ``(session, call_id)`` → ``(path,
#: sha256 of the fragment, result)``. `vault_write` is badged idempotent, and
#: `MCPPool._retry_safe` re-sends such a call after a transport drop with the same
#: `lloyd/call_id` — so an append whose first copy DID land must answer the retry
#: from here rather than add the section twice. Bounded; an in-process caller (no
#: call id) is never retried by the pool and is not recorded.
_APPENDS_BY_CALL: "dict[tuple[str, str], tuple[str, str, dict]]" = {}
_APPENDS_BY_CALL_CAP = 512


def _append_call_key() -> "tuple[str, str] | None":
    from agent_mcp import _task_registry
    call_id = _task_registry.current_call_id.get()
    if not call_id:
        return None
    return (get_bound_session() or "", call_id)


def _removed_line_count(pre_bytes: "bytes | None", content: str) -> int:
    """How many pre-image lines are absent from ``content``, counted as a multiset.

    0 for a create and for a write that keeps every line; a line the old file held
    twice and the new file holds once counts once. Reported, never refused on:
    whole-note rewrites drop lines legitimately (#4453's "deliberately not asked").
    """
    if not pre_bytes:
        return 0
    from collections import Counter
    old = Counter(pre_bytes.decode("utf-8", errors="replace").splitlines())
    new = Counter(content.splitlines())
    return sum((old - new).values())


def _vault_write(params: dict) -> dict:
    path, norm_err = _normalize_vault_path(params.get("path", ""))
    if norm_err:
        return _err(norm_err, ErrorCode.MISSING_PARAM if "required" in norm_err else ErrorCode.PATH_ESCAPE)
    if path.startswith(REPO_ARCHITECTURE_COLLECTION + "/"):
        return _err(f"{path} is a lloyd checkout doc, not a vault note; it is code, "
                    f"changed with Edit in the checkout and landed like code.",
                    ErrorCode.PATH_ESCAPE)
    refusal = _protected_write_refusal(path)
    if refusal is not None:
        return refusal
    content = params.get("content", "")
    # #4453: `mode: "append"` turns `content` into a fragment added after the file's
    # bytes. Every guard below is handed the PROSPECTIVE WHOLE FILE, so the append
    # route is priced exactly as an overwrite carrying those bytes would be.
    mode, append_pre, append_err = _append_prospective(path, params)
    if append_err is not None:
        return append_err
    fragment = content
    if mode == "append":
        content = append_pre.decode("utf-8") + fragment if append_pre else fragment
    refusal = _bench_assertion_refusal(path, content)
    if refusal is not None:
        return refusal
    # The #724 dispatch-field rail's third lane (#2362), phase A: the create rule,
    # beside the other pre-lock guards. The diff rule is phase B, inside the lock.
    refusal = _autonomy_schedule_refusal(path, content)
    if refusal is not None:
        return refusal
    # #3190's route guard, at the same pre-lock position as the guards above: a
    # refusal here returns before the ledger, the `mkdir` and the write, so the
    # refused path leaves no file and no directory behind. It sits BEFORE the two
    # OKF guards because it is the wider rule — theirs no-op outside `knowledge/`,
    # and an off-route card is precisely a card outside `knowledge/`.
    refusal = _guard_research_route(path, content)
    if refusal is not None:
        return refusal
    headroom = None  # #4121: the advisory notice, set below; None when quiet
    try:
        content, type_err, replaced = _guard_knowledge_type(path, content)
        if type_err is not None:
            return type_err
        content, domain_err, domain_replaced = _guard_knowledge_domain(path, content)
        if domain_err is not None:
            return domain_err
        if mode == "append" and append_pre and not content.encode("utf-8").startswith(append_pre):
            # A normalizing guard rewrote the existing bytes (a retired `type:`/`domain:`
            # spelling in the note's front matter): that is a rewrite, not an append.
            return _err(f"vault_write refused: appending to {path} would also rewrite "
                        f"its existing front matter (a retired `type`/`domain` "
                        f"spelling). Nothing was written. vault_read it and overwrite "
                        f"it whole (no `mode`) instead.", ErrorCode.INVALID_PARAM,
                        path=path)
        target = VAULT / path
        if not target.resolve().is_relative_to(VAULT.resolve()):
            return _err(_vault_escape_message(path, target), ErrorCode.PATH_ESCAPE)
        # The third lane onto the same two files (`memory_add`, Write/Edit, this),
        # so it carries the same ceiling — a guard on one lane only is a guard on
        # whichever lane the writer did not choose. Refusal, not commit: it returns
        # before the lock, the ledger and the mkdir, like the escape check above it.
        ceiling_msg = memory_write_error(target, content)
        if ceiling_msg:
            return _err(ceiling_msg, ErrorCode.INVALID_PARAM)
        # The advisory half (#4121), priced on the same post-guard `content` the
        # refusal above was priced on, so what is reported is what lands. A write of
        # `lloyd/USER.md` through this lane is one of the three routes onto a loaded
        # profile, and until now it was the lane that said least about the ceiling.
        headroom = memory_write_warning(target, content)
        target.parent.mkdir(parents=True, exist_ok=True)
        # Same lock key the memory tools and Write/Edit take: `vault_write` with
        # path `lloyd/MEMORY.md` is the same state as `memory_add`, spelled a
        # third way, and a whole-file overwrite here used to drop whatever the
        # other lane had appended. The lock is off-tree (`lock_file_for`) — a
        # sibling `<name>.lock` here would be a new file in the vault, and
        # `lloyd/.research-queue.lock` is that precedent, tracked in git.
        scope = _ledger_scope()
        try:
            with commit_lock(target):
                pre_bytes = _read_pre_bytes(target)
                call_key = _append_call_key() if mode == "append" else None
                frag_sha = _sha256_bytes(fragment.encode("utf-8")) if call_key else ""
                seen = _APPENDS_BY_CALL.get(call_key) if call_key else None
                if seen is not None and seen[:2] == (path, frag_sha):
                    # The pool's retry of an append that already landed: answer it,
                    # do not append the same section a second time.
                    return {**seen[2], "replayed": True}
                if mode == "append" and pre_bytes != append_pre:
                    # The guards above priced pre-image + fragment; another writer
                    # moved the file since, so those bytes are not what would land.
                    return _err(f"vault_write refused: {path} changed while this "
                                f"append was being checked. Nothing was written; call "
                                f"again.", ErrorCode.LOCK_TIMEOUT, path=path)
                # #2362 phase B: the diff against the file being replaced, on the
                # same bytes the ledger is about to record and inside the same
                # critical section — ahead of the write, so a refusal changes no
                # bytes and never reaches `_ledger_record` or `_audit_write`, and
                # after the read, so no concurrent writer can overtake it between
                # the comparison and the replace.
                refusal = _autonomy_schedule_move_refusal(path, content, pre_bytes)
                if refusal is not None:
                    return refusal
                # #3291's clobber gate, on the same bytes and inside the same critical
                # section: after `_read_pre_bytes`, so "does this file already exist" is
                # answered about the file the write is about to replace and nobody can
                # overtake the comparison; before `write_text_durable`, so a refusal
                # changes no bytes and reaches neither `_ledger_record` nor `_audit_write`.
                # The `mkdir` above is a no-op on this path: an overwrite means the
                # directory already holds the file.
                refusal = _note_clobber_refusal(path, target, pre_bytes,
                                                get_bound_session())
                if refusal is not None:
                    return refusal
                # #5034: a background session may not ADD instruction-shaped text
                # to a note recall reads back. On the same pre-image, in the same
                # critical section, so the baseline is the file being replaced and
                # text it already held (a doc about injections) never refuses.
                from agent_mcp import _vault_write_scan
                injected = _vault_write_scan.refusal(
                    rel=path, new_text=content,
                    old_text=(pre_bytes.decode("utf-8", "replace") if pre_bytes else ""),
                    session_id=get_bound_session(), tool="vault_write")
                if injected is not None:
                    return _err(injected, ErrorCode.INJECTION, path=path)
                write_text_durable(target, content)
        except TimeoutError as exc:
            return _err(str(exc), ErrorCode.LOCK_TIMEOUT, path=path)
        byte_count = len(content.encode("utf-8"))
        post_sha = _sha256_bytes(content.encode("utf-8"))
        pre_sha = _sha256_bytes(pre_bytes) if pre_bytes is not None else ""
        _ledger_record(scope, target=target, path=path, pre_bytes=pre_bytes,
                       post_sha=post_sha)
        audit_session, audit_turn = _audit_keys(scope)
        _audit_write(path, byte_count, session=audit_session, turn=audit_turn,
                     pre_sha256=pre_sha, post_sha256=post_sha)
        # The session has now seen this file, by authoring it. `Write`'s handler records
        # its own post-write stat for the identical reason (`_record_seen` on
        # `mut.post_stat`), and without the same recording a digest worker would be
        # refused the note it had created minutes earlier in its own run — a new failure
        # mode invented to fix an old one.
        _record_note_seen(target)
        # A prompt-surface write is a trigger, not a curiosity. The next worker turn
        # builds its position-0 prefix from the bytes replaced two lines above, so
        # the warm #3771 pays for has to be fired *after this line* — a warm timed
        # to a clock warms a prefix the consolidation pass then deletes, which is
        # the item's named sequencing risk and the reason this hook sits on the
        # write's success path rather than on an hour.
        _notify_prompt_surface_write(path)
        result = {"success": True, "path": path, "bytes": byte_count,
                  # #4453: what this write dropped, so a short emission is visible
                  # in its own answer rather than only in a later `git diff`.
                  "removed_lines": _removed_line_count(pre_bytes, content)}
        if mode == "append":
            result["mode"] = "append"
            result["appended_bytes"] = len(fragment.encode("utf-8"))
            if call_key:
                if len(_APPENDS_BY_CALL) >= _APPENDS_BY_CALL_CAP:
                    _APPENDS_BY_CALL.pop(next(iter(_APPENDS_BY_CALL)))
                _APPENDS_BY_CALL[call_key] = (path, frag_sha, dict(result))
        if headroom:
            # #4121: the notice rides in the SUCCESS result, under the same key the
            # memory tools use, because it refused nothing — the write above landed and
            # the only thing to say is about the next one. `vault_write` answers a dict
            # where Write/Edit answer a sentence, so this lane has no tail to append to.
            result["headroom_warning"] = headroom
        if replaced:
            # Say so: a writer that asked for one spelling and got another needs
            # to see it, or it keeps asking for the retired one.
            from scripts.vault import okf_taxonomy
            result["type_normalized"] = {
                "from": replaced,
                "to": okf_taxonomy.normalize_type(replaced),
            }
        if domain_replaced:
            from scripts.vault import okf_taxonomy
            result["domain_normalized"] = {
                "from": domain_replaced,
                "to": okf_taxonomy.normalize_domain(domain_replaced),
            }
        return result
    except Exception as exc:
        return _err(str(exc), ErrorCode.INTERNAL)


#: The vault-relative paths whose rewrite changes the position-0 prefix of every
#: worker prompt. `build_system_prompt(platform="worker")` composes SOUL.md +
#: MEMORY.md + the skills index (USER.md is excluded on the worker platform), so a
#: rewrite of any of these three invalidates the warm blocks the pool's next job
#: would otherwise have hit — and the trigger that fires here is the only signal
#: that has the ordering right. Kept as a literal rather than derived from
#: `app.prompt_surface`'s ratios table, whose keys are the same three names but
#: which is a growth-guard module with no interest in prompt composition; the
#: equality of the two lists is `tests/test_worker_prewarm.py`'s to hold.
PROMPT_SURFACE_PATHS = ("lloyd/SOUL.md", "lloyd/MEMORY.md", "lloyd/USER.md")


def _notify_prompt_surface_write(path: str) -> None:
    """Tell the backend a loaded prompt surface just changed, so it can re-warm (#3771).

    Fire-and-forget and silent by design. This sits on the success path of every
    `vault_write`, including the nightly consolidation pass that writes MEMORY.md
    hundreds of times a night, and the backend is the one that decides whether a
    warm is allowed — the four admission rules and the already-warmed sha register
    are in `app/worker_prewarm._refusal`, and a duplicate or ill-timed notice costs
    a refusal row and nothing else. A writer must never block on, or fail because
    of, a hint to another process: the backend being down is normal at the instant
    a nightly job runs, and the consequence is that the poll warms the head instead.
    """
    if path not in PROMPT_SURFACE_PATHS:
        return
    try:
        req = urllib.request.Request(
            service_url("backend", "http://127.0.0.1:8080").rstrip("/")
            + "/api/worker/prewarm",
            data=json.dumps({"trigger": "prompt-surface-write"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3.0):
            pass
    except Exception:  # noqa: BLE001 — a hint, never a write's outcome
        logger.debug("worker prewarm notify failed for %s", path, exc_info=True)


def _vault_overview(params: dict) -> dict:
    try:
        if not VAULT.exists():
            return _err(f"Vault not found: {VAULT}", ErrorCode.NOT_FOUND)
        totals: dict = {}
        grand_total = 0
        for segment in VAULT_DIR_SEGMENTS:
            seg_dir = VAULT / segment
            if not seg_dir.is_dir():
                totals[segment] = 0
                continue
            count = sum(1 for f in seg_dir.rglob("*.md") if f.name not in VAULT_EXCLUDE_FILES and not any(p in VAULT_EXCLUDE_DIRS for p in f.parts))
            totals[segment] = count
            grand_total += count
        return {"total_files": grand_total, "segments": totals}
    except Exception as exc:
        return _err(str(exc), ErrorCode.INTERNAL)


def _vault_search(params: dict) -> dict:
    query = params.get("query", "").strip()
    if not query:
        return _err("query is required", ErrorCode.MISSING_PARAM, results=[])
    unknown = _unknown_scope_segments(params.get("scope", "") or "")
    if unknown:
        # A scope outside the indexed collections used to search everything and
        # then filter the reply down to nothing — an empty list that read as
        # "no notes on this", when the truth was "that folder is not indexed".
        return _err(
            f"scope {', '.join(repr(u) for u in unknown)} is not a searchable "
            f"vault segment; valid segments: {', '.join(VAULT_SEGMENTS)}. "
            f"Past conversations are searched with session_recall, not vault_search.",
            ErrorCode.INVALID_PARAM, results=[])
    try:
        return _run_vault_search(query, int(params.get("max_results", 10)), float(params.get("min_score", 0.0)), params.get("scope", ""), params.get("consolidate", vault_search_consolidate_default()))
    except Exception as exc:
        return _err(str(exc), ErrorCode.INTERNAL, results=[])


def _djev_doc_text(doc: dict) -> str:
    """One pool row as the decision engine sees it: the title, then the
    snippet qmd already returned, without qmd's diff formatting. No disk read
    — the point of ranking a shortlist is that everything it needs is already
    in hand.

    The snippet goes through `strip_qmd_snippet` (#1467). qmd returns it as a
    diff hunk — an `@@ -1,4 @@ (0 before, 153 after)` header and an `NN:`
    prefix on every line — and the row is cut at `RECALL_DJEV_CHARS` (160)
    AFTER this, so unstripped the header and prefixes took most of the row:
    on a live 25-row pool djev saw ~40 characters of document text in 156.
    Stripped, on one pinned corpus (86 queries, paired): NDCG@10 +0.036
    [+0.001, +0.075], MRR +0.044, 16 queries better against 7 worse, doc_hit
    unchanged (a pure reorder), ~100 ms faster. Wider rows (240, 320) gave the
    gain back, so the width stays 160.
    """
    title = str(doc.get("title") or doc.get("path") or "")
    snippet, _line = strip_qmd_snippet(str(doc.get("snippet") or ""))
    return f"{title}\n{snippet}" if snippet else title


def shadow_seams_dark_by_dispatch() -> dict[str, str]:
    """Shadow seams this module's dispatch cannot reach, and what lifts it.

    A row count can report that a seam is quiet; it cannot report that a seam is
    unreachable, because a dead hook and a day with nothing to record are the
    same stream of nothing. #1372 is exactly that pair: `rerank` stopped
    recording on 2026-09-21 because #1336 put djev's ranking in the arm above the
    hook, and the only surfaces that read the recorder reported three live seams.
    So the module that owns the dispatch answers the reachability question, and
    `djev_status` relays it.

    Reads `recall_reranker()` rather than the constant, so pulling the kill
    switch lifts the verdict as immediately as it lifts the hook.
    """
    if recall_reranker() == "djev":
        return {"rerank": (
            "unreachable: `ranker == \"djev\"` is the first arm of the "
            "`_vault_recall` dispatch and returns before the shadow hook's `elif`. "
            "Pull the kill switch (RECALL_RERANKER=\"qmd\") with the engine "
            "answering and the seam records again.")}
    return {}


def _recall_knob_report(asked: set[str], ranker: str, arm_on: bool) -> dict[str, str]:
    """Which knobs the CALLER set this call did not act on, and why (#1372).

    Empty for the defaults: production sets no knob per call, so the ordinary
    recall gets no explanation it did not ask for. Non-empty whenever a key
    arrived in `params` and the dispatch could not use it — which, since #1336,
    is every value of either arm knob while djev is the ranker.
    """
    if not asked:
        return {}
    if ranker == "djev":
        return {k: RECALL_ARM_UNUSED_NOTE for k in sorted(asked)}
    if "djev_rerank_top" in asked and not arm_on:
        # The switch itself took effect — leaving it off is what sent the recall
        # down the cross-encoder and the shadow hook — but the width beside it
        # is read only inside the arm, so it was never looked at.
        return {"djev_rerank_top": "no effect: the djev rerank arm was off, "
                                   "so the width was never read"}
    return {}


def _djev_rerank_pool(documents: list[dict], query: str, top: int) -> list[dict]:
    """Reorder the HEAD of the pool through djev; the tail keeps its order.

    The arm, as distinct from the ranker. Reached only when qmd is the recall's
    ranker: the dispatch calls it under `elif djev_rerank:`, and djev-ranking is
    the arm above it that returns first (#1336). djev does not reorder a pool it
    already ordered, so a caller that sets the knob while djev ranks is told so
    in its own result — `RECALL_UNUSED_KNOBS_KEY`.

    Only the head, because djev is a final-stage reranker over a shortlist and
    nothing else: above 32 questions the server splits the canvas into
    separate shared contexts whose scores are not comparable, and `label_mass`
    is already falling at 32. Fanning a 240-row pool across chunks and sorting
    the union produces an artefact that looks exactly like a ranking.

    Fail-open at every exit. `None` from the client means the engine did not
    answer, and `CANVAS_SPLIT` means it answered across a canvas split it refuses
    to sort (#2112); both are falsy, and the pool keeps the order qmd gave it
    either way. This arm reports nothing, so the two stay indistinguishable here
    — the ranker arm is the one that books a cause, and the only one that can
    reach a split at today's canvas.
    """
    try:
        from app import djev
        n = min(int(top or 0), len(documents), djev.RANK_MAX_N)
        if n < 2:
            return documents
        head, tail = documents[:n], documents[n:]
        rows = djev.rank(query, [_djev_doc_text(d) for d in head],
                         seam="recall_arm")
        if not rows:
            return documents
        return [head[r["index"]] for r in rows] + tail
    except Exception as e:  # noqa: BLE001 — an advisory reranker never fails a recall
        logger.debug("djev rerank arm: %s", e)
        return documents


def _djev_rank_recall(documents: list[dict], query: str) -> tuple[list[dict] | None, str]:
    """djev orders the recall's whole pool (#1336); returns `(ordered, reason)`.

    `ordered` is the pool in djev's order, or `None` when it did not get one — and
    then `reason` is the string the caller books into `qmd_health.note_ranker`,
    which is what the degraded line and the toast print. The three ways to get
    here used to collapse into one bare `None` and one reason the caller wrote by
    hand, so a canvas split — the engine ANSWERING with an unusable answer — was
    announced as an engine that was down (#2112). An engine that simply did not
    answer still reads "djev did not answer".

    The pool is at most `recall_djev_pool()` rows, which one canvas holds, so
    nothing is cut. Each document's fusion score is kept as `_fusion_score` and
    `score` becomes djev's, so a consumer that re-sorts by score keeps djev's
    order rather than undoing it.
    """
    try:
        from app import djev, qmd_health
        pool = recall_djev_pool()
        head, tail = documents[:pool], documents[pool:]
        if len(head) < 2:
            return documents, ""
        rows = djev.rank(query, [_djev_doc_text(d) for d in head],
                         seam="recall_rank", timeout=RECALL_DJEV_TIMEOUT_S,
                         chars=RECALL_DJEV_CHARS, samples=RECALL_DJEV_SAMPLES,
                         max_n=pool)
        if rows is djev.CANVAS_SPLIT:
            # Distinct from `None` since #2112, and the whole point of asking:
            # the engine is up and answered; the canvas it answered on was too
            # narrow for the pool. Say that, or the next reader restarts a
            # service that is fine.
            return None, qmd_health.RANK_FALLBACK_CANVAS_SPLIT
        if not rows:
            return None, qmd_health.RANK_FALLBACK_NO_ANSWER
        ordered = []
        for r in rows:
            d = head[r["index"]]
            d["_fusion_score"] = d.get("score", 0)
            d["score"] = round(float(r["score"]), 6)
            ordered.append(d)
        return ordered + tail, ""
    except Exception as e:  # noqa: BLE001 — a ranker failure is a fallback, not a failed recall
        logger.warning("djev recall ranking failed: %s", e)
        # Names itself, because this is the third cause and the one that used to
        # be indistinguishable from the other two: the `ValueError` of a
        # too-narrow canvas reaches here too, from `djev.rank`'s own guard.
        return None, f"{type(e).__name__}: {e}"


def _djev_shadow_rerank(documents: list[dict], query: str) -> None:
    """Record what djev would have ordered, beside what production returns.

    Off-thread and drop-tolerant: one `put_nowait` on a bounded queue that drops
    rather than waits. NOT reached while djev is the recall's ranker — the
    dispatch calls this only under `elif reranker is None:` and the arm above it
    returns first for every `ranker == "djev"` call, so while
    `RECALL_RERANKER = "djev"` (production since #1336) this seam is
    structurally dark, and `tests/test_djev_rerank_arm.py` pins that by running
    the recall and counting recorder calls rather than by looking for this call
    in the source. The name "rerank seam" is historical: production stopped
    reranking here on 2026-09-21, so the seam now answers a rollback question —
    what djev's order would have been on the pool qmd's cross-encoder is
    ordering — and fires only with the kill switch pulled to "qmd" and the
    engine still answering.

    The state and question set are built by a lambda the shadow WORKER runs —
    the recall path holds the texts already and must not spend even a string
    concatenation on an observation nobody is waiting for.
    """
    try:
        from app import djev, djev_shadow
        if not djev_shadow.enabled("rerank"):
            return
        head = documents[:djev.RANK_DEFAULT_N]
        if len(head) < 2:
            return
        texts = [_djev_doc_text(d) for d in head]
        djev_shadow.shadow(
            seam="rerank",
            state=lambda: djev.rank_state(query, texts),
            questions=lambda: djev.rank_questions(texts),
            # Production's ordering of the same slice — the thing djev's is
            # being recorded beside.
            actual=[d.get("path") for d in head],
            meta={"query": query[:300], "pool_size": len(documents),
                  "scores": [round(float(d.get("score", 0) or 0), 4) for d in head]},
        )
    except Exception as e:  # noqa: BLE001 — a recorder never reaches its caller
        logger.debug("djev rerank shadow: %s", e)


#: #1485: the qmd `sessions` collection is not only chats. On 2026-09-25 it held
#: 670 exports of which 179 were three-part chat ids; 475 were four-part
#: background runs (347 `youtubed`, 54 `backlogs`, autocode, autotriage, deep
#: research — exported there before `sessions-background/` existed) and 16 were
#: e2e fixtures. A recall about "what did we discuss" must not answer from the
#: machine talking to itself (`sessions_io.is_user_session`'s rule), and on the
#: doc gold set those transcripts were what displaced gold documents. Only a
#: chat-shaped id (`YYYYMMDD_HHMMSS_<tag>`) survives. Eval override.
RECALL_EPISODIC_CHAT_ONLY = True
_CHAT_TRANSCRIPT_RE = re.compile(r"^\d{8}_\d{6}_[^_]+$")


def is_chat_transcript(path: str) -> bool:
    """A `sessions/` export whose id is a chat's (three parts, date_time_tag)."""
    return bool(_CHAT_TRANSCRIPT_RE.match(Path(str(path or "")).stem))


def _drop_recall_self_hits(query: str, documents: list[dict]) -> list[dict]:
    """The recall's documents without a transcript echoing `query` (#1511/#1485),
    and without a transcript that is not a chat (`RECALL_EPISODIC_CHAT_ONLY`).

    Only a `sessions/` path is ever judged, so with the episodic floors off (no
    transcript can reach the pool) this returns `documents` unchanged.
    """
    if not any(str(d.get("path") or "").startswith("sessions/") for d in documents):
        return documents
    from agent_mcp import _task_registry
    from agent_mcp.transcript_self_hit import self_hit_reason
    sid = str(_task_registry.current_session_id.get("") or "") or None

    def keep(d: dict) -> bool:
        path = str(d.get("path") or "")
        if not path.startswith("sessions/"):
            return True
        if RECALL_EPISODIC_CHAT_ONLY and not is_chat_transcript(path):
            return False
        return not self_hit_reason(query, {"file": path, "snippet": d.get("snippet")}, sid)
    return [d for d in documents if keep(d)]


RECALL_DOCUMENTS_ERROR_KEY = "documents_error"

#: Present on a `vault_recall` result only when the entity-vector index the semantic
#: seeds read is past `app.entity_linker.MAX_INDEX_AGE_DAYS` (2026-11-10). It was 46
#: days old against a 10-day bound with nothing but a log line saying so; the model
#: and the eval read results, not server.err. Absent when fresh or never loaded.
RECALL_SEED_INDEX_STALE_KEY = "seed_index_stale"


def _seed_index_stale() -> Optional[dict]:
    """`{age_days, max_age_days, refresh}` when the loaded entity-vector index is
    stale, else None. Reads the loader's cached status only; never loads or blocks."""
    try:
        from app import entity_linker

        st = entity_linker.index_status()
    except Exception:  # noqa: BLE001 — a report, never a reason to fail a recall
        return None
    if not isinstance(st, dict) or not st.get("stale"):
        return None
    return {"age_days": st.get("age_days"), "max_age_days": st.get("max_age_days"),
            "refresh": "scripts/memory/build_entity_vectors.py (job entity-vectors-rebuild)"}


def _recall_outage_result(query: str, exc: Exception, facts: list, graph_facts: list,
                          fact_reads: dict) -> dict:
    """A recall whose document leg could not reach qmd.

    The fact leg reads markdown and never needed qmd, so what it found is
    returned with the outage named in `documents_error`. With no facts there is
    nothing to hand over and the reply is the error it always was — an outage
    must never read as "no documents matched".
    """
    msg = str(exc)
    if not facts and not graph_facts:
        return _err(msg, ErrorCode.INTERNAL, documents=[], facts=[],
                    **{RECALL_DOCUMENTS_ERROR_KEY: msg})
    out = {"documents": [], "facts": facts, "query": query,
           RECALL_DOCUMENTS_ERROR_KEY: msg,
           "n_fact_reads_failed": int(fact_reads["n_failed"]),
           "fact_read_first_error": fact_reads["first_error"]}
    if graph_facts:
        out["graph_expanded_facts"] = graph_facts
    return out


_SESSION_EXPORT_RE = re.compile(r"^sessions/\d{4}-\d{2}-\d{2}/([^/]+)\.md$")


def _session_path_hint(path: str) -> str:
    """For a recall's `sessions/<date>/<id>.md` path: how to actually open it.

    Those exports live under the data root, not the vault `vault_read` reads, so
    the path a recall handed back was a dead end (a recorded "File not found:
    sessions/…" on 2026-11-09). `session_read` opens the transcript by id.
    """
    m = _SESSION_EXPORT_RE.match(str(path or "").strip().lstrip("/"))
    if not m:
        return ""
    return f"past conversations are not vault files; use session_read with session_id={m.group(1)!r}"


def _model_facing_recall(result: dict) -> dict:
    """The recall as the model receives it over MCP.

    Two things the in-process callers (the eval, the topics merge, tests) still
    see and the model does not: qmd's diff formatting in each snippet (the same
    strip `vault_search` and prefetch apply; the start line survives as `line`),
    and the `_`-prefixed bookkeeping keys (`_fusion_score`, `_pre_demote_score`,
    graph-lookup provenance) that were costing context and meant nothing to it.
    """
    docs = result.get("documents")
    if not isinstance(docs, list):
        return result
    clean = []
    for d in docs:
        if not isinstance(d, dict):
            continue
        row = {k: v for k, v in d.items() if not str(k).startswith("_")}
        snippet, line = strip_qmd_snippet(row.get("snippet", "") or "")
        row["snippet"] = snippet
        if line is not None:
            row["line"] = line
        m = _SESSION_EXPORT_RE.match(str(row.get("path", "")))
        if m:
            # A past conversation: its path is not a vault file. Hand over the
            # id the reader that CAN open it takes.
            row["session_id"] = m.group(1)
            row["open_with"] = "session_read"
        clean.append(row)
    return {**result, "documents": clean}


def _vault_recall_base(params: dict, *, seed_top_k: int | None = None,
                       reranker: str | None = None, facts_only: bool = False) -> dict:
    """Combined recall over documents, entity facts and graph neighbours.

    `facts_only` (keyword-only, never read from `params`) skips the document,
    code-grep and graph-lookup legs and the ranker: the topics merge
    (`_vault_recall`, #1456) needs only the fact leg of each topic phrase, and a
    fact read is local while a document recall is a qmd request plus a djev read.

    `params` is what the `vault_recall` tool receives — `call_tool` hands this
    handler the client's argument dict raw — so every retrieval knob read out of it is agent-settable.
    `seed_top_k` is keyword-only precisely so it is NOT one of them: it is absent
    from the tool schema, a stray `{"seed_top_k": 3}` arriving over the wire
    changes nothing, and the only caller that sets it is `eval/run_eval.py`, in
    process, which is the one component whose job is measuring a seeding width
    (#843 review). `None` means "production's width", resolved against
    `RECALL_SEED_TOP_K` HERE rather than as a signature default, so a def-time
    binding cannot freeze a number the constant later moved off.
    """
    query = params.get("query", "").strip()
    if not query:
        return _err("query is required", ErrorCode.MISSING_PARAM, documents=[], facts=[])
    limit = int(params.get("limit", 20))
    include_facts = params.get("include_facts", True)
    expand_graph = bool(params.get("expand_graph", RECALL_EXPAND_GRAPH))
    # The graph rerank's default is RECALL_GRAPH_RERANK — see that constant
    # and the 2026-09-04 measurement block above it, not a restatement here.
    # rerank_alpha (RECALL_RERANK_ALPHA) is only consulted when a caller
    # turns the rerank on; _graph_rerank scores voters by regex rather than
    # a full entity scan, which keeps that path cheap when it is.
    graph_rerank = bool(params.get("graph_rerank", RECALL_GRAPH_RERANK))
    rerank_alpha = float(params.get("rerank_alpha", RECALL_RERANK_ALPHA))
    demote_daily_logs = bool(params.get("demote_daily_logs", RECALL_DEMOTE_DAILY_LOGS))
    demote_factor = float(params.get("demote_factor", DAILY_LOG_DEMOTE_FACTOR))
    # Graph expansion breadth/depth. Both were hardcoded (top_k=5, hops=1)
    # until 2026-08-06 (#380): with only 5 neighbour slots, low-weight edge
    # types can never surface — a `mentions` edge scores 0.3 × 0.8 = 0.24
    # against typed edges at 0.4–0.6, so density changes were invisible to
    # retrieval and to the eval. hops=1 also meant the "multi-hop" eval
    # category was in fact being served by single-hop expansion.
    # Defaults preserve the historic behaviour exactly.
    graph_top_k = int(params.get("graph_top_k", RECALL_GRAPH_TOP_K))
    graph_hops = int(params.get("graph_hops", RECALL_GRAPH_HOPS))
    # Resolved at call time from the constants, like every knob above, so a
    # test that moves `RECALL_DJEV_RERANK` moves what this call does.
    #
    # `asked` is the set the CALLER sent, not the set that took effect — the
    # defaults are production's own and are not the caller's to be told about
    # (#1372). Both keys are read here, so both are reported when they are
    # inert; `djev_rerank_top` is read only inside the arm, which is why
    # `djev_rerank: false` under qmd still reports the width as unused.
    _asked = set(params) & {"djev_rerank", "djev_rerank_top"}
    djev_rerank = bool(params.get("djev_rerank", RECALL_DJEV_RERANK))
    djev_rerank_top = int(params.get("djev_rerank_top", RECALL_DJEV_RERANK_TOP))
    # Who orders the document pool (#1336). Keyword-only and never read from
    # `params`: a stray key must not choose the retriever. Only this function's
    # own fallback passes it.
    ranker = reranker or recall_reranker()
    doc_shape = recall_doc_leg_shape(ranker)

    def _do_search(doc_shape=doc_shape):
        # Daemon is the only search path. A CLI subprocess fallback was removed
        # 2026-04-20: on daemon failure it hits the same broken state, then eats
        # 30s before returning empty. The orphaned function that comment
        # outlived — still defined, still zero call sites, still making this
        # read as a two-tier system — was deleted by #407 rather than rewired,
        # because the 2026-04-20 reasoning still holds.
        #
        # No empty-list default here: an outage propagates to `_vault_recall`
        # and comes back as an error, which is the whole point. A genuine
        # zero-hit answer is an empty list and still merges with the grep and
        # graph legs as usual.
        #
        # Ask for the pool, not for `limit` (#504). The pool is not decoration: for
        # the eval query "which autonomy tasks maintain the knowledge graph?", the
        # live daemon returned 1 of its 5 expected files from a 60-row pool, 3 from
        # 120, and all 5 from 240 — a document that never enters the reply is missing
        # at every rank, so no re-ranking downstream could have found it.
        # `_qmd_daemon_search` slices its folded reply at the same `pool`, so nothing
        # here re-cuts it; the list gets smaller further down only at the `[:limit]`
        # that hands the answer over.
        return _qmd_daemon_search(query, doc_shape["limit"], VAULT_SEGMENTS,
                                  skip_rerank=not doc_shape["rerank"],
                                  exact_pool=doc_shape["limit"],
                                  candidate_limit=doc_shape["candidateLimit"],
                                  floor=doc_shape["floor"],
                                  lex_mode=doc_shape.get("lexMode"),
                                  extra_collections=doc_shape.get("extra"))

    # #1486: with semantic seeding on, the seed list costs a query embedding
    # (~0.2 s on CPU) before the thread pool below could start. The document
    # leg does not read the seeds, so it is started first and runs beside the
    # embedding; with the switch off nothing changes and it is submitted with
    # the other legs as before.
    _early_search = None
    _early_pool = None
    if semantic_seed_k() and not facts_only:
        _early_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        _early_search = _early_pool.submit(_do_search)

    # Seed width. The number and why it is 10 rather than 5 are at
    # RECALL_SEED_TOP_K; the reason it had to stop being a literal here is that
    # eval/run_eval.py restated it as `[:5]` and scored entity metrics on the
    # smaller set (#843). Unlike the eight knobs above, this one is NOT read out
    # of `params`, so no client key can move it — see the docstring. Resolution
    # happens here rather than in the signature so the constant is consulted at
    # call time, which is what lets a test move the constant and watch the width
    # move with it.
    #
    # `recall_seeds` is `extract_entities_from_query(query)[:width]` exactly while
    # `retrieval.entity_seeding.semantic` is off; on, it appends up to `k`
    # semantic seeds after that lexical head (#1486) — one definition shared with
    # `eval/run_eval.py`, so the eval records the seeds retrieval used.
    _width = RECALL_SEED_TOP_K if seed_top_k is None else int(seed_top_k)
    if semantic_seed_k():
        seed_entities = recall_seeds(query, _width)
    else:
        seed_entities = [e for e, _ in extract_entities_from_query(query)[:_width]]

    # If graph_rerank is requested, we need neighbors regardless of expand_graph,
    # because rerank uses them as voters. Force graph expansion in that case.
    need_neighbors = expand_graph or graph_rerank
    weighted_neighbors: list[tuple[str, float]] = []
    if need_neighbors and seed_entities:
        weighted_neighbors = graph_weighted_neighbors(
            seed_entities, top_k=graph_top_k, hops=graph_hops
        )

    def _do_code_grep():
        if not params.get("grep_code", True):
            return []
        return _grep_lloyd_code(query, limit=8)

    def _do_graph_lookup():
        """Phase 2 (reframed): for each top seed + graph neighbor, look
        up its canonical file via a focused QMD search of the entity name.
        Surfaces autonomy/N-*.md, skills/<slug>/SKILL.md, backlog files
        that lexically match the entity but don't share the original
        query's tokens.

        Eval verdict (2026-05-12): on average HURTS single-entity queries
        by injecting alternatives that displace the perfect QMD top-1
        match. HELPS the 'hard' cross-domain category. Net regression
        when on by default (-12% MRR overall). Default-off, opt-in via
        `graph_lookup: True`."""
        if not params.get("graph_lookup", False):
            return []
        # Use top 4 seeds + top 4 neighbors. Cap entity name length to skip
        # noisy compound names like "autonomy tasks API" that just retrieve
        # the original query's results again.
        entity_pool = []
        for e in (seed_entities or [])[:4]:
            if e and 3 <= len(e) <= 60 and e not in entity_pool:
                entity_pool.append(e)
        if need_neighbors:
            for e, _w in (weighted_neighbors or [])[:4]:
                if e and 3 <= len(e) <= 60 and e not in entity_pool:
                    entity_pool.append(e)
        if not entity_pool:
            return []

        def _lookup_one(ent):
            # The one caller still allowed to degrade instead of fail, and the
            # reason is narrow: `graph_lookup` is opt-in enrichment (default off,
            # -12% MRR when on per the 2026-05-12 eval), so a transient failure
            # on one entity must not throw away a recall whose main search
            # already succeeded. What changed with #407 is the shape of the
            # swallow: `except Exception` also ate real bugs, and defaulting the
            # None made a daemon failure identical to "this entity has no file".
            # Now only `QmdUnavailable` degrades, and it is logged — and on a
            # real outage `_do_search` raises for the same daemon a few
            # milliseconds later, so the caller still gets an error, not a
            # quietly-shortened answer.
            try:
                hits = _qmd_daemon_search(ent, 2, VAULT_SEGMENTS)
            except QmdUnavailable as e:
                _qmd_log(f"graph_lookup: skipping entity {ent!r}: {e}")
                hits = []
            return [(ent, h) for h in hits[:2]]

        # Parallel per-entity lookup. Cap workers to avoid swamping QMD.
        canonical: dict[str, dict] = {}
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=min(len(entity_pool), 6)
        ) as pool:
            for pairs in pool.map(_lookup_one, entity_pool):
                for ent, h in pairs:
                    f = h.get("file", "")
                    if not f or f in canonical:
                        continue
                    rel_path = f.removeprefix("qmd://").removeprefix("obsidian/")
                    is_canonical = any(rel_path.startswith(p) for p in _CANONICAL_PREFIXES)
                    qmd_score = float(h.get("score", 0) or 0)
                    if is_canonical:
                        # Promote canonical files into top-N but don't
                        # overtake QMD rank-1 (1.0). Cap at 0.85 so a
                        # legitimate query→canonical lexical match (1.0)
                        # still wins, but graph-derived canonicals beat
                        # demoted memory logs (0.4) and QMD rank-2 (0.5).
                        boosted = min(0.85, qmd_score + 0.35)
                    else:
                        # Weak promote: don't outrank ANY strong QMD hit.
                        boosted = min(0.5, qmd_score * 0.6)
                    canonical[f] = {
                        **h,
                        "score": round(boosted, 4),
                        "_via_graph_entity": ent,
                        "_qmd_score_at_lookup": qmd_score,
                        "_canonical_boost": is_canonical,
                    }
        return list(canonical.values())

    def _do_facts():
        # Returns (facts, graph_facts, fact_reads). `fact_reads` is the
        # accounting #1250 added: how many of the per-entity fact reads this
        # call attempted produced no facts because the READ failed, plus the
        # first failure's repr. Before this the loop's only exit on a bad read
        # was `continue`, so a leg that read nothing at all — every read
        # raising, or the read path answering every entity with an error —
        # returned `[]` and was indistinguishable from a leg that read
        # everything and matched nothing. The eval then scored that 0.0, the
        # paired promotion check compared 0.0 against a healthy arm's 0.375,
        # and an unrelated commit became a rollback reason. "Read nothing" is a
        # different answer from "matched nothing", and to be one it has to be
        # carried out of here.
        fact_reads: dict = {"n_failed": 0, "first_error": None}
        if not include_facts:
            return [], [], fact_reads
        # Query-aware fact ranking (Fix A, #322).
        qtoks = fact_query_tokens(query)

        def _note_failed_read(repr_text: str) -> None:
            fact_reads["n_failed"] += 1
            if fact_reads["first_error"] is None:
                fact_reads["first_error"] = repr_text

        def _collect(entity_names: list[str], godnode_threshold: int) -> list[dict]:
            """Pull facts from entities, applying god-node guardrail (Fix C).
            Tags each fact with its source `entity` so downstream consumers
            (re-ranking, eval, UI) can attribute facts back to a node.

            A read that failed is counted, never discarded. Two shapes count
            (#1250): a raised exception, repr'd `<Type>: <message>`, and a
            `get_facts_sync` reply that carries an `error` key with no facts
            (`{"error": "Entity not found: X", "facts": []}`,
            `agent_mcp/retrieval.py:169-171`), repr'd `error: <message>`. The
            second is the one the old `if not ef: continue` swallowed as
            though entity resolution had simply found nothing to return.
            """
            out: list[dict] = []
            for ent in entity_names:
                try:
                    entity_data = get_facts_sync(ent)
                except Exception as exc:
                    _note_failed_read(f"{type(exc).__name__}: {exc}")
                    continue
                if not isinstance(entity_data, dict):
                    _note_failed_read(f"{type(entity_data).__name__}: fact read "
                                      f"returned {type(entity_data).__name__}, not a mapping")
                    continue
                ef = entity_data.get("facts") or []
                if not ef:
                    if entity_data.get("error"):
                        _note_failed_read(f"error: {entity_data['error']}")
                    continue
                if len(ef) > godnode_threshold and qtoks:
                    kept = [f for f in ef if fact_matches_tokens(f, qtoks)]
                    if not kept:
                        continue
                    ef = kept
                resolved_entity = entity_data.get("entity") or ent
                out.extend({**f, "entity": resolved_entity} for f in ef)
            return out

        def _rank(candidates: list[dict], cap: int) -> list[dict]:
            if not candidates:
                return []
            scored = [
                (fact_score(f, qtoks), float(f.get("confidence", 0.5)), idx, f)
                for idx, f in enumerate(candidates)
            ]
            scored.sort(key=lambda t: (-t[0], -t[1], t[2]))
            return [f for _s, _c, _i, f in scored[:cap]]

        seed_pool = _collect(seed_entities, FACT_GODNODE_THRESHOLD)
        facts = _rank(seed_pool, FACT_RANK_CAP_SEED)

        graph_facts: list[dict] = []
        if expand_graph and weighted_neighbors:
            neighbor_names = [e for e, _w in weighted_neighbors[:graph_top_k]]
            graph_pool = _collect(neighbor_names, FACT_GODNODE_THRESHOLD)
            graph_facts = _rank(graph_pool, FACT_RANK_CAP_GRAPH)

        # The accounting leaves this function with the facts, or it is worth
        # nothing: the failures happened inside `_collect`, two loops up from the
        # caller that has to report them.
        return facts, graph_facts, fact_reads

    def _build_documents(raw_results: list[dict], doc_shape: dict) -> list[dict]:
        """Merge the alternate legs into qmd's reply and shape the pre-rank pool.

        One definition for the first pass and the cross-encoder fallback, so a
        djev miss re-asks qmd only — the grep, graph-lookup and fact legs it
        already paid for are reused, not run a second time.
        """
        raw_results = list(raw_results)
        # Merge alternate-retrieval sources: dedupe by file path; first
        # wins (QMD primary, then grep, then graph-lookup).
        existing_files = {r.get("file", "") for r in raw_results}
        for gr in grep_results:
            if gr.get("file") not in existing_files:
                raw_results.append(gr)
                existing_files.add(gr.get("file", ""))
        for gl in graph_lookup_results:
            if gl.get("file") not in existing_files:
                raw_results.append(gl)
                existing_files.add(gl.get("file", ""))
        documents = []
        # The pre-rank pool is `RECALL_DOC_POOL` wide, not `limit * 3` wide. Both
        # legs of this function now agree on that number: `_do_search` asks the
        # daemon for it, and this is where it would quietly be thrown away again —
        # `limit * 3` is 60 for the eval's 20, and the recorded ranks of the five
        # files `kg-maintenance-tasks` is scored against are 14, 17, 35, 39 and 175,
        # so a 3x slice loses one of them on the way to the ranker even after the
        # daemon handed it back. It stays a floor on `limit` so a caller asking for
        # more than the pool still gets the list it asked for.
        #
        # `pool_size` was conditional on "we re-sort, so over-fetch". That is now
        # unconditional: `demote_daily_logs` re-sorts the pool by *path shape* alone,
        # so its slice is not a quality order and narrowing it is a quality decision
        # made by a path regex.
        pool_size = max(doc_shape["limit"], limit)
        prerank_pool = raw_results[:pool_size]
        for r in prerank_pool:
            path = r.get("file", "").removeprefix("qmd://")
            if path.startswith("obsidian/"):
                path = path.removeprefix("obsidian/")
            documents.append({
                "path": path,
                "title": r.get("title", ""),
                "snippet": r.get("snippet", ""),
                "score": r.get("score", 0),
            })
        if demote_daily_logs:
            for d in documents:
                if _DAILY_LOG_RE.search(d.get("path") or ""):
                    d["_pre_demote_score"] = d.get("score", 0)
                    d["score"] = round(float(d.get("score", 0)) * demote_factor, 6)
            documents.sort(key=lambda x: float(x.get("score", 0) or 0), reverse=True)
        return documents

    _nothing = lambda: []  # noqa: E731 — a leg `facts_only` skips
    try:
        search_error: Exception | None = None
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            search_fut = (pool.submit(_nothing) if facts_only else
                          _early_search if _early_search is not None else pool.submit(_do_search))
            facts_fut = pool.submit(_do_facts)
            grep_fut = pool.submit(_nothing if facts_only else _do_code_grep)
            graph_lookup_fut = pool.submit(_nothing if facts_only else _do_graph_lookup)
            try:
                raw_results = search_fut.result()
            except QmdUnavailable as exc:
                # The document leg failed; the fact leg does not need qmd and
                # may well have answered. Its answer is kept and the outage is
                # named beside it, never folded into "no documents matched".
                raw_results, search_error = [], exc
            facts, graph_facts, fact_reads = facts_fut.result()
            grep_results = grep_fut.result()
            graph_lookup_results = graph_lookup_fut.result()
        if search_error is not None:
            return _recall_outage_result(query, search_error, facts, graph_facts,
                                         fact_reads)
        documents = _build_documents(raw_results, doc_shape)
        # ── djev: the eval arm, then the shadow seam ─────────────────────
        # `documents` holds qmd's reranked pool in the order production
        # returns it: the demote has sorted it and the slice has not run. Both
        # of the things below belong at exactly this point.
        #
        # The shadow hook's first draft sat inside `_graph_rerank`, which is
        # only reached under `if graph_rerank:` while `RECALL_GRAPH_RERANK` is
        # False — so it would have fired zero times in production and read as
        # a quiet seam rather than as a hook on dead code.
        #
        # They are exclusive because with the arm ON djev IS the decision, and
        # a shadow row comparing djev's ordering against djev's ordering is
        # not an observation. The eval mutes the recorder anyway
        # (`LLOYD_DJEV_SHADOW=0`); this keeps that true for anyone who flips
        # the constant by hand.
        #
        # With djev AS the ranker (#1336) neither runs: the pool arrives in
        # fusion order and djev orders it. A djev that does not answer sends the
        # whole recall down the cross-encoder path instead of serving fusion
        # order, which measured 0.05 MRR worse.
        #
        # That last paragraph is also why #1372 happened. "Neither runs" was
        # true of the code and false of every description of it — the schema
        # still advertised `djev_rerank`, the recorder's docstring still called
        # `rerank` a seam production passes through, and the file's own
        # reachability check was a source-text string that stayed green — so the
        # seam went dark with nothing saying so. Three things close that: a
        # caller who set either arm knob is told in the result
        # (`RECALL_UNUSED_KNOBS_KEY`), `shadow_seams_dark_by_dispatch()` says
        # which seam cannot fire and what would lift it, and
        # `tests/test_djev_rerank_arm.py` runs the recall and counts recorder
        # calls instead of reading for the call.
        if facts_only:
            pass  # no documents to order, and no ranker verdict to record
        elif ranker == "djev":
            # The cause travels with the verdict: `note_ranker` prints the reason
            # it is handed, and until #2112 this call site handed it the same
            # "djev did not answer" for a canvas split as for an engine that was
            # unreachable. The ranker now says which one it hit.
            ranked, rank_reason = _djev_rank_recall(documents, query)
            from app import qmd_health
            if ranked is None:
                qmd_health.note_ranker(False, rank_reason)
                # Only the document leg is re-asked, in the cross-encoder's
                # shape. The seeds, the fact reads and the grep leg do not
                # depend on who orders the pool, and the whole-recall rerun
                # this replaced paid for all of them twice.
                fallback_shape = recall_doc_leg_shape("qmd")
                try:
                    raw_results = _do_search(fallback_shape)
                except QmdUnavailable as exc:
                    return _recall_outage_result(query, exc, facts, graph_facts,
                                                 fact_reads)
                documents = _build_documents(raw_results, fallback_shape)
            else:
                qmd_health.note_ranker(True)
                documents = ranked
        elif djev_rerank:
            documents = _djev_rerank_pool(documents, query, djev_rerank_top)
        elif reranker is None:
            # Not inside the fallback: that path exists because djev just failed
            # to answer, and a shadow row would queue another read at it.
            _djev_shadow_rerank(documents, query)
        documents = _drop_recall_self_hits(query, documents)
        if graph_rerank:
            documents = _graph_rerank(documents, seed_entities, weighted_neighbors, alpha=rerank_alpha)[:limit]
        else:
            documents = documents[:limit]
        result = _document_links.attach_to_recall({"documents": documents, "facts": facts, "query": query})  # #4033
        # A knob the caller set that this call could not honour is named here,
        # not logged (#1372). Absent unless the caller actually sent one, so the
        # default recall — which is every recall production serves — pays
        # nothing for an explanation nobody asked for.
        _unused = _recall_knob_report(_asked, ranker, djev_rerank)
        if _unused:
            result[RECALL_UNUSED_KNOBS_KEY] = _unused
        # Fact-leg provenance (#1250). Always present, including when it is 0:
        # a consumer that has to distinguish "the fact leg read nothing" from
        # "the fact leg read everything and matched nothing" cannot do it from
        # an absent key, which would read the same as a version of this
        # function that never counted. `fact_read_first_error` is the first
        # failure's repr — `Type: message` for a raise, `error: <message>` for
        # a read path that answered with an error instead of facts — and is
        # None only when nothing failed. One repr, not a list: the point is to
        # name WHAT raised, and the count says how widespread it was.
        result["n_fact_reads_failed"] = int(fact_reads["n_failed"])
        result["fact_read_first_error"] = fact_reads["first_error"]
        _stale = _seed_index_stale()
        if _stale:
            result[RECALL_SEED_INDEX_STALE_KEY] = _stale
        if graph_facts:
            result["graph_expanded_facts"] = graph_facts
        if weighted_neighbors:
            result["graph_neighbors_used"] = [
                {"entity": e, "weight": round(w, 3)} for e, w in weighted_neighbors
            ]
        # NOTE: datetime event_date values from YAML-parsed fact frontmatter
        # are non-JSON-native. _wrap() in the dispatcher uses default=str to
        # serialize them. (Pre-existing data issue in the facts tree,
        # surfaced by #322 returning more facts.)
        return result
    except Exception as exc:
        return _err(str(exc), ErrorCode.INTERNAL, documents=[], facts=[])
    finally:
        if _early_pool is not None:
            _early_pool.shutdown(wait=False)


# ── Topic phrases merged into the recall (#1456, default off) ────────────────
#
# #1164 measured a "topics" arm: the focus extractor prefetch already runs
# (`app.secondary_models._sync_secondary_focus_extraction`) drafts short topic
# phrases from the query, each phrase is recalled, and the lists are fused with
# the raw query's by reciprocal-rank fusion (k=60), cut to one recall's length so
# the union cannot win on length. fact_entity_recall +0.068 [+0.015, +0.129] on
# the 86-query dev set. It cannot fit prefetch's 300 ms, so it lives HERE, on the
# `vault_recall` tool path only; prefetch is untouched.
#
# Two shapes, because the gain is on the FACT leg and the fact leg is local:
#   "facts"  each phrase runs the fact leg only (no qmd request, no djev read);
#            facts, graph facts and neighbours are fused, documents are the raw
#            query's exactly. The draft runs beside the raw recall.
#   "full"   each phrase is a whole recall, documents fused too (the #1164 arm);
#            every phrase costs a qmd request and a djev read, and djev serves
#            one request at a time (MAX_SEQS=1), so the reads queue.
# The measurement and the verdict are in
# `eval/measurements/recall-topics-merge-2026-09-25.md`.
#
# `vault_recall.topics_merge` in config.yaml, read at call time: "off" (the
# default), "facts" or "full". Never read from `params`: a stray key must not
# put an LLM call in front of a recall.
RECALL_TOPICS_MERGE_DEFAULT = "off"
RECALL_TOPICS_MODES = ("off", "facts", "full")
RECALL_TOPICS_MAX = 3         # #1164's cap; the extractor returns up to 5
RECALL_TOPICS_RRF_K = 60


def recall_topics_merge_mode() -> str:
    """The configured mode, or "off" for anything missing or unrecognised."""
    try:
        from app.config import CONFIG
        mode = str(((CONFIG.get("vault_recall") or {}).get("topics_merge"))
                   or RECALL_TOPICS_MERGE_DEFAULT).strip().lower()
    except Exception:  # noqa: BLE001 — no config means production's default
        mode = RECALL_TOPICS_MERGE_DEFAULT
    return mode if mode in RECALL_TOPICS_MODES else "off"


def _draft_recall_topics(query: str) -> list[str]:
    """Topic phrases for `query`, at most `RECALL_TOPICS_MAX`. `[]` on any failure:
    the merge is an addition to a recall, never a reason to fail one."""
    try:
        from app.secondary_models import _sync_secondary_focus_extraction
        out, seen = [], set()
        for t in _sync_secondary_focus_extraction(query) or []:
            t = str(t).strip()
            if t and t.lower() not in seen and t.lower() != query.strip().lower():
                seen.add(t.lower())
                out.append(t)
        return out[:RECALL_TOPICS_MAX]
    except Exception as e:  # noqa: BLE001
        logger.debug("recall topics draft failed: %s", e)
        return []


def _fuse_topic_lists(lists: list[list[dict]], key, *, k: int = RECALL_TOPICS_RRF_K,
              cap: int | None = None) -> list[dict]:
    """Reciprocal-rank fusion, first occurrence kept, cut to the longest input.

    The same fusion as `eval/self_question.rrf_fuse` (the instrument that
    measured it): ties break on first appearance with the raw list first, so
    with no extra lists the output IS the raw list.
    """
    scores: dict = {}
    first: dict = {}
    order: dict = {}
    for li, lst in enumerate(lists):
        for rank, item in enumerate(lst or [], start=1):
            kk = key(item)
            scores[kk] = scores.get(kk, 0.0) + 1.0 / (k + rank)
            if kk not in first:
                first[kk] = item
                order[kk] = (li, rank)
    ranked = sorted(scores, key=lambda kk: (-scores[kk], order[kk]))
    if cap is None:
        cap = max((len(lst or []) for lst in lists), default=0)
    return [first[kk] for kk in ranked[:cap]]


def _fact_fuse_key(f: dict) -> tuple:
    return (str(f.get("entity") or "").lower(), str(f.get("id") or f.get("fact") or ""))


def merge_topic_recalls(raw: dict, extra: list[dict], *, documents: bool) -> dict:
    """`raw` with each list fused against the topic recalls in `extra`.

    `documents=False` keeps the raw query's documents exactly (the "facts" mode:
    the topic recalls never ran a document leg). Every other key of `raw` is kept.
    """
    allr = [raw] + [e for e in extra if isinstance(e, dict) and "error" not in e]
    if len(allr) == 1:
        return raw

    def lists(field):
        return [r.get(field) or [] for r in allr]

    out = dict(raw)
    if documents:
        out["documents"] = _fuse_topic_lists(lists("documents"), lambda d: str(d.get("path") or ""))
    out["facts"] = _fuse_topic_lists(lists("facts"), _fact_fuse_key)
    for field, key in (("graph_expanded_facts", _fact_fuse_key),
                       ("graph_neighbors_used",
                        lambda n: str(n.get("entity") or "").lower())):
        fused = _fuse_topic_lists(lists(field), key)
        if fused:
            out[field] = fused
    return out


def _vault_recall(params: dict, *, seed_top_k: int | None = None,
                  reranker: str | None = None) -> dict:
    """`vault_recall`: the combined recall (`_vault_recall_base`), plus the topics
    merge when `vault_recall.topics_merge` asks for it (#1456, default off).

    With the merge off this IS the base recall, call for call. The fallback
    recursion (`reranker="qmd"`) always goes straight to the base, so a djev miss
    never drafts twice.
    """
    mode = recall_topics_merge_mode() if reranker is None else "off"
    query = str(params.get("query", "") or "").strip()
    if mode == "off" or not query:
        return _vault_recall_base(params, seed_top_k=seed_top_k, reranker=reranker)
    import time as _time
    t0 = _time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        # The draft (a primary call, ~0.2 s) runs beside the raw recall (~0.5 s).
        draft_fut = ex.submit(_draft_recall_topics, query)
        raw = _vault_recall_base(params, seed_top_k=seed_top_k)
        topics = draft_fut.result()
    if not isinstance(raw, dict) or "error" in raw or not topics:
        return raw
    facts_only = mode == "facts"
    sub = {k: v for k, v in params.items() if k != "query"}

    def _one(t: str) -> dict:
        try:
            return _vault_recall_base({**sub, "query": t}, seed_top_k=seed_top_k,
                                      facts_only=facts_only)
        except Exception as e:  # noqa: BLE001 — one phrase is never the recall
            logger.debug("recall topic %r failed: %s", t, e)
            return {}

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(topics)) as ex:
        extra = list(ex.map(_one, topics))
    out = merge_topic_recalls(raw, extra, documents=not facts_only)
    out["topics_merge"] = {"mode": mode, "topics": topics,
                           "ms": round((_time.perf_counter() - t0) * 1000, 1)}
    return out


# ── MCP registration ─────────────────────────────────────────────────────────

async def list_tools():
    return [
        Tool(name="vault_read", description="Use when you know the vault path; to find a note by topic, use vault_search first.\n\nRead a file from the obsidian vault.", inputSchema={
            "type": "object", "properties": {"path": {"type": "string", "description": "Vault-relative path, e.g. 'knowledge/agents/foo.md'. Do not prefix with '~/' or an absolute home path."}, "start_line": {"type": "integer", "description": "1-based first line to return; omit to read from the top"}, "num_lines": {"type": "integer", "description": "How many lines to return from start_line; omit to read to the end"}}, "required": ["path"]}),
        Tool(name="vault_write", description="Use to create a vault file or overwrite one wholesale; to amend an existing note, vault_read it first.\n\nWrite content to a vault file. Audit-logged.", inputSchema={
            "type": "object", "properties": {"path": {"type": "string", "description": "Vault-relative path, e.g. 'knowledge/agents/foo.md'. Do not prefix with '~/' or an absolute home path."}, "content": {"type": "string", "description": "Full file contents; with mode append, only the text to add."}, "mode": {"type": "string", "enum": ["overwrite", "append"], "description": "append: add content to the end of the file (created if absent)"}}, "required": ["path", "content"]}),
        Tool(name="vault_overview", description="Summarize the obsidian vault: file counts per top-level segment. Use this to orient before searching when you do not know what the vault holds.", inputSchema={
            "type": "object", "properties": {}}),
        Tool(name="vault_search", description="Use to find vault notes by topic when you do not know the path; then vault_read the winner.\n\nSearch the vault's documents by keywords and vector similarity, best first.", inputSchema={
            "type": "object", "properties": {"query": {"type": "string", "description": "Natural-language or keyword query"}, "max_results": {"type": "integer", "description": "Maximum excerpts to return (default 10)"}, "min_score": {"type": "number", "description": "Drop results scoring below this threshold"}, "scope": {"type": "string", "description": "Restrict to a vault segment, e.g. 'knowledge' or 'memory/learnings'"}, "consolidate": {"type": "boolean", "description": "Also return one model-written summary of the hits beside the excerpts (default true)"}}, "required": ["query"]}),
        Tool(name="vault_recall", description="Use when a question spans documents and entity facts; for prose alone use vault_search instead.\n\nCombined recall: vault search and the facts of the entities the query names, in parallel.", inputSchema={
            "type": "object", "properties": {
                "query": {"type": "string", "description": "Natural-language query; entities mentioned in it are resolved and their facts returned alongside documents"},
                "limit": {"type": "integer", "description": "Documents returned (default 20)"},
                "include_facts": {"type": "boolean", "description": "Include entity facts (default true)"},
                "demote_daily_logs": {"type": "boolean", "description": f"Down-weight daily notes (default {RECALL_DEMOTE_DAILY_LOGS})"},
            }, "required": ["query"]}),
    ]


async def call_tool(name: str, arguments: dict):
    handlers = {
        "vault_read": _vault_read, "vault_write": _vault_write, "vault_overview": _vault_overview,
        "vault_search": _vault_search, "vault_recall": _vault_recall,
    }
    handler = handlers.get(name)
    stripped: list[str] = []
    if name == "vault_recall":
        # The eval knobs are not the client's to set; see RECALL_EVAL_KNOBS.
        raw = arguments or {}
        stripped = sorted(k for k in raw if k in RECALL_EVAL_KNOBS)
        arguments = {k: v for k, v in raw.items() if k not in RECALL_EVAL_KNOBS}
    if handler:
        # Handlers are sync and do subprocess/urllib I/O (QMD search, rg,
        # consolidation LLM call) with multi-second timeouts — run them in a
        # worker thread so the shared event loop never stalls.
        result = await asyncio.to_thread(handler, arguments)
        if name == "vault_recall" and isinstance(result, dict):
            result = _model_facing_recall(result)
        if stripped and isinstance(result, dict) and "error" not in result:
            # The strip is the right answer about retrieval and was still
            # silence as an answer to the client (#1372): a caller that sent
            # `djev_rerank: true` over the wire got a normal recall and no word
            # that its knob never reached the handler. Name it in the body. Not
            # onto an error result — an error body is about the failure.
            result = {**result, RECALL_UNUSED_KNOBS_KEY: {
                k: (f"{RECALL_KNOB_STRIPPED_NOTE}; {RECALL_ARM_UNUSED_NOTE}"
                    if k in _RECALL_ARM_KNOBS and recall_reranker() == "djev"
                    else RECALL_KNOB_STRIPPED_NOTE) for k in stripped}}
        return _wrap(result)
    return _wrap(_err(f"Unknown tool: {name}", ErrorCode.UNKNOWN_TOOL))


# At the end so no line above moves (architecture docs cite this file by line):
# the conversation linker's note-to-note edges, served beside a read note and
# each recalled document (#4033).
from agent_mcp import _document_links  # noqa: E402
