"""A clause whose own file list the gate's pin rail refuses.

`preflight` refuses any diff that changes a non-test `.py` while carrying no
file under a pytest testpath (`scripts/automod/gate.py:3331-3336`): code with
no test in it cannot have pinned a clause. An acceptance clause can fence the
diff to an explicit path list of exactly that shape, and then the two rails of
one gate demand opposite diffs — obey the fence and `preflight` refuses, add
the third path the rail demands and `review` refuses the fence. Item #5246
clause 3 is that clause, and rounds SM_20261216_124849 and SM_20261216_133122
each spent a full gate to measure one of the two edges; the second came back
`unmet`, the one verdict `automod_amend_clause` will not act on, so the only
legal move left was `abort`.

Measured on 2026-12-16 at this round's base commit f62b4daa9, over the 16,538
acceptance clauses stored in the backlog: `fence_rail_conflict` fires on 2 of
them — #5246 clause 3, which is the deadlock this fixes, and #1953 clause 5, the
one false positive this file pins rather than hides. Re-run it by importing
`scripts.automod.review` and `scripts.automod.backlog`, passing each item's
`acceptance_clauses` entry to `fence_rail_conflict` over every file in the
module's `BACKLOG_DIR`, and counting the hits.
"""

from __future__ import annotations

import pytest

from scripts.automod import review as RV
from scripts.automod import testpaths as TP

# #5246 clause 3, verbatim from the item's front matter at the round's base.
C5246_3 = ("The diff touches only architecture/memory.md and agent_mcp/fact_improvement.py; "
           "no assertion, tolerance, regex or expected figure in any test file changes "
           "(#4260: the figures are parsed, not needle-matched) — "
           "tests/test_architecture_coverage_doc_claims.py")


def test_the_fence_that_deadlocked_5246_is_reported_as_a_rail_conflict():
    assert RV.fence_rail_conflict(C5246_3) == ["architecture/memory.md",
                                               "agent_mcp/fact_improvement.py"]
    assert RV.PIN_RAIL_SITE == "scripts/automod/gate.py:3331"


def test_the_conflict_note_names_the_rail_and_the_amendable_form():
    # The round has to be able to write the amendment from the refusal alone,
    # so the note carries the rail's file and line and the satisfiable form.
    note = RV.fence_conflict_note(["architecture/memory.md", "agent_mcp/fact_improvement.py"],
                                  "unmet", "the fence is not satisfied")
    assert "scripts/automod/gate.py:3331" in note
    assert "unsatisfiable" in note
    assert "no assertion, tolerance, regex" in note and "predating the round" in note
    assert "`unmet`" in note, "the grader's own word stays in the note"
    assert "the fence is not satisfied" not in note, "its prose about the diff does not"
    assert len(note) <= RV.CLAUSE_NOTE_MAX, note


@pytest.mark.parametrize("clause", [
    "the diff touches only app/x.py, tests/test_x.py",
    "the diff touches only app/x.py and tests/test_x.py",
    "the diff changes only app/x.py and app/harness/tests/test_x.py",
    "the diff changes only app/x.py and scripts/test_x.py",
    "the diff touches only app/x.py, and tests/test_other.py still passes",
])
def test_a_fence_that_admits_a_test_file_reports_no_conflict(clause):
    """The rail is satisfiable the moment the fenced diff can carry a test."""
    assert RV.fence_rail_conflict(clause) == []


def test_a_markdown_only_fence_reports_no_conflict():
    # Without a non-test `.py` the rail never fires, so the fence costs nothing.
    assert RV.fence_rail_conflict(
        "the diff touches only architecture/memory.md and notes/other.md") == []


def test_a_scope_sentence_that_is_not_exhaustive_reports_no_conflict():
    # "and anything else it needs" bounds nothing, so there is no file list to
    # read against the rail.
    assert RV.fence_rail_conflict(
        "the change touches app/x.py and anything else it needs") == []


def test_both_halves_are_read_through_the_rails_own_two_functions(monkeypatch):
    """The detector must measure what the rail measures, not its own idea.

    Flipping either of the rail's two booleans — `is_test_file` and
    `is_test_path`, the pair scripts/automod/gate.py:3331-3333 evaluates —
    flips the verdict, so the predicate cannot drift from the rail it reads.
    """
    calls = []
    monkeypatch.setattr(TP, "is_test_file", lambda p, root=None: (calls.append(("file", p)) or True))
    monkeypatch.setattr(TP, "is_test_path", lambda p, root=None: (calls.append(("path", p)) or True))
    assert RV.fence_rail_conflict(C5246_3) == []
    assert ("file", "agent_mcp/fact_improvement.py") in calls
    assert not any(k == "path" for k, _ in calls), (
        "with every `.py` reading as a test file there is no code change, and "
        "the rail's own first boolean short-circuits before its second")

    calls.clear()
    monkeypatch.setattr(TP, "is_test_file", lambda p, root=None: False)
    monkeypatch.setattr(TP, "is_test_path",
                        lambda p, root=None: (calls.append(("path", p)) or False))
    assert RV.fence_rail_conflict(C5246_3) == ["architecture/memory.md",
                                               "agent_mcp/fact_improvement.py"]
    assert ("path", "architecture/memory.md") in calls and \
        ("path", "agent_mcp/fact_improvement.py") in calls, "the second boolean runs too"


@pytest.mark.parametrize("clause", [
    # A sentence about a hypothetical round, not a bound on this diff.
    "A round touching only `app/kg_store.py` or `workers/queue.py` keeps a per-surface verdict",
    # `only` belongs to the noun: a location, not a file list.
    "after the change the only remaining mention in eval/secondary_routing_eval.py is a comment",
    # The fence bounds a VALUE, and the paths after the colon enumerate evidence.
    "The change is confined to this one file's `description` value: skills/a/SKILL.md, app/autonomy.py",
    # A path with no directory cannot be checked against `testpaths` at all.
    "the diff touches only gate.py",
])
def test_a_path_cited_in_prose_is_not_read_as_a_fence(clause):
    assert RV.fence_rail_conflict(clause) == []


def test_a_test_file_named_in_the_same_sentence_admits_the_rail():
    # #5000 clause 5: the fence admits "those two test files", and the same
    # sentence names a real test path, so the author plainly permits one.
    assert RV.fence_rail_conflict(
        "the diff touches only app/claim_trace_audit.py plus those two test files, "
        "and tests/test_claim_trace_audit.py covers the change") == []
    # In a DIFFERENT sentence it is no longer evidence about this list — that
    # is the residual false positive pinned by the node below.


def test_the_one_known_false_positive_shape_is_recorded_not_hidden():
    """The residual miss in the other direction, kept visible.

    #1953 clause 5 fences to `scripts/autoresearch/run_round.py` "and that test
    file": the admitted test file is prose in a DIFFERENT sentence, which no
    reading of the list can see. So this reports a conflict where the fence is
    in fact satisfiable. The cost of a false report is one attempt-free
    contract refusal and an amendment the next review can refuse; it is not a
    rail being weakened.
    """
    assert RV.fence_rail_conflict(
        "The change is confined to scripts/autoresearch/run_round.py and that test file; "
        "scripts/autoresearch/promote.py appears in no hunk and "
        "tests/test_autoresearch_promotion.py passes unchanged") == [
        "scripts/autoresearch/run_round.py"]
