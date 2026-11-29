"""#4688 — the pins this suite can hold for all four clauses of the item.

Clause 4 is the original reason this file exists: prose that promises a renderer
must name one the tree has. Clauses 1 and 2 are pinned here too, as mirrors,
because the review of the first round returned them as `partial` for the same
reason: the nodes that actually exercise them (`web/src/lib/sessionLabel.test.ts`,
`web/src/components/SessionsPanel.test.tsx`) are vitest specs, and a vitest node id
resolves to nothing in a pytest run — so the citation could not be checked. They
stay vitest specs, because that is the only place the render can be executed:
**no pytest node in this repository runs vitest** (`git grep -ln vitest -- tests/`
returns source mirrors and one `vitest.config.ts` include-check, never a spawn),
and each mirror there carries the same waiver — it pins the source, and
`vitest run` is the thing that runs it. So this file does two jobs for those two
clauses: it mirrors the semantic a JS test cannot state from the inside (which
arm is consulted first, whether the element is conditional at all, whether the
component under test is the component the panel renders), and it pins the shapes
the vitest spec must keep asserting, so the mirror and the runner cannot drift
apart silently — deleting the fallback case from the spec reddens this file.

## What the field was, and why a docstring was the bug

`browser_metadata` was written, shipped and read by nothing, and the reason it
survived is that two comments in `app/routers/sessions.py` and one line of
`architecture/browser-side-panel.md` said the session list rendered it. A lie in
a docstring is worse than no docstring: the next reader of
`architecture/browser-side-panel.md` step 2, or of this endpoint, would believe
the panel→session data path closed end to end and go and file the *rendering*
somewhere else, or file nothing. The item that fixed it (#4688) closed the gap
by building the hop — `browserPageLabel` in `web/src/lib/sessionLabel.ts`, drawn
by `SessionRow` in `web/src/components/SessionsPanel.tsx`.

Those nodes in `web/` prove the row draws the label. This file proves the other
half, which no JS test can reach: that the prose still points at the file that
draws it. Each node reads the path(s) the *prose* spells out and then asks the
filesystem whether that file reads the label helper, so retyping a comment to
name a component that stopped drawing the label — or deleting the path, which is
the same lie in a subtler form — reddens here. It also runs the check the other
way round: whichever non-test file in `web/src` actually carries the page-label
element must be one the prose names.

Both directions matter. A grep for the string `browser_metadata` cannot see
either failure: the field name can survive in prose and in the ship line long
after the component that reads it is gone, which is precisely how the original
defect stayed invisible.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_ROUTER = ROOT / "app" / "routers" / "sessions.py"
_DOC = ROOT / "architecture" / "browser-side-panel.md"
_LABEL_MODULE = ROOT / "web" / "src" / "lib" / "sessionLabel.ts"

#: A `web/src` source path exactly as the prose spells it (the backticks around
#: it in markdown and in a Python docstring are simply not in the class).
#: `tsx` FIRST: with `ts|tsx` the alternation wins for `.tsx` and the pattern
#: hands back `SessionsPanel.ts`, a path that exists nowhere — measured, in the
#: first run of this file, on all three passages at once.
_WEB_PATH = re.compile(r"web/src/[\w./-]+\.(?:tsx|ts)(?![\w])")

#: The marker `SessionRow` puts on the page-label element. Pinned here as a
#: literal because it is the seam between the two suites: the vitest nodes in
#: `web/src/components/SessionsPanel.test.tsx` assert the element appears with
#: it, and this file asserts that whatever draws it is what the prose names.
_PAGE_MARKER = "data-browser-page"

#: The two sentences that were the lie. Kept verbatim so a rewrite that
#: re-adopts either phrasing — the shape of which is what made the claim read as
#: fact — is caught rather than re-triaged.
_OLD_LIES = (
    "can label sessions in the main app's session list",
    "can render a per-row page label",
)


def _endpoint_doc() -> str:
    tree = ast.parse(_ROUTER.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and node.name == "patch_session_metadata":
            doc = ast.get_docstring(node)
            assert doc, "patch_session_metadata lost the docstring that names a renderer"
            return doc
    raise AssertionError(
        "patch_session_metadata is gone from app/routers/sessions.py; the "
        "chrome side-panel's metadata PATCH is what step 2 of "
        "architecture/browser-side-panel.md describes")


def _listing_comment() -> str:
    """The comment block directly above the field's ship line, if it has one."""
    lines = _ROUTER.read_text(encoding="utf-8").splitlines()
    # `patch_session_metadata` returns the same key with the same value, and
    # stripped of indentation the two lines are byte-identical — so the search
    # is bounded to the listing's own line range rather than to a count that the
    # echo line breaks. (Measured: a file-wide search finds 2.)
    listing = [n for n in ast.parse("\n".join(lines)).body
               if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
               and n.name == "_collect_chat_sessions"]
    assert listing, "_collect_chat_sessions is gone from app/routers/sessions.py"
    fn = listing[0]
    ships = [i for i, ln in enumerate(lines, start=1)
             if ln.strip() == '"browser_metadata": data.get("browser_metadata"),'
             and fn.lineno <= i <= fn.end_lineno]
    assert len(ships) == 1, (
        f"expected one browser_metadata ship line inside _collect_chat_sessions, "
        f"found {len(ships)} — the listing that carries the field moved")
    block: list[str] = []
    i = ships[0] - 2          # 0-based index of the line above the ship line
    while i >= 0 and lines[i].strip().startswith("#"):
        block.append(lines[i].strip().lstrip("#").strip())
        i -= 1
    assert block, (
        "the browser_metadata ship line has no comment above it; the field is "
        "shipped on faith, which is how #4688's premise stayed true for a month")
    return "\n".join(reversed(block))


def _step_two() -> str:
    """Step 2 of the side-panel doc, from its number to step 3's."""
    text = _DOC.read_text(encoding="utf-8")
    start = text.index("2. `PATCH /api/sessions/{id}/metadata`")
    rest = text[start + 1:]
    end = rest.index("\n3. ")
    return text[start:start + 1 + end]


def _call_site(src: str) -> bool:
    """Does this source CALL the helper, rather than merely name it in prose?

    `web/src/api.ts` documents the field by pointing at `browserPageLabel`, and a
    comment that names a function is not a read of it — the first cut of this
    check counted api.ts as a reader on the strength of that comment alone.
    """
    return "browserPageLabel(" in src


def _files_reading_the_helper() -> list[str]:
    """Every non-test `web/src` file that calls `browserPageLabel`."""
    out = []
    for p in sorted((ROOT / "web" / "src").rglob("*.ts*")):
        if ".test." in p.name or p == _LABEL_MODULE:
            continue          # the definition site is not a consumer
        if _call_site(p.read_text(encoding="utf-8")):
            out.append(str(p.relative_to(ROOT)))
    return out


def _assert_prose_names_a_reading_file(text: str, where: str) -> list[str]:
    named = []
    for raw in _WEB_PATH.findall(text):
        assert (ROOT / raw).is_file(), (
            f"{where} names {raw}, which is not in the tree")
        named.append(raw)
    assert named, (
        f"{where} names no web/src component at all, so it promises a renderer "
        "the tree cannot show — which is the defect #4688 was filed for")
    helper = _LABEL_MODULE.relative_to(ROOT).as_posix()
    readers = [raw for raw in named if raw != helper
               and _call_site((ROOT / raw).read_text(encoding="utf-8"))]
    assert readers, (
        f"{where} names {named}, and none of those files calls "
        "browserPageLabel — the component the prose points at stopped drawing "
        "the page label, or was renamed without the prose following")
    return named


def _prose_web_paths(text: str) -> list[str]:
    """The `web/src` paths a passage spells out, with no judgement attached."""
    return _WEB_PATH.findall(text)


def _all_three_prose_names() -> tuple[set[str], set[str]]:
    """(paths named by the three passages, the drawers of the page label)."""
    named: set[str] = set()
    for text in (_endpoint_doc(), _listing_comment(), _step_two()):
        named.update(_prose_web_paths(text))
    drawers = {str(p.relative_to(ROOT))
               for p in sorted((ROOT / "web" / "src").rglob("*.tsx"))
               if ".test." not in p.name and _PAGE_MARKER in p.read_text(encoding="utf-8")}
    return named, drawers


def test_the_endpoint_docstring_names_a_component_that_reads_the_label():
    doc = _endpoint_doc()
    _assert_prose_names_a_reading_file(doc, "patch_session_metadata's docstring")
    for lie in _OLD_LIES:
        assert lie not in doc, f"the docstring re-adopted the promise `{lie}`"


def test_the_chat_listing_comment_names_a_component_that_reads_the_label():
    comment = _listing_comment()
    _assert_prose_names_a_reading_file(
        comment, "_collect_chat_sessions' browser_metadata comment")
    for lie in _OLD_LIES:
        assert lie not in comment, f"the listing comment re-adopted the promise `{lie}`"


def test_the_doc_step_that_promises_the_label_names_a_reading_component():
    _assert_prose_names_a_reading_file(
        _step_two(), "architecture/browser-side-panel.md step 2")


def test_the_file_that_draws_the_page_label_is_one_the_prose_names():
    """The other direction: the renderer must not run ahead of the prose.

    A component can start drawing the label without the endpoint prose ever
    being updated, and then the doc is silently behind the tree — the same
    broken claim, seen from the side that a docstring grep never shows.

    One cause, one failure: whether each passage *itself* names a reading
    component is the three nodes above' business, and this one asks only
    about the files that draw the marker. Re-asserting the passages here made
    a single prose edit surface as four failures, which is what the first
    round's review flagged as noise.
    """
    named, drawers = _all_three_prose_names()
    assert drawers == {"web/src/components/SessionsPanel.tsx"}, (
        f"`{_PAGE_MARKER}` is drawn by {sorted(drawers)}; the page label element "
        "lives in exactly one component, and the prose has to name it")
    silent = sorted(drawers - named)
    assert not silent, (
        f"{silent} draws the page label but no passage names it; the passages "
        f"name {sorted(named)}")


def test_the_page_label_goes_through_the_shared_label_helper():
    """One label module, so the page label cannot fork into a local copy.

    `sessionLabel.ts` exists because the fallback chain has to agree across the
    chat list, the header, the dashboard and the Inner Voice picker; a page
    label derived in the component would be the first place two surfaces can
    disagree about what a browser session is called.
    """
    label_src = _LABEL_MODULE.read_text(encoding="utf-8")
    assert re.search(r"export function browserPageLabel\(", label_src), (
        "browserPageLabel is no longer exported from web/src/lib/sessionLabel.ts")

    drawers = _files_reading_the_helper()
    assert drawers, "nothing in web/src calls browserPageLabel any more"
    for rel in drawers:
        src = (ROOT / rel).read_text(encoding="utf-8")
        assert re.search(r"import\s*\{[^}]*browserPageLabel[^}]*\}\s*from\s*"
                        r"'(@/lib/sessionLabel|\.\./lib/sessionLabel|\./sessionLabel)'",
                        src), (
            f"{rel} mentions browserPageLabel without importing it from "
            "web/src/lib/sessionLabel.ts, so it is not the shared helper")


def test_the_doc_no_longer_claims_the_metadata_write_goes_nowhere():
    """The 2026-11-29 review's `Filed:` note, now that the hop is built.

    It recorded a true thing about the tree at the time (`browser_metadata` was
    read by nothing in `web/src`) and it is the kind of note that must not
    outlive its truth: a reader cannot tell from the sentence that #4688 has
    since built the renderer, and step 2 above now says where the label shows.
    """
    text = _DOC.read_text(encoding="utf-8")
    flat = " ".join(text.split())
    assert "goes nowhere" not in text, (
        "the Filed: note that the metadata write goes nowhere is still in the "
        "doc; #4688 built the renderer it was filed against")
    # Whitespace-flattened: the note wrapped across four lines, so a literal
    # `read by nothing` would have missed it on the original layout.
    assert "read by nothing in `web/src`" not in flat, (
        "the note claiming web/src reads nothing is still in the doc")
    assert "never rendered" not in flat, (
        "the note claiming the page label is never rendered is still in the doc")
    # And the write itself is still documented, so deleting the note did not
    # take step 2's own claim with it.
    assert "`PATCH /api/sessions/{id}/metadata`" in _step_two()


# ── clauses 1 and 2: the semantics a JS test cannot state from inside ─────────
#
# The first round's review graded both `partial` for one reason: the nodes that
# execute them are vitest specs, and `web/src/lib/sessionLabel.test.ts::…` is not
# a node a pytest run can resolve, so the citation was unverifiable. The specs
# stay — they are the only place the render is actually executed — and what is
# pinned here is the part a source mirror can settle: which arm the helper
# consults first, whether the element is conditional at all, and whether the
# component the spec exercises is the one the panel renders.

_HELPER_SPEC = ROOT / "web" / "src" / "lib" / "sessionLabel.test.ts"
_PANEL = ROOT / "web" / "src" / "components" / "SessionsPanel.tsx"
_PANEL_SPEC = ROOT / "web" / "src" / "components" / "SessionsPanel.test.tsx"

_LABEL_FN = re.compile(
    r"export function browserPageLabel\([^{]*\)\s*:\s*string\s*\{(.*?)\n\}", re.S)


def _vitest_describe(path: Path, name: str) -> str:
    """One `describe` block from a vitest spec, whitespace-flattened.

    Brace-matched rather than line-ranged, because the specs wrap their
    assertions across lines and a line range would move every time someone
    reflows one.
    """
    text = path.read_text(encoding="utf-8")
    for marker in (f'describe("{name}"', f"describe('{name}'"):
        start = text.find(marker)
        if start >= 0:
            break
    else:
        raise AssertionError(
            f"{path.relative_to(ROOT)} has no describe({name!r}) block; the "
            "page-label shapes below are asserted there, not here")
    open_at = text.index("{", start)
    depth = 0
    for i in range(open_at, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return " ".join(text[start:i + 1].split())
    raise AssertionError(f"unbalanced braces in describe({name!r})")


def _page_label_body() -> str:
    src = _LABEL_MODULE.read_text(encoding="utf-8")
    found = _LABEL_FN.search(src)
    assert found, (
        "browserPageLabel is no longer a `: string` function with a braced body "
        "in web/src/lib/sessionLabel.ts, so its fallback order is ungraded here")
    return " ".join(found.group(1).split())


def test_the_page_label_helper_returns_title_then_url_then_empty_string():
    """Clause 1's order and emptiness, which the spec can only show by example.

    `web/src/lib/sessionLabel.test.ts` asserts a title case and a url case; a
    helper that consulted `url` FIRST would still pass both, because the title
    fixture's url is also a real url. The order is therefore pinned at the
    source: the title arm must be the first arm consulted, both arms trimmed,
    and the empty result must come from absence rather than a placeholder.
    """
    body = _page_label_body()
    assert re.search(r"if \(!meta\) return ''", body), (
        "browserPageLabel no longer returns '' for a row with no "
        "browser_metadata, so a mission-control row would render a page label "
        "built from nothing")
    assert "(meta.title ?? '').trim()" in body, (
        "the title arm is not `(meta.title ?? '').trim()` — the clause asks for "
        "the TRIMMED title, and the extension copies it out of a tab")
    assert "(meta.url ?? '').trim()" in body, (
        "the url arm is not `(meta.url ?? '').trim()` — the fallback is the "
        "TRIMMED url, and a null url must not stringify")
    assert body.index("meta.title") < body.index("meta.url"), (
        "browserPageLabel consults url before title: a row would show a url "
        "beside a page that has a recognisable document title")
    assert body.count(".trim()") == 2, (
        f"expected exactly two trims (title, url), found "
        f"{body.count('.trim()')} — a third candidate field would make the page "
        "label a second sessionLabel")
    assert "preview" not in body and "sessionLabel(" not in body, (
        "browserPageLabel reaches for preview/sessionLabel, which is the "
        "session's NAME; the page label is a separate label by the clause")


def test_the_helper_spec_still_asserts_every_page_label_shape():
    """The drift pin: the mirror above and the runner must not disagree.

    Six absent/empty shapes and both arms are what the spec covers today; if a
    future edit drops one — the padded url especially, the only case that
    proves trimming — the mirror would keep passing against a spec that no
    longer checks it.
    """
    block = _vitest_describe(_HELPER_SPEC, "browserPageLabel")
    raw = _HELPER_SPEC.read_text(encoding="utf-8")
    assert 'title: "(218) Startups Are Side Projects Now"' in block, (
        "the spec no longer asserts the document title is the label")
    # Two fixtures carry the whitespace that clause 1 is about — the padded url
    # and the all-spaces title — so both are asserted against the RAW file:
    # `_vitest_describe` flattens runs of whitespace, which would turn `"   "`
    # into `" "` and make the pin assert the opposite of what the spec says.
    for shape in ('url: "  https://example.com/a  "', 'title: "   ", url: ""'):
        assert shape in raw, (
            f"the spec no longer asserts the whitespace fixture `{shape}`, which "
            "is the only execution of the TRIMMED half of clause 1")
    for shape in ('browserPageLabel({})', 'browser_metadata: null',
                  'browser_metadata: undefined', 'browser_metadata: {}',
                  'title: null, url: null'):
        assert shape in block, (
            f"the spec no longer asserts the empty shape `{shape}`, so the "
            "empty-string half of clause 1 is unexecuted")
    empties = block.count('.toBe("")')
    assert empties == 6, (
        f"expected six empty-string expectations in the browserPageLabel "
        f"describe, found {empties} — clause 1 names the absent object, the "
        "empty object, and the null/whitespace pairs, and each must be executed")


def test_the_history_row_renders_the_page_label_only_when_there_is_one():
    """Clause 2's element: conditional, secondary, and drawn from the helper."""
    src = _PANEL.read_text(encoding="utf-8")
    assert re.search(r"export function SessionRow\(", src), (
        "SessionRow is no longer exported from web/src/components/SessionsPanel.tsx "
        "— the vitest spec renders it by name, so an un-export silently stops "
        "the render test from testing the shipped row")
    assert "const pageLabel = browserPageLabel(session)" in src, (
        "the row no longer derives its page label through browserPageLabel, so "
        "the label is not the shared helper's")
    guard = re.search(r"\{pageLabel && \(", src)
    assert guard, (
        "the page-label element is no longer behind a `{pageLabel && (` guard, "
        "so it renders for rows that have no page — a blank line that reads as "
        "a truncation, which is what clause 2's empty row rules out")
    assert _PAGE_MARKER in src[guard.start():guard.start() + 400], (
        f"`{_PAGE_MARKER}` is no longer inside the `{{pageLabel && (` guard, so "
        "the element renders for rows that have no page — a blank line that "
        "reads as a truncation")
    assert src.count(_PAGE_MARKER) == 1, (
        f"`{_PAGE_MARKER}` appears {src.count(_PAGE_MARKER)} times in the panel; "
        "one row, one page-label element")
    name = re.search(r"\{sessionLabel\(session, key\)\}", src)
    assert name, (
        "the row no longer draws its name through sessionLabel(session, key), so "
        "the page label has replaced the existing label instead of joining it")
    assert name.start() < guard.start(), (
        "the page label is drawn before sessionLabel, so it has become the "
        "row's name; the clause ships it as a SECONDARY element")


def test_the_panel_renders_the_row_component_the_spec_exercises():
    """The tested component must be the rendered one, not a parallel copy."""
    src = _PANEL.read_text(encoding="utf-8")
    listing = re.search(
        r"export default function SessionsPanel\(.*?\)\s*\{", src, re.S)
    assert listing, (
        "SessionsPanel is no longer an `export default function` with a "
        "parenthesised props list in its own file, so the row it maps to is "
        "ungraded here")
    open_at = listing.end() - 1
    depth, end = 0, len(src)
    for i in range(open_at, len(src)):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                end = i
                break
    body = src[open_at:end]
    assert "<SessionRow" in body, (
        "SessionsPanel no longer renders <SessionRow>, so SessionsPanel.test.tsx "
        "exercises a component nothing maps the session list to")
    spec = _PANEL_SPEC.read_text(encoding="utf-8")
    assert "from './SessionsPanel'" in spec, (
        "SessionsPanel.test.tsx no longer imports the row from ./SessionsPanel")


def test_the_row_spec_still_asserts_the_render_both_ways():
    """Drift pin for clause 2: the element must be asserted present AND absent."""
    block = _vitest_describe(_PANEL_SPEC, "SessionRow page label (#4688)")
    assert "expect(html).toContain('data-browser-page')" in block, (
        "the spec no longer asserts the page-label element appears")
    assert "expect(html).not.toContain('data-browser-page')" in block, (
        "the spec no longer asserts the element is absent without metadata, so "
        "an unconditional render would pass it")
    assert "expect(empty).toBe(without)" in block, (
        "the spec no longer compares an empty browser_metadata with none at all "
        "— the clause's 'keeps its existing label' half is unexecuted")
    assert "expect(html).toContain(PAGE_TITLE)" in block, (
        "the spec no longer shows the page title reaching the markup")
    assert "toBeLessThan(html.indexOf(PAGE_TITLE)" in block, (
        "the spec no longer pins that the page label sits UNDER the session "
        "name, which is what makes it secondary rather than a replacement")
