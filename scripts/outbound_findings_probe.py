#!/usr/bin/env python3
"""Is there a real dispatch in the outbound findings ledger, or only a fixture? (#4758)

    # Ask the question a trigger asks (exit code is the answer)
    .venvs/lloyd/bin/python -m scripts.outbound_findings_probe check
    .venvs/lloyd/bin/python -m scripts.outbound_findings_probe check /tmp/ledger.jsonl

    # Move the fixture-shaped rows out, into a witness file, leaving the ledger empty
    .venvs/lloyd/bin/python -m scripts.outbound_findings_probe quarantine \
        --dest ~/obsidian/backlog/data/findings.jsonl --dry-run
    .venvs/lloyd/bin/python -m scripts.outbound_findings_probe quarantine \
        --dest ~/obsidian/backlog/data/findings.jsonl

WHY THIS EXISTS, AND WHY IT IS AN EXIT CODE
-------------------------------------------
`app/harness/outbound_content.py` records every tier-2/3 scan finding to a JSONL
ledger. The file answers "what has the gate seen on an outbound call", and until
#4758 a row carried no `origin`, so nothing could tell a real dispatch from a
hand-run verification. That is not hypothetical: the live ledger's only row
(2026-11-27T15:07:35+00:00, `email_send`, denied) has
`matched_sha256` = `fa374b520a24` = sha256(AGGREGATOR_FIXTURE_TOKEN)[:12] — the
committed test fixture — written 55 minutes before the commit it was verifying,
while this box's real credential hashes `a25b0059620e`.

So #3024's branch-B falsifier, which reads "the findings ledger has >= 1 row in
it", is satisfied today by a fixture. It needs a predicate instead of a count,
and a predicate a scheduler can consume has to be a status:

    check PATH
        0   at least one row is BOTH real (not the fixture fingerprint) AND
            origin == "dispatch" — the gate has met real traffic.
        1   the ledger has rows but none qualifies, or it is empty (including the
            0-byte state a quarantine leaves behind): no attributable traffic.
        2   the path could not be read. Not the same claim as 1, and deliberately
            a different number: "no evidence" must not be reported as "unreadable",
            or vice versa.

    quarantine PATH --dest DEST [--all] [--dry-run]
        Copies the synthetic-shaped rows to DEST, each stamped `synthetic: true`
        plus `quarantined_at`/`quarantined_from`, and rewrites PATH without them —
        present and 0 bytes when nothing else was left, because `wc -c` on a
        missing file is an error and not the 0 the check wants. `--all` moves real
        rows too, stamped `synthetic: false`, for the case where a person is
        relocating evidence rather than filing it as fake. Exit 0 on success, 2 on
        an unreadable source. `--dry-run` prints the selection and touches nothing.

Both verbs read the ledger through the module's own functions
(`ledger_evidence`, `quarantine_rows`, `classify_row`), which is where their tests
run: this file adds argument parsing and a status, and a subprocess node in
`tests/test_outbound_content_gate.py` is what pins the exit codes across the
process boundary a trigger actually stands on.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.harness import outbound_content as OC  # noqa: E402


def _print_evidence(ev: dict) -> None:
    print(f"ledger: {ev['path']}")
    if ev.get("error"):
        print(f"UNREADABLE: {ev['error']}")
        return
    for row in ev["report"]:
        print(f"  at={row['at']} origin={row['origin']} {row['verdict']} "
              f"tool={row['tool']} denied={'true' if row['denied'] else 'false'}")
    verdict = ("ATTRIBUTABLE TRAFFIC" if ev["exit"] == 0
               else "NO ATTRIBUTABLE TRAFFIC")
    print(f"{verdict}: {ev['attributable']} of {ev['rows']} row(s) are both real "
          f"and origin={OC.ORIGIN_DISPATCH}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.outbound_findings_probe",
        description="Attribute and quarantine outbound content gate findings.")
    sub = parser.add_subparsers(dest="verb", required=True)

    check = sub.add_parser("check", help="report each row; exit 0 only on a "
                                        "real dispatch-originated row")
    check.add_argument("path", nargs="?", default=None,
                       help="findings JSONL (default: the live ledger path)")

    quar = sub.add_parser("quarantine", help="copy synthetic rows to a witness "
                                             "file and leave the source empty")
    quar.add_argument("path", nargs="?", default=None,
                      help="findings JSONL (default: the live ledger path)")
    quar.add_argument("--dest", required=True,
                      help="destination JSONL to append the stamped rows to")
    quar.add_argument("--all", action="store_true",
                      help="move every row, stamping real ones synthetic:false")
    quar.add_argument("--dry-run", action="store_true",
                      help="print the selection and change nothing")

    args = parser.parse_args(argv)

    if args.verb == "check":
        ev = OC.ledger_evidence(args.path) if args.path else OC.ledger_evidence()
        _print_evidence(ev)
        return int(ev["exit"])

    # quarantine
    src = Path(args.path) if args.path else OC.findings_path()
    if args.dry_run:
        try:
            raw = src.read_text(encoding="utf-8")
        except OSError as exc:
            print(f"UNREADABLE: {src} ({exc.__class__.__name__}: {exc})")
            return 2
        selected = 0
        for line in raw.splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                row = None
            if isinstance(row, dict) and (args.all
                                          or OC.classify_row(row) == "synthetic"):
                selected += 1
                print(f"  would move at={row.get('at', '?')} "
                      f"origin={row.get('origin', OC.ORIGIN_UNKNOWN)} "
                      f"verdict={OC.classify_row(row)} tool={row.get('tool', '?')}")
        print(f"dry run: {selected} row(s) of {src} would move to {args.dest}; "
              f"nothing written")
        return 0
    try:
        result = OC.quarantine_rows(src, args.dest, only_synthetic=not args.all)
    except OSError as exc:
        print(f"UNREADABLE: {src} ({exc.__class__.__name__}: {exc})")
        return 2
    except ValueError as exc:
        print(f"REFUSED: {exc}")
        return 2
    print(f"quarantined {result['moved']} row(s) from {result['source']} into "
          f"{result['dest']}; source now holds {result['kept']} row(s) "
          f"({result['source_bytes']} bytes)"
          + (f"; {result['unparseable_left_in_place']} unparseable line(s) left "
             f"in place" if result["unparseable_left_in_place"] else ""))
    if result["moved"]:
        print(f"re-check with: python -m scripts.outbound_findings_probe check "
              f"{result['source']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
