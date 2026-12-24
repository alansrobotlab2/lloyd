#!/usr/bin/env python3
"""Coverage of the loaded-memory rationale ledger (#1488), and its retire step (#1996).

`status` is read-only. `retire` is the one writer here, and it writes only the
ledgers and their archive — never a loaded file.

`lloyd/USER.md` and the `lloyd/MEMORY.md` index are loaded into every prompt
and sit at a fixed byte ceiling (`prompt_surface`). The proposal in
`scripts/maintenance/vault-user-md-rationale-curation.patch` gives every loaded
line a ledger row — why it is loaded, where it came from, and the checkable
condition that would make it false — in a topic file the prompt never loads
(`lloyd/memory/user-md-ledger.md`, `lloyd/memory/memory-md-ledger.md`), so the
nightly curator can make headroom by retiring the lines whose reason no longer
holds instead of refusing the next addition.

This script is the deterministic half the curator runs first. `status` reads,
never writes — the loaded files are written only through the memory tools and
`Edit`, which enforce the ceiling — and answers three questions:

* which loaded lines have no ledger row (backfill owed);
* which loaded lines have an anchor that NO row can carry (reported apart,
  because they are not curator backlog — writing more rows changes nothing);
* which ledger rows name no line that is still loaded (an orphan: the line was
  edited or removed without its row following);
* how far the file is from its ceiling, and which rows are the stalest checked.

A row is one bullet whose first field is the line's anchor, the first
`ANCHOR_CHARS` characters of the entry text after the bullet marker. The field
runs to the first `FIELD_SEP`, the delimiter every later field already uses, and
is written unwrapped:

    - anchor: **Scope**: agent memory, knowledge and research notes go in | why: … | origin: … | retire_when: … | check: `…` | checked: 2026-09-25

The same row may instead carry its later fields on indented continuation lines —
the shape `memory_add` writes into a topic file, and 4 of `memory-md-ledger.md`'s
87 rows hold it:

    - anchor: **A truncated listing is not an inven
      why: …
      check: `…`
      checked: 2026-10-25 (row written at index-line creation)

`ledger_rows` reads the stamp off either shape, and off a code-span-wrapped one
(`checked: `2026-11-01 12:49Z PASS (1) — …``), but never past the next bullet, so
one row cannot inherit its successor's stamp (#3674).

The delimiter is not a backtick, and #1730 is why: an anchor is the entry's own
prose, which in these two files is full of code spans, so a backtick-delimited
capture silently truncated every anchor that crossed one — 19 of the 54 loaded
`USER.md` lines and 24 of the 85 `MEMORY.md` lines — and a row written in good
faith from `anchor_of()`'s output came back shorter than it went in and read as
a permanent orphan. Two shapes still cannot be written, so `status` counts them
as `unrepresentable` rather than as lines awaiting a row: an anchor containing
the delimiter, and one that opens AND closes on a backtick, which is
indistinguishable from the legacy backtick-wrapped row form that
`_anchor_field` still unwraps.

    python3 scripts/memory/memory_ledger.py status            # both files
    python3 scripts/memory/memory_ledger.py status --json

**The retire step (#1996): the ledger is bounded by lifecycle, and this step makes
no room.** A ledger lives in the topic directory, but since #2212 it is not measured
by the topic ceiling every other file there gets: `app/memory_ceiling.ledger_ceiling`
derives its bound as `LEDGER_MULTIPLIER` times the ceiling of the file it audits
(at time of writing 5 x MEMORY.md's 25,600 B for `memory-md-ledger`, and 5 x
USER.md's 16,384 B for `user-md-ledger`; `LEDGER_MULTIPLIER` is the number of record —
it moved 3 x to 4 x on 2026-10-19 and 4 x to 5 x on 2026-12-05), because a row is
written per loaded line and the old shared bound would have stopped the audit with
lines still uncovered. Its only bound is still `memory_add`'s `topic_size_error`
refusal — now a message that names that derived bound and says not to split the
file. `retire` moves a row out of the live
ledger into an archive under `lloyd/reviews/` — outside the topic directory, so
the archive is not ceiling-checked and `LEDGERS` cannot read it — when, and only
when, that row's anchor no longer joins any line in the loaded file: the line was
retired, relocated or rewritten, and the row is an orphan that covers nothing.
That is the one retirement that needs no judgement. Deciding that a row's
`retire_when` has happened means running its `check` and is the curator's call
(step-2a-ter-curation §2-§3), which deletes the row by hand when it retires the
line; what it leaves behind is what this step sweeps.

    python3 scripts/memory/memory_ledger.py retire            # both ledgers
    python3 scripts/memory/memory_ledger.py retire --dry-run  # print, move nothing

What `retire` is NOT, and must never become: a way to make room. #1881's rule is
"never make room" — do not shorten anchors, drop fields, rewrite the ledger
shorter or open a second live ledger to fit another row — and it stands. `retire`
takes no size, no target and no "until it fits" flag; it is never called from a
write path; a row whose line is still loaded is never moved however full the
ledger is; and a ledger write that would cross the ceiling is still refused while
archivable rows sit in the file. Do not add such a flag later. `LEDGERS` keeps
exactly one live file per loaded file.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from app.memory_ceiling import (  # noqa: E402
    HEADROOM_WARNING_TIGHTNESS, index_bounds_apply, tight_limit)
from app.data_root import vault_root

#: Below the file's TIGHT limit (`app.memory_ceiling.tight_limit` — 80% of its
#: ceiling for MEMORY.md, the line `validate_memory_index.py --mode full` holds the
#: index to) the curator runs, so it acts while there is still room to write: one
#: KiB of headroom (#1895 moved the trigger down from the full ceiling, which sat
#: 4,096 B past the line the index is already red over — live `status` printed no
#: marker for a 19,918 B MEMORY.md with 562 B left before the next append trips
#: the validator). Every file that printed CURATE under the old trigger still
#: prints it: this only widens who is asked.
HEADROOM_BYTES = 1024

LEDGERS = {"USER.md": "user-md-ledger.md", "MEMORY.md": "memory-md-ledger.md"}

# #3729: the anchor rule (`ANCHOR_CHARS`, `FIELD_SEP`, `norm`, `anchor_of`,
# `representable`) and the entry population (`loaded_entries`) are OWNED by
# `app/ledger_anchor.py`, which BOTH this report and the write-path guard
# (`app/memory_ceiling.memory_write_error`) import, so neither can hold a copy the
# other disagrees with. They lived here while `status` was their only reader, and
# that is the arrangement that let an unretirable line ship on 2026-11-02. The
# row-WRITING half of the rule (`_anchor_field`, `_ROW`, `_CONT`, `ledger_rows`)
# stays, because writing and reading rows is this command's job.
from app.ledger_anchor import anchor_of, loaded_entries, norm as _norm, \
    representable  # noqa: E402
from app.ledger_anchor import ANCHOR_CHARS, FIELD_SEP  # noqa: E402  (see __all__ below)

#: What this module exposes to the code that loads it BY PATH. A script run as a command
#: has no public surface, but `scripts/util/ledger_strand_findings.py` loads it with
#: `spec_from_file_location` in BOTH vault commit doors, and 14 nodes in
#: `tests/test_memory_ledger.py` plus the orphan node in
#: `tests/test_memory_index_ledger_orphans.py` reach in for `anchor_of`, `loaded_entries`,
#: `ANCHOR_CHARS` and `FIELD_SEP` through that loaded object. Dropping the last two because
#: pyflakes called them unused turned those nodes red with `AttributeError` in the gate's
#: `tests` rung, so the surface is declared here: pyflakes reads `__all__` as a use, which
#: is the honest statement — the names are used, just not by this file's own code.
__all__ = ["ANCHOR_CHARS", "FIELD_SEP", "anchor_of", "loaded_entries", "representable"]

# `memory_add` writes `- [project] (YYYY-MM-DD) <entry>`, so the type tag and
# date stamp it prepends are optional in front of `anchor:`.
_ROW = re.compile(r"^\s*-\s+(?:\[[a-z]+\]\s+)?(?:\(\d{4}-\d{2}-\d{2}\)\s+)?"
                  r"anchor:\s*(?P<field>[^|]*)(?:\s*\|\s*(?P<rest>.*))?$")
# A stamp may be wrapped in a code span: the two 2026-11-01 rows in
# `lloyd/memory/memory-md-ledger.md` write ``checked: `2026-11-01 12:49Z PASS (1) — …````,
# and a date a reader cannot see is the same defect as a date that was never
# written — the row reads as never-checked (#3674). Only the OPENING backtick is
# optional: what the span wraps is free prose, so nothing can be anchored on its end.
_CHECKED = re.compile(r"checked:\s*`?(\d{4}-\d{2}-\d{2})")
#: A row's continuation line: indented content under a `- ` bullet. The ledgers hold
#: two row shapes — every field pipe-separated on the anchor line, and `why:` /
#: `origin:` / `retire_when:` / `check:` / `checked:` each on its own indented line
#: below it, which is how `memory_add`'s topic-file habit reached a ledger (#3674).
_CONT = re.compile(r"^[ \t]+\S")





def _anchor_field(field: str) -> str:
    """The anchor a row's `anchor:` field carries.

    Rows written before #1730 wrapped the anchor in backticks, so one pair of
    wrapping backticks is stripped to keep those rows covering their line. The
    strip is greedy on purpose: for an anchor that ends on a code-span backtick
    the old wrapper's closing backtick WAS the anchor's own last character, and
    a non-greedy strip would take that character away as well.
    """
    f = field.strip()
    if len(f) >= 2 and f.startswith("`") and f.endswith("`"):
        return f[1:-1]
    return f




# `loaded_entries`, `anchor_of` and `representable` come from the import above:
# the guard, this report and both vault commit doors count one population with
# one predicate.


def ledger_rows(text: str) -> list[dict]:
    """Every row in a ledger, with the `checked:` stamp each one carries.

    A row is its `- ` bullet PLUS that bullet's indented continuation lines, and
    the stamp is searched across the whole of it. It is not a one-line rule: 4 of
    `lloyd/memory/memory-md-ledger.md`'s 87 rows keep `checked:` on its own
    indented line beneath the anchor — measured 2026-11-01, stamps at `:83`, `:89`
    and `:109`, and the row opening at `:99` has none. Reading the anchor line
    alone made all four
    parse as never-checked, and `status` sorts `stalest_checked` on
    `r["checked"] or ""` — so `None` sorted FIRST and the freshest rows in the
    corpus were published as the stalest, spending the curator's pruning pass
    (#47 §4) on exactly the rows checked most recently (#3674).

    The bullet ends at the first line that is neither indented nor a row of its
    own, so a row never inherits a successor's stamp. That boundary is the live
    defect's other half: the stamp for the row opening at `:99` was stranded one
    bullet down at `:110` by an Edit anchored above the wrong row's stamp, and a
    reader that ran past the next `- ` would credit `:99` with a witness it never
    ran while `:110`'s own row kept a stamp belonging to someone else.

    The search starts after the `anchor:` field, never inside it: an anchor is a
    loaded line's own first 60 characters, so prose quoted there is not this
    row's stamp. Within that body the anchor line's pipe-separated fields come
    first, which is what makes the two shapes report one date for the same row.
    """
    lines = text.splitlines()
    n = len(lines)
    rows, i = [], 0
    while i < n:
        m = _ROW.match(lines[i])
        if m is None:
            i += 1
            continue
        j = i + 1
        # Continuation lines only: a blank, a heading, the next top-level bullet,
        # or a nested row line all end this row's bullet.
        while j < n and _CONT.match(lines[j]) and not _ROW.match(lines[j]):
            j += 1
        body = "\n".join([m.group("rest") or "", *lines[i + 1:j]])
        c = _CHECKED.search(body)
        rows.append({"anchor": _norm(_anchor_field(m.group("field"))),
                     "checked": c.group(1) if c else None})
        i = j
    return rows


def status(memories_dir: Path) -> dict:
    from app.prompt_surface import memory_ceiling
    # `tight_limit` is one definition, three readers; `app/memory_ceiling.py` enforces
    # its tight bounds on `INDEX_MEMORY_FILE` alone — `enforced_write_bound` says which.
    report = {}
    for name, ledger_name in LEDGERS.items():
        path = memories_dir / name
        if not path.exists():
            report[name] = {"missing": True}
            continue
        text = path.read_text(encoding="utf-8")
        size = len(text.encode("utf-8"))
        ceiling = memory_ceiling(name)
        entries = [anchor_of(e) for e in loaded_entries(text)]
        lpath = memories_dir / "memory" / ledger_name
        rows = ledger_rows(lpath.read_text(encoding="utf-8")) if lpath.exists() else []
        have = {r["anchor"] for r in rows}
        live = set(entries)
        # A line whose anchor no row can carry is not backfill owed: keeping it
        # out of `without_row` is what stops the curator's bounded work being
        # spent re-attempting a row that would orphan the moment it landed.
        unrepresentable = [a for a in entries if not representable(a)]
        unreachable = set(unrepresentable)
        unchecked = sorted((r for r in rows if r["anchor"] in live),
                           key=lambda r: r["checked"] or "")
        limit = tight_limit(name)
        # Which bound `memory_write_error` would refuse this file's next growth by,
        # read from the predicate that guard itself branches on (#3629). Both loaded
        # files print a tight limit and both print CURATE off the same arithmetic; for
        # a profile the limit is a curation trigger and the ceiling is the refusal.
        tight_enforced = index_bounds_apply(name)
        report[name] = {
            "bytes": size, "ceiling": ceiling, "tight_limit": limit,
            "tight_enforced": tight_enforced,
            "enforced_write_bound": (f"tight limit {limit}" if tight_enforced
                                     else f"ceiling {ceiling}"),
            "headroom": None if ceiling is None else ceiling - size,
            "curate": limit is not None and size > limit - HEADROOM_BYTES,
            "entries": len(entries), "ledger": str(lpath), "rows": len(rows),
            "without_row": [a for a in entries if a not in have and a not in unreachable],
            "unrepresentable": unrepresentable,
            "orphan_rows": sorted(have - live),
            "stalest_checked": [r["anchor"] for r in unchecked[:10]],
            "duplicate_anchors": sorted({a for a in entries if entries.count(a) > 1}),
        }
    report[LEDGERS_KEY] = ledger_room(memories_dir)
    return report


#: The key under which `status` reports the ledgers' own room (#4775). One name, because
#: the print loop and `retire`'s orphan tally both have to know which entry of the report
#: is not a loaded file — and a caller that iterates `status()` must skip it.
LEDGERS_KEY = "ledgers"

#: The marker `status` appends to a ledger line whose free bytes are under the larger
#: of one mean row and `HEADROOM_WARNING_TIGHTNESS` of its derived bound — see
#: `ledger_room`, which owns the trigger. Advisory, like `CURATE`: it never changes the
#: exit code, because a report that fails over its own size would fail the job that
#: reads it to decide what to free.
LEDGER_MARKER = "-> RETIRE ROWS"

#: Why the marker names retirement and nothing else. `memory_ceiling`'s own refusal
#: message forbids splitting a live ledger, because `status()` here reads exactly one
#: ledger per loaded file: rows written to a second live file would be invisible to
#: `orphan rows` and to `curate:` while both kept asking for them. So the only route
#: the marker can honestly point at is fewer rows in THIS file.
#: #5221: this constant used to close by ordering the reader to run
#: `memory_ledger.py retire` to free the bytes — and that command cannot free a byte by
#: this route.
#: `retire`'s #2415 gate and its move loop read exactly the orphan set `status`
#: publishes as `orphan_rows`: a ledger WITH an orphan gets the refusal (`refused, N
#: orphan row(s) undispositioned`) and moves nothing, and a ledger WITHOUT one reaches
#: the loop with nothing to move (`0 row(s) would archive`). Both states were measured
#: on the live register the day this was filed, and the writer that obeyed the hint did
#: nothing and stayed starved. So the frame now states the command's rule and hands the
#: count to `ledger_marker_why`, which prints which of the two states the reader is in;
#: the actuator in both endings is the curator pass, because that is the only one this
#: file has. No byte figure is written here — the bound is derived, and retuning the
#: multiplier that produces it must not make this sentence wrong.
LEDGER_MARKER_WHY = (
    "  the next row write here is refused by the ledger's own ceiling;"
    " `memory_ledger.py retire` archives only rows whose loaded index line is gone:")

#: The two endings, chosen from the orphan count `status` already computed for this
#: ledger's own loaded file. Zero orphans means `retire` has no row to move at all; a
#: positive count means the rows it would move are the ones #2415 withholds until each
#: is dispositioned. Neither ending repeats the withheld imperative, because that is the
#: defect: an order the named command cannot carry out.
LEDGER_MARKER_WHY_NONE = (
    " {n} of {rows} rows qualify, so it would archive nothing here — free it with a"
    " curator pass that rules each row's `retire_when:`")

LEDGER_MARKER_WHY_WITHHELD = (
    " {n} of {rows} rows qualify and are withheld until each is dispositioned (#2415)"
    " — free it with a curator pass that rules each row's `retire_when:`")


def ledger_marker_why(orphan_rows: int, rows: int) -> str:
    """The fired hint, carrying the eligibility figure `status` has already measured.

    `orphan_rows` is the loaded file's own `orphan_rows` count from the same report and
    `rows` is this ledger's own row count, so the printed line says what `retire` would
    ACTUALLY do with the rows on disk instead of ordering a move it can never make.
    Nothing here calls `retire`: it calls `status`, and `status` prints this line, so a
    hint that asked `retire` for the figure would recurse. The figure is `status`'s own
    measurement, which is also what keeps the hint and the #2415 gate reading one
    number rather than two.
    """
    ending = (LEDGER_MARKER_WHY_WITHHELD if orphan_rows
              else LEDGER_MARKER_WHY_NONE)
    # Each ending already opens with the space that separates it from the frame.
    return f"{LEDGER_MARKER_WHY.strip()}{ending.format(n=orphan_rows, rows=rows)}"


def ledger_room(memories_dir: Path) -> list[dict]:
    """Every ledger's OWN bytes against its OWN derived bound, size first.

    The instrument #4775 asks for. `status` measured only the loaded files, and the
    ledger is the file the write guard refuses: `memory_ceiling.topic_size_error`
    refuses a row write into a ledger over `topic_ceiling(stem)` — 4 x MEMORY.md's own
    ceiling, derived by #2212 — while nothing in the report said how close that file
    was, so the first notice was the refusal inside whatever job needed the write.
    `memory_write_warning` cannot cover it either: its own docstring says "Topic files
    and every other path answer None".

    The threshold is the LARGER of two legs, and neither is a byte literal. The ratio
    leg is `int(bound * (1 - HEADROOM_WARNING_TIGHTNESS))` — the same tightness
    `memory_ceiling.headroom_warning` starts using for a loaded file, applied to the
    bound `topic_ceiling` derives for this stem, so both notices move together if that
    dial is ever retuned. The floor leg is the ledger's own mean row (its bytes / its
    row count, from the same read), which #4775 shipped as the whole trigger and which
    this keeps as the lower bound: rows run 700-1,400 B, so on a bound derived at
    4 x MEMORY.md's ceiling one mean row is ~1 % of the file — a warning that arrived
    the same night the write guard started refusing. On 2026-11-25→26 the live
    `memory-md-ledger` grew five mean rows' worth of bytes between two commits, which
    is why the ratio leg exists: at 10 % of the bound the marker buys several nights of
    runway instead of one row. The floor still matters on the other shape — a ledger of
    a few very large rows has a mean row above the rung, and there the mean row warns
    first. A ledger with no rows has no mean, so it is never tight.

    `memories_dir` is the directory `status` was given, and the ledgers live one level
    under it in `memory/` — the same join `status` (:244) and `retire` (:459) use, so
    the two can never point at different files. `MEMORY_LEDGERS` is {stem: loaded
    file}, and the stem keys both lookups: the file is `<stem>.md`, the bound is
    `topic_ceiling(stem)`.
    """
    out: list[dict] = []
    from app import memory_ceiling as mc
    for stem, loaded in mc.MEMORY_LEDGERS.items():
        path = memories_dir / "memory" / f"{stem}.md"
        bound = mc.topic_ceiling(stem)
        if not path.exists():
            # A ledger that does not exist yet has no size to run out. Reported as
            # `missing` so a caller can tell that from a measurement, and never as a
            # zero-byte file with all its bound free.
            out.append({"ledger": stem, "loaded_file": loaded, "bound": bound,
                        "bytes": None, "headroom": None, "rows": 0,
                        "mean_row": None, "missing": True, "tight": False})
            continue
        text = path.read_text(encoding="utf-8")
        size = len(text.encode("utf-8"))
        rows = len(ledger_rows(text))
        mean_row = round(size / rows) if rows else None
        headroom = bound - size
        # The ratio leg: `HEADROOM_WARNING_TIGHTNESS` of THIS stem's derived bound — the
        # same dial `memory_ceiling.headroom_warning` uses for a loaded file, so one edit
        # retunes both notices. Derived off `bound` and not off
        # `tight_limit(stem, HEADROOM_WARNING_TIGHTNESS)`: that helper answers None for a
        # name that is not loaded, and a ledger stem is not in `MEMORY_CEILINGS`, so
        # routing it there would leave this marker permanently dark. The comparison is
        # strict, so a ledger sitting exactly on the rung is not called tight yet.
        rung = int(bound * (1 - HEADROOM_WARNING_TIGHTNESS))
        out.append({"ledger": stem, "loaded_file": loaded, "bound": bound,
                    "bytes": size, "headroom": headroom, "rows": rows,
                    "mean_row": mean_row, "missing": False,
                    "tight": (mean_row is not None
                              and headroom < max(mean_row, rung))})
    return out


#: Where retired rows go: beside the curator's other archives (§3 of the curation
#: step), outside `lloyd/memory/` so the topic ceiling does not apply to it and
#: nothing in `LEDGERS` reads it back.
ARCHIVE_SUBDIR = "reviews"


def archive_path(memories_dir: Path, ledger_name: str) -> Path:
    return memories_dir / ARCHIVE_SUBDIR / f"{Path(ledger_name).stem}-archive.md"


#: The archive is a vault file like the ones beside it: the vault-wide OKF gate
#: `scripts/vault/validate_okf.py` scans `lloyd/reviews/` (its `EXCLUDE_PATHS`
#: names `backlog/data/`, `lloyd/memory/` and `plans/` and nothing else), matches
#: `STRICT_FM_RE` at byte 0, and files a `VIOLATIONS` line and exit 1 against any
#: file with no `---` block to parse. #2425 is the round that got here: this route
#: emitted a bare `# <stem> — retired rows` heading, the copy #2415's curator made
#: of that shape turned the whole-vault gate red (`scanned 6945 / VIOLATIONS : 1`),
#: and a permanently red gate is the state in which the next, unrelated violation
#: is unreadable — the mode that let four referential-integrity reports sit red
#: unwatched 2026-10-04→07. The keys and values below are the ones the gate's
#: already-fenced siblings in that directory carry.
ARCHIVE_TYPE = "note"
ARCHIVE_TAGS = ["archive", "memory-ledger", "retired-rows"]


def archive_head(memories_dir: Path, loaded_name: str, ledger_name: str,
                 stamp: str) -> str:
    """The header `retire` gives a NEWLY CREATED archive: front matter, then title.

    The `---` block exists for one reader: the OKF gate matches `STRICT_FM_RE`
    (`scripts/vault/validate_okf.py`) at offset 0, `yaml.safe_load`s what is
    between the fences, and reports a violation for an absent block, a parse
    failure and an empty `type`. So the shape is built against that regex rather
    than against prose taste, and `tests/test_memory_ledger.py` cross-checks these
    bytes against the gate's own `STRICT_FM_RE` — writer and gate cannot then
    disagree about what a fence is. `timestamp` is quoted because PyYAML resolves
    a bare `2026-10-08` to a `date`, which makes any later reader that serialises
    the block raise `TypeError`.

    `segment` is the vault segment the file sits in, and `archive_path` puts it at
    `<memories_dir>/reviews/`, so the segment is `memories_dir`'s own name: the
    live call passes `~/obsidian/lloyd`, the directory `USER.md` and `MEMORY.md`
    live in, which is the `segment: lloyd` every sibling declares.
    """
    return "\n".join([
        "---",
        f"type: {ARCHIVE_TYPE}",
        f"segment: {Path(memories_dir).resolve().name}",
        f"tags: [{', '.join(ARCHIVE_TAGS)}]",
        f"timestamp: '{stamp}'",
        "---",
        f"# {Path(ledger_name).stem} — retired rows",
        "",
        f"Rows `scripts/memory/memory_ledger.py retire` moved out of "
        f"`lloyd/memory/{ledger_name}` because the line they anchored is no "
        f"longer in `lloyd/{loaded_name}`. Verbatim; nothing reads this file "
        f"back.",
        "",
    ])


def retire(memories_dir: Path, *, dry_run: bool = False, force: bool = False,
           today: str | None = None) -> dict:
    """Move orphan rows out of each live ledger into its archive.

    A row is eligible only when its anchor joins no line in the loaded file. A row
    whose line is still loaded is kept, byte for byte, whatever the ledger's size.
    Lines of the ledger that are not rows (the heading, blank lines, notes) are
    never touched. The archive is appended to BEFORE the ledger is rewritten, so a
    crash between the two leaves a row in both places rather than in neither. A
    file that does not exist yet is created with `archive_head`'s `---` front
    matter so the OKF gate that scans `lloyd/reviews/` accepts it; a file that
    exists is appended to and gets no header at all.

    #2415's disposition-before-retire rule, mechanical since #2540: a ledger with an
    undispositioned orphan row is not retired at all. The rule lived only in §5 of
    the curator skill as a sentence the run had to remember, and the row this command
    clears without remembering it is the row that documented a line nobody can
    relocate. `status` has always been able to count those rows; nothing between it
    and the archive ever asked. The count comes from `status()` itself and not from
    anchor arithmetic repeated here, because a guard that re-derives what it gates on
    and a report that publishes it are two measurements, and two measurements drift
    while each stays green on its own.

    What the guard reads is the orphan COUNT and nothing else. No byte count, no
    ceiling, no "until it fits" condition joins that `if` — #1881 forbids this route
    making room, and the module docstring forbids the flag. §5's 24,576 B figure is
    prose telling a curator WHEN to run this command; making it a condition here
    would be that banned flag wearing a guard's clothes.

    `force=True` performs the move the refusal withheld, and how many rows it moved is
    reported so an override is never silent. It is the route for a run that has read
    every orphan row and decided the archive beats hand disposition — §5's judgement,
    made visible rather than made the default.

    Returns `{loaded file: {"moved": [anchor…], "kept": n, "archive": path,
    "refused": orphan anchors withheld, "forced": rows moved under override}}`.
    `refused` counts distinct orphan ANCHORS, which is what `status` counts; `moved`
    and `forced` count ROWS, so a ledger holding two rows of one orphan anchor
    refuses on 1 and moves 2.
    """
    from datetime import date
    stamp = today or date.today().isoformat()
    # One measurement for the guard and for the report: `status`'s own orphan set.
    # `status` also publishes the ledger-room list under LEDGERS_KEY, which is not a
    # loaded-file record: skipping it here is what keeps `retire` reading a report whose
    # shape #4775 changed.
    orphan_counts = {name: len(rec.get("orphan_rows") or [])
                     for name, rec in status(memories_dir).items()
                     if name != LEDGERS_KEY}
    report = {}
    for name, ledger_name in LEDGERS.items():
        loaded, lpath = memories_dir / name, memories_dir / "memory" / ledger_name
        if not loaded.exists() or not lpath.exists():
            # No loaded file means no line can be shown to be gone: retire nothing.
            report[name] = {"moved": [], "kept": 0, "archive": None,
                            "skipped": "no loaded file" if not loaded.exists() else "no ledger"}
            continue
        orphans = orphan_counts.get(name, 0)
        if orphans and not force:
            # Nothing on this path opens a file, so a refused ledger cannot leave an
            # archive behind — the shape §5b's ledger section depends on.
            report[name] = {"moved": [], "kept": 0, "archive": None,
                            "ledger": str(lpath), "dry_run": dry_run,
                            "refused": orphans, "forced": 0}
            continue
        live = {anchor_of(e) for e in loaded_entries(loaded.read_text(encoding="utf-8"))}
        text = lpath.read_text(encoding="utf-8")
        keep_lines, moved_lines, moved, kept = [], [], [], 0
        for line in text.splitlines(keepends=True):
            m = _ROW.match(line.rstrip("\n"))
            if m is None:
                keep_lines.append(line)
                continue
            anchor = _norm(_anchor_field(m.group("field")))
            if anchor in live:
                keep_lines.append(line)
                kept += 1
            else:
                moved_lines.append(line if line.endswith("\n") else line + "\n")
                moved.append(anchor)
        apath = archive_path(memories_dir, ledger_name)
        if moved and not dry_run:
            apath.parent.mkdir(parents=True, exist_ok=True)
            # Only a CREATION gets the header: an existing archive already has
            # exactly one `---` block, and writing the header again would strand a
            # second front-matter block mid-file, which the OKF gate flags too.
            head = ("" if apath.exists()
                    else archive_head(memories_dir, name, ledger_name, stamp))
            with apath.open("a", encoding="utf-8") as fh:
                fh.write(f"{head}\n## Retired {stamp}\n\n" + "".join(moved_lines))
            tmp = lpath.with_name(lpath.name + ".retire-tmp")
            tmp.write_text("".join(keep_lines), encoding="utf-8")
            tmp.replace(lpath)
        report[name] = {"moved": moved, "kept": kept, "archive": str(apath),
                        "ledger": str(lpath), "dry_run": dry_run,
                        "refused": 0, "forced": (len(moved) if force else 0)}
    return report


def _print_retire(rep: dict) -> None:
    for name, r in rep.items():
        if r.get("skipped"):
            print(f"{name}: nothing retired ({r['skipped']})")
            continue
        if r.get("refused"):
            # The wording is an interface: §5 of the curator skill quotes this line
            # and tests/test_memory_ledger.py pins it byte for byte. `row(s)` is the
            # plural this function already uses for its own tally, and the count is
            # `status`'s — distinct orphan anchors — not a row count re-derived here.
            print(f"{name}: refused, {r['refused']} orphan row(s) undispositioned "
                  f"(#2415) — disposition first, or --force")
            continue
        verb = "would archive" if r["dry_run"] else "archived"
        for anchor in r["moved"]:
            print(f"{name}: {verb} -> {r['archive']}: {anchor}")
        print(f"{name}: {len(r['moved'])} row(s) {verb}, {r['kept']} kept "
              f"(line still loaded)")
        if r.get("forced"):
            print(f"{name}: --force override: {r['forced']} orphan row(s) archived "
                  f"undispositioned (#2415) — every one owed a disposition")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    default_dir = str(vault_root() / "lloyd")
    s = sub.add_parser("status")
    s.add_argument("--memories-dir", default=default_dir)
    s.add_argument("--json", action="store_true")
    r = sub.add_parser("retire", help="archive ledger rows whose line is no longer "
                                      "loaded; never makes room for a new row")
    r.add_argument("--memories-dir", default=default_dir)
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--json", action="store_true")
    # Not `--yes`, not `--all`, and no size in sight: this flag overrides the #2415
    # disposition gate and nothing else. The count it moved is printed, so an
    # override is a reported act rather than a habit (`retire`'s docstring).
    r.add_argument("--force", action="store_true",
                   help="archive the orphan rows the #2415 refusal withheld, and "
                        "report how many; the disposition judgement stays yours")
    args = ap.parse_args(argv)
    if args.cmd == "retire":
        rep = retire(Path(args.memories_dir).expanduser(), dry_run=args.dry_run,
                     force=args.force)
        if args.json:
            print(json.dumps(rep, indent=1, ensure_ascii=False))
        else:
            _print_retire(rep)
        return 0
    rep = status(Path(args.memories_dir).expanduser())
    if args.json:
        print(json.dumps(rep, indent=1, ensure_ascii=False))
        return 0
    ledgers = rep.get(LEDGERS_KEY) or []
    for entry in ledgers:
        stem = entry["ledger"]
        if entry["missing"]:
            # Reported, not skipped: a ledger that is not there has no line to warn on,
            # and silence here would read as "measured, roomy".
            print(f"{stem}: missing (no ledger file for {entry['loaded_file']})")
            continue
        # One line per live ledger, beside the loaded-file lines and never instead of
        # them: those measure the index a curator curates, this measures the file the
        # write guard refuses, and #4775's complaint is that only the first was ever
        # measured. `bound` is `memory_ceiling.topic_ceiling`'s derived product, so the
        # number itself appears nowhere in this script.
        print(f"{stem}: {entry['bytes']} / {entry['bound']} B (headroom "
              f"{entry['headroom']}, bound is its derived ledger ceiling), "
              f"{entry['rows']} rows"
              + (f", one row is ~{entry['mean_row']} B"
                 if entry["mean_row"] is not None else ", no rows yet")
              + (f"  {LEDGER_MARKER}" if entry["tight"] else ""))
        if entry["tight"]:
            # The eligibility figure comes out of the report already in hand, not out of
            # `retire`: `rep[entry["loaded_file"]]["orphan_rows"]` is the same set
            # `retire` gates on and moves, and asking `retire` for it would recurse
            # through `status` (#5221). A loaded file with no record — reported missing
            # below — contributes zero rows, which is the honest figure for a register
            # that is not there.
            eligible = len((rep.get(entry["loaded_file"])
                            or {}).get("orphan_rows") or [])
            print(f"  {stem}: {ledger_marker_why(eligible, entry['rows'])}")
    for name, r in rep.items():
        if name == LEDGERS_KEY:
            continue
        if r.get("missing"):
            print(f"{name}: missing")
            continue
        # The bound the write guard enforces is printed beside the bound the CURATE
        # trigger is measured against, because for a profile the two differ — and a
        # reader given only the second has been reading its `CURATE` as a frozen file
        # (#3629). This wording is an interface: `tests/test_memory_ledger.py` pins both
        # clauses, and §2a-ter of the knowledge-write skill opens on the `-> CURATE`.
        bound = (f"tight limit {r['tight_limit']} enforced on growth"
                 if r["tight_enforced"] else
                 f"tight limit {r['tight_limit']} not enforced on writes; enforced "
                 f"write bound is its {r['ceiling']} B ceiling")
        print(f"{name}: {r['bytes']} / {r['ceiling']} B (headroom {r['headroom']}, "
              f"{bound}), "
              f"{r['entries']} entries, {r['rows']} ledger rows"
              + ("  -> CURATE" if r["curate"] else ""))
        print(f"  without a row: {len(r['without_row'])}; "
              f"unrepresentable: {len(r['unrepresentable'])}; "
              f"orphan rows: {len(r['orphan_rows'])}; duplicate anchors: {len(r['duplicate_anchors'])}")
        for a in r["without_row"][:10]:
            print(f"    no row: {a}")
        for a in r["unrepresentable"][:10]:
            print(f"    unrepresentable: {a}")
        for a in r["orphan_rows"][:10]:
            print(f"    orphan: {a}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
