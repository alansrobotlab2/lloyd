"""#5385: clause-tests for the relabelled composite WALL_SECONDS rendering.

These tests pin the four acceptance clauses of #5385 on the Dec-17 scope doc. They live
in their OWN file, not in `tests/test_constraint_conflict_scope_baseline_doc.py`, because
#5293 pins that file's sha256 (`TRUNCATED_TEST_SHA256`) and its "8 passed" count in
`tests/test_constraint_conflict_scope_full_denominator_doc.py`; editing it here would
break #5293's byte-unchanged contract. The doc edit itself is outside #5293's pins
(it pins the JSON and the test file, not the doc).
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

DOC = Path("eval/measurements/constraint-conflict-scope-5283-2026-12-17.md")
BASELINES = Path("eval/constraint_conflict/baselines")
STEM = "nvfp4-scope_20261217"

#: #5293 pointer paragraph, doc lines 84-90 (1-based), md5 at the #5385 triage.
POINTER_MD5 = "98272e45bceae52a31d47e90d72e2238"
#: Baseline JSON bytes, md5 at the #5385 triage.
BASELINE_MD5 = "dabdfeab8495f3398e37100da2f1ab87"


@pytest.fixture(scope="module")
def doc() -> str:
    assert DOC.exists(), f"{DOC} is the write-up the #5385 clauses ask for"
    return DOC.read_text(encoding="utf-8")


def test_5385_clause1_no_launcher_print_attribution_introduces_the_composite(doc):
    """Clause 1: "The launcher's own line, quoted:" no longer introduces the
    WALL_SECONDS=1266 sentence. The phrase is absent from the doc entirely.
    """
    flat = " ".join(doc.split())
    assert "The launcher's own line, quoted:" not in flat, \
        "the composite is still introduced as a launcher quote"


def test_5385_clause2_relabelled_line_keeps_wall_seconds_and_marks_split_observed_live_only(doc):
    """Clause 2: the relabelled line still contains WALL_SECONDS=1266 and marks the 7+5
    per-segment split as observed-live-only, not recoverable from committed bytes.
    """
    flat = " ".join(doc.split())
    assert "WALL_SECONDS=1266" in flat, "the wall-seconds figure was lost in the relabel"
    assert "observed-live-only" in flat, "the 7+5 split is not marked observed-live-only"
    assert "not recoverable from" in flat and "committed byte" in flat, \
        "the doc does not say the split is not recoverable from committed bytes"
    assert "7+5" in flat, "the 7+5 per-segment split is not named"


def test_5385_clause3_line_103_launcher_own_claim_is_corrected(doc):
    """Clause 3: the line-103 claim "(the figure below is the launcher's own)" is also
    corrected — no sentence in the doc attributes the composite rendering to a launcher print.
    """
    flat = " ".join(doc.split())
    assert "the figure below is the launcher's own" not in flat, \
        "line 103 still attributes the figure to the launcher"
    assert "The launcher's own line, quoted:" not in flat, \
        "the composite is still introduced as a launcher quote"


def test_5385_clause4_pointer_paragraph_and_baseline_json_byte_unchanged(doc):
    """Clause 4: the #5293 pointer paragraph (doc lines 84-90) and
    eval/constraint_conflict/baselines/nvfp4-scope_20261217.json are byte-unchanged.
    """
    lines = doc.splitlines(keepends=True)
    pointer = "".join(lines[83:90])  # 0-based slice of 1-based lines 84-90
    assert hashlib.md5(pointer.encode("utf-8")).hexdigest() == POINTER_MD5, \
        "the #5293 pointer paragraph changed bytes"
    baseline_bytes = (BASELINES / f"{STEM}.json").read_bytes()
    assert hashlib.md5(baseline_bytes).hexdigest() == BASELINE_MD5, \
        "nvfp4-scope_20261217.json changed bytes"
