"""No open draft sits in no pool.

The 2026-12-23 triage review found five of six untriaged drafts in no pool:
self-filed `high` items (the sweep skipped `high` because single triage takes
it next, but single triage quarantines a self-filed item whatever its
priority) and a self-filed item whose sweep batch was abandoned forever after
two stream closures. Also: a sweep/group turn that ended without a verdict
block was charged as a budget death, and `reopen_item` read the live ledger
only while `implement_outcomes` reads the rotations.
"""
from __future__ import annotations

import gzip
import json
import time
from datetime import datetime, timedelta, timezone

import pytest
import yaml

from scripts.automod import backlog as B, state as S
from workers.sources import autotriage as M


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    d = tmp_path / "backlog"
    d.mkdir()
    monkeypatch.setattr(B, "BACKLOG_DIR", d)
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    S.ledger_rows_reset()
    B._derived_cache.clear()
    return d


def write_item(d, item_id, *, priority="medium", tags=("backlog",), status="draft"):
    created = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
    fm = {"status": status, "priority": priority, "created": created, "board": "lloyd",
          "tags": list(tags)}
    (d / f"{item_id}-item.md").write_text(
        f"---\n{yaml.dump(fm)}---\n\n# Item {item_id}\n\nDo it.\n", encoding="utf-8")


def _ev(**row):
    S.append_event(row, path=S.LEDGER_PATH)


SPAWNED = ("backlog", "spawned-by-triage")


def test_a_quarantined_high_item_is_swept_rather_than_in_no_pool(isolated):
    write_item(isolated, 5050, priority="high", tags=SPAWNED)
    fresh, held = B.triage_pool(S.LEDGER_PATH)
    assert fresh == [] and held == 1, "single triage still quarantines it"
    assert [i.id for i in B.sweep_pool(S.LEDGER_PATH)] == [5050], "the sweep reads it"


def test_a_released_or_human_high_item_is_still_single_triages(isolated):
    write_item(isolated, 1, priority="high")                   # a person's item
    write_item(isolated, 2, priority="high", tags=SPAWNED)
    _ev(event=B.TRIAGE_REQUEST_EVENT, item_id=2)                # released
    assert B.sweep_pool(S.LEDGER_PATH) == []
    assert B.select_urgent(S.LEDGER_PATH).id in (1, 2)


def test_once_swept_the_high_item_reaches_single_triage(isolated):
    write_item(isolated, 5050, priority="high", tags=SPAWNED)
    _ev(event="backlog_sweep", batch_id="sw-1", item_ids=[5050], judged={"5050": "keep"},
        ranked={"5050": "high/small"})
    assert B.sweep_pool(S.LEDGER_PATH) == []
    assert B.select_urgent(S.LEDGER_PATH).id == 5050


def test_an_abandoned_batch_expires(isolated):
    write_item(isolated, 5061, tags=SPAWNED)
    now = time.time()
    _ev(event="backlog_sweep", batch_id="sw-x", item_ids=[5061], verdict="abandoned",
        judged={}, ts=now - 3600)
    assert B.sweep_pool(S.LEDGER_PATH) == []
    assert B.sweep_abandoned_ids(S.LEDGER_PATH, now=now + B.SWEEP_ABANDON_EXPIRY_S) == set()
    assert B.sweep_abandoned_ids(S.LEDGER_PATH, now=now) == {5061}


def test_an_archived_abandonment_past_the_window_is_offered_again(isolated, tmp_path):
    write_item(isolated, 5061, tags=SPAWNED)
    row = {"event": "backlog_sweep", "batch_id": "sw-x", "item_ids": [5061],
           "verdict": "abandoned", "judged": {}, "ts": time.time() - 20 * 86400}
    (tmp_path / "promotions-archive-202612.jsonl.gz").write_bytes(
        gzip.compress((json.dumps(row) + "\n").encode()))
    S.ledger_rows_reset()
    assert [i.id for i in B.sweep_pool(S.LEDGER_PATH)] == [5061]


@pytest.mark.parametrize("stop, prior, want", [
    ("max_turns", [], ("incomplete", 1, False)),
    ("max_turns", [{"verdict": "incomplete"}], ("abandoned", 2, False)),
    ("end_turn", [], ("no_measurement", 1, False)),
    ("end_turn", [{"verdict": "incomplete"}], ("no_measurement", 1, False)),
    ("end_turn", [{"verdict": "no_measurement"}], ("abandoned", 2, False)),
    (None, [], ("no_measurement", 1, True)),
    ("None", [{"verdict": "no_measurement", "infra": True}], ("no_measurement", 2, True)),
    (None, [{"verdict": "no_measurement", "infra": True}] * 3, ("abandoned", 4, True)),
    # An expired abandonment restarts the count.
    ("max_turns", [{"verdict": "incomplete"}, {"verdict": "abandoned"}], ("incomplete", 1, False)),
])
def test_unparsed_outcome(stop, prior, want):
    assert M.unparsed_outcome(prior, stop) == want


def test_two_stream_closures_no_longer_abandon_a_batch(isolated, monkeypatch):
    """#5061's shape: two attempts 27 s apart, `stop_reason: None`."""
    write_item(isolated, 5061, tags=SPAWNED)
    batch = B.select_sweep_batch(S.LEDGER_PATH, 8)
    bid = B.sweep_batch_id([i.id for i in batch])
    for _ in range(2):
        out = M._sweep_out_of_budget(bid, [5061], 60, session_id="s", stop_reason="None")
        assert out["status"] == "skipped"
    rows = B.sweep_batch_rows(S.LEDGER_PATH, bid)
    assert [r["verdict"] for r in rows] == ["no_measurement", "no_measurement"]
    assert all(r.get("infra") for r in rows)
    assert [i.id for i in B.sweep_pool(S.LEDGER_PATH)] == [5061]


def test_reopen_item_sees_an_archived_implement_row(isolated, tmp_path):
    write_item(isolated, 4808, status="draft")
    row = {"event": "backlog_implement", "item_id": 4808, "phase": "finished",
           "round_id": "SM_old", "stop_reason": "end_turn", "num_turns": 9, "ts": 5.0}
    (tmp_path / "promotions-archive-202611.jsonl.gz").write_bytes(
        gzip.compress((json.dumps(row) + "\n").encode()))
    S.ledger_rows_reset()
    assert B.implement_outcomes(S.LEDGER_PATH)[4808][0] == "spent"
    out = B.reopen_item(4808, "a person grants another attempt", ledger=S.LEDGER_PATH)
    assert out["reopened"] is True


# ── the sweep waits for a batch (finding 6) ─────────────────────────────────

def _created_ago(d, item_id, seconds, **kw):
    write_item(d, item_id, **kw)
    p = next(d.glob(f"{item_id}-*.md"))
    text = p.read_text()
    fm = yaml.safe_load(text.split("---")[1])
    fm["created"] = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
    p.write_text(f"---\n{yaml.dump(fm)}---\n\n# Item {item_id}\n\nDo it.\n")


def test_one_fresh_item_waits_for_a_batch(isolated):
    _created_ago(isolated, 1, 600, tags=SPAWNED)
    assert B.sweep_batch_due(S.LEDGER_PATH, 8, min_batch=4, max_wait_s=10800) == []
    assert [i.id for i in B.sweep_batch_due(S.LEDGER_PATH, 8)] == [1], "min_batch=1 is the old rule"


def test_enough_items_or_an_old_one_or_a_high_one_make_a_batch_due(isolated):
    for i in (1, 2, 3):
        _created_ago(isolated, i, 600, tags=SPAWNED)
    assert B.sweep_batch_due(S.LEDGER_PATH, 8, min_batch=4, max_wait_s=10800) == []
    _created_ago(isolated, 4, 600, tags=SPAWNED)
    assert len(B.sweep_batch_due(S.LEDGER_PATH, 8, min_batch=4, max_wait_s=10800)) == 4


def test_the_oldest_waiting_past_the_bound_makes_it_due(isolated):
    _created_ago(isolated, 1, 4 * 3600, tags=SPAWNED)
    assert [i.id for i in B.sweep_batch_due(S.LEDGER_PATH, 8, min_batch=4,
                                            max_wait_s=10800)] == [1]


def test_a_high_item_does_not_wait(isolated):
    _created_ago(isolated, 1, 60, tags=SPAWNED, priority="high")
    assert [i.id for i in B.sweep_batch_due(S.LEDGER_PATH, 8, min_batch=4,
                                            max_wait_s=10800)] == [1]


def test_the_batch_rule_rides_the_payload_and_ships_on():
    import asyncio
    from pathlib import Path

    class Q:
        payloads = []

        def enqueue(self, **kw):
            self.payloads.append(kw["payload"])
            return None
    try:
        asyncio.run(M.enqueue_if_due(Q(), {"max_inflight": 1}))
    except Exception:  # noqa: BLE001 - the work check after the enqueue is not under test
        pass
    p = Q.payloads[0]
    assert p["sweep_min_batch"] == M.DEFAULT_SWEEP_MIN_BATCH == 4
    assert p["sweep_max_wait_seconds"] == M.DEFAULT_SWEEP_MAX_WAIT_SECONDS
    raw = yaml.safe_load((Path(__file__).resolve().parent.parent / "config.yaml").read_text())
    assert raw["workers"]["sources"]["autotriage"]["sweep_min_batch"] == 4
