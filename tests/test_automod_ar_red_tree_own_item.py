"""The red-tree closer never closes the item its own gating round is bound to.

#5331's fix was a doc edit, so the touched-files skip did not apply and the
round's own green suite closed #5331; the round was then abandoned and the
failures were re-tracked under #5335. The round's green run is the fix, not the
heal: its landing closes the item, its abandonment must leave it open.
"""

from __future__ import annotations

from pathlib import Path

from scripts.automod import backlog as B
from scripts.automod import gate as G
from tests.test_backlog_red_tree import RED, repo  # noqa: F401
from tests.test_backlog_unattended import isolated  # noqa: F401


def test_the_bound_item_is_skipped_and_any_other_closes(isolated, repo):  # noqa: F811
    r, c = repo
    iid = B.file_red_tree_item(c["c1"], [RED], "SM_A", [], live_root=r)["item_id"]
    assert B.close_healed_red_tree(c["c2"], "SM_FIX", r, own_item=iid) == []
    assert B.item_by_id(iid).status == "up_next", "its own round's green run is not a heal"
    assert B.close_healed_red_tree(c["c2"], "SM_OTHER", r, own_item=iid + 1000) == [iid]


def test_the_gate_passes_its_bound_item_to_the_closer(monkeypatch, tmp_path):
    seen: dict = {}

    def fake_close(base, round_id, live, **kw):
        seen.update(kw, base=base, round_id=round_id)
        return []

    monkeypatch.setattr(B, "close_healed_red_tree", fake_close)
    gate = G.Gate("SM_T", tmp_path, "b" * 40, item_id=5331)
    gate.live = G.LIVE_ROOT
    gate._touched_paths = lambda: {"architecture/automod.md"}
    monkeypatch.setattr(G, "_gate_cfg", lambda k, d=None: True if k == "file_red_tree" else d)
    assert gate._close_healed_red_tree() == []
    assert seen["own_item"] == 5331
    assert seen["touched"] == ["architecture/automod.md"]


def test_an_unbound_gate_passes_none(monkeypatch, tmp_path):
    seen: dict = {}
    monkeypatch.setattr(B, "close_healed_red_tree",
                        lambda base, rid, live, **kw: seen.update(kw) or [])
    gate = G.Gate("SM_T", tmp_path, "b" * 40)
    gate.live = G.LIVE_ROOT
    gate._touched_paths = lambda: set()
    monkeypatch.setattr(G, "_gate_cfg", lambda k, d=None: True if k == "file_red_tree" else d)
    gate._close_healed_red_tree()
    assert seen["own_item"] is None
    assert isinstance(Path(gate.live), Path)
