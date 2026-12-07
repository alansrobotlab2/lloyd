#!/usr/bin/env python3
"""Report which dated witness artifacts never say when their bytes were captured — #4262.

THE RULING this checks (#4022's owed-check, 2026-11-19): a `backlog/data` filename's
date is the READING / demand date — the day a demand named the file — and never a
capture date. The capture instant lives INSIDE the artifact (a `witness_meta` table in
a SQLite extract) or in a sibling witness note beside it. Capture-date equality is
deliberately NOT checked: `2026-11-07.3907-lloyd-data-workers.db` holds bytes captured
2026-11-10T00:05:30Z and is correctly named. The harm is the other reading — a
reading-dated name taken as a capture date: `2026-10-14.2692-lloyd-data-workers.db`
read as "the queue" is 2,609 rows over 16 kinds against 14,433 over 17 in the 11-07
extract, 5.5x under and missing `failure-investigation` entirely. So the check is
whether the self-declaration EXISTS, never whether the date in the name matches it.

What it reports, over the vault's COMMITTED `backlog/data` files (`git ls-files`):

  * stores — dated `.db` / `.sqlite` / `.sqlite3` artifacts with no `witness_meta`
    table inside and no sibling note. Detection is by table NAME only: the two
    committed stamps use different schemas (key/value in
    `2026-11-06.3850-lloyd-data-usage.db`, columnar in
    `2026-11-07.3907-lloyd-data-workers.db`), so a column or arity check would miss one.
    Each store is opened `mode=ro&immutable=1`, which creates no `-wal`/`-shm`.
  * text — every other dated non-`.md` artifact with no sibling note. A text file has
    no in-artifact stamp convention, so only the sibling arm can clear it; the two
    figures print apart because one is the report and the other a tally of it.  * sidecars — `-wal` / `-shm` / `-journal` files beside a tracked store, found by a
    directory scan (`os.listdir`), because the vault's `.gitignore` hides them from
    `git status` (`~/obsidian/.gitignore:48-49`, `:68-69`): a porcelain read counts 0.

REPORT SCOPE, settled: #4262's owed-check run of 2026-11-30
(`20261130_234244_owedcheck_617b`, logged 2026-12-01T07:45:12 in #4262's activity log,
entry ending `follow_up: 4746`) ruled that the SQLite store arm IS the report. The text
figure is a secondary tally, not a debt: text has no in-artifact stamp convention, so a
sibling witness note is a text artifact's only remedy, and a tally of files that only a
note could clear pins no debt. Its scoped figures — 22 flagged of 47 dated stores — are
cited as that run's reading, never as a live count: the flagged number moves (stamped
stores went 2→4 across 11-18→11-30); its full split lives in the entry named above.

A SIBLING NOTE takes either of two forms, both in the artifact's own directory and both
committed (an untracked file proves nothing was published):

  * the stem arm — a `*-witness.md` or `*.witness.md` whose own stem names the artifact
    (`usage.db.witness.md` for `….usage.db`). Notes are not required to carry the prefix,
    and 31 of the 85 committed on 2026-11-18 do not.
  * the family arm (#4874, narrowed by #4943) — a committed `.md` sharing the artifact's
    `<date>.<id>-` prefix, and for a PLAIN `.md` one condition more: it must NAME the
    artifact, as its own stem minus the prefix or in its front matter under any key.
    #4682's convention publishes an item's extracts and their dated note under one stem, so
    the dated note beside a run's gate.json or its extracted `.db` documents those bytes
    without being named `-witness.md` — and that is still what clears when the note is
    witness-suffixed. Measured as a counterfactual over the committed vault on 2026-12-04,
    when the arm was prefix-only: 41 of the 145 text rows and 6 of the 22 store rows
    cleared, 3 of the 47 by prefix alone, where the note documented a DIFFERENT extract of
    the same item. #4874 ruled that cost owed to its owed-check pass; #4943 executed the
    tightening it named, generalized to any front-matter key because the key that carries a
    path is not always `artifact:` (see `_front_matter_names`). So a plain note named for
    the item instead of the file no longer clears: its artifact is flagged, which is what
    the flag means. `NOTE_SUFFIXES` stays the witness-suffix family throughout — the
    narrowing is the plain-`.md` half only, and the 7 clears a witness note still grants its
    run's siblings are owed to #4943's pass, not settled here.

REPORT-ONLY, structurally: it renames nothing, writes nothing, runs no git command that
takes the index lock (`--no-optional-locks ls-files` only), and neither commit door —
`scripts/automod/vault_round.py` nor `scripts/util/vault-commit.sh` — imports it, so no
land can be blocked by it. The item-id-mismatch arm the item first asked for is not
here: nothing maps an artifact to the item that owes it (#4262's findings).

Its caller is a JOB, not this module: autonomy task 115 (`frequency: weekly`, skill
`witness-naming-weekly-record`) pipes this report's `--json` into
`scripts/maintenance/witness_naming_journal.py`, which appends one dated row to
`~/.local/state/lloyd-automod/witness-naming.jsonl`. The append cannot live here — see
REPORT-ONLY above and `test_the_report_writes_nothing_and_no_commit_door_imports_it` —
which is why there are two modules and one pipe. Before #4874 landed there was no caller
at all on any surface.

    python -m scripts.maintenance.witness_naming_report [--vault DIR] [--json]

Exit 0 always: the output is the report.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

DATA_DIR = "backlog/data"
DATED_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.")
#: `<date>.<id>-`: the key a note and an artifact share when both carry it.
DATE_ID_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}\.\d+)-")
STORE_EXTS = (".db", ".sqlite", ".sqlite3")
NOTE_SUFFIXES = (".witness.md", "-witness.md")
SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")
STAMP_TABLE = "witness_meta"


def _committed(vault: Path, data_dir: str) -> list[str]:
    out = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(vault), "ls-files", "-z", "--", data_dir],
        capture_output=True, check=True).stdout
    return [p.decode() for p in out.split(b"\0") if p]


def has_capture_stamp(path: Path) -> bool:
    """True when the SQLite file at `path` holds a `witness_meta` table (any schema)."""
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
    except sqlite3.Error:
        return False
    try:
        row = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                          (STAMP_TABLE,)).fetchone()
        return row is not None
    except sqlite3.Error:
        return False
    finally:
        con.close()


def _note_stem(name: str) -> str | None:
    for suf in NOTE_SUFFIXES:
        if name.endswith(suf):
            return name[: -len(suf)]
    return None


def _names_of(artifact: str) -> set[str]:
    """Every spelling of `artifact` an unprefixed note's stem may use."""
    bare = DATE_ID_RE.sub("", artifact)
    out = {artifact, bare}
    for n in (artifact, bare):
        root, ext = os.path.splitext(n)
        if ext:
            out.add(root)
    return out


def _plain_stem(note: str) -> str | None:
    """A plain `.md`'s name minus its extension and its `<date>.<id>-` prefix, or None.

    None is the same guard doing double duty: a note that never carried the artifact's
    family prefix cannot document it, so it needs no affinity test run against it (#4943).
    """
    m = DATE_ID_RE.match(note)
    if not m:
        return None
    return note[len(m.group(0)):-len(".md")]


def _front_matter(text: str) -> str:
    """The body of a note's front-matter fence, or '' when it has none.

    A fence scan, deliberately, not a YAML parse: the arm asks only whether the block NAMES
    a path, and one malformed note must not stop every artifact in that directory from
    clearing. An unterminated fence is not front matter, and a note whose first line is a
    heading — `2026-10-14.2691-lloyd-automod-promotions.md`, the pair #4943 pins — has none.
    """
    if not text.startswith("---"):
        return ""
    lines = text.splitlines()[1:]
    for i, line in enumerate(lines):
        if line.strip() in ("---", "..."):
            return "\n".join(lines[:i])
    return ""


def _front_matter_names(note_dir: Path | None, note: str, artifact: str) -> bool:
    """True when the note's front matter names `artifact` — under ANY key, which is the point.

    A whitelist would flag a note that says in its own header which file it documents:
    #4943's triage counted the keys that name a `backlog/data` path as `artifact` on 41
    notes, `witness_of` on 3, `labels_file` on 2, and one each under `witnesses`,
    `reference`, `extract`, `companion` and `adjudicates` — and
    `2026-11-22.4483-lloyd-automod-promotions.md` names the gate.json beside it under
    `companion:`. `extracted_from:` is inert here as it should be: it carries the
    outside-vault origin (`~/.local/state/lloyd-automod/promotions.jsonl`), never a sibling.

    Matched on the artifact's FILE NAME, so both spellings the live values use clear: the
    vault-relative path (`backlog/data/<name>`, the common one) and the bare `<name>`
    (`artifact: 2026-11-07.4150-lloyd-data-usage.jsonl`).

    Bytes come from the worktree, exactly as `has_capture_stamp()` reads the store it is
    grading: `git ls-files` put the note in the list, so the bytes on disk are its committed
    ones unless a later edit is uncommitted — and an uncommitted note that would clear more
    is the publisher's own edit to make.
    """
    if note_dir is None:
        return False
    try:
        text = (note_dir / note).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return artifact in _front_matter(text)


def has_sibling_note(artifact: str, notes: list[str],
                     note_dir: Path | None = None) -> bool:
    """True if a committed `.md` in the artifact's own directory documents it.

    Two arms. The family arm was widened by #4874 and narrowed back by #4943, which executed
    #4874's own owed ruling; `note_dir` is what that narrowing needs to read front matter,
    and with it None the front-matter condition is simply inert:

    * family arm — the note shares the artifact's `<date>.<id>-` prefix, and then it depends
      on what kind of note it is. A WITNESS-suffixed one clears every sibling under that
      prefix: it documents the run, and #4682 publishes a run's extracts under the run's own
      stem, so its `-gate.json` and its `-gate-attempt2-tests-rung.json` are the same
      bytes' provenance (#4874's convention; whether those 7 clears tighten too is owed to
      #4943's pass, not decided here). A PLAIN `.md` must additionally NAME the artifact —
      as its own stem minus the prefix, or in its front matter under any key — because
      #4874 measured 3 of the 47 rows it cleared as prefix-only, where the note documented a
      DIFFERENT extract of the same item and the artifact's provenance read as documented
      while nothing said anything about it. An artifact never clears another artifact, hence
      the `.md` guard: a committed `-wal`/`-journal` sidecar shares the prefix and is not
      documentation.
    * stem arm — a witness note whose stem IS the artifact's name, with or without the
      dated prefix (`usage.db.witness.md` for `….usage.db`). `NOTE_SUFFIXES` stays the
      witness-suffix family; neither the widening nor the narrowing touched it.
    """
    m = DATE_ID_RE.match(artifact)
    prefix = f"{m.group(1)}-" if m else None
    for note in notes:
        if not note.endswith(".md"):
            continue
        stem = _note_stem(note)
        if stem is not None:
            if stem in _names_of(artifact):
                return True
            if prefix is not None and note.startswith(prefix):
                return True
            continue
        if prefix is None or not note.startswith(prefix):
            continue
        if _plain_stem(note) in _names_of(artifact):
            return True
        if _front_matter_names(note_dir, note, artifact):
            return True
    return False


def report(vault: Path, data_dir: str = DATA_DIR) -> dict:
    vault = Path(vault)
    committed = _committed(vault, data_dir)
    by_dir: dict[str, list[str]] = {}
    for rel in committed:
        d, _, base = rel.rpartition("/")
        by_dir.setdefault(d, []).append(base)
    stores, text, dated = [], [], 0
    for d, names in sorted(by_dir.items()):
        # Every committed `.md`, not just the witness-suffixed ones: filtered to the
        # witness family here, the family arm inside `has_sibling_note()` never sees a
        # plain `.md`, however well its name matches (#4874). Artifacts are dated
        # NON-`.md` below, so a note can never be counted as one.
        notes = [n for n in names if n.endswith(".md")]
        for name in sorted(names):
            if not DATED_RE.match(name) or name.endswith(".md"):
                continue
            dated += 1
            rel = f"{d}/{name}" if d else name
            if has_sibling_note(name, notes, vault / d):
                continue
            if name.endswith(STORE_EXTS):
                if not has_capture_stamp(vault / rel):
                    stores.append(rel)
            else:
                text.append(rel)
    tracked = set(committed)
    sidecars = []
    for d in sorted(by_dir):
        try:
            listing = os.listdir(vault / d)
        except OSError:
            continue
        for name in sorted(listing):
            for suf in SIDECAR_SUFFIXES:
                primary = f"{d}/{name[: -len(suf)]}"
                if name.endswith(suf) and primary in tracked and primary.endswith(STORE_EXTS):
                    sidecars.append(f"{d}/{name}")
                    break
    return {"dated": dated, "unstamped_stores": stores, "unstamped_text": text,
            "sidecars": sidecars, "sidecars_indexed": sorted(set(sidecars) & tracked)}


def render(r: dict) -> str:
    lines = [f"{r['dated']} dated non-.md artifacts committed under {DATA_DIR}.",
             f"{len(r['unstamped_stores'])} dated SQLite stores declare no capture instant "
             f"(no `{STAMP_TABLE}` table, no sibling witness note):"]
    lines += [f"  {p}" for p in r["unstamped_stores"]]
    lines.append(f"{len(r['unstamped_text'])} dated text artifacts have no sibling witness "
                 f"note (text has no in-artifact stamp convention):")
    lines += [f"  {p}" for p in r["unstamped_text"]]
    lines.append(f"{len(r['sidecars'])} SQLite sidecars beside tracked stores (directory "
                 f"scan; {len(r['sidecars_indexed'])} indexed):")
    lines += [f"  {p}" for p in r["sidecars"]]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--vault", default=None, help="vault root (default: app.paths.VAULT_ROOT)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if a.vault is None:
        from app import paths
        a.vault = str(paths.VAULT_ROOT)
    r = report(Path(a.vault))
    print(json.dumps(r, indent=2) if a.json else render(r))
    return 0


if __name__ == "__main__":
    sys.exit(main())
