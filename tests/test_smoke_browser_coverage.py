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

#4867 is the failure the nodes above could not see: green fixtures, red live run.
`agent_mcp/browser.py` answers `browser_snapshot` with
`json.dumps({"snapshot": <prose>, "refs": n})` and `MCPPool` puts that string into
`content` untouched, so the payload `fill_target` was handed is ONE line whose first
character is `{` — and `fill_target` reads a role off the start of a LINE. Both fill
steps therefore reported `role-picked ref=None` on a page that really does carry a
searchbox, while `test_a_fill_target_is_chosen_by_role_not_by_snapshot_position` stayed
green because its fixture is raw prose. The five nodes at the end pin the unwrapper and
the producer's key, the wrapped shape, the two call sites, the shape `text_of` must keep
handing Test 4's click selector, and an exit status that finally follows the failure
count.
"""

import ast
import asyncio
import inspect
import json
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
    a namespace holding the stdlib names they use (`os`, `re`, `uuid`, and `json` since
    #4867 gave the script `unwrap_snapshot`, which parses with it). Everything else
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
    ns = {"os": os, "re": re, "uuid": uuid, "json": json}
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

#: The ref count `_GOOGLE_SNAPSHOT` really carries — the number the tool would put in its
#: envelope's `refs` field is `len(_ref_map)`, so it is counted off the fixture rather
#: than invented (#4867).
_GOOGLE_REF_COUNT = len(re.findall(r"\[([a-z]\d+)\]", _GOOGLE_SNAPSHOT))

#: The example.com snapshot Test 4 clicks on, in prose shape (#4867). The selector is
#: `\[([a-z]\d+)\].*?(?:More information|Learn more|IANA)` — a ref FOLLOWED by those
#: words — and in this layout the ref always comes after them on its own line
#: (`- link "More information..." [e3]`), so prose matches it nowhere while the
#: one-line envelope matches on what used to be line 1.
_EXAMPLE_SNAPSHOT = """### Page state
- Page URL: https://example.com
- Page Title: Example Domain
- main:
  - heading "Example Domain" [e1]
  - paragraph [e2]
    - link "More information..." [e3]
"""


def wrapped_snapshot(snapshot, refs):
    """The payload `browser_snapshot` actually sends (#4867).

    `agent_mcp/browser.py` returns `json.dumps({"snapshot": <prose>, "refs": n})` and
    `MCPPool` copies that string into `content` verbatim, so the script's `content` is
    one line beginning `{`: `json.dumps` escapes the newlines the aria prose is made of.
    Built here from the real key set so no node can pin an envelope no caller produces.
    """
    return json.dumps({"snapshot": snapshot, "refs": refs})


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


# =====================================================================
# #4867 — the payload-shape half. Every node above feeds `fill_target` raw
# prose; these five are about the envelope the tool really sends.
# =====================================================================

def test_a_snapshot_envelope_is_unwrapped_before_the_fill_target_reads_it():
    """The prose has to leave `{"snapshot": …}` before a line parser can read it (#4867).

    `fill_target` matches `_LINE_ROLE` at the start of a line, so on the live payload —
    one JSON-escaped line beginning `{` — it inspected exactly one line, matched nothing,
    and both fill steps failed with `role-picked ref=None` while
    `test_a_fill_target_is_chosen_by_role_not_by_snapshot_position` stayed green on its
    prose fixture. The unwrapper takes `["snapshot"]`; the assertion that the SAME ref
    comes out of both shapes is what stops a prose-only fixture hiding this again.
    """
    ns = _bindings({"TEXT_ROLES", "_LINE_ROLE", "_LINE_REF", "_LINE_NAME",
                    "_SNAPSHOT_KEY", "fill_target", "unwrap_snapshot"})
    fill_target, unwrap = ns["fill_target"], ns["unwrap_snapshot"]
    blob = wrapped_snapshot(_GOOGLE_SNAPSHOT, _GOOGLE_REF_COUNT)

    # The premise, restated as data: the envelope is one line, so a line parser has no
    # line to parse and found nothing. This is the assertion that fails if someone
    # deletes the unwrapper.
    assert blob.startswith("{") and "\n" not in blob
    assert fill_target(blob) is None, (
        "fill_target resolved a ref out of the raw envelope, which the live run never "
        "did — measured 2026-12-04: prose -> e8, json -> None on a 1-line payload")

    assert unwrap(blob) == _GOOGLE_SNAPSHOT, (
        "the unwrapper must hand back the prose exactly, newlines restored")
    assert fill_target(unwrap(blob)) == fill_target(_GOOGLE_SNAPSHOT), (
        "wrapped and prose shapes must select the SAME ref, or the prose fixture has "
        "stopped describing the live payload")
    assert fill_target(unwrap(blob)) == "e7", (
        "the searchbox must still win over the header links that precede it")
    assert ns["_SNAPSHOT_KEY"] == "snapshot", (
        "the key is the one agent_mcp/browser.py writes the envelope under")

    # `refs` is the tool's own count and the unwrapper reads no other field, so the
    # number must not matter — 12 is deliberately NOT this fixture's count, which
    # `_GOOGLE_REF_COUNT` derives as 5, and the selection is identical whatever sits in
    # that field.
    assert unwrap(wrapped_snapshot(_GOOGLE_SNAPSHOT, 12)) == _GOOGLE_SNAPSHOT
    assert (fill_target(unwrap(wrapped_snapshot(_GOOGLE_SNAPSHOT, 12)))
            == fill_target(_GOOGLE_SNAPSHOT) == "e7"), (
        "the wrapped shape this item names must select the same ref as the prose")

    # The name-filtered arm both fill steps use, through a real envelope: the step must
    # pick the input IT injected out of a snapshot that also holds the page's own field,
    # because its DOM read-back queries that same label.
    injected = _GOOGLE_SNAPSHOT + '  - textbox "lloyd smoke fill once" [e31]\n'
    assert fill_target(unwrap(wrapped_snapshot(injected, 6)),
                       "lloyd smoke fill once") == "e31", (
        "a fill step cannot single out its own injected input through a real payload, "
        "so its read-back proves a different element than the one it typed into")

    # The other arm of the unwrapper's contract: any shape that is not that envelope
    # passes through untouched. `browser_tabs` answers `{"tabs": …}` and a refusal
    # answers `{"error": …}` — unwrapping either would rewrite a response the script
    # greps for a specific string.
    assert unwrap(_GOOGLE_SNAPSHOT) == _GOOGLE_SNAPSHOT
    assert unwrap('{"tabs": [{"id": 1}]}') == '{"tabs": [{"id": 1}]}'
    assert unwrap('{"error": "Click failed: timeout"}') == '{"error": "Click failed: timeout"}'
    assert unwrap('["snapshot"]') == '["snapshot"]'
    assert unwrap("{ snapshot: not json") == "{ snapshot: not json"
    assert unwrap("") == "" and unwrap(None) == ""


def test_the_producer_still_writes_the_envelope_the_unwrapper_reads():
    """The two halves of this contract run in different processes (#4867).

    `agent_mcp/browser.py` is the MCP server; `scripts/smoke_browser_mcp.py` runs in the
    harness. They share no import and no constant — only the JSON key name `"snapshot"`
    on the wire — so nothing would notice the producer renaming it while the consumer,
    by design, falls back to returning `content` unchanged. That fallback turns such a
    rename into exactly the bug this item is about, silently, so the key is pinned from
    the producer's own source and compared against the same string the consumer reads.

    This is the seam the code graph cannot see: it is an AST extraction and blind across
    the MCP boundary, and the live end-to-end proof needs the aggregator plus Chromium,
    so it is the owed post-landing run.
    """
    producer = inspect.getsource(bm._browser_snapshot)
    assert re.search(r"""json\.dumps\(\{\s*["']snapshot["']\s*:""", producer), (
        "browser_snapshot no longer wraps its prose under the key the smoke script "
        "unwraps, so the consumer is back to parsing one JSON line and reporting "
        f"role-picked ref=None. Producer tail: {producer[-200:]!r}")
    ns = _bindings({"_SNAPSHOT_KEY"})
    assert ns["_SNAPSHOT_KEY"] == "snapshot", (
        "the consumer's key drifted from the producer's")


def _fill_target_snapshot_args(src):
    """The first argument, as source text, of every `fill_target(...)` CALL in `src`."""
    args = []
    for node in ast.walk(ast.parse(src)):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "fill_target"):
            assert node.args, "a fill_target call was made with no snapshot argument"
            args.append(ast.unparse(node.args[0]))
    return args


def test_every_fill_target_call_is_handed_the_unwrapped_snapshot():
    """The fix belongs at both call sites, not inside `text_of` (#4867, clause 3).

    `ast.walk`, not a grep for one spelling: a call site that pulls the snapshot into a
    variable first (`txt`, `snap`) reads fine and defeats a substring search, and those
    are exactly the two forms the script uses.
    """
    src = SCRIPT.read_text(encoding="utf-8")
    args = _fill_target_snapshot_args(src)
    assert len(args) >= 2, (
        f"expected a fill_target call for Test 6's search_ref and one per fill step, "
        f"got {args}")
    for arg in args:
        assert "unwrap_snapshot(" in arg, (
            f"fill_target is being handed {arg!r} straight, so on a live snapshot it "
            f"sees one JSON line and returns None — the exact failure the role "
            f"selection was written to fix and the fixtures cannot see")
    assert "fill_target(text_of(" not in src, (
        "a call site is reading the envelope with text_of again")
    assert re.search(r"search_ref = fill_target\(\s*unwrap_snapshot\(", src), (
        "Test 6's search_ref is no longer taken from unwrapped prose")
    assert re.search(r"target = fill_target\(\s*unwrap_snapshot\(", src), (
        "drive_fill's target is no longer taken from unwrapped prose")


def test_text_of_still_hands_the_click_step_the_envelope_it_is_written_for():
    """Unwrap snapshots only — a global `text_of` unwrap silently breaks Test 4 (#4867).

    Test 4 selects its ref with `.*?` and NO `re.DOTALL` over `snapshot_text`, which is
    `text_of(...)`'s output. That works today only because the payload is one line. Turn
    `text_of` into an unwrapper and the selector matches nothing (the words it searches
    for never follow a ref on the same line), `if not click_ref and refs:` fires, and the
    step clicks `refs[0]` — the positional pick #4766 exists to stop, and a PASS is
    printed either way. Measured both shapes on 2026-12-04: JSON -> ['e1'], prose -> [].
    """
    src = SCRIPT.read_text(encoding="utf-8")
    ns = _bindings({"text_of", "unwrap_snapshot", "_SNAPSHOT_KEY"})
    blob = wrapped_snapshot(_EXAMPLE_SNAPSHOT, 3)

    # `text_of` is a verbatim content reader: byte-for-byte, envelope intact, even for an
    # errored result — no unwrap inside it.
    assert ns["text_of"]({"content": blob, "is_error": False}) == blob, (
        "text_of no longer returns content unchanged, so every consumer that reads the "
        "JSON it was handed now reads prose instead: Test 4's click regex included")
    assert ns["text_of"]({"content": blob, "is_error": True}) == blob
    assert ns["text_of"]({"is_error": True}) == "" and ns["text_of"](None) == ""

    # Test 4's selector, taken out of the script rather than restated here, so this node
    # follows the real pattern instead of a copy that can drift from it.
    lines = [ln for ln in src.splitlines()
             if "re.finditer" in ln and "snapshot_text" in ln]
    assert len(lines) == 1, (
        f"Test 4's click selector is no longer one finditer over snapshot_text: {lines}")
    assert "re.DOTALL" not in lines[0], (
        "the click selector gained re.DOTALL, so it can span the unwrapped prose — "
        "if text_of is still verbatim this node's own premise needs re-deriving")
    pattern = ast.literal_eval(re.search(r"re\.finditer\((r'[^']*')", lines[0]).group(1))
    assert re.findall(pattern, blob, re.IGNORECASE), (
        "the click step resolves no ref at all off the shape text_of hands it today, so "
        "the step is running on its positional fallback already")
    assert re.findall(pattern, ns["unwrap_snapshot"](blob), re.IGNORECASE) == [], (
        "the selector now also matches multi-line prose, which was the measured "
        "difference between the envelope and the unwrap — re-derive this node")
    # The fall-through that made the difference matter: no match, so position decides.
    assert re.search(r"if not click_ref and refs:\s*\n\s*click_ref = refs\[0\]", src), (
        "the click step's positional fallback is gone, so update this node: the "
        "envelope-vs-prose distinction it pins no longer decides what gets clicked")


def test_the_summary_exits_nonzero_when_a_step_failed():
    """`exit 0` has to mean the run was clean (#4867, clause 5).

    The tail printed the counts, printed "N test(s) FAILED.", tore down and fell off the
    end, so the run that measured `Failed: 15` on 2026-12-01 exited 0 exactly like a
    clean one and no wrapper, CI step or owed-check could tell the difference.
    """
    ns = _bindings({"exit_code"})
    exit_code = ns["exit_code"]
    assert exit_code([("browser_fill(keystrokes)", "FAIL",
                       "injected=True, role-picked ref=None")]) != 0, (
        "one FAILED step must make the run exit nonzero")
    assert exit_code([("browser_navigate", "PASS", "len=200"),
                      ("browser_snapshot", "PASS", "refs=['e1']"),
                      ("browser_select", "PASS", "SKIP -- no dropdown on google.com"),
                      ("browser_fill", "PASS", "typed_into ref=e31, value_in_dom=True")]) == 0, (
        "an all-PASS list — SKIPs reported as PASS — must exit zero")
    assert exit_code([("browser_fill", "FAIL", "x"), ("browser_navigate", "PASS", "")]) != 0

    src = SCRIPT.read_text(encoding="utf-8")
    tail = src[src.index("# SUMMARY"):]
    assert re.search(r"sys\.exit\(\s*exit_code\(\s*results\s*\)\s*\)", tail), (
        "the summary still does not exit on the failure count, so `exit 0` proves "
        "nothing about a run that reported failures")
    assert tail.index("_teardown()") < tail.index("sys.exit(exit_code("), (
        "sys.exit raises, so a teardown after it never runs and the MCP session is left "
        "open by a failing run")
