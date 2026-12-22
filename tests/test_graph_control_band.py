"""Frozen Phase-I evidence for the future graph control band (#5376).

The manifest is the durable, self-contained extract; its tests never read the
mutable nightly artifacts under ``~/lloyd-data/eval/baselines/``.  The absence
marker is now wired into the sweep and health report, but the control band itself,
calibration and ARL remain owed on #5344/#5375.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
MANIFEST_PATH = ROOT / "scripts" / "maintenance" / "phase_i_window.json"
SWEEP_PATH = ROOT / "scripts" / "memory" / "entity-resolution-sweep.py"
HEALTH_PATH = ROOT / "scripts" / "memory" / "knowledge-health-report.py"


def _load_script(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def sweep_module():
    return _load_script("ers_phase_i_test", SWEEP_PATH)


@pytest.fixture(scope="module")
def health_module():
    return _load_script("khr_phase_i_test", HEALTH_PATH)


def _clean_hygiene() -> dict:
    return {
        "contaminated": [], "contaminated_dirs": 0, "foreign_facts": 0,
        "near_dup_clusters": 0, "near_dup_dirs": 0, "near_dup_tiers": {},
        "regrown": [], "new_dirs": 0, "regrowth_days": 7, "provenance": {},
    }


def _manifest() -> dict:
    return json.loads(MANIFEST_PATH.read_text())


def _window_rows(manifest: dict) -> list[dict]:
    """Validate the declared window without opening any runtime source file."""
    window = manifest["window"]
    rows = manifest["rows"]
    assert window["source_row_count"] == len(rows) == 86
    assert window["nightly_change_count"] == len(rows) - 1 == 85
    assert window["start_date"] == "2026-09-23"
    assert window["end_date"] == "2026-12-20"
    for row in rows:
        assert set(row) == {
            "source_filename", "ran_at", "sha256",
            "edges_active", "entities", "facts",
        }
        assert re.fullmatch(r"nightly-\d{8}-\d{8}-\d{6}\.json", row["source_filename"])
        ran_at = dt.datetime.fromisoformat(row["ran_at"])
        assert ran_at.utcoffset() == dt.timedelta(0)
        assert window["start_date"] <= row["ran_at"][:10] <= window["end_date"]
        assert re.fullmatch(r"[0-9a-f]{64}", row["sha256"])
        for key in ("edges_active", "entities", "facts"):
            assert isinstance(row[key], int) and not isinstance(row[key], bool)
            assert row[key] > 0, (row["source_filename"], key, row[key])
    return rows


def test_phase_i_manifest_freezes_86_rows_and_85_nightly_changes():
    """Prerequisite: the exact declared window has 86 rows and 85 adjacent changes."""
    manifest = _manifest()
    rows = _window_rows(manifest)
    assert rows[0]["ran_at"] == "2026-09-23T14:39:52.321957+00:00"
    assert rows[-1]["ran_at"] == "2026-12-20T14:20:06.030920+00:00"
    assert rows[0]["source_filename"] == "nightly-20260923-20260923-073952.json"
    assert rows[-1]["source_filename"] == "nightly-20261220-20261220-062307.json"
    changes = [
        later["edges_active"] - earlier["edges_active"]
        for earlier, later in zip(rows, rows[1:])
    ]
    assert len(changes) == manifest["window"]["nightly_change_count"] == 85


def test_phase_i_manifest_embeds_filename_hash_and_corpus_values_for_every_row():
    """Prerequisite: all provenance and measured values needed for validation are frozen."""
    rows = _window_rows(_manifest())
    filenames = [row["source_filename"] for row in rows]
    hashes = [row["sha256"] for row in rows]
    assert len(set(filenames)) == len(filenames) == 86
    assert len(set(hashes)) == len(hashes) == 86
    canonical_rows = json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()
    assert hashlib.sha256(canonical_rows).hexdigest() == (
        "49ccc045176548f3c5ccd14ddfd065b5b73462480c2195dfdd01335c6f40bf09"
    )
    assert rows[0] == {
        "source_filename": "nightly-20260923-20260923-073952.json",
        "ran_at": "2026-09-23T14:39:52.321957+00:00",
        "sha256": "baf06a7be2ae9d384d8a9c7655ee2b90da2273b4f0022df33ee92d0461c6598e",
        "edges_active": 32808,
        "entities": 11561,
        "facts": 98168,
    }
    assert rows[-1] == {
        "source_filename": "nightly-20261220-20261220-062307.json",
        "ran_at": "2026-12-20T14:20:06.030920+00:00",
        "sha256": "2187373fb7456ca958b3943febff625aafa68288d6a6848a5b289896c8fb5cc2",
        "edges_active": 76039,
        "entities": 20195,
        "facts": 251269,
    }


def test_phase_i_validation_does_not_read_mutable_runtime_sources(monkeypatch):
    """Only the frozen manifest is read; every other path access is forbidden."""
    real_read_text = Path.read_text

    def manifest_only_read_text(path, *args, **kwargs):
        if path.resolve() != MANIFEST_PATH.resolve():
            raise AssertionError(
                f"Phase-I validation read a non-manifest source: {path}")
        return real_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", manifest_only_read_text)
    manifest = _manifest()
    rows = _window_rows(manifest)
    assert len(rows) == 86
    assert manifest["window"]["nightly_change_count"] == 85


@pytest.mark.parametrize("contents", [None, "{not json", "{\"window\": {}}"])
def test_missing_or_invalid_window_emits_marker_in_sweep_without_in_control_claim(
        monkeypatch, contents, sweep_module, tmp_path):
    """Clause 1: absence is explicit and never becomes an in-control claim."""
    import scripts.maintenance.phase_i_window as window

    if contents is None:
        target = tmp_path / "missing-phase-i-window.json"
    else:
        target = tmp_path / "invalid-phase-i-window.json"
        target.write_text(contents)
    monkeypatch.setattr(window, "PHASE_I_WINDOW_PATH", target)
    monkeypatch.setattr(sweep_module, "phase_i_window_marker", window.phase_i_window_marker)

    record = sweep_module.safety_record(False, False, None, {}, None,
                                        active_edges=100, measured=True)
    assert record["phase_i_window"] == "PHASE_I_WINDOW_ABSENT"
    assert "PHASE_I_WINDOW_ABSENT" in record["degraded_graph"]
    assert "in control" not in record["degraded_graph"].lower()
    assert "not degraded" not in record["degraded_graph"]


def test_valid_window_does_not_emit_absence_or_change_floor_sweep(
        sweep_module, monkeypatch):
    """The existing coarse floor decisions remain unchanged with a valid window."""
    import scripts.maintenance.phase_i_window as window

    monkeypatch.setattr(window, "PHASE_I_WINDOW_PATH", MANIFEST_PATH)
    monkeypatch.setattr(sweep_module, "phase_i_window_marker", window.phase_i_window_marker)
    record = sweep_module.safety_record(False, False, None, {}, None,
                                        active_edges=100, measured=True)
    assert record["phase_i_window"] == "present"
    assert record["degraded_graph"] == "not degraded"
    assert sweep_module.degraded_reason(49, 100) is not None
    assert sweep_module.degraded_reason(100, 100) is None


@pytest.mark.parametrize("contents", [None, "{not json", "{\"window\": {}}"])
def test_missing_or_invalid_window_emits_health_alarm_without_changing_floor(
        monkeypatch, contents, health_module, tmp_path):
    """Clause 2: the health alarm carries the marker and preserves floor decisions."""
    import scripts.maintenance.phase_i_window as window

    if contents is None:
        target = tmp_path / "missing-phase-i-window.json"
    else:
        target = tmp_path / "invalid-phase-i-window.json"
        target.write_text(contents)
    monkeypatch.setattr(window, "PHASE_I_WINDOW_PATH", target)
    monkeypatch.setattr(health_module, "phase_i_window_marker", window.phase_i_window_marker)

    clean = health_module._alarms({"edges_active": 100}, _clean_hygiene(), 0, 100)
    assert len(clean) == 1
    assert "PHASE_I_WINDOW_ABSENT" in clean[0]
    assert "in control" not in clean[0].lower()

    below_half = health_module._alarms({"edges_active": 49}, _clean_hygiene(), 0, 100)
    assert any("below 50%" in line for line in below_half)
    no_floor = health_module._alarms({"edges_active": 100}, _clean_hygiene(), 0, 0)
    assert any("no usable floor" in line for line in no_floor)


def test_valid_window_keeps_health_alarm_signature_and_existing_decisions(
        health_module, monkeypatch):
    """Clause 2 preservation: valid manifest does not add a Phase-I alarm."""
    import scripts.maintenance.phase_i_window as window

    monkeypatch.setattr(window, "PHASE_I_WINDOW_PATH", MANIFEST_PATH)
    monkeypatch.setattr(health_module, "phase_i_window_marker", window.phase_i_window_marker)
    assert health_module._alarms({"edges_active": 100}, _clean_hygiene(), 0, 100) == []
    below_half = health_module._alarms({"edges_active": 49}, _clean_hygiene(), 0, 100)
    assert any("below 50%" in line for line in below_half)
    no_floor = health_module._alarms({"edges_active": 100}, _clean_hygiene(), 0, 0)
    assert any("no usable floor" in line for line in no_floor)
