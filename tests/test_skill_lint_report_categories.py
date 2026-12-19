"""`architecture/skills.md` may not state skill_lint's category table as prose (#5320).

The *skill_lint* section used to open "Eleven rows: nine over the skill file" and then
enumerate eleven categories by hand. The authority for that list is the `rows` list built
inside `render_report`, and the transcription had drifted twice — once corrected on
2026-10-20, and again by four arrivals inside the 30 days before this file was written:
LINE_CITE and LINE_CITE_STALE (#4875/#4718), BAD_INTERPOLATION (#4419) and SCOPED_SKILL
(#4965). None of the four was named on the page.

A stale count is worse than an absent one here because the enumeration reads as the
inventory: a reader checking whether a new bucket has a gate looks for it in the list,
does not find LINE_CITE, and concludes a line-number cite is test-gated — when the ban is
a vault-land refusal, `skill_line_cite_errors` in `scripts/automod/vault_round.py`, wired
into the validated-bucket error chain.

The fix is the one this page already applies to its SIZE figures, where
`tests/test_skill_embed.py` pins the paragraph to `render_size`'s output instead of to a
number parked in prose: the page names `render_report` and enumerates its rows, and THESE
nodes read the list out of `scripts/skill_lint.py` at test time — AST for the list,
module constants for the names the list borrows, `CATEGORY_TRUST` for the trust column —
so nothing here restates what the script owns. Adding a bucket to `rows` without editing
the doc therefore turns the first two nodes red; the page cannot drift by one row again.

Measured at this file's base, not transcribed from the item: `render_report`'s `rows` list
held 15 tuples, `CATEGORY_TRUST` covered the same 15 with DRIFT and STALE at `no` and
DUPLICATE, BURIED_TRIGGER, LINE_CITE and SCOPED_SKILL at `mostly`.
"""

from __future__ import annotations

import ast
import importlib.util
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DOC = ROOT / "architecture" / "skills.md"
SCRIPT = ROOT / "scripts" / "skill_lint.py"

# The renderer's own table is the second instrument for the AST read below, and the
# synthetic result that drives it lives with the trust tests (#903). Imported rather than
# copied, so the two files cannot disagree about what a minimal scan result looks like —
# the same one-source rule this item applies to the doc.
from tests.test_skill_lint_report_trust import _result, _table_rows  # noqa: E402


def _load():
    spec = importlib.util.spec_from_file_location(
        "skill_lint_report_categories", SCRIPT)
    assert spec is not None and spec.loader is not None, (
        f"{SCRIPT} could not be loaded as a module")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sl = _load()

_NUMBER_WORDS = ("one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
                 "thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty")


def _section() -> str:
    """The `## skill_lint` section, up to the next heading."""
    text = DOC.read_text(encoding="utf-8")
    i = text.find("\n## skill_lint\n")
    assert i >= 0, "architecture/skills.md lost its skill_lint section"
    j = text.find("\n## ", i + 1)
    assert j > i, "the skill_lint section does not end at a heading"
    return text[i:j]


def _paragraphs(section: str) -> list[str]:
    return [p for p in section.split("\n\n") if p.strip()]


def published_rows() -> list[str]:
    """Categories the `rows` list in `render_report` publishes, in table order.

    Read from the source every time: the list literal by AST, and each entry that is a
    module-level constant (`DESCRIPTION_CATEGORY`, `LINE_CITE_CATEGORY`, ...) resolved
    through the imported module. A row keyed on a name the module does not define is an
    error here, which is also what makes this instrument unable to drift from the script.
    """
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    lists = [node for fn in ast.walk(tree)
             if isinstance(fn, ast.FunctionDef) and fn.name == "render_report"
             for node in ast.walk(fn)
             if isinstance(node, ast.Assign)
             and any(getattr(t, "id", None) == "rows" for t in node.targets)]
    assert len(lists) == 1, (
        f"expected exactly one `rows = [...]` inside render_report, found {len(lists)}"
        " — the node reads the table from that assignment and cannot guess which one "
        "the report renders if there are two")
    value = lists[0].value
    assert isinstance(value, ast.List), (
        f"`rows` is not a list literal in the source ({type(value).__name__}), so its "
        "entries cannot be read off the syntax tree")
    out: list[str] = []
    for elt in value.elts:
        assert isinstance(elt, ast.Tuple) and elt.elts, (
            f"a report row is not a tuple: {ast.dump(elt)}")
        key = elt.elts[0]
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            out.append(key.value)
        elif isinstance(key, ast.Name):
            assert hasattr(sl, key.id), (
                f"the rows list keys a row on {key.id}, which scripts/skill_lint.py no "
                "longer defines")
            out.append(getattr(sl, key.id))
        else:
            raise AssertionError(
                f"cannot read a report row's category off {ast.dump(key)}")
    return out


def _extra_categories() -> set[str]:
    """Categories the script defines that the table does NOT publish.

    Derived from the module's own `*_CATEGORY` constants, so a bucket reported somewhere
    else in the report (as a section or a carry line) rather than as a table row is a name
    this doc must not enumerate as a row.
    """
    return {v for k, v in vars(sl).items()
            if k.endswith("_CATEGORY") and isinstance(v, str)} - set(published_rows())


def _named(text: str, names) -> set[str]:
    """Which of `names` appear in `text` as whole words.

    Case-sensitive and underscore-aware, so `LINE_CITE` never matches inside
    `LINE_CITE_STALE` and a prose "description" never matches the `DESCRIPTION` category.
    """
    return {n for n in names
            if re.search(r"(?<![A-Za-z0-9_])" + re.escape(n) + r"(?![A-Za-z0-9_])", text)}


def _skill_index_pair() -> list[str]:
    """The two rows that measure the prompt's skill index, off the script's constants."""
    pair = [sl.DESCRIPTION_CATEGORY, sl.BURIED_TRIGGER_CATEGORY]
    assert pair and all(pair), "the script's index-row constants are unusable"
    return pair


def _allowed_figures() -> dict[int, str]:
    """Row counts the section may state, each with the derivation that licenses it."""
    pair = _skill_index_pair()
    total = len(published_rows())
    return {total: "len(rows) in render_report",
            total - len(pair): f"len(rows) minus the {len(pair)} skill-index rows"}


# --------------------------------------------------------------------------- #
# clause 1: set equality between the section's names and the rows list
# --------------------------------------------------------------------------- #

def test_the_rows_list_read_from_source_is_the_table_the_report_renders():
    """The AST read has to be the table a reader meets, or every node below is decorative.

    `render_report` is called with a synthetic scan result and its rendered markdown table
    parsed for categories; that set, in that order, must be what reading the `rows`
    literal produces. A row that reaches the table by another route — or a literal entry
    the renderer drops before printing — fails here rather than leaving the doc pinned to
    a list nobody renders.
    """
    rendered = set(_table_rows(sl.render_report(_result())))
    parsed = published_rows()
    assert rendered == set(parsed), (
        f"the rendered table publishes {sorted(rendered)} but the `rows` literal holds "
        f"{sorted(parsed)}")
    assert len(parsed) == len(set(parsed)), f"a category is published twice: {parsed}"
    assert parsed, "the read found no report rows at all"


def test_the_section_names_exactly_the_categories_the_rows_list_publishes():
    """Every published row is named in the section, and no name of the section is a row.

    The first leg is the one that reads the script against the page: each category in
    `render_report`'s `rows` list has to be named somewhere in the skill_lint section. It
    is what fails today over the four omissions this item exists to catch — LINE_CITE,
    LINE_CITE_STALE, BAD_INTERPOLATION and SCOPED_SKILL were each in the list and absent
    from the page — and the node names none of them, because the expected set is read from
    `scripts/skill_lint.py` every run.

    The second leg is the other direction, and it is a placement rule because the section
    legitimately speaks two vocabularies: the report also counts buckets it never puts in
    the table, and this page says so where it names them. So a category the table does not
    publish is refused inside the two paragraphs that ARE the page's row inventory, and
    anywhere else it is allowed only in a paragraph that says where that count sits instead
    — a bare name in a neutral paragraph is the shape that would read as a row.
    """
    published = published_rows()
    vocab = list(published) + sorted(_extra_categories())
    section = _section()

    missing = set(published) - _named(section, published)
    assert not missing, (
        f"rows the report publishes that architecture/skills.md never names: "
        f"{sorted(missing)} — the enumeration reads as the inventory")

    for para in _paragraphs(section):
        extra = _named(para, vocab) - set(published)
        if not extra:
            continue
        assert "Over the skill file" not in para and "skill index" not in para, (
            f"the page's row inventory names {sorted(extra)}, which render_report's "
            "`rows` list does not publish — it would read as a row")
        assert "table" in para or "section" in para, (
            f"{sorted(extra)} is named without saying where that count sits, and it is "
            "not a table row: name the section of the report that carries it")


# --------------------------------------------------------------------------- #
# clause 2: the table's size is not standing prose
# --------------------------------------------------------------------------- #

def test_the_section_points_at_the_rows_list_and_states_no_stale_row_count():
    """No "Eleven rows" again: the page names its authority, and any count matches it.

    The section has to name `render_report` and the `rows` list it defers to. On top of
    that, a row count is only allowed if the script answers to it — either the whole list
    or the list minus the skill-index pair — and a spelled-out count of the table ("Eleven
    rows", "nine over the skill file") is refused outright, because a word no test can
    re-derive is exactly how the page ended up saying eleven while the table ran fifteen.
    """
    section = _section()
    assert "render_report" in section, (
        "the section must name the function whose `rows` list is the table's authority")
    assert "`rows`" in section, (
        "the section must point at the `rows` list itself, not at the report alone")

    allowed = _allowed_figures()
    for figure in re.findall(r"(\d+)\s+rows?\b", section):
        assert int(figure) in allowed, (
            f"the section states {figure} rows, and scripts/skill_lint.py answers to no "
            f"such count — it publishes {sorted(allowed)} rows as derived: "
            + "; ".join(f"{n} = {why}" for n, why in allowed.items()))
    spelled = re.findall(rf"\b({_NUMBER_WORDS})\s+rows?\b", section, re.IGNORECASE)
    assert not spelled, (
        f"a hand-written count of the table is back in prose: {spelled} — state the "
        "figure the test can re-derive, or name the authority and drop the number")


# --------------------------------------------------------------------------- #
# clause 3: the subset split cannot contradict the pinned total
# --------------------------------------------------------------------------- #

def test_the_skill_index_pair_is_named_by_category_and_the_rest_are_the_skill_file():
    """The split is carried by category names, not by a hand-counted pair.

    `DESCRIPTION` and `BURIED_TRIGGER` are read off `DESCRIPTION_CATEGORY` and
    `BURIED_TRIGGER_CATEGORY`, so a rename moves this node before it can move the doc's
    claim. Both have to appear in the paragraph that says these two measure the prompt's
    skill index, and the skill-file paragraph has to enumerate every published row except
    that pair — which is what makes the old "nine over the skill file" impossible to
    repeat: that figure was a third of the table's rows ago and nothing derives it.
    """
    published = published_rows()
    pair = _skill_index_pair()
    for name in pair:
        assert name in published, (
            f"{name} is no longer a row render_report publishes, so the skill-index "
            "paragraph and the table disagree — re-point this node at the constants")
    index_paras = [p for p in _paragraphs(_section()) if "skill index" in p]
    assert len(index_paras) == 1, (
        f"expected one paragraph describing the skill-index rows, found {len(index_paras)}")
    named_in_index = _named(index_paras[0], pair)
    assert named_in_index == set(pair), (
        f"the skill-index paragraph names {sorted(named_in_index)}, expected both of "
        f"{sorted(pair)} named by category rather than counted")

    skill_file = [p for p in _paragraphs(_section()) if "Over the skill file" in p]
    assert len(skill_file) == 1, (
        f"expected one paragraph enumerating the skill-file rows, found "
        f"{len(skill_file)}")
    expected = set(published) - set(pair)
    named = _named(skill_file[0], published)
    assert named == expected, (
        f"the skill-file enumeration holds {sorted(named)}; the table's rows minus the "
        f"skill-index pair are {sorted(expected)}")


# --------------------------------------------------------------------------- #
# clause 4: the trust paragraph is the CATEGORY_TRUST column, not a remembered one
# --------------------------------------------------------------------------- #

def test_the_trust_paragraph_names_exactly_the_qualified_by_category_trust():
    """The fourth column is reported once, and its qualifications come from the table.

    `CATEGORY_TRUST` holds the verdict for every published row; the section reports that
    column in one paragraph, and that paragraph has to name every category whose cell is
    not `yes` (at this file's base DRIFT and STALE at `no`, DUPLICATE, BURIED_TRIGGER,
    LINE_CITE and SCOPED_SKILL at `mostly`) while laying no qualification on a `yes` row.
    The expected sets are read from `CATEGORY_TRUST` at test time — the mistake this node
    prevents is the one it replaced, where the paragraph named three of the qualified rows
    because three were qualified the day it was written, and BURIED_TRIGGER's `mostly` sat
    in another paragraph nobody went looking in.
    """
    published = set(published_rows())
    assert set(sl.CATEGORY_TRUST) == published, (
        f"CATEGORY_TRUST covers {sorted(set(sl.CATEGORY_TRUST) ^ published)} apart from "
        "the table's rows, so the trust column and the enumeration no longer describe the "
        "same report")
    qualified = {c for c, (verdict, _) in sl.CATEGORY_TRUST.items() if verdict != "yes"}
    unqualified = published - qualified

    trust_paras = [p for p in _paragraphs(_section()) if "CATEGORY_TRUST" in p]
    assert len(trust_paras) == 1, (
        f"the trust column is reported in {len(trust_paras)} paragraphs of the section; "
        "one paragraph, naming the table, is what keeps this node meaningful")
    para = trust_paras[0]
    named = _named(para, published)
    assert named == qualified, (
        f"the trust paragraph names {sorted(named)} but CATEGORY_TRUST qualifies "
        f"{sorted(qualified)}")
    claimed = _named(para, unqualified)
    assert not claimed, (
        f"the trust paragraph qualifies rows CATEGORY_TRUST marks `yes`: "
        f"{sorted(claimed)}")
