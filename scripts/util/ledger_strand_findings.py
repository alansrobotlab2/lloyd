#!/usr/bin/env python3
"""Refuse a commit that removes a loaded index line and leaves its ledger row live.

`lloyd/MEMORY.md` and `lloyd/USER.md` are the loaded memory index: the prompt gets
their bullets verbatim, and `lloyd/memory/memory-md-ledger.md` /
`user-md-ledger.md` carry one row per bullet — the row holds the entry's full body,
its `why`, its `retire_when` and the command that re-checks it. The bullet is the
hook; the row is the record. Dream #47 (vault commit `085f714b`, 2026-10-29 11:17)
deduped seven loaded lines into `SOUL.md`/`USER.md` and its `--stat` names
`lloyd/MEMORY.md` and `lloyd/USER.md` and NEITHER ledger, which stranded seven
rows. A stranded row is a record whose hook is gone: the index no longer points at
it, so nothing can reach it, and it can never be re-checked or legitimately
retired again. #2415 is the item that established the disposition rule — re-anchor
the row at its surviving line, or archive it under `lloyd/reviews/` with a reason
naming the line that is gone — and #2212 is why the join is the shared anchor and
not a per-writer copy.

Why a CALL SITE and not prose. `scripts/memory/memory_ledger.py status` has printed
`orphan rows: 7` for a day, and `scripts/memory/validate_memory_index.py:112-124`
says its own counts are "REPORT-ONLY by decision, not by omission (#2415 owed
ruling 2)". That decision was correct and stands: a clause that turns a nonzero
whole-tree orphan count red fails every nightly while pre-existing rows sit
undispositioned, which is exactly what owed ruling 2 withheld. Landed `d13514fa`
(2026-10-08) printed the number three weeks before `085f714b` stranded seven rows,
so printing is proved insufficient. What was missing is a step that refuses the
DIFF — the guard/call-site end of the landed guard > template > prose
discriminator.

The check is therefore DIFF-RELATIVE and reads the INDEX, never the working tree and
never the whole-tree orphan count:

  * every path this commit actually changes (`git diff --cached --name-only`), so a
    commit that touches no loaded index line is never refused, whatever orphans the
    tree already carries — today's seven included;
  * for a changed loaded file, the entries at HEAD minus the entries in the index,
    which is the set of loaded lines THIS commit removes (a line whose text was
    reworded inside its 60-character anchor is in that set, because from the
    ledger's seat that row is exactly as stranded as a deleted one);
  * for each removed line, whether its row is still in the LEDGER'S INDEX COPY — so
    a commit that dispositions the row in the same staged diff is clean. That is the
    whole clause: the row must go, or move to `lloyd/reviews/<ledger>-archive.md`,
    in this commit, not "later".

#3729 adds the INVERSE, in this same module so both doors get it through the code they
already run: a commit that ADDS a loaded line whose anchor the row parser can never
carry. The strand check cannot see that class by construction — its join is removals, and
`_anchor_records` skips an anchor with no row as "an `unrepresentable` anchor" — and the
skipped shape is the one that can never be repaired later, because no row can ever be
written for it. Same diff-relative discipline, opposite direction: a line already at HEAD
is not this commit's finding, or the live `MEMORY.md`, which holds one such line today,
could never be committed again.

#3818 adds the third reading, REPORT-ONLY: `unrowed_additions` counts the loaded lines this
commit ADDS whose anchor IS representable but which no row covers — the shape the curator's
row-per-line loop leaves behind when it skips one (measured 2026-11-05: `memory_ledger.py
status` printed `MEMORY.md: 86 entries, 84 ledger rows -> without a row: 1`, and that line
reached disk through a commit door). It prints a count and the anchors and commits, because
#2415's owed ruling 2 withheld exactly this transition and #3543/#3539 leave the REQUIRE
question open: a door that blocked every line until its row existed would fail every
nightly while undispositioned rows sit in the backlog, which is the outcome that ruling
refused. Printing is what the ledger does with an unruled requirement; the two refusals
above are for the two shapes where a later commit cannot repair it.

#4753 adds the fourth reading, a REFUSAL, and it is the one reading that keys on the LEDGER:
a row this commit ADDS — or whose `anchor:` it re-points — to an anchor no line of the staged
index yields. The three readings above all read the INDEX (a line removed, a line added no row
can carry, a line added with no row); none of them reads a row's own `anchor:` field, and that
is the gap vault `f39224e4d` walked through on 2026-11-26. It added two rows carrying anchors
of 58 and 59 characters against `ANCHOR_CHARS` 60, so both were whole-tree orphans at arrival,
and the only thing that noticed was `memory_ledger.py status`, five days later, fixed by hand
in `6518222d5` (#4596). `unrowed_additions` already sees that exact mismatch from the other
side — it skips an added index line whose `anchor_of` is in the staged row set, and because the
mismatch is symmetric it would have printed both of those lines as "unrowed" and committed — so
this is the refusal counterpart of a detection that already exists, the same join inverted and
read from the row side.

Pre-flight over the corpus, replayed with this module's own parsers before landing: the 82 vault
commits that touched either ledger (120 commit-then-ledger reads) added or re-anchored 226 rows,
and 11 of those anchored to a string no index line yields — an 11/226 firing rate, `f39224e4d`
among them, and all eleven are STILL non-joins against today's live index, so every one of the
eleven is the defect and none is a line that merely arrived in a later commit. Zero offenders
stand at HEAD today (`memory_ledger.py status` prints `orphan rows: 0` for both ledgers), which is
what keeps a refusal from freezing the vault — the arm #2415's owed ruling 2 worried about has no
live example, only the fixture's.

Why refuse it when it is the repairable shape: a wrong anchor CAN be re-pointed later, which
argues for a fourth census, and the answer is the one this module already gives. The report that
existed printed, and printed three weeks before `085f714b` stranded seven rows; and an orphan
row is unreachable from the index, so no later writer ever meets it to repair it — the fix
`6518222d5` made was a human reading a status line and going looking.

One matcher, two doors (#2468 is what guarding one and calling it coverage costs):
`scripts/util/vault-commit.sh` runs this as a subprocess after its `git add` — that
door is bash and has no interpreter to share — and `scripts/automod/vault_round.py`'s
`land()` imports it, because that door has its own `git add` and its own `git
commit` and never calls the wrapper. `085f714b`'s own subject line ("merge the
vault-land pair") points at the second door. The shape is #3236's
`sqlite_sidecar_findings.py` pair, with one difference that is the whole item: a
sidecar is a stray file, so dropping it from the index is the right repair and the
commit proceeds; a stranded row is the commit's own defect, unstaging anything would
be silently rewriting another caller's commit, and only a refusal teaches it. So this
rung hard-refuses and touches nothing.

The one cost, stated so a curator is not surprised by it: an edit that removes a
loaded line and dispositions the row in a LATER commit is refused at whichever door
commits first, including by the nightly sweep, until both files are staged together.
That is the demand, not a bug in it — "later" is precisely what left seven rows
behind.

Nothing here is a policy the ledger does not already have: the entry set, the anchor
and the row set are `scripts/memory/memory_ledger.py`'s own `loaded_entries`,
`anchor_of` and `ledger_rows`, loaded by path, so the guard and `status()` cannot
disagree about what a row or an orphan is. This module does not call `status()`.

Usage::

    ledger_strand_findings.py [--vault DIR] [--json] [--paths a:b:c]

`--paths` (#4382) scopes the refusal to the caller's declared writes: a finding in a
loaded file the caller did not declare is another job's staged defect, printed as a
warning, its path written to stdout, and exit 0 if the caller's own paths are clean —
the wrapper then commits without it and leaves it staged. Without `--paths` (a human,
a bare call, the `vault_round` door) every finding refuses, as before.

Exit 0 when nothing is stranded, nothing unrepresentable is added and no added row is
anchorless; exactly 1 when any of the three is, whatever the
count — `#3236`'s sibling returns `1 + n`, which its bash caller reads as "the rung
itself failed" (`vault-commit.sh` treats anything past 1 as a broken check), so a
counting exit code here would turn a genuine two-row refusal into a shrug; and 3 when
the check could not run at all (no git, no vault, no `memory_ledger.py` beside the
instrument), because the failure mode of every rung in this family is a check that
goes blind and looks like a clean tree, and a broken instrument must not be laundered
into a green one. Both doors hard-refuse the commit on 1 and proceed on 3 while
saying so. `main()` catches every exception, so an exit of 1 can only ever mean a
found strand.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import Counter
from pathlib import Path
# Run by path (`python …/scripts/util/ledger_strand_findings.py`), which puts this file's own directory on
# `sys.path[0]` and not the checkout: without the insertion below, `app.data_root`
# raises `ModuleNotFoundError` and the reader silently never runs. Same reason as
# `scripts/skill_lint.py`'s insertion. (#3403)
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
from app.data_root import vault_root  # noqa: E402
from app.ledger_anchor import ANCHOR_CHARS, FIELD_SEP  # noqa: E402  — #3729

# scripts/util/ -> scripts/ -> the lloyd checkout that carries the instrument.
_ROOT = Path(__file__).resolve().parents[2]
_LEDGER_SCRIPT = _ROOT / "scripts" / "memory" / "memory_ledger.py"

#: Where the loaded index files sit in the vault, and where their ledgers sit.
#: `memory_ledger.archive_path` hangs the archive off the same directory, which is
#: how the disposition named below stays the real one and not a restatement.
INDEX_DIR = "lloyd"
LEDGER_DIR = "lloyd/memory"


class StrandCheckUnavailable(Exception):
    """The instrument could not be read at all — exit 3, never a clean 0."""


def _load_memory_ledger():
    """`scripts/memory/memory_ledger.py` as a module, loaded by path.

    Function-local, the way `validate_memory_index.py:101-107` loads it for the same
    reason: this file is imported by `vault_round.py::land()`, which every vault
    landing runs, and an import-time failure there would be a land that cannot land
    rather than a rung that declined. The repo root goes on `sys.path` because the
    instrument imports `app.*`, and the bash door inherits whatever directory its
    caller happened to run from.
    """
    import importlib.util

    if not _LEDGER_SCRIPT.exists():
        raise StrandCheckUnavailable(f"no ledger instrument at {_LEDGER_SCRIPT}")
    if str(_ROOT) not in sys.path:
        sys.path.insert(0, str(_ROOT))
    spec = importlib.util.spec_from_file_location("memory_ledger_for_strand_rung",
                                                 _LEDGER_SCRIPT)
    if spec is None or spec.loader is None:
        raise StrandCheckUnavailable(f"cannot load {_LEDGER_SCRIPT}")
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception as exc:  # noqa: BLE001 — reported, never laundered into a 0
        raise StrandCheckUnavailable(f"{_LEDGER_SCRIPT.name}: {type(exc).__name__}: {exc}") from exc
    return mod


def _git(vault: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(vault), *args],
                          capture_output=True, text=True)


def _blob(vault: Path, rel: str, *, staged: bool) -> str | None:
    """One path's content in the index (`staged=True`) or at HEAD, or None if absent.

    A keyword and not a `rev` string because the two spellings differ by one colon and
    a `rev=":"` argument would build the doubled `::path` that `git show` rejects —
    which is not merely an error, it is the silent kind: `_blob` answers None, the
    entry set comes back empty, no line counts as removed, and a guard that never
    looked at a byte reports a clean tree.

    None means the file is not in that tree — for HEAD, a loaded index or ledger this
    round adds; for the index, a file this commit deletes. Both are read as the empty
    text by the caller, which is the honest reading: no entries, and no rows.
    """
    r = _git(vault, "show", f"HEAD:{rel}" if not staged else f":{rel}")
    if r.returncode != 0:
        return None
    return r.stdout


def _changed_paths(vault: Path) -> set[str]:
    """Every path the INDEX differs from HEAD on — what the commit will contain.

    `--no-renames` is deliberate: rename detection reports a rename as
    delete-plus-add with no content, and the set difference of entry lists is what
    this check needs, so the pair has to stay two entries. Reading the index and not
    the working tree is what keeps a scoped commit (`-- <path>`) that leaves a
    loaded-file edit unstaged out of the refusal: that commit does not remove the
    line, so it owes nothing.
    """
    r = _git(vault, "rev-parse", "--verify", "-q", "HEAD")
    if r.returncode != 0:
        # A vault with no commit has nothing staged against it, so there is nothing
        # this commit could strand. Same answer as an empty diff, for a different
        # reason; `_blob(..., "HEAD", ...)` would fail loudly otherwise.
        return set()
    r = _git(vault, "diff", "--cached", "--name-only", "--no-renames")
    if r.returncode != 0:
        raise StrandCheckUnavailable(f"git diff --cached: {(r.stderr or r.stdout).strip()[:200]}")
    return {line.strip() for line in r.stdout.splitlines() if line.strip()}


def ledger_rel(index_name: str, ml) -> str:
    """`MEMORY.md` -> `lloyd/memory/memory-md-ledger.md`, off `ml.LEDGERS`.

    One map, read from the instrument that owns it (#2212), so a fifth loaded file or
    a renamed ledger moves this guard by itself rather than leaving it policing a
    file that no longer exists.
    """
    return f"{LEDGER_DIR}/{ml.LEDGERS[index_name]}"


def archive_rel(index_name: str, ml) -> str:
    """The archive a row may be MOVED to, as a vault-relative path.

    `ml.archive_path` is the one definition of where `retire` puts retired rows:
    `<memories_dir>/reviews/<ledger-stem>-archive.md`, and `memories_dir` is
    `INDEX_DIR` here, so passing it through yields the vault-relative spelling with no
    layout restated. Taking only the file's name and re-prefixing the index directory
    would drop the `reviews/` segment — `lloyd/reviews/` is where `retire` actually
    writes, and a route the message names but `retire` does not write to is a
    disposition the caller makes into a new orphan.
    """
    return ml.archive_path(Path(INDEX_DIR), ml.LEDGERS[index_name]).as_posix()


def stranded_rows(vault: str | Path) -> list[dict]:
    """Staged removals whose ledger row is still live, in index order.

    `[{"loaded", "ledger", "archive", "anchor", "line", "head", "staged"}, ...]` —
    `head`/`staged` are the loaded file's entry counts on each side of the diff, the
    numbers that make "this commit removed it" checkable rather than asserted.

    Raises `StrandCheckUnavailable` when the check itself cannot run. It never
    returns a partial answer: a guard that silently skipped a file would be the same
    blindness `status()`'s printed count already was.
    """
    v = Path(vault)
    ml = _load_memory_ledger()
    changed = _changed_paths(v)
    out: list[dict] = []
    for name in sorted(ml.LEDGERS):
        loaded_rel = f"{INDEX_DIR}/{name}"
        led_rel = ledger_rel(name, ml)
        if loaded_rel not in changed:
            # Diff-relative by construction: this loaded file is not in this commit,
            # so whatever orphans its ledger already carries are not this commit's.
            continue
        head_text = _blob(v, loaded_rel, staged=False)
        staged_text = _blob(v, loaded_rel, staged=True)
        # One measure on both sides: distinct non-empty anchors. `status()` counts rows
        # against anchors, not lines against lines, so reporting a line count on one
        # side and an anchor count on the other would print a `3 -> 2` that was partly
        # an artefact of a duplicated anchor rather than of a removal.
        head_anchors = {a for a in (ml.anchor_of(e)
                                    for e in ml.loaded_entries(head_text or "")) if a}
        staged_anchors = {a for a in (ml.anchor_of(e)
                                      for e in ml.loaded_entries(staged_text or "")) if a}
        line_of: dict[str, str] = {}
        for entry in ml.loaded_entries(head_text or ""):
            # First writer wins, the way `status()`'s `duplicate_anchors` treats a
            # repeated anchor: one row covers it, so one refusal names one line.
            line_of.setdefault(ml.anchor_of(entry), entry)
        removed = [a for a in sorted(head_anchors - staged_anchors)]
        if not removed:
            continue
        led_anchors = {r["anchor"] for r in
                       ml.ledger_rows(_blob(v, led_rel, staged=True) or "")}
        for anchor in dict.fromkeys(removed):
            if anchor not in led_anchors:
                # No row covers the removed line, so this commit strands nothing: it
                # is either a line that never had a row (an `unrepresentable` anchor,
                # or an entry the ledger predates) or a line already orphaned by an
                # earlier commit — which is #2415's backlog, not this diff.
                continue
            out.append({"loaded": loaded_rel, "ledger": led_rel,
                        "archive": archive_rel(name, ml), "anchor": anchor,
                        "line": line_of[anchor],
                        "head": len(head_anchors), "staged": len(staged_anchors)})
    return out


def refusal_text(rec: dict) -> str:
    """The one refusal line for one stranded row.

    Column 0 on purpose (#1070): the bash door's own no-change block has to carry its
    leading token there or `git commit`'s comment filter strips the sentence that
    names the reason. Both doors print text built here, so the two doors cannot
    describe the same refusal differently.
    """
    line = rec["line"].strip()
    if len(line) > 240:
        line = line[:240] + " […]"
    return (f"LEDGER STRAND REFUSED: {rec['loaded']} — this commit removes a loaded "
            f"index line and its row stays live in {rec['ledger']}. "
            f"Removed line: {line!r}. Anchor: {rec['anchor']!r}. "
            f"Disposition that row in this same commit — delete it, or move it to "
            f"{rec['archive']} under a reason naming the removed line (#2415) — and "
            f"commit the index and the ledger together (#3589). "
            f"Nothing is unstaged and nothing is committed.")


def unrepresentable_additions(vault: str | Path) -> list[dict]:
    """Loaded index lines the STAGED diff ADDS whose anchor no ledger row can ever carry.

    The direction #3589 never covered. Its join is `head_anchors - staged_anchors`, and
    `_anchor_records` then SKIPS an anchor with no row on the reasoning that it "is either
    a line that never had a row (an `unrepresentable` anchor …)". That skip is the hole: a
    line whose anchor holds the row parser's field delimiter `|` can never HAVE a row, so
    adding one strands nothing and trips nothing — the commit lands, and the index is left
    holding a loaded line no curator can ever retire. That is what 2026-11-02 shipped
    through the write path instead (`(2026-11-02) **`git show X | python3 - <<'PY'` reads
    no bytes…`, which `memory_ledger.py status` has counted as `unrepresentable: 1` ever
    since while every writer waved it through), and it is why the predicate now needs more
    than one reader.

    Diff-relative on this side too, and for the opposite reason from the strand half: a
    line ALREADY at HEAD is not this commit's finding, because the live `MEMORY.md` holds
    one today and a door that could never again commit that vault would be #3416's freeze,
    not a guard. Counted as multisets the way `memory_ceiling
    .index_unrepresentable_additions` counts them — duplicating an on-disk unrepresentable
    line adds one. `_blob` answers None for a side that does not exist (a file this commit
    creates, whose every line is therefore added), which both sides read as empty text.

    The predicate is `ml.representable`, which since #3729 is `app.ledger_anchor`'s single
    definition — the same object the write-path arm calls and `status` prints. A door
    holding its own copy could refuse a line the report calls covered, which is the
    disagreement this item exists to remove.
    """
    v = Path(vault)
    ml = _load_memory_ledger()
    out: list[dict] = []
    for name in sorted(ml.LEDGERS):
        loaded_rel = f"{INDEX_DIR}/{name}"
        staged_text = _blob(v, loaded_rel, staged=True)
        if staged_text is None:
            # Diff-relative by construction: this loaded file is not in this commit, so
            # it adds no line and cannot be this commit's finding.
            continue
        head_text = _blob(v, loaded_rel, staged=False) or ""
        held: Counter = Counter(ml.loaded_entries(head_text))
        seen: Counter = Counter()
        for line in ml.loaded_entries(staged_text):
            seen[line] += 1
            if seen[line] <= held[line]:
                continue                   # carried through, not added
            anchor = ml.anchor_of(line)
            if ml.representable(anchor):
                continue
            why = (f"its anchor contains {FIELD_SEP!r}, the ledger row's own field "
                   f"delimiter, so the row parser cuts the anchor and the row can never "
                   f"read back whole"
                   if FIELD_SEP in anchor
                   else "its anchor opens AND closes on a backtick, which no reader can "
                        "tell from the legacy form where a row wrapped its anchor in "
                        "backticks")
            out.append({"file": loaded_rel, "line": line.strip(), "anchor": anchor,
                        "why": why, "anchor_chars": ANCHOR_CHARS})
    return out


def addition_refusal_text(rec: dict) -> str:
    """Refuse an added unrepresentable line, naming the line and the fix.

    Same shape as `refusal_text`: a verdict a reader can act on without opening a file.
    Unlike the strand refusal it names a repair THIS commit can make — retype the hook —
    because #2838's ruling is that a refusal whose advice cannot be followed is a defect.
    """
    return ("UNREPRESENTABLE ANCHOR REFUSED: the commit adds a loaded index line that no "
            "ledger row can ever carry.\n"
            f"  index file: {rec['file']}\n"
            f"  added line: {rec['line']}\n"
            f"  anchor:     {rec['anchor']}\n"
            f"  why:        {rec['why']}\n"
            f"  fix:        Rewrite the hook so the first {rec['anchor_chars']} characters hold "
            "no `|` (name the mechanism, not the command line), and do not wrap a short hook "
            "entirely in backticks. Such a line is not curator backlog: no row will cover it, "
            "so it loads into every session's prompt forever, and `memory_ledger.py "
            "status` counts it as `unrepresentable`. The write-path arm in "
            "`app/memory_ceiling.py` refuses the same shape on the way in, so a commit "
            "that reached here edited the file directly.")


def anchorless_row_additions(vault: str | Path) -> list[dict]:
    """Ledger rows this STAGED diff ADDS or RE-ANCHORS whose anchor no index line yields.

    The fourth reading (#4753) and the refusal counterpart of `unrowed_additions`: that census
    builds `{r["anchor"] for r in ledger_rows(staged ledger)}` and skips an added INDEX line
    whose `anchor_of` is in it. The mismatch is symmetric, so read from the row side the same
    join names the defect nobody acted on — at vault `f39224e4d` (2026-11-26) the census would
    have printed the two added lines as unrowed and committed, and the commit ran, leaving two
    rows anchored at 58 and 59 characters against `ANCHOR_CHARS` 60 which `memory_ledger.py
    status` counted as orphans until `6518222d5` (#4596) re-pointed them by hand.

    Diff-relative by multiset, the same discipline as the other three readings. A row is this
    commit's finding only when the staged ledger carries its anchor MORE times than HEAD does,
    which is exactly the two shapes that arrive new: a row added, and a row whose `anchor:` was
    re-pointed (its old anchor was that row's only copy, so the new value has no HEAD instance).
    A row carried through untouched is equal on both sides and never fires, so a bad anchor
    already standing at HEAD cannot freeze the file it sits in — #2415's owed ruling 2, and the
    reason `test_the_matcher_reports_only_what_the_commit_adds` seeds its fixture past the door.
    `rows_head`/`rows_staged` in the record are those two counts, so the message's claim that
    the surplus is the diff's is checkable and not asserted.

    Compared normalised to normalised, because `ledger_rows` stores `_norm(_anchor_field(...))`
    and `anchor_of` normalises the same way: the PARSED row anchor is tested as parsed, never
    the raw field text, or the guard false-fires on every pre-#1730 row that wrapped its anchor
    in backticks.

    The finding is keyed on the LEDGER, not on the loaded index: the ledger is the path the diff
    changes and the file the writer has to edit, so #4382's scope split refuses a job that
    declared that ledger for its own defect, and warns-and-excludes one that staged a ledger
    edit it never declared. Keying on the index instead would let any job that declared only
    `lloyd/MEMORY.md` ship an orphan row.

    An ABSENT staged index says nothing rather than refusing everything: with no index in the
    tree there is no line for a row to join and nothing to repair, and the commit that DELETES a
    loaded index is `stranded_rows`'s, whose join runs against that same file.
    """
    v = Path(vault)
    ml = _load_memory_ledger()
    changed = _changed_paths(v)
    out: list[dict] = []
    for name in sorted(ml.LEDGERS):
        loaded_rel = f"{INDEX_DIR}/{name}"
        led_rel = ledger_rel(name, ml)
        if led_rel not in changed:
            # Diff-relative by construction: this ledger is not in this commit, so no row it
            # holds arrived with it, whatever orphans the file already carries.
            continue
        staged_index = _blob(v, loaded_rel, staged=True)
        if staged_index is None:
            continue                       # no index in this tree to join against
        allowed = {a for a in (ml.anchor_of(e)
                               for e in ml.loaded_entries(staged_index)) if a}
        rows_head: Counter = Counter(
            r["anchor"] for r in ml.ledger_rows(_blob(v, led_rel, staged=False) or ""))
        rows_staged: Counter = Counter(
            r["anchor"] for r in ml.ledger_rows(_blob(v, led_rel, staged=True) or ""))
        for anchor in sorted(rows_staged - rows_head):
            if anchor in allowed:
                continue                   # joins a loaded line, which is the whole job of it
            out.append({"ledger": led_rel, "index": loaded_rel, "anchor": anchor,
                        "archive": archive_rel(name, ml), "anchor_chars": ANCHOR_CHARS,
                        "rows_head": rows_head[anchor], "rows_staged": rows_staged[anchor],
                        "defect": "ANCHORLESS LEDGER ROW"})
    return out


def row_anchor_refusal_text(rec: dict) -> str:
    """Refuse a row this diff adds or re-anchors to an anchor no loaded line yields.

    The same shape as `refusal_text` and `addition_refusal_text`, at column 0 (#1070), and it
    names the LEDGER first because that is the file to edit. It carries the two counts rather
    than a sentence about them: a reader who sees `0 at HEAD, 1 in the staged ledger` can check
    the diff-relative claim themselves, which is what #3589's whole design rests on. And like
    `addition_refusal_text` it names a repair this very commit can make — retype the anchor as
    `anchor_of` of the line, or disposition the row — because #2838's ruling is that a refusal
    whose advice cannot be followed is a defect.
    """
    return ("ANCHORLESS LEDGER ROW REFUSED: this commit adds a ledger row whose `anchor:` "
            "matches no line of the staged index.\n"
            f"  ledger:     {rec['ledger']}\n"
            f"  index file: {rec['index']}\n"
            f"  anchor:     {rec['anchor']!r}\n"
            f"  rows:       {rec['rows_head']} at HEAD, {rec['rows_staged']} in the staged "
            "ledger — the surplus is what THIS diff adds, which is the only kind of finding "
            "this reading makes (#3589's diff-relative rule)\n"
            "  why:        the index line is the only thing that reaches a row. A row whose "
            "anchor no loaded line yields is unreachable the moment this commit lands: "
            "`scripts/memory/memory_ledger.py status` counts it as an orphan row, `retire` "
            "refuses to archive it while it is undispositioned (#2415), and no later writer "
            "ever meets it to repair it — which is why this is refused at the door rather than "
            "printed like the #3818 census.\n"
            f"  fix:        set the row's `anchor:` to what `app/ledger_anchor.py`'s "
            f"`anchor_of` prints for the index "
            f"line it documents — the first {rec['anchor_chars']} characters of the line with "
            "its bullet marker dropped and runs of whitespace collapsed — and derive it rather "
            "than count characters by hand, since a prefix one short is exactly this defect "
            "(vault `6518222d5` re-pointed the two 2026-11-26 rows this rail now refuses that "
            f"way, #4596). Or, if the line it documented is gone, disposition the row: delete "
            f"it, or move it to {rec['archive']} with a reason naming the line that went "
            "(#2415). Nothing is unstaged and nothing is committed.")


def unrowed_additions(vault: str | Path) -> list[dict]:
    """Loaded index lines the STAGED diff ADDS that are representable and have NO row.

    The report-only half of #3818, deliberately not a refusal. The two shapes differ in
    one way that decides the enforcement: an `unrepresentable` anchor is permanent load no
    row can ever retire, so the door that lets it through has let through something no
    later commit can repair; an unrowed representable line is a step the writer still
    controls — the curator's row-per-line loop skipped it, or the row belongs in this same
    commit — and #2415's owed ruling 2 withheld exactly this transition, because a clause keyed on
    "a line has no row yet" fails every nightly while pre-existing rows sit
    undispositioned. So this prints a count and the anchors and commits. The open ruling
    this item leaves to the owed-check job is whether that rail must REQUIRE the row; this
    module does not pre-empt it.

    Same diff-relative discipline as the two refusal halves: a line already at HEAD is not
    this commit's add, and a row staged in THIS commit covers the line — the join reads
    the LEDGER'S INDEX COPY, so the commit that writes the bullet and its row together is
    not reported. An unrepresentable anchor is skipped, not counted twice: it is refused
    above, no row can ever cover it, and a census that listed it would send the writer
    looking for a `memory_ledger.py add` that could not have worked.
    """
    v = Path(vault)
    ml = _load_memory_ledger()
    out: list[dict] = []
    for name in sorted(ml.LEDGERS):
        loaded_rel = f"{INDEX_DIR}/{name}"
        staged_text = _blob(v, loaded_rel, staged=True)
        if staged_text is None:
            continue                       # this commit does not touch this loaded file
        head_text = _blob(v, loaded_rel, staged=False) or ""
        held: Counter = Counter(ml.loaded_entries(head_text))
        seen: Counter = Counter()
        rows = {r["anchor"] for r in
                ml.ledger_rows(_blob(v, ledger_rel(name, ml), staged=True) or "")}
        for line in ml.loaded_entries(staged_text):
            seen[line] += 1
            if seen[line] <= held[line]:
                continue                   # carried through, not added
            anchor = ml.anchor_of(line)
            if not ml.representable(anchor) or anchor in rows:
                continue
            out.append({"file": loaded_rel, "line": line.strip(), "anchor": anchor,
                        "ledger": ledger_rel(name, ml)})
    return out


def census_report_text(recs: list[dict]) -> str:
    """The report-only block for unrowed adds, or "" when there is nothing to say.

    Empty string when `recs` is empty — clause 6's second half is that a commit touching
    no loaded index line prints NO report, so silence, not "0 lines", is the clean signal.
    Column 0 leading token like `refusal_text` (#1070). The word REFUSED appears nowhere:
    a reader who mistakes a census for a block stops their commit over nothing, and a
    reader who mistakes it for the strand refusal goes looking for a row to delete.
    """
    if not recs:
        return ""
    lines = [f"UNROWED INDEX ADDS (report only, nothing is refused): this commit adds "
             f"{len(recs)} loaded index line(s) with no ledger row."]
    for rec in recs:
        line = rec["line"]
        if len(line) > 200:
            line = line[:200] + " […]"
        lines.append(f"  - {rec['file']}: {line}\n"
                     f"      anchor: {rec['anchor']}\n"
                     f"      owed row: {rec['ledger']}")
    lines.append("  Each of these lines is the prompt's own hook for a record that does "
                 "not exist yet: append its row to the ledger named on its own bullet, in "
                 "the shipped shape (`- [tag] (date) anchor: <anchor> | why: … | origin: … "
                 "| retire_when: … | check: … | checked: <date>`), in this commit or the "
                 "next — there is no `memory_ledger.py` subcommand that writes a row "
                 "(`add_parser` there names only `status` and `retire`), which is why the "
                 "gap is a skipped line in the curator's row-per-line loop and not a "
                 "missing tool. This is a count, not a block: #2415's owed ruling 2 left "
                 "the row-per-line requirement unruled, and whether a door must REQUIRE it "
                 "is #3543/#3539's open decision, not this rung's.")
    return "\n".join(lines)


def census_report(vault: str | Path) -> tuple[str, str]:
    """`(report_text, why_unread)` for the census — the pair both doors print.

    The same two-slot shape as `findings`, for the same reason: a census that could not
    run must not read as a census that found nothing. Its return is separate from
    `findings` because the verdicts differ in kind — that pair is what a door refuses on,
    this pair is what it prints — and folding a report into the refusal list is how
    #2468's one-door mistake happens again in the other direction.
    """
    try:
        return census_report_text(unrowed_additions(vault)), ""
    except StrandCheckUnavailable as exc:
        return "", f"unrowed-add census unavailable: {exc}"
    except Exception as exc:  # noqa: BLE001 — a blind census is said, never read as clean
        return "", f"unrowed-add census failed: {type(exc).__name__}: {exc}"


def findings(vault: str | Path) -> tuple[list[str], str]:
    """`(refusal_lines, why_unread)` — the pair both doors act on.

    `why_unread` is non-empty exactly when the check could not run, so a caller that
    commits anyway has to say out loud that it did so on a blind rung. An empty
    `why_unread` with no refusals is a real clean read, and that distinction is the
    only thing that keeps a skipped check from reading as a passing one.
    """
    # #3729: both directions, in the SAME pair both doors already act on, so the run that
    # landed the line is refused by the code it already runs and sees the refusal itself
    # rather than reading a report the next day. Their own prefixes keep the two defects
    # from being mistaken for one another in the message a writer is handed: a strand says
    # a line was deleted and its row left live, an addition says a line can never have one.
    try:
        lines = [refusal_text(r) for r in stranded_rows(vault)]
        unread = ""
    except StrandCheckUnavailable as exc:
        return [], f"ledger strand check unavailable: {exc}"
    except Exception as exc:  # noqa: BLE001 — a rung that crashes is reported, not fatal
        return [], f"ledger strand check failed: {type(exc).__name__}: {exc}"
    try:
        lines += [addition_refusal_text(r) for r in unrepresentable_additions(vault)]
    except StrandCheckUnavailable:
        # The strand read above resolved this vault or it returned early, so this is the
        # same cause on the same tree; saying it twice would read as two failures.
        pass
    except Exception as exc:  # noqa: BLE001
        unread = f"addition check failed: {type(exc).__name__}: {exc}"
    # #4753: the row-side reading, folded into THIS pair rather than returned beside it, so
    # both doors refuse it through the two lines they already run — `vault_round.py::land()`
    # calls nothing but `findings`, and `vault-commit.sh` reads nothing but this exit code.
    try:
        lines += [row_anchor_refusal_text(r) for r in anchorless_row_additions(vault)]
    except StrandCheckUnavailable:
        pass                                # same cause as above, said once
    except Exception as exc:  # noqa: BLE001
        extra = f"row-anchor check failed: {type(exc).__name__}: {exc}"
        unread = f"{unread}; {extra}" if unread else extra
    return lines, unread


def parse_declared(spec: str | None) -> list[str]:
    """`a:b\nc` -> `["a", "b", "c"]`: the wrapper's own `LLOYD_JOB_WRITES` separator rule.

    `:` or newline, padding ignored, empty entries dropped (#4382). Returned as a list
    rather than a set so a caller can print it back in the order it was declared.
    """
    if not spec:
        return []
    out: list[str] = []
    for part in spec.replace("\n", ":").split(":"):
        part = part.strip()
        if part and part not in out:
            out.append(part)
    return out


def declares(path: str, declared: list[str]) -> bool:
    """Is `path` one of the caller's declared writes — equal to an entry, or under one?

    The wrapper's `owns_one_of` rule, restated for the one comparison this module makes:
    `memory/` covers `memory/x.md`, `mem` does not cover `memory/x.md` (#1593's sibling-
    prefix trap).
    """
    for spec in declared:
        spec = spec.rstrip("/")
        if path == spec or path.startswith(spec + "/"):
            return True
    return False


def split_by_scope(records: list[dict], declared: list[str]) -> tuple[list[dict], list[dict]]:
    """`(own, foreign)` — records whose loaded index the caller declared, and the rest (#4382).

    With NO declared list every record is the caller's, which is today's hard refusal for a
    human or bare call. With one, a strand or unrepresentable addition in a loaded file the
    caller never said it wrote is another job's owed disposition: the bash door names it,
    leaves it staged, and keeps it out of THIS commit, rather than refusing a commit whose
    own paths are clean (the 2026-11-19 nightly chain, #4301). Nothing is unstaged — a
    quietly unstaged loaded-memory shrink is hidden instead of retired (#4301's finding).
    """
    if not declared:
        return list(records), []
    own = [r for r in records if declares(_loaded_of(r), declared)]
    foreign = [r for r in records if not declares(_loaded_of(r), declared)]
    return own, foreign


def _loaded_of(rec: dict) -> str:
    """The path #4382 scopes a finding by.

    A strand record names it `loaded`, an addition record `file`, and a row-anchor record
    (#4753) the LEDGER it diffed: that is the file the diff changes and the file a scoped
    commit has to leave out, so scoping a row finding on the loaded index would refuse a job
    for a file it never touched while its own bad row rode along in the commit."""
    return rec.get("loaded") or rec.get("file") or rec.get("ledger") or ""


def foreign_text(rec: dict) -> str:
    """The warning line for a finding in a file outside the caller's declared paths.

    The leading token is the reading's own (#3729's naming rule, applied to the warning and
    not only to the refusal): a job handed `LEDGER STRAND` goes looking for an index line it
    deleted, and a job whose staged ledger row joins nothing deleted nothing."""
    kind = rec.get("defect") or "LEDGER STRAND"
    return (f"{kind} (another job's, not this commit's): {_loaded_of(rec)} is "
            f"staged with a ledger defect this caller did not declare writing — it stays "
            f"staged and is left OUT of this commit, owed by whichever job staged it "
            f"(#4382). Anchor: {rec['anchor']!r}.")


def main(argv: list[str] | None = None) -> int:
    # `__doc__ or ""` because `python -OO` strips docstrings, and an AttributeError
    # raised here — before the vault argument is even parsed — would reach the caller as
    # a bare traceback whose exit code is 1, the same code this tool returns for a real
    # refusal. A stripped build would then refuse every vault commit that carries a
    # loaded index line, with a message quoting no line at all.
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("--vault", default=None,
                    help="vault root (default $LLOYD_VAULT, else ~/obsidian)")
    ap.add_argument("--json", action="store_true",
                    help="print the findings to stdout instead of the refusal block")
    ap.add_argument("--paths", default=None,
                    help="the caller's declared writes (`:`/newline separated, the "
                         "wrapper's LLOYD_JOB_WRITES). A finding in a loaded file outside "
                         "them is another job's: warned, not refused, and its path printed "
                         "to stdout for the caller to leave out of its commit (#4382). "
                         "Unset or empty keeps the hard refusal for every finding.")
    args = ap.parse_args(argv)
    declared = parse_declared(args.paths)
    vault = Path(args.vault or (__import__("os").environ.get("LLOYD_VAULT") or
                                (vault_root())))
    try:
        records = stranded_rows(vault)
    except StrandCheckUnavailable as exc:
        print(f"LEDGER STRAND CHECK FAILED (not a clean read): {exc}", file=sys.stderr)
        return 3
    except Exception as exc:  # noqa: BLE001
        print(f"LEDGER STRAND CHECK FAILED (not a clean read): "
              f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 3
    # #3729: the addition half, with its own unavailable-guard — a run that cannot read
    # HEAD must not let the strand verdict stand as the last word and call the read clean.
    try:
        additions = unrepresentable_additions(vault)
    except StrandCheckUnavailable as exc:
        print(f"LEDGER STRAND CHECK FAILED (not a clean read): {exc}", file=sys.stderr)
        return 3
    except Exception as exc:  # noqa: BLE001
        print(f"LEDGER STRAND CHECK FAILED (not a clean read): "
              f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 3
    # #4753: the row-side reading, with the same unavailable-guard. A HEAD this tool could not
    # read must not leave the two verdicts above standing as a clean read of a third shape.
    try:
        row_adds = anchorless_row_additions(vault)
    except StrandCheckUnavailable as exc:
        print(f"LEDGER STRAND CHECK FAILED (not a clean read): {exc}", file=sys.stderr)
        return 3
    except Exception as exc:  # noqa: BLE001
        print(f"LEDGER STRAND CHECK FAILED (not a clean read): "
              f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 3
    # #3818: the report-only census, printed before the verdict either way and on its own
    # stderr line. It NEVER changes the exit code — clause 5's whole shape is rc 0 with a
    # printed count — and an unreadable census is said out loud rather than read as a
    # census that found nothing. `--json` keeps stdout strictly the refusal records, so
    # the report goes to stderr in that mode too instead of masquerading as a finding.
    census, census_unread = census_report(vault)
    if census:
        print(census, file=sys.stderr)
    elif census_unread:
        print(f"vault-commit-census: {census_unread}", file=sys.stderr)
    # #4382: scope to the caller's declared writes. `records`/`additions` become the
    # caller's own findings — the ones that still refuse — and the rest are warned.
    records, foreign_records = split_by_scope(records, declared)
    additions, foreign_additions = split_by_scope(additions, declared)
    row_adds, foreign_row_adds = split_by_scope(row_adds, declared)
    foreign = foreign_records + foreign_additions + foreign_row_adds
    if args.json:
        print(json.dumps(records + [{"addition": rec} for rec in additions]
                         + [{"anchorless_row": rec} for rec in row_adds]
                         + [{"foreign": rec} for rec in foreign],
                         ensure_ascii=False, indent=2))
    for rec in foreign:
        print(foreign_text(rec), file=sys.stderr)
    if foreign and not args.json:
        # stdout carries exactly the loaded paths to leave out of the commit, one per
        # line — the bash door reads it and nothing else is printed there in this mode.
        for loaded in dict.fromkeys(_loaded_of(r) for r in foreign):
            print(loaded)
    if not records and not additions and not row_adds:
        return 0
    for rec in records:
        print(refusal_text(rec), file=sys.stderr)
    if records:
        print(f"LEDGER STRAND: {len(records)} loaded index line(s) removed with their "
              f"ledger row still live.", file=sys.stderr)
    for rec in additions:
        print(addition_refusal_text(rec), file=sys.stderr)
    if additions:
        # Named apart on purpose: a run that read "LEDGER STRAND" here would go looking
        # for a line it deleted and find nothing to reinstate.
        print(f"UNREPRESENTABLE ANCHOR: {len(additions)} loaded index line(s) ADDED whose "
              f"anchor no ledger row can ever carry.", file=sys.stderr)
    for rec in row_adds:
        print(row_anchor_refusal_text(rec), file=sys.stderr)
    if row_adds:
        # Third name, same reason: the file to edit is the LEDGER, and the repair is to
        # retype a row's `anchor:`, not to reinstate an index line or write a new row.
        print(f"ANCHORLESS LEDGER ROW: {len(row_adds)} row(s) this commit adds or re-anchors "
              f"to an anchor no staged index line yields.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
