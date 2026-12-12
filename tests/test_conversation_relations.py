"""Stage 1/2 extraction and landing of scripts/memory/conversation_relations.py.

Backlog #420: the extractor only recognised tool names that left the pool in
the harness cutover (`vault_read`, `file_grep`, …) and only read the `path`
param key, while live trajectories record `Read`/`Write`/`Edit` with the path
under `file_path`. It extracted 7 pairs across 19 trajectory files, autonomy
task #51 exited 0 on 4 MB of unreadable input, and the watermark advanced past
every day it had been blind to. Each test below names the #420 clause it pins.
"""
import ast
import copy
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent_mcp import retrieval  # noqa: E402
from app import kg_store  # noqa: E402

from tests._live_data import require_live_data, require_live_volume
from app.paths import production_data_root  # noqa: E402

SCRIPT = ROOT / "scripts" / "memory" / "conversation_relations.py"
TRAJECTORY_DIR = production_data_root() / "_pipeline" / "trajectories"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def cr(request):
    """A fresh module instance per test — these tests monkeypatch module
    globals (VAULT, TRAJECTORY_DIR, PROPOSALS_FILE) and must not leak them —
    unloaded again on teardown so sys.modules does not accumulate one copy per
    test."""
    name = f"cr_{request.node.name.replace('[', '_').replace(']', '_')}"
    mod = _load(name)
    yield mod
    sys.modules.pop(name, None)


@pytest.fixture
def vault(cr, tmp_path, monkeypatch):
    """A vault root in tmp_path with three docs and one skill, so
    normalize_vault_path's existence check is hermetic. Fixture params use the
    `~/obsidian/…` spelling the trajectories really carry."""
    root = tmp_path / "vault"
    for rel in ("knowledge/a.md", "knowledge/b.md", "knowledge/c.md",
                "skills/code-review/SKILL.md"):
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# doc\n")
    monkeypatch.setattr(cr, "VAULT", root)
    return root


@pytest.fixture
def store(tmp_path, monkeypatch):
    """Process-default edge store in a temp file (same setup as
    test_edge_readers.py: entity resolution must not reach the real corpus)."""
    facts = tmp_path / "facts"
    facts.mkdir()
    monkeypatch.setattr(retrieval, "FACTS_ROOT", facts)
    import agent_mcp._shared as shared
    monkeypatch.setattr(shared, "FACTS_ROOT", facts)
    shared._invalidate_entity_dirs_cache()
    s = kg_store.configure(tmp_path / "kg.sqlite")
    yield s
    kg_store.reset()
    shared._invalidate_entity_dirs_cache()


def _tool(name, seq, params_summary=None, result_summary=""):
    return {"name": name, "sequence": seq,
            "params_summary": params_summary or {},
            "result_summary": result_summary}


def _entry(tools, session_key="20260912_010101_abc", date="2026-09-12"):
    return {"session_key": session_key, "timestamp": f"{date}T01:01:01Z",
            "tools": tools}


def _write_traj(dir_path: Path, date: str, entries):
    dir_path.mkdir(parents=True, exist_ok=True)
    (dir_path / f"{date}.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")


# ── clause 1: the SDK tool surface is recognised by its file_path param ───────

def test_sdk_read_and_edit_by_file_path_yield_one_pair(cr, vault, tmp_path):
    """Both halves at once: the SDK names *and* the `file_path` key. Fixing the
    name list alone yields 0 pairs, which is why this is one test."""
    entry = _entry([
        _tool("Read", 3, {"file_path": "~/obsidian/knowledge/a.md"}),
        _tool("Edit", 4, {"file_path": "~/obsidian/knowledge/b.md"}),
    ])

    docs = cr.extract_vault_docs_from_trajectory(entry)
    assert [d["path"] for d in docs] == ["knowledge/a.md", "knowledge/b.md"]

    traj = tmp_path / "trajectories"
    _write_traj(traj, "2026-09-12", [entry])
    pairs = cr.extract_co_access_pairs(traj, since_date=None)
    assert len(pairs) == 1
    assert sorted([pairs[0]["doc_a"], pairs[0]["doc_b"]]) == [
        "knowledge/a.md", "knowledge/b.md"]
    assert len(cr.aggregate_pairs(pairs)) == 1


def test_write_tool_path_key_and_no_self_pair(cr, vault, tmp_path):
    """`Write` counts too. Every access is a document entry — two accesses to
    one doc contribute two pair-rows with it (co_access_count then records 2),
    but a doc is never paired with itself."""
    entry = _entry([
        _tool("Write", 1, {"file_path": "~/obsidian/knowledge/a.md"}),
        _tool("Read", 2, {"file_path": "~/obsidian/knowledge/a.md"}),
        _tool("Edit", 3, {"file_path": "~/obsidian/knowledge/c.md"}),
    ])
    assert [d["path"] for d in cr.extract_vault_docs_from_trajectory(entry)] == [
        "knowledge/a.md", "knowledge/a.md", "knowledge/c.md"]

    traj = tmp_path / "trajectories"
    _write_traj(traj, "2026-09-12", [entry])
    pairs = cr.extract_co_access_pairs(traj, since_date=None)
    assert len(pairs) == 2  # a<->c once per a access
    assert all(p["doc_a"] != p["doc_b"] for p in pairs)
    # The count is aggregated, not per-pair: both a<->c rows land in one group.
    groups = list(cr.aggregate_pairs(pairs).values())
    assert len(groups) == 1 and groups[0]["co_access_count"] == 2


# ── clause 2: the legacy vocabulary and the `path` key still work ────────────

def test_legacy_names_and_skill_reads_still_yield_their_docs(cr, vault):
    """Widening the vocabulary must not regress the names that still occur
    (vault_read / vault_write / skills_read)."""
    entry = _entry([
        _tool("vault_read", 1, {"path": "~/obsidian/knowledge/a.md"}),
        _tool("vault_write", 2, {"path": "~/obsidian/knowledge/b.md"}),
        _tool("skills_read", 3, {"name": "code-review"}),
    ])
    docs = cr.extract_vault_docs_from_trajectory(entry)
    assert [d["path"] for d in docs] == [
        "knowledge/a.md", "knowledge/b.md", "skills/code-review/SKILL.md"]


def test_path_key_wins_when_both_keys_are_present(cr, vault):
    """A call carrying both `path` and `file_path` contributes one doc, not two."""
    entry = _entry([
        _tool("Read", 1, {"path": "~/obsidian/knowledge/a.md",
                          "file_path": "~/obsidian/knowledge/a.md"}),
        _tool("Edit", 2, {"file_path": "~/obsidian/knowledge/b.md"}),
    ])
    assert [d["path"] for d in cr.extract_vault_docs_from_trajectory(entry)] == [
        "knowledge/a.md", "knowledge/b.md"]


def test_non_vault_and_missing_paths_are_still_rejected(cr, vault):
    """The widened name set is only safe because normalize_vault_path still
    screens: repo paths, non-markdown, and files that do not exist stay out."""
    entry = _entry([
        _tool("Read", 1, {"file_path": "~/lloyd/app/kg_store.py"}),
        _tool("Edit", 2, {"file_path": "~/obsidian/knowledge/nope.md"}),
        _tool("Write", 3, {"file_path": "~/obsidian/knowledge/notes.txt"}),
        _tool("Read", 4, {"file_path": "[truncated: 2048 chars]"}),
    ])
    assert cr.extract_vault_docs_from_trajectory(entry) == []


def test_search_result_branch_is_inert_and_stays_so(cr, vault):
    """Defect record, not a behaviour to preserve (#420 finding).

    The `vault_search`/`vault_recall`/`file_grep` branch parses bare
    `segment/….md` strings out of result text, and normalize_vault_path only
    accepts a path carrying a vault prefix — so that branch yields nothing
    whatever its membership, and adding `Grep` to it would be a no-op. A future
    round that wants search hits must fix the normalization in the same change;
    this test fails the moment the two halves stop agreeing, which is the point.
    """
    assert cr.normalize_vault_path("~/obsidian/knowledge/a.md") == "knowledge/a.md"
    assert cr.normalize_vault_path("knowledge/a.md") is None
    entry = _entry([
        _tool("file_grep", 1, {"pattern": "watermark"},
              "knowledge/a.md:12:- the watermark advances\n"
              "knowledge/b.md:44:blind extraction\n"),
    ])
    assert cr.extract_vault_docs_from_trajectory(entry) == []


# ── clause 3: the live corpus now yields a material signal ───────────────────

def test_extractor_scales_on_a_synthetic_corpus(cr, vault, tmp_path):
    """The clause-3 floor, pinned hermetically so it always runs.

    6 files x 18 SDK-named accesses: a vocabulary that missed `Read`/`Edit`
    yields 0 pairs here. The assertions stay at the floors #420 was graded on
    (200 / 100) while the corpus yields 918 / 198, so losing one whole day's
    worth of pairs is a red for a reason and not a red because the twin was
    built 8 aggregates above its own bar (round SM_20260912_092119 advisory).
    """
    traj = tmp_path / "trajectories"
    for day in range(1, 7):
        for col in range(18):
            rel = f"knowledge/d{day}_{col}.md"
            doc = vault / rel
            doc.parent.mkdir(parents=True, exist_ok=True)
            doc.write_text("# doc\n")
        tools = [_tool("Read", seq,
                       {"file_path": f"~/obsidian/knowledge/d{day}_{seq}.md"})
                 for seq in range(18)]
        _write_traj(traj, f"2026-09-0{day}",
                    [_entry(tools, session_key=f"2026090{day}_111111_x")])

    pairs = cr.extract_co_access_pairs(traj, since_date=None)
    assert len(pairs) >= 200, f"only {len(pairs)} raw pairs"
    assert len(cr.aggregate_pairs(pairs)) >= 100


@pytest.mark.live_vault
def test_live_trajectories_yield_material_co_access_signal(cr):
    """The acceptance measurement on the real corpus: 7 pairs / 1 aggregate
    before #420, 1144 / 256 after. Reads the live trajectories and the live
    vault (path existence is part of normalize_vault_path), so it is marked
    `live_vault` like the other tests that assert over files no round controls.

    Not `skipif`-guarded: a corpus that is absent or moved must be a failure,
    never a silent pass — the same reason #551's vault scan fails loudly on an
    empty tree. The gate deselects this by marker, not by absence.
    """
    # "Absent or moved must be a failure" was written for a corpus that could be
    # moved back. The 2026-09-22 deletion took _pipeline/trajectories and the
    # 09-11..09-22 mining window with it, and no run regenerates mined trajectories
    # from sessions that are also gone. Absence is now a fact about the machine.
    # A present corpus below the floor still names both numbers rather than passing.
    require_live_data(TRAJECTORY_DIR, "the mined trajectory corpus")
    files = sorted(TRAJECTORY_DIR.glob("*.jsonl"))
    require_live_volume(files, 5, TRAJECTORY_DIR, "the mined trajectory corpus")
    pairs = cr.extract_co_access_pairs(TRAJECTORY_DIR, since_date=None)
    assert len(pairs) >= 200, f"only {len(pairs)} raw pairs from {TRAJECTORY_DIR}"
    assert len(cr.aggregate_pairs(pairs)) >= 100


# ── clause 4: the watermark only advances past files that yielded docs ───────

def test_watermark_advances_only_past_productive_files(cr, vault, tmp_path, monkeypatch):
    """The newest file on disk yields no docs, so the watermark must stop at
    2026-09-11: advancing it unconditionally burned every blind day (#420)."""
    traj = tmp_path / "trajectories"
    _write_traj(traj, "2026-09-11", [
        _entry([_tool("Read", 1, {"file_path": "~/obsidian/knowledge/a.md"}),
                _tool("Edit", 2, {"file_path": "~/obsidian/knowledge/b.md"})],
               session_key="20260911_010101_aaa", date="2026-09-11")])
    _write_traj(traj, "2026-09-12", [
        _entry([_tool("Bash", 1, {"command": "ls"})],
               session_key="20260912_010101_bbb", date="2026-09-12")])
    props = tmp_path / "proposals.json"
    monkeypatch.setattr(cr, "TRAJECTORY_DIR", traj)
    monkeypatch.setattr(cr, "PROPOSALS_FILE", props)

    cr.cmd_incremental()
    wm = json.loads(props.read_text())["watermark"]
    assert wm["last_trajectory_date"] == "2026-09-11", wm

    # …and it is not stuck there: a productive day moves it again.
    _write_traj(traj, "2026-09-13", [
        _entry([_tool("Read", 1, {"file_path": "~/obsidian/knowledge/b.md"}),
                _tool("Edit", 2, {"file_path": "~/obsidian/knowledge/c.md"})],
               session_key="20260913_010101_ccc", date="2026-09-13")])
    cr.cmd_incremental()
    wm = json.loads(props.read_text())["watermark"]
    assert wm["last_trajectory_date"] == "2026-09-13", wm


def test_watermark_counts_pairs_under_an_honest_key(cr, vault, tmp_path, monkeypatch):
    """The key held a pair count under the name `sessions_processed`."""
    traj = tmp_path / "trajectories"
    _write_traj(traj, "2026-09-11", [
        _entry([_tool("Read", 1, {"file_path": "~/obsidian/knowledge/a.md"}),
                _tool("Edit", 2, {"file_path": "~/obsidian/knowledge/b.md"}),
                _tool("Write", 3, {"file_path": "~/obsidian/knowledge/c.md"})],
               date="2026-09-11")])
    props = tmp_path / "proposals.json"
    monkeypatch.setattr(cr, "TRAJECTORY_DIR", traj)
    monkeypatch.setattr(cr, "PROPOSALS_FILE", props)

    cr.cmd_incremental()
    wm = json.loads(props.read_text())["watermark"]
    assert "sessions_processed" not in wm
    assert wm["pairs_processed"] == 3  # a-b, a-c, b-c from one row


# ── clauses 5 & 6: landing persists the classifier's type and provenance ─────

def test_approved_proposal_lands_with_the_classifiers_own_type(store, cr):
    """Proposals store the Stage-2 result under `type`; landing read
    `relation_type`, which no proposal has, so every edge became co_accessed."""
    props = [{"source": "knowledge/a.md", "target": "knowledge/b.md",
              "status": "approved", "type": "supersedes", "confidence": 0.9,
              "reason": "a replaces b",
              "evidence": {"sessions": ["20260910_010203_abc"]}}]
    assert cr.land_approved_edges(props) == 1
    assert store.edges.find_active("knowledge/a.md", "knowledge/b.md", "supersedes")
    assert store.edges.find_active("knowledge/a.md", "knowledge/b.md", "co_accessed") is None


def test_landed_edges_carry_a_non_null_source_doc_from_evidence_sessions(store, cr):
    props = [{"source": "knowledge/a.md", "target": "knowledge/b.md",
              "status": "approved", "type": "related-to", "confidence": 0.9,
              "evidence": {"sessions": ["20260910_010203_abc",
                                        "autonomy_51_20260911"]}}]
    assert cr.land_approved_edges(props) == 1
    rows = list(store.conn.execute(
        "select id, type, source_doc from edges where origin='conversation'"))
    assert len(rows) == 1
    assert rows[0]["source_doc"], "source_doc must not be NULL"
    assert "20260910_010203_abc" in rows[0]["source_doc"]
    assert "2026-09-10" in rows[0]["source_doc"]


def test_provenance_pointer_names_the_bucket_that_holds_the_key(cr, tmp_path, monkeypatch):
    """#1154: `20260910_004857_iv11e2` was minted with a UTC prefix, and its
    body timestamp (17:48 PDT on 09-09) put its trajectory in
    `2026-09-09.jsonl`. A pointer read off the prefix named `2026-09-10.jsonl`,
    which does not contain it."""
    traj = tmp_path / "trajectories"
    traj.mkdir()
    key = "20260910_004857_iv11e2"
    (traj / "2026-09-09.jsonl").write_text(
        json.dumps({"session_key": "20260909_120000_abcdef"}) + "\n"
        + json.dumps({"session_key": key, "timestamp": "2026-09-10T00:48:57Z"}) + "\n")
    # The prefix-dated file exists and mentions the key in prose only — a
    # substring hit that is not the row must not win.
    (traj / "2026-09-10.jsonl").write_text(
        json.dumps({"session_key": "20260910_090000_fedcba",
                    "text": f"see {key}"}) + "\n")
    monkeypatch.setattr(cr, "TRAJECTORY_DIR", traj)

    ptr = cr.provenance_pointer({"evidence": {"sessions": [key]}})
    assert ptr == f"_pipeline/trajectories/2026-09-09.jsonl#{key}"

    # A local-prefixed key found under its own date stays there.
    same = "20260909_120000_abcdef"
    assert cr.provenance_pointer({"evidence": {"sessions": [same]}}) == \
        f"_pipeline/trajectories/2026-09-09.jsonl#{same}"
    # Not extracted yet: nothing holds it, so the prefix date is the best guess.
    fresh = "20260911_080000_123456"
    assert cr.provenance_pointer({"evidence": {"sessions": [fresh]}}) == \
        f"_pipeline/trajectories/2026-09-11.jsonl#{fresh}"


def test_legacy_evidence_trajectory_key_still_lands(store, cr):
    """The pre-existing landing path pinned by test_edge_readers.py stays wired."""
    props = [{"source": "a.md", "target": "b.md", "status": "approved",
              "confidence": 0.9, "evidence_trajectory": "traj/2026-09-01.jsonl"}]
    assert cr.land_approved_edges(props) == 1
    edge = store.edges.find_active("a.md", "b.md", "co_accessed")
    assert edge["source_doc"] == "traj/2026-09-01.jsonl"


def test_unattributable_approved_proposal_does_not_land(store, cr):
    """Nothing in the proposal says where the pair came from, so landing it
    would recreate the NULL-source_doc rows; it stays approved instead."""
    props = [{"source": "a.md", "target": "b.md", "status": "approved",
              "confidence": 0.9}]
    assert cr.land_approved_edges(props) == 0
    assert list(store.conn.execute(
        "select id from edges where origin='conversation'")) == []
    assert props[0].get("edge_id") is None


# ── #773 clauses 1-4: an auto-accepted edge says it was never reviewed ───────

def _aged_proposal(cr, **over):
    """A Stage-2-classified pending proposal that clears the 48h age gate, so
    `auto_approve_strong` is decided by its confidence alone."""
    p = {"source": "knowledge/a.md", "target": "knowledge/b.md",
         "status": "pending", "type": "related-to", "confidence": 0.95,
         "reason": "read together in one session",
         "evidence": {"sessions": ["20260910_010203_abc"], "aggregate_weight": 1.0},
         "proposed_at": (cr.datetime.now(cr.timezone.utc)
                         - cr.timedelta(days=3)).isoformat()}
    p.update(over)
    return p


def _conversation_edge(store):
    # #1161 clause 1/3: the store keeps one spelling, so the row a `related-to`
    # proposal lands is found under `related_to`.
    edge = store.edges.find_active("knowledge/a.md", "knowledge/b.md", "related_to")
    assert edge, "the approved proposal did not land a related_to edge"
    return edge


def test_auto_approved_edge_says_its_acceptance_was_automatic_and_unreviewed(store, cr):
    """Clauses 1 & 2. The gate that admitted the edge is the classifier's own
    score against a threshold; nothing reads a proposal during the 48 h it waits,
    so the landed row has to say so or it reads downstream like an accepted one.
    The marker round-trips through both the row dict and the sqlite `extra`
    column — `app/kg_store.py` persists non-column keys there, which is the
    whole reason no migration is needed."""
    weak = _aged_proposal(cr, target="knowledge/c.md", confidence=0.5)
    props = [_aged_proposal(cr), weak]
    assert cr.auto_approve_strong(props) == 1
    assert props[0]["accepted_by"] == "auto", props[0]
    assert "auto_approved@0.85" in props[0]["auto_acceptance"], props[0]
    # The proposal it did not flip keeps both its status and its emptiness.
    assert weak["status"] == "pending" and "accepted_by" not in weak

    assert cr.land_approved_edges(props) == 1
    edge = _conversation_edge(store)
    assert edge["accepted_by"] == "auto", edge
    assert edge["auto_acceptance"] == "auto_approved@0.85, unreviewed", edge

    row = store.conn.execute(
        "select extra from edges where origin='conversation'").fetchone()
    assert row["extra"], "marker never reached the extra column"
    assert json.loads(row["extra"])["accepted_by"] == "auto", row["extra"]
    assert json.loads(row["extra"])["auto_acceptance"] == (
        "auto_approved@0.85, unreviewed"), row["extra"]


def test_the_marker_names_the_threshold_that_admitted_this_edge(store, cr):
    """Clause 2, the derivation half: the threshold in the marker is the one
    passed to this call, so an edge admits the gate that actually let it
    through rather than quoting a literal that may no longer be the one in use."""
    props = [_aged_proposal(cr)]
    assert cr.auto_approve_strong(props, threshold=0.92) == 1
    assert cr.land_approved_edges(props) == 1
    marker = _conversation_edge(store)["auto_acceptance"]
    assert marker == "auto_approved@0.92, unreviewed", marker
    assert "0.85" not in marker, marker


def test_proposal_approved_without_the_mark_lands_unmarked(store, cr):
    """Clause 3, the discriminating half: a proposal already `status: approved`
    that carries no auto mark lands with no marker at all. A field stamped on
    every conversation edge distinguishes nothing, which is the difference
    between this fix and a comment."""
    props = [_aged_proposal(cr, status="approved")]
    assert cr.land_approved_edges(props) == 1
    edge = _conversation_edge(store)
    assert "accepted_by" not in edge, edge
    assert "auto_acceptance" not in edge, edge
    row = store.conn.execute(
        "select extra from edges where origin='conversation'").fetchone()
    assert row["extra"] is None, f"unmarked edge carries extra: {row['extra']}"


def test_the_edge_marker_is_derived_from_the_proposal_mark(store, cr):
    """Clause 3's derivation half: the edge marker comes from the mark on the
    proposal, not from re-running the gate at landing time. A proposal marked
    `accepted_by: auto` with no gate text of its own is recorded against the
    shipped default rather than left nameless — an edge whose row cannot say
    which gate admitted it is the defect this item is about."""
    props = [_aged_proposal(cr, status="approved", accepted_by=cr.AUTO_ACCEPTED_BY)]
    assert "auto_acceptance" not in props[0]
    assert cr.land_approved_edges(props) == 1
    edge = _conversation_edge(store)
    assert edge["accepted_by"] == "auto", edge
    assert edge["auto_acceptance"] == cr.auto_acceptance_marker(
        cr.DEFAULT_AUTO_APPROVE_THRESHOLD), edge
    assert edge["auto_acceptance"] == "auto_approved@0.85, unreviewed", edge


def test_the_field_is_the_discrimination_not_a_re_score(store, cr):
    """Clause 4. The store has no human-verified band to sit below (0 rows at
    `origin='manual'`; EXTRACTED edges average 0.917), and
    `app/routers/entities.py` filters the entity graph on `min_confidence`, so
    capping an auto-accepted edge below 0.85 would rank it under
    machine-extracted edges and hide it from anyone who raised the slider. The
    score is copied through untouched; the marker is what separates them."""
    props = [_aged_proposal(cr, confidence=0.95)]
    assert cr.auto_approve_strong(props) == 1
    assert cr.land_approved_edges(props) == 1
    edge = _conversation_edge(store)
    assert edge["confidence"] == 0.95, edge
    assert edge["provenance"] == "INFERRED", edge
    assert edge["accepted_by"] == "auto", edge


# ── Stage 2 endpoint/model come from config, not the constant ────────────────

def _task_file(dir_path: Path, model: str) -> Path:
    dir_path.mkdir(parents=True, exist_ok=True)
    f = dir_path / "51-conversation-relation-linking.md"
    f.write_text("---\nname: Conversation Relation Linking\n"
                 "skill_name: conversation-relation-linking\n"
                 f"model: {model}\n---\n\n# body\n", encoding="utf-8")
    return f


def _seed_autonomy_dir(monkeypatch, adir: Path) -> Path:
    """Point the SHARED task-file enumeration at a seed directory (#4105).

    `_task_model_alias()` no longer enumerates the autonomy directory itself: it
    asks `app.routers.autonomy.autonomy_task_files()`, which is the one gated
    enumeration of that directory (`_TASK_NAME_RE` decides what counts as a task
    file). That function is rooted at *its* module's `_AUTONOMY_DIR`, so a seed
    that patched the script's old private `AUTONOMY_DIR` global would seed a path
    nothing reads any more — and the test would then be reading the real
    `~/obsidian/autonomy` while appearing to read a fixture.
    """
    adir.mkdir(parents=True, exist_ok=True)
    import app.routers.autonomy as autonomy_router
    monkeypatch.setattr(autonomy_router, "_AUTONOMY_DIR", adir)
    return adir


def _enable_secondary_slot(monkeypatch) -> None:
    """Pin `secondary_enabled` ON for a test whose subject is a secondary pin
    travelling all the way to an endpoint.

    `resolve_model_alias` rewrites `secondary` onto primary while the live config has
    the slot off, so inheriting production config would make the assert below about a
    config leaf instead of about the reader. Same reason
    `test_endpoint_follows_the_task_model_declaration` pins it; the false case stays
    with `test_disabled_secondary_alias_moves_with_the_switch`.
    """
    from app import config as app_config
    monkeypatch.setitem(app_config.CONFIG, "secondary_enabled", True)
    monkeypatch.setattr(app_config, "_ALIAS_REWRITES_LOGGED", set(), raising=True)


def _config_endpoint(alias: str) -> str:
    """The endpoint config.yaml declares for an alias, read straight from the
    parsed config — the contract under test, so these assertions track the file
    rather than a port someone may move.

    Deliberately *no* fallback chain here. `resolve_llm_target()` derives its URL
    from `base_url` with an `env.ANTHROPIC_BASE_URL` fallback; repeating that
    precedence in the test means the two can drift together and stay green while
    both are wrong (round SM_20260912_092119 advisory). `base_url` is the key
    both model slots actually populate; if one stops being, this assert names it
    instead of quietly resolving through a different key.
    """
    from app.config import MODEL_CONFIGS
    base = MODEL_CONFIGS[alias]["base_url"]
    assert base, (
        f"MODEL_CONFIGS[{alias!r}].base_url is empty; the endpoint assertions "
        "below would be vacuous")
    return base.rstrip("/") + "/v1/chat/completions"


def test_endpoint_follows_the_task_model_declaration(cr, tmp_path, monkeypatch):
    """#51's frontmatter is the decision; the constant at :41 ignored it."""
    # Pin the slot ON. This test is about alias resolution WHILE the secondary
    # is enabled, and `resolve_model_alias` rewrites secondary -> primary when
    # it is not — so inheriting the live `secondary_enabled` makes the test's
    # subject depend on production config. It read true for as long as the slot
    # was in use and both assertions below went red the day it was switched off
    # (2026-09-20), with nothing about this code changed. Its sibling
    # `test_disabled_secondary_alias_moves_with_the_switch` already pins the
    # false case; this is the other half of the same contract.
    from app import config as app_config
    monkeypatch.setitem(app_config.CONFIG, "secondary_enabled", True)
    monkeypatch.setattr(app_config, "_ALIAS_REWRITES_LOGGED", set(), raising=True)
    adir = tmp_path / "autonomy"
    _task_file(adir, "secondary")
    _seed_autonomy_dir(monkeypatch, adir)
    endpoint, model = cr.resolve_llm_target()
    assert model == "secondary"
    assert endpoint == _config_endpoint("secondary")
    assert endpoint != cr.LLM_ENDPOINT          # not the hardcoded constant
    assert _config_endpoint("secondary") != _config_endpoint("primary")

    _task_file(adir, "primary")
    assert cr.resolve_llm_target()[0] == _config_endpoint("primary")


def test_disabled_secondary_alias_moves_with_the_switch(cr, tmp_path, monkeypatch):
    """`secondary_enabled: false` rewrites the alias to primary in app.config;
    Stage 2 must follow the rewrite rather than post to a slot that is off.
    The constant could not have honoured either state."""
    from app import config as app_config
    adir = tmp_path / "autonomy"
    _task_file(adir, "secondary")
    _seed_autonomy_dir(monkeypatch, adir)
    monkeypatch.setitem(app_config.CONFIG, "secondary_enabled", False)
    monkeypatch.setattr(app_config, "_ALIAS_REWRITES_LOGGED", set(), raising=True)
    endpoint, model = cr.resolve_llm_target()
    assert (endpoint, model) == (_config_endpoint("primary"), "primary")


def test_endpoint_falls_back_to_the_constant_without_a_task_file(cr, tmp_path, monkeypatch):
    """Clause 5 (#4105): the constants stay reachable on exactly ONE path — no
    task file names the skill at all, either because the directory is not there
    or because every gated file denies it. A file that DOES name the skill and
    cannot be read is not this path; see
    `test_an_unreadable_pin_warns_and_refuses_the_constant`.

    The pair is also pinned against config: `_config_endpoint("primary")` is
    byte-identical to `LLM_ENDPOINT`, which is why falling back here is benign
    today. If config's primary slot ever moves off :8096 this assert says so in
    the same breath as the fallback it just distinguished.
    """
    _seed_autonomy_dir(monkeypatch, tmp_path / "missing")
    assert cr.resolve_llm_target() == (cr.LLM_ENDPOINT, cr.LLM_MODEL)
    assert (cr.LLM_ENDPOINT, cr.LLM_MODEL) == (_config_endpoint("primary"), "primary")

    # A gated task file that names a DIFFERENT skill is still "no task file names
    # the skill": the fallback must not become unreachable just because the
    # directory is full of other people's tasks.
    adir = _seed_autonomy_dir(monkeypatch, tmp_path / "autonomy")
    (adir / "77-some-other-task.md").write_text(
        "---\nskill_name: some-other-skill\nmodel: secondary\n---\n\n# body\n",
        encoding="utf-8")
    assert cr.resolve_llm_target() == (cr.LLM_ENDPOINT, cr.LLM_MODEL)
    assert cr._task_model_alias() is None


def test_stage2_posts_to_the_resolved_endpoint(cr, tmp_path, monkeypatch):
    """The HTTP seam: a real classify call must go where config says, not to
    the port the constant carried."""
    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps({"choices": [{"message": {"content": json.dumps(
                {"type": "supersedes", "reason": "r", "confidence": 0.9})}}]}).encode()

    captured = {}

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["body"] = json.loads(req.data.decode())
        return FakeResp()

    # Pin the slot ON. This test is about alias resolution WHILE the secondary
    # is enabled, and `resolve_model_alias` rewrites secondary -> primary when
    # it is not — so inheriting the live `secondary_enabled` makes the test's
    # subject depend on production config. It read true for as long as the slot
    # was in use and both assertions below went red the day it was switched off
    # (2026-09-20), with nothing about this code changed. Its sibling
    # `test_disabled_secondary_alias_moves_with_the_switch` already pins the
    # false case; this is the other half of the same contract.
    from app import config as app_config
    monkeypatch.setitem(app_config.CONFIG, "secondary_enabled", True)
    monkeypatch.setattr(app_config, "_ALIAS_REWRITES_LOGGED", set(), raising=True)
    adir = tmp_path / "autonomy"
    _task_file(adir, "secondary")
    _seed_autonomy_dir(monkeypatch, adir)
    # urllib.request is process-global, so the fake is installed only around the
    # call itself and the assertions run after the context has restored it.
    with monkeypatch.context() as ctx:
        ctx.setattr(cr.urllib.request, "urlopen", fake_urlopen)
        out = cr.classify_relationship("knowledge/a.md", "knowledge/b.md", "ctx")

    assert captured["url"] == _config_endpoint("secondary")
    assert captured["url"] != cr.LLM_ENDPOINT
    assert captured["body"]["model"] == "secondary"
    assert out["type"] == "supersedes"


# ── #4105: the pin is read through the scheduler's reader, or the run stops ───
#
# `scripts/memory/conversation_relations.py` was the one reader of
# `~/obsidian/autonomy/` that gated on neither the task filename nor the shared
# front matter loader: it globbed every `*.md` and did `text.split("---", 2)` plus
# a `startswith("model:")` line scan. Both halves were load-bearing in the same
# way, because the only thing between Stage 2 and the module constants — the
# :8096/primary configuration #420 was filed against — was that hand-rolled parse
# succeeding on #51's file. The scheduler dispatches a #1014-degraded task happily
# (`_parse_task_file` recovers it, `skill_name` and `model` included, marked
# `_yaml_broken`), so a degraded #51 is a live task whose pin a naive scan can read
# wrong while the board shows the run as a success. The triage measured both paths
# side by side and the resolved tuple was byte-identical to the constants, so the
# defect is a missing guard plus a missing alert, not a live mispin — and that is
# exactly why it needs the alert: the divergence it would cause is #937's open
# question about moving the pin off primary.

def _write(dir_path: Path, name: str, front_matter: str) -> Path:
    p = dir_path / name
    p.write_text(f"---\n{front_matter}---\n\n# body\n", encoding="utf-8")
    return p


def _called_names(node: ast.AST) -> set:
    """Names of every function called under `node`, bare or attribute spelling."""
    names = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            names.add(sub.func.id if isinstance(sub.func, ast.Name)
                      else getattr(sub.func, "attr", ""))
    return names


def _top_level_func(tree: ast.AST, name: str) -> ast.FunctionDef:
    fn = next((n for n in tree.body
               if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
               and n.name == name), None)
    assert fn is not None, f"the module no longer defines a top-level `{name}`"
    return fn


def test_the_module_carries_no_private_fork_of_the_task_reader(cr):
    """Clauses 1+2, structurally: the two shared readers are really CALLED, and no
    private fork of either survives anywhere in the module.

    The behavioural tests below are the real proof; this one is what keeps a later
    "just parse it inline here" from re-opening the gap unnoticed. It reads the
    module through `ast` because the version #4105 first landed with asserted only
    that the strings `autonomy_task_files` and `_parse_task_file` appear in the
    source — and both appear in this module's own docstrings, as the prose at
    scripts/memory/conversation_relations.py:555 and :594. Deleting the two calls
    and leaving every word of that prose kept all four of those asserts green, so
    the test that exists to guard the clause pinned nothing (round
    SM_20261113_022549 review advisory, same shape as the `returned_constants`
    finding recorded on the item).

    Positive, as `ast.Call` nodes — which prose cannot produce: `_task_files()`
    calls `autonomy_task_files()`, `_task_model_alias()` enumerates through
    `_task_files()`, and `_model_pin()` calls `_parse_task_file()`. Negative, across
    the whole module: no call takes a string literal beginning `---` (the fence
    slice `text.split("---", 2)` and any synonym of it — `partition`, `strip`,
    `removeprefix`, all of which the spelling-specific grep missed), and no call
    globs `*.md`, the enumeration `_TASK_NAME_RE` exists to own. The module does
    glob `*.jsonl`, for trajectories, so the ban is on the task-file pattern rather
    than on globbing.
    """
    src = SCRIPT.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(SCRIPT))

    assert "autonomy_task_files" in _called_names(_top_level_func(tree, "_task_files")), \
        "clause 1: `_task_files()` must CALL the shared gated enumeration " \
        "`app.routers.autonomy.autonomy_task_files()` — a docstring naming it is " \
        "not a read through it"
    assert "_task_files" in _called_names(_top_level_func(tree, "_task_model_alias")), \
        "clause 1: `_task_model_alias()` must obtain its candidates from that " \
        "gated enumeration, so `_TASK_NAME_RE` decides what is scanned"
    assert "_parse_task_file" in _called_names(_top_level_func(tree, "_model_pin")), \
        "clause 2: the `model:` value must come from the shared graduated reader " \
        "`app.autonomy._parse_task_file()` — a docstring naming it is not a read " \
        "through it"

    fence_calls, md_globs = [], []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        callee = node.func.id if isinstance(node.func, ast.Name) \
            else getattr(node.func, "attr", "")
        for arg in [k.value for k in node.keywords] + list(node.args):
            if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
                continue
            if arg.value.startswith("---"):
                fence_calls.append(f"line {node.lineno}: {callee}({arg.value!r})")
            if callee in ("glob", "rglob") and "*.md" in arg.value:
                md_globs.append(f"line {node.lineno}: {callee}({arg.value!r})")
    assert not fence_calls, \
        "clause 2: front matter must come from `app.autonomy._parse_task_file`, " \
        f"not a `---` slice — found {fence_calls}"
    assert not md_globs, \
        "clause 1: `autonomy_task_files()` is the one enumeration of the task " \
        f"directory — found {md_globs}"

    # The item's own verify command, in test form: these two spellings are what
    # `git grep 'split(' scripts/memory/conversation_relations.py` is asked to
    # return nothing for. Subsumed by the AST walk above, kept because they are the
    # literal form of the check a human re-runs.
    assert "AUTONOMY_DIR.glob" not in src, "the module must not enumerate the " \
        "autonomy dir itself — `autonomy_task_files()` is the one enumeration"
    for spelling in ('split("---"', "split('---'"):
        assert spelling not in src, f"front matter must come from " \
            f"`app.autonomy._parse_task_file`, not a {spelling} slice"


def test_a_non_task_note_naming_the_skill_is_not_read_at_all(cr, tmp_path, monkeypatch):
    """Clause 1, behaviourally: `_TASK_NAME_RE` decides what is scanned.

    `-co-access-report.md` carries the skill_name AND a competing pin, and sorts
    before `51-` (only a leading punctuation mark sorts below a digit, which is
    why the decoy is spelled that way). The old unfiltered glob read it, and since
    the old loop returned at the first `skill_name:` match its pin would have won.
    A leading-hyphen name is what the shared gate rejects; a digit-prefixed prose
    note passes the gate, and that case is the one the next test pins.
    """
    _enable_secondary_slot(monkeypatch)
    adir = _seed_autonomy_dir(monkeypatch, tmp_path / "autonomy")
    _task_file(adir, "secondary")
    _write(adir, "-co-access-report.md",
           "skill_name: conversation-relation-linking\nmodel: tertiary-should-not-be-read\n")
    assert cr._task_model_alias() == "secondary"
    assert cr.resolve_llm_target() == (_config_endpoint("secondary"), "secondary")


def test_a_gated_note_naming_the_skill_without_a_pin_does_not_suppress_51s(
        cr, tmp_path, monkeypatch):
    """Clause 3: the decoy is a note that the name gate cannot exclude.

    `10-co-access-notes.md` matches `\\d+-` like any task file, sorts before `51-`,
    and declares this script's skill_name with no `model:` of its own. The old
    scan stopped at the first skill_name match — `return model or None` sits
    INSIDE the loop — so this file suppressed #51's pin outright rather than
    merely shadowing it, and Stage 2 dropped to the constants.
    """
    _enable_secondary_slot(monkeypatch)
    adir = _seed_autonomy_dir(monkeypatch, tmp_path / "autonomy")
    _task_file(adir, "secondary")
    _write(adir, "10-co-access-notes.md",
           "skill_name: conversation-relation-linking\nstatus: draft\n")
    assert cr._task_model_alias() == "secondary"
    assert cr.resolve_llm_target() == (_config_endpoint("secondary"), "secondary")


def test_the_pin_survives_the_shapes_a_line_scan_reads_wrong(cr, tmp_path, monkeypatch):
    """Clause 2: the value comes from the shared reader, not from splitting the
    line on `:`.

    Two real shapes. (a) A quoted value with a trailing comment: the old scan's
    `.strip().strip("'\\"")` stripped the leading quote and kept everything after
    it, yielding `secondary"   # moved to the 3090` where YAML gives `secondary`.
    (b) The #1014 corruption itself — an inline `tags:` list followed by an
    orphaned block item, which is what corrupted 34 of 40 task files on 2026-05-28
    and made the scheduler's own reader mandatory. `parse_frontmatter_text`
    recovers (b) through its repair pass or its `AUTONOMY_TASK_FIELDS` regex
    fallback; this module has no opinion about how, only that it is not its own.
    """
    _enable_secondary_slot(monkeypatch)
    adir = _seed_autonomy_dir(monkeypatch, tmp_path / "autonomy")
    _write(adir, "51-conversation-relation-linking.md",
           "name: Conversation Relation Linking\n"
           "skill_name: conversation-relation-linking\n"
           'model: "secondary"   # moved to the 3090 (#420)\n')
    assert cr._task_model_alias() == "secondary"

    _write(adir, "51-conversation-relation-linking.md",
           "name: Conversation Relation Linking\n"
           "skill_name: conversation-relation-linking\n"
           "tags: [conversation, kg]\n"
           "  - orphaned-block-item\n"
           "model: secondary\n")
    assert cr._task_model_alias() == "secondary"
    assert cr.resolve_llm_target()[0] == _config_endpoint("secondary")


def test_an_unreadable_pin_warns_and_refuses_the_constant(cr, tmp_path, monkeypatch,
                                                          caplog):
    """Clause 4: found-but-unreadable is a stop, not a fallback.

    #51's file is there and names the skill, but no `model:` can be read from it.
    Before #4105 that path returned `LLM_ENDPOINT, LLM_MODEL` with no log line at
    all — the item's scan of lines 500-600 for `log|warn|print` hit only prose
    inside a docstring — so Stage 2 ran its whole MAX_CLASSIFY_PER_RUN batch on the
    contended primary while the board showed #51 succeeding. Both halves are
    asserted: a WARNING naming the file, and no returned pair.
    """
    import logging
    adir = _seed_autonomy_dir(monkeypatch, tmp_path / "autonomy")
    _write(adir, "51-conversation-relation-linking.md",
           "name: Conversation Relation Linking\n"
           "skill_name: conversation-relation-linking\n"
           "status: up_next\n")

    with caplog.at_level(logging.WARNING):
        with pytest.raises(cr.LlmTargetUnresolved) as held:
            cr.resolve_llm_target()

    assert held.value.returned_constants is False
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert warnings, "the fallback must not be silent — that silence IS the defect"
    assert any("51-conversation-relation-linking.md" in m for m in warnings), warnings
    assert any("model:" in m for m in warnings), warnings


def test_a_file_too_broken_to_parse_still_cannot_reach_the_constant(
        cr, tmp_path, monkeypatch, caplog):
    """The hole the name gate and the shared reader both leave open, closed.

    Front matter damaged past recovery — `parse_frontmatter_text` ends at its regex
    pass, whose field patterns are anchored at column 0, so an indented `skill_name:`
    is lost from the record while remaining in the file. The structured read then says
    "this file names no skill", which is the same conclusion as "no file names the
    skill", and the constants get the run. The module's one raw read is for exactly
    this: a damaged record whose bytes still declare the skill_name counts as
    found-but-unreadable, which is what clause 4 is about.
    """
    import logging
    adir = _seed_autonomy_dir(monkeypatch, tmp_path / "autonomy")
    _write(adir, "51-conversation-relation-linking.md",
           "name: Conversation Relation Linking\n"
           "tags: [conversation, kg]\n"
           "  - orphaned-block-item\n"
           "  skill_name: conversation-relation-linking\n"
           "  model: secondary\n")

    with caplog.at_level(logging.WARNING):
        with pytest.raises(cr.LlmTargetUnresolved):
            cr.resolve_llm_target()
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert warnings, warnings
    assert any("51-conversation-relation-linking.md" in m for m in warnings), warnings


def test_two_gated_files_naming_the_skill_and_disagreeing_stop_the_run(
        cr, tmp_path, monkeypatch, caplog):
    """Ambiguity is a third unreadable-pin, not a coin flip on filename order.

    The old code resolved this by `sorted()` — `10-` beat `51-` by two characters
    of ASCII. Refusing is the only answer that cannot silently pick the contended
    GPU.
    """
    import logging
    adir = _seed_autonomy_dir(monkeypatch, tmp_path / "autonomy")
    _task_file(adir, "secondary")
    _write(adir, "10-forked-task-file.md",
           "skill_name: conversation-relation-linking\nmodel: primary\n")

    with caplog.at_level(logging.WARNING):
        with pytest.raises(cr.LlmTargetUnresolved):
            cr.resolve_llm_target()
    assert [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_an_alias_config_cannot_place_warns_instead_of_defaulting(cr, tmp_path,
                                                                 monkeypatch, caplog):
    """The second silent exit the triage named: `:569` swallowed ANY exception from
    `from app.config import …` and returned the constants, so an unimportable
    config put Stage 2 on :8096/primary with no signal at all, independent of any
    damaged task file.
    """
    import logging
    import types
    adir = _seed_autonomy_dir(monkeypatch, tmp_path / "autonomy")
    _task_file(adir, "secondary")
    # A stand-in module that imports but carries neither name: the shape a broken
    # or half-built config module actually has.
    monkeypatch.setitem(sys.modules, "app.config", types.ModuleType("app.config"))

    with caplog.at_level(logging.WARNING):
        with pytest.raises(cr.LlmTargetUnresolved):
            cr.resolve_llm_target()
    assert [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_an_alias_with_no_base_url_warns_instead_of_defaulting(cr, tmp_path,
                                                              monkeypatch, caplog):
    """The third: an alias config declares no base for — `cfg.get("base_url") or
    … or ""` fell through the `if base:` and landed on the constants. An alias the
    config cannot place is a misroute waiting for the port to move, so it stops."""
    import logging
    from app import config as app_config
    adir = _seed_autonomy_dir(monkeypatch, tmp_path / "autonomy")
    _task_file(adir, "primary")
    monkeypatch.setattr(app_config, "MODEL_CONFIGS", {"primary": {}}, raising=True)

    with caplog.at_level(logging.WARNING):
        with pytest.raises(cr.LlmTargetUnresolved):
            cr.resolve_llm_target()
    assert [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_stage2_stops_before_the_batch_when_the_pin_is_unreadable(cr, tmp_path,
                                                                 monkeypatch, caplog):
    """The process seam: the autonomy scheduler spawns this script, so for #4105 the
    alert that reaches a human IS the exit status — and the thing being prevented is
    a whole MAX_CLASSIFY_PER_RUN batch posted to the contended primary while the board
    records the task as a success.

    So the stop has to survive the journey from `resolve_llm_target()` out through
    `cmd_classify()` (`_capturing_llm` cannot be used to check this: it patches
    `resolve_llm_target`, and the resolver is the subject here), and no request may
    leave the process. Both are asserted: nothing reached `urlopen`, and the stop
    arrived.

    #4213 changed the spelling of "arrived" from `raises LlmTargetUnresolved` to
    `SystemExit` with a non-zero code: a bare raise leaving this function reaches the
    interpreter as a traceback, which is a non-zero exit but an unactionable one, and the
    same run was pruning the eligible pool on its way out. The prevented batch and the
    warning are this node's subject and stay exactly as they were; #4213's own node below
    pins the message and the untouched proposals file.
    """
    import logging
    calls: list[str] = []

    def no_urlopen(req, timeout=None):
        calls.append(req.full_url)
        raise AssertionError("Stage 2 must not open a request on an unreadable pin")

    monkeypatch.setattr(cr.urllib.request, "urlopen", no_urlopen)

    adir = _seed_autonomy_dir(monkeypatch, tmp_path / "autonomy")
    _write(adir, "51-conversation-relation-linking.md",
           "skill_name: conversation-relation-linking\nstatus: up_next\n")
    key = "20260922_010101_sess"
    _session_file(tmp_path, _asked("how should I review this diff?"),
                  _skills_read("codebase-inspection"),
                  _skills_read("requesting-code-review", call_id="call_2"),
                  _answered("both are relevant"), key=key)
    monkeypatch.setattr(cr, "LLOYD_SESSIONS", tmp_path)
    props = tmp_path / "proposals.json"
    props.write_text(json.dumps(
        {"watermark": {}, "stats": {}, "proposals": [
            _needle_test_proposal("skills/codebase-inspection/SKILL.md",
                                 "skills/requesting-code-review/SKILL.md", key)]}),
        encoding="utf-8")
    monkeypatch.setattr(cr, "PROPOSALS_FILE", props)

    with caplog.at_level(logging.WARNING):
        with pytest.raises(SystemExit) as exit_info:
            cr.cmd_classify()

    assert exit_info.value.code != 0, (
        "the stop arrived as a success status, so the scheduler would record a "
        "successful night that classified nothing")
    assert calls == [], f"Stage 2 opened requests on an unreadable pin: {calls}"
    assert [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_an_unusable_enumeration_warns_instead_of_assuming_no_task_file(
        cr, tmp_path, monkeypatch, caplog):
    """`_task_files()` cannot enumerate → the module cannot prove no file names the
    skill, which is not the same fact as no file naming it. The old code's
    `except OSError: return None` conflated the two and took the constants.
    """
    import logging
    import types
    adir = _seed_autonomy_dir(monkeypatch, tmp_path / "autonomy")
    _task_file(adir, "secondary")
    monkeypatch.setitem(sys.modules, "app.routers.autonomy",
                        types.ModuleType("app.routers.autonomy"))

    with caplog.at_level(logging.WARNING):
        with pytest.raises(cr.LlmTargetUnresolved):
            cr.resolve_llm_target()
    assert [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_the_live_task_file_routes_through_config_not_the_constant(cr):
    """Clause 5's other half: for the real tree, the resolved endpoint is what
    config says for the alias #51 really declares — unchanged from today, and
    unchanged whenever #937 moves the pin, because neither value is written here.

    Deliberately unpatched: this is the side-by-side probe the item's verify step
    asks for, run against `~/obsidian/autonomy` as it stands.
    """
    from app import config as app_config
    from app.autonomy import _find_task_file, _parse_task_file

    path = _find_task_file(51)
    assert path is not None, "#51's task file is gone; the probe has no subject"
    declared = str(_parse_task_file(path)["model"])
    alias = app_config.resolve_model_alias(declared)

    # The reader is really reading: a pin this returns is the file's, not a None
    # that would have fallen through to the constants unnoticed.
    assert cr._task_model_alias() == declared
    assert cr.resolve_llm_target() == (_config_endpoint(alias), alias)


# ── #1039: a skill doc is verifiable by the bare name its session carries ─────
#
# Stage 1 normalises a `skills_read` to the 3-part `skills/<name>/SKILL.md`, but
# a session file records the call argument `{"name": "<name>"}` and the skill's
# own text — never that path. The evidence matcher compared full paths only, so
# a pair of two skill docs could be proposed by Stage 1 and then never verified
# against the session it came from: `cmd_classify` skips a candidate whose
# window is empty and never asks the model. #420 fixed the mirror-image defect
# on the Stage 1 side and left this one.
#
# Measured at triage over `_pipeline/conversation-relation-proposals.json`
# (414 proposals): 83 skill-skill pairs, 81 already find a window because the
# path text reaches the session some other way (injected skill context, a
# `skills_search` result, an absolute-path `Read`). The 2 that returned None are
# reproduced below with their real doc paths and session key:
# `skills/codebase-inspection` + `skills/requesting-code-review` in session
# `20260905_151355_iv5174`, and `skills/backlog-premise-triage` +
# `skills/selfmod-change-own-code` in an e2e session.


def _session_file(dir_path: Path, *messages, key: str = "20260922_010101_sess") -> Path:
    """Write a session file in the shape the session logger emits.

    The tool-call form is copied from
    `~/lloyd/sessions/20260905_151355_iv5174.json` — one of the two sessions the
    matcher fails on today — where the assistant message carries a `tool_calls`
    array whose `arguments` is a JSON *string*. That nesting is the whole point:
    it is where the bare skill name lives and where no path ever appears.
    """
    dir_path.mkdir(parents=True, exist_ok=True)
    f = dir_path / f"{key}.json"
    f.write_text(json.dumps({"session_id": key, "messages": list(messages)}),
                 encoding="utf-8")
    return f


def _asked(text: str) -> dict:
    return {"id": "u1", "role": "user",
            "content": [{"type": "text", "text": text}]}


def _answered(text: str) -> dict:
    return {"id": "a1", "role": "assistant",
            "content": [{"type": "text", "text": text}]}


def _tool_says(text: str) -> dict:
    return {"id": "t1", "role": "tool",
            "content": [{"type": "text", "text": text}]}


def _skills_read(skill: str, call_id: str = "call_1") -> dict:
    """The assistant message a `skills_read` call leaves behind."""
    return {"id": call_id, "role": "assistant", "content": [],
            "tool_calls": [{"id": call_id, "call_id": call_id, "type": "function",
                            "function": {"name": "skills_read",
                                         "arguments": json.dumps({"name": skill})}}]}


def _needle_test_proposal(source: str, target: str, session_key: str) -> dict:
    """A Stage-2 candidate: co-access evidence, above the LLM threshold, pending."""
    return {"source": source, "target": target, "type": None,
            "confidence": 0.0, "reason": "",
            "status": "pending", "classification_source": "co-access",
            "signal_strength": "weak",
            "evidence": {"sessions": [session_key], "aggregate_weight": 0.9}}


def _capturing_llm(monkeypatch, cr) -> dict:
    """Install a fake `/chat/completions` that records every request.

    Returns the capture dict; `calls` is what a test asserts on to prove whether
    Stage 2 crossed the HTTP seam at all.
    """
    captured = {"calls": []}

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps({"choices": [{"message": {"content": json.dumps(
                {"type": "related-to", "reason": "read together",
                 "confidence": 0.8})}}]}).encode()

    def fake_urlopen(req, timeout=None):
        captured["calls"].append({"url": req.full_url,
                                  "body": json.loads(req.data.decode())})
        return FakeResp()

    # urllib.request is process-global, so the fake goes on only for the call.
    monkeypatch.setattr(cr.urllib.request, "urlopen", fake_urlopen)
    # The endpoint is not the subject here, and resolving it reads live config
    # and the `secondary_enabled` switch (see the endpoint tests above), so the
    # seam is pinned with a fixed target instead.
    monkeypatch.setattr(cr, "resolve_llm_target",
                        lambda: ("http://127.0.0.1:1/v1/chat/completions", "fixture-model"))
    return captured


def test_a_skill_pair_verifies_from_the_bare_name_in_the_call_args(cr, tmp_path):
    """Clause 1: no path string anywhere, so the argument `{"name": "b"}` is the
    only trace of either skill. Pre-fix the matcher found no hit message and
    returned None, and Stage 2 dropped the pair unread.

    With single-letter skill names the derived needle `a` also matches ordinary
    text (`assistant`, `name`), so on its own this assertion would pass under any
    matcher that matched generic prose; the needle derivation below is what
    removes that reading, and `test_the_bare_name_is_the_documents_own_skill_name`
    — the real pair from the triage measurement, whose names cannot collide by
    accident — is what pins it behaviourally.
    """
    session = _session_file(
        tmp_path,
        _asked("compare the two skills I just opened"),
        _skills_read("b"),
        _answered("one of them is about review"),
    )
    assert cr.evidence_needles("skills/b/SKILL.md") == ["skills/b/skill.md", "b"], (
        "the needle list is what this matcher searches; pin it before the window")
    window = cr.extract_conversation_context(
        session, "skills/a/SKILL.md", "skills/b/SKILL.md")
    assert window is not None, (
        "no evidence window: the matcher still knows only the 3-part path, "
        "which this session never contains")
    assert "compare the two skills I just opened" in window, window


def test_the_bare_name_is_the_documents_own_skill_name(cr, tmp_path):
    """The 2 real proposals the fix rescues, and the negative that keeps the
    rescue honest: a session that read a *different* skill is not evidence.

    The names here are the ones in the live proposals file, so no needle can
    match by accident the way a single-letter name would.
    """
    docs = ("skills/codebase-inspection/SKILL.md",
            "skills/requesting-code-review/SKILL.md")

    hit = _session_file(
        tmp_path,
        _asked("how should I review this diff?"),
        _skills_read("requesting-code-review"),
        _answered("read one skill"),
        key="20260905_151355_iv5174",
    )
    assert cr.extract_conversation_context(hit, *docs) is not None

    miss = _session_file(
        tmp_path,
        _asked("how should I review this diff?"),
        _skills_read("youtube-transcript"),
        _answered("read one skill"),
        key="unrelated",
    )
    assert cr.extract_conversation_context(miss, *docs) is None, (
        "a session that read an unrelated skill is not co-access evidence for "
        "this pair")


def test_the_pair_still_verifies_from_the_three_part_path_alone(cr, tmp_path):
    """Clause 2: the case the 81 already-verifiable proposals rely on — the
    3-part path arrives inside an absolute path (injected skill context, a
    `skills_search` result, an absolute `Read`) and the bare name is nowhere.

    Behaviourally the two needles cannot be separated for a skill doc: any text
    carrying `skills/<name>/SKILL.md` carries `<name>` as a substring, so no
    session can present the path without also presenting the name. What this test
    can pin, and does, is that the path is still a needle at all — pre-fix it was
    the only one, and a fix that replaced path matching with name matching would
    leave the behavioural half of this test green. The assertion below is
    therefore the load-bearing one: the path is the first entry of
    `evidence_needles`, and the name is an addition to it, not a substitution."""
    session = _session_file(
        tmp_path,
        _asked("which one covers diffs?"),
        _tool_says("loaded /home/alansrobotlab/obsidian/skills/requesting-code-review/SKILL.md"),
        _answered("the review skill"),
    )
    window = cr.extract_conversation_context(
        session,
        "skills/codebase-inspection/SKILL.md",
        "skills/requesting-code-review/SKILL.md")
    assert window is not None
    assert "which one covers diffs?" in window, window
    assert cr.evidence_needles("skills/requesting-code-review/SKILL.md")[0] == \
        "skills/requesting-code-review/skill.md"


def test_a_bare_name_is_derived_only_from_a_three_part_skill_doc(cr, tmp_path):
    """Clause 3: the derivation is what makes skill docs verifiable, so it must
    not be reachable from any other shape of path — otherwise every vault doc
    pair whose basenames appear in prose would start matching.

    The first pair are vault docs that happen to be named after skills, and the
    session's only mention of them is a `skills_read` argument carrying exactly
    those names; the second pair is a 4-part path, which is not a skill doc
    however it ends.
    """
    lookalikes = ("knowledge/codebase-inspection.md",
                  "knowledge/requesting-code-review.md")
    named = _session_file(
        tmp_path,
        _asked("compare them"),
        _skills_read("codebase-inspection"),
        _skills_read("requesting-code-review", call_id="call_2"),
        key="lookalikes",
    )
    assert cr.extract_conversation_context(named, *lookalikes) is None, (
        "a bare name was derived from a non-skill doc, so prose that merely "
        "names a file now counts as accessing it")

    too_deep = ("skills/nested/extra/SKILL.md", "knowledge/z.md")
    deep_session = _session_file(
        tmp_path,
        _asked("compare them"),
        _skills_read("extra"),
        key="too_deep",
    )
    assert cr.extract_conversation_context(deep_session, *too_deep) is None

    # Structural half: the needle list itself, one entry for an ordinary doc and
    # two for a 3-part skill doc, with the path always first.
    assert cr.evidence_needles("knowledge/a.md") == ["knowledge/a.md"]
    assert cr.evidence_needles("skills//SKILL.md") == ["skills//skill.md"], (
        "an empty skill name would add the empty needle, which matches every "
        "message in every session")
    assert cr.evidence_needles("skills/code-review/SKILL.md") == [
        "skills/code-review/skill.md", "code-review"]


def test_no_mention_of_either_skill_still_yields_no_window(cr, tmp_path):
    """Clause 4: the session names a third skill and neither path, so the pair
    stays unread and Stage 2 must skip it without spending a classification
    call. The sibling test below pins that the same skip really does mean no
    HTTP request."""
    session = _session_file(
        tmp_path,
        _asked("what tooling is out there?"),
        _skills_read("songsee"),
        _answered("one skill listed"),
        key="no_pair",
    )
    assert cr.extract_conversation_context(
        session, "skills/arxiv/SKILL.md", "skills/discord/SKILL.md") is None


def test_stage2_skips_an_unverifiable_skill_pair_without_an_llm_call(cr, tmp_path,
                                                                    monkeypatch):
    """Clause 4's other half, across the HTTP seam: the skip is what keeps a
    pair the matcher cannot read from ever reaching the model.

    The spy is what makes `calls == []` mean *the matcher declined*: without it an
    empty capture is equally a pair that never entered the candidate set."""
    calls = _capturing_llm(monkeypatch, cr)
    consulted = []
    real_matcher = cr.extract_conversation_context

    def spy(session_path, doc_a, doc_b, max_chars=4000):
        consulted.append((doc_a, doc_b))
        return real_matcher(session_path, doc_a, doc_b, max_chars)

    monkeypatch.setattr(cr, "extract_conversation_context", spy)
    key = "no_pair_stage2"
    _session_file(tmp_path, _asked("what tooling is out there?"),
                  _skills_read("songsee"), key=key)
    monkeypatch.setattr(cr, "LLOYD_SESSIONS", tmp_path)
    props = tmp_path / "proposals.json"
    props.write_text(json.dumps(
        {"watermark": {}, "stats": {}, "proposals": [
            _needle_test_proposal("skills/arxiv/SKILL.md",
                                  "skills/discord/SKILL.md", key)]}),
        encoding="utf-8")
    monkeypatch.setattr(cr, "PROPOSALS_FILE", props)

    cr.cmd_classify()

    assert consulted == [("skills/arxiv/SKILL.md", "skills/discord/SKILL.md")], (
        "the pair never reached the matcher, so the skip proves nothing about it")
    assert calls["calls"] == [], "Stage 2 classified a pair it could not read"
    # #1119 changed this line, which used to read `== "pending"`. That assertion was
    # pinning the defect the item names: a proposal the matcher cannot read stayed
    # `pending`, and so re-entered every later run's bounded batch. Acceptance clause 1
    # — "ends the run with `status: "skipped-no-context"` written to the proposals file,
    # instead of staying `pending`" — says that behaviour is wrong, so updating it is
    # part of the change. The two asserts above still carry this test's original
    # subject, that the pair never reached the model, and are untouched.
    assert json.loads(props.read_text())["proposals"][0]["status"] == "skipped-no-context"


def test_stage2_classifies_a_skill_pair_whose_session_names_it_barely(cr, tmp_path,
                                                                     monkeypatch):
    """The payoff, across the same seam: the real rescued proposal — the
    `codebase-inspection` + `requesting-code-review` pair from session
    `20260905_151355_iv5174`, reproduced with the messages that session really
    holds — now reaches the model instead of being skipped. Before the needle
    derivation this asserted zero calls; the pair was proposed, weighty enough
    to classify, and silently dropped."""
    calls = _capturing_llm(monkeypatch, cr)
    key = "20260905_151355_iv5174"
    _session_file(tmp_path,
                  _asked("how should I review this diff?"),
                  _skills_read("codebase-inspection"),
                  _skills_read("requesting-code-review", call_id="call_2"),
                  _answered("both are relevant"),
                  key=key)
    monkeypatch.setattr(cr, "LLOYD_SESSIONS", tmp_path)
    props = tmp_path / "proposals.json"
    proposal = _needle_test_proposal(
        "skills/codebase-inspection/SKILL.md",
        "skills/requesting-code-review/SKILL.md", key)
    props.write_text(json.dumps({"watermark": {}, "stats": {},
                                 "proposals": [proposal]}), encoding="utf-8")
    monkeypatch.setattr(cr, "PROPOSALS_FILE", props)

    cr.cmd_classify()

    assert len(calls["calls"]) == 1, calls["calls"]
    body = calls["calls"][0]["body"]
    assert body["model"] == "fixture-model"
    assert "how should I review this diff?" in json.dumps(body), (
        "the window that reached the model was not the one around the hit")
    landed = json.loads(props.read_text())["proposals"][0]
    assert landed["classification_source"] == "llm"
    # the model answered "related-to"; the fold in parse_classification is what
    # puts the canonical spelling on the proposal (#1161 clause 3)
    assert landed["type"] == "related_to"


def test_stage2_posts_the_rescued_window_over_a_real_socket(cr, tmp_path, monkeypatch):
    """The same seam with nothing faked on it.

    Every other Stage-2 test here fakes `urlopen` at the call site, so the socket,
    the request line and the *resolved* endpoint were never actually crossed.
    Nothing on the HTTP path is faked below: `resolve_llm_target()` reads `model:`
    from the task file, resolves the alias through app.config, and
    `classify_relationship` posts to whatever it returns. The one thing redirected
    is the config *value* of `base_url`, pointed at a port this test is listening
    on — the resolution code and the client code are the production ones.

    For #1039 the assertion that matters is inside the request body: the window
    that a bare skill name rescued is what a real request carried to a real
    engine-shaped endpoint.
    """
    import http.server
    import threading
    from app import config as app_config

    received = {}

    class Responder(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            received["method"] = self.command
            received["path"] = self.path
            received["body"] = json.loads(self.rfile.read(length).decode("utf-8"))
            payload = json.dumps({"choices": [{"message": {"content": json.dumps(
                {"type": "related-to", "reason": "read together",
                 "confidence": 0.8})}}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, fmt, *args):
            pass  # the default handler logs every request to stderr

    server = http.server.HTTPServer(("127.0.0.1", 0), Responder)
    serve = threading.Thread(target=server.serve_forever, daemon=True)
    serve.start()
    key = "20260905_151355_iv5174"
    props = tmp_path / "proposals.json"
    try:
        monkeypatch.setattr(app_config, "_ALIAS_REWRITES_LOGGED", set(), raising=True)
        monkeypatch.setitem(app_config.MODEL_CONFIGS["primary"], "base_url",
                            f"http://127.0.0.1:{server.server_address[1]}")
        adir = tmp_path / "autonomy"
        _task_file(adir, "primary")
        _seed_autonomy_dir(monkeypatch, adir)

        _session_file(tmp_path,
                      _asked("how should I review this diff?"),
                      _skills_read("codebase-inspection"),
                      _skills_read("requesting-code-review", call_id="call_2"),
                      _answered("both are relevant"), key=key)
        monkeypatch.setattr(cr, "LLOYD_SESSIONS", tmp_path)
        props.write_text(json.dumps(
            {"watermark": {}, "stats": {}, "proposals": [
                _needle_test_proposal("skills/codebase-inspection/SKILL.md",
                                      "skills/requesting-code-review/SKILL.md", key)]}),
            encoding="utf-8")
        monkeypatch.setattr(cr, "PROPOSALS_FILE", props)

        cr.cmd_classify()
    finally:
        server.shutdown()
        server.server_close()
        serve.join(timeout=5)

    assert (received.get("method"), received.get("path")) == ("POST", "/v1/chat/completions"), received
    assert received["body"]["model"] == "primary", (
        "the body should name the alias the task file declared, resolved by "
        "app.config — not the module's fallback constant")
    assert "how should I review this diff?" in json.dumps(received["body"]), (
        "the window the bare-name needle rescued did not reach the wire")
    landed = json.loads(props.read_text())["proposals"][0]
    assert landed["classification_source"] == "llm"
    # the model answered "related-to"; the fold in parse_classification is what
    # puts the canonical spelling on the proposal (#1161 clause 3)
    assert landed["type"] == "related_to"


# ── #1119: a proposal with no prose is terminal, and terminal BEFORE the cap ──
#
# Stage 2 pruned only proposals whose evidence session file was GONE. On this box
# that condition catches nothing — every evidence session still exists — while the
# other way a proposal can be unclassifiable left it `pending`: the session exists,
# the pair is hit inside a `tool_calls` array, and the ±2-message window around the
# hit holds no non-empty user/assistant text, so `extract_conversation_context`
# returns `None` (the correct verdict) and `cmd_classify` printed a skip and moved
# on, writing no status. Measured live on 2026-09-22: 431 eligible, `Classified:
# 0/40` with all 40 batch slots reporting `no session context found`, and
# `--approve-strong` landing 0 edges. Each file-order run re-cut the same stuck
# head, so the drain was not slow, it was stopped.
#
# Each test below names the #1119 clause it pins.


def _read_call(doc: str, call_id: str) -> dict:
    """The assistant message a `Read` of `doc` leaves in an unattended session.

    The path appears ONLY inside `tool_calls[].function.arguments`, and `content`
    is empty — which is precisely why the matcher finds a hit here (it serialises
    the whole message) and then finds no prose to send. That a `None` from such a
    session is the no-prose verdict and not needle-matching blindness is pinned
    separately by `test_the_no_prose_fixture_is_hit_and_still_yields_no_window`;
    a needle regression returns `None` exactly as the no-prose case does, so the
    claim needs its own control and not this sentence.
    """
    return {"id": call_id, "role": "assistant", "content": [],
            "tool_calls": [{"id": call_id, "call_id": call_id, "type": "function",
                            "function": {"name": "Read",
                                         "arguments": json.dumps({"file_path": doc})}}]}


def _no_prose_session(dir_path: Path, source: str, target: str, key: str) -> Path:
    """A session that hits both docs and yields no conversation window.

    Shape copied from the item's measured case, session
    `20260912_082637_autotriage_63c5.json`: tool-call turns whose text blocks are
    empty, interleaved with `role: "tool"` results the matcher drops as tool-result
    noise. The doc paths appear only in the tool-call arguments.
    """
    return _session_file(
        dir_path,
        _read_call(source, "call_a"),
        _tool_says(f"contents of {source.rsplit('/', 1)[-1]}"),
        _read_call(target, "call_b"),
        _tool_says(f"contents of {target.rsplit('/', 1)[-1]}"),
        key=key,
    )


def test_the_no_prose_fixture_is_hit_and_still_yields_no_window(cr, tmp_path):
    """The control the rest of this section depends on: `None` from a prose-free
    session is the no-prose verdict, not a needle that stopped matching.

    A needle-matching regression returns `None` the same way a prose-free window
    does, and the prune writes the same terminal status for both, so every assertion
    below could stay green on a matcher that never found the pair. The two are told
    apart here on one fixture: prose reaches the window only if a hit registered, so
    adding one user and one assistant message to the SAME session shape must produce
    a window — and on a blind matcher that assert is the one that fails.
    """
    bare = _no_prose_session(tmp_path, "knowledge/ctl-a.md", "knowledge/ctl-b.md",
                             key="ctl_bare")
    assert cr.extract_conversation_context(
        bare, "knowledge/ctl-a.md", "knowledge/ctl-b.md") is None, (
        "the fixture is no longer prose-free, so the skipped-no-context tests below "
        "are not exercising the branch they name")

    hit = _session_file(
        tmp_path,
        _asked("why are these two always opened together?"),
        _read_call("knowledge/ctl-a.md", "call_a"),
        _tool_says("contents of ctl-a.md"),
        _read_call("knowledge/ctl-b.md", "call_b"),
        _tool_says("contents of ctl-b.md"),
        _answered("because they describe the same subsystem"),
        key="ctl_prose")
    window = cr.extract_conversation_context(hit, "knowledge/ctl-a.md",
                                             "knowledge/ctl-b.md")
    assert window and "same subsystem" in window, (
        "the needle did not register the pair inside tool_calls, so every `None` the "
        "#1119 tests assert would be matcher blindness, not a prose-free window")


def _classified_by_cr(monkeypatch, cr) -> list:
    """Record every `classify_relationship` call and answer it without the network.

    Clause 3 asks for the classification count "recorded from the
    `classify_relationship` call and not from printed output", so this is the
    counter the tests assert on. `resolve_llm_target` is pinned too: it reads live
    config and the `secondary_enabled` switch, which is not this item's subject.
    """
    attempts = []

    def fake_classify(source, target, context, endpoint=None, model=None):
        attempts.append({"source": source, "target": target, "context": context})
        return {"type": "related-to", "reason": "read together", "confidence": 0.8}

    monkeypatch.setattr(cr, "classify_relationship", fake_classify)
    monkeypatch.setattr(cr, "resolve_llm_target",
                        lambda: ("http://127.0.0.1:1/v1/chat/completions", "fixture-model"))
    return attempts


def _stage2_props(tmp_path, proposals):
    """Write `proposals` to a fixture proposals file and return its path.

    The caller points the module at it (`PROPOSALS_FILE`, and `LLOYD_SESSIONS` at the
    same `tmp_path` holding the session files) so nothing here touches the live
    proposals pool.
    """
    props = tmp_path / "proposals.json"
    props.write_text(json.dumps({"watermark": {}, "stats": {},
                                 "proposals": proposals}), encoding="utf-8")
    return props


def test_a_proposal_with_no_prose_ends_skipped_no_context(cr, tmp_path, monkeypatch):
    """Clause 1: the session file EXISTS, the matcher returns None, and the run must
    leave `status: "skipped-no-context"` in the proposals file instead of `pending`.

    This also covers the save half, which the old code could lose: every proposal in
    this fixture is pruned, so Stage 2 takes its early-return path and never reaches
    the loop's `save_proposals`. A terminal status that is never written is not
    terminal.
    """
    _no_prose_session(tmp_path, "knowledge/attended-a.md", "knowledge/attended-b.md",
                      key="no_ctx_c1")
    monkeypatch.setattr(cr, "LLOYD_SESSIONS", tmp_path)
    props = _stage2_props(tmp_path, [
        _needle_test_proposal("knowledge/attended-a.md", "knowledge/attended-b.md",
                              "no_ctx_c1")])
    monkeypatch.setattr(cr, "PROPOSALS_FILE", props)
    calls = _capturing_llm(monkeypatch, cr)

    cr.cmd_classify()

    saved = json.loads(props.read_text())["proposals"][0]
    assert saved["status"] == "skipped-no-context", saved
    assert saved["classification_source"] == "co-access", (
        "terminalising a proposal is not the same as classifying it — the source "
        "stays what proposed it")
    assert calls["calls"] == [], "the prune spent an LLM call on a proposal it cannot read"


def test_the_two_prune_causes_keep_two_distinct_statuses(cr, tmp_path, monkeypatch):
    """Clause 2: a session file that is GONE and a session file that is prose-free are
    different facts with different remedies, so they stay separable in the file.
    `skipped-no-session` keeps meaning exactly what it meant before: no evidence file
    on disk. The other one exists and was readable — it just holds no prose."""
    _no_prose_session(tmp_path, "knowledge/ctx-a.md", "knowledge/ctx-b.md",
                      key="no_ctx_c2")
    monkeypatch.setattr(cr, "LLOYD_SESSIONS", tmp_path)
    props = _stage2_props(tmp_path, [
        _needle_test_proposal("knowledge/gone-a.md", "knowledge/gone-b.md",
                              "session_never_written"),
        _needle_test_proposal("knowledge/ctx-a.md", "knowledge/ctx-b.md", "no_ctx_c2"),
    ])
    monkeypatch.setattr(cr, "PROPOSALS_FILE", props)
    _classified_by_cr(monkeypatch, cr)

    cr.cmd_classify()

    by_pair = {p["source"]: p for p in json.loads(props.read_text())["proposals"]}
    # Each cause pinned to its own value; the two literals differ, so pinning both
    # also pins that the causes did not collapse into one status.
    assert by_pair["knowledge/gone-a.md"]["status"] == "skipped-no-session", by_pair
    assert by_pair["knowledge/ctx-a.md"]["status"] == "skipped-no-context", by_pair


def test_the_prune_runs_before_the_batch_cap_is_cut(cr, tmp_path, monkeypatch):
    """Clause 3: three no-context proposals sit at the HEAD of file order and the cap
    is 2, so a prune that ran after the slice would classify nothing at all.

    Pre-fix this fixture is exactly the stuck box: `candidates[:2]` = two proposals
    that both skip, so `attempts` is empty and the classifiable fourth never gets a
    slot in this run or any later one. Post-fix the three terminal ones leave the pool
    first, the cap sees one eligible proposal, and exactly one classification is
    attempted. Counted from the `classify_relationship` call, not from stdout.
    """
    for i in (1, 2, 3):
        _no_prose_session(tmp_path, f"knowledge/dead-{i}a.md", f"knowledge/dead-{i}b.md",
                          key=f"no_ctx_c3_{i}")
    _session_file(tmp_path,
                  _asked("why are these two notes always opened together?"),
                  _read_call("knowledge/live-a.md", "call_a"),
                  _tool_says("note a"),
                  _read_call("knowledge/live-b.md", "call_b"),
                  _answered("they describe the same subsystem"),
                  key="ctx_c3_live")
    monkeypatch.setattr(cr, "LLOYD_SESSIONS", tmp_path)
    monkeypatch.setattr(cr, "MAX_CLASSIFY_PER_RUN", 2)
    props = _stage2_props(tmp_path, [
        _needle_test_proposal(f"knowledge/dead-{i}a.md", f"knowledge/dead-{i}b.md",
                              f"no_ctx_c3_{i}")
        for i in (1, 2, 3)
    ] + [
        _needle_test_proposal("knowledge/live-a.md", "knowledge/live-b.md", "ctx_c3_live")
    ])
    monkeypatch.setattr(cr, "PROPOSALS_FILE", props)
    attempts = _classified_by_cr(monkeypatch, cr)

    cr.cmd_classify()

    assert [a["source"] for a in attempts] == ["knowledge/live-a.md"], (
        f"expected exactly one classification attempt from the live proposal, "
        f"got {attempts}")
    assert "same subsystem" in attempts[0]["context"], (
        "the window carried to the classifier was not the one around the co-access")
    saved = {p["source"]: p for p in json.loads(props.read_text())["proposals"]}
    for i in (1, 2, 3):
        assert saved[f"knowledge/dead-{i}a.md"]["status"] == "skipped-no-context"
    assert saved["knowledge/live-a.md"]["classification_source"] == "llm"


def test_the_prune_leaves_untouched_what_stage2_never_considers(cr, tmp_path,
                                                                monkeypatch):
    """Clause 4: every proposal here holds a session with no prose, so a prune that
    over-reached would terminalise all four. Only the one Stage 2 would have put in a
    batch — `pending`, `co-access`, weight above `LLM_CLASSIFY_THRESHOLD` — changes."""
    cases = {
        "approved": ("knowledge/appr-a.md", "knowledge/appr-b.md"),
        "below-threshold": ("knowledge/low-a.md", "knowledge/low-b.md"),
        "already-llm": ("knowledge/llm-a.md", "knowledge/llm-b.md"),
        "eligible": ("knowledge/elig-a.md", "knowledge/elig-b.md"),
    }
    proposals = []
    for i, (label, (src, tgt)) in enumerate(cases.items(), start=1):
        key = f"no_ctx_c4_{i}"
        _no_prose_session(tmp_path, src, tgt, key=key)
        p = _needle_test_proposal(src, tgt, key)
        if label == "approved":
            p["status"] = "approved"
        elif label == "below-threshold":
            p["evidence"]["aggregate_weight"] = cr.LLM_CLASSIFY_THRESHOLD / 2
        elif label == "already-llm":
            p["classification_source"] = "llm"
        proposals.append(p)

    monkeypatch.setattr(cr, "LLOYD_SESSIONS", tmp_path)
    props = _stage2_props(tmp_path, proposals)
    monkeypatch.setattr(cr, "PROPOSALS_FILE", props)
    before = json.loads(props.read_text())["proposals"]
    attempts = _classified_by_cr(monkeypatch, cr)

    cr.cmd_classify()

    after = {p["source"]: p for p in json.loads(props.read_text())["proposals"]}
    assert [a["source"] for a in attempts] == [], (
        "Stage 2 classified something outside its own candidate filter")
    for label, (src, _tgt) in cases.items():
        if label == "eligible":
            continue
        got, was = after[src], next(b for b in before if b["source"] == src)
        assert got["status"] == was["status"], (f"{label}: {was['status']} -> {got['status']}")
        assert got["classification_source"] == was["classification_source"], label
        assert got["evidence"]["aggregate_weight"] == was["evidence"]["aggregate_weight"], label
    assert after["knowledge/elig-a.md"]["status"] == "skipped-no-context", (
        "the control proposal was not pruned, so the three asserts above prove nothing")


def test_the_run_output_names_both_prune_causes_with_counts(cr, tmp_path, monkeypatch,
                                                            capsys):
    """Clause 5: one line, both causes, each count bound to the status it belongs to —
    so a reader can tell no-session from no-context without re-running the probe."""
    _no_prose_session(tmp_path, "knowledge/p5-a.md", "knowledge/p5-b.md", key="no_ctx_c5_1")
    _no_prose_session(tmp_path, "knowledge/p5-c.md", "knowledge/p5-d.md", key="no_ctx_c5_2")
    monkeypatch.setattr(cr, "LLOYD_SESSIONS", tmp_path)
    props = _stage2_props(tmp_path, [
        _needle_test_proposal("knowledge/gone-c.md", "knowledge/gone-d.md",
                              "session_never_written"),
        _needle_test_proposal("knowledge/p5-a.md", "knowledge/p5-b.md", "no_ctx_c5_1"),
        _needle_test_proposal("knowledge/p5-c.md", "knowledge/p5-d.md", "no_ctx_c5_2"),
    ])
    monkeypatch.setattr(cr, "PROPOSALS_FILE", props)
    _classified_by_cr(monkeypatch, cr)

    cr.cmd_classify()

    out = capsys.readouterr().out
    m = re.search(r"pruned (\d+) \D*skipped-no-session\) and (\d+) \D*"
                  r"skipped-no-context\)", out)
    assert m, f"no line binding each count to its cause:\n{out}"
    assert m.groups() == ("1", "2"), (
        f"expected 1 pruned for no-session and 2 for no-context, got {m.groups()}:\n{out}")


# ── #1364 clauses 1-4: a proposal the floor refused has to say so ────────────
#
# `auto_approve_strong` is the only writer of `status: "approved"` in this
# pipeline and there is no review route at any layer, so a classified proposal
# under the floor is terminal, not deferred. Measured 2026-09-22 over the live
# proposals file: 200 proposals have ever been classified, 61 cleared 0.85 and
# 139 (69.5 %) did not — and all 139 stayed plain `status: "pending"`, byte
# indistinguishable from the proposals Stage 2 has never touched. Each test
# below pins one clause of #1364.

def _classified_proposal(cr, **over):
    """An aged proposal Stage 2 actually scored: `classification_source: llm`,
    so the auto-approve floor is what adjudicated it. `_aged_proposal` carries
    no classification source on purpose — that is the never-classified pool this
    mark must stay distinguishable from."""
    return _aged_proposal(cr, classification_source="llm", **over)


def _conversation_triples(store):
    return {(r["source"], r["target"], r["type"])
            for r in store.conn.execute(
                "select source, target, type from edges where origin='conversation'")}


def test_a_below_floor_classified_proposal_names_the_floor_it_missed(cr):
    """Clause 1: the refused row gains a field saying which gate refused it and
    keeps `status: pending`, because the mark records a dead end rather than
    inventing a review — and a later floor change has to re-admit the row with
    no other edit."""
    refused = _classified_proposal(cr, confidence=0.84)
    admitted = _classified_proposal(cr, target="knowledge/c.md", confidence=0.95)
    assert cr.auto_approve_strong([refused, admitted]) == 1

    assert refused["status"] == "pending", (
        "the floor refuses this row; giving it a new status would be the "
        "floor-lowering decision #1364 leaves to a person")
    assert "accepted_by" not in refused and "auto_acceptance" not in refused, refused
    mark = refused[cr.AWAITING_REVIEW_FIELD]
    assert mark == cr.awaiting_review_marker(
        cr.DEFAULT_AUTO_APPROVE_THRESHOLD), mark
    assert "0.85" in mark, f"the field must name the floor the row missed: {mark}"
    assert cr.AWAITING_REVIEW_FIELD not in admitted, admitted

    # Still pending, so a lower floor re-admits it — and the stale mark goes.
    assert cr.auto_approve_strong([refused, admitted], threshold=0.80) == 1
    assert refused["status"] == "approved", refused
    assert refused["accepted_by"] == cr.AUTO_ACCEPTED_BY, refused
    assert cr.AWAITING_REVIEW_FIELD not in refused, refused


def test_the_mark_names_the_floor_that_was_actually_applied(cr):
    """Clause 1's derivation half, mirroring `test_the_marker_names_the_threshold_that_admitted_this_edge`:
    the number in the field is the one this call gated against, so a row never
    quotes a floor that is no longer the one in use."""
    props = [_classified_proposal(cr, confidence=0.90)]
    assert cr.auto_approve_strong(props, threshold=0.92) == 0
    mark = props[0][cr.AWAITING_REVIEW_FIELD]
    assert mark == cr.awaiting_review_marker(0.92), mark
    assert "0.92" in mark and "0.85" not in mark, mark


def test_a_proposal_stage2_never_scored_gets_no_mark(cr):
    """Clause 1's discriminating half, and #773's lesson re-applied: a field on
    every pending row distinguishes nothing. `classification_source: co-access`
    is the pool a below-floor row now has to be told apart from."""
    scored_by_stage1 = _aged_proposal(cr, classification_source="co-access",
                                      confidence=0.4)
    untouched = _aged_proposal(cr, target="knowledge/c.md", confidence=0.4)
    assert cr.auto_approve_strong([scored_by_stage1, untouched]) == 0
    for p in (scored_by_stage1, untouched):
        assert p["status"] == "pending", p
        assert cr.AWAITING_REVIEW_FIELD not in p, (
            f"the mark landed on a row Stage 2 never classified: {p}")


def test_stats_prints_the_below_floor_pool_beside_the_auto_approved_count(
        cr, tmp_path, monkeypatch, capsys):
    """Clause 2: one line, both numbers, so a run that classified rows into a
    dead end cannot read as a productive one. Before this, `--stats` printed
    `By status: {'pending': N}` and nothing said how many of those N were
    already terminal. The never-classified row is in the fixture and must NOT be
    counted, or the count would report the whole pending pool."""
    proposals = [
        _classified_proposal(cr, confidence=0.95),
        _classified_proposal(cr, target="knowledge/c.md", confidence=0.90),
        _classified_proposal(cr, source="knowledge/b.md",
                             target="knowledge/c.md", confidence=0.84),
        _classified_proposal(cr, source="knowledge/c.md",
                             target="knowledge/a.md", confidence=0.62),
        # Pending, below the floor, but Stage 2 never scored it: not this count.
        _aged_proposal(cr, source="knowledge/b.md", target="knowledge/a.md",
                       confidence=0.55),
    ]
    assert cr.auto_approve_strong(proposals) == 2
    monkeypatch.setattr(cr, "PROPOSALS_FILE", _stage2_props(tmp_path, proposals))

    cr.cmd_stats()

    out = capsys.readouterr().out
    m = re.search(r"^Auto-approve floor (\S+): auto-approved (\d+) \| (\d+) "
                  r"LLM-classified below the floor.*$", out, re.M)
    assert m, f"no line printing both counts:\n{out}"
    assert m.groups() == ("0.85", "2", "2"), (
        f"expected floor 0.85, 2 auto-approved and 2 below-floor (not the 3 "
        f"pending rows), got {m.groups()}:\n{out}")


def test_the_cli_stats_output_carries_both_counts_end_to_end(tmp_path):
    """The seam #51 actually crosses: the skill runs this script as a
    subprocess and reports what it prints, so the count has to survive argparse
    and the child's own `LLOYD_DATA` resolution, not just an in-process call."""
    props = [
        _classified_proposal_from_file(confidence=0.95),
        _classified_proposal_from_file(target="knowledge/c.md", confidence=0.84),
    ]
    data_root = tmp_path / "data"
    (data_root / "_pipeline").mkdir(parents=True)
    (data_root / "_pipeline" / "conversation-relation-proposals.json").write_text(
        json.dumps({"watermark": {}, "stats": {}, "proposals": props}),
        encoding="utf-8")
    env = dict(os.environ, LLOYD_DATA=str(data_root))

    r = subprocess.run([sys.executable, str(SCRIPT), "--stats"], env=env, cwd=ROOT,
                       capture_output=True, text=True, timeout=120)

    assert r.returncode == 0, r.stderr
    m = re.search(r"^Auto-approve floor (\S+): auto-approved (\d+) \| (\d+) "
                  r"LLM-classified below the floor.*$", r.stdout, re.M)
    assert m, f"the --stats child printed no acceptance line:\n{r.stdout}"
    assert m.groups() == ("0.85", "0", "1"), (
        f"this child saw no approved row and one below-floor llm row; the "
        f"approve stage never ran here, so auto-approved must be 0, got "
        f"{m.groups()}:\n{r.stdout}")


def _classified_proposal_from_file(**over):
    """`_aged_proposal` needs a loaded module for its `proposed_at` timestamp, so
    the subprocess fixture writes the ISO stamp itself. Fixed date, three days
    back of the corpus it is modelled on, and the approve stage is not run in
    that child anyway."""
    p = {"source": "knowledge/a.md", "target": "knowledge/b.md",
         "status": "pending", "type": "related-to", "confidence": 0.95,
         "reason": "read together in one session",
         "classification_source": "llm",
         "evidence": {"sessions": ["20260910_010203_abc"], "aggregate_weight": 1.0},
         "proposed_at": "2026-09-10T01:01:01+00:00"}
    p.update(over)
    return p


def test_the_approve_run_persists_the_mark_and_changes_no_landing(tmp_path):
    """The seam between the two commands #51 runs: `--approve-strong` marks the
    refused row, saves the file, and lands only what the floor admitted. The
    mark has to be readable in the JSON the NEXT run loads — an in-memory field
    that never reaches disk distinguishes nothing."""
    kg = tmp_path / "kg.sqlite"
    kg_store.KGStore(kg).close()          # provision the store the child writes to
    facts = tmp_path / "facts"
    facts.mkdir()
    data_root = tmp_path / "data"
    (data_root / "_pipeline").mkdir(parents=True)
    props_file = (data_root / "_pipeline"
                  / "conversation-relation-proposals.json")
    props_file.write_text(json.dumps({"watermark": {}, "stats": {}, "proposals": [
        _classified_proposal_from_file(confidence=0.95),
        _classified_proposal_from_file(target="knowledge/c.md", confidence=0.84),
    ]}), encoding="utf-8")
    env = dict(os.environ, LLOYD_DATA=str(data_root), LLOYD_KG_DB=str(kg),
               LLOYD_FACTS_ROOT=str(facts))

    r = subprocess.run([sys.executable, str(SCRIPT), "--approve-strong"], env=env,
                       cwd=ROOT, capture_output=True, text=True, timeout=180)

    assert r.returncode == 0, r.stderr
    saved = json.loads(props_file.read_text())["proposals"]
    by_pair = {(p["source"], p["target"]): p for p in saved}
    refused = by_pair[("knowledge/a.md", "knowledge/c.md")]
    admitted = by_pair[("knowledge/a.md", "knowledge/b.md")]
    assert refused["status"] == "pending", refused
    assert "0.85" in refused["awaiting_review"], refused
    assert refused.get("edge_id") is None, refused
    assert admitted["status"] == "approved", admitted
    assert admitted.get("edge_id"), admitted
    assert "awaiting_review" not in admitted, admitted
    m = re.search(r"auto-approved (\d+) \| (\d+) LLM-classified below the floor",
                  r.stdout)
    assert m and m.groups() == ("1", "1"), (
        f"the approve run's own report must name both counts, got:\n{r.stdout}")


def test_the_child_process_lands_the_admitted_pair_underscored(tmp_path):
    """The one process boundary this change actually crosses: autonomy task #51
    runs `conversation_relations.py --approve-strong` as a subprocess, so the
    spelling that matters is the one the CHILD wrote into the sqlite file, not the
    one the parent's in-process calls produce. The fixture proposal carries the
    legacy `related-to` (the shape a pre-#1161 proposals file still holds), so this
    is the fold working end to end: argparse in, SQLite out.

    Reading the file back rather than the child's stdout is the point — an edge
    that printed the canonical name while persisting the hyphen would pass any
    stdout-only check, and this is the seam where the 91 `related-to` rows were
    originally written.
    """
    kg = tmp_path / "kg.sqlite"
    kg_store.KGStore(kg).close()          # provision the store the child writes to
    facts = tmp_path / "facts"
    facts.mkdir()
    data_root = tmp_path / "data"
    (data_root / "_pipeline").mkdir(parents=True)
    (data_root / "_pipeline" / "conversation-relation-proposals.json").write_text(
        json.dumps({"watermark": {}, "stats": {}, "proposals": [
            _classified_proposal_from_file(confidence=0.95)]}), encoding="utf-8")
    env = dict(os.environ, LLOYD_DATA=str(data_root), LLOYD_KG_DB=str(kg),
               LLOYD_FACTS_ROOT=str(facts))

    r = subprocess.run([sys.executable, str(SCRIPT), "--approve-strong"], env=env,
                       cwd=ROOT, capture_output=True, text=True, timeout=180)

    assert r.returncode == 0, r.stderr
    child = kg_store.KGStore(kg)
    try:
        landed = child.edges.active(source="knowledge/a.md",
                                    target="knowledge/b.md")
        assert [e["type"] for e in landed] == ["related_to"], (
            f"the child stored {landed!r} for the admitted pair; its proposal was "
            "typed the legacy `related-to`, so the row that survives the process "
            "boundary is the whole of clause 3")
        assert not [e["type"] for e in child.edges.active() if "-" in e["type"]], (
            "the child wrote an edge type containing a hyphen")
    finally:
        child.close()


def test_a_proposal_classified_at_0_84_is_still_refused_the_edge(store, cr):
    """Clause 3: the visibility field must not become a back door. 0.84 is the
    real maximum of the 139-row pool, and #773's 09-11/09-12 notes push the
    floor the OTHER way because the 0.95 band is full of queue-scan artifacts,
    so the gate has to keep refusing exactly what it refused before."""
    props = [_classified_proposal(cr, confidence=0.84)]
    assert cr.auto_approve_strong(props) == 0
    p = props[0]
    assert p["status"] == "pending" and "accepted_by" not in p \
        and "auto_acceptance" not in p, p
    assert p[cr.AWAITING_REVIEW_FIELD] == cr.awaiting_review_marker(
        cr.DEFAULT_AUTO_APPROVE_THRESHOLD), p
    assert cr.land_approved_edges(props) == 0
    assert _conversation_triples(store) == set(), "a below-floor row landed an edge"
    assert p.get("edge_id") is None, p


def test_marking_the_band_changes_no_landing_decision(store, cr, tmp_path):
    """Clause 4: the same mixed pool landed once with the marks present and
    once with them stripped has to produce identical edges. The field reports on
    the pool; it is never an input to the decision."""
    def pool():
        return [
            _classified_proposal(cr, confidence=0.95),
            _classified_proposal(cr, source="knowledge/b.md",
                                 target="knowledge/c.md", confidence=0.84),
            _classified_proposal(cr, source="knowledge/c.md",
                                 target="knowledge/a.md", confidence=0.5),
            # Above 0.5 and below the floor, but never classified: pending either way.
            _aged_proposal(cr, source="knowledge/b.md", target="knowledge/a.md",
                           confidence=0.7),
        ]

    marked = pool()
    assert cr.auto_approve_strong(marked) == 1
    assert sum(cr.AWAITING_REVIEW_FIELD in p for p in marked) == 2, (
        f"both below-floor llm rows should carry the mark, so the comparison "
        f"below has something to compare: {marked}")
    # Copied BEFORE landing: after it the rows would also carry `edge_id`, and
    # the second pass would skip them and land nothing.
    unmarked = copy.deepcopy(marked)
    for p in unmarked:
        p.pop(cr.AWAITING_REVIEW_FIELD, None)
    assert not any(cr.AWAITING_REVIEW_FIELD in p for p in unmarked), unmarked
    assert cr.land_approved_edges(marked) == 1
    landed_marked = _conversation_triples(store)

    kg_store.reset()
    second = kg_store.configure(tmp_path / "kg-second.sqlite")
    assert cr.land_approved_edges(unmarked) == 1

    assert landed_marked == _conversation_triples(second) == {
        ("knowledge/a.md", "knowledge/b.md", "related_to")}, (
        f"marked pool landed {landed_marked}, unmarked landed "
        f"{_conversation_triples(second)}")


# ── #1161 clause 3: what the linker emits reaches the store in one spelling ───
#
# This script declared a wholly hyphenated 10-type vocabulary and persisted it
# verbatim, so every conversation edge arrived in the one spelling nothing else
# in the store used: `related-to` 91 rows beside `related_to` 5,615, weighted at
# retrieval's 0.3 default and invisible to a `direction="in"` walk for
# `depends-on` not being in DIRECTIONAL_EDGE_TYPES. The vocabulary and the
# prompt are canonical now; the store's fold is the backstop that catches a
# legacy proposals file, which is why the first test below feeds one in.

def test_a_legacy_hyphenated_proposal_lands_one_underscored_edge(store, cr):
    """Proposals already on disk carry `related-to`. Landing one must produce a
    `related_to` edge and not a second row under the old spelling."""
    props = [{"source": "knowledge/a.md", "target": "knowledge/b.md",
              "status": "approved", "type": "related-to", "confidence": 0.9,
              "evidence": {"sessions": ["20260910_010203_abc"]}}]
    assert cr.land_approved_edges(props) == 1
    landed = store.edges.find_active("knowledge/a.md", "knowledge/b.md", "related_to")
    assert landed is not None, "the folded type is what must be active"
    assert store.edges.find_active("knowledge/a.md", "knowledge/b.md", "related-to") is None
    assert store.edges.count() == 1, "one relation must not land as two active rows"


def test_an_unclassified_approved_proposal_lands_a_hyphen_free_type(store, cr):
    """An approved proposal with no `type` at all lands the landing default, which
    today is `co_accessed`. Two assertions with two jobs: the name pins that the
    default is an underscored one (`co_accessed` carries an underscore precisely
    because it is a store-spelling name, not a frontmatter one), and the hyphen
    scan is the property clause 3 actually asks for, so a future default in the
    old spelling fails here rather than only there."""
    props = [{"source": "knowledge/a.md", "target": "knowledge/b.md",
              "status": "approved", "confidence": 0.9,
              "evidence": {"sessions": ["20260910_010203_abc"]}}]
    assert cr.land_approved_edges(props) == 1
    types = [e["type"] for e in store.edges.active()]
    assert types == ["co_accessed"], types
    assert not [t for t in types if "-" in t], types


def test_the_declared_vocabulary_and_the_stage2_prompt_are_canonical(cr):
    """The vocabulary the parser validates against and the prompt that asks the
    model for a type are the two places the old spelling was written down. If
    either drifts back, the store's fold silently hides it in the data again."""
    assert cr.VALID_RELATION_TYPES == {
        "implements", "designed_by", "supersedes", "superseded_by",
        "depends_on", "required_by", "derived_from", "produces",
        "related_to", "conflicts_with"}
    assert not [t for t in cr.VALID_RELATION_TYPES if "-" in t]
    assert cr.DEFAULT_RELATION_TYPE == "related_to"
    for legacy in ("related-to", "depends-on", "conflicts-with", "derived-from"):
        assert legacy not in cr.CLASSIFY_PROMPT, legacy
    for canonical in ("related_to", "depends_on", "conflicts_with", "derived_from"):
        assert canonical in cr.CLASSIFY_PROMPT, canonical


def test_a_stage2_answer_in_the_legacy_spelling_is_folded_not_defaulted(cr):
    """A model that replies `depends-on` means `depends_on`. Before the fold that
    answer was out-of-vocabulary, so the parser threw the classifier's verdict
    away and substituted the `related-to` default — the relation was silently
    lost rather than misspelled. The socket path over this parser is
    `test_stage2_posts_the_rescued_window_over_a_real_socket`."""
    out = cr.parse_classification(json.dumps(
        {"type": "depends-on", "reason": "a needs b", "confidence": 0.9}))
    assert out["type"] == "depends_on", out
    # garbage still falls back to the declared default, not to a hyphenated name
    junk = cr.parse_classification(json.dumps(
        {"type": "adjacent-ish", "reason": "vibes", "confidence": 0.9}))
    assert junk["type"] == cr.DEFAULT_RELATION_TYPE, junk


def test_the_pre_classification_default_carries_no_hyphen(cr, vault, tmp_path, monkeypatch):
    """Stage 1 writes proposals with a placeholder type before Stage 2 runs; that
    placeholder was `related-to`."""
    traj = tmp_path / "trajectories"
    _write_traj(traj, "2026-09-11", [
        _entry([_tool("Read", 1, {"file_path": "~/obsidian/knowledge/a.md"}),
                _tool("Edit", 2, {"file_path": "~/obsidian/knowledge/b.md"})],
               session_key="20260911_010101_aaa", date="2026-09-11")])
    props = tmp_path / "proposals.json"
    monkeypatch.setattr(cr, "TRAJECTORY_DIR", traj)
    monkeypatch.setattr(cr, "PROPOSALS_FILE", props)

    cr.cmd_incremental()
    written = json.loads(props.read_text())["proposals"]
    assert written, "Stage 1 should have proposed the pair"
    assert [p["type"] for p in written] == ["related_to"], written


# ── #1664 clause 4: `--approve-strong` reads the store back ──────────────────

def _approve_world(cr, tmp_path, monkeypatch, proposals):
    """Point the approve run at a fixture proposals file and no relations index.

    `RELATIONS_INDEX` is deduplicated against before anything is approved, and it
    is read from the live pipeline directory; leaving it pointed there would let
    whatever the real index happens to hold decide whether this run had a
    proposal to land.
    """
    props = tmp_path / "proposals.json"
    props.write_text(json.dumps({"watermark": {}, "stats": {},
                                 "proposals": proposals}), encoding="utf-8")
    monkeypatch.setattr(cr, "PROPOSALS_FILE", props)
    monkeypatch.setattr(cr, "RELATIONS_INDEX", tmp_path / "no-relations-index.json")
    return props


def test_approve_reports_the_store_conversation_edge_total_beside_the_landing_count(
        store, cr, tmp_path, monkeypatch, capsys):
    """Clause 4 of #1664: the report said what the run inserted, never what the
    store holds, so a run that landed nothing printed the same line whether the
    graph this job builds was sitting in the store or had been replaced.

    `land_approved_edges` skips every proposal that already carries an `edge_id`,
    which is every proposal once it has landed, so a lost edge cannot be
    re-created by a later run. That is what makes the read-back the only signal
    that can see the loss at all.
    """
    _approve_world(cr, tmp_path, monkeypatch,
                   [_aged_proposal(cr, source="knowledge/a.md",
                                      target="knowledge/b.md")])

    cr.cmd_approve()
    out = capsys.readouterr().out
    assert "Edges landed in the store: 1" in out, out
    assert "Conversation edges in the store: 1" in out, out

    # The loss channel: a rebuild `swap` promotes the tree rebuilt before this
    # row landed, and the row is not in it. The proposal now carries `edge_id`,
    # so the next run has nothing to land and prints its usual zero.
    store.conn.execute("DELETE FROM edges WHERE origin='conversation'")
    store.conn.commit()
    cr.cmd_approve()
    lost = capsys.readouterr().out
    assert "Edges landed in the store: 0" in lost, lost
    assert "Conversation edges in the store: 0" in lost, lost

    # And the same run on a store that still holds the row: an identical landing
    # count, a different total. Without the second number these two runs are one
    # report, which is how a destroyed set stayed invisible (#1584).
    store.edges.add({"source": "knowledge/a.md", "target": "knowledge/b.md",
                     "type": "related_to", "provenance": "INFERRED"},
                    origin="conversation")
    cr.cmd_approve()
    quiet = capsys.readouterr().out
    assert "Edges landed in the store: 0" in quiet, quiet
    assert "Conversation edges in the store: 1" in quiet, quiet


def test_approve_calls_the_store_unreadable_instead_of_zero_edges(
        store, cr, tmp_path, monkeypatch, capsys):
    """Clause 4's failure mode: printing `0` for a store this run could not open
    would be exactly the healthy-looking empty report the read-back exists to
    tell apart, so an unreachable store has to say it is unknown."""
    import app.kg_store as kgs
    _approve_world(cr, tmp_path, monkeypatch, [])

    def unavailable():
        raise kgs.StoreUnavailable("kg.sqlite is not provisioned")

    monkeypatch.setattr(kgs, "store", unavailable)
    assert cr.count_store_conversation_edges() is None

    cr.cmd_approve()
    out = capsys.readouterr().out
    assert "Conversation edges in the store: UNKNOWN" in out, out
    assert "Conversation edges in the store: 0" not in out, out


# ---------------------------------------------------------------------------
# #1653 — the 0.70-0.84 band, admitted by rank and expirable
# ---------------------------------------------------------------------------
#
# `auto_approve_strong` had one gate: `DEFAULT_AUTO_APPROVE_THRESHOLD = 0.85`. A
# scored row under it got an `awaiting_review` stamp and stayed `pending`
# forever, because the review that stamp names does not exist and nobody is
# going to staff one. The ruling this section implements (#1653): let the band
# in as INFERRED edges that expire on their own, behind a flag that is off by
# default, and keep them only if the recall eval says they cost nothing.
#
# Two properties the tests below hold hardest:
#   * `confidence` is an ordering, not a probability, so admission is BY RANK
#     under a cap. Measured 2026-09-27 across the live proposals file, the 22
#     dead-end rows sit in exactly two modes, 11 @ 0.53 and 11 @ 0.80 — a fixed
#     0.70 floor would admit half the pool and call that a policy.
#   * A band edge must be enumerable apart from a floor edge from the row alone
#     (`accepted_by: auto_band` + `band_admission`), because the A/B has to be
#     able to ask which gate landed what.

def _band_pool(cr, confidences: list[float]) -> list[dict]:
    """Aged, LLM-scored `pending` rows at the given confidences, all distinct
    pairs so the store cannot merge them and hide a rank decision."""
    pool = []
    for i, conf in enumerate(confidences):
        pool.append(_classified_proposal(
            cr, source=f"knowledge/band-{i}.md", target=f"knowledge/partner-{i}.md",
            confidence=conf))
    return pool


def test_the_band_flag_off_leaves_a_080_row_pending_and_the_line_unchanged(cr):
    """Clause 1 (flag off, the default): a 0.80 scored row is untouched — same
    `status: pending`, same `awaiting_review` mark #1364 gave it — and
    `format_acceptance_band` prints the #1364 sentence with nothing appended,
    because this file holds no band row. A file that does hold one grows the
    suffix whatever the flag says; the next node pins that (#1957)."""
    row = _classified_proposal(cr, confidence=0.80)
    proposals = [row]

    assert cr.auto_approve_strong(proposals) == 0, "the default admits no band row"
    assert row["status"] == "pending"
    assert row["awaiting_review"] == \
        "below_auto_approve_floor@0.85, no review route exists"
    assert "band_admission" not in row and "accepted_by" not in row

    line = cr.format_acceptance_band(proposals)
    assert line == ("Auto-approve floor 0.85: auto-approved 0 "
                    "| 1 LLM-classified below the floor, awaiting a review that "
                    "does not exist"), line


def test_a_band_row_already_in_the_file_prints_its_suffix_with_the_flag_off(cr):
    """#1957, production's file state: the proposals file still holds the rows the
    one band-enabled night admitted, so a floor-only run prints the band suffix
    too. The tally is cumulative over the file — `format_acceptance_band` never
    sees the flag — which is why the suffix cannot be read as "the band ran
    tonight" (`run_51_20260930_060028` printed it under a flag-off heading). The
    node above keeps the unchanged-line case, for a file holding no band row."""
    admitted = _classified_proposal(cr, source="knowledge/band-old.md",
                                    target="knowledge/partner-old.md",
                                    confidence=0.80)
    admitted["status"] = "approved"
    admitted["accepted_by"] = cr.BAND_ACCEPTED_BY
    pending = _classified_proposal(cr, confidence=0.80)
    proposals = [admitted, pending]

    assert cr.auto_approve_strong(proposals) == 0, "flag off: tonight admits nothing"
    assert pending["status"] == "pending"

    line = cr.format_acceptance_band(proposals)
    assert line == ("Auto-approve floor 0.85: auto-approved 0 "
                    "| 1 LLM-classified below the floor, awaiting a review that "
                    "does not exist "
                    "| 1 admitted by the 0.7-0.85 band (rank-capped, expiring)"), line


def test_the_band_admits_by_rank_under_the_cap_and_leaves_the_floor_alone(cr):
    """Clause 2 (flag on): admission is the top `band_cap` rows by confidence.

    The fixture is the live shape: rows at 0.80 and rows at 0.53 (the two modes
    measured 2026-09-27), plus one row above the floor so the >= 0.85 path is
    seen running at the same time. The cap is 2, so exactly the two highest
    in-band rows flip; the 0.53 rows keep their dead-end mark, and
    `DEFAULT_AUTO_APPROVE_THRESHOLD` is still 0.85 — the band did not move the
    floor it sits under.
    """
    assert cr.DEFAULT_AUTO_APPROVE_THRESHOLD == 0.85
    pool = _band_pool(cr, [0.80, 0.80, 0.53, 0.53]) + [
        _classified_proposal(cr, source="knowledge/strong.md",
                             target="knowledge/partner-strong.md", confidence=0.95)]

    approved = cr.auto_approve_strong(pool, band=True, band_cap=2)

    in_band = [p for p in pool if 0.70 <= p["confidence"] < 0.85]
    assert len(in_band) == 2 and all(p["status"] == "approved" for p in in_band), in_band
    assert all("awaiting_review" not in p for p in in_band), (
        "an admitted row must not keep saying it waits for a review")
    below = [p for p in pool if p["confidence"] == 0.53]
    assert all(p["status"] == "pending" and p["awaiting_review"] for p in below), (
        "0.53 is under the band floor: it stays the dead end it was, marked")
    strong = [p for p in pool if p["confidence"] == 0.95][0]
    assert strong["status"] == "approved" and strong["accepted_by"] == cr.AUTO_ACCEPTED_BY
    assert approved == 3, "2 band rows plus the 1 above the floor"

    # The two gates are counted separately in the run's own report line, because
    # a band-enabled night must not read as a floor night: the 0.53 rows still
    # sit below the floor, and the 2 admitted rows are not `auto_approved`.
    line = cr.format_acceptance_band(pool)
    assert line.startswith("Auto-approve floor 0.85: auto-approved 1"), line
    assert "2 LLM-classified below the floor" in line, line
    assert "2 admitted by the 0.7-0.85 band (rank-capped, expiring)" in line, line


def test_the_band_cap_admits_the_highest_ranked_rows_when_the_pool_exceeds_it(cr):
    """Clause 2's rank half with the cap actually binding: 3 in-band rows at
    0.80 / 0.78 / 0.71 and a cap of 2 admits 0.80 and 0.78 and leaves 0.71
    pending. Rank, not the score, decided — the same two rows would be refused
    at a cap of 2 if their confidences were swapped with the 0.53 mode."""
    pool = _band_pool(cr, [0.80, 0.78, 0.71])

    cr.auto_approve_strong(pool, band=True, band_cap=2)

    admitted = sorted(p["confidence"] for p in pool if p["status"] == "approved")
    assert admitted == [0.78, 0.80], pool
    refused = [p for p in pool if p["status"] == "pending"]
    assert len(refused) == 1 and refused[0]["confidence"] == 0.71, refused
    assert refused[0]["awaiting_review"], "the refused row keeps naming its gate"


def test_a_band_admitted_row_names_the_band_as_its_admitting_gate(cr):
    """Clause 3: from the row alone, without the store, you can tell which gate
    admitted it. A band row carries `accepted_by: auto_band` and a
    `band_admission` marker quoting 0.7-0.85 and the age; a floor row carries
    `accepted_by: auto` and `auto_acceptance`. The two values are what make the
    edge sets enumerable apart for the recall A/B."""
    pool = _band_pool(cr, [0.80]) + [
        _classified_proposal(cr, source="knowledge/strong.md",
                             target="knowledge/partner-strong.md", confidence=0.95)]
    cr.auto_approve_strong(pool, band=True, band_cap=5)

    band_row, floor_row = pool[0], pool[1]
    assert band_row["accepted_by"] == "band", band_row
    assert band_row["band_admission"] == "band_admitted@0.7-0.85, unreviewed", band_row
    assert "auto_acceptance" not in band_row
    assert floor_row["accepted_by"] == "auto" and floor_row["auto_acceptance"] == \
        "auto_approved@0.85, unreviewed", floor_row
    assert "band_admission" not in floor_row

    # The same separation through the edge-field join the landing path uses.
    assert cr.acceptance_fields(band_row) == {
        "accepted_by": "band",
        "band_admission": "band_admitted@0.7-0.85, unreviewed"}
    assert cr.acceptance_fields(floor_row)["accepted_by"] == "auto"


def test_a_band_edge_lands_inferred_and_expiring_while_a_floor_edge_does_not(cr, store):
    """Clause 4: across the store boundary. The band row's edge is INFERRED and
    carries a non-null `expired_at` whose reason names the band, so the owed
    rollback is one bulk expiry over one marker rather than a forensic search.
    The >= 0.85 row lands exactly as it did before this change: DERIVED, and
    `expired_at` NULL."""
    pool = _band_pool(cr, [0.80]) + [
        _classified_proposal(cr, source="knowledge/strong.md",
                             target="knowledge/partner-strong.md", confidence=0.95)]
    cr.auto_approve_strong(pool, band=True, band_cap=5)
    assert cr.land_approved_edges(pool) == 2

    # Read by id, not `find_active`: a band row's `expired_at` is non-null the
    # moment it lands, and every active reader selects `expired_at IS NULL`.
    band_edge = store.edges.by_id(pool[0]["edge_id"])
    floor_edge = store.edges.find_active("knowledge/strong.md",
                                         "knowledge/partner-strong.md", "related_to")
    assert band_edge and floor_edge, "neither row landed"

    assert band_edge["provenance"] == "INFERRED", band_edge
    assert band_edge["expired_at"], "a band edge has to arrive with its removal date"
    assert band_edge["expired_reason"] == "band_admission_ttl", band_edge["expired_reason"]
    assert band_edge["accepted_by"] == "band" and band_edge["band_admission"] == \
        "band_admitted@0.7-0.85, unreviewed", band_edge
    assert band_edge["origin"] == "conversation", band_edge

    # The >= 0.85 path is unchanged in every field #773 wrote, and expires
    # nothing. (Its provenance was already INFERRED before this item; only the
    # acceptance marker distinguishes the two routes.)
    assert floor_edge["provenance"] == "INFERRED", floor_edge
    assert floor_edge["expired_at"] is None, (
        "the >= 0.85 path is unchanged: an auto-approved edge does not expire")
    assert floor_edge["accepted_by"] == "auto" and "band_admission" not in floor_edge


def test_the_band_never_touches_an_unscored_row_even_in_the_confidence_range(cr, store):
    """A row Stage 2 never scored has no confidence of its own, so rank cannot
    decide it. It stays pending and lands nothing — the same protection the
    floor gate has, and the reason `auto_approve_strong` asks
    `classification_source` before it looks at a score."""
    unscored = _aged_proposal(cr, confidence=0.80, source="knowledge/x.md",
                              target="knowledge/y.md")
    assert "classification_source" not in unscored

    assert cr.auto_approve_strong([unscored], band=True, band_cap=5) == 0
    assert unscored["status"] == "pending" and "accepted_by" not in unscored
    assert cr.land_approved_edges([unscored]) == 0


def test_the_cli_passes_the_band_flag_into_the_approve_run(cr, monkeypatch):
    """Clause 5's code half, across the argv boundary: `--approve-strong
    --approve-band` reaches `cmd_approve` as `band=True`, and plain
    `--approve-strong` reaches it with the band off, so the nightly line is what
    turns the band on and nothing else is."""
    seen: list = []
    monkeypatch.setattr(cr, "cmd_approve", lambda **kw: seen.append(kw))
    argvs = [["prog", "--approve-strong"],
             ["prog", "--approve-strong", "--approve-band"],
             ["prog", "--approve-strong", "--approve-band", "--band-cap", "3"]]
    for argv in argvs:
        monkeypatch.setattr(sys, "argv", argv)
        cr.main()

    assert seen == [{"band": False, "band_cap": cr.BAND_DEFAULT_CAP},
                    {"band": True, "band_cap": cr.BAND_DEFAULT_CAP},
                    {"band": True, "band_cap": 3}], seen


def test_cmd_approve_announces_which_gate_ran(cr, store, monkeypatch, capsys, tmp_path):
    """Clause 5's report half: the run prints its own admission mode, because
    task #51 reports what this command printed and a band-enabled night must be
    distinguishable in the report, not only in the command line. With the band
    off the report line is the #1364/#1584 sentence unchanged."""
    # Under tmp_path, never beside the module: this wrote `scripts/memory/p.json`
    # into the tree on every run, hidden by the repo-wide `*.json` ignore until
    # #2115 re-included source JSON — where it would dirty a round's worktree.
    monkeypatch.setattr(cr, "PROPOSALS_FILE", tmp_path / "p.json")
    monkeypatch.setattr(cr, "RELATIONS_INDEX", tmp_path / "i.json")
    pool = _band_pool(cr, [0.80])
    (tmp_path / "p.json").write_text(
        json.dumps({"watermark": {}, "proposals": pool, "stats": {}}), encoding="utf-8")

    cr.cmd_approve()
    off = capsys.readouterr().out
    assert "Band admission: ON" not in off, off
    assert "Auto-approve floor 0.85: auto-approved 0 | 1 LLM-classified below " \
        "the floor, awaiting a review that does not exist" in off, off

    cr.cmd_approve(band=True)
    on = capsys.readouterr().out
    assert "Band admission: ON" in on, on
    assert "band_admitted=auto_band" in on or "band" in on, on


def test_the_band_bounds_are_inclusive_at_the_floor_and_exclusive_at_the_ceiling(cr):
    """The band's own range, with no cap to hide behind (cap 10, four rows): 0.69
    stays the marked dead end, 0.70 and 0.84 are admitted by the band, and 0.85
    goes through the floor gate instead — so the band never claims a row the
    >= 0.85 path owns, and the admitted set is decided by the numbers alone.

    A row at 0.53 in a pool whose cap excludes it proves nothing about the range;
    this pool has no such row, so removing the range check has to fail here.
    """
    pool = _band_pool(cr, [0.69, 0.70, 0.84, 0.85])

    approved = cr.auto_approve_strong(pool, band=True, band_cap=10)

    by_conf = {p["confidence"]: p for p in pool}
    assert by_conf[0.69]["status"] == "pending", by_conf[0.69]
    assert by_conf[0.69]["awaiting_review"], "0.69 is below the band floor"
    assert "accepted_by" not in by_conf[0.69]

    for conf in (0.70, 0.84):
        row = by_conf[conf]
        assert row["status"] == "approved" and row["accepted_by"] == "band", row
        assert row["band_expires_at"], row

    floor_row = by_conf[0.85]
    assert floor_row["status"] == "approved" and floor_row["accepted_by"] == "auto", floor_row
    assert "band_admission" not in floor_row and "band_expires_at" not in floor_row
    assert approved == 3, "2 band rows + 1 floor row, and 0.69 refused"

    # The ceiling half read on the predicate itself, over rows the run above has
    # not flipped (it requires `status: pending`, so a decided row answers False
    # whatever its score): the band's own range stops below 0.85, so it can
    # never claim a row the floor gate owns.
    fresh = _band_pool(cr, [0.70, 0.84, 0.85])
    assert cr.in_acceptance_band(fresh[0]) and cr.in_acceptance_band(fresh[1])
    assert not cr.in_acceptance_band(fresh[2])


# ── #4213: a Stage 2 that cannot resolve its target must not write ────────────

#: The interpreter Stage 2 needs, spelled the way both the operator message and the skill
#: page must spell it. One pattern because three surfaces have to agree: the message
#: `main()` prints when the target cannot resolve, every command line the page prints, and
#: the scan below. This is the only interpreter on this box with what reading the task's
#: `model:` pin imports — fastapi at `app/routers/autonomy.py:11`, and mcp through
#: `app/autonomy.py` into `agent_mcp/_shared.py`.
VENV_INTERPRETER_RE = re.compile(r"\.venvs/lloyd/bin/python")

#: A printed command line: an interpreter token, then the script. Matching on the
#: interpreter rather than on the script name is what keeps prose out of the scan — the
#: page mentions `conversation_relations.py` in six sentences, and a sentence about the
#: script is not an instruction to run it under some interpreter.
_COMMAND_LINE_RE = re.compile(
    r"^(?P<interp>[\w~$./-]*python[\w.]*)\s+.*conversation_relations\.py")


def _stage2_world(cr, tmp_path, monkeypatch) -> Path:
    """One prunable and one classifiable candidate, with the session files the prune
    reads, and nothing but paths patched — so the real `prune_unclassifiable` and the real
    `save_proposals` are what the two tests below assert on.

    The no-context row is the row at issue: its session file EXISTS, which is why #1119's
    prune terminalises it rather than leaving it `pending`, and therefore why a run that
    classified nothing used to persist that terminal status while dying one statement
    later at `resolve_llm_target()`.
    """
    sessions = tmp_path / "sessions"
    _session_file(sessions,
                  _asked("what does knowledge/gamma.md say about knowledge/alpha.md"),
                  key="ctx_ok")
    _no_prose_session(sessions, "knowledge/alpha.md", "knowledge/beta.md", "no_prose")
    monkeypatch.setattr(cr, "LLOYD_SESSIONS", sessions)

    props = _stage2_props(tmp_path, [
        _needle_test_proposal("knowledge/alpha.md", "knowledge/beta.md", "no_prose"),
        _needle_test_proposal("knowledge/alpha.md", "knowledge/gamma.md", "ctx_ok"),
    ])
    monkeypatch.setattr(cr, "PROPOSALS_FILE", props)
    return props


def _target_unresolvable(monkeypatch, cr) -> None:
    """Stand the interpreter's missing fastapi in by making the target raise.

    Bare `python3` reaches this same exception one frame lower — `from
    app.routers.autonomy import autonomy_task_files` at
    `scripts/memory/conversation_relations.py:567` dies on `ModuleNotFoundError: No module
    named 'fastapi'` and `_task_files` re-raises it as `LlmTargetUnresolved` — so raising
    it here is that path with the import already known to fail, and it keeps the node off
    the interpreter the suite itself runs on.
    """
    monkeypatch.setattr(
        cr, "resolve_llm_target",
        lambda: (_ for _ in ()).throw(
            cr.LlmTargetUnresolved(
                "autonomy task enumeration unavailable (No module named 'fastapi')")))


def test_a_classify_that_cannot_resolve_its_target_leaves_the_proposals_file_untouched(
        cr, tmp_path, monkeypatch, capsys):
    """#4213 clause 1: no prune is persisted when the target cannot be resolved.

    The order in `cmd_classify` used to be prune → `save_proposals` →
    `resolve_llm_target`, so the failing run exited non-zero HAVING written: the prune
    terminalised the no-context row across the WHOLE eligible pool, saved it, and the run
    then died one statement later. The file is asserted byte-identical rather than
    "unchanged in meaning" because the defect is a write; the healthy control in the next
    node pins that this write is still what a resolvable run performs.
    """
    props = _stage2_world(cr, tmp_path, monkeypatch)
    _target_unresolvable(monkeypatch, cr)
    before = props.read_bytes()
    capsys.readouterr()

    with pytest.raises(SystemExit) as exit_info:
        cr.cmd_classify()

    assert exit_info.value.code != 0, (
        "a Stage 2 that cannot resolve its target returned success, so the nightly cannot "
        "tell a lost batch from a clean night")
    assert props.read_bytes() == before, (
        "the failed run wrote the proposals file: the prune it persisted terminalises "
        "proposals the run never classified")
    rows = json.loads(props.read_text())["proposals"]
    assert sorted(r["status"] for r in rows) == ["pending", "pending"], rows
    assert not any(r["status"] == "skipped-no-context" for r in rows), (
        f"a row reached a terminal status on a run that classified nothing: {rows}")


def test_a_classify_whose_target_resolves_still_persists_both_prune_statuses(
        cr, tmp_path, monkeypatch, capsys):
    """#4213 clause 2: moving the save did not undo #1119's terminal statuses.

    Both halves are needed. The first batch proves a no-context row is terminalised AND
    PERSISTED while the classifiable row is classified, which is what keeps one prose-free
    proposal from holding the `MAX_CLASSIFY_PER_RUN` batch hostage; the second batch proves
    the pruned row never re-enters it. Both rows sit above `LLM_CLASSIFY_THRESHOLD` and
    `pending` before the run, so a moved save that lost the prune fails here rather than
    somewhere downstream.
    """
    props = _stage2_world(cr, tmp_path, monkeypatch)
    # `_classified_by_cr` is the healthy control: it pins `resolve_llm_target` to a
    # fixture endpoint, which is the very call the node above makes fail, so this node
    # differs from it in that one fact and nothing else.
    attempts = _classified_by_cr(monkeypatch, cr)
    capsys.readouterr()

    cr.cmd_classify()

    rows = {r["target"]: r for r in json.loads(props.read_text())["proposals"]}
    assert rows["knowledge/beta.md"]["status"] == "skipped-no-context", rows
    assert rows["knowledge/gamma.md"]["classification_source"] == "llm", rows
    assert [a["target"] for a in attempts] == ["knowledge/gamma.md"], (
        "Stage 2 did not classify the one proposal whose window did answer")
    assert "status=skipped-no-context" in capsys.readouterr().out, (
        "the run stopped reporting the prune it performed")

    cr.cmd_classify()
    rows2 = {r["target"]: r for r in json.loads(props.read_text())["proposals"]}
    assert rows2["knowledge/beta.md"]["status"] == "skipped-no-context", rows2
    assert len(attempts) == 1, (
        f"the pruned row re-entered the next batch: {attempts} — the #1119 stuck-batch "
        "behaviour persisting the status exists to prevent")


def test_the_cli_names_the_venv_interpreter_when_the_target_cannot_resolve(
        cr, tmp_path, monkeypatch, capsys):
    """#4213 clause 3: the operator sees an interpreter, not only an import error.

    `main()` is the seam that catches; `cmd_classify` only raises, so this node drives the
    CLI rather than the function. Both streams are read together because the message IS the
    fix and which stream carries it is not. The literal `.venvs/lloyd/bin/python` is what
    is pinned: the bare `ModuleNotFoundError: No module named 'fastapi'` reached the board
    every night and named no interpreter, which is how the page could keep telling the job
    to run `python3`.
    """
    props = _stage2_world(cr, tmp_path, monkeypatch)
    _target_unresolvable(monkeypatch, cr)
    # The message names the interpreter of the checkout the module was loaded from, and
    # under the gate HOME is the round's home, so that checkout is resolved relative to the
    # suite rather than to the operator: a bare regex hit here could still be a path no one
    # can run. Pin the constant to the tree this test file is in, so the pattern below is
    # checking the wording and not the accident of where it ran.
    monkeypatch.setattr(cr, "VENV_PYTHON", ROOT / ".venvs/lloyd/bin/python")
    before = props.read_bytes()
    monkeypatch.setattr(sys, "argv", ["conversation_relations.py", "--classify"])
    capsys.readouterr()

    with pytest.raises(SystemExit) as exit_info:
        cr.main()

    printed = capsys.readouterr()
    out = printed.out + printed.err
    assert exit_info.value.code != 0
    assert VENV_INTERPRETER_RE.search(out), (
        f"the operator message named no interpreter: {out!r}")
    assert "No module named 'fastapi'" in out, (
        f"the operator message dropped the cause the run died on: {out!r}")
    assert "written nothing" in out, (
        f"the operator message did not say the proposals file was left alone: {out!r}")
    assert props.read_bytes() == before, (
        "the CLI path reached the proposals file after all")


def test_no_documented_invocation_of_the_script_uses_a_bare_python3():
    """#4213 clause 4: every command the page prints names the venv interpreter.

    Scanned over the WHOLE page rather than one step: steps 1, 2, 3 and 4 all invoke the
    script, and `_skill_section_lines` scopes a claim to a single section — which here would
    let three sections keep sending the job to an interpreter that cannot run Stage 2. Bare
    `python3` does get Stage 1 and `--stats` through (neither reaches the task-file
    enumeration) and kills `--classify` and `--full`, so a page-wide rule is also the rule
    that costs nothing on the steps that do not need it.
    """
    lines = [ln.strip() for ln in _skill_text().splitlines()]
    commands = [m.group("interp") for ln in lines
                if (m := _COMMAND_LINE_RE.match(ln))]
    assert commands, "the skill prints no invocation of the script at all"
    offenders = [tok for tok in commands if not VENV_INTERPRETER_RE.search(tok)]
    assert not offenders, (
        "documented invocations still start at an interpreter with neither fastapi nor "
        f"mcp, so a run started from this page dies at `_task_files`: {offenders}")


#: The skill page task #51's prompt is rendered from. `app/autonomy.py::_build_task_prompt`
#: splices this file's body into the worker prompt and the task file declares no command of
#: its own, so the flags on step 4's line are the flags production runs with — and a flag
#: that is NOT on that line is off, however completely the script implements it. That
#: one-way direction is why withdrawing a capability needs no code change and why this
#: surface, not the parser, is where "is the band running?" is decided.
_SKILL_RELPATH = ("skills", "conversation-relation-linking", "SKILL.md")
_BAND_FLAGS = ("--approve-band", "--band-cap")
#: The two things `cmd_approve` prints when it is run with the band on: the header
#: (`conversation_relations.py:1510`) and the admitted-count suffix the floor line grows
#: (`format_acceptance_band`, same file). Both are output a band-enabled run only.
_BAND_OUTPUT_MARKERS = ("Band admission: ON", "admitted by the 0.7-0.85 band")


def _skill_text() -> str:
    """The live skill page, read from `vault_root()` the way the prompt builder reads it.
    Asserting rather than skipping when it is absent: a skipped cross-surface check is an
    unenforced one."""
    from app.data_root import vault_root

    skill = vault_root().joinpath(*_SKILL_RELPATH)
    assert skill.is_file(), f"the page this job's prompt is rendered from is absent: {skill}"
    return skill.read_text(encoding="utf-8")


def _skill_section_lines(text: str, heading: str) -> list[str]:
    """The lines of one section, from its heading to the next heading of any rank.

    Scoping matters here: the band subsection sits INSIDE step 4, so a claim pinned
    to "what step 4 tells the reporter to expect" is satisfied by nothing in the band
    section, and a claim pinned to the band section cannot be met by a sentence in the
    command step. Without this split the two regions could cover for each other.
    """
    lines = text.splitlines()
    start = next((i for i, ln in enumerate(lines) if ln.startswith(heading)), None)
    assert start is not None, f"the skill has no section starting {heading!r}"
    # A heading is hashes FOLLOWED BY A SPACE. Prose in this skill opens lines with
    # issue references (`#1653 owed-check ruling …`), and treating one as a heading
    # truncates the section at the second line of its own paragraph — which is how this
    # helper first read the band section as three lines and then reported it as a
    # missing measurement.
    heading_here = re.compile(r"#{1,6} ")
    end = next((i for i, ln in enumerate(lines[start + 1:], start + 1)
                if heading_here.match(ln)), len(lines))
    return lines[start:end]


def _flat(lines: list[str]) -> str:
    """Section lines as one string: the skill wraps its prose, and a claim is a claim
    across a line break, so matching must not depend on where somebody wrapped it."""
    return " ".join(" ".join(lines).split())


def test_the_nightly_approve_command_in_the_skill_leaves_the_band_off(cr, monkeypatch):
    """#1841 clause 1: the nightly command no longer carries the band.

    This node asserted the opposite until #1841 — `assert all("--approve-band" in ln
    for ln in approve_lines)`, plus `seen[0]["band"] is True` — because #1653 clause 5
    had just enabled the band and the flag's absence from this page was then the bug
    being fixed. #1841's acceptance reverses that instruction on the evidence recorded
    in the skill: "the nightly's approve command in the skill stops carrying
    --approve-band (band dormant in code, its test inverted in the same change)". So
    the flag stays implemented and stays tested — `test_the_cli_passes_the_band_flag_
    into_the_approve_run` still drives `--approve-band` and `--band-cap 3` through
    `main()` and still requires `band=True` — and what changed is which of the two
    commands the page tells the nightly job to run.

    The line is then handed to the real `main()` parser, as before, so the assertion is
    about a command that actually runs rather than a substring somebody wrote: the
    documented argv has to reach the approve run with the band OFF.
    """
    text = _skill_text()

    approve_lines = [ln.strip() for ln in text.splitlines()
                     if "conversation_relations.py --approve" in ln]
    assert approve_lines, "the skill prints no approve command at all"
    assert not any(flag in ln for ln in approve_lines for flag in _BAND_FLAGS), (
        f"the nightly command still carries a band flag, so the band is running in "
        f"production: {approve_lines}")

    doc_argv = approve_lines[0].split()
    # #4213 moved this from `assert doc_argv[0] == "python3"`. The first token is part of
    # what the page instructs: under bare `python3` the approve run itself is fine, but the
    # Stage-2 command printed two steps above it dies inside `_task_files`, so a test that
    # pinned the old spelling would be pinning a command that cannot run.
    assert VENV_INTERPRETER_RE.search(doc_argv[0]), doc_argv
    assert doc_argv[1].endswith("conversation_relations.py"), doc_argv
    seen: list = []
    monkeypatch.setattr(cr, "cmd_approve", lambda **kw: seen.append(kw))
    monkeypatch.setattr(sys, "argv", doc_argv[1:])
    cr.main()
    assert seen == [{"band": False, "band_cap": cr.BAND_DEFAULT_CAP}], (
        f"the command the skill prints did not reach the approve run as floor-only: {seen}")


def test_the_band_section_says_the_band_is_off_and_names_the_way_back_on():
    """#1841 clauses 2 and 3: the page says the band is not enabled, with the two
    measurements that made it unmeetable, and can still be switched back on from here.

    The numbers are what a reader needs to decide not to re-enable it by reflex, so
    they are pinned with their denominators, and the denominator is taken from the file
    it counts, never from a literal here: `eval/vault_recall_queries.yaml` grew 81 -> 86
    at `15bc6fc5`, and this node used the literal `81` in BOTH the sentence filter and
    the cross-check below, which on an 86-query corpus asks the page for a pool size the
    file no longer has and then rejects the number the page correctly names — a node no
    prose can satisfy. So the filter is the file's own count, and what a stale claim now
    means is a different pool size stated as if it were the current one: history is
    allowed, and has to say "then". The other denominator — the band's 15 endpoints — is
    a live-store figure and is checked by the probe in the skill's own band section, not
    here: a unit test that read the production graph would fail on someone else's landing
    rather than on this diff.
    """
    band = _flat(_skill_section_lines(_skill_text(), "#### The 0.70"))
    sentences = re.split(r"(?<=[.!?]) +", band)

    # (clause 2, half 1) the status sentence, in the section a reader lands on.
    assert "not enabled in the nightly" in band.lower(), (
        f"the band section never says the nightly is not running it: {band}")

    # (clause 2, half 2) measurement one: 0 of the probe set's queries bridge a band
    # edge. `pool` is the count the file itself reports, so the page has to carry the
    # pool the eval suite actually holds; on 2026-11-11 that is 86.
    eval_yaml = Path(__file__).resolve().parents[1] / "eval" / "vault_recall_queries.yaml"
    pool = len(_eval_queries(eval_yaml))
    quoted = [int(m) for m in re.findall(r"\b0 of the (\d+)[- ]quer", band)]
    assert quoted, f"the band section states no '0 of the N queries' measurement: {band}"
    bridge = [s for s in sentences
              if re.search(rf"\b0 of the {pool}[- ]quer", s)]
    assert bridge, (
        f"the band section states no measurement over the {pool}-query pool the eval file "
        f"has — it quotes {quoted} instead, which is a stale claim about the probe set: "
        f"{band}")
    assert "both endpoints" in bridge[0].lower() and "gold" in bridge[0].lower(), bridge[0]
    # A figure that is not the pool's size must announce itself as history, or a reader
    # weighs a retired pool against the current one. This is what `81` has to look like
    # now the corpus is 86, and it is the assertion that keeps the fix above from turning
    # into "any denominator passes".
    for stale in [q for q in quoted if q != pool]:
        marked = [s for s in sentences if re.search(rf"\b0 of the {stale}[- ]quer", s)]
        assert all("then" in s.lower() for s in marked), (
            f"the band section states a {stale}-query pool without saying it is the pool "
            f"of that date, so it reads as the current one: {marked}")

    # (clause 2, half 3) measurement two: 0 band endpoints are a gold entity name. The
    # apostrophe class is open because the vault's own typography is mixed.
    endpoints = [s for s in sentences if re.search(r"\b0 of the band.s \d+ endpoints\b", s)]
    assert endpoints, f"the band section states no '0 band endpoints are gold' measurement: {band}"
    assert "gold" in endpoints[0].lower(), endpoints[0]

    # (clause 3) the dormant capability is reachable again from this page alone: one
    # command, with its optional cap, named in the section that explains the band.
    assert "--approve-strong --approve-band" in band, (
        f"the band section does not name the command that re-enables it: {band}")
    assert re.search(r"--band-cap N", band), (
        "the re-enable command is stated without its --band-cap N option")
    # And it is stated ONLY there: the same flags on step 4's own command line would
    # put the band back in production, which is clause 1's half of this pair.
    step4 = _flat(_skill_section_lines(_skill_text(), "### 4. Auto-approve strong proposals"))
    assert "--approve-strong --approve-band" not in step4, (
        "the re-enable command leaked into the step 4 command block")


def _eval_queries(eval_yaml: Path) -> list[dict]:
    import yaml

    return yaml.safe_load(eval_yaml.read_text(encoding="utf-8"))["queries"]


def test_the_step4_report_block_promises_only_what_a_floor_only_night_prints(
        cr, monkeypatch, capsys, tmp_path):
    """#1841 clause 4, across the seam between the page and the process.

    Step 4 is the step whose output task #51 reports, and until #1841 it told the
    reporter that the floor line "gains a `| K admitted by the 0.7-0.85 band
    (rank-capped, expiring)` suffix" and that the run prints a conditional
    `Band admission: ON` header. A floor-only night prints neither, so the page was
    describing output that could never arrive and a reporter hunting for it would read
    its absence as a broken run.

    This checks the promise two ways rather than grepping the page once: the four lines
    the block lists are each run through `cmd_approve()` with no band flag and must
    appear in that run's actual stdout, and the two band markers must not. Then the
    band-enabled run over the same pool is the positive control — if the markers never
    appear anywhere, the absence above is this test failing to print anything, not the
    page being honest.
    """
    # `_skill_section_lines` stops at the next heading, so this slice is step 4 up to
    # but not including the band subsection — which is where band output may legitimately
    # be described, and is not what the reporter is told to carry.
    step4 = _skill_section_lines(_skill_text(), "### 4. Auto-approve strong proposals")
    # Step 4 fences two things: the command it tells you to run, and the report subset.
    # The subset is the one that is not a command.
    blocks: list[list[str]] = []
    current: list[str] | None = None
    for ln in step4:
        if ln.strip().startswith("```"):
            if current is None:
                current = []
            else:
                blocks.append(current)
                current = None
            continue
        if current is not None and ln.strip():
            current.append(ln.strip())
    # The command fence is told from the report fence by the script it invokes, not by the
    # token that starts it: #4213 moved that first token from `python3` to the venv path,
    # which under the old `startswith("python3")` test read step 4's own command as a
    # second report subset and failed the `len(subsets) == 1` below.
    subsets = [b for b in blocks
               if not any("conversation_relations.py" in x for x in b)]
    assert len(subsets) == 1, f"step 4 fences more than one report subset: {blocks}"
    block = subsets[0]
    assert len(block) == 4, f"step 4's report subset is not four lines: {block}"

    # #1957 corrected what #1841 pinned here. The page used to promise that a
    # floor-only night prints "no band figure"; production printed one the next
    # morning, because the floor line's band tally counts the rows already in the
    # file. What step 4 owes the reporter is that rule and the one real marker of a
    # band-enabled night (the header, which only the flag prints).
    step4_flat = _flat(step4).lower()
    assert "no band figure" not in step4_flat, (
        "step 4 still promises a floor-only night prints no band figure")
    assert "cumulative" in step4_flat and 'accepted_by: "band"' in step4_flat, (
        "step 4 does not say the floor line's band figure is a cumulative count "
        "of the band rows in the proposals file")
    assert "retired unreviewed after 30d" in step4_flat, (
        "step 4 does not name the #1842 retired suffix")
    assert re.search(r"header, which prints only with `--approve-band`", step4_flat), (
        "step 4 does not name the flag-only header as the band-enabled marker")

    def _approve(**kw) -> str:
        proposals = tmp_path / "p.json"
        proposals.write_text(json.dumps(
            {"watermark": {}, "proposals": _band_pool(cr, [0.80]), "stats": {}}),
            encoding="utf-8")
        monkeypatch.setattr(cr, "PROPOSALS_FILE", proposals)
        monkeypatch.setattr(cr, "RELATIONS_INDEX", tmp_path / "i.json")
        # Landing is stubbed, and only landing: the band-enabled control approves a 0.80
        # row, so letting `land_approved_edges` run for real would insert a fabricated
        # edge into the production graph from a unit test. This node is about which
        # LINES the command prints, and the line itself (`Edges landed in the store: N`)
        # prints regardless of N, so stubbing the writer costs the assertion nothing.
        monkeypatch.setattr(cr, "land_approved_edges", lambda proposals: 0)
        capsys.readouterr()
        cr.cmd_approve(**kw)
        return capsys.readouterr().out

    nightly = _approve()
    for line in block:
        label = line.split(":")[0].strip()
        assert label in nightly, (
            f"step 4 says to report {label!r}, but the command it documents did not "
            f"print it: {nightly}")
    for marker in _BAND_OUTPUT_MARKERS:
        assert marker not in nightly, (
            f"a band-free run printed {marker!r}: {nightly}")

    enabled = _approve(band=True)
    assert "Band admission: ON" in enabled, (
        f"positive control failed: a band-enabled run printed no header, so the "
        f"absence asserted above proves nothing: {enabled}")
    assert _BAND_OUTPUT_MARKERS[1] in enabled, (
        f"positive control failed: a band-enabled run grew no admitted-count suffix "
        f"on the floor line: {enabled}")


def test_step4_names_the_retired_suffix_as_fired_and_keeps_no_live_row_count():
    """#3521 clauses 1-3: the page says the retired suffix has fired, and the
    count that said it had not is gone.

    What this node deletes from the page is `The retired suffix has not fired yet
    (0 `rejected` rows in the file, measured 2026-10-01)`. Production falsified it
    on 2026-10-27: `run_51_20261027_080655`, a floor-only night, printed `| 11
    below-floor rows retired unreviewed after 30d`. What replaces it is a witness,
    not a fresh measurement — a sentence stating how many `rejected` rows the file
    holds today is false the next time a row retires, which is the exact failure
    mode the surrounding section exists to prevent — so the node forbids the
    *shape*: no "has not fired yet", no dated row count, no `N rejected rows`,
    anywhere in step 4.

    Read through `_skill_text()` and flattened by `_flat()` rather than grepped,
    because the deleted claim straddled a line break (`measured` ended one line,
    `2026-10-01` began the next): `grep -n 'measured 2026-'` on the pre-fix page
    returned no hit for it at all and one hit for an unrelated observation in the
    band subsection, so the line-based check the item proposed could not have
    passed either before the fix or after it.
    """
    step4 = _skill_section_lines(_skill_text(), "### 4. Auto-approve strong proposals")
    flat = _flat(step4)
    low = flat.lower()
    sentences = re.split(r"(?<=[.!?]) +", flat)

    # (clause 1) the falsified claim, in both of its halves.
    assert "has not fired yet" not in low, (
        "step 4 claims the retired suffix has never fired again")
    assert "measured 2026-10-01" not in flat, (
        "step 4 still carries the 2026-10-01 measurement the claim rested on")
    assert not re.search(r"\d+ `?rejected`? rows", low), (
        "step 4 states a rejected-row count, which is the same stale-by-construction "
        f"claim under new words: {flat}")

    # (clause 2) the firing is named, quoting what printed, on a night with no flag.
    witness = [s for s in sentences if "run_51_20261027_080655" in s]
    assert witness, f"step 4 cites no witness for the retired suffix's first firing: {flat}"
    assert "| 11 below-floor rows retired unreviewed after 30d" in witness[0], (
        f"the witness does not quote the suffix that printed: {witness[0]}")
    assert "no band flag" in witness[0], (
        "the witness does not say the run that printed the suffix carried no band "
        f"flag — that is the only reason to cite it: {witness[0]}")

    # (clause 3) the #1957 sentences this replacement sits among still stand.
    rule = [s for s in sentences if "not the flags this run carried" in s]
    assert rule, "step 4 no longer says a suffix keys off the file, not the run's flags"
    assert re.search(r"status:\s*\"?rejected\"?", rule[0]), (
        f"the rule sentence no longer names the row that triggers the retired "
        f"suffix: {rule[0]}")
    assert re.search(r"header, which prints only with `--approve-band`", flat), (
        "step 4 no longer names the flag-only header as the band-enabled marker")
    assert "no band figure" not in low, (
        "step 4 promises a floor-only night prints no band figure again; #1957 "
        "removed that promise when production printed one the next morning")


# ── #1842: retiring the below-band pool at a bounded age ─────────────────────
#
# A row under `BAND_FLOOR` is refused by both gates in `auto_approve_strong`: too
# low for the 0.85 floor, too low for the 0.70-0.84 band. #1364 made that refusal
# say so and left the status `pending`, which was right about the verdict and
# wrong about the growth curve — measured 2026-09-29, 18 of 150 pending rows sit
# under 0.70, and no code path in this module has ever removed a row, so the only
# thing that has bounded the file is an out-of-band wholesale replacement.
#
# Fixture dates throughout: the live proposals file was recreated 2026-09-26 and
# its oldest row is 3 days old, so 0 of the 18 rows are older than 30 days today.
# Every age below is written into the row, never read from the live pool.

def _classified_aged(cr, days: int, **over) -> dict:
    """An LLM-scored pending row whose `proposed_at` is `days` old, so age is the
    only thing a test is varying."""
    return _classified_proposal(
        cr, proposed_at=(cr.datetime.now(cr.timezone.utc)
                         - cr.timedelta(days=days)).isoformat(), **over)


def test_an_aged_below_band_row_is_retired_naming_the_gate_and_the_bound(cr):
    """Clause 1: a 31-day-old 0.53 row ends the run terminal, and its record
    quotes the gate it could not clear and the 30-day bound that ended the wait.

    `rejected` is terminal by construction here, and the test pins that too:
    `land_approved_edges` admits only `status: "approved"`, so the retired row can
    neither land later nor be re-classified (Stage 2's filter asks for `pending`).
    Exactly 30 days does NOT retire. That half is measured against a `now` the
    test supplies, because a row built as `now - 30 days` from a fixture clock is
    already a microsecond past the bound by the time the module reads it, and an
    assertion about a boundary that never actually sat on the boundary would prove
    nothing either way.
    """
    retired = _classified_aged(cr, 31, confidence=0.53)

    assert cr.auto_approve_strong([retired]) == 0, (
        "a retirement is not an admission and must not raise the approved count")

    assert retired["status"] == cr.REJECTED_STATUS == "rejected", retired
    reason = retired[cr.REJECTED_REASON_FIELD]
    assert "below_auto_approve_floor@0.85" in reason, (
        f"the record must name the gate it missed, in the words the wait mark "
        f"used: {reason}")
    assert "30" in reason, (
        f"the record must name the age bound that retired it: {reason}")
    assert cr.AWAITING_REVIEW_FIELD not in retired, (
        f"a row whose record says it retired must not also say it waits: {retired}")
    assert cr.land_approved_edges([retired]) == 0, (
        "a retired row must not be able to land an edge later")

    moment = cr.datetime.now(cr.timezone.utc)
    at_the_bound = _classified_proposal(
        cr, confidence=0.53, source="knowledge/bound.md",
        target="knowledge/partner-bound.md",
        proposed_at=(moment - cr.timedelta(days=30)).isoformat())
    assert cr.retire_below_band_unreviewed([at_the_bound], now=moment) == 0, (
        "30 days exactly is not MORE than 30 days: the bound must not eat a row "
        "on its anniversary")
    assert at_the_bound["status"] == "pending", at_the_bound
    one_more_hour = dict(at_the_bound, proposed_at=(
        moment - cr.timedelta(days=30, hours=1)).isoformat())
    assert cr.retire_below_band_unreviewed([one_more_hour], now=moment) == 1, (
        "and one hour past the bound it does retire, so the assertion above is a "
        "bound and not a gate that never fires")


def test_a_younger_below_band_row_stays_pending_and_keeps_its_wait_mark(cr):
    """Clause 2: the same run leaves a 3-day 0.53 row exactly as #1364 shipped it.

    The bound is what changes here, nothing else — same status, same
    `awaiting_review` text, no `rejected_reason`. If the owed-check ruling on the
    0.53 mode turns out to be "those should be edges", the young rows have to
    still be in the pool to be re-admitted by a moved `BAND_FLOOR`.
    """
    young = _classified_aged(cr, 3, confidence=0.53)

    assert cr.auto_approve_strong([young]) == 0
    assert young["status"] == "pending", young
    assert young[cr.AWAITING_REVIEW_FIELD] == cr.awaiting_review_marker(
        cr.DEFAULT_AUTO_APPROVE_THRESHOLD), young
    assert cr.REJECTED_REASON_FIELD not in young, young


def test_retiring_a_below_band_row_inserts_no_edge_and_expires_none(store, cr):
    """Clause 3: the store's total over EVERY row, expired included, is unchanged.

    `active_only=False` is the reading that cannot be satisfied by an insert and a
    delete cancelling out, which `active_only=True` could. A retired row also
    carries no `edge_id`, so the landing path can never be handed it later.

    The positive control is in the same node: an aged 0.95 row run against the
    same store grows that same count by one, so the assertion above is a real
    measurement and not an instrument that cannot see edges at all.
    """
    pool = [_classified_aged(cr, 40, confidence=0.53),
            _classified_aged(cr, 3, confidence=0.53,
                             source="knowledge/young.md",
                             target="knowledge/partner-young.md")]
    before = store.edges.count(active_only=False)

    cr.auto_approve_strong(pool)
    # The invariant below is only worth having if the retirement actually
    # happened in this run: a node that passes by doing nothing is what this
    # would be otherwise.
    assert pool[0]["status"] == cr.REJECTED_STATUS, (
        f"the 40-day 0.53 row must have retired in this run, or the unchanged "
        f"store total below is a tautology: {pool[0]['status']}")
    assert cr.land_approved_edges(pool) == 0, (
        "a run whose only candidates are below-band rows must land nothing")

    assert store.edges.count(active_only=False) == before, (
        "retiring a proposal touched the edge table; retirement writes the "
        "proposals file and nothing else")
    assert store.edges.count(active_only=True) == before
    for p in pool:
        assert "edge_id" not in p, p

    control = [_classified_aged(cr, 3, confidence=0.95,
                                source="knowledge/control.md",
                                target="knowledge/partner-control.md")]
    cr.auto_approve_strong(control)
    assert cr.land_approved_edges(control) == 1, (
        "positive control failed: nothing landed, so the unchanged count above "
        "proved nothing")
    assert store.edges.count(active_only=False) == before + 1, (
        "positive control failed: a landed edge did not move the count")


def test_no_row_the_floor_or_the_band_can_still_admit_is_retired_however_old(cr):
    """Clause 4: the retirement line is `BAND_FLOOR`, not the 0.85 floor.

    A 0.95 row aged 400 days still auto-approves (past the 48 h wait, exactly as
    before), and a 0.80 row aged 400 days still waits on the band gate with its
    mark — retiring it would delete a decision the band's recall A/B (#1653) has
    not finished making, which is why the band exists at all. Neither is
    `rejected`, and the row that IS retired in the same call is only there to
    prove the pass ran and made exactly one victim.
    """
    strong = _classified_aged(cr, 400, confidence=0.95)
    in_band = _classified_aged(cr, 400, confidence=0.80,
                              source="knowledge/in-band.md",
                              target="knowledge/partner-in-band.md")
    below = _classified_aged(cr, 400, confidence=0.53,
                             source="knowledge/below.md",
                             target="knowledge/partner-below.md")

    # 2 admissions: the floor's 0.95 row and the band's 0.80 row. Age retired
    # neither, because neither is under BAND_FLOOR.
    assert cr.auto_approve_strong([strong, in_band, below], band=True) == 2
    assert strong["status"] == "approved" and strong["accepted_by"] == cr.AUTO_ACCEPTED_BY
    assert in_band["status"] == "approved" and in_band["accepted_by"] == cr.BAND_ACCEPTED_BY, (
        "the band must still admit its own rows at any age, or this gate has "
        "quietly become a floor raise")
    assert below["status"] == cr.REJECTED_STATUS, below
    statuses = [p["status"] for p in (strong, in_band, below)]
    assert statuses.count(cr.REJECTED_STATUS) == 1, statuses

    # And band OFF, the in-band row keeps waiting rather than being retired.
    in_band_off = _classified_aged(cr, 400, confidence=0.80)
    assert cr.auto_approve_strong([in_band_off]) == 0
    assert in_band_off["status"] == "pending" and in_band_off[cr.AWAITING_REVIEW_FIELD]


def test_the_approve_line_reports_retired_rows_beside_the_other_three_counts(
        cr, tmp_path, monkeypatch, capsys, store):
    """Clause 5: `below_floor` counts only `pending` rows, so every retirement
    shrinks it by one. Without this suffix the pool #1364 made visible would
    empty out of the report while the same rows sat one status over, and the owed
    check on the 30-day bound would have nothing to read.

    All four numbers in one run: 1 auto-approved, 1 still below the floor, 1 band
    admission, 1 retirement. Landing is stubbed and only landing, as in #1653's
    reporter test, because this node is about the line.
    """
    proposals = [
        _classified_aged(cr, 40, confidence=0.53),
        _classified_aged(cr, 3, confidence=0.53, source="knowledge/b.md",
                         target="knowledge/c.md"),
        _classified_aged(cr, 3, confidence=0.80, source="knowledge/c.md",
                         target="knowledge/a.md"),
        _classified_aged(cr, 3, confidence=0.95, source="knowledge/a.md",
                         target="knowledge/c.md"),
    ]
    monkeypatch.setattr(cr, "PROPOSALS_FILE", _stage2_props(tmp_path, proposals))
    monkeypatch.setattr(cr, "RELATIONS_INDEX", tmp_path / "i.json")
    monkeypatch.setattr(cr, "land_approved_edges", lambda proposals: 0)

    capsys.readouterr()
    cr.cmd_approve(band=True)
    out = capsys.readouterr().out

    m = re.search(r"^Auto-approve floor (\S+): auto-approved (\d+) \| (\d+) "
                  r"LLM-classified below the floor.*\| (\d+) admitted by the "
                  r"(\S+) band \(rank-capped, expiring\) \| (\d+) below-floor rows "
                  r"retired unreviewed after (\S+)$", out, re.M)
    assert m, (
        "the acceptance line does not carry the retired count beside the "
        f"auto-approved, below-floor and band numbers:\n{out}")
    assert m.groups() == ("0.85", "1", "1", "1", "0.7-0.85", "1", "30d"), (
        f"expected 1 auto-approved, 1 still below the floor, 1 band admission and "
        f"1 retired after 30d, got {m.groups()}:\n{out}")

    # A run with nothing to retire grows no suffix, so the pre-#1842 sentence is
    # still byte-identical and nothing downstream of this line has to relearn it.
    young = [_classified_aged(cr, 3, confidence=0.53)]
    assert cr.auto_approve_strong(young) == 0
    plain = cr.format_acceptance_band(young)
    assert "retired" not in plain, plain
    assert plain == ("Auto-approve floor 0.85: auto-approved 0 "
                     "| 1 LLM-classified below the floor, awaiting a review that "
                     "does not exist"), plain


def test_the_retired_suffix_prints_on_a_floor_only_night_as_step4_now_says(
        cr, monkeypatch, capsys, tmp_path):
    """#3521 clause 4, across the seam between the page and the process.

    Step 4 now tells the reporter that the retired suffix "needs no flag to appear"
    and that its number is the cumulative count of the file's `status: "rejected"`
    rows. That is a claim about output, so it is checked against output: one aged
    0.53 row, the same pool run twice, `--approve-strong` alone and then with
    `--approve-band`, and the acceptance line must come out identical — the suffix
    grows for the floor-only night exactly as it grows for the band-enabled one,
    which is what made `run_51_20261027_080655`'s print a witness at all. The
    identity is also the no-regression half of this clause: #3521 changed prose and
    no code, and the line a run prints when it retires nothing stays as #1842
    shipped it (pinned by the node above).
    """
    def _acceptance_line(**kw) -> str:
        proposals = tmp_path / "p.json"
        proposals.write_text(json.dumps(
            {"watermark": {},
             "proposals": [_classified_aged(cr, 400, confidence=0.53)],
             "stats": {}}), encoding="utf-8")
        monkeypatch.setattr(cr, "PROPOSALS_FILE", proposals)
        monkeypatch.setattr(cr, "RELATIONS_INDEX", tmp_path / "i.json")
        # Stubbed landing, as in the two reporter nodes above: nothing here is
        # approved (0.53 clears neither gate), so this only guards the store.
        monkeypatch.setattr(cr, "land_approved_edges", lambda proposals: 0)
        capsys.readouterr()
        cr.cmd_approve(**kw)
        out = capsys.readouterr().out
        line = [ln for ln in out.splitlines() if ln.startswith("Auto-approve floor")]
        assert len(line) == 1, f"the approve run printed no single acceptance line:\n{out}"
        return line[0]

    suffix = " | 1 below-floor rows retired unreviewed after 30d"
    nightly = _acceptance_line()
    assert nightly.endswith(suffix), (
        f"a floor-only night that retired one aged row printed no retired suffix, "
        f"so the page's witness night could not have printed one either: {nightly}")
    assert "admitted by the" not in nightly, (
        f"the acceptance line grew a band suffix over a pool holding no band row, so "
        f"the line is not the pure file count the page describes: {nightly}")
    assert nightly == _acceptance_line(band=True), (
        "the acceptance line changed with the band flag, so the retired count is not "
        f"the flag-independent file count step 4 says it is: {nightly}")


# ── #3364: the two stage commands were two unlocked whole-file writers ────────

def _pair_rows(store, source, target):
    """Active `conversation`-origin rows on one pair, either direction.

    Either direction because Stage 1 aggregates co-occurrence without a direction,
    so `(a, b)` and `(b, a)` are one pair; the defect #3364 closes is two live rows
    on one pair, which a direction-sensitive lookup cannot see.
    """
    return [dict(r) for r in store.conn.execute(
        "select id, source, target, type from edges "
        "where origin='conversation' and expired_at is null "
        "and ((source=? and target=?) or (source=? and target=?))",
        (source, target, target, source))]


def test_a_stale_stage2_save_leaves_an_approval_that_landed_mid_run_stamped(
        store, cr, tmp_path, monkeypatch, capsys):
    """Clause 1: Stage 2's closing save cannot un-stamp an approval that landed
    while it was running, with both commands entered through their real entry points.

    The 2026-10-25 night, from #51's own log: `--classify` was launched as a
    background Bash task (0-byte log, and a tool call that timed out at 120 s, in
    `~/lloyd-data/autonomy-runs/51/run_51_20261026_060007.md`) while
    `--approve-strong` ran in the foreground inside the same minute. The file ended
    with 562 approvals carrying `edge_id` against 568 `conversation` edges in the
    store: six approvals deleted by whichever command saved last, their edges still
    written.

    The overlap is injected at the call the real Stage 2 spends minutes inside —
    `classify_relationship`, one HTTP round trip per proposal to the classifier —
    which is the window the backgrounded run sat in while the approve run
    committed. At base `save_proposals` was
    `PROPOSALS_FILE.write_text(json.dumps(data, indent=2))`, so the copy Stage 2
    loaded before the approval existed rewrote every row in the file from memory.
    """
    classified_src, classified_tgt = "knowledge/a.md", "knowledge/b.md"
    approved_src, approved_tgt = "knowledge/c.md", "knowledge/d.md"
    candidate = _needle_test_proposal(classified_src, classified_tgt, "race_c1")
    approvable = _aged_proposal(cr, source=approved_src, target=approved_tgt)
    # Only the candidate's trajectory exists, so `prune_unclassifiable` names the
    # other row for deletion in the same save: the approve run's approval has to
    # survive both the stale copy AND a deletion request for its row.
    _session_file(tmp_path, _asked(f"compare {classified_src} and {classified_tgt}"),
                  _answered(f"{classified_src} and {classified_tgt} cover one subject"),
                  key="race_c1")
    props = _stage2_props(tmp_path, [candidate, approvable])
    monkeypatch.setattr(cr, "PROPOSALS_FILE", props)
    monkeypatch.setattr(cr, "LLOYD_SESSIONS", tmp_path)
    monkeypatch.setattr(cr, "RELATIONS_INDEX", tmp_path / "no-index.json")

    def approve_while_stage2_waits(source, target, context, endpoint=None, model=None):
        cr.cmd_approve()
        return {"type": "related-to", "reason": "read together", "confidence": 0.95}

    monkeypatch.setattr(cr, "classify_relationship", approve_while_stage2_waits)
    monkeypatch.setattr(cr, "resolve_llm_target",
                        lambda: ("http://127.0.0.1:1/v1/chat/completions", "fixture"))

    cr.cmd_classify()
    capsys.readouterr()

    rows = {tuple(sorted((r["source"], r["target"]))): r
            for r in json.loads(props.read_text())["proposals"]}
    landed_row = rows[tuple(sorted((approved_src, approved_tgt)))]
    assert landed_row["status"] == "approved", (
        "the approve run's approval did not survive Stage 2's later save: a save "
        "writes the copy it loaded before the approval existed over the file instead "
        "of merging against what is on disk")
    assert landed_row.get("edge_id"), (
        "the approval kept its status but lost its `edge_id`, which is the field "
        "`land_approved_edges` skips on — without the stamp the pair is landable "
        "again while its edge is still in the store")
    classified_row = rows[tuple(sorted((classified_src, classified_tgt)))]
    assert classified_row["classification_source"] == "llm", (
        "the merge threw away Stage 2's own verdict; protecting the other writer's "
        "approval must not mean the file wins every field")
    assert cr.count_store_conversation_edges() == 1, (
        "the run wrote more than the one edge the approve run authorised")


def test_no_save_can_write_the_proposals_file_with_fewer_rows_than_it_found(
        store, cr, tmp_path, monkeypatch, capsys):
    """Clause 2: neither an empty read nor a torn one may cost the file its set —
    the live file holds 1,143 proposals, and tonight's race lost 6 stamps while this
    path was still able to lose all of them.

    Two shapes of the same unlocked writer. (a) The bytes parse and the caller's set
    is empty: `load_proposals` swallows `JSONDecodeError` and returns a fresh
    `{proposals: []}`, so any process that read the 965 KB file mid-`write_text`
    held nothing, and its next save wrote that nothing back as the corpus. (b) The
    bytes do not parse at all: the save refuses, because "damaged" and "gone" are
    different states and only one of them is repairable.
    """
    props = _approve_world(cr, tmp_path, monkeypatch, [
        _aged_proposal(cr),
        _aged_proposal(cr, source="knowledge/c.md", target="knowledge/d.md"),
        _aged_proposal(cr, source="knowledge/e.md", target="knowledge/f.md",
                       confidence=0.50)])
    capsys.readouterr()
    assert len(json.loads(props.read_text())["proposals"]) == 3

    # (a) the caller loaded the file, then lost its rows to a swallowed parse error.
    cr.save_proposals({**json.loads(props.read_text()), "proposals": []})
    survivor_keys = {tuple(sorted((r["source"], r["target"])))
                     for r in json.loads(props.read_text())["proposals"]}
    assert len(survivor_keys) == 3, (
        "a save holding no proposals replaced the file with none: the merge has to "
        "treat an absent row as 'loaded before this existed', never as 'removed'")

    # (b) the bytes on disk are a torn read of a bigger set: refuse, keep the bytes.
    torn = '{"watermark": {"sessions_processed": 41}, "proposals": [{"source": '
    props.write_text(torn)
    with pytest.raises(RuntimeError) as raised:
        cr.cmd_approve()
    assert "do not parse" in str(raised.value), (
        f"the save accepted torn bytes instead of refusing: {raised.value}")
    assert props.read_text() == torn, (
        "the refusal still rewrote the file, which is the loss the refusal exists to "
        "prevent")


def test_re_approving_a_landed_pair_under_another_type_stamps_the_existing_edge(
        store, cr):
    """Clause 3: one active conversation edge per pair, whichever relation type the
    proposal now carries.

    `land_approved_edges` deduped only on the proposal's own `edge_id`, and
    `edges.add` looks the pair up by `source`, `target` AND `type` — so a proposal
    that lost its stamp and was re-classified under a second relation inserted a
    second live row on one pair, the #1161 class the store guards elsewhere with
    `retype`. The base probe is this exact shape: remove the stamp, change the type,
    call it twice, read two rows.
    """
    proposal = _aged_proposal(cr)
    proposal["status"] = "approved"
    assert cr.land_approved_edges([proposal]) == 1
    first = _conversation_edge(store)

    # What the 2026-10-25 race left behind: the row reads `approved`, its stamp is
    # gone, and a later Stage 2 has re-typed the pair.
    proposal.pop("edge_id", None)
    proposal["type"] = "supersedes"
    assert cr.land_approved_edges([proposal]) == 0, (
        "the re-run counted an insert for an edge it did not create, which is what "
        "made the nightly 'Edges landed in the store' line disagree with the store")
    rows = _pair_rows(store, "knowledge/a.md", "knowledge/b.md")
    assert len(rows) == 1, (
        f"one pair now carries {len(rows)} active conversation edges: {rows}")
    assert rows[0]["id"] == first["id"] == proposal["edge_id"], (
        "the proposal was not stamped with the edge that already exists for its "
        "pair, so the file and the store still disagree about that pair")


def test_an_approve_run_that_dedupes_rows_still_deletes_them_and_says_the_number(
        store, cr, tmp_path, monkeypatch, capsys):
    """The deletion a save is allowed to make still happens, with its count named.

    The merge could just as well have been written as "the file never loses a row",
    which would have made the relations-index dedupe a permanent no-op and let #51
    re-approve pairs the vault already records. `dropped` is the caller saying which
    pairs it removed on purpose, and the number has to be the count of that set: the
    line used to subtract two list lengths, which under-counted as soon as one pair
    appeared twice.
    """
    dup_one = _aged_proposal(cr, source="knowledge/old-a.md",
                             target="knowledge/old-b.md", confidence=0.50)
    dup_two = _aged_proposal(cr, source="knowledge/old-c.md",
                             target="knowledge/old-d.md", confidence=0.50)
    keeper = _aged_proposal(cr, source="knowledge/new-a.md",
                            target="knowledge/new-b.md", confidence=0.50)
    props = _approve_world(cr, tmp_path, monkeypatch, [dup_one, dup_two, keeper])
    index = tmp_path / "relations-index.json"
    index.write_text(json.dumps({"relationships": [
        {"source": "knowledge/old-a.md", "target": "knowledge/old-b.md"},
        {"source": "knowledge/old-c.md", "target": "knowledge/old-d.md"}]}))
    monkeypatch.setattr(cr, "RELATIONS_INDEX", index)
    capsys.readouterr()

    cr.cmd_approve()
    out = capsys.readouterr().out
    keys = {tuple(sorted((r["source"], r["target"])))
            for r in json.loads(props.read_text())["proposals"]}
    assert ("knowledge/old-a.md", "knowledge/old-b.md") not in keys
    assert ("knowledge/old-c.md", "knowledge/old-d.md") not in keys
    assert ("knowledge/new-a.md", "knowledge/new-b.md") in keys, (
        "the merge kept a row the run had deliberately deduplicated away")
    assert "Deduplicated against relations-index: 2 dropped" in out, (
        f"the run did not name the deletions it made: {out!r}")


def test_the_approve_run_reports_the_stamps_its_own_save_left_against_the_store(
        store, cr, tmp_path, monkeypatch, capsys):
    """Clause 4: the report surface carries the file-vs-store comparison, so a night
    like 2026-10-25 is visible in #51's own report instead of only to someone who
    counted the store by hand.

    The night the item was filed, the run printed `Edges landed in the store: 6` and
    `Conversation edges in the store: 568` while the file held 562 stamped
    approvals — six approvals the classify run had deleted. Neither printed number
    described the file, so nothing on the surface said the two disagreed.
    """
    props = _approve_world(cr, tmp_path, monkeypatch,
                           [_aged_proposal(cr, classification_source="llm",
                                           confidence=0.95)])
    cr.cmd_approve()
    out = capsys.readouterr().out
    assert ("Approval stamps in the file (approved rows carrying an edge_id): 1" in out), (
        f"the run never reported what its own save left in the file: {out!r}")
    assert "DIVERGENCE" not in out, (
        "the run called a clean file a divergence:\n" + out)

    # The filed shape: an edge in the store whose approval the file lost. Matched
    # by hand here because producing it any other way would need the race.
    assert store.edges.add({"source": "knowledge/lost.md",
                            "target": "knowledge/gone.md", "type": "related_to",
                            "provenance": "INFERRED", "confidence": 0.95},
                           origin=cr.EDGE_ORIGIN) > 0
    cr.cmd_approve()
    out = capsys.readouterr().out
    assert "DIVERGENCE" in out, (
        "the file and the store disagree and the report says nothing about it:\n" + out)
    assert "the proposals file holds 1 approved row(s) carrying an edge_id" in out
    assert "the store holds 2 conversation-origin edges" in out, (
        "the divergence line names one side only; both numbers are what makes it "
        "checkable: " + out)
    assert sum(1 for r in json.loads(props.read_text())["proposals"]
               if r.get("edge_id")) == 1, (
        "the file itself does not hold the count the line printed")


def _stamped_proposal(cr, source, target, edge_id, typ="supersedes"):
    """An approved proposal row carrying an `edge_id` — the state a landed pair is
    left in, and the only thing `count_file_approval_stamps` counts."""
    return _aged_proposal(cr, source=source, target=target, type=typ,
                          status="approved", edge_id=int(edge_id),
                          classification_source="llm", confidence=0.95)


def _stale_supersedes_row(store, cr, source, target):
    """A `supersedes` row that landed pointing from the OLDER document.

    That is the state that existed before #4914 fixed the emit path, and the only
    input `cmd_fix_directions` acts on, so the correction in the tests below is the
    real command rather than a hand-made expired row. `source` must carry the
    earlier date: `orient_relation` reads the dates out of the paths."""
    edge_id = int(store.edges.add(
        {"source": source, "target": target, "type": "supersedes",
         "provenance": "INFERRED", "confidence": 0.95}, origin=cr.EDGE_ORIGIN))
    assert edge_id > 0
    return edge_id


def test_direction_fix_expired_rows_do_not_open_a_file_vs_store_divergence(
        store, cr, tmp_path, monkeypatch, capsys):
    """Clauses 1 and 4: a row the #4914 direction correction expired is not a
    disagreement, and the report says what it set aside.

    `retype` moves a corrected pair to a new row and leaves the original behind
    expired with `DIRECTION_FIX_REASON`, while the approving proposal keeps its one
    `edge_id` — so the original is a store row that can never be stamped and never
    leaves. Counting it against the file made the #3364 line fire every night on a
    standing gap of 8 then 9, and two #51 reports read that permanent red as a stamp
    clobber that had not happened. Two corrections are built rather than one: the
    class grows with every `--fix-directions` run, so a set-aside that happened to
    match a single row would pass this test and still fire nightly.
    """
    pair_one = ("knowledge/2026-01-01-old.md", "knowledge/2026-11-27-new.md")
    pair_two = ("knowledge/2026-02-01-earlier.md", "knowledge/2026-11-27-newer.md")
    originals = [_stale_supersedes_row(store, cr, *pair_one),
                 _stale_supersedes_row(store, cr, *pair_two)]
    props = _approve_world(cr, tmp_path, monkeypatch, [
        _stamped_proposal(cr, pair_one[0], pair_one[1], originals[0]),
        _stamped_proposal(cr, pair_two[0], pair_two[1], originals[1])])
    capsys.readouterr()

    cr.cmd_approve()
    out = capsys.readouterr().out
    assert "DIVERGENCE" not in out, (
        "one stamped row per store row is the clean state:\n" + out)

    cr.cmd_fix_directions()
    capsys.readouterr()
    for edge_id in originals:
        row = dict(store.edges.by_id(edge_id))
        assert row["expired_at"], f"the correction did not expire row {edge_id}"
        assert row["expired_reason"] == cr.DIRECTION_FIX_REASON, row["expired_reason"]

    # Two live corrected rows, two expired originals, two file stamps: the raw
    # store count is 4 and the file holds 2, so the bare comparison still fires.
    cr.cmd_approve()
    out = capsys.readouterr().out
    assert "DIVERGENCE" not in out, (
        "the direction-fix originals were compared against the file again:\n" + out)
    assert "Conversation edges in the store: 4" in out, (
        "the store read-back must stay raw while the comparison is narrowed:\n" + out)
    assert ("Approval stamps in the file (approved rows carrying an edge_id): 2"
            in out), out
    assert (f"2 {cr.EDGE_ORIGIN}-origin row(s) expired as {cr.DIRECTION_FIX_REASON} "
            f"are set aside from the comparison: 4 - 2 = 2 store row(s) against 2 "
            f"file stamp(s)") in out, (
        "the run set rows aside silently: the reader has to be able to reconcile "
        "the two printed numbers from the report alone:\n" + out)
    assert sum(1 for r in json.loads(props.read_text())["proposals"]
               if r.get("edge_id")) == 2, (
        "the file itself does not hold the stamp count the line printed")


def test_any_other_cause_still_prints_the_file_vs_store_divergence_line(
        store, cr, tmp_path, monkeypatch, capsys):
    """Clause 2: the set-aside is keyed on one reason, so every other cause of a
    disagreement still prints the line, naming both counts.

    The shape that has to survive is an expired row of a DIFFERENT reason — a band
    edge whose stamp moved is exactly that — because a set-aside written on
    "expired" rather than on `DIRECTION_FIX_REASON` would swallow it and re-open the
    blind spot with a wider one. A live row with no stamp is the #3364 shape the
    line was written for, checked here with a direction-fix original already in the
    store, so the clause is pinned through the new branch rather than around it.
    """
    pair = ("knowledge/2026-01-01-old.md", "knowledge/2026-11-27-new.md")
    original = _stale_supersedes_row(store, cr, *pair)
    _approve_world(cr, tmp_path, monkeypatch,
                   [_stamped_proposal(cr, pair[0], pair[1], original)])
    cr.cmd_fix_directions()
    capsys.readouterr()
    cr.cmd_approve()
    out = capsys.readouterr().out
    assert "DIVERGENCE" not in out, (
        f"the direction-fix baseline itself diverged:\n{out}")

    # (a) an expired row whose reason is the band's TTL, with no stamp behind it.
    band_edge = int(store.edges.add(
        {"source": "knowledge/band-a.md", "target": "knowledge/band-b.md",
         "type": "related_to", "provenance": "INFERRED", "confidence": 0.78},
        origin=cr.EDGE_ORIGIN))
    assert store.edges.expire(band_edge, cr.BAND_EXPIRY_REASON)
    cr.cmd_approve()
    out = capsys.readouterr().out
    assert "DIVERGENCE" in out, (
        "an expired row of another reason was set aside with the direction-fix "
        "rows:\n" + out)
    assert "the proposals file holds 1 approved row(s) carrying an edge_id" in out
    assert "the store holds 3 conversation-origin edges" in out, (
        "the divergence line names one side only; both numbers are what makes it "
        "checkable: " + out)

    # (b) plus a LIVE row no approval authorises: the #3364 shape.
    assert store.edges.add({"source": "knowledge/lost.md",
                            "target": "knowledge/gone.md", "type": "related_to",
                            "provenance": "INFERRED", "confidence": 0.95},
                           origin=cr.EDGE_ORIGIN) > 0
    cr.cmd_approve()
    out = capsys.readouterr().out
    assert "DIVERGENCE" in out, (
        "a live store row with no stamp stopped being a divergence:\n" + out)
    assert "the proposals file holds 1 approved row(s) carrying an edge_id" in out
    assert "the store holds 4 conversation-origin edges" in out, (
        "the divergence line names one side only; both numbers are what makes it "
        "checkable: " + out)


def test_the_store_read_back_counts_expired_rows_the_divergence_comparison_sets_aside(
        store, cr, tmp_path, monkeypatch, capsys):
    """Clause 3: narrowing the comparison leaves `Conversation edges in the store:
    N` and `count_store_conversation_edges()` counting every row of this origin,
    expired included.

    That number is #1584's and #1664's edge-loss tripwire, and its docstring says
    the raw total is deliberate — a rebuild `swap` that quarantines the store shows
    up here as a drop. Folding the exclusion into the counter would have made the
    night that loses rows look like a smaller, healthier store, so the exclusion
    lives only where the file is weighed against the store. The world is the live
    arithmetic in miniature — one corrected pair, one band row that keeps its stamp
    — the shape in which 1,347 live + 10 band + 9 originals balanced exactly.
    """
    pair = ("knowledge/2026-01-01-old.md", "knowledge/2026-11-27-new.md")
    original = _stale_supersedes_row(store, cr, *pair)
    band_edge = int(store.edges.add(
        {"source": "knowledge/band-a.md", "target": "knowledge/band-b.md",
         "type": "related_to", "provenance": "INFERRED", "confidence": 0.78},
        origin=cr.EDGE_ORIGIN))
    assert store.edges.expire(band_edge, cr.BAND_EXPIRY_REASON)
    _approve_world(cr, tmp_path, monkeypatch, [
        _stamped_proposal(cr, pair[0], pair[1], original),
        _stamped_proposal(cr, "knowledge/band-a.md", "knowledge/band-b.md",
                          band_edge, typ="related-to")])
    cr.cmd_fix_directions()
    capsys.readouterr()

    # 1 corrected live row + 1 expired direction-fix original + 1 expired band row.
    assert cr.count_store_conversation_edges() == 3, (
        "the counter stopped reporting expired rows, which is the #1584 tripwire "
        "losing its raw total")
    cr.cmd_approve()
    out = capsys.readouterr().out
    assert "Conversation edges in the store: 3" in out, (
        "the read-back line was narrowed alongside the comparison:\n" + out)
    assert "Approval stamps in the file (approved rows carrying an edge_id): 2" in out
    assert "DIVERGENCE" not in out, (
        "the balanced shape — every live row stamped, the band row keeping its "
        f"stamp, 1 original set aside — printed a divergence anyway:\n{out}")
    assert (f"1 {cr.EDGE_ORIGIN}-origin row(s) expired as {cr.DIRECTION_FIX_REASON} "
            f"are set aside from the comparison: 3 - 1 = 2 store row(s) against 2 "
            f"file stamp(s)") in out, out


def test_a_reverse_order_copy_of_an_approved_pair_merges_into_the_one_row(
        store, cr, tmp_path, monkeypatch, capsys):
    """The merge's identity is the UNORDERED pair, which is what makes the store-side
    guard and the file agree about what "one pair" is.

    Stage 1 aggregates co-occurrence without a direction, so the same pair can reach
    the file as `(a, b)` from one run and `(b, a)` from another. With an ordered key
    the merge would keep both rows — two live proposals for one pair, one of them the
    approval — while `_active_conversation_edge` still counted that pair as one and
    refused to land the second, so the file and the store would disagree about the
    pair's size forever. The live file holds 1,143 rows and 1,143 distinct pairs in
    either spelling today, so this is the shape the key has to survive, not one it
    has already been paid for by.
    """
    props = _approve_world(cr, tmp_path, monkeypatch,
                           [_aged_proposal(cr, source="knowledge/x.md",
                                            target="knowledge/y.md",
                                            classification_source="llm")])
    cr.cmd_approve()
    capsys.readouterr()
    on_disk = json.loads(props.read_text())
    landed = [r for r in on_disk["proposals"] if r.get("edge_id")]
    assert len(landed) == 1 and landed[0]["status"] == "approved"

    stale = json.loads(json.dumps(on_disk))
    stale["proposals"] = [{"source": "knowledge/y.md", "target": "knowledge/x.md",
                           "status": "pending", "type": "related-to",
                           "confidence": 0.95,
                           "reason": "the reverse-order copy",
                           "proposed_at": landed[0]["proposed_at"]}]
    cr.save_proposals(stale)

    rows = [r for r in json.loads(props.read_text())["proposals"]
            if {r["source"], r["target"]} == {"knowledge/x.md", "knowledge/y.md"}]
    assert len(rows) == 1, (
        f"one pair is held by {len(rows)} proposals: an ordered merge key reads the "
        f"reverse spelling as a different pair and appends the stale row beside the "
        f"approval: {rows}")
    assert rows[0]["status"] == "approved" and rows[0].get("edge_id"), (
        f"the reverse-order copy un-stamped the approval: {rows[0]}")
    assert cr.count_file_approval_stamps() == 1


# ── #4755: --stats prints the Stage-2 gate figure ────────────────────────────
#
# `--stats` printed `By classification: {'llm': N, 'co-access': M}`, a CUMULATIVE
# count over every night, while the Stage-2 gate asks about pending rows whose
# weight clears 0.5 — and `aggregate_weight` lives inside `evidence`, not at the
# row's top level. So task #51's operator derived it from the JSON, a first pass
# of `p.get('aggregate_weight')` returned None on all 2183 rows, and the nightly
# reported `unclassified >=0.5: 0`: a clean-looking false zero that skips Stage 2
# and silently stops the edge set growing. Each test below names its #4755 clause.

_STAGE2_GATE_RE = re.compile(
    r"^Stage-2 gate: (\d+) co-access rows with evidence\.aggregate_weight "
    r">= (\S+) cumulative, of which (\d+) pending", re.M)


def _coaccess_proposal(**over):
    """An unclassified Stage-1 proposal, with `aggregate_weight` inside `evidence`
    exactly where `cmd_incremental` writes it (#4755). `aggregate_weight=` is
    therefore routed INTO `evidence`, not onto the row: a fixture that set it at
    the top level would be writing the spelling the naive derivation reads and
    that no live row carries, and every gate count below would be wrong. A test
    that wants the top-level spelling says so with a literal dict."""
    p = {"source": "knowledge/a.md", "target": "knowledge/b.md",
         "status": "pending", "type": "related-to", "confidence": 0.35,
         "reason": "", "signal_strength": "moderate",
         "classification_source": "co-access",
         "evidence": {"co_access_count": 2, "session_count": 2,
                      "aggregate_weight": 0.7,
                      "sessions": ["20260910_010203_abc"]},
         "proposed_at": "2026-09-10T01:01:01+00:00"}
    weight = over.pop("aggregate_weight", None)
    p.update(over)
    if weight is not None:
        p["evidence"]["aggregate_weight"] = weight
    return p


def _stage2_gate_line(out):
    """The one gate line in `--stats` output, as its three figures, or fail."""
    assert len(re.findall(r"^Stage-2 gate:", out, re.M)) == 1, (
        f"the gate figure must be exactly one line per run — two would let a "
        f"grep -c read as one and an awk take the first:\n{out}")
    m = _STAGE2_GATE_RE.search(out)
    assert m, (f"no Stage-2 gate figure in --stats output; step 2 of "
               f"conversation-relation-linking has nothing to read:\n{out}")
    return m.groups()


def test_stats_prints_the_stage2_gate_line_even_with_no_proposals(
        cr, tmp_path, monkeypatch, capsys):
    """Clause 1: the line prints on every run, including an empty proposals file,
    where both figures are 0 and the threshold 0.5 is named in the text. A line
    that only prints when there is something to report is indistinguishable from
    the false zero it replaces — `grep -c` returns 0 either way."""
    monkeypatch.setattr(cr, "PROPOSALS_FILE", _stage2_props(tmp_path, []))

    cr.cmd_stats()

    out = capsys.readouterr().out
    over, threshold, pending = _stage2_gate_line(out)
    assert (over, threshold, pending) == ("0", "0.5", "0"), (
        "an empty proposals file must print 0 over threshold and 0 pending, and "
        f"name the threshold value itself, got {(over, threshold, pending)}")


def test_the_gate_line_counts_over_threshold_rows_and_pending_ones_separately(
        cr, tmp_path, monkeypatch, capsys):
    """Clause 2 + 4: two figures on one line. Three pending co-access rows at
    0.4 / 0.5 / 1.2 and one pending `llm` row at 1.2 give pending-figure 2 — the
    threshold is `>=`, so 0.5 clears it and 0.4 does not, and a row Stage 2 has
    already classified is not an unclassified candidate however heavy it is. Two
    terminal rows over threshold (skipped-no-context, rejected) are in the
    cumulative figure and NOT in the pending one, which is the number Stage 2
    would act on: on the live file 2026-12-01 all 221 over-threshold co-access
    rows are terminal, so the cumulative 221 reads as work waiting when the real
    figure is 0."""
    monkeypatch.setattr(cr, "PROPOSALS_FILE", _stage2_props(tmp_path, [
        _coaccess_proposal(target="knowledge/under.md", aggregate_weight=0.4),
        _coaccess_proposal(target="knowledge/exactly.md",
                           aggregate_weight=0.5),
        _coaccess_proposal(target="knowledge/heavy.md", aggregate_weight=1.2),
        _coaccess_proposal(target="knowledge/typed.md", aggregate_weight=1.2,
                           classification_source="llm"),
        _coaccess_proposal(target="knowledge/dead-a.md", aggregate_weight=1.2,
                           status="skipped-no-context"),
        _coaccess_proposal(target="knowledge/dead-b.md", aggregate_weight=1.2,
                           status="rejected"),
    ]))

    cr.cmd_stats()

    out = capsys.readouterr().out
    over, threshold, pending = _stage2_gate_line(out)
    assert (over, threshold, pending) == ("4", "0.5", "2"), (
        f"4 rows clear 0.5 (0.4 excluded, the llm row excluded), of which 2 are "
        f"pending; the skipped-no-context and rejected rows belong to the "
        f"cumulative figure only, got {(over, threshold, pending)}:\n{out}")


def test_the_printed_pending_figure_is_the_batch_cmd_classify_would_take(
        cr, tmp_path, monkeypatch, capsys):
    """Clause 3: one predicate, both readers. 41 pending over-threshold co-access
    rows — one more than MAX_CLASSIFY_PER_RUN, so the figure printed by --stats
    is the pre-cap candidate count, not what one run happens to drain. The same
    rows go to `cmd_classify`, whose candidate list is captured at the point it
    is built: the printed pending figure must EQUAL that list's length, or the
    line is a second opinion about the gate rather than the gate."""
    rows = [_coaccess_proposal(source=f"knowledge/src-{i}.md",
                               aggregate_weight=0.6)
            for i in range(41)]
    monkeypatch.setattr(cr, "PROPOSALS_FILE",
                        _stage2_props(tmp_path, rows))
    monkeypatch.setattr(cr, "resolve_llm_target",
                        lambda *a, **k: ("http://127.0.0.1:9/v1", "test-model"))
    taken = []

    def capture(candidates):
        taken.extend(candidates)
        return [], 0, 0            # terminal-empty: Stage 2 stops after the capture

    monkeypatch.setattr(cr, "prune_unclassifiable", capture)

    cr.cmd_classify()
    capsys.readouterr()
    cr.cmd_stats()

    over, threshold, pending = _stage2_gate_line(capsys.readouterr().out)
    assert len(taken) == 41, (
        "Stage 2 was offered all 41 rows before the per-run cap of "
        f"{cr.MAX_CLASSIFY_PER_RUN}, got {len(taken)}")
    assert (over, threshold, pending) == ("41", "0.5", "41"), (
        f"the printed pending figure must equal that 41-row candidate list, got "
        f"{(over, threshold, pending)}")
    assert int(pending) == len(taken), (
        f"the line printed {pending} while Stage 2 built a list of {len(taken)}: "
        f"two predicates reading the gate can disagree, which is the bug")


def test_a_weight_held_outside_evidence_counts_for_neither(
        cr, tmp_path, monkeypatch, capsys):
    """Clause 3's other edge: the weight Stage 2 acts on is the one Stage 1
    saves, inside `evidence`. A row carrying `aggregate_weight` only at the top
    level — the spelling a naive derivation reads, and the one that produced the
    false zero — is counted by NEITHER figure and is not offered to Stage 2
    either. The live file has 0 of 2183 rows with a top-level weight, so a
    predicate that ORed the two spellings would invent candidates Stage 2 then
    mis-scores with `p['evidence']['aggregate_weight']`."""
    rows = [
        {"source": "knowledge/a.md", "target": "knowledge/b.md",
         "status": "pending", "type": "related-to", "confidence": 0.35,
         "reason": "", "classification_source": "co-access",
         "aggregate_weight": 5.0,
         "evidence": {"co_access_count": 2, "sessions": ["20260910_010203_abc"]}},
        {"source": "knowledge/a.md", "target": "knowledge/c.md",
         "status": "pending", "type": "related-to", "confidence": 0.35,
         "reason": "", "classification_source": "co-access",
         "aggregate_weight": 5.0, "evidence": None},
        _coaccess_proposal(target="knowledge/d.md", aggregate_weight=0.9),
    ]
    monkeypatch.setattr(cr, "PROPOSALS_FILE", _stage2_props(tmp_path, rows))
    monkeypatch.setattr(cr, "resolve_llm_target",
                        lambda *a, **k: ("http://127.0.0.1:9/v1", "test-model"))
    taken = []
    monkeypatch.setattr(cr, "prune_unclassifiable",
                        lambda candidates: (taken.extend(candidates),
                                            ([], 0, 0))[1])

    cr.cmd_classify()
    capsys.readouterr()
    cr.cmd_stats()

    over, threshold, pending = _stage2_gate_line(capsys.readouterr().out)
    assert (over, threshold, pending) == ("1", "0.5", "1"), (
        f"only the row with 0.9 inside evidence is a candidate, got "
        f"{(over, threshold, pending)}")
    assert [p["target"] for p in taken] == ["knowledge/d.md"], (
        f"Stage 2 was handed the top-level-weight rows, which it cannot score: "
        f"{[p['target'] for p in taken]}")


def test_a_non_numeric_weight_counts_for_neither_and_raises_nothing(
        cr, tmp_path, monkeypatch, capsys):
    """Clause 3's third edge: a weight that is present but not a real number is
    counted by NEITHER figure, and one such row must not kill the nightly. A
    `float(weight)` gate would accept the string `"0.9"` and the bool `True`, and
    Stage 2 would then multiply its own un-coerced copy of that value in its
    confidence blend (`p["evidence"]["aggregate_weight"]`) and raise mid-batch —
    the same mid-night death the old inline predicate had on `evidence: null`.
    So the gate is a type test. Six unusable shapes go in — the key absent from
    `evidence`, the string `"0.9"`, `True`, an explicit null, a one-element list,
    and a weight held only at the row's top level — and only the 0.7 sitting
    inside `evidence` is counted and offered to Stage 2."""
    rows = [
        _coaccess_proposal(target="knowledge/absent.md"),
        _coaccess_proposal(target="knowledge/string.md",
                           aggregate_weight="0.9"),
        _coaccess_proposal(target="knowledge/bool.md", aggregate_weight=True),
        _coaccess_proposal(target="knowledge/null.md", aggregate_weight=0.9),
        _coaccess_proposal(target="knowledge/list.md",
                           aggregate_weight=[0.9]),
        _coaccess_proposal(target="knowledge/top-level.md",
                           aggregate_weight=0.9),
        _coaccess_proposal(target="knowledge/kept.md", aggregate_weight=0.7),
    ]
    # Three of those shapes are ones the helper cannot express through
    # `aggregate_weight=`, so they are set directly: the absent key (the helper's
    # default is a real weight, so the key is deleted after building), the
    # explicit null that `dict.get` hands back as `None` rather than as its
    # default, and the top-level-only spelling the naive derivation reads. The
    # other three — the string, the bool and the one-element list — do go through
    # the helper, which stores whatever it is handed.
    del rows[0]["evidence"]["aggregate_weight"]                 # absent key
    rows[3]["evidence"]["aggregate_weight"] = None              # explicit null
    rows[5]["aggregate_weight"] = 5.0                    # top-level-only weight
    del rows[5]["evidence"]["aggregate_weight"]
    monkeypatch.setattr(cr, "PROPOSALS_FILE", _stage2_props(tmp_path, rows))
    monkeypatch.setattr(cr, "resolve_llm_target",
                        lambda *a, **k: ("http://127.0.0.1:9/v1", "test-model"))
    taken = []
    monkeypatch.setattr(cr, "prune_unclassifiable",
                        lambda candidates: (taken.extend(candidates),
                                            ([], 0, 0))[1])

    cr.cmd_classify()                      # must not raise on any of these
    capsys.readouterr()
    cr.cmd_stats()

    over, threshold, pending = _stage2_gate_line(capsys.readouterr().out)
    assert (over, threshold, pending) == ("1", "0.5", "1"), (
        f"only the 0.7 inside evidence is a real weight over the threshold; the "
        f"absent key, the string, the bool, the null, the list and the "
        f"top-level-only 5.0 are all excluded, got {(over, threshold, pending)}")
    assert [p["target"] for p in taken] == ["knowledge/kept.md"], (
        f"Stage 2 was handed rows whose weight it cannot multiply: "
        f"{[p['target'] for p in taken]}")


def test_the_cli_stats_output_prints_the_gate_line_end_to_end(tmp_path):
    """The seam #4755 actually crosses: skill step 2 runs this script as a
    subprocess and reports what stdout says, and the item's acceptance check is
    the child's stdout piped through `grep -c 'Stage-2 gate'`. So the figure has
    to survive argparse and the child's own `LLOYD_DATA` resolution, not just an
    in-process call on a monkeypatched module global."""
    props = [
        _coaccess_proposal(aggregate_weight=0.6),
        _coaccess_proposal(target="knowledge/c.md", aggregate_weight=3.0,
                           status="skipped-no-context"),
        _coaccess_proposal(target="knowledge/d.md", aggregate_weight=0.2),
    ]
    data_root = tmp_path / "data"
    (data_root / "_pipeline").mkdir(parents=True)
    (data_root / "_pipeline" / "conversation-relation-proposals.json").write_text(
        json.dumps({"watermark": {}, "stats": {}, "proposals": props}),
        encoding="utf-8")
    env = dict(os.environ, LLOYD_DATA=str(data_root))

    r = subprocess.run([sys.executable, str(SCRIPT), "--stats"], env=env, cwd=ROOT,
                       capture_output=True, text=True, timeout=120)

    assert r.returncode == 0, r.stderr
    # The item's acceptance check, in its own shape: `--stats | grep -c
    # 'Stage-2 gate'` returns 1. Counted here the way grep -c counts it — matching
    # LINES, not occurrences — because the figure must be 1 and not 2.
    grep_c = sum(1 for line in r.stdout.splitlines() if "Stage-2 gate" in line)
    assert grep_c == 1, (f"`--stats | grep -c 'Stage-2 gate'` returned {grep_c} on "
                         f"this child's stdout, not 1:\n{r.stdout}")
    assert _stage2_gate_line(r.stdout) == ("2", "0.5", "1"), (
        "two co-access rows clear 0.5 and one of them is pending; the child "
        f"printed something else: {r.stdout}")


# ── #4778: one unusable Stage-2 reply costs one pair, not the batch ───────────

def _batch_proposal(source_skill: str, target_skill: str, tmp_path: Path) -> dict:
    """One Stage-2 candidate plus the session that makes it classifiable.

    The session is written here rather than by the caller because the two are one
    fact: `prune_unclassifiable` terminalises a proposal whose session file is gone
    or holds no window, so a batch built from proposals alone would reach
    `cmd_classify` empty and every assertion below would pass vacuously.
    """
    key = f"20261203_010101_{source_skill}"
    _session_file(tmp_path,
                  _asked(f"compare {source_skill} with {target_skill}"),
                  _skills_read(source_skill),
                  _skills_read(target_skill, call_id="call_2"),
                  _answered("both came up in the same task"),
                  key=key)
    return _needle_test_proposal(f"skills/{source_skill}/SKILL.md",
                                 f"skills/{target_skill}/SKILL.md", key)


def _scripted_llm(monkeypatch, cr, replies: dict, probe=None) -> dict:
    """A fake `/chat/completions` that answers each pair with its OWN reply.

    `_capturing_llm` answers every pair with the same well-shaped object, which is
    precisely why the rest of this file never reached #4778: the nightly dies only
    when one reply is shaped differently from the others. Here the answer is chosen
    by which document path appears in the prompt, so a test can give the middle pair
    a malformed answer and the outer two good ones.

    `probe` runs with the request body BEFORE the answer is produced. That ordering
    is the whole point of it: it is the only way to see the proposals file as it
    stood at the instant a pair was requested, which is what clause 3 asks.
    """
    captured = {"calls": []}

    class FakeResp:
        def __init__(self, content: str):
            self._content = content

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps({"choices": [{"message": {"content": self._content}}]}).encode()

    def fake_urlopen(req, timeout=None):
        body = json.loads(req.data.decode())
        if probe is not None:
            probe(body)
        captured["calls"].append({"url": req.full_url, "body": body})
        prompt = json.dumps(body)
        content = next((txt for needle, txt in replies.items() if needle in prompt),
                       json.dumps({"type": "related-to", "reason": "read together",
                                   "confidence": 0.8}))
        return FakeResp(content)

    monkeypatch.setattr(cr.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(cr, "resolve_llm_target",
                        lambda: ("http://127.0.0.1:1/v1/chat/completions", "fixture-model"))
    return captured


def _stage2_batch(cr, tmp_path, monkeypatch, proposals):
    """Wire a proposals file of `proposals` into a fresh module instance."""
    monkeypatch.setattr(cr, "LLOYD_SESSIONS", tmp_path)
    props = tmp_path / "proposals.json"
    props.write_text(json.dumps({"watermark": {}, "stats": {},
                                 "proposals": proposals}), encoding="utf-8")
    monkeypatch.setattr(cr, "PROPOSALS_FILE", props)
    return props


# ── clauses 1 and 2: the reply parser's two array shapes ─────────────────────

def test_parse_classification_adopts_the_first_object_of_an_array_reply(cr):
    """Clause 1: `[{...}]` is a verdict the model gave, and it must come back as one.

    `json.loads` accepts an array without complaint, so the `JSONDecodeError`
    fallback — which does go looking for a nested object — is never reached for this
    shape and `parsed.get` was called on a `list`. The nightly's run 2026-12-03 died
    that way twice in a row, at the sixth proposal of a 24-proposal batch, and lost
    the five classifications it had already printed.

    The fold is asserted in the same node because it is the clause: the array element
    says `depends-on` and the store's canonical spelling is `depends_on`, so a fix
    that unwrapped the array and dropped the verdict's type would still leave this
    node green only by losing the relation #1161 clause 3 exists to keep.
    """
    got = cr.parse_classification(
        '[{"type": "depends-on", "reason": "the same refactor", "confidence": 0.9}]')

    assert got == {"type": "depends_on", "reason": "the same refactor",
                   "confidence": 0.9}, got
    # A preamble element is not a verdict; the object after it is. Taking element
    # zero rather than the first object would have made this reply a skip.
    assert cr.parse_classification(
        '["scanning", {"type": "related-to", "reason": "opened together",'
        ' "confidence": 0.6}]') == {"type": "related_to",
                                    "reason": "opened together", "confidence": 0.6}
    # Fences travel with the array shape too, since the same model emits them: the
    # fence strip runs before `json.loads`, so the array inside one is still reached.
    # `supersedes` is the type here because it survives the fold unchanged and is in
    # `VALID_RELATION_TYPES`; a type outside that set is not a spelling problem and
    # falls back to the default, which would test the fallback instead.
    assert cr.parse_classification(
        '```json\n[{"type": "supersedes", "reason": "r", "confidence": 0.7}]\n```'
    )["type"] == "supersedes"


def test_parse_classification_returns_none_for_a_reply_that_carries_no_object(cr):
    """Clause 2: no object in the reply is not a crash, it is the same skip prose
    already gets.

    All five shapes below parsed past `json.loads` and reached `parsed.get` as a
    non-dict, so each one raised `AttributeError` out of `cmd_classify`'s loop. The
    caller's `if not result: … continue` is the existing, correct handling — which is
    why the fix returns None instead of inventing a default verdict: a reply that
    states nothing must not become an edge.
    """
    for text in ("[]", '["related_to"]', "[42, true]", "0.9", '"related_to"'):
        assert cr.parse_classification(text) is None, (
            f"a reply holding no object must be a skip, not a raised {text!r}")


# ── clause 3: the row is durable before the next request goes out ────────────

def test_a_classified_row_is_on_disk_before_the_next_pair_is_requested(
        cr, tmp_path, monkeypatch):
    """Clause 3: the save is per row, so the rows before a bad reply survive it.

    The pair that answers badly here is deliberately one whose reply was ALREADY a
    skip before this fix — prose with no JSON in it, which `parse_classification`
    returned `None` for at base and still does — so nothing in this node can pass on
    the parser change. What it measures is when the file was written: the probe reads
    the proposals file at each request, and the assertion is about the state visible
    at request three.

    At base the cadence was a save every tenth classified row plus one after the
    loop, so a batch of three persisted everything only at the end. That is what made
    #4778 cost 5 classifications instead of 0: the run died at row 6 of 24, between
    the first save point and the last, and `classification_source` still read
    `llm: 1962, co-access: 247` byte-identical to before it started.
    """
    first = _batch_proposal("codebase-inspection", "requesting-code-review", tmp_path)
    second = _batch_proposal("arxiv", "discord", tmp_path)
    third = _batch_proposal("songsee", "pokemon-player", tmp_path)
    props = _stage2_batch(cr, tmp_path, monkeypatch, [first, second, third])

    seen = []

    def probe(body):
        rows = json.loads(props.read_text())["proposals"]
        seen.append({r["source"]: r["classification_source"] for r in rows})

    calls = _scripted_llm(
        monkeypatch, cr,
        {"skills/arxiv/SKILL.md": "I cannot compare these two documents."},
        probe=probe)

    cr.cmd_classify()

    asked = [json.dumps(c["body"]) for c in calls["calls"]]
    order = [next(name for name in ("codebase-inspection", "arxiv", "songsee")
                  if name in body) for body in asked]
    assert order == ["codebase-inspection", "arxiv", "songsee"], (
        f"the probe's reading is only meaningful in batch order, got {order}")
    assert seen[2]["skills/codebase-inspection/SKILL.md"] == "llm", (
        "the first row was still `co-access` on disk when the third pair was "
        "requested, so a death at pair three still loses row one")
    assert seen[2]["skills/songsee/SKILL.md"] == "co-access", (
        "the row being asked about is already `llm` before its answer arrived, so "
        "the probe is reading a write that has not happened")


# ── clause 4: the batch survives the reply, and says how much it did ─────────

def test_one_array_reply_costs_one_pair_and_the_batch_still_prints_its_total(
        cr, tmp_path, monkeypatch, capsys):
    """Clause 4, across the CLI seam: `--classify` returns normally, which is the
    shell's exit 0, and prints the total the crashing night never printed.

    The middle pair answers `["related_to"]` — an array holding no object, so
    clause 2's None and the caller's skip are what the run does with it. At base the
    `AttributeError` propagated out of `main()` and the interpreter exited 1, which is
    the `EXIT=1` the item records; going through `main` rather than `cmd_classify` is
    what pins that claim instead of paraphrasing it.

    The cost of the bad reply is then exactly one row: the other two are classified
    and durable, and the skipped pair is left `pending` for a later night rather than
    terminalised, which is the existing behaviour for a reply that said nothing.
    """
    first = _batch_proposal("codebase-inspection", "requesting-code-review", tmp_path)
    second = _batch_proposal("arxiv", "discord", tmp_path)
    third = _batch_proposal("songsee", "pokemon-player", tmp_path)
    props = _stage2_batch(cr, tmp_path, monkeypatch, [first, second, third])
    calls = _scripted_llm(monkeypatch, cr,
                          {"skills/arxiv/SKILL.md": '["related_to"]'})
    monkeypatch.setattr(sys, "argv", ["conversation_relations.py", "--classify"])

    cr.main()                              # must not raise: raising is the exit 1

    out = capsys.readouterr().out
    assert len(calls["calls"]) == 3, (
        "the run stopped asking after the bad reply, so the total below is a "
        "count of a truncated batch")
    assert "Classified: 2/3" in out, out
    rows = {r["source"]: r for r in json.loads(props.read_text())["proposals"]}
    assert rows["skills/codebase-inspection/SKILL.md"]["classification_source"] == "llm"
    assert rows["skills/songsee/SKILL.md"]["classification_source"] == "llm"
    assert rows["skills/arxiv/SKILL.md"]["classification_source"] == "co-access", (
        "the pair whose reply said nothing was written as if it had been classified")
    assert rows["skills/arxiv/SKILL.md"]["status"] == "pending"


def test_an_array_reply_that_holds_an_object_lands_the_row_it_meant(
        cr, tmp_path, monkeypatch, capsys):
    """The shape the live model actually answers with, end to end.

    Clause 1 grades the parser and clause 4 grades the batch, but the nightly failure
    was an array WITH a verdict in it, so the pairing is what the 2026-12-03 batch
    needed: `[{...}]` is harvested, not skipped. Asserting the weighted confidence
    here as well is the check that the unwrapped element was really fed through the
    same path as an object reply — 0.9 from the model against the row's 0.9
    aggregate weight is 0.81, and 0.81 is over the 0.7 line that promotes the row to
    `strong`.
    """
    first = _batch_proposal("codebase-inspection", "requesting-code-review", tmp_path)
    second = _batch_proposal("arxiv", "discord", tmp_path)
    props = _stage2_batch(cr, tmp_path, monkeypatch, [first, second])
    _scripted_llm(monkeypatch, cr, {
        "skills/arxiv/SKILL.md": json.dumps(
            [{"type": "depends-on", "reason": "one refactor", "confidence": 0.9}])})

    cr.cmd_classify()

    out = capsys.readouterr().out
    assert "Classified: 2/2" in out, out
    row = [r for r in json.loads(props.read_text())["proposals"]
           if r["source"] == "skills/arxiv/SKILL.md"][0]
    assert (row["type"], row["classification_source"]) == ("depends_on", "llm"), row
    assert row["confidence"] == 0.81 and row["signal_strength"] == "strong", row


# ── #4872: an unreadable confidence is one pair's cost, not the batch's ───────

def test_an_unreadable_string_confidence_is_a_skip_and_raises_nothing(cr):
    """Clause 1: `confidence: "high"` is a reply the parser cannot read, not a crash.

    At base the coercion was `float(parsed.get("confidence", 0.5))` inline in the
    returned dict, so this reply raised `ValueError: could not convert string to
    float: 'high'` out of `parse_classification`. Nothing on the path catches it —
    `parse_classification`'s only `try` catches `json.JSONDecodeError`,
    `classify_relationship`'s handler covers the `urlopen` block alone and its
    `return parse_classification(text)` sits outside it — so the raise travelled into
    `cmd_classify`'s unguarded loop and the batch ended before its total.

    None is the answer, not the 0.5 default: `cmd_classify` decides auto-approval off
    this number (it multiplies the row's `aggregate_weight` in and marks a row
    `strong` at 0.7), so a clamp would publish a strength the model never legibly
    gave. A reply whose confidence cannot be read states nothing, which is the same
    treatment `test_parse_classification_returns_none_for_a_reply_that_carries_no_object`
    pins for a reply holding no object.
    """
    assert cr.parse_classification(json.dumps(
        {"type": "depends_on", "reason": "r", "confidence": "high"})) is None


def test_the_other_unreadable_confidences_are_skips_too(cr):
    """Clause 2: `null`, a list and a dict in the confidence field, each None.

    These three raised `TypeError`, not `ValueError` — `float()` rejects a
    `NoneType`, a `list` and a `dict` with `float() argument must be a string or a
    real number, not '<type>'` — so a fix that caught only `ValueError` would leave
    all three killing the batch. `null` is the shape to watch: it is valid JSON, so
    nothing before this point could have objected, and a `.get("confidence", 0.5)`
    default does not fire for a key that is present and null.

    Each case is one reply holding an otherwise readable verdict, which is what makes
    the None a ruling rather than a parse failure: the type and reason here are fine
    and are still discarded, because half a verdict with a guessed strength is worse
    than the pair's row staying `pending` for a later night.
    """
    for raw in (None, [0.9], {"v": 0.9}):
        reply = json.dumps({"type": "depends_on", "reason": "r",
                            "confidence": raw})
        assert cr.parse_classification(reply) is None, (
            f"a confidence of {raw!r} must be the skip, not a raised float() error")


def test_an_absent_confidence_keeps_0_5_and_a_number_keeps_the_clamp(cr):
    """Clause 3: the two readings that already worked are untouched.

    The absent key still defaults to 0.5 — the case the item records as already
    holding at base, pinned here as a no-regression guard so a fix written as
    "coerce everything I cannot recognise" could not pass clauses 1 and 2 by turning
    this into a skip too. A numeric confidence still clamps: 5 becomes 1.0 and -3
    becomes 0.0, which is existing accepted behaviour this round does not touch.

    The last two lines are the boundary of the change rather than the item's letter:
    a value `float()` CAN parse keeps its old result, so the string "0.8" is 0.8 and
    `True` is 1.0. The fix keys on whether the coercion works, not on a whitelist of
    types, which is why `"0.8"` cannot become a None and why the None cannot be
    reached by rejecting strings wholesale.
    """
    got = cr.parse_classification(json.dumps(
        {"type": "depends_on", "reason": "r"}))
    assert got == {"type": "depends_on", "reason": "r", "confidence": 0.5}, got

    for raw, want in ((5, 1.0), (-3, 0.0)):
        assert cr.parse_classification(json.dumps(
            {"type": "depends_on", "reason": "r", "confidence": raw}))[
                "confidence"] == want, raw

    assert cr.parse_classification(json.dumps(
        {"type": "depends_on", "reason": "r", "confidence": "0.8"}))[
            "confidence"] == 0.8
    assert cr.parse_classification(json.dumps(
        {"type": "depends_on", "reason": "r", "confidence": True}))[
            "confidence"] == 1.0


def test_one_unreadable_confidence_costs_one_pair_and_the_batch_prints_its_total(
        cr, tmp_path, monkeypatch, capsys):
    """Clause 4, across the same CLI seam as the #4778 sibling node above.

    The middle pair answers an object whose type and reason are perfectly readable and
    whose confidence is `"high"`. At base that raised out of `main()` — a `ValueError`,
    the interpreter's exit 1 — so the run printed no `Classified: N/M` total and the
    rows after the bad reply were never asked. Going through `main` rather than
    `cmd_classify` is what pins that exit code instead of paraphrasing it.

    The row-level assertions are what separate this from a clamp-to-0.5 fix, which
    would also let the batch finish and print the same total. `_needle_test_proposal`
    starts a row at `type None, reason "", confidence 0.0, signal_strength "weak"`, and
    a clamp would have written `depends_on` / `"a stated reason"` / 0.45 (0.5 x the
    row's 0.9 `aggregate_weight`) into it. Every field staying at its start value is
    the proof that the reply took the no-verdict skip, and the printed `Skip … LLM
    classification failed` line is that skip's own voice, not a new one.
    """
    first = _batch_proposal("codebase-inspection", "requesting-code-review", tmp_path)
    second = _batch_proposal("arxiv", "discord", tmp_path)
    third = _batch_proposal("songsee", "pokemon-player", tmp_path)
    props = _stage2_batch(cr, tmp_path, monkeypatch, [first, second, third])
    calls = _scripted_llm(monkeypatch, cr, {
        "skills/arxiv/SKILL.md": json.dumps(
            {"type": "depends-on", "reason": "a stated reason",
             "confidence": "high"})})
    monkeypatch.setattr(sys, "argv", ["conversation_relations.py", "--classify"])

    cr.main()                              # must not raise: raising is the exit 1

    out = capsys.readouterr().out
    assert len(calls["calls"]) == 3, (
        "the run stopped asking after the unreadable confidence, so the total below "
        "would be a count of a truncated batch")
    assert "Classified: 2/3" in out, out
    assert ("  Skip (skills/arxiv/SKILL.md, skills/discord/SKILL.md): "
            "LLM classification failed") in out, out

    rows = {r["source"]: r for r in json.loads(props.read_text())["proposals"]}
    assert rows["skills/codebase-inspection/SKILL.md"]["classification_source"] == "llm"
    assert rows["skills/songsee/SKILL.md"]["classification_source"] == "llm"
    skipped = rows["skills/arxiv/SKILL.md"]
    assert (skipped["type"], skipped["reason"], skipped["confidence"]) == (
        None, "", 0.0), skipped
    assert skipped["signal_strength"] == "weak", skipped
    assert skipped["classification_source"] == "co-access", (
        "the pair whose confidence could not be read was written as if it had been "
        "classified")
    assert skipped["status"] == "pending", (
        "an unreadable confidence terminalised the row; a later night can re-ask it")


# ── #4914: a direction-bearing verdict must point from the LATER-dated document ──
#
# Stage 1 hands Stage 2 its endpoints in ALPHABETICAL order (`extract_stage1`
# sorts the pair "for dedup"), and the prompt labels those slots "Document A" and
# "Document B" with every verb reading "A … B" — `"supersedes": A replaces or
# updates B`. For date-named files the alphabetical first IS the chronologically
# first, so slot A is always the OLDER note and a model that correctly judged the
# newer note to be the one doing the replacing had its verdict stored backwards,
# with its own `reason` refuting its own triple. Measured 2026-12-06 over the live
# proposals file: of 14 date-decidable `supersedes` rows, 14 were older-source and
# 0 the other way; 5 had landed as active edges at confidence 0.95, above the 0.85
# auto-approve floor, which is a strength signal and cannot see a wrong direction
# at any value. `derived_from` measured 4 of 4 decidable rows the same way.
#
# A real pair out of that measured landed set. Both carry an ISO date and the
# older one sorts first, which is the shape that broke.
OLDER_RUN = "backlog/data/2026-10-20.3089-lloyd-data-workers.md"
NEWER_RUN = "backlog/data/2026-11-06.3607-lloyd-data-workers.md"

#: One pair with no date on either end — the shape of the 19 active
#: conversation-origin `supersedes` rows the store held on 2026-12-06, and of the
#: two `-latest.md` edges #4914 owes a ruling on.
UNDATED_OLD = "skills/entity-resolution-sweep/SKILL.md"
UNDATED_NEW = "skills/semantic-entity-resolution/SKILL.md"

#: The `-latest` snapshot family #4914 owed its ruling on, spelled exactly as the
#: store spells it (measured 2026-12-06: all 86 active conversation-origin
#: date-directed rows carry vault-relative endpoints, none absolute or `~/…`). A
#: dated snapshot and the rolling note of the SAME document sit in one directory
#: with one name stem once the trailing `-20261021` / `-latest` token is dropped —
#: and their two PATH dates are not both readable, because the snapshot reads
#: 2026-10-21 while the literal `-latest` reads no date at all. That is why
#: `orient_relation`'s date arm cannot reach them.
#:
#: Live edge 99338 is exactly this pair: ACTIVE `supersedes`, confidence 0.95,
#: provenance INFERRED, created 2026-11-07T11:03:30Z, pointing FROM the snapshot TO
#: the rolling note — while the two files read `updated: 2026-10-21T08:20:00Z` and
#: `updated: 2026-11-01T17:22:57Z`, and the rolling note's own description says the
#: mechanism it records was "corrected 2026-11-01 against ddf66a6d". The row is
#: therefore backwards, and its content dates are the only readable pair.
SNAPSHOT_DOC = "projects/ai/tools/autonomous-systems-failure-patterns-20261021.md"
ROLLING_DOC = "projects/ai/tools/autonomous-systems-failure-patterns-latest.md"

#: The second live `-latest` pair, edge 99343 (`supersedes`, 0.85). Both of its
#: files carry `updated: 2026-10-21T08:20:00Z` and are byte-identical at 3708 bytes
#: each, so no content date decides it and #4922 deliberately leaves it to the
#: `-latest` convention ruling. Seeded here from tmp-vault copies, never read from
#: `~/obsidian`.
EQUAL_SNAPSHOT = "projects/ai/tools/autonomous-systems-success-patterns-20261021.md"
EQUAL_ROLLING = "projects/ai/tools/autonomous-systems-success-patterns-latest.md"
SAME_STAMP = "2026-10-21T08:20:00Z"


def _dated_pair(tmp_path: Path, source: str, target: str, key: str) -> dict:
    """One pending Stage-2 candidate for two named notes, plus the session that
    keeps it classifiable.

    The session is part of the fixture, not decoration: `prune_unclassifiable`
    terminalises a proposal whose session file is gone, so without it
    `cmd_classify` would classify nothing and every direction assertion below
    would pass on an untouched row.
    """
    _session_file(tmp_path,
                  _asked(f"why are {source.rsplit('/', 1)[-1]} and "
                         f"{target.rsplit('/', 1)[-1]} always opened together?"),
                  _read_call(source, "call_a"),
                  _tool_says("the earlier record of the run"),
                  _read_call(target, "call_b"),
                  _tool_says("the later record of the same run"),
                  _answered("the newer note updates the state in the older one"),
                  key=key)
    return _needle_test_proposal(source, target, key)


def _classified_once(cr, tmp_path, monkeypatch, source: str, target: str,
                     answer: dict, key: str) -> dict:
    """Run Stage 2 over one pair, answer its single request with `answer`, and
    return the proposal row as it was SAVED.

    The reply is scripted at the socket (`_scripted_llm`), so the verdict travels
    the real path — `classify_relationship` → `parse_classification` → the write
    back onto the row — rather than the test handing the emit a dict of its own
    invention. This is the process boundary the clauses are about: the model's
    answer on one side, the stored triple on the other.
    """
    props = _stage2_batch(cr, tmp_path, monkeypatch,
                          [_dated_pair(tmp_path, source, target, key)])
    _scripted_llm(monkeypatch, cr,
                  {target.rsplit("/", 1)[-1]: json.dumps(answer)})
    cr.cmd_classify()
    return json.loads(props.read_text())["proposals"][0]


def _inverted_active_conversation_rows(store) -> list[dict]:
    """The #4914 acceptance measurement, read off the store.

    Every ACTIVE `conversation`-origin row of a date-directed type whose readable
    date puts the source EARLIER than the target's. Empty is the acceptance state.
    The date is parsed here with its own regex rather than the script's
    `endpoint_date`, so this stays a second instrument and not a restatement of
    the code it is checking.
    """
    finder = re.compile(r"20\d\d-?\d\d-?\d\d")

    def as_day(text):
        hit = finder.search(text or "")
        return hit.group(0).replace("-", "") if hit else None

    return [
        dict(row) for row in store._query(
            "SELECT * FROM edges WHERE expired_at IS NULL AND origin='conversation' "
            "AND type IN ('supersedes','derived_from')")
        if (src := as_day(dict(row)["source"])) and (tgt := as_day(dict(row)["target"]))
        and src < tgt
    ]


def _note(root: Path, rel: str, updated= "__unset__") -> Path:
    """Write one vault note into a tmp vault root and return its path.

    The front matter is the shape the knowledge-write job really emits — a fenced
    block with `segment:`/`status:`/`type:` — so the reader under test meets a real
    fence and not a test-only one. Three date shapes, chosen by `updated`:

      * omitted (the `"__unset__"` sentinel): no date field at all, the shape of a
        note whose content date no command can read;
      * a string like `"2026-11-01T17:22:57Z"`: the field the corpus carries;
      * a string like `"last Thursday"`: a field that is present and unparsable,
        which is the shape a guess would be invented for.

    `None` writes `updated:` with an empty value — present key, no date either.
    """
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["---", "segment: projects", "status: active", "type: note"]
    if updated != "__unset__":
        lines.append(f"updated: {'' if updated is None else updated}")
    lines += ["---", "# Note", ""]
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _direction_props(cr, tmp_path, monkeypatch, rows: list[dict]) -> Path:
    """Point `cr.PROPOSALS_FILE` at a tmp file holding `rows`, and the session
    directory at tmp so nothing in the command reaches the live corpus."""
    props = tmp_path / "proposals.json"
    props.write_text(json.dumps({"watermark": {}, "stats": {}, "proposals": rows}),
                     encoding="utf-8")
    monkeypatch.setattr(cr, "PROPOSALS_FILE", props)
    monkeypatch.setattr(cr, "LLOYD_SESSIONS", tmp_path)
    return props


@pytest.mark.parametrize("stored_order",
                         [(OLDER_RUN, NEWER_RUN), (NEWER_RUN, OLDER_RUN)],
                         ids=["older-path-sorts-first", "newer-path-first-anyway"])
def test_a_supersedes_verdict_stores_the_later_dated_document_as_source(
        cr, tmp_path, monkeypatch, stored_order):
    """Clause 1: after Stage 2 classifies a pair as `supersedes`, the saved row's
    `source` is the LATER-dated endpoint and its `target` the earlier one,
    whichever order the two paths arrived in.

    The measured defect is the first parameterisation: that is the order Stage 1's
    alphabetical sort produces for two dated notes, and it is the order 14 of 14
    date-decidable rows were saved in, one of the model's own reasons reading
    "Document B … effectively superseding it" while the row said `source=A`. The
    second parameterisation is the no-op edge: an already-correct triple must come
    back unchanged rather than be "fixed" a second time.
    """
    source, target = stored_order

    row = _classified_once(cr, tmp_path, monkeypatch, source, target,
                           {"type": "supersedes",
                            "reason": "Document B is the subsequent daily run log "
                                      "and updates the state recorded in Document A",
                            "confidence": 0.95},
                           key="20261206_010101_dir_c1")

    assert row["type"] == "supersedes", row
    assert (row["source"], row["target"]) == (NEWER_RUN, OLDER_RUN), (
        "the row still asserts that a document supersedes its own successor")
    assert row["reason"].startswith("Document B"), (
        "re-pointing the pair rewrote the classifier's reason")
    assert row["confidence"] == pytest.approx(0.95 * 0.9), (
        "re-pointing the pair changed its score: 0.95 discounted by the pair's own "
        "0.9 aggregate weight, which is what sits above the 0.85 auto-approve floor")


@pytest.mark.parametrize("stored_order",
                         [(OLDER_RUN, NEWER_RUN), (NEWER_RUN, OLDER_RUN)],
                         ids=["older-path-sorts-first", "newer-path-first-anyway"])
def test_a_derived_from_verdict_stores_the_later_dated_document_as_source(
        cr, tmp_path, monkeypatch, stored_order):
    """Clause 2: the same holds for `derived_from`, so no such row has an older
    source than target.

    The prompt defines it as "A was created based on B", which puts the DERIVED —
    therefore later — document at the source end, so the verb is date-directed in
    exactly the way `supersedes` is. It shares one emit path with every other type
    (`cmd_classify` writes back only type, reason and confidence), which is why
    the same 2026-12-06 measurement found 4 of its 4 decidable rows inverted, and
    why a `supersedes`-only fix would leave the identical defect standing here.
    """
    source, target = stored_order

    row = _classified_once(cr, tmp_path, monkeypatch, source, target,
                           {"type": "derived_from",
                            "reason": "the later note was written from the earlier one",
                            "confidence": 0.9},
                           key="20261206_010101_dir_c2")

    assert row["type"] == "derived_from", row
    assert (row["source"], row["target"]) == (NEWER_RUN, OLDER_RUN), row


@pytest.mark.parametrize("answered,canonical",
                         [("superseded_by", "supersedes"),
                          ("required_by", "depends_on")])
def test_an_inverse_verb_answer_lands_as_the_canonical_verb_with_the_endpoints_swapped(
        cr, store, tmp_path, monkeypatch, answered, canonical):
    """Clause 3: a Stage-2 answer naming an inverse verb is stored as its canonical
    verb with the endpoints swapped, so neither the row nor the landed edge ever
    carries `superseded_by` or `required_by`.

    Folding the verb without swapping the pair would record the same claim
    backwards — `A superseded_by B` IS `B supersedes A` — and the two spellings are
    not interchangeable in the store: `superseded_by` and `required_by` are in
    `app.kg_store.EDGE_TYPES` so they WOULD land, but neither is in
    `agent_mcp.retrieval.DIRECTIONAL_EDGE_TYPES` nor its `EDGE_TYPE_WEIGHTS`, so
    one is weighted at retrieval's 0.3 default and skipped by every directed walk,
    while `supersedes` carries 0.9 and is walked. The assertions below are the
    consequence, not a style preference.
    """
    row = _classified_once(cr, tmp_path, monkeypatch, OLDER_RUN, NEWER_RUN,
                           {"type": answered,
                            "reason": "the later note replaces the earlier one",
                            "confidence": 0.95},
                           key=f"20261206_010101_dir_c3_{answered}")

    assert row["type"] == canonical, row
    assert (row["source"], row["target"]) == (NEWER_RUN, OLDER_RUN), (
        f"{answered} was folded to {canonical} without reversing the pair")

    row["status"] = "approved"
    assert cr.land_approved_edges([row]) == 1

    assert store.edges.find_active(NEWER_RUN, OLDER_RUN, canonical) is not None
    assert not [r for r in store.edges.all(include_expired=False)
                if r["type"] == answered], answered
    assert canonical in retrieval.DIRECTIONAL_EDGE_TYPES, (
        "the canonical verb is the one retrieval walks directionally")
    assert answered not in retrieval.DIRECTIONAL_EDGE_TYPES, (
        "the inverse verb became walkable, so this fix is no longer the flip it is")


def test_the_direction_command_flips_an_inverted_edge_and_a_second_run_flips_zero(
        cr, store, tmp_path, monkeypatch):
    """Clause 4: the correction command expires an active `conversation`-origin
    `supersedes` edge whose source date precedes its target's and writes ONE active
    row of the SAME type in the opposite direction carrying the original confidence
    and provenance — and running it again corrects zero rows.

    The 5 measured landed edges carry an `edge_id` on their proposal row, so
    `land_approved_edges` skips them forever and the store cannot self-heal; this
    command is the only route. It goes through `Edges.retype`, which expires and
    replaces in one call, because a flip that added first and expired second would
    leave two live rows on one pair if it died in between.
    """
    props = tmp_path / "proposals.json"
    props.write_text(json.dumps({"watermark": {}, "stats": {}, "proposals": [
        dict(_needle_test_proposal(OLDER_RUN, NEWER_RUN, "20261206_010101_dir_c4"),
             type="supersedes", reason="the later note updates the earlier one",
             confidence=0.95, status="approved",
             accepted_by="auto", edge_id=0)]}), encoding="utf-8")
    monkeypatch.setattr(cr, "PROPOSALS_FILE", props)
    monkeypatch.setattr(cr, "LLOYD_SESSIONS", tmp_path)
    old_id = store.edges.add({
        "source": OLDER_RUN, "target": NEWER_RUN, "type": "supersedes",
        "confidence": 0.95, "provenance": "INFERRED",
        "source_doc": "_pipeline/trajectories/2026-11-06.jsonl#20261206_010101_dir_c4",
        "evidence": "the later note updates the earlier one",
        "accepted_by": "auto", "auto_acceptance": "auto_approved@0.85, unreviewed",
    }, origin=cr.EDGE_ORIGIN)

    first = cr.cmd_fix_directions()
    assert first == {"edges": 1, "proposals": 1}, first

    assert store.edges.find_active(OLDER_RUN, NEWER_RUN, "supersedes") is None
    expired = store.edges.by_id(old_id)
    assert expired["expired_at"] and expired["expired_reason"] == cr.DIRECTION_FIX_REASON

    fixed = store.edges.find_active(NEWER_RUN, OLDER_RUN, "supersedes")
    assert fixed is not None, "the correction expired the edge without replacing it"
    assert fixed["type"] == "supersedes", (
        "the stored verb changed, so retrieval's 0.9 directional weight is gone")
    assert fixed["confidence"] == 0.95, fixed["confidence"]
    assert fixed["provenance"] == "INFERRED", fixed["provenance"]
    assert fixed["source_doc"].endswith("20261206_010101_dir_c4"), fixed["source_doc"]
    assert fixed["evidence"] == "the later note updates the earlier one", fixed
    assert fixed["superseded_edge_id"] == old_id, fixed
    assert fixed["accepted_by"] == "auto", (
        "the corrected row lost who approved it, so its acceptance provenance is gone")

    assert json.loads(props.read_text())["proposals"][0]["source"] == NEWER_RUN, (
        "the proposals file still asserts the old direction while the store says "
        "the new one, which is the same claim made twice in opposite directions")
    assert _inverted_active_conversation_rows(store) == []

    second = cr.cmd_fix_directions()
    assert second == {"edges": 0, "proposals": 0}, (
        "a re-run corrected rows again: the command is not idempotent, so a second "
        "nightly pass would flip the pair straight back")
    assert store.edges.find_active(NEWER_RUN, OLDER_RUN, "supersedes")["id"] == fixed["id"]
    assert len(_inverted_active_conversation_rows(store)) == 0


def test_the_direction_command_leaves_one_active_edge_per_pair_and_symmetric_rows_alone(
        cr, store, tmp_path, monkeypatch):
    """Clause 5: correcting a pair does not leave two active `conversation`-origin
    edges on it, and does not move any `related_to` or `conflicts_with` endpoint.

    The two symmetric types carry no direction claim — which is why retrieval does
    not walk them — so a date rule applied to them would invent a fact. They are
    seeded here on their own pairs, which is also the live shape: measured
    2026-12-06, not one pair in the store held two active conversation-origin rows.
    """
    props = tmp_path / "proposals.json"
    props.write_text(json.dumps({"watermark": {}, "stats": {}, "proposals": []}),
                     encoding="utf-8")
    monkeypatch.setattr(cr, "PROPOSALS_FILE", props)
    monkeypatch.setattr(cr, "LLOYD_SESSIONS", tmp_path)

    def seed(source, target, type_):
        return store.edges.add({"source": source, "target": target, "type": type_,
                                "confidence": 0.9, "provenance": "INFERRED"},
                               origin=cr.EDGE_ORIGIN)

    inverted = seed(OLDER_RUN, NEWER_RUN, "supersedes")
    related = seed(UNDATED_OLD, UNDATED_NEW, "related_to")
    symmetric_dated = seed(OLDER_RUN, UNDATED_NEW, "related_to")
    conflicts = seed(NEWER_RUN, UNDATED_NEW, "conflicts_with")

    assert cr.cmd_fix_directions()["edges"] == 1

    on_pair = store._query(
        "SELECT id FROM edges WHERE expired_at IS NULL AND origin='conversation' "
        "AND ((source=? AND target=?) OR (source=? AND target=?))",
        (OLDER_RUN, NEWER_RUN, NEWER_RUN, OLDER_RUN))
    assert len(on_pair) == 1, [dict(r) for r in on_pair]
    assert store.edges.by_id(inverted)["expired_at"]
    assert store.edges.find_active(NEWER_RUN, OLDER_RUN, "supersedes") is not None

    for edge_id, source, target, type_ in (
            (related, UNDATED_OLD, UNDATED_NEW, "related_to"),
            (symmetric_dated, OLDER_RUN, UNDATED_NEW, "related_to"),
            (conflicts, NEWER_RUN, UNDATED_NEW, "conflicts_with")):
        row = store.edges.by_id(edge_id)
        assert row["expired_at"] is None, f"{type_} row was expired: {row}"
        assert (row["source"], row["target"], row["type"]) == (source, target, type_), row


def test_the_direction_command_leaves_a_date_undecidable_pair_where_the_model_left_it(
        cr, store, vault, tmp_path, monkeypatch):
    """The scope line #4914 owes a ruling on, pinned so nobody crosses it by
    accident: a pair that neither its PATHS nor its front matter can order is NOT
    flipped — the row keeps the direction the model was given.

    Two shapes, both seeded from tmp-vault files. `UNDATED_OLD`/`UNDATED_NEW` carry
    no date in either name and have no file under this test's vault root at all.
    The second pair IS the `-latest` document family — same directory, same stem
    once the date token and the literal `-latest` are dropped — so #4922's
    content-date arm recognises it as one document and then refuses to guess,
    because neither note's front matter carries a parsable `updated:`/`date:`: one
    has no date field, the other reads `updated: last Thursday`. Date-or-nothing is
    still the rule; only the source of the date has widened.

    This node used to name the LIVE `…/autonomous-systems-failure-patterns-…` pair
    and assert it stayed unflipped, and it took no `vault` fixture, so `cr.VAULT`
    was the real `~/obsidian` and its claim was really about two files the nightly
    knowledge-write job rewrites. That pair is decidable by content date — its two
    `updated:` values order it — so the assertion is now false, and
    `test_the_direction_command_flips_the_latest_pair_its_content_dates_decide`
    reads that pair from tmp-vault copies instead. The acceptance clause for #4922
    is what makes re-scoping this node the right edit rather than a weakening.
    """
    _direction_props(cr, tmp_path, monkeypatch, [])
    undated_rolling = "knowledge/pattern-notes-latest.md"
    undated_snapshot = "knowledge/pattern-notes-20261021.md"
    _note(vault, undated_snapshot)
    _note(vault, undated_rolling, "last Thursday")

    undated = store.edges.add({"source": UNDATED_OLD, "target": UNDATED_NEW,
                               "type": "supersedes", "confidence": 0.95,
                               "provenance": "INFERRED"}, origin=cr.EDGE_ORIGIN)
    unorderable = store.edges.add({"source": undated_snapshot,
                                   "target": undated_rolling,
                                   "type": "supersedes", "confidence": 0.95,
                                   "provenance": "INFERRED"}, origin=cr.EDGE_ORIGIN)

    assert cr.cmd_fix_directions() == {"edges": 0, "proposals": 0}

    for edge_id, pair in ((undated, (UNDATED_OLD, UNDATED_NEW)),
                          (unorderable, (undated_snapshot, undated_rolling))):
        row = store.edges.by_id(edge_id)
        assert row["expired_at"] is None, f"an undecidable pair was flipped: {row}"
        assert (row["source"], row["target"]) == pair, row
    assert store.edges.find_active(UNDATED_OLD, UNDATED_NEW, "supersedes") is not None
    assert store.edges.find_active(undated_snapshot, undated_rolling,
                                   "supersedes") is not None


@pytest.mark.parametrize("verb", ["supersedes", "derived_from"],
                         ids=["supersedes", "derived_from"])
def test_the_direction_command_flips_the_latest_pair_its_content_dates_decide(
        cr, store, vault, tmp_path, monkeypatch, verb):
    """Clauses 1 and 3: one same-family pair whose PATH dates are not both readable
    is ordered by its front-matter dates — once, and on both surfaces.

    This is live edge 99338, and it is the pair #4914's owed ruling could not settle
    by date: the snapshot path reads 2026-10-21, the literal `-latest` reads no
    date, so `orient_relation` decided nothing and the row kept a direction its own
    two files refute. The snapshot carries `updated: 2026-10-21T08:20:00Z`; the
    rolling note carries `updated: 2026-11-01T17:22:57Z` and says in its own
    description that the mechanism it records was "corrected 2026-11-01 against
    ddf66a6d". So the rolling note is the later document, and both verbs in
    `DATE_DIRECTED_RELATION_TYPES` put the later document at the SOURCE end —
    "A replaces or updates B" and "A was created based on B" — which is the
    direction the assertions below read back.

    The flip goes through `Edges.retype`, so the pair ends with ONE active row of
    the SAME verb carrying the original confidence, provenance, `source_doc` and
    evidence: the pair's claim is unchanged, only which end is the subject, and
    `retype` is the atomic expire-and-replace that keeps one active row per pair.
    The proposals row for the pair is re-pointed in the same run, because the file
    and the store are the same claim twice — and then a second run reports 0 and 0,
    which is what stops the next nightly flipping it straight back.

    Both verbs are in `DATE_DIRECTED_RELATION_TYPES`, so both are date-arbitrated;
    the parameterisation is there because clause 1 says "a type in
    `DATE_DIRECTED_RELATION_TYPES`", not "`supersedes`".
    """
    _note(vault, SNAPSHOT_DOC, "2026-10-21T08:20:00Z")
    _note(vault, ROLLING_DOC, "2026-11-01T17:22:57Z")
    props = _direction_props(cr, tmp_path, monkeypatch, [
        dict(_needle_test_proposal(SNAPSHOT_DOC, ROLLING_DOC,
                                   "20261206_064000_cdate_c1"),
             type=verb, reason="the rolling note corrects the snapshot",
             confidence=0.95, status="approved", accepted_by="auto", edge_id=0)])
    old_id = store.edges.add({
        "source": SNAPSHOT_DOC, "target": ROLLING_DOC, "type": verb,
        "confidence": 0.95, "provenance": "INFERRED",
        "source_doc": "_pipeline/trajectories/2026-11-07.jsonl#20261206_064000_cdate_c1",
        "evidence": "the rolling note corrects the snapshot",
        "accepted_by": "auto", "auto_acceptance": "auto_approved@0.85, unreviewed",
    }, origin=cr.EDGE_ORIGIN)

    assert cr.cmd_fix_directions() == {"edges": 1, "proposals": 1}, (
        "the content-date arm did not correct both surfaces of the pair")

    expired = store.edges.by_id(old_id)
    assert expired["expired_at"] and expired["expired_reason"] == cr.DIRECTION_FIX_REASON

    fixed = store.edges.find_active(ROLLING_DOC, SNAPSHOT_DOC, verb)
    assert fixed is not None, (
        "the content-date arm expired the row without replacing it")
    assert fixed["type"] == verb, (
        "the stored verb changed, so retrieval's directional weight is gone")
    assert fixed["confidence"] == 0.95, fixed["confidence"]
    assert fixed["provenance"] == "INFERRED", fixed["provenance"]
    assert fixed["source_doc"].endswith("20261206_064000_cdate_c1"), fixed["source_doc"]
    assert fixed["evidence"] == "the rolling note corrects the snapshot", fixed
    assert fixed["superseded_edge_id"] == old_id, fixed
    assert fixed["accepted_by"] == "auto", (
        "the corrected row lost who approved it, so its acceptance provenance is gone")

    on_pair = store._query(
        "SELECT id FROM edges WHERE expired_at IS NULL AND origin='conversation' "
        "AND ((source=? AND target=?) OR (source=? AND target=?))",
        (SNAPSHOT_DOC, ROLLING_DOC, ROLLING_DOC, SNAPSHOT_DOC))
    assert len(on_pair) == 1, [dict(r) for r in on_pair]

    saved = json.loads(props.read_text())["proposals"][0]
    assert (saved["source"], saved["target"]) == (ROLLING_DOC, SNAPSHOT_DOC), saved

    second = cr.cmd_fix_directions()
    assert second == {"edges": 0, "proposals": 0}, (
        "the content-date branch is not idempotent: a second run would flip the "
        "pair back, because after the flip the source date is the LATER one")
    assert store.edges.find_active(ROLLING_DOC, SNAPSHOT_DOC, verb)["id"] == fixed["id"]
    assert json.loads(props.read_text())["proposals"][0] == saved


def test_the_direction_command_leaves_every_content_date_it_cannot_compare(
        cr, store, vault, tmp_path, monkeypatch):
    """Clause 2: four pairs whose content dates fail to order them are left EXACTLY
    as they are — no flip, no extra row, nothing written.

    Each arm is one way the fallback could invent a fact:

      * `EQUAL_SNAPSHOT`/`EQUAL_ROLLING` — the shape of live edge 99343, whose two
        files carry the same `updated:` (2026-10-21T08:20:00Z) and are byte-identical
        at 3708 bytes each. Equal dates decide nothing, and what `-latest` means for
        such a pair is the ruling #4922 deliberately does not make.
      * a source note LATER than its rolling counterpart, where flipping would move
        the newer document out of the source end — the opposite of the fix.
      * a pair whose endpoint files are not in the vault at all: a missing or
        unreadable file is a missing measurement, not a zero.
      * a pair where one file parses and the other has no front-matter date, so
        only half a pair exists.

    All four are same-family pairs, so each one gets past the stem check and is
    stopped by the date comparison or the read — which is the point: the guard has
    to be the date, not the name.
    """
    _direction_props(cr, tmp_path, monkeypatch, [])
    _note(vault, EQUAL_SNAPSHOT, SAME_STAMP)
    _note(vault, EQUAL_ROLLING, SAME_STAMP)

    later_snapshot = "knowledge/run-state-20261201.md"
    later_rolling = "knowledge/run-state-latest.md"
    _note(vault, later_snapshot, "2026-12-01T09:00:00Z")
    _note(vault, later_rolling, "2026-11-01T17:22:57Z")

    missing_snapshot = "knowledge/deleted-note-20261021.md"
    missing_rolling = "knowledge/deleted-note-latest.md"

    half_snapshot = "knowledge/half-dated-20261021.md"
    half_rolling = "knowledge/half-dated-latest.md"
    _note(vault, half_snapshot, "2026-10-21T08:20:00Z")
    _note(vault, half_rolling)

    seeded = []
    for source, target in ((EQUAL_SNAPSHOT, EQUAL_ROLLING),
                           (later_snapshot, later_rolling),
                           (missing_snapshot, missing_rolling),
                           (half_snapshot, half_rolling)):
        seeded.append((store.edges.add({"source": source, "target": target,
                                        "type": "supersedes", "confidence": 0.85,
                                        "provenance": "INFERRED"},
                                       origin=cr.EDGE_ORIGIN),
                       (source, target)))
    before = len(store._query(
        "SELECT id FROM edges WHERE expired_at IS NULL AND origin='conversation'"))

    assert cr.cmd_fix_directions() == {"edges": 0, "proposals": 0}

    for edge_id, pair in seeded:
        row = store.edges.by_id(edge_id)
        assert row["expired_at"] is None, f"a pair with no usable date pair flipped: {row}"
        assert (row["source"], row["target"]) == pair, row
    assert len(store._query(
        "SELECT id FROM edges WHERE expired_at IS NULL AND origin='conversation'"
    )) == before, "a row was replaced rather than left alone"


def test_the_content_date_read_resolves_endpoints_under_the_module_vault_only(
        cr, store, vault, tmp_path, monkeypatch):
    """Clause 4: the read goes through the module's `VAULT`, so no test and no run
    reaches `~/obsidian` except the real one.

    The `vault` fixture points `cr.VAULT` at a tmp root holding neither file of the
    `-latest` pair, while the live vault holds both and its `updated:` values WOULD
    order the pair. If the fallback resolved through `vault_root()` (or an absolute
    path) instead of the module attribute, this row would flip here. That would be
    two defects at once: a test suite that reads a corpus the nightly knowledge-write
    job rewrites, so its meaning changes without the code changing; and a correction
    command whose file reads ignore the root it was handed.
    """
    _direction_props(cr, tmp_path, monkeypatch, [])
    edge_id = store.edges.add({"source": SNAPSHOT_DOC, "target": ROLLING_DOC,
                               "type": "supersedes", "confidence": 0.95,
                               "provenance": "INFERRED"}, origin=cr.EDGE_ORIGIN)

    assert (vault / SNAPSHOT_DOC).exists() is False, (
        "the fixture leaked the pair into the tmp vault, so this node proves nothing")

    assert cr.cmd_fix_directions() == {"edges": 0, "proposals": 0}
    row = store.edges.by_id(edge_id)
    assert row["expired_at"] is None, (
        f"the read escaped cr.VAULT and resolved against the live vault: {row}")
    assert store.edges.find_active(SNAPSHOT_DOC, ROLLING_DOC, "supersedes") is not None


@pytest.mark.parametrize("verb", ["related_to", "conflicts_with", "depends_on"])
def test_the_content_date_arm_never_reaches_a_verb_it_must_not_orient(
        cr, store, vault, tmp_path, monkeypatch, verb):
    """Clause 5: the branch reaches only verbs in `DATE_DIRECTED_RELATION_TYPES`.

    Each pair here is same-family and its files' dates WOULD justify a flip — the
    rolling note is 11 days newer — so the only thing keeping these rows still is
    the verb gate. `related_to` and `conflicts_with` are symmetric, so their
    endpoint order carries no claim; `depends_on` is not a temporal statement at
    all, and #4914 measured its 311 decidable rows 0-inverted.

    The proposals file is where this has teeth: the store loop's SQL never fetches a
    symmetric row, while the proposals loop walks every row whatever its verb and
    would re-point these three if the gate were left out. One row is also seeded in
    the store, to pin that half stays untouched too.
    """
    snapshot = f"knowledge/{verb}-state-20261021.md"
    rolling = f"knowledge/{verb}-state-latest.md"
    _note(vault, snapshot, "2026-10-21T08:20:00Z")
    _note(vault, rolling, "2026-11-01T17:22:57Z")
    row = dict(_needle_test_proposal(snapshot, rolling, f"20261206_064000_c5_{verb}"),
               type=verb, reason="these two are always opened together",
               confidence=0.9, status="pending")
    props = _direction_props(cr, tmp_path, monkeypatch, [row])
    edge_id = store.edges.add({"source": snapshot, "target": rolling, "type": verb,
                              "confidence": 0.9, "provenance": "INFERRED"},
                              origin=cr.EDGE_ORIGIN)

    assert cr.cmd_fix_directions() == {"edges": 0, "proposals": 0}, (
        f"a {verb} row was re-pointed by the content-date arm")

    stored = store.edges.by_id(edge_id)
    assert stored["expired_at"] is None, f"a {verb} row was expired: {stored}"
    assert (stored["source"], stored["target"], stored["type"]) == (
        snapshot, rolling, verb), stored
    assert json.loads(props.read_text())["proposals"][0] == row, (
        f"the proposals row for a {verb} pair was rewritten")


def test_the_content_date_read_lives_in_the_command_and_not_in_the_orient_seam(
        cr):
    """Clause 5, structurally: `orient_relation` stays a pure function of the
    triple, and only the correction command reaches a vault file.

    The item forbids touching `orient_relation`, the classify seam or the land seam
    because that function is what the emitting paths call: give it a file read and
    every NEWLY classified pair starts resolving against the vault at classify time,
    which is a different claim than the one the stored row was classified from, and
    it would make an emit depend on a file that may be deleted later. The correction
    command is the one surface that is allowed to re-read, because it is re-runnable
    and its whole job is to compare a stored claim against the corpus.

    Read through `ast`, not prose: a docstring naming the helper would satisfy a
    substring assert while the call was gone (the #4105 finding this file's other
    structural node is about). Positive: `cmd_fix_directions` calls the content-date
    resolver. Negative: `orient_relation` calls `endpoint_date` and nothing that
    touches a file.
    """
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"), filename=str(SCRIPT))

    orient_calls = _called_names(_top_level_func(tree, "orient_relation"))
    assert "endpoint_date" in orient_calls, (
        "orient_relation no longer decides by path date at all, so this node's "
        "premise moved — re-read it before changing the seam")
    for banned in ("_content_date_pair", "_frontmatter_date", "_vault_doc",
                   "front_matter_text", "read_text", "open"):
        assert banned not in orient_calls, (
            f"the emit seam reads the corpus (`{banned}`), so a freshly classified "
            "pair would be oriented by a file instead of by its triple")

    command_calls = _called_names(_top_level_func(tree, "cmd_fix_directions"))
    assert "_content_date_pair" in command_calls, (
        "clause 1: the correction command must CALL the content-date resolver — "
        "prose in its docstring naming it is not the branch")


# ── #4940: the out-of-vocabulary fold names the verb it rejected ─────────────

def test_an_invented_type_prints_the_verb_the_fold_replaced(cr, capsys):
    """Clause 1: a non-empty Stage-2 type outside `VALID_RELATION_TYPES` still
    returns `related_to`, and the fold now says so on one line naming both verbs.

    The line exists for one reason. #4872's owed-check ruling (run
    `20261206_174326_owedcheck_87c1`) keeps the fold and refuses to widen
    `VALID_RELATION_TYPES`, reopening the widening question "only on a measured
    fold rate" — a condition nothing could falsify, because the vocabulary gate in
    `parse_classification` printed nothing while the batch's denominator already
    reaches the nightly #51 run record as `Classified: N/M`. Fold lines counted in
    that record against its own total ARE the rate. This node pins the line that
    makes them countable; the vocabulary, the default and the prompt are untouched.
    """
    got = cr.parse_classification(json.dumps(
        {"type": "uses", "reason": "the note cites the tool", "confidence": 0.9}))

    assert got["type"] == cr.DEFAULT_RELATION_TYPE == "related_to", got
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert len(lines) == 1, f"the fold must print exactly one line, got {lines}"
    assert "'uses'" in lines[0], f"the rejected verb is unnamed: {lines[0]}"
    assert "'related_to'" in lines[0], f"the fallback is unnamed: {lines[0]}"


def test_a_type_inside_the_vocabulary_prints_no_fold_line(cr, capsys):
    """Clause 2: the print sits at the vocabulary gate and nowhere else, so a
    verdict the gate accepts is silent.

    The two replies are the two ways an accepted answer arrives. `depends_on` is
    already the store's canonical spelling and reaches the gate unchanged;
    `depends-on` is the legacy spelling that `canonical_edge_type` repairs a line
    EARLIER, before the gate, which is the #1161 fold that must stay silent — a
    print up there would count repaired spellings as rejections and inflate the
    very rate #4872's reopen-condition reads. The repaired case is therefore this
    node's falsifier for the print's placement, not a restatement of the first.
    `parse_classification` prints nothing else, so an empty capture is the exact
    assertion here rather than a substring one.
    """
    for raw, want in (("depends_on", "depends_on"), ("depends-on", "depends_on")):
        got = cr.parse_classification(json.dumps(
            {"type": raw, "reason": "r", "confidence": 0.9}))
        assert got["type"] == want, raw
        assert capsys.readouterr().out == "", (
            f"an accepted answer ({raw!r}) must not print a fold line")


def test_the_folded_verdict_keeps_the_three_key_reply_shape(cr):
    """Clause 3: the fold changes the VALUE of `type` and nothing else — the
    returned dict stays exactly `type`, `reason`, `confidence`.

    No marker key is added to record that a fold happened. `cmd_classify` writes
    those three fields onto the proposals row, so a fourth key would be persisted
    against the edge and would break the exact-dict assertions this file already
    holds at :3925, :3931 and :4140. The fold's record is the printed line and
    nothing in the returned shape, which is why this node asserts the whole dict
    instead of only its keys.
    """
    got = cr.parse_classification(json.dumps(
        {"type": "uses", "reason": "the note cites the tool", "confidence": 0.9}))

    assert got == {"type": "related_to",
                   "reason": "the note cites the tool",
                   "confidence": 0.9}, got
    assert set(got) == {"type", "reason", "confidence"}, list(got)


def test_an_empty_or_missing_type_folds_above_the_gate_and_stays_silent(cr, capsys):
    """Clause 4: an empty or absent `type` is defaulted before the vocabulary gate,
    so it returns `related_to` and prints no fold line.

    That distinction is what the counted rate means: a nightly with no fold line is
    "the model invented no verb", not "the model answered nothing".
    `canonical_edge_type("")` returns the empty string and the `or
    DEFAULT_RELATION_TYPE` on the same line supplies the default one step ahead of
    the gate, so both replies below reach the same verdict a rejected verb reaches
    while printing nothing. A print moved up to that default would fail here.
    """
    for body in ({"type": "", "reason": "r", "confidence": 0.9},
                 {"reason": "r", "confidence": 0.9}):
        got = cr.parse_classification(json.dumps(body))
        assert got["type"] == "related_to", body
        assert capsys.readouterr().out == "", (
            f"the default for an absent type is not the vocabulary gate: {body}")


def test_the_fold_line_and_the_classified_total_share_one_run_record(
        cr, tmp_path, monkeypatch, capsys):
    """Clause 1's process boundary: a fold line is a rate only if the nightly #51
    record carries it in the SAME stdout stream as its `Classified: N/M` total.

    `parse_classification` answers to `classify_relationship`, an HTTP client whose own
    error line goes to stderr, so the new print crosses the CLI's stdout into whatever
    the scheduler captures — the boundary the code graph cannot see. Two pairs run
    through `main`: one answers an invented verb, one a verb that is in the
    vocabulary. ONE fold line across a two-row batch is what makes the count folds
    rather than rows, and the folded pair still lands as `related_to` classified by
    the LLM, so numerator and denominator describe the same pairs.
    """
    folded = _batch_proposal("arxiv", "discord", tmp_path)
    kept = _batch_proposal("songsee", "pokemon-player", tmp_path)
    props = _stage2_batch(cr, tmp_path, monkeypatch, [folded, kept])
    _scripted_llm(monkeypatch, cr, {
        "skills/arxiv/SKILL.md": json.dumps(
            {"type": "uses", "reason": "the note cites the tool",
             "confidence": 0.9}),
        "skills/songsee/SKILL.md": json.dumps(
            {"type": "related_to", "reason": "opened together",
             "confidence": 0.6})})
    monkeypatch.setattr(sys, "argv", ["conversation_relations.py", "--classify"])

    cr.main()

    out = capsys.readouterr().out
    fold_lines = [ln for ln in out.splitlines() if "folded to" in ln]
    assert len(fold_lines) == 1, (
        f"one invented verb across two pairs means exactly one fold line: {out}")
    assert "'uses'" in fold_lines[0], fold_lines[0]
    assert "'related_to'" in fold_lines[0], fold_lines[0]
    assert "Classified: 2/2" in out, (
        "the denominator is not in the same stream as the fold line, so the two "
        "cannot be divided into a rate")

    rows = {r["source"]: r for r in json.loads(props.read_text())["proposals"]}
    folded_row = rows["skills/arxiv/SKILL.md"]
    assert folded_row["type"] == "related_to", folded_row
    assert folded_row["classification_source"] == "llm", (
        "the pair whose verb was rejected was not stored as a classified row, so a "
        "fold line would not be a subset of the classified total")
