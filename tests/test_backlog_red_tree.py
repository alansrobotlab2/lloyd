"""The red tree heals itself: the gate files it, the next round takes it, the gate closes it.

Since 2026-09-24 the `tests` rung passes on failures that reproduce at the
round's base. Passing alone would leave `main` red indefinitely — nothing in
the loop fixed a red tree, and episodes ran 20-59 h — so the gate files the
breakage as one `high`, pre-confirmed `red-tree` item and closes it on the
first full green run at a descendant base.
"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone

import pytest
import yaml

from scripts.automod import backlog as B
from scripts.automod import state as S
from tests.test_backlog_unattended import _confirm, isolated, write_item  # noqa: F401

RED = "tests/test_uptake.py::test_red"
RED2 = "tests/test_uptake.py::test_red_two"
OTHER = "tests/test_trajectory_extraction.py::test_also_red"


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          check=True).stdout.strip()


@pytest.fixture()
def repo(tmp_path):
    """c1 -> c2 on main, c3 on a side branch off c1: an ancestor, a descendant
    and an unrelated base."""
    r = tmp_path / "live"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    git(r, "config", "user.email", "t@e.com")
    git(r, "config", "user.name", "t")
    shas = {}
    for name in ("c1", "c2"):
        (r / f"{name}.txt").write_text(name)
        git(r, "add", "-A")
        git(r, "commit", "-q", "-m", name)
        shas[name] = git(r, "rev-parse", "HEAD")
    git(r, "checkout", "-q", "-b", "side", shas["c1"])
    (r / "c3.txt").write_text("c3")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "c3")
    shas["c3"] = git(r, "rev-parse", "HEAD")
    return r, shas


def _events(name):
    if not S.LEDGER_PATH.exists():
        return []
    return [json.loads(line) for line in S.LEDGER_PATH.read_text().splitlines()
            if line.strip() and json.loads(line).get("event") == name]


def _fm(item):
    return B._split_frontmatter(item.path.read_text(encoding="utf-8"))[0]


def test_new_item_writes_the_boards_front_matter_and_the_next_id(isolated):
    write_item(isolated, 41)
    item = B.new_item("A new one", "body text", priority="high", tags=("red-tree",))
    assert item.id == 42 and item.name == "A new one" and item.priority == "high"
    fm = _fm(item)
    assert fm["type"] == "backlog" and fm["segment"] == "backlog"
    assert fm["status"] == "draft" and fm["board"] == "lloyd" and fm["position"] == 42000
    assert fm["tags"] == ["red-tree"] and "created" in fm
    assert "body text" in item.body


def test_a_red_tree_is_filed_once_high_and_confirmed(isolated, repo):
    r, c = repo
    res = B.file_red_tree_item(c["c1"], [RED, OTHER], "SM_A", [], live_root=r)
    assert res["action"] == "created"
    item = B.item_by_id(res["item_id"])
    assert item.priority == "high" and B.RED_TREE_TAG in item.tags
    assert item.status == "up_next", "pre-confirmed: straight into the implement pool"
    assert "main is red" in item.name
    fm = _fm(item)
    assert fm["red_tree_base"] == c["c1"] and fm["red_tree_nodes"] == sorted([RED, OTHER])
    clauses = fm["acceptance_clauses"]
    assert any("tests/test_uptake.py" in cl for cl in clauses)
    assert any("tests/test_trajectory_extraction.py" in cl for cl in clauses)
    assert "no test is skipped" in clauses[-1]
    # Not a spawn tag: expiry and the write-time merge leave it alone.
    assert not any(t.startswith("spawned-by-") for t in item.tags)
    triage = [e for e in _events("backlog_triage") if e["item_id"] == item.id]
    assert triage and triage[-1]["auto"] is True and triage[-1]["red_tree"] is True
    assert triage[-1]["verdict"] == "confirmed"
    filed = _events("red_tree_filed")
    assert filed == [{**filed[0], "event": "red_tree_filed", "item_id": item.id, "base": c["c1"],
                      "node_ids": sorted([RED, OTHER]), "round_id": "SM_A", "action": "created"}]
    # Same base, same (or fewer) nodes: nothing written.
    assert B.file_red_tree_item(c["c1"], [RED], "SM_B", [], live_root=r) is None
    assert len(B.open_red_tree_items()) == 1 and len(_events("red_tree_filed")) == 1


def test_a_node_list_cut_by_the_character_cap_says_so(isolated, repo):
    """#5120. A red-tree clause's tail IS its node list, and the slice
    `_red_tree_clauses` applied had no care for that end: on a long list the
    clause stored named the first nodes and stopped mid-name. The bytes are the
    same ones that slice produced — these clauses carry no `— tests/<file>.py`
    pointer, so `fit_clause` trims the same end — and what changed is that the cut
    is now marked on the item, the way the count cap marks `clauses_dropped`."""
    r, c = repo
    # The node id names a file IN THIS TREE: a fixture is data, but a
    # `file.py::test_node` string naming a file no reader can open is the exact shape
    # #5120 clause 5 refuses to create. The figure below is then DERIVED from the
    # builder rather than copied in, because a red-tree clause carries the group's file
    # path and so its length — and therefore the cut — moves with that name.
    nodes = [f"tests/test_backlog_red_tree.py::test_{'a' * 55}{i}"
             for i in range(9)]
    raw = B._red_tree_clauses(nodes)[0]
    assert len(raw) > B.CLAUSE_MAX_CHARS, len(raw)
    res = B.file_red_tree_item(c["c1"], nodes, "SM_A", [], live_root=r)
    fm = _fm(B.item_by_id(res["item_id"]))
    clause = fm["acceptance_clauses"][0]
    assert clause == raw[:B.CLAUSE_MAX_CHARS], "the stored bytes are not the old slice"
    assert len(clause) == B.CLAUSE_MAX_CHARS == 600, len(clause)
    # The mark's key is a STRING clause index, the one spelling `store_contract`
    # normalises to: the same figure goes on a YAML item file, where a key reads
    # back as an int, and on a JSONL ledger row, where a key is always a string.
    assert fm["clause_chars_dropped"] == {"1": len(raw) - B.CLAUSE_MAX_CHARS}, \
        fm.get("clause_chars_dropped")


def test_a_merged_node_list_cut_by_the_cap_marks_it_in_the_one_key_spelling(isolated, repo):
    """#5120 clause 4, on the red-tree route that does NOT go through `store_contract`.

    A merge patches the item's front matter with `update_frontmatter` directly, so it
    spelled `clause_chars_dropped` straight from `clause_char_drops`' int-keyed dict while
    the create route, which reaches the same field through `record_verdict`, normalised the
    keys to strings. One field then read `2: 87` on a merged item and `"2": 87` on a
    created one, and the JSONL row that carries the same figure can only ever hold the
    string form — so the mark a grader matches against a clause position silently missed on
    exactly the items whose clause list grew past the cap by being merged."""
    r, c = repo
    created = B.file_red_tree_item(c["c1"], [RED], "SM_A", [], live_root=r)
    # The long group's file sorts AFTER the one already on the item, so the cut clause
    # lands at stored position 2 rather than 1 and an int key is unmistakable.
    long_nodes = [f"tests/test_vllm_doc_claims.py::test_{'a' * 55}{i}" for i in range(9)]
    res = B.file_red_tree_item(c["c1"], [RED, *long_nodes], "SM_B", [], live_root=r)
    assert res == {"item_id": created["item_id"], "action": "merged"}
    raw = B._red_tree_clauses(sorted({RED, *long_nodes}))
    assert len(raw[1]) > B.CLAUSE_MAX_CHARS, len(raw[1])
    cuts = _fm(B.item_by_id(res["item_id"]))["clause_chars_dropped"]
    # The long file's clause is the SECOND stored clause, so an int key here is a key no
    # reader of the JSONL spelling can match — which is what this node exists to catch.
    assert cuts == {"2": len(raw[1]) - B.CLAUSE_MAX_CHARS}, cuts
    assert [k for k in cuts if not isinstance(k, str)] == [], cuts


def test_the_next_round_takes_it_first(isolated, repo):
    r, c = repo
    write_item(isolated, 10, days_old=300)
    _confirm(10)
    write_item(isolated, 11, days_old=200, priority="high")
    _confirm(11)
    res = B.file_red_tree_item(c["c1"], [RED], "SM_A", [], live_root=r)
    item, ev = B.select_confirmed(S.LEDGER_PATH)
    assert item.id == res["item_id"], "a red tree is the newest high: it goes first"
    assert ev.get("red_tree") is True


def test_a_superset_on_the_same_base_appends_clauses(isolated, repo):
    r, c = repo
    iid = B.file_red_tree_item(c["c1"], [RED], "SM_A", [], live_root=r)["item_id"]
    res = B.file_red_tree_item(c["c1"], [RED, RED2, OTHER], "SM_B", [], live_root=r)
    assert res == {"item_id": iid, "action": "merged"}
    fm = _fm(B.item_by_id(iid))
    assert fm["red_tree_nodes"] == sorted([RED, RED2, OTHER])
    assert any("tests/test_trajectory_extraction.py" in cl for cl in fm["acceptance_clauses"])
    assert len(fm["acceptance_clauses"]) <= B.MAX_CLAUSES
    assert _events("red_tree_filed")[-1]["action"] == "merged"
    assert len(B.open_red_tree_items()) == 1


def test_a_newer_base_replaces_and_an_older_one_is_ignored(isolated, repo):
    r, c = repo
    iid = B.file_red_tree_item(c["c1"], [RED, OTHER], "SM_A", [], live_root=r)["item_id"]
    res = B.file_red_tree_item(c["c2"], [OTHER], "SM_B", [], live_root=r)
    assert res == {"item_id": iid, "action": "replaced"}
    fm = _fm(B.item_by_id(iid))
    assert fm["red_tree_base"] == c["c2"] and fm["red_tree_nodes"] == [OTHER]
    # A round still cut from c1 sees RED too; the item already describes c2.
    assert B.file_red_tree_item(c["c1"], [RED], "SM_C", [], live_root=r) is None
    assert _fm(B.item_by_id(iid))["red_tree_nodes"] == [OTHER]


def test_the_rounds_own_files_are_never_filed(isolated, repo):
    r, c = repo
    assert B.file_red_tree_item(c["c1"], [RED], "SM_A", ["tests/test_uptake.py"],
                                live_root=r) is None
    res = B.file_red_tree_item(c["c1"], [RED, OTHER], "SM_A", ["tests/test_uptake.py"],
                               live_root=r)
    assert _fm(B.item_by_id(res["item_id"]))["red_tree_nodes"] == [OTHER]


def test_healing_closes_on_a_descendant_base_only(isolated, repo):
    r, c = repo
    iid = B.file_red_tree_item(c["c2"], [RED], "SM_A", [], live_root=r)["item_id"]
    assert B.close_healed_red_tree(c["c1"], "SM_OLD", r) == [], "an ancestor proves nothing"
    assert B.close_healed_red_tree(c["c3"], "SM_SIDE", r) == [], "an unrelated base proves nothing"
    assert B.close_healed_red_tree(c["c2"], "SM_T", r, touched=["tests/test_uptake.py"]) == [], \
        "the round fixing the file closes it by landing, not by its own green run"
    assert B.item_by_id(iid).status == "up_next"
    assert B.close_healed_red_tree(c["c2"], "SM_G", r) == [iid]
    item = B.item_by_id(iid)
    assert item.status == "done" and _fm(item)["autotriage_retired"] == "already_done"
    assert _events("red_tree_closed") == [{**_events("red_tree_closed")[0], "event": "red_tree_closed",
                                           "item_id": iid, "base": c["c2"], "round_id": "SM_G"}]
    assert B.open_red_tree_items() == [], "a done red-tree item is not open"


def test_a_heal_is_not_undone_by_an_older_view_but_a_wrong_heal_is(isolated, repo):
    r, c = repo
    iid = B.file_red_tree_item(c["c1"], [RED], "SM_A", [], live_root=r)["item_id"]
    assert B.close_healed_red_tree(c["c2"], "SM_G", r) == [iid]
    # A round still on c1 sees the old failure: within the cooldown, not refiled.
    assert B.file_red_tree_item(c["c1"], [RED], "SM_OLDER", [], live_root=r) is None
    # The same failure reproducing AT the heal's base says the heal was wrong
    # (the green run's diff fixed the test and never landed): filed again.
    res = B.file_red_tree_item(c["c2"], [RED], "SM_AGAIN", [], live_root=r)
    assert res["action"] == "created" and res["item_id"] != iid


def test_the_cooldown_ends(isolated, repo):
    r, c = repo
    iid = B.file_red_tree_item(c["c1"], [RED], "SM_A", [], live_root=r)["item_id"]
    B.close_healed_red_tree(c["c2"], "SM_G", r)
    path = B.item_by_id(iid).path
    fm, body = B._split_frontmatter(path.read_text(encoding="utf-8"))
    fm["completed"] = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S.%f")
    path.write_text(f"---\n{yaml.dump(fm)}---\n{body}", encoding="utf-8")
    res = B.file_red_tree_item(c["c1"], [RED], "SM_LATER", [], live_root=r)
    assert res["action"] == "created"


def _working(iid):
    """What autocode does the moment a round's turn starts on the item."""
    B.update_frontmatter(B.item_by_id(iid).path, {"status": "in_progress"})


def test_an_item_a_round_is_working_keeps_its_contract(isolated, repo):
    """#1454, 2026-09-24: a sibling round's gate found three more failures at the
    same base 20 minutes into #1454's own turn and appended a clause to it — the
    review would have graded that round on work it was never given."""
    r, c = repo
    iid = B.file_red_tree_item(c["c1"], [RED], "SM_A", [], live_root=r)["item_id"]
    _working(iid)
    before = _fm(B.item_by_id(iid))["acceptance_clauses"]
    res = B.file_red_tree_item(c["c1"], [RED, OTHER], "SM_B", [], live_root=r)
    assert res["action"] == "created" and res["item_id"] != iid
    assert _fm(B.item_by_id(iid))["acceptance_clauses"] == before
    assert _fm(B.item_by_id(iid))["red_tree_nodes"] == [RED]
    assert _fm(B.item_by_id(res["item_id"]))["red_tree_nodes"] == [OTHER], \
        "only what the worked item does not already cover moves"


def test_what_a_worked_item_covers_is_a_no_op(isolated, repo):
    r, c = repo
    iid = B.file_red_tree_item(c["c1"], [RED, RED2], "SM_A", [], live_root=r)["item_id"]
    _working(iid)
    assert B.file_red_tree_item(c["c1"], [RED], "SM_B", [], live_root=r) is None
    assert B.file_red_tree_item(c["c2"], [RED2], "SM_C", [], live_root=r) is None, \
        "not replaced on a newer base either while its round runs"
    assert len(B.open_red_tree_items()) == 1


def test_the_overflow_merges_into_a_second_open_item_that_is_not_worked(isolated, repo):
    r, c = repo
    first = B.file_red_tree_item(c["c1"], [RED], "SM_A", [], live_root=r)["item_id"]
    _working(first)
    second = B.file_red_tree_item(c["c1"], [OTHER], "SM_B", [], live_root=r)["item_id"]
    res = B.file_red_tree_item(c["c1"], [RED, OTHER, RED2], "SM_C", [], live_root=r)
    assert res == {"item_id": second, "action": "merged"}
    assert _fm(B.item_by_id(second))["red_tree_nodes"] == sorted([OTHER, RED2])
    assert _fm(B.item_by_id(first))["red_tree_nodes"] == [RED]


# ── the implement loop's pickup probe ───────────────────────────────────────
# `close_healed_red_tree` above is reachable only from a FULL green `tests`
# rung, so an item whose red was healed by a vault commit — or by anything at
# all that the next round happens not to re-run — stayed open and was picked up:
# #2384 spent 22 turns and opened no round, and #1846 nine days earlier spent 14
# and was closed `unnecessary`. These tests drive the decision with the pytest
# subprocess injected, which is the seam the decision actually lives at; the
# probe itself, aimed at a real pytest in a throwaway worktree, is
# `tests/test_automod_gate.py::test_a_pickup_probe_reruns_the_nodes_it_is_given`.

def _probe_result(head, unresolved=(), *, conclusive=True, note=None):
    """A stand-in for `gate.red_tree_state_at_head`, closing over one answer."""
    def probe(nodes):
        return {"head": head, "probed": list(nodes), "unresolved": list(unresolved),
                "conclusive": conclusive,
                "note": note if note is not None
                        else f"probed {len(nodes)} node(s) at base {head[:8]}: "
                             f"0 already failing"}
    return probe


def _pickup(isolated, item_id, r, probe):
    """The default ledger is `S.LEDGER_PATH`, which `isolated` points at tmp."""
    return B.close_healed_red_tree_at_pickup(B.item_by_id(item_id), probe, live_root=r)


def test_a_pickup_probe_that_finds_every_node_green_closes_the_item(isolated, repo):
    """Clause 2: the close goes through `already_done` and leaves a
    `red_tree_closed` row naming the item, the probed head and who closed it."""
    r, c = repo
    iid = B.file_red_tree_item(c["c1"], [RED, RED2], "SM_A", [], live_root=r)["item_id"]
    res = _pickup(isolated, iid, r, _probe_result(c["c2"]))
    assert res["action"] == "closed" and res["head"] == c["c2"], res

    item = B.item_by_id(iid)
    assert item.status == "done", "closed through the verdict path, not parked"
    assert _fm(item)["autotriage_retired"] == "already_done"
    assert _fm(item)["red_tree_healed_base"] == c["c2"], \
        "the heal is recorded on the item, as the full-run closer records its base"

    row = [e for e in _events("red_tree_closed") if e["item_id"] == iid][-1]
    assert row["base"] == c["c2"] and row["head"] == c["c2"], "the probed head"
    assert row["closed_by"] == B.PICKUP_CLOSER, "who closed it"
    assert row["nodes"] == sorted([RED, RED2])
    triage = [e for e in _events("backlog_triage")
              if e["item_id"] == iid and e["verdict"] == "already_done"]
    assert triage and triage[-1]["closed"] is True and triage[-1]["auto"] is True
    assert _events("backlog_implement") == [], \
        "the close is the alternative to an attempt, not a note beside one"


def test_a_pickup_probe_that_finds_a_node_still_red_credits_nothing(isolated, repo):
    """Clause 3, the negative control: one listed node still failing at the
    probed head (of the two this item lists) means the item is picked up exactly
    as it is today — the decision half here, and `tests/test_autocode_continuation
    .py::test_a_red_tree_whose_nodes_still_fail_is_started_exactly_as_today` pins
    the `started` row and the turn."""
    r, c = repo
    iid = B.file_red_tree_item(c["c1"], [RED, RED2], "SM_A", [], live_root=r)["item_id"]
    res = _pickup(isolated, iid, r, _probe_result(c["c2"], unresolved=[RED2]))
    assert res["action"] == "attempt", res
    assert res["reason"] == f"still red at {c['c2'][:12]}: {RED2}", \
        "one red node is enough to pick the item up, and the reason names only it"

    item = B.item_by_id(iid)
    assert item.status == "up_next" and item.priority == "high", "still queued for the loop"
    assert "red_tree_healed_base" not in _fm(item)
    assert _events("red_tree_closed") == [], \
        "the decision function may not spend a verdict it did not earn"


@pytest.mark.parametrize("cause,note", [
    ("worktree", "baseline worktree failed: fatal: bad object f321907091baa"),
    ("timeout", "baseline probe timed out after 300s"),
    ("nothing collected",
     "baseline probe INCONCLUSIVE at base f3219070 — pytest produced no summary "
     "(rc=4): ERROR: not found: tests/test_uptake.py::test_a_failing_test"),
])
def test_an_inconclusive_pickup_probe_closes_nothing_even_though_it_found_no_failures(
        isolated, repo, cause, note):
    """Clause 4. `_failures_at_base` fails CLOSED, so an unbuildable worktree, a
    timeout and a pytest that collected nothing all come back with an EMPTY set
    of failures — which at the gate means "not pre-existing" and here would mean
    "healed, close a live red tree" if the close keyed on the set. The close keys
    on `conclusive` instead, so all three leave the item exactly as they found
    it, and the `unresolved` list below is empty in every case: that is the trap.
    """
    r, c = repo
    iid = B.file_red_tree_item(c["c1"], [RED], "SM_A", [], live_root=r)["item_id"]
    res = _pickup(isolated, iid, r, _probe_result(c["c2"], (), conclusive=False, note=note))
    assert res["action"] == "attempt", f"{cause}: an empty answer is not a heal"
    assert cause in res["reason"] or note[:40] in res["reason"]
    assert B.item_by_id(iid).status == "up_next"
    assert _events("red_tree_closed") == [], "nothing was credited to a run that did not happen"


def test_a_green_pickup_probe_at_a_tree_the_item_does_not_descend_from_closes_nothing(
        isolated, repo):
    """Clause 5: the ancestry rule the full-run closer obeys holds at pickup too.
    `c1` is the item's own base's ancestor and `c3` a sibling branch; a green run
    at either says nothing about the tree the item was filed against."""
    r, c = repo
    iid = B.file_red_tree_item(c["c2"], [RED], "SM_A", [], live_root=r)["item_id"]
    assert _pickup(isolated, iid, r, _probe_result(c["c1"]))["action"] == "attempt", \
        "an ancestor of the item's base proves nothing"
    assert _pickup(isolated, iid, r, _probe_result(c["c3"]))["action"] == "attempt", \
        "an unrelated branch proves nothing either"
    assert _events("red_tree_closed") == [] and B.item_by_id(iid).status == "up_next"
    assert _pickup(isolated, iid, r, _probe_result(c["c2"]))["action"] == "closed", \
        "the base the item was filed at is itself, and a green run there is the answer"


def test_an_item_that_is_not_a_red_tree_item_is_picked_up_without_any_probe(isolated, repo):
    """The probe is a red-tree-item thing: an ordinary item costs the loop nothing
    and its nodes are never run."""
    r, c = repo
    write_item(isolated, 41)
    asked: list = []
    res = B.close_healed_red_tree_at_pickup(
        B.item_by_id(41), lambda nodes: asked.append(list(nodes)) or {}, live_root=r)
    assert res["action"] == "attempt" and asked == []


def test_a_closed_red_tree_item_is_not_probed_or_resurrected(isolated, repo):
    """A green probe never re-writes a `done` item's close, and never starts a
    turn for it either — there is no attempt left to spend."""
    r, c = repo
    iid = B.file_red_tree_item(c["c1"], [RED], "SM_A", [], live_root=r)["item_id"]
    B.close_healed_red_tree_at_pickup(B.item_by_id(iid), _probe_result(c["c2"]), live_root=r)
    before = _events("red_tree_closed")
    res = B.close_healed_red_tree_at_pickup(B.item_by_id(iid), _probe_result(c["c3"]),
                                            live_root=r)
    assert res["action"] == "closed" and "not open" in res["reason"]
    assert _events("red_tree_closed") == before, "one close, one row"


def test_a_partial_landing_neither_closes_the_item_nor_hides_its_leftover_red(
        isolated, repo):
    """#3550 clause 5: a partial fix fakes no green tree, and loses no debt.

    Six nodes over two files, filed as one red-tree item; a round greens `tests/test_a.py`
    only and stamps its landing. Two things must hold, and the leniency this item adds to
    the reviewer must not disturb either:

    * the item is NOT closed as healed — the pickup probe credits nothing while a node of
      its own is still red, and the item stays open for the file it never touched;
    * the leftover red is FILED AGAIN: the landing stamps `automod_landed`, and the cooldown
      suppressor only suppresses a report at a base that does not descend from that commit,
      so a later round's tests rung opens a fresh item for what the first one left red.

    The close sweep's note row for a landing whose review gave no structured outcome — the
    third leg of the clause, and the one a guard placed before it killed the last round over
    — is already pinned at tests/test_backlog_unattended.py::
    `test_a_landing_with_no_outcome_row_closes_nothing_and_says_so`; it is cited here rather
    than duplicated, and this diff changes nothing on that path.
    """
    a_nodes = [f"tests/test_a.py::test_{n}" for n in ("one", "two", "three")]
    b_nodes = [f"tests/test_b.py::test_{n}" for n in ("four", "five", "six")]
    base1 = repo[1]["c2"]          # the fixture's own commits: c1 -> c2 -> c3
    first = B.file_red_tree_item(base1, list(a_nodes) + list(b_nodes), "SM_A")
    assert first.get("action") == "created", first
    iid = first["item_id"]
    commit2 = repo[1]["c3"]        # a descendant of the round's base, as a landing's is

    # The round landed its one file: the marker is stamped, the item is not closed.
    B.close_landed(B.item_by_id(iid), commit=commit2, round_id="SM_A",
                   settled_at="2026-10-29T00:00:01Z", close=False,
                   why="the diff covers tests/test_a.py of the two red files")

    # A node of its own is still red, so the probe credits nothing and it stays open.
    def probe(nodes):
        return {"head": commit2, "unresolved": list(b_nodes), "conclusive": True,
                "note": f"{len(b_nodes)} unresolved"}
    credited = B.close_healed_red_tree_at_pickup(B.item_by_id(iid), probe)
    assert credited.get("action") != "closed", credited
    assert "still red" in credited.get("reason", ""), credited
    assert B.item_by_id(iid).status != "done", B.item_by_id(iid).status

    # The red the landing left behind still reaches the board: the cooldown suppressor only
    # suppresses a report at a base that does NOT descend from the item's stamped
    # `automod_landed`, so a report filed AT the landed commit is recorded, not swallowed by
    # that item's own healing. `created` or `merged` both mean a human/loop can see it; only
    # `suppressed` would mean the leftover red vanished.
    c_nodes = [f"tests/test_c.py::test_{n}" for n in ("seven", "eight")]
    again = B.file_red_tree_item(commit2, c_nodes, "SM_B")
    assert again.get("action") != "suppressed", again
    assert again.get("action") in ("created", "merged"), again


def test_the_two_rails_still_hold_when_an_inherited_red_lands_in_a_touched_file(isolated, repo):
    """#4649 moved ATTRIBUTION and deliberately left these two rails where they
    are: a round may not FILE a red that lives in a file its own diff touches, and
    may not be credited with HEALING one either. What changed is that such a red
    can now pass the `tests` rung when it reproduces at base — which makes this
    pair the only thing standing between a round and writing its own file's red
    out of the tracker's sight, so it is pinned here rather than trusted.
    """
    r, c = repo
    # Rail 1, filing. Two nodes are red; RED's file is in this round's diff. Only
    # the other one reaches the board.
    res = B.file_red_tree_item(c["c1"], [RED, OTHER], "SM_TCH",
                              ["tests/test_uptake.py"], live_root=r)
    assert res["action"] == "created", res
    assert _fm(B.item_by_id(res["item_id"]))["red_tree_nodes"] == [OTHER], \
        _fm(B.item_by_id(res["item_id"]))["red_tree_nodes"]

    # Rail 2, healing. An open item covers RED; a full green run at a descendant
    # base proves the tree healed — but not for this round, which touched the file.
    iid = B.file_red_tree_item(c["c1"], [RED], "SM_A", [], live_root=r)["item_id"]
    assert B.close_healed_red_tree(c["c2"], "SM_TCH", r,
                                   touched=["tests/test_uptake.py"]) == []
    assert B.item_by_id(iid).status != "done", B.item_by_id(iid).status
    # The same run by a round whose diff touched an unrelated file IS a heal, and
    # closes: the rail refuses the touched case, not the mechanism.
    assert B.close_healed_red_tree(c["c2"], "SM_OTHER", r, touched=["web/src/App.tsx"]) == [iid]
    assert B.item_by_id(iid).status == "done", B.item_by_id(iid).status
