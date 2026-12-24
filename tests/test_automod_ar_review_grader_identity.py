"""Calibration records name the grader that produced them (2026-12-24, finding 8).

The scorecard's grader-error row came from two calibration runs, both before the
primary slot changed hands, and the record carried no served model. Review ledger
rows already carry `grader_model_served` (#3753); the calibration record now does
too, and the scorecard reading passes it through. No engine is probed here.
"""
from __future__ import annotations

from scripts.automod import calibration_cases as CC


def _rows():
    return [{"set": "negative", "name": "a", "kind": "pass", "ok": True, "seconds": 1.0}]


def _cases():
    return [{"set": "negative", "name": "a", "expect": {"kind": "pass"}, "label_source": None}]


def test_the_record_carries_the_served_grader(tmp_path):
    path = tmp_path / "cal.jsonl"
    row = CC.record_run(_rows(), _cases(), ["negative"], repo=tmp_path, path=path,
                        now=1_795_000_000.0, grader_model_served="nemochonk-nano")
    assert row["grader_model_served"] == "nemochonk-nano"
    reading = CC.scorecard_reading(path, now=1_795_000_000.0)
    assert reading["grader_model_served"] == "nemochonk-nano"
    assert CC.render_scorecard_reading(reading).endswith("; graded by nemochonk-nano")


def test_no_served_model_writes_no_key_and_renders_as_before(tmp_path):
    path = tmp_path / "cal.jsonl"
    row = CC.record_run(_rows(), _cases(), ["negative"], repo=tmp_path, path=path,
                        now=1_795_000_000.0)
    assert "grader_model_served" not in row
    reading = CC.scorecard_reading(path, now=1_795_000_000.0)
    assert reading["grader_model_served"] is None
    assert "graded by" not in CC.render_scorecard_reading(reading)


def test_the_cli_resolves_the_grader_through_the_gates_probe(monkeypatch):
    from scripts.automod import gate as G
    monkeypatch.setattr(G, "grader_served_model", lambda alias: f"served:{alias}")
    assert CC.served_grader() == f"served:{G.GRADER_MODEL_ALIAS}"
