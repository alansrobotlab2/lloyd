#!/usr/bin/env python3
"""How many recorded rounds carry a non-empty `guardrail_shrink` finding (#4978).

#4932 shipped the judge that names a guardrail reduction and shipped it disarmed:
`GUARDRAIL_MODE: str = "report_only"` at `scripts/automod/guardrails.py:85`, so
`guardrails.blocks()` returns False and a shrinking round is recorded, never
refused. The recording is real — `spec.check_scope` puts the finding in its
`guardrail_shrink` bucket, `gate.py::_shrink` copies it into the preflight rung's
`gate.json` `data`, and `_shrink_note` appends `; guardrail_shrink: <finding>` to
the rung detail, which is the half that rides into the promotion ledger. What did
not ship with it was a reader: `git grep -n guardrail_shrink` at HEAD 34e0605eb
hits `scripts/automod/{gate,guardrails,spec}.py` and two test files — no alarm, no
daily record, no job. So the only way a real weakening surfaced was for a triage to
happen to open a `gate.json` by hand, which is the risk `gate.py`'s own helper
docstring names: "A gate record nobody opens is a finding nobody reads".

This is that reader. It counts ROUNDS, not rows, and reads both surviving surfaces
of a finding:

  * `rounds/*/gate.json` — every rung's `data.guardrail_shrink` and
    `data.buckets.guardrail_shrink`, non-empty only. Verbatim and authoritative,
    but `gate.json` lives in the round dir and goes with the worktree.
  * `promotions.jsonl` **and** every `promotions-archive-YYYYMM.jsonl.gz` beside it
    — the `; guardrail_shrink: ` phrase in a gate row's `detail`. Measured
    2026-12-08 on this corpus: 108,787 lines over 4 files, of which 88,627 are
    archived (26,417 in 202609, 38,936 in 202610, 23,274 in 202611); a reader that
    took the live file alone described 20,160 rows — under a fifth of the
    population. Same lesson `scripts/maintenance/gate_to_land_lag.py` publishes for
    its own metric. Detection is on the RAW line so a truncated final line or a row
    whose JSON will not decode cannot hide a finding, and the colon is part of the
    marker on purpose: the 12 ledger rows that merely contain the string
    `guardrail_shrink` at HEAD are pyright noise naming
    `tests/test_automod_guardrail_shrink.py`, not findings.

An empty count is printed with its denominator, never as a clean bill on its own.
`_shrink()` returns `{}` when there is nothing to record, so "key absent", "key
present and empty" and "round never gated" are three different sentences; the
denominator says how many round dirs and how many ledger lines were actually READ,
and a corpus that could not be fully read yields `unknown` with `count: null`
rather than a `0` that a later reader would file as evidence of health.

    python scripts/maintenance/guardrail_shrink_watch.py [--state-dir PATH] [--record] [--json]

Exit 0 either way — findings, unknown and clean all exit 0, because this is a report
and not a guard: this script arms nothing, refuses nothing, and cannot touch the
mode constant (`scripts/automod/guardrails.py` is in `spec.DENIED_GLOBS`, so a round
could not arm it from here even if it wanted to). Which job runs it, and what that
job does with a non-zero count, is a dispatch decision this script deliberately does
not make. `--record` appends **one** JSON row per invocation to
`guardrail_shrink_watch.jsonl` in the automod state dir (`scripts/automod/state.py`'s
`STATE_DIR`, so `LLOYD_AUTOMOD_STATE` relocates it) beside `gate_to_land_lag.jsonl`;
nothing else is ever written, and `promotions.jsonl` is the audit trail of what code
runs in production, so a report that appended to it would be forging history.
"""
from __future__ import annotations

import argparse
import gzip
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Optional

REPO_ROOT = Path(__file__).resolve().parents[2]
# Appended, not inserted: `app/` holds top-level modules that would shadow a package
# of the same name for anything else in this process (same rule as
# `scripts/maintenance/gate_to_land_lag.py`).
if str(REPO_ROOT) not in sys.path:
    sys.path.append(str(REPO_ROOT))

#: The report's own file, beside `gate_to_land_lag.jsonl` and `landed_outcomes.jsonl`
#: in the automod state dir — never inside the checkout, where the guardian alerts on
#: runtime data hourly (#1667, the same rule `landed_outcomes.py` follows).
RECORD_NAME = "guardrail_shrink_watch.jsonl"

#: How many rounds get named per report. The count is the figure; the names exist so a
#: reader can open THAT round's diff instead of taking a count on trust.
NAMED_ROUNDS = 5

#: The key `spec.check_scope` fills and `gate.py::_shrink` copies, and the phrase
#: `gate.py::_shrink_note` appends to the rung detail. The colon is part of the
#: ledger marker: without it the noise rows naming
#: `tests/test_automod_guardrail_shrink.py` would be counted as reductions. A value
#: position (a JSON array/object/quote right after the colon) is also excluded,
#: because that is a `gate.json`-style dump inside a detail, not the note.
BUCKET_KEY = "guardrail_shrink"
LEDGER_MARKER = re.compile(r"guardrail_shrink:\s+(?![\[{\"'])(?P<finding>.*)")

#: `gate.py` stores a rung detail in the ledger as `res.detail[:500]` with NO clip
#: note (the in-report `_clip_detail` note is 2,000 chars and does not reach the
#: row), while `gate.json` keeps the whole string. So a preflight detail longer than
#: this loses the `; guardrail_shrink: ` note in the ledger while keeping it in
#: `gate.json`: the ledger leg is a backstop with a known hole, and this reader
#: publishes how many of its rows sit at that length.
LEDGER_DETAIL_CLIP = 500


def _state_dir() -> Path:
    from scripts.automod import state as S
    # Read off the module at call time, never copied at import: `STATE_DIR` is the
    # directory the loop offers, and `LLOYD_AUTOMOD_STATE` is the one hook
    # `scripts/automod/state.py` gives a caller for relocating it.
    return Path(S.STATE_DIR)


def record_path(state_dir: Optional[Path] = None) -> Path:
    return (Path(state_dir) if state_dir else _state_dir()) / RECORD_NAME


def rounds_dir(state_dir: Path) -> Path:
    """`<state-dir>/rounds` — the dir `gate.json` is written under.

    Derived from the state dir the caller passed rather than from `S.ROUNDS_DIR`, so
    `--state-dir` and `LLOYD_AUTOMOD_STATE` move BOTH legs of the corpus. A reader
    that took the rounds dir from the module and the ledger from the argument would
    report a count over two different boxes.
    """
    return Path(state_dir) / "rounds"


def ledger_files(state_dir: Path) -> list[Path]:
    """The live ledger, then every archive beside it, oldest month first.

    The glob is the whole point: the retention sweep rolls old rows into
    `promotions-archive-<YYYYMM>.jsonl.gz` on its own schedule, so a reader that
    hard-coded one month — or read only the live file — silently redefines its own
    population. A missing file is skipped here; `measure` is what decides whether ANY
    ledger file could be read, and therefore whether the answer is `unknown`.
    """
    return [Path(state_dir) / "promotions.jsonl",
            *sorted(Path(state_dir).glob("promotions-archive-*.jsonl.gz"))]


def _iter_lines(files: list[Path]) -> Iterator[tuple[str, bool, bool]]:
    """Yield `(raw_line, from_archive, opened_ok)` in one streaming pass.

    The live ledger plus its archives is six figures of rows and the archives are
    gzip, so holding decoded rows costs more than these figures need. A file that
    cannot be opened yields the sentinel `("", archive, False)` and no lines, so the
    caller can call the leg unreadable instead of reading its silence as a zero.
    """
    for path in files:
        path = Path(path)
        if not path.is_file():
            continue
        archive = path.suffix == ".gz"
        try:
            # Not `opener = gzip.open if archive else path.open`: `path.open` is a
            # bound method, so calling it as `opener(path, …)` passes the path twice.
            handle = (gzip.open(path, "rt", encoding="utf-8", errors="replace")
                      if archive else path.open("rt", encoding="utf-8", errors="replace"))
        except OSError:
            yield "", archive, False
            continue
        with handle as fh:
            for line in fh:
                yield line, archive, True


def _rung_findings(report: dict) -> list[tuple[str, list]]:
    """`(rung_name, findings)` for every rung of one gate report that holds a finding.

    Both spellings are read: the preflight rung carries the list twice — under
    `data.buckets.guardrail_shrink`, the bucket `check_scope` filled, and flattened to
    `data.guardrail_shrink` since #4932 — and reading only the bucket key would miss a
    future rung that records the finding without a bucket at all. A non-list value
    becomes a one-item finding rather than being skipped: an integer under a key of
    this name is how the `tests` rung came to record itself skipped once, and a
    malformed finding is a finding, not an absence.
    """
    out: list[tuple[str, list]] = []
    for rung in (report.get("rungs") or []):
        if not isinstance(rung, dict):
            continue
        data = rung.get("data")
        if not isinstance(data, dict):
            continue
        buckets = data.get("buckets")
        values = [data.get(BUCKET_KEY)]
        if isinstance(buckets, dict):
            values.append(buckets.get(BUCKET_KEY))
        merged: list = []
        for value in values:
            if value is None or value == [] or value == {}:
                continue
            merged.extend(value if isinstance(value, list) else [value])
        if merged:
            out.append((str(rung.get("name") or "?"), merged))
    return out


def _new_entry() -> dict:
    return {"findings": [], "rungs": [], "sources": set(), "ledger": ""}


def measure(state_dir=None) -> dict:
    """The count, plus every denominator and every hole that qualifies it."""
    directory = Path(state_dir) if state_dir else _state_dir()

    # ── leg A: the round dirs. Verbatim, but deleted with the worktree. ──────
    rdir = rounds_dir(directory)
    rounds_seen = gate_json = unreadable_json = gated_without_json = 0
    found: dict[str, dict] = {}
    rounds_leg_present = rdir.is_dir()
    if rounds_leg_present:
        for child in sorted(p for p in rdir.iterdir() if p.is_dir()):
            rounds_seen += 1
            gate_path = child / "gate.json"
            if not gate_path.is_file():
                # No gate.json is a round whose ladder never ran (or never reached
                # rung 0). Counted as an uncovered round, never as a clean one.
                gated_without_json += 1
                continue
            try:
                report = json.loads(gate_path.read_text(encoding="utf-8",
                                                        errors="replace"))
            except (OSError, ValueError):
                # ValueError is what a truncated write leaves behind
                # (`json.JSONDecodeError` is its subclass): a half-written
                # `gate.json` from a killed ladder is the common case, and it is a
                # hole in the corpus, not a round with nothing in it.
                unreadable_json += 1
                continue
            if not isinstance(report, dict):
                unreadable_json += 1
                continue
            gate_json += 1
            round_id = str(report.get("round_id") or child.name)
            for rung_name, findings in _rung_findings(report):
                entry = found.setdefault(round_id, _new_entry())
                entry["rungs"].append(rung_name)
                entry["sources"].add("gate.json")
                for finding in findings:
                    if finding not in entry["findings"]:
                        entry["findings"].append(finding)

    # ── leg B: the ledger and its archives. Survives the worktree. ───────────
    files = ledger_files(directory)
    ledger_readable = False
    ledger_lines = archive_lines = marker_rows = rows_without_round_id = 0
    rows_at_clip = 0
    for line, archive, opened_ok in _iter_lines(files):
        if not opened_ok:
            continue
        ledger_readable = True
        if not line.strip():
            continue
        ledger_lines += 1
        if archive:
            archive_lines += 1
        if not LEDGER_MARKER.search(line):
            continue
        marker_rows += 1
        # The finding text is re-extracted from the DECODED detail. A raw-line
        # capture would run past the JSON string's end and publish `"…", "skipped":
        # false, "seconds": 3.2}` as part of the finding, which is the kind of
        # garbled quote that makes a published figure untrustworthy.
        finding = ""
        round_id = ""
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            row = None
        if isinstance(row, dict):
            detail = row.get("detail")
            if isinstance(detail, str):
                inner = LEDGER_MARKER.search(detail)
                if inner:
                    finding = inner.group("finding").strip()
                    if len(detail) >= LEDGER_DETAIL_CLIP:
                        # No clip note reaches the row, so a detail stored at this
                        # length may carry a PREFIX of the finding. Published as a
                        # count; never silently trusted as the whole sentence.
                        rows_at_clip += 1
            candidate = row.get("round_id")
            if isinstance(candidate, str) and candidate:
                round_id = candidate
        if not round_id:
            # A marker in a row that names no round is a finding nobody can chase.
            # Counted loudly, and NOT turned into a round, so it cannot inflate the
            # headline — but it also cannot vanish, because `unknown` is the honest
            # answer for a finding the ledger proves and nothing attributes.
            rows_without_round_id += 1
            continue
        entry = found.setdefault(round_id, _new_entry())
        entry["sources"].add("archive" if archive else "ledger")
        if finding and len(finding) > len(entry["ledger"]):
            entry["ledger"] = finding

    # An unparseable gate.json is a hole in the count, not a round with nothing in
    # it: with one present the answer is `unknown`, never a `0` that a later reader
    # would file as "that round's guardrails are intact". A marker row naming no
    # round is the same kind of hole from the other leg — the ledger PROVES a
    # finding that the count cannot carry — so it fails the corpus closed too.
    rounds_leg_readable = rounds_leg_present and unreadable_json == 0
    corpus_read = (rounds_leg_readable and ledger_readable
                   and rows_without_round_id == 0)
    round_ids = sorted(found)
    named = []
    for round_id in round_ids[:NAMED_ROUNDS]:
        entry = found[round_id]
        named.append({
            "round_id": round_id,
            "source": "+".join(sorted(entry["sources"])),
            "rungs": sorted(set(entry["rungs"])) or ["(ledger only)"],
            # First finding verbatim as `gate.json` recorded it. For a round whose
            # gate.json went with the worktree, the ledger's phrase, with the clip
            # caveat in `source`. `findings` is never paraphrased or truncated.
            "first_finding": (entry["findings"][0] if entry["findings"]
                              else entry["ledger"]),
            "finding_count": len(entry["findings"]),
        })

    if not corpus_read:
        verdict = "unknown"
    else:
        verdict = "findings" if round_ids else "clean"

    reasons = []
    if not rounds_leg_present:
        reasons.append(f"{rdir} is not a directory")
    if unreadable_json:
        reasons.append(f"{unreadable_json} gate.json could not be parsed")
    if not ledger_readable:
        reasons.append("no promotion ledger file could be opened")
    if rows_without_round_id:
        reasons.append(f"{rows_without_round_id} ledger row(s) carry the marker but "
                       "name no round_id")

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "state_dir": str(directory),
        # The headline. `null`, not 0, whenever the corpus was not fully read: a `0`
        # is the claim "nothing shrank", which an unreadable corpus cannot support.
        # Clause 3 of #4978 is exactly this field's two states.
        "count": len(round_ids) if corpus_read else None,
        "verdict": verdict,
        "corpus_read": corpus_read,
        "unknown_reason": "; ".join(reasons) if not corpus_read else "",
        "round_ids_named": [one["round_id"] for one in named],
        "named": named,
        # ── denominators, so an empty count says what it is empty over ────────
        "rounds_with_findings": len(round_ids),
        "round_dirs": rounds_seen,
        "gate_json_read": gate_json,
        "gate_json_unreadable": unreadable_json,
        "round_dirs_without_gate_json": gated_without_json,
        "ledger_files": [str(p) for p in files if Path(p).is_file()],
        "ledger_lines": ledger_lines,
        "ledger_lines_from_archive": archive_lines,
        "ledger_marker_rows": marker_rows,
        "ledger_rows_without_round_id": rows_without_round_id,
        "ledger_rows_at_the_500_char_detail_clip": rows_at_clip,
        "rounds_known_only_from_the_ledger": sum(
            1 for rid in round_ids if "gate.json" not in found[rid]["sources"]),
    }


def render(row: dict) -> str:
    """The report. The count never appears without its denominator or its caveat."""
    out = ["guardrail_shrink watch (#4978): rounds whose gate recorded a guardrail "
           "reduction, read from rounds/*/gate.json and the promotion ledger with its "
           "archives"]
    if row["count"] is None:
        out.append(f"  rounds with a guardrail_shrink finding: unknown — the corpus "
                   f"was not fully readable ({row['unknown_reason']}). NOT a 0: "
                   f"nothing here has been shown to be clean")
    elif row["count"] == 0:
        out.append(f"  rounds with a guardrail_shrink finding: 0 over "
                   f"{row['gate_json_read']} gate.json read ({row['round_dirs']} "
                   f"round dirs, {row['round_dirs_without_gate_json']} with no "
                   f"gate.json) and {row['ledger_lines']} ledger lines "
                   f"({row['ledger_lines_from_archive']} of them archived) — clean "
                   f"only as far as those denominators reach")
    else:
        out.append(f"  rounds with a guardrail_shrink finding: {row['count']} — "
                   f"GUARDRAIL_MODE is report_only, so none of these was refused; "
                   f"open each round's diff and decide real weakening vs compensated "
                   f"restructure (the 494435d2f shape) before anyone arms anything")
    for one in row["named"]:
        if one["rungs"] == ["(ledger only)"]:
            out.append(f"    {one['round_id']} [{one['source']}] "
                       f"{one['first_finding']} — gate.json went with the worktree, "
                       f"so the text above is the ledger's copy and may be clipped")
        else:
            out.append(f"    {one['round_id']} [{one['source']} rung "
                       f"{','.join(one['rungs'])}] {one['finding_count']} finding(s): "
                       f"{one['first_finding']}")
    if row["rounds_with_findings"] > NAMED_ROUNDS:
        out.append(f"    … and {row['rounds_with_findings'] - NAMED_ROUNDS} more "
                   f"(only the first {NAMED_ROUNDS} are named)")
    out.append(f"  rounds leg: {row['round_dirs']} round dirs, "
               f"{row['gate_json_read']} gate.json read, "
               f"{row['gate_json_unreadable']} unreadable, "
               f"{row['round_dirs_without_gate_json']} with no gate.json — a round "
               f"whose gate.json is absent was never gated, so it is not evidence of "
               f"a clean record")
    out.append(f"  ledger leg: {row['ledger_lines']} lines over "
               f"{len(row['ledger_files'])} file(s), "
               f"{row['ledger_lines_from_archive']} of them archived; "
               f"{row['ledger_marker_rows']} marker row(s), "
               f"{row['rounds_known_only_from_the_ledger']} round(s) surviving only "
               f"in the ledger, {row['ledger_rows_without_round_id']} marker row(s) "
               f"with no round_id")
    out.append("  rows that contain `guardrail_shrink` WITHOUT the "
               "`guardrail_shrink: ` phrase are pyright/refusal noise naming a test "
               "file, not findings, and are excluded by that colon")
    out.append(f"  known hole: the ledger stores detail[:{LEDGER_DETAIL_CLIP}] with "
               f"no clip note, so a long preflight detail loses the note there even "
               f"though gate.json keeps it — marker rows at that length: "
               f"{row['ledger_rows_at_the_500_char_detail_clip']}")
    out.append("  arms nothing: this script refuses nothing, changes no gate "
               "behaviour, and cannot reach GUARDRAIL_MODE (scripts/automod/"
               "guardrails.py is in spec.DENIED_GLOBS); which job schedules it is a "
               "dispatch decision, not this file's")
    return "\n".join(out)


def record(row: dict, path: Optional[Path] = None) -> Path:
    """Append exactly one JSON line. The only write this script makes."""
    target = Path(path) if path else record_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")
    return target


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Count recorded rounds carrying a guardrail_shrink finding, "
                    "read-only; arms nothing")
    ap.add_argument("--state-dir", default=None,
                    help="automod state dir (default: the one "
                         "scripts/automod/state.py resolves)")
    ap.add_argument("--record", action="store_true",
                    help=f"append one JSON row to {RECORD_NAME} in that directory")
    ap.add_argument("--json", action="store_true", help="print the row as JSON")
    args = ap.parse_args(argv)

    state_dir = Path(args.state_dir) if args.state_dir else _state_dir()
    row = measure(state_dir=state_dir)
    print(json.dumps(row, indent=2, sort_keys=True) if args.json else render(row))
    if args.record:
        print(f"\nrecorded → {record(row, record_path(state_dir))}")
    # 0 whatever the verdict: a report, not a guard. #4978 arms nothing.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
