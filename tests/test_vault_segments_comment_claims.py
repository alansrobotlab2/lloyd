"""#5365: the comment on the fan-out's `plans` entry must describe the index that
exists today, and it must not be deletable to get out of this file's way.

`agent_mcp/vault.py`'s `VAULT_SEGMENTS` is what the qmd daemon is asked for:
`_qmd_daemon_search` puts `list(VAULT_SEGMENTS)` on the wire as `collections`, the
memory route sends it when a caller names no scope (`app/routers/memory.py`), and
`set(VAULT_SEGMENTS)` is what decides whether a caller's scope is real. The last
entry carried the trailing comment `# #4276: named, not yet indexed` from 63914918c
(2026-11-24, #4551). That was true when it was written — `tests/test_qmd_index_template.py`
held `AWAITING_INDEX = {"plans"}` then. cfd3fa8a7 (2026-11-26, "#4276: plans is an
indexed qmd collection; template re-synced, both pending sets empty") emptied that
set, declared `plans` in `agent-services/conf/qmd-index.yml` and in the daemon's own
`~/.config/qmd/index.yml`, and did not touch `agent_mcp/vault.py` — so the sentence
went false on that commit and nothing came back for it, while
`architecture/qmd.md` §2 moved on and says "indexed 2026-11-26 (#4276)". The module
and the doc disagreed at the same HEAD.

The ban is not decorative, and the reason is the shape of the wrong edit it invites.
That comment was the only sentence in the module answering "does naming this segment
buy anything?", sitting two lines under a note that is precisely about which names in
the list are real. A reader who believes it has a cheap, invisible edit available:
drop `plans` from the fan-out as dead weight. qmd answers a collection it does not
declare with HTTP 200 and zero rows rather than an error — #3160's silent-empty
failure — so nothing downstream would notice. That is why the three pins below are
conjoined rather than one grep:

  * the phrase is gone from the module anywhere, not only off that line;
  * `plans` is still an element of the fan-out, so the ban cannot be satisfied by
    deleting the entry together with the comment;
  * the entry still carries a statement that it is indexed, and that statement still
    names the date and the item, so deleting the comment alone also fails.

Membership is pinned here against the source text because this file's subject is the
text; the value itself is pinned as behaviour by
`tests/test_architecture_collection.py::test_plans_is_a_member_exactly_once_under_every_architecture_mode`
(`VAULT_SEGMENTS.count("plans") == 1` across every mode) and reaching the daemon by
`tests/test_qmd_query_shape.py::test_the_fan_out_names_plans_on_the_wire`.

The source is read as raw bytes because a comment is invisible to an import: `ast`
sees the assignment and no word of what the author wrote beside it, so a test built on
`vault.VAULT_SEGMENTS` would pass whatever this comment claimed. The module is still
imported once, as the control that the file being grepped is the file that gets loaded.
Style follows `tests/test_stale_mtls_comment_claims.py`: name the corpus, show it is
present and non-empty before anything is searched, and put a positive control beside
every zero-hit ban — here the controls are mangled copies of the real source, so each
node is shown to be able to fail rather than merely to be green.
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
MODULE = REPO / "agent_mcp" / "vault.py"

#: The false claim, banned across the whole module rather than only off the `plans`
#: line. The rule is "this module must not tell a reader a fan-out name is dead
#: weight", and a second copy of the same sentence over another segment is the same
#: defect — the #1759 asymmetry, one surface corrected and its neighbour left to rot.
STALE_PHRASES = ("not yet indexed",)

#: The date the collection went live and the item that landed it, in the wording
#: `architecture/qmd.md` §2 ("indexed 2026-11-26 (#4276)") and
#: `agent-services/conf/qmd-index.yml` ("#4276, indexed 2026-11-26") already use, so
#: the module, the doc and the template state one fact in one shape.
INDEXED_DATE = "2026-11-26"
INDEXED_ITEM = "#4276"

#: The word the comment must keep, so a comment reduced to `# #4276` — an item number
#: that used to mean "named, pending" and would now read as an orphan — does not pass
#: as a statement that anything was indexed.
INDEXED_WORD = "indexed"

SEGMENT = "plans"


def _source() -> str:
    return MODULE.read_text(encoding="utf-8")


def _segments_block(source: str) -> str:
    """The exact source lines of the ``VAULT_SEGMENTS = [...]`` assignment.

    Located through the AST so the pin tracks the assignment and not a string that
    happens to appear somewhere else in this 3,900-odd-line module. Raises rather than
    returning "": a fan-out this file cannot find is the case where every pin below
    must stop claiming to have looked.
    """
    tree = ast.parse(source)
    lines = source.splitlines(keepends=True)
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "VAULT_SEGMENTS"
                for t in node.targets):
            block = "".join(lines[node.lineno - 1:node.end_lineno])
            return block if block.endswith("\n") else block + "\n"
    raise AssertionError(
        "`VAULT_SEGMENTS` is no longer a plain assignment in agent_mcp/vault.py, so "
        "the comment pins in this file have nothing to read")


def _fan_out_names(source: str) -> list[str]:
    """The declared fan-out as the interpreter sees it, from the literal's AST."""
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "VAULT_SEGMENTS"
                for t in node.targets):
            return list(ast.literal_eval(node.value))
    return []


def _plans_entry_line(source: str) -> str:
    """The source line holding the `plans` element, or "" when it has none."""
    for line in _segments_block(source).splitlines():
        if f'"{SEGMENT}"' in line:
            return line
    return ""


def _plans_comment(source: str) -> str:
    """The comment the `plans` entry itself carries.

    Its own line's trailing comment, or a comment on the line directly above it — the
    two shapes a note attached to one element of a list literal takes. Anything else
    (a paragraph over the whole list, prose in a docstring, this file) is not the
    entry carrying a comment, which is the thing #5365 clause 1 asks for.
    """
    lines = _segments_block(source).splitlines()
    for i, line in enumerate(lines):
        if f'"{SEGMENT}"' in line:
            found = []
            if "#" in line:
                found.append(line.split("#", 1)[1].strip())
            if i > 0 and lines[i - 1].lstrip().startswith("#"):
                found.append(lines[i - 1].lstrip().lstrip("#").strip())
            return "\n".join(found)
    return ""


def _stale_hits(source: str) -> list[str]:
    return [f"{n}: {line.strip()}"
            for n, line in enumerate(source.splitlines(), 1)
            if any(phrase in line for phrase in STALE_PHRASES)]


def _drop_plans_comment(source: str) -> str:
    """The real module with the entry's comment deleted and the code left alone."""
    out = []
    changed = False
    for line in source.splitlines(keepends=True):
        if f'"{SEGMENT}"' in line and "#" in line:
            line = line.split("#", 1)[0].rstrip() + "\n"
            changed = True
        out.append(line)
    assert changed, (
        "the control cannot delete a comment this module does not have, so a green "
        "pin below would mean nothing was ever pinned")
    return "".join(out)


def test_the_module_is_the_corpus():
    """The corpus exists and is the file the pins claim, before anything is banned."""
    source = _source()
    assert MODULE.is_file() and len(source) > 10_000, (
        f"{MODULE} is not the module this file was written about")
    # The positive control the zero-hit ban below needs: the phrase's own vocabulary
    # is ordinary prose here, so `STALE_PHRASES` matching nothing can mean clean
    # comment text and nothing else.
    assert "VAULT_SEGMENTS" in source
    assert "qmd" in source
    assert _fan_out_names(source), "the fan-out literal does not parse as a list"


def test_no_line_in_the_module_says_a_fan_out_name_is_not_yet_indexed():
    """#5365 clause 1, second half: the false phrase appears nowhere in the module."""
    assert _stale_hits(_source()) == [], (
        "the module tells a reader a fan-out segment is dead weight again, which is "
        "the claim that invites dropping it from the fan-out — and qmd answers an "
        "undeclared collection with 200 and no rows, so the loss is silent (#3160)")


def test_the_ban_fires_on_the_phrase_it_bans():
    """Positive control for the node above: it can fail, so a zero is a reading.

    The same detector, run over the module as #5365 found it: the entry's own code
    text, re-commented with the clause as it stood at #4551. Splicing onto the live
    line rather than replacing a fixed literal is what keeps this control honest —
    a literal written for one wording goes red the day the sentence is reworded for
    a true reason, and a control that can only fire on yesterday's text proves
    nothing about tomorrow's. Without this node an editor that renamed the phrase,
    or a detector whose pattern lost its argument, would leave the ban green.
    """
    src = _source()
    entry = _plans_entry_line(src)
    assert entry, "no plans entry to put the old clause back onto"
    restored = src.replace(
        entry,
        entry.split("#")[0].rstrip() + f"  # {INDEXED_ITEM}: named, not yet indexed")
    assert restored != src, (
        "the control could not put the pre-fix comment back, so it tests nothing "
        f"about the real line: {repr(entry)}")
    hits = _stale_hits(restored)
    assert len(hits) == 1 and SEGMENT in hits[0], (
        f"the detector missed the exact phrase #5365 was filed about: {hits}")


def test_the_plans_entry_is_in_the_fan_out_and_says_it_is_indexed_with_its_date():
    """#5365 clauses 1 and 2 together, against the module's raw source text.

    Conjoined on purpose: the ban above is satisfiable by deleting the entry along
    with the comment, and the membership pin is satisfiable by deleting the comment,
    so only the two together force the sentence to be *corrected*.
    """
    source = _source()
    assert SEGMENT in _fan_out_names(source), (
        f"`{SEGMENT}` is out of the fan-out; this module's comment used to be the "
        "reason a reader would think that was harmless")
    comment = _plans_comment(source)
    assert comment, (
        "the `plans` entry carries no comment at all. Deleting the sentence is not a "
        "fix: the entry needs a statement a reader can check, and a bare name in a "
        "list of twelve is exactly what made the old claim load-bearing")
    for required in (INDEXED_WORD, INDEXED_DATE, INDEXED_ITEM):
        assert required in comment, (
            f"the comment on the `plans` entry ({comment!r}) does not name "
            f"{required!r}, so it cannot be checked against the landing that made "
            "the collection live")


def test_deleting_the_comment_would_fail_the_pin():
    """#5365 clause 2: the guard cannot be satisfied by removing the sentence."""
    mangled = _drop_plans_comment(_source())
    assert _plans_comment(mangled) == "", (
        "the control failed to strip the comment, so the node above was not shown to "
        "be able to fail")
    assert SEGMENT in _fan_out_names(mangled), (
        "the control was supposed to change a comment and nothing else")


def test_dropping_the_segment_would_fail_the_pin():
    """And the mirror: the membership half bites when the entry goes away."""
    source = _source()
    mangled = _segments_block(source).replace(f'"{SEGMENT}",', "")
    assert mangled != _segments_block(source), "the control changed nothing"
    assert SEGMENT not in _fan_out_names(source.replace(
        _segments_block(source), mangled))
    assert _plans_entry_line(source) != ""


def test_the_pinned_text_is_the_module_that_gets_loaded():
    """The seam: grepping a file is only pinning the running system if that file is
    the one `import agent_mcp.vault` resolves to, and the value it exports still
    agrees with the text above.

    `agent_mcp/vault.py` rewrites `VAULT_SEGMENTS` in place at import
    (`apply_architecture_collection`), so the imported list can legitimately differ
    from the literal by the `architecture` slot; `plans` is not part of that swap and
    must be present on both sides, which is what makes the raw-text pin and the live
    value one claim rather than two.
    """
    from agent_mcp import vault

    assert Path(vault.__file__).resolve() == MODULE.resolve(), (
        f"this file greps {MODULE} but the import resolves to {vault.__file__}")
    assert SEGMENT in vault.VAULT_SEGMENTS, (
        "the loaded fan-out no longer asks qmd for the collection whose comment this "
        "file guards, so the comment is now describing a name nothing sends")
    assert vault.VAULT_SEGMENTS.count(SEGMENT) == 1, (
        "named twice and the same documents are scored twice into one pool")
