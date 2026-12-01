"""#4348: the browser smoke script covers exactly the browser tools the aggregator advertises.

`scripts/smoke_browser_mcp.py` drives a live lloyd-mcp over HTTP, so pytest cannot run
it; what pytest CAN check is the script's source against `agent_mcp.browser.list_tools()`.
#4236 landed `browser_upload_files` and the script never named it while its docstring
still said "all 14", so the advertised surface under-reported for a week with nothing
red. "Covered" is a `browser_*` name the script passes to `call_tool(...)` or to
`report(...)` — `browser_select` and `browser_drag` are reported as SKIPs, which is
coverage of the name, not of the behaviour, and the docstring says so.

#4766 adds the failure a green-looking run cannot show by itself. The script issued
every call with no `lloyd/session_id`, so the #1053 sessionless gate
(`agent_mcp/main.py`) refused 27 of its 31 browser calls — only `browser_screenshot`
and `browser_snapshot` are read-only — and the live run ended `Failed: 15` while
reading like a broken server. The lift is one keyword on the one facade every call
passes through, and `browser_fill`'s target was picked by where a ref sat in the
snapshot rather than by its role. Three nodes below pin the carrier, where the session
id comes from, and role-over-position fill selection; without them either can be
deleted by a "cleanup" and the only symptom is a smoke run that stops passing.
"""

import ast
import asyncio
import os
import re
import uuid
from pathlib import Path

from agent_mcp import browser as bm

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "smoke_browser_mcp.py"

_COVERED = re.compile(r"""\b(?:call_tool|report)\(\s*["'](browser_[a-z_]+)""")
_ADVERTISED = re.compile(r"\ball (\d+) browser MCP tools\b")


def registered_browser_tools() -> set[str]:
    return {t.name for t in asyncio.run(bm.list_tools()) if t.name.startswith("browser_")}


def covered_browser_tools(src: str) -> set[str]:
    return set(_COVERED.findall(src))


def test_the_smoke_script_covers_every_registered_browser_tool():
    src = SCRIPT.read_text(encoding="utf-8")
    registered = registered_browser_tools()
    assert len(registered) >= 14, f"only {len(registered)} browser tools registered: {sorted(registered)}"
    covered = covered_browser_tools(src)
    assert covered == registered, (
        f"smoke script misses {sorted(registered - covered)} and names unregistered "
        f"{sorted(covered - registered)}")


def test_the_upload_step_is_driven_not_skipped():
    src = SCRIPT.read_text(encoding="utf-8")
    assert re.search(r"""call_tool\(\s*["']browser_upload_files["']""", src), (
        "browser_upload_files is reported but never called over the MCP transport")
    assert re.search(r"""report\(\s*["']browser_upload_files["']\s*,\s*all_ok""", src), (
        "the upload step does not report under the name browser_upload_files")
    assert "upload_roots" in src and "input[type=file]" in src


def test_the_docstring_count_is_the_registered_count():
    src = SCRIPT.read_text(encoding="utf-8")
    m = _ADVERTISED.search(src)
    assert m, "the script's docstring no longer states how many browser tools it covers"
    assert int(m.group(1)) == len(registered_browser_tools()), (
        f"docstring advertises {m.group(1)} browser tools; "
        f"{len(registered_browser_tools())} are registered")


def _bindings(names):
    """Execute only the named top-level bindings of the smoke script, and return them.

    The script's module body connects to lloyd-mcp and drives Chromium, so the helpers
    it defines cannot be imported in order to be tested — and copy-pasting them into
    this file would test a copy instead of the script. This parses the real source and
    runs only the assignments and function definitions named, in source order, against
    a namespace holding the stdlib names they use (`os`, `re`, `uuid`). Everything else
    at top level — `_setup()`, every `call_tool(...)` — is left unexecuted.
    """
    wanted = set(names)
    keep = []
    for node in ast.parse(SCRIPT.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.FunctionDef) and node.name in wanted:
            keep.append(node)
        elif isinstance(node, ast.Assign):
            targets = {t.id for t in node.targets if isinstance(t, ast.Name)}
            if targets & wanted:
                keep.append(node)
    ns = {"os": os, "re": re, "uuid": uuid}
    exec(compile(ast.Module(body=keep, type_ignores=[]),  # noqa: S102 - this repo's own source
                 str(SCRIPT), "exec"), ns)
    missing = wanted - set(ns)
    assert not missing, f"not top-level bindings of the smoke script: {sorted(missing)}"
    return ns


#: A google.com snapshot in the shape `browser_snapshot` really returns: refs are issued
#: in document order, so the header link's ref comes FIRST, and the line carries the
#: role and accessible name (`agent_mcp/browser.py`'s `_parse_aria_snapshot`). This is
#: the page that broke the positional selector: its first ref is `link "About"`.
_GOOGLE_SNAPSHOT = """### Page state
- Page URL: https://www.google.com
- Page Title: Google
- main:
  - link "About" [e1]
  - link "Store" [e2]
  - link "Advertising" [e5]
  - searchbox "Search" [e7]
  - button "Google Search" [e9]
"""

#: A page with no fillable control at all: roles that merely contain the word "search"
#: in a link name must not be mistaken for one.
_NO_TEXT_FIELD = """- banner:
  - link "About" [e1]
  - link "Search our help centre" [e19]
  - button "Sign in" [e22]
"""


def test_every_call_carries_a_session_id():
    """No call the script makes may be sessionless (#4766).

    `agent_mcp/main.py` refuses a state-changing call that arrives with no
    `lloyd/session_id` in `_meta` — the #1053 gate, whose own comment says the honest
    answer is to give a writer a session, not to reopen the hole. Only
    `browser_screenshot` and `browser_snapshot` are read-only, so 27 of this script's 31
    browser calls were refused and the live run measured `Failed: 15` on 2026-12-01,
    including `[FAIL] browser_upload_files` — which is #4348's owed live check, and a
    guard refusing the probe reads exactly like a broken upload path.

    The lift is one keyword on the single facade every call goes through, which is
    precisely the line a later cleanup deletes; then the run goes red in a way that
    looks like the server's fault. So the pin is structural, not a grep for one string:
    the facade passes `session_id=`, it passes the module's one resolved session, and
    nothing reaches past the facade to the pool.
    """
    src = SCRIPT.read_text(encoding="utf-8")
    forwards = re.search(r"_pool\.call_tool\(([^)]*)\)", src, re.DOTALL)
    assert forwards, "the facade no longer calls _pool.call_tool at all"
    assert re.search(r"session_id\s*=\s*SMOKE_SESSION_ID", forwards.group(1)), (
        f"_pool.call_tool is called without forwarding the session "
        f"({forwards.group(1)!r}), so every state-changing call this script makes is "
        f"refused by the #1053 sessionless gate and the run ends Failed: 15")
    assert src.count("_pool.call_tool(") == 1, (
        "a second call site straight to the pool bypasses the session facade, and the "
        "gate refuses whatever it sends")
    # One session for the whole run: 27 fresh ids would be 27 anonymous writers, which
    # is what the gate exists to stop and attributes nothing to the change ledger.
    assert re.search(r"^SMOKE_SESSION_ID = resolve_session_id\(\)$", src, re.MULTILINE), (
        "the session must be resolved once at import and reused by every call, not "
        "minted per call")


def test_the_session_is_inherited_or_minted_with_the_smoke_prefix():
    """The session names this run: inherited if a parent turn has one, else minted (#4766).

    `LLOYD_SESSION_ID` is exported into a non-sandboxed Bash child (#3768), so a smoke
    run launched from an ordinary session has to be attributed to THAT session, not to
    a fresh id that severs the trail. With no env var — a bare shell, or the scheduler —
    it mints `smoke-browser-mcp-<uuid8>`: still a named writer the change ledger can
    point at, and unique per run so two runs never share a row.
    """
    ns = _bindings({"SMOKE_SESSION_PREFIX", "resolve_session_id", "SMOKE_SESSION_ID"})
    resolve = ns["resolve_session_id"]
    assert ns["SMOKE_SESSION_PREFIX"] == "smoke-browser-mcp-", (
        "the minted prefix is the string an operator greps the ledger for; renaming it "
        "makes these runs unfindable")
    assert resolve({"LLOYD_SESSION_ID": "20261201_141547_owedcheck_4ebf"}) == (
        "20261201_141547_owedcheck_4ebf"), (
        "an inherited LLOYD_SESSION_ID is ignored, so the run is attributed to a "
        "minted id instead of the session that launched it")
    assert resolve({}).startswith("smoke-browser-mcp-"), (
        f"with no LLOYD_SESSION_ID the session must be minted with the smoke prefix, "
        f"got {resolve({})!r}")
    blank = resolve({"LLOYD_SESSION_ID": "   "})
    assert blank.startswith("smoke-browser-mcp-"), (
        f"a blank LLOYD_SESSION_ID must not become the session id — the gate reads an "
        f"empty one as sessionless and refuses, got {blank!r}")
    two = {resolve({}), resolve({})}
    assert len(two) == 2, f"two minted sessions must not collide: {two}"
    assert len(resolve({})[len(ns["SMOKE_SESSION_PREFIX"]):]) == 8, (
        "the minted suffix is 8 hex characters — long enough not to collide, short "
        "enough to read in a ledger row")


def test_a_fill_target_is_chosen_by_role_not_by_snapshot_position():
    """A fill may only be aimed at a control, never at whatever ref came first (#4766).

    Both fill steps used `search_ref or (refs2[0] if refs2 else None)`, where `refs2`
    is every ref in the snapshot in document order. On google.com the first is the
    header's `link "About"`, so `browser_fill` answered "Element is not an <input>" and
    the two steps failed for a reason that says nothing about the tool. The role is
    what says whether a ref can hold text; position says only what the page happened to
    render first, which is why a selector built from it is a coin flip on someone
    else's markup.

    This runs the script's own `fill_target` — extracted from its source, since the
    module body opens a browser — against a snapshot in the shape the real one has.
    """
    ns = _bindings({"TEXT_ROLES", "_LINE_ROLE", "_LINE_REF", "_LINE_NAME", "fill_target"})
    fill_target = ns["fill_target"]
    assert fill_target(_GOOGLE_SNAPSHOT) == "e7", (
        "the searchbox ref must win over the header links that precede it: e1 is "
        "link \"About\", which is the ref the positional selector picked and the "
        "reason both fill steps failed")
    assert fill_target(_NO_TEXT_FIELD) is None, (
        "a page with no fillable control must yield None, not the first ref: "
        "link \"Search our help centre\" contains the word search and is still a link")
    assert fill_target("") is None and fill_target(None) is None
    assert set(ns["TEXT_ROLES"]) == {"textbox", "searchbox", "combobox"}, (
        f"the fillable roles are pinned: {sorted(ns['TEXT_ROLES'])}")
    # The two fill steps inject their own input, so the SAME snapshot can hold the page's
    # field and theirs; the name argument is what makes them pick the one their DOM
    # read-back will go and check.
    _TWO_FIELDS = ('- main:\n'
                   '  - searchbox "Search" [e7]\n'
                   '  - textbox "lloyd smoke fill once" [e31]\n')
    assert fill_target(_TWO_FIELDS, "lloyd smoke fill once") == "e31", (
        "with the page's own field earlier in the snapshot, the step must fill the "
        "input it injected — otherwise its read-back proves a different element")
    assert fill_target(_TWO_FIELDS, "no such field") is None, (
        "a name that is not on the page selects nothing rather than falling back to a "
        "position")

    src = SCRIPT.read_text(encoding="utf-8")
    assert "refs2[0] if refs2" not in src, (
        "the positional fill fallback is back: a ref chosen by snapshot order lands on "
        "a link on google.com and browser_fill fails for the wrong reason")
    assert src.count("fill_target(") >= 3, (
        "the fill steps must choose their target through fill_target — one call for "
        "the google snapshot and one per fill step")
    assert 'call_tool("browser_fill"' in src and "keystrokes" in src, (
        "the fill steps are gone, and browser_fill is one of the 14 advertised tools")
    assert "value_in_dom" in src and re.search(
        r"not is_error\(r\) and landed", src), (
        "a fill step must PASS on the value being in the DOM, not on the call "
        "returning without an error string — browser_fill reporting success while "
        "nothing reached an <input> is the false green this step exists to avoid")
    assert "{LABEL}" in _bindings({"_FILL_READ"})["_FILL_READ"] and re.search(
        r'_FILL_READ\.replace\("\{LABEL\}",\s*label\)', src), (
        "the read-back must be asked about the SAME label the step filled: two "
        "injected inputs sharing the base name make the read-back return the other "
        "step's value, which reads as this step failing")
