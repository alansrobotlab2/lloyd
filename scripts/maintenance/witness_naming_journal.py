#!/usr/bin/env python3
"""Append one dated witness-naming row to the automod state dir — the JOB's half of #4874.

`scripts/maintenance/witness_naming_report.py` answers how many dated artifacts under the
vault's `backlog/data` still never say when their bytes were captured. It shipped with no
caller: scoped `git grep witness_naming` on 2026-12-04 found two prose mentions in
`scripts/automod/witness.py`, its own usage line, and nothing else — no journal, no autonomy
task, no systemd unit, no queue row — so the answer existed only for whoever remembered to
type it. #4262's owed-check run of 2026-12-01 ruled the remedy a WEEKLY schedule writing to
the state dir (weekly, not daily: the count moves at single digits a month), and #4874 files
it as autonomy task 115 plus this pipe's other end.

WHY A SECOND MODULE, and not the `--record` flag its sibling has.
`scripts/maintenance/gate_to_land_lag.py` puts its append inside the recorder, and #2858 then
had to file the caller; copying that shape here is structurally impossible, because the
report is guarded write-free: `tests/test_witness_naming_report.py`'s
`test_the_report_writes_nothing_and_no_commit_door_imports_it` snapshots the whole vault tree
(path, mtime_ns, size) around both `main()` calls, and #4262's ruling is that the report
renames nothing, writes nothing and is imported by neither commit door. So the write lives
here, the figures come in on stdin, and the pipe is the only seam: this module never imports
or re-runs the report, so a row records what the report PRINTED rather than a second reading
taken a moment later.

The row, one per run, JSONL:

  * `ts` — the run's instant, ISO-8601 with a UTC offset. Never a naive local stamp: every
    later reader of a machine-facing payload reads a naive one as UTC.
  * `dated`, `unstamped_stores`, `unstamped_text`, `sidecars` — COUNTS, not paths. A weekly
    series that carried the 145 paths behind today's text figure would write ~20 KB a week
    to answer a two-number question; the paths are one live run away, always.

Not journalled: `sidecars_indexed` (the intersection of `sidecars` with the git index), and
every path list. Read them off a live `--json` run.

Loud, never empty. A job that fires once a week is invisible for a week, so stdin that is
not ONE JSON object carrying all four figures exits 2 with the reason, and writes nothing at
all: a row of zeros, or a silently skipped week, would both read as a healthy report.

    <report> --json | python -m scripts.maintenance.witness_naming_journal [--state-dir DIR]

Exit 0 and the line `recorded → <path> (…)` is the append's own receipt — the only proof the
run has that a row went in. Exit 2 means no row was written.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

RECORD_NAME = "witness-naming.jsonl"

#: The four figures #4874's clause 2 names, in the order the receipt prints them. A fifth
#: report key (`sidecars_indexed`) is accepted on stdin and not journalled.
FIGURES = ("dated", "unstamped_stores", "unstamped_text", "sidecars")


def state_dir(default: Path | None = None) -> Path:
    """The automod state dir — the same one `scripts/automod/state.py` resolves.

    Read from the environment here rather than imported, so this appender stays importable
    with no automod package on the path; the default it mirrors is `$HOME/.local/state/
    lloyd-automod`, deliberately outside the repo because the guardian reads that directory
    while the repo is being rewritten.
    """
    if default is not None:
        return default
    return Path(os.environ.get("LLOYD_AUTOMOD_STATE")
                or Path.home() / ".local" / "state" / "lloyd-automod")


def record_path(directory: Path) -> Path:
    return Path(directory) / RECORD_NAME


def compose_row(payload: dict, now: datetime | None = None) -> dict:
    """One journalled row: the run's UTC instant plus the report's four figures as counts.

    Raises `ValueError` naming exactly what is wrong — the caller turns that into exit 2 and
    writes nothing, which is what keeps a broken report from becoming a week of silence.
    """
    if not isinstance(payload, dict):
        raise ValueError(f"expected one JSON object, got {type(payload).__name__}")
    missing = [k for k in FIGURES if k not in payload]
    if missing:
        raise ValueError(f"the piped report output is missing {missing}; keys present: "
                         f"{sorted(payload)}")
    row = {"ts": (now or datetime.now(timezone.utc)).isoformat()}
    for key in FIGURES:
        value = payload[key]
        row[key] = len(value) if isinstance(value, list) else int(value)
    return row


def append_row(row: dict, path: Path) -> Path:
    """Append exactly one JSON line, creating the state dir if this is the first week."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")
    return path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Append one witness-naming report row to the automod state dir")
    ap.add_argument("--state-dir", default=None,
                    help=f"directory to append {RECORD_NAME} to (default: the automod "
                         f"state dir, $LLOYD_AUTOMOD_STATE or ~/.local/state/lloyd-automod)")
    args = ap.parse_args(argv)

    raw = sys.stdin.read()
    try:
        row = compose_row(json.loads(raw))
    except (json.JSONDecodeError, ValueError, TypeError) as exc:
        print(f"witness-naming-journal: refusing to append — {exc}\n"
              f"stdin was {len(raw)} bytes; pipe the report's `--json` output in full.",
              file=sys.stderr)
        return 2
    path = append_row(row, record_path(state_dir(
        Path(args.state_dir) if args.state_dir else None)))
    figures = " ".join(f"{k}={row[k]}" for k in FIGURES)
    print(f"recorded → {path} ({figures})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
