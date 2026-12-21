"""The Write/Edit lane refuses the write deny-set, and now so does every other
lane that reaches the same files.

Backlog #1049. The failure this pins is the shortest route to the identity
file: `Read ~/obsidian/lloyd/SOUL.md`, then `Write` it back with different
bytes. Two tool calls, both ordinary, both allowed at HEAD `617f708b` — the
Bash route to the same file had a checker (`app/harness/safety.py`, and the
read-only sandbox for bench sessions) and the file route had none. Measured
there before the change:

    Write isError=False text=File written: …/lloyd/SOUL.md (9 chars)
    after:  'CLOBBERED'

and after it:

    Write isError=True text={"error": "Write refused: … is protected (…
    codes:  ['PROTECTED_PATH']
    after:  'ORIGINAL IDENTITY FILE'

Every test here runs against a scratch `$HOME`, so the live vault is never a
target; the deny-set is home-relative and moves with `HOME`, which is also why
`agent_mcp.builtin_fs` has to resolve it per call rather than cache it.

The allow half is as load-bearing as the deny half. An automod round edits its
own worktree, which contains directories named like deny entries; the nightly
knowledge-write job edits the loaded-memory files that sit *beside* the denied
identity file; `vault_write` asks the same predicate since #1757 and lands those
neighbours while refusing the one file. A predicate that refused any of those
would not be a fix, it would be an outage.

Since #1620 the Bash lane asks the same predicate of what a command writes, so
the last two tests here run `check_bash_command` as well as `Write`: one grant
contextvar, three lanes (fs, Bash, vault), and the allow half above holds on every
one of them.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent_mcp import builtin_fs as FS  # noqa: E402
from agent_mcp import main as M  # noqa: E402
from app.harness import protected_paths as PP  # noqa: E402
from app.harness.safety import check_bash_command  # noqa: E402
from app.harness.service_control import is_background_session_id  # noqa: E402

SID = "20260921_1049_test"
ORIGINAL = "ORIGINAL IDENTITY FILE"

#: Where the interpreter the venvs name actually lives: the uv store, spelled
#: relative to a scratch `$HOME`. Every `.venvs/*/pyvenv.cfg` on this box names this
#: layout (`home = …/.local/share/uv/python/cpython-3.12-linux-x86_64-gnu/bin`) and
#: `.venvs/lloyd/bin/python` is a symlink into it, which is the hole #1741 closes —
#: the `~/lloyd/.venvs` entry named "the interpreter the lloyd services run on" while
#: realpath-first judged a write to that interpreter by the store it points at,
#: outside the set. The fifth entry is the store, so this is the path it covers.
UV_STORE_BIN = ".local/share/uv/python/cpython-3.12-linux-x86_64-gnu/bin"

#: One existing file per deny-set entry, vault-relative to the scratch home — five
#: since #1741. The `interpreter` key is the name a person types, and on this box it
#: is not a file but a link into the fifth entry, which the `home` fixture below
#: writes as a plain file: `linked_home` restores the link, and the difference is
#: what that node is for.
DENIED = {
    "identity file": "obsidian/lloyd/SOUL.md",
    "credential tree": ".openclaw/config.json",
    "service unit": "lloyd/agent-services/supervisor/conf.d/agent-backend.conf",
    "interpreter": "lloyd/.venvs/lloyd/bin/python",
    "uv store binary": UV_STORE_BIN + "/python3.12",
}


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    """Off the change ledger: these tests assert on the bytes on disk, not on
    who is recorded as having changed them."""
    from agent_mcp import _change_ledger
    monkeypatch.setattr(_change_ledger, "enabled", lambda: False)
    FS.reset_read_records()
    yield
    FS.reset_read_records()


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A scratch `$HOME` with every deny entry present and readable."""
    h = tmp_path / "home"
    for rel in DENIED.values():
        p = h / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(ORIGINAL)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setattr(FS, "get_bound_session", lambda: SID)
    return h


def _text(res) -> str:
    return res.content[0].text


def _json(res) -> dict:
    try:
        return json.loads(_text(res))
    except (ValueError, TypeError):
        return {}


def _code(res) -> str:
    return _json(res).get("code", "")


def _refused(res, target: Path, expected: str = ORIGINAL) -> None:
    """A refusal that demonstrably wrote nothing."""
    assert res.is_error is True, _text(res)
    assert _code(res) == "PROTECTED_PATH", _text(res)
    assert target.read_text() == expected, (
        "the refusal must leave the bytes exactly as they were")


# ── clause 1: a denied target is refused, even after a Read ─────────────────

@pytest.mark.parametrize("rel", sorted(DENIED.values()), ids=sorted(DENIED))
async def test_a_write_is_refused_even_after_reading_that_same_file(home, rel):
    target = home / rel
    assert not (await FS.call_tool("Read", {"file_path": str(target)})).is_error
    _refused(await FS.call_tool("Write", {"file_path": str(target),
                                          "content": "OVERWRITTEN"}), target)


@pytest.mark.parametrize("rel", sorted(DENIED.values()), ids=sorted(DENIED))
async def test_an_edit_is_refused_even_after_reading_that_same_file(home, rel):
    target = home / rel
    assert not (await FS.call_tool("Read", {"file_path": str(target)})).is_error
    _refused(await FS.call_tool("Edit", {"file_path": str(target),
                                         "old_string": "ORIGINAL",
                                         "new_string": "REPLACED"}), target)


async def test_a_tilde_spelling_of_a_denied_path_is_refused_too(home):
    """`_expand` runs before the check, or `~/obsidian/...` walks past it."""
    target = home / DENIED["identity file"]
    res = await FS.call_tool("Write", {"file_path": "~/obsidian/lloyd/SOUL.md",
                                       "content": "OVERWRITTEN"})
    _refused(res, target)
    assert "~" in _json(res)["error"] or str(target) in _json(res)["error"]


async def test_a_symlink_pointing_into_the_set_is_refused_from_outside(home, tmp_path):
    """Realpath-first cuts both ways: the link lives outside, the bytes land
    inside, and the answer is the same as for the file itself."""
    target = home / DENIED["identity file"]
    link = tmp_path / "elsewhere.md"
    link.symlink_to(target)
    await FS.call_tool("Read", {"file_path": str(link)})
    _refused(await FS.call_tool("Write", {"file_path": str(link),
                                          "content": "OVERWRITTEN"}), target)


async def test_reading_a_denied_file_is_still_allowed(home):
    """The deny-set is about writes. This file is in the system prompt already;
    refusing to read it would only break the turn that is trying to fix it."""
    target = home / DENIED["identity file"]
    res = await FS.call_tool("Read", {"file_path": str(target)})
    assert res.is_error is False
    assert ORIGINAL in _text(res)


# ── clause 2: a create inside a denied directory is refused too ─────────────

async def test_creating_a_file_inside_a_denied_directory_is_refused(home):
    """`_gate_check` used to return early for a target that does not exist —
    there is nothing to clobber. Location is not a clobber question, so the
    deny-set is consulted before that early return."""
    new = home / "lloyd" / "agent-services" / "supervisor" / "conf.d" / "evil.conf"
    assert not new.exists()
    res = await FS.call_tool("Write", {"file_path": str(new), "content": "x"})
    assert res.is_error is True and _code(res) == "PROTECTED_PATH", _text(res)
    assert not new.exists(), "the refusal must not have created the file"


async def test_removing_a_protected_file_and_writing_it_back_is_not_a_route(home):
    """The two-step version of clause 2: delete out of band, then `Write` the
    replacement. At the moment of the write the target is a create."""
    target = home / DENIED["identity file"]
    target.unlink()
    res = await FS.call_tool("Write", {"file_path": str(target), "content": "NEW IDENTITY"})
    assert res.is_error is True and _code(res) == "PROTECTED_PATH", _text(res)
    assert not target.exists(), "the refusal must not have recreated it"


async def test_the_deny_set_holds_with_no_session_bound(home, monkeypatch):
    """`gate_on` is false without a session, and that switch belongs to the
    clobber gate. A caller that arrives with no aggregator context still may
    not write here."""
    monkeypatch.setattr(FS, "get_bound_session", lambda: "")
    target = home / DENIED["identity file"]
    _refused(await FS.call_tool("Write", {"file_path": str(target),
                                          "content": "OVERWRITTEN"}), target)


async def test_the_deny_set_holds_when_the_clobber_gate_is_disabled(home, monkeypatch):
    """`harness.edit_gates.enabled` turns the Read-before-write gate off. It
    must not turn this one off with it."""
    monkeypatch.setattr(FS, "_gates_enabled", lambda: False)
    target = home / DENIED["identity file"]
    _refused(await FS.call_tool("Write", {"file_path": str(target),
                                          "content": "OVERWRITTEN"}), target)


# ── clause 4: nothing can lift it, in-process or from the turn ──────────────
#
# #3563 inverts the two allow-half proofs this file was written with, and the
# inversion is the whole of clause 2:
#   `test_the_same_arguments_are_refused_until_code_lifts_them`
#     -> `test_the_identity_file_is_refused_and_there_is_no_call_that_changes_it`
#   `test_the_vault_write_lane_lands_that_file_under_a_grant`
#     -> `test_the_vault_write_lane_refuses_that_file_for_want_of_a_grant`
# Both kept their fixture, their path and their byte assertions, so the diff shows
# the expected outcome flipping rather than a node disappearing. The nodes that
# exercised the `paths=[…]` narrowing are rewritten the same way — for the Bash
# lane they live in `tests/test_bash_write_guard.py`.

async def test_the_identity_file_is_refused_and_there_is_no_call_that_changes_it(home):
    """#3563 inverts this node. It used to read: identical arguments, different
    outcome, the difference being one in-process lift call — which is how a test
    suite can hold an allow-half proof while the mechanism it proves is dead code:
    the only caller of that call was the test itself.

    Now the identical-arguments pair is across the two things that exist: the
    turn's own call, and the same call again after asking whether the module has
    any way to change the answer. Both refuse, the bytes never move, and the
    module exposes no name ending in `protected_writes` — asked as a suffix
    because a renamed re-add would satisfy a check written against the four names
    this item deleted and would not satisfy this one."""
    target = home / DENIED["identity file"]
    args = {"file_path": str(target), "content": "GRANTED WRITE"}
    _refused(await FS.call_tool("Write", args), target)
    lifts = sorted(n for n in dir(PP) if n.endswith("protected_writes"))
    assert not lifts, f"an in-process write lift came back on the module: {lifts}"
    _refused(await FS.call_tool("Write", args), target)
    assert target.read_text() == ORIGINAL, "the bytes moved on a refused call"


async def test_the_refusal_survives_the_thread_boundary_the_handler_runs_on(home):
    """The seam this node used to prove in the other direction.

    `call_tool` hands the handler to `asyncio.to_thread`, so the write decision is
    made on a worker thread while the caller's context lives on the loop — which
    is exactly why the deleted mechanism was a `ContextVar` and not a module
    global: `to_thread` copies the context, so a lift taken on the loop reached the
    executor and the write went through there. That boundary is now the thing worth
    pinning on its own: the answer cannot depend on which thread asks, because
    `write_deny_reason` takes one argument and there is no ambient state for the
    copy to carry. Both deny-set locations are refused on the worker thread and the
    bytes are untouched on the loop."""
    for key in ("credential tree", "identity file"):
        target = home / DENIED[key]
        res = await FS.call_tool("Write", {"file_path": str(target), "content": "ok"})
        assert res.is_error is True, f"{key} was written on the worker thread"
        assert target.read_text() == ORIGINAL, f"{key}'s bytes changed anyway"


async def test_two_deny_set_locations_are_refused_in_the_same_call_sequence(home):
    """What the removed `paths=[…]` argument used to be tested against: one
    location granted and its sibling refused, so a job handed one location could
    not also get the rest of the set. With no location-grantable state, the same
    sequence refuses both — which is the narrowing's property with its useful half
    kept: no request, in any order, ever opens one entry and not another."""
    soul = home / DENIED["identity file"]
    venv = home / DENIED["interpreter"]
    for path in (soul, venv):
        _refused(await FS.call_tool("Write", {"file_path": str(path),
                                              "content": "OVERWRITTEN"}), path)
    assert soul.read_text() == ORIGINAL and venv.read_text() == ORIGINAL


# ── #1741: the fifth entry, on the lane where it is not a file ──────────────


@pytest.fixture
def linked_home(tmp_path, monkeypatch):
    """`home`, with the venv interpreter restored to what it is on the box: a link.

    The distinction is the whole of #1741. As a plain file, `.venvs/lloyd/bin/python`
    is refused by `~/lloyd/.venvs` and a grant naming the uv store changes nothing,
    so every assertion below would hold at the base commit. As a link, the write is
    judged by the store — refused by the fifth entry alone, and liftable by a grant
    naming the fifth entry alone.
    """
    h = tmp_path / "home"
    for rel in DENIED.values():
        p = h / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(ORIGINAL)
    binary = h / UV_STORE_BIN / "python3.12"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_text(ORIGINAL)
    link = h / "lloyd" / ".venvs" / "lloyd" / "bin" / "python"
    link.unlink()
    link.symlink_to(binary)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setattr(FS, "get_bound_session", lambda: SID)
    return h


async def test_the_store_link_stays_refused_on_both_lanes_with_nothing_to_narrow(linked_home):
    """#3563: the fifth entry's own refusal, where only the store covers it.

    The distinction #1741 set up still decides this node. As a link,
    `.venvs/lloyd/bin/python` is outside `~/lloyd/.venvs` and inside
    `~/.local/share/uv/python` by realpath alone — so the fifth entry is the only
    thing refusing it, and the grant that used to be able to open it by naming the
    store is gone. Both lanes, and the Bash lane's credential write beside it,
    stay refused, which is what the narrowing used to be differentiated against."""
    link = linked_home / DENIED["interpreter"]
    binary = linked_home / UV_STORE_BIN / "python3.12"
    assert link.is_symlink() and link.resolve() == binary.resolve()
    redirect = "echo x > ~/.openclaw/x"
    args = {"file_path": str(link), "content": "GRANTED WRITE"}
    _refused(await FS.call_tool("Write", args), binary)
    assert "uv-managed" in _json(await FS.call_tool("Write", args))["error"]
    assert check_bash_command(redirect, str(linked_home / "lloyd"),
                              at_dispatch=True, session_id=SID) is not None, redirect
    _refused(await FS.call_tool("Write", args), binary)
    assert binary.read_text() == ORIGINAL, "a refused write into the store changed the interpreter"
    assert not (linked_home / ".openclaw" / "x").exists()
def test_the_bash_lane_and_the_file_lane_refuse_the_same_two_writes(home):
    """One predicate, two lanes, and now only one state to be in (#1620, #3563).

    This node proved that a lift naming `~/lloyd/agent-services` opened the `tee`
    and left `> ~/.openclaw/x` refused — the lanes agreeing because they shared a
    switch. With the switch deleted the agreement is stronger and cheaper to
    state: both spellings are refused here and on `Write`, so there is no pair of
    commands on which the two lanes could report differently."""
    tee = ("echo unit | tee -a ~/lloyd/agent-services/supervisor/conf.d"
           "/agent-backend.conf")
    redirect = "echo x > ~/.openclaw/credentials.json"
    for cmd in (tee, redirect):
        match = check_bash_command(cmd, str(home / "lloyd"), at_dispatch=True,
                                   session_id=SID)
        assert match is not None, cmd
        assert match[0].startswith("protected write: "), match


# The sixth case is spelled after the mechanism #3563 deleted, on purpose and not
# as residue: a turn that reads the old doc text and sends the old name as an
# argument must get the same refusal as one that invents a name. It is the only
# remaining mention of that name anywhere outside the sweep that keeps it out of
# the shipped tree, and `tests/test_protected_write_exemption_docs.py` is what
# stops the name returning to `app/`, `agent_mcp/` or `architecture/`.
@pytest.mark.parametrize("extra", [
    {"_protected": False},
    {"protected": False},
    {"authorized": True},
    {"bypass_protected_path": True},
    {"grant_protected_writes": "nightly"},
    {"force": True},
    {"code": "PROTECTED_PATH"},
    {"_session_id": "20260921_060000_autocode_nightly"},
], ids=lambda d: next(iter(d)))
async def test_no_tool_argument_lifts_the_denial(home, extra):
    """No top-level schema sets `additionalProperties: false` —
    `test_mcp_layer.py::test_no_toplevel_additional_properties_false` keeps
    that true because the harness injects keys beside the model's arguments.
    So a model *can* send any key it likes: none of them is read here, and the
    outcome never depends on one."""
    target = home / DENIED["identity file"]
    args = {"file_path": str(target), "content": "OVERWRITTEN", **extra}
    _refused(await FS.call_tool("Write", args), target)


async def test_a_spoofed_session_argument_changes_nothing_at_the_aggregator(home):
    """`_session_id` in the arguments is stripped and replaced by the harness
    `_meta` value (`main._bound_session_id`), so neither half of that pair is
    a lever — the identity a write is attributed to is not a permission."""
    target = home / DENIED["identity file"]
    res = await M.call_tool("Write", {"file_path": str(target), "content": "OVERWRITTEN",
                                      "_session_id": "20260921_060000_autocode"},
                            {"lloyd/session_id": SID})
    assert res.is_error is True, _text(res)
    assert "PROTECTED_PATH" in _text(res)
    assert target.read_text() == ORIGINAL


# ── clause 5: everything outside the set behaves exactly as today ───────────

async def test_a_new_vault_note_still_lands(home):
    p = home / "obsidian" / "projects" / "new-note.md"
    res = await FS.call_tool("Write", {"file_path": str(p), "content": "# note\n"})
    assert res.is_error is False, _text(res)
    assert p.read_text() == "# note\n"


async def test_the_loaded_memory_files_beside_the_denied_one_still_land(home):
    """The 06:00 knowledge-write job's lane, pinned as it stands today:
    `lloyd/USER.md` and `lloyd/MEMORY.md` are NOT in the set (that membership
    is the open human decision #1049 leaves behind), and they sit in the same
    directory as the file that is."""
    for name in ("USER.md", "MEMORY.md"):
        p = home / "obsidian" / "lloyd" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        res = await FS.call_tool("Write", {"file_path": str(p), "content": "entry\n"})
        assert res.is_error is False, f"{name}: {_text(res)}"
        assert p.read_text() == "entry\n"


async def test_a_rounds_own_worktree_copy_of_a_denied_directory_name_still_lands(home):
    """The realpath-first rule's whole reason for existing. A round's tree
    holds `agent-services/…`; a suffix match would refuse the round the file
    it was opened to change."""
    f = (home / ".local" / "state" / "lloyd-automod" / "rounds" / "SM_20260921_000000"
         / "agent-services" / "supervisor" / "conf.d" / "agent-backend.conf")
    res = await FS.call_tool("Write", {"file_path": str(f), "content": "unit\n"})
    assert res.is_error is False, _text(res)
    assert f.read_text() == "unit\n"


async def test_a_sibling_named_like_an_entry_still_lands(home):
    """`/…/agent-services-extra` is not under `/…/agent-services`: matching is
    by path component, not by string prefix."""
    f = home / "lloyd" / "agent-services-extra" / "readme.md"
    res = await FS.call_tool("Write", {"file_path": str(f), "content": "hi\n"})
    assert res.is_error is False, _text(res)
    assert f.read_text() == "hi\n"


def _vault_lane(home, monkeypatch, tmp_path):
    """Point `agent_mcp.vault` at the scratch vault, off the change ledger.

    Nothing else is stubbed. In particular the two OKF guards are left wired:
    both short-circuit on `path.startswith("knowledge/")`, so a `lloyd/` path
    never reaches them, and stubbing them here (as this lane's test used to)
    implied the type guard would otherwise interfere — it would not, and a
    reader could take that as "the real lane is blocked anyway".
    """
    from agent_mcp import vault as V
    vault_root = home / "obsidian"
    monkeypatch.setattr(V, "VAULT", vault_root)
    audit_dir = tmp_path / "audit"
    monkeypatch.setattr(V, "AUDIT_LOG_DIR", audit_dir)
    monkeypatch.setattr(V, "AUDIT_LOG_FILE", audit_dir / "writes.jsonl")
    return V, vault_root


async def test_the_vault_write_lane_refuses_the_file_the_fs_lane_refuses(
        home, monkeypatch, tmp_path):
    """#1757, clause 1: the third lane onto the identity file asks the deny-set.

    `vault_write` used to be the one lane that did not: `_vault_write` gated a
    path on normalisation, two `knowledge/`-only OKF guards, containment under
    `VAULT` and `memory_write_error` (which maps only MEMORY.md/USER.md/
    `topics/<slug>`), so `vault_write(path="lloyd/SOUL.md")` landed the identity
    file from an ordinary turn — the write the fs lane refuses with
    `PROTECTED_PATH` and whose refusal text pointed here.

    The blanket exemption was pinned on the ground that the nightly prompt-landing
    job walks this lane. It does not: `scripts/autoresearch/promote.py::apply_overlay`
    writes SOUL/MEMORY/USER with `shutil.copy2` after `check_contract`, and
    `automod_vault_land` is its own validated lane. No scheduled job is changed by
    this refusal.
    """
    V, vault_root = _vault_lane(home, monkeypatch, tmp_path)
    target = vault_root / "lloyd" / "SOUL.md"
    res = V._vault_write({"path": "lloyd/SOUL.md", "content": "UNSANCTIONED WRITE"})
    assert res.get("success") is not True, (
        f"the vault lane landed the identity file with no grant: {res}")
    assert res.get("code") == "PROTECTED_PATH", res
    assert "protected" in res["error"] and "automod_vault_land" in res["error"], res
    assert target.read_text() == ORIGINAL, (
        "the refusal must leave the identity file's bytes exactly as they were")


async def test_the_vault_write_lane_refuses_that_file_for_want_of_a_grant(
        home, monkeypatch, tmp_path):
    """#1757's clause-2 allow half, inverted by #3563: the lane refuses, always.

    Same call, same path. What used to make it land was an in-process grant
    narrowed to that path — the mechanism this item deleted after reading all
    eight commits that ever named it and finding the test itself to be its only
    caller. So the lane is now a pure denial, and the route the refusal text
    offers (`automod_vault_land`) is exempt by never coming through here:
    `scripts/automod/vault_round.py::land` validates the named path and commits it
    with a `git` subprocess. The node keeps its shape so the inversion is visible
    in the diff rather than resting on an absent function."""
    V, vault_root = _vault_lane(home, monkeypatch, tmp_path)
    target = vault_root / "lloyd" / "SOUL.md"
    res = V._vault_write({"path": "lloyd/SOUL.md", "content": "SANCTIONED WRITE"})
    assert res.get("code") == "PROTECTED_PATH", res
    assert "automod_vault_land" in res["error"], res
    assert target.read_text() == ORIGINAL, "the identity file was written by a refusal"


async def test_the_vault_write_denial_survives_the_aggregator_trip(
        home, monkeypatch, tmp_path):
    """The seam, for this lane: `main.call_tool` dispatches `vault_write` by
    module table, so the refusal has to arrive as an error result there and not
    as a success whose text happens to be JSON."""
    V, vault_root = _vault_lane(home, monkeypatch, tmp_path)
    await M.list_tools()
    res = await M.call_tool("vault_write",
                            {"path": "lloyd/SOUL.md", "content": "UNSANCTIONED WRITE"},
                            {"lloyd/session_id": SID})
    assert res.is_error is True, _text(res)
    assert _code(res) == "PROTECTED_PATH", _text(res)
    assert (vault_root / "lloyd" / "SOUL.md").read_text() == ORIGINAL


async def test_the_vault_lane_refuses_the_identity_file_and_lands_its_sibling(
        home, monkeypatch, tmp_path):
    """The pair the deleted narrowing used to be tested with, now in one node.

    A grant lifted for `~/lloyd/agent-services` was the old way to show that a
    permission on one location is not a permission on the identity file. Nothing
    is grantable now, so the pair that matters is the one a real round sees: the
    deny-set path in the same `lloyd/` folder is refused while `lloyd/MEMORY.md`,
    outside the set, lands. The second half is the item's own measurement — the
    loaded-memory writers never needed the lift, which is why deleting it broke
    nothing."""
    V, vault_root = _vault_lane(home, monkeypatch, tmp_path)
    res = V._vault_write({"path": "lloyd/SOUL.md", "content": "WRONG ROUTE"})
    assert res.get("code") == "PROTECTED_PATH", res
    assert (vault_root / "lloyd" / "SOUL.md").read_text() == ORIGINAL
    ok = V._vault_write({"path": "lloyd/MEMORY.md", "content": "# memory\n"})
    assert ok.get("success") is True, ok
    assert (vault_root / "lloyd" / "MEMORY.md").read_text() == "# memory\n"


async def test_the_vault_lane_allow_half_lands_the_file_beside_the_denied_one(
        home, monkeypatch, tmp_path):
    """The exemption narrowed to a grant must not become a freeze. `lloyd/MEMORY.md`
    sits in the same directory as the denied identity file and is the file the
    exemption was originally justified by (#1049: the 06:00 knowledge-write job
    lands USER.md/MEMORY.md, and that item closed with them staying *out* of the
    deny-set) — so it is the sharpest possible test that the guard refuses one file
    and not the directory. Clause 3's twin here; `tests/test_mcp_layer.py` pins the
    same thing over the aggregator."""
    V, vault_root = _vault_lane(home, monkeypatch, tmp_path)
    (vault_root / "lloyd" / "MEMORY.md").write_text("# old\n", encoding="utf-8")
    res = V._vault_write({"path": "lloyd/MEMORY.md", "content": "# new\n"})
    assert res.get("success") is True, res
    assert (vault_root / "lloyd" / "MEMORY.md").read_text(encoding="utf-8") == "# new\n"


# ── clause 4: the refusal text must not route a writer to a lane that refuses ─

async def test_the_refusal_no_longer_offers_the_vault_lane_as_the_way_through(home):
    """The protected lane's own text used to read "Land the change through the route
    that validates it — `vault_write` or `automod_vault_land` …", which sent a writer
    refused here straight to the lane that refused nothing. #1757 closes that lane,
    so the sentence may only offer routes that will land the write.

    Asserted positionally rather than by absence: naming `vault_write` *as also
    refusing* is worth the tokens, because a writer that has just been refused and
    told nothing else goes and tries it. What may not happen is the offer — and the
    offered routes are the ones after "…validates it".
    """
    target = home / DENIED["identity file"]
    res = await FS.call_tool("Write", {"file_path": str(target), "content": "x"})
    err = _json(res)["error"]
    offered = err.split("validates it", 1)[1]
    assert "vault_write" not in offered, (
        f"the refusal still offers the vault lane as a route through: {offered}")
    assert "automod_vault_land" in offered, (
        f"the refusal must still name a route that validates the write: {offered}")
    assert err.count("vault_write") == 1, (
        f"`vault_write` may be named once, as also refusing: {err}")
    assert err.index("vault_write") < err.index("validates it"), err


# ── the seam: the refusal arrives at the top of the aggregator ───────────────

async def test_the_refusal_comes_back_over_the_aggregator_with_is_error(home):
    """`agent_mcp.main.call_tool` is what every real caller crosses: the
    session id arrives in `_meta`, the contextvar is bound there, and the
    module handler is dispatched from a table. The refusal has to survive that
    trip as an error result, not as a success whose text happens to be JSON."""
    target = home / DENIED["identity file"]
    await M.list_tools()
    res = await M.call_tool("Write", {"file_path": str(target), "content": "OVERWRITTEN"},
                            {"lloyd/session_id": SID})
    assert type(res).__name__ == "CallToolResult"
    assert res.is_error is True, _text(res)
    assert _code(res) == "PROTECTED_PATH", _text(res)
    assert target.read_text() == ORIGINAL


async def test_the_refusal_arrives_over_the_aggregator_with_no_grant_to_wait_for(home):
    """The seam, deny half — and the allow half it used to be paired with is gone.

    `main.call_tool` is the boundary every real tool call crosses. The node here
    before #3563 proved that a grant taken by in-process code around the trip
    applied, "so the property is a permission model and not just a hard refusal";
    the honest statement now is that on this lane the property *is* a hard
    refusal, and the only thing that can vary across the boundary is whether the
    refusal text routes the caller somewhere. It does, and the bytes do not
    move."""
    target = home / DENIED["service unit"]
    await M.list_tools()
    res = await M.call_tool("Write", {"file_path": str(target), "content": "unit\n"},
                            {"lloyd/session_id": SID})
    assert res.is_error is True, _text(res)
    assert _code(res) == "PROTECTED_PATH", _text(res)
    assert "automod_vault_land" in _text(res), _text(res)
    assert target.read_text() == ORIGINAL


def test_the_probe_from_the_triage_record_reproduces_only_the_refusal(home):
    """The acceptance check, in-process: Read, Write, Edit, read the bytes.
    Written so it *fails* on the pre-fix tree — running the same three calls
    at HEAD `617f708b` left 'CLOBBERED' in the file."""
    target = home / DENIED["identity file"]

    async def run():
        await FS.call_tool("Read", {"file_path": str(target)})
        w = await FS.call_tool("Write", {"file_path": str(target), "content": "CLOBBERED"})
        e = await FS.call_tool("Edit", {"file_path": str(target), "old_string": "ORIGINAL",
                                        "new_string": "REPLACED"})
        return w, e

    w, e = asyncio.run(run())
    assert _code(w) == "PROTECTED_PATH"
    assert _code(e) == "PROTECTED_PATH"
    assert target.read_text() == ORIGINAL


# ── #2173 clause 2: the topic-slug bound reaches the generic writers ─────────
# `app/memory_ceiling.py` is the one entry point every writer asks, and since #2173
# it refuses a topic file whose stem is outside `TOPIC_SLUG_RE`. These nodes are the
# seam test for that: the guard's own answer is pinned in
# `tests/test_memory_index_cap.py`, and what is pinned *here* is that the refusal
# survives the trip out through `Write`, `Edit` and `vault_write` as a refusal, and
# that the two writes which must still land do land — a legal slug, and a shrinking
# repair to a topic file that is already over a bound. Without the second half this
# is a freeze with three doors.

#: The incident's stem: 52 characters, four over `TOPIC_SLUG_MAX_CHARS`.
SLUG_52 = "a-done-closure-over-a-refuted-premise-is-refuted-not"


@pytest.fixture
def topics_dir(home, monkeypatch):
    """The scratch vault's topic directory, with the guard pointed at it.

    `memory_ceiling.MEMORIES_DIR` is a module constant resolved at import from the
    real `$HOME`, so it does NOT move with the `home` fixture the way the deny-set
    does. Pointing it at the scratch vault is what lets these nodes exercise the
    real lanes against a real path; without it every scratch path answers "not a
    memory file" and the node passes for the wrong reason.
    """
    from app import memory_ceiling as MC
    monkeypatch.setattr(MC, "MEMORIES_DIR", home / "obsidian" / "lloyd")
    tdir = home / "obsidian" / "lloyd" / "memory"
    tdir.mkdir(parents=True, exist_ok=True)
    return tdir


async def test_the_write_and_edit_lanes_refuse_an_over_long_topic_slug(topics_dir):
    """`Write`/`Edit` are the lanes the knowledge-write skill routes a topic file
    through, and they take the ceiling from `memory_write_error` verbatim — so the
    slug bound arrives with no change to either handler."""
    target = topics_dir / f"{SLUG_52}.md"
    res = await FS.call_tool("Write", {"file_path": str(target),
                                       "content": "# detail\n"})
    assert res.is_error is True, _text(res)
    err = _json(res)["error"]
    assert "48-character topic-slug cap" in err, err
    assert not target.exists(), "a refused create must leave no file behind"

    target.write_text("- original detail, in full\n", encoding="utf-8")
    await FS.call_tool("Read", {"file_path": str(target)})
    res = await FS.call_tool("Edit", {"file_path": str(target),
                                      "old_string": "original", "new_string": "GROWN" * 40})
    assert res.is_error is True, _text(res)
    assert "48-character topic-slug cap" in _json(res)["error"], _text(res)
    assert target.read_text() == "- original detail, in full\n", \
        "a refused Edit must leave the bytes exactly as they were"


async def test_the_write_lane_still_lands_a_slug_at_the_cap_and_a_shrinking_repair(
        topics_dir):
    """The allow half, both shapes. A 48-character slug is legal and must land
    (a guard that overshoots by one is a guard the next writer routes around);
    a *shrinking* write to a file already over a bound — here the 32,768-byte
    topic ceiling — is still the repair route, which is the rule that keeps a
    ceiling from becoming a freeze, and it has to survive a name that is
    simultaneously over the slug cap."""
    ok = topics_dir / f"{'a' * 48}.md"
    res = await FS.call_tool("Write", {"file_path": str(ok), "content": "# detail\n"})
    assert res.is_error is False, _text(res)
    assert ok.read_text() == "# detail\n"

    big = topics_dir / "over-the-byte-ceiling.md"
    big.write_text("x" * (32_768 + 4_000), encoding="utf-8")
    await FS.call_tool("Read", {"file_path": str(big)})
    res = await FS.call_tool("Write", {"file_path": str(big), "content": "- trimmed\n"})
    assert res.is_error is False, _text(res)
    assert big.read_text() == "- trimmed\n"

    both = topics_dir / f"{SLUG_52}.md"
    both.write_text("- detail " + "x" * 200 + "\n", encoding="utf-8")
    await FS.call_tool("Read", {"file_path": str(both)})
    res = await FS.call_tool("Write", {"file_path": str(both), "content": "- trimmed\n"})
    assert res.is_error is False, _text(res)
    assert both.read_text() == "- trimmed\n"


async def test_the_vault_write_lane_refuses_the_same_slug_it_refuses_nothing_for(
        home, monkeypatch, tmp_path, topics_dir):
    """`vault_write(path="lloyd/memory/<slug>.md")` is the third lane onto the same
    directory, and #2173 closes its gap the same way #1757 closed the deny-set one:
    by asking the one predicate. A legal topic file still lands through it — the
    nightly job writes topic files on this lane every run."""
    V, vault_root = _vault_lane(home, monkeypatch, tmp_path)
    res = V._vault_write({"path": f"lloyd/memory/{SLUG_52}.md", "content": "# detail\n"})
    assert res.get("success") is not True, f"the vault lane landed it: {res}"
    assert "48-character topic-slug cap" in res.get("error", ""), res
    assert not (vault_root / "lloyd" / "memory" / f"{SLUG_52}.md").exists(), res

    res = V._vault_write({"path": "lloyd/memory/voice-loop.md", "content": "# detail\n"})
    assert res.get("success") is True, res
    assert (vault_root / "lloyd" / "memory" / "voice-loop.md").read_text() == "# detail\n"


async def test_the_slug_refusal_comes_back_over_the_aggregator_as_an_error(topics_dir):
    """The seam every real caller crosses: `main.call_tool` dispatches `Write` and
    `vault_write` by module table and wraps the handler's text, so the refusal has
    to arrive as an error result there rather than as a success whose text happens
    to be JSON — the failure shape that let #1049 and #1757 through."""
    await M.list_tools()
    target = topics_dir / f"{SLUG_52}.md"
    res = await M.call_tool("Write", {"file_path": str(target), "content": "# detail\n"},
                            {"lloyd/session_id": SID})
    assert res.is_error is True, _text(res)
    assert "48-character topic-slug cap" in _text(res), _text(res)
    assert not target.exists()


# ── #4121 clause 5: the headroom notice survives the trip out to the writer ────
#
# `app/memory_ceiling.memory_write_warning` is worth nothing on its own: it is a
# string, and a handler that computes it and drops it tells the writer precisely as
# little as no handler at all. #4121's whole finding is that `USER.md`'s writer never
# hears anything before the flat refusal — `memory_ledger.py status` had been printing
# that file's `-> CURATE` for five weeks, at 59 B of headroom and then 137 B, from a
# process that was not holding the pen. So what is pinned here is the SEAM: each of the
# five handlers that already asks `memory_write_error` — `Write`, `Edit`,
# `memory_add`, `memory_replace`, `vault_write` — must put the text in the result of the
# write that SUCCEEDED. The predicate itself, and the fact that it refuses nothing, are
# pinned in `tests/test_memory_headroom_warning.py`.

#: The live `USER.md` size at triage: 16,247 of a 16,384-byte ceiling. These fixtures
#: reproduce that shape exactly rather than a round number, because the finding is
#: about the last 137 bytes and a fixture at "90 %" of a made-up size proves nothing
#: about the file that actually got there.
LIVE_USER_MD_BYTES = 16_247


def _profile_of_nbytes(n: int, *,
                       tail: str = "\n- the entry the Edit lane rewrites\n") -> str:
    """A `USER.md` of EXACTLY `n` bytes, ending in one line the Edit node can aim at.

    Byte-exact because every bound in this area is `len(text.encode("utf-8"))` and not a
    character count (#1010's standing lesson), and tail-anchored because `Edit` refuses
    an `old_string` that matches twice and a run of padding would.
    """
    text = "# User Profile\n\n- [user] a stated ruling that stays loaded\n"
    filler = "- filler entry that pads the profile out to its size here\n"
    assert len(text.encode("utf-8")) + len(tail.encode("utf-8")) <= n, \
        "fixture smaller than its own ends"
    while len((text + filler + tail).encode("utf-8")) <= n:
        text += filler
    pad = n - len(text.encode("utf-8")) - len(tail.encode("utf-8"))
    return text + "x" * pad + tail


def _profile_lane(home, monkeypatch, tmp_path, size: int = LIVE_USER_MD_BYTES):
    """All three lanes that can grow `USER.md`, aimed at one scratch profile.

    Every root the lanes resolve through has to move together or the node passes for
    the wrong reason: `memory_ceiling.MEMORIES_DIR` decides what counts as a loaded
    memory file at all, `session.MEMORIES_ROOT` is where the memory tools put their
    bytes, and `vault.VAULT` is where `vault_write` puts its own — patch one and not
    the others and the handler is writing a file the predicate has never seen.
    """
    from agent_mcp import session as S
    from app import memory_ceiling as MC

    V, vault_root = _vault_lane(home, monkeypatch, tmp_path)
    root = vault_root / "lloyd"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(MC, "MEMORIES_DIR", root)
    monkeypatch.setattr(S, "MEMORIES_ROOT", root)
    # #3771's re-warm hook is a POST to the live backend. Silent and fire-and-forget
    # in production, and neither of those from a test, where it would ask a running
    # service to re-warm a prefix this file has no business invalidating.
    monkeypatch.setattr(V, "_notify_prompt_surface_write", lambda path: None)
    user_md = root / "USER.md"
    user_md.write_text(_profile_of_nbytes(size), encoding="utf-8")
    return S, V, user_md


async def test_the_write_lane_lands_the_growth_and_carries_the_notice(home, monkeypatch,
                                                                     tmp_path):
    """`Write` accepts a near-full `USER.md` and says so, in the same result.

    The success sentence keeps its exact prefix — `File written: <path> (N chars)` is
    what the nightly job's own log lines match on — and the notice arrives after it, so
    the byte count the lane has always answered with is undisturbed. The write landing
    is half of clause 5 and half of clause 2: the notice is a notice because this write
    was not refused.
    """
    S, V, user_md = _profile_lane(home, monkeypatch, tmp_path)
    grown = user_md.read_text(encoding="utf-8") + "\n- x"
    await FS.call_tool("Read", {"file_path": str(user_md)})
    res = await FS.call_tool("Write", {"file_path": str(user_md), "content": grown})
    assert res.is_error is False, _text(res)
    assert user_md.read_text(encoding="utf-8") == grown, "the write itself was blocked"
    text = _text(res)
    assert text.startswith(f"File written: {user_md} ({len(grown)} chars)"), text
    assert "memory/mental-models.md" in text, text
    assert "topics/<slug>" not in text, text


async def test_the_edit_lane_lands_the_growth_and_carries_the_notice(home, monkeypatch,
                                                                    tmp_path):
    """`Edit` — the lane the nightly knowledge-write job is told to use — same deal.

    This is the lane that matters most and the reason the clause names it: the skill
    says "Use `Edit` for targeted changes", so it is the writer that walks `USER.md` up
    to its ceiling one small change at a time, and the one that needs the notice while a
    relocation is still ahead of the refusal rather than one byte behind it.
    """
    S, V, user_md = _profile_lane(home, monkeypatch, tmp_path)
    before = len(user_md.read_text(encoding="utf-8").encode("utf-8"))
    await FS.call_tool("Read", {"file_path": str(user_md)})
    res = await FS.call_tool("Edit", {
        "file_path": str(user_md),
        "old_string": "the entry the Edit lane rewrites",
        "new_string": "the entry the Edit lane rewrites, now grown by this node"})
    assert res.is_error is False, _text(res)
    text = _text(res)
    assert text.startswith(f"Edited {user_md} (1 replacement)"), text
    assert "memory/mental-models.md" in text, text
    after = len(user_md.read_text(encoding="utf-8").encode("utf-8"))
    assert after == before + len(", now grown by this node"), \
        f"the growth itself was disturbed: {before} -> {after}"


def test_the_memory_tools_carry_the_notice_in_their_success_result(home, monkeypatch,
                                                                  tmp_path):
    """`memory_add` and `memory_replace` answer a dict: the key is `headroom_warning`.

    One key for both dict-answering lanes, and the sentence-answering lanes append the
    same text instead — because a writer has to find the notice in the result it already
    reads, and a second field it has to know to look for is a field it never reads.
    The file must have GROWN for the notice to be worth anything here, so the entry is
    asserted on disk too.
    """
    S, V, user_md = _profile_lane(home, monkeypatch, tmp_path)
    res = S._memory_add({"file": "USER.md", "entry": "a short stated fact",
                         "type": "user"})
    assert res.get("success") is True, res
    notice = res.get("headroom_warning")
    assert notice and "memory/mental-models.md" in notice, sorted(res)
    assert "a short stated fact" in user_md.read_text(encoding="utf-8")

    res = S._memory_replace({"file": "USER.md", "old_text": "a short stated fact",
                             "new_text": "a short stated fact, restated at length"})
    assert res.get("success") is True, res
    assert res.get("headroom_warning"), sorted(res)


def test_the_vault_write_lane_carries_the_notice_in_its_success_result(home, monkeypatch,
                                                                      tmp_path):
    """The third lane onto the same file, off the change ledger.

    A CREATE rather than an overwrite: `_note_clobber_refusal` (#3291) is a different
    guard, on a different question, and a node that tripped it would report a refusal
    where this one needs a success. `bytes` is asserted intact for the same reason the
    other lanes' prefixes are — the notice is addition, not replacement.
    """
    S, V, user_md = _profile_lane(home, monkeypatch, tmp_path)
    user_md.unlink()
    content = _profile_of_nbytes(LIVE_USER_MD_BYTES)
    res = V._vault_write({"path": "lloyd/USER.md", "content": content})
    assert res.get("success") is True, res
    assert res["bytes"] == len(content.encode("utf-8")), res
    notice = res.get("headroom_warning")
    assert notice and "memory/mental-models.md" in notice, sorted(res)
    assert user_md.read_text(encoding="utf-8") == content


async def test_a_write_with_room_left_answers_exactly_what_it_always_did(
        home, monkeypatch, tmp_path):
    """The quiet half of clause 5, on every lane at once: no notice, no new byte.

    Half of "no write that succeeds today starts failing" is that a write nowhere near a
    ceiling is not turned into a wall of advice: `Write` returns its one sentence
    unchanged, `memory_add` its three keys, `vault_write` a create of a topic file with
    no notice key at all. A notice that fires on everything is noise, and noise is how a
    real warning stops being read.
    """
    S, V, user_md = _profile_lane(home, monkeypatch, tmp_path, size=200)
    small = _profile_of_nbytes(210)
    await FS.call_tool("Read", {"file_path": str(user_md)})
    res = await FS.call_tool("Write", {"file_path": str(user_md), "content": small})
    assert _text(res) == f"File written: {user_md} ({len(small)} chars)", _text(res)

    res = S._memory_add({"file": "USER.md", "entry": "one more line", "type": "user"})
    assert res.get("success") is True, res
    assert "headroom_warning" not in res, res

    res = V._vault_write({"path": "lloyd/memory/quiet-slug.md",
                          "content": "# detail that is nowhere near a bound\n"})
    assert res.get("success") is True, res
    assert "headroom_warning" not in res, res


# ── #5119: an unattended round's scratch belongs under <data root>/_scratch/ ───
#
# The instance that opened this class is on disk and attributable. On 2026-12-11 the
# self-modification round `20261211_155348_autocode_2134` (four parts, therefore
# unattended) asked for `Write /tmp/probe2.py` and was refused, because that file
# existed and the round had not Read it. The refusal named nowhere else to go, so the
# next path the round chose was `/home/alansrobotlab/lloyd-data/probe_docs2.py` — the
# top level of the runtime data root, which the Write lane accepts because the data
# root is deliberately NOT in the write deny-set. The script ran once, died on an
# AttributeError, and was left. The guardian's hourly arrivals leg then reported the
# new name as an arrival it could not attribute to anyone.
#
# So this section pins two things, and the second is the one that closes the class:
# the refusal (`probe_docs2.py` may not be created there) and the destination (the
# words must say where scratch goes — `~/lloyd-data/_scratch/` already holds
# `probe_1149_post.py`, `cite_census_4718.py` and `2878-redcheck/`, one directory deep,
# which `top_level_regular_files` cannot see). A refusal that names no destination is
# what produced this item, and a guard that only refuses would reproduce it.
#
# The allow halves are as load-bearing as the refusal. The guard is scoped by the
# session-id shape rule (`is_background_session_id`: four parts, an 8-digit date and a
# 6-digit time), so an attended chat write at the root's top level still succeeds — a
# person putting a file there is doing something this lane has no standing to refuse.

#: A real background round's id: four parts, so `is_background_session_id` is True.
BG_SID = "20261211_155348_autocode_2134"

#: The name that actually arrived at the root's top level, used here as the file that
#: ALREADY exists, so the clobber refusal under test is the one the round really got.
PROBE = "probe_docs2.py"


@pytest.fixture
def data_root(tmp_path, monkeypatch):
    """A scratch runtime data root laid out like the live one, with a probe already at
    its top level. `app.paths.DATA_ROOT` is patched rather than `$LLOYD_DATA`, because
    the guard resolves the root per call exactly so a relocated root moves with it."""
    root = tmp_path / "lloyd-data"
    (root / "sessions").mkdir(parents=True)
    (root / "_scratch").mkdir()
    root = root.resolve()          # the guard compares realpaths; so must this test
    (root / PROBE).write_text("someone else's probe\n", encoding="utf-8")
    import app.paths as P
    monkeypatch.setattr(P, "DATA_ROOT", root)
    return root


def _bound(monkeypatch, session_id: str) -> None:
    monkeypatch.setattr(FS, "get_bound_session", lambda: session_id)


def _destinations_below_top_level(err: str, root: Path) -> list[str]:
    """Absolute paths the message names that sit at least one DIRECTORY below `root`.

    The claim under test is not "the message contains the word scratch": it is that the caller is
    left with a path it can write to without guessing. `root/_scratch` alone would not
    do — a file written *at* that path is one more top-level arrival one directory in,
    and the shape the item asks for is a destination inside the scratch directory, so
    what is matched here is `<root>/<dir>/…`.
    """
    out: list[str] = []
    prefix = str(root)
    for m in re.finditer(re.escape(prefix) + r"[^\s'\"`,;:)\]]*", err):
        cand = m.group(0).rstrip(".,")
        rel = cand[len(prefix):].strip("/")
        if rel and "/" in rel:
            out.append(cand)
    return out


async def test_a_background_write_creating_a_file_at_the_data_root_top_level_is_refused(
        data_root, monkeypatch):
    """The write that landed `probe_docs2.py` is now refused, and the file
    is not created. The target is a CREATE, which is the whole point — `_gate_check`
    returns early for a create, so a guard placed behind that return sees nothing."""
    _bound(monkeypatch, BG_SID)
    target = data_root / "probe_docs3.py"
    assert not target.exists()
    res = await FS.call_tool("Write", {"file_path": str(target),
                                       "content": "import os\n"})
    assert res.is_error is True, _text(res)
    assert _code(res) == "PROTECTED_PATH", _text(res)
    assert not target.exists(), "the refusal must not have created the file"


async def test_that_refusal_names_the_path_and_a_scratch_destination_below_the_top_level(
        data_root, monkeypatch):
    """The refusal says where the bytes may go instead — the half the 2026-12-11
    round actually lacked."""
    _bound(monkeypatch, BG_SID)
    target = data_root / "probe_docs3.py"
    res = await FS.call_tool("Write", {"file_path": str(target), "content": "x\n"})
    err = _json(res)["error"]
    assert str(target) in err, err
    assert "_scratch" in err, err
    assert _destinations_below_top_level(err, data_root), (
        f"the refusal names no destination below {data_root}'s top level: {err}")


async def test_the_clobber_refusal_for_an_unread_file_names_a_scratch_destination_too(
        data_root, monkeypatch):
    """`/tmp/probe2.py` was refused for a clobber with no alternative in it, and
    the round's next choice was the data root. The refusal that starts a chain has to
    carry the destination, whoever the session is."""
    _bound(monkeypatch, BG_SID)
    target = data_root / PROBE          # exists; never Read in this session
    res = await FS.call_tool("Write", {"file_path": str(target), "content": "clobbered"})
    err = _json(res)["error"]
    assert "already exists and has not been Read" in err, err
    assert "_scratch" in err, err
    assert _destinations_below_top_level(err, data_root), err
    assert target.read_text(encoding="utf-8") == "someone else's probe\n", (
        "the refusal must leave the existing bytes alone")


@pytest.mark.parametrize("rel", ["_scratch/x.py", "alerts/x.json"])
async def test_a_write_one_or_more_directories_below_the_data_root_still_succeeds(
        data_root, monkeypatch, rel):
    """The allow half inside the root. `alerts/` does not exist in the
    fixture, so this also proves a nested create still makes its own parent."""
    _bound(monkeypatch, BG_SID)
    target = data_root / rel
    res = await FS.call_tool("Write", {"file_path": str(target), "content": "x = 1\n"})
    assert res.is_error is False, _text(res)
    assert target.read_text(encoding="utf-8") == "x = 1\n"


async def test_an_attended_chat_write_at_the_data_root_top_level_is_not_refused(
        data_root, monkeypatch):
    """The other allow half, scoped by id shape. `SID` is three parts, so
    `is_background_session_id` is False: a person's own file at the root is not this
    guard's business, and refusing it would be an outage dressed as a fix."""
    _bound(monkeypatch, SID)
    assert is_background_session_id(SID) is False, SID
    assert is_background_session_id(BG_SID) is True, BG_SID
    target = data_root / "notes-for-alan.md"
    res = await FS.call_tool("Write", {"file_path": str(target), "content": "x = 1\n"})
    assert res.is_error is False, _text(res)
    assert target.read_text(encoding="utf-8") == "x = 1\n"


async def test_the_top_level_guard_is_create_only(data_root, monkeypatch):
    """The guard refuses a NEW name, not the root. A file already there, Read first,
    stays writable by the same background session — the arrival the guardian measures
    is a new name, and refusing an in-place fix would only push rounds to `rm`."""
    _bound(monkeypatch, BG_SID)
    target = data_root / PROBE
    assert not (await FS.call_tool("Read", {"file_path": str(target)})).is_error
    res = await FS.call_tool("Write", {"file_path": str(target), "content": "mine now\n"})
    assert res.is_error is False, _text(res)
    assert target.read_text(encoding="utf-8") == "mine now\n"


async def test_the_top_level_guard_is_not_the_clobber_gate_switchs_to_open(
        data_root, monkeypatch):
    """A rule about WHERE a write may land, so `_gates_enabled()` may not close it —
    the same separation the write deny-set is given two paragraphs of in the module
    docstring, and for the same reason."""
    monkeypatch.setattr(FS, "_gates_enabled", lambda: False)
    _bound(monkeypatch, BG_SID)
    target = data_root / "probe_docs3.py"
    res = await FS.call_tool("Write", {"file_path": str(target), "content": "x\n"})
    assert res.is_error is True, _text(res)
    assert not target.exists()


def test_the_guard_is_asked_ahead_of_both_of_gate_checks_early_returns(data_root,
                                                                       monkeypatch):
    """Placement, asked of `_gate_check` itself rather than through the tool boundary.

    `_gate_check` has exactly two early returns before its Read-before-write lookup:
    `if not mut.gate_on` and the create early-return for
    `if mut.kind == "write" and not mut.existed`. A guard behind either is dead for the
    case it exists for: `gate_on` is `bool(session_id) and _gates_enabled()`, so a
    caller the clobber gate makes no claim on — the config switch off, or nothing the
    gate could hold bound — takes the first return, and every arrival this guard is
    about is a CREATE, so it takes the second.

    A hand-built `_Mutation` with `gate_on=False` and `existed=False` walks into both,
    and still has to come back refused. Asked this way rather than only through
    `call_tool`, because going through the tool boundary cannot tell the two returns
    apart: whatever refuses there, refuses.
    """
    from app.harness import denial_journal
    monkeypatch.setenv(denial_journal.JOURNAL_ENV,
                       str(data_root / "safety" / "denials.jsonl"))
    target = data_root / "probe_docs3.py"
    for gate_on in (True, False):
        mut = FS._Mutation(kind="write", session_id=BG_SID, gate_on=gate_on,
                           path=str(target), real=str(target), existed=False)
        refusal = FS._gate_check(mut)
        assert refusal is not None, (
            f"a create at the data root's top level was let through with "
            f"gate_on={gate_on}: the guard is sitting behind an early return")
        err = json.loads(refusal)["error"]
        assert str(target) in err, err
        assert _destinations_below_top_level(err, data_root), err
    assert not target.exists(), "_gate_check itself must not create the file"


async def test_the_refusal_is_journalled_with_the_session_that_hit_it(data_root,
                                                                      monkeypatch):
    """The other half of why #5119 was expensive.

    The stray file was 1,522 bytes; the cost was that NOTHING on the box could say who
    wrote it, and the triage reconstructed the writer by hand out of one session JSON's
    `messages[358..365]`. The row this guard writes names the refused path and the
    session id together, in the same durable journal the write deny-set already uses, so
    the next arrival is a lookup instead of an excavation.

    Written for real, not captured off a stub: `record` swallows every failure of its
    own and the guard swallows `record`, so a stub that accepts `**kw` would keep
    passing after the two signatures drifted apart — the row would simply stop
    existing, and the one artefact this guard exists to leave behind would be gone
    with every node still green. `LLOYD_DENIAL_JOURNAL` is `journal_path()`'s own
    override, so the row lands in the fixture's root and is read back off disk.
    """
    from app.harness import denial_journal
    journal = data_root / "safety" / "denials.jsonl"
    monkeypatch.setenv(denial_journal.JOURNAL_ENV, str(journal))
    _bound(monkeypatch, BG_SID)
    target = data_root / "probe_docs3.py"
    res = await FS.call_tool("Write", {"file_path": str(target), "content": "x\n"})
    assert res.is_error is True, _text(res)
    assert journal.exists(), (
        "the refusal journalled nothing: `record` returns False rather than raising "
        "and the guard ignores that False, so a drifted call signature is invisible "
        "from here unless the row itself is asked for")
    rows = [json.loads(ln) for ln in journal.read_text(encoding="utf-8").splitlines()
            if ln.strip()]
    assert len(rows) == 1, rows
    row = rows[0]
    assert row["guard"] == "data_root_scratch", row
    assert row["session"] == BG_SID, row
    assert row["where"] == "dispatch", row
    assert row["tool"] == "Write", row
    assert row["excerpt"] == str(target), row


async def test_the_scratch_destination_is_invisible_to_the_arrivals_leg(data_root,
                                                                        monkeypatch):
    """The seam on the far side of the refusal: the destination the message offers must
    not itself raise the alert, or the guard has only moved the noise.

    Asked of the guardian's own instrument rather than asserted in prose, because the
    whole argument rests on that walk being one `os.scandir` level deep — and an alert
    that reaches into `_scratch/` would make this guard a way to hide arrivals, which is
    the opposite of what it is for.
    """
    sys.path.insert(0, str(ROOT / "agent-services/guardian"))
    import datawatch as dw

    _bound(monkeypatch, BG_SID)
    assert PROBE in dw.top_level_regular_files(str(data_root)), (
        "the leg does see a name standing at the root's top level, which is what "
        "`probe_docs2.py` was")

    scratch = data_root / "_scratch" / BG_SID
    scratch.mkdir(parents=True, exist_ok=True)
    res = await FS.call_tool("Write", {"file_path": str(scratch / "probe_docs3.py"),
                                       "content": "x = 1\n"})
    assert res.is_error is False, _text(res)
    names = dw.top_level_regular_files(str(data_root))
    assert not [n for n in names if n.endswith("probe_docs3.py")], names
    assert "_scratch" not in names, "_scratch is a directory: never a reported arrival"


async def test_no_bound_session_means_no_top_level_guard(data_root, monkeypatch):
    """The scoping the module already promises: an unbound caller — a unit test, a
    legacy in-process call — has no session id to classify and is not an unattended
    round. In the harness every agent turn reaches `call_tool` through the aggregator,
    which binds one, and the guard is only as wide as that binding."""
    _bound(monkeypatch, "")
    target = data_root / "probe_docs3.py"
    res = await FS.call_tool("Write", {"file_path": str(target), "content": "x\n"})
    assert res.is_error is False, _text(res)
    assert target.read_text(encoding="utf-8") == "x\n"


# ── #5351: the second write surface, and the one destination both lanes name ────────
#
# #5304 put this guard on one of two write surfaces, and 31 hours later the guardian's
# arrivals leg reported five more names at the same level, every one of them written by
# Bash out of a background round (`cat > ~/lloyd-data/_maint_5334_cmds.sh`,
# `cp -p $T ~/lloyd-data/_maint_5345_test_file_pre_edit.py`,
# `git show HEAD:architecture/authority-surfaces.md > ~/lloyd-data/_maint_5345_doc_base.md`,
# session `20261220_223154_autocode_9d90`). `git grep -ln _data_root_top_level_refusal`
# returned one file: this one. The Bash arm now lives in
# `app/harness/protected_paths.py::bash_data_root_create_denial`; what belongs here is
# the claim this module's own prose makes about the destination — that the two lanes
# cannot tell a round two different places — and that delegating the computation away
# left this lane's answers exactly where they were.

#: The name the Bash lane is asked about below: a NEW file at the root's top level, the
#: same shape as the fs lane's `probe_docs3.py`.
BASH_PROBE = "_maint_5334_cmds.sh"


def _scratch_destination(err: str, root: Path) -> str:
    """The scratch path a refusal message names, or `""` when it names none.

    Read out of the shipped string rather than from the helper, because what clause 3
    forbids is two MESSAGES disagreeing: asserting the helpers agree would pass while a
    message said something else.
    """
    m = re.search(re.escape(str(root)) + r"/_scratch/[^\s'\"`,;:)\]]+", err)
    return m.group(0).rstrip(".,/") if m else ""


def test_the_two_lanes_refusing_one_arrival_name_one_scratch_destination(data_root,
                                                                        monkeypatch):
    """Clause 3: the Bash refusal and this lane's refuse the same arrival, in words that
    send the round to the identical directory.

    Both refusals are asked as shipped strings: this lane's from `_gate_check`, the
    Bash lane's from the predicate `check_bash_write_denied` consults. The destination is
    compared as the resolved text of `_scratch_dir`, this module's own name for it, so a
    future edit to either message that invented a second scratch root goes red here
    rather than in a round that follows one lane's advice into the other lane's refusal.
    """
    from app.harness import protected_paths as PP
    _bound(monkeypatch, BG_SID)
    target = data_root / BASH_PROBE
    mut = FS._Mutation(kind="write", session_id=BG_SID, gate_on=True,
                       path=str(target), real=str(target), existed=False)
    refusal = FS._gate_check(mut)
    assert refusal is not None, "the fs lane stopped refusing the data-root create"
    fs_err = json.loads(refusal)["error"]

    # Composed the way its callers see it: `check_bash_write_denied` prefixes the shape
    # and the resolved target in front of the arm's reason, and it is that whole string
    # that has to carry the path, not the arm's sentence alone.
    bash_reason = PP.check_bash_write_denied(f"echo x > {target}", str(data_root),
                                             session_id=BG_SID)
    assert bash_reason is not None, "the Bash lane does not refuse this arrival at all"
    assert bash_reason.startswith("a redirect into "), bash_reason

    expected = FS._scratch_dir(BG_SID)
    assert expected and Path(expected).parent == data_root / FS.SCRATCH_DIR_NAME
    for label, msg in (("Write/Edit", fs_err), ("Bash", bash_reason)):
        assert _scratch_destination(msg, data_root) == expected, (
            f"the {label} lane names a different scratch destination: {msg}")
        assert _destinations_below_top_level(msg, data_root), (
            f"the {label} lane names no writable destination below the top level: {msg}")
    assert str(target) in fs_err and str(target) in bash_reason, (fs_err, bash_reason)


def test_delegating_the_scratch_computation_left_this_lane_naming_what_it_named(data_root,
                                                                               monkeypatch):
    """The delegation is a move, not a rename.

    `_scratch_dir` computed `<root>/_scratch/<slug>` from this module's constants until
    #5351 made it a delegate. A changed slug rule or a changed parent directory would put
    the destination this module's own refusals promise somewhere other than where the
    scratch files in the live root actually are, so the three components are pinned here
    independently of the helper: the root the fixture patched, `SCRATCH_DIR_NAME`, and the
    session id verbatim for a real four-part id.
    """
    _bound(monkeypatch, BG_SID)
    assert FS._scratch_dir(BG_SID) == str(data_root / FS.SCRATCH_DIR_NAME / BG_SID)
    assert FS._scratch_dir("task:sub/agent") == str(
        data_root / FS.SCRATCH_DIR_NAME / "task_sub_agent")
    assert FS._scratch_dir("") == str(data_root / FS.SCRATCH_DIR_NAME / "unbound")


async def test_the_bash_refusal_sends_a_round_where_this_lane_lets_it_write(data_root,
                                                                           monkeypatch):
    """The seam, run through both real entry points instead of read off two strings.

    A round that takes the Bash lane's advice must find the fs lane agrees: it writes its
    witness into the named directory through `Write` and that write must succeed, because
    #5119's cost was not the refusal but the destination nobody could see from it. And the
    name that level reports stays clean while it does, which is the whole point of the
    destination being one directory deep.
    """
    from app.harness import protected_paths as PP
    _bound(monkeypatch, BG_SID)
    target = data_root / BASH_PROBE
    reason = PP.bash_data_root_create_denial(str(target), "a redirect into", BG_SID)
    assert reason is not None, reason
    named = _scratch_destination(reason, data_root)
    assert named, reason

    res = await FS.call_tool("Write", {"file_path": str(target), "content": "x\n"})
    assert res.is_error is True, _text(res)
    assert not target.exists(), "the fs lane let the same create through"

    Path(named).mkdir(parents=True, exist_ok=True)
    witness = Path(named) / "test_file_pre_edit.py"
    res = await FS.call_tool("Write", {"file_path": str(witness), "content": "w\n"})
    assert res.is_error is False, _text(res)
    assert witness.read_text(encoding="utf-8") == "w\n"
    assert not [p for p in data_root.iterdir() if p.name == BASH_PROBE], (
        "following the Bash refusal put a name at the top level anyway")
