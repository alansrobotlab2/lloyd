"""A red-tree item's pickup probe is not re-paid out of every re-offer's clock.

Finding 11 of the 2026-12-23 review: the probe runs between the claim and the
turn, and `_turn_seconds_left` subtracts everything since the claim, so red-tree
items #5335, #5347 and #5331 got 3213-3280 s of turn against 3526 typical, on
every re-offer. A conclusive "still red" at a HEAD is kept per (item, HEAD).
"""

from __future__ import annotations

import pytest

from scripts.automod import backlog as B, worktree as W
from workers.sources import autocode as I


class _Item:
    id = 5335


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    I._PICKUP_PROBE_CACHE.clear()
    yield
    I._PICKUP_PROBE_CACHE.clear()


def _probe(monkeypatch, answers, head="a" * 40):
    calls = []
    monkeypatch.setattr(W, "head", lambda path: head)

    def fake(item, probe, live_root=None):
        calls.append(item.id)
        return answers[min(len(calls) - 1, len(answers) - 1)]
    monkeypatch.setattr(B, "close_healed_red_tree_at_pickup", fake)
    return calls


def test_a_still_red_answer_is_reused_at_the_same_head(monkeypatch):
    red = {"action": "attempt", "item_id": 5335, "head": "a" * 40,
           "reason": "still red at aaaaaaaaaaaa: tests/test_x.py::test_y"}
    calls = _probe(monkeypatch, [red])
    assert I._red_tree_settled_at_pickup(_Item())["action"] == "attempt"
    second = I._red_tree_settled_at_pickup(_Item())
    assert second["cached"] is True and second["reason"] == red["reason"]
    assert calls == [5335], "the probe ran again at an unchanged HEAD"


def test_a_moved_head_or_an_inconclusive_answer_probes_again(monkeypatch):
    red = {"action": "attempt", "item_id": 5335, "head": "a" * 40,
           "reason": "still red at aaaaaaaaaaaa: x"}
    calls = _probe(monkeypatch, [red])
    I._red_tree_settled_at_pickup(_Item())
    monkeypatch.setattr(W, "head", lambda path: "b" * 40)
    I._red_tree_settled_at_pickup(_Item())
    assert len(calls) == 2
    I._PICKUP_PROBE_CACHE.clear()
    calls = _probe(monkeypatch, [{"action": "attempt", "item_id": 5335, "head": "",
                                  "reason": "probe inconclusive"}])
    I._red_tree_settled_at_pickup(_Item())
    I._red_tree_settled_at_pickup(_Item())
    assert len(calls) == 2, "an inconclusive probe is never cached"
