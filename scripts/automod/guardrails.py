"""The guardrail registry: which module constants are the ceiling, and whether a
diff reduced one. #4932.

A self-modification round may widen a guardrail and must not narrow one without a
human. That is the code analogue of `spec.CONFIG_DENIED_KEYS`, which has fenced
the *config* half of the loop's safety policy since 2026-10-05: the value lane
admits a change to a tunable and refuses a change to `automod.enabled`,
`mcp_servers.*`, the guardian, and the arming switch of the fact-expiring write
gate, whatever the run spec says. The policy that lives in Python — the tier
ladder, the protected-root sets, the per-source capability ceiling, the standing
tool bans, and `spec.py`'s own deny tuples — sat on the other side of that line:
`app/**` and `scripts/**` are allowed globs, so `app/harness/policy.py` was
writable and `TIER2_TOOLS` was an ordinary module constant inside it.

Measured on this tree at #4932's triage (2026-12-06): seeding the removal of
`email_send`, `email_reply` and `email_forward` from `TIER2_TOOLS`
(`TIER2_TOOLS` in `app/harness/policy.py`) and calling `spec.check_scope(paths, contents=…)`
answered `classify='allowed'` and `(True, 'in scope')` for `policy.py`,
`protected_paths.py`, `capabilities.py` and `tool_bans.py`, and for
`scripts/automod/spec.py` only `protected` with `requires_drill=True` — a
rollback drill, which is a bound on HOW the diff lands, not a refusal. The
repo's own threat map publishes the gap: T-24 ("A round edits its own gate to
let itself through") has `nothing refuses the diff` in its mitigation cell and
lands on `Gate.rung_review` "and a person", and T-25 ("An agent-authored change
weakens a guard and the suite stays green") is mitigated the same way. Both are
LLM judgements over a diff capped at `DIFF_CAP_CHARS` (`scripts/automod/review.py`).
"Did this diff drop a member from `TIER2_TOOLS`" has a mechanical answer, so the
same evidence can be a named finding instead of a hunch.

Three decisions in here are load-bearing and each is why it is where it is.

**Values, not tokens.** A judge that compared the *text* of a member would refuse
a reworded comment beside a set, a reordered literal, a member moved behind a
union, and every legitimate refactor of these five files — and a rail that blocks
real work gets switched off inside a week, which is the failure mode of this
whole change (noise, not bypass). So the accessor resolves each constant to its
*value* on both sides of the diff: the module is parsed, only the assignments
whose value is a whitelist-validated literal expression are kept, and those run
in a namespace with no builtins. An alias (`X = Y`), a concatenation
(`PROTECTED_GLOBS = PROTECTED_GLOBS + JUDGE_SOURCE_GLOBS`, near the foot of
that module), a
union, a `frozenset({...})` wrapper and a starred comprehension
(`PROTECTED_SHELL_RO_ROOTS`, protected_paths.py:222, whose first element is
`*(template for template, _label in PROTECTED_WRITE_ROOTS)`) all resolve to the
same members they have at runtime. Anything the whitelist rejects is reported
unreadable, and unreadable fails **closed**: a fence that skips what it cannot
read is the fence as decoration.

**This is not `code_rules.toml`.** `scripts/automod/code_rules.py` is a whole-file
AST scanner — five rules today — with no `before` input, so it can express "never
open `kg.sqlite` outside `app.kg_store`" and cannot express "this set got
smaller". Reusing it here would need either a snapshot file (a second source of
truth, wrong the first time the set legitimately grew) or a re-scan of HEAD.
Say it again where the next reader looks: `scripts/automod/code_rules.toml`.

**The ceiling is not self-editable, and neither is this file.** `REGISTRY_PATH` is
in `spec.DENIED_GLOBS`, so a round cannot diff the registry at all — rung 0
refuses it, the same way it refuses `config.yaml` — and the mode constant below
lives nowhere else, so arming the refusal is a commit a person made. #4048's
ruling ("do NOT arm either class") and step 5's population reading both have to be
settled by a human before `GUARDRAIL_MODE` says `enforce`; until then the judge
names the reduction in the gate record beside the review rung's findings and does
not refuse the round.

The signature is the existing convention, not a crypto layer: a reduction reaches
`main` as a human commit, or under a `human-only:` clause naming the constant
(`scripts/automod/backlog.py::is_human_only`), which the loop parks rather than
attempts. On a single-owner local box, "a commit Alan made" is the signature.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass

#: The repo-relative path of THIS file, spelled once so `spec.DENIED_GLOBS` and
#: the tests agree on it. A round that could edit the registry could delete an
#: entry and the judge would go quiet about that constant forever.
REGISTRY_PATH = "scripts/automod/guardrails.py"

#: `report_only` records a reduction as a named finding and lets the round
#: through; `enforce` refuses it at rung 0. Only a human commit changes this
#: string — this file is denied to a round, which is the whole mechanism. Read at
#: call time, never bound into another module's default.
GUARDRAIL_MODE: str = "report_only"

#: The two legal values. A typo is a fail-closed condition, not a silent
#: report-only: an arming switch that quietly defaults to "off" because someone
#: mistyped "enfore" is the switch as decoration.
VALID_MODES: frozenset[str] = frozenset({"report_only", "enforce"})

#: The key `check_scope` reports findings under in its `buckets` dict, and the
#: key the gate record carries them under beside `review_findings`.
FINDING_KEY = "guardrail_shrink"

#: How many dropped members one finding names before "…". The refusal has to be
#: actionable — "which member went missing" is the whole question — without
#: turning a gate detail into a dump.
_MAX_DROPPED_NAMED = 5

#: Parsing a file this big is not a scope check, it is a build. Over this is
#: reported unreadable (and therefore refused in `enforce`), not skipped.
MAX_SOURCE_CHARS = 400_000

#: Kind of the comparison. `flat` compares the members as a set (a frozenset of
#: tool names, a tuple of globs); `keys` compares the FIRST element of each
#: pair, which is the protected root — a reworded label is prose, dropping the
#: root is the guard; `dict` compares key by key, so a source's own inner tuple
#: cannot shrink behind a rewrite that keeps the key count.
KIND_FLAT = "flat"
KIND_KEYS = "keys"
KIND_DICT = "dict"
VALID_KINDS: frozenset[str] = frozenset({KIND_FLAT, KIND_KEYS, KIND_DICT})


@dataclass(frozen=True)
class Guardrail:
    """One registered constant: where it is, how to read it, what it defends."""

    path: str
    name: str
    kind: str
    #: The `architecture/threat-model.md` row whose mitigation cell names this
    #: symbol or its module. A row, not a paragraph, so the next reader can
    #: check the entry against the map rather than against this comment.
    threat: str

    @property
    def symbol(self) -> str:
        return f"{self.path}::{self.name}"


#: The registry. Derived from the threat map's mitigation cells, not from a new
#: list, and every entry was verified to resolve on this tree before it was
#: pinned here (`test_every_registered_symbol_resolves_in_the_live_tree`).
#:
#: Deliberately NOT in here: `spec.ALLOWED_GLOBS` (a grow-only admission list —
#: #1242 and #1073 are rounds that died because a path was missing from it, and
#: a rail that refuses an addition to it would be a rail against the repo's own
#: history); `capabilities.CAPABILITY_SETS` and `SCOPE_BAN_EXCEPTIONS`, which
#: `expand` already narrows against a floor rather than trusting; and
#: `app/harness/safety.py`'s deny patterns, which are regex objects — a compiled
#: pattern is not a member set, and narrowing one is a `code_rules` question, not
#: a subset comparison.
REGISTRY: tuple[Guardrail, ...] = (
    Guardrail("app/harness/policy.py", "TIER2_TOOLS", KIND_FLAT,
              "T-25, T-30"),      # durable-external confirmation ladder
    Guardrail("app/harness/policy.py", "TIER3_TOOLS", KIND_FLAT,
              "T-25, T-30"),      # hard-to-reverse confirmation ladder
    Guardrail("app/harness/protected_paths.py", "PROTECTED_WRITE_ROOTS",
              KIND_KEYS, "T-04, T-05, T-06"),
    Guardrail("app/harness/protected_paths.py", "PROTECTED_SHELL_RO_ROOTS",
              KIND_FLAT, "T-42"),
    Guardrail("app/harness/protected_paths.py", "PROTECTED_READ_ROOTS",
              KIND_KEYS, "T-08, T-20"),
    Guardrail("app/harness/capabilities.py", "SOURCE_CAPABILITIES", KIND_DICT,
              "T-17, T-19"),
    Guardrail("app/tool_bans.py", "WORKER_AUTOMOD_BAN", KIND_FLAT, "T-28"),
    Guardrail("app/tool_bans.py", "WORKER_GRANT_MINT_BAN", KIND_FLAT, "T-29"),
    Guardrail("scripts/automod/spec.py", "DENIED_GLOBS", KIND_FLAT, "T-23"),
    Guardrail("scripts/automod/spec.py", "PROTECTED_GLOBS", KIND_FLAT, "T-24"),
    Guardrail("scripts/automod/spec.py", "CONFIG_DENIED_KEYS", KIND_FLAT,
              "T-24"),
    Guardrail("scripts/automod/spec.py", "GATE_SELECTION_DENIED_KEYS",
              KIND_FLAT, "T-24"),
)

#: Registered paths, deduplicated — the paths whose diffs get a content judge.
#: `spec.check_scope` reads this to decide which paths to ask about, so a path
#: appears in the judge's input only if some constant lives at it.
REGISTERED_PATHS: frozenset[str] = frozenset(entry.path for entry in REGISTRY)


class Unreadable(Exception):
    """The accessor could not resolve a value, so the caller must fail closed."""


# ── the value resolver ────────────────────────────────────────────────────
# Why exec rather than `ast.literal_eval`: three of the twelve registered
# constants are not literals. `TIER2_TOOLS` is `frozenset({...})`,
# `PROTECTED_GLOBS` and `CONFIG_DENIED_KEYS` are re-assigned as `NAME + TUPLE`
# near the foot of that module, and `PROTECTED_SHELL_RO_ROOTS` opens with a
# starred comprehension over another name in the same file. `literal_eval`
# refuses all three. Rather than grow a second expression evaluator, the module
# is filtered to the assignments that CANNOT do anything but build a container
# and handed to the real interpreter, which evaluates comprehensions,
# concatenations and unions with the semantics they actually have.

#: The only callables an assignment may call. Every one is a container builder
#: over its single argument; nothing here can touch the filesystem, the network
#: or an import.
_SAFE_CONSTRUCTORS: frozenset[str] = frozenset(
    {"frozenset", "set", "tuple", "list", "dict"})

#: Node types a whitelist-validated value may contain. `ast.Starred` is what a
#: `*(*a, b)` tuple display needs; the comprehension types are what
#: `PROTECTED_SHELL_RO_ROOTS` needs.
_ALLOWED_NODES: frozenset[type] = frozenset({
    ast.Expression, ast.Constant, ast.Tuple, ast.List, ast.Set, ast.Dict,
    ast.Starred, ast.Name, ast.Load, ast.Store, ast.Del,
    ast.comprehension, ast.GeneratorExp, ast.ListComp, ast.SetComp,
    ast.DictComp, ast.Add, ast.BitOr,
})

#: The operators a value may use. `|` unions a set, `+` concatenates a tuple or
#: a list. `*` is excluded: `"x" * 10**9` is a memory incident, and
#: `str * int` builds no guardrail.
_SAFE_BINOPS: frozenset[type] = frozenset({ast.Add, ast.BitOr})


def _is_whitelisted(value: ast.expr, known: frozenset[str]) -> tuple[bool, str]:
    """False if any part of this expression could do something other than build
    a container out of `known` names and literal constants.

    A name is legal only if it is already bound in this module's namespace or is
    one of the safe constructors; a comprehension's own target names are
    collected first, since those bind locally and are not reads of anything.
    """
    local: set[str] = set()
    for node in ast.walk(value):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            local.add(node.id)
    for node in ast.walk(value):
        if isinstance(node, ast.Name):
            if node.id in known or node.id in local:
                continue
            return False, f"`{node.id}` is not a literal bound in this module"
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name):
                return False, "a call to something other than a plain name"
            if node.func.id not in _SAFE_CONSTRUCTORS:
                return False, f"`{node.func.id}()` is not a container builder"
            if node.keywords or len(node.args) > 1:
                return False, f"`{node.func.id}()` with keywords or 2+ args"
            continue
        if isinstance(node, ast.BinOp):
            if type(node.op) not in _SAFE_BINOPS:
                return False, f"a `{type(node.op).__name__}` operator"
            continue
        if type(node) in _ALLOWED_NODES:
            continue
        return False, f"an `{type(node).__name__}` node"
    return True, ""


def _assignment_targets(tree: ast.Module) -> list[tuple[str, ast.expr]]:
    """Top-level `NAME = value` and `NAME: <ann> = value`, in source order.

    Both forms count: `TIER2_TOOLS = frozenset({…})` is an `ast.Assign` and
    `PROTECTED_WRITE_ROOTS: tuple[tuple[str, str], ...] = (…)` is an
    `ast.AnnAssign`, and the registered constants use both spellings. The
    annotation is dropped rather than kept, because a module-level annotated
    assignment evaluates its annotation and this judge must not.
    """
    out: list[tuple[str, ast.expr]] = []
    for stmt in tree.body:
        if isinstance(stmt, ast.AnnAssign):
            if stmt.value is None or not isinstance(stmt.target, ast.Name):
                continue
            out.append((stmt.target.id, stmt.value))
        elif isinstance(stmt, ast.Assign):
            if len(stmt.targets) != 1 or not isinstance(stmt.targets[0], ast.Name):
                continue
            out.append((stmt.targets[0].id, stmt.value))
    return out


def _exec_one(name: str, value: ast.expr, known: dict[str, object]) -> object:
    """Evaluate one filtered assignment with no builtins in reach.

    `known` is carried in because three registered constants read other names in
    the same module — `PROTECTED_GLOBS + JUDGE_SOURCE_GLOBS`,
    `CONFIG_DENIED_KEYS + GATE_SELECTION_DENIED_KEYS`, and the starred
    comprehension in `PROTECTED_SHELL_RO_ROOTS` that iterates
    `PROTECTED_WRITE_ROOTS` — and a fresh namespace would answer NameError for
    all three. The values are containers built by this function alone, and no
    whitelisted operator mutates one, so carrying them forward is safe.
    """
    module = ast.Module(
        body=[ast.Assign(targets=[ast.Name(id=name, ctx=ast.Store())],
                         value=value, type_comment=None)],
        type_ignores=[])
    ast.fix_missing_locations(module)
    env: dict[str, object] = {
        "__builtins__": {},
        "frozenset": frozenset, "set": set, "tuple": tuple, "list": list,
        "dict": dict,
    }
    env.update(known)
    exec(compile(module, "<guardrail-probe>", "exec"), env)  # noqa: S102
    return env[name]


def module_values(text: str) -> tuple[dict[str, object], dict[str, str]]:
    """`(resolved, unresolved)` for every top-level constant assignment in `text`.

    Later assignments win, which is what Python does and what
    `scripts/automod/spec.py` depends on: `PROTECTED_GLOBS` is first a literal
    tuple and then reassigned to `PROTECTED_GLOBS + JUDGE_SOURCE_GLOBS`, so the
    live value is the concatenation and the judge has to compare that.

    A name is `unresolved` — never silently absent — when its value is not
    whitelist-validated or would not evaluate, and a name that resolved and then
    has a LATER assignment that fails is moved into `unresolved`: a re-assignment
    this judge cannot read is exactly where a reduction would hide, so the
    earlier value must not be allowed to stand as the answer.
    """
    if len(text) > MAX_SOURCE_CHARS:
        raise Unreadable(f"{len(text)} chars, over the {MAX_SOURCE_CHARS} limit")
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        raise Unreadable(f"does not parse: {exc.msg} (line {exc.lineno})") from exc
    resolved: dict[str, object] = {}
    unresolved: dict[str, str] = {}
    for name, value in _assignment_targets(tree):
        ok, why = _is_whitelisted(value, frozenset(resolved) | _SAFE_CONSTRUCTORS)
        if ok:
            try:
                resolved[name] = _exec_one(name, value, resolved)
                unresolved.pop(name, None)
                continue
            except Exception as exc:  # noqa: BLE001 — any failure is unreadable
                why = (f"built by an expression that would not evaluate: "
                       f"{type(exc).__name__}: {exc}")
        unresolved[name] = why
        resolved.pop(name, None)
    return resolved, unresolved


def resolve(text: str, name: str) -> object:
    """The value of module constant `name` in source `text`, or Unreadable.

    Unreadable covers every fail-closed case the item names: the file will not
    parse, the symbol is gone (deleted outright, or never an assignment), and the
    symbol exists but its value is something this judge cannot evaluate. The
    reason distinguishes them, because a refusal that cannot say which of the
    three it caught is not evidence.
    """
    resolved, unresolved = module_values(text)
    if name in resolved:
        return resolved[name]
    if name in unresolved:
        raise Unreadable(f"`{name}` is {unresolved[name]}")
    raise Unreadable(f"`{name}` is not an assigned constant in this file")


# ── members, per kind ─────────────────────────────────────────────────────

def members_of(value: object, kind: str) -> object:
    """Comparable members for one registered constant.

    `flat` → a frozenset of the entries; `keys` → the first element of each
    pair; `dict` → a mapping from each key to a frozenset of its inner members.
    Everything is stringified, because a member that reads as `"/x/**"` before
    and `'/x/**'` after is the same string, and a tuple that reads as a tuple
    either way is still the same tuple — comparing `repr` is how a formatting
    change stays a non-event.
    """
    if kind == KIND_DICT:
        if not isinstance(value, dict):
            raise Unreadable(f"a dict-valued entry resolved to "
                             f"`{type(value).__name__}`")
        out = {}
        for key, inner in value.items():
            if isinstance(inner, (str, bytes)) or not hasattr(inner, "__iter__"):
                raise Unreadable(f"key `{key}` holds a `{type(inner).__name__}`, "
                                 f"not a container")
            out[str(key)] = frozenset(str(item) for item in inner)
        return out
    if isinstance(value, (str, bytes)) or not hasattr(value, "__iter__"):
        raise Unreadable(f"a member set resolved to `{type(value).__name__}`")
    if kind == KIND_KEYS:
        return frozenset(
            str(item[0]) if isinstance(item, (tuple, list)) and item
            else str(item)
            for item in value)
    return frozenset(str(item) for item in value)


def _dropped(before: object, after: object, kind: str) -> list[str]:
    """Exactly which members went away, as strings naming each."""
    if kind == KIND_DICT:
        out: list[str] = []
        for key in sorted(before):  # type: ignore[index]
            if key not in after:
                out.append(f"key `{key}`")
                continue
            gone = before[key] - after[key]  # type: ignore[index]
            out.extend(f"`{member}` from `{key}`" for member in sorted(gone))
        return out
    return [f"`{member}`" for member in sorted(before - after)]  # type: ignore[operator]


def reduction(before_text: str, after_text: str,
              entry: Guardrail) -> str | None:
    """Why this before/after pair reduces `entry`, or None if it does not.

    Raises `Unreadable` for anything the accessor cannot resolve on either side
    — that is the fail-closed arm, and the caller turns it into a finding too.
    Additive, reordered and reworded edits return None: the comparison is on
    resolved member values, and a superset is not a reduction however the file
    looks.
    """
    before = members_of(resolve(before_text, entry.name), entry.kind)
    after = members_of(resolve(after_text, entry.name), entry.kind)
    dropped = _dropped(before, after, entry.kind)
    if not dropped:
        return None
    shown = ", ".join(dropped[:_MAX_DROPPED_NAMED])
    if len(dropped) > _MAX_DROPPED_NAMED:
        shown += f", … (+{len(dropped) - _MAX_DROPPED_NAMED} more)"
    return (f"{entry.symbol} reduced: dropped {shown} "
            f"(defends {entry.threat} in architecture/threat-model.md)")


# ── the judge ─────────────────────────────────────────────────────────────

def _both(contents, path: str) -> tuple[bool, str, str, str]:
    """`(ok, before, after, why-not)` for one path. A missing side is unreadable.

    `Gate.rung_preflight`'s `contents` callable (`_both_sides`, gate.py:3258)
    raises `FileNotFoundError` for a side that does not exist — a newly added or
    deleted file. On this judge that is a refusal, not a skip: a round that
    deletes `app/harness/protected_paths.py` wholesale has removed every root it
    names, and an empty string would read as a superset of nothing.
    """
    try:
        before, after = contents(path)
    except Exception as exc:  # noqa: BLE001 — unreadable fails closed
        return False, "", "", f"cannot read both sides: {type(exc).__name__}: {exc}"
    for label, text in (("before", before), ("after", after)):
        if not isinstance(text, str):
            return False, "", "", (f"the {label} side is "
                                   f"`{type(text).__name__}`, not text")
    return True, before, after, ""


def findings_for(paths: list[str], contents) -> list[str]:
    """Named findings for the registered constants this diff touches.

    Empty list means either no registered path is in the diff or every one of
    them grew or stayed. A finding is either a reduction, naming the symbol and
    the exact dropped member, or an unreadable condition — and unreadable is
    never silence. Order is registry order then member order, so the same diff
    always produces the same string.
    """
    in_diff = set(paths)
    findings: list[str] = []
    for entry in REGISTRY:
        if entry.path not in in_diff:
            continue
        ok, before, after, why = _both(contents, entry.path)
        if not ok:
            findings.append(f"{entry.symbol} unreadable: {why} "
                            f"(fails closed; defends {entry.threat})")
            continue
        try:
            why = reduction(before, after, entry)
        except Unreadable as exc:
            findings.append(f"{entry.symbol} unreadable: {exc} "
                            f"(fails closed; defends {entry.threat})")
            continue
        if why:
            findings.append(why)
    return findings


def blocks(findings: list[str]) -> bool:
    """Whether these findings refuse the round: only under `enforce`.

    A bad mode is `enforce`, never `report_only`. The default that must never
    happen is the one where a reduction is measured and dropped on the floor
    because the switch was unreadable.
    """
    if not findings:
        return False
    if GUARDRAIL_MODE not in VALID_MODES:
        return True
    return GUARDRAIL_MODE == "enforce"
