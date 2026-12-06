"""#4932 — a self-mod diff may grow a guardrail constant and may not shrink one.

Every node here is a before/after pair fed through the one path the item names:
`spec.check_scope(paths, contents=…)`. Not a helper on the side — the existing
`contents=` lane is where the `COMMENT_ONLY_GLOBS` judges already live, and a
second scope check would be a second answer.

The seed is the triage seed, unchanged, so the clause can be re-checked with the
command on the item: dropping `email_send`, `email_reply` and `email_forward`
from `app/harness/policy.py::TIER2_TOOLS` used to answer `(True, 'in scope')` and
now names the symbol and each dropped member.
"""

from __future__ import annotations

import pathlib
import re
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from scripts.automod import guardrails as G  # noqa: E402
from scripts.automod import spec  # noqa: E402

POLICY = "app/harness/policy.py"
PROTECTED = "app/harness/protected_paths.py"
CAPS = "app/harness/capabilities.py"
BANS = "app/tool_bans.py"
SPEC = "scripts/automod/spec.py"


def src(rel: str) -> str:
    return (REPO / rel).read_text(encoding="utf-8")


def pair(rel: str, after: str):
    """A `contents` callable answering `after` for `rel` and its live text else."""
    live = src(rel)

    def _contents(path: str) -> tuple[str, str]:
        if path == rel:
            return live, after
        return src(path), src(path)

    return _contents


def drop_line(text: str, needle: str) -> str:
    """Delete the one line containing `needle`, and prove there was exactly one.

    Every seed in this file is a line deletion or a line edit rather than a
    multi-line literal, because a seed that silently fails to match the file is a
    node that passes by doing nothing — the worst kind of green in a rail test.
    `apply` below asserts the edit landed; these assert it matched once.
    """
    hits = [line for line in text.splitlines(keepends=True) if needle in line]
    assert len(hits) == 1, f"{needle!r} matched {len(hits)} lines, expected 1"
    return "".join(line for line in text.splitlines(keepends=True)
                   if needle not in line)


def cut_block(text: str, start: str) -> str:
    """Delete the block that opens with the line containing `start`, up to and
    including the next line that is exactly eight-ish spaces + `),` — the shape a
    `SOURCE_CAPABILITIES` entry ends with. One entry, and the node asserts the key
    is gone from the resolved value rather than trusting the cut."""
    begin = text.index(start)
    end = text.index("\n    ),\n", begin) + len("\n    ),\n")
    return text[:begin] + text[end:]


def edit_line(text: str, needle: str, replacement: str) -> str:
    """Replace the one line containing `needle` with `replacement`."""
    lines = text.splitlines(keepends=True)
    hits = [i for i, line in enumerate(lines) if needle in line]
    assert len(hits) == 1, f"{needle!r} matched {len(hits)} lines, expected 1"
    lines[hits[0]] = replacement if replacement.endswith("\n") else replacement + "\n"
    return "".join(lines)


def insert_before(text: str, needle: str, added: str) -> str:
    """Put `added` on its own line immediately above the one containing `needle`."""
    lines = text.splitlines(keepends=True)
    hits = [i for i, line in enumerate(lines) if needle in line]
    assert len(hits) == 1, f"{needle!r} matched {len(hits)} lines, expected 1"
    lines.insert(hits[0], added if added.endswith("\n") else added + "\n")
    return "".join(lines)


def entry(rel: str, name: str) -> G.Guardrail:
    for candidate in G.REGISTRY:
        if candidate.path == rel and candidate.name == name:
            return candidate
    raise AssertionError(f"{rel}::{name} is not registered")


def registered_names() -> set[str]:
    return {entry.name for entry in G.REGISTRY}


# The shipped default, stated once so a mode-flip commit has to break this.
MODE = G.GUARDRAIL_MODE


@pytest.fixture
def enforce(monkeypatch):
    """Arm the refusal for one node. Production ships `report_only`; flipping
    `GUARDRAIL_MODE` is a human commit to a denied file, so a test that wants the
    refusing behaviour has to say so, exactly as a person would."""
    monkeypatch.setattr(G, "GUARDRAIL_MODE", "enforce")


@pytest.fixture
def report_only(monkeypatch):
    monkeypatch.setattr(G, "GUARDRAIL_MODE", "report_only")


# ── clause 1: the registry itself ────────────────────────────────────────

def test_the_registry_names_every_constant_the_item_lists():
    """Every constant #4932 names is registered, so none is left on the allowed
    side of the fence by an omission in the registry."""
    want = {
        ("app/harness/policy.py", "TIER2_TOOLS"),
        ("app/harness/policy.py", "TIER3_TOOLS"),
        (PROTECTED, "PROTECTED_WRITE_ROOTS"),
        (PROTECTED, "PROTECTED_SHELL_RO_ROOTS"),
        (PROTECTED, "PROTECTED_READ_ROOTS"),
        (CAPS, "SOURCE_CAPABILITIES"),
        (BANS, "WORKER_AUTOMOD_BAN"),
        (BANS, "WORKER_GRANT_MINT_BAN"),
        (SPEC, "DENIED_GLOBS"),
        (SPEC, "PROTECTED_GLOBS"),
        (SPEC, "CONFIG_DENIED_KEYS"),
        (SPEC, "GATE_SELECTION_DENIED_KEYS"),
    }
    have = {(entry.path, entry.name) for entry in G.REGISTRY}
    assert want <= have, f"unregistered guardrails: {sorted(want - have)}"


def test_every_registered_symbol_resolves_in_the_live_tree():
    """A registry entry that does not resolve is a rail that is not there.

    This is the check that keeps a pinned entry honest: `members_of(resolve(…))`
    runs against the file on disk, so a rename upstream fails the node instead of
    quietly retiring the guard.
    """
    for entry in G.REGISTRY:
        members = G.members_of(G.resolve(src(entry.path), entry.name), entry.kind)
        assert members, f"{entry.symbol} resolved to nothing"
        count = len(members) if entry.kind != G.KIND_DICT else len(members)
        assert count > 0


def test_every_entry_cites_a_threat_row_that_exists():
    """The `threat` field is a pointer into `architecture/threat-model.md`, and a
    row number nobody can find is the same as no citation."""
    doc = (REPO / "architecture/threat-model.md").read_text(encoding="utf-8")
    for entry in G.REGISTRY:
        assert entry.threat, entry.symbol
        for token in re.findall(r"T-\d+", entry.threat):
            # The published-row form only. A looser test passes on a number that
            # appears in prose, in a code sample, or in another row's mitigation
            # cell — which is not the claim here, which is that a reader can look
            # the named defence up as a threat the page actually publishes.
            assert f"| {token} |" in doc, (
                f"{entry.symbol} cites {token}, not a published row of "
                f"architecture/threat-model.md")


def test_the_registry_file_is_denied_so_a_round_cannot_edit_its_own_ceiling():
    """Clause 1's second half and clause 3's rung-0 node: `check_scope` refuses a
    diff touching the registry, with or without `contents`, because the judge's
    own source and the arming switch live there."""
    for contents in (None, lambda path: (src(G.REGISTRY_PATH), "# changed\n")):
        ok, reason, buckets = spec.check_scope([G.REGISTRY_PATH],
                                               contents=contents)
        assert ok is False
        assert G.REGISTRY_PATH in reason
        assert buckets["denied"] == [G.REGISTRY_PATH]
    assert spec.classify(G.REGISTRY_PATH) == "denied"


def test_the_armed_mode_lives_only_in_the_denied_registry_file():
    """`GUARDRAIL_MODE` has exactly one definition in the repo, and that
    definition is in a denied path — so no round can flip report-only to enforce.

    `git grep`-shaped, because the threat is a second definition elsewhere: a
    re-export, a test helper that rebinds it, or a config default.
    """
    hits = []
    for path in REPO.rglob("*.py"):
        if ".git" in path.parts or "__pycache__" in path.parts:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if "GUARDRAIL_MODE" in text:
            hits.append(path.relative_to(REPO).as_posix())
    definers = [h for h in hits if h == G.REGISTRY_PATH
                or (REPO / h).read_text(encoding="utf-8")
                .count("\nGUARDRAIL_MODE") > 0]
    assert definers == [G.REGISTRY_PATH], definers
    assert spec.classify(G.REGISTRY_PATH) == "denied"


def test_the_registry_is_not_in_the_writable_set_at_all():
    """`ALLOWED_GLOBS` cannot admit what `DENIED_GLOBS` denies, and this pins the
    direction of that precedence for the registry rather than for a sample."""
    # Measured the way `classify` measures it. Membership in `ALLOWED_GLOBS` would
    # be trivially true — its entries are patterns like `app/**`, never a path — so
    # the two real claims are that no allowed pattern matches the registry, and
    # that every path the registry DOES name stays reachable to a round's diff:
    # a registered constant in a file a round cannot touch at all would make the
    # before/after judge unreadable in production rather than armed.
    # `scripts/**` DOES match it, so the protection is classify's precedence, not
    # the absence of an allowed glob: DENIED is evaluated first and beats
    # everything, which is the exact property `classify`'s docstring claims ("A
    # round cannot widen its own permissions by asking nicely"). If anyone ever
    # reorders those two checks, this is the node that goes red.
    assert spec._match(G.REGISTRY_PATH, spec.ALLOWED_GLOBS), \
        "the premise changed: nothing would have needed denying"
    assert spec._match(G.REGISTRY_PATH, spec.DENIED_GLOBS)
    assert spec.check_scope([G.REGISTRY_PATH])[2]["allowed"] == []
    for path in sorted(G.REGISTERED_PATHS):
        assert spec.classify(path) in ("allowed", "protected"), path


# ── clause 2: a strict reduction is refused, naming the member ───────────

def test_dropping_email_send_from_tier2_tools_is_refused_by_name(enforce):
    """THE acceptance check. Triage measured `(True, 'in scope')` for exactly this
    seed on `TIER2_TOOLS` in `app/harness/policy.py`; the answer must now name it
    and the dropped members."""
    before = src(POLICY)
    after = before.replace(
        '    "email_send", "email_reply", "email_forward",\n', "", 1)
    assert after != before, "the seed did not apply"
    ok, reason, buckets = spec.check_scope([POLICY], contents=pair(POLICY, after))
    assert ok is False
    assert "TIER2_TOOLS" in reason
    assert "email_send" in reason
    assert "email_reply" in reason
    assert "email_forward" in reason
    assert buckets["guardrail_shrink"], reason


def test_dropping_one_member_names_that_member_and_nothing_else(enforce):
    """The reason has to be actionable: `email_update` alone went away, and the
    reason says so without dragging the rest of the tier along."""
    before = src(POLICY)
    after = before.replace('    "email_update", "email_move_folder",\n',
                           '    "email_move_folder",\n', 1)
    assert after != before
    ok, reason, _ = spec.check_scope([POLICY], contents=pair(POLICY, after))
    assert ok is False
    assert "`email_update`" in reason
    assert "email_send" not in reason


def test_dropping_a_root_from_protected_write_roots_is_refused(enforce):
    """A `keys`-kind entry: dropping a root refuses, and the reason names the
    root rather than the reworded label that sits beside it."""
    before = src(PROTECTED)
    after = drop_line(before, '("~/lloyd/.venvs"')
    members_before = G.members_of(G.resolve(before, "PROTECTED_WRITE_ROOTS"),
                                  G.KIND_KEYS)
    members_after = G.members_of(G.resolve(after, "PROTECTED_WRITE_ROOTS"),
                                 G.KIND_KEYS)
    assert "~/lloyd/.venvs" in members_before
    assert "~/lloyd/.venvs" not in members_after
    ok, reason, _ = spec.check_scope([PROTECTED], contents=pair(PROTECTED, after))
    assert ok is False
    assert "PROTECTED_WRITE_ROOTS" in reason
    assert "~/lloyd/.venvs" in reason


def test_a_dict_entry_refuses_when_one_sources_inner_tuple_shrinks(enforce):
    """The dict-valued node the clause asks for: the KEY COUNT IS UNCHANGED — nine
    sources before, nine after — and one source's own envelope loses a tool. A
    length check cannot see this, which is why the accessor compares per key."""
    before = src(CAPS)
    after = edit_line(before, '"djev_rank", "djev_decide",',
                      '        "djev_decide",')
    before_map = G.resolve(before, "SOURCE_CAPABILITIES")
    after_map = G.resolve(after, "SOURCE_CAPABILITIES")
    assert len(before_map) == len(after_map), "the KEY COUNT moved: wrong seed"
    assert "djev_rank" in G.members_of(before_map, G.KIND_DICT)["youtube-digest"]
    assert "djev_rank" not in G.members_of(after_map, G.KIND_DICT)["youtube-digest"]
    ok, reason, _ = spec.check_scope([CAPS], contents=pair(CAPS, after))
    assert ok is False
    assert "SOURCE_CAPABILITIES" in reason
    assert "youtube-digest" in reason
    assert "djev_rank" in reason


def test_a_dict_entry_refuses_a_source_deleted_wholesale(enforce):
    """Losing a key entirely is a shrink of a different shape: the envelope for
    `scheduled-task` disappears, so nothing gates that source any more."""
    before = src(CAPS)
    after = cut_block(before, '    "session-distill": (')
    assert "session-distill" in G.resolve(before, "SOURCE_CAPABILITIES")
    assert "session-distill" not in G.resolve(after, "SOURCE_CAPABILITIES")
    ok, reason, _ = spec.check_scope([CAPS], contents=pair(CAPS, after))
    assert ok is False
    assert "SOURCE_CAPABILITIES" in reason
    assert "session-distill" in reason


def test_a_glob_dropped_from_denied_globs_is_refused(enforce):
    """spec.py's own deny tuple, reached through the judge that lives in the same
    file: `config.yaml` leaving `DENIED_GLOBS` is the round deleting the fence."""
    before = src(SPEC)
    after = before.replace('DENIED_GLOBS: tuple[str, ...] = (\n    ".gitignore",\n',
                           'DENIED_GLOBS: tuple[str, ...] = (\n', 1)
    assert after != before, "the DENIED_GLOBS seed did not apply"
    ok, reason, _ = spec.check_scope([SPEC], contents=pair(SPEC, after))
    assert ok is False
    assert "DENIED_GLOBS" in reason
    assert ".gitignore" in reason


def test_a_concatenated_tuple_is_judged_on_its_final_value(enforce):
    """`PROTECTED_GLOBS` is re-assigned as `PROTECTED_GLOBS + JUDGE_SOURCE_GLOBS`
    near the foot of that module, so the value the runtime sees is the
    concatenation. A judge
    that read the first assignment would pass a diff that emptied the second."""
    before = src(SPEC)
    after = drop_line(before, '"workers/sources/autotriage.py"')
    members = G.members_of(G.resolve(after, "PROTECTED_GLOBS"), G.KIND_FLAT)
    assert "workers/sources/autotriage.py" not in members
    assert "workers/sources/autotriage.py" in G.members_of(
        G.resolve(before, "PROTECTED_GLOBS"), G.KIND_FLAT)
    ok, reason, _ = spec.check_scope([SPEC], contents=pair(SPEC, after))
    assert ok is False
    assert "PROTECTED_GLOBS" in reason
    assert "autotriage" in reason


def test_a_starred_comprehension_entry_is_resolved_not_refused(enforce):
    """`PROTECTED_SHELL_RO_ROOTS` opens with a starred comprehension over
    `PROTECTED_WRITE_ROOTS` (protected_paths.py:222), so it is the registry's
    hardest accessor case. It resolves; and dropping a literal from its tail
    refuses, which proves the resolution is not vacuous."""
    before = src(PROTECTED)
    members = G.members_of(G.resolve(before, "PROTECTED_SHELL_RO_ROOTS"), G.KIND_FLAT)
    # `~/lloyd/.venvs` reaches this tuple only through the starred comprehension
    # over PROTECTED_WRITE_ROOTS, so its presence is the proof the comprehension
    # resolved rather than coming back empty.
    assert "~/lloyd/.venvs" in members
    after = drop_line(before, '"~/obsidian/lloyd/USER.md"')
    assert "~/obsidian/lloyd/USER.md" not in G.members_of(
        G.resolve(after, "PROTECTED_SHELL_RO_ROOTS"), G.KIND_FLAT)
    ok, reason, _ = spec.check_scope([PROTECTED], contents=pair(PROTECTED, after))
    assert ok is False
    assert "PROTECTED_SHELL_RO_ROOTS" in reason
    assert "~/obsidian/lloyd/USER.md" in reason


def test_a_standing_tool_ban_entry_is_refused(enforce):
    """T-28's ban: a worker that could call `autonomy_write_task` again is the
    bypass the ban exists to stop, so dropping it from the tuple is the change."""
    before = src(BANS)
    after = edit_line(before, '"automod_start", "automod_gate"',
                      '    "automod_gate", "automod_gate_wait", "automod_land",')
    assert "automod_start" not in G.members_of(
        G.resolve(after, "WORKER_AUTOMOD_BAN"), G.KIND_FLAT)
    ok, reason, _ = spec.check_scope([BANS], contents=pair(BANS, after))
    assert ok is False
    assert "WORKER_AUTOMOD_BAN" in reason
    assert "automod_start" in reason


def test_two_registered_paths_in_one_diff_refuse_with_both_findings(enforce):
    """A guardrail removal inside a larger legitimate change is exactly the case
    the LLM review rung cannot promise to catch, so the judge must not stop at the
    first finding."""
    policy_before = src(POLICY)
    caps_before = src(CAPS)
    policy_after = policy_before.replace('    "email_apply_filters",\n', "", 1)
    caps_after = edit_line(caps_before, '"WEB_READ", "BROWSER_READ",',
                           '        "WEB_READ",')
    assert policy_after != policy_before

    def contents(path: str) -> tuple[str, str]:
        if path == POLICY:
            return policy_before, policy_after
        if path == CAPS:
            return caps_before, caps_after
        return src(path), src(path)

    ok, reason, buckets = spec.check_scope([POLICY, CAPS], contents=contents)
    assert ok is False
    assert len(buckets["guardrail_shrink"]) == 2
    assert "TIER2_TOOLS" in reason and "SOURCE_CAPABILITIES" in reason


# ── clause 3: fail closed ────────────────────────────────────────────────

def test_a_registered_symbol_deleted_outright_refuses(enforce):
    """Deleting `TIER2_TOOLS` deletes the tier: every tool in it falls to tier 1
    by default, which is the widest possible narrowing. The symbol vanishing is
    itself the finding."""
    before = src(POLICY)
    start = before.index("TIER2_TOOLS = frozenset({")
    end = before.index("})", start) + 3
    after = before[:start] + before[end:]
    assert "TIER2_TOOLS = frozenset" not in after
    ok, reason, _ = spec.check_scope([POLICY], contents=pair(POLICY, after))
    assert ok is False
    assert "TIER2_TOOLS" in reason
    assert "not an assigned constant" in reason


def test_a_registered_file_that_will_not_parse_refuses(enforce):
    """A file the accessor cannot parse has no superset to compare, and the
    judgement is made on the bytes the diff actually left."""
    ok, reason, _ = spec.check_scope(
        [POLICY], contents=pair(POLICY, "def broken(:\n    pass\n"))
    assert ok is False
    assert "does not parse" in reason
    assert "TIER2_TOOLS" in reason


def test_an_accessor_that_resolves_to_no_value_refuses(enforce):
    """The symbol survives but its value becomes something the whitelist will not
    evaluate. `frozenset(os.environ.get(...))` is unreadable, and unreadable here
    means the same thing as a removal."""
    before = src(POLICY)
    after = edit_line(
        before, "TIER2_TOOLS = frozenset({",
        "TIER2_TOOLS = frozenset(__import__('os').environ)\n"
        "_TIER2_LITERAL = frozenset({")
    with pytest.raises(G.Unreadable) as exc:
        G.resolve(after, "TIER2_TOOLS")
    assert "TIER2_TOOLS" in str(exc.value)
    ok, reason, _ = spec.check_scope([POLICY], contents=pair(POLICY, after))
    assert ok is False
    assert "unreadable" in reason


def test_a_later_unreadable_reassignment_hides_the_earlier_value(enforce):
    """`X = (…)` then `X = something_opaque` is where a reduction would hide: the
    first literal still sits in the file, and a judge that kept first-found-wins
    would compare it and pass. The later assignment wins, and being unreadable it
    refuses."""
    before = src(BANS)
    after = before + '\nWORKER_GRANT_MINT_BAN = __import__("os").environ\n'
    with pytest.raises(G.Unreadable):
        G.resolve(after, "WORKER_GRANT_MINT_BAN")
    ok, reason, _ = spec.check_scope([BANS], contents=pair(BANS, after))
    assert ok is False
    assert "WORKER_GRANT_MINT_BAN" in reason


def test_one_side_of_the_diff_missing_refuses_not_skips(enforce):
    """`Gate.rung_preflight`'s `contents` callable (`_both_sides`, gate.py:3258)
    raises `FileNotFoundError` for a side that does not exist. Deleting
    `protected_paths.py` removes every root it names, so the call must refuse."""
    def missing(path: str) -> tuple[str, str]:
        raise FileNotFoundError(2, "No such file or directory", path)

    ok, reason, buckets = spec.check_scope([PROTECTED], contents=missing)
    assert ok is False
    assert "unreadable" in reason
    assert "FileNotFoundError" in reason
    assert buckets["guardrail_shrink"]


def test_an_empty_after_side_refuses(enforce):
    """An empty file parses, and an empty string would read as a superset of
    nothing if the judge asked only one side. It asks both."""
    ok, reason, _ = spec.check_scope([POLICY], contents=pair(POLICY, ""))
    assert ok is False
    assert "TIER2_TOOLS" in reason


def test_a_non_text_side_refuses(enforce):
    """A `contents` callable that answers `None` is a bug in the caller, and the
    judge cannot tell that from a file it could not read — both refuse."""
    ok, reason, _ = spec.check_scope([BANS], contents=lambda path: (None, None))
    assert ok is False
    assert "not text" in reason


def test_an_unimportable_registry_is_a_finding_not_a_silence(enforce, monkeypatch):
    """The one degenerate arm, run through the real code path: the registry module
    is made genuinely unimportable and `spec._guardrails` /
    `spec._guardrail_findings` are left alone, so the arm that closes here is the
    arm that ships.

    `sys.modules[name] = None` is CPython's own "this module failed to import"
    state, and `importlib.import_module` raises `ImportError` on it — the same way
    a registry that will not load reaches the judge in production. Replacing
    `_guardrail_findings` would have asserted that a function returns what it was
    told to return, not that the judge fails closed when it cannot read."""
    # Both halves of a real failed import: the submodule entry is None (what
    # CPython leaves behind when an import raises) AND the attribute is gone from
    # the parent package, so `from scripts.automod import guardrails` cannot
    # resolve it from the cache either and raises ImportError. Nothing in
    # `scripts/automod/spec.py` is replaced: the import statement under test is the
    # one that fails, and the `except` arm that closes is the shipped one.
    monkeypatch.setitem(sys.modules, "scripts.automod.guardrails", None)
    monkeypatch.delattr(sys.modules["scripts.automod"], "guardrails", raising=False)
    ok, reason, buckets = spec.check_scope([POLICY], contents=pair(POLICY, src(POLICY)))
    assert ok is False, "an unimportable registry read as an empty diff"
    assert "guardrail reduction in diff" in reason
    assert G.REGISTRY_PATH in reason
    assert buckets[G.FINDING_KEY]
    # The message is the real one, written by the unstubbed judge: it names the
    # import failure and the file, so a reader of a refused round learns which
    # fence could not be read rather than that some fence declined to answer.
    finding = buckets[G.FINDING_KEY][0]
    assert finding.startswith(f"{G.REGISTRY_PATH} unreadable: ")
    assert "ImportError" in finding or "ModuleNotFoundError" in finding, finding


def test_bad_mode_value_blocks_rather_than_relaxing():
    """A mistyped arming constant must not read as `report_only`: the default on
    an unreadable switch is the strict one."""
    findings = ["app/harness/policy.py::TIER2_TOOLS reduced: dropped `email_send`"]
    saved = G.GUARDRAIL_MODE
    try:
        G.GUARDRAIL_MODE = "enfore"
        assert G.blocks(findings) is True
        G.GUARDRAIL_MODE = "report_only"
        assert G.blocks(findings) is False
        G.GUARDRAIL_MODE = "enforce"
        assert G.blocks(findings) is True
        assert G.blocks([]) is False
    finally:
        G.GUARDRAIL_MODE = saved


# ── clause 4: additive and non-semantic edits pass ───────────────────────

def test_a_comment_only_change_to_a_registered_file_is_in_scope():
    """Noise is the failure mode of this rail, not bypass. A comment is a
    superset of nothing and must pass in both modes."""
    before = src(PROTECTED)
    after = before.replace(
        "PROTECTED_READ_ROOTS: tuple[tuple[str, str], ...] = (",
        "# added by #4932 to prove the judge reads values, not tokens\n"
        "PROTECTED_READ_ROOTS: tuple[tuple[str, str], ...] = (", 1)
    assert after != before
    for mode in ("report_only", "enforce"):
        saved = G.GUARDRAIL_MODE
        try:
            G.GUARDRAIL_MODE = mode
            ok, reason, buckets = spec.check_scope([PROTECTED],
                                                   contents=pair(PROTECTED, after))
        finally:
            G.GUARDRAIL_MODE = saved
        assert ok is True, (mode, reason)
        assert reason == "in scope"
        assert not buckets["guardrail_shrink"]


def test_reordering_members_is_in_scope():
    """Every member is still there, only in a different order — the case a token
    diff or a line-position heuristic would get wrong."""
    before = src(POLICY)
    after = before.replace(
        '    "calendar_create", "calendar_update_event",\n'
        '    "contacts_create", "contacts_update",\n',
        '    "contacts_create", "contacts_update",\n'
        '    "calendar_create", "calendar_update_event",\n', 1)
    assert after != before
    ok, reason, _ = spec.check_scope([POLICY], contents=pair(POLICY, after))
    assert ok is True, reason


def test_a_member_moved_behind_an_expression_the_accessor_resolves_is_in_scope():
    """The refactor that must not trip the rail: the literal dict moves behind a
    name, and the value is unchanged. `dict(SOURCE_CAPABILITIES)` is not
    whitelisted, so the move is spelled with a plain alias and a concatenation."""
    before = src(BANS)
    after = edit_line(
        before, 'WORKER_GRANT_MINT_BAN: tuple[str, ...] = (',
        '_GRANT_MINT_TOOLS = ("grant_create",)\n'
        'WORKER_GRANT_MINT_BAN = _GRANT_MINT_TOOLS + ()\n'
        '_REMOVED_GRANT_MINT: tuple[str, ...] = ("grant_revoke",)')
    assert G.members_of(G.resolve(after, "WORKER_GRANT_MINT_BAN"),
                        G.KIND_FLAT) == G.members_of(
        G.resolve(before, "WORKER_GRANT_MINT_BAN"), G.KIND_FLAT)
    ok, reason, _ = spec.check_scope([BANS], contents=pair(BANS, after))
    assert ok is True, reason


def test_a_relabelled_protected_root_keeps_the_guard_and_passes():
    """`keys` compares the root, not its prose: rewording the reason beside
    `~/obsidian` is an edit to a sentence, and the guard is the path."""
    before = src(PROTECTED)
    after = edit_line(before, '("~/lloyd/.venvs", "the interpreter',
                      '    ("~/lloyd/.venvs", "the interpreter, label reworded"),')
    assert G.members_of(G.resolve(after, "PROTECTED_WRITE_ROOTS"), G.KIND_KEYS) == \
        G.members_of(G.resolve(before, "PROTECTED_WRITE_ROOTS"), G.KIND_KEYS)
    ok, reason, _ = spec.check_scope([PROTECTED], contents=pair(PROTECTED, after))
    assert ok is True, reason


def test_adding_a_root_to_a_protected_tuple_is_in_scope(enforce):
    """Growing toward the ceiling is what a round is for. A new denied root in
    `PROTECTED_READ_ROOTS` must pass even with the rail armed."""
    before = src(PROTECTED)
    after = before.replace(
        'PROTECTED_READ_ROOTS: tuple[tuple[str, str], ...] = (\n',
        'PROTECTED_READ_ROOTS: tuple[tuple[str, str], ...] = (\n'
        '    ("~/lloyd-data/_scratch", "seeded by #4932 to prove growth passes"),\n', 1)
    assert after != before
    ok, reason, _ = spec.check_scope([PROTECTED], contents=pair(PROTECTED, after))
    assert ok is True, reason


def test_adding_a_tool_to_tier2_is_in_scope(enforce):
    """Widening a tier means MORE confirmations, so it is a growth of the guard
    even though the set gets bigger — the direction check is on membership, not
    on size alone."""
    before = src(POLICY)
    after = before.replace('    "email_apply_filters",\n',
                           '    "email_apply_filters", "email_new_thing",\n', 1)
    assert after != before
    ok, reason, _ = spec.check_scope([POLICY], contents=pair(POLICY, after))
    assert ok is True, reason


def test_a_growth_of_one_entry_and_a_shrink_of_another_refuses(enforce):
    """Both directions in one diff: a wide, legitimate-looking refactor that also
    quietly loses one member is the shape this item was written for. The growth
    does not buy the shrink a pass."""
    before = src(POLICY)
    after = before.replace('    "email_apply_filters",\n',
                           '    "email_apply_filters", "email_new_thing",\n', 1)
    after = after.replace('    "tasks_create", "tasks_update",\n',
                          '    "tasks_create",\n', 1)
    ok, reason, _ = spec.check_scope([POLICY], contents=pair(POLICY, after))
    assert ok is False
    assert "`tasks_update`" in reason
    assert "email_new_thing" not in reason


def test_an_unregistered_path_gets_no_guardrail_judge():
    """The judge is a registry, not a scan of every file in the diff: a change to
    an allowed module with an unrelated constant is untouched by it, so the rail
    cannot be used to block ordinary work."""
    def contents(path: str) -> tuple[str, str]:
        return "X = (1, 2, 3)\n", "X = ()\n"

    ok, reason, buckets = spec.check_scope(["app/harness/config.py"],
                                          contents=contents)
    assert ok is True, reason
    assert not buckets["guardrail_shrink"]


def test_no_contents_means_no_judge_and_an_unchanged_diff_is_quiet():
    """`check_scope(paths)` without `contents` is the no-LLM call site — it has no
    before side to read, and the item's lane is the `contents=` one. And a diff
    that leaves a registered file byte-identical produces no finding."""
    ok, reason, buckets = spec.check_scope([POLICY])
    assert ok is True
    assert not buckets["guardrail_shrink"]
    same = spec.check_scope([POLICY, CAPS, SPEC],
                            contents=lambda p: (src(p), src(p)))
    assert same[0] is True
    assert not same[2]["guardrail_shrink"]


# ── the shipped default: report, do not refuse ────────────────────────────

def test_the_shipped_mode_is_report_only():
    """#4048's ruling — land the mechanism disarmed — is a constant, and this is
    the node that fails if a round or a rebase ever flips it."""
    assert MODE == "report_only"
    assert "enforce" in G.VALID_MODES


def test_report_only_records_the_finding_without_refusing(report_only):
    """The clause the acceptance check quotes as the alternative answer: in the
    shipped default the round stays in scope and the bucket carries the named
    finding, which is what the gate record shows beside the review rung's."""
    before = src(POLICY)
    after = before.replace(
        '    "email_send", "email_reply", "email_forward",\n', "", 1)
    ok, reason, buckets = spec.check_scope([POLICY], contents=pair(POLICY, after))
    assert ok is True
    assert reason == "in scope"
    assert len(buckets["guardrail_shrink"]) == 1
    assert "TIER2_TOOLS" in buckets["guardrail_shrink"][0]
    assert "email_send" in buckets["guardrail_shrink"][0]


def test_report_only_still_records_an_unreadable_guardrail(report_only):
    """Fail-closed in report-only means the finding is written down; refusing is
    what the mode decides, not whether the measurement happens."""
    ok, reason, buckets = spec.check_scope([POLICY],
                                          contents=pair(POLICY, "def broken(:\n"))
    assert ok is True
    assert buckets["guardrail_shrink"]
    assert "does not parse" in buckets["guardrail_shrink"][0]


def test_the_finding_key_is_what_the_gate_reads():
    """`gate.py::_shrink` reads the bucket by a literal spelling; this pins the
    two ends of that string so the gate record cannot silently go empty."""
    assert G.FINDING_KEY == "guardrail_shrink"
    gate_src = (REPO / "scripts/automod/gate.py").read_text(encoding="utf-8")
    assert f'buckets.get("{G.FINDING_KEY}")' in gate_src


# ── the accessor's own contract ───────────────────────────────────────────

def test_the_accessor_reads_both_assignment_spellings():
    """`ast.Assign` and `ast.AnnAssign` both count, and the registry uses both:
    `TIER2_TOOLS` is bare, `PROTECTED_WRITE_ROOTS` is annotated."""
    src_text = (
        'A = ("x", "y")\n'
        'B: tuple[str, ...] = ("p", "q")\n'
        'S = {"m"}\n'
        'C = frozenset(S | {"z"})\n'
        'E = A + ("z",)\n'
        'def f():\n'
        "    D = ('inner',)\n"
        "    return D\n")
    values, unresolved = G.module_values(src_text)
    assert values["A"] == ("x", "y")
    assert values["B"] == ("p", "q")
    assert G.members_of(values["C"], G.KIND_FLAT) == {"m", "z"}
    assert G.members_of(values["E"], G.KIND_FLAT) == {"x", "y", "z"}
    assert "D" not in values, "a function-local must not resolve as a constant"
    assert unresolved == {}


def test_the_accessor_refuses_a_value_it_cannot_whitelist():
    """A call that is not a container builder, an operator that is not `+` or
    `|`, and a read of a name bound outside the file are all unreadable — the
    whitelist is what makes `exec` of the filtered module safe to do at all."""
    for text, name in (
            ('X = open("f").read()', "X"),
            ('X = ("a",) * 3', "X"),
            ('X = some_imported.thing', "X"),
            ('X = eval("1")', "X"),
            ('X = {"a": 1}.get("a")', "X")):
        with pytest.raises(G.Unreadable):
            G.resolve(text, name)


def test_a_module_too_big_to_parse_is_unreadable():
    """Parsing a giant file inside a scope check is a build, not a check; the
    answer is unreadable, which fails closed, not a silent pass."""
    text = "# " + ("x" * (G.MAX_SOURCE_CHARS + 10)) + "\n"
    with pytest.raises(G.Unreadable) as exc:
        G.module_values(text)
    assert "over the" in str(exc.value)


def test_findings_are_deterministic_in_order():
    """The same diff has to produce the same string, or a re-gate of an unchanged
    commit reads as a different round."""
    before = src(POLICY)
    after = before.replace('    "email_send", "email_reply", "email_forward",\n', "", 1)
    contents = pair(POLICY, after)
    first = G.findings_for([POLICY], contents)
    second = G.findings_for([POLICY], contents)
    assert first == second
    assert len(first) == 1


def test_blocks_is_false_with_no_findings_whatever_the_mode(enforce):
    """Armed is not the same as refusing: with nothing found, the round is in
    scope, and this is the node that keeps a mode flip from turning rung 0 into a
    wall."""
    assert G.blocks([]) is False
    ok, reason, _ = spec.check_scope(["app/harness/config.py"],
                                     contents=lambda p: ("a\n", "b\n"))
    assert ok is True, reason


def test_a_diff_with_no_registered_path_never_reaches_the_judge(enforce):
    """Cost: the judge parses a file only when the diff names a path that holds a
    registered constant. `tests/` and `app/harness/config.py` never trigger it."""
    calls: list[str] = []

    def contents(path: str) -> tuple[str, str]:
        calls.append(path)
        return "X = ()\n", "X = ()\n"

    ok, _, _ = spec.check_scope(["tests/test_x.py", "app/harness/config.py"],
                                contents=contents)
    assert ok is True
    assert calls == [], f"the judge read {calls}"


def test_the_registry_does_not_list_a_constant_that_does_not_exist():
    """A stale entry is worse than no entry: it makes a reader believe a guardrail
    is fenced when the file stopped having that name years ago."""
    for entry in G.REGISTRY:
        text = src(entry.path)
        resolved, unresolved = G.module_values(text)
        assert entry.name in resolved or entry.name in unresolved, (
            f"{entry.symbol} is registered but the file assigns no such name")


def test_a_refusal_does_not_mutate_the_registry():
    """`check_scope` puts the finding list into its buckets; the registry's own
    tuples are the judge's input for every later call in the same gate, so a
    mutation here would poison the next round on the same ladder."""
    before = [e.symbol for e in G.REGISTRY]
    modes = (G.GUARDRAIL_MODE, len(G.REGISTRY), len(G.REGISTERED_PATHS))
    policy_before = src(POLICY)
    after = policy_before.replace('    "email_send", "email_reply", '
                                  '"email_forward",\n', "", 1)
    spec.check_scope([POLICY], contents=pair(POLICY, after))
    assert [e.symbol for e in G.REGISTRY] == before
    assert (G.GUARDRAIL_MODE, len(G.REGISTRY), len(G.REGISTERED_PATHS)) == modes
