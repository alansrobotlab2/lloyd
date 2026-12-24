"""The nightly fitness run reserves the engine, and stale floors are visible.

Review of 2026-12-23, finding 2: the nightly benches waited for a pool holding
nothing else and skipped most nights (`tool_choice`, `stale_fact`,
`memory_history` 23 of 29; `errand` 12 of 15); the floors predate the 2026-12-21
primary swap and two benches never had one, and every reader said `ok`; and the
Wilson bound cannot register an item-sized gain at the manifest's n.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from scripts.automod import fitness as F
from workers import pool as P
from workers.queue import QueueItem

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc).timestamp()


@pytest.fixture(autouse=True)
def no_reservations():
    P._engine_reservations.clear()
    yield
    P._engine_reservations.clear()


# ── the reservation ──────────────────────────────────────────────────────────

def test_a_reservation_holds_every_other_source_but_the_exempt_list(monkeypatch):
    monkeypatch.setattr(P, "round_hold_config", lambda: {"exempt": ["scheduled-task"]})
    registry = {"fitness": object(), "owed-check": object(), "autotriage": object(),
                "scheduled-task": object()}
    assert P.engine_reservation_held(registry) == []
    P.reserve_engine("fitness", 60)
    assert P.engine_reservation_held(registry) == ["autotriage", "owed-check"]
    assert P.release_engine("fitness") is True
    assert P.engine_reservation_held(registry) == []


def test_a_reservation_lapses_at_its_deadline_and_is_clamped(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(P.time, "monotonic", lambda: clock[0])
    until = P.reserve_engine("fitness", 10 ** 9)
    assert until == 1000.0 + P.ENGINE_RESERVATION_MAX_SECONDS
    clock[0] = until + 1
    assert P.engine_reservations() == {}


def test_the_claim_holds_union_the_reservation():
    import inspect
    # One call site for every gate (`_claim_holds`'s own docstring): the
    # reservation is asked there, so the claim query excludes what it holds.
    assert "engine_reservation_held(registry)" in inspect.getsource(P.WorkerPool._claim_holds)


def _item(payload) -> QueueItem:
    return QueueItem(id=1, source="fitness", kind="fitness", priority=85, payload=payload,
                     state="running", attempts=1, enqueued_at="", claimed_at=None,
                     claimed_by=None, not_before=None, dedup_key=None,
                     completed_at=None, error=None)


def _run_source(monkeypatch, payload, *, raises=None):
    from workers.sources import fitness as src
    seen = {}

    async def fake_cli(argv, timeout):
        seen["argv"] = argv
        seen["held_during"] = dict(P.engine_reservations())
        if raises:
            raise raises
        return 0, 'FITNESS_RESULT {"run_id": "r", "measured": 1, "rows": 1}'
    monkeypatch.setattr(src, "_run_cli", fake_cli)
    monkeypatch.setattr(src, "_cap_seconds", lambda: 4500)
    out = asyncio.run(src.execute(_item(payload)))
    return out, seen


def test_the_nightly_run_reserves_the_engine_and_releases_it(monkeypatch):
    out, seen = _run_source(monkeypatch, {"reserve_engine": True,
                                          "reserve_drain_seconds": 1500})
    assert out["status"] == "success"
    assert "fitness" in seen["held_during"]
    assert seen["argv"][seen["argv"].index("--quiet-wait") + 1] == "1500"
    assert P.engine_reservations() == {}


def test_the_reservation_is_released_when_the_run_times_out(monkeypatch):
    out, seen = _run_source(monkeypatch, {"reserve_engine": True},
                            raises=asyncio.TimeoutError())
    assert out["status"] == "failed" and "fitness" in seen["held_during"]
    assert P.engine_reservations() == {}


def test_without_the_switch_nothing_is_reserved(monkeypatch):
    out, seen = _run_source(monkeypatch, {})
    assert seen["held_during"] == {} and "--quiet-wait" not in seen["argv"]


def test_config_ships_the_reservation_on_and_the_enqueue_carries_it():
    from workers.sources import fitness as src
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    block = cfg["workers"]["sources"]["fitness"]
    assert src.reserve_flags(block) == {"reserve_engine": True, "reserve_drain_seconds": 1500}
    assert src.reserve_flags({}) == {}


def test_the_drain_and_the_benches_fit_the_budget():
    """The first engine bench may wait the whole drain; every engine bench's
    measured median then has to fit what is left of the script's budget."""
    from workers.sources import fitness as src
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    block = cfg["workers"]["sources"]["fitness"]
    _timeout, budget = src.timers(block["max_duration_seconds"])
    engine_s = 60 * sum(b.engine_minutes for b in F.load_manifest())
    assert block["reserve_drain_seconds"] + engine_s / 2 < budget


# ── stale floors ─────────────────────────────────────────────────────────────

def _floor(**kw):
    return {"status": "ok", "spread": 0.05, "measured_at": "2026-12-20T00:00:00+00:00", **kw}


def test_a_missing_floor_says_so():
    assert F.floor_facts("x", None, now=NOW, engine=True)["floor_stale"] == \
        "no noise floor was ever taken"


def test_an_engine_floor_taken_on_another_model_is_stale():
    facts = F.floor_facts("x", _floor(model="Qwen3.8-Flash-Next"), now=NOW,
                          model="NemoChonk-Nano", engine=True)
    assert "the primary is now NemoChonk-Nano" in facts["floor_stale"]
    assert facts["floor_model"] == "Qwen3.8-Flash-Next" and facts["floor_age_days"] == 4.5


def test_an_engine_floor_with_no_model_recorded_is_stale_and_an_offline_one_is_not():
    assert "does not record the model" in F.floor_facts(
        "x", _floor(), now=NOW, model="NemoChonk-Nano", engine=True)["floor_stale"]
    assert F.floor_facts("x", _floor(), now=NOW, model="NemoChonk-Nano",
                         engine=False)["floor_stale"] == ""


def test_an_old_floor_is_stale_whatever_it_was_taken_on():
    facts = F.floor_facts("x", _floor(measured_at="2026-11-01T00:00:00+00:00"), now=NOW,
                          engine=False)
    assert "days old" in facts["floor_stale"]


def test_the_noise_command_records_the_model_on_an_engine_floor(tmp_path, monkeypatch):
    import json
    from tests.test_automod_fitness import NOW as F_NOW, _bench, _deps
    monkeypatch.setattr(F, "current_model", lambda: "NemoChonk-Nano")
    noise = tmp_path / "noise.json"
    deps = _deps(tmp_path, {"alpha": [(14, 20)] * 3, "beta": [(1, 2)] * 3})
    F.execute_noise([_bench("alpha"), _bench("beta", engine=False)], repeat=3, now=F_NOW,
                    deps=deps, noise_file=noise)
    doc = json.loads(noise.read_text())
    assert doc["alpha"]["model"] == "NemoChonk-Nano" and doc["beta"]["model"] is None


def test_the_report_ends_with_the_stale_floors_and_the_retake_command():
    ds = [{"bench": "tool_choice", "latest": {"value": 0.85}, "floor_age_days": 31.5,
           "floor_model": None, "floor_stale": "the floor does not record the model"}]
    lines = F.render_floors(ds)
    assert any("tool_choice" in ln and "does not record" in ln for ln in lines)
    assert lines[-1].endswith(F.RETAKE_COMMAND)
    assert F.render_floors([{"bench": "a", "latest": {}, "floor_stale": ""}]) == []


def test_the_scorecard_block_carries_the_floor_facts():
    block = F.scorecard_block(NOW, rows=[], noise={}, names=["alpha"])
    (b,) = block["benches"]
    assert b["floor_stale"] == "no noise floor was ever taken"
    assert block["stale_floors"] == ["alpha"]


# ── the n a gain needs ───────────────────────────────────────────────────────

def test_twenty_of_twenty_still_covers_eighty_five_hundredths():
    """The review's arithmetic, pinned: at n=20 a perfect score cannot clear 0.85."""
    assert F.wilson(20, 20)[0] < 0.85
    assert F.n_to_register(0.85, 0.15) == 22


def test_a_five_point_gain_needs_hundreds_of_cases():
    n = F.n_to_register(0.85, 0.05)
    assert 150 < n < 250
    lo, _ = F.wilson(0.90 * n, n)
    assert lo > 0.85 and F.wilson(0.90 * (n - 1), n - 1)[0] <= 0.85


def test_no_n_registers_a_gain_past_one():
    assert F.n_to_register(0.97, 0.05) is None and F.n_to_register(None, 0.05) is None


def test_the_floors_subcommand_and_the_stale_flag_parse():
    import argparse
    real = argparse.ArgumentParser.parse_args
    got = []

    def capture(self, args=None, namespace=None):
        got.append(real(self, args, namespace))
        raise SystemExit(0)
    argparse.ArgumentParser.parse_args = capture
    try:
        for argv in (["floors"], ["noise", "--repeat", "5", "--stale"]):
            with pytest.raises(SystemExit):
                F.main(argv)
    finally:
        argparse.ArgumentParser.parse_args = real
    assert got[0].cmd == "floors" and got[1].stale is True
