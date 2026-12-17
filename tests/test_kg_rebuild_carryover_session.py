"""#5281 — a carried STATED fact keeps the `session_id` its credit depends on.

`kg_rebuild` exports the facts re-extraction cannot reproduce (`SELECT *` over the
stated provenances) and replays them through `fact_add`. Until #5281 the replay
passed entity, category, fact, confidence, provenance, source_doc and valid_at —
and `_fact_add` derives the writer stamp from the tool call's bound session, which
an import worker has none of. So a hand-stated conversation fact arrived in the new
tree with `source_doc` NULL (a chat turn has no document) **and** `session_id`
NULL: the row that was attributable before the swap was attributable to nothing
after it. An attribution rule that credits a session stamp is only safe if the
stamp survives the swap that the credit is meant to survive, which is why this
carry is the other half of #5281 and not a separate nicety: without it the gate
that credits sessions would refuse the very tree its own import wrote.

The precedence on the writer side is the other thing pinned here. A caller can now
supply a `session_id`, so the rule that the in-flight session always wins has to be
one expression, not a hope: a turn in flight must never be able to attribute its
writes to somebody else by passing the argument.
"""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
for _p in (ROOT, ROOT / "scripts" / "memory"):
    sys.path.insert(0, str(_p))

from agent_mcp import _shared, _task_registry, facts, retrieval  # noqa: E402
from app import kg_store  # noqa: E402
import kg_rebuild  # noqa: E402

WRITER = "20261211_010039_autonomy_a13c"
REBUILT = "20261217_040000_autonomy_rebuild"


@pytest.fixture
def live(tmp_path, monkeypatch):
    """The live tree and store, with `fact_add` pointed at that tree."""
    root = tmp_path / "facts"
    root.mkdir()
    kg_store.configure(tmp_path / "kg.sqlite")
    monkeypatch.setattr(_shared, "FACTS_ROOT", root)
    monkeypatch.setattr(_shared, "ALIASES_PATH", root / "entity-aliases.json")
    monkeypatch.setattr(_shared, "_entity_dirs_cache", None)
    monkeypatch.setattr(facts, "FACTS_ROOT", root)
    monkeypatch.setattr(retrieval, "FACTS_ROOT", root)
    yield SimpleNamespace(root=root, tmp=tmp_path)
    kg_store.reset()


def _add(entity, fact, **extra):
    return facts._fact_add({"entity": entity, "category": "state", "fact": fact, **extra})


def _idx_row(entity):
    rows = kg_store.store()._query(
        "SELECT * FROM facts_idx WHERE entity=? ORDER BY rowid", (entity,))
    return rows[0] if rows else None


# ── the writer-side precedence ────────────────────────────────────────────────

def test_a_call_with_no_session_of_its_own_stamps_the_carried_one(live):
    """The import worker's case: it replays somebody else's row and has no session.

    This is the only caller allowed to name a session, and the reason is on the
    line above the `_fact_add` call in `cmd_import_worker`: the stamp belongs to
    the row, not to the process writing it.
    """
    out = _add("Mission Control", "the dashboard reads kg.sqlite", session_id=WRITER)
    assert out.get("success") is True, out
    row = _idx_row("Mission Control")
    assert row["session_id"] == WRITER
    assert row["source_doc"] is None


def test_a_call_holding_its_own_session_stamps_that_and_not_the_argument(live):
    """A turn in flight cannot attribute its writes to somebody else.

    The bound session is the harness's, from the tool call's `_meta`; the argument
    is whatever the model typed. The bound one wins, unconditionally — otherwise
    the new carry-over channel would be a way to forge attribution on a live turn.
    """
    token = _task_registry.current_session_id.set(REBUILT)
    try:
        out = _add("Mission Control", "the dashboard reads kg.sqlite", session_id=WRITER)
    finally:
        _task_registry.current_session_id.reset(token)
    assert out.get("success") is True, out
    assert _idx_row("Mission Control")["session_id"] == REBUILT


def test_a_fact_written_by_nobody_writable_is_left_unattributed(live):
    """No bound session and no argument: the row is honestly unattributed, which is
    the population `unattributed_null` counts and the rebuild gate refuses."""
    assert _add("Mission Control", "the dashboard reads kg.sqlite").get("success") is True
    assert _idx_row("Mission Control")["session_id"] is None


# ── the carry itself: export → import ─────────────────────────────────────────

@pytest.fixture
def rebuild_env(tmp_path, monkeypatch):
    """Live tree/store plus the rebuild tree/store and a run directory.

    Every path `kg_rebuild` reads goes through `app.paths` or a module constant, so
    patching these and `app.paths` runs the real commands against scratch trees.
    """
    from app import paths as app_paths

    live_root = tmp_path / "facts"
    live_root.mkdir()
    live_db = tmp_path / "kg.sqlite"
    kg_store.configure(live_db)

    run = tmp_path / "rebuild-run"
    (run / "carryover").mkdir(parents=True)
    monkeypatch.setattr(kg_rebuild, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(kg_rebuild, "RUN_ROOT", tmp_path / "rebuilds")
    monkeypatch.setattr(kg_rebuild, "MEMORY_GRAPH", tmp_path / "reflection")
    monkeypatch.setattr(kg_rebuild, "VAULT_KG_DB", live_db)
    monkeypatch.setattr(kg_rebuild, "VAULT_FACTS_ROOT", live_root)
    monkeypatch.setattr(app_paths, "VAULT_KG_DB", live_db)
    monkeypatch.setattr(app_paths, "VAULT_FACTS_ROOT", live_root)

    kg_store.reset()
    yield SimpleNamespace(tmp=tmp_path, live_root=live_root, live_db=live_db,
                          run=run, carry=run / "carryover")
    kg_store.reset()


def _seed_live_stated_fact(db, root, monkeypatch):
    """One stated conversation fact: no document, writer session stamped.

    Written by `fact_add` with a session bound, which is exactly how the four live
    rows in `facts/Bash/Bash-tool-contract.md` came to exist — so the row this
    export carries is the real shape, not a hand-written guess at it.
    """
    kg_store.configure(db)
    monkeypatch.setattr(_shared, "FACTS_ROOT", root)
    monkeypatch.setattr(_shared, "ALIASES_PATH", root / "entity-aliases.json")
    monkeypatch.setattr(_shared, "_entity_dirs_cache", None)
    monkeypatch.setattr(facts, "FACTS_ROOT", root)
    monkeypatch.setattr(retrieval, "FACTS_ROOT", root)
    token = _task_registry.current_session_id.set(WRITER)
    try:
        out = _add("Mission Control", "the side panel is served over the tailnet")
    finally:
        _task_registry.current_session_id.reset(token)
    assert out.get("success") is True, out
    row = _idx_row("Mission Control")
    assert row is not None and row["source_doc"] is None and row["session_id"] == WRITER
    kg_store.reset()


def test_a_stated_fact_carried_through_export_lands_with_its_session(rebuild_env, monkeypatch):
    """Clause 5: export → import preserves the stamp the credit depends on.

    The real commands, in order, against scratch trees: `cmd_export` writes the
    carry-over, `cmd_import_worker` replays it into a `facts-rebuild` tree. The
    assertion is on the row in the NEW store — same session id, still no document,
    therefore still attributed — and on the markdown that a later reindex reads
    back, because `facts_idx` is rebuilt from those files and a column alone would
    be wiped by the next rebuild (#1709).
    """
    from app import paths as app_paths

    _seed_live_stated_fact(rebuild_env.live_db, rebuild_env.live_root, monkeypatch)
    kg_store.configure(rebuild_env.live_db)
    monkeypatch.setattr(kg_rebuild, "VAULT_KG_DB", rebuild_env.live_db)
    monkeypatch.setattr(app_paths, "VAULT_KG_DB", rebuild_env.live_db)
    kg_store.reset()

    rc = kg_rebuild.cmd_export(SimpleNamespace(
        facts_dir=str(rebuild_env.live_root), data_dir=str(rebuild_env.live_db)))
    assert rc == 0
    carry = Path(kg_rebuild.load_state()["carryover"])
    carried = json.loads((carry / "facts.json").read_text())
    assert [c["entity"] for c in carried] == ["Mission Control"]
    assert carried[0]["session_id"] == WRITER, (
        "export stopped carrying the stamp; import cannot restore what it was never given")

    rebuild_root = rebuild_env.tmp / "facts-rebuild"
    rebuild_db = rebuild_env.tmp / "kg-rebuild.sqlite"
    rebuild_root.mkdir()
    monkeypatch.setattr(app_paths, "VAULT_FACTS_ROOT", rebuild_root)
    monkeypatch.setattr(app_paths, "VAULT_KG_DB", rebuild_db)
    monkeypatch.setattr(_shared, "FACTS_ROOT", rebuild_root)
    monkeypatch.setattr(_shared, "ALIASES_PATH", rebuild_root / "entity-aliases.json")
    monkeypatch.setattr(_shared, "_entity_dirs_cache", None)
    monkeypatch.setattr(facts, "FACTS_ROOT", rebuild_root)
    monkeypatch.setattr(retrieval, "FACTS_ROOT", rebuild_root)

    # No session bound, which is how the worker really runs: `cmd_import` spawns
    # `_import_worker` as a subprocess, so there is no MCP `_meta` and
    # `get_bound_session()` is empty. That absence is the whole reason the carry
    # has anything to say — with a session bound the bound one wins, and
    # `test_a_call_holding_its_own_session_stamps_that_and_not_the_argument` pins
    # that edge, so a live turn cannot forge attribution through this channel.
    rc = kg_rebuild.cmd_import_worker(SimpleNamespace(carryover=str(carry)))
    assert rc == 0, rc

    new = kg_store.store()
    row = _idx_row("Mission Control")
    assert row is not None, "the carried fact did not land in the rebuild tree"
    assert row["source_doc"] is None
    assert row["session_id"] == WRITER, (
        "the swap lost the stamp: the row is now attributable to nothing")
    counts = kg_store.attribution_counts(new)
    assert counts == {"facts": 1, "attributed": 1,
                      "source_doc_null": 1, "unattributed_null": 0}, counts

    doc = rebuild_root / "Mission Control" / "Mission Control-state.md"
    assert f"session_id: {WRITER}" in doc.read_text(), (
        "the stamp is only in the index, so the next reindex loses it again")
    new.facts_idx.reindex([doc], root=rebuild_root)
    assert _idx_row("Mission Control")["session_id"] == WRITER
    new.close()
    kg_store.reset()
