"""Tests for `eval/entity_seed_headroom.py` — the #4677 step-1 classifier.

Every number asserted here is a number THIS fixture encodes, listed in
`_EXPECTED` so a reader can check the fixture and the assertion against one
another. The classifier's live-store figures (the 9/21, 9/21, 9/21 / union 13/21
of `nightly-20261128-20261128-060507.json`) are NOT asserted here: the derived
store under `_pipeline/` is gitignored, so it exists in the main checkout and not
in a self-modification worktree, and a worktree can only open a store this file
writes. The live figures are printed by the CLI and reported on the item; this
file certifies the classifier against the fixture and nothing else.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "eval"))

MODULE = REPO / "eval" / "entity_seed_headroom.py"

HIT = "knowledge/gadget.md"
OTHER_HIT = "knowledge/unrelated.md"
MISS_HIT = "knowledge/none.md"

# Every entity the fixture's registry knows. `Gadgetoid` is deliberately NOT among
# them: it exists only as an alias SURFACE, which is the shape clause 4 is about.
FIXTURE_ENTITIES = ("Gadget", "Widget", "Sprocket", "NotInDocs", "WidgetOnly",
                    "Bench", "Doodad")

# id -> the arms the fixture makes it reachable by, in this file's short names;
# `_SHORT` translates the classifier's own arm keys into them. class-(a) is the
# union of edges|facts|seed, and `file_path` is in none of them by design.
_SHORT = {"edges_source_doc": "edges", "facts_source_doc": "facts",
          "seed_1hop": "seed", "facts_file_path": "file_path"}
_EXPECTED = {
    "fixture-both-joins": {"edges", "facts"},
    "fixture-alias-gold": {"edges", "facts"},
    "fixture-expired-only": set(),
    "fixture-seed-adjacent": {"seed"},
    "fixture-edge-only": {"edges"},
    "fixture-unreachable": set(),
}
MISS_IDS = list(_EXPECTED)
EDGES_IDS = ["fixture-both-joins", "fixture-alias-gold", "fixture-edge-only"]
FACTS_IDS = ["fixture-both-joins", "fixture-alias-gold"]
SEED_IDS = ["fixture-seed-adjacent"]
UNION_IDS = ["fixture-alias-gold", "fixture-both-joins", "fixture-edge-only",
             "fixture-seed-adjacent"]
CLASS_B_IDS = ["fixture-expired-only", "fixture-unreachable"]
N_MISSES = 6


# ── fixtures ────────────────────────────────────────────────────────────────

def _record(rid, entities, seeds, hits, n_docs, entity_hit):
    return {
        "id": rid,
        "query": f"the {rid} query",
        "seeds_extracted": seeds,
        "result_summary": {"doc_paths_top10": hits, "n_docs": n_docs},
        "expected": {"entities": entities, "docs": []},
        "scoring": {"entity_hit": entity_hit},
    }


def _fixture_baseline() -> dict:
    """One artifact: six entity misses, one anchorless query, one scored hit.

    `fixture-both-joins` reports `n_docs: 20` while storing one hit path, which is
    the shape of the nightly artifact (`doc_paths_top10` against a 20-doc pool) and
    what makes its doc joins lower bounds.
    """
    return {
        "label": "fixture-20261129",
        "leg": "dev",
        "ran_at": "2026-11-29T03:00:00+00:00",
        "corpus_ok": True,
        "seed_top_k": 10,
        "records": [
            _record("fixture-both-joins", ["Gadget"], ["Sprocket"], [HIT], 20, False),
            _record("fixture-alias-gold", ["Gadgetoid"], ["Sprocket"], [HIT], 1, False),
            _record("fixture-expired-only", ["Sprocket"], ["Doodad"], [HIT], 1, False),
            _record("fixture-seed-adjacent", ["NotInDocs"], ["Widget"], [OTHER_HIT], 1, False),
            _record("fixture-edge-only", ["WidgetOnly"], ["Doodad"], [HIT], 1, False),
            _record("fixture-unreachable", ["Doodad"], ["Gadget"], [MISS_HIT], 1, False),
            # Not a miss of this kind: no gold entity was declared (anchorless).
            _record("fixture-anchorless", [], ["Widget"], [HIT], 1, False),
            # Not a miss: the scorer found a gold entity in the seed set.
            _record("fixture-scored-hit", ["Gadget"], ["Gadget"], [HIT], 1, True),
        ],
    }


def _fixture_store(tmp_path):
    """A real, seeded knowledge store installed as the process default.

    `kg_store.configure` is the provisioning route that creates the schema;
    `store()` refuses to invent one (#1236), and conftest's `_isolate_default_store`
    puts the default back afterwards. `entity_naming` binds the same
    `kg_store.store`, so alias/registry resolution follows the store set here.
    """
    from app import kg_store

    db = kg_store.configure(tmp_path / "kg.sqlite")
    for name in FIXTURE_ENTITIES:
        db.entities.register(name)
    db.aliases.set("Gadgetoid", "Gadget", kind="manual", origin="test")

    # Active edge filed FROM a hit: reachable through the edges/source_doc join.
    db.edges.add({"source": "Gadget", "target": "Widget", "type": "related_to",
                  "source_doc": HIT}, origin="test")
    # Active edge filed from a hit for an entity that owns NO fact: the edges arm
    # alone reaches this one, so the two doc joins cannot print one number.
    db.edges.add({"source": "WidgetOnly", "target": "Bench", "type": "uses",
                  "source_doc": HIT}, origin="test")
    # One active edge away from a seed, filed from NO hit: only the relational
    # 1-hop scope reaches it.
    db.edges.add({"source": "NotInDocs", "target": "Widget", "type": "related_to"},
                 origin="test")
    # The same shape for `Sprocket`, then EXPIRED: a retraction must not count.
    expired_edge = db.edges.add({"source": "Sprocket", "target": "Widget",
                                "type": "related_to", "source_doc": HIT}, origin="test")
    assert db.edges.expire(expired_edge, "expired for the fixture")

    db.conn.execute(
        "INSERT INTO facts_idx(entity, category, fact_id, text_hash, fact, file_path, "
        "source_doc) VALUES (?,?,?,?,?,?,?)",
        ("Gadget", "state", "f1", "gadget-f1", "Gadget is the gold entity.",
         "memory/entities/gadget.md", HIT))
    # Expired fact filed from the same hit: `Sprocket` has an edge AND a fact on
    # `HIT`, both retracted, so the only thing that can keep it class-(b) is the
    # active-row predicate itself.
    db.conn.execute(
        "INSERT INTO facts_idx(entity, category, fact_id, text_hash, fact, file_path, "
        "source_doc, expired_at) VALUES (?,?,?,?,?,?,?,?)",
        ("Sprocket", "state", "f1", "sprocket-f1", "Retracted.",
         "memory/entities/sprocket.md", HIT, "2026-11-20T00:00:00Z"))
    db.conn.commit()
    return db


@pytest.fixture
def fixture_baseline(tmp_path):
    path = tmp_path / "baseline-fixture.json"
    path.write_text(json.dumps(_fixture_baseline()), encoding="utf-8")
    return path


@pytest.fixture
def seeded(tmp_path):
    return _fixture_store(tmp_path)


# ── clause 1: the miss set and the counts a run prints ──────────────────────

def test_entity_misses_are_declared_gold_records_the_scorer_missed(seeded):
    """Only a declared-gold record the scorer missed is an entity miss.

    `fixture-anchorless` declares no gold entity (an anchorless query is a
    different instrument's problem) and `fixture-scored-hit` has `entity_hit`
    true; neither belongs in the 6, and the other 6 come back in artifact order.
    """
    import entity_seed_headroom as h

    misses = h.entity_misses(_fixture_baseline())
    assert [m["id"] for m in misses] == MISS_IDS, (
        "the miss set is not the 6 declared-gold records the scorer missed")


def test_a_run_over_a_fixture_artifact_and_store_prints_the_fixture_counts(
        tmp_path, fixture_baseline, seeded, capsys):
    """One CLI run prints the 6 miss ids and the share each fixture join encodes.

    The fixture encodes 3/6 reachable by `edges_source_doc`, 2/6 by
    `facts_source_doc`, 1/6 by `seed_1hop`, and 4/6 by the union of the three —
    66.7 % of the entity misses.
    """
    import entity_seed_headroom as h

    assert h.main(["--baseline", str(fixture_baseline)]) == 0
    out = capsys.readouterr().out
    for rid in MISS_IDS:
        assert f"  {rid} " in out, f"miss {rid} is not in the printed miss list"
    for arm, share in (("edges_source_doc", "3/6"), ("facts_source_doc", "2/6"),
                       ("seed_1hop", "1/6"), ("class_a_union", "4/6")):
        assert re.search(rf"{arm}\s+{share} \(", out), (
            f"{arm} did not print its own share {share}: "
            f"{[ln for ln in out.splitlines() if arm in ln]}")
    assert "entity misses=6" in out
    for rid in CLASS_B_IDS:
        assert f"{rid} class_b" in out, f"{rid} should print as class_b"
    rep = h.classify(_fixture_baseline(), seeded)
    for row in rep["rows"]:
        reached = {_SHORT[k] for k, v in row["arms"].items() if v}
        assert reached == _EXPECTED[row["id"]], (
            f"{row['id']} reached {sorted(reached)}, the fixture encodes "
            f"{sorted(_EXPECTED[row['id']])}")


# ── clause 2: only ACTIVE rows make a miss class-(a) ────────────────────────

def test_expired_rows_do_not_make_a_miss_class_a(tmp_path, capsys):
    """A retracted edge and a retracted fact on the SAME hit leave the miss class-(b).

    `fixture-expired-only`'s gold `Sprocket` has both an edge and a fact whose
    `source_doc` is the recorded hit, and both rows are expired/invalid. With the
    active-row predicates the fixture prints 3/6 on the edges arm and 2/6 on the
    facts arm; a join that ignored expiry would print 4/6 and 3/6. Reactivating the
    edge moves the edges arm to 4/6, so the assertion has a trigger.
    """
    import entity_seed_headroom as h

    baseline = _fixture_baseline()
    store = _fixture_store(tmp_path)
    rep = h.classify(baseline, store)
    # Arm ids come back in artifact order, which is why `fixture-expired-only`
    # sits third here and third again after the trigger below.
    assert rep["arm_ids"][h.ARM_EDGES] == EDGES_IDS
    assert rep["arm_ids"][h.ARM_FACTS] == FACTS_IDS
    row = next(r for r in rep["rows"] if r["id"] == "fixture-expired-only")
    assert row["class_a"] is False and row["arms"][h.ARM_EDGES] is False

    # The same predicate, one row at a time: the expired fact is invisible while
    # the active one is not, at the same `source_doc`.
    assert h.facts_from_hits(store, "Sprocket", [HIT]) is False
    assert h.facts_from_hits(store, "Gadget", [HIT]) is True
    assert h.edges_from_hits(store, "Sprocket", [HIT]) is False

    # The trigger: `reactivate` needs the id of the expired row, which
    # `edges.active()` hides by design, so read it out of the expired set.
    expired_id = store._query(
        "SELECT id FROM edges WHERE source='Sprocket' AND expired_at IS NOT NULL")[0]["id"]
    assert store.edges.reactivate(expired_id) is True
    rep2 = h.classify(baseline, store)
    assert rep2["arm_ids"][h.ARM_EDGES] == [
        "fixture-both-joins", "fixture-alias-gold", "fixture-expired-only",
        "fixture-edge-only"], (
        "reactivating the edge did not make the miss class-(a): the arm is not "
        "reading expiry at all")
    assert rep2["arm_shares"][h.ARM_EDGES] == (4, N_MISSES)


# ── clause 3: the 1-hop share is never merged with the doc-pool share ───────

def test_the_1hop_share_prints_beside_the_doc_pool_shares_never_merged_into_one(
        seeded, fixture_baseline, capsys):
    """The report prints three separate joins: 3/6, 2/6 and 1/6.

    `seed_1hop` reaches a different miss (`fixture-seed-adjacent`) than either doc
    join does, and the union line names the arms it unions. If the classifier
    merged the relational scope into a doc-pool figure the printed shares would be
    one number and `fixture-seed-adjacent` would vanish from its own arm line.
    """
    import entity_seed_headroom as h

    assert h.main(["--baseline", str(fixture_baseline)]) == 0
    out = capsys.readouterr().out
    arm_lines = [ln for ln in out.splitlines() if ln.strip().startswith(
        ("edges_source_doc", "facts_source_doc", "seed_1hop"))]
    assert len(arm_lines) == 3, f"expected three join lines, got {arm_lines}"
    assert len({ln.split()[1] for ln in arm_lines}) == 3, (
        f"the joins printed the same share, so one is not measured separately: {arm_lines}")
    assert any(ln.strip().startswith("seed_1hop") and "1/6" in ln for ln in arm_lines)
    assert "fixture-seed-adjacent" in next(ln for ln in arm_lines
                                          if ln.strip().startswith("seed_1hop"))
    union_line = next(ln for ln in out.splitlines() if "class_a_union" in ln)
    assert "4/6" in union_line and "edges_source_doc|facts_source_doc|seed_1hop" in union_line, (
        "the union line does not name the arms it unions")


# ── clause 4: alias-resolved gold counts class-(a) ─────────────────────────

def test_a_gold_reachable_only_under_an_alias_counts_class_a_not_unresolved(
        seeded, fixture_baseline, capsys):
    """`Gadgetoid` is an alias surface with no registry row of its own.

    The gold entity resolves to `Gadget`, whose active edge and fact are filed from
    the recorded hit, so `fixture-alias-gold` is class-(a) on both doc joins. Had
    the join used the raw surface it would have matched nothing and the miss would
    print as unresolved — the report shows `alias:Gadgetoid->Gadget` and no
    unresolved marker for that record.
    """
    import entity_seed_headroom as h

    assert h.main(["--baseline", str(fixture_baseline)]) == 0
    out = capsys.readouterr().out
    line = next(ln for ln in out.splitlines() if "fixture-alias-gold" in ln and "class_" in ln)
    assert "class_a" in line and "alias:Gadgetoid->Gadget" in line, line
    assert "unresolved" not in line, f"an alias-resolved gold was reported unresolved: {line}"
    assert "fixture-alias-gold" in h.classify(_fixture_baseline(), seeded)["arm_ids"][h.ARM_EDGES]
    # And the unresolved path still exists and is labelled, for a surface neither
    # table knows: the fixture's registry has no `Sprocket`-shaped gap, so pin the
    # resolver itself rather than invent a seventh record.
    assert h.resolve_name("Gadgetoid") == ("Gadget", True)
    assert h.resolve_name("Nonesuch-Entity-XYZ") == ("Nonesuch-Entity-XYZ", False)


# ── clause 5: the report names its blind spots; the run writes nothing ──────

def test_report_names_the_store_and_artifact_it_joined_and_the_lower_bound(
        seeded, fixture_baseline, capsys):
    """The report carries `store().stats()`, `corpus_ok` / `seed_top_k` / `ran_at`.

    `fixture-both-joins` reports `n_docs: 20` against one stored hit, so the
    report has to say its doc joins are lower bounds and name that record.
    """
    import entity_seed_headroom as h

    stats = seeded.stats()
    assert h.main(["--baseline", str(fixture_baseline)]) == 0
    out = capsys.readouterr().out
    assert f"entities={stats['entities']}" in out
    assert f"edges_active={stats['edges_active']}" in out
    assert f"facts={stats['facts']}" in out
    assert "corpus_ok=True" in out and "seed_top_k=10" in out
    assert "ran_at='2026-11-29T03:00:00+00:00'" in out
    assert "LOWER BOUND" in out and "fixture-both-joins" in out
    assert "blind spots" in out


def test_the_run_leaves_the_artifact_byte_identical_and_loads_no_djev(
        tmp_path, fixture_baseline, seeded):
    """One child interpreter, with any `djev` module import set to trap.

    The classifier measures the headroom a djev scan would address and must not
    itself import the decision-model client: a `sys.meta_path` finder raises if a
    module named `djev` loads. The artifact's `sha256` is compared across the run,
    and the child must exit 0 having printed the union share.
    """
    before = hashlib.sha256(fixture_baseline.read_bytes()).hexdigest()
    child = """
import sys
class _NoDjev:
    def find_spec(self, name, path=None, target=None):
        if "djev" in name.lower():
            raise ImportError("entity_seed_headroom imported " + repr(name))
sys.meta_path.insert(0, _NoDjev())
import runpy
baseline = sys.argv[1]
sys.argv = ["entity_seed_headroom.py", "--baseline", baseline]
runpy.run_path(%r, run_name="__main__")
""" % str(MODULE)
    proc = subprocess.run(
        [sys.executable, "-c", child, str(fixture_baseline)],
        capture_output=True, text=True, timeout=300,
        cwd=str(REPO), env={**os.environ, "LLOYD_KG_DB": str(seeded.path)})
    assert proc.returncode == 0, f"child failed: {proc.stderr[-1500:]}"
    assert re.search(r"class_a_union\s+4/6 \(", proc.stdout), proc.stdout[-800:]
    assert "djev" not in proc.stderr.lower(), proc.stderr[-800:]
    assert hashlib.sha256(fixture_baseline.read_bytes()).hexdigest() == before, (
        "the classifier modified the baseline artifact it was asked only to read")


def test_an_absent_store_fails_loudly_instead_of_answering_zero(tmp_path, fixture_baseline,
                                                                capsys):
    """No derived store in a worktree means an error and a non-zero exit, not 0/6.

    conftest points the default at a scratch path with no database behind it, and
    `store()` refuses to invent a schema (#1236); the classifier propagates that as
    exit 3 rather than printing an all-zero headroom that would read as a clean
    measurement.
    """
    import entity_seed_headroom as h

    assert h.main(["--baseline", str(fixture_baseline)]) == 3
    err = capsys.readouterr().err
    assert "no knowledge-graph database" in err, err
