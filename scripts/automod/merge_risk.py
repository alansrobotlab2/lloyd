"""#4834 step 1: score a round's merge risk on three axes the gate does not act on.

From the AI Engineer talk "Should This Merge?" (Itamar Friedman, Qodo, 2026-12-04):
merge risk is three signals that stay separate — code-graph reach, how hard the diff is
to reason about, and what a bad landing costs — because one averaged number can be
neither actioned nor explained. This module computes all three and nothing else. It has
two call sites, both observe-only:

* `scripts/automod/round.py::start`, which records the result on the `round_start`
  ledger event, where a fresh round's empty diff gives all three axes as `unknown` and a
  resumed round's gives real values; and
* the `preflight` rung's own `data`, which already holds the path buckets this module's
  `damage` axis reads instead of re-deriving, and where a round has a real diff to score.
  The rung's `ok`, `detail`, ladder position and seconds are untouched; only its recorded
  `data` grows a key.

Step 1 promises no more than that recording:

* no rung reads a score, so no verdict, order, number or cost changes;
* the scorer cannot refuse a round. :func:`event_at` has no failure path that raises — an
  instrument that can stop a round is a fourth gate rung wearing a label, which step 1
  explicitly is not;
* it asks no model. That ban is clause 5's argument turned on the estimator itself: a
  session that wrote the change is biased toward landing it, so the scorer's own imports
  are part of its contract, and
  ``tests/test_automod_merge_risk.py::test_complexity_is_the_same_twice_and_its_module_calls_no_model``
  reads them off the AST of this file rather than trusting this sentence;
* step 3 falsifies the axes — they must separate the rounds refused at a behavior rung
  from the rounds that were not — before any lane, tier or cost change is proposed, and
  step 4's lane needs its own explicit arm in `config.yaml`, which is a hand edit on a
  fenced block and not a round.

What the axes are, and which shipped instrument each one reuses:

``blast_radius``
    Reverse reach over the import graph, two depths, as two numbers. Depth counts exclude
    the round's own changed files and are split so that test-only reach is visible
    without being counted as production reach — #3038's rule that the count reading as a
    defect and the count reading as a measurement are different numbers, because ~650 of
    930 test files reach the modules this loop edits most
    (`scripts/automod/affected_tests.py:28-31`) and one figure covering both would put
    nearly every round in the top bin and teach nobody anything.

    The unit is a symbol, not a file: every `def`-headed unit whose AST moved, keyed the
    way `agent_mcp/_edit_diagnostics.py::_interface_symbols` keys its own fingerprint
    delta — module-level names, one level of `Class.method`, one level of `outer.inner`.
    The keying is mirrored, not imported, and the *rule* is deliberately not the shipped
    `changed_symbols`: that one compares an interface fingerprint, because the pyright
    rung's callers re-resolve interfaces anyway, while a risk axis must count a body edit
    as a change — the caller executes the body. A body-only edit therefore moves this
    axis and not that one, and the difference is the point rather than an oversight.

    A diff that moves no python symbol falls back to a changed-path count and names which
    of the two it is in `basis`, because a code-graph reach and a file count are not the
    same quantity and a reader must never be able to confuse them — the item's own risk
    (d).

``complexity``
    Changed `.py` functions whose control-flow shape moved — branch-statement count or
    maximum nesting depth — measured from one AST walk of base and head, plus one boolean
    for a concurrency/async/ordering-sensitive module. Not size: a 300-line rename moves
    zero shapes and four lines of `try` nested in a `for` inside a `while` moves two,
    which is the distinction Friedman insists on ("complexity is not size") and the reason
    an AI reviewer degrades on high-complexity diffs the way a human does.

``damage``
    The worst path class the diff touches, read off `scripts/automod/spec.py::check_scope`
    — the same call the `preflight` rung makes, never a second classifier, because two
    answers to "which fence is this path behind" is how a round ends up with the
    flattering one. This module's only contribution is the ordering, which is the
    ladder's own (`denied` > `protected` > `config_value` > `allowed`), and the fact that
    the answer is now written down: preflight has been computing these buckets and
    discarding them.

    The path axis stays independent of the graph axis on purpose. An import-graph sweep,
    like the AST call graph in `agent_mcp/code_graph.py`, is blind across process seams —
    HTTP route strings, MCP tool names, config keys, file paths — and that blind spot is
    precisely the config-surface class that cost thirteen stalled items
    (`scripts/automod/spec.py:43-49`). Multiplying the path class into a graph number
    would hide it; keeping them apart is what lets the pair read "reach is low, and a
    denied path is in the diff".

An axis that cannot be computed is the literal string ``"unknown"`` and bands as ``high``
— never absent, never zero (clause 4). Zero is a measurement: a file no other file
imports has blast radius 0. A distribution cannot tell a flattering absence from an
honest zero unless the honest one has its own word.

Scope, stated as an existence claim so it can be re-checked: a symbol-to-symbol call
graph exists (`agent_mcp/code_graph.py`), but the shipped *reverse* importer discovery is
file-granular (`scripts/automod/typecheck.py::caller_files`), so the depth counts here
are import-scope — every file that imports a changed module, whether or not it reaches the
changed symbol. That is wider than a symbol-level reach and narrower than runtime
reachability, and `basis_reverse` names it `import_reach` so nobody later reads the number
as the narrower claim.
"""

from __future__ import annotations

import ast
import keyword
import subprocess
from pathlib import Path

from scripts.automod import spec
from scripts.automod.typecheck import imported_names

#: The one value an axis takes when it cannot be computed. Clause 4's literal.
UNKNOWN = "unknown"

#: The three axis names, in publication order. Never averaged: the whole argument for
#: three numbers is that one number cannot be actioned or explained.
AXES = ("blast_radius", "complexity", "damage")

#: The gate's severity order over path classes — the ladder refuses `denied`, drills on
#: `protected` and `config_value`, and waves `allowed` through — read as a risk ranking,
#: highest first. The order is the ladder's; the buckets are check_scope's.
DAMAGE_ORDER = ("denied", "protected", "config_value", "allowed")

#: `allowed` is the only low-damage bucket. `config_value` bands medium and not low
#: because its own drill fires on a value change alone: the fence exists because
#: `config.yaml` edits have stalled thirteen rounds (spec.py:43-49), and an axis that
#: called that low would be arguing with the ladder it describes.
DAMAGE_BANDS = {"denied": "high", "protected": "high", "config_value": "medium",
                "allowed": "low"}

#: Files whose reach is reported beside the depth counts instead of inside them.
#: `tests/` and `eval/` are consumers, and a change to `scripts/automod/sweep.py`,
#: `autotriage.py` or `app/harness/loop.py` reaches about 650 of 930 test files
#: (`scripts/automod/affected_tests.py:28-31`), so a depth count that swallowed them
#: would be near-constant, and a near-constant axis separates nothing.
NON_PRODUCTION_PREFIXES = ("tests/", "eval/")

#: A file is concurrency/async/ordering-sensitive when it imports one of these. A name
#: match on the import, not a data-flow analysis: the axis asks "would reading this diff
#: be enough", and code that awaits, locks, forks or schedules is the code where the
#: answer is no, because the ordering that decides correctness is not the order the lines
#: appear in.
#:
#: Deliberately narrower than "touches the operating system": nearly every file here
#: imports `os` or `time`, and a flag that is always true carries no information and
#: teaches the reader to ignore it.
CONCURRENCY_ROOTS = frozenset({
    "asyncio", "threading", "concurrent", "multiprocessing", "queue", "selectors",
    "anyio", "trio", "aiohttp", "httpx", "signal", "contextvars",
})

#: The same rule applied to the module's own path, because a file whose job is ordering is
#: ordering-sensitive whether or not it says so in an import line. Matched as whole
#: underscore-delimited tokens of a path component, so `serial_rerun.py` matches and
#: `general.py` or `scripts/` does not.
CONCURRENCY_TOKENS = frozenset({
    "lock", "locks", "queue", "queues", "async", "asyncio", "concurrent", "parallel",
    "serial", "order", "ordering", "sched", "scheduler", "worker", "workers", "race",
    "atomic", "supervisor", "spawn",
})

#: Statements that add a branch or a nesting level to a function's control flow. `try` and
#: `with` count: an exception path and a cleanup path are both control flow a reader has
#: to hold, which is the same reason `if` counts. Comprehensions are reached through
#: `ast.comprehension`, so an `if` inside one is not free.
BRANCH_NODES = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.With,
                ast.AsyncWith, ast.Match, ast.IfExp, ast.comprehension)

#: Candidate files parsed per reach sweep, after the import-line narrowing. A cost cap,
#: not a correctness one, and a published one: the widest round in this repo's history
#: narrows to a few hundred candidates on the import-statement pattern, and a sweep that
#: ever reaches this number publishes `depth1_capped` / `depth2_capped` rather than
#: letting a lower bound read as a complete count.
PARSE_CAP = 1000

#: The marker `score` uses for "the head side of the diff is the working tree", which is
#: the only head a round has before its first commit.
WORKTREE = "WORKTREE"


def _git(root: Path, *args: str) -> tuple[int, str]:
    """`git` in `root`, never raising: (returncode, stdout)."""
    try:
        r = subprocess.run(["git", *args], cwd=str(root),
                           capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return 1, ""
    return r.returncode, r.stdout


def base_blob(root: Path, rev: str, rel: str) -> str | None:
    """`rel` as of `rev`, or None if it is absent or unreadable there."""
    code, text = _git(root, "show", f"{rev}:{rel}")
    return text if code == 0 else None


def head_blob(root: Path, rel: str, head: str = WORKTREE) -> str | None:
    """`rel` on the head side: the working tree by default, or `head` as a rev.

    The default is the working tree because that is the only head a round has when it
    opens, and because reading this side is what the reach sweep does once per candidate
    file — a filesystem read costs 0.12 s for all 1,582 candidates where one `git show`
    per file would cost tens of seconds.
    """
    if head == WORKTREE:
        try:
            return (root / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
    return base_blob(root, head, rel)


def _parses(source: str) -> ast.Module | None:
    try:
        return ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None


def module_of(rel: str) -> str:
    """`scripts/automod/gate.py` -> `scripts.automod.gate`."""
    stem = rel[:-3] if rel.endswith(".py") else rel
    return stem.replace("/", ".").replace("__init__", "")


def in_fork(rel: str) -> bool:
    """Whether a tracked path lives under a nested clone, which is not this tree.

    `.claude/` is a second checkout on this machine (#3368) and the shipped `tracked_py`
    already refuses to name it; the exclusion is repeated here because this sweep narrows
    its own candidates and must not quietly widen past what the shipped enumeration
    counts.
    """
    return rel.split("/", 1)[0] == ".claude"


def _importable(module: str) -> bool:
    """Whether any python file could name this module in an import statement.

    A component with a dash or a leading digit — `backfill-session-markdown`,
    `2026_report` — is not an identifier, so no file can import a module named that and
    its true reverse reach is zero. That is a measurement, published as a count, and not
    the `unknown` clause 4 reserves for what cannot be known. A keyword component
    (`from x import if`) is refused for the same reason.
    """
    return bool(module) and all(
        part.isidentifier() and not keyword.iskeyword(part)
        for part in module.split("."))


def named_modules(source, importer_path: str) -> set[str]:
    """Every module path the imports in `source` name, member pairs included.

    `source` is the file's text or its already-parsed tree — the sweep parses once and
    asks this repeatedly, so the second form is not a convenience.

    The shipped resolver, `scripts.automod.typecheck.imported_names`, is called for every
    statement that needs its power: a relative import, whose level has to be resolved
    against the importer's own package, is the one thing shipped code already resolves
    here and this does not reimplement it. An absolute statement needs no resolution at
    all — `import a.b.c` names `a.b.c` and its prefix, `from a.b import d` names `a.b` and
    `a.b.d` — so those names are formed here rather than through the resolver's
    per-statement filesystem probe, which is what makes this function affordable over a
    candidate set in the hundreds: 10.1 s per sweep when every statement probes the
    filesystem, and a small fraction of that when only the relative ones do.

    The member pair is formed here for both kinds because `imported_names` drops it —
    correct for the pyright rung, whose run resolves interfaces anyway, and lossy for a
    *count*: `from scripts.automod import gate` names `scripts.automod.gate`, which is the
    edge this axis must not lose. Over-naming can only widen a reach, and every name is
    matched against modules the diff actually changed, so it can never narrow one.
    """
    tree = source if isinstance(source, ast.AST) else _parses(source)
    if tree is None:
        return set()
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                out.add(a.name)
                head, _, _leaf = a.name.rpartition(".")
                if head:
                    out.add(head)
        elif isinstance(node, ast.ImportFrom):
            bases = (imported_names(node, importer_path) if node.level
                     else ({node.module} if node.module else set()))
            out |= {b for b in bases if b}
            for a in node.names:
                if a.name != "*":
                    out |= {f"{b}.{a.name}" for b in bases if b}
    return out


def names_an_importer(named: set[str], targets: set[str]) -> bool:
    """Whether the names one file imports reach any target module.

    Two directions, both necessary, both inherited from the shipped `in_targets` in
    `scripts/automod/typecheck.py`:

    * a name that contains a target — `scripts.automod.gate` starts with
      `scripts.automod`, so a file that imported the package and reaches into the changed
      module is a consumer of it;
    * a name that is a member of a target — a file naming `scripts.automod.gate` when the
      target is that very module.

    This over-counts by design. An axis that under-counts reach is the flattering kind,
    and every name is matched only against modules the diff actually changed.
    """
    for name in named:
        for target in targets:
            if name.startswith(target + ".") or target in name:
                return True
    return False


def import_line_pattern(needles: list[str]) -> str:
    """A `git grep -E` pattern matching an import statement that could bind a needle.

    The shape comes from `scripts/automod/typecheck.py::caller_files`, the pyright rung's
    own caller discovery — an import statement containing the token on a word boundary —
    because two instruments deciding separately what an importer is would disagree, and
    the disagreement would be invisible.

    Two widenings, because an axis that quietly loses an edge is worse than one that
    counts an extra one:

    * the statement need not start its line: `foo(); import x` and an `import x` inside a
      function body are legal python, and this repo writes deferred imports, so the
      pattern searches the line rather than anchoring at `^`;
    * a parenthesized import head (`from x import (`) is matched whole, so the candidate
      set includes every file whose continuation lines the pattern cannot otherwise see —
      99 files here have one, against 1,706 tracked, and the arm buys completeness for the
      multi-line form at that price.
    """
    words = "|".join(sorted({n for n in needles if n}))
    return (rf"(from|import)[^\n]*\b({words})\b"
            r"|(from|import)[^\n]*\($")


def _reverse_files(root: Path, targets: set[str], exclude: set[str], cache: dict,
                   head: str) -> tuple[list[str], int, bool, int]:
    """Tracked files outside `exclude` that import a module in `targets`.

    Two stages, each honest about which way it errs. Stage 1 is one `git grep -l -E` with
    the shipped import-statement pattern (see :func:`import_line_pattern`): a textual
    check, so it can only over-narrow, which is the only direction a prefilter is allowed
    to err. Stage 2 parses each candidate and resolves its imports for real; that answer
    is the only one that counts an edge.

    The prefilter is `git grep` rather than a python `in` over each file (what
    `scripts/automod/typecheck.py::caller_files` does) because that loop reads every
    tracked file one at a time through the git object database, and this sweep runs over
    the tracked set twice per round: on this tree per-file reads cost 15 s and one
    `git grep` pass costs 0.04 s.

    Returns (paths, unreadable_candidates, capped, ungreppable_targets). A tracked
    candidate with no readable head image is counted, not silently dropped: a reach number
    that quietly lost files would be the flattering kind.
    """
    importable = sorted({m for m in targets if _importable(m)})
    ungreppable = len(targets) - len(importable)
    needles = sorted({m.rsplit(".", 1)[-1] for m in importable})
    if not needles:
        # Every target is un-importable by syntax, so the true reach is zero and there is
        # nothing to search for. Not an unknown: a module no file can name in an import
        # statement has no importers, which is why the count is published rather than the
        # axis given up on.
        return [], 0, False, ungreppable
    args = ["grep", "-l", "-E", "--no-color", "-e", import_line_pattern(needles)]
    prefix = ""
    if head != WORKTREE:
        # `git grep <rev>` searches that snapshot and prefixes each hit with `<rev>:`; with
        # no rev it searches the working tree, which is the round's head.
        args.append(head)
        prefix = head + ":"
    args += ["--", "*.py"]
    code, out = _git(root, *args)
    if code not in (0, 1):  # 1 is "no matches", which is a real answer
        raise RuntimeError(f"git grep over the tracked set failed (rc={code})")
    cands = {ln.strip()[len(prefix):] for ln in out.splitlines()
             if ln.strip().endswith(".py")}
    ordered = sorted(cands - exclude - {p for p in cands if in_fork(p)})
    found: list[str] = []
    unreadable = 0
    for rel in ordered[:PARSE_CAP]:
        if rel not in cache:
            text = head_blob(root, rel, head)
            # (parsed tree or None, readable or not) — the two sweeps ask about overlapping
            # candidates and a parse of this repo's whole tracked tree costs 7.8 s, so the
            # memo is not a nicety.
            cache[rel] = (None if text is None else _parses(text), text is not None)
        tree, readable = cache[rel]
        if not readable:
            unreadable += 1
            continue
        if tree is not None and names_an_importer(named_modules(tree, rel), targets):
            found.append(rel)
    return sorted(found), unreadable, len(ordered) > PARSE_CAP, ungreppable


def _units(source: str) -> dict[str, dict] | None:
    """Every `def`-headed unit in `source`, keyed by qualname, three ways.

    Each entry carries `"dump"` (the node's full AST, so a body edit moves it),
    `"branches"` and `"nesting"` (its control shape, so a body edit that preserves the
    shape does NOT move them). Two axes ask two different questions about the same set of
    functions — how far the change reaches, and how much harder it is to read — and one
    walk that answers both is what keeps them from drifting apart about which functions a
    round moved at all.

    The key space is module-level names, one level of `Class.method`, and one level of
    `outer.inner`, which is the space
    `agent_mcp/_edit_diagnostics.py::_interface_symbols` uses for its own fingerprint
    delta: a second keying of the same question would leave the graph axis and this one
    disagreeing about which symbols a diff touched. Methods are units of their own for the
    reason that file gives — one method edit must not report every importer of the class as
    if the class had changed.
    """
    tree = _parses(source)
    if tree is None:
        return None
    out: dict[str, dict] = {}

    def walk(node: ast.AST, prefix: str) -> None:
        for child in getattr(node, "body", []):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                branches, nesting = _measure(child)
                out[f"{prefix}{child.name}"] = {
                    "dump": _ast_dump(child), "branches": branches, "nesting": nesting}
                walk(child, f"{prefix}{child.name}.")
            elif isinstance(child, ast.ClassDef):
                walk(child, f"{prefix}{child.name}.")

    walk(tree, "")
    return out


def _ast_dump(node: ast.AST) -> str:
    try:
        return ast.dump(node)
    except Exception:  # noqa: BLE001 — an undumpable node is a name, not a crash
        return f"<undumpable {type(node).__name__}>"


def _measure(fn: ast.AST) -> tuple[int, int]:
    """(branch_count, max_nesting) for `fn`, in one traversal of its own body.

    One pass matters: measuring each unit with a fresh `ast.walk` makes a file with 30
    functions cost 30 traversals of that file, which is most of this axis's runtime.
    Nested `def`s and lambdas are units of their own — the outer walk in `_units` reaches
    them separately — so this descent stops at them, which is also why the total work is
    one pass over a file rather than one pass per unit.

    Comprehensions count as branches, through `BRANCH_NODES`: an `if` inside a
    comprehension is control flow a reader has to hold, which is the same reason an `if`
    counts.
    """
    def walk(node: ast.AST, depth: int) -> tuple[int, int]:
        here = isinstance(node, BRANCH_NODES)
        branches = 1 if here else 0
        deepest = depth if here else depth - 1
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                continue
            b, d = walk(child, depth + 1 if here else depth)
            branches += b
            deepest = max(deepest, d)
        return branches, deepest

    total, deepest = 0, 0
    for child in ast.iter_child_nodes(fn):
        b, d = walk(child, 0)
        total += b
        deepest = max(deepest, d)
    return total, deepest


def _shape(unit: dict | None) -> tuple:
    """The two numbers the complexity axis compares, and only those.

    Passing the whole unit would make every body edit a complexity edit. The axis is the
    shape of the control flow, so the dump is dropped here, and the blast-radius axis —
    which wants the dump and drops these — is the other half.
    """
    if not unit:
        return ()
    return (unit["branches"], unit["nesting"])


def _concurrency_sensitive(tree: ast.Module, rel: str) -> bool:
    """The one boolean clause 3 asks for, by path token, import root, or syntax."""
    if any(tok in CONCURRENCY_TOKENS
           for part in Path(rel).parts for tok in part.lower().split("_")):
        return True
    for nm in named_modules(tree, rel):
        if nm.split(".", 1)[0] in CONCURRENCY_ROOTS:
            return True
    for node in ast.walk(tree):
        if isinstance(node, (ast.AsyncFunctionDef, ast.AsyncFor, ast.AsyncWith,
                             ast.Await)):
            return True
    return False


def _touched_units(base_src: str | None, head_src: str) -> list[str]:
    """The keys of the `def`-headed units whose AST differs between the two sides."""
    head_units = _units(head_src) or {}
    base_units = (_units(base_src) if base_src is not None else {}) or {}
    return sorted(k for k in set(head_units) | set(base_units)
                  if head_units.get(k, {}).get("dump")
                  != base_units.get(k, {}).get("dump"))


def blast_radius(root: Path, base: str, changed: list[str], changed_py: list[str],
                 *, head: str = WORKTREE) -> tuple[dict | str, list[str]]:
    """Depth-1 and depth-2 reverse import reach over the diff's changed symbols.

    Falls back to a changed-path count — with `basis` naming which of the two it is — when
    the diff moves no python symbol, so a docs-only round still has a number and a reader
    can see that the number is not a code-graph count.

    Uncomputable is the literal `unknown`, never an empty dict and never a zero: a graph
    that cannot answer has not answered "none".
    """
    reasons: list[str] = []
    symbols: dict[str, list[str]] = {}
    for rel in changed_py:
        head_src = head_blob(root, rel, head)
        if head_src is None:
            reasons.append(f"{rel}: no head image to read")
            return UNKNOWN, reasons
        if _units(head_src) is None:
            reasons.append(f"{rel}: head does not parse")
            return UNKNOWN, reasons
        base_src = base_blob(root, base, rel)
        if base_src is not None and _units(base_src) is None:
            reasons.append(f"{rel}: base does not parse")
            return UNKNOWN, reasons
        touched = _touched_units(base_src, head_src)
        if touched:
            symbols[module_of(rel)] = touched
    if not symbols:
        return {"basis": "paths", "paths": len(changed)}, reasons

    targets = {m for m in symbols if _importable(m)}
    not_importable = len(symbols) - len(targets)
    cache: dict = {}
    try:
        changed_set = set(changed)
        depth1, unread1, cap1, ungrepp1 = _reverse_files(
            root, targets, changed_set, cache, head)
        inner1 = [p for p in depth1 if not p.startswith(NON_PRODUCTION_PREFIXES)]
        depth2, unread2, cap2, ungrepp2 = _reverse_files(
            root, {module_of(p) for p in inner1}, changed_set | set(depth1), cache, head)
    except Exception as exc:  # noqa: BLE001 — unreadable graph is unknown, never 0
        reasons.append(f"import graph unreadable: {type(exc).__name__}: {exc}")
        return UNKNOWN, reasons
    inner2 = [p for p in depth2 if not p.startswith(NON_PRODUCTION_PREFIXES)]
    out: dict = {"basis": "symbols", "basis_reverse": "import_reach",
                 "symbols": sum(len(v) for v in symbols.values()),
                 "modules": len(symbols),
                 "depth1": len(inner1), "depth2": len(inner2),
                 "consumers_tests": (len(depth1) - len(inner1))
                 + (len(depth2) - len(inner2))}
    unread = unread1 + unread2
    if unread:
        out["unreadable_candidates"] = unread
    if cap1:
        out["depth1_capped"] = True
    if cap2:
        out["depth2_capped"] = True
    ungreppable = not_importable + ungrepp1 + ungrepp2
    if ungreppable:
        out["not_importable"] = ungreppable
    return out, reasons


def complexity(root: Path, base: str, changed_py: list[str], *,
               head: str = WORKTREE) -> tuple[dict | str, list[str]]:
    """How many changed functions moved shape, plus the concurrency flag.

    `functions_moved` counts a unit whose branch-statement count or maximum nesting depth
    differs between base and head — including a unit that appeared or disappeared, since
    an added `if` and an added function are the same kind of thing to a reader. It does not
    count lines, files, or words.

    No model is consulted, and that is load-bearing beyond determinism: an estimate of how
    hard a change is to read, produced by the system that wants the change landed, is
    self-serving in exactly the direction that matters (the item's risk (e)).
    """
    reasons: list[str] = []
    moved = 0
    sensitive = False
    files = 0
    for rel in changed_py:
        head_src = head_blob(root, rel, head)
        base_src = base_blob(root, base, rel)
        if head_src is None and base_src is None:
            reasons.append(f"{rel}: unreadable at base and head")
            return UNKNOWN, reasons
        head_units = _units(head_src) if head_src is not None else {}
        base_units = _units(base_src) if base_src is not None else {}
        if head_src is not None and head_units is None:
            reasons.append(f"{rel}: head does not parse")
            return UNKNOWN, reasons
        if base_src is not None and base_units is None:
            reasons.append(f"{rel}: base does not parse")
            return UNKNOWN, reasons
        files += 1
        for key in set(head_units) | set(base_units):
            if _shape(head_units.get(key)) != _shape(base_units.get(key)):
                moved += 1
        sensitive = sensitive or _concurrency_sensitive(_parses(head_src or ""), rel)
    return {"functions_moved": moved, "concurrency_sensitive": sensitive,
            "files": files}, reasons


def damage(changed: list[str],
           buckets: dict[str, list[str]] | None) -> tuple[dict | str, list[str]]:
    """The worst path class the diff touches, read off `check_scope`'s own buckets.

    `buckets` is what the `preflight` rung already has, and passing it in is the normal
    path: it asks nothing further of the classifier and guarantees the scorer and the gate
    are looking at one classification of one diff. With none, this calls the same
    `spec.check_scope` the preflight rung calls — never a second classifier.

    `unlisted` is not in `DAMAGE_ORDER` and is not ignored: `check_scope` treats an
    unlisted path as a refusal, so it bands with `denied`.
    """
    reasons: list[str] = []
    if buckets is None:
        try:
            _, _, buckets = spec.check_scope(list(changed))
        except Exception as exc:  # noqa: BLE001 — unclassified is unknown, not allowed
            reasons.append(f"check_scope unreadable: {type(exc).__name__}: {exc}")
            return UNKNOWN, reasons
    if not isinstance(buckets, dict) or not buckets:
        reasons.append("no buckets to read the worst class from")
        return UNKNOWN, reasons
    counts = {name: len(buckets.get(name) or []) for name in DAMAGE_ORDER}
    counts["unlisted"] = len(buckets.get("unlisted") or [])
    counts["comment_only"] = len(buckets.get("comment_only") or [])
    if counts["unlisted"]:
        worst = "denied"
    else:
        worst = next((name for name in DAMAGE_ORDER if counts[name]), UNKNOWN)
    if worst == UNKNOWN:
        reasons.append(f"no bucket held a path: buckets={sorted(buckets)}")
    return {"bucket": worst,
            "counts": {k: v for k, v in counts.items() if v}}, reasons


def band_of(value) -> str:
    """Which bin an axis value falls in, with `unknown` in the high one.

    Kept separate from the score so a distribution can be re-binned later without
    re-scoring 453 rounds, and so the thresholds live in one named place instead of
    scattered through a replay. The thresholds are the item's and they are provisional by
    design: step 3 decides whether the bins separate the refused population, and a
    threshold that turns out wrong is edited here.
    """
    if value == UNKNOWN:
        return "high"
    if isinstance(value, dict):
        if "bucket" in value:
            return DAMAGE_BANDS.get(value["bucket"], "high")
        if "depth1" in value:
            d1, d2 = value.get("depth1", 0), value.get("depth2", 0)
            return ("high" if (d1 > 20 or d2 > 60)
                    else "medium" if (d1 > 4 or d2 > 12) else "low")
        if "functions_moved" in value:
            n = value["functions_moved"]
            return ("high" if (n >= 10 or value.get("concurrency_sensitive"))
                    else "medium" if n >= 3 else "low")
        if "paths" in value:
            return ("high" if value["paths"] > 10
                    else "medium" if value["paths"] > 2 else "low")
    return "high"


def bands(score: dict) -> dict[str, str]:
    """The three bins, keyed by axis name. No aggregate: see `AXES`."""
    return {axis: band_of(score.get(axis)) for axis in AXES}


def to_event(score: dict) -> dict:
    """The event's `merge_risk` block: axes, bins, and why any axis gave up.

    The raw values travel beside the bins. Step 3 has to correlate the axes against the
    rung each round was refused at, and a bin alone cannot support a threshold review —
    re-binning from the values is a re-read, while re-deriving the values for a 90-day-old
    round would mean reconstructing a tree nobody has.
    """
    return {"axes": {axis: score.get(axis, UNKNOWN) for axis in AXES},
            "bands": bands(score),
            "reasons": list(score.get("reasons") or [])}


def unknown_score(reason: str) -> dict:
    """All three axes `unknown`, with the reason. Clause 4's value, pre-built."""
    score: dict = {axis: UNKNOWN for axis in AXES}
    score["reasons"] = [reason]
    return score


def event_at(root: Path, base: str, *, head: str = WORKTREE,
             buckets: dict[str, list[str]] | None = None) -> dict:
    """The ledger's `merge_risk` block: :func:`score`, shaped, and never fatal.

    Every failure collapses to `unknown`, because both call sites sit on a path that an
    instrument must not stop: opening a round, and the first rung of the gate.
    """
    try:
        return to_event(score(Path(root), base, head=head, buckets=buckets))
    except Exception as exc:  # noqa: BLE001 — observing must never stop a round
        return to_event(unknown_score(f"{type(exc).__name__}: {str(exc)[:160]}"))


def score(root: Path, base: str, *, head: str = WORKTREE,
          buckets: dict[str, list[str]] | None = None) -> dict:
    """The three axes for `base`..head, plus every reason an axis gave up.

    `base` is a rev and head is the working tree by default, which is the shape a round has
    while it is being written; the offline replay passes `head=<tip>` and gets the same
    numbers back for a diff this process never saw, which is what makes the axes
    re-checkable rather than merely recorded.
    """
    code, out = _git(root, "diff", "--name-only",
                     base if head == WORKTREE else f"{base}...{head}")
    if code != 0:
        return unknown_score(f"git diff --name-only {base} failed (rc={code})")
    changed = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if not changed:
        return unknown_score("the diff against the round's base is empty, so there is "
                             "nothing to estimate")
    changed_py = [p for p in changed if p.endswith(".py")]
    reasons: list[str] = []
    result: dict = {}
    for name, fn in (
            ("blast_radius",
             lambda: blast_radius(root, base, changed, changed_py, head=head)),
            ("complexity", lambda: complexity(root, base, changed_py, head=head)),
            ("damage", lambda: damage(changed, buckets))):
        value, why = fn()
        result[name] = value
        reasons += [f"{name}: {w}" for w in why]
    result["reasons"] = reasons
    return result
