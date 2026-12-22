"""Frozen Phase-I evidence for the future graph control band (#5376).

This is deliberately a source-manifest test, not an implementation of the band.
The sweep, health report, backup guard, calibration and ARL belong to #5344/#5375.
The manifest is the durable, self-contained extract: its tests never read the
mutable nightly artifacts under ``~/lloyd-data/eval/baselines/``.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANIFEST_PATH = ROOT / "scripts" / "maintenance" / "phase_i_window.json"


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
    """Clause 1: the exact declared window has 86 rows and 85 adjacent changes."""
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
    """Clause 2: all provenance and measured values needed for validation are frozen."""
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
