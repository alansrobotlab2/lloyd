"""The late-refusal rule is in minutes, off the measured slow gate.

Finding 10 of the 2026-12-23 review: the implement prompt said "a review
refusal with under 25 iterations left is an abort", and iterations never bind —
rounds used a median 51 of 250; the wall clock ended them.
"""

from __future__ import annotations

from scripts.automod import state as S
from workers.sources import autocode as I


def test_the_threshold_is_half_the_slow_gate_plus_the_margin():
    assert I.late_refusal_minutes(70.0) == 40
    assert I.late_refusal_minutes(0.0) == I.GATE_PLAN_MARGIN_MINUTES


def test_the_rule_is_rendered_in_minutes_and_follows_the_resume_switch(monkeypatch, tmp_path):
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(I, "_source_cfg", lambda name: {})
    on = I._late_refusal_rule()
    want = I.late_refusal_minutes(I.DEFAULT_GATE_MINUTES)
    assert f"under {want} minutes of your clock left" in on
    assert "end the turn" in on and "iterations" not in on
    monkeypatch.setattr(I, "_source_cfg", lambda name: {"resume_refused_gates": False})
    off = I._late_refusal_rule()
    assert "is an abort" in off and "iterations" not in off


def test_the_template_no_longer_counts_iterations_for_it():
    assert "25 iterations" not in I.PROMPT and "{late_refusal}" in I.PROMPT
