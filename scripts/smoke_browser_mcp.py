#!/usr/bin/env python3
"""Manual smoke check of all 14 browser MCP tools against a running lloyd-mcp.

Every `browser_*` tool `agent_mcp.browser.list_tools()` registers is reported here
by name — browser_select and browser_drag as a SKIP, the other twelve driven over
the MCP transport. `tests/test_smoke_browser_coverage.py` pins that set and the
count above to the registered tools, so a new tool cannot land unsmoked again.

Run with the aggregator up:  .venvs/lloyd/bin/python -m scripts.smoke_browser_mcp

Deliberately NOT named test_*.py: it drives a live MCP server over HTTP, so
pytest can neither run it offline nor fail meaningfully — and a `test_` file
sitting outside `testpaths` reads as coverage that does not exist. It is a
smoke script; the name now says so.


Transport: Streamable HTTP (MCP 2026-07-28) via the SDK client, driven
through the harness's own MCPPool so this exercises the same path the
agent does. It used to hand-roll the SSE protocol — a GET stream in a
listener thread, ids matched by hand — which was the third hand-rolled
MCP client in this repo and broke the moment the transport changed.

Every call carries a session id (#4766). `agent_mcp/main.py` refuses a
state-changing call that arrives with no `lloyd/session_id` `_meta` — the #1053
gate — and only `browser_screenshot` and `browser_snapshot` are read-only, so of
this script's 31 browser calls the 27 that can change state were all refused and
the run ended `Failed: 15` (measured 2026-12-01). The gate's own comment says the
honest answer is to give a writer a session, not to reopen the hole, so this
script names one: `resolve_session_id()` inherits `LLOYD_SESSION_ID` when a
parent turn exported one (#3768) and otherwise mints `smoke-browser-mcp-<uuid8>`.
`tests/test_smoke_browser_coverage.py` pins that the facade forwards it, so a
green-looking `Failed: 15` cannot come back by deleting one keyword.
"""

import asyncio
import json
import os
import re
import sys
import tempfile
import uuid
from pathlib import Path

from app.harness.mcp_pool import (
    DEFAULT_LLOYD_MCP_SERVERS,
    DEFAULT_LLOYD_MCP_URL,
    MCPPool,
)

TIMEOUT = 30.0

#: Prefix of a minted session id, used when the run inherits none (#4766).
SMOKE_SESSION_PREFIX = "smoke-browser-mcp-"


def resolve_session_id(env=None):
    """The `lloyd/session_id` this run carries, inherited or minted (#4766).

    Inherit `LLOYD_SESSION_ID` when a parent turn exported one — `#3768` stamps it
    into a non-sandboxed Bash child, so a smoke run launched from an ordinary
    session is attributed to that session — and otherwise mint one, so a run from
    a bare shell is still attributed to *something* the change ledger can name.

    Either way it is ONE id for the whole run, resolved at import: a fresh id per
    call would be 27 separate writers, which attributes nothing and is exactly
    what the #1053 gate exists to prevent. Takes `env` as an argument rather than
    reading the process environment inline so the test file can ask it about both
    arms without touching `os.environ`.
    """
    env = os.environ if env is None else env
    inherited = (env.get("LLOYD_SESSION_ID") or "").strip()
    if inherited:
        return inherited
    return f"{SMOKE_SESSION_PREFIX}{uuid.uuid4().hex[:8]}"


#: Resolved once, at import, so all 27 state-changing calls name the same writer.
SMOKE_SESSION_ID = resolve_session_id()

results = []


def report(name, passed, detail=""):
    status = "PASS" if passed else "FAIL"
    results.append((name, status, detail))
    tag = f"[{status}]"
    print(f"  {tag} {name}" + (f" -- {detail}" if detail else ""), flush=True)


def exit_code(rows):
    """Process exit status for a results list: nonzero iff any step FAILED (#4867).

    The summary used to print the counts, print "N test(s) FAILED.", call `_teardown()`
    and fall off the end — so the run that measured `Failed: 15` on 2026-12-01 exited 0
    exactly like a clean one, and `exit 0` in a report distinguished nothing. A SKIP is
    reported as PASS with "SKIP" in its detail, so skipped steps stay out of the count
    and out of the status. Takes the rows as an argument rather than reading the module
    `results` so the exit rule can be tested without driving a browser.
    """
    return 1 if any(status == "FAIL" for _name, status, _detail in rows) else 0


_pool: MCPPool | None = None
_loop: asyncio.AbstractEventLoop | None = None


def call_tool(name, args=None, timeout=TIMEOUT):
    """Synchronous facade so the test bodies below stay unchanged.

    Single choke-point for the session (#4766): every one of the 31 calls in this
    file goes through here, so `session_id=SMOKE_SESSION_ID` on this one line is
    what makes all of them attributable writers rather than 27 anonymous ones the
    #1053 gate refuses. `MCPPool.call_tool` stamps it into `_meta["lloyd/session_id"]`
    (`app/harness/mcp_pool.py:914`), the key `agent_mcp/main.py` reads.
    """
    assert _loop is not None and _pool is not None
    try:
        return _loop.run_until_complete(
            asyncio.wait_for(
                _pool.call_tool(name, args or {}, timeout_seconds=timeout,
                                session_id=SMOKE_SESSION_ID),
                timeout=timeout + 5,
            )
        )
    except Exception as exc:
        return {"content": f'{{"error": "{exc}"}}', "is_error": True}


#: ARIA roles whose element a ``browser_fill`` can put text into (#4766). Deliberately
#: NOT ``search``: that is the word inside ordinary link names ("Search", "Google
#: Search"), so accepting it turns a text field into a link click.
TEXT_ROLES = ("textbox", "searchbox", "combobox")

_LINE_REF = re.compile(r"\[([a-z]\d+)\]")
_LINE_ROLE = re.compile(r"\s*-\s+([A-Za-z]+)\b")
_LINE_NAME = re.compile(r'"([^"]*)"')


def fill_target(snapshot_text, name=None):
    """The first ref in an aria snapshot that belongs to a fillable control (#4766).

    Reads the ROLE off each line ("- textbox \"Search\" [e12]") and returns the ref
    only for a role in `TEXT_ROLES`, so a fill can never be aimed by where a ref
    happens to sit in the snapshot order. That positional fallback — `refs2[0]` —
    is what made these two steps fail on google.com, where the first ref is the
    header's `link "About"`, and `browser_fill` on a link is "Element is not an
    <input>". Returning None when no such line exists is the honest answer: the
    caller reports a failure instead of typing into whatever ref came first.

    `name`, when given, additionally requires the accessible name to contain it —
    how the fill steps pick the input they injected rather than the page's own field,
    so their DOM read-back proves the value reached the element they named.

    `browser_snapshot` issues a ref only for a role in `agent_mcp/browser.py`'s
    `_INTERACTIVE_ROLES`, and `textbox`/`searchbox`/`combobox` are all in that set,
    so a ref is on the line this function is looking for.
    """
    for line in (snapshot_text or "").splitlines():
        role = _LINE_ROLE.match(line)
        if not role or role.group(1).lower() not in TEXT_ROLES:
            continue
        if name is not None:
            found = _LINE_NAME.search(line)
            if not found or name.lower() not in found.group(1).lower():
                continue
        ref = _LINE_REF.search(line)
        if ref:
            return ref.group(1)
    return None


def text_of(result):
    return (result or {}).get("content", "") or ""


#: The key `agent_mcp/browser.py` wraps its aria prose in:
#: `return json.dumps({"snapshot": full_text, "refs": len(_ref_map)})`. `MCPPool` puts
#: that string verbatim into `content` (`app/harness/mcp_pool.py`), so what
#: `fill_target` was handed was ONE line beginning `{`, and its line-anchored
#: `_LINE_ROLE.match` could never fire (#4867).
_SNAPSHOT_KEY = "snapshot"


def unwrap_snapshot(content):
    """The aria prose out of a `browser_snapshot` payload (#4867).

    `browser_snapshot` does not return aria prose, it returns
    `json.dumps({"snapshot": <prose>, "refs": <n>})`, and `json.dumps` escapes every
    newline: the lines `fill_target` reads (`  - searchbox "Search" [e7]`) arrive as a
    single JSON-escaped line inside that envelope. Taking `["snapshot"]` back out is
    what makes the role parser able to see a role at all — before this, both fill
    steps reported `role-picked ref=None` on a page that really does carry a searchbox.

    Returns `content` UNCHANGED for any shape that is not that envelope: prose that
    does not parse, or a JSON payload with no string under `"snapshot"` (a
    `browser_tabs` answer is `{"tabs": [...]}`, an error is `{"error": "..."}`).

    Snapshot-specific ON PURPOSE — the shared `text_of` above is not an unwrapper and
    must not become one. Test 4's click selector is `.*?` with no `re.DOTALL` and reads
    `snapshot_text`, which is `text_of`'s output; it only ever matches because that
    payload is one line. Unwrapping it there finds nothing, and the step's
    `if not click_ref and refs:` arm would then take `refs[0]` — the positional pick
    #4766 exists to stop. Both halves are pinned in
    `tests/test_smoke_browser_coverage.py`.
    """
    text = content or ""
    if not text.lstrip().startswith("{"):
        return text
    try:
        payload = json.loads(text)
    except ValueError:
        return text
    if isinstance(payload, dict) and isinstance(payload.get(_SNAPSHOT_KEY), str):
        return payload[_SNAPSHOT_KEY]
    return text


def is_error(result):
    return bool((result or {}).get("is_error", True))


def _setup():
    global _pool, _loop
    _loop = asyncio.new_event_loop()
    asyncio.set_event_loop(_loop)
    _pool = MCPPool(DEFAULT_LLOYD_MCP_SERVERS)
    try:
        _loop.run_until_complete(_pool.open())
    except Exception as exc:
        print(f"FATAL: could not reach lloyd-mcp at {DEFAULT_LLOYD_MCP_URL}: {exc}")
        sys.exit(1)
    names = [t["name"] for _s, ts in _pool.discovered for t in ts]
    browser_tools = sorted(n for n in names if n.startswith("browser_"))
    print(f"Connected: {len(names)} tools", flush=True)
    print(f"Browser tools ({len(browser_tools)}): {browser_tools}", flush=True)


def _teardown():
    if _pool is not None and _loop is not None:
        _loop.run_until_complete(_pool.aclose())


_setup()

print("\n" + "=" * 60)
print("RUNNING BROWSER MCP TOOL TESTS")
print("=" * 60, flush=True)

# =====================================================================
# 1. browser_navigate -- go to https://example.com
# =====================================================================
print("\n-- Test 1: browser_navigate (example.com) --", flush=True)
try:
    r = call_tool("browser_navigate", {"url": "https://example.com"})
    txt = text_of(r)
    ok = not is_error(r) and "example" in txt.lower()
    report("browser_navigate", ok, f"len={len(txt)}")
    if not ok:
        print(f"    Response: {txt[:500]}", flush=True)
except Exception as e:
    report("browser_navigate", False, str(e))

# =====================================================================
# 2. browser_snapshot -- verify refs assigned
# =====================================================================
print("\n-- Test 2: browser_snapshot --", flush=True)
snapshot_text = ""
refs = []
try:
    r = call_tool("browser_snapshot", {})
    txt = text_of(r)
    refs = re.findall(r'\[([a-z]\d+)\]', txt)
    ok = len(refs) > 0 or "example" in txt.lower()
    report("browser_snapshot", ok, f"refs={refs[:5]}")
    if not ok:
        print(f"    Snapshot: {txt[:600]}", flush=True)
    snapshot_text = txt
except Exception as e:
    report("browser_snapshot", False, str(e))

# =====================================================================
# 3. browser_snapshot(full=true)
# =====================================================================
print("\n-- Test 3: browser_snapshot full=true --", flush=True)
try:
    r = call_tool("browser_snapshot", {"full": True})
    txt = text_of(r)
    ok = not is_error(r) and len(txt) > 0
    report("browser_snapshot(full)", ok, f"len={len(txt)}")
except Exception as e:
    report("browser_snapshot(full)", False, str(e))

# =====================================================================
# 4. browser_click -- click "More information" link (uses "ref" param)
# =====================================================================
print("\n-- Test 4: browser_click --", flush=True)
try:
    click_ref = None
    for m in re.finditer(r'\[([a-z]\d+)\].*?(?:More information|Learn more|IANA)', snapshot_text, re.IGNORECASE):
        click_ref = m.group(1)
        break
    if not click_ref and refs:
        click_ref = refs[0]

    if click_ref:
        r = call_tool("browser_click", {"ref": click_ref})
        txt = text_of(r)
        ok = not is_error(r)
        report("browser_click", ok, f"clicked ref={click_ref}")
        if not ok:
            print(f"    Response: {txt[:400]}", flush=True)
    else:
        report("browser_click", False, "No ref found to click")
except Exception as e:
    report("browser_click", False, str(e))

# =====================================================================
# 5. browser_navigate -- go to google.com
# =====================================================================
print("\n-- Test 5: browser_navigate (google.com) --", flush=True)
try:
    r = call_tool("browser_navigate", {"url": "https://www.google.com"})
    txt = text_of(r)
    ok = not is_error(r) and "google" in txt.lower()
    report("browser_navigate(google)", ok, f"len={len(txt)}")
    if not ok:
        print(f"    Response: {txt[:500]}", flush=True)
except Exception as e:
    report("browser_navigate(google)", False, str(e))

# =====================================================================
# 6. browser_snapshot -- find search box ref
# =====================================================================
print("\n-- Test 6: browser_snapshot (google) --", flush=True)
search_ref = None
refs2 = []
try:
    r = call_tool("browser_snapshot", {})
    txt = text_of(r)
    refs2 = re.findall(r'\[([a-z]\d+)\]', txt)
    # The fill target is chosen by ROLE (#4766). Both selectors used to take a ref by
    # snapshot position, and on google.com the first ref is the header's link "About",
    # which is what the two fill steps then tried to type into.
    # A role lives on an aria LINE, and this payload is `{"snapshot": …}` with the
    # newlines JSON-escaped, so the prose has to leave the envelope first (#4867) —
    # `refs2` above needed no such thing because a ref is found by regex on any shape.
    search_ref = fill_target(unwrap_snapshot(txt))
    ok = len(refs2) > 0
    report("browser_snapshot(google)", ok, f"refs={refs2[:8]}, search_ref={search_ref}")
    if not search_ref:
        print(f"    Snapshot: {txt[:800]}", flush=True)
except Exception as e:
    report("browser_snapshot(google)", False, str(e))

# =====================================================================
# 7/8. browser_fill -- type into a real text input, two ways (#4766)
# =====================================================================
# Both steps used to fill `search_ref or refs2[0]`: when the page offered no
# role-matching ref they typed into whichever ref came FIRST in the snapshot, which
# on google.com is `link "About"` — "Element is not an <input>", and the step fails
# for a reason that has nothing to do with browser_fill. So the target is now a text
# input this script puts on the page itself, the way the upload step (#4348) already
# injects its own <input type=file> rather than trusting the page's markup: create it,
# re-snapshot, take its ref BY ROLE, fill, then read the value back from the DOM and
# require it to be what was typed. A PASS therefore says text reached an <input>, not
# that some call returned without an error string.
#: Base accessible name of the inputs these steps inject. Each step appends its own
#: suffix, because two inputs sharing one name make `querySelector` read back the
#: OTHER step's value — and the fill lands on the second occurrence.
FILL_LABEL = "lloyd smoke fill"
_FILL_INJECT = ("(() => { const i = document.createElement('input'); i.type = 'text'; "
                "i.setAttribute('aria-label', '{LABEL}'); "
                "document.body.appendChild(i); "
                "return i.tagName + ':' + i.getAttribute('aria-label'); })()")
_FILL_READ = ("(() => { const i = document.querySelector("
              "'input[aria-label=\"{LABEL}\"]'); "
              "return i ? i.value : 'MISSING'; })()")


def drive_fill(name, value, keystrokes, label):
    """One browser_fill step: role-picked ref, typed value, DOM read-back as proof.

    The label does double duty: it is how `fill_target` picks the input this step
    injected rather than the page's own field, and it is the selector the read-back
    uses, so the two cannot disagree about which element is being proven. Two inputs
    sharing one name would make the read-back return the OTHER step's value.
    """
    try:
        injected = call_tool("browser_evaluate",
                            {"script": _FILL_INJECT.replace("{LABEL}", label)})
        made = not is_error(injected) and "INPUT:" in text_of(injected)
        # Unwrap first: `browser_snapshot` answers with `{"snapshot": …, "refs": n}`,
        # and a one-line envelope has no line for the role parser to match (#4867).
        snap = call_tool("browser_snapshot", {})
        target = fill_target(unwrap_snapshot(text_of(snap)), label)
        if not made or not target:
            report(name, False,
                   f"injected={made}, role-picked ref={target} — no text input to "
                   f"fill, and no positional ref is filled instead (#4766)")
            return
        r = call_tool("browser_fill",
                      {"ref": target, "value": value, "keystrokes": keystrokes})
        read_back = call_tool("browser_evaluate",
                             {"script": _FILL_READ.replace("{LABEL}", label)})
        landed = value in text_of(read_back)
        report(name, not is_error(r) and landed,
               f"typed_into ref={target} (injected input), value_in_dom={landed}")
    except Exception as e:
        report(name, False, str(e))


print("\n-- Test 7: browser_fill (keystrokes) --", flush=True)
drive_fill("browser_fill(keystrokes)", "playwright test", True, f"{FILL_LABEL} keystrokes")

print("\n-- Test 8: browser_fill --", flush=True)
drive_fill("browser_fill", "hello world", False, f"{FILL_LABEL} once")

# =====================================================================
# 9. browser_press -- press Escape
# =====================================================================
print("\n-- Test 9: browser_press --", flush=True)
try:
    r = call_tool("browser_press", {"key": "Escape"})
    txt = text_of(r)
    ok = not is_error(r)
    report("browser_press", ok, f"key=Escape")
    if not ok:
        print(f"    Response: {txt[:400]}", flush=True)
except Exception as e:
    report("browser_press", False, str(e))

# =====================================================================
# 10. browser_scroll -- scroll down then up
# =====================================================================
print("\n-- Test 10: browser_scroll --", flush=True)
try:
    r1 = call_tool("browser_scroll", {"direction": "down"})
    ok1 = not is_error(r1)
    r2 = call_tool("browser_scroll", {"direction": "up"})
    ok2 = not is_error(r2)
    report("browser_scroll", ok1 and ok2, f"down={'ok' if ok1 else 'fail'}, up={'ok' if ok2 else 'fail'}")
except Exception as e:
    report("browser_scroll", False, str(e))

# =====================================================================
# 11. browser_tabs -- list, new, list, switch, close
#     Uses: action="switch" (not "select"), page_id (not index)
# =====================================================================
print("\n-- Test 11: browser_tabs --", flush=True)
try:
    # List tabs
    r1 = call_tool("browser_tabs", {"action": "list"})
    txt1 = text_of(r1)
    ok1 = not is_error(r1)
    # Parse current tab id
    tabs_data = json.loads(txt1) if txt1.strip().startswith("{") else {}
    first_tab_id = None
    if "tabs" in tabs_data and len(tabs_data["tabs"]) > 0:
        first_tab_id = tabs_data["tabs"][0].get("id")

    # New tab (must be http/https, not about:blank)
    r2 = call_tool("browser_tabs", {"action": "new", "url": "https://example.com"})
    txt2 = text_of(r2)
    ok2 = not is_error(r2)

    # List again
    r3 = call_tool("browser_tabs", {"action": "list"})
    txt3 = text_of(r3)
    ok3 = not is_error(r3)
    # Parse new tab list to find the new tab's id
    tabs_data2 = json.loads(txt3) if txt3.strip().startswith("{") else {}
    new_tab_id = None
    if "tabs" in tabs_data2:
        for tab in tabs_data2["tabs"]:
            if tab.get("id") != first_tab_id:
                new_tab_id = tab.get("id")
                break

    # Switch back to first tab
    r4 = call_tool("browser_tabs", {"action": "switch", "page_id": first_tab_id})
    txt4 = text_of(r4)
    ok4 = not is_error(r4)

    # Close the new tab
    r5 = call_tool("browser_tabs", {"action": "close", "page_id": new_tab_id})
    txt5 = text_of(r5)
    ok5 = not is_error(r5)

    all_ok = ok1 and ok2 and ok3 and ok4 and ok5
    report("browser_tabs", all_ok,
           f"list={'ok' if ok1 else 'fail'}, new={'ok' if ok2 else 'fail'}, "
           f"list2={'ok' if ok3 else 'fail'}, switch={'ok' if ok4 else 'fail'}, close={'ok' if ok5 else 'fail'}")
    if not all_ok:
        for txt, label in [(txt1,"list"),(txt2,"new"),(txt3,"list2"),(txt4,"switch"),(txt5,"close")]:
            print(f"    {label}: {txt[:200]}", flush=True)
except Exception as e:
    report("browser_tabs", False, str(e))

# =====================================================================
# 12. browser_screenshot -- take screenshot
# =====================================================================
print("\n-- Test 12: browser_screenshot --", flush=True)
try:
    r = call_tool("browser_screenshot", {})
    # MCPPool flattens content blocks to text; a non-text block is rendered
    # as {"type": "..."} by the pool, which is what we look for here.
    txt = text_of(r)
    has_image = '"type": "image"' in txt
    has_text = bool(txt)
    ok = not is_error(r) and (has_image or len(txt) > 0)
    report("browser_screenshot", ok, f"has_image={has_image}, has_text={has_text}, text_len={len(txt)}")
except Exception as e:
    report("browser_screenshot", False, str(e))

# =====================================================================
# 13. browser_evaluate -- run JS (uses "script" param)
# =====================================================================
print("\n-- Test 13: browser_evaluate --", flush=True)
try:
    r1 = call_tool("browser_evaluate", {"script": "document.title"})
    txt1 = text_of(r1)
    ok1 = not is_error(r1) and len(txt1) > 0

    r2 = call_tool("browser_evaluate", {"script": "2+2"})
    txt2 = text_of(r2)
    ok2 = not is_error(r2) and "4" in txt2

    report("browser_evaluate", ok1 and ok2, f"title={txt1[:60]!r}, 2+2={txt2[:20]!r}")
    if not (ok1 and ok2):
        print(f"    title resp: {txt1[:200]}", flush=True)
        print(f"    2+2 resp: {txt2[:200]}", flush=True)
except Exception as e:
    report("browser_evaluate", False, str(e))

# =====================================================================
# 14. browser_wait -- condition-based waiting
#     Schema: condition (selector|text|navigation|networkidle|timeout), value, timeout
# =====================================================================
print("\n-- Test 14: browser_wait --", flush=True)
try:
    r1 = call_tool("browser_wait", {"condition": "text", "value": "Google"})
    txt1 = text_of(r1)
    ok1 = not is_error(r1)

    r2 = call_tool("browser_wait", {"condition": "timeout", "value": "500"})
    txt2 = text_of(r2)
    ok2 = not is_error(r2)

    report("browser_wait", ok1 and ok2,
           f"wait_text={'ok' if ok1 else 'fail'}, wait_timeout={'ok' if ok2 else 'fail'}")
    if not ok1:
        print(f"    wait_text: {txt1[:300]}", flush=True)
    if not ok2:
        print(f"    wait_timeout: {txt2[:300]}", flush=True)
except Exception as e:
    report("browser_wait", False, str(e))

# =====================================================================
# 15. browser_cookies -- set, get, clear, verify
#     set uses "cookies" array: [{name, value, domain, path}]
#     get uses "domain" (optional filter)
# =====================================================================
print("\n-- Test 15: browser_cookies --", flush=True)
try:
    # Set a cookie
    r1 = call_tool("browser_cookies", {
        "action": "set",
        "cookies": [{"name": "test_cookie", "value": "test_value", "domain": ".google.com", "path": "/"}]
    })
    txt1 = text_of(r1)
    ok1 = not is_error(r1)

    # Get cookies
    r2 = call_tool("browser_cookies", {"action": "get"})
    txt2 = text_of(r2)
    ok2 = not is_error(r2) and "test_cookie" in txt2

    # Clear cookies
    r3 = call_tool("browser_cookies", {"action": "clear"})
    txt3 = text_of(r3)
    ok3 = not is_error(r3)

    # Verify cleared
    r4 = call_tool("browser_cookies", {"action": "get"})
    txt4 = text_of(r4)
    ok4 = not is_error(r4) and "test_cookie" not in txt4

    all_ok = ok1 and ok2 and ok3 and ok4
    report("browser_cookies", all_ok,
           f"set={'ok' if ok1 else 'fail'}, get={'ok' if ok2 else 'fail'}, "
           f"clear={'ok' if ok3 else 'fail'}, verify={'ok' if ok4 else 'fail'}")
    if not all_ok:
        print(f"    set: {txt1[:200]}", flush=True)
        print(f"    get: {txt2[:200]}", flush=True)
        print(f"    clear: {txt3[:200]}", flush=True)
        print(f"    verify: {txt4[:200]}", flush=True)
except Exception as e:
    report("browser_cookies", False, str(e))

# =====================================================================
# 16 & 17. SKIP
# =====================================================================
print("\n-- Test 16: browser_select --", flush=True)
report("browser_select", True, "SKIP -- no dropdown on google.com")

print("\n-- Test 17: browser_drag --", flush=True)
report("browser_drag", True, "SKIP -- no drag targets on google.com")

# =====================================================================
# 18. browser_upload_files -- refuse a path outside upload_roots, then attach
#     a small file from inside one. `browser_navigate` takes http(s) only, so a
#     `data:` URL cannot be loaded as the page; the file input is created on
#     example.com instead, which loads nothing further.
# =====================================================================
print("\n-- Test 18: browser_upload_files --", flush=True)
upload_file = None
try:
    from app.config import CONFIG
    raw_roots = (CONFIG.get("browser") or {}).get("upload_roots") or ["~/lloyd-data"]
    if isinstance(raw_roots, str):
        raw_roots = [raw_roots]
    roots = [Path(os.path.expanduser(str(r).rstrip("/*"))) for r in raw_roots]
    root = next((r for r in roots if r.is_dir()), None)
    if root is None:
        raise RuntimeError(f"no browser.upload_roots directory exists: {raw_roots}")
    payload = b"lloyd smoke upload\n"
    with tempfile.NamedTemporaryFile(dir=root, prefix="smoke-browser-upload-",
                                     suffix=".txt", delete=False) as fh:
        fh.write(payload)
        upload_file = Path(fh.name)
    outside = str(Path(__file__).resolve())  # this script: outside every upload root

    call_tool("browser_navigate", {"url": "https://example.com"})
    r0 = call_tool("browser_evaluate", {"script": (
        "(() => { const i = document.createElement('input'); i.type = 'file'; "
        "document.body.appendChild(i); return document.querySelectorAll("
        "'input[type=file]').length; })()")})
    ok0 = not is_error(r0) and "1" in text_of(r0)

    files_probe = ("(() => { const f = document.querySelector('input[type=file]'); "
                   "return f.files.length ? f.files[0].name + ':' + f.files[0].size "
                   ": 'files.length=' + f.files.length; })()")
    r1 = call_tool("browser_upload_files", {"selector": "input[type=file]",
                                            "paths": [outside]})
    txt1 = text_of(r1)
    ok1 = '"error"' in txt1 and outside in txt1
    r2 = call_tool("browser_evaluate", {"script": files_probe})
    ok2 = "files.length=0" in text_of(r2)

    r3 = call_tool("browser_upload_files", {"selector": "input[type=file]",
                                            "paths": [str(upload_file)]})
    txt3 = text_of(r3)
    ok3 = not is_error(r3) and '"error"' not in txt3
    r4 = call_tool("browser_evaluate", {"script": files_probe})
    want = f"{upload_file.name}:{len(payload)}"
    ok4 = want in text_of(r4)

    all_ok = ok0 and ok1 and ok2 and ok3 and ok4
    report("browser_upload_files", all_ok,
           f"input={'ok' if ok0 else 'fail'}, refused_outside={'ok' if ok1 else 'fail'}, "
           f"left_empty={'ok' if ok2 else 'fail'}, attach={'ok' if ok3 else 'fail'}, "
           f"on_page={'ok' if ok4 else 'fail'}")
    if not all_ok:
        for txt, label in [(text_of(r0), "input"), (txt1, "refuse"), (text_of(r2), "empty"),
                           (txt3, "attach"), (text_of(r4), "on_page")]:
            print(f"    {label}: {txt[:200]}", flush=True)
except Exception as e:
    report("browser_upload_files", False, str(e))
finally:
    if upload_file is not None:
        upload_file.unlink(missing_ok=True)

# =====================================================================
# SUMMARY
# =====================================================================
print("\n" + "=" * 60)
print("SUMMARY")
print("=" * 60, flush=True)
passed = sum(1 for _, s, _ in results if s == "PASS")
failed = sum(1 for _, s, _ in results if s == "FAIL")
skipped = sum(1 for _, _, d in results if "SKIP" in d)
total = len(results)
for name, status, detail in results:
    icon = "+" if status == "PASS" else "-"
    if "SKIP" in detail:
        icon = "~"
    print(f"  [{icon}] {status:4s}  {name:30s}  {detail}", flush=True)
print(f"\nTotal: {total}  |  Passed: {passed}  |  Failed: {failed}  |  Skipped: {skipped}", flush=True)
if failed == 0:
    print("\nAll tests passed!", flush=True)
else:
    print(f"\n{failed} test(s) FAILED.", flush=True)

# Teardown first: `sys.exit` raises, so anything after it never runs and the pool would
# be left holding the MCP session (#4867).
_teardown()
sys.exit(exit_code(results))
