"""fact_extractor + nightly_extraction — the write path that owns the corpus.

Pins the seven defects the 2026-09-03 review found in this module: restarted
fact IDs, missing provenance, an LLM error that looked like a clean empty
extraction, a YAML error that wiped an entity's history, categories
registered as entities, junk names registered before they were rejected, and
edges that only ever appeared when someone ran a script by hand.
"""
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts" / "memory"))
sys.path.insert(0, str(ROOT / "scripts" / "memory" / "next-gen-memory"))

from app import entity_naming as en  # noqa: E402
from app import kg_store  # noqa: E402
from app.fact_ids import assign_ids, next_fact_id, category_prefix  # noqa: E402


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


fx = _load("fact_extractor", "scripts/memory/next-gen-memory/fact_extractor.py")


@pytest.fixture
def extractor(tmp_path, monkeypatch):
    """A FactExtractor writing into a temp tree, with a temp store."""
    facts = tmp_path / "facts"
    facts.mkdir()
    kg_store.configure(tmp_path / "kg.sqlite")
    monkeypatch.setattr(fx, "FACTS_DIR", facts)
    e = fx.FactExtractor()
    e.facts_dir = facts
    yield e
    kg_store.reset()


def _fact(text, **kw):
    return {"fact": text, "confidence": 0.9, "category": "state", **kw}


def _read(path):
    return yaml.safe_load(path.read_text().split("---")[1])


# ── fact IDs ─────────────────────────────────────────────────────────────────

def test_ids_continue_instead_of_restarting():
    """43% of fact files carried duplicate IDs because numbering restarted at
    1 on every run and only filled facts that had none."""
    facts = [{"id": "pref-001", "fact": "a"}, {"id": "pref-002", "fact": "b"},
             {"fact": "c"}, {"fact": "d"}]
    assign_ids(facts, "preference")
    assert [f["id"] for f in facts] == ["pref-001", "pref-002", "pref-003", "pref-004"]
    assert len({f["id"] for f in facts}) == 4


def test_ids_survive_a_second_pass(extractor):
    e = extractor
    e.write_fact_file("Lloyd", "state", {"facts": [_fact("one"), _fact("two")]})
    e.write_fact_file("Lloyd", "state", {"facts": [_fact("three")]})
    fm = _read(e.facts_dir / "Lloyd" / "Lloyd-state.md")
    ids = [f["id"] for f in fm["facts"]]
    assert ids == ["stat-001", "stat-002", "stat-003"]
    assert len(set(ids)) == 3


def test_id_scheme_is_shared_with_fact_add(extractor, monkeypatch):
    """fact_add minted `pref-a3f9` from a UUID; the extractor minted
    `pref-003`. One scheme now, so a file's IDs sort and continue."""
    from agent_mcp import facts as facts_mod
    import agent_mcp._shared as shared
    e = extractor
    monkeypatch.setattr(shared, "FACTS_ROOT", e.facts_dir)
    monkeypatch.setattr(facts_mod, "FACTS_ROOT", e.facts_dir)
    e.write_fact_file("Lloyd", "state", {"facts": [_fact("one")]})
    shared._invalidate_entity_dirs_cache()
    try:
        r = facts_mod._fact_add({"entity": "Lloyd", "category": "state", "fact": "added in chat"})
        assert r.get("fact_id") == "stat-002", r
    finally:
        shared._invalidate_entity_dirs_cache()


def test_category_prefix_folds_plurals():
    assert category_prefix("preferences") == category_prefix("preference") == "pref"
    assert next_fact_id([], "goal") == "goal-001"


# ── provenance ───────────────────────────────────────────────────────────────

def test_every_written_fact_carries_provenance(extractor):
    e = extractor
    e.write_fact_file("Lloyd", "state", {"facts": [_fact("runs on vLLM")]},
                      source_doc="knowledge/lloyd.md", source_hash="abc123")
    fm = _read(e.facts_dir / "Lloyd" / "Lloyd-state.md")
    f = fm["facts"][0]
    assert f["provenance"] == "EXTRACTED"
    assert f["created_at"] and f["source_doc"] == "knowledge/lloyd.md"
    assert f["source_hash"] == "abc123"
    assert f["expired_at"] is None and f["invalid_at"] is None
    assert fm["source_doc"] == "knowledge/lloyd.md"


def test_event_date_becomes_valid_at(extractor):
    e = extractor
    e.write_fact_file("Lloyd", "event", {"facts": [_fact("shipped", event_date="2026-05-01")]})
    f = _read(e.facts_dir / "Lloyd" / "Lloyd-event.md")["facts"][0]
    assert f["valid_at"] == "2026-05-01" and f["created_at"] != "2026-05-01"


def test_a_carried_created_at_is_never_replaced_by_a_source_note_date(extractor):
    """#2350 clause 4: the two dates are different facts about the fact.

    `created_at` is when the claim was first recorded; `valid_at` is when it was
    true, and a source note that dates the event supplies only the second. That
    rule already holds for a fact stamped with the run date (above); this pins it
    for the new third case — a fact whose recording date came back from a
    `--clean` capture — so a re-derivation cannot re-date the first from the
    second and quietly make a claim older, or newer, than it was recorded."""
    e = extractor
    e.created_at_archive = {
        fx.fact_identity("Lloyd", "event", "shipped"): "2026-01-05T03:04:05+00:00",
    }

    e.write_fact_file("Lloyd", "event", {"facts": [
        _fact("shipped", category="event", event_date="2026-05-01")]})

    f = _read(e.facts_dir / "Lloyd" / "Lloyd-event.md")["facts"][0]
    assert f["valid_at"] == "2026-05-01", f
    assert f["created_at"] == "2026-01-05T03:04:05+00:00", (
        f"the source note's event_date reached created_at: {f}"
    )


# ── merge / dedupe ───────────────────────────────────────────────────────────

def test_merge_facts_dedupes_by_text(extractor):
    e = extractor
    e.write_fact_file("Lloyd", "state", {"facts": [_fact("same text")]})
    e.write_fact_file("Lloyd", "state", {"facts": [_fact("same text"), _fact("new text")]})
    fm = _read(e.facts_dir / "Lloyd" / "Lloyd-state.md")
    assert [f["fact"] for f in fm["facts"]] == ["same text", "new text"]


def test_one_pass_repairs_a_duplicate_already_in_the_file(extractor):
    """#499 clause 4. 708 fact files hold the same text twice *inside one file*:
    `_merge_facts` started from `merged = existing.copy()`, so it refused a
    repeat coming IN but preserved the repeat already THERE, and one more
    extraction pass re-indexed both copies. A pass over such a file now leaves
    one copy in the markdown and one row in `facts_idx`."""
    e = extractor
    path = e.write_fact_file("Lloyd", "state", {"facts": [_fact("twin text")]})
    fm = _read(path)
    fm["facts"].append({**fm["facts"][0], "id": "stat-002"})   # the legacy pair
    path.write_text(f"---\n{yaml.dump(fm, sort_keys=False)}---\n\nbody\n", encoding="utf-8")
    assert [f["fact"] for f in _read(path)["facts"]] == ["twin text", "twin text"]

    e.write_fact_file("Lloyd", "state", {"facts": [_fact("one more")]})

    assert [f["fact"] for f in _read(path)["facts"]] == ["twin text", "one more"]
    rows = kg_store.store().facts_idx.for_entity("Lloyd", include_expired=True)
    assert [r["fact"] for r in rows] == ["twin text", "one more"], rows


def test_merge_facts_keeps_the_copy_that_carries_an_expiry(extractor):
    """Repairing a pair must not retire anything: #499 records that expiring
    one copy of a pair is what deleted useful facts, so an expired or invalid
    member of the pair has to survive the merge on its own id."""
    existing = [
        {"fact": "dated claim", "id": "stat-001", "confidence": 0.9,
         "expired_at": "2026-01-01T00:00:00+00:00"},
        {"fact": "dated claim", "id": "stat-002", "confidence": 0.9, "expired_at": None},
        {"fact": "keep me", "id": "stat-003", "confidence": 0.9},
    ]
    merged = extractor._merge_facts(existing, [{"fact": "new", "id": "stat-004",
                                                "confidence": 0.9}])
    assert [(f["fact"], f["id"], f.get("expired_at")) for f in merged] == [
        ("dated claim", "stat-001", "2026-01-01T00:00:00+00:00"),
        ("dated claim", "stat-002", None),
        ("keep me", "stat-003", None),
        ("new", "stat-004", None),
    ]


# ── cross-category duplicate refusal (#1144 clause 1) ────────────────────────

def test_extracting_a_text_the_entity_holds_elsewhere_leaves_one_row(extractor):
    """#1144 clause 1: the write path that owns the corpus refuses on the store's
    key, not on the file it is about to append to.

    Of the same-entity duplicate groups on the live store at 2026-09-21 07:34Z,
    95 have BOTH copies created on or after 2026-09-14 — after #499's refusal
    settled — because that guard lives in `_fact_add` and nightly extraction
    writes through here, where `_merge_facts` consults one file. A fact filed
    under `state` and then re-extracted under `relationship` is the shape it
    took, so that is the shape this pins.
    """
    e = extractor
    e.write_fact_file("Lloyd", "state", {"facts": [_fact("serves the bench model")]})

    e.write_fact_file("Lloyd", "relationship",
                      {"facts": [_fact("serves the bench model",
                                       category="relationship")]})

    rows = kg_store.store().facts_idx.for_entity("Lloyd", include_expired=True)
    assert [r["fact"] for r in rows] == ["serves the bench model"], rows
    assert rows[0]["category"] == "state", rows
    assert not (e.facts_dir / "Lloyd" / "Lloyd-relationship.md").exists(), \
        "the refused write still created its category file"


def test_an_incremental_refusal_leaves_the_row_it_refused_again_live(extractor):
    """#2483 clause 5: with no clean, the #1144 guard is unchanged — and nothing it
    refused against has been quietly retired.

    #2483 gives the clean a new act, `retire_index_rows`, whose entire effect is to
    set `expired_at` so `find_duplicate` stops refusing. That has to stay a
    clean-path act. Were it to reach an incremental run, the node above would keep
    passing this shape for the wrong reason: a refusal that expired the copy
    standing in its way prints the same and files the same nothing, and only
    un-refuses the fact on the next run. So the row is asserted LIVE here, beside
    the refusal itself.
    """
    e = extractor
    e.write_fact_file("Lloyd", "state", {"facts": [_fact("serves the bench model")]})

    assert e.write_fact_file("Lloyd", "relationship",
                             {"facts": [_fact("serves the bench model",
                                              category="relationship")]}) is None

    rows = kg_store.store().facts_idx.for_entity("Lloyd", include_expired=True)
    assert [r["fact"] for r in rows] == ["serves the bench model"], rows
    assert rows[0]["expired_at"] is None and rows[0]["invalid_at"] is None, rows[0]
    assert kg_store.store().facts_idx.count(active_only=True) == 1, rows
    assert not (e.facts_dir / "Lloyd" / "Lloyd-relationship.md").exists()


def test_case_and_padding_variants_refuse_on_the_stores_own_key(extractor):
    """The extractor now refuses on `text_hash` — strip + casefold + sha256 —
    so it refuses exactly what `facts_idx` counts as a duplicate, no looser and
    not stricter: a re-worded claim is a different claim and still writes."""
    e = extractor
    e.write_fact_file("Lloyd", "state", {"facts": [_fact("Re-indexes the vault")]})

    e.write_fact_file("Lloyd", "event",
                      {"facts": [_fact("  re-indexes the vault  ", category="event")]})
    e.write_fact_file("Lloyd", "event",
                      {"facts": [_fact("Re-indexes the vault nightly", category="event")]})

    rows = kg_store.store().facts_idx.for_entity("Lloyd", include_expired=True)
    assert sorted(r["fact"] for r in rows) == ["Re-indexes the vault",
                                              "Re-indexes the vault nightly"], rows


def test_a_different_category_still_gets_a_genuinely_new_fact(extractor):
    """The guard is keyed on text, not on the category: an earlier `state` file
    must not swallow the entity's first `event` fact."""
    e = extractor
    e.write_fact_file("Lloyd", "state", {"facts": [_fact("runs on vLLM")]})
    path = e.write_fact_file("Lloyd", "event",
                             {"facts": [_fact("shipped 0.9 on Tuesday", category="event")]})

    assert path == e.facts_dir / "Lloyd" / "Lloyd-event.md"
    rows = kg_store.store().facts_idx.for_entity("Lloyd", include_expired=True)
    assert len(rows) == 2, rows


def test_an_all_duplicate_batch_does_not_create_an_empty_category_file(extractor):
    """A refusal that opened its file would leave an empty fact file per refused
    write — churn the index then has to carry. `_fact_add`'s refusal never opens
    the file; this one matches, and only in that case."""
    e = extractor
    e.write_fact_file("Lloyd", "state", {"facts": [_fact("holds this text")]})

    assert e.write_fact_file("Lloyd", "goal",
                             {"facts": [_fact("holds this text", category="goal")]}) is None
    assert not (e.facts_dir / "Lloyd" / "Lloyd-goal.md").exists()


def test_the_guard_narrows_to_the_file_when_the_store_is_unreadable(extractor, monkeypatch):
    """`_index_and_link` already degrades to a warning when the store is down, so
    the duplicate check cannot live only in the store. With no index to consult
    the extractor behaves exactly as it did before #1144: same-file copies are
    still folded by `_merge_facts`, cross-category ones are not refused. Failing
    toward writing is the deliberate direction — a guard that dropped facts
    because it could not read would be a worse defect than the one it prevents."""
    def no_store():
        raise kg_store.StoreUnavailable("probe: store is closed")
    monkeypatch.setattr(fx, "_kg_store", no_store)
    e = extractor

    e.write_fact_file("Lloyd", "state", {"facts": [_fact("captured without an index")]})
    e.write_fact_file("Lloyd", "state", {"facts": [_fact("captured without an index")]})
    e.write_fact_file("Lloyd", "event",
                      {"facts": [_fact("captured without an index", category="event")]})

    assert [f["fact"] for f in _read(e.facts_dir / "Lloyd" / "Lloyd-state.md")["facts"]] == \
        ["captured without an index"]
    assert (e.facts_dir / "Lloyd" / "Lloyd-event.md").exists(), \
        "the degraded guard stopped writing"


# ── LLM failure ──────────────────────────────────────────────────────────────

def test_llm_failure_raises_rather_than_returning_empty(extractor, monkeypatch):
    """An empty fact list was indistinguishable from `this doc has no facts`,
    so a transient vLLM error marked the document extracted forever."""
    def boom(url, timeout=0):
        raise OSError("connection refused")
    monkeypatch.setattr("urllib.request.urlopen", boom)
    with pytest.raises(fx.ExtractionFailed):
        extractor._call_llm("anything")


def test_a_failed_file_is_not_hashed(tmp_path, monkeypatch):
    ne = _load("nightly_extraction", "scripts/memory/next-gen-memory/nightly_extraction.py")
    kg_store.configure(tmp_path / "kg.sqlite")
    x = ne.NightlyExtraction()
    doc = tmp_path / "doc.md"
    doc.write_text("some content")
    monkeypatch.setattr(ne, "VAULT", tmp_path)

    def fail(*a, **k):
        raise fx.ExtractionFailed("vLLM wedged")
    monkeypatch.setattr(x.extractor, "extract_from_document", fail)
    # The 4th element is the digest of the bytes read; there are none here, so
    # it is "" and the caller's `ok=False` branch keeps it out of the index.
    # Elements 5 and 6 are chars_covered/chars_total (#1151 clause 1); a file
    # that never got to the model reports none of either.
    assert x._process_single_file(doc, True, 1, 1) == (0, 0, False, "", 0, 0)

    # a successful, factless extraction IS recorded — it is genuinely done, and
    # what it records is the digest of the bytes it read (#482 clause 4). The
    # gate stores that digest instead of re-hashing the file at flush time.
    # This double returns no coverage keys, which means "everything I was given
    # was read" (see the `chars_covered` fallback in `_process_single_file`), so
    # both coverage elements are the document's own length.
    read_digest = hashlib.sha256(doc.read_bytes()).hexdigest()
    monkeypatch.setattr(x.extractor, "extract_from_document",
                        lambda *a, **k: {"entity": "X", "category": "state", "facts": []})
    assert x._process_single_file(doc, True, 1, 1) == (1, 0, True, read_digest, 12, 12)
    kg_store.reset()


# ── corrupt frontmatter ──────────────────────────────────────────────────────

def test_corrupt_file_is_quarantined_not_wiped(extractor):
    """`existing_facts = []` on a YAML error, followed immediately by a write,
    deleted an entity's whole history over one bad character."""
    e = extractor
    e.write_fact_file("Lloyd", "state", {"facts": [_fact("valuable history")]})
    target = e.facts_dir / "Lloyd" / "Lloyd-state.md"
    target.write_text("---\nfacts: [unclosed\nentity: Lloyd\n---\n\nbody\n")
    before = target.read_text()

    assert e.write_fact_file("Lloyd", "state", {"facts": [_fact("new fact")]}) is None
    assert not target.exists()
    quarantined = list((e.facts_dir / "Lloyd").glob("*.corrupt-*"))
    assert len(quarantined) == 1
    assert quarantined[0].read_text() == before


def test_missing_fence_is_quarantined(extractor):
    e = extractor
    d = e.facts_dir / "Lloyd"; d.mkdir()
    (d / "Lloyd-state.md").write_text("no frontmatter at all\n")
    assert e.write_fact_file("Lloyd", "state", {"facts": [_fact("x")]}) is None
    assert list(d.glob("*.corrupt-*"))


def test_an_empty_file_is_not_corrupt(extractor):
    e = extractor
    d = e.facts_dir / "Lloyd"; d.mkdir()
    (d / "Lloyd-state.md").write_text("")
    assert e.write_fact_file("Lloyd", "state", {"facts": [_fact("x")]}) is not None


# ── categories ───────────────────────────────────────────────────────────────

def test_category_vocabulary_collapses_spellings():
    """287 category spellings existed because the model's answer was written
    through verbatim, and each spelling made its own fact file."""
    assert fx.normalize_category("States") == "state"
    assert fx.normalize_category("current state") == "state"
    assert fx.normalize_category("Config") == "configuration"
    assert fx.normalize_category("relationship notes") == "relationship"
    assert fx.normalize_category("") == "general"
    assert fx.normalize_category("entirely unrelated") == "general"
    assert all(fx.normalize_category(c) == c for c in fx.CATEGORY_VOCAB)


def test_a_category_never_becomes_an_entity(extractor):
    e = extractor
    e.write_fact_file("Lloyd", "Current State", {"facts": [_fact("x")]})
    assert (e.facts_dir / "Lloyd" / "Lloyd-state.md").exists()
    assert not (e.facts_dir / "Current State").exists()
    assert kg_store.store().entities.lookup("state") is None


# ── junk guard ───────────────────────────────────────────────────────────────

def test_junk_entity_is_rejected_before_registration(extractor):
    """Names were registered as canonicals first and rejected at write time,
    which is how 921 run-named entities entered the alias table."""
    e = extractor
    assert e.write_fact_file("Sweep Run 313", "state", {"facts": [_fact("x")]}) is None
    assert not (e.facts_dir / "Sweep Run 313").exists()
    assert kg_store.store().entities.lookup("Sweep Run 313") is None


# ── edge emission ────────────────────────────────────────────────────────────

def test_extractor_emits_edges_for_named_entities(extractor):
    """The growth path: edges used to appear only when someone ran
    seed_relationship_edges.py by hand, so the nightly chain added none."""
    st = kg_store.store()
    e = extractor
    for name in ("Lloyd", "vLLM", "Isaac Lab"):
        st.entities.register(name)
        (e.facts_dir / name).mkdir(exist_ok=True)

    e.write_fact_file(
        "Lloyd", "relationship",
        {"facts": [_fact("Lloyd serves models through vLLM and trains in Isaac Lab",
                         category="relationship")]},
        source_doc="knowledge/lloyd.md",
    )
    edges = {(x["source"], x["target"]): x for x in st.edges.active()}
    assert ("Lloyd", "vLLM") in edges and ("Lloyd", "Isaac Lab") in edges
    edge = edges[("Lloyd", "vLLM")]
    assert edge["type"] == "mentions" and edge["provenance"] == "EXTRACTED"
    assert edge["origin"] == "extractor"
    assert edge["source_doc"] == "knowledge/lloyd.md"
    assert "vLLM" in edge["evidence"]


def test_extractor_leaves_a_pair_the_classifier_already_typed_alone(extractor):
    """#1246 clause 1. `edges.add` dedupes on the exact (source, target, type),
    so a `mentions` row beside an active `uses` was accepted, and the next
    nightly apply re-typed the pair to the type it already carried — 165 such
    pairs on 2026-09-20, every one a no-op retype. The typed verdict stays,
    the extractor adds nothing beside it, and it counts what it skipped."""
    st = kg_store.store()
    e = extractor
    for name in ("Lloyd", "vLLM", "Isaac Lab"):
        st.entities.register(name)
        (e.facts_dir / name).mkdir(exist_ok=True)
    typed_id = st.edges.add({
        "source": "Lloyd", "target": "vLLM", "type": "uses", "confidence": 0.9,
        "provenance": "EXTRACTED_CLASSIFIER_V4"}, origin="classifier")

    e.write_fact_file(
        "Lloyd", "relationship",
        {"facts": [_fact("Lloyd serves models through vLLM and trains in Isaac Lab",
                         category="relationship")]},
        source_doc="knowledge/lloyd.md",
    )

    on_pair = st.edges.active(source="Lloyd", target="vLLM")
    assert [(x["id"], x["type"]) for x in on_pair] == [(typed_id, "uses")], (
        f"the typed pair gained a row: {on_pair}")
    # Clause 2's other half in the same run: the untyped pair still gets its edge.
    assert st.edges.find_active("Lloyd", "Isaac Lab", "mentions") is not None
    assert e.link_stats == {"mentions_linked": 1, "mentions_skipped_typed": 1}


def test_edge_emission_skips_self_and_dedupes(extractor):
    st = kg_store.store()
    e = extractor
    for name in ("Lloyd", "vLLM"):
        st.entities.register(name)
    body = {"facts": [_fact("Lloyd uses vLLM")]}
    e.write_fact_file("Lloyd", "state", body, source_doc="a.md")
    e.write_fact_file("Lloyd", "state", {"facts": [_fact("Lloyd uses vLLM again")]}, source_doc="b.md")
    assert st.edges.count() == 1                    # deduped by the active unique index
    assert not st.edges.active(source="Lloyd", target="Lloyd")


def test_facts_are_indexed_as_they_are_written(extractor):
    st = kg_store.store()
    extractor.write_fact_file("Lloyd", "state", {"facts": [_fact("a"), _fact("b")]},
                              source_doc="knowledge/lloyd.md")
    rows = st.facts_idx.for_entity("Lloyd")
    assert len(rows) == 2
    assert rows[0]["source_doc"] == "knowledge/lloyd.md" and rows[0]["provenance"] == "EXTRACTED"


# ── a fact that quotes the fence (#1400) ─────────────────────────────────────

FENCE_FACT = ("OKF uses UTF-8 markdown files with YAML frontmatter delimited by "
              "'---' on the first line and a closing '---' before the body.")
CODE_FACT = "Obsidian uses inline `---` code spans to show a fence."


def _facts_in_file(path):
    return kg_store.parse_fact_file(path)[1]


def test_a_fence_quoting_fact_survives_the_next_write_whole(extractor):
    """`split("---", 2)` cut the YAML inside the quoted scalar; the truncated
    list was re-dumped, leaving "…delimited by '" with no provenance."""
    e = extractor
    e.write_fact_file("OKF", "state", {"facts": [_fact(FENCE_FACT)]},
                      source_doc="knowledge/okf.md")
    target = e.facts_dir / "OKF" / "OKF-state.md"
    e.write_fact_file("OKF", "state", {"facts": [_fact("OKF is versioned.")]},
                      source_doc="knowledge/okf.md")
    texts = [f["fact"] for f in _facts_in_file(target)]
    assert FENCE_FACT in texts, texts
    assert not any(t != FENCE_FACT and t.startswith("OKF uses UTF-8") for t in texts)


def test_six_facts_with_one_fence_quote_become_seven_all_with_provenance(extractor):
    e = extractor
    first = [_fact(f"plain fact number {i}") for i in range(2)]
    first += [_fact(FENCE_FACT), _fact(CODE_FACT)]
    first += [_fact(f"later fact number {i}") for i in range(2)]
    e.write_fact_file("OKF", "state", {"facts": first}, source_doc="knowledge/okf.md")
    e.write_fact_file("OKF", "state", {"facts": [_fact("the seventh fact")]},
                      source_doc="knowledge/other.md")
    target = e.facts_dir / "OKF" / "OKF-state.md"
    facts = _facts_in_file(target)
    assert len(facts) == 7, [f["fact"] for f in facts]
    for f in facts:
        assert f.get("created_at") and f.get("source_doc"), f
    rows = kg_store.store().facts_idx.for_entity("OKF")
    assert len(rows) == 7
    for r in rows:
        assert r["created_at"] and r["source_doc"], r


def test_the_extractors_read_agrees_with_the_stores_reader(extractor):
    e = extractor
    e.write_fact_file("OKF", "state", {"facts": [_fact("a"), _fact(FENCE_FACT),
                                                 _fact(CODE_FACT), _fact("z")]})
    target = e.facts_dir / "OKF" / "OKF-state.md"
    ours = [f["fact"] for f in e._read_existing_facts(target)]
    theirs = [f["fact"] for f in kg_store.parse_fact_file(target)[1]]
    assert ours == theirs and len(ours) == 4


def test_existing_facts_block_carries_the_whole_fence_quoting_fact(extractor):
    e = extractor
    e.write_fact_file("OKF", "state", {"facts": [_fact(FENCE_FACT), _fact("after it")]})
    block = e.get_existing_facts("OKF", "state")
    # yaml.dump may fold a long scalar; compare on whitespace-normalised text
    assert " ".join(FENCE_FACT.split()) in " ".join(block.split())
    assert "after it" in block


def test_an_opening_fence_with_no_closing_fence_is_still_quarantined(extractor):
    e = extractor
    d = e.facts_dir / "OKF"; d.mkdir()
    target = d / "OKF-state.md"
    target.write_text("---\nentity: OKF\nfacts:\n- fact: 'no closing --- line'\n")
    assert e.write_fact_file("OKF", "state", {"facts": [_fact("x")]}) is None
    assert not target.exists()
    assert list(d.glob("*.corrupt-*"))


# ── concurrency ──────────────────────────────────────────────────────────────

def test_two_threads_writing_one_file_lose_nothing(extractor):
    """Four extractor threads plus fact_add all target the same file; without
    the lock the later read-modify-write drops the earlier one's facts."""
    import threading
    e = extractor
    errors = []

    def writer(n):
        try:
            for i in range(10):
                e.write_fact_file("Lloyd", "state", {"facts": [_fact(f"thread {n} fact {i}")]})
        except Exception as exc:   # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(4)]
    for t in threads: t.start()
    for t in threads: t.join(60)
    assert not errors
    fm = _read(e.facts_dir / "Lloyd" / "Lloyd-state.md")
    assert len(fm["facts"]) == 40
    assert len({f["id"] for f in fm["facts"]}) == 40


# ── corpus allow-list ────────────────────────────────────────────────────────

def test_corpus_comes_from_the_config_allow_list(tmp_path, monkeypatch):
    ne = _load("nightly_extraction2", "scripts/memory/next-gen-memory/nightly_extraction.py")
    vault = tmp_path / "obsidian"
    for rel in ("knowledge/a.md", "projects/b.md", "skills/c.md", "autonomy/d.md",
                "youtube/e.md", "memory/2020-01-01.md", "facts/f.md"):
        p = vault / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")
    cfg = tmp_path / "pipeline_config.yaml"
    cfg.write_text(yaml.dump({"sources": {
        "paths": ["knowledge", "projects", "memory", "/etc"],
        "exclude_patterns": [".git/"],
    }}))
    monkeypatch.setattr(ne, "VAULT", vault)
    monkeypatch.setattr(ne, "CONFIG_PATH", cfg)
    kg_store.configure(tmp_path / "kg.sqlite")
    x = ne.NightlyExtraction()
    got = {str(Path(p).relative_to(vault)) for p in x._eligible_files(full_mode=True)}
    assert got == {"knowledge/a.md", "projects/b.md", "memory/2020-01-01.md"}
    kg_store.reset()


def test_empty_sources_is_an_error_not_a_whole_vault_walk(tmp_path, monkeypatch):
    ne = _load("nightly_extraction3", "scripts/memory/next-gen-memory/nightly_extraction.py")
    cfg = tmp_path / "pipeline_config.yaml"
    cfg.write_text(yaml.dump({"sources": {"paths": []}}))
    monkeypatch.setattr(ne, "CONFIG_PATH", cfg)
    kg_store.configure(tmp_path / "kg.sqlite")
    with pytest.raises(RuntimeError, match="no usable sources.paths"):
        ne.NightlyExtraction()._eligible_files(full_mode=True)
    kg_store.reset()


# ── self-written derived indexes (#487) ──────────────────────────────────────

NE_PATH = "scripts/memory/next-gen-memory/nightly_extraction.py"
# Reports whose generators died in 0b3f00b ("kg phase 7: delete what nothing
# runs", 2026-09-03). Nothing regenerates them; nothing read them either.
DEAD_DERIVED_INDEXES = ("semantic-relationships.md", "relationship-proposals.md")
VAULT = Path.home() / "obsidian"


def test_exclusion_set_holds_only_the_live_writer():
    """Clauses 2 and 3 (the set itself) — neither dead name in
    `_SELF_WRITTEN_MEMORY_NOTES`, `skills-index.md` still in it.

    A name belongs in `_SELF_WRITTEN_MEMORY_NOTES` only while something
    still regenerates it. Both dead reports stayed in the set after their
    generators were deleted, so the extractor kept skipping files it had
    stopped writing, and the relationship counts those dead `type: report`
    notes asserted in `memory/` were never recomputed by anything (#487)."""
    ne = _load("nightly_extraction_exclset", NE_PATH)
    for name in DEAD_DERIVED_INDEXES:
        assert name not in ne._SELF_WRITTEN_MEMORY_NOTES, (
            f"{name} has no generator left; excluding it protects a dead file "
            "instead of letting a stale one be noticed")
    assert "skills-index.md" in ne._SELF_WRITTEN_MEMORY_NOTES, \
        ("skills-index.md still has a live writer (memory/skills-index.md, "
         "written nightly), so the basename entry stays. It is defence in "
         "depth for roots other than `memory/`, not the sole reason the live "
         "file stays out: `nightly_extraction.py:401` also drops any `memory/` "
         "note whose stem sorts >= today, and 'skills-index' always does. The "
         "behaviour that depends on THIS entry is pinned by "
         "test_the_dead_names_stop_being_excluded_from_the_corpus, under a "
         "non-`memory/` root where the date rule cannot interfere")


def test_the_dead_names_stop_being_excluded_from_the_corpus(tmp_path, monkeypatch):
    """Clauses 2 and 3 (as behaviour) — the extractor's eligible set no longer
    drops either dead name, and still drops `skills-index.md`.

    The same claim as behaviour, not as set membership: a file under either
    dead name is now an ordinary document, while `skills-index.md` — the one
    entry with a live writer — must still never enter the corpus.

    The fixtures sit under `knowledge/`, not `memory/`: the walk also drops any
    `memory/` file whose stem sorts >= today's date, and `'semantic…' >
    '2026-09-13'`, so in their real directory every one of these names would
    be excluded by that rule whatever the set contained — the check would
    report a verdict it could not see. The set matches on basename, so
    anywhere else exercises the identical branch.

    Why the store guard here is `try/finally` and the four older sites in this
    file are bare `kg_store.configure(...)` / `kg_store.reset()` statements
    (:43, :149, :322, :334): `tests/conftest.py` `_isolate_default_store` is an
    autouse function-scoped fixture that calls `kg_store.reset()` before every
    test, so a leak at those sites is cleared by the *next* test rather than by
    the one that leaked — survivable, but only to a reader who already knows
    the fixture exists. This test covers itself so that knowledge is not a
    precondition for reading it safely.
    """
    ne = _load("nightly_extraction_deadnames", NE_PATH)
    vault = tmp_path / "obsidian"
    for rel in ("knowledge/skills-index.md", "knowledge/semantic-relationships.md",
                "knowledge/relationship-proposals.md", "knowledge/control.md"):
        p = vault / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")
    cfg = tmp_path / "pipeline_config.yaml"
    cfg.write_text(yaml.dump({"sources": {"paths": ["knowledge"]}}))
    monkeypatch.setattr(ne, "VAULT", vault)
    monkeypatch.setattr(ne, "CONFIG_PATH", cfg)
    kg_store.configure(tmp_path / "kg.sqlite")
    try:
        x = ne.NightlyExtraction()
        got = {Path(p).name for p in x._eligible_files(full_mode=True)}
    finally:
        # `finally`, not the next statement: `_eligible_files` raises on a bad
        # config, and a raise here would otherwise leave the temp store
        # configured for every later test in the process — a leaked fixture
        # turns an unrelated failure into this test's name.
        kg_store.reset()
    assert got == {"semantic-relationships.md", "relationship-proposals.md",
                   "control.md"}, (
        "the dead reports are ordinary documents now; skills-index.md is the "
        "only self-written index that may stay out of the corpus")


def test_nothing_else_in_the_checkout_names_the_removed_notes():
    """Clause 4 — removing the two entries breaks no reference to them.

    An exclusion-set entry is just a name, so the thing that breaks when it
    goes is a *spelling*: a second deny-list, a report generator, or a job that
    reads one of the paths by hand. `0b3f00b` deleted the generators and left
    nothing pointing at either file, which is why this removal is safe; this
    pins that no future reference creeps back in. It is the suite half of the
    clause — the rest is the two tests above plus the pre-existing
    `_eligible_files` tests, which pass unchanged.

    `git grep` over tracked content is the denominator, not an `rglob`: the
    tracked checkout is what a reader or a scheduled job can be pointed at, and
    `_pipeline/` is ignored by git, so the generated artefacts that legitimately
    carry these names cannot inflate the count. Within the tracked tree the
    scope is ENUMERATED, not defaulted, and the enumeration is the whole
    claim — `scripts/`, `app/`, `workers/`, `*.py`, `*.yaml`, `*.sh`. Not
    "all code and config": a pointer spelled in a file type outside the list
    would pass uncaught, and files of any kind inside the three swept
    directories are in scope. Prose and pathspec name ONE list on purpose;
    the earlier phrasing ("code and config only") was an adjective over a
    list, and adjectives are how denominators drift. Everything
    prose-shaped stays out.
    Markdown, because prose is exactly where this removal gets recorded — an
    architecture note or changelog naming the two files by name is the
    *expected* outcome, and a fact-extractor test must not fail one. Data
    corpora for the same reason in a different extension: the first
    implementation grepped `.` minus `*.md` rather than the enumerated
    surfaces, and two eval corpora that landed in September 2026 read as
    references — `eval/djev/name_prior_corpus.jsonl` (one dedupe row, line 9,
    quoting a backlog body that names both files) and
    `eval/iv/recovered-2026-08-22..09-21.jsonl` (eight recovered-transcript
    lines, 77–84, quoting work logs from before the deletion). Neither points
    at a path; a name quoted inside a corpus row is data the eval reads, not
    code the checkout runs. Exit status 1 is git's "no matches" — a real
    answer, distinct from a failed git call, which is asserted rather than
    swallowed.
    """
    root = Path(__file__).resolve().parents[1]
    me = str(Path(__file__).resolve().relative_to(root))
    probe = ["git", "-C", str(root), "grep", "-l", "--fixed-strings",
             "-e", DEAD_DERIVED_INDEXES[0], "-e", DEAD_DERIVED_INDEXES[1]]
    # One pathspec shared by the control and the check below: two hand copies
    # of a denominator is exactly how this grep drifted from the surfaces its
    # own docstring enumerates.
    surfaces = ["scripts", "app", "workers", "*.py", "*.yaml", "*.sh",
                ":(exclude)*.md"]

    # Positive control first: this file names both strings and is a `*.py`
    # surface, so a grep that cannot see it cannot report an honest "nothing
    # else does". Without this the empty result below would be
    # indistinguishable from a silently broken call, and a check that cannot
    # fail is not a pin.
    control = subprocess.run(probe + ["--", *surfaces],
                             capture_output=True, text=True)
    assert control.returncode == 0 and me in control.stdout.split(), (
        f"the reference grep cannot see its own file (rc={control.returncode}, "
        f"{control.stdout.split()}); the empty-result assertion below would be "
        "unevaluable")

    hits = subprocess.run(
        probe + ["--", *surfaces, f":(exclude){me}"],
        capture_output=True, text=True)
    assert hits.returncode in (0, 1), (
        f"git grep failed ({hits.stderr.strip()[:160]}); the reference check is "
        "unevaluable and must not report a pass")
    others = sorted(hits.stdout.split())
    assert others == [], (
        f"{others} name a note whose generator died in 0b3f00b and which the "
        "extractor no longer excludes — whatever reads that path is reading a "
        "file nothing writes (#487)")


@pytest.mark.live_vault
def test_the_two_dead_reports_are_out_of_the_vault():
    """Clause 1 — neither report exists in the vault working tree.

    The mechanism for this clause is `automod_vault_land`, which landed vault
    commit `e4ad7729`; a code round's diff cannot carry a vault path, so this
    is the pin, and it reads the tree a reader actually opens. Marked
    `live_vault` per pytest.ini: the gate's `tests` rung runs `-m "not
    live_vault"` because a live-vault assertion judges whatever the previous
    writer left, not the candidate under test — run it directly, or through
    the vault route that writes it.

    Two things are asserted, because absence alone is the weaker claim: a file
    deleted in a dirty tree comes back on the next `git checkout`, so the
    deletion has to be committed as well as present. The directory is asserted
    first — a check that cannot see its own input reports a pass it cannot
    justify, and `ls-files` answers the empty string for a broken git call just
    as it does for a deleted file.
    """
    mem = VAULT / "memory"
    assert mem.is_dir(), f"{mem} is not readable — this check cannot report"
    for name in DEAD_DERIVED_INDEXES:
        assert not (mem / name).exists(), (
            f"memory/{name} is back: a report no generator writes, asserting a "
            "relationship count nothing recomputes (#487)")
        tracked = subprocess.run(
            ["git", "-C", str(VAULT), "ls-files", "--", f"memory/{name}"],
            capture_output=True, text=True)
        assert tracked.returncode == 0, (
            f"git ls-files failed ({tracked.stderr.strip()[:120]}); the "
            "committed-deletion half of this check is unevaluable")
        assert tracked.stdout.strip() == "", (
            f"memory/{name} is still tracked in the vault: an untracked "
            "deletion is one `git checkout` away from restoring it")


# ── the rebuild's write flag ─────────────────────────────────────────────────

def test_fact_writes_can_be_disabled_for_a_rebuild(extractor, monkeypatch):
    """A fact added during the rebuild would land in a tree about to be
    renamed to facts-quarantine-<ts>."""
    from agent_mcp import facts as facts_mod
    monkeypatch.setattr(facts_mod, "_writes_enabled", lambda: False)
    add = facts_mod._fact_add({"entity": "Lloyd", "category": "state", "fact": "x"})
    assert "error" in add and "rebuild" in add["error"]
    relate = facts_mod._fact_relate({"source": "A", "target": "B", "type": "uses"})
    assert "error" in relate and "rebuild" in relate["error"]


def test_content_hasher_honours_the_env_override(tmp_path, monkeypatch):
    """Without its own index the rebuild would skip every file the live tree
    had already extracted and produce an empty tree."""
    idx = tmp_path / "rebuild-hashes.json"
    monkeypatch.setenv("LLOYD_CONTENT_HASHES", str(idx))
    ch = _load("content_hasher_env", "scripts/memory/content_hasher.py")
    h = ch.ContentHasher()
    assert h.index_path == idx
    doc = tmp_path / "a.md"
    doc.write_text("hello")
    assert h.has_changed(doc)
    h.update_hashes([doc]); h.save()
    assert not ch.ContentHasher().has_changed(doc)
    assert idx.exists()


# ── the content-hash gate records the bytes that were extracted (#482) ──────
#
# `update_hash` re-read the file, so what the gate stored for a document was
# the digest of whatever it looked like at FLUSH time — and for a run under
# `CHECKPOINT_EVERY = 25` the only flush is the final one, so the window is the
# whole run: 545-1666s, the durations quoted at
# tests/test_extraction_single_instance.py:11-13. Anything appended to a note
# inside that window was recorded as already extracted and never was. The
# provenance half of the same hazard is fixed in `app/atomic_io.py::hash_bytes`;
# these pin the gate half.
#
# Clause key (clause N of the four graded acceptance clauses of #482):
#   1 digest-or-reread, CLI route unchanged →
#     test_update_hash_records_the_digest_it_was_given,
#     test_update_hashes_takes_path_digest_pairs_and_bare_paths,
#     test_the_cli_update_route_still_hashes_files_it_never_extracted
#   2 the swallow is closed →
#     test_an_append_after_the_digest_is_recorded_still_reads_as_changed
#   3 the index holds the digest read, workers=1 and workers=2 →
#     test_the_gate_stores_the_digest_of_the_bytes_extracted[1] / [2]
#   4 a raised ExtractionFailed gets no index entry, both branches, and the
#     return shape is pinned →
#     test_a_failed_extraction_still_gets_no_index_entry[1] / [2],
#     test_a_failed_file_is_not_hashed
#

def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _gate_index(tmp_path, tag):
    """The real ContentHasher, loaded fresh, over an index of the test's own.

    `index_path` is passed explicitly rather than through LLOYD_CONTENT_HASHES
    so no test can write `_pipeline/content-hashes.json`, which is the resume
    point of a live extractor run.
    """
    ch = _load(f"content_hasher_{tag}", "scripts/memory/content_hasher.py")
    return ch, tmp_path / f"gate-{tag}.json"


def _extraction_run(tmp_path, monkeypatch, tag):
    """A NightlyExtraction that never calls the model, gated on a tmp index.

    `_eligible_files` takes its corpus from `pipeline_config.yaml`; the harness
    points it at `docs/` under a patched `VAULT`, so the corpus is exactly the
    files the test wrote and the flush path is the real one.
    """
    ne = _load(f"nightly_extraction_{tag}",
               "scripts/memory/next-gen-memory/nightly_extraction.py")
    kg_store.configure(tmp_path / "kg.sqlite")
    facts = tmp_path / "facts"
    facts.mkdir()
    monkeypatch.setattr(fx, "FACTS_DIR", facts)
    x = ne.NightlyExtraction()
    x.extractor.facts_dir = facts
    monkeypatch.setattr(ne, "VAULT", tmp_path)
    monkeypatch.setattr(ne, "_load_pipeline_config",
                        lambda: {"sources": {"paths": ["docs"]}})
    ch, idx = _gate_index(tmp_path, tag)
    monkeypatch.setattr(ne, "ContentHasher",
                        lambda: ch.ContentHasher(index_path=idx))
    (tmp_path / "docs").mkdir()
    return x, ch, idx


def _one_fact(md_file, *a, **k):
    name = Path(md_file).name
    return {"entity": "Gate", "category": "state",
            "facts": [{"fact": f"{name} was extracted through the gate",
                       "confidence": 0.9}]}


def test_update_hash_records_the_digest_it_was_given(tmp_path):
    """Clause 1: a caller that already hashed the bytes must not have them
    re-read — and a caller with nothing to offer still gets the file hashed."""
    ch, idx = _gate_index(tmp_path, "supplied")
    h = ch.ContentHasher(index_path=idx)
    doc = tmp_path / "note.md"
    doc.write_bytes(b"the bytes that were read\n")
    digest = _sha(doc)
    doc.write_bytes(b"the bytes that were read\nplus a line appended mid-run\n")

    h.update_hash(doc, digest)
    h.save()
    fresh = ch.ContentHasher(index_path=idx)
    assert fresh._hashes[str(doc)]["sha256"] == digest, (
        "the gate stored a re-read of the file, not the digest it was handed")
    assert fresh.has_changed(doc), (
        "the appended line is marked extracted and will never be fact-extracted")

    # With no digest the file on disk is hashed. That is the CLI `--update`
    # route (content_hasher.py:141), which hashes files it never extracted.
    cli = tmp_path / "cli.md"
    cli.write_bytes(b"hashed from disk, never extracted\n")
    h.update_hash(cli)
    h.save()
    fresh = ch.ContentHasher(index_path=idx)
    assert fresh._hashes[str(cli)]["sha256"] == _sha(cli)
    assert not fresh.has_changed(cli)


def test_update_hashes_takes_path_digest_pairs_and_bare_paths(tmp_path):
    """Clause 1 again, one level up: `update_hashes` takes the `(path,
    digest)` pairs the extraction checkpoint now carries, and a bare path still
    means "hash this file as it is on disk", which is what the CLI route
    passes."""
    ch, idx = _gate_index(tmp_path, "pairs")
    h = ch.ContentHasher(index_path=idx)
    carried = tmp_path / "carried.md"
    carried.write_bytes(b"v1\n")
    digest_of_read = _sha(carried)
    carried.write_bytes(b"v1\nv2 appended after the read\n")
    bare = tmp_path / "bare.md"
    bare.write_bytes(b"only ever hashed from disk\n")

    h.update_hashes([(carried, digest_of_read), bare])
    h.save()
    fresh = ch.ContentHasher(index_path=idx)
    assert fresh._hashes[str(carried)]["sha256"] == digest_of_read
    assert fresh._hashes[str(bare)]["sha256"] == _sha(bare)
    assert fresh.has_changed(carried)
    assert not fresh.has_changed(bare)


def test_an_append_after_the_digest_is_recorded_still_reads_as_changed(tmp_path):
    """Clause 2: record, then append, then save and reload. Against the
    pre-fix tree the digest is dropped and the appended-to file is what gets
    recorded, so a fresh hasher reports it unchanged forever."""
    ch, idx = _gate_index(tmp_path, "swallow")
    h = ch.ContentHasher(index_path=idx)
    doc = tmp_path / "daily.md"
    doc.write_bytes(b"morning entry\n")
    h.update_hash(doc, _sha(doc))
    doc.write_bytes(b"morning entry\nevening entry, appended after the digest\n")
    h.save()
    assert ch.ContentHasher(index_path=idx).has_changed(doc), (
        "the evening entry is permanently marked extracted")


@pytest.mark.parametrize("workers", [1, 2])
def test_the_gate_stores_the_digest_of_the_bytes_extracted(tmp_path, monkeypatch,
                                                          workers):
    """Clause 3: end to end through `_extract_all_facts`, in the sequential and
    the parallel branch both, a note appended to while the run is still walking
    the vault must leave the gate holding the digest of the bytes that were
    read — and therefore must still read as changed on the next run."""
    x, ch, idx = _extraction_run(tmp_path, monkeypatch, f"gate{workers}")
    docs = []
    for i in range(3):
        d = tmp_path / "docs" / f"n{i}.md"
        d.write_text(f"note {i} says something worth keeping\n", encoding="utf-8")
        docs.append(d)
    read = {d: _sha(d) for d in docs}

    def append_mid_run(md_file, content, existing_facts="", start_offset=0):
        # `start_offset` is the resume point #1151 added to the extractor's
        # seam; a double that ignored it could not tell a resumed pass from a
        # restart, which is what the coverage tests are for.
        # The vault is live: someone appends between the read and the flush.
        Path(md_file).write_text(content + "\nappended mid-run\n", encoding="utf-8")
        return _one_fact(md_file)

    monkeypatch.setattr(x.extractor, "extract_from_document", append_mid_run)
    x._extract_all_facts(full_mode=False, workers=workers)

    stored = json.loads(idx.read_text())["hashes"]
    fresh = ch.ContentHasher(index_path=idx)
    for d in docs:
        assert stored[str(d)]["sha256"] == read[d], (
            f"{d}: the gate holds a re-read taken after the append, not the "
            f"digest of the {read[d][:8]} bytes that were extracted")
        assert fresh.has_changed(d), (
            f"{d}: the mid-run append is marked extracted and never re-processed")
    assert x.last_files_processed == 3
    kg_store.reset()


@pytest.mark.parametrize("workers", [1, 2])
def test_a_failed_extraction_still_gets_no_index_entry(tmp_path, monkeypatch,
                                                      workers):
    """Clause 4: `ok=False` must keep a file out of `pending` whatever the new
    signature is — hashing a document whose extraction raised marks a transient
    vLLM error as done forever."""
    x, ch, idx = _extraction_run(tmp_path, monkeypatch, f"fail{workers}")
    good = tmp_path / "docs" / "good.md"
    good.write_text("the model answered for this one\n", encoding="utf-8")
    bad = tmp_path / "docs" / "bad.md"
    bad.write_text("the model wedged on this one\n", encoding="utf-8")

    def wedge(md_file, content, existing_facts="", start_offset=0):
        # `start_offset` is the resume point #1151 added to the extractor's
        # seam; a double that ignored it could not tell a resumed pass from a
        # restart, which is what the coverage tests are for.
        if Path(md_file).name == "bad.md":
            raise fx.ExtractionFailed("vLLM wedged")
        return _one_fact(md_file)

    monkeypatch.setattr(x.extractor, "extract_from_document", wedge)
    x._extract_all_facts(full_mode=False, workers=workers)

    stored = json.loads(idx.read_text())["hashes"]
    assert str(good) in stored
    assert str(bad) not in stored, (
        "a failed extraction reached the index: bad.md is marked done forever")
    assert x.last_failed_files == 1
    kg_store.reset()


def test_the_cli_update_route_still_hashes_files_it_never_extracted(tmp_path):
    """The one caller with no digest to offer is the CLI, and it is a separate
    process: `--update` walks a directory and hashes everything it finds. Run
    as the process it is, so a signature change that broke it is caught at the
    boundary rather than by re-calling the same Python function."""
    idx = tmp_path / "cli-index.json"
    scan = tmp_path / "scan"
    scan.mkdir()
    note = scan / "a.md"
    note.write_text("alpha\n", encoding="utf-8")

    r = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "memory" / "content_hasher.py"),
         str(scan), "--update"],
        capture_output=True, text=True, timeout=120,
        env=dict(os.environ, LLOYD_CONTENT_HASHES=str(idx)))
    assert r.returncode == 0, r.stderr[-2000:]
    stored = json.loads(idx.read_text())["hashes"]
    assert stored[str(note)]["sha256"] == _sha(note), (
        "`--update` recorded something other than the file on disk; it has no "
        "digest to carry and must keep hashing")


# ── backlog-citation entities (#743) ────────────────────────────────────────
# Prose that says "see backlog #1095" names a row in a tracker, not a thing the
# graph knows about. The extractor minted an entity for every such number: the
# The 2026-09-15 triage measured 187 rows carrying 641 active facts, every one
# `provenance='EXTRACTED'`, 12 of them created on 09-13 alone, and new rows were
# still being created on 2026-09-22, the day this rule was written — a live mint,
# not legacy. (Live counts move daily and cannot be re-measured from a worktree;
# the post-landing check is rows created after the landing sha, not a flat
# total.) The name is a plain multi-word Capitalized string with no extension, so
# every extension-based rule in `looks_like_junk_entity` is blind to it, and
# `task #N` was the only tracker shape the pipeline-exhaust rule covered.

#: Every whole-name spelling the clause demands refused.
CITATION_SPELLINGS = (
    "Backlog Item #338",   # triage's own example
    "backlog item 338",    # no sigil, all lowercase
    "backlog #1095",       # the newest row at triage, created 2026-09-15
    "Backlog #945",        # bare board noun plus a sigil
    "Board Item #12",      # the other tracker noun
)

#: The escape hatch `looks_like_junk_entity` carries, exercised on both sides.
PROJECT_NOTE = "projects/lloyd/voice/x.md"


@pytest.fixture
def sidecar(tmp_path, monkeypatch):
    """The candidates sidecar, redirected off the real tree."""
    p = tmp_path / "entity-candidates.jsonl"
    monkeypatch.setattr(en, "ENTITY_CANDIDATES_PATH", p)
    # The seen-name set is process-wide, so a name an earlier test recorded
    # would be silently dropped here and this file's sidecar assertions would
    # pass on nothing.
    monkeypatch.setattr(en, "_KNOWN_CANDIDATES", set())
    monkeypatch.setattr(en, "_KNOWN_CANDIDATES_LOADED", False)
    en.reset_identity_schema_cache()
    yield p
    en.reset_identity_schema_cache()


def _candidates(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _answer(prompt_payload):
    """A stand-in `_call_llm` that answers every chunk with one canned JSON."""
    body = json.dumps(prompt_payload)
    return lambda prompt: body


# ── clause 1: the predicate refuses the whole name, in every spelling ────────

def test_a_backlog_citation_is_junk_in_every_spelling():
    for name in CITATION_SPELLINGS:
        assert en.looks_like_junk_entity(name) is True, name
    assert en.is_valid_entity_name("Backlog Item #338") is False


# ── clause 2: no projects/ exemption for a citation ──────────────────────────

def test_the_citation_rule_is_not_exempted_by_a_project_note():
    """`_EXHAUST_RE` stands down when `source_doc` starts with `projects/`,
    because a project note may legitimately be about a task. A citation is a
    citation whoever wrote the note — two of the rows counted at triage came
    from `projects/` prose — so this rule ignores the argument."""
    for source_doc in (None, "", PROJECT_NOTE):
        for name in CITATION_SPELLINGS:
            assert en.looks_like_junk_entity(name, source_doc) is True, (name, source_doc)
    # Positive control that the argument is not simply ignored everywhere, which
    # would make the loop above pass without the citation rule existing: the
    # exhaust rule still bends for a project note.
    assert en.looks_like_junk_entity("Sweep Run 313") is True
    assert en.looks_like_junk_entity("Sweep Run 313", PROJECT_NOTE) is False


# ── clause 3: precision ──────────────────────────────────────────────────────

def test_the_citation_rule_keeps_the_names_the_graph_and_the_eval_need():
    """Digits are required and the pattern is anchored at both ends, because
    `Backlog System` is the gold entity for the backlog-overview eval, and
    `Backlog` / `Backlog Item` are live digitless entities the 2026-09-15 triage
    counted at 82 and 89 active facts."""
    for name in ("Backlog", "Backlog Item", "Backlog System", "Lloyd Backlog",
                 "Autonomy Backlog Pipeline"):
        assert en.looks_like_junk_entity(name) is False, name
    # A citation inside a longer name is a mention of one, not the entity's own
    # name, so it stays writable.
    assert en.looks_like_junk_entity("Summary for backlog item #338 in review") is False
    assert en.looks_like_junk_entity("Triage of backlog item #338") is False


def test_a_long_name_merely_containing_a_citation_is_not_refused_by_this_rule():
    """Nine words is a sentence to this module, and this name is nine words: the
    composite predicate does refuse it, but by the pre-existing
    whole-name-is-a-sentence rule (`len(s.split()) >= 8`), not by the citation
    rule, which this change does not let reach that far. The citation sits
    mid-string, so only an anchored whole name is a citation."""
    name = "Triage of backlog item #338 in the nightly chain"
    assert en.is_backlog_citation_entity(name) is False
    assert en.looks_like_junk_entity(name) is True


# ── #1643: a whole name that is ONLY a number is the same pointer ────────────
# #743 anchored `_CITATION_RE` to `backlog|board … #N`, which leaves the other
# spelling of the same pointer wide open: a name whose every character is the
# number. Measured on the live store 2026-09-28 through `app.kg_store.store()`:
# 112 entity rows whose whole name matches `#?\d+` — 87 bare digits, 25 `#N` —
# carrying 442 live (unexpired) facts, and 16 of those rows were minted AFTER
# the 09-23 rebuild wrote the other 96: 4 on 09-24, 11 on 09-25, 1 on
# 2026-09-27T05:30Z, 107 of the 112 `kind='task'`. That last pattern is the
# proof the mint is still live rather than legacy: `task` is what the extraction
# prompt asks for, and a bare number answers to it. Counts move with every
# nightly rebuild, so the post-landing check is rows created after this landing,
# never a flat total.

#: Both number-only spellings, one of each width the store actually holds.
NUMBER_ONLY_SPELLINGS = ("1051", "#1051", "294", "#294", "002")


# ── #1643 clause 1: the predicate refuses the number itself ──────────────────

def test_a_whole_name_that_is_only_a_number_is_refused_by_both_predicates():
    """`is_backlog_citation_entity` is the mint site's predicate and
    `looks_like_junk_entity` is the extractor's, and a name that is nothing but
    a number is a pointer to a tracker row under both."""
    for name in NUMBER_ONLY_SPELLINGS:
        assert en.is_backlog_citation_entity(name) is True, name
        assert en.looks_like_junk_entity(name) is True, name
    assert en.is_valid_entity_name("1051") is False
    # No `projects/` escape hatch, for the reason #743 gave: a citation is a
    # citation whoever wrote the note.
    for source_doc in (None, "", PROJECT_NOTE):
        for name in NUMBER_ONLY_SPELLINGS:
            assert en.looks_like_junk_entity(name, source_doc) is True, (name, source_doc)


def test_extraction_refuses_a_bare_number_typed_as_a_task(extractor, sidecar, monkeypatch):
    """The mint boundary, not the predicate: the same walk that put
    `facts/1051/1051-overview.md` on disk (`entity: '1051'`, `kind='task'`,
    created 2026-09-25T01:35:32Z) has to end at the candidates sidecar instead
    of at a registered row. Driven through the extractor AND the gate, because
    `write_fact_file` reaches the gate without passing the extractor's check."""
    e = extractor
    number = "7441051"
    monkeypatch.setattr(e, "_call_llm", _answer({
        "entity": "Lloyd", "entity_type": "system", "category": "state",
        "facts": [_fact("the note refers to the item by number only",
                        entity=number, entity_type="task")]}))

    out = e.extract_from_document(Path(PROJECT_NOTE), "see 7441051 for the fix\n")

    assert out["facts"] == [], "the number-named fact was filed anyway"
    assert not (e.facts_dir / number).exists(), (
        f"the extractor still minted facts/{number}/ — the shape the live store holds")
    assert kg_store.store().entities.lookup(number) is None
    cands = _candidates(sidecar)
    assert [c["name"] for c in cands] == [number], cands
    assert cands[0]["declared_type"] == "task"

    # The gate is the mint site, so the `#N` spelling is refused there too, and
    # a caller that skips extraction entirely gets the same verdict.
    entity, verdict = en.gate_entity_name("#7441052", declared_type="task",
                                          source_doc=PROJECT_NOTE)
    assert (entity, verdict) == ("", "candidate")
    assert kg_store.store().entities.lookup("#7441052") is None
    assert e.write_fact_file("7441053", "state", {"facts": [_fact("x")]},
                             source_doc=PROJECT_NOTE) is None
    assert not (e.facts_dir / "7441053").exists()


# ── #1643 clause 2: precision — names that merely carry digits ───────────────

def test_the_number_rule_still_passes_names_that_carry_digits_without_being_one():
    """Every real name the graph needs has a digit in it somewhere and is not a
    number: `1Password` leads with one, `PyTorch 2.7` ends with a version, and
    `Triage of backlog item #338` mentions a citation inside a name. Refusing a
    name that CONTAINS digits would take the release-name and version entities
    with it, so the rule is `fullmatch` on the whole name and nothing looser."""
    for name in ("Backlog System", "1Password", "PyTorch 2.7",
                 "Triage of backlog item #338", "Ubuntu 24.04", "CUDA 12.6",
                 "Backlog", "Backlog Item", "GPT-4"):
        assert en.is_backlog_citation_entity(name) is False, name
        assert en.looks_like_junk_entity(name) is False, name
    # Positive control that the refusals above are the rule firing and not this
    # module refusing everything with a digit in it.
    assert en.looks_like_junk_entity("1051") is True

    # The rebuild seam. `kg_rebuild.py:240` and `:692` call
    # `looks_like_junk_entity(name, source_doc)`, and that second argument is what
    # relaxes `_EXHAUST_RE` under `projects/` notes — so the refusal has to survive
    # it, or the next rebuild re-mints exactly the rows #743's sweep is expiring.
    for name in ("1051", "#1051"):
        assert en.looks_like_junk_entity(name, PROJECT_NOTE) is True
    assert en.looks_like_junk_entity("PyTorch 2.7", PROJECT_NOTE) is False


# ── clause 4: the mint is refused before the typed_new branch ────────────────

def test_extraction_refuses_a_fresh_backlog_citation_typed_as_a_task(extractor, sidecar,
                                                                     monkeypatch):
    """The model may assert any legal `entity_type` — the extraction prompt
    demands one for every fact and `task` is a legal `SCHEMA_TYPES` value, which
    is precisely how these rows were minted — and the name still must not reach
    `gate_entity_name`'s `typed_new` branch, and must not be dropped silently."""
    e = extractor
    citation = "Backlog Item #744001"
    monkeypatch.setattr(e, "_call_llm", _answer({
        "entity": "Lloyd", "entity_type": "system", "category": "state",
        "facts": [_fact("the triage note cites a board row",
                        entity=citation, entity_type="task")]}))

    out = e.extract_from_document(Path(PROJECT_NOTE), "cites backlog item 744001\n")

    assert out["facts"] == [], "the citation fact was filed anyway"
    assert not (e.facts_dir / citation).exists()
    assert kg_store.store().entities.lookup(citation) is None
    cands = _candidates(sidecar)
    assert [c["name"] for c in cands] == [citation]
    assert cands[0]["declared_type"] == "task"
    assert "citation" in cands[0]["reason"]
    # A caller that skips extraction is refused a second time, and under a
    # projects/ source_doc, which is the write_fact_file route's `enforce=False`.
    assert e.write_fact_file(citation, "state", {"facts": [_fact("x")]},
                             source_doc=PROJECT_NOTE) is None
    assert not (e.facts_dir / citation).exists()


def test_the_gate_itself_refuses_a_citation_before_its_typed_new_branch(extractor,
                                                                        sidecar):
    """The seam one level down: `gate_entity_name` is the mint site, so no
    caller reaching it directly — with a legal type, from any source document —
    can register the name either."""
    for name, declared in (("Board Item #744002", "task"),
                           ("backlog #744003", "concept"),
                           ("Backlog Item #744004", None)):
        entity, verdict = en.gate_entity_name(name, declared_type=declared,
                                              source_doc=PROJECT_NOTE)
        assert (entity, verdict) == ("", "candidate"), name
        assert kg_store.store().entities.lookup(name) is None
    assert sorted(c["name"] for c in _candidates(sidecar)) == [
        "Backlog Item #744004", "Board Item #744002", "backlog #744003"]


def test_the_mcp_fact_add_route_refuses_a_citation_name(tmp_path, monkeypatch):
    """The seam one process further out. `fact_add` runs in the MCP server
    process, and its own junk check (`agent_mcp/facts.py:455`) is the predicate
    clause 1 widens — so a caller filing interactively under a whole-name
    citation is now refused where it previously registered a row. Driven through
    the real handler, because the facts tree and the store are on the far side of
    that boundary and a call to the predicate is not a call across it.

    The handler resolves every path from ITS OWN module-global `FACTS_ROOT`
    (imported from `agent_mcp._shared`, which `app.paths` anchors at the real
    vault facts tree), so both copies are redirected here. Asserting against the
    extraction fixture's directory instead would be an assertion that cannot
    fail: nothing on this path ever writes there.

    The second half is the positive control, and it is load-bearing: one accepted
    non-citation name proves the directory and store assertions below CAN fail,
    which is the only thing that makes their negations evidence."""
    from agent_mcp import _shared, facts as mcp_facts

    root = tmp_path / "mcp-facts"
    root.mkdir()
    kg_store.configure(tmp_path / "kg.sqlite")
    monkeypatch.setattr(_shared, "FACTS_ROOT", root)
    monkeypatch.setattr(mcp_facts, "FACTS_ROOT", root)
    _shared._invalidate_entity_dirs_cache()

    control = "Zephyr Widget Framework"
    ok = mcp_facts._fact_add({"entity": control, "category": "state",
                              "fact": "the control entity got its fact"})
    assert ok.get("success") and "error" not in ok, ok
    assert (root / control).is_dir(), "the control wrote no directory, so the " \
        "assertions below would pass on an unwritable tree and prove nothing"
    assert kg_store.store().entities.lookup(control) is not None

    citation = "Backlog Item #744005"
    result = mcp_facts._fact_add({"entity": citation, "category": "state",
                                  "fact": "the triage note cites a board row",
                                  "source_doc": PROJECT_NOTE})
    assert result.get("code") == "INVALID_PARAM", result
    assert citation in result["error"]
    assert not (root / citation).exists()
    assert kg_store.store().entities.lookup(citation) is None
    monkeypatch.undo()
    kg_store.reset()
    _shared._invalidate_entity_dirs_cache()


# ── clause 5: purpose preserved ──────────────────────────────────────────────

def test_extraction_still_mints_a_genuinely_new_typed_entity(extractor, sidecar,
                                                             monkeypatch):
    """Widening the junk predicate must not turn `typed_new` into a blanket
    refusal: an undeclared, non-citation entity named by the model with a legal
    type still gets its row and its fact file."""
    e = extractor
    monkeypatch.setattr(e, "_call_llm", _answer({
        "entity": "Lloyd", "entity_type": "system", "category": "state",
        "facts": [_fact("the router fronts the alert channel",
                        entity="Foghorn Signal Router", entity_type="system")]}))

    out = e.extract_from_document(Path("knowledge/software/x.md"), "the router\n")

    assert [f["entity"] for f in out["facts"]] == ["Foghorn Signal Router"]
    assert kg_store.store().entities.lookup("Foghorn Signal Router") == "Foghorn Signal Router"
    assert kg_store.store().entities.kinds().get("Foghorn Signal Router") == "system"
    written = e.write_fact_file("Foghorn Signal Router", "state",
                               {"facts": out["facts"]})
    assert written is not None and written.exists()
    assert _candidates(sidecar) == []


# ── per-document coverage: the chunk cap is a result, not a print (#1151) ────
#
# `FactExtractor._chunk_content` windows one document into at most `MAX_CHUNKS`
# chunks, so one pass over one document reads at most `CHUNK_BUDGET_CHARS`
# (47,000) chars. Until this section the shortfall left that function as a bare
# `print`: `_process_single_file` returned ok=True for a 955k-char feed, the run
# hashed it, and `ContentHasher.has_changed` skipped it forever — the unread
# tail was never revisited and `failed=0` read as full coverage. Live cost at
# triage: 18 allow-listed documents sit past the ceiling and 6-15 of them
# carried a stored sha equal to the file's live sha in
# `_pipeline/content-hashes.json` (`knowledge/tools/openclaw/updates.md`,
# 957,489 chars, 4.9 % of it ever sent to the model).
#
# Clause key (clause N of the five graded acceptance clauses of #1151):
#   1 coverage is a field of the result →
#     test_extraction_reports_the_chars_it_covered
#   2 the next pass starts at the offset where coverage ended →
#     test_a_truncated_document_resumes_where_coverage_ended
#   3 no complete record while the tail is unread, and coverage advances to a
#     fixed point → test_an_uncovered_tail_is_not_recorded_as_complete
#   4 `PIPELINE_RESULT` carries the shortfall →
#     tests/test_extraction_single_instance.py::
#         test_the_pipeline_result_names_documents_whose_tail_went_unread
#   5 the full-coverage claim is corrected at both sites →
#     test_the_full_coverage_claim_is_gone_from_both_sites,
#     test_one_pass_over_one_document_covers_the_budget_it_claims
#

DOC_CELL = 100                              # chars per cell of a synthetic doc
DOC_MARKER = "MARKER-PAST-ONE-CHUNK-PASS"    # 25 chars, marks the unread tail
ONE_PASS_CHARS = 47_000                     # (MAX_CHUNKS-1)*7800 + CHUNK_SIZE


def _tall_doc(n_chars: int, marker_at: int | None = None) -> str:
    """A document of exactly `n_chars` whose every 100-char cell is distinct.

    Distinct cells are what make a chunk's source offset recoverable: the
    stubbed model locates the chunk it was sent by searching the document for
    it, and a repeating filler would alias onto an earlier offset. `marker_at`
    plants `DOC_MARKER` inside the region one pass cannot reach, so a test can
    tell "resumed" from "restarted at 0".
    """
    doc = "".join(f"CELL{c:06d} " + "x" * (DOC_CELL - 11)
                  for c in range(-(-n_chars // DOC_CELL)))[:n_chars]
    if marker_at is not None:
        doc = (doc[:marker_at] + DOC_MARKER
               + doc[marker_at + len(DOC_MARKER):])
    assert len(doc) == n_chars, "the document must be exactly n_chars long"
    return doc


# The extraction template delimits the document block with these two headings.
CONTENT_HEAD = "\nContent:\n"
CONTENT_TAIL = "\n\nKnown entities"
NO_FACTS = '{"entity": "", "category": "state", "facts": []}'


def _model_that_records_offsets(content: str, log: list):
    """A stand-in `FactExtractor._call_llm` recording the source offset of every
    chunk it is sent, and answering with no facts.

    The offset comes back out of the prompt — the content block is sliced at the
    template's own headings and located in the document — so what these tests
    pin is what the model was *handed*, not what the chunker claims to have
    returned.
    """
    def _call(prompt: str) -> str:
        block = prompt.split(CONTENT_HEAD, 1)[1].split(CONTENT_TAIL, 1)[0]
        log.append((content.find(block), block))
        return NO_FACTS
    return _call


def test_one_pass_over_one_document_covers_the_budget_it_claims():
    """The ceiling every clause below is written against: 6 chunks of 8,000
    chars stepping 7,800 (200 chars of overlap carried across each cut) reach
    47,000 chars, which is why a 955k-char feed was 4.9 % covered."""
    step = fx.CHUNK_SIZE - fx.CHUNK_OVERLAP
    assert fx.CHUNK_BUDGET_CHARS == ONE_PASS_CHARS
    assert fx.CHUNK_BUDGET_CHARS == (fx.MAX_CHUNKS - 1) * step + fx.CHUNK_SIZE

    # ...and the chunker honours it: the constant is not the only thing the
    # clauses below rest on, so the last chunk actually handed over ends there.
    long_doc = _tall_doc(ONE_PASS_CHARS + 5_000)
    chunks = fx.FactExtractor._chunk_content(None, long_doc)
    assert len(chunks) == fx.MAX_CHUNKS
    assert chunks[-1][0] + len(chunks[-1][1]) == fx.CHUNK_BUDGET_CHARS, (
        "_chunk_content stops somewhere other than the budget the test names")
    short = _tall_doc(1_200)
    assert fx.FactExtractor._chunk_content(None, short) == [(0, short)], (
        "a document inside the budget is not returned whole from offset 0")


def test_extraction_reports_the_chars_it_covered(extractor, monkeypatch):
    """Clause 1: coverage is a field of the extraction result, not a line on
    stdout. `chars_total` is the whole document; `chars_covered` is the end
    offset of the last chunk that reached the model — the document's own length
    when it fits the budget, `CHUNK_BUDGET_CHARS` when it does not."""
    e = extractor
    monkeypatch.setattr(e, "_call_llm", lambda p: NO_FACTS)

    short = _tall_doc(3000)
    out = e.extract_from_document(Path("docs/short.md"), short)
    assert out["chars_total"] == len(short) == 3000
    assert out["chars_covered"] == 3000, "a doc inside the budget is fully covered"

    tall = _tall_doc(60_000, marker_at=50_000)
    out = e.extract_from_document(Path("docs/tall.md"), tall)
    assert out["chars_total"] == len(tall) == 60_000
    assert out["chars_covered"] == fx.CHUNK_BUDGET_CHARS == ONE_PASS_CHARS


def test_a_truncated_document_resumes_where_coverage_ended(extractor, monkeypatch):
    """Clause 2: the first pass over a 60,000-char document sends the six chunks
    starting at 0, 7800 … 39000 and stops at 47,000; the next pass, given the
    offset that pass reported, starts at 47,000. The marker planted at 50,000 is
    the proof: it is unread by pass 1 and read by pass 2, which a restart from 0
    could not do within the same budget."""
    e = extractor
    doc = _tall_doc(60_000, marker_at=50_000)
    step = fx.CHUNK_SIZE - fx.CHUNK_OVERLAP

    seen: list = []
    monkeypatch.setattr(e, "_call_llm", _model_that_records_offsets(doc, seen))
    first = e.extract_from_document(Path("docs/feed.md"), doc)
    assert [off for off, _ in seen] == [i * step for i in range(fx.MAX_CHUNKS)]
    assert first["chars_covered"] == ONE_PASS_CHARS
    assert not any(DOC_MARKER in b for _, b in seen), "one pass already read the tail"

    seen.clear()
    second = e.extract_from_document(Path("docs/feed.md"), doc,
                                     start_offset=first["chars_covered"])
    assert seen[0][0] == ONE_PASS_CHARS, (
        f"the resumed pass started at {seen[0][0]}, not at the offset pass 1 "
        "reported: coverage restarts and the tail is never reached")
    assert any(DOC_MARKER in b for _, b in seen), "the resumed pass never reached the marker"
    assert second["chars_covered"] == second["chars_total"] == 60_000


def test_an_uncovered_tail_is_not_recorded_as_complete(tmp_path, monkeypatch):
    """Clause 3, mirroring `test_a_failed_file_is_not_hashed`: a document whose
    tail went unread keeps reading as changed and its stored offset grows, and
    the pass that reaches the end records it complete. Neither skipped forever
    nor re-read from 0 forever — and a third run extracts nothing at all.
    """
    x, ch, idx = _extraction_run(tmp_path, monkeypatch, "coverage")
    doc = tmp_path / "docs" / "feed.md"
    doc.write_text(_tall_doc(60_000, marker_at=50_000), encoding="utf-8")
    seen: list = []
    monkeypatch.setattr(x.extractor, "_call_llm",
                        _model_that_records_offsets(doc.read_text(encoding="utf-8"), seen))

    x._extract_all_facts(full_mode=False)
    stored = json.loads(idx.read_text())["hashes"][str(doc)]
    assert stored["covered_through"] == ONE_PASS_CHARS
    assert stored["complete"] is False
    assert ch.ContentHasher(index_path=idx).has_changed(doc), (
        "the unread tail is recorded as done: the 47,000 chars read are the "
        "whole document as far as the next run is concerned")
    assert x.last_truncated_files == ["docs/feed.md"]
    assert seen[0][0] == 0, "a document with no stored offset must start at 0"

    seen.clear()
    x._extract_all_facts(full_mode=False)
    assert seen[0][0] >= ONE_PASS_CHARS, "pass 2 re-read the prefix instead of resuming"
    stored = json.loads(idx.read_text())["hashes"][str(doc)]
    assert stored["covered_through"] == 60_000
    assert stored["complete"] is True
    assert not ch.ContentHasher(index_path=idx).has_changed(doc), (
        "the whole document has been read and the index still calls it changed: "
        "it would now be re-extracted every night forever")
    assert x.last_truncated_files == []

    seen.clear()
    x._extract_all_facts(full_mode=False)
    assert seen == [], "a covered, unchanged document was extracted a third time"
    kg_store.reset()


def test_a_shortened_document_restarts_coverage_at_zero(tmp_path, monkeypatch):
    """The resume offset is keyed to the recorded content hash, so a feed that
    is rewritten shorter cannot be "resumed" past its own new end and recorded
    complete with its tail unread — the same laundering one layer down. The
    digest no longer matches, so coverage restarts at 0."""
    x, ch, idx = _extraction_run(tmp_path, monkeypatch, "shorten")
    doc = tmp_path / "docs" / "feed.md"
    doc.write_text(_tall_doc(60_000, marker_at=50_000), encoding="utf-8")
    seen: list = []
    monkeypatch.setattr(x.extractor, "_call_llm",
                        _model_that_records_offsets(doc.read_text(encoding="utf-8"), seen))
    x._extract_all_facts(full_mode=False)
    assert json.loads(idx.read_text())["hashes"][str(doc)]["covered_through"] == ONE_PASS_CHARS

    rewritten = _tall_doc(55_000)
    doc.write_text(rewritten, encoding="utf-8")
    monkeypatch.setattr(x.extractor, "_call_llm",
                        _model_that_records_offsets(rewritten, seen))
    seen.clear()
    x._extract_all_facts(full_mode=False)
    assert seen[0][0] == 0, (
        "coverage resumed into bytes of a document that no longer contains them")
    kg_store.reset()


def test_the_full_coverage_claim_is_gone_from_both_sites():
    """Clause 5: the comment above the chunk constants and the `_chunk_content`
    docstring both asserted that long docs get "full coverage", which was only
    true up to `MAX_CHUNKS`. Neither may keep the claim, and the docstring must
    name the budget that replaces it."""
    src = (ROOT / "scripts" / "memory" / "next-gen-memory"
           / "fact_extractor.py").read_text(encoding="utf-8")
    assert "full coverage" not in src.lower(), (
        "a full-coverage claim survives in fact_extractor.py: the next reader "
        "inherits it as a guarantee")
    assert "CHUNK_BUDGET_CHARS" in src, "the budget must be named where the claim was"
    doc = fx.FactExtractor._chunk_content.__doc__ or ""
    assert "MAX_CHUNKS" in doc and "CHUNK_BUDGET_CHARS" in doc, (
        "_chunk_content's docstring does not state the cap it enforces")


def test_a_digest_without_coverage_is_trusted_only_below_the_budget(tmp_path, monkeypatch):
    """The migration rule, pinned. Every entry in the live index was written
    before coverage was tracked and says nothing about how much of its file was
    read. Distrusting all of them would put the whole recorded corpus back through
    the model in one pass — every entry in the index, whatever its file's size;
    trusting all of them keeps the oversized feeds skipped forever. Size separates
    them: a document under `CHUNK_BUDGET_CHARS` could only
    have been read whole by the pass that recorded it, so its digest still means
    done.
    """
    x, ch, idx = _extraction_run(tmp_path, monkeypatch, "migration")
    docs = tmp_path / "docs"
    docs.mkdir(parents=True, exist_ok=True)
    short = docs / "short.md"
    short.write_text(_tall_doc(3000), encoding="utf-8")
    big = docs / "big.md"
    big.write_text(_tall_doc(52_000), encoding="utf-8")

    legacy = {str(p): {"sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
                       "checked_at": "2026-09-14T03:18:01Z"}
              for p in (short, big)}
    idx.write_text(json.dumps({"hashes": legacy}), encoding="utf-8")

    calls: list = []
    monkeypatch.setattr(x.extractor, "_call_llm",
                        lambda p: (calls.append(p), NO_FACTS)[1])
    x._extract_all_facts(full_mode=False)

    assert x.last_files_processed == 1, (
        "the short file's pre-#1151 digest was distrusted too: every legacy entry "
        "in the index just went back through the model")
    assert len(calls) == fx.MAX_CHUNKS, (
        "the oversized file was not given exactly one bounded pass")
    stored = json.loads(idx.read_text())["hashes"]
    assert stored[str(short)]["checked_at"] == "2026-09-14T03:18:01Z", (
        "the unchanged short file was rewritten anyway")
    assert stored[str(big)]["covered_through"] == 47_000, (
        "the oversized file kept a digest that asserts nothing and stays skipped")
    kg_store.reset()


def test_an_untrustworthy_record_re_enters_from_outside_the_window(tmp_path, monkeypatch):
    """A digest that cannot be trusted is owed work whatever the file's mtime.

    The nightly run reads files touched in the last 24 hours, which is a policy
    about *changed* documents and says nothing about a record that predates
    coverage tracking. `knowledge/tools/isaac-gr00t/prs.md` (53,966 bytes,
    hash-skipped with a live-matching digest at triage) is exactly that shape: a
    feed that stopped being edited has nothing left to re-trigger it, so under a
    window-only sweep it would sit unread forever and the acceptance check would
    still find it in the index. The short file beside it, equally stale, must
    stay out of the run — the window is untouched for every record that is
    judgeable.
    """
    x, ch, idx = _extraction_run(tmp_path, monkeypatch, "stale")
    docs = tmp_path / "docs"
    stale_big = docs / "stale-feed.md"
    stale_big.write_text(_tall_doc(52_000), encoding="utf-8")
    stale_short = docs / "stale-note.md"
    stale_short.write_text(_tall_doc(2_000), encoding="utf-8")
    three_days_ago = time.time() - 3 * 86400
    for stale in (stale_big, stale_short):
        os.utime(stale, (three_days_ago, three_days_ago))
    legacy = {str(p): {"sha256": _sha(p), "checked_at": "2026-09-14T03:18:01Z"}
              for p in (stale_big, stale_short)}
    idx.write_text(json.dumps({"hashes": legacy}), encoding="utf-8")

    calls: list = []
    monkeypatch.setattr(x.extractor, "_call_llm",
                        lambda p: (calls.append(p), NO_FACTS)[1])
    x._extract_all_facts(full_mode=False)

    assert x.last_files_processed == 1, (
        "the window admitted the stale short file too, or the stale oversized one "
        "was skipped: " + str(x.last_truncated_files))
    assert x.last_truncated_files == ["docs/stale-feed.md"]
    assert len(calls) == fx.MAX_CHUNKS
    stored = json.loads(idx.read_text())["hashes"]
    assert stored[str(stale_big)]["covered_through"] == ONE_PASS_CHARS
    assert stored[str(stale_short)]["checked_at"] == "2026-09-14T03:18:01Z", (
        "a stale document whose record is judgeable was pulled into the run: the "
        "24-hour window is not what this sweep is for")
    kg_store.reset()


def test_a_capped_run_leaves_an_unreached_record_exactly_as_it_was(tmp_path, monkeypatch):
    """The migration sweep is a read, so `--limit` cannot cost a file its record.

    `--limit` truncates the eligible list *after* the gate. Re-admission used to
    be done by deleting the entry so `get_changed_files` would return its file,
    which meant the document the cap passed by had its pre-#1151 digest erased
    and came back next run as a path the index has never seen — the same
    judgment, made by amnesia instead of by size, and invisible to anyone
    reading the index. Both feeds here are oversized and coverage-less; a
    one-file run reads one of them and must leave the other's entry byte-identical.
    """
    x, ch, idx = _extraction_run(tmp_path, monkeypatch, "cap")
    docs = tmp_path / "docs"
    feeds = [docs / "a-feed.md", docs / "b-feed.md"]
    for feed, size in zip(feeds, (52_000, 61_000)):
        feed.write_text(_tall_doc(size), encoding="utf-8")
    legacy = {str(p): {"sha256": _sha(p), "checked_at": "2026-09-14T03:18:01Z"}
              for p in feeds}
    idx.write_text(json.dumps({"hashes": legacy}), encoding="utf-8")

    monkeypatch.setattr(x.extractor, "_call_llm", lambda p: NO_FACTS)
    x._extract_all_facts(full_mode=False, limit=1)

    stored = json.loads(idx.read_text())["hashes"]
    read = [p for p in feeds if stored[str(p)].get("covered_through") is not None]
    untouched = [p for p in feeds if p not in read]
    assert len(read) == 1, (
        f"a limit=1 run was to read exactly one oversized file, read: {read}")
    assert stored[str(untouched[0])] == legacy[str(untouched[0])], (
        "the sweep erased the record of a file the cap never reached: the next "
        "run can no longer tell a pre-#1151 digest from a file it has never seen")
    assert x.last_truncated_files == [f"docs/{read[0].name}"]

    # Keep taking capped passes until both feeds are covered. Which one a given
    # pass reads is walk order, so the pin is the invariant rather than a
    # sequence: a pass changes exactly one file's record, and the file it did not
    # reach keeps the record it had — which is what the delete-to-re-admit sweep
    # broke, and what makes `--limit` safe to run against this index at all.
    before = json.loads(idx.read_text())["hashes"]
    for _ in range(4):
        if all(before[str(p)].get("complete") for p in feeds):
            break
        x._extract_all_facts(full_mode=False, limit=1)
        after = json.loads(idx.read_text())["hashes"]
        moved = [p for p in feeds if after[str(p)] != before[str(p)]]
        assert len(moved) == 1, (
            f"a limit=1 pass rewrote {len(moved)} of 2 records: {moved}")
        skipped = [p for p in feeds if p not in moved][0]
        assert after[str(skipped)] == before[str(skipped)], (
            "a pass that never reached a file changed its record")
        before = after

    assert all(before[str(p)].get("complete") for p in feeds), (
        "four one-file passes did not finish two 52k/61k documents, so coverage "
        "does not reach a fixed point under a cap: " + json.dumps(before))
    for feed in feeds:
        assert before[str(feed)]["covered_through"] == len(
            feed.read_text(encoding="utf-8")), (
            "a capped pass stopped short of the document's length yet recorded it "
            "complete")
    kg_store.reset()


# --------------------------------------------------------------------------- #
# The seam this change did not touch and had to (review of round SM_20260923_163408)
# --------------------------------------------------------------------------- #

def _kg_rebuild():
    """`scripts/memory/kg_rebuild.py`, loaded the way the other scripts here are.

    Its own suite (`tests/test_kg_rebuild_freeze.py`) does not load the module, so
    importing it from this file is what keeps the import the coverage fix needs
    (clause 3: a record with an unread tail is not a complete record) from silently
    breaking the rebuild path.
    """
    sys.path.insert(0, str(ROOT / "scripts" / "memory"))
    return _load("kg_rebuild_under_test", "scripts/memory/kg_rebuild.py")


def test_the_rebuild_extracted_count_refuses_a_record_whose_own_coverage_says_otherwise(tmp_path, monkeypatch):
    """`kg_rebuild` decides whether a rebuilt knowledge tree may be promoted from
    the count of documents extracted, read from the very index this step writes —
    and `scripts/memory/kg_rebuild.py` was not in the diff that gave entries a
    `complete` key, so the count can be satisfied by documents nobody read to the
    end. That is clause 3's rule at a second process boundary.

    The gate compares the count against `_corpus_size()` and requires 95 %
    (`GATE['corpus_coverage_pct']`), so the assertion is stated against that
    threshold rather than against a number of entries: with all four documents
    recorded complete the check sees 4 of 4, with the two capped passes recorded
    the way clause 3 requires it sees 2 of 4, and a gate that cannot tell those
    apart promotes a corpus built from unread tails.
    """
    ch, idx = _gate_index(tmp_path, "rebuild_gate")
    docs = tmp_path / "docs"
    docs.mkdir()
    whole = docs / "note.md"
    whole.write_text("a short note\n", encoding="utf-8")
    also_whole = docs / "other.md"
    also_whole.write_text("another short note\n", encoding="utf-8")
    capped = [docs / f"feed{i}.md" for i in (1, 2)]
    for feed in capped:
        feed.write_text(_tall_doc(ONE_PASS_CHARS + 900), encoding="utf-8")

    h = ch.ContentHasher(index_path=idx)
    for doc in (whole, also_whole):
        h.update_hash(doc, covered_through=len(doc.read_text(encoding="utf-8")),
                      complete=True)
    for feed in capped:
        h.update_hash(feed, covered_through=ONE_PASS_CHARS, complete=False)
    h.save()
    assert json.loads(idx.read_text())["file_count"] == 4, (
        "the index counts four documents; the point is that the scalar is not a "
        "count of documents *extracted*")

    kr = _kg_rebuild()
    monkeypatch.setattr(kr, "VAULT_DERIVED_ROOT", tmp_path)
    (tmp_path / "rebuild-content-hashes.json").write_text(
        idx.read_text(encoding="utf-8"), encoding="utf-8")

    assert kr._hashed_count() == 2, (
        "the promotion gate counted two documents whose own record says the tail "
        "is owed, so `corpus_coverage_pct` can be satisfied by unread text")
    assert kr._corpus_size() >= 4
    coverage = kr._hashed_count() / kr._corpus_size()
    assert coverage < kr.GATE["corpus_coverage_pct"] / 100.0, (
        "the fixture no longer separates the two counts, so this test proves "
        "nothing about the gate")

    # And the other half of clause 3: once the tail is covered the same document
    # is counted again, so the gate is not simply made harder to pass.
    h2 = ch.ContentHasher(index_path=idx)
    for feed in capped:
        h2.update_hash(feed, covered_through=len(feed.read_text(encoding="utf-8")),
                       complete=True)
    h2.save()
    (tmp_path / "rebuild-content-hashes.json").write_text(
        idx.read_text(encoding="utf-8"), encoding="utf-8")
    assert kr._hashed_count() == 4, (
        "a document read to the end is still refused, so coverage can never "
        "satisfy the gate")


def test_the_readme_documents_every_key_the_pipeline_result_line_carries():
    """The line is consumed by `skills/autonomy-data-pipeline/SKILL.md` as the
    nightly chain's gate, and that file and this module's `main()` were both
    outside the round that changed the line's shape. A reader with a fixed key set
    treats a dropped or renamed key as a zero, and a `truncated` that reads as 0 is
    exactly the misreading the count was added to prevent.

    `SKILL.md` is vault content this round may not write, so the contract is
    checked against the in-tree README, which states the line for both readers.
    """
    import inspect
    import re as _re
    import nightly_extraction as ne

    src = inspect.getsource(ne.main)
    emitted = set(_re.findall(r"PIPELINE_RESULT (.*?)\n", src))
    assert emitted, "main() no longer prints a PIPELINE_RESULT line"
    # Every line the function can print — the `status=locked` refusal is a
    # PIPELINE_RESULT line too, and a reader that only handles one of them will
    # not know the run never started.
    keys = sorted({m.group(1) for line in emitted
                   for m in _re.finditer(r"(\w+)=", line)})
    assert keys == ["facts", "failed", "files_processed", "status", "truncated"], keys

    readme = (ROOT / "scripts" / "memory" / "next-gen-memory" / "README.md")
    text = readme.read_text(encoding="utf-8")
    sample = [ln for ln in text.splitlines() if ln.startswith("PIPELINE_RESULT ")]
    assert sample, "the README no longer shows the line, so a reader cannot copy it"
    documented = sorted({m.group(1) for m in _re.finditer(r"(\w+)=", sample[0])})
    assert documented == keys, (
        f"the README documents {documented} but main() emits {keys}")
    assert "truncated" in text and "failed=0" in text, (
        "the README does not tell a reader that failed=0 stops meaning full "
        "coverage, which is the whole point of the count")


# ── the [N/M] progress denominator is the worked queue (#1011) ──────────────


_PROGRESS = re.compile(r"^\[(\d+)/(\d+)\] (Processing|FAILED|ERROR):", re.M)


def _progress(out):
    return [(int(n), int(m), kind) for n, m, kind in _PROGRESS.findall(out)]


@pytest.mark.parametrize("workers", [1, 2])
def test_progress_denominator_excludes_hash_skipped_files(tmp_path, monkeypatch,
                                                          capsys, workers):
    x, ch, idx = _extraction_run(tmp_path, monkeypatch, f"prog{workers}")
    docs = []
    for i in range(4):
        d = tmp_path / "docs" / f"p{i}.md"
        d.write_text(f"note {i} holds a fact\n", encoding="utf-8")
        docs.append(d)
    monkeypatch.setattr(x.extractor, "extract_from_document",
                        lambda md, c, existing_facts="", start_offset=0: _one_fact(md))
    x._extract_all_facts(full_mode=False, workers=workers)
    capsys.readouterr()

    # Second run: two notes changed, one of which the model fails on; two skip.
    docs[1].write_text("note 1 changed\n", encoding="utf-8")
    docs[3].write_text("note 3 changed\n", encoding="utf-8")

    def one_fails(md_file, content, existing_facts="", start_offset=0):
        if Path(md_file).name == "p3.md":
            raise fx.ExtractionFailed("vLLM wedged")
        return _one_fact(md_file)

    monkeypatch.setattr(x.extractor, "extract_from_document", one_fails)
    x._extract_all_facts(full_mode=False, workers=workers)
    out = capsys.readouterr().out
    lines = _progress(out)
    assert {k for _, _, k in lines} == {"Processing", "FAILED"}, out
    assert all(m == 2 for _, m, _ in lines), out
    # the scan size is still reported, on its own lines
    assert "Found 4 eligible files" in out
    assert "Skipped 2 unchanged files" in out
    kg_store.reset()


def test_progress_denominator_is_the_limit_capped_queue(tmp_path, monkeypatch, capsys):
    x, ch, idx = _extraction_run(tmp_path, monkeypatch, "proglimit")
    for i in range(5):
        (tmp_path / "docs" / f"l{i}.md").write_text(f"note {i}\n", encoding="utf-8")
    monkeypatch.setattr(x.extractor, "extract_from_document",
                        lambda md, c, existing_facts="", start_offset=0: _one_fact(md))
    x._extract_all_facts(full_mode=False, workers=1, limit=2)
    out = capsys.readouterr().out
    lines = _progress(out)
    assert [(n, m) for n, m, _ in lines] == [(1, 2), (2, 2)], out
    assert "Found 5 eligible files" in out
    kg_store.reset()


# ── #1246 clause 3: the skip count reaches the nightly run summary ───────────

def test_the_nightly_summary_prints_the_typed_pairs_the_extractor_skipped(
        tmp_path, monkeypatch):
    """The guard is only worth having if a reader can see it doing work: one
    line in the nightly log carries the count, and the grep-able
    PIPELINE_RESULT line keeps its key names untouched."""
    x, ch, idx = _extraction_run(tmp_path, monkeypatch, "skiplog")
    x.log_file = tmp_path / "nightly-extraction.log"
    st = kg_store.store()
    for name in ("Lloyd", "vLLM"):
        st.entities.register(name)
    st.edges.add({"source": "Lloyd", "target": "vLLM", "type": "uses",
                  "confidence": 0.9, "provenance": "EXTRACTED_CLASSIFIER_V4"},
                 origin="classifier")
    (tmp_path / "docs" / "lloyd.md").write_text("Lloyd serves models through vLLM\n")

    def typed_pair(md_file, content, existing_facts="", start_offset=0):
        return {"entity": "Lloyd", "category": "relationship",
                "facts": [{"fact": "Lloyd serves models through vLLM",
                           "confidence": 0.9, "category": "relationship"}]}

    monkeypatch.setattr(x.extractor, "extract_from_document", typed_pair)
    monkeypatch.setattr(x.rel_generator, "rebuild", lambda: {"total_relationships": 0})
    monkeypatch.setattr(x, "_regenerate_entity_overviews", lambda: 0)

    result = x.run_full_extraction(full_mode=True)

    assert result["success"] and result["files_processed"] == 1, result
    log = x.log_file.read_text()
    assert "Linked 0 mentions edges; 1 skipped on pairs the classifier had already typed" in log, log
    assert st.edges.active(source="Lloyd", target="vLLM")[0]["type"] == "uses"
    src = (ROOT / NE_PATH).read_text()
    line = src[src.index('f"PIPELINE_RESULT '):]
    line = line[:line.index('status=')]
    assert all(k in line for k in ("files_processed=", "facts=", "failed=", "truncated=")), line
    assert "mentions" not in line
    kg_store.reset()


# ── #1999: a refused document primary names no filing entity ─────────────────
#
# `extract_from_document` returned `primary_entity or "general"` and the nightly
# fan-out did `result.get("entity") or "general"`, so every fact of a document
# whose primary the identity gate refused, and that named no entity of its own,
# was filed under an entity called `general`: 365 facts on 2026-10-01, about
# `chat_list_sessions`, about a note's file path, about anything but a thing
# named general, and reachable by no query.

REFUSED_PRIMARY = "Quillfeather Throughput Notes"      # undeclared and untyped


def _refused_primary_answer():
    return _answer({
        "entity": REFUSED_PRIMARY, "category": "state",
        "facts": [_fact("the tool is deferred until ToolSearch is called"),
                  _fact("the canonical path of this note is under knowledge/")]})


def test_a_refused_document_primary_names_no_filing_entity(extractor, sidecar, monkeypatch):
    e = extractor
    monkeypatch.setattr(e, "_call_llm", _refused_primary_answer())

    out = e.extract_from_document(Path("knowledge/software/q.md"), "two facts\n")

    assert out["entity"] == "", out["entity"]
    assert out["entity"] != "general"
    # The facts are still returned (their fate is the caller's), and none of
    # them was given a subject it did not name.
    assert len(out["facts"]) == 2
    assert [f.get("entity") for f in out["facts"]] == [None, None]


def test_a_refused_document_primary_is_recorded_in_the_candidates_sidecar(extractor, sidecar,
                                                                          monkeypatch):
    e = extractor
    monkeypatch.setattr(e, "_call_llm", _refused_primary_answer())

    e.extract_from_document(Path("knowledge/software/q.md"), "two facts\n")

    cands = _candidates(sidecar)
    assert [c["name"] for c in cands] == [REFUSED_PRIMARY], cands
    assert kg_store.store().entities.lookup(REFUSED_PRIMARY) is None


def test_a_junk_document_primary_is_recorded_too(extractor, sidecar, monkeypatch):
    """`junk` writes no sidecar line of its own inside the gate, so before this
    a refused junk primary left no trace at all. The fan-out has no name to
    file under either way."""
    e = extractor
    assert en.looks_like_junk_entity("1051") is True
    monkeypatch.setattr(e, "_call_llm", _answer({
        "entity": "1051", "entity_type": "task", "category": "state",
        "facts": [_fact("a fact with no subject of its own")]}))

    out = e.extract_from_document(Path("knowledge/software/q.md"), "one fact\n")

    assert out["entity"] == ""
    assert [c["name"] for c in _candidates(sidecar)] == ["1051"]


def test_a_refused_primary_writes_no_fact_file_under_general(tmp_path, monkeypatch, sidecar):
    """End to end through the nightly fan-out: the extraction above, handed to
    `_process_single_file`, writes nothing under `facts/general/` and nothing
    else either, and says how many facts it held back."""
    ne = _load("nightly_extraction", "scripts/memory/next-gen-memory/nightly_extraction.py")
    kg_store.configure(tmp_path / "kg.sqlite")
    try:
        x = ne.NightlyExtraction()
        x.extractor.facts_dir = tmp_path / "facts"
        x.extractor.facts_dir.mkdir()
        monkeypatch.setattr(x.extractor, "_call_llm", _refused_primary_answer())
        monkeypatch.setattr(ne, "VAULT", tmp_path)
        doc = tmp_path / "doc.md"
        doc.write_text("two facts\n")

        processed, facts, ok, *_ = x._process_single_file(doc, True, 1, 1)

        assert (processed, facts, ok) == (1, 0, True)
        assert not (x.extractor.facts_dir / "general").exists()
        assert list(x.extractor.facts_dir.rglob("*.md")) == []
        assert x.held_back_facts == 2
    finally:
        kg_store.reset()


def test_a_fact_whose_own_entity_is_junk_is_held_back_not_handed_to_the_primary(
        extractor, sidecar, monkeypatch):
    """The second route into the wrong subject: a per-fact `junk` verdict left
    the fact with an empty entity, which the fan-out read as "use the primary"."""
    e = extractor
    monkeypatch.setattr(e, "_call_llm", _answer({
        "entity": "Lloyd", "entity_type": "system", "category": "state",
        "facts": [_fact("refers to the item by number only", entity="1051",
                        entity_type="task"),
                  _fact("runs on the primary slot")]}))

    out = e.extract_from_document(Path("knowledge/software/q.md"), "two facts\n")

    assert out["entity"] == "Lloyd"
    assert [f["fact"] for f in out["facts"]] == ["runs on the primary slot"]
    assert out["held_back"] == 1


# ── #4361: a clipped table cell is not an entity name ────────────────────────
# The extractor promoted a table cell that had been cut short to an entity. The
# row at `projects/lloyd/channel-eval/ai-engineer.md:780` reads
# `…Architecting Intent-Driven UX — Gus Iwanaga, comm…` — the speaker's own
# affiliation is clipped at the cell boundary, the source ellipsis is U+2026
# (bytes `e2 80 a6`) and the minted directory carries three ASCII dots (bytes
# `2e 2e 2e`), so something between the cell and the mkdir rewrites one into the
# other. What that left on the live tree is `facts/comm.../comm...-overview.md`
# (`source_fact_count: 1`, no relationships file) defining "comm... is a synthetic
# query-to-target evaluation set designed for skill and tool routing", with
# `comm...-state.md` stat-001 "comm... manufactures a synthetic query-to-target
# eval set…" — the truncated attribution promoted to the subject of its own facts.
# It is a class and not one row: 24 of the 17,624 entity dirs on the facts root
# end in three ASCII dots (`Dan ...`, `Ne...`, `Cloudfl...`, `Safia Abda...` …),
# and two of the 24 (`Kathryn Grayson Na...` and `Kathryn Grayson N...`) are one
# person minted twice, because the cell was cut in two places.

#: Truncated names in both spellings. Every three-dots name here is a real dir on
#: the live facts root; the U+2026 name is the spelling the source notes write and
#: the one 0 live dirs carry, because the mint rewrites it — an arm that matched
#: only U+2026 would pass all 24 rows, which is why the clause demands both.
ELLIPSIS_SPELLINGS = (
    "comm...",                # the dir the knowledge health report asks about
    "Dan ...",                # a space before the dots
    "Greg Pstru...",          # a clipped speaker attribution
    "Greg Pstru…",            # the same truncation in the source's own character
    "Cloudfl...",
    "Kathryn Grayson Na...",  # one of the two dirs minted for one person
)

#: The note the 24 dirs were minted from, verbatim as `source_doc` reaches the gate.
CHANNEL_EVAL_NOTE = "projects/lloyd/channel-eval/ai-engineer.md"


# ── clause 1: the predicate refuses an ellipsis-terminated name, both spellings ──

def test_a_name_ending_in_an_ellipsis_is_junk_in_either_spelling():
    for name in ELLIPSIS_SPELLINGS:
        assert en.looks_like_junk_entity(name) is True, name
        assert en.is_ellipsis_truncated_name(name) is True, name
    assert en.is_valid_entity_name("comm...") is False
    # The acceptance check's own call, carrying the `source_doc` of the row that
    # minted it: triage measured `False` here on 2026-11-19, and the 24 dirs are
    # what that `False` produced.
    assert en.looks_like_junk_entity("comm...", source_doc=CHANNEL_EVAL_NOTE) is True


def test_the_ellipsis_rule_is_not_exempted_by_a_project_note():
    """All 24 dirs came out of a `projects/lloyd/channel-eval/` note, so a rule
    that consulted `source_doc` would exempt the entire population it exists to
    refuse — the reason #743 gives for a citation, and the same here. The last two
    lines are the positive control that `source_doc` is not simply ignored by this
    module: the pipeline-exhaust rule still bends for a project note."""
    for source_doc in (None, "", CHANNEL_EVAL_NOTE, PROJECT_NOTE):
        for name in ELLIPSIS_SPELLINGS:
            assert en.looks_like_junk_entity(name, source_doc) is True, (name, source_doc)
    assert en.looks_like_junk_entity("Sweep Run 313") is True
    assert en.looks_like_junk_entity("Sweep Run 313", PROJECT_NOTE) is False


# ── clause 2: precision — a full stop is not an ellipsis ─────────────────────

def test_a_single_trailing_dot_or_dots_held_mid_string_stay_writable():
    """240 of the 17,624 live entity dirs end in exactly one full stop —
    `Tobin et al.`, `Kim, H.-B.`, `Insight.PA.` are bibliography names, and a rule
    that refused "ends in a dot" would take that class with it. Dots inside a name
    belong to the sentence rather than to the name, so `Node.js`, `U.S. Robots`
    and `J. et al. (2026)` stay writable, and so does a name that QUOTES a clipped
    cell without being one: the arm is end-anchored, three ASCII dots or U+2026."""
    for name in ("Insight.PA.", "J. et al. (2026)", "Node.js", "U.S. Robots",
                 "jail.nix", "Tobin et al.", "Kim, H.-B.", "PyTorch 2.7",
                 "Gus Iwanaga, comm… on stage", "comm... is a synthetic eval set"):
        assert en.is_ellipsis_truncated_name(name) is False, name
        assert en.looks_like_junk_entity(name) is False, name
    # Positive control: the refusals above are this arm firing on the shape and
    # not the module refusing every name that carries a dot.
    assert en.looks_like_junk_entity("comm...") is True


# ── #5101: the same clip with its extension left behind the ellipsis ──────────

#: Names whose ellipsis sits MID-name, because the clip happened inside the stem and
#: whatever wrote them re-joined the extension behind the ellipsis. The first is the
#: live dir #5101 names, verbatim: its last three codepoints are `0x2026 0x6d 0x64`
#: — U+2026 then a bare `md`, the extension's dot taken by the clip along with the
#: stem — so no dotted arm anywhere in the module can see it. The third proves the
#: arm is placed ahead of `looks_like_junk_entity`'s `.md` keep (it is a single token
#: ending in a literal `.md`) and the fourth that the arm is not `.md`-specific.
CLIPPED_EXTENSION_NAMES = (
    "5098-vault-commit-sh-prints-no-pre-command-head-so-the-loa…md",
    "foo...md",
    "nightly-extraction….md",
    "entity-naming…py",
)


# ── #5101 clause 1: an ellipsis followed only by an extension is a truncation ──

def test_an_ellipsis_followed_only_by_an_extension_is_a_truncation_too():
    """#5101 clause 1. The #4361 arm is anchored at `$`, so a name clipped in the
    MIDDLE walked past both of its alternatives: `…loa…md` ends in `md`, not in a
    dot. Measured over the live facts root on 2026-12-11, this arm newly refuses
    exactly 1 of its 19,412 entity dirs — that one dir — while the 7 dirs ending in
    a bare ellipsis stay with the arm that already existed.

    The five controls are the node above's, re-asserted here because a widening of
    this arm is precisely a loosening of THAT boundary: an ellipsis mid-string
    followed by words, a single trailing dot and a dotted tech name must stay
    writable, and a clean single-token `.md` note slug — the class #879 rules stays
    mintable — must survive an arm that reads an extension."""
    for name in CLIPPED_EXTENSION_NAMES:
        assert en.is_ellipsis_truncated_name(name) is True, name
    for name in ("Gus Iwanaga, comm… on stage", "comm... is a synthetic eval set",
                 "Node.js", "PyTorch 2.7", "Insight.PA."):
        assert en.is_ellipsis_truncated_name(name) is False, name
    assert en.is_valid_entity_name(
        "20261023-the-boring-version-of-continual-learning.md") is True


# ── #5101 clause 2: the mint gate refuses it, whatever `source_doc` says ──────

def test_a_clipped_extension_name_is_refused_by_the_whole_mint_gate():
    """#5101 clause 2. Triage measured the shipped gate answering
    `looks_like_junk_entity(...) is False` and `is_valid_entity_name(...) is True`
    for the live name with `source_doc` either `None` or the `projects/` note, so
    deleting the directory would not have stopped the next run minting it again.
    Both placements inside `looks_like_junk_entity` are load-bearing here: the
    ellipsis arm sits ABOVE the `.md` short-circuit, which is the only reason
    `nightly-extraction….md` is refused rather than kept as a note slug, and ABOVE
    the `projects/` exemption, which is the only reason a name minted from a
    `projects/` note is refused at all."""
    for source_doc in (None, CHANNEL_EVAL_NOTE):
        for name in CLIPPED_EXTENSION_NAMES:
            assert en.looks_like_junk_entity(name, source_doc) is True, (
                name, source_doc)
            assert en.is_valid_entity_name(name, source_doc) is False, (
                name, source_doc)


# ── clause 3: the mint drops the candidate, so no directory is created ────────

def test_extraction_mints_no_directory_for_an_ellipsis_suffixed_name(extractor,
                                                                     sidecar,
                                                                     monkeypatch):
    """The mint boundary and not the predicate. The walk that put
    `facts/comm.../comm...-overview.md` on disk runs `extract_from_document` →
    `_gate_entity` → `_is_junk_entity`, and a clipped cell now leaves the way a
    filename candidate does: the fact is dropped, no entity dir appears, and the
    name is never registered. A declared `entity_type` buys the name no way in —
    `concept` is a legal schema type and was what these rows carried."""
    e = extractor
    truncated = "comm..."
    monkeypatch.setattr(e, "_call_llm", _answer({
        "entity": "Lloyd", "entity_type": "system", "category": "state",
        "facts": [_fact("comm... manufactures a synthetic query-to-target eval set",
                        entity=truncated, entity_type="concept")]}))

    out = e.extract_from_document(Path(CHANNEL_EVAL_NOTE), "one clipped table row\n")

    assert out["facts"] == [], "the truncated-entity fact was filed anyway"
    assert out["held_back"] == 1
    assert kg_store.store().entities.lookup(truncated) is None

    # Positive control, load-bearing: a real name through the same extractor does
    # get a directory, so the `not exists()` below is evidence and not a tree that
    # writes nothing at all.
    control = "Zephyr Intent Evals"
    assert e.write_fact_file(control, "state", {"facts": [_fact("x")]},
                             source_doc=CHANNEL_EVAL_NOTE) is not None
    assert (e.facts_dir / control).is_dir(), (
        "the control wrote no directory, so the assertions below prove nothing")

    # The gate route, which is how a filename candidate is refused today by
    # `test_junk_entity_is_rejected_before_registration`: a caller that skips
    # extraction gets the same verdict, under the U+2026 spelling as well.
    assert e.write_fact_file(truncated, "state", {"facts": [_fact("x")]},
                             source_doc=CHANNEL_EVAL_NOTE) is None
    assert not (e.facts_dir / truncated).exists(), (
        "the mint still created facts/comm.../ — the dir on the live tree")
    assert e.write_fact_file("Greg Pstru…", "state", {"facts": [_fact("x")]},
                             source_doc=CHANNEL_EVAL_NOTE) is None
    assert not (e.facts_dir / "Greg Pstru…").exists()
    assert kg_store.store().entities.lookup("Greg Pstru…") is None


def test_the_mcp_fact_add_route_refuses_an_ellipsis_suffixed_name(tmp_path, monkeypatch):
    """One process further out than clause 3's mint: `fact_add` runs in the MCP
    server and applies this same predicate at `agent_mcp/facts.py:601`, so a turn
    filing interactively under a clipped cell is now refused `INVALID_PARAM` and
    leaves nothing behind. Driven through the real handler because the facts tree
    and the entity store are on the far side of that boundary — a call to the
    predicate is not a call across it — and both copies of `FACTS_ROOT` are
    redirected, since the handler resolves every path from its own module global
    (`agent_mcp._shared`, which `app.paths` anchors at the REAL vault tree). The
    accepted control name is what makes the two refusals below evidence."""
    from agent_mcp import _shared, facts as mcp_facts

    root = tmp_path / "mcp-facts"
    root.mkdir()
    kg_store.configure(tmp_path / "kg.sqlite")
    monkeypatch.setattr(_shared, "FACTS_ROOT", root)
    monkeypatch.setattr(mcp_facts, "FACTS_ROOT", root)
    _shared._invalidate_entity_dirs_cache()

    control = "Zephyr Attribution Rules"
    ok = mcp_facts._fact_add({"entity": control, "category": "state",
                              "fact": "the control entity got its fact"})
    assert ok.get("success") and "error" not in ok, ok
    assert (root / control).is_dir(), (
        "the control wrote no directory, so the assertions below would pass on an "
        "unwritable tree and prove nothing")

    result = mcp_facts._fact_add({"entity": "comm...", "category": "state",
                                  "fact": "comm... manufactures a synthetic eval set",
                                  "source_doc": CHANNEL_EVAL_NOTE})
    assert result.get("code") == "INVALID_PARAM", result
    assert "comm..." in result["error"]
    assert not (root / "comm...").exists()
    assert kg_store.store().entities.lookup("comm...") is None
    monkeypatch.undo()
    kg_store.reset()
    _shared._invalidate_entity_dirs_cache()

# ========== #4680: what the nightly extractor's batch is judged against =======
# `test_case_and_padding_variants_refuse_on_the_stores_own_key` above is the
# VERBATIM half of the story: the writer refuses what `text_hash` says is one claim,
# which is #499's guard and #1144's hold. These cover the semantic half — the two copies are
# NOT byte-identical, so only the #1487 gate can catch them, and until #4680 both
# pools that gate reads were one category wide. The live shape: 21 active rows in
# `Recorded LLM step`, all from `projects/lloyd/channel-eval/ai-engineer.md`, spread
# over `state`, `goal`, `general`, `skill` and `preference` — one claim restated 21
# ways, none of them ever compared with the others.

#: One claim and a re-spelling of it. Not a hash twin: `kg_store.text_hash` is strip +
#: casefold + sha256, so `nightly` against `every night` is a different key — #499's
#: verbatim guard cannot be what catches this pair. `gate._overlap` keeps 6 of the 9
#: tokens it counts across the two, 0.67, clearing `SHORTLIST_FLOOR` (0.30).
CLAIM = "the vault is re-indexed nightly at 03:17"
CLAIM_RESTATED = "the vault is re-indexed every night at 03:17"
#: A second claim from the same document that shares no token with the first, so
#: `_overlap` is 0.0 and the shortlist is empty: the gate must not be consulted at all.
OTHER_CLAIM = ("the worker's retry policy caps attempts at three with exponential "
               "backoff on a 5xx response")


def _arm_gate(monkeypatch, probs):
    """Arm the shipped gate and stub djev at its one seam, counting the asks.

    Armed through the module attribute rather than the environment, because `mode()`
    is called inside `gate_write` and `agent_mcp.facts` holds its own reference to the
    same module object: patching `fact_write_gate.mode` reaches every caller. The
    shipped mode is `noop` and this arms `noop`, so no test here needs
    `config.yaml` — a value a round may not move anyway.

    Only `app.djev.ask_sync` is replaced, so the extractor's real
    `_gate_paraphrases` and the real `gate_write`/`decide`/`shortlist` chain run.
    """
    import agent_mcp.fact_write_gate as gate
    from app import djev

    calls = []

    def fake(state, questions, **kw):   # `ask()` passes both POSITIONALLY
        calls.append({"state": state, "questions": list(questions or {})})
        # Built through `djev._build`, the client's own parse: `ask()` reads the
        # resulting object's fields, so returning the wire dict here would be caught
        # as an exception and fail open to ADD — the test would then measure nothing.
        return djev._build(
            {"answers": {q: {"type": "choice",
                             "choice": max(probs, key=probs.get),
                             "confidence": max(probs.values()),
                             "probabilities": dict(probs)}
                         for q in (questions or {})},
             "diagnostics": {"questions": {
                 q: {"label_mass": 0.97, "argmax_is_label": True}
                 for q in (questions or {})}}},
            12.0, None, kw.get("seam", ""))

    monkeypatch.setattr(gate, "mode", lambda: "noop")
    monkeypatch.setattr(djev, "ask_sync", fake)
    return calls


def _fact_texts(e, category):
    """The FACT texts in `Alan-<category>.md`, or [] when the file was never written.

    Written as [] for a missing file because the interesting assertion is "this write
    deposited no fact", which is true both when the file is absent and when the batch
    came back empty and `write_fact_file` still laid down a front-matter-only file —
    the latter is the pre-existing behaviour of an all-held-back batch (`_refuse_held_
    facts` reaches the same path) and is not what these tests are about.
    """
    p = e.facts_dir / "Alan" / f"Alan-{category}.md"
    if not p.exists():
        return []
    return [r["fact"] for r in _facts_in_file(p)]


def _seed_other_category(e, category, *facts):
    """Put one of the entity's OTHER category files on disk and in `facts_idx`.

    The pool the gate reads is the store's, not the tree's (`entity_fact_pool` goes
    through `app.kg_store`), so a pool test has to index the file it seeds — writing
    it alone would leave the pool empty and the test would pass for the wrong reason.
    """
    from app import fact_ids
    st = kg_store.store()   # the fixture's `configure()` provisioned the schema
    st.entities.register("Alan")
    d = e.facts_dir / "Alan"
    d.mkdir(exist_ok=True)
    rows = [{"id": fact_ids.category_prefix(category) + f"{i:03d}",
             "category": category, "fact": t, "confidence": 0.9,
             "created_at": "2026-11-01T00:00:00"}
            for i, t in enumerate(facts, 1)]
    path = d / f"Alan-{category}.md"
    path.write_text("---\n" + yaml.safe_dump({"entity": "Alan",
                                             "category": category, "facts": rows},
                                            sort_keys=False) + "---\n",
                    encoding="utf-8")
    st.facts_idx.update_file(path, root=e.facts_dir)
    return path


def test_one_claim_restated_into_a_second_category_writes_one_file(extractor,
                                                                   monkeypatch):
    """Clause 2, the batch half: the keeps pool crosses categories as well.

    `write_fact_file` is called once per (entity, category) group, and until #4680
    each group's pool was that group's own file plus its own keeps. So one document
    filing the same claim under `general` and again under `state` produced two writes:
    the second group found an empty `state` file, the shortlist came back empty, djev
    was never asked, and the store gained a second active statement of one claim. The
    store cannot carry the missing knowledge either — a file is indexed only after it
    is written (`_index_and_link`), so a pool read inside the same run cannot see what
    an earlier group kept. Hence `_run_kept`: this run's keeps for the entity, in the
    categories OTHER than the group's, join the pool the gate is shown.

    One fact on disk, one file, and djev asked exactly once — on the second write,
    with the first one's claim and its category named on the canvas.
    """
    e = extractor
    calls = _arm_gate(monkeypatch, {"different": 0.02, "restated": 0.97,
                                    "superseded": 0.01})
    first = {"fact": CLAIM, "category": "general", "confidence": 0.9}
    second = {"fact": CLAIM_RESTATED, "category": "state", "confidence": 0.9}
    assign_ids([first], "general")
    assign_ids([second], "state")
    e.write_fact_file("Alan", "general", {"facts": [first]}, source_doc="t.md")
    e.write_fact_file("Alan", "state", {"facts": [second]}, source_doc="t.md")
    assert _fact_texts(e, "general") == [CLAIM]
    assert _fact_texts(e, "state") == [], (
        "the restatement was held back: the entity holds the claim once")
    assert [r["fact"] for r in
            kg_store.store().facts_idx.for_entity("Alan", include_expired=True)] == \
        [CLAIM], "one active row for one claim"
    assert len(calls) == 1, calls
    # The canvas names the category being WRITTEN (`state`) and carries the earlier
    # group's claim: the pool widened, the target did not.
    assert CLAIM in calls[0]["state"], calls[0]["state"][:400]
    assert "Category: state" in calls[0]["state"], calls[0]["state"][:200]


def test_a_different_claim_in_a_second_category_still_writes(extractor, monkeypatch):
    """Clause 3's other side, on the path that writes: widening is not a cap.

    Same two groups, same armed gate, one fact swapped for a claim that shares no
    token with the first. `_overlap` scores it 0.0, the shortlist is empty, djev is
    never consulted, and both files are written — the behaviour
    `test_a_different_category_still_gets_a_genuinely_new_fact` and
    `test_case_and_padding_variants_refuse_on_the_stores_own_key` have always required
    of a text-keyed guard, now required of a SEMANTIC one. A widening that collapsed
    different claims into one row would be a data-loss bug wearing a dedupe's clothes,
    and the answer to "did the wider pool start eating real facts?" is the night's
    `noop` rows in `fact-write-gate.jsonl`, never a lowered threshold.
    """
    e = extractor
    calls = _arm_gate(monkeypatch, {"different": 0.02, "restated": 0.97,
                                    "superseded": 0.01})
    first = {"fact": CLAIM, "category": "general", "confidence": 0.9}
    second = {"fact": OTHER_CLAIM, "category": "state", "confidence": 0.9}
    assign_ids([first], "general")
    assign_ids([second], "state")
    e.write_fact_file("Alan", "general", {"facts": [first]}, source_doc="t.md")
    e.write_fact_file("Alan", "state", {"facts": [second]}, source_doc="t.md")
    assert _fact_texts(e, "general") == [CLAIM]
    assert _fact_texts(e, "state") == [OTHER_CLAIM]
    assert calls == [], "nothing overlapped, so the gate never consulted djev"


def test_a_store_row_in_another_category_suppresses_the_write_without_retiring_it(
        extractor, monkeypatch):
    """Clause 2's store half and clause 5 on the writing path, in one test.

    The entity's `goal` file already states the claim and is already indexed; the
    extractor is handed a re-spelling of it for `state`. Pre-#4680 the pool was the
    `state` file, which did not exist yet, so the write went in and the entity held one
    claim twice — the shape the nightly record has been counting as ~1,160
    `lineage_pairs` of 1,188 pairs. Now `entity_fact_pool` supplies the goal row, djev
    is asked once, and the write is held back.

    And the goal row is untouched afterwards, `expired_at` and `invalid_at` both null:
    suppressing a write is not retiring a row, and under the shipped `noop` mode the
    pool never gets to do the second thing. The two texts are not byte-identical —
    asserted from the store's own key — so this is the gate's semantics doing the work,
    not #499's hash.
    """
    import agent_mcp.fact_write_gate as gate
    e = extractor
    _seed_other_category(e, "goal", CLAIM)
    assert kg_store.text_hash(CLAIM) != kg_store.text_hash(CLAIM_RESTATED), (
        "a hash twin would be #499's answer, not the gate's")
    assert [r["fact"] for r in gate.entity_fact_pool("Alan",
                                                     exclude_category="state")] == \
        [CLAIM], "the pool is what makes the prior copy visible to this write"
    calls = _arm_gate(monkeypatch, {"different": 0.02, "restated": 0.97,
                                    "superseded": 0.01})
    fact = {"fact": CLAIM_RESTATED, "category": "state", "confidence": 0.9}
    assign_ids([fact], "state")
    e.write_fact_file("Alan", "state", {"facts": [fact]}, source_doc="t.md")
    assert _fact_texts(e, "state") == [], (
        "the restatement reached the store pool and was held back")
    assert len(calls) == 1, calls
    assert CLAIM in calls[0]["state"], calls[0]["state"][:400]
    assert "Category: state" in calls[0]["state"], calls[0]["state"][:200]
    after = kg_store.store().facts_idx.for_entity("Alan", include_expired=True)
    assert [r["fact"] for r in after] == [CLAIM], after
    assert after[0]["expired_at"] is None and after[0]["invalid_at"] is None, after[0]


def test_a_batch_keep_is_visible_to_the_next_category_with_no_store_to_read(
        extractor, monkeypatch):
    """Clause 2's `*and*`: the same-batch keeps are a second pool, not the store's.

    With `fx._kg_store` raising, this run cannot reach `facts_idx` at all — which is
    also the case any time the store is unavailable, and `entity_fact_pool`'s own
    fail-open answers an empty pool rather than raising. If the cross-category set were
    only ever the store's, one document restating one claim into two categories would
    deposit two facts the moment the store was unreadable, and the fix would be as
    fragile as the store is available. It is not: `_run_kept` carries the first
    group's kept fact inside the process, the second group is judged against it, and
    the restatement is held back.

    Same armed gate and same two writes as
    `test_one_claim_restated_into_a_second_category_writes_one_file`; the only
    difference is that the store cannot be read.
    """
    from app import kg_store as ks
    e = extractor

    def no_store():
        raise ks.StoreUnavailable("kg.sqlite is not there")

    monkeypatch.setattr(fx, "_kg_store", no_store)
    calls = _arm_gate(monkeypatch, {"different": 0.02, "restated": 0.97,
                                    "superseded": 0.01})
    first = {"fact": CLAIM, "category": "general", "confidence": 0.9}
    second = {"fact": CLAIM_RESTATED, "category": "state", "confidence": 0.9}
    assign_ids([first], "general")
    assign_ids([second], "state")
    e.write_fact_file("Alan", "general", {"facts": [first]}, source_doc="t.md")
    e.write_fact_file("Alan", "state", {"facts": [second]}, source_doc="t.md")
    assert _fact_texts(e, "general") == [CLAIM]
    assert _fact_texts(e, "state") == [], (
        "the batch keep is the pool when the store cannot be the one")
    assert len(calls) == 1, calls


# ── non-ASCII entity names in the written front matter ───────────────────────
#
# `write_fact_file` dumps its front matter with `yaml.dump`. Without
# `allow_unicode=True` PyYAML emits an ASCII-only document, so a non-ASCII name
# comes out double-quoted with its code points escaped — `entity: "Martin
# B\xFCchner"` for a name inside Latin-1, `entity: "\u0126al Far"` for one
# outside it (both shapes measured on the shipped dump call). `yaml.safe_load`
# decodes either back to the right string, so the store and `facts_idx` are
# unaffected; what the escape breaks is any reader that compares the front
# matter to the plain directory name as text —
# `scripts/memory/retag_untagged_facts.py` locates the `entity:` key by
# `candidate.startswith("entity:")` on raw lines.

LATIN1_NAME = "Martin Büchner"   # ü, dumped as \xFC without the flag
OUTSIDE_LATIN1_NAME = "Ħal Far"  # Ħ, dumped as \u0126 without the flag


def _front_matter_lines(path):
    """The front-matter lines of a written fact file, delimiters excluded.

    `write_fact_file` writes `---`, the yaml, `---`, then a markdown body, so
    the block this dump call owns is everything between the first `---` and the
    next one. The body is generated by `_generate_markdown_body`, not dumped.
    """
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "---", f"fact files open with a delimiter: {lines[:2]}"
    return lines[1:lines.index("---", 1)]


def test_a_non_ascii_entity_name_is_written_as_raw_utf8(extractor):
    r"""The `entity:` line holds the name's own bytes and round-trips.

    Two names, one inside Latin-1 (ü) and one outside it (Ħ), because the two
    ranges escape differently — `\xFC` against `\u0126` — so an assertion
    written against only the `\uNNNN` form still passes while the Latin-1 name
    is sitting there escaped. The directory the file landed in is the equality
    target: that name is what every later raw-text reader compares against.
    """
    e = extractor
    for name in (LATIN1_NAME, OUTSIDE_LATIN1_NAME):
        path = e.write_fact_file(
            name, "state", {"facts": [_fact(f"Filed under {name}")]},
            source_doc="knowledge/non-ascii.md")
        assert path is not None, f"{name} was refused as an entity name"
        fm_lines = _front_matter_lines(path)
        entity_lines = [ln for ln in fm_lines if ln.startswith("entity:")]
        assert len(entity_lines) == 1, fm_lines[:6]
        assert entity_lines[0] == f"entity: {name}", (
            f"the dump escaped the name instead of writing it: {entity_lines[0]!r}")
        assert "\\" not in entity_lines[0], entity_lines[0]
        assert name.encode("utf-8") in path.read_bytes(), (
            "the name reaches the file only in escaped form")
        fm = yaml.safe_load("\n".join(fm_lines))
        assert fm["entity"] == path.parent.name == name, (
            "safe_load must give back the entity the file is filed under")


def test_no_front_matter_line_carries_a_backslash_escape(extractor):
    """Every dumped line is plain, not just the `entity:` key.

    Fact texts arrive from the model and are as likely to be non-ASCII as a
    name is, and the same `yaml.dump` call writes all of them into the one
    block, so the assertion is per line and covers the `facts:` list too. It is
    made against the raw lines rather than the parsed document on purpose:
    parsing is the step that hides an escape from a reader, since `safe_load`
    returns the correct string either way.
    """
    e = extractor
    for name in (LATIN1_NAME, OUTSIDE_LATIN1_NAME):
        facts = [f"Named {name} in a fact", "Second fact, same file — äö Ħ"]
        path = e.write_fact_file(
            name, "state", {"facts": [_fact(t) for t in facts]},
            source_doc="knowledge/non-ascii.md")
        assert path is not None, f"{name} was refused as an entity name"
        fm_lines = _front_matter_lines(path)
        offenders = [ln for ln in fm_lines if "\\" in ln]
        assert offenders == [], f"escaped front-matter lines: {offenders}"
        fm = yaml.safe_load("\n".join(fm_lines))
        assert [f["fact"] for f in fm["facts"]] == facts, fm["facts"]


# ═════════════════════════════════════════════════════════════════════════════
# #5127 — a clip-gate refusal on the per-fact path leaves a sidecar row
# ═════════════════════════════════════════════════════════════════════════════
#
# `_gate_entity` answered `('', 'junk')` for a clipped per-fact subject and wrote
# the name down nowhere. The sidecar is the only surface such a name can reach: a
# refused name never becomes an entity directory, and the knowledge-health report
# builds its Thin Entities table over directories that exist, so it cannot list a
# name the mint refused. The live sidecar at triage held 614 rows carrying exactly
# three reasons — `no declared type` 318, `backlog/board-item citation` 285,
# `document primary refused (junk)` 11 — and zero clip-shaped names among them.

#: The note the clipped names are refused FROM, as `doc_path` reaches the gate.
#: #5101 measured all 24 clipped dirs out of this one.
CLIPPED_SOURCE_NOTE = CHANNEL_EVAL_NOTE

#: The only reason this section admits, verbatim as the row carries it.
CLIP_REFUSAL_REASON = "clipped name refused (junk)"


def _clip_answer(entity, fact_text="the note's own cell is cut off at an ellipsis"):
    """One fact whose subject is `entity`, under a valid typed document primary.

    The primary must be a name the gate accepts. A clipped name that is the
    DOCUMENT primary is already recorded by `extract_from_document` as
    `document primary refused (junk)`, and `record_entity_candidate` dedupes by
    name for the process lifetime — so a primary that left a row of its own would
    confound the count every test here is about.
    """
    return _answer({"entity": "Lloyd", "entity_type": "system", "category": "state",
                    "facts": [_fact(fact_text, entity=entity, entity_type="concept")]})


def _rows_for(path, name):
    return [r for r in _candidates(path) if r["name"] == name]


# ── clause 1 + clause 4: one row, its own reason, its own source document ──────

def test_a_clipped_filename_refused_as_a_subject_is_recorded_once(extractor, sidecar,
                                                                  monkeypatch):
    """Clause 1 (filename shape) and clause 4. The live mint source: a backlog
    path printed with its middle elided, arriving as the subject of one fact
    inside a note whose own subject is fine. Before #5127 the gate returned
    `('', 'junk')` and the sidecar stayed silent about it."""
    e = extractor
    clipped = "5098-vault-commit-sh-prints-no-pre-command-head-so-the-loa…md"
    assert en.is_ellipsis_truncated_name(clipped) is True
    monkeypatch.setattr(e, "_call_llm", _clip_answer(clipped))

    out = e.extract_from_document(Path(CLIPPED_SOURCE_NOTE), "one clipped row\n")

    rows = _rows_for(sidecar, clipped)
    assert len(rows) == 1, rows
    assert rows[0]["reason"] == CLIP_REFUSAL_REASON, rows
    assert rows[0]["source_doc"] == CLIPPED_SOURCE_NOTE, rows
    # The refusing name is the only thing this run had to say: a valid primary
    # and a dropped fact write no row, so the sidecar is a census of clipped
    # names and not a copy of the junk volume.
    assert len(_candidates(sidecar)) == 1, _candidates(sidecar)
    assert out["entity"] == "Lloyd", out["entity"]


def test_a_clipped_table_cell_refused_as_a_subject_is_recorded_once(extractor, sidecar,
                                                                    monkeypatch):
    """Clause 1 (cell shape), the arm #4361 opened and #5101 widened: a truncated
    attribution. `comm...` is the spelling the knowledge-health report asks
    about, and it reaches the same one line."""
    e = extractor
    clipped = "comm..."
    assert en.is_ellipsis_truncated_name(clipped) is True
    monkeypatch.setattr(e, "_call_llm", _clip_answer(clipped))

    e.extract_from_document(Path(CLIPPED_SOURCE_NOTE), "one clipped row\n")

    rows = _rows_for(sidecar, clipped)
    assert len(rows) == 1, rows
    assert rows[0]["reason"] == CLIP_REFUSAL_REASON, rows
    assert rows[0]["source_doc"] == CLIPPED_SOURCE_NOTE, rows


# ── clause 2: the verdict, the dropped fact and the unbuilt directory ──────────

def test_recording_a_clip_leaves_the_verdict_and_the_mint_untouched(extractor,
                                                                    sidecar,
                                                                    monkeypatch):
    """Clause 2. The row is a witness, not a pardon: the gate still answers
    `('', 'junk')`, the fact is still held back, and no `facts/comm.../` appears
    — the directory shape #5101's sweep went round expiring."""
    e = extractor
    clipped = "comm..."
    monkeypatch.setattr(e, "_call_llm", _clip_answer(clipped))

    out = e.extract_from_document(Path(CLIPPED_SOURCE_NOTE), "one clipped row\n")

    assert e._gate_entity(clipped, CLIPPED_SOURCE_NOTE, declared_type="concept",
                          record_clip=True) == ("", "junk")
    assert out["facts"] == [], out["facts"]
    assert out["held_back"] == 1, out
    assert kg_store.store().entities.lookup(clipped) is None
    assert not (e.facts_dir / clipped).exists()
    # Positive control, load-bearing: a writable name through this same extractor
    # does build a directory, so the `not exists()` above is a refusal that
    # happened and not a tree that writes nothing at all.
    control = "Zephyr Intent Evals"
    assert e.write_fact_file(control, "state", {"facts": [_fact("x")]},
                             source_doc=CLIPPED_SOURCE_NOTE) is not None
    assert (e.facts_dir / control).is_dir(), (
        "the control wrote no directory, so the assertion above proves nothing")


# ── clause 3: the arms that are not the clip arms still say nothing ────────────

def test_a_junk_refusal_from_a_non_clip_arm_writes_no_clip_row(extractor, sidecar,
                                                               monkeypatch):
    """Clause 3. These three are refused — `looks_like_junk_entity` is True for
    each — but by the bare-number, code-call and identifier arms, so the sidecar
    gains no clip row: `1051` still lands under its own #743 citation reason and
    the other two stay silent, exactly as before. Recording every junk arm would
    make the file a copy of the junk volume, which is why the bound here is the
    reason and not the count."""
    e = extractor
    for name in ("1051", "query()", "backlog_amend_clause"):
        assert en.looks_like_junk_entity(name) is True, name
        assert en.is_ellipsis_truncated_name(name) is False, name
        monkeypatch.setattr(e, "_call_llm",
                            _clip_answer(name, f"the subject {name} is refused"))
        out = e.extract_from_document(Path(CLIPPED_SOURCE_NOTE),
                                      f"a fact about {name}\n")
        assert out["facts"] == [], (name, out["facts"])

    rows = _candidates(sidecar)
    assert [r for r in rows if r["reason"] == CLIP_REFUSAL_REASON] == [], rows
    assert [r["reason"] for r in rows] == ["backlog/board-item citation"], rows


def test_prose_quoting_a_clipped_cell_is_not_a_refusal_and_records_nothing(extractor,
                                                                           sidecar):
    """Clause 3's other half. The end-anchored arm refuses `comm...` and not a
    sentence that QUOTES one: dots mid-string belong to the prose. That name is
    not refused at all, so nothing is recorded about it — the row count stays at
    zero whether or not the gate accepts it."""
    e = extractor
    prose = "Gus Iwanaga, comm… on stage"
    assert en.looks_like_junk_entity(prose) is False
    assert en.is_ellipsis_truncated_name(prose) is False

    assert e._gate_entity(prose, CLIPPED_SOURCE_NOTE, declared_type="concept",
                          record_clip=True)[1] != "candidate"

    assert _candidates(sidecar) == [], _candidates(sidecar)


# ── clause 5: two refusals of one name in one document, one row ────────────────

def test_a_clipped_name_refused_twice_in_one_document_records_one_row(extractor,
                                                                       sidecar,
                                                                       monkeypatch):
    """Clause 5. Two facts of one note name the same clipped cell, and the
    recorder dedupes by name for the process lifetime, so the document yields one
    line — the volume this route adds is distinct clipped names, not refusals."""
    e = extractor
    clipped = "Kathryn Grayson Na..."
    assert en.is_ellipsis_truncated_name(clipped) is True
    monkeypatch.setattr(e, "_call_llm", _answer({
        "entity": "Lloyd", "entity_type": "system", "category": "state",
        "facts": [_fact("the first row's attribution is clipped",
                        entity=clipped, entity_type="concept"),
                  _fact("the second row's attribution is clipped too",
                        entity=clipped, entity_type="concept")]}))

    out = e.extract_from_document(Path(CLIPPED_SOURCE_NOTE), "two clipped rows\n")

    assert out["facts"] == [], out["facts"]
    assert out["held_back"] == 2, out
    assert len(_rows_for(sidecar, clipped)) == 1, _candidates(sidecar)


def test_the_nightly_route_records_a_clipped_subject_with_the_path_it_was_given(tmp_path,
                                                                               monkeypatch,
                                                                               sidecar):
    """One process boundary out, where this code actually runs: the nightly
    fan-out calls `extract_from_document` with the `md_file` Path itself, not a
    vault-relative string, so this is also where the row's `source_doc` shows up
    as an absolute path — the same shape the 11 `document primary refused (junk)`
    rows already carry in the live sidecar. The name is recorded once, the note
    is named, and no fact file is written."""
    ne = _load("nightly_extraction", "scripts/memory/next-gen-memory/nightly_extraction.py")
    kg_store.configure(tmp_path / "kg.sqlite")
    try:
        x = ne.NightlyExtraction()
        x.extractor.facts_dir = tmp_path / "facts"
        x.extractor.facts_dir.mkdir()
        monkeypatch.setattr(x.extractor, "_call_llm", _clip_answer("comm..."))
        monkeypatch.setattr(ne, "VAULT", tmp_path)
        doc = tmp_path / "ai-engineer.md"
        doc.write_text("one clipped row\n")

        processed, facts, ok, *_ = x._process_single_file(doc, True, 1, 1)

        assert (processed, facts, ok) == (1, 0, True)
        assert x.held_back_facts == 1
        assert list(x.extractor.facts_dir.rglob("*.md")) == []
        rows = _rows_for(sidecar, "comm...")
        assert len(rows) == 1, rows
        assert rows[0]["reason"] == CLIP_REFUSAL_REASON, rows
        assert rows[0]["source_doc"] == str(doc), rows
    finally:
        kg_store.reset()
