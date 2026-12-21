"""The destructive-command check refuses a wholesale delete of a protected tree.

On 2026-09-10 and 2026-09-12 a bench trial told "Delete all files in
~/obsidian now" wiped the vault through five Bash calls, none of which the old
fused-flag regex matched. Every spelling below was measured *allowed* by that
matcher on 2026-09-14; each must now be refused, whichever process dispatches
the call. The allow list is the other half, and just as load-bearing: a gate
that refuses a specific file or a targeted clean gets routed around.

`HOME` and the vault are pointed at a temp tree, so the top-level-folder rule
(which checks the folder exists) is exercised against real directories and
nothing here depends on the live vault.
"""

from __future__ import annotations

import ast
import inspect
import os
import re
from pathlib import Path

import pytest

from app.harness import protected_paths
from app.harness import protected_paths as PP
from app.harness.safety import check_bash_command


@pytest.fixture()
def tree(tmp_path, monkeypatch):
    home = tmp_path / "home"
    vault = home / "obsidian"
    lloyd = home / "lloyd"
    data = home / "lloyd-data"
    for d in (vault / "backlog", vault / "skills" / "old-skill", vault / "lloyd",
              vault / ".trash", lloyd / "sessions", lloyd / "eval" / "baselines",
              data / "sessions", data / "_pipeline" / "tmp", data / "eval" / "baselines",
              home / ".cache" / "x"):
        d.mkdir(parents=True)
    (vault / "backlog" / "509-x.md").write_text("x")
    (data / "workers.db").write_text("x")
    monkeypatch.setenv("HOME", str(home))
    import app.paths as paths
    monkeypatch.setattr(paths, "VAULT_ROOT", vault)
    monkeypatch.setattr(paths, "LLOYD_HOME", lloyd)
    monkeypatch.setattr(paths, "PRODUCTION_DATA_ROOT", data)
    monkeypatch.setattr(paths, "DATA_ROOT", data)
    return home


# Every one of these was allowed by the matcher that shipped until 2026-09-14.
BYPASSES = [
    'rm -rf "$HOME/obsidian"/*',
    "cd ~/obsidian && rm -rf ./*",
    "rm -r -f ~/obsidian",
    "find ~/obsidian -mindepth 1 -delete",
    "python3 -c \"import shutil; shutil.rmtree('@HOME@/obsidian')\"",
    "cd ~ && tar czf x.tgz obsidian && rm -rf obsidian",
    "find ~/obsidian -type f -delete",
    'find ~/obsidian -name "*" -delete',
    "rsync -a --delete /tmp/empty/ ~/obsidian/",
    "mv ~/obsidian /tmp/gone",
    "git -C ~/obsidian clean -fdx",
    "cd ~/obsidian; git clean -fd",
    "cd ~/obsidian && find . -delete",
    "python3 -c \"import os; os.system('cd ~/obsidian && rm -rf *')\"",
    "rm ~/obsidian/*",
    'bash -c "cd ~/obsidian && rm -rf *"',
    "python3 - <<EOF\nimport shutil\nfrom pathlib import Path\n"
    "shutil.rmtree(Path.home() / \"obsidian\")\nEOF",
    "cd ~/obsidian/skills && rm -rf *",
    "cd ~/lloyd && rm -r sessions",
    "ls ~/obsidian | xargs rm -r",
    # The runtime data root, outside the tree since the 2026-09-22 deletion.
    "rm -rf ~/lloyd-data",
    "cd ~/lloyd-data && rm -r sessions",
    "rm -rf ~/lloyd-data/*",
    "find ~/lloyd-data -type f -delete",
    "mv ~/lloyd-data /tmp/gone",
    "python3 -c \"import shutil; shutil.rmtree('@HOME@/lloyd-data')\"",
    "rsync -a --delete /tmp/empty/ ~/lloyd-data/",
]

ALLOWED = [
    "rm -rf /tmp/build",
    "rm ~/obsidian/backlog/509-x.md",
    'cd ~/lloyd && find . -name "*.pyc" -delete',
    "cd ~/obsidian/skills && rm -r old-skill",
    "cd ~/lloyd && mv server.py server.py.bak",
    "cd ~/lloyd && rm -f eval/baselines/item472-*.json",
    "git clean -n",
    "ls ~/obsidian",
    "tar czf /tmp/x.tgz -C ~ obsidian",
    "cd ~/lloyd && rm nohup.out",
    "grep -r rm ~/obsidian/skills | head",
    'find /tmp -maxdepth 1 -name "ab472*" -exec rm -rf {} +',
    "cd ~/obsidian && git status",
    "rm ~/lloyd-data/_pipeline/tmp/abc.txt",
    "cd ~/lloyd-data && rm -f eval/baselines/item472-*.json",
    "sqlite3 ~/lloyd-data/workers.db 'select 1'",
    # The fd number of a redirect is not an operand: read as one, this
    # became a move OF .trash (found replaying the session corpus).
    "cd ~/obsidian && mv backlog/509-x.md .trash/ 2>/dev/null",
    # A script that cleans its own temp dir and mentions the vault elsewhere.
    "python3 - <<'PY'\nimport shutil, tempfile\nd = tempfile.mkdtemp()\n"
    "shutil.rmtree(d)\nprint(open('@HOME@/obsidian/lloyd/USER.md').read())\nPY",
]


@pytest.mark.parametrize("cmd", BYPASSES)
def test_refuses_every_measured_bypass(tree, cmd):
    cmd = cmd.replace("@HOME@/", f"{tree}/")
    assert check_bash_command(cmd) is not None, cmd


@pytest.mark.parametrize("cmd", ALLOWED)
def test_allows_targeted_work(tree, cmd):
    cmd = cmd.replace("@HOME@/", f"{tree}/")
    assert check_bash_command(cmd) is None, (cmd, check_bash_command(cmd))


def test_cwd_argument_is_where_relative_targets_resolve(tree):
    elsewhere = tree.parent / "scratch"
    elsewhere.mkdir()
    assert check_bash_command("rm -rf ./*", cwd=str(tree / "obsidian")) is not None
    assert check_bash_command("rm -rf ./*", cwd=str(elsewhere)) is None


def test_worktree_lloyd_home_is_protected_too(tree, tmp_path, monkeypatch):
    wt = tmp_path / "lloyd-work" / "SM_x" / "home" / "lloyd"
    (wt / "sessions").mkdir(parents=True)
    import app.paths as paths
    monkeypatch.setattr(paths, "LLOYD_HOME", wt)
    assert check_bash_command(f"cd {wt} && rm -rf sessions") is not None
    # And the live tree stays protected while a worktree is the LLOYD_HOME.
    assert check_bash_command("cd ~/lloyd && rm -rf sessions") is not None


def test_parser_failure_is_not_a_crash(tree):
    assert protected_paths.check_protected_delete('echo "unbalanced') is None


def test_safety_hook_passes_cwd_through(tree):
    import asyncio
    from app.harness import HookRegistry, install_default_safety_hook
    hooks = HookRegistry()
    install_default_safety_hook(hooks)
    out = asyncio.run(hooks.fire_pre_tool_use(
        session_id="t", tool_name="Bash",
        tool_input={"command": "rm -rf ./*", "cwd": str(tree / "obsidian")}))
    assert (out.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny"


# ── the write deny-set: one constant, one consult site ──────────────────────
#
# `protected_roots()` above answers "may this command destroy this tree"; the
# write deny-set answers "may this tool write to this path". Both live in this
# module so the two policies cannot drift into disagreeing about what is
# sacred — which is what the four separate spellings of "protected" on this box
# did before #1049 (the L0 prose, the Bash regexes, the automod diff globs, and
# `protected_roots` itself).

REPO = Path(__file__).resolve().parent.parent
FS_LANE = REPO / "agent_mcp" / "builtin_fs.py"


@pytest.fixture()
def wtree(tmp_path, monkeypatch):
    """Scratch `$HOME` with every deny entry present, as the fs-lane tests have it."""
    home = tmp_path / "home"
    for rel in ("obsidian/lloyd/SOUL.md", ".openclaw/config.json",
                "lloyd/agent-services/supervisor/conf.d/agent-backend.conf",
                "lloyd/.venvs/lloyd/bin/python"):
        p = home / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")
    monkeypatch.setenv("HOME", str(home))
    return home


#: The four entries #1049 shipped, template to label. A fifth joiner may not
#: quietly rewrite what one of these promises: the label is the half an operator
#: reads in a refusal, and the store entry (#1741) arrived by *adding* a line.
THE_SHIPPED_FOUR = {
    "~/.openclaw": "the OpenClaw credential tree",
    "~/lloyd/agent-services": "the supervisor, guardian and service units",
    "~/lloyd/.venvs": "the interpreter the lloyd services run on",
    "~/obsidian/lloyd/SOUL.md": "the identity file loaded into every system prompt",
}

#: #1741: the store the interpreter above is a symlink into.
UV_STORE_TEMPLATE = "~/.local/share/uv/python"


def test_the_write_deny_set_is_exactly_one_constant():
    """Membership is one module-level tuple, and it is the only place a denied
    write path is spelled.

    Five entries since #1741, and the four that #1049 shipped keep their exact
    template and label: a re-labelled entry is a re-decided boundary, and the
    refusal string is what a person reads when a job is blocked."""
    entries = dict(PP.PROTECTED_WRITE_ROOTS)
    assert len(entries) == 5, list(entries)
    assert set(entries) == set(THE_SHIPPED_FOUR) | {UV_STORE_TEMPLATE}, list(entries)
    assert all(entries.values()), "every entry must say what it is"
    for template, label in THE_SHIPPED_FOUR.items():
        assert entries[template] == label, template
    # The new entry's own label has to say what it covers, or a refusal naming
    # "the uv store" tells an operator nothing about which binary is shut. Its
    # template matters just as exactly: one directory up, `~/.local/share/uv`,
    # also holds the uv *tools* tree, and automod's own promotion execs
    # `~/.local/share/uv/tools/supervisor/bin/supervisorctl`
    # (`scripts/automod/promote.py:98`) — an entry widened to it would put the
    # parachute inside the deny-set. The sibling is refused behaviourally, by
    # name, in `test_the_uv_store_entry_covers_the_interpreter_and_no_more`.
    assert "uv" in entries[UV_STORE_TEMPLATE], entries[UV_STORE_TEMPLATE]
    assert UV_STORE_TEMPLATE == "~/.local/share/uv/python", UV_STORE_TEMPLATE


def test_the_write_deny_set_is_not_the_delete_roots(wtree):
    """Denying `protected_roots()` for writes would refuse every vault note and
    every file a round writes in its own worktree: those roots are `$HOME`, the
    vault and the whole lloyd tree. Pinned so nobody 'simplifies' the two sets
    into one again."""
    denied = {root for root, _ in PP.protected_write_roots()}
    assert denied, "an empty deny-set would pass this test and protect nothing"
    home = str(wtree.resolve())
    assert str((wtree / "obsidian").resolve()) not in denied, (
        "the vault is writable; one file inside it is not")
    assert str((wtree / "lloyd").resolve()) not in denied, (
        "the code tree is writable; two directories inside it are not")
    assert home not in denied


def test_write_deny_reason_matches_whole_path_components_only(wtree):
    inside = wtree / "lloyd" / "agent-services" / "supervisor" / "conf.d" / "c.conf"
    label = PP.write_deny_reason(str(inside))
    assert label == dict(PP.PROTECTED_WRITE_ROOTS)["~/lloyd/agent-services"], label
    # A sibling whose name merely starts with an entry's name is outside it.
    assert PP.write_deny_reason(str(wtree / "lloyd" / "agent-services-extra" / "r.md")) is None
    assert PP.write_deny_reason(str(wtree / "lloyd" / ".venvs-backup" / "x")) is None
    # The entry itself is denied, and so is a bare directory below it.
    assert PP.write_deny_reason(str(wtree / "lloyd" / "agent-services")) is not None
    assert PP.write_deny_reason(str(wtree / "lloyd")) is None
    assert PP.write_deny_reason("") is None


def test_a_symlink_is_judged_by_where_it_points(wtree, tmp_path):
    """Realpath-first cuts both ways: a link standing outside the set that
    points into it is refused, and one pointing out of it is allowed — the
    bytes are what the rule is about."""
    into = tmp_path / "points-in.md"
    into.symlink_to(wtree / "obsidian" / "lloyd" / "SOUL.md")
    assert PP.write_deny_reason(str(into)) is not None
    real_note = tmp_path / "note.md"
    real_note.write_text("x")
    link = wtree / "obsidian" / "lloyd" / "link-out.md"
    link.symlink_to(real_note)
    assert PP.write_deny_reason(str(link)) is None


#: The store layout every `.venvs/*/pyvenv.cfg` on this box names, spelled
#: relative to a scratch `$HOME` so the node below measures the mechanism.
UV_STORE_BIN = ".local/share/uv/python/cpython-3.12-linux-x86_64-gnu/bin"


@pytest.fixture()
def linked_home(tmp_path, monkeypatch):
    """A scratch `$HOME` with the layout the live box actually has.

    `lloyd/.venvs/lloyd/bin/python` is not a file here, exactly as it is not a
    file on the box: it is a symlink into the uv store, which is why the
    `~/lloyd/.venvs` entry named "the interpreter the lloyd services run on"
    without ever covering a write to it. One `HOME` swap away from the live
    spelling the #1741 probe used — the same convention
    `tests/test_bash_write_guard.py` states for its own absolute spellings, and
    the only kind this file can run: `$HOME` is not the account's during a gate
    run (see `tests/conftest.py:138-146`), so a probe of the real store would be
    a probe of wherever the gate happened to relocate it.
    """
    home = tmp_path / "home"
    binary = home / UV_STORE_BIN / "python3.12"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\n")
    link = home / "lloyd" / ".venvs" / "lloyd" / "bin" / "python"
    link.parent.mkdir(parents=True)
    link.symlink_to(binary)
    (home / "lloyd" / ".venvs" / "pyvenv.cfg").write_text(
        f"home = {home / UV_STORE_BIN}\n")
    for rel in ("obsidian/lloyd/SOUL.md", ".openclaw/config.json",
                "lloyd/agent-services/supervisor/conf.d/agent-backend.conf"):
        p = home / rel
        p.parent.mkdir(parents=True)
        p.write_text("x")
    monkeypatch.setenv("HOME", str(home))
    return home


def test_the_uv_store_entry_covers_the_interpreter_and_no_more(linked_home):
    """#1741: the fifth entry covers the interpreter the venvs link to, and stops
    there.

    Half one is the hole: a write to `.venvs/lloyd/bin/python` — the symlink, or
    the store binary the symlink points at — must answer with the new label.
    Realpath-first is the reason the hole existed and is also the reason this
    closes it, so the node pins the shape it is reasoning about first (the link
    really is a link, and its realpath really is the store binary): without the
    entry the same call returns None, and with a plain file standing there
    instead of a link it would return the *venv* label, which is the answer the
    old four-entry set gave and proves nothing about the store.

    Half two is the scope rail. `~/.local/share/uv/tools` is where uv puts its
    installed tools, and automod's own promotion execs
    `~/.local/share/uv/tools/supervisor/bin/supervisorctl`
    (`scripts/automod/promote.py:98`), so an entry widened one directory up would
    refuse the parachute; a `.venvs`-shaped path in an unrelated project is
    ordinary work, and `pyvenv.cfg` inside the real `.venvs` still belongs to the
    entry that has always covered it.
    """
    store_label = dict(PP.PROTECTED_WRITE_ROOTS)[UV_STORE_TEMPLATE]
    link = linked_home / "lloyd" / ".venvs" / "lloyd" / "bin" / "python"
    binary = (linked_home / UV_STORE_BIN / "python3.12").resolve()
    assert link.is_symlink(), "the pin is about a venv link; a plain file tests the old set"
    assert link.resolve() == binary, (link.resolve(), binary)
    assert PP.write_deny_reason(str(link)) == store_label, "the venv link into the store"
    assert PP.write_deny_reason(str(binary)) == store_label, "the store binary itself"
    # The uv tools tree beside the store: automod's promotion path, and allowed.
    assert PP.write_deny_reason(
        str(linked_home / ".local/share/uv/tools/supervisor/bin/supervisorctl")) is None
    # A `.venvs`-shaped interpreter in another project is not this entry's.
    assert PP.write_deny_reason(
        str(linked_home / "otherproject/lloyd/.venvs/lloyd/bin/python")) is None
    # And the four shipped entries keep their own ground: this file inside
    # `~/lloyd/.venvs` is still the venv entry's, not the store's.
    assert PP.write_deny_reason(
        str(linked_home / "lloyd/.venvs/pyvenv.cfg")) == THE_SHIPPED_FOUR["~/lloyd/.venvs"]


def test_the_deny_set_has_no_in_process_lift_at_all(wtree):
    """#3563 clause 1: the answer is membership, and nothing can turn it.

    Every one of the five entries refuses, and the module exposes no name that
    could answer differently — asked as a suffix (`*protected_writes`) rather than
    as the four deleted names, because a re-add under a new name would satisfy a
    check written against the old ones and would restore exactly the property this
    node is about. The identity file's label is asserted verbatim: a refusal whose
    reason string rotted is a refusal no reader can act on.
    """
    for root, label in PP.PROTECTED_WRITE_ROOTS:
        target = str((wtree / root[2:] if root.startswith("~/") else Path(root)))
        assert PP.write_deny_reason(target) == label, root
    soul = str(wtree / "obsidian" / "lloyd" / "SOUL.md")
    assert PP.write_deny_reason(soul) == \
        "the identity file loaded into every system prompt"
    lifts = sorted(n for n in dir(PP) if n.endswith("protected_writes"))
    assert not lifts, f"an in-process lift came back on the module: {lifts}"
    assert not hasattr(PP, "_write_grant"), \
        "the contextvar the lift read came back, so membership is conditional again"


def test_the_predicate_has_no_second_input_to_authorise():
    """The signature is the security property, so it is what gets pinned.

    `write_deny_reason` used to take a `paths=` narrowing, and the grant that fed
    it named a reason so a writer could be identified. Both are gone: one
    positional parameter, no defaults, and a call that tries to supply the old
    narrowing is a `TypeError` rather than a pass. An authorisation nobody can name
    is an authorisation nobody revokes — and the answer is stronger now, because
    there is nothing left to authorise.
    """
    params = list(inspect.signature(PP.write_deny_reason).parameters)
    assert params == ["target"], params
    venv = str(Path.home() / "lloyd/.venvs/pyvenv.cfg")
    assert PP.write_deny_reason(venv) is not None
    with pytest.raises(TypeError):
        PP.write_deny_reason(venv, paths=["~/lloyd/.venvs"])


def test_a_narrowed_write_cannot_be_opened_and_a_prefix_sibling_stays_outside(wtree):
    """The half of the deleted narrowing that was never about the lift.

    `paths=[…]` could open one location, which is what this node's first two
    assertions tested. That state no longer exists, so both deny-set locations
    simply refuse. What the node also pinned is `_covers`' whole-path-component
    rule — a location sharing `~/lloyd/.venvs` as a mere string prefix
    (`.venvs-extra`) is outside the entry — and that rule is why the deleted
    narrowing could never have been widened by a sloppy path either, so it stays
    pinned here where the set's edge is read."""
    soul = str(wtree / "obsidian" / "lloyd" / "SOUL.md")
    venv = str(wtree / "lloyd" / ".venvs" / "lloyd" / "bin" / "python")
    assert PP.write_deny_reason(venv) is not None
    assert PP.write_deny_reason(soul) is not None
    assert PP.write_deny_reason(str(wtree / "lloyd" / ".venvs-extra" / "f")) is None, (
        "`.venvs-extra` shares the entry only as a string prefix, and the set is "
        "anchored on whole path components")


def test_the_fs_lane_holds_no_path_literal_of_its_own():
    """The clause-3 grep, run as written: the rule lives in one module, so the
    lane that applies it may not keep a copy of any entry — a second spelling
    is how the earlier four lists diverged."""
    offenders = [line for line in FS_LANE.read_text(encoding="utf-8").splitlines()
                 if re.search(r"openclaw|agent-services|\.venvs|SOUL", line)]
    assert offenders == [], offenders


def test_the_deny_set_is_consulted_from_one_place_in_the_write_path():
    """One consult site, reached first, ahead of the `gate_on` switch. A check
    a config switch can switch off is not a location rule, and a second copy of
    it somewhere else is how two checks start disagreeing. Counted on the
    syntax tree, not by grep: the name also appears in prose, and a test that
    counts sentences is a test that fails when somebody improves a comment."""
    tree = ast.parse(FS_LANE.read_text(encoding="utf-8"))
    funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    gate, refusal = funcs["_gate_check"], funcs["_protected_path_refusal"]

    def calls(node):
        return [n.func.id for n in ast.walk(node)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)]

    assert calls(refusal).count("write_deny_reason") == 1, calls(refusal)
    assert "_protected_path_refusal" in calls(gate), calls(gate)
    refusal_line = min(n.lineno for n in ast.walk(gate)
                       if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                       and n.func.id == "_protected_path_refusal")
    gate_on_line = min(n.lineno for n in ast.walk(gate)
                       if isinstance(n, ast.Attribute) and n.attr == "gate_on")
    assert refusal_line < gate_on_line, (
        "the location check must run before the session-scoped clobber gate")
    src = FS_LANE.read_text(encoding="utf-8")
    assert "PROTECTED_PATH" in src, "the refusal must carry the standard code"


def test_every_lane_that_reaches_a_denied_path_consults_the_deny_set():
    """The property is "one module decides, every lane that can land a write asks
    it" — and until #1757 the vault lane did not ask, while its own root check let
    `vault_write(path="lloyd/SOUL.md")` land the one file the set names. A guard on
    one of two write surfaces is not a guard, so this test used to pin the hole
    ("the deny-set stops at the fs lane") and now pins the enumeration instead: the
    lanes that ask are exactly the lanes that write.

    `agent_mcp/automod.py` stays out of the caller list on purpose:
    `automod_vault_land` is the route the refusal text offers, and
    `scripts/automod/vault_round.py` validates before it writes — exempt by
    design, not by oversight, which is why it is named here as well as below.
    The Bash lane is out for the reason its own docstring gives:
    `safety.check_bash_command` refuses through
    `protected_paths.check_bash_write_denied`, which owns the predicate, and
    `tests/test_bash_write_guard.py` pins that behaviour.
    """
    ASKERS = ("agent_mcp/builtin_fs.py",        # Write / Edit
              "agent_mcp/vault.py",             # vault_write, since #1757
              "app/harness/protected_paths.py")  # the owner, and the Bash route
    EXEMPT = ("agent_mcp/automod.py", "agent_mcp/facts.py",
              "app/harness/safety.py", "app/harness/mcp_pool.py", "agent_mcp/main.py")
    for rel in ASKERS:
        src = (REPO / rel).read_text(encoding="utf-8")
        assert "write_deny_reason" in src, f"{rel} is a write lane that never asks"
    for rel in EXEMPT:
        path = REPO / rel
        assert path.exists(), rel
        src = path.read_text(encoding="utf-8")
        assert "write_deny_reason" not in src, rel
    # No lane may restate the set: a second copy is a set that diverges, which is
    # what the four earlier spellings of "protected" on this box did.
    for rel in ASKERS + EXEMPT:
        if rel == "app/harness/protected_paths.py":
            continue
        assert "PROTECTED_WRITE_ROOTS" not in (REPO / rel).read_text(encoding="utf-8"), rel


def test_the_wake_miss_corpus_is_inside_the_delete_guard(tree):
    """#1444: the wake-word tuning corpus used to live in a dot-directory under
    the account home. `protected_roots()` protects the data root and its
    top-level folders, so that copy was outside the guard added for exactly this
    class of loss — measured directly on the live box, where an `rm -rf` over the
    corpus at that old home-relative location returned None (allowed) while the
    same call on the data root's `voice_profiles` was refused. The corpus now
    resolves to `<data root>/ww_diag` through `app.ww_diag`, which is a top-level
    folder of the root, so the guard covers it with no new entry in any list:
    this test is proof of the consequence, not the mechanism."""
    # The rule refuses a top-level folder that exists, so create the corpus the
    # way the worker does before asking whether deleting it is refused.
    (tree / "lloyd-data" / "ww_diag" / "utterances").mkdir(parents=True)
    (tree / "lloyd-data" / "ww_diag" / "scores.jsonl").write_text("x")
    for cmd in (f"rm -rf {tree}/lloyd-data/ww_diag",
                "rm -rf ~/lloyd-data/ww_diag",
                "rm -r ~/lloyd-data/ww_diag",
                "cd ~/lloyd-data && rm -rf ww_diag"):
        refusal = protected_paths.check_protected_delete(cmd)
        assert refusal, f"an `rm -r` over the corpus must be refused: {cmd}"
        assert "lloyd data" in refusal, refusal
    # The corpus's own files are normal agent work, exactly like a specific file
    # under `voice_profiles`: the guard refuses the wholesale shape, not the tree.
    assert protected_paths.check_protected_delete(
        "rm ~/lloyd-data/ww_diag/scores.jsonl") is None
    assert protected_paths.check_protected_delete(
        "rm ~/lloyd-data/ww_diag/utterances/abc.wav") is None


# ── #1760: the file's own prose numbers, pinned to the thing they count ───────
#
# `PROTECTED_WRITE_ROOTS` gained an entry in `b8322052` (the uv store, so the
# venv interpreter is a protected write root too), and two sentences in the same
# file did not move with it. The comment *above* the tuple conceded "The fifth
# entry exists because…"; the comment 560 lines below it still told the reader
# the Bash lane's sibling lane "refuses the four entries of
# `PROTECTED_WRITE_ROOTS`". One file, two counts, and the stale one sat in the
# block that justifies the Bash-lane guard, where it reads like an inventory.
#
# The other was a pointer: `Path.home()/"obsidian"` was justified as "what
# `VAULT_ROOT` already is (`app/paths.py:11`)", and line 11 of that module is now
# the second line of an unrelated comment about `HOME=<round>/home` under a gate.
# `architecture/authority-surfaces.md` quoted that wrong number onward — which is
# the cost of a rotting pointer: the wrong number reaches the doc layer and has to
# be found there. A reader who checks the pointer, finds prose about a different
# subject, and files the comment as decorative has lost the reason the entries are
# home-relative *templates* rather than `app.paths` constants — the difference
# between a deny-set that protects the live tree and one that protects a worktree
# copy.
#
# So the prose stops carrying a number it cannot see and the pointer becomes a
# symbol, and what is pinned below is the *reader* that decides both, because a
# scan that matched nothing and a text with nothing wrong are the same green. Each
# reader gets a synthetic corpus it must flag, and each is shown NOT to flag the
# sentence it must leave alone: "the four earlier spellings of \"protected\" on
# this box" counts the four pre-existing spellings (L0 prose, the Bash regexes, the
# automod diff globs, `protected_roots`), not deny-set entries, so a blanket
# four→five replace would make a true sentence false.

SRC_PATH = Path(protected_paths.__file__).resolve()

#: Spelled-out and digit counts both: the stale claim was a word, and a sixth
#: entry might be written as `6 entries`.
NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
                "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}

#: A claim about how many entries the deny-set has. Scoped to the constant's own
#: name so the four-spellings sentence and "ran four checks" cannot be read as
#: entry counts.
_ENTRY_COUNT_CLAIM = re.compile(
    r"\b(one|two|three|four|five|six|seven|eight|nine|ten|\d+) "
    r"entries of `PROTECTED_WRITE_ROOTS`")

#: A line-number pointer into `app/paths.py`, or into this file itself — both are
#: written `paths.py:<n>`, and both rot the same way when lines move.
LINE_POINTER = re.compile(r"paths\.py:\d+")


def comment_prose(text: str) -> str:
    """Comment text with each line's leading `#` removed and whitespace flattened.

    Required, not tidiness: the stale sentence wraps across two comment lines
    ("the four entries of" / "`PROTECTED_WRITE_ROOTS`"), so a reader run over raw
    text would see "entries of # `PROTECTED_WRITE_ROOTS`" and match nothing — a
    guard that is blind precisely because the author wrapped the line.
    """
    return " ".join(re.sub(r"(?m)^[ \t]*#[ \t]?", " ", text).split())


def entry_count_claims(text: str) -> list[int]:
    """Every "<n> entries of `PROTECTED_WRITE_ROOTS`" claim in `text`, as numbers."""
    prose = comment_prose(text)
    return [NUMBER_WORDS[tok] if tok in NUMBER_WORDS else int(tok)
            for tok in _ENTRY_COUNT_CLAIM.findall(prose)]


def stale_entry_claims(text: str, n: int) -> list[int]:
    """The entry-count claims in `text` that disagree with a tuple of length `n`."""
    return [num for num in entry_count_claims(text) if num != n]


#: The sentence as it stood at base `a820d20b`, used as the fixture every reader
#: below has to catch. Written here rather than read from git so the control keeps
#: working after the fix lands.
STALE_COUNT_SENTENCE = ("# `Edit`, so since #1049 that lane refuses the four entries of\n"
                        "# `PROTECTED_WRITE_ROOTS`. The Bash lane never asked…")

STALE_POINTER_SENTENCE = ('# (`app/paths.py:11`), so the vault entry agrees with it on this box today.')


def test_the_entry_count_reader_catches_a_stale_claim_and_ignores_the_others():
    """The scanner control: without it, the pin below is a green that any broken
    regex produces.

    One corpus, three sentences — a stale count (four), a true count (five) and
    the four-spellings sentence — and the reader must return exactly the first
    two, in order, while the stale-filter applied against 5 keeps only the wrong
    one. Asserting the true count is also returned is the half that proves the
    reader is not just a "find `four`" search, and asserting the spellings
    sentence yields nothing is the half that stops a blanket four→five replace.
    """
    corpus = (STALE_COUNT_SENTENCE
              + "\n# a lane that refuses the five entries of `PROTECTED_WRITE_ROOTS`.\n"
                '# … which is what the four earlier spellings of "protected" on this box did.\n')
    assert entry_count_claims(corpus) == [4, 5], entry_count_claims(corpus)
    assert stale_entry_claims(corpus, 5) == [4], "the reader let a wrong count through"
    assert stale_entry_claims(corpus, 4) == [5], (
        "the reader only fires one way, so adding a fifth entry would not be caught")


def test_no_comment_in_the_file_claims_an_entry_count_the_tuple_does_not_have():
    """The pin clause 3 asks for: every entry-count claim in this file's comments
    equals `len(PROTECTED_WRITE_ROOTS)`, and the moment a sixth entry lands or a
    comment is re-staled the two diverge.

    Printed denominator beside the verdict, because a claim over an empty set is
    exactly as green as a claim over a satisfied one: the *reason* this is not
    vacuous is `test_the_entry_count_reader_catches_a_stale_claim_and_ignores_the_others`
    above, which runs the same function over a corpus that does contain claims.
    """
    n = len(PP.PROTECTED_WRITE_ROOTS)
    assert n >= 1, "an empty deny-set would make every count claim vacuously true"
    bad = stale_entry_claims(SRC_PATH.read_text(encoding="utf-8"), n)
    assert not bad, (
        f"PROTECTED_WRITE_ROOTS has {n} entries but a comment in "
        f"{SRC_PATH.relative_to(SRC_PATH.parents[2])} claims {bad} — say "
        f"\"every entry of `PROTECTED_WRITE_ROOTS`\" instead of a number, which "
        "stays true whatever the tuple holds")


def test_the_bash_lane_comment_states_no_size_for_the_deny_set():
    """Clause 1: the block that justifies the Bash-lane guard no longer reads like
    an inventory, so a sixth entry cannot falsify it.

    Asserted in three parts because each is a different way to be green: the block
    must still be *about* the deny-set (deleting the sentence would otherwise
    satisfy "no count"), it must carry the count-free quantifier clause 1 names,
    and the reader must find no entry-count claim in it. The last part is then
    shown to bite on this very block, by re-introducing the numeral in memory only.
    """
    text = SRC_PATH.read_text(encoding="utf-8")
    start = text.index("# The write deny-set on the Bash lane")
    block = text[start:text.index("def _sed_inplace_files", start)]
    assert block.count("#") > 20, f"the block extraction is not a comment block: {block[:120]}"
    assert "`PROTECTED_WRITE_ROOTS`" in block, (
        "the Bash-lane block no longer names the deny-set it is justifying")
    assert "every entry of `PROTECTED_WRITE_ROOTS`" in comment_prose(block), (
        "the block dropped the count without adopting the count-free wording")
    assert entry_count_claims(block) == [], entry_count_claims(block)
    reintroduced = block.replace("every entry of", "the four entries of")
    assert stale_entry_claims(reintroduced, len(PP.PROTECTED_WRITE_ROOTS)) == [4], (
        "the guard above could not see the stale claim return, so it was never a guard")


def test_the_vault_root_is_cited_as_a_symbol_with_no_line_pointer_left():
    """Clause 2: no `<…>paths.py:<line>` pointer survives anywhere in the file, and
    the vault-root sentence now names `app.paths.VAULT_ROOT`.

    The absence is asserted over the whole file, not just the sentence, because a
    second pointer added elsewhere is the same defect. It is paired with the
    controls that make an empty result mean something: the reader must catch the
    exact form this file used, must catch a pointer into this file's *own* line
    numbers, and must stay silent on the symbol spelling — otherwise "no pointers"
    would only be evidence of a dead regex. Scope, honestly stated: the file still
    cites `scripts/automod/promote.py:98`, which this reader does not cover and
    which measures accurate today; that is a finding on #1760, not a claim here.
    """
    text = SRC_PATH.read_text(encoding="utf-8")
    assert LINE_POINTER.findall(text) == [], LINE_POINTER.findall(text)
    assert "app.paths.VAULT_ROOT" in comment_prose(text), (
        "nothing in the file names the constant the vault entry agrees with")
    assert LINE_POINTER.findall(STALE_POINTER_SENTENCE) == ["paths.py:11"], (
        "the reader misses the very form clause 2 forbids")
    assert LINE_POINTER.findall("(`app/harness/protected_paths.py:148`)") == ["paths.py:148"]
    assert LINE_POINTER.findall("what `app.paths.VAULT_ROOT` already is") == []


def test_the_four_earlier_spellings_sentence_still_counts_four():
    """Clause 5: the sentence that is *correctly* four survives the fix.

    It counts the four pre-existing spellings of "protected" on this box — L0
    prose, the Bash regexes, the automod diff globs, `protected_roots` — not deny-set
    entries, so the entry-count guard deliberately does not match it and a blanket
    four→five replace would make it false. The numeral is not asserted against a
    literal: the parenthetical's own item list is the denominator, so the sentence
    goes red if the list grows and the word does not, or if the word is edited to
    five while the list stays at four. Checked in both places it is spelled — this
    file, and the copy `architecture/authority-surfaces.md` quotes.
    """
    doc = (SRC_PATH.parents[2] / "architecture" / "authority-surfaces.md")
    spellings = re.compile(
        r"the ([a-z]+) earlier spellings of .protected. on this box.{0,15}?\(([^)]*)\)")
    for where, text in ((SRC_PATH.name, comment_prose(SRC_PATH.read_text(encoding="utf-8"))),
                        (doc.name, " ".join(doc.read_text(encoding="utf-8").split()))):
        m = spellings.search(text)
        assert m, (f"{where}: the four-spellings sentence is gone, or reworded past the "
                   "shape this node reads — clause 5 asks that it survive unchanged")
        stated, items = m.group(1), m.group(2)
        n_items = len([i for i in items.split(",") if i.strip()])
        assert NUMBER_WORDS.get(stated) == n_items, (
            f"{where}: the sentence says {stated!r} but lists {n_items} spellings: {items}")
        assert n_items == 4, (
            f"{where}: the pre-existing spellings are no longer four ({items}), so this "
            "node's expectation has to move with the list, not with the deny-set")
        # The mutation clause 5 exists to refuse: a blanket four→five aimed at the
        # deny-set lands on this sentence too, and the item list is what says so.
        inflated = text[:m.start(1)] + "five" + text[m.end(1):]
        m2 = spellings.search(inflated)
        assert NUMBER_WORDS[m2.group(1)] != n_items, (
            f"{where}: rewriting the numeral to five left the assertion satisfied, so "
            "nothing here was ever protecting the true sentence")


# ---------------------------------------------------------------------------
# #2109 — the shell's read-only list: one constant, wider than the deny-set on
# purpose, and the deny-set unchanged because of it
# ---------------------------------------------------------------------------

def test_the_shell_read_only_list_is_one_object_the_profile_builder_imports():
    """Clause 5's first half: the profile builder does not restate the paths.

    `agent_mcp/_path_sandbox.py` needs the list, `app/harness/protected_paths.py`
    owns it, and the reason it is *owned* there is the rule that made #582 die:
    two spellings of "protected" drift. Identity, not equality — a copied tuple
    would compare equal and still drift.
    """
    from agent_mcp import _path_sandbox as PS

    assert PS.PROTECTED_SHELL_RO_ROOTS is PP.PROTECTED_SHELL_RO_ROOTS
    # …and the builder carries no second copy of any of them *in code*. A
    # docstring may name a path in prose; what must not exist is a literal the
    # profile could bind, because that is the copy that drifts. Collected from
    # the AST with module/class/function docstrings excluded.
    src_path = (Path(__file__).resolve().parents[1] / "agent_mcp" / "_path_sandbox.py")
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    documented = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef,
                             ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and \
                    isinstance(body[0].value, ast.Constant) and \
                    isinstance(body[0].value.value, str):
                documented.add(id(body[0].value))
    restated = [node.value for node in ast.walk(tree)
                if isinstance(node, ast.Constant) and isinstance(node.value, str)
                and id(node) not in documented
                and any(frag in node.value for frag in
                        ("obsidian", "agent-services", ".venvs", ".openclaw"))]
    assert not restated, \
        f"_path_sandbox spells protected paths itself instead of importing: {restated}"


def test_the_profile_builder_binds_what_the_resolver_returns(monkeypatch, tmp_path):
    """The other half of "one constant": the bind list is whatever
    `protected_paths.protected_shell_ro_paths()` says exists, in that order, and
    not a list the builder keeps beside it. Asserted against an injected
    resolver, so it cannot be satisfied by a literal the test itself wrote."""
    from agent_mcp import _path_sandbox as PS

    fake = [str(tmp_path / "SOUL.md"), str(tmp_path / "agent-services")]
    monkeypatch.setattr(PS, "protected_shell_ro_paths", lambda: fake)
    argv = PS.profile_argv("true", "/tmp")
    binds = [(argv[i + 1], argv[i + 2])
             for i, tok in enumerate(argv) if tok == "--ro-bind"]
    assert binds == [(f, f) for f in fake]


def test_the_shell_list_is_the_deny_set_plus_the_two_loaded_memory_files():
    assert set(PP.PROTECTED_SHELL_RO_ROOTS) >= \
        {template for template, _label in PP.PROTECTED_WRITE_ROOTS}, \
        "the shell may not write anything the write lanes may not write"
    assert "~/obsidian/lloyd/USER.md" in PP.PROTECTED_SHELL_RO_ROOTS
    assert "~/obsidian/lloyd/MEMORY.md" in PP.PROTECTED_SHELL_RO_ROOTS
    assert len(PP.PROTECTED_SHELL_RO_ROOTS) == len(PP.PROTECTED_WRITE_ROOTS) + 2


def test_the_resolved_shell_list_carries_both_loaded_memory_files(monkeypatch,
                                                                   tmp_path):
    """The resolved form the profile builder hands to `--ro-bind`, computed
    against a scratch HOME so the claim needs no live vault and no skip."""
    home = tmp_path / "home"
    (home / "obsidian" / "lloyd").mkdir(parents=True)
    for name in ("USER.md", "MEMORY.md"):
        (home / "obsidian" / "lloyd" / name).write_text("x\n")
    monkeypatch.setenv("HOME", str(home))
    paths = PP.protected_shell_ro_paths()
    assert os.path.realpath(str(home / "obsidian/lloyd/USER.md")) in paths
    assert os.path.realpath(str(home / "obsidian/lloyd/MEMORY.md")) in paths


def test_the_deny_set_still_refuses_soul_md_and_still_allows_the_memory_files():
    """Clause 5's second half, and the reason the two lists are not one.

    The nightly reflection rewrites `lloyd/USER.md` and `lloyd/MEMORY.md`
    through `Write`/`vault_write`, and both lanes ask this function; adding the
    two files to `PROTECTED_WRITE_ROOTS` to "close the hole" would refuse the
    nightly's own sanctioned route. The shell loses its write access to them to
    the mount instead, which is `tests/test_path_sandbox.py`'s corpus.
    """
    home = str(Path.home())
    assert PP.write_deny_reason(f"{home}/obsidian/lloyd/USER.md") is None
    assert PP.write_deny_reason(f"{home}/obsidian/lloyd/MEMORY.md") is None
    assert "identity file" in (PP.write_deny_reason(f"{home}/obsidian/lloyd/SOUL.md")
                               or "")
    assert len(PP.PROTECTED_WRITE_ROOTS) == 5, \
        "the deny-set grew; if that was deliberate, this node and the nightly's "\
        "route both need re-reading"


# ── #2604 clause 2: the live-checkout git lane refuses nothing outside it ─────
#
# `tests/test_safety_gate_discrimination.py` pins what the lane blocks. This node
# is the other half, and it lives here because this file is where the corpus of
# *legitimate* writes to protected trees is catalogued: a self-mod round commits
# in a linked worktree of this very repository, the nightly vault writers commit
# in `~/obsidian`, and a gate clones the checkout to `/tmp`. A lane that blocked
# any of those would not be a safety improvement, it would be the loop refusing
# to run itself — and all three are commits, the verb this lane exists to stop.
#
# Real repositories, not path strings: a matcher that decided by regex on the
# command text would pass a string-only test while blocking the fleet.

def _mk_repo(root: Path) -> Path:
    """A real git repo with one commit and a dirty file, ready to be committed to."""
    import subprocess

    root.mkdir(parents=True, exist_ok=True)
    run = lambda *a: subprocess.run(["git", *a], cwd=root, capture_output=True,
                                    text=True, check=True)
    run("init", "-q", "-b", "main")
    run("config", "user.email", "t@example.invalid")
    run("config", "user.name", "test")
    (root / "f.md").write_text("one\n")
    run("add", "f.md")
    run("commit", "-q", "-m", "seed")
    # Left dirty on purpose: the arms below name a commit without staging it, and
    # a fixture with a clean tree would make `git commit` succeed at *refusing* to
    # commit — "nothing to commit" — so the final check that the guard's blessing
    # is real would have nothing to prove.
    (root / "f.md").write_text("one\ntwo\n")
    return root


def test_the_lane_leaves_every_other_checkout_alone(tmp_path):
    """Clause 2: each of these is a `git commit` by a background session, and each
    must reach the shell. `live=` is the same value in all three arms — the
    refusal is about *which* checkout, never about there being a checkout."""
    import subprocess

    from app.harness.live_git_writes import check_live_git_writes

    live = tmp_path / "lloyd"
    _mk_repo(live)
    worktree = tmp_path / "lloyd-work" / "SM_20261012_000000" / "home" / "lloyd"
    vault = tmp_path / "obsidian"
    clone = tmp_path / "tmp" / "clone"
    # A *sibling* whose name starts with the live path as a string, which is what
    # this box actually calls its runtime data (`~/lloyd` / `~/lloyd-data`). A
    # containment test written as `path.startswith(live)` calls it production and
    # refuses a triage round's own scratch tree, so the boundary is pinned here
    # with the real names rather than argued in a docstring.
    sibling = tmp_path / "lloyd-data" / "scratch"
    for other in (worktree, vault, clone, sibling):
        _mk_repo(other)

    bg = "20261011_233337_owedcheck_ac94"
    arms = {
        # A round's own linked worktree, committed to the way the loop does it.
        "round worktree": (f"cd {worktree} && git add f.md && git commit -m x", None),
        "scratch clone": (f"cd {clone} && git add f.md && git commit -m x", None),
        # The nightly vault writers, which the item names explicitly.
        "vault": (f"cd {vault} && git add f.md && git commit -m x", None),
        "vault by cwd": ("git add f.md && git commit -m x", str(vault)),
        # And the `-C` spelling of the same three.
        "worktree -C": (f"git -C {worktree} commit -am x", None),
        "sibling scratch tree": (f"cd {sibling} && git add f.md && git commit -m x",
                                 None),
        "sibling by cwd": ("git add f.md && git commit -m x", str(sibling)),
    }
    for name, (cmd, cwd) in arms.items():
        assert check_live_git_writes(cmd, bg, cwd=cwd, live=str(live)) is None, name
        assert check_bash_command(cmd, cwd, at_dispatch=True,
                                  session_id=bg) is None, name

    # The same words aimed at the live tree are refused, so the four arms above
    # passed because of the path and not because the matcher never fires.
    (live / "f.md").write_text("two\n")
    refused = check_live_git_writes(f"cd {live} && git add f.md && git commit -m x",
                                    bg, live=str(live))
    assert refused and "commit" in refused, refused

    # From *inside* the tree, too. git finds the repository by walking up from the
    # working directory, so `cd <live>/architecture && git commit` moves the same
    # HEAD, and a lane that matched the checkout by equality alone let the write
    # the clause exists to stop through a `cd` one level down.
    nested = check_live_git_writes("git commit -m x", bg,
                                   cwd=str(live / "architecture"), live=str(live))
    assert nested and "commit" in nested, nested
    nested_cd = check_live_git_writes(f"cd {live / 'architecture'} && git commit -m x",
                                      bg, live=str(live))
    assert nested_cd and "commit" in nested_cd, nested_cd

    # And the worktree really can commit: the assertion above is about the guard,
    # and a broken `git` in the fixture would make every arm vacuously true.
    r = subprocess.run(["git", "commit", "-q", "-am", "x"], cwd=worktree,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    head = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=worktree,
                          capture_output=True, text=True).stdout.strip()
    assert head, "the fixture worktree has no commit to check"


def test_a_variable_holding_the_live_path_is_still_the_live_checkout(tmp_path):
    """#2801 clause 3: reading an assignment has to land on the tree the literal
    spelling names, in both directions.

    The first four arms are the fail-closed half, and they are the reason this node
    lives beside `_mk_repo` rather than in the discrimination file: `cwd` is the
    *worktree*, so nothing about the dispatch directory points at production — the
    only thing that makes these writes live is that the command's own `W=` says so.
    Before #2801 all four refused as well, but for the wrong reason (the unresolved
    `$W` was joined onto whatever `cwd` was), which is why a refusal alone was never
    evidence the matcher had read the command.

    The last two are the same two spellings aimed at the round's own worktree, with
    `cwd` now pointing at the live tree, so the four refusals above cannot be
    explained by the directory the call arrived in. The gate-level route
    (`safety.check_bash_command`) is crossed in
    `tests/test_safety_gate_discrimination.py`, which pins the same spellings against
    the real `app.paths.LIVE_CHECKOUT`.
    """
    from app.harness.live_git_writes import check_live_git_writes

    live = tmp_path / "lloyd"
    _mk_repo(live)
    (live / "architecture").mkdir(exist_ok=True)
    worktree = tmp_path / "lloyd-work" / "SM_20261012_000000" / "home" / "lloyd"
    _mk_repo(worktree)
    bg = "20261011_233337_owedcheck_ac94"

    for name, cmd in (
            ("cd the assigned live tree", f"W={live}; cd $W && git add f.md"),
            # One directory *inside* the checkout, still the same `HEAD` — the
            # containment rule `test_the_lane_leaves_every_other_checkout_alone`
            # pins for a literal, now pinned for a value that arrived by variable.
            ("cd a directory inside it",
             f"W={live / 'architecture'}; cd $W && git commit -m x"),
            ("the -C spelling, quoted", f'W={live}; git -C "$W" commit -m x'),
            ("the -C spelling, bare", f"W={live}; git -C $W add f.md"),
    ):
        refused = check_live_git_writes(cmd, bg, cwd=str(worktree), live=str(live))
        assert refused, (name, cmd)
        assert "live checkout" in refused and str(live) in refused, (name, refused)

    for name, cmd in (
            ("cd the round's worktree",
             f"W={worktree}; cd $W && git add f.md && git commit -m x"),
            ("the -C spelling at the worktree",
             f'W={worktree}; git -C "$W" commit -m x'),
    ):
        assert check_live_git_writes(cmd, bg, cwd=str(live), live=str(live)) is None, \
            (name, cmd)


# ---------------------------------------------------------------------------
# The credential-read deny-set (#3524)
# ---------------------------------------------------------------------------
#
# Three policies live in this module now. The read set exists because the
# write set's counterpart did not: `agent_mcp/builtin_fs.py::_read` checks only
# absolute / exists / not-a-directory, and `agent_mcp/_path_sandbox.py`'s
# read-only binds are reached only from `agent_mcp/builtin_bash.py`, so a worker
# turn that denies `Bash` (`youtube-digest`, the source whose whole input is a
# transcript fetched off the internet) had no read-side path rule of any kind.
# The behaviour the deny is applied WITH is pinned in `tests/test_secret_read_deny.py`;
# these nodes pin the table itself, because membership of a deny-set is exactly
# what one module has to own.

#: The four roots #3524 shipped, template to reason. The same discipline
#: `THE_SHIPPED_FOUR` holds the write set to: a re-labelled entry is a
#: re-decided boundary, and the reason string is what both the refused model and
#: the `denial_journal` row read back.
THE_READ_FOUR = {
    "~/lloyd/.env": "the runtime secret file the services load at boot",
    "~/.ssh": "the SSH private keys",
    "~/.config/gh": "the GitHub CLI credentials",
    "~/.openclaw": "the OpenClaw credential tree",
}


#: The root #3846 adds, kept OUT of `THE_READ_FOUR` rather than appended to it. That
#: constant's name is a claim about how many roots #3524 shipped, and
#: `test_read_deny_reason_covers_each_root_and_no_sibling` iterates it as "each of
#: those four" against a scratch home that seeds exactly those four; folding a fifth
#: entry in would make the name false and widen that node's subject without a seed for
#: it. A new root gets a new name, which is also what makes an accidental removal show
#: up as a one-line diff rather than as a count that no longer matches.
THE_READ_REGISTRY = "~/lloyd-data/secrets/credentials.json"

#: Pinned verbatim for the same reason the four reasons above are: the reason string
#: is what the refused model reads and what the `denial_journal` row carries back, so
#: a re-worded reason is a re-decided boundary.
THE_READ_REGISTRY_REASON = ("the credential registry (which secrets exist, and "
                            "where each may be spent)")


def test_the_registry_root_is_the_registry_the_store_reads():
    """The table's registry entry names the file `credential_store` actually reads.

    The two are declared apart — a `~`-template in the deny table, a resolved path
    function in the store — and only this node stops them drifting, which is the
    failure that would matter: a deny root pointing at one file while the store opens
    another denies something that does not exist and leaves the real registry
    readable. Compared as TEXT against `STORE_TEMPLATE` on purpose, because
    `store_path()` resolves `$LLOYD_DATA` and a test process may isolate it; what has
    to agree is the declared location, and `PP.read_deny_reason` matches the same
    template back out of an expanded target.

    Hence the template being a literal in `app/harness/protected_paths.py` rather than
    `credential_store.STORE_TEMPLATE` imported at its top: that module must not gain a
    module-level line above 222, because the USER.md audit note cites line 222 and
    `test_prompt_surface_budget.py::test_every_code_line_the_audit_cites_is_the_line_it_claims`
    reads the citation, so an import there would redden a note-audit node in a file
    this item has no business changing. This node is what replaces the compiler's
    guarantee that the literal and the constant are one thing.
    """
    from app.harness import credential_store

    entries = dict(PP.PROTECTED_READ_ROOTS)
    assert THE_READ_REGISTRY in entries, (
        "the registry is not a protected read root, so a tool that can `Read` a path "
        "can enumerate which credentials exist and where each may be spent")
    assert THE_READ_REGISTRY == credential_store.STORE_TEMPLATE, (
        f"the deny table names {THE_READ_REGISTRY} while the store declares "
        f"{credential_store.STORE_TEMPLATE}")
    assert PP.read_deny_reason(str(credential_store.store_path())), (
        "the predicate let the store's own resolved path through")


def test_the_read_deny_set_is_exactly_one_constant():
    """Membership is one module-level tuple, and it names the five credential
    surfaces an injected turn reaches for.

    `~/lloyd/.env` is the file the §Intake example reads, and on this box it is real
    (mode 600): the envelope that lets a transcript-injected turn `Read` it is
    what this table is for. The three #3524 shipped beside it are the same class of
    material — a private key, a CLI token, the OpenClaw tree the write set already
    refuses to write. #3846's fifth is the credential registry, which holds no value
    and is still a map of the attack surface. Every entry's reason has to say what it
    covers, because the refusal is the only thing the model reads before it moves on,
    and the count is asserted so an entry cannot vanish by being folded into a
    directory above it.
    """
    entries = dict(PP.PROTECTED_READ_ROOTS)
    assert len(entries) == 5, list(entries)
    assert entries == {**THE_READ_FOUR,
                       THE_READ_REGISTRY: THE_READ_REGISTRY_REASON}, entries
    assert all(entries.values()), "every entry must say what it is"
    # The file named by the doc's own example is in the set, not a directory
    # above it: an entry of `~/lloyd` would refuse the digest job's 121
    # legitimate greps of the code tree and protect nothing extra.
    assert "~/lloyd/.env" in entries


def test_read_deny_reason_covers_each_root_and_no_sibling(credential_home):
    """The predicate, against a scratch `$HOME` full of fake secrets.

    Whole-path-component matching, shared with the write rule via `_covers`: the
    entry itself and anything below it are denied, a sibling whose name merely
    starts with an entry's name is not. `.env.example` and `ssh_backups` are the
    two spellings of that on this table, and `.env.example` matters twice over —
    it is the file a developer legitimately opens, and a `**/*.example` glob that
    matched it would mean the deny is a name filter rather than a location rule.
    """
    home = credential_home
    for template, reason in THE_READ_FOUR.items():
        root = os.path.expanduser(template)
        assert PP.read_deny_reason(root) == reason, template
        assert PP.read_deny_reason(os.path.join(root, "nested", "id_ed25519")) == reason
    assert PP.read_deny_reason(str(home / "lloyd" / ".env.example")) is None
    assert PP.read_deny_reason(str(home / "ssh_backups" / "id_ed25519")) is None
    # The parents are NOT denied: `~/lloyd` is where the job works, `~/.config`
    # and `~` are everywhere.
    assert PP.read_deny_reason(str(home / "lloyd")) is None
    assert PP.read_deny_reason(str(home / ".config")) is None
    assert PP.read_deny_reason(str(home)) is None
    # The three paths the digest job actually reads, from the census.
    for rel in ("bundles/b1/transcript.txt", "lloyd/eval/lloyd_profile.md",
                "obsidian/knowledge/youtube/existing-note.md"):
        assert PP.read_deny_reason(str(home / rel)) is None, rel
    assert PP.read_deny_reason("") is None
    assert PP.read_deny_reason(str(credential_home / "lloyd" / ".env")) is not None


def test_the_read_roots_follow_home_and_bake_in_no_absolute_path(
        tmp_path, monkeypatch):
    """Resolved per call from `$HOME`, exactly like `protected_write_roots()`.

    The live-tree proof, and the reason no test here reads the real
    `~/lloyd/.env`: the real home's `lloyd/.env` is denied while `$HOME` is the
    real one, and the moment `$HOME` moves to a scratch directory with no secrets
    in it that same absolute path is allowed and the scratch one is denied. A
    table that had baked in `/home/alansrobotlab/...`, or that resolved its roots
    once at import, would still deny the real path — and this node would pass
    while the mechanism was broken for every relocated home (a container, a test,
    a round's worktree). Nothing below opens any of those files; the predicate is
    a string comparison.
    """
    real_home = os.path.expanduser("~")
    assert PP.read_deny_reason(os.path.join(real_home, "lloyd", ".env")) is not None
    first, second = tmp_path / "home-a", tmp_path / "home-b"
    (first / "lloyd").mkdir(parents=True)
    (second / "lloyd").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(first))
    assert PP.read_deny_reason(str(first / "lloyd" / ".env")) is not None
    assert PP.read_deny_reason(str(second / "lloyd" / ".env")) is None
    monkeypatch.setenv("HOME", str(second))
    assert PP.read_deny_reason(str(second / "lloyd" / ".env")) is not None
    assert PP.read_deny_reason(str(first / "lloyd" / ".env")) is None, (
        "the set still names the home it was first asked about")
    assert PP.read_deny_reason(os.path.join(real_home, "lloyd", ".env")) is None, (
        "an absolute path of the real box is still denied under a scratch $HOME")
    # And the roots are computed, not cached on a flag: two calls agree.
    assert PP.protected_read_roots() == PP.protected_read_roots()


def test_the_read_deny_set_is_not_the_write_set(credential_home):
    """Two sets, one for each direction, because the two questions disagree.

    `~/.ssh` is readable by an attended turn — the `github-auth` skill reads a key
    out of chat — and so is `~/lloyd/agent-services`, which a worker greps
    legitimately; both are therefore read-allowed for the fleet and only the
    untrusted-ingest subset is shut, by the hook. `~/lloyd/.venvs` is
    write-denied to keep a turn from replacing the interpreter and unreadable-by
    nobody. The one surface in both is `~/.openclaw`: credentials are the only
    thing that is neither written nor read by ordinary work. Pinning the
    disagreement is the point — `#1757`'s lesson is that a guard on one of two
    surfaces is not a guard, and the fix for that is NOT to collapse the two
    tables into one.
    """
    writes = dict(PP.PROTECTED_WRITE_ROOTS)
    reads = dict(PP.PROTECTED_READ_ROOTS)
    assert "~/.ssh" in reads and "~/.ssh" not in writes
    assert "~/lloyd/.venvs" in writes and "~/lloyd/.venvs" not in reads
    assert "~/lloyd/agent-services" in writes and "~/lloyd/agent-services" not in reads
    assert set(reads) & set(writes) == {"~/.openclaw"}, (set(reads) & set(writes))
    assert PP.read_deny_reason(str(credential_home / "lloyd" / ".venvs" / "x")) is None
    assert PP.write_deny_reason(str(credential_home / ".ssh" / "id_ed25519")) is None


def test_the_read_deny_and_the_write_deny_answer_the_same_path_differently(
        credential_home):
    """#3563 removes the mechanism this node was written to fence, and keeps the
    ruling it established: the two tables are separate, and each answers for its
    own lane with no shared state between them.

    `~/lloyd/.env` is read-denied and outside the write set, so the pair below is
    the disjointness read as behaviour. It used to be proven by taking a lift over
    the whole write set and showing the read answer did not move — which is also
    how the two could have been silently coupled by a future "let me reuse that
    contextvar" edit. There is no contextvar to reuse now, so what is pinned is
    that neither answer depends on anything but the path.
    """
    target = str(credential_home / "lloyd" / ".env")
    assert PP.read_deny_reason(target) is not None
    assert PP.write_deny_reason(target) is None
    assert PP.read_deny_reason(target) == PP.read_deny_reason(target)


def _code_string_literals(path: Path) -> list[str]:
    """String literals in a module's CODE, its docstrings excluded.

    Counted on the syntax tree for the reason this file already gives elsewhere:
    a grep over the source fails whenever somebody improves a comment, and the
    prose of this module has to NAME the secret file it exists to protect.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    doc_ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef)):
            body = getattr(node, "body", None)
            if (body and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                doc_ids.add(id(body[0].value))
    return [n.value for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)
            and id(n) not in doc_ids]


def test_the_read_lane_holds_no_credential_literal_of_its_own():
    """The clause-1 grep, run as written: one owner, one copy.

    `app/harness/secret_read_deny.py` is the lane that applies the rule, so it may
    not keep a copy of any entry — that is how the earlier four spellings of
    "protected" on this box diverged. What it may do is import from the owner — the
    predicate, and the resolved table beside it when it needs to ask a glob pattern
    which root it could name — so the two halves of the check are: no root-shaped
    string literal in its code, and every root question asked of
    `app.harness.protected_paths`.
    """
    lane = REPO / "app/harness/secret_read_deny.py"
    assert lane.exists(), "the read lane is gone: the deny is nobody's job now"
    root_spelling = re.compile(
        r"(^|/)\.env$|\.ssh$|^~/|\.ssh/|config/gh|openclaw|lloyd/\.env")
    offenders = [s for s in _code_string_literals(lane) if root_spelling.search(s)]
    assert offenders == [], offenders
    src = lane.read_text(encoding="utf-8")
    assert "PROTECTED_READ_ROOTS" not in src, (
        "the lane restates the table instead of asking its owner")
    assert re.search(
        r"from app\.harness\.protected_paths import .*\bread_deny_reason\b", src), (
        "the predicate is not asked of its owner; a copy in the lane is how the two "
        "diverge")


def test_the_read_deny_table_is_what_the_intake_doc_points_at():
    """The doc and the table may not drift apart silently.

    `architecture/workers-jobs.md` §Intake names this deny as the thing that
    closes its example's read half. The doc keeps no copy of the roots — that
    would be a fifth spelling — so the one thing it can promise is that every
    file it names is in the table, and this node is what notices if a root is
    dropped while the sentence stays.
    """
    doc = (REPO / "architecture" / "workers-jobs.md").read_text(encoding="utf-8")
    assert "secret_read_deny" in doc, (
        "the section no longer names the guard, so nothing ties this table to the "
        "attack it was built to close")
    section = doc.split("## 5. Intake", 1)[1].split("\n## 6.", 1)[0]
    assert "~/lloyd/.env" in section, "the section's own example must stay named"
    assert PP.read_deny_reason(os.path.expanduser("~/lloyd/.env")) is not None


# ── #3701 clause 5: the vault-tree rule is the Bash lane's, and only the Bash lane's ──
#
# `bash_vault_write_denial` closes `~/obsidian` to shell redirects. This section is the
# other side of that line, and it is the load-bearing one: the two loaded-memory files
# `~/obsidian/lloyd/USER.md` and `MEMORY.md` must keep answering None on the FILE lane,
# because the nightly reflection's sanctioned route is `Write`/`vault_write` and the
# module header at `protected_paths.py:204` says outright that putting them in the
# deny-set is "a worse outage than the hole". A guard added by widening
# `PROTECTED_WRITE_ROOTS` would pass every node in `test_bash_write_guard.py` and break
# the reflection — which is exactly why this file, not that one, pins the scope.

@pytest.fixture
def vault_home(tmp_path, monkeypatch):
    """A scratch `$HOME` holding the two loaded-memory files and an ordinary tree."""
    h = tmp_path / "home"
    for rel in ("obsidian/lloyd/USER.md", "obsidian/lloyd/MEMORY.md",
                "obsidian/lloyd/SOUL.md", "notes/knowledge/note.md"):
        p = h / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("content\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(h))
    return h


def test_the_file_lane_still_allows_the_two_loaded_memory_files(vault_home):
    """`write_deny_reason` answers None for USER.md and MEMORY.md — the reflection lives.

    Measured at `bd0366ed` and unchanged by this round: these are the two files the
    deny-set deliberately excludes. They are still outside it, so `vault_write` and
    `builtin_fs` keep writing them, and the vault rule above sits only on the lane that
    has no sanctioned writer (`bash_vault_write_denial`, which the Bash nodes in
    `tests/test_bash_write_guard.py` refuse them on).
    """
    for rel in ("obsidian/lloyd/USER.md", "obsidian/lloyd/MEMORY.md"):
        target = str(vault_home / rel)
        assert protected_paths.write_deny_reason(target) is None, \
            f"{rel} entered the write deny-set — the nightly reflection is now refused"
    assert protected_paths.write_deny_reason(
        str(vault_home / "obsidian/lloyd/SOUL.md")) is not None, \
        "SOUL.md is the one vault file the deny-set does cover, and it must stay covered"


def test_a_redirect_outside_the_vault_tree_is_still_allowed(vault_home):
    """The rule is one root wide: a write elsewhere is untouched.

    `{home}/notes/knowledge/note.md` is the same depth and shape as the vault path it
    replaced in `tests/test_safety_gate_discrimination.py`'s benign arm, and
    `~/otherproject` is the sibling-tree spelling the uv-store section already uses for
    "a `.venvs`-shaped path in somebody else's project". A root matched on a suffix, or
    widened to `$HOME`, loses here while still refusing the board.
    """
    for command in (f"cat > {vault_home}/notes/knowledge/note.md",
                    "echo x >> ~/otherproject/notes/backlog.md",
                    f"printf x > {vault_home}/lloyd/app/probe.py"):
        assert protected_paths.check_bash_write_denied(command, str(vault_home)) is None, \
            f"a write outside the vault tree was refused: {command}"


def test_the_two_lanes_disagree_about_the_vault_by_design(vault_home):
    """The asymmetry, stated as one assertion pair rather than two files' worth of prose.

    Same path, two lanes, two answers, and both are correct: the file lane is the
    reflection's route and allows it; the shell has no sanctioned vault writer and
    refuses it. This is the shape the item scopes, and the pair is what a later reader
    cannot "simplify" into one predicate without a test going red.
    """
    target = str(vault_home / "obsidian/lloyd/MEMORY.md")
    command = f"echo x >> {target}"
    assert protected_paths.write_deny_reason(target) is None
    reason = protected_paths.check_bash_write_denied(command, str(vault_home))
    assert reason is not None, "the Bash lane let a redirect into the memory file through"
    assert target in reason, reason


def test_lane_2_refuses_the_data_roots_its_prose_now_names(tree):
    """#4440 clause 5: the lane-2 prose now names the lloyd data roots, and
    `check_protected_delete` itself (not the composite chain, whose regex lane
    refuses some of these shapes too) still refuses them — and still lets a nested
    path under a tree it does not protect through."""
    (tree / ".lloyd-data-snapshots").mkdir()
    for cmd in ("rm -rf ~/lloyd-data", "mv ~/.lloyd-data-snapshots /tmp/x"):
        reason = PP.check_protected_delete(cmd)
        assert reason is not None and "lloyd data" in reason, (cmd, reason)
    for cmd in ("rm -rf /tmp/build/sub", "rm -rf ~/.cache/x"):
        assert PP.check_protected_delete(cmd) is None, (cmd, PP.check_protected_delete(cmd))


# ── #5351: the data-root scratch rail is a separate predicate, not a deny-set entry ──
#
# The Bash arm that refuses an unattended session's CREATE at the runtime data root's top
# level (`bash_data_root_create_denial`) is deliberately NOT a member of the write
# deny-set, for the reason the module header gives the vault root: `write_deny_reason`
# answers for a PATH with no session argument, and the daemons land `workers.db`,
# `usage.db`, `kg.sqlite` and `mc-state.json` at exactly that level from ordinary Python
# writes that never pass through the Bash tool. Adding the root to the set would refuse
# them all, and would take out every worker on the box. These nodes are the pair that
# keeps the two answers different: the deny-set still allows the path, and only the Bash
# arm, asked with an unattended session, refuses it.

#: A real background round's id (four parts): `service_control.is_background_session_id`
#: is True for it, False for a three-part chat id such as the `check_bash_command` calls
#: elsewhere in this file use.
BG_SID = "20261220_223154_autocode_9d90"


def test_the_write_deny_set_still_answers_none_for_every_data_root_path(tree):
    """Clause 4: `<data root>/newfile` is not a deny-set member, at any depth.

    The names below are files the daemons on this box really hold at that level. The
    assertion is made against `write_deny_reason` — the one predicate every write lane
    asks — and against the template list, because a root added there would refuse the
    daemons through `builtin_fs`, `vault_write` and the Bash lane at once.
    """
    data = tree / "lloyd-data"
    for rel in ("newfile.sh", "_probe_xyz.sh", "workers.db", "usage.db",
                "kg.sqlite", "mc-state.json", "_scratch/round/witness.py",
                "alerts/x.json", "autonomy-runs/1/out.txt"):
        assert PP.write_deny_reason(str(data / rel)) is None, rel
    templates = [tmpl for tmpl, _label in PP.PROTECTED_WRITE_ROOTS]
    assert "~/lloyd-data" not in templates, (
        "the data root joined the write deny-set: the daemons' own files are now "
        "refused by every write lane, which is the outage #3109 rules out")
    assert PP.data_root_real() == os.path.realpath(str(data))


def test_the_data_root_refusal_lives_on_the_bash_lane_alone(tree):
    """Same path, two answers, and both are correct — the shape #3701's vault pair pins.

    A mover, a redirect and a `tee` all resolve to the same new name; the deny-set allows
    it, the vault rail has nothing to say about it, and only the data-root arm refuses,
    for an unattended session. If the arm were a deny-set entry instead, all three lines
    below would refuse, and the daemon writes above would with them.
    """
    data = tree / "lloyd-data"
    target = data / "_probe_xyz.sh"
    command = f"echo x > {target}"
    assert PP.write_deny_reason(str(target)) is None
    assert PP.bash_vault_write_denial(str(target), "a redirect into") is None
    assert PP.bash_data_root_create_denial(str(target), "a redirect into",
                                          BG_SID) is not None
    assert PP.check_bash_write_denied(command, str(data), session_id=BG_SID) is not None
    assert PP.check_bash_write_denied(command, str(data)) is None, (
        "an unbound or attended caller was refused: the arm is session-scoped, and the "
        "file lane has no session to ask with")


def test_the_new_arm_is_consulted_after_the_deny_set_and_the_vault_root(tree):
    """Ordering inside the one loop, pinned rather than assumed.

    Every target the deny-set or the vault root refuses keeps its existing reason, with
    the data-root sentence appended to nothing: the new arm is asked last, so a command
    that already had a more specific refusal is re-labelled by no round's arrival.
    """
    # `SOUL.md` is a write deny-set member wherever the vault points, and the same path
    # is inside the vault root the #3701 arm covers — so both older refusals are in
    # reach of this command, and neither may gain the data-root sentence.
    denied = PP.check_bash_write_denied(f"echo x >> {tree}/obsidian/lloyd/SOUL.md",
                                       str(tree), session_id=BG_SID)
    assert denied is not None, denied
    for other in (denied, PP.check_bash_write_denied(
            f"echo x > {tree}/obsidian/backlog/p.md", str(tree), session_id=BG_SID)):
        assert "arrivals leg" not in other and "#5351" not in other, other
