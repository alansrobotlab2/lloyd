"""Guards on architecture/retrieval.md — the doc that holds the corpus's only
"What was measured and not kept" table.

Every other architecture page has a doc-claims guard; this one, holding the
rejections, did not (#4788). That absence is the mechanism this file exists to
close, and it is not hypothetical. `architecture/retrieval.md` §4 prices
"djev tournament over 64 rows" at hit −0.046, MRR −0.035, 1.4 s — worse and 2.7×
slower. On 2026-12-02, ten weeks after that row landed, an intake pass read a
video's hill-climbed ranking strategy and filed backlog #4787, "Order the recall
pool by a djev tournament bracket", as work nobody had tried, citing "prior art is
two rejections deep on the same target" — right about #1345 and #1474, wrong about
the bracket, which is this row. Nothing was broken in the intake code for that to
happen: the dedup step compares an idea against *open items*, and the two items
that measured this target are `status: done`, so as #4787's own Risks section put
it, "Those items are closed, so they own nothing." A row in a doc has no open owner
either, and unlike an item it names no id, so no item-to-item similarity can reach
it. What a row *can* carry, and what this file pins, is the thing that makes it
findable and re-checkable from the one place a reader of a ranking question is sent
to: the file and the row, and behind them the closed item whose body is the run's
only surviving prose and the commit that landed it.

So the rule here is narrow and it is about provenance, not about prose style: a
not-kept row must name where its own measurement is recorded. It is applied to the
tournament row alone (#4788's clause), because the other rows predate the rule and
widening it in this diff would be a 17-row edit the item did not ask for. The rows
around the tournament are pinned for their numbers only, so the same guard catches
an edit that quietly nudges a neighbour's figures while it is adding a citation.

Three shapes each extraction has to prove about itself, following
`tests/test_architecture_coverage_doc_claims.py`: the extracted set is asserted
non-empty (a table that stopped parsing would otherwise pass on an empty match);
the check is shown to be able to fail, on text this file writes; and a `~/`
citation resolves against the *account* home, `pwd.getpwuid`, never
`Path.home()` — inside an automod gate the latter is the round's symlink farm,
which is why the coverage guard's `_resolve` does the same.
"""

from __future__ import annotations

import os
import pwd
import re
import subprocess

import pytest

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOC = ROOT / "architecture" / "retrieval.md"
ACCOUNT_HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)

NOT_KEPT_HEADING = "## 4. What was measured and not kept"

#: The tournament row, identified by its idea cell and nothing else, so the row
#: can be reworded around these words but not silently replaced.
TOURNAMENT_KEY = "tournament"

#: The measured result exactly as §4 states it: three figures in this order and no
#: fourth. `_flat` folds the typographic minus U+2212 that this doc spells its
#: negatives with down to ASCII, because the claim being pinned is the numbers and
#: their order, not which dash glyph a 2026-09-21 commit happened to use.
RESULT_FLAT = "hit -0.046, MRR -0.035, 1.4 s"
SLOWER_BY = "2.7× slower"

#: Where the run is recorded, and what proves that. #1353's body carries the
#: rejection's only surviving prose ("Tournament ranking over 64 rows: worse on
#: every metric, 2.7× slower") and `dd21c88e0` is the commit that landed this table;
#: `eval/measurements/` holds no artifact for the run, which is the half of
#: "impossible to re-derive" that made the idea re-filable.
MEASURING_ITEM = "#1353"
MEASURING_COMMIT = "dd21c88e0"

#: Rows either side of the tournament whose numbers this diff must not disturb.
NEIGHBOUR_FIGURES = {
    "#1345": ("44 rows +0.011 hit", "92 rows −0.115"),
    "#1474": ("MRR −0.064 to −0.067",),
}


def _flat(text: str) -> str:
    """Whitespace-collapsed, minus-normalised text, for figure comparisons."""
    return " ".join(text.replace("\u2212", "-").split())


def _not_kept_body(text: str | None = None) -> str:
    """§4's body, up to the next `## ` heading. Non-empty by assertion."""
    text = DOC.read_text(encoding="utf-8", errors="replace") if text is None else text
    if NOT_KEPT_HEADING not in text:
        raise AssertionError(
            f"{NOT_KEPT_HEADING!r} is not a heading any more, so the table every "
            "measured rejection lands in has moved and no intake grep can reach it")
    rest = text.split(NOT_KEPT_HEADING, 1)[1]
    body = rest.split("\n## ", 1)[0]
    assert body.strip(), "§4 has no body"
    return body


def _rows(body: str | None = None) -> list[tuple[str, str, str]]:
    """The §4 table as `(idea, result, why)` triples.

    Asserts it parsed: three cells per row, and a row count large enough that a
    regex matching nothing cannot read as a clean table.
    """
    rows = []
    for ln in (body if body is not None else _not_kept_body()).splitlines():
        if not ln.startswith("|"):
            continue
        cells = [c.strip() for c in ln.strip().strip("|").split("|")]
        if len(cells) != 3 or cells[0] in ("idea", "---"):
            continue
        assert all(cells), f"§4 row with an empty cell: {ln!r}"
        rows.append((cells[0], cells[1], cells[2]))
    assert len(rows) >= 15, (
        f"§4 parsed to {len(rows)} rows; the table held 18 at #4788, so this is the "
        "extraction breaking, not the table shrinking")
    with_a_number = [r for r in rows if re.search(r"\d", r[1])]
    assert len(with_a_number) >= len(rows) // 2, (
        f"only {len(with_a_number)}/{len(rows)} rows state a number, so §4 is no "
        "longer a table of *measured* rejections and the rule below grades nothing")
    return rows


def _row(key: str = TOURNAMENT_KEY) -> tuple[str, str, str]:
    """The row whose idea cell contains `key` — exactly one, by assertion."""
    hits = [r for r in _rows() if key in r[0].lower()]
    assert len(hits) == 1, (
        f"{len(hits)} §4 rows name {key!r}; the row #4788 pins must be findable by "
        "its idea, which is how a proposer grepping for a mechanism reaches it")
    return hits[0]


def _provenance_problems(idea: str, why: str) -> list[str]:
    """What a not-kept row owes a reader about its own measurement.

    Three things, each because the intake pass that re-filed the bracket could not
    supply it: an item id the row came out of, a path naming where the record lives,
    and the commit that landed it. A row with none of these is a claim a reader can
    neither cite nor re-run, which is the state #4787 was filed from.
    """
    problems = []
    flat = _flat(why)
    if MEASURING_ITEM not in flat:
        problems.append(f"{idea!r}: the row does not name the item its measurement "
                        f"is recorded in ({MEASURING_ITEM})")
    if not re.search(r"(?:backlog|eval/measurements)/[\w.*-]+", flat):
        problems.append(f"{idea!r}: the row names no file holding the record — a "
                        "`backlog/…` item body or an `eval/measurements/…` artifact")
    if not re.search(r"\b[0-9a-f]{7,40}\b", flat):
        problems.append(f"{idea!r}: the row names no commit, so the record cannot be "
                        "read as it was written")
    return problems


def test_the_not_kept_table_is_still_a_table_of_measured_rejections():
    """Vacuity guard for every other node here: §4 parses, and what it parses to is
    a measured-rejection table rather than an empty list."""
    rows = _rows()
    assert len(rows) >= 15
    for idea, result, why in rows:
        assert result and why, f"{idea!r}: a §4 row lost a cell"


def test_the_tournament_row_still_states_the_measured_result_unchanged():
    """Clause 3's "with its numbers unchanged": the result cell is the same three
    figures in the same order, and the verdict cell still carries the cost.

    Adding provenance to a row is exactly the moment its numbers get "tidied", and
    a tidied −0.046 is a different measurement than the one that settled the
    question — #4787 nominated MRR as the judge of a re-run, so the sign and the
    size of this row's MRR delta are the whole argument.
    """
    idea, result, why = _row()
    assert _flat(result) == RESULT_FLAT, (
        f"the tournament row's result cell now reads {result!r}, not {RESULT_FLAT!r}")
    assert _flat(why).startswith("worse and"), (
        f"the verdict moved: {why!r}")
    assert _flat(SLOWER_BY) in _flat(why), f"the cost claim left the row: {why!r}"


def test_the_tournament_row_names_where_its_measurement_is_recorded():
    """Clause 3: the row is now a citation, not only a claim.

    The check is a predicate over the row's own cells so that the positive-control
    node below can plant its absence; a `grep -q 1353` in the gate would pass on the
    idea cell alone and grade nothing.
    """
    idea, _result, why = _row()
    problems = _provenance_problems(idea, why)
    assert problems == [], "the not-kept row is unfindable from its own text:\n  " + \
        "\n  ".join(problems)


def test_a_row_that_names_no_source_does_not_pass():
    """The control: the predicate above bites on the shape §4 had before this round.

    The planted text is the row as it stood at triage — verdict, numbers, no
    provenance — which is the exact form of the gap #4787 fell into.
    """
    idea, result, why = _row()
    stripped = re.sub(r"\.\s*No .*", "", _flat(why))
    assert stripped != _flat(why), (
        "the provenance clause is not the trailing sentence this control strips, so "
        "its absence would go unnoticed")
    assert _provenance_problems(idea, stripped), (
        "a row naming no item, no file and no commit still passes, so the row is "
        "still only a claim")
    assert RESULT_FLAT in _flat(stripped) + _flat(result), (
        "the control dropped the measured figures too, so it proves nothing about "
        "provenance alone")


@pytest.mark.live_vault
def test_the_record_the_row_points_at_exists_and_agrees_with_it():
    """The seam this item is about, crossed for real: the citation resolves out of
    the repo and into the vault, and the body says what the row quotes.

    A pointer to a file that is not there is worse than the bare row it replaced,
    because it reads as satisfied — so this node opens the path the row names and
    matches the quoted sentence against the item's own text. `~/` is the account
    home, as `tests/test_architecture_coverage_doc_claims.py::_resolve` rules.
    """
    why = _row()[2]
    m = re.search(r"~/(obsidian/[\w./\-]+\.md)", why)
    assert m, f"the row cites no resolvable ~/ path: {why!r}"
    target = ACCOUNT_HOME / m.group(1)
    if not target.is_file():
        pytest.skip(f"{target} is not present in this checkout's vault")
    # The item's bullet is `- **Tournament ranking over 64 rows:** worse…`; the row
    # quotes it as prose, so the emphasis markers are what differ and nothing else.
    body = _flat(target.read_text(encoding="utf-8", errors="replace").replace("*", ""))
    assert _flat(MEASURING_ITEM) in _flat(why), (
        "the row cites the item body by path but never says which item it is")
    quote = re.search(r'"([^"]*Tournament[^"]*)"', why)
    assert quote, f"the row quotes no sentence from the item: {why!r}"
    assert _flat(quote.group(1)) in body, (
        f"the row quotes {quote.group(1)!r} but {m.group(1)} does not say that — the "
        "quote, not just the path, is the record")
    assert _flat(SLOWER_BY) in body, (
        "the closed item no longer states the cost the row prices the idea at")


def test_the_commit_the_row_names_is_the_one_that_landed_the_row():
    """`git log -S'tournament'` over this doc returns the sha the row names, and
    nothing else.

    The pickaxe counts changes in the number of occurrences, so adding a citation to
    a row that already names the mechanism does not add a commit here — which is
    what makes this a provenance claim rather than a claim about whoever last typed
    in the file. It is the command #4788's own triage ran, and it is what a reader
    holding only the row can run to check it.
    """
    why = _row()[2]
    assert _flat(MEASURING_COMMIT) in _flat(why), (
        f"the row names no commit: {why!r}")
    try:
        out = subprocess.run(
            ["git", "-C", str(ROOT), "log", "-Stournament", "--format=%h",
             "--", "architecture/retrieval.md"],
            capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        pytest.skip(f"git unavailable: {exc}")
    if out.returncode != 0:
        pytest.skip(f"git log failed: {out.stderr.strip()[:120]}")
    shas = out.stdout.split()
    assert shas, "the pickaxe found no commit touching 'tournament' in this doc"
    assert shas[0].startswith(MEASURING_COMMIT[:8]), (
        f"{MEASURING_COMMIT} is named as the row's origin but the pickaxe's newest "
        f"commit is {shas[0]} — the row was rewritten somewhere else")
    assert any(s.startswith(MEASURING_COMMIT[:8]) for s in shas), (
        f"{MEASURING_COMMIT} is not in {shas}, so the row's provenance claim is wrong")


def test_the_rows_around_the_tournament_kept_their_numbers():
    """Adding provenance to one row must not move the figures of another.

    Each figure is looked up in the row that owns the id, so a neighbour's number
    going missing fails here rather than showing up as an unclaimed literal.
    """
    rows = _rows()
    for item_id, figures in NEIGHBOUR_FIGURES.items():
        hits = [r for r in rows if item_id in r[0]]
        assert hits, f"§4 lost its {item_id} row"
        flat = _flat(" ".join(" ".join(r[1:]) for r in hits))
        for fig in figures:
            assert _flat(fig) in flat, (
                f"§4's {item_id} row no longer states {fig!r} — the tournament row "
                "may have absorbed it")
