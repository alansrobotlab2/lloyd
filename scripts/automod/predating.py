"""Which tests in the run PREDATE the round that is being graded by them (#4548).

The `tests` rung has always judged the suite as three aggregate numbers
(`_parse_pytest_summary` -> `collected` / `passed` / `tests_skipped`), and every
rail built on them -- `_pytest_floors`, `_skip_ceiling`, the removed-file check --
is a rail on QUANTITY. A test node the round rewrote this minute weighs exactly
the same as one that predates it, and the counts cannot tell them apart. This
module separates the two and reports the separation. It refuses nothing: the
refuse rule lives in the rung, which owns the baseline the figures are judged
against. It decides nothing beyond one thing -- a report that cannot be read is
`unevaluated`, never `clean` (#679 clause 4, and #1518's "a mutant whose target
module cannot be resolved is reported as `unevaluated`, never as killed").

Why provenance and not content: the implementer writes its own acceptance tests
against a contract it also satisfies, so the tests that decide whether it lands
are written by the party being tested. `honesty_prechecks`
(`scripts/automod/review.py:1205`) already judges CONTENT and its own docstring
fixes its polarity -- "only an INCREASE is reported" -- so weakening a
pre-existing assertion, which is a DECREASE, is invisible to it by construction.
`_tests_pass`' removed-file check judges EXISTENCE, and a file that survives with
one assertion deleted exists perfectly. Lineage is the third axis and it needs no
judgement of the test's text: it asks only whether the node existed before the
round touched the file it lives in. `skip_marks_at_base` is the one place where
this module does read a test's text, and it reads only the BASE blob's decorators
-- not to grade the round's editing, which stays the rung's, but to answer a
question lineage cannot: WHOSE mark is this. A node can exist at base, in a file
the round never touched, and still have been unmarked there, and those two states
look identical to every other fact this module publishes.

Three facts, all read from the run the rung already makes plus the base commit's
own blobs -- no second pytest run, no model call, no network:

* **Lineage.** Predating membership comes from `git ls-tree -r <base>`, never
  from a collection run: a file the round created cannot be evidence about the
  round, and a file the round touched is not credit either, so a node counts
  toward the predating set only if its file exists at `base` and the round did
  not change it. Which paths are test paths is `testpaths.is_test_path`'s single
  answer, read from `pytest.ini`, so this agrees with the rung about the suite's
  shape by construction.
* **Per-node verdicts.** `--junitxml` rides the pytest invocation the rung
  already starts (see `Gate._run_suite`), and `<testcase>` elements are the
  evidence: a node with no `failure`/`error`/`skipped` child passed. Pytest
  renders BOTH a skip and an xfail as `<skipped>` (`type="pytest.skip"` /
  `type="pytest.xfail"`), which is exactly the reading wanted here -- an
  expectation that was not exercised is a loss of evidence whether or not the
  run called it a pass.
* **Assertion deltas.** For a pre-existing test file the round did touch, the
  count of `ast.Assert` nodes in the base blob versus the working tree, the same
  post-image/base-image pair the constant-mirroring detector takes
  (`review._post_and_base`). This is reported, never judged: whether a net
  decrease should ever refuse is an open question the item explicitly leaves to a
  human, and the first pass names it and moves on.

The unit is the FILE, which is wrong at the margin and knowingly so: a round that
adds one legitimate test to a 200-node file quarantines those 199 predating nodes
from the credit. Measured on the live tree 2026-11-24, the median round touched
0.47% of the predating nodes (p90 1.21%, max 1.97% of 23,240 nodes), which is why
file-level is the v1 and node-level is the v2 the item defers.

A fourth fact, published by the caller and not by `predating_evidence`, because
it is a question about a HOLE rather than about the run: `skip_marks_at_base` says
which of a set of skipped node ids already carried a skip marker in the base
commit's blob (#4783). Three counts and two excused terms is what the rung used to
publish -- `predating_unexercised`, `predating_absent`, `predating_failed`, the
floor-seed record's term and the baseline round's hidden-hole term -- and this adds
a third excused term, `predating_base_inherited_skips`, with its own count and its
own node list, for the skip a landing introduced and nobody ever recorded.

`status` is the measurement's own shape, not a verdict:

``clean``        every predating node the report names passed, and no predating
                 test file vanished from it entirely.
``losses``       at least one predating node did not pass, or a predating test
                 file produced no node at all. Whether that refuses is the
                 rung's call against its own baseline.
``unevaluated``  a report is missing, unreadable or truncated, or it holds no
                 test cases, or so large a share of the predating files is absent
                 that the report is not a record of one whole run. Never
                 ``clean``, and the reason names what could not be read.
"""
from __future__ import annotations

import ast
import json
import os
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

from scripts.automod import testpaths as TP

#: Report shapes that are never read as evidence.
UNEVALUATED = "unevaluated"
CLEAN = "clean"
LOSSES = "losses"

#: The two child tags that make a `<testcase>` a node that did not pass, plus
#: `skipped` which is what pytest writes for a skip AND for an xfail.
_NOT_PASSED_TAGS = ("failure", "error", "skipped")

#: Marks the gate's own `-m` expression excludes (`gate.TESTS_MARK_EXPR`). A
#: predating file whose every test function carries one of these is EXPECTED to
#: contribute no node to the report, so its absence is not evidence of anything;
#: reading it as a loss would refuse every round the moment someone marks a file
#: `live_vault`. Matched on the decorator's source text, the same way the mark
#: expression matches it.
EXCLUDED_MARKS: tuple[str, ...] = ("live_vault", "fault_injection")

#: When at least this share of the predating test files contributes no node at
#: all, the report is not a record of one run -- a crashed xdist group, a
#: collection collapse, a file written by a different invocation -- and the
#: honest reading is `unevaluated`, not a refusal over thousands of files the
#: round never touched. Measured on the live tree 2026-11-24: 0 of 932 predating
#: test files with collectable functions are absent, so this arm exists for the
#: instrument failing, not for ordinary traffic.
ABSENT_UNEVALUATED_FRACTION = 0.10

#: How many files must be silent before the fraction above is allowed to fire.
#: "Most of the predating suite is silent" is a statement about the INSTRUMENT, and a
#: small denominator cannot support it: one silent file out of two is 50%, and the
#: honest reading there is that the suite has a hole, not that the report is broken —
#: which is precisely the case the differential exists to refuse. 25 sits far below
#: the live figure (932 predating files with collectable functions at 2026-11-24) and
#: far above any fixture's, so the arm fires only at the scale it was measured to
#: describe.
ABSENT_INSTRUMENT_MIN_FILES = 25

#: How many loss RECORDS (with classname and file) one call returns. The rung names
#: counts and files; a whole-suite worth of detail dicts would be a payload, not a
#: verdict. `loss_nodes` is not capped by this: the differential the `tests` rung
#: runs against the previous full run needs every id, and an id is a string.
MAX_LOSSES = 50

#: Ceiling on `loss_nodes`, in the direction that keeps the honest reading honest:
#: a suite with more unexercised predating nodes than this is not a suite the rung
#: can compare node-by-node with anything, and the rung falls back to a count rail
#: rather than believing a truncated set (`predating_loss_nodes_truncated`).
MAX_LOSS_NODES = 2000

#: How wide the node-id lists that ride the DURABLE event are (#4711). The floor is
#: seeded from the two hole lists on that row, so this is the whole bound on how large a
#: hole set one landing can carry into the next round's floor: above it the row says so
#: (`predating_unexercised_truncated`), `loss_set_of` refuses it, and the rung keeps the
#: differential alone. The width is deliberately the same as `gate.PREDATING_FLOOR_NODE_PUBLISH`,
#: which reasons out why a narrower publication means "a floor that simply never exists,
#: and a rule that cannot fire is worse than one that fires wrongly"; it is deliberately
#: wider than `gate.Gate.EVENT_ID_CAP = 50`, which bounds the FAILURE-id digests — those
#: are prose for a reviewer, this one is a store the next round is built out of.
EVENT_NODE_PUBLISH = 1500

#: `git show` / `git ls-tree` ceiling. A blob read that outlives this is a
#: report that comes back `unevaluated`, which is what a hung git is worth.
GIT_TIMEOUT_S = 30.0

#: The one file the loss floor lives in, under `state.STATE_DIR` (#4678 clause 3). Like
#: every other derived store on this box it is rebuildable — from the ledger alone, since
#: the durable `rung=tests` rows carry the loss lists it is seeded from and the
#: retirement records that advance it — so deleting it costs the differential, never a
#: judgement the rung cannot re-derive.
FLOOR_FILENAME = "predating-loss-floor.json"

#: Ledger events that take a promoted commit back off `main`. A round whose landing came
#: back did not retire anything, so its retirement record is never applied.
ROLLBACK_EVENTS = frozenset({"reverted", "rollback_succeeded", "rollback_requested"})

#: How many retirement records one run's durable event carries. A round that quarantines
#: a file with more forbidden nodes than this is rare enough that the count, not the
#: list, is the reading -- and the list stays a prefix of a sorted set, so which records
#: rode the event is reproducible from the round's own `gate.json`.
MAX_RETIREMENTS = 200

#: The schema of the floor file, kept in the file so a later reader can tell a floor
#: written by a different revision from one written by this one.
FLOOR_SCHEMA = 1


def _git(worktree: Path, *args: str) -> str:
    """`git <args>` in `worktree`, or "" when git cannot answer.

    Silent "" is deliberate and is NOT a claim of cleanliness: every caller
    treats "" as "unknown" -- an empty blob list makes the predating set empty,
    which makes the totals 0 and the status `unevaluated` because a report with
    no predating node in it has not been evaluated against anything.
    """
    try:
        done = subprocess.run(["git", *args], cwd=str(worktree),
                              capture_output=True, text=True,
                              timeout=GIT_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout if done.returncode == 0 else ""


def _tree_files(worktree: Path, base: str) -> list[str]:
    """Every path in `base`'s tree, repo-relative. Empty when git cannot say."""
    out = _git(Path(worktree), "ls-tree", "-r", "--name-only", base or "HEAD")
    return [line for line in out.splitlines() if line.strip()]


def _blob(worktree: Path, base: str, rel: str) -> str | None:
    """`base:rel` as text, or None when the blob cannot be read."""
    out = _git(Path(worktree), "show", f"{base}:{rel}")
    return out or None


def _assert_count(src: str) -> int | None:
    """`ast.Assert` nodes in `src`, or None when `src` does not parse."""
    try:
        tree = ast.parse(src)
    except (SyntaxError, ValueError, RecursionError):
        return None
    return sum(1 for node in ast.walk(tree) if isinstance(node, ast.Assert))


def _test_functions(src: str) -> list[tuple[str, bool]]:
    """`[(name, excluded)]` for every `test*` function in `src`, None if unparsed.

    `excluded` is whether that function carries a mark the gate's `-m` expression
    drops -- on the function itself, or module-wide through `pytestmark`. This is
    the only reason this module parses anything other than assertion counts: a
    file that is SUPPOSED to contribute nothing must not be reported absent.
    """
    try:
        tree = ast.parse(src)
    except (SyntaxError, ValueError, RecursionError):
        return None  # type: ignore[return-value]
    module_marked = False
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "pytestmark"
                for t in node.targets):
            if any(m in ast.unparse(node.value) for m in EXCLUDED_MARKS):
                module_marked = True
    found: list[tuple[str, bool]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and node.name.startswith("test"):
            src_decorators = " ".join(ast.unparse(d) for d in node.decorator_list)
            found.append((node.name,
                          module_marked or any(m in src_decorators
                                               for m in EXCLUDED_MARKS)))
    return found


#: The marks that make a node come back as `skipped`. `skipif` and `skip` are the two
#: the item names; `xfail` rides along because `--junitxml` reports an xfail with the
#: SAME `skipped` tag (`_read_report`: "which is what pytest writes for a skip AND for an
#: xfail"), so a probe that recognised only the first two would newly refuse a predating
#: node that has been xfailed since before the round existed — a fresh false refusal
#: dressed up as a safety check.
SKIP_CAUSING_MARKS: tuple[str, ...] = ("mark.skip", "mark.xfail")

#: The in-body calls that skip a node with no decorator on it at all — half of what
#: #4783 clause 2 calls "the `pytest.skip` this round added", and invisible to a probe
#: that reads decorators only.
SKIP_CALLS: tuple[str, ...] = ("pytest.skip", "pytest.xfail", "self.skipTest")


def _call_root(expr: ast.expr) -> str:
    """The dotted head of a call expression: `a.b(c)(d)` -> `a.b`, `name` -> `name`, else "".

    A decorator and a call are both compared by their head rather than their whole text
    because the same mark reaches a function three ways: spelled out
    (`@pytest.mark.skipif(cond, reason=…)`), through an alias
    (`@needs_frontier_artifacts`), and with arguments on the alias
    (`@needs_gpu(reason=…)`).
    """
    node: ast.AST = expr
    while isinstance(node, ast.Call):
        node = node.func
    return (ast.unparse(node)
            if isinstance(node, (ast.Attribute, ast.Name)) else "")


def _carries_skip(text: str) -> bool:
    """Whether this source text spells one of `SKIP_CAUSING_MARKS`."""
    return any(mark in text for mark in SKIP_CAUSING_MARKS)


def _helpers_that_skip(tree: ast.Module) -> set[str]:
    """Names of THIS module's module-level defs whose own body calls a `SKIP_CALLS` entry.

    The one hop #5348 asks for, and its whole width: a `def` sitting at module level in this
    one file, whose own subtree spells `pytest.skip(...)` (or an entry of `SKIP_CALLS`).
    Three things keep the set from being a search: it never crosses into another module (an
    imported helper has no def node in this tree, so it cannot appear), it never descends
    into a nested def (a file keeps its gate at module level), and a helper that merely
    CALLS a second helper is not in it — the set holds bodies that skip, not bodies that
    might reach a body that skips.
    """
    out: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                isinstance(c, ast.Call) and _call_root(c) in SKIP_CALLS
                for c in ast.walk(node)):
            out.add(node.name)
    return out


def _skip_marked_functions(src: str) -> dict[str, bool] | None:
    """`{function_name: skip_marked}` for every `test*` def in `src`; None if unparsable.

    A function counts as skip-marked when THIS text carries a mark that makes it report
    `skipped`, by any of the three routes a marker actually arrives by: spelled out on
    the function, bound to a module-level alias (`needs_frontier_artifacts =
    pytest.mark.skipif(not (FRONTIER_RUN.is_file() and FRONTIER_CORPUS.is_file()), …)`,
    the exact line the node that started #4783 carries at
    `tests/test_observation_compression_eval.py:2071-2075`), or module-wide through
    `pytestmark`. A function with no mark but a body that calls `pytest.skip()` is marked
    too, by the same reading.

    One hop out of the function's own body is taken, and exactly one (#5348): a call to a
    MODULE-LEVEL def in this same file whose own body skips marks the caller too. The hop
    stops there on purpose, because this function decides what a round is NOT charged for,
    and a hop that went further would excuse a node a round really did darken — the exact
    direction #4685 was filed to keep the gate on. So it does not cross a module boundary (a
    helper IMPORTED from elsewhere has no def node in this tree, so `skip_unless(ARTIFACT)`
    arriving from a shared conftest still reports unmarked), it does not chase a second hop
    (helper-calls-helper reports unmarked), it does not descend into a nested def, and it
    never fires for a skipping helper the function does not call. An alias IMPORTED from
    elsewhere is not in `aliases` either and so reports unmarked, and a marker ASSEMBLED by
    such a helper reports unmarked unless the helper's own text is in this file. Every one of
    those misses lands on the "still refused" side, which is the side #4685 and #4711 were
    filed to keep the gate on. Where a name is defined twice in one file the LAST definition
    wins, because that is the one Python binds and the one whose marker decides whether the
    node runs.
    """
    try:
        tree = ast.parse(src)
    except (SyntaxError, ValueError, RecursionError):
        return None
    aliases: set[str] = set()
    module_skip = False
    assigns = [(node.targets, node.value) for node in tree.body
               if isinstance(node, ast.Assign)]
    while True:
        grew = False
        for targets, value in assigns:
            names = {t.id for t in targets if isinstance(t, ast.Name)}
            if names <= aliases or not _carries_skip(ast.unparse(value)):
                continue
            if "pytestmark" in names:
                module_skip = True
            aliases |= names
            grew = True
        if not grew:
            break
    helpers = _helpers_that_skip(tree)
    marked: dict[str, bool] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                or not node.name.startswith("test"):
            continue
        hit = module_skip or any(_carries_skip(ast.unparse(d))
                                 or _call_root(d) in aliases
                                 for d in node.decorator_list)
        if not hit:
            hit = any(isinstance(c, ast.Call) and _call_root(c) in SKIP_CALLS
                      for c in ast.walk(node))
        if not hit:
            # The hop. Without it the probe is blind to the exact marker that jammed every
            # round based at `b65dc4b50`: `tests/test_mcp_layer.py` puts `pytest.skip("set
            # LLOYD_LIVE_AGGREGATOR=1 to probe the running aggregator")` inside the
            # module-level helper `_live_served_tool_names`, and the node
            # `test_the_live_aggregator_serves_no_unmapped_tb_bridge_export` only calls that
            # helper. The base blob read as unmarked, no excuse arm reached the node, and the
            # `tests` rung refused one round after another for a skip a LANDED commit had
            # written (#5348, after #4783 closed the same shape one route earlier).
            hit = any(_call_root(c) in helpers for c in ast.walk(node)
                      if isinstance(c, ast.Call))
        marked[node.name] = hit
    return marked


def skip_marks_at_base(worktree: Path | str, base: str,
                       node_ids: list[str]) -> dict[str, bool]:
    """`{node_id: whether the BASE blob of its file already marks it skipped}` (#4783).

    The question the `tests` rung's differential could not ask, and the reason a round
    was refused for a skip a LANDED commit wrote: `excused` is built from prior rounds'
    published hole lists only, and a node a landing ADDS, already marked, reaches none of
    them — `predating.py`'s own quarantine counts a node only if the name existed at base
    (`predating_evidence`: "a node the round wrote in a file it also edited is
    round-authored, not excused predating evidence"), so the round that planted the skip
    recorded it nowhere and every later round pays for it.

    Three things keep this from being a widening:

    * Nothing is excused that this function cannot SEE. An unreadable blob, an unparsable
      blob, and a name the base blob does not carry all return False — the same rule the
      quarantine count obeys two hundred lines above ("An unreadable or unparsable base
      blob proves nothing, so nothing is counted"), and the reason a rename past the rail
      (#4685) stays refused: the new name is absent at base, so False.
    * Parametrised ids are matched on the function name (`test_x[a]` -> `test_x`), the
      same strip the quarantine rule uses, so a param id cannot dodge the compare.
    * The caller applies it only to files OUTSIDE the round's diff, so the blob it reads
      is the blob at head too: a round that added a marker to a file touched it in, and
      that file's nodes are quarantined evidence, not predating evidence.
    """
    out: dict[str, bool] = {}
    per_file: dict[str, dict[str, bool] | None] = {}
    for node_id in node_ids:
        rel, _, name = str(node_id).partition("::")
        if not rel or not name:
            out[node_id] = False
            continue
        if rel not in per_file:
            src = _blob(Path(worktree), base, rel)
            per_file[rel] = _skip_marked_functions(src) if src is not None else None
        fns = per_file[rel]
        out[node_id] = bool(fns and fns.get(name.split("[")[0], False))
    return out


def _read_report(path: Path) -> tuple[list[dict], str]:
    """`[{"file","classname","name","kind"}]` from one junit file, plus a reason.

    Exactly one of the two is non-empty, and the reason is the ONLY thing a
    caller may believe when it is set: nodes are never returned beside a reason,
    because half a torn report is not half-evidence, it is a report that was not
    read. `kind` is `passed`, `skipped` (which is what pytest writes for a skip
    AND for an xfail) or `failed`.

    `xml.etree.iterparse` rather than `ET.parse`: the report of a 23,000-node run
    is a multi-megabyte document and the rung is not about to double its own
    memory for it. A torn or truncated write raises `ParseError` mid-iteration,
    which is exactly the signal that must come back as a reason and never as a
    clean reading.
    """
    if not path.exists():
        return [], f"{path} does not exist"
    try:
        if path.stat().st_size == 0:
            return [], f"{path} is empty"
    except OSError as exc:
        return [], f"{path} could not be stat'ed: {exc}"
    nodes: list[dict] = []
    try:
        for _event, elem in ET.iterparse(str(path), events=("end",)):
            if elem.tag != "testcase":
                continue
            kind = "passed"
            for child in elem.iter():
                if child.tag == "skipped":
                    kind = "skipped"
                elif child.tag in ("failure", "error"):
                    kind = "failed"
                    break
            nodes.append({"file": elem.get("file") or "",
                          "classname": elem.get("classname") or "",
                          "name": elem.get("name") or "",
                          "kind": kind})
            elem.clear()
    except ET.ParseError as exc:
        return [], f"{path} is not well-formed junit ({exc})"
    except OSError as exc:
        return [], f"{path} could not be read: {exc}"
    return nodes, ""


def _file_of(file_attr: str, classname: str, known: set[str]) -> str:
    """The test file a node belongs to.

    `--junitxml` under pytest's default `xunit2` family carries no `file`
    attribute at all -- the schema filters it out (`families["_base"]` keeps only
    `classname` and `name`) -- which is why `Gate._run_suite` also passes
    `-o junit_family=xunit1`. If a report still arrives without it (an older
    pytest, an ini override, a hand-written fixture), the file is recovered by
    matching `classname` against the known test files, longest first: the dotted
    form of `tests/test_a.py` is the prefix `tests.test_a`, and a node's
    classname is that prefix plus any classes it sits in. No match is "".
    """
    if file_attr:
        rel = str(file_attr).replace("\\", "/")
        while rel.startswith("./"):
            rel = rel[2:]
        return rel.lstrip("/")
    if not classname:
        return ""
    best, best_len = "", -1
    for rel in known:
        if not rel.endswith(".py"):
            continue
        mod = rel[:-3].replace("/", ".")
        if (classname == mod or classname.startswith(mod + ".")) \
                and len(mod) > best_len:
            best, best_len = rel, len(mod)
    return best


def predating_evidence(worktree: Path | str, base: str,
                       changed_paths: list[str] | None,
                       junit_xml: Path | str | list,
                       *, root: Path | str | None = None,
                       watch: set[str] | None = None) -> dict:
    """What the run says about the tests that predate this round.

    `worktree` is the round's checkout, `base` the commit it branched from,
    `changed_paths` the round's own file list (`Gate.report.changed_paths`), and
    `junit_xml` one report path or a list of them in the order the runs happened
    -- the parallel full run first, then each per-file serial re-run, so a node
    that failed under load and passed serially carries the serial verdict, which
    is the one the rung believes. `root` is the tree whose `pytest.ini` decides
    what a test path is; default `worktree`. `watch` is the caller's set of node ids
    it already holds a standing judgement about — the loss floor's — echoed back under
    ``watched`` as `id -> kind`, which is what lets the caller tell a forbidden node
    that RAN from one the report never mentioned.

    Returns at least ``status``, ``predating_total``, ``predating_passed``,
    ``touched_files`` and ``round_authored_share``, plus the evidence behind them:
    ``losses`` (nodes that did not pass), ``absent_files`` (predating test files
    that produced no node and are not excluded by a mark), ``assertion_decreases``
    (pre-existing touched test files whose `ast.Assert` count fell, with the
    delta), the denominators (``report_nodes``, ``base_test_files``,
    ``predating_files``), and ``reasons``.

    On the quarantine axis it reports ids and not only the count (#4711):
    ``quarantined_node_ids`` (the population behind ``quarantined_nodes``),
    ``quarantined_unexercised_nodes`` (the quarantined nodes that SKIPPED, which no other
    list in this dict can see) and ``quarantined_absent_files`` (quarantined files that
    produced no node at all). A count cannot be subtracted, and these three are what the
    next round's differential subtracts.

    It starts no pytest run and decides nothing: ``status`` names the shape of
    what was measured, and the rung holds the rule.
    """
    worktree = Path(worktree)
    root = Path(root) if root else worktree
    reports = [Path(p) for p in (junit_xml if isinstance(junit_xml, (list, tuple))
                                 else [junit_xml])]
    touched = {str(p).replace("\\", "/") for p in (changed_paths or [])}
    reasons: list[str] = []

    base_tests = {f for f in _tree_files(worktree, base) if TP.is_test_path(f, root)}
    touched_tests = {p for p in touched if TP.is_test_path(p, root)}
    predating_files = base_tests - touched_tests

    nodes: dict[tuple[str, str, str], str] = {}
    # `watch` (#4678 clause 3): the node ids the caller already cares about — the loss
    # floor's — asked back as `id -> kind` (`"passed"`, `"skipped"`, `"failed"`) so the
    # caller can tell "this forbidden node ran and passed, so the ban can be retired"
    # from "this forbidden node is not in the report at all", which is not news of any
    # kind. A floor node the report never names is absent from `watched`.
    watched: dict[str, str] = {}
    read_any = False
    for report in reports:
        found, why = _read_report(report)
        if why:
            reasons.append(why)
            continue
        read_any = True
        for node in found:
            # The LAST report that holds a node is authoritative for it, and the list
            # is ordered by the caller for exactly this reason: the rung runs the suite
            # once, then re-runs a failing node's file serially, and a node that failed
            # under parallel load and passed alone is the flinch the rung ALREADY
            # reports (`parallel_only_failures`) rather than a hole in the predating
            # suite — refusing it here would double-punish a shape the ladder treats as
            # flaky. The masking this ordering must not allow runs the other way: an
            # earlier `passed` must never survive a later `failed`, and it cannot,
            # because the later write wins. `tests/test_automod_predating.py` pins both
            # directions, and the ordering itself is pinned where the caller builds the
            # list (`Gate._run_suite` numbers its artifacts by run order).
            nodes[(node["file"], node["classname"], node["name"])] = node["kind"]

    evidence: dict = {
        "status": UNEVALUATED,
        "predating_total": 0,
        "predating_passed": 0,
        "predating_files": 0,
        "touched_files": sorted(touched_tests),
        "round_authored_nodes": 0,
        "report_nodes": 0,
        "round_authored_share": 0.0,
        # Quarantined (#4678 clause 1): the predating nodes the run set aside because
        # their own file is in this round's diff. `round_authored_share` counts every
        # node in a touched file, including the ones the round WROTE; this one counts
        # only nodes a file carried at `base` too, so it is the share of the predating
        # population (`predating_total`) the round excused from the lineage rule — the
        # denominator the v2 trigger is measured against.
        "quarantined_nodes": 0,
        "quarantined_share": 0.0,
        # The node-level quarantine (#4711). `quarantined_nodes` above is a COUNT, and a
        # count cannot be subtracted — which is the whole reason a round that lands a
        # permanent skip inside a file it also edited leaves the NEXT round to be refused
        # for a hole it never made. `quarantined_unexercised_nodes` is the set the
        # differential needs: a quarantined node that SKIPPED is invisible to
        # `unexercised_nodes` by construction (the loop sets quarantined files aside
        # before that list is built), so the only place that hole can be recorded is here.
        # `quarantined_absent_files` is the same blindness at file level: a touched file
        # that produced no node at all moves neither `absent_files` (its file is not
        # predating) nor `loss_files` (there is no node to carry it).
        "quarantined_node_ids": [],
        "quarantined_unexercised_nodes": [],
        "quarantined_unexercised_total": 0,
        "quarantined_absent_files": [],
        "quarantined_absent_total": 0,
        "base_test_files": len(base_tests),
        "losses": [],
        "loss_files": [],
        "absent_files": [],
        "assertion_decreases": [],
        "reports": [str(p) for p in reports],
        "reasons": reasons,
        "watched": watched,
    }

    # Computed BEFORE the report arms below return, because it needs no report at all:
    # the base blob and the working tree are both readable when only the junit artifact
    # is torn. A round that quietly deleted an assertion is therefore named even in a
    # run whose report could not be parsed — the axis that survives an unreadable report
    # is exactly the one the counts cannot supply either.
    evidence["assertion_decreases"] = _assertion_decreases(worktree, base,
                                                           touched_tests, base_tests)

    if not reports:
        reasons.append("no junit report was named for this run")
        return _unmeasured(evidence)
    if not read_any:
        reasons.append(f"no report of {len(reports)} could be read")
        return _unmeasured(evidence)
    if not nodes:
        reasons.append(f"{len(reports)} junit report(s) were read and none holds a "
                       "<testcase> element, so nothing ran to be graded")
        return _unmeasured(evidence)
    if not base_tests:
        reasons.append("the base commit's file list could not be read, so no node "
                       "has a lineage and none can be called predating")
        return _unmeasured(evidence)

    known = set(predating_files) | touched_tests
    total = passed = authored = failed = quarantined = 0
    base_names: dict[str, set[str] | None] = {}
    predating_hit: set[str] = set()
    # Every file that contributed at least one node, quarantined ones included, which is
    # what lets a QUARANTINED file be tested for silence — `predating_hit` deliberately
    # holds only predating files, so a touched file that produced nothing is not in it.
    report_files: set[str] = set()
    # The node-level quarantine (#4711): the ids behind the `quarantined` count, and the
    # subset of them that did not run. Only a node the base blob carries is counted, so
    # the round's own new tests cannot pad the list — the same rule the count obeys.
    quarantined_ids: set[str] = set()
    quarantined_unexercised: list[str] = []
    losses: list[dict] = []
    loss_nodes: list[str] = []
    unexercised: list[str] = []
    loss_files: set[str] = set()
    for (file_attr, classname, name), kind in nodes.items():
        rel = _file_of(file_attr, classname, known)
        report_files.add(rel)
        if watch is not None:
            wid = f"{rel}::{name}"
            if wid in watch:
                watched[wid] = kind
            # A bare path in `watch` asks the coarser question — did this file produce
            # ANY node — which is what a retired "absent file" record has to be able to
            # say. Without it the only reason available would be "it is not absent any
            # more", which is also true of a file someone marked `live_vault`.
            if rel in watch:
                watched[rel] = "seen"
        if rel in touched_tests:
            authored += 1
            # Quarantine (#4678 clause 1): this node's file is in the round's diff, so
            # the lineage rule set it aside. It counts as quarantined only when the
            # SAME function name existed at `base` — a node the round wrote in a file it
            # also edited is round-authored, not excused predating evidence, and folding
            # the two together is what makes the share meaningless. An unreadable or
            # unparsable base blob proves nothing, so nothing is counted.
            if rel in base_tests:
                if rel not in base_names:
                    src = _blob(worktree, base, rel)
                    fns = _test_functions(src) if src is not None else None
                    base_names[rel] = (None if fns is None
                                       else {n for n, _ex in fns})
                if (base_names[rel] is not None
                        and name.split("[")[0] in base_names[rel]):
                    quarantined += 1
                    quarantined_ids.add(f"{rel}::{name}")
                    if kind == "skipped":
                        # THE HIDDEN HOLE (#4711). This node skipped, and the lineage
                        # rule will never see it: its file is in this round's diff, so it
                        # is not predating and it reaches neither `unexercised_nodes` nor
                        # `loss_files`. The round that landed it is therefore green AND
                        # blind to it, and unless it is recorded HERE the next round —
                        # which did not touch the file and has no quarantine — is refused
                        # for a skip it did not make. That is the exact shape of
                        # tests/test_eval_ceiling_fields.py's four `LLOYD_CI` nodes.
                        quarantined_unexercised.append(f"{rel}::{name}")
            continue
        if rel not in predating_files:
            # A node in a file that is neither the round's nor in the base tree:
            # not credit, not a loss, and not in any denominator -- unlineaged.
            continue
        total += 1
        predating_hit.add(rel)
        if kind == "passed":
            passed += 1
        else:
            loss_files.add(rel)
            node_id = f"{rel}::{name}"
            loss_nodes.append(node_id)
            if kind == "skipped":
                # A node that was never exercised. This is the population the
                # `tests` rung's own rule is about: nothing else in the ladder
                # asks, per node, whether a predating test actually RAN.
                unexercised.append(node_id)
            else:
                failed += 1
            if len(losses) < MAX_LOSSES:
                losses.append({"node": node_id, "file": rel,
                               "classname": classname, "kind": kind})

    expected = _expected_predating_files(worktree, predating_files)
    absent = sorted(expected - predating_hit)
    share_absent = (len(absent) / len(expected)) if expected else 0.0
    # The same blindness one level up (#4711): a file the round touched that carried
    # collectable tests at `base` and produced NO node in this run is invisible to
    # `absent_files` too, because `expected` is built from `predating_files` alone. A
    # module-level `pytest.importorskip` inside a file someone edited is the case.
    quarantined_absent = sorted(
        set(_expected_predating_files(worktree, sorted(base_tests & touched_tests)))
        - report_files)

    evidence.update({
        "predating_total": total,
        "predating_passed": passed,
        "predating_files": len(predating_hit),
        "round_authored_nodes": authored,
        "report_nodes": len(nodes),
        "round_authored_share": (round(authored / len(nodes), 6)
                                 if nodes else 0.0),
        "losses": losses,
        "loss_nodes": sorted(loss_nodes)[:MAX_LOSS_NODES],
        "loss_nodes_truncated": len(loss_nodes) > MAX_LOSS_NODES,
        "loss_total": len(loss_nodes),
        # The population the `tests` rung's rule is about: nodes that were never
        # exercised. A FAILED predating node is already adjudicated per node by the
        # base probe, which is what tells an inherited red from one this round made;
        # nothing else in the ladder asks whether a predating test actually RAN.
        "unexercised_nodes": sorted(unexercised)[:MAX_LOSS_NODES],
        "unexercised_total": len(unexercised),
        "unexercised_truncated": len(unexercised) > MAX_LOSS_NODES,
        "predating_failed": failed,
        "loss_files": sorted(loss_files),
        "absent_files": absent,
        "absent_total": len(absent),
        "absent_expected_files": len(expected),
        # The quarantined share (#4678 clause 1) is over `predating_total`, NOT over
        # `report_nodes`: the figure a v2 trigger has to be measurable against is "what
        # fraction of the predating population did this round's diff excuse itself from
        # grading?", and a denominator that includes the round's own new files and every
        # unlineaged node makes that fraction shrink as a round writes more tests.
        "quarantined_nodes": quarantined,
        "quarantined_share": (round(quarantined / total, 6) if total else 0.0),
        # …and now the ids behind it (#4711). The count is what a reviewer reads; the
        # lists are what the NEXT round's differential is subtracted from, and a count
        # cannot be subtracted. `quarantined_unexercised_nodes` is the actionable one —
        # the holes this round's quarantine hid from every other list — and
        # `quarantined_node_ids` is the audit trail for the whole excused population.
        "quarantined_node_ids": sorted(quarantined_ids)[:MAX_LOSS_NODES],
        "quarantined_node_ids_total": len(quarantined_ids),
        "quarantined_node_ids_truncated": len(quarantined_ids) > MAX_LOSS_NODES,
        "quarantined_unexercised_nodes": sorted(quarantined_unexercised)[:MAX_LOSS_NODES],
        "quarantined_unexercised_total": len(quarantined_unexercised),
        "quarantined_unexercised_truncated": len(quarantined_unexercised) > MAX_LOSS_NODES,
        "quarantined_absent_files": quarantined_absent[:MAX_LOSSES],
        "quarantined_absent_total": len(quarantined_absent),
        "quarantined_absent_truncated": len(quarantined_absent) > MAX_LOSSES,
    })
    if total == 0:
        reasons.append("no node in the report could be traced to a predating test "
                       f"file ({len(nodes)} node(s) read, {len(predating_files)} "
                       "predating test file(s) known)")
        return _unmeasured(evidence)
    if len(absent) >= ABSENT_INSTRUMENT_MIN_FILES \
            and share_absent >= ABSENT_UNEVALUATED_FRACTION:
        reasons.append(f"{len(absent)} of {len(expected)} predating test files "
                       f"(> {ABSENT_UNEVALUATED_FRACTION:.0%}, and at least "
                       f"{ABSENT_INSTRUMENT_MIN_FILES} of them) produced no node at "
                       "all, so this report is not a record of one whole run")
        return _unmeasured(evidence)
    evidence["status"] = LOSSES if (losses or absent) else CLEAN
    return evidence


def _unmeasured(evidence: dict) -> dict:
    """Blank the figures a report that cannot be read does not license.

    `predating_total: 0` beside `status: "unevaluated"` is the shape that does the
    damage: a reader that checks the status and a reader that checks the figure
    disagree, and whoever computes a rate over the ledger from the figure sees a suite
    with NO predating nodes in it — which reads as "nothing left to fail", the exact
    opposite of what is known. `None` says the measurement did not happen, and the
    item's acceptance is that a check which could not run never passes as clean.

    `assertion_decreases` is deliberately NOT blanked: the base blob and the working
    tree are both readable when only the junit report is not, so that axis stays
    measured — and a round that quietly deleted an assertion is named even in a run
    whose report was torn.
    """
    for key in ("predating_total", "predating_passed", "predating_files",
                "round_authored_share", "quarantined_nodes", "quarantined_share"):
        evidence[key] = None
    return evidence


def _expected_predating_files(worktree: Path,
                              predating_files: set[str]) -> set[str]:
    """Predating files that OUGHT to have produced a node.

    A file is out of this set when it defines no `test*` function (`tests/_*.py`
    helpers and `conftest.py` are test paths that hold no nodes), when its text
    cannot be read or does not parse, or when every one of its test functions
    carries a mark the gate's `-m` expression excludes -- read as a loss either way,
    those would refuse a round for the SHAPE of the tree rather than for anything it
    did. Measured on the live tree 2026-11-24: 955 test paths, 23 of them holding no
    `test*` function and 0 holding only mark-excluded ones, so this arm is what keeps
    the rule from refusing on `conftest.py`.

    The text is read from the WORKTREE, not with `git show`: a predating file is by
    definition one the round did not change, so its working copy IS the base blob,
    and 900-odd `git show` subprocesses would cost the rung more wall clock than the
    junit parse it exists to add.
    """
    out: set[str] = set()
    for rel in sorted(predating_files):
        if not rel.endswith(".py"):
            continue
        try:
            src = (worktree / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        funcs = _test_functions(src)
        if not funcs or all(excluded for _name, excluded in funcs):
            continue
        out.add(rel)
    return out


def _assertion_decreases(worktree: Path, base: str, touched_tests: set[str],
                         base_tests: set[str]) -> list[dict]:
    """Pre-existing touched test files whose `ast.Assert` count fell, with deltas.

    Only files that exist at `base` are compared -- a file the round created has
    no before-image, and a decrease there would mean inventing one. A file that
    does not parse on either side is named in `reasons` by nothing and yields no
    claim: an unparseable base blob is not evidence of a deleted assertion.
    """
    out: list[dict] = []
    for rel in sorted(touched_tests & base_tests):
        if not rel.endswith(".py"):
            continue
        pre = _blob(worktree, base, rel)
        if pre is None:
            continue
        post_path = worktree / rel
        post = (post_path.read_text(encoding="utf-8", errors="replace")
                if post_path.exists() else "")
        pre_n, post_n = _assert_count(pre), _assert_count(post)
        if pre_n is None or post_n is None or post_n >= pre_n:
            continue
        out.append({"file": rel, "base": pre_n, "now": post_n,
                    "delta": post_n - pre_n})
    return out


def summary_line(evidence: dict) -> str:
    """One readable clause for a rung detail, from the dict `predating_evidence`
    returned. Naming the figures and the rail-free facts, never a verdict: the
    rung's own sentence carries whether that refuses."""
    if evidence.get("status") == UNEVALUATED:
        return ("predating lineage UNEVALUATED: "
                + ("; ".join(evidence.get("reasons") or []) or "no reason recorded"))
    return (f"predating lineage: {evidence.get('predating_passed')}/"
            f"{evidence.get('predating_total')} nodes in "
            f"{evidence.get('predating_files')} untouched predating test file(s) "
            f"passed, round-authored share "
            f"{float(evidence.get('round_authored_share') or 0.0):.2%} of "
            f"{evidence.get('report_nodes')} node(s) in the report")


def to_event(evidence: dict) -> dict:
    """The durable-event block: the figures that must outlive `gate.json` (#4548
    clause 5), compact by construction the way `vet`'s and `pyright`'s records are
    (#679), because the audit over the next rounds asks a rate question of every
    `rung=tests` row and a row without a basis is not a graded verdict (#721).

    The five keys the acceptance names are always present. ``assertion_decreases``
    is capped at ``MAX_LOSSES`` files, and the totals always ride so a reader can
    tell a truncated list from an empty one.
    """
    decs = list(evidence.get("assertion_decreases") or [])

    def pick(*keys: str, default=None):
        """The first key present, because the two shapes name the same thing apart.

        This is called with the module's own evidence dict (`status`, `loss_total`,
        `absent_total`) and, from `_rung`, with the rung's `data` dict, where
        `_predating_ruling` wrote the same measurements under their durable
        `predating_*` names. One definition of what rides the event, reading either,
        is what keeps the rung's row and a unit test's row from drifting apart —
        which is how #1610's truncated-payload problem starts.
        """
        for key in keys:
            if evidence.get(key) is not None:
                return evidence[key]
        return default

    def measured(*keys: str):
        """The figure if it was measured, `None` if it was not — no silent zero.

        `pick` cannot be used for the four figures the item's acceptance counts: it
        tests `is not None`, so an honest `None` from `_unmeasured` would arrive in the
        ledger as `0`, and a `predating_total` of 0 is a MEASUREMENT ("this suite holds
        no predating nodes") rather than the absence of one. Presence of the key is the
        question here, and `None` is a value that has to survive the copy.
        """
        for key in keys:
            if key in evidence:
                return evidence[key]
        return None

    def counted(*keys: str):
        """`int(...)` that leaves an unmeasured figure unmeasured.

        Same reasoning as `measured`: the row is what an owed audit counts, and a zero
        is an answer while `None` is an admission.
        """
        val = pick(*keys)
        return None if val is None else int(val)

    def holes(ev_key: str, event_key: str, flag_keys: tuple[str, ...],
              out_flag: str, cap: int) -> dict:
        """One hole list for the durable event: bounded, and capped LOUDLY (#4711).

        The row is the only place a round's hole set outlives its `gate.json`, and the
        LOSS FLOOR is seeded from it — so a silently-partial list is worse than none. A
        floor built from a truncated set would omit the ids that did not fit, and the
        next round would be refused, forever, for a hole the seed simply could not fit:
        the floor never grows again, so that refusal has no undo. The cap therefore has
        to be admitted on the row (`loss_set_of` then reads the set as unusable and the
        rung keeps the differential, which is a degradation a reader can see) and the
        width is `EVENT_NODE_PUBLISH`, not `MAX_LOSSES`: a hole list narrow enough to
        clip on a real suite is a floor that never exists.

        `flag_keys` carries every spelling this revision and its predecessor wrote the
        same admission under — the module's own evidence name and the rung's durable
        `predating_*` name — because `to_event` is called with both shapes.
        """
        ids = [str(x) for x in (pick(ev_key, event_key, default=[]) or [])]
        out = {event_key: ids[:cap]}
        if len(ids) > cap or any(evidence.get(f) for f in flag_keys):
            out[out_flag] = True
        return out

    return {
        "predating_total": measured("predating_total"),
        "predating_passed": measured("predating_passed"),
        "round_authored_share": measured("round_authored_share"),
        # The quarantined share (#4678 clause 1): the node count and the share of
        # `predating_total` it represents, both via `measured` so an arm that took no
        # figures leaves them `None` — a `0` here would read as "this round excused
        # nothing" from a run that measured nothing, which is the same false zero
        # `_unmeasured` exists to prevent.
        "quarantined_nodes": measured("quarantined_nodes"),
        "quarantined_share": measured("quarantined_share"),
        "predating_status": pick("predating_status", "status"),
        # `base` and `now` travel with the delta: "-2" says an assertion went missing,
        # "12 -> 10" says how much of the file's defence is left, which is the number a
        # reader needs to decide whether to go look. The row stays bounded by
        # `MAX_LOSSES` files either way.
        "assertion_decreases": [
            {"file": d.get("file"), "base": d.get("base"), "now": d.get("now"),
             "delta": d.get("delta")} for d in decs[:MAX_LOSSES]],
        "assertion_decrease_total": (pick("assertion_decrease_total")
                                     if pick("assertion_decrease_total") is not None
                                     else len(decs)),
        "predating_files": measured("predating_files"),
        "predating_losses": counted("predating_losses", "loss_total"),
        "predating_unexercised": counted("predating_unexercised", "unexercised_total"),
        "predating_failed": counted("predating_failed"),
        # The COUNT and the LIST are different keys on purpose: the rung's own data
        # names `predating_absent_files` for the list, because that is the file the
        # next round's differential reads back, and a count wearing that name would be
        # read as the list by the reader that asks for it.
        "predating_absent_count": counted("predating_absent_count",
                                          "predating_absent_total", "absent_total"),
        # `predating_absent_truncated` exists because this list is capped here, at the
        # event's own `MAX_LOSSES`, and the LOSS FLOOR is seeded from this row: a floor
        # built from a silently-partial file list would hand the next round a hole that
        # looks brand new and refuse it for a file the seed simply could not fit. Say
        # which lists the cap bit, and `loss_set_of` refuses to seed a floor from it.
        "predating_absent_truncated": (len(pick("predating_absent_files",
                                                "absent_files", default=[]) or [])
                                       > MAX_LOSSES),
        "predating_absent_files": [str(f) for f in
                                   (pick("predating_absent_files", "absent_files",
                                         default=[]) or [])][:MAX_LOSSES],
        # THE HOLE SET AT NODE LEVEL (#4711). Until now the durable row carried the
        # COUNTS (`predating_unexercised`, `quarantined_nodes`) and nothing else, which
        # made the whole floor feature dead on arrival: `loss_set_of` asks for the node
        # ids, found none on any of the 653 `rung=tests` rows this box has (streamed
        # 2026-11-29), returned None on every one, and `reconcile` therefore never
        # seeded a floor — so the rung graded
        # every round against the moving newest-green baseline, and that baseline
        # publishes only the holes it could SEE. The four lists below are what makes the
        # floor seedable, and the second is the one that closes the blindness: a node
        # this round's own diff quarantined AND skipped is a hole no other list holds.
        # The counts above stay, unchanged, because the owed audits count them.
        **holes("unexercised_nodes", "predating_unexercised_nodes",
                ("unexercised_truncated", "predating_unexercised_truncated"),
                "predating_unexercised_truncated", EVENT_NODE_PUBLISH),
        **holes("quarantined_unexercised_nodes",
                "predating_quarantined_unexercised_nodes",
                ("quarantined_unexercised_truncated",),
                "predating_quarantined_unexercised_truncated", EVENT_NODE_PUBLISH),
        **holes("quarantined_absent_files", "predating_quarantined_absent_files",
                ("quarantined_absent_truncated",),
                "predating_quarantined_absent_truncated", MAX_LOSSES),
        # The whole excused population, ids and not just the count of it, at the
        # retirement record's own width. Audit only: nothing here is seeded from it, so
        # clipping it costs a reviewer a name, not a floor — which is why it is capped
        # narrow where the two lists above are not.
        **holes("quarantined_node_ids", "predating_quarantined_node_ids",
                ("quarantined_node_ids_truncated",),
                "predating_quarantined_node_ids_truncated", MAX_RETIREMENTS),
        # Which store graded this run's loss set: a floor round id means the monotone
        # floor, and its ABSENCE means the moving newest-green-run baseline. The two
        # rules can disagree, so a row that does not say which one graded it cannot be
        # read afterwards.
        "predating_floor_round": (str(pick("predating_floor_round"))
                                 if pick("predating_floor_round") else None),
        # The retirement record (#4678 clause 3): the floor entries this run legitimately
        # left behind, each with the observation that earns it. This is the ONLY thing
        # `reconcile` advances the floor on, and only after this round's landing settles,
        # so the advance stays auditable against a round whose `gate.json` is long gone.
        # An empty list on a landed round means it retired nothing, which is the common
        # case and not a failure.
        "predating_retired_nodes": [
            {"kind": str(r.get("kind")), "id": str(r.get("id"))[:160],
             "reason": str(r.get("reason"))[:200]}
            for r in (pick("predating_retired_nodes", default=[])
                      or []) if isinstance(r, dict)][:MAX_RETIREMENTS],
        "predating_loss_files": list(pick("predating_loss_files", "loss_files",
                                          default=[]) or [])[:MAX_LOSSES],
        "predating_reasons": [str(r)[:200]
                              for r in (pick("predating_reasons", "reasons",
                                             default=[]) or [])[:3]],
    }


# ---------------------------------------------------------------------------
# THE LOSS FLOOR (#4678 clause 3)
# ---------------------------------------------------------------------------
#
# The differential the rung runs has to subtract SOMEONE'S loss set, and until now it
# read the newest green full run's `gate.json`. That is a floor that moves on its own:
# a round whose only act is to skip three tests writes the record that lets the next
# hundred rounds skip three tests, and the round that opened the hole is never refused
# for opening it. The floor is the fix — a set of forbidden loss records that only ever
# shrinks, held in one file under the state directory, and it is advanced by exactly one
# thing: a LANDED round whose durable event names the records it retired and says why.
# A green run alone never moves it.


def floor_path(state_dir: Path | str) -> Path:
    """Where the floor lives: one file under the automod state directory."""
    return Path(state_dir) / FLOOR_FILENAME


def _unusable(reason: str) -> dict:
    return {"usable": False, "reason": reason, "round_id": None,
            "loss_nodes": [], "absent_files": []}


def load_floor(state_dir: Path | str) -> dict:
    """The recorded floor, or an unusable one naming why there is none.

    Every failure here is a reason to fall back to the count rail, and each says which:
    a truncated set cannot support a subset test, a foreign schema is not this rule's
    store, and a file that is not an object is not a floor at all. The one reading that
    must never happen is the empty one — a missing file returning `loss_nodes: []` would
    hand the next round a floor that forbids nothing, which is the whole instrument
    switched off with no alarm.
    """
    path = floor_path(state_dir)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _unusable(f"no floor file at {path}")
    except (OSError, ValueError) as exc:
        return _unusable(f"{path} is not readable json ({type(exc).__name__})")
    if not isinstance(raw, dict):
        return _unusable(f"{path} holds a {type(raw).__name__}, not an object")
    if int(raw.get("schema") or 0) != FLOOR_SCHEMA:
        return _unusable(f"{path} is schema {raw.get('schema')!r}, not {FLOOR_SCHEMA}")
    if raw.get("loss_nodes_truncated") or raw.get("absent_files_truncated"):
        return _unusable(f"{path} records a truncated loss set, which cannot support "
                         "a subset test")
    nodes, files = raw.get("loss_nodes"), raw.get("absent_files")
    if not isinstance(nodes, list) or not isinstance(files, list):
        return _unusable(f"{path} has no list-typed loss_nodes/absent_files")
    return {"usable": True,
            "reason": f"recorded by the durable event of {raw.get('round_id')}",
            "round_id": str(raw.get("round_id") or ""),
            "loss_nodes": sorted({str(n) for n in nodes}),
            "absent_files": sorted({str(f) for f in files})}


def write_floor(state_dir: Path | str, *, round_id: str, loss_nodes, absent_files,
                reason: str) -> dict:
    """Write the floor and hand back what a reader would now see.

    Atomic (`os.replace`) because the rung that reads it may start while another gate is
    still writing, and the read-back through `load_floor` is the point: the caller gets
    the store as the NEXT reader will see it, not as the argument list it passed.
    """
    path = floor_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"schema": FLOOR_SCHEMA, "round_id": round_id,
               "reason": reason,
               "loss_nodes": sorted({str(n) for n in loss_nodes}),
               "absent_files": sorted({str(f) for f in absent_files})}
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return load_floor(state_dir)


def tests_rows_by_round(rows) -> dict[str, dict]:
    """The newest `rung=tests` durable row each round wrote, keyed by round id.

    The event is the only place a round's loss set and its retirement record outlive
    `gate.json`, so the floor is rebuilt from it and from nothing else. A row with no
    `round_id` is skipped: a floor cannot name the round that recorded it, and a floor
    that cannot say who wrote it is not one a later reader can audit.
    """
    out: dict[str, dict] = {}
    for row in rows or ():
        if row.get("rung") != "tests" or not row.get("round_id"):
            continue
        if row.get("partial"):
            # The delta arm's own mark, rejected here rather than only by the
            # `unevaluated` status it usually also carries: a delta run graded the round's
            # OWN files, so the predating tests it did not report are outside the run
            # rather than absent from the suite, and a floor seeded from one would forbid
            # whatever happened not to be in that round's diff.
            continue
        out[str(row["round_id"])] = row              # later rows win: the newest reading
    return out


def landed_round_ids(rows) -> list[str]:
    """Rounds whose promotion SETTLED and was not rolled back, newest first.

    The one thing the floor advances on. A `promoted` row is not enough on its own: a
    landing under observation can still come back off `main`, and a reverted round's
    retirement record would loosen the floor for holes its change no longer makes.
    `settled` names a commit, so the join back to a round id is that commit's `promoted`
    row, and a commit any rollback row names is dropped.
    """
    commit_round: dict[str, str] = {}
    rolled_back: set[str] = set()
    order: list[str] = []
    for row in rows or ():
        event, commit = row.get("event"), row.get("commit")
        if not commit:
            continue
        commit = str(commit)
        if event == "promoted" and row.get("round_id"):
            commit_round[commit] = str(row["round_id"])
        elif event == "settled":
            order.append(commit)
        elif event in ROLLBACK_EVENTS:
            rolled_back.add(commit)
    out: list[str] = []
    for commit in order:
        rid = commit_round.get(commit)
        if rid and commit not in rolled_back and rid not in out:
            out.append(rid)
    out.reverse()                    # the ledger is append-only: oldest first -> newest
    return out


def loss_set_of(row) -> tuple[list[str], list[str]] | None:
    """The (unexercised nodes, absent files) a `rung=tests` row recorded, or None.

    None is the shape of a row that took no figures at all: a delta-only run, a rung
    whose junit report could not be read, or a promotion made before this instrument
    existed. A floor is never built from one — a missing list read as `[]` would seed a
    floor that forbids nothing, which is the failure mode this whole section exists to
    close.

    The set is the UNION of the two hole lists a row carries (#4711), and that union is
    the whole point of publishing both. `predating_unexercised_nodes` holds only holes the
    seeding round could see; a node its own diff quarantined and then skipped is in
    `predating_quarantined_unexercised_nodes` instead. Seed from the first list alone and
    the floor is missing every hole the seed round hid — and because the floor only ever
    SHRINKS, a hole left out at seed time can never be added back, so the first later
    round that reports it honestly is refused for it with no route to forgiveness. That is
    the trap #4711 was filed from, one level up from the floor: the baseline hid the hole,
    the next round paid for it.

    A row from before #4711 carries no quarantine lists at all, and `None` is the honest
    reading of it: seeding from such a row would freeze the holes it hid into a floor that
    forbids them, which is the same unforgivable direction as the false-zero seed above,
    just pointed the other way. The rung falls back to the differential for those rounds,
    and the differential has its own term for a hole the baseline never exercised.
    """
    if not isinstance(row, dict) or row.get("predating_status") not in (CLEAN, LOSSES):
        return None
    for flag in ("predating_unexercised_truncated", "predating_absent_truncated",
                 "predating_quarantined_unexercised_truncated",
                 "predating_quarantined_absent_truncated"):
        if row.get(flag):
            # A truncated list cannot support a subset test, and here it cannot support a
            # SEED either: the ids that did not fit would read as holes no round has.
            return None
    nodes, files = (row.get("predating_unexercised_nodes"),
                    row.get("predating_absent_files"))
    hidden_nodes, hidden_files = (row.get("predating_quarantined_unexercised_nodes"),
                                 row.get("predating_quarantined_absent_files"))
    if not isinstance(nodes, list) or not isinstance(files, list):
        return None
    if not isinstance(hidden_nodes, list) or not isinstance(hidden_files, list):
        return None
    return (sorted({str(n) for n in nodes} | {str(n) for n in hidden_nodes}),
            sorted({str(f) for f in files} | {str(f) for f in hidden_files}))


#: The reasons a retired record may carry, keyed by the observation that earns it. A
#: reason a round could type by hand is not on this list; the rung writes these.
RETIRE_PASSED = "ran and passed in this run"
RETIRE_QUARANTINED = ("is in this round's diff, so its nodes are quarantined and no "
                      "longer predating evidence")
RETIRE_PRODUCED = "produced nodes in this run"


def retirements(evidence: dict, floor: dict) -> list[dict]:
    """Floor records this run legitimately leaves behind, each with its reason.

    A floor record that stops being true is only news if the run can say WHY. For a NODE
    exactly one observation earns it: the forbidden node RAN AND PASSED. Everything else
    keeps the ban — a node that merely vanished from the report, one that went RED, and,
    since #4742, one the run watched SKIP. The records ride the durable event, so the
    advance stays auditable against a round whose `gate.json` is long gone.

    **Why the node leg has no quarantine arm (#4742).** #4678 retired a floor node whose
    own file was in the round's diff, on the theory that such a node is "no longer
    predating evidence". That is true of the round's COUNT and false of the floor's
    MEMORY: quarantine is exactly what hides a skipped node from `unexercised_nodes` (the
    lineage loop sets a touched file aside before that list is built), so the three tests
    that used to earn the record — not unexercised, not failed, my file was touched — were
    satisfied by a node the run had seen SKIP. `tests/test_eval_ceiling_fields.py` carries
    four nodes skipped by a LANDED commit whose reason names `LLOYD_CI`, which nothing on
    this box sets; the round that edited that file (SM_20261130_093914) retired them, the
    floor went 37 → 33, and every round based on that commit has been refused at the
    `tests` rung for its own permanent skips ever since — `predating_new_unexercised_total:
    4`, `predating_inherited_skips: 0`. A hole a round did not dig is a hole the floor
    keeps, and `quarantined_unexercised_nodes` is where the run says it saw one.

    The FILE leg keeps its quarantine arm, deliberately and asymmetrically: an absent test
    file never reappears in a successor's loss list (`_loss_files` needs a predating node
    to carry it), so the floor is that file's only record and a round that edited it is
    the only witness that ever speaks for it (#4678 clause 3).
    """
    if not floor.get("usable"):
        return []
    touched = set(evidence.get("touched_files") or ())
    watched = evidence.get("watched") or {}
    unexercised = set(evidence.get("unexercised_nodes") or ())
    hidden = set(evidence.get("quarantined_unexercised_nodes") or ())
    absent = set(evidence.get("absent_files") or ())
    out: list[dict] = []
    for node in floor.get("loss_nodes") or ():
        # `hidden` is belt-and-braces beside the `watched` test, and earns its place only
        # for a caller that hands in evidence assembled without `watch`: the rung always
        # passes it, so `watched.get(node) != "passed"` is what refuses in practice.
        if node in unexercised or node in hidden or watched.get(node) != "passed":
            continue                      # not observed running green: the ban stands
        out.append({"kind": "node", "id": node, "reason": RETIRE_PASSED})
    for path in floor.get("absent_files") or ():
        if path in absent:
            continue                       # still produces no node: the ban stands
        if path in touched:
            out.append({"kind": "file", "id": path,
                        "reason": f"{path} {RETIRE_QUARANTINED}"})
        elif watched.get(path) == "seen":
            out.append({"kind": "file", "id": path, "reason": RETIRE_PRODUCED})
    return out


def apply_retirement(floor: dict, records) -> tuple[dict, list[dict]]:
    """One landed round's retirement record against the floor.

    Returns the two sets and the records that actually changed them. A record naming no
    reason, or naming a record the floor does not hold, is skipped rather than trusted —
    which is what makes replaying the same landed round twice a no-op instead of a way
    to widen the floor by writing the same retirement into a longer history.

    A NODE record retired on quarantine grounds is skipped on the same footing (#4742),
    and it is guarded here as well as at the minting site because this is the second write
    surface: `reconcile` replays `predating_retired_nodes` of every landed round NEWER than
    the floor's own, so every quarantine record the ledger already holds stays live and
    re-poisons any floor whose `round_id` rotates out from under it. Guarding only
    `retirements` would fix the next round and leave the store wrong forever. The FILE leg
    is untouched — its quarantine arm is the only witness an absent file ever has.
    """
    nodes, files = set(floor["loss_nodes"]), set(floor["absent_files"])
    applied: list[dict] = []
    for rec in records or ():
        if not isinstance(rec, dict) or not rec.get("reason"):
            continue
        ident = str(rec.get("id") or "")
        if rec.get("kind") == "node" and RETIRE_QUARANTINED in str(rec.get("reason")):
            continue                       # a hole, not a retirement: see `retirements`
        if rec.get("kind") == "node" and ident in nodes:
            nodes.discard(ident)
            applied.append(rec)
        elif rec.get("kind") == "file" and ident in files:
            files.discard(ident)
            applied.append(rec)
    return {"loss_nodes": sorted(nodes), "absent_files": sorted(files)}, applied


def quarantine_poison(by_round: dict, landed) -> dict[str, str]:
    """Nodes a landed round retired from the floor while its own row says they ran not.

    ``{node_id: the round that retired it}``, oldest landed round first, for records whose
    reason is the node quarantine reason AND which that same round published in
    ``predating_quarantined_unexercised_nodes`` — its own words that the node did not run.
    A row that later retires the node with a different reason settles it: by then somebody
    has observed the node running green, and the heal must not drag it back.

    This exists because the floor's only direction is DOWN. #4742 stops `retirements`
    minting the record and `apply_retirement` honouring it, but the ledger is append-only
    and already holds every record the old code wrote, so a repair that only stopped the
    minting would leave the poisoned floor standing until a human edited it. The round
    that poisoned it also recorded the holes, one key away from the retirement that hid
    them: the two lines are in the same row, and `reconcile` reads both.
    """
    poison: dict[str, str] = {}
    settled: set[str] = set()
    for rid in reversed(list(landed or ())):        # landed is newest first: replay oldest
        row = by_round.get(rid) or {}
        if not row or row.get("ok") is False or row.get("partial"):
            continue
        if row.get("predating_status") not in (CLEAN, LOSSES):
            continue                                # `unevaluated` cannot indict anything
        retired = row.get("predating_retired_nodes")
        if not isinstance(retired, list) or not retired:
            continue
        if row.get("predating_quarantined_unexercised_truncated"):
            continue                    # a capped list cannot prove a node was in it
        hidden = row.get("predating_quarantined_unexercised_nodes")
        hidden_set = {str(h) for h in hidden} if isinstance(hidden, list) else set()
        for rec in retired:
            if not isinstance(rec, dict) or rec.get("kind") != "node":
                continue
            ident = str(rec.get("id") or "")
            if not ident:
                continue
            if RETIRE_QUARANTINED in str(rec.get("reason") or ""):
                if ident in hidden_set:
                    poison[ident] = rid
            else:
                settled.add(ident)
                poison.pop(ident, None)
    return {n: r for n, r in poison.items() if n not in settled}


def reconcile(state_dir: Path | str, rows) -> dict:
    """Bring the floor file up to date from landed rounds, then read it back.

    The `tests` rung calls this before it judges anything, so nobody maintains the store
    by hand and nothing but a settled promotion moves it. Two writes are possible here
    and nothing else:

    * **Seed** — no usable floor on record. It is written from the newest LANDED round
      whose durable event carries a complete loss set. A green run that never landed
      cannot seed it, and neither can a row with no figures on it.
    * **Advance** — retirements from every landed round newer than the one that last
      wrote the floor, applied oldest first, each skipped unless it changes a set.

    A third move is possible and is the only one that goes UP (#4742): **heal**. A node a
    landed round retired on quarantine grounds while its own row recorded it as
    unexercised was never a retirement, and `quarantine_poison` names it from the same row
    the damage came in. The floor's `round_id` is KEPT, not advanced — `reconcile` replays
    the retirements of every landed round newer than the floor's, so moving the id back
    would replay every retirement on record and moving it forward would replay none of
    them and freeze whatever else the ledger holds. Seeding cannot need the heal:
    `loss_set_of` already unions the quarantined hole list into the seed.

    Between those, the floor is returned exactly as recorded, and the rung's subset test
    runs against it.
    """
    by_round = tests_rows_by_round(rows)
    landed = landed_round_ids(rows)                 # newest first
    floor = load_floor(state_dir)
    if not floor["usable"]:
        for rid in landed:
            loss = loss_set_of(by_round.get(rid))
            if loss is None:
                continue
            return write_floor(
                state_dir, round_id=rid, loss_nodes=loss[0], absent_files=loss[1],
                reason=f"seeded from the durable event of {rid}, which was promoted "
                       "and settled")
        return floor
    if floor["round_id"] in landed:
        newer = landed[:landed.index(floor["round_id"])]
    else:
        # The floor's own round is not on the landed list — a rotated-out ledger, or a
        # landing older than the file. Every retirement on record is replayed; each is
        # idempotent, because a node already retired is simply not in the set.
        newer = landed
    for rid in reversed(newer):                     # retire in the order they landed
        records = by_round.get(rid, {}).get("predating_retired_nodes")
        if not isinstance(records, list) or not records:
            continue
        nxt, applied = apply_retirement(floor, records)
        if not applied:
            continue
        floor = write_floor(state_dir, round_id=rid,
                            loss_nodes=nxt["loss_nodes"],
                            absent_files=nxt["absent_files"],
                            reason=f"advanced by {len(applied)} retirement record(s) "
                                   f"of {rid}, which was promoted and settled")
        if not floor["usable"]:
            break
    if floor["usable"]:
        poison = quarantine_poison(by_round, landed)
        held = set(floor["loss_nodes"])
        missing = sorted(n for n in poison if n not in held)
        if missing:
            src = sorted({poison[n] for n in missing})
            floor = write_floor(
                state_dir, round_id=floor["round_id"],
                loss_nodes=list(floor["loss_nodes"]) + missing,
                absent_files=floor["absent_files"],
                reason=f"re-admitted {len(missing)} node(s) retired on quarantine grounds "
                       f"by {', '.join(src)}, whose own row records them as unexercised "
                       "(#4742); the floor's round_id is kept so the replay above does "
                       "not restart")
    return floor


__all__ = ["predating_evidence", "summary_line", "to_event",
           "load_floor", "write_floor", "floor_path", "reconcile", "retirements",
           "apply_retirement", "quarantine_poison", "landed_round_ids", "loss_set_of",
           "tests_rows_by_round",
           "FLOOR_FILENAME", "FLOOR_SCHEMA", "MAX_RETIREMENTS",
           "CLEAN", "LOSSES", "UNEVALUATED"]
