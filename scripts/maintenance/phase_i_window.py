"""Read-only validation for the frozen Phase-I graph control window (#5378).

The JSON manifest is evidence for a future control band, not the band itself.  This
module deliberately validates structure only: it never opens nightly artifacts and never
returns an in-control verdict.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path

PHASE_I_WINDOW_PATH = Path(__file__).with_name("phase_i_window.json")
PHASE_I_WINDOW_ABSENT = "PHASE_I_WINDOW_ABSENT"
_ROW_KEYS = {
    "source_filename", "ran_at", "sha256", "edges_active", "entities", "facts",
}
_FILENAME_RE = re.compile(r"nightly-\d{8}-\d{8}-\d{6}\.json")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def phase_i_window_valid(path: Path | None = None) -> bool:
    """Return whether the frozen manifest is present and structurally valid.

    A missing file, unreadable file, malformed JSON, or any inconsistent window/row
    counts as absent for the purpose of ``PHASE_I_WINDOW_ABSENT``.  Validation reads
    only ``path`` (the manifest by default); it does not read the mutable nightly corpus.
    """
    manifest_path = path or PHASE_I_WINDOW_PATH
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            return False
        if manifest.get("schema_version") != 1 or manifest.get("phase") != "Phase-I":
            return False
        window = manifest["window"]
        rows = manifest["rows"]
        if not isinstance(window, dict) or not isinstance(rows, list) or not rows:
            return False
        start = dt.date.fromisoformat(window["start_date"])
        end = dt.date.fromisoformat(window["end_date"])
        if start > end:
            return False
        if window["source_row_count"] != len(rows):
            return False
        if window["nightly_change_count"] != len(rows) - 1:
            return False
        for row in rows:
            if not isinstance(row, dict) or set(row) != _ROW_KEYS:
                return False
            if not _FILENAME_RE.fullmatch(row["source_filename"]):
                return False
            ran_at = dt.datetime.fromisoformat(row["ran_at"])
            if ran_at.utcoffset() != dt.timedelta(0):
                return False
            if not start <= ran_at.date() <= end:
                return False
            if not _SHA256_RE.fullmatch(row["sha256"]):
                return False
            for key in ("edges_active", "entities", "facts"):
                value = row[key]
                if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                    return False
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        return False
    return True


def phase_i_window_marker(path: Path | None = None) -> str:
    """Return the absence marker, or ``None`` when the frozen window is valid."""
    return None if phase_i_window_valid(path) else PHASE_I_WINDOW_ABSENT
