"""The added-test denial rail fires only on a denial (2026-12-24, finding 5).

`_ADDED_TEST_DENIAL_RX` voids a whole review when a clause note says the diff adds
no test against a positive `def test_` delta. Its first branch read "diff" and "no
test" anywhere within 80 characters, and two real refusals were voided by it.
"""
from __future__ import annotations

import pytest

from scripts.automod import review as RV

# The two notes the rail voided, verbatim from the ledger (SM of 2026-12-20).
FALSE_TRIPS = [
    "The owed entry at vault HEAD names the dated path, the `git -C ~/obsidian show HEAD:… "
    "| wc -l -c` command, the pair 960 88521 and the void-by-world-state ruling, so it reads "
    "satisfied today. But it was introduced by nightly writer 434cea427 and nothing in this "
    "diff pins a vault item's prose, so a later sweep could drop it with no test going red.",
    "The committed item blob does quote the dated path, the `git show ... | wc -l -c` "
    "command, the pair 960 88521 and void-by-world-state, so the tree satisfies the clause — "
    "but that prose arrived in a nightly writer's vault commit, not this diff, and no test "
    "anywhere references it.",
]

DENIALS = [
    "This round's diff adds no such test; the pin is a prior landing",   # 2026-09-24
    "the pin exists from commit 08a4f4f0, not in this diff's tests",      # 2026-09-24
    "The diff does not add a test for the restart path.",
    "No new test was added by this change.",
    "The patch contains no tests at all.",
    # The three ledger notes (of 36 voided since 2026-09) that the narrowed rail keeps.
    "the diff adds no minting code and no test for it",
    "the diff touches no app/ file and no tests",
    "the diff adds no test",
]

# Shapes from the other 33, which the narrowed rail no longer voids: each says the
# diff did not REMOVE or SKIP a test, or uses "no test" about something else.
NOT_DENIALS = [
    "The diff removes no test and adds one node.",
    "Diff adds no skip/xfail/live_vault marker and deletes no test",
    "the commit message claims exists in no test",
    "the diff is insertions-only with no test deleted",
]


@pytest.mark.parametrize("note", FALSE_TRIPS)
def test_a_legitimate_partial_is_not_a_denial(note):
    parsed = {"clauses": [{"clause": 4, "verdict": "partial", "note": note}]}
    assert RV.added_test_denials(parsed, added_tests=1) == []


@pytest.mark.parametrize("note", NOT_DENIALS)
def test_a_remark_about_removal_or_skips_is_not_a_denial(note):
    assert RV.added_test_denials({"clauses": [{"clause": 1, "note": note}]}, added_tests=2) == []


@pytest.mark.parametrize("note", DENIALS)
def test_a_denial_still_voids(note):
    parsed = {"clauses": [{"clause": 2, "verdict": "partial", "note": note}]}
    (got,) = RV.added_test_denials(parsed, added_tests=4)
    assert got.startswith("clause 2 says the diff adds no test")


def test_a_zero_delta_makes_any_note_true():
    parsed = {"clauses": [{"clause": 1, "note": DENIALS[0]}]}
    assert RV.added_test_denials(parsed, added_tests=0) == []
