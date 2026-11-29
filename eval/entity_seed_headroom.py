#!/usr/bin/env python3
"""How much entity-seed headroom is reachable by scoring a wide candidate pool? (#4677)

A read-only classifier over one retrieval-eval baseline artifact. It lists every
entity miss and reports, per candidate-set join SEPARATELY, the share of those
misses whose gold entity the join can reach. That share is the item's step 1:
class-(a) is "the gold entity was reachable by some candidate set we could score,
but was not in the seed set", and only class-(a) misses are recoverable by any
scan arm. The item's own stop rule (close if class-(a) is under 30 % of entity
misses) is judged from this number, which is why the number is published per join
rather than as one headline: a headroom that depends on which candidate scope was
chosen cannot be read off a merged figure.

    cd ~/lloyd && .venvs/lloyd/bin/python eval/entity_seed_headroom.py \
        --baseline ~/lloyd-data/eval/baselines/nightly-20261128-20261128-060507.json

Read-only by construction, and it stays that way:

* It issues **no djev call and imports no djev client**. This module measures the
  headroom a djev scan would address; it is not that arm, so the decision-model
  client is never loaded (`tests/test_entity_seed_headroom.py` blocks the import
  in a child interpreter and fails the run if any module named `djev` loads).
* It writes nothing. The baseline artifact is opened for reading only and the run
  leaves it byte-identical (`sha256` is compared before and after in the test).
* It touches no production recall path. The store is opened through
  `app.kg_store.store()`, the only reader of the knowledge graph.

The knowledge graph it joins is the one `app.paths.VAULT_KG_DB` names, so a replay
against a copy is honest and reproducible: point the child at that copy with the
documented `LLOYD_KG_DB` override (`app/paths.py`), the same route
`tests/test_counterfactual_eval.py` uses. The report prints the resolved store path
and `store().stats()` beside its own counts for that reason.

Name resolution goes through `app.entity_naming.resolve(name, mode="write")`,
whose two arms are the store's alias table then its entity registry — deliberately
NOT `mode="read"`, whose third arm is an in-memory fuzzy match. A fuzzy hit would
silently widen the candidate set and make the headroom figure irreproducible from
the two tables it is supposed to be a join over; an alias surface that resolves is
already enough to stop an alias-only gold entity being reported as unresolved.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Iterable

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from app import entity_naming, kg_store  # noqa: E402

# The miss definition: a query that declares gold entities and did not get one of
# them into the seed set. `scoring.entity_hit` is the nightly scorer's own verdict,
# so this classifier does not re-derive matching — it only asks which candidate set
# COULD have reached what the scorer says it missed.
MISS_DEFINITION = "expected.entities non-empty and scoring.entity_hit is false"

# Where the artifact keeps the doc hits it recorded. The nightly artifact stores
# the top 10 paths (`doc_paths_top10`) while `n_docs` counts the whole returned
# pool, so this join sees a slice of the pool, not all of it — see the lower-bound
# caveat the report prints when those two numbers disagree.
HITS_KEY = "doc_paths_top10"

# The three candidate-set joins whose union is class-(a). Each is reported as its
# own number, and the union is labelled as the union so no reader mistakes one
# arm's share for the headroom.
ARM_EDGES = "edges_source_doc"        # gold is an endpoint of an ACTIVE edge filed from a hit
ARM_FACTS = "facts_source_doc"        # gold owns an ACTIVE fact filed from a hit
ARM_SEED_1HOP = "seed_1hop"            # gold is 1 ACTIVE edge away from a seed entity
JOIN_ARMS = (ARM_EDGES, ARM_FACTS, ARM_SEED_1HOP)

# `facts_idx.file_path` is the key of the per-entity fact FILE, not the note the
# fact was extracted from, so joining it to a doc hit matches nothing. Kept as a
# diagnostic and excluded from the union: publishing the 0 is what stops the next
# reader trying that column and reading its own 0 as a store gap.
ARM_FACTS_FILEPATH = "facts_file_path"
DIAGNOSTIC_ARMS = (ARM_FACTS_FILEPATH,)

# Bound on one statement's parameter list; sqlite's own limit is 999 variables.
_DOC_CHUNK = 400


# ── reading the artifact ────────────────────────────────────────────────────

def entity_misses(baseline: dict[str, Any]) -> list[dict[str, Any]]:
    """Entity misses in `baseline`, in artifact order.

    A record counts when `expected.entities` is non-empty AND `scoring.entity_hit`
    is false. A record with no declared gold entities is not a miss of this kind —
    it is an anchorless query, which is a different instrument's problem.
    """
    out = []
    for rec in baseline.get("records") or []:
        expected = rec.get("expected") or {}
        scoring = rec.get("scoring") or {}
        if expected.get("entities") and not scoring.get("entity_hit"):
            out.append(rec)
    return out


def recorded_hits(rec: dict[str, Any]) -> list[str]:
    """The doc paths this record actually recorded (the join's whole doc pool)."""
    return [d for d in ((rec.get("result_summary") or {}).get(HITS_KEY) or []) if d]


def n_docs(rec: dict[str, Any]) -> int:
    """The pool size the run reported, which may exceed `recorded_hits`."""
    try:
        return int((rec.get("result_summary") or {}).get("n_docs") or 0)
    except (TypeError, ValueError):
        return 0


# ── name resolution and the joins ───────────────────────────────────────────

def resolve_name(name: str) -> tuple[str, bool]:
    """`(canonical, resolved)` through the alias table then the entity registry.

    `resolved` is False when neither table knows the surface, and the input comes
    back verbatim — reported as such rather than guessed at.
    """
    canonical, is_new = entity_naming.resolve(name, mode="write")
    return canonical, not is_new


def _any_row(store, sql: str, params: tuple, docs: Iterable[str]) -> bool:
    """True when one ACTIVE row matches `sql` for any chunk of `docs`.

    `sql` ends at the `source_doc`/`file_path` predicate, which this helper fills
    with the chunk's placeholders — one statement per chunk of `_DOC_CHUNK` hits,
    because sqlite refuses a statement with more variables than its limit.
    """
    docs = [d for d in docs if d]
    for i in range(0, len(docs), _DOC_CHUNK):
        chunk = docs[i:i + _DOC_CHUNK]
        row = store._query(sql % ",".join("?" * len(chunk)), tuple(params) + tuple(chunk))
        if row:
            return True
    return False


def edges_from_hits(store, gold: str, docs: list[str]) -> bool:
    """Gold is an endpoint of an ACTIVE edge whose `source_doc` is a recorded hit.

    An edge with `expired_at` set does not qualify: a retraction is not evidence
    that a candidate set could have surfaced the entity.
    """
    return _any_row(
        store,
        "SELECT 1 FROM edges WHERE expired_at IS NULL AND (source=? OR target=?) "
        "AND source_doc IN (%s) LIMIT 1",
        (gold, gold), docs)


def facts_from_hits(store, gold: str, docs: list[str], column: str = "source_doc") -> bool:
    """Gold owns an ACTIVE fact filed from a recorded hit under `column`.

    ACTIVE for a fact row is both `expired_at IS NULL` and `invalid_at IS NULL`:
    the contradiction route marks a losing fact `invalid_at` without expiring it,
    so a predicate reading only `expired_at` would still count a fact the store has
    already contradicted.
    """
    return _any_row(
        store,
        f"SELECT 1 FROM facts_idx WHERE expired_at IS NULL AND invalid_at IS NULL "
        f"AND entity=? AND {column} IN (%s) LIMIT 1",
        (gold,), docs)


def seed_adjacent(store, gold: str, seeds: list[str]) -> bool:
    """Gold is one ACTIVE edge away from a seed entity, in either direction.

    This is the relational candidate scope: it is not gated on a doc hit, so it is
    the only arm that can reach a gold entity no retrieved note implies. It is also
    the arm whose bound has to be defended — one hop from the seeds this artifact
    recorded, not "everything".
    """
    for s in seeds:
        if not s or s == gold:
            continue
        if store._query(
            "SELECT 1 FROM edges WHERE expired_at IS NULL "
            "AND ((source=? AND target=?) OR (source=? AND target=?)) LIMIT 1",
                (s, gold, gold, s)):
            return True
    return False


# ── classification ──────────────────────────────────────────────────────────

def classify(baseline: dict[str, Any], store) -> dict[str, Any]:
    """Classify every entity miss of `baseline` against `store`. Read-only."""
    misses = entity_misses(baseline)
    total = len(misses)
    rows = []
    arm_ids: dict[str, list[str]] = {a: [] for a in JOIN_ARMS + DIAGNOSTIC_ARMS}

    for rec in misses:
        rid = str(rec.get("id") or "<no-id>")
        docs = recorded_hits(rec)
        surfaces = [g for g in (rec.get("expected") or {}).get("entities") or []]
        golds, unresolved, via_alias = [], [], []
        for surface in surfaces:
            canon, ok = resolve_name(surface)
            golds.append(canon)
            if not ok:
                unresolved.append(surface)
            elif canon != surface:
                via_alias.append(f"{surface}->{canon}")
        seeds = []
        for surface in rec.get("seeds_extracted") or []:
            canon, _ = resolve_name(surface)
            if canon:
                seeds.append(canon)

        hits = {
            ARM_EDGES: bool(docs) and any(edges_from_hits(store, g, docs) for g in golds),
            ARM_FACTS: bool(docs) and any(facts_from_hits(store, g, docs) for g in golds),
            ARM_FACTS_FILEPATH: bool(docs) and any(
                facts_from_hits(store, g, docs, column="file_path") for g in golds),
            ARM_SEED_1HOP: any(seed_adjacent(store, g, seeds) for g in golds),
        }
        for arm in JOIN_ARMS + DIAGNOSTIC_ARMS:
            if hits[arm]:
                arm_ids[arm].append(rid)
        rows.append({
            "id": rid,
            "gold_surfaces": surfaces,
            "gold_canonical": golds,
            "unresolved": unresolved,
            "alias_resolved": via_alias,
            "seeds": seeds,
            "n_docs": n_docs(rec),
            "n_recorded_hits": len(docs),
            "arms": hits,
            "class_a": any(hits[a] for a in JOIN_ARMS),
        })

    union = sorted(set(arm_ids[ARM_EDGES]) | set(arm_ids[ARM_FACTS]) | set(arm_ids[ARM_SEED_1HOP]))
    all_ids = [r["id"] for r in rows]
    return {
        "definition": MISS_DEFINITION,
        "n_records": len(baseline.get("records") or []),
        "n_entity_bearing": sum(
            1 for rec in (baseline.get("records") or [])
            if (rec.get("expected") or {}).get("entities")),
        "n_misses": total,
        "rows": rows,
        "arm_ids": arm_ids,
        "arm_shares": {a: (len(arm_ids[a]), total) for a in JOIN_ARMS + DIAGNOSTIC_ARMS},
        "union_ids": union,
        "class_a_ids": union,
        "class_b_ids": sorted(set(all_ids) - set(union)),
        "lower_bound_records": sorted(
            r["id"] for r in rows if r["n_docs"] > r["n_recorded_hits"]),
        "ran_at": baseline.get("ran_at"),
        "corpus_ok": baseline.get("corpus_ok"),
        "seed_top_k": baseline.get("seed_top_k"),
        "label": baseline.get("label"),
        "leg": baseline.get("leg"),
        "kg_path": str(store.path),
        "kg_stats": store.stats(),
    }


# ── the report ──────────────────────────────────────────────────────────────

def _pct(hit: int, total: int) -> str:
    return f"{100.0 * hit / total:.1f}%" if total else "n/a"


def render(rep: dict[str, Any], baseline_path: str) -> str:
    s = rep["kg_stats"]
    lines = [
        "# entity-seed headroom (#4677 step 1) — read-only, no djev call, no writes",
        f"baseline: {baseline_path}",
        f"artifact: label={rep['label']!r} leg={rep['leg']!r} ran_at={rep['ran_at']!r} "
        f"corpus_ok={rep['corpus_ok']} seed_top_k={rep['seed_top_k']}",
        f"kg joined: {rep['kg_path']}",
        f"kg stats joined (store().stats()): entities={s['entities']} "
        f"edges_active={s['edges_active']} edges_total={s['edges_total']} "
        f"facts={s['facts']} aliases={s['aliases']}",
        f"records={rep['n_records']} entity-bearing={rep['n_entity_bearing']} "
        f"entity misses={rep['n_misses']}   definition: {rep['definition']}",
        "",
        "class-(a) share PER CANDIDATE-SET JOIN — these are different candidate sets, "
        "not one figure:",
    ]
    for arm in JOIN_ARMS:
        hit, total = rep["arm_shares"][arm]
        lines.append(f"  {arm:<20s} {hit}/{total} ({_pct(hit, total)})  "
                     f"ids: {', '.join(rep['arm_ids'][arm]) or '-'}")
    hit, total = rep["arm_shares"][ARM_FACTS_FILEPATH]
    lines.append(f"  {ARM_FACTS_FILEPATH:<20s} {hit}/{total} ({_pct(hit, total)})  "
                 "DIAGNOSTIC ONLY: facts_idx.file_path keys the entity's fact FILE, not the "
                 "note it was extracted from, so it joins no doc hit; not in the union")
    ca = len(rep["class_a_ids"])
    lines.append(f"  {'class_a_union':<20s} {ca}/{total} ({_pct(ca, total)})  "
                 f"union of {'|'.join(JOIN_ARMS)}")
    lines.append(f"  class_b (reachable by NO join) {len(rep['class_b_ids'])}/{total} "
                 f"({_pct(len(rep['class_b_ids']), total)})  ids: "
                 f"{', '.join(rep['class_b_ids']) or '-'}")

    lines += ["", "per-miss detail:"]
    for r in rep["rows"]:
        reached = "+".join(a for a in JOIN_ARMS + DIAGNOSTIC_ARMS if r["arms"][a]) or "none"
        notes = []
        if r["alias_resolved"]:
            notes.append("alias:" + ",".join(r["alias_resolved"]))
        if r["unresolved"]:
            notes.append("unresolved:" + ",".join(r["unresolved"]))
        lines.append(
            f"  {r['id']} class_{'a' if r['class_a'] else 'b'} "
            f"gold={r['gold_canonical']} seeds={len(r['seeds'])} "
            f"hits={r['n_recorded_hits']}/{r['n_docs']} reached={reached}"
            + (f"  [{' '.join(notes)}]" if notes else ""))

    lines += ["", "blind spots this report carries:"]
    if rep["lower_bound_records"]:
        lines.append(
            f"  LOWER BOUND: {len(rep['lower_bound_records'])} record(s) report n_docs larger "
            f"than the {HITS_KEY} the artifact stored, so the doc joins "
            f"({'|'.join([ARM_EDGES, ARM_FACTS])}) see only the recorded slice and their "
            f"shares are lower bounds, not the reach of the full pool: "
            f"{', '.join(rep['lower_bound_records'])}")
    else:
        lines.append(f"  every record's {HITS_KEY} covers its whole reported pool: the doc "
                     "joins are not lower bounds")
    unresolved_any = [r["id"] for r in rep["rows"] if r["unresolved"]]
    lines.append(
        f"  unresolved names: {len(unresolved_any)} record(s) "
        f"{', '.join(unresolved_any) or '-'} — a gold or seed surface the alias table and the "
        "entity registry both miss is joined by its verbatim string and reported unresolved, "
        "never guessed at (resolution is alias table + registry, no fuzzy arm)")
    lines.append(
        "  the 1-hop seed arm inherits its bound from the seeds THIS artifact recorded "
        f"(seed_top_k={rep['seed_top_k']}): one ACTIVE edge away, not the whole graph")
    if rep["corpus_ok"] is not True:
        lines.append(f"  corpus_ok={rep['corpus_ok']!r}: this artifact's corpus was not "
                     "certified, so treat every count above as unverified")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="entity_seed_headroom.py",
        description="Report the class-(a) share of entity-seed misses per candidate-set "
                    "join. Read-only: no djev call, no writes.")
    ap.add_argument("--baseline", required=True, metavar="PATH",
                    help="path to a retrieval-eval baseline artifact (JSON)")
    args = ap.parse_args(argv)

    path = Path(args.baseline).expanduser()
    if not path.is_file():
        print(f"entity_seed_headroom: no baseline artifact at {path}", file=sys.stderr)
        return 2
    baseline = json.loads(path.read_text(encoding="utf-8"))
    try:
        store = kg_store.store()
    except kg_store.StoreUnavailable as exc:
        print(f"entity_seed_headroom: {exc}", file=sys.stderr)
        return 3
    print(render(classify(baseline, store), str(path)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
