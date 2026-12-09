"""#1963 — the guard-by-dispatch-path matrix is derived from the tree.

`architecture/guard-coverage.md` hand-maintains which dispatch path arms which
guard, and its own review found the prose wrong where a call-site grep is blind:
an arm made inside another installer's body. `app/harness/guard_arm_matrix.py`
reads installer bodies; `scripts/maintenance/guard_arm_matrix.py` prints it.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

from app.harness import capabilities as caps
from app.harness import guard_arm_matrix as G
from app.harness import outbound_content as OC

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "maintenance" / "guard_arm_matrix.py"
PAGE = ROOT / "architecture" / "guard-coverage.md"
INTERACTIVE = "app/routers/turn_options.py"


# ── clause 1: four guards, every dispatch path, the live tree ────────────────

def test_the_matrix_covers_the_four_hook_installed_guards():
    assert G.GUARDS == ("safety", "policy", "outbound_content", "action_review")
    names = {n for group in G.GUARD_INSTALLERS.values() for n in group}
    assert {"install_default_safety_hook", "install_policy_hook",
            "install_outbound_content_gate", "_install_action_review"} <= names
    assert set(OC.INSTALLERS) < names, (
        "the matrix is no wider than the one-gate pair it was meant to widen")


def test_every_dispatch_path_has_a_row_and_the_interactive_builder_arms_all_four():
    matrix = G.guard_arm_matrix(ROOT)
    assert set(matrix) == OC.dispatch_registry_sites_files(ROOT), (
        "the rows are not the gate roster's own denominator")
    assert len(matrix) >= 5, sorted(matrix)
    assert matrix[INTERACTIVE] == {g: True for g in G.GUARDS}, matrix[INTERACTIVE]


# ── clause 2: an arm is read from the installer's body ───────────────────────

def test_the_transitive_arm_is_seen_where_no_call_site_exists():
    """`turn_options.py` never names the outbound gate. The floor's body does."""
    source = (ROOT / INTERACTIVE).read_text(encoding="utf-8")
    assert "install_outbound_content_gate(" not in source, (
        "the file now calls the gate directly; pick another witness for the "
        "transitive arm or this test proves nothing")
    assert "install_outbound_content_gate" in G.installer_bodies(ROOT)[
        "install_default_safety_hook"]
    assert G.guard_arm_matrix(ROOT)[INTERACTIVE]["outbound_content"] is True


def test_the_matrix_agrees_with_the_one_gate_derivation_it_generalises():
    """On the outbound gate the two derivations must give one answer: every file
    the existing check calls armed is a row that arms `outbound_content`."""
    matrix = G.guard_arm_matrix(ROOT)
    armed = OC.armed_files(ROOT)
    assert armed, "the one-gate derivation found nothing; no comparison was made"
    assert {rel for rel in armed if not matrix[rel]["outbound_content"]} == set()


def test_a_floor_only_path_is_not_credited_with_a_guard_it_never_reaches():
    matrix = G.guard_arm_matrix(ROOT)
    floor_only = [rel for rel, cells in matrix.items()
                  if cells["safety"] and not cells["policy"]]
    assert floor_only, "no floor-only path on this tree; the negative is untested"
    for rel in floor_only:
        assert "install_policy_hook(" not in (ROOT / rel).read_text(encoding="utf-8")
    # And the worker builder, which armed the grant gate and not the Bash floor
    # until #4129 armed the floor on it too. Both cells now read `True`, and this
    # is where a change that stopped arming either of them goes red: the reading
    # comes from the installer bodies, so a wrapper that stopped reaching the floor
    # would flip this cell without any file being renamed.
    assert matrix["workers/sources/_common.py"]["safety"] is True
    assert matrix["workers/sources/_common.py"]["policy"] is True


def _tree(tmp_path: Path, *, floor_arms_gate: bool) -> Path:
    """A three-file tree: an installer module and two turn builders."""
    (tmp_path / "app").mkdir()
    gate_call = "    install_outbound_content_gate(hooks)\n" if floor_arms_gate else ""
    (tmp_path / "app" / "guards.py").write_text(
        "def install_outbound_content_gate(hooks):\n    hooks.add('gate')\n\n"
        "def install_policy_hook(hooks):\n    hooks.add('policy')\n\n"
        "def install_default_safety_hook(hooks):\n    hooks.add('floor')\n" + gate_call
        + "\ndef _install_wrapper(hooks):\n    install_policy_hook(hooks)\n")
    for name, call in (("chat.py", "install_default_safety_hook(hooks)"),
                       ("worker.py", "_install_wrapper(hooks)")):
        (tmp_path / "app" / name).write_text(
            "from app.guards import *\n\n"
            "def build():\n    hooks = HookRegistry()\n    " + call + "\n"
            "    return RunOptions(mcp_servers={'lloyd': 1}, hooks=hooks)\n")
    return tmp_path


def test_on_a_tree_this_file_writes_the_body_decides_the_arm(tmp_path):
    (tmp_path / "a").mkdir()
    with_gate = G.guard_arm_matrix(_tree(tmp_path / "a", floor_arms_gate=True))
    assert with_gate["app/chat.py"] == {
        "safety": True, "policy": False, "outbound_content": True,
        "action_review": False}
    assert with_gate["app/worker.py"] == {
        "safety": False, "policy": True, "outbound_content": False,
        "action_review": False}, "a wrapper's body is followed; nothing else is credited"
    assert "app/guards.py" not in with_gate, (
        "calls inside an installer's own definition belong to its callers")

    (tmp_path / "b").mkdir()
    without = G.guard_arm_matrix(_tree(tmp_path / "b", floor_arms_gate=False))
    assert without["app/chat.py"]["outbound_content"] is False, (
        "the same call site, a different body: the arm is gone — which a grep "
        "of the call site cannot see in either direction")


# ── clause 3: a non-test caller ──────────────────────────────────────────────

def test_the_script_prints_one_row_per_dispatch_path_and_exits_zero():
    out = subprocess.run([sys.executable, str(SCRIPT)], cwd=str(ROOT),
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    rows = [ln for ln in out.stdout.splitlines() if ln.startswith("| `")]
    paths = [ln.split("`")[1] for ln in rows]
    assert sorted(paths) == sorted(G.guard_arm_matrix(ROOT)), paths
    interactive = next(ln for ln in rows if f"`{INTERACTIVE}`" in ln)
    assert interactive.rstrip().endswith(
        "| safety, policy, outbound_content, action_review |"), interactive


def test_the_script_fails_on_a_tree_with_no_dispatch_path(tmp_path):
    out = subprocess.run([sys.executable, str(SCRIPT), "--root", str(tmp_path)],
                         cwd=str(ROOT), capture_output=True, text=True, timeout=120)
    assert out.returncode == 1 and "no dispatch path" in out.stderr


# ── #2301: the page's own command and row count survive a re-run ─────────────
#
# `architecture/guard-coverage.md` tells a reader to run this script instead of
# grepping, and its block spelled the interpreter bare: `python` on this box is
# 3.14 without the services' packages, so the one command the page offers died on
# `app/harness/loop.py:26` with `ModuleNotFoundError: No module named 'httpx'`.
# The paragraph beside it also stated the row count it printed on 2026-10-01, and
# the roster has grown since (`eval/run_injection_canary.py`,
# `scripts/autoresearch/bench_runner_sdk.py`). A block that crashes still looks
# like a block that prints to a reader who never runs it, so both facts are
# extracted here rather than restated.

def _page_row_count(page: str) -> int | None:
    """The row count the page's prose states for this script, or None."""
    m = re.search(r"it prints (\d+) rows", page)
    return int(m.group(1)) if m else None


def test_the_page_names_the_venv_interpreter_and_the_row_count_the_run_prints():
    """#2301 clause 4: the matrix block names `.venvs/lloyd/bin/python`, the way
    `architecture/djev.md` spells it, and the sentence beside it states the number
    of rows this tree prints. `.venvs/` is git-ignored and exists only in the live
    checkout (`scripts/automod/round.py`'s `live_venv_python`), so this runs the
    script under `sys.executable` — the interpreter pytest is already using, which
    is the same venv and resolves in a round worktree too (#692)."""
    page = PAGE.read_text(encoding="utf-8")
    blocks = [b for b in re.findall(r"^```\n.*?^```$", page, re.S | re.M)
              if "guard_arm_matrix.py" in b]
    assert len(blocks) == 1, f"expected one matrix block on the page, got {len(blocks)}"
    cmds = [ln.strip() for ln in blocks[0].splitlines()
            if ln.strip() and ln.strip() != "```"]
    assert any(c.startswith(".venvs/lloyd/bin/python ") for c in cmds), (
        f"the matrix block does not name the venv interpreter: {cmds}")
    assert not any(c.startswith("python ") for c in cmds), (
        f"the matrix block runs on the system interpreter again: {cmds}")

    out = subprocess.run([sys.executable, str(SCRIPT)], cwd=str(ROOT),
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    rows = [ln for ln in out.stdout.splitlines() if ln.startswith("| `")]
    assert len(rows) == len(G.guard_arm_matrix(ROOT)), (
        "the script's rows are not the matrix it derives")
    stated = _page_row_count(page)
    assert stated is not None, "the page states no row count for this script"
    assert stated == len(rows), (
        f"guard-coverage.md says the matrix prints {stated} rows; this tree "
        f"prints {len(rows)} — re-run the block and re-state the count")
    # Proof the extractor reads the sentence rather than restating a constant.
    assert _page_row_count("it prints 99 rows") == 99


# ── #2269: the capability envelope rides the same roster machinery ───────────
#
# A source's tool envelope is the other per-dispatch-path fact this module
# exists to keep honest, and the risk is the same one #1828 was written about:
# a fact held in a hand-maintained table reads as clean for the row nobody
# added. So the denominator below is `workers/sources/__init__.py`'s own import
# list read from the AST, and the two nodes that follow are one positive and one
# forged negative — the negative exists because "no source trips the finding" is
# equally true of a check that can never fire.

def test_the_capability_report_enumerates_the_source_roster():
    m = G.capability_matrix(ROOT)
    assert set(m) == G.worker_source_names(ROOT), (
        "the capability report and the roster's import list disagree: a source "
        "exists that the report never looked at")
    assert len(m) >= 10, f"only {len(m)} sources enumerated"
    # The AST read is the whole drift mechanism, so it is checked against the
    # package the tests already import, rather than trusted.
    from workers.sources import SOURCE_REGISTRY
    assert set(m) == set(SOURCE_REGISTRY), (
        f"AST {sorted(set(m) ^ set(SOURCE_REGISTRY))} vs the live registry")
    # Every un-narrowed source is a row, named, not an absent line.
    found = {f.target for f in G.capability_findings(ROOT)
             if f.reason == G.FINDING_UNDECLARED_ENVELOPE}
    assert found == {s for s, c in m.items() if not c["declared"]}
    assert found, "no source is undeclared, which means this column stopped "  \
                  "being a denominator and became a decoration"


def test_the_report_prints_reach_and_names_a_declaration_that_grants_a_sender(
        monkeypatch):
    m = G.capability_matrix(ROOT)
    text = G.render_capabilities(m)
    for source in ("youtube-digest", "deep-research", "session-distill"):
        row = next(ln for ln in text.splitlines() if f"`{source}`" in ln)
        assert m[source]["declared"] and m[source]["durable_reach"] == []
        assert "| none |" in row, row
    # The un-narrowed rows print `—`, not `0`: a cell that reads as zero reach
    # for a source whose reach was never measured is the lie `_counting` and
    # `_completeness` above exist to prevent.
    assert "— |" in text
    # The forged negative is the node: "no source trips the finding" is equally
    # true of a check that can never fire, and this whole file exists because of
    # a guard whose denominator could be empty (#1828). One declared name added,
    # one durable sender, and the report has to name the source AND the name.
    monkeypatch.setitem(caps.SOURCE_CAPABILITIES, "deep-research",
                        tuple(caps.SOURCE_CAPABILITIES["deep-research"])
                        + ("email_send",))
    hits = [f for f in G.capability_findings(ROOT)
            if f.reason == G.FINDING_INGEST_REACHES_DURABLE]
    assert [f.target for f in hits] == ["deep-research"], hits
    assert "email_send" in hits[0].extra


#: A findings line as `scripts/maintenance/guard_arm_matrix.py` prints it:
#: `  [<reason>] <source>: <extra>`. Built from the constant so the pattern
#: cannot outlive a rename of the reason it matches.
_UNDECLARED_ROW = re.compile(
    rf"\[{re.escape(G.FINDING_UNDECLARED_ENVELOPE)}\] ([^:\s]+):")


def _undeclared_rows_printed(stdout: str) -> list[str]:
    """Every source named on a `--capabilities` findings line for an undeclared set.

    Read off the SUBPROCESS's stdout and nowhere else. The same names are
    available in-process from `G.capability_findings`, and reading them there
    would leave this file's non-vacuity node unable to fail: a patched registry
    would have moved the expected set and the observed set together, and the
    check could never have disagreed with anything.
    """
    return [m.group(1)
            for line in stdout.splitlines()
            if G.FINDING_UNDECLARED_ENVELOPE in line
            for m in [_UNDECLARED_ROW.search(line)] if m]


def _assert_printed_undeclared_rows_are_the_owed_sources(stdout: str) -> None:
    """The printed undeclared rows are exactly the roster minus the declarations.

    Identity rather than count (#3697): both sides come from the same two
    registries the report is built from, so the round that declares a seventh
    capability set moves them together and this stays green — which is what the
    `>= 10` floor it replaced could not do against a live count of exactly ten.
    Comparing sorted LISTS against a set-derived expectation is what makes it
    exactly-once: a source printed on two findings lines is a longer list than
    the set of the same names, so a duplicated row fails here as well as a
    missing one. The non-empty half is this file's own rule that a denominator
    which found nothing is a decoration, not a pass.
    """
    printed = _undeclared_rows_printed(stdout)
    owed = set(G.worker_source_names(ROOT)) - set(caps.SOURCE_CAPABILITIES)
    assert printed and sorted(printed) == sorted(owed), (
        f"the report prints {sorted(printed)} as declaring no capability set; "
        f"the roster minus the declarations is {sorted(owed)}")


def test_the_report_surface_prints_the_envelopes_on_demand():
    """The run command a cold reader is told to run, run.

    The default output is unchanged on purpose — `architecture/guard-coverage.md`
    and the node above pin it — so the capability table is opt-in, and this is
    what makes it reachable rather than a function nothing calls.
    """
    out = subprocess.run([sys.executable, str(SCRIPT), "--capabilities"],
                         cwd=str(ROOT), capture_output=True, text=True, timeout=180)
    assert out.returncode == 0, out.stderr[-2000:]
    assert "worker sources with a capability envelope" in out.stdout
    assert "`youtube-digest`" in out.stdout
    # One row per registered source, so this moves with the registry: 19 since `watch` (declared) on 2026-12-09, 18 since `errand`
    # (undeclared, like `scheduled-task`: Alan's own work), 17 since `fitness` on 2026-11-22, 16 since
    # `cost-investigate` (#2510) registered on 2026-10-10. It is the report's own
    # count, not a constant this file invented — the node above pins the row set
    # against the roster's import list read from the AST.
    assert "worker sources with a capability envelope: 19" in out.stdout
    assert "| 24 durable-external reach" not in out.stdout
    # Every un-narrowed source is named in the findings block, once. Which
    # sources are owed is this node's question; how many is the node below's.
    assert "capability findings" in out.stdout
    # counts: test_declaring_a_source_moves_the_undeclared_row_count_and_named_no_more
    _assert_printed_undeclared_rows_are_the_owed_sources(out.stdout)


def test_the_undeclared_row_check_fails_when_only_the_registry_moves(monkeypatch):
    """The floor this file replaced had to be forged to be believed: here it is.

    Declaring one more source is the event the floor could not survive: measured
    on the pre-change tree, adding a seventh key to `SOURCE_CAPABILITIES` turned
    this file's report node red with `AssertionError: assert 9 >= 10`, on a tree
    that had simply made progress. So the forge is that event — one
    live-undeclared source gains a declared set in-process, while the report, a
    SUBPROCESS reading the declarations off disk, goes on printing it. One side
    moves, and the identity assertion has to disagree. Patching
    `G.capability_findings` instead would move both sides together and could
    never raise, which is why `_undeclared_rows_printed` reads stdout. Precedent
    for the forge: `tests/test_worker_capability_allowlist.py`'s
    `test_declaring_a_seventh_source_leaves_the_deny_floor_node_green`.
    """
    owed = set(G.worker_source_names(ROOT)) - set(caps.SOURCE_CAPABILITIES)
    assert owed, ("every worker source declares a capability set, so there is no "
                  "seventh declaration left to forge and this node proves nothing")
    target = sorted(owed)[0]
    monkeypatch.setattr(caps, "SOURCE_CAPABILITIES",
                        {**caps.SOURCE_CAPABILITIES, target: ("READ_FILES",)})
    out = subprocess.run([sys.executable, str(SCRIPT), "--capabilities"],
                         cwd=str(ROOT), capture_output=True, text=True, timeout=180)
    assert out.returncode == 0, out.stderr[-2000:]
    # The half that says the forge moved ONE side: the subprocess still prints
    # `target` as undeclared. Had it read the patched dict too, the two sides
    # would agree and the raise below would be a pass earned by nothing.
    assert target in _undeclared_rows_printed(out.stdout), (
        f"the report no longer prints {target} as undeclared, so the printed side "
        "moved with the patched one and no disagreement was forged")
    with pytest.raises(AssertionError):
        _assert_printed_undeclared_rows_are_the_owed_sources(out.stdout)


def test_a_duplicated_undeclared_row_fails_the_identity_check():
    """`Once` is part of the assertion, so the duplicate is forged here too.

    A count cannot tell a duplicated row from a missing one: `>= 10` stayed green
    while one source was printed twice and another not at all. This needs no
    subprocess — the rows are written in the shape the script prints them, and
    the first call below is the control that proves those synthetic lines parse,
    because a check that only ever saw a forged input would prove nothing either
    way. The real print format is pinned against this parser by
    `test_the_report_surface_prints_the_envelopes_on_demand`, which reads it out
    of the subprocess.
    """
    owed = sorted(set(G.worker_source_names(ROOT)) - set(caps.SOURCE_CAPABILITIES))
    assert owed, ("every worker source declares a capability set, so there is no "
                  "row left to duplicate and this node proves nothing")
    rows = "\n".join(f"  [{G.FINDING_UNDECLARED_ENVELOPE}] {name}: no declared "
                     "capability set" for name in owed)
    _assert_printed_undeclared_rows_are_the_owed_sources(rows)
    with pytest.raises(AssertionError):
        _assert_printed_undeclared_rows_are_the_owed_sources(
            rows + f"\n  [{G.FINDING_UNDECLARED_ENVELOPE}] {owed[0]}: printed twice")


def test_declaring_a_source_moves_the_undeclared_row_count_and_named_no_more():
    """The exact row count belongs with the rounds that moved it: #2671, then #2718.

    The report node above names the owed sources instead of counting them
    (#3697): it stopped at `>= 10` against a live ten, which is no slack at all,
    so the next declaration — the one that takes this report to nine rows — would
    have died there for arithmetic and not for being wrong. Every exact number on
    this report therefore lives here, with the round that moved it. Twelve
    sources were undeclared; #2671 declared `autotriage`, the largest of them by
    volume, taking the report to ELEVEN
    `worker-source-declares-no-capability-set` rows, and #2718 declared
    `bench-mine`, taking it to TEN. Neither name is in any of those rows. Both
    halves matter: a count alone would also be ten if a different pair of sources
    had gone and these two stayed, and an absent name alone would be satisfied by
    a declaration that also deleted a source.

    The count is read off the compiled findings, not off a grep of the table: the
    findings block is what the exit code is computed from, so a report that
    printed ten while the findings still held eleven would be the bug, not the
    proof.
    """
    from app.harness.capabilities import SOURCE_CAPABILITIES

    undeclared = sorted(f.target for f in G.capability_findings(ROOT)
                        if f.reason == G.FINDING_UNDECLARED_ENVELOPE)
    assert "autotriage" not in undeclared, (
        "autotriage still declares no capability set — the entry in "
        "app/harness/capabilities.py is what this row is about")
    assert "bench-mine" not in undeclared, (
        "bench-mine still declares no capability set, which is the precondition of "
        "the 2026-10-13 live-tree write: with no ceiling `envelope_for` answers None, "
        "the turn ships the floor-only surface, and Write and Bash are in it")
    # 12 since 2026-12-09: `errand` registered undeclared (architecture/assistant.md).
    assert len(undeclared) == 12, undeclared
    assert "autotriage" in SOURCE_CAPABILITIES
    matrix = G.capability_matrix(ROOT)
    assert matrix["autotriage"]["declared"] is True, matrix["autotriage"]
    assert matrix["autotriage"]["n_allowed"] == 19, matrix["autotriage"]
    assert matrix["autotriage"]["durable_reach"] == [], matrix["autotriage"]
    # #2718's row. `n_allowed` is 5 because the ceiling is two groups — `READ_FILES`
    # (Read/Grep/Glob/ToolSearch) and `TURN_STATE` — and `durable_reach` being empty
    # is the table's own way of saying this source can no longer write anything.
    assert matrix["bench-mine"]["declared"] is True, matrix["bench-mine"]
    assert matrix["bench-mine"]["n_allowed"] == 5, matrix["bench-mine"]
    assert matrix["bench-mine"]["durable_reach"] == [], matrix["bench-mine"]
    # The registry itself did not move, so the ten missing rows are declarations and
    # not a deletion: 19 registered sources (`errand` the eighteenth, undeclared;
    # `watch` the nineteenth, registered already declared), 7 of them declared.
    assert len(matrix) == 19, sorted(matrix)
    assert sum(1 for c in matrix.values() if c["declared"]) == 7

    out = subprocess.run([sys.executable, str(SCRIPT), "--capabilities"],
                         cwd=str(ROOT), capture_output=True, text=True, timeout=180)
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.count("worker-source-declares-no-capability-set") == 12, \
        out.stdout[-3000:]
    # The other half of the clause, read off the printed rows themselves: of the
    # ten findings lines, none names a source either round declared. A count
    # alone cannot tell which sources left the set.
    finding_lines = [ln for ln in out.stdout.splitlines()
                     if "worker-source-declares-no-capability-set" in ln]
    assert len(finding_lines) == 12, finding_lines
    assert not [ln for ln in finding_lines
                if "autotriage" in ln or "bench-mine" in ln], finding_lines
    assert "worker sources with a capability envelope: 19" in out.stdout
