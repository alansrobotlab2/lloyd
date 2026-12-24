"""The autocode turn clock and every number that has to agree with it.

`workers.sources.autocode.max_duration_seconds` went 3600 -> 9000 on 2026-12-24
(the human edit #5363 owed). A turn that ran out of clock with its gate still in
flight was the commonest abandon in the week to 12-23 (44 of 51), and the cap is
read in several places that each assume something about it. These nodes read the
SHIPPED config, so lowering the cap or the landing wait below what the others
assume turns one of them red.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from workers.sources import _common as C
from workers.sources import autocode as I

ROOT = Path(__file__).resolve().parents[1]


def _shipped() -> dict:
    return yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))


def _cap() -> int:
    return int(_shipped()["workers"]["sources"]["autocode"]["max_duration_seconds"])


def test_the_shipped_cap_fits_the_measured_slow_gate():
    """The sizing inequality the pacing block uses, at the p90 full gate the cap
    was sized on (4196.4 s, owed-check 2026-12-22): the first gate at the floor,
    1.5 x the slow gate, the margin — all inside the turn."""
    turn_minutes = (_cap() - C.POOL_TIMEOUT_MARGIN_SECONDS) / 60.0
    assert I.gate_fits_in_turn(turn_minutes, 4196.4 / 60.0), turn_minutes
    assert not I.gate_fits_in_turn((3600 - C.POOL_TIMEOUT_MARGIN_SECONDS) / 60.0,
                                   4196.4 / 60.0), "the old cap never fit it"


def test_the_turn_timer_still_loses_its_race_to_the_pool(monkeypatch):
    """A session-backed turn's own timer is the pool's cap less 60 s, so it is
    cancelled in the backend before the pool cancels `execute` from outside."""
    import workers.sources as WS
    monkeypatch.setattr(WS, "get_sources_config",
                        lambda: {"autocode": {"max_duration_seconds": _cap()}})
    assert C.turn_timeout_for("autocode") == _cap() - C.POOL_TIMEOUT_MARGIN_SECONDS
    assert I._pool_cap_seconds() == _cap()


def test_the_landing_wait_outlives_the_longest_autocode_turn():
    """`promote.wait_for_rounds` and `wait_idle` wait out a sibling turn up to
    `automod.landing.idle_hard_max_wait_s`. Below the turn cap, an eager landing
    behind a long turn fails instead of waiting — the invariant `_loop_is_free`'s
    landing-lock comment and promote.py's IDLE_HARD_MAX_WAIT both state."""
    hard = float(_shipped()["automod"]["landing"]["idle_hard_max_wait_s"])
    assert hard > _cap(), (hard, _cap())


def test_the_pacing_block_reads_the_raised_turn(monkeypatch, tmp_path):
    """With no gate measured the block's turn is the cap less the margin, and a
    15-minute gate leaves the first-gate mark at its ceiling, not its floor."""
    from scripts.automod import state as S
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(C, "turn_timeout_for",
                        lambda source, default=3600.0: float(_cap() - C.POOL_TIMEOUT_MARGIN_SECONDS))
    marks = I._pacing_marks()
    assert marks["turn_minutes"] == round((_cap() - C.POOL_TIMEOUT_MARGIN_SECONDS) / 60)
    assert marks["first_gate_by"] == I.FIRST_GATE_CEILING_MINUTES, marks
    assert "does NOT fit" not in marks["gate_fit"], marks
