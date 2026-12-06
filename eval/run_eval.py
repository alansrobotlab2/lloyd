#!/usr/bin/env python3
"""Vault retrieval eval runner.

Loads queries from `vault_recall_queries.yaml`, calls `_vault_recall` for
each, scores entity_hit / doc_hit / topk_overlap against expected entities
and docs, and writes a baseline JSON record to `baselines/`.

Usage:
    .venvs/lloyd/bin/python eval/run_eval.py
    .venvs/lloyd/bin/python eval/run_eval.py --label phase3-A --notes "graph-vote enabled, alpha=0.5"
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
LLOYD_HOME = HERE.parent
sys.path.insert(0, str(LLOYD_HOME))

# The djev shadow recorder is MUTED for every eval run, and this line must
# stay above the `agent_mcp.vault` import: the lead shadow seam lives inside
# `_vault_recall`, so an eval that scored 20 queries against the pinned corpus
# would write 20 rows indistinguishable from production traffic — into the
# very `label_mass` distribution those rows' floors are supposed to be derived
# from. `setdefault`, so a caller who set it deliberately keeps their value.
os.environ.setdefault("LLOYD_DJEV_SHADOW", "0")

from agent_mcp.vault import (
    LLOYD_CODE_ROOT,
    QMD_DAEMON_URL,
    RECALL_DEMOTE_DAILY_LOGS,
    RECALL_DJEV_RERANK,
    RECALL_DJEV_RERANK_TOP,
    RECALL_EXPAND_GRAPH,
    RECALL_GRAPH_HOPS,
    RECALL_GRAPH_RERANK,
    RECALL_GRAPH_TOP_K,
    RECALL_RERANK_ALPHA,
    RECALL_SEED_TOP_K,
    _vault_recall,
    # The floor's own switch, read through the ONE accessor that resolves it
    # (override → kill env → config, fails closed). The nightly's floor leg
    # records the state it scored under (#4404); reconstructing that precedence
    # here would be a second reader, which is what `recall_episodic_floors`'
    # docstring exists to prevent.
    recall_episodic_floors,
)
from agent_mcp.facts import _extract_entities_from_query
from agent_mcp.retrieval import (
    recall_seeds as _recall_seeds, semantic_seed_k as _semantic_seed_k,
    semantic_seeding_record as _semantic_seeding_record,
)
from app.kg_store import StoreUnavailable, store
# The OBSERVED ranker, read from the counters the recall itself moves (#3754).
# Imported as an accessor and never reconstructed here, for #1486's reason: the
# recall that ordered the pool and the artifact that records the run have to read
# one definition, or a baseline reports an engine nothing served it.
from app.qmd_health import observed_ranker_record as _observed_ranker_record
from app.paths import EVAL_BASELINES_DIR, VAULT_FACTS_ROOT, VAULT_KG_DB, VAULT_ROOT
# The absolute latency ceiling for THIS run's context, read from the one module
# that owns it. Before #1129 the runner wrote `latency_ms_avg` into every
# artifact and nothing anywhere read it, which is how a 708 ms → 4,230 ms step
# landed silently. Reading it here, at the moment the number is produced, is what
# makes the nightly budget a live check instead of a constant with a test.
from workers.sources.automod_regression import (CONTEXT_NIGHTLY, fact_leg_empty,
                                                fact_read_coverage, over_budget)
# This file runs both as `python eval/run_eval.py` (script dir on sys.path) and
# as `import eval.run_eval` from the tests; the second form needs the package
# spelling.
try:
    from eval import counterfactual as cf
except ImportError:  # pragma: no cover - script-dir invocation
    import counterfactual as cf
# The near-duplicate predicate and the two slot metrics (#2271), imported the same
# dual-spelling way. Imported hard, not `or None`: the metrics are part of the eval
# now, and a tree that cannot load the predicate should fail the run loudly rather
# than report a corpus with no twins.
try:
    from eval import dup_detect as _dup
except ImportError:  # pragma: no cover - script-dir invocation
    import dup_detect as _dup

# The interval behind every number this file writes or prints (#696). Owned by
# its own stdlib module rather than restated here, for the reason stated at the
# top of `eval/stats.py`: the trend audit, this writer and the backtest all need
# the same arithmetic, and two copies of a statistic is how two sides come to
# disagree about whether a number moved. Same dual spelling as `counterfactual`:
# this file runs as a script AND as `import eval.run_eval` from the tests.
try:
    from eval import stats as evstats
except ImportError:  # pragma: no cover - script-dir invocation
    import stats as evstats

# The holdout leg's reserve rule (#1412). Same dual spelling as the two above.
try:
    from eval import retrieval_holdout as holdout
except ImportError:  # pragma: no cover - script-dir invocation
    import retrieval_holdout as holdout

# The gold-label fingerprint's definition (#1637). Imported rather than restated
# because the clause names the function: the baseline must carry the value
# `label_agreement_ceiling.labels_sha256` computes, and a second hash function with
# a second opinion about normalisation is how a gold edit reads as no edit. The
# module is stdlib-only, so this adds no dependency to the runner. Same dual
# spelling as `stats` and `holdout` above.
try:
    from eval import label_agreement_ceiling as lac
except ImportError:  # pragma: no cover - script-dir invocation
    import label_agreement_ceiling as lac

# The DOCUMENT half of the corpus this run scores (#1374). Owned by its own
# stdlib module because `scripts/eval_trend_stats.py` has to read the same key
# with the same meaning: the writer and the reader disagreeing about what an
# absent key means is exactly the defect this is filed under.
from app import doc_corpus


def _corpus_provenance() -> dict:
    """What was actually scored, not just how it was scored.

    Every knob this run used is already recorded; the data underneath it was
    not. That gap is invisible in the headline numbers: with graph re-ranking
    off the graph never reorders documents, and the document leg queries the
    qmd daemon over the network, so an entirely empty fact tree and store
    still produce identical mrr_doc / ndcg10 / doc_hit_rate and `errors: 0`.
    Only the three entity metrics collapse. Recording the resolved paths (they
    honour LLOYD_FACTS_ROOT / LLOYD_KG_DB) plus the store's own counts is what
    lets a later reader tell the two runs apart.

    Raises StoreUnavailable if the store cannot be opened — that is a
    different failure from "opened and empty" and the caller must not
    collapse the two.

    Under ``doc`` sits the OTHER half of what this run scored (#1374). Every
    ``doc_hit`` / ``ndcg10`` / ``mrr_doc`` in the artifact came from the qmd
    daemon and from grepping a checkout, and neither was ever recorded: the
    recall reaches qmd over HTTP at whatever that daemon holds at that minute,
    and it re-embeds continuously (38 768 → 39 210 vectors inside one daemon
    process on 2026-09-22, no restart, no artifact that says so). So the eight
    fact keys below could tell a reader which KG produced a number and never
    which document corpus did. ``None`` for the block means the probe could not
    answer, and every reader downstream is required to call that *unknown* —
    never 0, never "identical".
    """
    facts_root = Path(VAULT_FACTS_ROOT)
    entity_dirs = 0
    if facts_root.is_dir():
        entity_dirs = sum(1 for child in facts_root.iterdir() if child.is_dir())
    stats = store().stats()
    return {
        "facts_root": str(facts_root),
        "kg_db": str(VAULT_KG_DB),
        "entity_dirs": entity_dirs,
        "edges_total": int(stats.get("edges_total", 0)),
        "edges_active": int(stats.get("edges_active", 0)),
        "aliases": int(stats.get("aliases", 0)),
        "entities": int(stats.get("entities", 0)),
        "facts": int(stats.get("facts", 0)),
        # The document half, probed at the moment the run scores it. `None` is a
        # value, not an omission: it is how "the daemon would not answer" reaches
        # a reader seven days later.
        doc_corpus.DOC_KEY: doc_corpus.collect(
            QMD_DAEMON_URL, code_root=LLOYD_CODE_ROOT),
    }


def _corpus_line(corpus: dict) -> str:
    doc = corpus.get(doc_corpus.DOC_KEY)
    # The doc half is printed beside the fact half because the line is the only
    # place a human sees both in one glance; `vectors=unknown` has to be
    # readable as unknown right there, in the same words the artifact uses.
    doc_part = ("vectors=unknown" if not isinstance(doc, dict) else
                f"vectors={doc['vectors']} mode={doc['corpus_mode']} "
                f"code_root={doc['code_root']}")
    return (f"[info] corpus facts_root={corpus['facts_root']} "
            f"entity_dirs={corpus['entity_dirs']} kg_db={corpus['kg_db']} "
            f"entities={corpus['entities']} edges_active={corpus['edges_active']} "
            f"aliases={corpus['aliases']} facts={corpus['facts']} "
            f"doc[{doc_part}]")


# The fact-leg guard is IMPORTED, never restated here (#1250).
# `workers/sources/automod_regression.py` owns it, because that side has to ask
# the same question of a BASELINE artifact written by unknown code while it
# compares two arms; this side asks it of the run it just produced. Two copies
# of a guard is how the two sides come to disagree about whether an arm measured
# anything at all, across a subprocess boundary no test can see from one side —
# which is the defect class this item is filed under.
def fact_leg_read_nothing(records: list[dict], corpus: dict) -> bool:
    """Whether this run's fact leg read NOTHING while the fact tree is not empty.

    `fact_leg_empty` over this run's records and its own corpus block. The half
    `corpus_ok` cannot see: `corpus_ok` is
    `bool(corpus["edges_active"]) and bool(corpus["entities"])`, the graph half
    only, and `corpus["facts"]` comes from the store index — what the index
    holds, not what recall could read. So an arm whose every fact read failed
    (the `except Exception: continue` in `agent_mcp/vault.py:_collect` discarded
    every one of them, with no log and no counter, until #1250) passed
    `corpus_ok` and was recorded with a real-looking 0.0.
    """
    return fact_leg_empty(fact_read_coverage(records),
                          int((corpus or {}).get("facts") or 0))


#: The legs a scored entity can come from, weakest-last. `seed` is NOT retrieval:
#: `seeds_extracted` is what the QUERY named (`recall_seeds()`), so an entity
#: carried only by that leg is the scorer being handed part of its own answer —
#: #1548, measured on `nightly-20260926`, where every one of the 43 `entity_hit`
#: queries matched an entity the seed leg held, and the field that used to
#: present "entities retrieval returned" led with those same seeds.
#: The other three are what retrieval returned: the entity a returned fact was
#: fetched for, the entity a graph-expanded fact was fetched for, and the graph
#: neighbours the walk used.
ENTITY_LEG_ORDER = ("seed", "fact", "graph_expanded_fact", "graph_neighbor")
#: The retrieval half of that tuple — an entity in one of these was returned.
RETRIEVAL_LEGS = ENTITY_LEG_ORDER[1:]

#: One published rate per entity leg (#2621), keyed `rate name -> leg`, DERIVED from
#: `ENTITY_LEG_ORDER` rather than listed, so a leg added to the tuple is a leg with a
#: rate, an interval and a denominator rule the same night it is added — a hand-kept
#: second list is how a leg ends up scored but never trended.
#:
#: They exist because the union in `_entities_in_result` over-determines `entity_hit`:
#: measured on the nightly series 2026-10-02..2026-10-12, 42 of 43 hits carried a seed
#: leg and 41 carried the fact leg as well, so while the graph legs' carrier sets fell
#: 8 -> 4 and 10 -> 4 the three trended entity values did not move in the digit across
#: eleven nights. A leg-only regression is invisible to `entity_hit` by construction;
#: it cannot be invisible to `entity_hit_rate_graph_neighbor_carried`.
#: `entity_hit_rate_retrieval_carried` (#1548) is not the escape hatch: it is the UNION
#: of the three retrieval legs, so it holds exactly still while one of them empties and
#: the other three stand.
ENTITY_LEG_RATES = {f"entity_hit_rate_{leg}_carried": leg for leg in ENTITY_LEG_ORDER}


def _entity_legs(result: dict,
                 seeds: list[str] | None = None) -> dict[str, list[str]]:
    """The run's entity names grouped by the LEG each came from, in signal order.

    Deduped WITHIN a leg only (case-insensitively, original case preserved, same
    rule as `_entities_in_result`), and an entity that came from two legs appears
    in BOTH lists. That duplication is the point: the union below dedupes ACROSS
    legs, so in the union a seed hides the fact that also carried the entity, and
    nothing in the artifact could say which leg satisfied a matched entity. Keys
    are `ENTITY_LEG_ORDER`; every key is always present, possibly empty.
    """
    raw = {
        "seed": [str(s or "").strip() for s in (seeds or [])],
        "fact": [str(f.get("entity", "") or "").strip()
                 for f in (result.get("facts", []) or [])],
        "graph_expanded_fact": [str(f.get("entity", "") or "").strip()
                                for f in (result.get("graph_expanded_facts", []) or [])],
        "graph_neighbor": [str(n.get("entity", "") or "").strip()
                           if isinstance(n, dict) else str(n or "").strip()
                           for n in (result.get("graph_neighbors_used", []) or [])],
    }
    out: dict[str, list[str]] = {}
    for leg in ENTITY_LEG_ORDER:
        seen: set[str] = set()
        out[leg] = [e for e in raw[leg] if e and not (e.lower() in seen or seen.add(e.lower()))]
    return out


def _retrieval_entities(result: dict) -> list[str]:
    """Entities retrieval carried — fact, graph-expanded fact, graph neighbour.

    The seed leg excluded, so this is what `result_summary.fact_entities_top10`
    is supposed to mean and did not: that field used to be the first ten of
    `_entities_in_result(result, seeds)`, which is the seed leg FIRST, so on the
    2026-09-26 baseline its first seven entries were byte-identical to
    `seeds_extracted`, and an audit that intersected matched entities with it
    (as this item's own proving command did) was reading the query's own extracted
    entities as retrieval output. Order and dedupe rule as `_entity_legs`, minus
    the seed leg.
    """
    legs = _entity_legs(result)
    seen: set[str] = set()
    return [e for leg in RETRIEVAL_LEGS for e in legs[leg]
            if not (e.lower() in seen or seen.add(e.lower()))]


def _entities_in_result(result: dict, seeds: list[str] | None = None) -> list[str]:
    """Union of entity signals: seeds extracted from query, fact entities,
    graph_expanded facts entities, and graph_neighbors_used. Order = signal
    strength (seeds first).

    This is the list `entity_hit` is graded against, which is exactly the defect
    #1548 files: a gold entity the QUERY named scores as a hit with no fact,
    expanded fact or neighbour carrying it. It stays the graded list — the
    retrieval-carried rate (#1548 clause 2) is a SECOND aggregate beside it, not a
    rename of this one, because renaming the trended number would silently re-base
    every published floor. Ask `_entity_legs` which leg carried a hit, and
    `_retrieval_entities` what retrieval returned.
    """
    seen: set[str] = set()
    return [e for leg in ENTITY_LEG_ORDER for e in _entity_legs(result, seeds)[leg]
            if not (e.lower() in seen or seen.add(e.lower()))]


def _entity_leg_attribution(legs: dict[str, list[str]],
                            expected_raw: list[str]) -> dict[str, dict]:
    """For each gold entity `entity_hit` counted: WHICH LEG satisfied it (#1548 clause 1).

    `{gold_label: {"legs": [..], "retrieval_satisfied": bool}}`, keyed by the same
    `_norm`'d gold label `entities_matched` reports. Satisfaction is decided the way
    `entity_hit` decides it — `_entity_pair_satisfied` over the gold's spelling and
    its store canonical, against the same `_norm`'d pairs — but PER LEG, so a gold
    entity a returned fact carries says `["fact"]` and one the query's own extracted
    seed carries says `["seed"]`. `_entity_legs` keeps the legs apart for precisely
    this; the union in `_entities_in_result` cannot answer the question, because
    seeds come FIRST there and its case-insensitive dedupe then drops the
    fact-carried copy of any entity a seed also named — which is the whole of #1548.

    A gold entity that is not a hit is not a key: there is nothing to attribute. A
    key with `"legs": []` is possible and honest — a match can come from a leg's
    canonical while its raw name matches nothing — and `retrieval_satisfied` is then
    false, which is right: nothing in the result carried it.
    """
    def pairs(es):
        return [(_norm(e), _norm(_entity_canonical(e))) for e in es]

    per_leg = {leg: pairs(legs.get(leg, [])) for leg in ENTITY_LEG_ORDER}
    all_pairs = [pr for leg in ENTITY_LEG_ORDER for pr in per_leg[leg]]
    out: dict[str, dict] = {}
    for ent in expected_raw:
        ent_n, ent_c = _norm(ent), _norm(_entity_canonical(ent))
        if not _entity_pair_satisfied(ent_n, ent_c, all_pairs):
            continue
        hit_legs = [leg for leg in ENTITY_LEG_ORDER
                    if _entity_pair_satisfied(ent_n, ent_c, per_leg[leg])]
        out[ent_n] = {"legs": hit_legs,
                      "retrieval_satisfied": any(l in RETRIEVAL_LEGS for l in hit_legs)}
    return out


def _retrieval_entity_hit(rec: dict) -> bool:
    """Did a fact, a graph-expanded fact or a graph neighbour carry this hit?

    Reads the record rather than the result, so the same call works on a record
    this version wrote and on one an older run wrote: the scorer's boolean is
    preferred, and a record with neither it nor `scoring.entity_legs` — every
    artifact on disk before #1548 — counts as NOT carried. That is the honest
    reading of an unattributed hit, and it is the same rule #1547 set for an
    unrecorded seeding: absence is not a measurement, and it is never a guess.
    """
    sc = rec.get("scoring") or {}
    if "entity_hit_retrieval_carried" in sc:
        return bool(sc["entity_hit_retrieval_carried"])
    attrib = sc.get("entity_legs") or {}
    return any((v or {}).get("retrieval_satisfied") for v in attrib.values())


def _leg_entity_hit(rec: dict, leg: str) -> bool | None:
    """Did THIS ONE LEG carry a matched gold entity for this query (#2621)?

    Read off `scoring.entity_legs` — the attribution `_score` writes in the same call
    that decides `entity_hit` (`_entity_leg_attribution`, over the same `_norm`'d pairs
    and the same `_entity_pair_satisfied` rule), never off a second mark. That is the
    point of the route: the published per-leg rate and the record's own leg list are
    one block of bytes read twice, so a rate can never read a different way from the
    attribution beside it — which is the failure #1548 files in general: a published
    entity number that reads as retrieval while the record's own legs say `seed`.

    THREE states, and the third is the one a rate must not invent:
      * True — some matched gold entity names `leg` in its `legs`.
      * False — the artifact attributed this query's matches and `leg` is not among
        them. An empty `entity_legs` is this state, not the next one: an artifact that
        scored the query and matched no gold entity has stated "no leg carried it".
      * None — the record carries no attribution at all (every artifact written before
        #1548, the automod baseline arm, a synthetic fixture). Absence is not a
        measurement, and reading it as `False` is how a leg that was never recorded
        publishes a confident 0.000. #1548's `_retrieval_entity_hit` above reads the
        same absence as not-carried because "the query's own seed handed it the hit"
        was the safer failure for THAT rate; for a per-leg rate the safe failure is the
        empty denominator, because its whole job is to register movement in one leg.
    """
    attrib = (rec.get("scoring") or {}).get("entity_legs")
    if not isinstance(attrib, dict):
        return None
    return any(leg in ((v or {}).get("legs") or []) for v in attrib.values())


def _doc_paths(result: dict) -> list[str]:
    return [str(d.get("path", "")) for d in (result.get("documents") or [])]


def _norm(s: str) -> str:
    """Normalize for matching: lowercase, treat - and _ as equivalent."""
    return str(s or "").lower().replace("-", "_")


def _entity_canonical(name: str) -> str:
    """The store's canonical form of an entity name, or the name itself.

    The scorer compared two spellings and nothing else (#1260): `entity_matches`
    asked whether the gold string is a substring of a retrieved string, so an
    answer that names the SAME entity under its alias reads as a miss, and one
    whose canonical is *shorter* than the gold can never match at all — the 09-18
    record returned `Task #363` against a gold of `Backlog Item #363` and was
    scored a miss. Resolution runs on both sides through the one route that owns
    the question, `app.kg_store`'s alias table and entity registry.

    A name that does not resolve keeps its own spelling, and an unreadable store
    leaves the whole comparison exactly as it was. A scorer that degraded to
    "nothing resolves" on a broken store would report the resulting misses as a
    retrieval regression; the failure to look has to be invisible in the numbers,
    which is why it is not also reported as a zero here.
    """
    text = str(name or "").strip()
    if not text:
        return text
    try:
        return store().resolve(text) or text
    except StoreUnavailable:
        return text


def _entity_pair_satisfied(exp: str, exp_canon: str,
                           got_pairs: list[tuple[str, str]]) -> bool:
    """THE entity-label rule, written once. `exp`/`exp_canon` are the normalized
    gold and its canonical; `got_pairs` is the same pair for each name on the other
    side. An expected entity counts when a returned name either contains it as
    before, or IS it once both go through the store (#1260). Canonical forms are
    compared for *equality*, never substring, because resolution answers "is this
    the same entity", a question substring could not ask: the alias table maps `KG`
    and `Relationship Graph` onto `Knowledge Graph` and pointedly does NOT map
    `Graph` onto it, so a returned `Graph` must stay unsatisfied by a gold
    `Knowledge Graph` even though the two share a word. The substring rule stays as
    the additive half rather than being replaced: it is what carries an expectation
    written as a partial surface (`TGS-RAG Implementation` against the row `#363
    TGS-RAG Implementation`), and dropping it would retire a satisfiability route
    `tests/test_eval_corpus_guard.py` exists to defend.

    The pair arguments are pre-normalized and pre-resolved rather than resolved
    inside, because `_score` resolves each side once per query; a labeler-side
    caller uses `entity_label_satisfied`, which does the resolution for one label.
    Both routes reach the same two-clause predicate, which is the point: a second
    *expression* of this rule — even a correct one — is the defect this repo has
    catalogued twice, since two copies of one matcher drift and then the ceiling
    and the metric it bounds are measured under different definitions of a match
    while still looking commensurable.
    """
    return any(exp in got or (exp_canon == got_canon)
               for got, got_canon in got_pairs)


def entity_label_satisfied(label: str, choices: list[str]) -> bool:
    """Does any name in `choices` satisfy the gold label `label`? Same rule as
    `_score`, reached by way of `_entity_pair_satisfied`.

    Public because `eval/label_agreement_ceiling.py` asks this identical question of
    a second labeler's answer, and its ceiling is only commensurable with
    `entity_hit_rate` if "satisfied" means the same thing in both.

    A name that does not resolve keeps its own spelling and an unreadable store
    degrades to substring-only, exactly as `_entity_canonical` does — so an
    agreement figure computed against a broken store quietly becomes
    substring-only, which is why the ceiling artifact records the store it ran
    against instead of pretending the number is store-independent.
    """
    return _entity_pair_satisfied(
        _norm(label), _norm(_entity_canonical(label)),
        [(_norm(c), _norm(_entity_canonical(c))) for c in choices])


def _doc_pair_satisfied(exp: str, got_docs: list[str]) -> bool:
    """THE doc-label rule: the normalized gold is a substring of a normalized
    returned path, as `expect_docs` documents it. Substring only, no
    canonicalisation — there is no alias table for a path, and inventing one would
    be a second matcher again. `_score` and the second labeler both come through
    here; see `_entity_pair_satisfied` for why that matters."""
    return any(exp in got for got in got_docs)


def doc_label_satisfied(label: str, choices: list[str]) -> bool:
    """Public wrapper: does any path in `choices` satisfy gold label `label`?"""
    return _doc_pair_satisfied(_norm(label), [_norm(c) for c in choices])


def _doc_satisfied_by(exps: list[str], got: str) -> bool:
    """Does this ONE returned path satisfy any gold label? `_doc_pair_satisfied`
    read transposed — the rank scan walks the returned paths, so the roles swap and
    the predicate is reached by name rather than restated. A restatement here is how
    a rank scan and a recall count start disagreeing about what a hit is: `mrr_doc`
    would credit a document `doc_recall` did not count, and the two numbers would
    come from different definitions of the same event."""
    return any(_doc_pair_satisfied(exp, [got]) for exp in exps)


#: ── #1599: can a DEPLOYED collection return this gold label? ───────────────
#: A `doc_hit` is a substring test against what the recall returned, so a gold label
#: naming a path no qmd collection indexes can never be satisfied: it is a permanent
#: miss, and the artifact reported it as nothing but a low number. Five labels are in
#: that state on the committed corpus — `lloyd-architecture/{harness,automod,
#: retrieval,qmd,djev}.md`, filed 2026-09-24 by #1354 — because the file that would
#: answer them (`~/lloyd/architecture/*.md`) is in no collection: the live index's
#: `store_collections` held 14 rows on 2026-09-27, every one rooted in `~/obsidian`,
#: `~/lloyd-data/autonomy-runs` or
#: `~/lloyd-data/_pipeline/vault-derived/sessions`, and the one collection named
#: `architecture` is rooted at `~/obsidian/architecture`, which holds none of those
#: five basenames. Measured cost on `nightly-20260927`: `doc_hit_rate` 0.6279 with
#: those five ids, 0.6667 without — 0.0388 of the document leg, every night.
#:
#: Which collections exist is a fact about the DEPLOYMENT, not about this repo, so it
#: is read from the index the run scores — its live `store_collections` — rather than
#: kept as a list in this file. The history is why that rule was written: the tracked
#: template `agent-services/conf/qmd-index.yml` declared 15 of them on 2026-09-27, the
#: day #1599 wrote this, where the live config declared 14 — and a list kept here could
#: only ever have been a guess about a machine. #1652 (72112b77, 2026-09-28) cut it to 14
#: by dropping the dead `facts` collection, and measured 2026-10-22 both configs declare
#: 14 with an identical name set while the deployed index holds those same 14 rows. The
#: drift is gone and the mechanism is what #1599 settled: the deployed set is read from
#: the index being scored, because no config in this repo is the deployment.

def indexed_paths(collections: list[dict]) -> list[str]:
    """Normalized `name/relative/path` for every document a deployed collection serves.

    The name is a prefix because that is how a qmd result arrives: `qmd search` returns
    a root-relative path, so an entry is `f"{_norm(name)}/{_norm(rel)}"`.

    #4575 is why serving is a pattern question and not a root question. The deployed
    `subliminal` collection is rooted at the whole vault with include pattern `*.md`,
    and the `rglob("*")` this held before contributed 11,282 pool paths for the 4
    documents that collection indexes, so every nested vault file looked returnable
    and the guard could print nothing but zero. `doc_corpus.walk_served` applies each
    collection's declared `pattern` and `ignore` plus qmd's dot rule, and reproduces
    the live index exactly: on 2026-11-25, 11,383 pooled paths against the 11,383 rows
    `select count(*) from documents` returned in the same second, collection by
    collection. A collection declaring no pattern falls back to qmd's own column
    default `**/*.md`, never to the narrower `*.md`.

    One walk of the whole deployed corpus per call, over ~14 roots, from timing this
    walk on `deployed_collections()`: 1.033 s on 2026-11-25, against a `rglob("*")` of
    the same roots that cost less over the same tree the same minute. Call it once and
    pass the pool down; `gold_docs_unreturnable` does.
    """
    # #4701 moved the walk below `main`, into `served_document_pairs`, which yields each
    # entry WITH the file it came from: the file has to travel because `_norm` is not
    # reversible (a root called `Foo-Bar` normalizes to `foo_bar`, so a pool string
    # cannot be opened) and the gold-leakage figures need the served document's TEXT.
    # Duplicating this loop there would put two answers in this file to "what does this
    # collection serve" — the duplication `doc_label_satisfied` exists to prevent, and
    # `tests/test_eval_corpus_guard.py` mirrors this pool for its own guard, so a mirror
    # of a mirror is how the two come apart; that guard compares the pools entry by
    # entry. Same iteration, order and entries: this is that walk, read for its strings.
    return [entry for entry, _doc in served_document_pairs(collections)]


def _label_returnable(label: str, pool: list[str]) -> bool:
    """Could a deployed collection hand back something the gold `label` scores?

    Two conditions, both necessary, and the second is the one that was missing:

      * it would be a HIT if it came back — asked of `doc_label_satisfied`, the same
        public entry the second labeler uses, over to `_doc_pair_satisfied`, the ONE
        rule for scoring a path. A separate matcher here would be a second definition
        of a hit, which is what `doc_label_satisfied` exists to prevent; and
      * such a path sits under a root some deployed collection indexes — the pool above.

    Gold labels are SUBSTRINGS, not paths (`expect_docs: qmd` is legal and matches
    `knowledge/qmd.md`), so the test cannot be `Path.exists()` on the label: an
    existence check on the label itself was the first draft of this and it reported
    12 of 86 queries unreturnable on the 2026-09-27 corpus where only 5 are, because
    `qmd`, `robot` and `autonomy/48-entity-resolution` are substring labels whose gold
    sits in perfectly searchable collections. Wrong in that direction is not safe:
    it would hand a reader a work list of gold to delete.
    """
    return doc_label_satisfied(label, pool)


def gold_docs_unreturnable(records: list[dict],
                           collections: list[dict], *, pool=None) -> list[dict]:
    """`[{query, label}]` for every gold doc label no deployed collection can return.

    Gold is read off each record's `expected.docs` — what the scorer was graded
    against, not what the YAML says today — the way `anchorless_queries` and
    `gold_bearing_rates` read it. A record with no `expected` block (a synthetic
    record, or an artifact from before that key) contributes nothing rather than a
    clean bill: a missing input is not a measurement, and the direction it is wrong
    in is the safe one, because the finding is the unsafe thing to invent.
    """
    pool = indexed_paths(collections) if pool is None else pool
    out = []
    for rec in records:
        docs = (rec.get("expected") or {}).get("docs")
        if docs is None:
            continue
        for label in docs:
            if not _label_returnable(str(label), pool):
                out.append({"query": str(rec.get("id", "?")), "label": str(label)})
    return out


def _ndcg_at_k(got_docs: list[str], expected_docs: list[str], k: int = 10) -> float:
    """Binary-relevance NDCG@k. Each got_docs[i] (i<k) scores 1 if it
    matches any expected substring, else 0. IDCG is computed against the
    actual count of relevant docs found in top-k (not len(expected_docs)),
    because expectations are substrings and may each match multiple docs.
    Returns 0.0 when no relevant docs in top-k or no expectations."""
    if not expected_docs:
        return 0.0
    import math as _m
    # Same rule as the rank scan and the recall count, so one document cannot be a
    # hit for NDCG and a miss for doc_recall.
    rel = [1 if _doc_satisfied_by(expected_docs, got) else 0 for got in got_docs[:k]]
    num_rel = sum(rel)
    if num_rel == 0:
        return 0.0
    dcg = sum(r / _m.log2(i + 2) for i, r in enumerate(rel))
    idcg = sum(1.0 / _m.log2(i + 2) for i in range(num_rel))
    return dcg / idcg


def _score(query_spec: dict, result: dict, seeds: list[str] | None = None, *,
           dup_metrics: dict | None = None,
           collapse_dups: bool = False) -> dict:
    expected_raw = [str(e) for e in (query_spec.get("expect_entities") or [])]
    expected_entities = [_norm(e) for e in expected_raw]
    expected_doc_raw = [str(d) for d in (query_spec.get("expect_docs") or [])]
    expected_docs = [_norm(d) for d in expected_doc_raw]
    legs = _entity_legs(result, seeds)
    got_raw = _entities_in_result(result, seeds)
    got_paths_raw = _doc_paths(result)
    got_entities = [_norm(e) for e in got_raw]
    got_docs = [_norm(p) for p in got_paths_raw]

    # Both legs match through the ONE rule — `_entity_pair_satisfied` /
    # `_doc_pair_satisfied`, above — which the second labeler reaches by way of the
    # public wrappers. That is the whole reason the rule is a function and not a
    # closure here: `eval/label_agreement_ceiling.py` scores an independent
    # labeller's answer against these same gold labels, and a ceiling is only a
    # ceiling if "satisfied" means the same thing on both sides of the division.
    # The fact leg keeps substring alone — see the comment on `fact_entity_recall`
    # below; #1164's acceptance is written against that number, and a ceiling for
    # the fact leg is therefore not measured at all
    # (`UNMEASURED_METRICS` in label_agreement_ceiling.py).
    expected_canon = [_norm(_entity_canonical(e)) for e in expected_raw]
    got_canon = [_norm(_entity_canonical(e)) for e in got_raw]
    got_pairs = list(zip(got_entities, got_canon))

    entity_matches = [exp for exp, exp_canon in zip(expected_entities, expected_canon)
                      if _entity_pair_satisfied(exp, exp_canon, got_pairs)]
    # Computed once, recorded twice below: the per-entity legs and the query's
    # boolean are the same call, so the artifact can never carry a mark that
    # disagrees with its own attribution.
    entity_legs_attrib = _entity_leg_attribution(legs, expected_raw)
    doc_matches = [exp for exp in expected_docs
                   if _doc_pair_satisfied(exp, got_docs)]

    # Rank of FIRST matching expected doc in returned list (1-indexed; None if none).
    first_doc_rank = None
    for rank, got in enumerate(got_docs, start=1):
        if _doc_satisfied_by(expected_docs, got):
            first_doc_rank = rank
            break

    # Reciprocal rank (0 if not found). Useful for MRR-style aggregates.
    rr_doc = (1.0 / first_doc_rank) if first_doc_rank else 0.0
    ndcg10 = _ndcg_at_k(got_docs, expected_docs, k=10)

    # Facts-side scoring: how many expected entities appear in returned facts
    # (not just seeds/neighbors)? This isolates whether the entity attribution
    # makes its way into the fact retrieval, separate from the seed extractor.
    fact_entities = []
    for f in (result.get("facts") or []):
        e = _norm(f.get("entity", "") or "")
        if e:
            fact_entities.append(e)
    fact_matches = [exp for exp in expected_entities if any(exp in fe for fe in fact_entities)]
    fact_entity_recall = (len(fact_matches) / len(expected_entities)) if expected_entities else None

    out = {
        "entity_hit": bool(entity_matches),
        "doc_hit": bool(doc_matches),
        "entity_recall": (len(entity_matches) / len(expected_entities)) if expected_entities else None,
        "doc_recall": (len(doc_matches) / len(expected_docs)) if expected_docs else None,
        "first_doc_rank": first_doc_rank,
        "rr_doc": round(rr_doc, 4),
        "ndcg10": round(ndcg10, 4),
        "fact_entity_recall": fact_entity_recall,
        "entities_matched": entity_matches,
        # WHICH LEG satisfied each matched entity (#1548), keyed by the `_norm`'d
        # gold label: `legs` names the entries of `ENTITY_LEG_ORDER`
        # (`seed`/`fact`/`graph_expanded_fact`/`graph_neighbor`) that carry it. Without it the
        # artifact cannot say whether `entity_hit` came from retrieval or from the
        # query naming its own gold entity, and `entity_hit_rate` reads as retrieval
        # when the seed extractor is what produced it.
        "entity_legs": entity_legs_attrib,
        # The one boolean the aggregate needs: THIS query's hit was carried by
        # retrieval, not by the query's own seeds. `any()` over the attribution
        # above, so the mark and the rate cannot disagree (#1548).
        "entity_hit_retrieval_carried": any(
            (v or {}).get("retrieval_satisfied") for v in entity_legs_attrib.values()),
        # Which of the query's expected entities came back through the FACT
        # pool. `fact_entity_recall` is the average of this list's length, and an
        # average cannot say which entity moved; this says which, so
        # `count_overreach_regressions` below can name the query and the entity
        # a fact-side write took out of the answer.
        "fact_entities_matched": fact_matches,
        "docs_matched": doc_matches,
        # ── duplicate-slot metrics (#2271) ── REPORT-ONLY and additive: every
        # score above is computed before this block, from the same returned slots,
        # and nothing here sorts, drops, re-ranks or re-scores a slot. A run where
        # nothing was comparable says so as `dup_slot_n: 0` beside the share, so
        # "the detector compared nothing" can never read as "the corpus has no
        # twins"; with two or more slots compared the share is a measured number
        # (`slot_metrics` in eval/dup_detect.py). Both figures are over the
        # UNORDERED set, so they are invariant to re-ranking by construction.
        "dup_slot_share": (dup_metrics or {}).get("dup_slot_share", 0.0),
        "dup_slot_clusters": (dup_metrics or {}).get("dup_slot_clusters", 0),
        "superseded_slot_share": (dup_metrics or {}).get("superseded_slot_share", 0.0),
        "superseded_slot_count": (dup_metrics or {}).get("superseded_slot_count", 0),
        # how many slots the shipped supersession rule and a recency-only rule
        # disagree about: the counterfactual the item asked to be recorded, because
        # recency alone conflates an old-and-current note with a superseded one.
        "superseded_slot_disagreements":
            (dup_metrics or {}).get("superseded_slot_disagreements", 0),
        "dup_slot_n": (dup_metrics or {}).get("dup_slot_n", 0),
        "dup_slot_unreadable": (dup_metrics or {}).get("dup_slot_unreadable", 0),
        # the ablation arm's paired record, or None when the arm is off (the
        # nightly default). See `_collapse_rescore`.
        "dup_collapse": None,
    }
    if collapse_dups:
        out["dup_collapse"] = _collapse_rescore(query_spec, result, seeds, out)
    return out


# The six retrieval knobs that are terms of `matches_production_defaults`, far
# below (`graph_rerank`, `rerank_alpha`, `graph_top_k`, `graph_hops`, `seed_top_k`,
# `djev_rerank`), default to production's value BY IMPORT rather than a restated
# literal. Until #498 the literals here were the pre-#322 settings —
# `rerank_alpha=0.5` against production's 0.3 — and 59cd7bf fixed only the
# argparse half, so any programmatic caller inherited a configuration nothing
# serves (`agent_mcp/fact_improvement.py:_fact_entity_recall`'s first version
# reported exactly such a number). Recorded but NOT terms: `expand_graph`
# (production's default is False in `_vault_recall`, the eval runs it on as a
# measurement choice — #1000), `djev_rerank_top`, `semantic_seeding`, the
# dup-metric knobs, plus #4888's scan cap — a further term compared with this file's own off-default and never with a `RECALL_*` constant, so it is outside the count above and outside the derivation, and tests/test_djev_scan_arm.py pins it. tests/test_eval_scorer.py pins names, signature, parser.
def count_overreach_regressions(before: list[dict], after: list[dict]) -> list[dict]:
    """Queries whose expected entity was retrievable before and is not now.

    The number that reads a fact-side deletion as the regression it may be.
    `fact_entity_recall` cannot do this: it is an average over queries of the
    same tree, so expiring one side of a pair leaves the claim retrievable
    through its twin and reports no change, while expiring an entity's
    best-scoring fact ejects it from the ten-slot fact pool and moves the
    average — a movement that is blast radius, not quality. Averaging hides both
    cases; this compares two runs of the SAME queries and names the queries
    where an expected entity stopped being returned at all.

    Expiring the older twin of a near-duplicate yields no entry here (the
    surviving twin still carries the entity), which is the whole point: a
    correction is not a regression, an over-reach is.

    `before`/`after` are `run_eval()` return values, so this is testable over
    records without a corpus, and is how the nightly comparison is meant to be
    run against a snapshot copy via `LLOYD_FACTS_ROOT`/`LLOYD_KG_DB`.
    """
    after_by_query = {r["query"]: r for r in after}
    out = []
    for rec in before:
        now = after_by_query.get(rec["query"])
        if now is None:
            continue
        had = set(rec["scoring"].get("fact_entities_matched") or [])
        if not had:
            continue
        gone = sorted(had - set(now["scoring"].get("fact_entities_matched") or []))
        if gone:
            out.append({"query": rec["query"], "category": rec.get("category"),
                        "entities": gone})
    return out


# `expand_graph` is the one knob whose signature default is deliberately NOT
# the production constant. Production defaults it False (`RECALL_EXPAND_GRAPH`);
# the eval scores recall with the graph expanded on purpose, and scoring it
# closed is a different measurement, not a parity fix (#498 fixed the signature
# for the other knobs, #1000 makes only the claim about this one honest). What
# the eval applies is recorded in the baseline as `expand_graph`, and whether
# that equals production is recorded beside it as
# `expand_graph_matches_production`.
def run_eval(queries: list[dict], limit: int = 20, expand_graph: bool = True,
             graph_rerank: bool = RECALL_GRAPH_RERANK,
             rerank_alpha: float = RECALL_RERANK_ALPHA,
             demote_factor: float | None = None,
             graph_top_k: int = RECALL_GRAPH_TOP_K,
             graph_hops: int = RECALL_GRAPH_HOPS,
             seed_top_k: int = RECALL_SEED_TOP_K,
             djev_rerank: bool = RECALL_DJEV_RERANK,
             djev_rerank_top: int = RECALL_DJEV_RERANK_TOP,
             counterfactual: bool = True, djev_scan: int = 0,  # #4888: the scan cap. 0 is `DJEV_SCAN_OFF`, spelled as a literal because this signature is 3,200 lines ABOVE the constant and a default evaluates at import; tests/test_djev_scan_arm.py pins literal == constant. An eval-only SIBLING field like #2271's two, appended after `counterfactual` on its line so no `architecture/` line citation moves (#4050)
             report_dups: bool = True,
             collapse_dups: bool = False, linked_notes: str = "off") -> list[dict]:
    records = []
    # Frozen perturbation records, loaded once. Absent or short is surfaced per
    # query below as an unscored counterfactual block rather than crashing the
    # run: the existing metrics are still worth having, and the compare step
    # already refuses to compare a baseline whose shape it cannot trust.
    perturbations = {}
    if counterfactual:
        try:
            perturbations = cf.load_records()
        except (FileNotFoundError, KeyError, yaml.YAMLError) as e:
            print(f"  [counterfactual] records unusable ({type(e).__name__}: {e})")
    for spec in queries:
        qid = spec.get("id")
        query = spec.get("query", "")
        if not query:
            continue
        t0 = time.perf_counter()
        try:
            recall_params: dict = {
                "query": query,
                "limit": limit,
                "expand_graph": expand_graph,
                "graph_rerank": graph_rerank,
                "rerank_alpha": rerank_alpha,
                "graph_top_k": graph_top_k,
                "graph_hops": graph_hops,
                # The adoption arm. It is a real parameter of the handler and
                # not a log, because the question — "does djev's ordering beat
                # qmd's own reranker" — can only be answered on the labelled
                # set, and a shadow row has no labels.
                "djev_rerank": djev_rerank,
                "djev_rerank_top": djev_rerank_top,
            }
            if demote_factor is not None:
                recall_params["demote_factor"] = demote_factor
            # The width goes to retrieval as a KEYWORD argument, never as a
            # `seed_top_k` key inside `recall_params`: `_vault_recall` is the
            # `vault_recall` MCP handler and its `params` dict is the client's
            # raw arguments, so a key put there is an undocumented tool
            # parameter the schema does not declare (#843 review). Keyword-only
            # keeps the property that matters here — the record's seeds are the
            # seeds retrieval actually used — while leaving the wire shape
            # exactly the schema's.
            result = _vault_recall(recall_params, seed_top_k=seed_top_k)
            err = ((result.get("error") or result.get("documents_error")) if isinstance(result, dict) else None)  # an outage is an error row, never a zero; facts survive one, so documents_error is read too
        except Exception as e:
            result = {"documents": [], "facts": []}
            err = f"{type(e).__name__}: {e}"
        latency_ms = (time.perf_counter() - t0) * 1000

        # Bounded by the knob, whose default IS `RECALL_SEED_TOP_K`, so both
        # this record and the recall call above carry production's width by
        # default and neither repeats the number. Until #843 this line said
        # `[:5]` while `_vault_recall` sliced the same extractor at 10 —
        # `entity_hit` is a union with these seeds first and largest, so the
        # eval called a miss what production served as a hit, on 13 of the 20
        # bench queries, and the artifact reported `matches_production_defaults:
        # true` because the conjunction never looked at the seed count.
        # `recall_seeds` is the one definition vault_recall uses too (#1486):
        # the lexical head at `seed_top_k`, plus the semantic seeds when that
        # switch is on — so the record carries exactly the seeds retrieval used.
        if _semantic_seed_k():
            seeds = _recall_seeds(query, seed_top_k)
        else:
            seeds = [e for e, _ in
                     (_extract_entities_from_query(query) or [])[:seed_top_k]]
        # Read the returned slots and score them, in this order: the metric is
        # computed from the SAME list `_score` was given, after retrieval, and it
        # has no path back into the scores. `report_dups=False` is the paired-off
        # arm of the metric itself, used by tests/test_eval_ci_reporting.py to
        # prove the stage moves nothing.
        scoring = _score(spec, _with_linked_notes(result, linked_notes), seeds=seeds,
                         dup_metrics=(_dup_metrics_for_paths(_doc_paths(result))
                                      if report_dups else None),
                         collapse_dups=collapse_dups)

        rec = {
            "id": qid,
            "query": query,
            "category": spec.get("category"),
            "seeds_extracted": seeds,
            "result_summary": {
                "n_docs": len(result.get("documents") or []),
                "n_facts": len(result.get("facts") or []),
                "n_graph_facts": len(result.get("graph_expanded_facts") or []),
                "n_neighbors": len(result.get("graph_neighbors_used") or []),
                # #1250: what the fact leg FAILED to read, and the first
                # failure's repr. `n_facts: 0` alone cannot say whether the
                # tree was empty, every read failed, or nothing matched — and
                # the six zeroed arms of 2026-09-18 proved a reader cannot tell
                # those apart after the fact. Older artifacts simply lack these
                # keys, which is why the guard in `fact_read_coverage` reads
                # `n_facts` and never these.
                "n_fact_reads_failed": int(result.get("n_fact_reads_failed") or 0),
                "fact_read_first_error": result.get("fact_read_first_error"),
                "doc_paths_top10": _doc_paths(result)[:10],
                "fact_entities_top10": _retrieval_entities(result)[:10],
                "neighbors": [
                    {"entity": n.get("entity"), "weight": n.get("weight")}
                    for n in (result.get("graph_neighbors_used") or [])[:5]
                ],
            },
            "expected": {
                "entities": spec.get("expect_entities") or [],
                "docs": spec.get("expect_docs") or [],
            },
            "scoring": scoring,
            "latency_ms": round(latency_ms, 1),
            "error": err,
        }
        if counterfactual:
            _attach_counterfactual(rec, spec, result, seeds, recall_params,
                                   perturbations.get(qid), seed_top_k=seed_top_k)
            # Float where scoreable, None where not — summarize averages over
            # the non-None values, which is how a query that cannot be pinned
            # stays out of pinned_rate's denominator instead of inflating it.
            cfx = rec.get("counterfactual") or {}
            if cfx:
                scoring["counterfactual_moved_rate"] = (
                    1.0 if cfx["counterfactual_moved"] else 0.0)
                pinned = cfx["counterfactual_pinned"]
                scoring["counterfactual_pinned_rate"] = (
                    None if pinned is None else (1.0 if pinned else 0.0))
            else:
                scoring["counterfactual_moved_rate"] = None
                scoring["counterfactual_pinned_rate"] = None
        _attach_paraphrase_arm(rec, spec, recall_params, linked_notes, seed_top_k=seed_top_k); rec = attach_djev_scan_arm(rec, result, cap=djev_scan); records.append(rec)  # #4702 pose B, then the record. One line so no `architecture/` line citation moves: the discipline #4050 set and #4285, #4297, #4033 and #4603 kept.
    return records


def _attach_counterfactual(rec: dict, spec: dict, result: dict, seeds: list[str],
                           recall_params: dict, perturbation: dict | None,
                           *,
                           seed_top_k: int = RECALL_SEED_TOP_K) -> None:
    """Run this query's perturbed twin through the SAME path and score both
    directions onto the record.

    Reusing `recall_params` with only `query` swapped is the whole point: the
    two arms must differ in the one constraint and nothing else, so any
    difference in the entity-level output is attributable to that constraint.
    `seed_top_k` is a parameter rather than a `recall_params` key — the dict is
    the MCP wire shape and the width is not in the `vault_recall` schema — and
    `run_eval` passes the same value it passed to the reference arm, so the
    variant's seed slice is bounded by it rather than by a width of its own: an
    arm cut to a different count from the arm retrieval seeded at makes
    `seed_moved` — the label #537 depends on — a comparison of two truncations
    instead of a comparison of two queries (#843).
    """
    if not perturbation:
        rec["counterfactual"] = None
        rec["counterfactual_error"] = "no perturbation record for this query id"
        return
    variant_query = perturbation.get("perturbed_query") or ""
    try:
        variant = _vault_recall({**recall_params, "query": variant_query},
                                seed_top_k=seed_top_k)
        variant_seeds = [
            e for e, _ in
            (_extract_entities_from_query(variant_query) or [])[:seed_top_k]]
        rec["counterfactual"] = cf.score_pair(perturbation, result, seeds,
                                              variant, variant_seeds)
        rec["counterfactual"]["seeds_variant"] = variant_seeds
    except Exception as e:
        # A variant that errored is not a retrieval failure; scoring it would
        # put a retriever bug report on a harness bug.
        rec["counterfactual"] = None
        rec["counterfactual_error"] = f"{type(e).__name__}: {e}"


#: ── #4404: where a returned slot path actually lives ────────────────────────
#: Retrieval answers with a path RELATIVE TO THE COLLECTION it came from
#: (`skills/foo/SKILL.md`, `backlog/12-some-finding.md`) — which is why the
#: scorer's own gold labels are written that way too — so the first segment picks
#: the root. Until #4404 this file knew exactly two roots, the vault and the code
#: checkout, and sent everything else to the checkout. That is wrong for every
#: deployed collection rooted in neither, and the case that mattered is `sessions`:
#: the episodic floor (#1485, ON in production via `config.yaml:2888`) returns
#: `sessions/<date>/<run>.md`, and that collection is rooted at
#: `~/lloyd-data/_pipeline/vault-derived/sessions` (278 transcripts measured
#: 2026-11-20) while `~/obsidian/sessions` EXISTS and holds 0 `.md` files (same
#: measurement). So every transcript the floor returned resolved to a file that is
#: not there, `_slot_text` returned None, and the slot was dropped into
#: `dup_slot_unreadable`: the nightly could not read one transcript of the leg it
#: scores, which is the same blindness #4404 is about, one layer down. The
#: comment here used to claim such a path "resolves against the code root";
#: `~/lloyd/sessions` does not exist either, so it resolved under neither root.
#:
#: Which collections exist, and where, is a fact about the DEPLOYMENT, so the map
#: is read from the index the run scores — the same source and for the same reason
#: `indexed_paths` above reads it for collection EXISTENCE (#1599: no config in
#: this repo is the deployment). A first segment that names no deployed
#: collection still falls through to the vault/code pair, which is what an
#: `app/x.py` keyword-leg path and any un-deployed name need.
_COLLECTION_ROOTS_CACHE: dict[str, dict[str, Path]] = {}


def collection_roots(index_path: Path | str | None = None) -> dict[str, Path]:
    """`{collection name: root}` for the collections THIS run's index serves.

    Keyed by `_norm`, the same normalisation a returned path is matched with, so
    `lloyd-architecture` and `lloyd_architecture` are one name here and in the
    scorer. Cached per index file because `_slot_text` runs once per returned slot
    (up to 20 slots per query per arm) and one sqlite open per slot would price
    the dup stage in file descriptors; the key is the path, so a pinned run naming
    its own snapshot through `doc_corpus.INDEX_PATH_ENV` never inherits the live
    index's map. An index that cannot be named or read yields `{}` — no roots, so
    nothing resolves by collection — and is NOT cached, so a daemon that comes up
    mid-run is not frozen out for the rest of the night.
    """
    path = doc_corpus.index_path_for(index_path)
    if path is None:
        return {}
    key = str(path)
    cached = _COLLECTION_ROOTS_CACHE.get(key)
    if cached is not None:
        return cached
    rows = doc_corpus.deployed_collections(path)
    if not rows:
        return {}
    roots: dict[str, Path] = {}
    for row in rows:
        name = _norm(str(row.get("name") or ""))
        raw = str(row.get("root") or "")
        if name and raw:
            roots.setdefault(name, Path(raw).expanduser())
    _COLLECTION_ROOTS_CACHE[key] = roots
    return roots


def _eval_corpus_root(path: str) -> tuple[Path, str] | None:
    """`(root, path relative to that root)` for one returned slot path, or None.

    A tuple, not a bare root: a collection root is joined with the path with the
    collection segment REMOVED (`sessions` + `2026-09-22/x.md`), while the vault
    and code roots are joined with the path as returned. Returning only a root is
    what made the old code wrong twice over — the joined path was right for a
    vault segment and nonsense for any collection that is not a vault directory.
    A path with no collection and no vault segment resolves against the code
    checkout, so the keyword leg's `app/x.py` still reads; a path that exists
    under none of them reads as unreadable, which is the honest answer — reading
    it as empty text instead would make an unreadable corpus measure as a
    twin-free one, the wrong finding to invent.
    """
    p = str(path or "").strip().lstrip("/")
    if not p:
        return None
    first = p.split("/")[0] if "/" in p else ""
    if first:
        root = collection_roots().get(_norm(first))
        if root is not None and root.is_dir():
            return root, p.split("/", 1)[1]
        if (VAULT_ROOT / first).is_dir():
            return VAULT_ROOT, p
    return LLOYD_CODE_ROOT, p


def _slot_text(path: str):
    """The text of one returned slot, or None when it cannot be read."""
    resolved = _eval_corpus_root(path)
    if resolved is None:
        return None
    root, rel = resolved
    try:
        return (root / rel).read_text(errors="replace")
    except OSError:
        return None


def _slot_metas(paths):
    """`(metas, texts)` for the slots whose file was readable, in slot order.

    An unreadable slot is dropped from the comparison and counted in
    `dup_slot_unreadable`, so a share always travels with the set it was divided
    over (`dup_slot_n`) rather than a denominator that includes notes nobody read.
    """
    metas, texts = [], []
    for p in (paths or []):
        t = _slot_text(p)
        if t is None:
            continue
        metas.append(_dup.slot_meta(p, t))
        texts.append(t)
    return metas, texts


def _slot_gold_matcher(gold_docs):
    """A predicate answering whether one SLOT *is* one of this query's gold docs.

    Slot identity is exact after `_norm` — the same normalisation `_doc_paths`
    dedupes on — while gold LABELS are substrings, which is exactly why the
    collapse arm must not use the substring rule as an identity test: a gold label
    of `memory-` is "satisfied" by every daily note in the run, so a cluster of
    unrelated dailies would be exempted from collapse on a substring accident.
    This answers "is this slot the gold document", which is what lets the arm
    collapse a cluster containing the gold note without ever deleting that note.
    """
    gold_norm = [_norm(g) for g in (gold_docs or []) if g]

    def is_gold(path: str) -> bool:
        np = _norm(path)
        if not np:
            return False
        for g in gold_norm:
            if np == g or np.endswith("/" + g) or ("/" + np).endswith("/" + g):
                return True
        return False
    return is_gold


def _dup_metrics_for_paths(paths):
    """Both slot metrics over one returned top-K.

    Report-only by construction: it is handed the slot PATHS, reads their text,
    and returns numbers. It never receives the ordering, the scores, or the list
    `_score` matches against; clustering is over the unordered set, so no
    reordering of the same slots moves these figures, and nothing in here can.
    """
    metas, texts = _slot_metas(paths)
    out = _dup.slot_metrics([m["path"] for m in metas], texts)
    out["dup_slot_unreadable"] = len(paths or []) - len(metas)
    return out


def _collapse_rescore(query_spec: dict, result: dict,
                      seeds: list[str] | None, base: dict) -> dict:
    """The paired ablation arm: re-score THIS query with one slot per
    near-duplicate cluster, at the same slot budget, gold identity kept.

    This is a re-run of the SAME scorer on a shortened document list, not a second
    scoring path: `_score` is called again on a copy of `result` whose `documents`
    holds only the kept slots, with the metric block and this arm switched off
    inside that call. So `doc_hit`, `rr_doc` and `ndcg10` below come from the
    identical expressions the baseline used, which is what makes the pair
    comparable — the only difference between the two numbers is which slots were
    in the list.

    Three properties the arm cannot violate, each pinned by
    `tests/test_eval_dup_collapse_arm.py`:
      * `n_slots_out <= n_slots_in`, reported as `slots_freed` and
        `budget_raised`. One slot per cluster never invents a slot, and the freed
        slots stay empty rather than refilling from a corpus pool — refilling is a
        different experiment, one that would change which document the query could
        have hit at all instead of which slot it was served in.
      * a gold slot is never dropped. `gold_slots_in`/`gold_slots_kept` and
        `gold_survived` report it on every query, and where the gold note is the
        OLDER twin the older twin is the survivor: an arm that collapsed gold into
        its newer twin would score a loss that is an artefact of the collapse and
        would be measuring the scorer, not the retrieval.
      * `dup_slot_share_after` is recomputed on the collapsed set and comes out
        0.0. That is the arm's own post-condition, reported rather than assumed.
    """
    paths = _doc_paths(result)
    metas, texts = _slot_metas(paths)
    if len(metas) < 2:
        # Nothing measured, said plainly: no scores, no freed slots. Gold identity
        # is trivially intact because nothing was dropped, so `gold_survived` is
        # reported True here rather than absent — every record of this arm answers
        # the gold question, and a reader never has to infer it from a missing key.
        return {"ran": False, "reason": "fewer than two readable slots",
                "n_slots_in": len(paths), "n_slots_out": len(paths),
                "slots_freed": 0, "gold_slots_in": 0, "gold_slots_kept": 0,
                "gold_survived": True, "dup_collapse_error": None}
    err = None
    is_gold = _slot_gold_matcher(query_spec.get("expect_docs"))
    try:
        res = _dup.collapse_slots([m["path"] for m in metas], metas,
                                  _dup.pairwise_sims(texts), is_gold)
        kept, gold_survived = list(res.paths), bool(res.gold_survived)
    except Exception as e:                                    # noqa: BLE001 — arm optional
        err, kept, gold_survived = f"{type(e).__name__}: {e}", paths, True
    keep = set(kept)
    collapsed = dict(result)
    collapsed["documents"] = [d for d in (result.get("documents") or [])
                              if str(d.get("path", "")) in keep]
    inner = _score(query_spec, collapsed, seeds=seeds)        # metric block + arm off
    after_paths = [str(d.get("path", "")) for d in collapsed["documents"]]
    after = _dup_metrics_for_paths(after_paths)
    return {
        "ran": True,
        "doc_hit": inner["doc_hit"], "rr_doc": inner["rr_doc"],
        "ndcg10": inner["ndcg10"], "doc_recall": inner["doc_recall"],
        "first_doc_rank": inner["first_doc_rank"],
        "entity_hit": inner["entity_hit"], "entity_recall": inner["entity_recall"],
        "fact_entity_recall": inner["fact_entity_recall"],
        "dup_slot_share_after": after["dup_slot_share"],
        "n_slots_in": len(paths), "n_slots_out": len(kept),
        "slots_freed": len(paths) - len(kept),
        "budget_raised": len(kept) > len(paths),
        "gold_slots_in": sum(1 for p in paths if is_gold(p)),
        "gold_slots_kept": sum(1 for p in kept if is_gold(p)),
        "gold_survived": gold_survived,
        "baseline": {"doc_hit": base["doc_hit"], "rr_doc": base["rr_doc"],
                     "ndcg10": base["ndcg10"], "doc_recall": base["doc_recall"],
                     "entity_hit": base["entity_hit"],
                     "entity_recall": base["entity_recall"],
                     "dup_slot_share": base["dup_slot_share"]},
        "dup_collapse_error": err,
    }


# The scored metrics and how each one's run-to-run uncertainty is
# estimated (#696, plus #2271's two shares and #2621's four leg rates).
# A hit/miss rate is a binomial proportion and takes the
# closed-form Wilson interval; the rest are means of a per-query value
# that is not a count of successes — an mrr_doc of 0.447 is not "8.9 of 20" —
# so their interval comes from resampling the run's own per-query vector. The
# per-query values are already persisted (`records[].scoring`), so this adds
# arithmetic and nothing to collect.
CI_METRICS = {
    "entity_hit_rate": ("entity_hit", "wilson"),
    # The same denominator, the narrower numerator: only the hits a fact, a
    # graph-expanded fact or a graph neighbour carried. It exists because
    # `entity_hit_rate` alone is satisfiable by the query's own extracted seeds
    # (#1548), so a reader who takes it as "what retrieval returned" is reading the
    # seed extractor. Trend THIS one for retrieval quality; the gap between the two
    # is the seed-carried share, and it is reported, not hidden.
    "entity_hit_rate_retrieval_carried": ("entity_hit_retrieval_carried", "wilson"),
    # ── one rate per entity leg (#2621) ── each counts the gold-bearing queries THAT
    # LEG ALONE satisfies, read off the same `scoring.entity_legs` attribution the
    # record already carries (`_leg_entity_hit`), so a record's mark and the published
    # rate are one block of bytes read twice and cannot disagree. The scoring field is
    # `None` on purpose: no per-query boolean backs these rates — `_leg_hit` goes to
    # the attribution instead of to `scoring[<field>]`, and naming a field here would
    # advertise a key no artifact has ever carried.
    **{rate: (None, "wilson") for rate in ENTITY_LEG_RATES},
    "doc_hit_rate": ("doc_hit", "wilson"),
    "entity_recall_avg": ("entity_recall", "bootstrap"),
    "doc_recall_avg": ("doc_recall", "bootstrap"),
    "mrr_doc": ("rr_doc", "bootstrap"),
    "ndcg10": ("ndcg10", "bootstrap"),
    "fact_entity_recall_avg": ("fact_entity_recall", "bootstrap"),
    # ── the two duplicate-slot shares (#2271) ── means of a per-query fraction
    # (a share of returned SLOTS, not a per-query hit/miss), so they take the same
    # bootstrap interval as `mrr_doc` and `ndcg10` rather than the Wilson form the
    # hit rates use: a 0.15 share is not "15 of 100 successes". Each per-query
    # value also travels with `dup_slot_n` — the number of returned slots that were
    # actually readable and therefore comparable — so a share of nothing never
    # reads as a clean 0.0. Report-only: see tests/test_eval_ci_reporting.py.
    "dup_slot_share": ("dup_slot_share", "bootstrap"),
    "superseded_slot_share": ("superseded_slot_share", "bootstrap"),
}


#: Every scoreable rate, each with the gold list that makes a query countable on
#: its leg (#1663, adopting option (b) of #1600's ruling; #2621's four per-entity-leg
#: rates join it under the SAME entity-gold rule, because a query that names no gold
#: entity asks nothing of a leg as much as it asks nothing of `entity_hit`).
#: A query with an empty
#: `expect_entities` asks NOTHING of the entity leg, yet `_score` records
#: `entity_hit: bool([])` = False for it, and a query with an empty `expect_docs`
#: scores `rr_doc`/`ndcg10` as 0.0 (`_ndcg_at_k` returns 0.0 on empty gold) — while
#: a RECALL for the same query comes back None (`:501-502`) and leaves its own
#: average. One leg, two populations: on nightly-20260928 `entity_hit_rate` read
#: 0.488 over all 86 queries and 0.636 over the 66 carrying entity gold, `doc_hit_rate`
#: 0.616 over 86 against 0.671 over 79, `mrr_doc` 0.305 against 0.332 and `ndcg10`
#: 0.360 against 0.392. From that commit those five rates follow the recalls, because
#: a query the corpus never asked is a measurement of the LABEL set, not of
#: retrieval. `ci95[<metric>].n` is the gold-bearing subset, so the denominator
#: travels with the number instead of having to be re-derived by hand.
#:
#: The `<metric>_gold_bearing` companions #1600 shipped are REMOVED here rather than
#: kept beside the re-based headline: after the re-base they are the same number
#: under a second name, and the artifact and the page carry one number per leg.
#: The dated re-base is booked in `skills/retrieval-eval/SKILL.md`, because
#: `scripts/eval_trend_stats.py` joins nights by `records[].id` and a denominator
#: change on an unchanged corpus is invisible to it.
GOLD_BEARING_LEGS = {
    "entity_hit_rate": "entities",
    # Same gold list, narrower numerator (#1548) — so both entity rates divide over
    # the entity leg's n, and a reader can multiply either back out.
    "entity_hit_rate_retrieval_carried": "entities",
    # Each per-leg rate (#2621) divides over the SAME entity-gold subset as
    # `entity_hit_rate` does — a query with no gold entity is not a measurement of any
    # leg — which is what lets `k/n` be multiplied back out against any of the six
    # entity rates now in `summary.overall` (the headline, #1548's retrieval-carried
    # reading, and one per leg) and mean one population every time.
    **{rate: "entities" for rate in ENTITY_LEG_RATES},
    "doc_hit_rate": "docs",
    # #1663 extends #1600's ruling to the two rank-based doc legs, which share
    # `doc_hit_rate`'s and `doc_recall_avg`'s population.
    "mrr_doc": "docs",
    "ndcg10": "docs",
}

#: The rates that score a query as a hit or a miss, as opposed to averaging the
#: per-query score the scorer wrote. `_metric_value` branches on this. The four
#: per-entity-leg rates (#2621) are in it because each scores one query as carried by
#: that leg or not, and out of it for no other reason they are not `scoring` keys.
HIT_RATE_METRICS = ("entity_hit_rate", "entity_hit_rate_retrieval_carried",
                    "doc_hit_rate", *ENTITY_LEG_RATES)


def _leg_hit(rec: dict, metric: str) -> bool | None:
    """This query's hit on one hit leg, asked the SAME way the published rate
    asks it.

    The rate and its interval are one numerator over one denominator, so both go
    through here rather than through two comprehensions that can drift apart.
    `entity_hit_rate_retrieval_carried` keeps #1548's fallback through
    `scoring.entity_legs`, so an artifact predating that field reads as not-carried
    in the rate and in the interval alike — never one way in one and the other way
    in the other.

    `None` is the third state, and only the per-leg rates (#2621) ever return it: the
    record carries no `entity_legs` attribution at all, so this leg was never measured
    for this query and the query leaves the denominator (`_metric_value`), the
    interval's `n` and the rate together. A two-valued reader cannot express that,
    which is why the per-leg rates would otherwise print 0.000 for a corpus they could
    not read — the exact confusion `drift unknown, never read as 0` already forbids on
    the drift term beside them.
    """
    if metric == "entity_hit_rate_retrieval_carried":
        return _retrieval_entity_hit(rec)
    if metric in ENTITY_LEG_RATES:
        return _leg_entity_hit(rec, ENTITY_LEG_RATES[metric])
    return bool((rec.get("scoring") or {}).get(CI_METRICS[metric][0]))


def _counts_on_leg(rec: dict, metric: str) -> bool:
    """Does this artifact state that `rec` carries gold for `metric`'s leg?

    An ABSENT `expected` block is not an empty gold set. `summarize` runs over
    baselines written before the block existed, over the automod baseline arm, and
    over synthetic fixtures that never carried one; a missing input cannot license
    dropping the query, so such a record stays in the denominator exactly as it
    always did. A block that is PRESENT and names no label for the leg is the
    artifact saying this query asked nothing of that leg — that is the query that
    leaves. Every nightly record has carried `expected` since at least
    nightly-20260925, so on real traffic the two cases never trade places.
    """
    leg = GOLD_BEARING_LEGS.get(metric)
    if leg is None:
        return True
    expected = rec.get("expected")
    if not isinstance(expected, dict):
        return True
    return bool(expected.get(leg))


def _metric_value(rec: dict, metric: str):
    """One record's contribution to `metric`, or None when it does not count.

    THE reader of a per-query value: the headline rate in `summarize` and the
    interval plus `n` in `confidence_intervals` both go through here, so a rate and
    its denominator cannot be computed over two different query sets. That
    divergence was the whole #1600 finding — one numerator, two denominators, only
    one of them published — and two code paths reading the same metric is how it
    stayed alive.
    """
    if not _counts_on_leg(rec, metric):
        return None
    if metric in HIT_RATE_METRICS:
        hit = _leg_hit(rec, metric)
        # Only #2621's per-leg rates ever answer None, and it means "this artifact
        # never attributed this query" — the query then leaves the rate, its interval
        # and its n together, which is what makes an old baseline read as unmeasured
        # rather than as a 0.000 hit rate.
        return None if hit is None else (1.0 if hit else 0.0)
    return (rec.get("scoring") or {}).get(CI_METRICS[metric][0])


def metric_series(records: list[dict], metric: str) -> list:
    """Every record's value for `metric`, with a non-counting query as None.

    `avg()` and `confidence_intervals` both drop None, so handing this one list to
    both is what keeps a rate, its interval and its `n` on the same population. A
    leg no query counts on comes back all-None, which is what makes the rate null
    rather than 0.0 — the absence of a measurement is not a measured zero.
    """
    return [_metric_value(r, metric) for r in records]


def confidence_intervals(records: list[dict], *,
                         n_resamples: int = evstats.N_RESAMPLES,
                         seed: int = evstats.SEED) -> dict:
    """The 95 % interval beside every metric in `CI_METRICS`.

    Entry shape: ``{"ci": [lo, hi], "n": int, "kind": "wilson"|"bootstrap"}``,
    plus `k` (the hit count) on every `wilson` metric — the hit rates, which since
    #2621 include the four per-entity-leg rates. Every entry carries its own `n`
    because a 20-query run is not one denominator: `fact_entity_recall_avg` is
    scored only where the corpus HAS the entity row, and a query whose expectation
    list is empty scores None for a recall (#541) and leaves that metric's average.
    Since #1663 those five scored rates leave it the same way, through the one reader
    `metric_series` — so `ci95[<rate>].n` IS the population that rate divided, and a
    reader can check a headline against its own interval instead of re-deriving a
    denominator by hand, which is the instrument #1600 had to fall back to.
    Averaging over 4 of 20 and reporting an interval over 20 would be the
    zero-denominator failure in a new costume.

    `ci` is `[null, null]` — not `[0, 0]`, not `[1, 1]` — when there is nothing
    to bound: a `NaN` is not valid JSON and a baseline artifact has to stay
    parseable, so the empty case serialises as nulls and the printer says
    "no verdict". A one-query run gets nulls for the same reason: a percentile
    bootstrap on a single value reports that value back with zero width, which
    is not an interval.

    This is a WITHIN-run interval (how precisely this run measured this corpus).
    It is deliberately NOT the night-over-night interval — the nightly corpus is
    not pinned between runs, so a night-to-night comparison is unpaired and needs
    the wider `independent_bootstrap_ci` over the two runs' vectors, which
    `scripts/eval_trend_stats.py` owns. Quoting this block as if it bounded a
    delta between two nights is the misuse clause 5 of #696 names out loud.
    """
    out: dict = {}
    for metric, (_field, method) in CI_METRICS.items():
        # `metric_series`, not `records[].scoring[field]`: the interval has to be
        # resampled over exactly the queries the headline averaged, or `n` and the
        # number it bounds are two measurements of two different runs of the same
        # corpus. `entity_hit_rate_retrieval_carried` in particular cannot be read
        # off `scoring` at all — it is `entity_hit AND a retrieval-side carrier`
        # (#1548), so the old direct field read silently bounded `entity_hit`.
        vals = metric_series(records, metric)
        known = [v for v in vals if v is not None]
        if method == "wilson":
            n = len(known)
            if n == 0:
                out[metric] = {"ci": [None, None], "n": 0, "k": 0, "kind": "wilson"}
                continue
            k = sum(1 for v in known if v)
            lo, hi = evstats.wilson_ci(k, n)
            out[metric] = {"ci": [round(lo, 4), round(hi, 4)], "n": n, "k": k,
                           "kind": "wilson"}
        else:
            res = evstats.bootstrap_mean_ci(known, n_resamples=n_resamples, seed=seed)
            out[metric] = {
                "ci": ([None, None] if res["lo"] is None
                       else [round(res["lo"], 4), round(res["hi"], 4)]),
                "n": res["n"], "kind": "bootstrap",
            }
    out["params"] = {"confidence": 0.95, "n_resamples": n_resamples, "seed": seed}
    return out


def _fmt_ci(metric: str, overall: dict) -> str:
    """The interval suffix for one printed metric line: ` [0.300,0.701] n=20`.

    A zero or absent denominator prints `[no verdict]`, never a rate and never a
    bracket — that is the same rule `METRIC_NAN_POLICY` already applies to the
    stored value, extended to the printed line so a reader cannot take "0.00" of
    an unscored metric for a measured zero (#1260 fixed the fact metric's side of
    this in the artifact; this is its side of the page).
    """
    entry = (overall.get("ci95") or {}).get(metric)
    if not isinstance(entry, dict):
        return "  [no interval] n=?"
    n = entry.get("n") or 0
    ci = entry.get("ci")
    if n <= 0 or not ci or any(b is None for b in ci):
        return f"  [no verdict] n={n}"
    return f"  [{ci[0]:.3f},{ci[1]:.3f}] n={n}"


#: How many `query -> label` pairs the printed line names before pointing at the
#: artifact for the rest. Three: a nightly whose corpus is badly broken would
#: otherwise bury the rest of the summary in a hundred-character line, and the
#: complete list is in `summary.overall.gold_doc_unreturnable` either way.
GOLD_DOC_PRINT_PAIRS = 3


def gold_doc_line(overall: dict) -> str:
    """#1599's line: the gold doc labels no deployed collection can return.

      gold_docs           unreturnable=5 of 14 deployed collections: harness-system-prompt-frozen -> lloyd-architecture/harness.md, ...

    Directly under the interval block, because it is the other half of why the
    document leg is the number it is: `ci95[<metric>].n` says which queries the leg
    was divided over (#1663 folded in what #1600 published as a companion line), and
    this says which of its gold could never have been found. Three states print here
    and are never conflated — a nonzero list is a FINDING about the corpus, an empty
    one is the check having run and passed against the count it checked, and `None` is
    that the check could not run at all. The third prints in the interval block's own
    `no verdict` words for the reason `_fmt_ci` gives: "the index would not open" and
    "every label is returnable" look identical if the unknown collapses to 0.
    """
    unret = overall.get("gold_doc_unreturnable")
    n_coll = overall.get("gold_doc_collections")
    if unret is None:
        return (f"  {'gold_docs':<20}unreturnable=null [no verdict] "
                "(no deployed collection list readable, so nothing was checked)")
    if not unret:
        return (f"  {'gold_docs':<20}unreturnable=0"
                f" (every gold doc label sits in one of {n_coll} deployed collections)")
    named = ", ".join(f"{u['query']} -> {u['label']}" for u in unret[:GOLD_DOC_PRINT_PAIRS])
    rest = (f", +{len(unret) - GOLD_DOC_PRINT_PAIRS} more in "
            f"summary.overall.gold_doc_unreturnable"
            if len(unret) > GOLD_DOC_PRINT_PAIRS else "")
    # The count of collections travels with the count of findings: the finding is a
    # claim about a deployment, and a reader cannot weigh 5 findings without knowing
    # how big the deployment they were checked against is.
    return (f"  {'gold_docs':<20}unreturnable={len(unret)} label(s) checked against "
            f"{n_coll} deployed collection{'' if n_coll == 1 else 's'}: {named}{rest}")


#: Which metrics have no gold-side ceiling, and why. Mirrors
#: `UNMEASURED_METRICS` in `eval/label_agreement_ceiling.py`; restated here as the
#: reporter's reason string so every metric gets a reason even when the artifact is
#: absent and nothing can be imported from it.
CEILING_UNMEASURED = {"fact_entity_recall_avg":
                      "the second labeler labels entities and document paths, not "
                      "fact rows, so no gold-side surrogate exists for the fact leg"}

#: The `ceiling_notes` slot that carries the ceiling's own provenance problem, as
#: opposed to the per-metric slots that carry a withheld ratio. Not a metric name,
#: so the printed per-metric line can never pick it up by accident.
MENU_BUILDER_NOTE = "menu_builder"


def _artifact_age_days(ran_at: object, now: datetime | None = None) -> int | None:
    """Whole days between the ceiling artifact's `ran_at` and this run's clock.

    `None` when the artifact states no usable timestamp — a field that cannot be
    derived is reported as unmeasured, never as 0 (which would claim a divisor
    minted this second) and never by raising (a reporter that dies because the
    instrument it annotates is malformed takes the retrieval metric down with it,
    which is the standing reason every ceiling read here is a `reason` string).

    Clamped at zero, so an artifact stamped ahead of this run's clock — clock skew
    between the labeler run and the nightly — reads as brand new rather than as a
    negative age, which no reader could tell apart from a subtraction bug.
    """
    if not isinstance(ran_at, str) or not ran_at.strip():
        return None
    try:
        ran = datetime.fromisoformat(ran_at.strip())
    except ValueError:
        return None
    if ran.tzinfo is None:
        # A naive stamp in a machine-facing payload is read as UTC by every later
        # reader, so it is read as UTC here too rather than as local time.
        ran = ran.replace(tzinfo=timezone.utc)
    stamp = now if now is not None else datetime.now(timezone.utc)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return max(0, (stamp - ran).days)


def ceiling_context(queries: list[dict], *, scored_ids: list[str] | None = None,
                    now: datetime | None = None, records: list[dict] | None = None) -> dict:
    """Read the label-agreement artifact and turn it into `summary.overall` fields.

    `scored_ids` must be the ids THIS run scored. The ceiling is re-averaged over
    exactly those queries, because a ratio is only meaningful when both halves are
    over the same experiment: `--limit 3` scores three queries, and dividing a
    three-query hit rate by an eighty-one-query ceiling produces a number that looks
    like a position on a scale and is nothing of the kind. `None` means the whole
    corpus, which is what the nightly does.

    The returned dict always carries these keys, whatever it finds:
      `label_agreement`        {"entity_label_agreement", "doc_label_agreement",
                                "labeler", "artifact", "reason"?}
      `ceiling`                {"kind", per-metric values, "reason"?} plus the
                               artifact's identity: `artifact`, `ran_at`, `labeler`,
                               `menu_builder` (the builder name the artifact records,
                               or null when it predates the key) and
                               `artifact_age_days` (whole days since it ran, or null
                               when its timestamp cannot be read)
      `<metric>_normalized`    score / ceiling over `ceiling_population` (#4285), or null
      `<metric>_ceiling_kind`  which kind of ceiling that divisor was, or null

    Four states it distinguishes, because the whole subject of the field is that an
    absent or stale ceiling must not read as a measured one: no artifact; an artifact
    written by a stub labeler; an artifact whose `labels_sha256` no longer matches
    the corpus (commit `9b028e9` re-pointed 22 gold entity names under an unchanged
    id set, which the McNemar join on query ids cannot see); and an artifact whose
    stored agreement does not recompute from its own contents. Each arrives as
    `ceiling: null` plus a `reason` naming the state — never as a dropped key
    (invisible to the next reader) and never as a 0.0 (a measured floor that was
    never measured).

    The two ceilings in this file are different instruments and the normalized value
    names which one it divided by: `anchorless_query_count` bounds a query the seeds
    cannot anchor, which no retriever can hit, while `gold_label_surrogate` bounds
    what any answer agreeing with an independent labeller can score on these gold
    labels. A query can be anchorable and still be label-noise; conflating the two
    would let a seed defect excuse a label defect.

    The import is deliberately inside the function: a nightly must still emit its raw
    numbers if the labeler module is broken, and a reporter that dies because the
    instrument it annotates is unreadable would take the retrieval metric down with
    it. That failure is a `reason` string, not a traceback.
    """
    try:
        import eval.label_agreement_ceiling as lac
    except Exception as exc:
        return _ceiling_absent_fields(f"labeler module unavailable: {exc}")
    try:
        art = lac.load_artifact(expect_labels_sha256=lac.labels_sha256(queries))
    except lac.ArtifactRefused as refused:
        return _ceiling_absent_fields(str(refused))
    except Exception as exc:
        return _ceiling_absent_fields(f"label-agreement artifact unreadable: {exc}")

    # Recompute rather than read the stored block, and over THIS run's scored ids. The
    # stored `ceiling` is the corpus-wide one; a run that scored a subset must not
    # divide by it, and recomputing through `lac.ceiling` costs one pass over rows
    # already in memory.
    ceil = lac.ceiling(art, ids=scored_ids) if scored_ids is not None else art["ceiling"]
    # The same helper the labeler's own `--print` reads, so the page and the emitted
    # block can never disagree about which readings exist (#1938). It returns the
    # stored block as recorded and fills ONLY the keys an artifact predates — every
    # artifact written before #1823, which is every artifact on disk as of
    # 2026-09-30, lacks the four offered-only keys, and a raw `art["agreement"][key]`
    # raises KeyError there. Filling by recomputation is the same measurement, not a
    # new one: `agreement()` is deterministic over the stored rows with no engine call.
    agree = lac._agreement_for_print(art)
    fields: dict = {
        "label_agreement": {
            "entity_label_agreement": agree["entity_label_agreement"],
            "doc_label_agreement": agree["doc_label_agreement"],
            # The offered-only reading beside the all-gold one (#1938). The block has
            # always carried the offered-only DENOMINATOR (`*_labels_offered`) without
            # its rate or numerator, so a reader of `summary.overall.label_agreement`
            # could not tell which of the two readings any printed rate was — the
            # reading #1823 clause 4 exists to make impossible. `entity_label_agreement`
            # above stays the #654 veto figure; these two pairs are diagnostic.
            "entity_label_agreement_when_offered":
                agree["entity_label_agreement_when_offered"],
            "entity_labels_agreed_when_offered":
                agree["entity_labels_agreed_when_offered"],
            "doc_label_agreement_when_offered":
                agree["doc_label_agreement_when_offered"],
            "doc_labels_agreed_when_offered":
                agree["doc_labels_agreed_when_offered"],
            "entity_labels": agree["entity_labels"],
            "entity_labels_agreed": agree["entity_labels_agreed"],
            "entity_labels_offered": agree["entity_labels_offered"],
            "doc_labels": agree["doc_labels"],
            "doc_labels_agreed": agree["doc_labels_agreed"],
            "doc_labels_offered": agree["doc_labels_offered"],
            "labeler": art["labeler"],
            "artifact": art["_path"],
            "labels_sha256": art["corpus"]["labels_sha256"],
            # Named inline so a sub-0.80 agreement cannot be read without the labels
            # that caused it. The full per-query record lives in the artifact.
            "entity_disagreements": [f"{d['id']} gold={d['gold']}"
                                     for d in agree["disagreements"]["entity"]],
            "doc_disagreements": [f"{d['id']} gold={d['gold']}"
                                  for d in agree["disagreements"]["doc"]],
        },
        "ceiling": {"kind": ceil["kind"], "artifact": art["_path"],
                    "ran_at": art["ran_at"], "labeler": art["labeler"],
                    # Which instrument made this divisor, and how stale it is (#2485).
                    # The artifact has carried `menu_builder` since #1937 and the page
                    # prints it, but the emitted block never did, so reading the state
                    # of the ceiling meant re-opening the artifact — four tool calls
                    # (`--print`, a `json.load` for the key set, `date` arithmetic on
                    # `ran_at`) per triage. `None` here is a real reading, not an
                    # absence of one: it is the same fact the printer puts as
                    # "unrecorded — this artifact predates the key". The two are told
                    # apart by the note beside it, never by a guess.
                    "menu_builder": art.get("menu_builder"),
                    "artifact_age_days": _artifact_age_days(art.get("ran_at"), now),
                    "n": ceil["n"], "excluded": ceil["excluded"],
                    "unmeasured": ceil["unmeasured"],
                    **{m: v for m, v in ceil["values"].items()}},
    }
    if "menu_builder" not in art:
        # The standing #654 veto has to say what would retire it. `--engine djev` is
        # named because that is the engine the one artifact on disk was labelled by
        # and the branch that resolves today with no flag and no config edit;
        # `--engine secondary` refuses while `secondary_enabled` is false, so naming
        # it here would hand the next reader a command that cannot run.
        fields.setdefault("ceiling_notes", {})[MENU_BUILDER_NOTE] = (
            "the menu builder behind this ceiling is unverified: the artifact "
            "predates the `menu_builder` key, so its divisor cannot be attributed to "
            f"a builder and cannot be checked for comparability against a ceiling "
            f"made by {lac.MENU_BUILDER}; regenerate the artifact with "
            "`cd ~/lloyd && .venvs/lloyd/bin/python eval/label_agreement_ceiling.py "
            "--engine djev` — which re-bases every `*_normalized` value in the trend "
            "window, so it is a decision, not a re-run")
    for metric in CI_METRICS:
        fields[f"{metric}_normalized"] = None
        fields[f"{metric}_ceiling_kind"] = (
            ceil["kind"] if ceil["values"].get(metric) is not None else None)
    return attach_ceiling_population(attach_below_veto(fields), art, records, scored_ids)


def _ceiling_absent_fields(reason: str) -> dict:
    """The null-and-explain shape, used for every state with no usable ceiling."""
    fields: dict = {
        "label_agreement": {"entity_label_agreement": None,
                            "doc_label_agreement": None, "labeler": None,
                            "artifact": None, "reason": reason}, "ceiling_population": None,
        "ceiling": {"kind": None, "reason": reason, "remediation": lac.ceiling_remediation()},
    }
    for metric in CI_METRICS:
        fields[f"{metric}_normalized"] = None
        fields[f"{metric}_ceiling_kind"] = None
    return attach_below_veto(fields)


#: Key of the gold-label fingerprint in a baseline artifact (#1637). Spelled here
#: and asserted equal to `scripts/eval_trend_stats.py`'s copy in
#: `tests/test_eval_label_agreement.py`: the audit must stay runnable without the
#: retrieval stack, so the two sides share the name by contract, not by import.
GOLD_LABELS_KEY = "labels_sha256"


def gold_label_fingerprint(queries: list[dict], scored_ids: list[str]) -> str | None:
    """The #1637 gold-label fingerprint: `labels_sha256` over the SCORED queries.

    Written into every baseline that has gold, whether or not a label-agreement
    artifact exists. The one fingerprint that existed before this was the
    `expect_labels_sha256` argument of `load_artifact`, which guards the ceiling
    DIVISOR — so with no artifact on disk (production's state until #1655's run) it
    could never fire, and `9b028e9`'s 22 re-pointed entity names stayed invisible to
    a trend audit that joins two nights on `records[].id`. This value needs no
    engine, no second labelling and no artifact: it is a hash of the query file.

    Restricted to `scored_ids`, not the whole corpus, because that is the set the
    trend audit can join: a stamp over 87 queries while the run scored 20 of them
    would move when a query nobody scored moved, and then refuse a pair whose gold
    really did not change. Sorting by id makes it order-independent, which is what
    makes a reordered file and a moved label distinguishable — #1354's append at the
    end of the file must not read as a moved benchmark.

    None when no scored query carries a gold label: `labels_sha256([])` is a constant
    equal for every unlabelled corpus, so recording it would stamp "no gold exists"
    with an instrument that cannot disagree with anything, and clause 3's
    "no fingerprint" leg would have no way to tell an unlabelled corpus from a
    labelled one.
    """
    wanted = set(scored_ids)
    labelled = [q for q in queries
                if isinstance(q, dict) and q.get("id") in wanted
                and any(q.get(k) for k in ("expect_entities", "expect_facts",
                                           "expect_sources", "expect_docs"))]
    if not labelled:
        return None
    return lac.labels_sha256(sorted(labelled, key=lambda q: str(q["id"])))


#: Key of the query-text witness (#1852). `scripts/eval_trend_stats.py` restates it
#: for the same reason it restates `GOLD_LABELS_KEY`: no shared import.
QUESTIONS_KEY = "questions_sha256"


def question_text_fingerprint(records: list[dict]) -> str | None:
    """The #1852 query-text witness: a hash over `[id, query]` of the scored records.

    `labels_sha256` is deliberately a hash of the LABELS — it is the ceiling
    artifact's identity, so widening it to the question text would null every
    ceiling on a typo fix. But that leaves a re-worded question invisible: the id
    is unchanged so the join that announces a corpus re-base stays silent, and the
    gold is unchanged so the #1637 guard stays silent. This is the second witness,
    stamped beside the first and never folded into it. Order-independent (sorted by
    id), over the records this run scored, and None when no record carries text —
    a constant hash of nothing cannot disagree with anything.
    """
    pairs = sorted([str(r.get("id")), r.get("query")] for r in records
                   if isinstance(r, dict) and r.get("id") is not None
                   and isinstance(r.get("query"), str))
    if not pairs:
        return None
    return hashlib.sha256(json.dumps(pairs, sort_keys=True).encode()).hexdigest()[:16]


#: The head of the `ceiling_notes` reason for a ratio withheld because its two halves
#: were divided over different query sets (#2014). Named so the page and the tests
#: match the class, not a sentence.
POPULATION_MISMATCH = "population mismatch"


def _normalize_against_ceiling(fields: dict, overall: dict) -> None:
    """Fill `<metric>_normalized = score / ceiling` for each metric that has a
    ceiling, once the raw aggregates exist. Mutates `fields` in place.

    A ceiling of exactly 0.0 leaves the value null with a note beside it: it means no
    answer at all could satisfy these gold labels, so the ratio is 0/0 and a printed
    0.0 would claim a scored position where there is a division by nothing.

    Both halves are the matched pair in `fields["ceiling_population"]` when it exists (#4285,
    `_matched_halves`), else the full ones; differing n's still null it (#2014, below).
    """
    full_ceil, full_overall = fields.get("ceiling") or {}, overall
    for metric in CI_METRICS:
        ceil, overall = _matched_halves(full_ceil, full_overall, fields, metric)
        cap, score = ceil.get(metric), overall.get(metric)
        if cap is None or score is None:
            _explain_null_ratio(fields, metric, ceil, cap, score)
            continue
        # The kind travels with the ratio it describes — set here, not by the caller,
        # so no path yields a ratio whose divisor kind is unknown: seed-side and
        # gold-side ceilings bound different failures, the ambiguity this field removes.
        fields[f"{metric}_ceiling_kind"] = ceil.get("kind")
        if not cap:
            fields.setdefault("ceiling_notes", {})[metric] = (
                "ceiling is 0.0; score/ceiling undefined")
            continue
        # The population guard (#2014). The score divides over every gold-bearing
        # query the run scored; the ceiling drops each query whose gold was never
        # offered to the second labeler (`ceiling.excluded`), which the `ids=` alignment
        # in `ceiling_context` does not undo. On the 2026-10-01 nightly that was 66 vs
        # 53 for entity_hit_rate, and the printed 1.2799 was the population gap, not
        # retrieval above its ceiling. A ratio is emitted only when both halves say
        # they divided over the same number of queries; a ceiling with no `n` block
        # (a hand-built one) makes no population claim to compare.
        score_n = ((overall.get("ci95") or {}).get(metric) or {}).get("n")
        ceil_n = (ceil.get("n") or {}).get(metric) if "n" in ceil else None
        if "n" in ceil and (score_n is None or ceil_n is None or score_n != ceil_n):
            fields[f"{metric}_normalized"] = None
            fields.setdefault("ceiling_notes", {})[metric] = (
                f"{POPULATION_MISMATCH}: score over n={score_n} queries, ceiling over "
                f"n={ceil_n}; score/ceiling is not a position on one scale")
            continue
        _publish_ratio_and_breach(fields, metric, score, cap)


def cf_pair_audit_fields() -> tuple[dict, str | None]:
    """The #2358 pair: how many frozen swap pairs the live alias table no longer
    verifies, and the denominator they are read against.

    Returns (the two `summary.overall` fields, a note or None). This is the nightly
    caller `counterfactual.py` documented `--verify` as NOT having: the 14 pairs
    that quietly stopped being fair in August were invisible to every automated
    surface for 12 days, and the mechanism — a kg rebuild pruning a canonical the
    frozen plan names — recurs with every rebuild.

    The audit is `cf.sibling_audit()`, the same function the `--verify` CLI branch
    reads, over `app.kg_store.store().aliases.all_lower()`. Neither side opens
    `kg.sqlite` itself, and neither can now report a different count from the other.

    Reported, never enforced, which is what the ruling that authorised this caller
    (#2187 owed entry 2, 2026-10-07) scoped it to: the pairs stay frozen by design,
    so a non-zero count asks a person to re-point one. It is structural rather than
    a promise — the promotion gate compares the allowlist `FACT_LAYER_METRICS`, three
    metric names, and a key that is not in it cannot reach a verdict whatever its
    name — and `tests/test_automod_regression.py` pins exactly that.

    A store that cannot be opened gives both fields None, never a zero. That is the
    whole difference between "the rebuild kept every pair" (`0/39`) and "this tree
    had no alias table to ask" (null), and printing a zero for the second case would
    be the 12-day blind spot rebuilt smaller. `StoreUnavailable` is what an automod
    worktree raises; any other failure is equally an unmeasured count, so it reports
    the same nulls but names its type in the note, because those are bugs and bugs
    should leave evidence.
    """
    try:
        bad, entity_axis, _store = cf.sibling_audit()
    except StoreUnavailable as exc:
        return ({cf.UNVERIFIED_PAIRS_FIELD: None, cf.AXIS_SIZE_FIELD: None},
                "no alias table to audit the frozen pairs against, so no pair count "
                f"was measured (null, not 0): {exc}")
    except Exception as exc:  # noqa: BLE001 — reported, never fatal
        return ({cf.UNVERIFIED_PAIRS_FIELD: None, cf.AXIS_SIZE_FIELD: None},
                f"pair audit failed and reported no count ({type(exc).__name__}): "
                f"{exc}")
    return ({cf.UNVERIFIED_PAIRS_FIELD: len(bad),
             cf.AXIS_SIZE_FIELD: len(entity_axis)}, None)


def _cf_unverified_text(overall: dict) -> str:
    """The audit clause of the printed counterfactual line (#2358).

    A count and its denominator, never a percentage: 39 frozen pairs are not 25
    queries, and a share would read as though it belonged to `moved=4% (1/25)`'s
    family. Absent is spelled `unverified=absent`, not `unverified=0/0`, because
    "the alias table was unreachable" and "the audit found nothing wrong" are
    different facts and only one of them is a pass.
    """
    if overall.get(cf.UNVERIFIED_PAIRS_FIELD) is None:
        return "unverified=absent (no alias table was reachable to audit against)"
    return (f"unverified={overall[cf.UNVERIFIED_PAIRS_FIELD]}"
            f"/{overall.get(cf.AXIS_SIZE_FIELD)} entity-axis pairs")


def summarize(records: list[dict], *,
              collections: list[dict] | None = None) -> dict:
    """Aggregate one run's records. `summarize` stays a function of its records plus
    the collection list it is handed: `main` resolves the deployed collections once
    (only `main` knows which index the run scored), and every other caller — the CI
    backtest, the automod baseline arm, the tests — either passes its own fixture or
    leaves the list unset and gets an explicit "not checked" in the artifact rather
    than a silent read of whatever machine it happens to be running on.
    """
    by_cat = defaultdict(list)
    for r in records:
        by_cat[r.get("category") or "?"].append(r)

    def avg(xs):
        xs = [x for x in xs if x is not None]
        return round(sum(xs) / len(xs), 3) if xs else None

    def _cf(rec, key):
        # .get, not []: baselines written before #541 and the automod baseline
        # arm carry no perturbation block, and summarize runs over both.
        return rec["scoring"].get(key)

    # Every scoreable rate averages only the queries that were scoreable for its
    # half, so the denominators travel with the numbers: a pinned_rate over 4 of 20
    # queries is not comparable to one over 18, and the whole point of #541 is that
    # a low number here is a finding rather than a malfunction. Since #1663 that
    # rule is UNIFORM across every scoreable metric — the recalls always dropped a
    # query the corpus never asked about, and now the hit rates (all seven of them,
    # #2621's four per-entity-leg rates among them) and `mrr_doc`/`ndcg10` do too,
    # through one reader (`metric_series`, keyed by
    # `GOLD_BEARING_LEGS`). What is left over is the counterfactual pair, which
    # reads its own `expected_pinned` block, and `latency_ms_avg`, which is a count
    # of wall clock and not a score.
    moved_vals = [_cf(r, "counterfactual_moved_rate") for r in records]
    pinned_vals = [_cf(r, "counterfactual_pinned_rate") for r in records]
    # #1640: of the pins the scoreable queries declared, how many matched no row in
    # either arm — the vacuous passes `score_pair` cannot see (its one comparison is
    # guarded by `if was and now`). Read over the SAME `pinned_vals` population
    # `counterfactual_n_pinned` counts, from the block each record already stores:
    # one denominator for the companion and the rate it qualifies (#1600's defect
    # was precisely two readers of one numerator), no retrieval, no rewrite.
    n_pinned = len([v for v in pinned_vals if v is not None])
    pins_unobserved = sum(len(cf.unobserved_pins(r.get("counterfactual")))
                          for r, v in zip(records, pinned_vals) if v is not None)
    anchorless = anchorless_queries(records)

    overall = {
        "n_queries": len(records),
        # The seed-side ceiling, beside the number it bounds. `entity_hit_rate`
        # cannot exceed (n - anchorless)/n until the residue has a recall arm to
        # reach it with (#1164); a run whose count moved is a run whose extractor
        # changed, not one whose search got better. The ceiling's denominator is the
        # whole run while `entity_hit_rate`'s is now the entity leg's gold-bearing
        # subset, so read the ceiling as a property of the corpus and the ratio
        # beside it as approximate — the two counts differ by every query that
        # carries no entity gold.
        "anchorless_query_count": len(anchorless),
        "anchorless_query_ids": anchorless,
        "entity_hit_rate": avg(metric_series(records, "entity_hit_rate")),
        # #1548: retrieval-only, by construction — a hit counts here only if a
        # fact, a graph-expanded fact or a graph neighbour carried a matched
        # entity. <= `entity_hit_rate` on any record set, and the difference is
        # exactly the queries whose only matched entity came from `seeds_extracted`
        # (or from nothing at all, which is the same reading: retrieval did not
        # carry it). Read alongside `fact_entity_recall_avg`, whose denominator is
        # the fact leg and which therefore cannot be seed-inflated either.
        "entity_hit_rate_retrieval_carried": avg(
            metric_series(records, "entity_hit_rate_retrieval_carried")),
        # ── one rate per entity leg (#2621) ── each is the share of entity-gold
        # queries that LEG ALONE carried, out of the same `metric_series` population
        # the interval below bounds. They exist because the union in
        # `_entities_in_result` over-determines `entity_hit`: 42 of 43 nightly hits
        # carried a seed leg and 41 the fact leg too, so the graph legs could and did
        # fall 8 -> 4 and 10 -> 4 across eleven nights without moving any trended
        # entity number. A leg-only regression has nowhere to show except here.
        # `seed` is published beside the three retrieval legs even though it is the
        # seed extractor and not retrieval: its level is the size of the confound
        # #1548 found in the headline, and a reader comparing the seed rate to
        # `entity_hit_rate` should not have to derive a fifth number by hand.
        **{rate: avg(metric_series(records, rate))
           for rate in ENTITY_LEG_RATES},
        # Did this artifact record per-query leg attribution at all (#2621 clause 4)?
        # A baseline written before `scoring.entity_legs` exists attributes nothing, so
        # every one of its queries reads None and every leg rate above is null — but
        # null alone cannot tell a later reader "not recorded" from "recorded and zero",
        # and `drift unknown, never read as 0` already refuses that conflation.
        #
        # Read off the RECORDS' fields, deliberately not off `metric_series`: a run
        # whose queries carry no entity gold has an empty series for every leg and
        # would then report False, which is a statement about the LABEL set arriving as
        # a statement about the artifact's shape. Two different absences, and only one
        # of them is what a reader needs to know before trusting a null leg rate:
        # `False` here means the artifact predates the field, and is NOT a claim that
        # the leg carried nothing.
        "entity_leg_rates_measured": {
            rate: any(isinstance((r.get("scoring") or {}).get("entity_legs"), dict)
                      for r in records)
            for rate in ENTITY_LEG_RATES},
        "doc_hit_rate": avg(metric_series(records, "doc_hit_rate")),
        **_paraphrase_arm_fields(records),  # #4702 pose B, beside the rate it is the invariance direction of — its own n, never `doc_hit_rate`'s denominator
        "entity_recall_avg": avg(metric_series(records, "entity_recall_avg")),
        "doc_recall_avg": avg(metric_series(records, "doc_recall_avg")),
        "mrr_doc": avg(metric_series(records, "mrr_doc")),
        "ndcg10": avg(metric_series(records, "ndcg10")),
        "fact_entity_recall_avg": avg(metric_series(records, "fact_entity_recall_avg")),
        # The two duplicate-slot shares (#2271), reported beside the five rates they
        # are offered to explain — `doc_hit_rate` 0.689 against `mrr_doc` 0.341 on
        # nightly-20261005 is the divergence they measure a candidate mechanism for.
        # Means over the same per-query values `ci95` below bounds; a query the stage
        # could not read contributes `dup_slot_n: 0` and no share, so the mean is over
        # queries that were actually compared. Nothing here reorders or re-scores a
        # slot: with the stage off these five lines above are byte-identical.
        "dup_slot_share": avg(metric_series(records, "dup_slot_share")),
        "superseded_slot_share": avg(metric_series(records, "superseded_slot_share")),
        # ...and each with its 95 % interval and its own denominator (#696).
        "ci95": confidence_intervals(records),
        "latency_ms_avg": avg([r["latency_ms"] for r in records]),
        "errors": sum(1 for r in records if r.get("error")),
        "counterfactual_moved_rate": avg([v for v in moved_vals]),
        "counterfactual_pinned_rate": avg([v for v in pinned_vals]),
        "counterfactual_n_moved": len([v for v in moved_vals if v is not None]),
        "counterfactual_n_pinned": n_pinned,
        # #1640's companion, published BESIDE those four and changing none of them:
        # how many of the pins inside `counterfactual_n_pinned` observed nothing, so
        # `pinned_rate 0.962 (n=52)` can be read as an agreement over 34 observed
        # pins plus 18 that no arm attributed. The rate's denominator is deliberately
        # untouched — moving them out would re-base every prior night, which the
        # item's ruling reserves to a person. None when nothing was pinned at all:
        # no verdict, never a measured zero, the rule `_fmt_rate` and the null
        # `gold_doc_*` fields already hold.
        "counterfactual_n_unobserved_pins": (None if n_pinned == 0 else pins_unobserved),
        # #2358's sibling audit, declared here so the keys are ALWAYS present and
        # filled by `main` beside the ceiling block: counting the frozen pairs the
        # live alias table no longer verifies means opening `app.kg_store`, which
        # this function deliberately never does — the CI backtest, the automod
        # baseline arm and every fixture caller summarize a record list, and a
        # record list cannot tell you what the store says today. None here is
        # "not measured", which is exactly what it means until `main` replaces it,
        # and the same null is what a worktree leaves behind. Never defaulted to 0:
        # an unasked audit is not a passed audit.
        cf.UNVERIFIED_PAIRS_FIELD: None,
        cf.AXIS_SIZE_FIELD: None,
    }
    # No `<metric>_gold_bearing` companion is emitted any more (#1663). #1600 added
    # those six keys to publish the gold-bearing reading beside a headline that
    # divided over every record; this function now publishes ONLY the gold-bearing
    # reading, so a companion would be the same number under a second name and the
    # artifact would carry two numbers for one leg. The denominator each rate used
    # is `ci95[<metric>].n`, and a leg nothing counts on is null there and here.
    # Which gold the DOCUMENT leg could not be answered from at all (#1599), and how much
    # of each query its own gold document already contains (#4701). A label no deployed
    # collection indexes is subtracted from `doc_hit_rate`, `doc_recall`, `mrr_doc` and
    # `ndcg10` by every future run, and until #1599 the artifact carried only the
    # resulting low number: `doc_hit_rate` 0.628 with no trace of the five labels pinning
    # 0.0388 of it. The list names each offending query id and its label, beside the
    # number it depressed, so the document leg's absolute value reaches a reader with its
    # cause attached. `gold_doc_collections` is the denominator the claim was checked
    # against — 14 on the live index — because "nothing is unreturnable" computed against
    # an empty list is not a pass. The four leakage fields are that instrument read the
    # other way round: a query written from the target note can be scored by re-projecting
    # the note's own words, which RAISES `doc_hit_rate` with no semantic transfer, so a
    # gold set drifting toward doc-vocabulary queries reads as a better retriever and a
    # nightly that adds facts shaped like the queries that failed reads as an improvement.
    # Nothing gates on them — they describe what the trend line can mean, like the count
    # beside them — and `gold_leakage_n` is the RESOLVED denominator, never `n_queries`,
    # so the two are never divided against each other. All seven are None when the
    # deployed list could not be read (an unreadable index, or a caller that passed no
    # list), which is no verdict and never 0 — and one corpus walk serves both readings,
    # in `gold_instrument_fields`, below `main`.
    overall.update(gold_instrument_fields(records, collections))
    # `label_agreement`, `ceiling` and the per-metric `<metric>_normalized` /
    # `<metric>_ceiling_kind` go beside the raw aggregates (#654). Emitted for all
    # seven metrics — including `fact_entity_recall_avg`, which has no gold-side
    # ceiling at all — so a reader never has to guess whether an absent key meant
    # "no ceiling exists" or "the instrument has never run": an absent key and a
    # measured zero look identical to the next tool that reads this file, which is
    # the failure this whole field exists to close. `ceiling` arrives already
    # populated by `main`, which knows the corpus labels; `summarize` only places
    # the keys and does the division, so it stays a function of its records and
    # every existing caller keeps working unchanged.
    for metric in CI_METRICS:
        overall.setdefault(f"{metric}_normalized", None)
        overall.setdefault(f"{metric}_ceiling_kind", None)
    for _key in ("label_agreement", "ceiling", "ceiling_population"):
        overall.setdefault(_key, None)

    per_cat = {}
    for cat, rs in by_cat.items():
        # The SAME reader as `overall`, so a category's rate cannot be divided over
        # one population while the headline is divided over another and both print
        # on the page together (#1663). A category whose queries carry no gold for a
        # leg gets null there, exactly as `overall` does.
        per_cat[cat] = {
            "n": len(rs),
            "entity_hit_rate": avg(metric_series(rs, "entity_hit_rate")),
            "entity_hit_rate_retrieval_carried": avg(
                metric_series(rs, "entity_hit_rate_retrieval_carried")),
            "doc_hit_rate": avg(metric_series(rs, "doc_hit_rate")),
            "entity_recall_avg": avg(metric_series(rs, "entity_recall_avg")),
            "mrr_doc": avg(metric_series(rs, "mrr_doc")),
            "ndcg10": avg(metric_series(rs, "ndcg10")),
            "fact_entity_recall_avg": avg(metric_series(rs, "fact_entity_recall_avg")),
            "counterfactual_moved_rate": avg([_cf(r, "counterfactual_moved_rate") for r in rs]),
            "counterfactual_pinned_rate": avg([_cf(r, "counterfactual_pinned_rate") for r in rs]),
        }
    return {"overall": overall, "by_category": per_cat}


def _fmt_rate(value) -> str:
    """null and 0.0 are different facts and must not print the same. A run with
    no perturbation block reads 'null'; a run where nothing moved reads '0.00',
    and only one of those is a finding about retrieval.

    Since #1663 the hit rates reach this null too: a leg no query in the run counts
    on (every `expect_entities` empty, say) has no mean, and 0.00 there would report
    an unasked question as a measured failure to retrieve."""
    return "null" if value is None else f"{value:.2f}"


def anchorless_queries(records: list[dict]) -> list[str]:
    """The ids of queries the seed extractor anchored on NOTHING the gold names.

    A query is anchorless when no expected entity appears among its extracted
    seeds — neither as the seed itself nor as a substring of it — so no fact-leg
    read, doc-leg search or graph traversal has anywhere to start. It is a
    property of the seeds, not of the answer: this reads `seeds_extracted`, which
    the run recorded from the same extractor production uses, never the returned
    entities.

    #1260. The harness has always measured the entity leg without saying how
    much of it was scorable, which is why three families of knob-proposing items
    (#569 seed scoring, #633/#634 graph arms, #843 seed width) could each look
    viable against a 0.5 that no knob of theirs could move. The count travels in
    `summary.overall`, so the ceiling is in every baseline artifact rather than
    in whoever last re-derived it by hand.
    """
    out = []
    for rec in records:
        expected = [_norm(e) for e in ((rec.get("expected") or {}).get("entities") or [])]
        if not expected:
            continue
        if rec.get("seeds_extracted") is None:
            # No seeds were RECORDED for this record (a synthetic record, or a
            # baseline written before the field existed). Zero recorded seeds and
            # no recorded seeds are different observations, and reporting the
            # second as the first is a verdict from a missing input — the count
            # would then measure which artifacts have the key.
            continue
        seeds = [_norm(s) for s in rec["seeds_extracted"]]
        if not any(exp in seed or seed in exp for exp in expected for seed in seeds):
            out.append(rec.get("id", "?"))
    return out


def _fmt_rate3(value) -> str:
    """`_fmt_rate` at the three decimals the fact and rank metrics are reported at.
    Same rule: `fact_entity_recall_avg` is null on a run whose fact leg read nothing
    (#1250), `mrr_doc`/`ndcg10` are null on a run whose document leg read nothing
    (#1663), and a null must not print as 0.000 in either case."""
    return "null" if value is None else f"{value:.3f}"


def print_failures(failures: list[dict]) -> None:
    """The labelled defect list #541 asks for. Printed, not just filed in the
    JSON, because the nightly report is read by a person in chat."""
    bad = [f for f in failures if f.get("label")]
    if not bad:
        print("\nCounterfactual failures: none")
        return
    print("\nCounterfactual failures:")
    for f in bad:
        extra = f" ({'; '.join(f['pinned_failures'])})" if f.get("pinned_failures") else ""
        print(f"  {f['id']:<26} {f['axis_changed'] or '?':<10} {f['label']}"
              f"{' -> ' + str(f.get('new_value')) if f.get('new_value') else ''}{extra}")
    keying = cf.identity_keying_evidence(failures)
    if keying:
        print(f"  entity-name swaps the seed extractor did not notice "
              f"(evidence for/against #537): {', '.join(keying)}")


def print_table(records: list[dict], summary: dict) -> None:
    print(f"\n{'id':<26} {'cat':<10} {'eH':<4} {'dH':<4} {'eR':<6} {'dR':<6} {'rank':<5} {'NDCG':<6} {'fER':<6} {'mv':<4} {'pn':<4} {'axis':<10} {'latms':<7}")
    print("-" * 118)
    for r in records:
        s = r["scoring"]
        # A query that carries no gold for a leg prints `—` on that leg's cells
        # (#1663), because `✗` and `0.00` both claim the leg was asked and failed.
        # `_counts_on_leg` is the same predicate that drops the query from the
        # aggregate above, so the row and the summary line cannot disagree about
        # which queries were measurements. The recalls already had this — `None` from
        # `_score` renders `—` — and the hit booleans and rank scores are now the
        # legs that follow the rule instead of the two that broke it.
        on_ent = _counts_on_leg(r, "entity_hit_rate")
        on_doc = _counts_on_leg(r, "doc_hit_rate")
        eh = ("✓" if s["entity_hit"] else "✗") if on_ent else "—"
        dh = ("✓" if s["doc_hit"] else "✗") if on_doc else "—"
        er = f"{s['entity_recall']:.2f}" if s["entity_recall"] is not None else "—"
        dr = f"{s['doc_recall']:.2f}" if s["doc_recall"] is not None else "—"
        rk = (str(s["first_doc_rank"]) if (on_doc and s["first_doc_rank"]) else "—")
        # `.get` and the None branch: a per-query score that is absent prints `—`,
        # it does not raise inside the printer. `summarize` no longer needs the
        # per-query value to be a float to average correctly, so a scorer that nulls
        # an unscoreable leg cannot take the whole nightly page down with it.
        ndcg = (f"{s.get('ndcg10'):.2f}"
                if on_doc and s.get("ndcg10") is not None else "—")
        fer = f"{s['fact_entity_recall']:.2f}" if s["fact_entity_recall"] is not None else "—"
        cfx = r.get("counterfactual") or {}
        mv = ("✓" if cfx.get("counterfactual_moved") else "✗") if cfx else "—"
        pn = ("—" if not cfx else
              ("·" if cfx.get("counterfactual_pinned") is None else
               ("✓" if cfx.get("counterfactual_pinned") else "✗")))
        axis = cfx.get("axis_changed") or ""
        print(f"{r['id']:<26} {(r['category'] or ''):<10} {eh:<4} {dh:<4} {er:<6} {dr:<6} {rk:<5} {ndcg:<6} {fer:<6} {mv:<4} {pn:<4} {axis:<10} {r['latency_ms']:<7.0f}")
    print()
    o = summary["overall"]
    # fact_entity_recall sits next to MRR because it is the metric the fact
    # side of recall actually moves: MRR and NDCG score documents, and a
    # graph change can lift the facts returned without touching either.
    # `_fmt_rate`, not `or 0`: a null fact metric (the guard's "the fact leg read
    # nothing", #1250) and a measured 0.000 are different facts, and printing
    # both as 0.000 is how the zeroed arms read as ordinary results in the log.
    #
    # One metric per line now, each with its 95 % interval and its own
    # denominator (#696). The single packed line could not carry them and the
    # packing is what made the page unreadable as evidence: one query flipping
    # on a 20-query eval moves a rate by 5 points against an interval roughly 40
    # points wide, so a number copied off this page without its bracket is
    # exactly the reading `scripts/eval_trend_stats.py` now refuses to make.
    # `errors` keeps its place on the header line — it is a count, not a score,
    # and the zero-denominator rule below is about scores.
    print(f"Overall: n={o['n_queries']}  errors={o['errors']}")
    # Which ceiling the numbers below are to be read against, and the one reading
    # that is NOT licensed without a person's call (#654 acceptance): agreement is
    # the gate on whether a low entity hit rate is a retrieval defect at all.
    _agree = o.get("label_agreement") or {}
    if _agree.get("entity_label_agreement") is not None:
        _ent = _agree["entity_label_agreement"]
        _verdict = ("labels too ambiguous to call it a retrieval defect"
                    if _ent < lac.AGREEMENT_VETO else
                    "labels hold; the entity hit rate stands as a retrieval result"
                    if _ent > 0.90 else
                    AMBIGUOUS_BAND_VERDICT)
        # Both readings on the line the verdict is printed on (#1938). The all-gold
        # rate is the figure `_verdict` above was computed on and the one #654's veto
        # is evaluated on; the offered-only rate beside it is diagnostic only. On the
        # 2026-09-29 artifact the entity leg reads 0.3404 all-gold (32 of 94 gold
        # labels agreed) against 0.7273 among the 44 labels that were offered, and that
        # gap is this instrument's own ENTITY_CAP, not two labelers disagreeing. This
        # page, not the labeler's own `--print`, is where the veto is read — printing
        # one rate there for a month is what made an instrument reading look like an
        # opinion reading (#1823 clause 4).
        _offered_txt = _offered if (_offered := _agree.get(
            "entity_label_agreement_when_offered")) is not None else "null"
        print(f"  entity_label_agreement={_ent} all-gold  "
              f"entity_label_agreement_when_offered={_offered_txt}  "
              f"doc_label_agreement={_agree.get('doc_label_agreement')}"
              f"  -> {_verdict} (on the all-gold rate)")
    for label, metric, fmt in (("MRR", "mrr_doc", _fmt_rate3),
                               ("NDCG10", "ndcg10", _fmt_rate3),
                               ("doc_hit", "doc_hit_rate", _fmt_rate),
                               ("doc_recall", "doc_recall_avg", _fmt_rate),
                               ("entity_hit", "entity_hit_rate", _fmt_rate),
                               ("entity_recall", "entity_recall_avg", _fmt_rate),
                               ("fact_entity_recall", "fact_entity_recall_avg", _fmt_rate3)):
        # A metric whose denominator is empty prints the rate as null (it was
        # never measured) and the interval as "no verdict" — never a number and
        # never a bracket, so a zero-denominator run cannot read as a pass here
        # either (#1260's rule, applied to the printed page).
        # The gold-side ceiling and the normalized score ride in ON the metric's own
        # line (#654), so a reader cannot copy the raw rate off this page without its
        # denominator — the same reason #696 put the CI on this line. `null` prints as
        # null: "no ceiling exists for this metric" and "ceiling is 0.0" are different
        # facts from a measured value, and a bare `-` would hide which.
        ceiling = o.get("ceiling") or {}
        kind = ceiling.get("kind")
        cap = ceiling.get(metric) if kind else None
        norm = o.get(f"{metric}_normalized")
        # What follows `score/ceiling=` is the RATIO, never the divisor. The label
        # reads as a division, so a first number that is the ceiling would have a
        # reader copy 0.691 off this page as the position while the position
        # (0.5357) sits behind it in parentheses — and on the nightly page the two
        # are one `=` apart. The divisor keeps its own named slot instead.
        if cap is None:
            suffix = f"   score/ceiling=null (ceiling=null kind={kind or 'null'})"
        else:
            suffix = (f"   score/ceiling={'null' if norm is None else norm}"
                      f" (ceiling={cap} kind={kind}{_matched_suffix(o, metric)})")
            # Why a ceilinged metric has no ratio, on the line itself (#2014): the
            # reporter copies this page, and a bare null beside a real ceiling reads
            # as a bug rather than as two populations.
            note = (o.get("ceiling_notes") or {}).get(metric)
            if norm is None and note:
                suffix += f" [{note}]"
        print(f"  {label:<20}{fmt(o.get(metric))}{_fmt_ci(metric, o)}{suffix}")
    # No `gold_bearing` companion line any more (#1663): the rates printed above are
    # the gold-bearing means, and `n=` at the end of each bracket is how many queries
    # that leg was divided over, so the page cannot show one leg twice over two
    # denominators. #1600 shipped the second reading as a separate line precisely
    # because the rates above divided over every record; that is the half that went.
    # ...and the gold-side instrument lines (#1599, #4701): which of this run's gold no
    # deployed collection can return at all, and how much of it the queries re-use.
    print(gold_doc_line(o), gold_leakage_line(o), sep="\n")
    # The labeler identity and, below 0.80, the disagreement set. The second half is
    # the clause that keeps this instrument from becoming an excuse: a low ceiling
    # reported without the labels that caused it is a reason to stop fixing entity
    # identification, and a low ceiling reported WITH them is a work list.
    agree = o.get("label_agreement") or {}
    if agree.get("entity_label_agreement") is None and agree.get("reason"):
        print(f"  {'gold_ceiling':<20}null — {agree['reason']}")
    elif agree:
        lab = agree.get("labeler") or {}
        print(f"  {'label_agreement':<20}entity={_fmt_rate(agree['entity_label_agreement'])}"
              f"  doc={_fmt_rate(agree['doc_label_agreement'])}"
              f"  (labeler={lab.get('model')}@{lab.get('endpoint')})")
        if (agree["entity_label_agreement"] or 0) < lac.AGREEMENT_VETO:
            ent = agree.get("entity_disagreements") or []
            print(f"  {'disagreement set':<20}{len(ent)} gold entity label(s): "
                  f"{', '.join(ent) if ent else '(none listed)'}")
    print(f"  {'avg_lat':<20}{o['latency_ms_avg']:.0f}ms")
    # Printed beside entity_hit/doc_hit because that gap is what #541 exists to
    # explain: retrieval finds a relevant document far more reliably than it
    # finds the right entity row.
    #
    # Each denominator prints OUT OF TOTAL — `pinned=0.90 (n=50/81)`, not `(n=50)`
    # (#763 clause 3). The bare count has been on this page since `af1e8c1`
    # (2026-09-09), and it shows how many queries were scored without saying how
    # many there were. The two legs are deliberately scored over different
    # populations — an entry with no `expected_pinned` feeds moved only — so
    # `(n=66)` beside `(n=50)` reads as one population with 16 rows missing for no
    # stated reason, and a nightly reader comparing the two trend lines compares
    # two unknown sets. The run's own `n_queries` is the out-of-total, so the
    # fraction also names which corpus was scored.
    # The entity leg's two rates on one line, because `entity_hit_rate` on its own
    # is satisfiable by the query's own extracted seeds (#1548) and the delta table
    # above prints it as the entity number. The gap IS the seed-carried share.
    _rc = o.get("entity_hit_rate_retrieval_carried")
    print(f"         entity leg: hit={_fmt_rate(o.get('entity_hit_rate'))} "
          f"of which retrieval-carried={_fmt_rate(_rc)} "
          f"(the rest came only from `seeds_extracted`)")
    # The same hit decomposed per leg (#2621), one line, on the page where the headline
    # is read: a rate nobody prints is a rate nobody consults before deciding the entity
    # side is unmoved, and the four of them together are what says whether the union
    # above is being carried by everything or by the seed extractor alone. `null` is
    # `_fmt_rate3`'s own null-vs-zero rule — an artifact predating
    # `scoring.entity_legs` prints nulls here, not a row of zeros.
    print("         per-leg carriers: " + "  ".join(
        f"{leg}={_fmt_rate3(o.get(rate))}"
        for rate, leg in ENTITY_LEG_RATES.items()))
    mv, pn = o.get("counterfactual_moved_rate"), o.get("counterfactual_pinned_rate")
    total = o.get("n_queries", 0)
    # #1640's companion, out of the PINNED denominator rather than out of the query
    # total, because the remainder belongs to that leg: `unobserved=18/52` reads as
    # "of the 52 records pinned_rate counts, 18 of its pins matched no row in either
    # arm", so the page decomposes one reading instead of opening a third population.
    # `null`, not `0`, when the run scored no pin at all — a baseline predating the
    # block, a `--no-counterfactual` run, or the automod baseline arm — where 0 would
    # claim every pin was observed. The key is absent or None on all three, and the
    # formatter's own null-vs-zero rule (`_fmt_rate`) is the one being followed.
    n_pinned = o.get("counterfactual_n_pinned", 0)
    unobserved = o.get("counterfactual_n_unobserved_pins")
    unobserved_txt = "null" if unobserved is None else f"{unobserved}/{n_pinned}"
    # #2358's audit, and it is out of the query total for a different reason than
    # `unobserved` is: its denominator is the FROZEN PLAN's entity-axis pair count, a
    # property of the committed records, not of this run's queries — 39 pairs against
    # a 25-query run are two populations, and `2/39` printed as a share would read
    # like `moved`'s family. `unverified=absent` when the alias table could not be
    # opened; never `0/0`, which would print "the rebuild kept every pair" for a
    # tree that had no table to ask, the blind spot this field exists to close.
    print(f"         counterfactual: moved={_fmt_rate(mv)} "
          f"(n={o.get('counterfactual_n_moved', 0)}/{total})  "
          f"pinned={_fmt_rate(pn)} (n={n_pinned}/{total})  "
          f"unobserved={unobserved_txt}  "
          f"{_cf_unverified_text(o)}")
    print("\nBy category:")
    for cat, s in summary["by_category"].items():
        # `_fmt_rate`/`_fmt_rate3`, not a bare `:.2f`. A category is a run inside the
        # run, and since #1663 a leg inside one of them can have nothing to divide:
        # a category whose every query carries no doc gold has NO document-leg
        # measurement, and formatting that null raised inside the printer — which is
        # why an entity-gold-free corpus used to be unprintable here and the page
        # that says `null` is now the page that renders.
        print(f"  {cat:<10} n={s['n']:<3} entity_hit={_fmt_rate(s['entity_hit_rate'])}  "
              f"doc_hit={_fmt_rate(s['doc_hit_rate'])}  "
              f"ent_recall={_fmt_rate(s['entity_recall_avg'])}  "
              f"MRR={_fmt_rate3(s['mrr_doc'])}  NDCG10={_fmt_rate3(s['ndcg10'])}  "
              f"fER={_fmt_rate3(s['fact_entity_recall_avg'])}")


#: ── #4404: the episodic-floor leg ───────────────────────────────────────────
#: The artifact field this section writes, and the knobs that bound its cost.
EPISODIC_FLOOR_KEY = "episodic_floor_leg"
#: How deep the leg asks the recall to go, per proxy item: the standalone
#: script's own `--k` default (`eval/run_episodic_recall_eval.py:251`), so this
#: leg and the 2026-09-25 measurement count hits over the same window. The doc
#: leg's default seed depth is a different knob with a different meaning.
EPISODIC_FLOOR_K = 10
#: One recall call per proxy item, so this is the leg's whole cost. Bounded by the
#: doc leg's measured price of a call — 971 ms average, the `latency_ms_avg` of
#: `nightly-20261120-20261120-060404.json` — which puts 60 items under a minute;
#: the leg's own proxy calls measured 4 items in 2.4 s (0.6 s each) on
#: 2026-11-20, since an episodic query needs no entity leg, so the doc figure is
#: the conservative one to hold the nightly's timeout against. The generated set
#: holds 66 items on 2026-11-20, so the cap trims the tail rather than deciding
#: the number; a `--limit`-shaped knob of its own is deliberately NOT declared —
#: this is a leg, not a second corpus.
EPISODIC_LEG_MAX_ITEMS = 60
#: How far back, in MINUTES, a captured summary may reach its transcript
#: candidate inside the same day — `episodic_items`' own default, restated as a
#: named constant so a later change is a decision with a name rather than a magic
#: 90 in a call. It is NOT a lookback over days: the generator reads every daily
#: note in the memory dir and this window only bounds, per capture, which
#: transcripts of that day it will consider (#1319's label rule).
EPISODIC_LEG_WINDOW_MIN = 90


def episodic_proxy_items(memory_dir: Path, sessions_root: Path, *,
                         window_min: int = EPISODIC_LEG_WINDOW_MIN,
                         max_items: int = EPISODIC_LEG_MAX_ITEMS) -> list[dict]:
    """The generated past-chat proxy set, from `run_episodic_recall_eval`.

    Imported as the package module and called as an attribute, so a test that
    patches `eval.run_episodic_recall_eval.episodic_items` sees the call — and so
    that there is one module object holding the generator, not one per import
    spelling.

    `episodic_items` is the generated path and the only one this leg may use: it
    reads the real `### Session HH:MM <name> — Auto-captured` blocks out of the
    daily notes and labels each with the transcript that holds at least half its
    content words. `synth_items()` is never named on this path — it asks the
    primary model to invent questions, and #1319 measured 59 of 68 never-surfaced
    rows as label bugs, so a synthetic leg would report the model's phrasing and
    not the floor's recall. It is also slower: one model call per item, every
    night. The nightly's invocation therefore carries no `--synth-file` argument
    at all — it runs in-process, and that absence is asserted in
    `tests/test_episodic_nightly_leg.py`.
    """
    try:
        from eval import run_episodic_recall_eval as epi
    except ImportError:  # pragma: no cover - script-dir invocation
        import run_episodic_recall_eval as epi
    items = epi.episodic_items(Path(memory_dir), Path(sessions_root), window_min)
    return list(items)[-int(max_items):]


def attach_episodic_floor_leg(out: dict, *, memory_dir: Path | str | None = None,
                             sessions_root: Path | str | None = None,
                             recall_fn=None, k: int = EPISODIC_FLOOR_K,
                             window_min: int = EPISODIC_LEG_WINDOW_MIN,
                             max_items: int = EPISODIC_LEG_MAX_ITEMS) -> dict:
    """Score the past-chat proxy set into `out["episodic_floor_leg"]` and return `out`.

    Why a leg at all: no gold row in `eval/vault_recall_queries.yaml` can name a
    sessions document — `sessions` is a scoped-only collection, pinned twice
    (`tests/test_eval_corpus_guard.py:1767` dead-label check, `:3265` unrecalled-
    collection check). So the floor could stop returning transcripts entirely and
    every nightly doc-leg number would stay exactly flat; the floor's live
    behaviour had been measured once, by hand, on 2026-09-25. This leg is the
    route the corpus cannot be: it scores the generated proxy set and publishes
    the number.

    Two rules the shape of the field encodes:

      * **Report-only.** Nothing here raises, and the caller writes the artifact
        whatever the leg says. `tests/conftest.py:815` sets
        `LLOYD_RECALL_EPISODIC=0`, so no pytest node can observe floor-on
        behaviour and no test can gate on it; the pin is this field's own value,
        and the witness that the nightly can now see the floor is a live run
        scored twice, with and without `LLOYD_RECALL_EPISODIC=0`.
      * **An unrun leg is not a zero.** `doc_hit: 0.0` over zero items and a floor
        that stopped returning transcripts are the same reading, which is the very
        indistinguishability this item is about. So an empty proxy set or an
        undeployed collection gives `ran: false`, null numbers and a `reason`.

    `episodic_floors_on` records the switch state THIS run scored under, read
    through `recall_episodic_floors()` — the one accessor that resolves it. It is
    NOT a claim that the floor is on: production says True (`config.yaml:2888`),
    pytest says False, and an artifact that implied the production state from a
    test run would be a fabricated witness.

    A hit uses `_doc_satisfied_by`, the scorer's own doc-label rule, rather than a
    second matcher — the same reason `score_corpus_with_second_label` reuses it.
    """
    memory_dir = Path(memory_dir) if memory_dir else Path(VAULT_ROOT) / "memory"
    root = Path(sessions_root) if sessions_root else collection_roots().get("sessions")
    leg: dict = {"k": int(k), "window_min": int(window_min),
                 "max_items": int(max_items), "item_source": "episodic_items",
                 "n_items": 0, "doc_hit": None, "mrr": None, "n_errors": 0,
                 "sessions_slots": 0,
                 "episodic_floors_on": bool(recall_episodic_floors()),
                 "ran": False, "reason": None}
    out[EPISODIC_FLOOR_KEY] = leg

    if root is None or not Path(root).is_dir():
        leg["reason"] = ("no qmd `sessions` collection root is deployed for the index "
                         "this run scores, so no transcript can be labelled")
        return out
    try:
        items = episodic_proxy_items(memory_dir, Path(root),
                                     window_min=window_min, max_items=max_items)
    except Exception as exc:  # noqa: BLE001 — a report-only leg never kills a run
        leg["reason"] = f"proxy set failed to build: {type(exc).__name__}: {exc}"
        return out

    leg["n_items"] = len(items)
    if not items:
        leg["reason"] = ("the proxy set is empty: no auto-captured session block in a "
                         f"daily note under {memory_dir} resolved to a transcript under "
                         f"{root} within a {window_min}-minute capture window")
        return out

    fn = recall_fn or _vault_recall
    hits: list[float] = []
    rrs: list[float] = []
    for item in items:
        exps = [_norm(item["expect"])]
        paths: list[str] = []
        try:
            res = fn({"query": item["query"], "limit": k,
                      "include_facts": False, "grep_code": True})
            paths = _doc_paths(res or {})
        except Exception:  # noqa: BLE001 — counted; the leg still reports n_items
            leg["n_errors"] += 1
        rank = next((i for i, p in enumerate(paths, 1)
                     if _doc_satisfied_by(exps, _norm(p))), None)
        hits.append(1.0 if rank else 0.0)
        rrs.append(1.0 / rank if rank else 0.0)
        leg["sessions_slots"] += sum(1 for p in paths
                                     if _norm(p).startswith("sessions/"))
    leg.update({"ran": True,
                "doc_hit": round(sum(hits) / len(hits), 4),
                "mrr": round(sum(rrs) / len(rrs), 4)})
    return out


# ---------------------------------------------------------------------------------
# The skills_search nightly arm (#4399, #4031's unlanded core)
# ---------------------------------------------------------------------------------
#
# `skills_search` is a live surface — 132 `"name": "skills_search"` calls in
# `~/lloyd-data/sessions/*.json` measured 2026-11-20, `.json.gz` archives excluded so
# that count is a floor — and the nightly recorded no number of its own. hit@1 0.722
# existed only as prose in `eval/measurements/skills-search-embed-2026-11-10.md`, so a
# retirement that broke the matcher could not appear in any trend line. `--skill-arm`
# publishes it into the same artifact the retrieval metrics live in.
#
# Two rules this block exists to keep:
#
#   * **One scorer, not two.** `eval/run_skill_match_eval.py` already implements the
#     hit@1 rule, the labelled denominator and the embed re-order, and its own tests
#     (`tests/test_skill_match_eval.py`, `tests/test_skills_search_embed_rerank.py`)
#     pin them. This arm imports and calls those callables; the number it publishes is
#     the number that module publishes. A second implementation here would agree today
#     and drift silently, which is the defect #4031 was opened for.
#   * **Report-only, in the strongest available sense.** The arm is not a term of
#     `matches_production_defaults` (`build_run_config` below, whose six terms are all
#     retrieval knobs against `RECALL_*` constants), so `app/uptake.py`'s
#     `retrieval_gate()` keeps every `--skill-arm` night in its non-regression pool; and
#     `skill_hit_at_1` is absent from `workers/sources/automod_regression.py::ARMED_METRICS`,
#     so a collapse in it cannot move a promotion verdict. Both halves are pinned in
#     tests; #4399's step 6 two-night watch is DISCHARGED, not owed: four nightly points
#     2026-11-26..29 each carry 0.7222 over 54 labelled turns, and still nothing gates on it.
SKILL_ARM_KEY = "skill_hit_at_1"
SKILL_ARM_NAME_KEY = "skill_arm_name"
SKILL_ARM_NOTE_KEY = "skill_arm_note"
SKILL_ARM_LABELLED_KEY = "skill_arm_labelled_turns"
#: The arm `eval/run_skill_match_eval.py --tool-arm` publishes as `tool_embed_w2`:
#: `tool_arm(True)` at its declared defaults (`weight=2.0`, `k=16`). That same command
#: also publishes `tool_lexical` (0.481 against this arm's 0.722), and production serves
#: the re-order (`config.yaml` `skills: search_embed_rerank: true`), so the nightly
#: number is the re-ordered one — recorded by name in the artifact for the same reason.
SKILL_ARM_NAME = "tool_embed_w2"
SKILL_ARM_QUERIES = HERE / "skill_match_queries.yaml"


class SkillArmUnavailable(RuntimeError):
    """The arm cannot be scored; the artifact records null and the line reads `absent`."""


def score_skill_arm(queries_path: Path | str | None = None) -> dict:
    """The skill-matcher scorer's own report dict for the arm this nightly publishes.

    Every step is `eval/run_skill_match_eval.py`'s: `load_records`, `active_skill_names`
    plus `check_labels`, `tool_arm(True)`, `score`. The stale-label check is not
    decoration — the runner prints the offending labels and `return 2` rather than score
    them, and a retired skill left in the corpus silently shrinks the labelled
    denominator that hit@1 divides by. Raising here is the in-process form of that exit
    code, so a re-label owed reaches the nightly as `skill=absent` naming the label
    rather than as a hit@1 move.

    Raises `SkillArmUnavailable` for a refusal the runner would exit 2 on, and lets
    anything else (unreadable file, unparseable YAML, an embedder that never answers)
    propagate as itself. `attach_skill_arm` turns all of it into a null.
    """
    from eval import run_skill_match_eval as skill_eval

    path = Path(queries_path) if queries_path else SKILL_ARM_QUERIES
    records = skill_eval.load_records(path)
    stale = skill_eval.check_labels(records, skill_eval.active_skill_names())
    if stale:
        raise SkillArmUnavailable(
            f"{len(stale)} stale skill label(s) in {path}, e.g. {stale[0]}")
    return skill_eval.score(records, skill_eval.tool_arm(True))


def attach_skill_arm(summary: dict, *, enabled: bool,
                     queries_path: Path | str | None = None) -> bool:
    """Write the arm's fields into `summary["overall"]`; return whether they were written.

    `enabled=False` writes NOTHING, which is the clause: a default run has to stay
    byte-comparable with the nightly series since 2026-09-23, where no `skill`-bearing
    key exists. A `null` on an unasked arm would also read as "scored, found nothing".

    When enabled the key is always present and null on any failure — `score()`'s own
    `rate()` returns None over a zero labelled population, so the three shapes that mean
    "no verdict" all land as null and none as 0.0 — `skill_arm_note` carries why, because
    an absent number nobody can explain gets re-measured by hand at 06:30, and
    `skill_arm_absent_streak` (#4715) counts how many nights running it has been null.
    Counting happens here rather than in `main`, whose statements between this call and
    `write_text` are a byte-pinned projection window.
    """
    if not enabled:
        return False
    overall = summary["overall"]
    try:
        report = score_skill_arm(queries_path)
        hit1 = report.get("hit@1")
        labelled = report.get("labelled_turns")
        note = (None if hit1 is not None else
                f"the scorer published no hit@1: {labelled} labelled turn(s) in the corpus, "
                f"so there is no denominator to divide by")
    except Exception as exc:  # noqa: BLE001 — a report-only arm never fails the run
        hit1 = labelled = None
        note = f"{type(exc).__name__}: {exc}"[:400] or type(exc).__name__
    overall[SKILL_ARM_KEY] = hit1
    overall[SKILL_ARM_LABELLED_KEY] = labelled
    overall[SKILL_ARM_NAME_KEY] = SKILL_ARM_NAME
    overall[SKILL_ARM_NOTE_KEY] = note
    overall[SKILL_ARM_ABSENT_STREAK_KEY] = skill_arm_absent_streak(
        EVAL_BASELINES_DIR, current_null=hit1 is None)
    return True


def skill_arm_line(overall: dict) -> str:
    """The printed arm line, and the `absent` spelling the skill quotes verbatim.

    Shaped by `unverified=absent` (`_cf_unverified_text` above): "the arm could not be
    scored" and "the arm scored zero hits" are different facts and only one of them is a
    pass, so the failure prints the word `absent` and the reason, never
    `skill_hit_at_1=0`. The denominator rides on the line for the same reason #763 put
    `(n=50/81)` on the others. From the second consecutive absent night (#4715) the absent
    spelling also carries the re-label instruction; both spellings are otherwise byte-fixed.
    """
    value = overall.get(SKILL_ARM_KEY)
    if value is None:
        note = overall.get(SKILL_ARM_NOTE_KEY) or "the arm reported no value"
        return f"         skill arm: skill=absent ({note}){_skill_arm_relabel(overall)}"
    return (f"         skill arm: skill={value}  "
            f"(hit@1 over {overall.get(SKILL_ARM_LABELLED_KEY)} labelled turns, "
            f"arm={overall.get(SKILL_ARM_NAME_KEY)})")


def build_parser() -> argparse.ArgumentParser:
    """The CLI's parser, as a function so a test can read its real defaults.

    A test that hand-mirrors these `add_argument` calls asserts about values it
    set itself and cannot fail (`tests/test_eval_scorer.py::test_eval_defaults_are_productions`
    is that tautology, and #999 tracks it). Reading this parser is the only
    check that can catch drift, which is why it is a function and not a line
    inside `main()`.

    Every retrieval knob defaults to the production constant it names, imported
    from `agent_mcp.vault`. The nightly eval used to run `graph_rerank=False,
    alpha=0.5` against a production that measured differently — it measured a
    configuration nothing serves, so a retrieval regression could not show up in
    it (2026-09-03 review; the CLI half was fixed in 59cd7bf, `run_eval()`'s
    signature in #498). Say "whatever the constant says" rather than naming a
    value: `RECALL_GRAPH_RERANK` is False today (agent_mcp/vault.py:144-168, the
    2026-09-04 sweep), and a stale comment above its read in `_vault_recall`
    still claims default-on — that comment is #1001.

    `--seed-top-k` is here because the parity flag has to be able to go false.
    A `RECALL_SEED_TOP_K == RECALL_SEED_TOP_K` term would reproduce #1000's
    `and not args.no_graph` defect one constant over — a conjunction can only be
    falsified by something that is not itself the constant — and the flag that
    cannot fail is why a run seeded at 5 against a production seeded at 10
    reported `matches_production_defaults: true` for eight days (#843).
    """
    ap = _add_linked_notes_arg(argparse.ArgumentParser())  # #4033, defined at file end
    ap.add_argument("--queries", default=str(HERE / "vault_recall_queries.yaml"))
    ap.add_argument("--label", default="baseline", help="Label embedded in the output filename")
    ap.add_argument("--notes", default="", help="Free-text notes saved with the run (e.g. config knobs)")
    ap.add_argument("--limit", type=int, default=20)
    # Defaults ARE production's, imported from agent_mcp.vault — see the
    # build_parser() docstring for why naming a value here would go stale.
    # Deliberately not defaulted to production: `RECALL_EXPAND_GRAPH` is False,
    # and the eval scores recall with the graph expanded on purpose. Whether
    # this run equals production is stated by `expand_graph_matches_production`
    # instead of by the parity flag (#1000).
    ap.add_argument("--no-graph", action="store_true",
                    help=f"Disable expand_graph (eval default: on; production: {RECALL_EXPAND_GRAPH})")
    ap.add_argument("--no-graph-rerank", dest="graph_rerank", action="store_false",
                    default=RECALL_GRAPH_RERANK,
                    help=f"Disable graph-vote re-ranking (production: {RECALL_GRAPH_RERANK})")
    ap.add_argument("--no-dup-metrics", action="store_true",
                    help="skip the duplicate-slot metrics (#2271). The stage is report-only "
                         "and ON by default: it costs one file read per returned slot plus a "
                         "pairwise word-5-gram shingle Jaccard over the returned top-K (20 "
                         "slots, not the corpus). The flag exists to A/B the run's own wall "
                         "clock, not to switch behaviour — nothing it reads can reorder, drop "
                         "or re-score a slot.")
    ap.add_argument("--collapse-dups", action="store_true",
                    help="paired ablation arm (#2271): ALSO score each query with one slot "
                         "per near-duplicate cluster — newest front-matter timestamp first, "
                         "gold identity preserved — at the same slot budget, and record the "
                         "paired scores beside the slots freed. OFF by default, deliberately: "
                         "assembly behaviour stays off until this flag's OWN paired run beats "
                         "the paired baseline on mrr_doc by 0.05 with ndcg10 not lower and "
                         "doc_hit_rate inside the paired interval. Not the video's numbers.")
    ap.add_argument("--alpha", type=float, default=RECALL_RERANK_ALPHA,
                    help=f"Re-rank alpha: 1.0=pure QMD, 0.0=pure graph (production {RECALL_RERANK_ALPHA})")
    ap.add_argument("--demote-factor", type=float, default=None, help="Daily-log demote factor (default uses module constant 0.4)")
    ap.add_argument("--graph-top-k", type=int, default=RECALL_GRAPH_TOP_K,
                    help=f"Graph expansion breadth (production {RECALL_GRAPH_TOP_K})")
    ap.add_argument("--graph-hops", type=int, default=RECALL_GRAPH_HOPS,
                    help=f"Graph expansion depth (production {RECALL_GRAPH_HOPS})")
    ap.add_argument("--seed-top-k", type=int, default=RECALL_SEED_TOP_K,
                    help=f"How many query entities become recall seeds "
                         f"(production {RECALL_SEED_TOP_K})")
    # The djev adoption arm. Note the honest caveat before reading a result
    # off it: the labelled set is 20 queries / 50 doc labels and the noise
    # floor is 0.02 MRR (the eval block above `RECALL_QMD_FUSION`, `agent_mcp/vault.py:216`), so this eval can adjudicate
    # a LARGE win or a LARGE loss and nothing in between.
    ap.add_argument("--djev-rerank", dest="djev_rerank", action="store_true",
                    default=RECALL_DJEV_RERANK,
                    help=f"Re-rank the head of the pool through djev "
                         f"(production {RECALL_DJEV_RERANK})")
    ap.add_argument("--djev-rerank-top", type=int, default=RECALL_DJEV_RERANK_TOP,
                    help=f"How many top documents djev re-orders "
                         f"(production {RECALL_DJEV_RERANK_TOP}, ceiling 16)")
    # Measuring the no-graph baseline on purpose is legitimate — it is how the
    # blind spot above was found. Everything else that reaches an empty corpus
    # got there by accident and must not be handed a well-formed score sheet.
    ap.add_argument("--allow-empty-corpus", action="store_true",
                    help="Score even when the fact tree / graph store is empty "
                         "(records corpus_ok: false)")
    ap.add_argument("--no-counterfactual", dest="counterfactual", action="store_false",
                    default=True,
                    help="Skip the perturbed twin of every query (halves the "
                         "run; summary then carries null counterfactual rates)")
    # Report-only arm (#4399), deliberately NOT a knob: no retrieval parameter of this
    # run changes, so `matches_production_defaults` stays true and the night keeps its
    # place in `app/uptake.py`'s pool. The cost is real and separate — 208-ish skill
    # vectors plus one embed per turn at ~150 ms
    # (`eval/run_skill_match_eval.py:_build_vectors`, `app.qwen3_embed`), cached under
    # `DATA_ROOT/eval/skill-embed-cache.json` — and it is NOT in
    # `tests/test_eval_corpus_guard.py`'s wall-clock arithmetic, which derives the
    # nightly ceiling from the retrieval gold set only. That is why #4399's timing check
    # is a human clause against a live run rather than a guard.
    ap.add_argument("--skill-arm", action="store_true",
                    help="Also score eval/skill_match_queries.yaml through "
                         "eval/run_skill_match_eval.py's own scorer (the "
                         "tool_embed_w2 skills_search arm) and record "
                         "summary.overall.skill_hit_at_1; report-only, adds no "
                         "retrieval knob")
    add_djev_scan_arg(ap); return ap  # #4888: flag and return share one line, for the same reason as the loop's append — the corpus guard pins this slice byte-for-byte


def build_run_config(args: argparse.Namespace) -> dict:
    """What this run was scored with, and whether that is what production serves.

    One module-level callable rather than an inline expression in `main()` for
    two reasons. It is the only place the parsed CLI meets the production
    constants, so it has to be reachable without a corpus — `main()`'s version
    of this conjunction could only be read off a finished baseline file, which
    means testing the flag costed a retrieval run and no test paid it, which is
    how the conjunction lost the seed count in the first place and stayed
    missing it while every artifact it stamped read `true`.

    `matches_production_defaults` is a conjunction over the parsed values
    against the constants — never one constant against itself, and never a CLI
    flag against itself. `and not args.no_graph` used to sit at the end of it: a
    `store_true` flag compared with its own absence, true on every run that did
    not pass the flag, so it could only ever turn the verdict off and could
    never disagree with production (#1000). Every term below is now a parsed
    value against an imported `RECALL_*` constant, except #4888's scan-cap term, which has no production constant to compare against and so reads against this file's own off-default.

    `expand_graph` is deliberately NOT a term of that conjunction. Production
    defaults it False while the eval runs it on as a measurement choice, so the
    honest claim is its own field, `expand_graph_matches_production`, computed
    against `RECALL_EXPAND_GRAPH` — false on the default invocation, true only
    for a `--no-graph` run. Folding it into the conjunction instead would label
    every nightly run a non-production configuration, which is a different claim
    from the honest one.

    `semantic_seeding` is a second field of that same shape, for a knob that
    cannot be a conjunction term at all: #1486 (`dbfde750`, 2026-09-25) made the
    seed list the scores are built from union the lexical head with up to `k`
    semantic seeds, and it is read from `retrieval.entity_seeding.semantic`
    through `semantic_seed_k()`, not from argparse and not from a `RECALL_*`
    constant. So there is no parsed value to compare, and a term comparing the
    accessor with itself would be #1000 again. What the artifact owes the reader
    is not a parity verdict but the configuration itself — which is also what
    #843 was missing when the conjunction had no seed count: a night can now be
    asked which seeding defined its `seeds_extracted` instead of being assumed
    to have used today's. The night of 2026-09-25 (seeding off) and the night of
    2026-09-26 (seeding on) both read `matches_production_defaults: true` and
    are not comparable on the entity leg — that is what this field is for.

    `observed_ranker` is a third field of that same non-conjunction shape, and it
    is the one that cannot be a knob at all: it records which engine ORDERED the
    pool, which config decides and the hardware obeys or does not, so no parsed
    value exists to compare. Before #3754 the only ranker in an artifact was the
    requested `djev_rerank` flag, and the outage of 2026-10-31 → 2026-11-01 — every
    recall answered by qmd's cross-encoder because djev was down while
    `djev.enabled` stayed true — is precisely a night that an artifact could not
    confess to. `app/uptake.py` bands on this field for the same reason it bands on
    the seeding one: a step in the measurement definition is a step the gate exists
    to detect, and it cannot detect what the file does not record.
    """
    expand_graph = not args.no_graph
    return {
        "expand_graph": expand_graph,
        # Computed against production's constant, not against the flag that set
        # it. The default run expands the graph; production does not.
        "expand_graph_matches_production": expand_graph == RECALL_EXPAND_GRAPH,
        "graph_rerank": args.graph_rerank,
        "rerank_alpha": args.alpha,
        "graph_top_k": args.graph_top_k,
        "graph_hops": args.graph_hops,
        # The count the records' `seeds_extracted` were sliced at, in the
        # artifact itself: a baseline can now be asked how many seeds it scored
        # with instead of being assumed to have used the current constant.
        "seed_top_k": args.seed_top_k,
        # The OTHER half of what the seeds were (#1547): `seed_top_k` is the
        # lexical width, and since #1486 the seed list is that head UNIONED with
        # up to `k` semantic seeds, so `seed_top_k: 10` no longer says how many
        # seeds a record holds. Read through production's own accessor, so the
        # artifact and the recall under test cannot report different seedings.
        # A sibling field, never a term of the conjunction below: the
        # conjunction's shape is `args.<knob> == RECALL_<KNOB>`, and this knob is
        # neither parsed nor a constant — `expand_graph_matches_production` above
        # is the precedent for a knob that config owns.
        "semantic_seeding": _semantic_seeding_record(),
        # WHICH ENGINE ACTUALLY ORDERED THE POOL (#3754), as opposed to the two
        # knobs below, which record only what was asked for. `djev_rerank` is a
        # parsed flag and `recall_reranker()` reads `app/djev.py::enabled()`, which
        # asks config.yaml whether djev is switched on rather than whether it
        # ANSWERS — so the night of 2026-11-01 06:06, run inside the 10-31 16:40 →
        # 11-01 09:45 outage with `djev.enabled: true` at config.yaml:75, was
        # answered end to end by qmd's cross-encoder and said nothing about it.
        # The only honest source is the recall's own counters (`qmd_health
        # .note_ranker` / `djev_fallbacks`), which is what the accessor reads. A
        # sibling field like `semantic_seeding` above, never a term of the
        # conjunction below: nothing parsed on the CLI can agree or disagree with
        # it, and `args.djev_rerank == RECALL_DJEV_RERANK` staying in the
        # conjunction is exactly the parity verdict this field does NOT replace.
        "observed_ranker": _observed_ranker_record(),
        "djev_rerank": args.djev_rerank,
        "djev_rerank_top": args.djev_rerank_top, DJEV_SCAN_KEY: djev_scan_requested(args),  # #4888: recorded by name, on this line so `"matches_production_defaults"` below keeps its cited line number
        # #2271's two knobs, recorded as configuration and deliberately NOT terms
        # of `matches_production_defaults` below: the slot metric is an eval-side
        # measurement of the returned set, not a recall knob production serves, so
        # comparing it against a `RECALL_*` constant would be #1000's defect again.
        # What the artifact owes the reader is which stage produced the numbers.
        # getattr, not attribute access: a caller holding a hand-built namespace
        # (test_djev_rerank_arm.py does) has never heard of these knobs, and "did
        # not ask" means the default — metric on, arm off — not an AttributeError
        # from a config recorder.
        "report_dups": not getattr(args, "no_dup_metrics", False),
        "collapse_dups": getattr(args, "collapse_dups", False), "linked_notes": getattr(args, "linked_notes", "off"),
        "dup_threshold": _dup.DUP_JACCARD_THRESHOLD,
        "dup_calibration_agreement": _dup.calibration_agreement(),
        "matches_production_defaults": (
            args.graph_rerank == RECALL_GRAPH_RERANK
            and args.alpha == RECALL_RERANK_ALPHA
            and args.graph_top_k == RECALL_GRAPH_TOP_K
            and args.graph_hops == RECALL_GRAPH_HOPS
            # The term whose absence is #843: 5 against 10 used to read `true`.
            and args.seed_top_k == RECALL_SEED_TOP_K
            # An arm run is NOT production, and the artifact has to say so or
            # a djev-reranked baseline is comparable with a plain one by
            # accident. `djev_rerank_top` is deliberately not a term: it means
            # nothing while the arm is off, and a conjunction that can be
            # falsified by an inert knob is #1000's defect one constant over.
            and args.djev_rerank == RECALL_DJEV_RERANK and djev_scan_requested(args) == DJEV_SCAN_OFF  # #4888's seventh term, compared with THIS file's off-default: production has no scan knob, so an on-run is asymmetric by construction (#1000 shape)
        ),
    }


def main() -> int:
    args = build_parser().parse_args()

    spec_file = Path(args.queries)
    spec = yaml.safe_load(spec_file.read_text())
    queries = spec.get("queries") or []
    # #1412: a corpus carrying reserved holdout ids is scored only by the paired
    # check's holdout leg, and never under a label the nightly readers glob. The
    # refusal names counts and the label, never an id.
    refused = holdout.refusal(queries, args.label, os.environ, LLOYD_HOME)
    if refused:
        print(f"[fatal] {refused}", file=sys.stderr)
        return 2
    leg = "holdout" if holdout.is_holdout_corpus(queries, LLOYD_HOME) else "dev"
    print(f"[info] loaded {len(queries)} queries from {spec_file}")

    try:
        corpus = _corpus_provenance()
    except StoreUnavailable as exc:
        # Distinct from the empty case on purpose, and deliberately NOT
        # bypassable by --allow-empty-corpus: "I could not read the store" and
        # "the store is empty" are different facts about the world, and a flag
        # that means the second must never silently excuse the first.
        sys.stdout.flush()   # keep the fatal line after the context it follows
        print(f"[fatal] knowledge-graph store unreadable: {exc}", file=sys.stderr)
        print(f"        kg_db      = {VAULT_KG_DB}", file=sys.stderr)
        print(f"        facts_root = {VAULT_FACTS_ROOT}", file=sys.stderr)
        print("        --allow-empty-corpus does not apply: this store did not "
              "open at all.", file=sys.stderr)
        return 3

    # Two halves, one flag. The fact half is exactly the rule that has always
    # been here — an empty graph scores like a healthy one on the document
    # metrics. The doc half is #1374: a run whose vector count is zero scored
    # every `doc_hit` against an index that could not answer, which is the same
    # indistinguishability one directory over. An *unknown* count is neither:
    # `doc_corpus.doc_ok` answers True for it and the artifact says `doc: null`,
    # so a daemon that is simply down cannot fail a run it never served.
    fact_half_ok = bool(corpus["edges_active"]) and bool(corpus["entities"])
    doc_half_ok = doc_corpus.doc_ok(corpus)
    corpus_ok = fact_half_ok and doc_half_ok
    if not corpus_ok:
        if not args.allow_empty_corpus:
            sys.stdout.flush()
            print("[fatal] empty corpus — refusing to score. An empty graph "
                  "scores identically to a healthy one on mrr_doc, ndcg10 and "
                  "doc_hit_rate, so the result would be indistinguishable from "
                  "a real run.", file=sys.stderr)
            if not fact_half_ok:
                print(f"        facts_root = {VAULT_FACTS_ROOT}  "
                      f"(entity_dirs={corpus['entity_dirs']})", file=sys.stderr)
                print(f"        kg_db      = {VAULT_KG_DB}  "
                      f"(entities={corpus['entities']}, "
                      f"edges_active={corpus['edges_active']})", file=sys.stderr)
            if not doc_half_ok:
                # Named separately, because the two halves need different fixes
                # and the operator reading this decides which one to chase.
                print(f"        doc corpus = vectors=0 on the daemon at "
                      f"{(corpus.get(doc_corpus.DOC_KEY) or {}).get('health_url')} "
                      f"(index={(corpus.get(doc_corpus.DOC_KEY) or {}).get('index_path')}) "
                      "— every doc_hit in this run is an empty index, not a "
                      "retrieval result (#1374).", file=sys.stderr)
            # The half named here is the half the flag is being offered for:
            # "measure the no-graph baseline" is the wrong advice when the graph is
            # intact and the vector index is what came back empty.
            print("        Pass --allow-empty-corpus to measure the "
                  f"{'no-graph' if not fact_half_ok else 'empty-document-corpus'} "
                  "baseline deliberately.", file=sys.stderr)
            return 2
        print("[warn] empty corpus, proceeding under --allow-empty-corpus; "
              "this run records corpus_ok: false")

    records = run_eval(
        queries, limit=args.limit,
        # NOT `== RECALL_EXPAND_GRAPH`: production defaults the knob off, and
        # scoring the eval with the graph closed is a different measurement, not
        # a parity fix. #1000 makes only the claim honest.
        expand_graph=not args.no_graph,
        graph_rerank=args.graph_rerank,
        rerank_alpha=args.alpha,
        demote_factor=args.demote_factor,
        graph_top_k=args.graph_top_k,
        graph_hops=args.graph_hops,
        seed_top_k=args.seed_top_k,
        djev_rerank=args.djev_rerank,
        djev_rerank_top=args.djev_rerank_top, djev_scan=djev_scan_requested(args),  # #4888, one line like its signature
        counterfactual=args.counterfactual,
        # #2271: the slot-duplication stage (on by default, report-only) and the
        # paired collapse arm (off by default). Both recorded in the artifact by
        # `build_run_config`, so a night can be asked which of the two it ran.
        report_dups=not args.no_dup_metrics,
        collapse_dups=args.collapse_dups, linked_notes=getattr(args, "linked_notes", "off"),
    )
    # The collection list is resolved HERE for the same reason the ceiling is: only
    # `main` knows which index this run scored, and `summarize` must stay a function
    # of what it is handed (#1599). Read after scoring, from the file
    # `doc_corpus.index_path_for` names — the one the run's own doc-corpus identity
    # block describes — so a pinned run reads its snapshot and a run that cannot name
    # one reports no verdict rather than the live index's collection list.
    summary = summarize(records, collections=doc_corpus.deployed_collections())
    # The gold-side ceiling (#654), read HERE and not inside `summarize`: the
    # artifact has to be checked against the labels THIS run was scored against
    # (`labels_sha256`), and `summarize` is a pure function of its records that
    # eleven other callers and tests depend on it remaining. `summarize` has already
    # placed the keys with nulls, so this is a fill, not a reshape — and it happens
    # before `out` is assembled, so every consumer of `summary["overall"]` below
    # (`over_budget`, `print_table`, the written JSON) sees one consistent object
    # rather than two snapshots of it.
    _ceiling_fields = ceiling_context(
        queries,
        # The ids that were actually scored, not the ids that were asked about: an
        # errored query has no score to normalize, so including it would widen the
        # ceiling's denominator past the metric's.
        scored_ids=[r["id"] for r in records if not r.get("error")], records=records)
    _normalize_against_ceiling(_ceiling_fields, summary["overall"])
    summary["overall"].update(_ceiling_fields)
    # #2358, filled here for the same reason the ceiling block is: the audit has to
    # open the live alias table, which `summarize` never does. Two numbers, both
    # reported and neither of them a gate — `workers/sources/automod_regression.py`
    # compares only `FACT_LAYER_METRICS`, so a run carrying these keys is scored on
    # the same three metrics it was scored on before they existed. A run whose store
    # is unreachable (`StoreUnavailable`, e.g. every automod worktree) still writes
    # nulls and still exits 0: the nightly's job here is to make drift VISIBLE, and a
    # nightly that failed whenever the graph was missing would be disabled inside a
    # week, which is how `--verify` ended up with no caller for 12 days.
    _cf_audit_fields, _cf_audit_note = cf_pair_audit_fields()
    summary["overall"].update(_cf_audit_fields)
    if _cf_audit_note:
        summary["overall"]["counterfactual_pair_audit_note"] = _cf_audit_note
    # #1250: a fact leg that read NOTHING is not a fact score of zero. Every
    # per-entity read can fail — `agent_mcp/vault.py:_collect` used to discard
    # each failure with `except Exception: continue`, no log, no counter — and
    # the run then recorded `fact_entity_recall_avg: 0.0` beside `corpus_ok:
    # true` and `errors: 0`, against a corpus naming 315,462 facts. `corpus_ok`
    # could not catch it because it is `bool(edges_active) and bool(entities)`:
    # the graph half only, and `corpus.facts` is the store's index count, not
    # what recall could read. Nulling the metric and flipping `corpus_ok` is
    # what moves it from "a real 0.0 that the paired check turns into a
    # rollback reason for an unrelated commit" to "this arm did not measure".
    # The guard is TOTAL-across-queries on purpose: the healthy arm's per-query
    # fact counts are nineteen 10s and one 1, so a single query at 0 is a
    # legitimate score and must keep its number.
    fact_cov = fact_read_coverage(records)
    fact_leg_vacuous = fact_leg_read_nothing(records, corpus)
    if fact_leg_vacuous:
        summary["overall"]["fact_entity_recall_avg"] = None
        # The interval goes with the rate (#696). A bootstrap over a leg that
        # read nothing returns a tight bracket around zero, and a bracket beside
        # a nulled metric is worse than no bracket: it is a precision claim about
        # a number this run just declared it does not have.
        summary["overall"].setdefault("ci95", {})["fact_entity_recall_avg"] = {
            "ci": [None, None], "n": 0, "kind": "bootstrap",
            "suppressed": "fact leg read nothing on every query (#1260)",
        }
        for cat_summary in summary["by_category"].values():
            cat_summary["fact_entity_recall_avg"] = None
        corpus_ok = False
        sys.stdout.flush()
        print("[warn] the fact leg read NOTHING on every query while the store "
              f"indexes {corpus['facts']} facts — fact_entity_recall_avg is "
              "recorded as null, not 0.0, and this run records corpus_ok: false. "
              "A zeroed fact leg and an empty fact tree are the same reading, "
              "and neither is a measurement of retrieval quality.", file=sys.stderr)
        print(f"        facts_root = {VAULT_FACTS_ROOT}", file=sys.stderr)
        print(f"        kg_db      = {VAULT_KG_DB}", file=sys.stderr)
    # The labelled defect list is a deliverable of #541, not a debug aid: the
    # item's own step 5 is "decide which fix the taxonomy argues for", and that
    # decision needs the labels where the numbers are.
    failures = cf.label_failures(records)

    out = {
        "label": args.label,
        # Which leg of the retrieval eval this run scored (#1412). `holdout` records
        # live only in the paired check's scratch data roots.
        "leg": leg,
        "notes": args.notes,
        "ran_at": datetime.now(timezone.utc).isoformat(),
        "limit": args.limit,
        # The run's retrieval shape and the parity verdict come from
        # `build_run_config`, the one callable where parsed CLI meets production
        # constants — written inline here, the conjunction sat behind a
        # subprocess boundary no test could grade, so nothing pinned it and the
        # seed term was never in it.
        **build_run_config(args),
        "demote_daily_logs": RECALL_DEMOTE_DAILY_LOGS,
        # Which gold this run was scored against (#1637), recorded whether or not a
        # label-agreement artifact exists. The only fingerprint that existed before
        # was `load_artifact`'s `expect_labels_sha256`, which guards the ceiling
        # divisor and so can never fire while no artifact is on disk; `9b028e9`
        # re-pointed 22 gold entity names under ids that never changed, and an audit
        # that joins two nights on `records[].id` could not see it. The reader is
        # `scripts/eval_trend_stats.py`, which key-matches this spelling by contract.
        GOLD_LABELS_KEY: gold_label_fingerprint(
            queries, [r["id"] for r in records if r.get("id")]),
        # Which QUESTIONS it was asked (#1852): the labels hash above cannot see a
        # re-worded query under an unchanged id.
        QUESTIONS_KEY: question_text_fingerprint(records),
        "corpus": corpus,
        "corpus_ok": corpus_ok,
        # What the fact leg read (#1250), recorded on EVERY run — including the
        # healthy ones, where `n_facts_total` is what lets a later "was this arm
        # zeroed?" question be answered without re-running anything. `empty` is
        # the named verdict; the counts are its evidence.
        "fact_leg": {**fact_cov, "empty": fact_leg_vacuous,
                     "facts_in_corpus": int(corpus.get("facts") or 0)},
        # Which frozen record set produced the variants. A selfmod round diffs
        # these two files against each other; recording the path (not just the
        # numbers) is what tells a reader whether two baselines are comparable.
        "counterfactual_records": str(cf.RECORD_PATH),
        "counterfactual_ran": bool(args.counterfactual),
        "counterfactual_failures": failures,
        "identity_keying_evidence": cf.identity_keying_evidence(failures),
        "summary": summary,
        "records": records,
        # The nightly context's ceiling applied to this run's own average
        # (`workers/sources/automod_regression.LATENCY_BUDGET_MS`). A report:
        # `over: true` is a finding to read, never a gate that fails the run —
        # latency is largely qmd's embedding cache, so the paired promotion check
        # compares quality and this compares against a fixed number.
        "latency_budget": over_budget(summary["overall"], CONTEXT_NIGHTLY),
    }
    # The episodic-floor leg (#4404). Runs AFTER the doc leg, so nothing here can
    # touch what the corpus was scored on, and it is report-only in the strongest
    # sense: no value below reads the field, and `attach_episodic_floor_leg` never
    # raises. This is the nightly's only sight of the sessions floor, which no gold
    # label may name; the cost is bounded by EPISODIC_LEG_MAX_ITEMS recall calls
    # (~60 s at this corpus's measured 971 ms per call).
    floor_leg = attach_episodic_floor_leg(out)[EPISODIC_FLOOR_KEY]
    # The skills_search arm (#4399). Attached after every retrieval number above is
    # final, and only when asked for: a run without the flag writes no `skill`-bearing
    # key at all, so the artifact stays byte-comparable with the series since 2026-09-23.
    # Nothing between here and `write_text` reads what it writes — the arm scores a
    # different corpus (`eval/skill_match_queries.yaml`) through a different scorer, and
    # its one failure mode that could reach the run, an embedder that never answers, is
    # caught into a null by `attach_skill_arm`, which also counts it (#4715).
    attach_skill_arm(summary, enabled=bool(args.skill_arm))
    out_path = EVAL_BASELINES_DIR / f"{args.label}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out, indent=2, default=str))
    print(f"[info] wrote {out_path}")
    # #4297: a refused gold-side ceiling reaches the daily note, once per corpus move.
    escalate_refused_ceiling(summary["overall"], queries, baseline=out_path.name)
    print(_corpus_line(corpus))
    # Printed beside the corpus line because the nightly's report is written from
    # this output. An unrun leg says why rather than reading as a 0.000 (#4404).
    if floor_leg["ran"]:
        print(f"Episodic floor leg ({floor_leg['item_source']}, "
              f"n={floor_leg['n_items']}, floor_on={floor_leg['episodic_floors_on']}): "
              f"doc_hit={_fmt_rate3(floor_leg['doc_hit'])}  "
              f"mrr={_fmt_rate3(floor_leg['mrr'])}")
    else:
        print(f"Episodic floor leg: NOT RUN — {floor_leg['reason']}")
    # Printed here rather than inside `print_table` because it is not a retrieval
    # metric: it scores a different corpus and `eval_trend_stats.py`/the paired check
    # must never read it as one. One line, value or `skill=absent` plus the reason, so a
    # nightly whose skill corpus went stale does not read as an unimproved 0.722.
    if args.skill_arm:
        print(skill_arm_line(summary["overall"]))

    print_table(records, summary)
    verdict = out["latency_budget"]
    if verdict:
        flag = "OVER BUDGET" if verdict["over"] else "inside budget"
        print(f"\nLatency: {verdict['latency_ms_avg']:,.0f} ms average vs the "
              f"{verdict['context']} budget of {verdict['budget_ms']:,.0f} ms — "
              f"{flag}. Reported, not gated: quality is what the paired promotion "
              f"check compares; this is the absolute ceiling (#1129).")
    print_failures(failures)
    return 0


# ── #4285: one population per ceiling ratio ──────────────────────────────────
# Appended after `main` rather than beside `_normalize_against_ceiling` so that no line
# `architecture/` cites by number moves (`test_the_harness_stays_line_count_neutral_for_
# cited_prose`); Python resolves these names at call time.

def ceiling_population(art: dict, records: list[dict],
                       scored_ids: list[str] | None = None) -> dict:
    """Per ceiling-bearing metric, the ONE query set both halves of the ratio cover.

    The two halves drop different queries (#4285): the run's score leaves a query with
    no gold on the metric's leg (`_counts_on_leg`, #1663), the ceiling keeps it (its
    `ent_ok`/`doc_ok` admit a gold-less row) and drops a query whose gold was never
    offered. On nightly-20261118 that was 66 vs 55 for `entity_hit_rate` and 79 vs 49 on
    the doc leg, so every ratio was withheld as a population mismatch. Neither set is
    the other's subset, so restricting one half to the other's ids is not enough: the
    population is the INTERSECTION of the ids the run scored a value for and the ids
    `lac.ceiling` states it averaged (`ids[metric]`), and both halves are re-averaged
    over it — the score as the mean of `_metric_value` over those records, the divisor
    as `lac.ceiling(art, ids=<intersection>)`.

    Entry per metric: `score` (matched numerator), `ceiling` (matched divisor), `n` (how
    many queries the score averaged), `ceiling_n` (how many the divisor averaged — the
    population guard compares the two, so it stays a real check rather than an identity)
    and `ids`. `summary.overall.<metric>` is untouched: it stays the full-population
    score, and this block is the reading the ratio was taken over. An errored record is
    never in the population, for the same reason it is not in `scored_ids`.
    """
    measured = lac.ceiling(art, ids=scored_ids)
    stated = measured.get("ids") or {}
    by_id = {r.get("id"): r for r in records
             if isinstance(r, dict) and not r.get("error")}
    out: dict = {}
    for metric in CI_METRICS:
        if measured["values"].get(metric) is None or metric not in stated:
            continue
        matched = [qid for qid in stated[metric]
                   if qid in by_id and _metric_value(by_id[qid], metric) is not None]
        vals = [_metric_value(by_id[qid], metric) for qid in matched]
        divisor = lac.ceiling(art, ids=matched) if matched else None
        out[metric] = {
            "score": round(sum(vals) / len(vals), 4) if vals else None,
            "ceiling": divisor["values"].get(metric) if divisor else None,
            "n": len(vals),
            "ceiling_n": divisor["n"].get(metric) if divisor else 0,
            "ids": matched,
        }
    return out


def attach_ceiling_population(fields: dict, art: dict, records: list[dict] | None,
                              scored_ids: list[str] | None) -> dict:
    """Put `ceiling_population` on the fields `ceiling_context` built, and return them.

    None when the caller handed no records: the population is a fact about a run's
    per-query values, and a caller with only aggregates has none to state.
    """
    fields["ceiling_population"] = (
        None if records is None else ceiling_population(art, records, scored_ids))
    return fields


def _matched_halves(ceil: dict, overall: dict, fields: dict, metric: str
                    ) -> tuple[dict, dict]:
    """The (ceiling, score) halves `_normalize_against_ceiling` divides for `metric`.

    The matched pair from `ceiling_population` when the run stated one, shaped exactly
    like the full halves so the #2014 population guard reads it unchanged; otherwise the
    full halves, which is what a hand-built ceiling or a caller without records gets —
    and there differing n's still withhold the ratio.
    """
    pop = (fields.get("ceiling_population") or {}).get(metric)
    if not isinstance(pop, dict):
        return ceil, overall
    return ({**ceil, metric: pop.get("ceiling"), "n": {metric: pop.get("ceiling_n")}},
            {metric: pop.get("score"), "ci95": {metric: {"n": pop.get("n")}}})


def _matched_suffix(o: dict, metric: str) -> str:
    """The matched population on the printed line, so the page's ratio is not read
    against the full-population ceiling printed beside it (#4285)."""
    pop = (o.get("ceiling_population") or {}).get(metric)
    if not isinstance(pop, dict):
        return ""
    return (f" matched: score={pop.get('score')} ceiling={pop.get('ceiling')}"
            f" n={pop.get('n')}")



# ── #4297: the refused gold-side ceiling, escalated to the daily note ────────

#: How many days of daily notes the dedup reads back. A refusal stands until a person
#: re-runs the labeler, and the nightly runs every morning, so a key read off today's
#: note alone would post one line per night of the gap — the 2026-11-10/12/14 gap was
#: three refused artifacts and nobody told. A month covers every gap on record (the
#: longest, 2026-09-23..28, was six nights); a refusal older than that is re-announced
#: once, which is a reminder rather than a flood.
CEILING_ESCALATION_LOOKBACK_DAYS = 30

#: The head of the daily-note line, so a reader and a test can find the class.
CEILING_ESCALATION_HEAD = "[retrieval-eval] gold-side ceiling refused"


def _newest_ceiling_artifact_sha() -> str | None:
    """`corpus.labels_sha256` of the newest label-agreement artifact, or None when
    there is no artifact or it cannot be read. A read, never a load: the loader is what
    refused it, and the fingerprint is the diagnosis the refusal already printed."""
    try:
        path = lac.newest_artifact()
        if path is None:
            return None
        art = json.loads(Path(path).read_text(encoding="utf-8"))
        return (art.get("corpus") or {}).get("labels_sha256")
    except Exception:
        return None


def escalate_refused_ceiling(overall: dict, queries: list[dict], *,
                             baseline: str | None = None,
                             now: datetime | None = None) -> bool:
    """When `overall.ceiling.kind` is null, append ONE line to today's daily note.

    The consumer `summary.overall.ceiling.remediation` (#4050) never had: the ceiling sat
    refused for three published nightlies (2026-11-10/12/14) while task #82 recorded
    `success`, and nothing reached a file a person reads. This run is the node's only
    consumer, and the line goes through `app.autonomy.append_daily_alert_line`, the shared
    writer — no other vault write. It names the artifact's `labels_sha256`, the live
    corpus `labels_sha256` (the same `lac.labels_sha256(queries)` the loader compared)
    and `ceiling.remediation.command`, verbatim.

    Dedup key: the corpus `labels_sha256`. A refused run whose corpus fingerprint already
    appears in today's note or in any of the previous `CEILING_ESCALATION_LOOKBACK_DAYS`
    notes appends nothing, so a multi-night refusal on one corpus is one line and a corpus
    move is a second. The gate's paired runs and a person's ad-hoc run hit the same key.

    Nothing about the run changes: the ceiling, the exit code and the remediation node
    stay exactly as they were, and every failure here is a False, never a raise — a
    nightly must still write its numbers when the note cannot be read.
    """
    ceil = overall.get("ceiling")
    if not isinstance(ceil, dict) or ceil.get("kind") is not None:
        return False
    try:
        from datetime import timedelta
        from zoneinfo import ZoneInfo

        from app.autonomy import _daily_note_dir, append_daily_alert_line

        corpus_sha = lac.labels_sha256(queries)
        today = (now or datetime.now(ZoneInfo("America/Los_Angeles"))).astimezone(
            ZoneInfo("America/Los_Angeles")).date()
        notes = _daily_note_dir()
        for back in range(CEILING_ESCALATION_LOOKBACK_DAYS + 1):
            note = notes / f"{(today - timedelta(days=back)).isoformat()}.md"
            if note.exists() and corpus_sha in note.read_text(encoding="utf-8"):
                return False
        command = (ceil.get("remediation") or {}).get("command")
        line = (f"{CEILING_ESCALATION_HEAD}"
                f"{f' in {baseline}' if baseline else ''} — every `*_normalized` is null "
                f"until it is re-based. artifact labels_sha256 "
                f"{_newest_ceiling_artifact_sha() or 'none'}, corpus labels_sha256 "
                f"{corpus_sha}; remediation (person-authorised, not the nightly's to "
                f"take): {command}")
        return bool(append_daily_alert_line(line))
    except Exception as exc:  # noqa: BLE001 — a note is never worth the nightly
        print(f"[warn] refused-ceiling escalation not written: {exc}", file=sys.stderr)
        return False


# ── #4033: the linked-notes arm ──────────────────────────────────────────────
# `vault_recall` puts the conversation linker's note-to-note edges on each
# returned document as `linked_notes` (agent_mcp/_document_links.py). `_doc_paths`
# reads `documents[].path` only, so by default this eval is blind to them — which
# keeps every historical baseline comparable, and is also why a default before/
# after run of #4033 measures zero by construction. The arm scores a copy of the
# result whose document list carries the linked notes too; the record's own
# `doc_paths_top10`, the duplicate-slot metrics and every other reader still see
# the ranked list as served. Recorded in the run config as `linked_notes`.
#   tail    linked notes appended after the ranked list, deduped: no ranked
#           document moves, so only doc_recall / doc_hit can change.
#   inline  each linked note right after the document that carries it, the order
#           a reader meets them in: later documents are pushed down, so this is
#           the arm that can regress mrr_doc / ndcg10 and must be read for that.
LINKED_NOTES_MODES = ("off", "tail", "inline")


def _add_linked_notes_arg(ap: argparse.ArgumentParser) -> argparse.ArgumentParser:
    ap.add_argument("--linked-notes", choices=LINKED_NOTES_MODES, default="off",
                    help="#4033 arm: also score the `linked_notes` each returned document "
                         "carries (tail: after the ranked list; inline: after their "
                         "carrier). Default off: the served ranked list only.")
    return ap


def _with_linked_notes(result: dict, mode: str) -> dict:
    """`result` with its documents' linked notes folded into the scored list."""
    if mode not in LINKED_NOTES_MODES:
        raise ValueError(f"linked_notes mode {mode!r} not in {LINKED_NOTES_MODES}")
    docs = (result.get("documents") or []) if isinstance(result, dict) else []
    if mode == "off" or not any(isinstance(d, dict) and d.get("linked_notes") for d in docs):
        return result
    seen = {str(d.get("path", "")) for d in docs if isinstance(d, dict)}
    out: list[dict] = []
    tail: list[dict] = []
    for d in docs:
        out.append(d)
        for link in (d.get("linked_notes") or []) if isinstance(d, dict) else []:
            path = str(link.get("path") or "")
            if not path or path in seen:
                continue
            seen.add(path)
            (out if mode == "inline" else tail).append(
                {"path": path, "linked_from": d.get("path"), "link_type": link.get("type")})
    return {**result, "documents": out + tail}


# ── #4603: the #654 veto verdict, and the reason beside every null ratio ──────
#
# Appended after `main` for the reason #4285, #4297 and #4033 each give in
# `tests/test_eval_ceiling_fields.py::test_the_harness_stays_line_count_neutral_for_cited_prose`:
# no line `architecture/` cites by number may move, and Python resolves these names at
# call time.

#: Key of the machine-readable #654 veto verdict inside `summary.overall.ceiling` (#4603).
#: Named so a consumer and a test reach the same node without restating a sentence.
BELOW_VETO = "below_veto"

#: The head of the `ceiling_notes` reason for a ratio withheld because NO divisor was
#: ever computed for that metric (#4603). A third class beside the two that already have
#: a text — `ceiling is 0.0; score/ceiling undefined` (a divisor that exists and is 0.0)
#: and `population mismatch` (two divisors covering different query sets) — because the
#: three have three different owners: that ceiling, that population, and this instrument
#: not covering that metric at all. Before this the third class had no text, so 7 of the
#: 14 `CI_METRICS` keys — the five `entity_hit_rate_*_carried` rates, `dup_slot_share` and
#: `superseded_slot_share`, none of which appears in the artifact's `values` block —
#: published a null ratio with nothing said about why.
NO_CEILING = "no ceiling"

#: The head of the `ceiling_notes` reason for a ratio withheld because the RUN stated no
#: value for a metric whose divisor does exist. Kept apart from `NO_CEILING` on purpose:
#: the one field whose job is to say why a number is missing must not guess, and an empty
#: numerator is a different fact from an absent divisor — the first is a question about
#: this run, the second about the instrument.
NO_SCORE = "no score"


def _below_veto_record(agreement: dict | None) -> dict:
    """The #654 veto as JSON: the threshold, the key it is read from, and whether a leg's
    raw rate may be blamed for what it is while the figure sits under it.

    `label_agreement_ceiling.sub_veto_advisory` and `print_table`'s `_verdict` have
    compared the all-gold `entity_label_agreement` against `AGREEMENT_VETO` on every run
    since the veto landed, and wrote down only the sentence. A reader of
    `summary.overall.ceiling` could see `"entity_label_agreement": 0.3511` and could know
    the threshold was 0.80 only by importing the labeler module, so the one thing that
    decides whether a low `entity_hit_rate` is a retrieval defect at all was available
    exactly to whoever read the page and to nobody parsing the JSON. This node is that
    comparison, taken once, by the same constant the page reads.

    What is NOT here is the agreement figure itself. It is already machine-readable in
    the same `summary.overall`, at `label_agreement.entity_label_agreement`; a second
    copy of a number is a second number that can disagree, so each leg names the key it
    was judged on instead of restating what it found there.

    Three states per leg, and the third is the one every published nightly is in today:
    `measured: true, below_veto: true, blameable: false` is the veto in force;
    `measured: true, below_veto: false, blameable: true` is a labeler set the run can be
    held to; and `measured: false` with both flags null is no comparison having run —
    which the veto must not answer by assuming, because "nobody measured the labels" and
    "the labels agree" are different excuses for the same low number.
    """
    a = agreement or {}
    legs: dict = {}
    for leg in ("entity", "doc"):
        value = a.get(f"{leg}_label_agreement")
        measured = isinstance(value, (int, float)) and not isinstance(value, bool)
        below = (value < lac.AGREEMENT_VETO) if measured else None
        legs[leg] = {"measured": measured, "agreement_key": f"{leg}_label_agreement",
                     "below_veto": below,
                     "blameable": (not below) if measured else None}
    entity = legs["entity"]
    # The headline is the entity leg, because that is the leg #654's veto judges: this is
    # the field the `_verdict` sentence at `print_table` is a rendering of, and the two
    # must not drift into agreeing with each other only by luck. The doc leg rides along
    # beneath, where its own null (a ceiling that measured no doc pool) is visible rather
    # than folded into a fleet-wide flag.
    return {"threshold": lac.AGREEMENT_VETO,
            "agreement_key": "entity_label_agreement",
            "below_veto": entity["below_veto"],
            "blameable": entity["blameable"],
            "legs": legs}


def attach_below_veto(fields: dict) -> dict:
    """Put the veto verdict on the `ceiling` node `fields` carries, and return `fields`.

    Chained by both builders of a ceiling block — `ceiling_context`'s measured return and
    `_ceiling_absent_fields`'s refused one — so a baseline that states a `ceiling` always
    states the verdict beside it and a reader never branches on the key's absence. It
    reads `fields["label_agreement"]`, which both builders fill, so the flag and the
    figures it judges cannot be written by two different code paths and disagree.
    """
    ceiling = fields.get("ceiling")
    if isinstance(ceiling, dict):
        ceiling[BELOW_VETO] = _below_veto_record(fields.get("label_agreement"))
    return fields


def _no_ceiling_reason(metric: str, ceil: dict) -> str:
    """Why no divisor was computed for `metric`, in the words the ceiling already uses.

    Carried rather than paraphrased, because the ceiling states this in its own block and
    a second sentence about it is a second sentence to keep true: a refused ceiling's
    `reason` (the gold labels moved; no artifact; a stub labeler) is the whole
    explanation, and a metric the artifact declares `unmeasured` — today only
    `fact_entity_recall_avg`, named by `lac.UNMEASURED_METRICS` — has its own line in
    `ceiling.unmeasured`. Neither block names the third case, which is a metric outside
    the seven the instrument covers at all, and that one gets the plain statement.
    """
    carried = ((ceil.get("reason") or "").strip()
               or (ceil.get("unmeasured") or {}).get(metric) or "").strip()
    return (f"{NO_CEILING}: {carried}" if carried else
            f"{NO_CEILING}: the gold-label ceiling computes no value for {metric}, "
            "so there is no divisor to divide by")


def _explain_null_ratio(fields: dict, metric: str, ceil: dict,
                        cap, score) -> None:
    """Write the null ratio AND the reason beside it, so a `<metric>_normalized` key is
    never silent (#4603).

    `_normalize_against_ceiling` used to `continue` here, which left two very different
    states with one footprint: the metric the ceiling covers but this run could not
    divide, and the metric the ceiling has never covered. `summarize` presets all 14
    keys, so the second state reached every published baseline, and the 2026-11-26
    nightly is the example — 14 `_normalized` keys null, `ceiling_notes` empty of every
    one of them. `report` prints `(o.get("ceiling_notes") or {}).get(metric)`, so the
    note is the only place a reason for a null ratio can live: nothing reads
    `ceiling.unmeasured` back, and a reason written anywhere else is a reason no page and
    no tool ever shows.
    """
    fields[f"{metric}_normalized"] = None
    notes = fields.setdefault("ceiling_notes", {})
    if cap is None:
        notes[metric] = _no_ceiling_reason(metric, ceil)
        return
    notes[metric] = (f"{NO_SCORE}: this run measured no {metric}, so the ratio has no "
                     f"numerator against a ceiling of {cap}")


#: ── #4702: the paraphrase-invariance arm on the document leg ─────────────────
#: `eval/counterfactual.py` is the eval's only two-sided rater and its own docstring
#: says the verdict is "entity/fact-level only … ``documents`` is never consulted";
#: every one of its 88 perturbations (entity 39 / qualifier 36 / artifact 12 / date 1)
#: holds the rest of the surface fixed, so a surface bag-of-words retriever passes it
#: by construction. The direction that was never asked is INVARIANCE: change the
#: vocabulary, keep the meaning, assert the document answer STAYS. `paraphrase` on a
#: `vault_recall_queries.yaml` entry is that query's second pose, and this arm scores
#: it through the same recall path and the same `_score` doc rule pose A got — no
#: second scorer, because a second scorer is a second opinion nobody can reconcile
#: with the first.
#:
#: Report-only on #4399's precedent for `skill_hit_at_1`: the key sits in no
#: `GOLD_BEARING_LEGS`, no `CI_METRICS`, no `HIT_RATE_METRICS` and no
#: `workers/sources/automod_regression.py`, so it cannot move a promotion verdict
#: before it has a series of its own. And its denominator is its own, the
#: paraphrase-bearing subset: `doc_hit_rate` 0.704 (n=88) and this figure are
#: different questions and must never be read as the same queries rescored.
DOC_HIT_PARAPHRASE = "doc_hit_paraphrase"
DOC_HIT_PARAPHRASE_N = "doc_hit_paraphrase_n"


def _paraphrase_of(spec: dict) -> str:
    """The entry's second pose, or "" when it carries none.

    The value is stripped, not merely tested for the key's presence: `paraphrase:`
    with an empty value is a half-authored entry, and counting it as a bearer would
    put a query that asked nothing into the arm's denominator.
    """
    return str(spec.get("paraphrase") or "").strip()


def _attach_paraphrase_arm(rec: dict, spec: dict, recall_params: dict,
                           linked_notes: str, *,
                           seed_top_k: int = RECALL_SEED_TOP_K) -> None:
    """Score pose B of this query's document answer, when the entry carries one.

    One extra `_vault_recall` with `recall_params` reused verbatim except for the
    query text, and the same `seed_top_k` keyword: the two poses must differ in the
    wording and nothing else, or the difference measures the configuration instead of
    the vocabulary (#843 — an arm served at a different seed width is a comparison of
    two truncations). The verdict is `_score`'s own doc rule on pose B's reply, with
    the same `_with_linked_notes` stage pose A went through; nothing here recomputes a
    hit.

    Null, not false, in two directions. An entry with no doc gold asked nothing of the
    leg, and `summarize` drops it from `doc_hit_rate` the same way through
    `_counts_on_leg` (#1663) — the mark is read from `rec["expected"]["docs"]`, the
    block the record already wrote, so the arm and the leg cannot disagree about what
    was askable. And a pose B that raised is a harness failure, not a retrieval miss:
    `_score` answers `doc_hit: False` for both, so writing it through would turn an
    outage into the very finding this arm exists to establish.
    """
    para = _paraphrase_of(spec)
    if not para:
        return
    try:
        variant = _vault_recall({**recall_params, "query": para},
                                seed_top_k=seed_top_k)
        scored = _score(spec, _with_linked_notes(variant, linked_notes), seeds=[])
        on_leg = bool((rec.get("expected") or {}).get("docs"))
        rec["paraphrase_arm"] = {
            "query": para,
            "doc_hit": (bool(scored["doc_hit"]) if on_leg else None),
            "first_doc_rank": scored["first_doc_rank"],
            "doc_paths_top10": _doc_paths(variant)[:10],
        }
        rec["scoring"][DOC_HIT_PARAPHRASE] = rec["paraphrase_arm"]["doc_hit"]
    except Exception as e:
        rec["paraphrase_arm"] = None
        rec["paraphrase_arm_error"] = f"{type(e).__name__}: {e}"
        rec["scoring"][DOC_HIT_PARAPHRASE] = None


def _paraphrase_arm_fields(records: list[dict]) -> dict:
    """The two published numbers, for `summarize`'s overall block.

    A separate function because this arm's denominator is a subset the doc leg's
    series never sees: `metric_series` and `confidence_intervals` read `doc_hit` over
    every query with doc gold, and #1600/#1663 are the record of what goes wrong when
    a rate is published over a population its readers cannot see. The rate and its `n`
    are `avg` and `len` over ONE list, so they cannot disagree.

    Null, never 0.0, when nothing was scored. A corpus with no `paraphrase` field asks
    the leg nothing, and 0.0 is the sentence "the doc leg has no semantics in it" —
    the finding this instrument might be about to establish, which is precisely why a
    run that asked nothing must not be allowed to say it.
    """
    vals = [r["scoring"].get(DOC_HIT_PARAPHRASE) for r in records]
    hit = [v for v in vals if v is not None]
    return {
        DOC_HIT_PARAPHRASE: (round(sum(hit) / len(hit), 3) if hit else None),
        DOC_HIT_PARAPHRASE_N: len(hit),
    }


# ── #4701: gold-set lexical leakage — the query side of its own gold document ──
# Appended after `main` for the reason #4285, #4297, #4033 and #4603 each give in their
# own header: `architecture/` cites `eval/run_eval.py` lines by number and
# `test_the_harness_stays_line_count_neutral_for_cited_prose` keeps those numbers true, so
# new helpers land below `main` and every edit above it is line-for-line.

#: The probe's function-word list, copied verbatim from
#: `~/obsidian/knowledge/synthesis/probes/2026-11-29-lexical-leakage-probe.py` — the
#: read-only measurement that produced the figures these fields publish (mean query→gold
#: overlap 0.743 over 67 resolvable queries of 88, every content word present verbatim in
#: 15 of them, and `doc_recall` falling 0.733 → 0.513 → 0.471 → 0.333 across the four
#: overlap bands). Copied rather than re-derived because the nightly figure has to BE that
#: measurement restated, and a re-derivation that quietly differed would move the trend
#: line for a reason nobody could name.
#: `tests/test_eval_ceiling_fields.py::test_the_tokenizer_matches_the_probe_that_measured_the_figure`
#: imports the probe and holds the two tokenizers equal over a battery of strings, so this
#: list cannot drift away from the measurement without a red node saying so.
_LEAKAGE_STOP = frozenset("""a an the and or but if then than that this these those of in on at to for from with
without by as is are was were be been being do does did doing have has had having it its it's i you
he she they we me my your his her their our what which who whom whose when where how why not no yes
about into over under out up down off again further once all any both each few more most other some
such only own same so too very can will just should now also via per vs e.g i.e tell me give show
find look check know see want need please get put use using used one two three s t d re ll ve m""".split())

#: The band edges the two counts use. `LEAKAGE_LOW_BAND` is the probe's fourth band — the
#: queries whose gold shares almost none of their words, `doc_recall` 0.333 against 0.733
#: in the top band — and the field name `gold_overlap_below_040_count` bakes the number
#: in, so a re-band changes the field name too. `LEAKAGE_ALL_TERMS_EPS` is the probe's
#: `overlap >= 0.999` cut for "every content word of the query is in its gold document".
LEAKAGE_LOW_BAND = 0.40
LEAKAGE_ALL_TERMS_EPS = 0.999

#: The four published names, in the order a reader meets them on the printed line.
GOLD_LEAKAGE_FIELDS = ("gold_query_gold_doc_overlap_mean",
                       "gold_all_terms_present_count",
                       "gold_overlap_below_040_count",
                       "gold_leakage_n")


def _leakage_tokens(text: object) -> list[str]:
    """The probe's content-word tokenizer: lowercased ASCII alnum runs (with `_` and
    `-` internal), minus the stop list above, minus single characters.

    No `re` here, deliberately: the probe's `[a-z0-9][a-z0-9_\\-]*` is one pass over the
    character classes with no regex engine, so `re` need not join this module's top-level
    imports (which would shift every line the harness cites by number). It is the same
    language — a maximal run of `[a-z0-9_-]` with any leading `_`/`-` dropped is exactly
    what that `findall` returns — and
    `tests/test_eval_ceiling_fields.py::test_the_tokenizer_matches_the_probe_that_measured_the_figure`
    is the check, run against the probe's own `toks` rather than against this sentence.

    Content words only, because the question is how much of a gold document's VOCABULARY
    the query already reuses: a stop word is in every document and measures nothing.
    """
    toks, run = [], []
    for ch in str(text or "").lower():
        if ("a" <= ch <= "z") or ("0" <= ch <= "9") or ch in "_-":
            run.append(ch)
        elif run:
            toks.append("".join(run))
            run = []
    if run:
        toks.append("".join(run))
    return [t for t in (tok.lstrip("_-") for tok in toks)
            if t and t not in _LEAKAGE_STOP and len(t) > 1]


def served_document_pairs(collections: list[dict]) -> list[tuple[str, Path]]:
    """`(normalized name/relative/path, real path)` for every document a deployed
    collection serves — the pool `indexed_paths` projects to strings, with its files.

    The file travels because `_norm` is not reversible: a root or directory named
    `Foo-Bar` normalizes to `foo_bar`, so a pool string cannot be opened, and #4701's
    leakage figures need the served document's TEXT. One walk therefore serves both gold
    readings, and `indexed_paths` is this function's projection — the same reason
    `doc_label_satisfied` exists: a second walker would be a second answer to "what does
    this collection serve".

    Cost is the same as the walk it replaced: `doc_corpus.walk_served` once per
    collection, timed at 1.033 s for the 11,383 served paths on 2026-11-25, and
    `summarize` calls it once per run.
    """
    pairs: list[tuple[str, Path]] = []
    for coll in collections:
        name = str(coll.get("name") or "")
        root = Path(str(coll.get("root") or coll.get("path") or "")).expanduser()
        if not name or not root.is_dir():
            continue
        prefix = _norm(name) + "/"
        # The collection's OWN patterns, not every file under its root (#4575).
        for path in doc_corpus.walk_served(root, coll):
            pairs.append((prefix + _norm(str(path.relative_to(root))), path))
    return pairs


def _served_document_for(label: str, pairs: list[tuple[str, Path]]) -> Path | None:
    """The served document the gold `label` names, or None when no served path matches.

    Matched by `_doc_pair_satisfied`, the scorer's ONE rule for a doc label — the same
    test `_score` grades a returned path with. That, not a path join, is what makes a
    legacy substring label like `qmd` or `autonomy/48-` a document with text: those
    shapes are legal gold (#1662 left them in the corpus and
    `tests/test_eval_corpus_guard.py` pins them), and the synthesis probe that measured
    this corpus by hand resolved only 67 of its 88 queries precisely because it joined
    paths instead of asking the scorer's rule, so its denominator was 21 short of what
    the nightly can resolve.

    SHORTEST served match wins when one label matches several paths, with the string as
    the tie-break so the choice is deterministic rather than walk-order-dependent.
    Measured on the 2026-11-29 corpus: 117 distinct gold labels against 11,618 served
    paths, 14 of those labels matching more than one path and `backlog/` alone matching
    4,791 — so averaging a query against every path its label touches would call most of
    the vault its gold document and report the wrong number.
    """
    exp = _norm(label)
    best_key, best_path = None, None
    for entry, path in pairs:
        if _doc_pair_satisfied(exp, [entry]):
            key = (len(entry), entry)
            if best_key is None or key < best_key:
                best_key, best_path = key, path
    return best_path


def _read_served_document(path: Path) -> str | None:
    """A served document's text, or None when it cannot be read. An unreadable file is a
    NON-resolution, not an empty document: counting it as a document that shares no words
    with its query would be a leakage measurement invented out of a permissions error.
    """
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _gold_document_text(labels: list[str], pairs: list[tuple[str, Path]],
                        cache: dict) -> str | None:
    """The text of every served document these gold `labels` name, joined; None when not
    one of them resolves.

    Joined because `expect_docs` is a list the scorer grades as any-of: a query with two
    gold documents leaks against both, and the union of their vocabulary is what it could
    have been scored on. `cache` holds each label's resolution and each path's text across
    queries — the 88 queries of this corpus share ~120 documents, and the corpus walk is
    the expensive half of this instrument, not the reads.
    """
    texts = []
    for label in labels:
        key = ("label", _norm(label))
        if key not in cache:
            path = _served_document_for(label, pairs)
            cache[key] = None if path is None else cache.setdefault(
                ("text", str(path)), _read_served_document(path))
        if cache[key] is not None:
            texts.append(cache[key])
    return "\n".join(texts) if texts else None


def gold_leakage_fields(records: list[dict],
                        pairs: list[tuple[str, Path]]) -> dict:
    """The three leakage figures, over the queries whose gold document resolved.

    Why this exists: a gold query written by someone who had just read the target note
    inherits that note's words, so the hit can be scored by re-projecting the same lexical
    rays with no semantic transfer — 3DGS's floater, which raises the visible metric from
    the photographed angles while the geometry underneath is wrong (arXiv 2312.00206:
    "adjust[s] the transmittance values of incorrectly placed Gaussians instead of
    altering their positions"). The direction is the awkward one. `gold_doc_unreturnable`
    (#1599) reports labels that DRAG `doc_hit_rate` down, so a bad corpus reads as a worse
    retriever; a corpus drifting toward doc-vocabulary queries reads as a BETTER one. The
    masked companion render of the same corpus took `doc_hit` 0.541 → 0.108 (n=37) once
    the words a query shares with its gold are withheld, and 15 of its 20 hits were
    reachable only from the original wording.

    So these are an instrument property, like the `gold_doc_collections` count and
    `matches_production_defaults` beside them: they describe what the trend line can
    mean. NOTHING gates on them — `workers/sources/automod_regression.py` compares the
    metrics it compared before they existed, and a nightly that gated on its own gold's
    wording would teach someone to re-word the gold set rather than fix retrieval.

    Three states, none of them 0:
      * `collections` could not be read → all four null, by `gold_instrument_fields`;
      * the walk ran and no gold document resolved → the three figures are null over an
        explicit `gold_leakage_n: 0`, never `mean: 0.0` and `count: 0`, which would claim
        that not one query shares its gold's vocabulary — the opposite of this corpus
        (0.743 on 2026-11-29) and indistinguishable from a retriever that just got harder
        to fool;
      * some resolved → the mean and the two counts, over `gold_leakage_n` = that many.

    `gold_leakage_n` is NEVER the record count, and neither count is ever compared with
    `doc_hit_rate` over the records: different denominators, by design. A query with no
    content word after the stop list has no overlap to compute (0 divided by 0), so it
    joins neither the mean nor the denominator; none of the 88 queries is in that state on
    the 2026-11-29 corpus, where the leanest — `qmd` — still yields one content word.
    """
    overlaps: list[float] = []
    cache: dict = {}
    for rec in records:
        docs = (rec.get("expected") or {}).get("docs")
        if not docs:
            continue
        terms = _leakage_tokens(rec.get("query"))
        if not terms:
            continue
        text = _gold_document_text([str(d) for d in docs], pairs, cache)
        if text is None:
            continue
        in_gold = set(_leakage_tokens(text))
        overlaps.append(sum(1 for t in terms if t in in_gold) / len(terms))
    n = len(overlaps)
    if n == 0:
        return {"gold_query_gold_doc_overlap_mean": None,
                "gold_all_terms_present_count": None,
                "gold_overlap_below_040_count": None,
                "gold_leakage_n": 0}
    return {"gold_query_gold_doc_overlap_mean": round(sum(overlaps) / n, 3),
            "gold_all_terms_present_count": sum(
                1 for o in overlaps if o >= LEAKAGE_ALL_TERMS_EPS),
            "gold_overlap_below_040_count": sum(
                1 for o in overlaps if o < LEAKAGE_LOW_BAND),
            "gold_leakage_n": n}


def gold_instrument_fields(records: list[dict],
                           collections: list[dict] | None) -> dict:
    """The seven gold-side instrument fields, from ONE walk of the served corpus.

    Both readings of the same walk, which is why they are one function:
    `gold_docs_unreturnable` needs the served PATHS to ask whether a label could ever be
    returned, and `gold_leakage_fields` needs the served TEXT of the documents the labels
    resolve to. `summarize` therefore walks the corpus once — the 1.033 s on 2026-11-25
    measured in `indexed_paths`' own docstring — instead of twice, and the two readings
    cannot disagree about what the deployment serves because they are looking at one list.
    No retrieval call is made anywhere in here: this is a property of the gold set and the
    corpus, not of the retriever, which is what lets it be published without scoring.

    `collections is None` — the index could not be read, or the caller passed no list —
    is every field null and `gold_leakage_n` null too: not "the gold set has no leakage"
    and not "there are no queries", but no verdict, which is the same three-state rule
    `gold_doc_line` prints as `[no verdict]` (#1599) and `skill_arm_line` prints as
    `skill=absent` (#4399).
    """
    if collections is None:
        return {"gold_doc_unreturnable": None,
                "gold_doc_unreturnable_query_ids": None,
                "gold_doc_collections": None,
                "gold_query_gold_doc_overlap_mean": None,
                "gold_all_terms_present_count": None,
                "gold_overlap_below_040_count": None,
                "gold_leakage_n": None}
    pairs = served_document_pairs(collections)
    fields = {"gold_doc_collections": len(collections),
              "gold_doc_unreturnable": gold_docs_unreturnable(
                  records, collections, pool=[e for e, _doc in pairs])}
    fields["gold_doc_unreturnable_query_ids"] = list(
        dict.fromkeys(u["query"] for u in fields["gold_doc_unreturnable"]))
    fields.update(gold_leakage_fields(records, pairs))
    return fields


def gold_leakage_line(overall: dict) -> str:
    """The printed leakage line — one line under `gold_docs`, and the exact spelling
    `skills/retrieval-eval/SKILL.md` Step 1 quotes as the required output shape, which
    `tests/test_retrieval_eval_skill_ci_contract.py` compares byte for byte.

    `n=81/88` is the resolved denominator over the queries this run scored, so the page
    shows what the mean was divided by beside the mean. The unmeasured states print the
    reason rather than a zero, for the reason `gold_doc_line` gives: the line a person
    reads at 06:30, not the field a tool greps.
    """
    n = overall.get("gold_leakage_n")
    total = overall.get("n_queries")
    if n is None:
        return (f"  {'gold_leakage':<20}null [no verdict] "
                "(no deployed collection list, so no gold document was resolved)")
    mean = overall.get("gold_query_gold_doc_overlap_mean")
    if mean is None:
        return (f"  {'gold_leakage':<20}mean=null  all_terms=null  below_0.40=null  "
                f"n={n}/{total}")
    return (f"  {'gold_leakage':<20}mean={mean:.3f}  "
            f"all_terms={overall['gold_all_terms_present_count']}  "
            f"below_0.40={overall['gold_overlap_below_040_count']}  "
            f"n={n}/{total}")

# ── #4715: routing a skill-arm absence ─────────────────────────────────────────
# Appended after `main` for the same reason as the #4336 block above: nothing here may move a
# line `architecture/` cites by number (`skill_arm_line` and `main` resolve these names at call
# time, so living here costs nothing). `skill_arm_absent_streak` reads a baselines directory;
# nothing in this block is consulted by `matches_production_defaults` or by the ceiling table.

#: `summary.overall`'s key for how many consecutive newest nightly artifacts report the skill
#: arm as null, the night being written included. Deliberately not a member of `ARMED_METRICS`
#: (`workers/sources/automod_regression.py`), so it cannot move a promotion verdict, and
#: deliberately not a ceiling-table field either: it counts NIGHTS, not turns, and #4399's
#: report-only ruling is the only thing its value is allowed to do.
SKILL_ARM_ABSENT_STREAK_KEY = "skill_arm_absent_streak"

#: Two. One null night is a bad night; the second consecutive one is a stale label nobody has
#: acted on — and the nightly's own acceptance (a Bash call, an artifact-name regex, and the
#: `matches_production_defaults` line) passes on an absent arm, so nothing else in the loop
#: would notice. This is the bound the #4399 owed-check ruling set for an absence to have an
#: owner, and the only reason the count exists.
SKILL_ARM_ABSENT_STREAK_ESCALATES_AT = 2


def skill_arm_absent_streak(baselines_dir=None, *, current_null: bool) -> int:
    """How many consecutive newest `nightly-*.json` artifacts in `baselines_dir` report null.

    `baselines_dir` defaults to `EVAL_BASELINES_DIR`, the directory this run writes into; a
    caller under test passes a fixture. `None` resolves here rather than at the call site so
    a test that monkeypatches `EVAL_BASELINES_DIR` and one that passes a directory see the
    same rule.

    `current_null` is the night being written, and it counts: the first absent night is a
    streak of 1, the next one 2. It is the ONLY night counted from inside a run —
    `attach_skill_arm` walks before `main` reaches `write_text`, so the artifact describing
    this night is not on disk to be walked and cannot be counted twice. The answer is 0 as
    soon as the arm scores — and 0 is written anyway, because a key that says "the walk ran
    and found nothing" is a different fact from a key that is missing.

    **A night with no `skill_hit_at_1` key at all STOPS the count; it does not extend it.** The
    arm reached main at `01766790` (2026-11-25), so `nightly-20261122` through
    `nightly-20261125` carry no such key. Reading a missing key as null — the shape of a
    `.get(k) is None` test — walks straight through every pre-landing night and prints the
    escalation forever against a healthy arm. A missing key means "this corpus predates the
    arm"; a null means "the arm refused", and only the second is what this counts.

    An unreadable artifact stops the walk on the same principle: an unreadable night is an
    unknown one, not an absent arm.
    """
    if not current_null:
        return 0
    root = Path(baselines_dir) if baselines_dir is not None else EVAL_BASELINES_DIR
    n = 1  # the night being written
    for path in sorted(root.glob("nightly-*.json"), reverse=True):
        try:
            overall = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            break
        overall = (overall.get("summary") or {}).get("overall") or {}
        if SKILL_ARM_KEY not in overall:
            break
        if overall[SKILL_ARM_KEY] is not None:
            break
        n += 1
    return n


def _skill_arm_relabel(overall: dict) -> str:
    """The instruction the absent line gains from the second consecutive absence. Otherwise "".

    At streak 0 or 1 this returns the empty string, so both spellings of the arm line stay
    byte-identical to the format strings that shipped before #4715 — the skill quotes them
    "exact, spaces included", and `tests/test_retrieval_eval_skill_ci_contract.py` compares
    them character-for-character rather than trusting the sentence that says so.

    What it names is whatever `summary.overall.skill_arm_note` recorded, which is all an absence
    can name: a stale-label refusal carries the offending label (`score_skill_arm` raises with
    `e.g. <label>`), but an unreadable corpus or an embedder that never answers carries exception
    text with no label in it. Pointing at the note is the strongest instruction both paths can
    honour. Nothing else in the nightly sees an absent arm, so this line IS the routing.
    """
    streak = overall.get(SKILL_ARM_ABSENT_STREAK_KEY)
    if not isinstance(streak, int) or streak < SKILL_ARM_ABSENT_STREAK_ESCALATES_AT:
        return ""
    return (f"  → RE-LABEL OWED: the skill arm has now been absent {streak} nightly artifacts "
            f"running. `eval/skill_match_queries.yaml` names a skill that no longer resolves; "
            "re-label it against `active_skill_names()` before the arm means anything again "
            "(the runbook is `skills/retrieval-eval/SKILL.md`). Why this night refused, as "
            f"the artifact recorded it: {overall.get(SKILL_ARM_NOTE_KEY) or 'no note'}.")


#: `summary.overall`'s dict naming which PUBLISHED ratios came from `score > ceiling`
#: (#4821). Keyed by metric, value `True`, built lazily exactly like `ceiling_notes` so a
#: run that breached nothing publishes no key and every prior artifact's bytes are
#: untouched. Before it, a published `1.2799` was byte-indistinguishable from an ordinary
#: `0.7`: telling retrieval above its ceiling from an ordinary position meant dividing the
#: value back out, which is arithmetic a machine reader does not do — and #2014 is what it
#: looked like when a reader got that arithmetic wrong on a nightly with no second source
#: to check it against. It is a STATE, never a threshold: #4640's standing prohibition
#: keeps it out of every priority decision while the ceiling's `kind` is
#: `gold_label_surrogate`, and nothing in this repo reads it as a gate input.
CEILING_BREACH_KEY = "ceiling_breach"


def _publish_ratio_and_breach(fields: dict, metric: str, score: float, cap: float) -> None:
    """Publish `<metric>_normalized` and, when the score was above the ceiling, say so.

    Split out so the caller stays one line — behaviour above the file's last cited line has
    to be line-for-line, which is why the constants and helpers of #4603, #4702 and #4701
    are appended here too.

    Two things are deliberately NOT done. The value is not clamped to 1.0: a run that beat
    its surrogate is a fact about the run, and binding it would delete the only visible
    sign the artifact ever printed (`score/ceiling=1.2799`). And nothing here writes a
    marker when a ratio is WITHHELD — the arms that withhold one `continue` in the caller,
    so the withheld metric keeps its null and its `ceiling_notes` reason alone; a #2014
    1.28 computed across two query sets says nothing about either population, and one
    artifact must not assert `None` and a breach for the same metric at once.
    """
    fields[f"{metric}_normalized"] = round(score / cap, 4)
    if score > cap:
        fields.setdefault(CEILING_BREACH_KEY, {})[metric] = True


#: The verdict line for the band between `AGREEMENT_VETO` (0.80) and 0.90, where the labels
#: hold well enough to read the run but not well enough to call the rate a clean retrieval
#: result (#4821). It used to send the reporter to "the normalized gap", which is the one
#: instruction #4640 ruled out while the ceiling is `gold_label_surrogate`: a menu-recall
#: floor bounds what a paraphrase could be OFFERED, not what retrieval deserved to find, so
#: a position on it cannot rank what to fix (Step 2b, `skills/retrieval-eval/SKILL.md`).
#: Lives here, not inline, for the same line-neutrality reason as `_publish_ratio_and_breach`
#: — `print_table` is above the last cited line, and this is the page a human quotes. It is a
#: LITERAL, not an f-string over `lac.CEILING_KIND`: `label_agreement_ceiling` imports this
#: module at its line 103, so a module-level read of `lac` is a circular import and every
#: child-process eval run dies at `run_eval.py` import (#2337 shape). If the kind is ever
#: renamed, the two spellings are reconciled by a test, not by an import.
AMBIGUOUS_BAND_VERDICT = (
    "labels partly ambiguous; set priority from the raw entity_hit_rate with its ci95, read "
    "beside entity_label_agreement_when_offered — the normalized ratio is NOT the priority "
    "input while ceiling.kind is gold_label_surrogate")

#: `--djev-scan N` asks, per query, whether each entity the knowledge graph files from
#: the documents THIS query retrieved is the one the question is about — a candidate
#: pool the vector head never saw, which is what `eval/entity_seed_headroom.py` measured
#: and ruled on. OFF by default and eval-side only: no `RECALL_*` constant exists for it
#: and `agent_mcp/vault.py` does not know this flag, so production recall is untouched
#: and an on-run must report `matches_production_defaults: false`.
#:
#: It is a DECIDE ask, not a wider rank pool — #1345's distinction, and it is code:
#: `djev.RANK_MAX_N` is 16 and `rank()` REFUSES anything past the derived canvas split
#: (`app/djev.py:803-804`), so N candidates go out as ceil(N/32) one-question-per-
#: candidate `ask_sync` requests and nothing in `app/djev.py` changes to host this arm.
#: When the engine says it split, the record says so and the names stay in candidate
#: order: scores from different canvas passes do not compare, which is the whole reason
#: this arm has no ordering to publish.
#:
#: LIVES HERE, not inline with the other recall knobs, for the line-neutrality reason
#: `_publish_ratio_and_breach` and `AMBIGUOUS_BAND_VERDICT` above both give: three lines
#: of this file are cited by line number in durable documents. Everything below the last
#: one is free; what had to go above is one call in the per-query loop, the parser's
#: single `add_djev_scan_arg(ap)` line, the config field and one parity term.
DJEV_SCAN_KEY = "djev_scan"
DJEV_SCAN_OFF = 0  # the eval-side default: production serves no scan at all
DJEV_SCAN_DEFAULT_N = 64
DJEV_SCAN_MAX_N = 128
#: Questions per request: the count the engine's own canvas split derives for a
#: decide-shaped ask, `CANVAS_CHUNK_QUESTIONS = SERVED_CANVAS_ROWS //
#: CANVAS_ROWS_PER_RANK_QUESTION` (`app/djev.py:128`), restated as a literal here so the
#: packing is visible in this file and pinned by tests/test_djev_scan_arm.py. Restated
#: rather than imported because the engine does NOT police it on this route: `rank()`
#: raises past the split, while `ask_sync` with more questions "does not fail — the
#: canvas silently drops the excess and the answers come back missing" (its own
#: docstring). Packing at 32 is therefore load-bearing, and `unlabelled` is the field
#: that would show the drop if the split ever moved.
DJEV_SCAN_CHUNK = 32
#: Documents per SQL statement, so the `source_doc IN (...)` list is bounded. Measured
#: on this build: `SQLITE_LIMIT_VARIABLE_NUMBER` is 32,766 (sqlite 3.53.1), so 400 is
#: ~80x headroom here and the chunk is about builds compiled with the older 999-variable
#: default, where a `--limit 2000` run would raise — and an OperationalError caught by
#: the arm's own guard reads as "no candidates", which is the failure this file keeps
#: refusing to allow. `eval/entity_seed_headroom._any_row` chunks for the same reason —
#: its own words, "because sqlite refuses a statement with more variables than its
#: limit" — so the two doc-join readers cannot drift into disagreeing about the bound.
DJEV_SCAN_DOC_CHUNK = 400
#: The labels a `noul` verdict can carry, in the spelling the CLIENT emits. The
#: question is written with a `{"true": …, "false": …}` rubric because that is the
#: only rubric the engine can read for this type — it renders its prompt from
#: `crit.get("true")` / `crit.get("false")` (`agent_mcp/djev.py:261-266`) — but the
#: answer comes back with the rubric's keys thrown away: `_normalize` hard-codes
#: `label="yes" if p >= 0.5 else "no"` (`app/djev.py:307`) from P(yes) alone. Input
#: and output therefore do not share a spelling, and scoring the verdicts against
#: `"true"`/`"false"` — what the first draft of this reader did — called an engine
#: that answered all 64 candidates `answered: false` with `yes: 0`, which is the one
#: ambiguity the `answered` field exists to remove. The rubric spellings stay as
#: aliases on their own side of each pair, so a server that ever starts echoing its
#: own keys cannot flip a verdict, and a label outside both pairs is counted
#: `other`, never as a `no`.
_DJEV_SCAN_YES = ("yes", "true")
_DJEV_SCAN_NO = ("no", "false")


def _djev_scan_n(text: str) -> int:
    """argparse type: `--djev-scan` alone is the default cap, a value is that cap, and
    anything outside `0..128` is refused rather than clamped — 129 candidates is five
    canvas requests per query across an 88-query run, which is a decision."""
    try:
        n = DJEV_SCAN_DEFAULT_N if text is None else int(text)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(f"--djev-scan needs a count, got {text!r}")
    if not (DJEV_SCAN_OFF <= n <= DJEV_SCAN_MAX_N):
        raise argparse.ArgumentTypeError(
            f"--djev-scan takes 0 (off) to {DJEV_SCAN_MAX_N}, got {n}")
    return n


def add_djev_scan_arg(ap: argparse.ArgumentParser) -> None:
    """The flag, one call from `build_parser`. One-for-one with its own line because
    the alternative — the whole add_argument inline — would push the two cited lines
    below it further than they need to go."""
    ap.add_argument("--djev-scan", dest="djev_scan", type=_djev_scan_n,
                    nargs="?", const=DJEV_SCAN_DEFAULT_N, default=DJEV_SCAN_OFF,
                    metavar="N",
                    help=f"eval-only: per query, ask djev one yes/no about each entity "
                         f"the KG files from the retrieved docs (0=off, default cap "
                         f"{DJEV_SCAN_DEFAULT_N}, max {DJEV_SCAN_MAX_N}). Asymmetric by "
                         f"design — production serves no scan — so an on-run reports "
                         f"matches_production_defaults: false")


def djev_scan_requested(args) -> int:
    """The requested cap, `getattr`-read: a hand-built namespace has never heard of
    this knob, and a config recorder must read the default, not raise."""
    return getattr(args, "djev_scan", None) or DJEV_SCAN_OFF


def _djev_scan_store():
    """The store this arm may hold: `app.kg_store.store()` — the `KGStore` INSTANCE, because
    `_query` is its method (`kg_store.py:303`), not the module's (`:1776`). Nothing opens."""
    from app import kg_store
    return kg_store.store()


def djev_scan_candidates(docs, *, store=None) -> dict:
    """Entities the graph files from THESE documents, ACTIVE rows only, both arms.

    Two arms because `edges` files an entity in `source` AND `target` and has no column
    called `entity` — reading one of the two halves the pool silently, which is why
    `entity_seed_headroom` reads both. ACTIVE differs per table and the difference is the
    measurement: `edges` is `expired_at IS NULL`, `facts_idx` is that AND
    `invalid_at IS NULL`, because the contradiction route marks a losing fact `invalid_at`
    without expiring it. An arm that read only `expired_at` would offer candidates the
    classifier never counted, and the A/B would score a different set than the headroom
    that justified it.
    """
    st = store if store is not None else _djev_scan_store()
    pool = sorted({d for d in (docs or []) if d})
    arms = {
        "edges": ("SELECT source AS a, target AS b FROM edges"
                  " WHERE expired_at IS NULL AND source_doc IN ({ph})", ("a", "b")),
        # Both end-columns, both predicates: an invalidated fact is a row the
        # contradiction route retired, and the headroom classifier does not count it.
        "facts": ("SELECT entity AS a FROM facts_idx"
                  " WHERE expired_at IS NULL AND invalid_at IS NULL"
                  " AND source_doc IN ({ph})", ("a",)),
    }
    found: dict[str, list[str]] = {}
    for key, (sql, columns) in arms.items():
        names: list[str] = []
        for i in range(0, len(pool), DJEV_SCAN_DOC_CHUNK):
            chunk = pool[i:i + DJEV_SCAN_DOC_CHUNK]
            for row in st._query(sql.format(ph=",".join("?" * len(chunk))), chunk):
                for ci in range(len(columns)):  # read POSITIONALLY, in SELECT order:
                    name = str(row[ci] or "").strip()  # `KGStore._query` is declared
                    if name:                    # `-> list[Row]` (kg_store.py:303) and a
                        names.append(name)      # `Row` has no `.get`
        found[key] = sorted(set(names))
    return {"n_docs": len(pool), "edges": found["edges"], "facts": found["facts"],
            "union": sorted(set(found["edges"]) | set(found["facts"]))}


def djev_scan_resolve(names, *, resolver=None) -> list[dict]:
    """Canonicalise through `entity_naming.resolve(name, mode="write")`, once per name.

    Write mode and no other: it has no fuzzy arm by design (#340), which is the point —
    the fuzzy route is how a write once landed on the wrong entity. A name that resolves
    to nothing is kept verbatim and reported `is_new`, so the A/B can count how much of a
    query's pool was a name the graph had never heard rather than a known entity the
    vector head missed.

    ONE call per name, including for a test's `resolver`: the injected branch used to
    build its entries with `resolve(n)[0]` and `resolve(n)[1]`, so the node counting how
    often a candidate is canonicalised would have seen twice the production count, and
    the two paths drifted in shape as well as in cost. An injected resolver returns the
    same `(canonical, is_new)` pair and is called exactly once per name, which is what
    lets the seam test count the calls instead of assuming them.
    """
    from app.entity_naming import resolve
    out = []
    for name in names:
        canonical, is_new = (resolver(name) if resolver is not None
                             else resolve(name, mode="write"))
        out.append({"name": name, "canonical": canonical, "is_new": bool(is_new)})
    return out


def _djev_scan_default_ask(state, questions, **kw):
    from app import djev
    return djev.ask_sync(state, questions, **kw)


def _djev_scan_label(answer) -> str | None:
    """One verdict out of whatever the engine returned, canonicalised, or None for no
    verdict at all.

    A `noul` answer's label is `"yes"` or `"no"` (`app/djev.py:307`) — see
    `_DJEV_SCAN_YES` for why the rubric's own `true`/`false` keys are aliases rather than
    the spellings being scored. A bool is normalised to the emitted spelling so a caller
    handing this function a plain True is read the same way the engine's own answer would
    be. Anything else is returned lowercased and unrearranged: an unexpected label is a
    fact for the record to publish as `other`, not something to quietly file under `no`.
    """
    if answer is None:
        return None
    value = (answer.get("label") if isinstance(answer, dict)
             else getattr(answer, "label", None))
    if value is None:
        return None
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value).strip().lower() or None


def djev_scan_ask(query: str, candidates, *, cap: int, ask=None,
                  seam: str = "eval_djev_scan") -> dict:
    """Ask the engine about at most `cap` candidates, 32 to a request, and record enough
    to tell the three outcomes apart.

    `answered` is the fail-open half, and it means ONE thing: at least one candidate came
    back with a verdict. An unreachable engine (`ask_sync` → `None`), an engine that
    skipped every question, and a scan that genuinely matched nothing all have a
    yes-count of zero, so without this flag a whole A/B drawn during the 2026-10-31
    outage shape would read as "the scan found nothing" and the arm would be written off
    by an absence. The three stay separable after the flag as well, and that is what the
    other counters are for: `no_response` counts requests the engine did not answer at
    all, `unlabelled` counts candidates whose question came back with no verdict, and
    `other` counts a verdict in no spelling this reader knows. They close an identity
    against the pool — `yes + no + other + unlabelled == asked_n` — so a run cannot lose
    a candidate between asking and scoring, which is the failure a set of independent
    counters invites. `dropped` is separate from `candidates` because the join's width and
    the cap's cost are different facts, and the A/B needs both to say what the cap is
    worth.
    """
    ask = ask or _djev_scan_default_ask
    pool = list(candidates or [])
    total = len(pool)
    chosen = pool[:cap] if cap and cap > 0 else pool
    questions: dict[str, dict] = {}
    for i, cand in enumerate(chosen):
        questions[f"c{i}"] = {
            "type": "noul",
            "instructions": (f"Retrieval query: {query!r}\n"
                             f"Candidate entity: {cand['canonical']}\n"
                             "Is this entity the person, project, system, tool or place "
                             "the query is asking about?"),
            "criteria": {
                "true": "the query asks about this entity",
                "false": "the query asks about something else",
            },
        }
    # The canvas state is a STRING, because that is the only shape this client has ever
    # been sent: `rank_state` returns one (`djev.py:741-746`), `fact_write_gate.state_for`
    # one (`:466-471`), `eval/djev/replay.py:416` and `run_prefetch_route_eval.py:71` pass
    # one. The server renders the prompt from it, and nothing on this box is witness that
    # a mapping would be read at all — an unread state is a scan asked blind. The query is
    # the half every question in the request shares; each candidate's name rides in its own
    # question. The pool count that used to sit here is not lost, only relocated: it is the
    # record's `candidates` field, which is where a reader of an artifact looks.
    state = f"Retrieval query: {query}"
    named = [c["canonical"] for c in chosen]
    verdicts: dict[str, str | None] = {}
    slots: list[str | None] = []  # one entry per ASKED slot, in candidate order: a
    # `verdicts` keyed by name cannot carry the identity above when two raw names
    # canonicalise to one entity, and the arithmetic has to hold then too.
    requests = 0
    no_response = 0
    cross_chunk = False
    error = None
    for i in range(0, len(named), DJEV_SCAN_CHUNK):
        batch = {f"c{j}": questions[f"c{j}"] for j in range(i, min(i + DJEV_SCAN_CHUNK,
                                                                  len(named)))}
        requests += 1
        out = ask(state, batch, seam=seam, floor=None, timeout=15.0)  # `timeout`, never `timeout_s`: `ask_sync` takes `timeout` (`djev.py:570-575`) and the wrong name raised TypeError, so the arm issued zero engine requests and the record read as a scan that found nothing
        if out is None:
            no_response += 1
        answers = (out.answers if out is not None else {}) or {}  # `ask_sync` returns `Answers | None` and never a dict (`djev.py:570-596`), and an unreachable engine IS `None` — reading `.answers` off the real object is what stops a dict-shaped fake passing for the client
        cross_chunk = cross_chunk or bool(out is not None and out.cross_chunk)
        # No `error` is set here because `ask_sync` has no error path to set it from: the
        # record's own `answered` and `no_response` fields are what separate an engine
        # that never answered from a scan that found nothing.
        for offset, qid in enumerate(batch):
            label = _djev_scan_label(answers.get(qid))
            verdicts[named[i + offset]] = label
            slots.append(label)
    yes = sum(1 for v in slots if v in _DJEV_SCAN_YES)
    no = sum(1 for v in slots if v in _DJEV_SCAN_NO)
    unlabelled = sum(1 for v in slots if v is None)
    return {"asked": named, "asked_n": len(named), "candidates": total,
            "dropped": max(0, total - len(named)), "cap": cap,
            "chunk_size": DJEV_SCAN_CHUNK, "requests": requests,
            "cross_chunk": cross_chunk,
            # The fail-open flag: "at least one verdict came back", whatever its spelling.
            # Zero verdicts is not a scan that found nothing, and the two have the same
            # yes-count. Read off the slots with no verdict, so an engine that answered
            # in a spelling this reader does not know still counts as having answered.
            "answered": (len(slots) - unlabelled) > 0,
            "yes": yes, "no": no,
            # A verdict in no spelling this reader knows. Its only job is to stop a
            # schema drift being read as a `no`, and it is the reason the identity below
            # closes without guessing.
            "other": len(slots) - yes - no - unlabelled,
            "unlabelled": unlabelled,
            # Requests the engine did not answer at all — the dead-socket half of the
            # difference between "unreachable" and "asked and skipped".
            "no_response": no_response,
            "labels": verdicts, "error": error}


def attach_djev_scan_arm(rec: dict, result: dict, *, cap: int, ask=None, store=None,
                         resolver=None) -> dict:
    """Run the scan for one scored query record and attach what it found.

    Called from the per-query loop, after the record's own fields are set, so the scan
    can never change a score — it is an observer of the retrieval that already happened.
    It also never raises: a scan that cannot reach the graph leaves the scored record
    intact and says so in its own field, because an arm that can take down the 88-query
    run teaches the next operator to delete the arm.
    """
    if not cap or cap <= 0:
        return rec
    try:
        # `_doc_paths` is the one reader of the retrieval result's returned-document
        # list, so the scan is joined over exactly the pool the run served.
        docs = _doc_paths(result)
        cands = djev_scan_candidates(docs, store=store)
        resolved = djev_scan_resolve(cands["union"], resolver=resolver)
        got = djev_scan_ask(rec.get("query") or rec.get("id") or "", resolved,
                            cap=cap, ask=ask or _djev_scan_default_ask)
        # The aggregate, not only each name's own `is_new`: clause 2 asks that an
        # unresolvable name be REPORTED unresolved, and a count on the record is what an
        # A/B reader can average over 88 queries without walking every `resolved` list.
        got["unresolved"] = sum(1 for r in resolved if r.get("is_new"))
        got["docs"] = cands["n_docs"]
        got["resolved"] = resolved
    except Exception as exc:  # noqa: BLE001 — an observer must not cost the run its scores
        # Every key the success path publishes, at its empty value. A reader that walks
        # an artifact with `rec["djev_scan"]["other"]` must not KeyError on the one query
        # whose scan raised, and a sweep that counts `no_response` across the run must
        # not silently miss the query that failed — the shapes have to be addable.
        got = {"asked": [], "asked_n": 0, "candidates": 0, "dropped": 0, "cap": cap,
               "chunk_size": DJEV_SCAN_CHUNK, "requests": 0, "cross_chunk": False,
               "answered": False, "yes": 0, "no": 0, "other": 0, "unlabelled": 0,
               "no_response": 0, "labels": {}, "error": f"{type(exc).__name__}: {exc}",
               # `resolved` has an honest empty value; the two counts do NOT. A `docs: 0`
               # here would be the "the scan looked and found nothing" shape this arm has
               # been refusing since its first draft, and the scan never counted anything.
               # Null is the state: not carried, the same reading as `ceiling: null` and
               # the other #3676 absent-field conventions in this file.
               "resolved": [], "docs": None, "unresolved": None}
        rec["djev_scan_error"] = got["error"]  # the same reason as #3676's dup_* keys
    rec[DJEV_SCAN_KEY] = got
    return rec

if __name__ == "__main__":
    sys.exit(main())
