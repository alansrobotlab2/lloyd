"""#5281 — what `kg_rebuild`'s `provenance_pct` gate counts, and how it judges it.

Before this the check computed `round(100.0 * both / total, 2) >= 100.0` over rows
with `created_at IS NOT NULL AND source_doc IS NOT NULL`. Two things were wrong
with that, and the item's own correction is what makes them visible:

- **The share rounds a hole away.** At 247,316 rows the check accepted any
  shortfall under 0.005 % — 12 source-less rows passed, 13 failed — so a gate
  advertising `provenance_pct >= 100.0` was a 99.995 gate whose tolerance moved
  with the size of the tree. At 20,000 rows one wholly unattributed row is
  `99.995`, which `round(..., 2)` publishes as `100.0`: the check passed, printed
  `100.0`, and the row it existed to catch was in the tree it approved.
- **It asked a different question than the instrument.** `agent_mcp/facts.py`
  stamps a `session_id` on a hand-stated fact precisely because a conversation
  has no document behind it (#1709), so the standing writer route minted rows the
  gate would refuse — the four live rows in `facts/Bash/Bash-tool-contract.md`
  (tool-001..tool-004, session `20261211_010039_autonomy_a13c`) sit in that gap.

Both readers now ask `app.kg_store.ATTRIBUTED_SQL` — a row counts if it names a
`source_doc` OR carries the writer's `session_id` — and the judgement is an
integer comparison, `attributed == total`, so the figure can never be rounded up
to a pass.
"""
import inspect
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
for _p in (ROOT, ROOT / "scripts" / "memory"):
    sys.path.insert(0, str(_p))

from app import kg_store  # noqa: E402
import kg_rebuild  # noqa: E402

#: Same column order `facts_idx.update_file` inserts in, spelled out here so this
#: file does not depend on a private constant.
_INSERT = ("INSERT INTO facts_idx(entity, category, fact_id, text_hash, fact, confidence, "
           "created_at, valid_at, source_doc, source_hash, provenance, expired_at, invalid_at, "
           "file_path, session_id) "
           "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)")

NOW = "2026-12-17T01:00:00+00:00"


@pytest.fixture
def store(tmp_path):
    st = kg_store.configure(tmp_path / "kg.sqlite")
    yield st
    st.close()
    kg_store.reset()


def _facts(n, *, start, source_doc="knowledge/widget.md", session_id=None):
    """`n` rows that all carry a date, plus the handles the caller names.

    Shaped like what `facts_idx.update_file` inserts, `file_path` in the
    root-relative spelling the live store uses. `start` keeps `text_hash` and the
    fact id unique across the calls one test makes, because a carry-over match is
    keyed on `text_hash`.
    """
    rows = []
    for i in range(start, start + n):
        text = f"fact number {i}"
        rows.append(("Widget", "state", f"tool-{i:03d}", kg_store._text_hash(text), text,
                     0.9, NOW, None, source_doc, None, "STATED", None, None,
                     "Widget/Widget-state.md", session_id))
    return rows


def _index(st, rows):
    st.conn.executemany(_INSERT, rows)
    st.conn.commit()


def _gate_verdict(st):
    """Run the check exactly as `cmd_gate` runs it, and hand back what it recorded."""
    results = {"checks": {}}
    calls = []

    def record(name, ok, got, want, note=""):
        results["checks"][name] = {"pass": bool(ok), "got": got, "want": want, "note": note}
        calls.append((name, ok, got, want, note))

    counts = kg_rebuild.provenance_check(st, record, results)
    return results["checks"]["provenance_pct"], counts


def test_the_gate_passes_a_tree_whose_source_less_rows_each_carry_a_session(store):
    """Clause 3: the gate credits the same handle the health instrument credits.

    The live shape, at live proportions: one documented fact and two stated
    conversation facts with no document but a writer session. Under the old
    definition `both` was 1 of 3 and the whole swap would have been refused; under
    the shared definition every row can be traced to a document or to the session
    that wrote it, so the check passes.
    """
    _index(store, _facts(1, start=0)
           + _facts(2, start=1, source_doc=None,
                  session_id="20261211_010039_autonomy_a13c"))
    check, counts = _gate_verdict(store)
    assert check["pass"] is True, check
    assert counts == {"facts": 3, "attributed": 3,
                      "source_doc_null": 2, "unattributed_null": 0}
    assert check["got"] == "3/3 attributed", check


def test_the_gate_and_the_published_reading_share_one_definition(store):
    """The instrument and the gate cannot disagree, because they run one query.

    A session-only row and a wholly unattributed row in the same store: the gate's
    tally and `kg_hygiene.provenance_coverage`'s integers are the same numbers.
    """
    import kg_hygiene
    _index(store, _facts(1, start=0)
           + _facts(1, start=1, source_doc=None,
                    session_id="20261211_010039_autonomy_a13c")
           + _facts(1, start=2, source_doc=None, session_id=None))
    _check, counts = _gate_verdict(store)
    published = kg_hygiene.provenance_coverage()
    for key in ("facts", "attributed", "source_doc_null", "unattributed_null"):
        assert published[key] == counts[key], (key, published, counts)
    # The share keeps measuring what it always measured: one row in three names a
    # document. The integers are what the hole is visible in.
    assert published["source_doc_pct"] == 33.33


def test_a_row_with_neither_a_document_nor_a_session_fails_the_gate(store):
    """Clause 4: the gate still catches the thing the gate exists to catch.

    Twenty thousand rows, one of them with neither handle — a stated fact whose
    writer session was never stamped. The rounded share the check used to judge is
    `99.995`, which `round(..., 2)` turns into `100.0`, so the old comparison
    passed this tree and printed a clean figure while doing it. The integer
    comparison cannot, and the record carries the count rather than only a share.
    """
    _index(store, _facts(19_999, start=0)
           + _facts(1, start=19_999, source_doc=None, session_id=None))
    check, counts = _gate_verdict(store)
    assert check["pass"] is False, check
    assert counts["unattributed_null"] == 1
    assert counts["attributed"] == counts["facts"] - 1 == 19_999
    assert check["got"] == "19999/20000 attributed", check
    # What the replaced arithmetic reported for exactly this tree: a pass at 100.0.
    share = round(100.0 * counts["attributed"] / counts["facts"], 2)
    assert share == 100.0, share
    # ... and the figure this check reports is not that share at all.
    assert check["got"] != "100.0"
    assert check["note"] == ("1 row(s) with no source_doc, of which 1 carry no "
                             "session_id either"), check


def test_an_empty_tree_does_not_pass_a_provenance_gate(store):
    """Zero attributed of zero is not `all of them attributed`."""
    check, counts = _gate_verdict(store)
    assert check["pass"] is False, check
    assert counts == {"facts": 0, "attributed": 0, "source_doc_null": 0, "unattributed_null": 0}


def test_the_gate_constant_still_means_every_row():
    """`GATE["provenance_pct"]` is 100.0 and is now enforced as an integer.

    The architecture page publishes 100 as the threshold; what changed is that the
    comparison stopped being a rounded share, so the constant means what the page
    says it means (`grep` for it in `architecture/knowledge-graph.md`).
    """
    assert kg_rebuild.GATE["provenance_pct"] == 100.0


def test_cmd_gate_runs_the_shared_check_and_keeps_no_private_provenance_sql():
    """The entry point delegates, so no later edit re-adds arithmetic of its own.

    `corpus_coverage_pct`, the other share in this function, still rounds — it is a
    coverage figure, not an all-or-nothing one. What must not come back is a
    private definition of attributed-ness beside the shared one: that is how the
    gate and the printed row drifted apart in the first place (#5281).
    """
    body = inspect.getsource(kg_rebuild.cmd_gate)
    assert "provenance_check(st, record, results)" in body
    assert "created_at IS NOT NULL AND source_doc IS NOT NULL" not in body
