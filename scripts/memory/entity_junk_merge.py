#!/usr/bin/env python3
"""#4782 — merge the live tree's ellipsis-named entity dirs into a full-name survivor.

#4361 (landed 2026-11-19 as `9aec6a92`) closed the MINT half — `looks_like_junk_entity`
refuses a clipped table cell, and 0 new `...` dirs appeared in the 13 days after — and
left an owed clause claiming "the nightly rebuild purges the existing 24 ellipsis-named
dirs through the junk filter at scripts/memory/kg_rebuild.py:708". False twice, measured
2026-12-02: `:708-710` only `record()`s a gate metric (no deletion anywhere in the file;
the one `unlink` at `:992` is the sqlite `-wal`/`-shm` sidecar), and
`REBUILD_FACTS = VAULT_DERIVED_ROOT / "facts-rebuild"` (`:57`) is the STAGING tree — which
did not exist at all — so the gate prints `0` while `VAULT_FACTS_ROOT` holds 24 such dirs,
all 24 indexed in `facts_idx` and served to retrieval today. Junk dirs leave the live tree
only via the whole-tree rename swap, and the last full rebuild was 2026-10-06.

MERGES, does not delete. Every refused dir holds facts and three hold MORE than their
survivor (`Eyal Bl...` 7 vs `Eyal Bl` 3, `Kay Malco...` 7 vs `Kay Malcolm` 7) — a plain
delete, the shape this item's Ask proposed, would destroy the largest surviving copy of
those people. The 2026-09-03 151-merge mistake is the other reason. So a refused name is
removed only after its own fact files land in a survivor.

DRY RUN BY DEFAULT. `nightly_extraction.py:136-147` records what an unguarded loop over
this tree did on 2026-08-22: `clean_facts_directory` rmtree'd `FACTS_DIR.iterdir()` and
emptied it, taking `_relationships.json` (12,131 edges / 7,260 active), the merge history
and the hand-review state with no backup — the tree is gitignored. Fact content is
derivable from the vault; those are not. This route copies that `_is_protected` judgement
rather than re-deciding it, will neither move nor remove a protected entry even when the
file inside it reads `{}`, and is ATTENDED: nothing in this repository runs it on a
schedule (the #4782 owed ruling).

    ~/lloyd/.venvs/lloyd/bin/python ~/lloyd/scripts/memory/entity_junk_merge.py
    ~/lloyd/.venvs/lloyd/bin/python ~/lloyd/scripts/memory/entity_junk_merge.py --apply

TWO CLASSES OF FILE RETARGET, not one (#5018). A pair's merge rewrites the fields of the
files it MOVES; but a fact file can also be sitting in a survivor's directory already,
naming in its own front matter a refused name that has no directory of its own — nothing
pairs with it, so `apply_pairs` never reaches it. `orphan_field_files` finds those from
`run()`, which is also the only place it can be driven from: `apply_pairs` iterates
`pairs` and nothing else, and the live residue reports `0 pairs ready`. Both classes
retarget the FIELD and rename no file, because `facts_idx` derives its entity column from
the front matter (`kg_store.py::_rows_for_file`: `fm.get("entity") or path.parent.name`).
"""
import argparse
import sys
from pathlib import Path
from typing import Any

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.entity_naming import (  # noqa: E402
    is_ellipsis_clipped_filename,
    is_ellipsis_truncated_name,
    looks_like_junk_entity,
)
from app.paths import VAULT_FACTS_ROOT  # noqa: E402

# `NightlyExtractionCleaner.PROTECTED_NAMES` / `.PROTECTED_DIRS`, verbatim, so a name
# protected there is protected here. Names are copied deliberately: that guard is a
# method on a class whose constructor re-binds FACTS_DIR to the live tree, and
# importing a deleter in order to talk to it about safety is the wrong dependency.
PROTECTED_NAMES = frozenset({
    "entity-registry.json",
    "_relationships.json",
})
PROTECTED_DIRS = frozenset({"templates", "memory-graph"})


def _is_protected_name(name: str) -> bool:
    """`_is_protected` on a name: the two sets, any `.bak`, any `_relationships*`.

    The prefix arm is what covers the timestamped recoveries
    (`_relationships.<ts>.bak.json`) that are the only recovery path there is.

    This is the ONLY test a protected entry is judged by — there is no content
    exception, so a `{}` of a protected filename holds its pair exactly as a
    15-edge payload does. The first cut of this route read the bytes and unlinked
    an empty one, which is the clause it was written to satisfy removing the thing
    the clause names; the review rung caught it, and the live tree makes the
    exception worth nothing anyway (all 136 dirs the predicate refuses on
    `VAULT_FACTS_ROOT` hold nothing but `.md` and `.md.lock`). A held directory is
    reported and left standing, which is a recoverable outcome; a removed
    protected file is not.
    """
    if name in PROTECTED_NAMES or name in PROTECTED_DIRS:
        return True
    lowered = name.lower()
    return ".bak" in lowered or lowered.startswith("_relationships")


def _protected(entry: Path) -> bool:
    return _is_protected_name(entry.name)


def clipped_stem(name: str) -> str:
    """The name minus its trailing ellipsis, with the cut-point tidied.

    Whether the name HAS a trailing ellipsis is the shipped
    `app.entity_naming.is_ellipsis_truncated_name`'s call, not this function's: that
    predicate is end-anchored, so `Gus Iwanaga, comm… on stage` — prose quoting a
    clipped cell — keeps its dots, and one predicate decides it for the mint, the
    health report, the proposals pass and here. What this adds is the token-boundary
    tidy: `app.entity_naming` truncates at a space (`_truncate_stem` cuts and strips),
    so a clipped cell is a prefix ending in a space or an initial period, and stripping
    the ellipsis AND the trailing separator is what makes the comparison land — raw,
    `Eyal Bl...` vs `Eyal Bl` is an equal-length mismatch, the near-miss this item is
    about. Stripping only the ellipsis would leave `Eyal Bl ` and match nothing.
    """
    s = name.strip()
    while s.endswith("...") or s.endswith("…"):
        s = s[:-3] if s.endswith("...") else s[:-1]
    return s.strip(" -—–_\t.")


def _is_clipped(name: str) -> bool:
    """Is this dir itself a truncation? A refused name is never a survivor."""
    return is_ellipsis_truncated_name(name)


def survivor_for(name: str, existing: list[str]) -> "tuple[str | None, str]":
    """(survivor, rule) — the dir to merge `name` into, and which rule picked it.

    Pairing means completing a CLIPPED name, so it is defined only for a name the
    shipped `is_ellipsis_truncated_name` refuses. Every other refused dir — the bare
    numbers, `#1056`, the date-shaped names, 112 of the live 136 — has no clipped form
    to complete and is reported unpaired with that reason. This is the same rule the
    2026-12-02 live dry run forced: the first cut paired ANY refused name, and on
    `VAULT_FACTS_ROOT` that produced `'2' -> '20261023-the-boring-version-of-continual-
    learning-will-brown-prime-intellect.md'` and `'91' -> '91-person-level-entity-
    resolution-per-person-memory-file-context-pack.md'`, two fact files of a bare
    number being merged into a directory named after a note file.

    1. STEM: the accepted dir whose name IS `clipped_stem(name)` — `Eyal Bl...` ->
       `Eyal Bl`, where the two differ by the ellipsis alone. First, because it is
       the same name and the completion arm could take it somewhere else.
    2. COMPLETION: else, and ONLY when exactly one accepted dir starts with the stem,
       that dir — `Safia Abda...` -> `Safia Abdalla`, where the cut halved a token and
       no stem dir exists.

    More than one completion is NEVER resolved by taking the longest, whatever this
    item's Ask first proposed. Live figures, 2026-12-02: `Ne...` has 118 accepted
    completions and `So...` has 86; "longest" sent those two person-shaped dirs into
    `Neural-Network-Based Decoupling Compensation` and `Sources of Nondeterminism in
    GPU LLM Inference`, 44 and 46 characters of paper title. A name short enough to
    have a hundred completions carries no evidence of which one it was cut from, and
    the review rung refused the commit that guessed anyway. Both arms therefore report
    and leave; no answer is a real answer. Candidates also exclude any dir whose name
    ends `.md` — that is #879's artifact class, a filename that got minted as a
    directory, never a survivor's name.
    """
    if name.endswith(".md") or is_ellipsis_clipped_filename(name):
        # The live tree has one of each shape. `2026...-ai-rising-in-the-global-south.md`
        # carries its extension whole; `5098-…-so-the-loa…md` (#5101) lost the
        # extension's dot to the clip, so no literal `.md` appears anywhere in it. Both
        # are #879's artifact — a FILENAME minted as a directory, which is not a name
        # another directory can be a survivor for. The second arm had to land in the
        # same commit as the ellipsis widening in `app.entity_naming`: that name's
        # `clipped_stem` is the 51-character fragment
        # `5098-vault-commit-sh-prints-no-pre-command-head-so-the-loa`, and once
        # `is_ellipsis_truncated_name` refuses the name the stem and unique-completion
        # arms below start looking for a dir to merge a backlog filename into.
        return None, "an #879 artifact: a filename minted as a directory"
    if not is_ellipsis_truncated_name(name):
        return None, "refused, but not an ellipsis truncation — nothing to complete"
    stem = clipped_stem(name)
    if not stem:
        # A name that is ONLY an ellipsis has no stem, and every accepted dir would
        # "complete" an empty prefix — so this is refused before the arms, not by them.
        return None, "the name is nothing but an ellipsis — no stem to complete"
    kept = [n for n in existing if not _is_clipped(n) and not n.endswith(".md")]
    exact = sorted(n for n in kept if n.strip() == stem)
    if len(exact) == 1:
        return exact[0], "stem dir"
    if len(exact) > 1:
        return None, f"{len(exact)} dirs are named {stem!r}"
    comps = sorted(n for n in kept if n.startswith(stem) and len(n) > len(stem))
    if len(comps) == 1:
        return comps[0], "unique completion"
    if len(comps) > 1:
        return None, (f"{len(comps)} accepted dirs complete {stem!r} "
                      f"(e.g. {sorted(comps, key=len)[-2:]}); not guessed")
    return None, f"no dir carries the clipped name {stem!r}"


def inspect_dir(src: Path, dst: Path) -> dict:
    """What would move, what collides, and what would HOLD the pair.

    Computed for the dry run too, so what a run PRINTS is what the same command with
    `--apply` would DO — a dry run whose arithmetic differs from its apply path is how
    an operator approves one thing and gets another.

    Files are classified, never assumed, and the classes are the ones the live tree
    actually contains: a fact `.md`, its zero-byte `.md.lock` sibling, a protected
    entry, and anything else. A protected entry is a blocker on its name alone —
    `_relationships.json`, `entity-registry.json`, a `templates/` or `memory-graph/`
    dir, any `.bak` — because the alternative is this route deleting a path the
    2026-08-22 wipe proved irreplaceable after reading one file and deciding it was
    empty. Held is recoverable (the name is printed, the dir stands, a person rules
    on it); removed is not. A held pair moves nothing at all, so an operator who
    approves the dry run's plan is never handed a different apply.
    """
    facts: list[str] = []
    locks: list[str] = []
    blocking: list[str] = []
    unknown: list[str] = []
    for e in sorted(src.iterdir()):
        if _protected(e):
            # Held, whatever it holds. Deciding by CONTENT would mean this route
            # removes a path the 2026-08-22 list protects, on its own reading of
            # one file — see `_is_protected_name`.
            blocking.append(e.name)
        elif e.name.endswith(".md") and e.is_file() and not e.is_symlink():
            facts.append(e.name)
        elif e.name.endswith(".md.lock") and e.is_file() and not e.is_symlink():
            # `app/atomic_io.py`'s per-file lock: zero bytes, 34,706 of them across
            # the live tree, one beside nearly every fact file. It is not a record —
            # the 2026-08-22 list protects the EDGE GRAPH, not a lock — and refusing
            # to move it would hold every pair on the live tree and have the route
            # report a clean run that moved nothing. It goes with its fact file.
            locks.append(e.name)
        elif e.is_dir():
            unknown.append(f"{e.name}/")
        elif e.is_symlink():
            unknown.append(f"{e.name} (symlink)")
        elif e.is_file():
            blocking.append(e.name)
        else:
            unknown.append(e.name)
    collisions = [f for f in facts if (dst / f).exists()]
    # A lock travels only with a fact that travels. A lock whose fact could not move
    # (a filename collision) is LEFT BEHIND rather than counted as blocking: the
    # collision already keeps the directory, and promoting the lock to a blocker
    # would turn every collision on the live tree — where every fact has a lock —
    # into a held pair whose report says "protected entries" instead of the truth.
    movable = [f for f in facts if f not in collisions]
    moving = [l for l in locks
              if l[:-len(".lock")] in movable and not (dst / l).exists()]
    return {"facts": facts, "locks": moving,
            "locks_left": [l for l in locks if l not in moving],
            "blocking": blocking,
            "unknown": unknown, "collisions": collisions}


def plan(root: Path) -> "tuple[list[dict], list[dict], list[str]]":
    """(pairs, unpaired, accepted_names) over a facts root.

    `source_doc=None` — the call shape `kg_rebuild.py:703` and
    `entity-resolution-sweep.py:442` use: the predicate is asked about the NAME on
    disk, with no provenance available to rescue it. Nothing here re-implements the
    predicate: #4361's failure was a check that measured a different tree from the one
    that serves readers, and a second definition of "junk" is how that happens again.
    """
    dirs = [d for d in sorted(root.iterdir())
            if d.is_dir() and not _protected(d)]
    accepted = [d.name for d in dirs if not looks_like_junk_entity(d.name, None)]
    refused = [d.name for d in dirs if looks_like_junk_entity(d.name, None)]
    pairs: list[dict] = []
    unpaired: list[dict] = []
    for name in refused:
        src = root / name
        surv, why = survivor_for(name, accepted)
        if surv is None:
            unpaired.append({"junk": name, "reason": why,
                             "entries": sum(1 for _ in src.iterdir())})
            continue
        d = {"junk": name, "survivor": surv, "via": why,
             "stem": clipped_stem(name),
             "entries": sum(1 for _ in src.iterdir())}
        d.update(inspect_dir(src, root / surv))
        pairs.append(d)
    return pairs, unpaired, accepted


def _field_names(raw: str, name: str) -> bool:
    r"""Does a YAML front-matter field's raw text hold the scalar `name`?

    The byte compare this route shipped (`raw == name`) is necessary but not sufficient,
    because the writer does not emit bytes the way this route's fixtures do.
    `scripts/memory/next-gen-memory/fact_extractor.py:784` dumps front matter with
    `yaml.dump(frontmatter, default_flow_style=False, sort_keys=False)` and no
    `allow_unicode=True`, so every non-ASCII entity name leaves PyYAML's emitter
    DOUBLE-QUOTED AND UNICODE-ESCAPED — `"Patricija \u017Demait..."` for the live
    `Patricija Žemait...`. The 2026-12-08 attended `--apply` is the proof: it rewrote the
    plain markdown body lines of both those files and left their two escaped `entity:`
    fields naming the clipped name, so the merge reported a clean run while the index went
    on serving the name the registry had dropped.

    So the comparison is made on the DECODED scalar, with the raw compare kept as the
    fallback arm rather than replaced: a value YAML will not decode to a string (a name
    carrying `: ` parses to a mapping) still matches byte-for-byte as it always did. That
    ordering matters — a decode-only matcher would be NARROWER than the one it replaced
    and would silently un-repair a file that used to work.
    """
    if raw == name:
        return True
    try:
        decoded = yaml.safe_load(raw)
    except yaml.YAMLError:
        return False
    return isinstance(decoded, str) and decoded == name


def _writer_field(value: str) -> str:
    r"""Render a survivor's name the way the shipped writer renders an entity field.

    Not cosmetic: writing the survivor back bare would DECODE a file that arrived escaped,
    so the repaired file would sit in the tree in a shape no writer produces and the next
    extraction pass would re-escape it — the same field in two spellings, which is the
    family-splitting class `kg_store._canonical_key` exists to prevent. This is
    `yaml.dump` with `fact_extractor.py:784`'s own arguments, so the bytes this route
    writes are the bytes that writer would have written for that name (escape width
    included). `width` is the one difference and the one thing it must not share: the
    writer's default 80 folds a long escaped name onto a second line, and this route
    rewrites one field per line, so a fold would put a line in the file that the
    line-walker never wrote.
    """
    dumped = yaml.dump({"entity": value}, default_flow_style=False, sort_keys=False,
                       width=10 ** 9)
    return dumped[len("entity: "):].rstrip("\n")


def rewrite_entity(path: Path, junk: str, survivor: str) -> int:
    """Point one moved fact file's ENTITY FIELD at the survivor. Returns rewrites.

    Required, not cosmetic: a fact file names its entity in its own front matter
    (`entity: Eyal Bl...`, plus a per-fact `entity:` line), and the index derives the
    entity column from that field, not from the directory. A merge that only moved
    the bytes would therefore re-mint the clipped name on the next rebuild — the file
    would sit under `Eyal Bl/` still indexed as `Eyal Bl...`.

    Only the FIELD VALUES that equal the refused name exactly are touched: the
    top-level and per-fact `entity:` keys, the `# <name> - Category` heading and the
    `**Entity:** <name>` line. The fact TEXT is left byte-for-byte alone — it is
    quoted from the source note, and rewriting quoted prose is a different and much
    wider claim than renaming a directory.

    The two `entity:` arms are YAML, so they are matched by `_field_names` (decoded) and
    written by `_writer_field` (re-escaped); the heading and the `**Entity:**` line are
    markdown the writer f-strings raw, so they are compared and written as plain text.
    That asymmetry is not tidiness — it is the shape of the files, and a decoder that
    reached into the prose would rewrite quoted text lifted from a source note.
    """
    text = path.read_text(encoding="utf-8")
    out = []
    n = 0
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        # a per-fact entry is `- entity: <name>`, so the dash is part of the
        # prefix, not of the key: strip it for the match and put it back on write
        bullet = "- " if stripped.startswith("- ") else ""
        key = stripped[len(bullet):]
        prefix = next((p for p in ("entity:", "**Entity:**") if key.startswith(p)), None)
        if prefix is not None:
            raw = key[len(prefix):].strip()
            hit = (_field_names(raw, junk) if prefix == "entity:" else raw == junk)
            if hit:
                indent = line[:len(line) - len(line.lstrip())]
                value = (_writer_field(survivor) if prefix == "entity:" else survivor)
                out.append(f"{indent}{bullet}{prefix} {value}"
                           + ("\n" if line.endswith("\n") else ""))
                n += 1
                continue
        if stripped.startswith("# ") and " - " in stripped:
            head = stripped[2:].split(" - ")[0].strip()
            if head == junk:
                out.append(line.replace(junk, survivor, 1))
                n += 1
                continue
        out.append(line)
    if n:
        path.write_text("".join(out), encoding="utf-8")
    return n


def orphan_field_files(root: Path) -> "list[dict]":
    """Every `type: facts` file whose own front matter names a refused, DIRLESS entity.

    The class the pair walk cannot reach. A pair is a directory that has to move; a file
    already sitting in the survivor's directory while its `entity:` field names a clipped
    name that has no directory of its own pairs with nothing, so `apply_pairs` iterates
    past it forever. Both live residue files are this shape: `Patricija Žemait...-event.md`
    and `-relationship.md` sit under `Patricija Žemaitytė/` since the December apply moved
    them, and their front matter still names the clipped name — which is also why the
    repair must be driven from `run()` rather than hung inside `apply_pairs`, whose
    `pairs` list is empty for exactly this residue.

    Keyed on the front matter, never the filename stem, because the stem is not what the
    index reads: `_rows_for_file` takes `fm.get("entity")` and falls back to
    `path.parent.name` only when the field is absent. So a file named after a clipped name
    with clean front matter needs nothing, and a cleanly-named file with a clipped field
    needs everything.

    Measured, not inferred: run read-only over `VAULT_FACTS_ROOT` on 2026-12-08 (19,155
    entity directories, 54,877 markdown files, 108 of those directories non-ASCII, 30 s)
    this returns exactly TWO records — the two files above, both under
    `Patricija Žemaitytė/`. The class is that small tree-wide, which is also why the
    whole-root walk is affordable enough to sit in front of the pair walk.

    Each record is `{"file", "dir", "field"}` — the survivor is the directory it sits in,
    which is why no rename is needed and none is done: `apply_pairs` refuses to overwrite a
    filename the survivor already holds (`:334-335`), and half the live collision cases
    (`Patricija Žemaitytė-relationship.md`, 4 rows) are exactly where a rename would land.
    """
    # the shipped parser, read per call: the index's own decode is the only definition of
    # "what that file's entity is" that cannot disagree with what retrieval then serves.
    from app.kg_store import parse_fact_file

    found: list[dict] = []
    for d in sorted(root.iterdir()):
        if not d.is_dir() or _protected(d) or looks_like_junk_entity(d.name, None):
            continue                      # a refused dir is a pair's business, not this one
        for path in sorted(d.glob("*.md")):
            if _protected(path) or path.is_symlink():
                continue
            fm, facts = parse_fact_file(path)
            # the same rule the index applies (`_rows_for_file`: an explicit `type` wins,
            # and a file with no fact dict yields no row): a file `facts_idx` will never
            # serve is not this route's residue. The live duplicate overview is a
            # separate, already-owed ruling (#5018).
            if not facts or fm.get("type") != "facts":
                continue
            field = fm.get("entity")
            field = str(field) if field is not None else ""
            # The cheap guard goes first because this walk is tree-wide (19,145 entity
            # directories, 54,836 markdown files, measured 2026-12-08): a file whose field
            # already agrees with its directory is the overwhelming majority of them, and
            # the two calls below are the only ones that decide residue.
            if not field or field == d.name:
                continue
            # An accepted field is not residue, and a refused name that still HAS a
            # directory is that pair's to retarget — `plan` pairs it, `apply_pairs` moves
            # its files and `rewrite_entity` retargets them. This pass takes only the
            # dirless half, which is the half no pair can reach.
            if not looks_like_junk_entity(field, None) or (root / field).is_dir():
                continue
            found.append({"file": path, "dir": d.name, "field": field})
    return found


def repair_orphan_fields(orphan_fields: "list[dict]", *, apply: bool = False
                         ) -> "tuple[int, int]":
    """(files found, files retargeted) over an `orphan_field_files` result.

    `apply=False` counts and touches nothing, so what a dry run prints is what the same
    command with `--apply` does — the same rule `inspect_dir` computes the pair plan under.
    """
    repaired = 0
    if apply:
        for o in orphan_fields:
            if rewrite_entity(o["file"], o["field"], o["dir"]):
                repaired += 1
    return len(orphan_fields), repaired


def apply_pairs(root: Path, pairs: list[dict], *, apply: bool = False
                ) -> "tuple[list[dict], list[str]]":
    """(records, failures) — land each pair's facts in its survivor, then move out.

    `apply=False` (the default, and the flag-less CLI default) walks the whole plan
    and touches nothing. Nothing is ever PARTLY applied:

      * a held pair moves nothing at all — its directory keeps every byte;
      * a directory is removed only when it is empty, with `rmdir` and never
        `force=True`, so an entry that resisted the move keeps the directory and
        its name in the report. The 2026-08-22 wipe was a `rmtree` over this
        exact tree; that call does not appear in this file.
      * a filename that already exists in the survivor is NOT overwritten. Both
        dirs can hold `2026-11-17-fact-3.md` because the same extraction pass wrote
        both, and quietly choosing one copy would be a second, quieter data loss;
        it is counted as a collision instead.
    """
    import shutil

    records: list[dict] = []
    failures: list[str] = []
    for p in pairs:
        src = root / p["junk"]
        dst = root / p["survivor"]
        rec = {"junk": p["junk"], "survivor": p["survivor"], "via": p["via"],
               "dry_run": not apply, "moved": 0, "rewritten": 0, "collisions": [],
               "held": None}
        if not src.is_dir():
            failures.append(f"{p['junk']}: the directory is not there any more")
            records.append(rec)
            continue
        fresh = inspect_dir(src, dst)          # recomputed: the tree may have moved
        if fresh["blocking"] or fresh["unknown"]:
            rec["held"] = "unmovable or protected entries: " + ", ".join(
                fresh["blocking"] + fresh["unknown"])
            records.append(rec)
            continue
        rec["collisions"] = [f for f in fresh["facts"] if (dst / f).exists()]
        movable = [f for f in fresh["facts"] if not (dst / f).exists()]
        if not apply:
            rec["moved"] = len(movable)
            records.append(rec)
            continue
        for name in movable:
            moved_to = dst / name
            shutil.move(str(src / name), str(moved_to))
            rec["rewritten"] += rewrite_entity(moved_to, p["junk"], p["survivor"])
            rec["moved"] += 1
            if (src / f"{name}.lock").exists():
                shutil.move(str(src / f"{name}.lock"), str(dst / f"{name}.lock"))
        left = sorted(e.name for e in src.iterdir())
        if left:
            failures.append(f"{p['survivor']}: {p['junk']} KEPT — {len(left)} "
                            f"entr{'y' if len(left) == 1 else 'ies'} not moved: {left}")
        else:
            src.rmdir()
        records.append(rec)
    return records, failures


def reindex(root: Path, merged_names: list[str], get_store: "Any" = None) -> dict:
    """Refresh the store's fact index and drop the merged-away entity rows.

    `KGStore().facts_idx.reindex(files, root=root)` is the sanctioned opener —
    nothing but `app.kg_store` opens `kg.sqlite` — and it replaces the rows for every
    path it is handed, so a file that has moved away loses its old row. That is what
    keeps a merge from leaving an orphan entity behind (clause 5). `get_store` is so a
    test can pass a store over a temporary database; the default is the live one.
    """
    if get_store is None:
        from app.kg_store import store as get_store
    # either a zero-arg factory or a store object: the live path resolves the
    # process store, a test hands over one it opened itself
    s = get_store() if callable(get_store) else get_store
    # `paths=None`, not the file list: `reindex` with an explicit list replaces rows
    # only for the paths it is handed, so the OLD path of a moved file keeps its row
    # and the clipped name stays in the index — the exact orphan clause 5 forbids.
    # A full rebuild over `root` is what retires it (`kg_store.py:1359-1360`).
    res = s.facts_idx.reindex(None, root=root)
    dropped = sum(1 for n in merged_names if s.entities.remove(n))
    return {"indexed": res.get("files", 0) if isinstance(res, dict) else 0,
            "facts": res.get("facts", 0) if isinstance(res, dict) else 0,
            "entities_dropped": dropped}


def _n(count: int, one: str, many: str) -> str:
    return f"{count} {one if count == 1 else many}"


def run(root: Path, *, apply: bool = False, get_store=None) -> dict:
    """Report every pair and every orphan-field file; move or retarget only when told.

    Both repair classes are driven from here, and the dry run reports both counts, so an
    operator approving this output is approving the whole `--apply` and not half of it.
    """
    if not root.is_dir():
        print(f"[error] facts root is not a directory: {root}")
        return {"error": str(root)}
    pairs, unpaired, accepted = plan(root)
    print(f"[info] facts root {root}")
    print(f"[info] {_n(len(accepted) + len(pairs) + len(unpaired), 'entity dir', 'entity dirs')}: "
          f"{_n(len(pairs) + len(unpaired), 'refused', 'refused')} by "
          f"looks_like_junk_entity, {_n(len(accepted), 'accepted', 'accepted')}")
    for p in pairs:
        blockers = p["blocking"] + p["unknown"]
        held = f" — HELD by {', '.join(blockers)}" if blockers else ""
        # `len(p["facts"])`, not `p["facts"]`: the value is the list of fact
        # filenames, and an operator reading a printed list where a count belongs
        # cannot tell a 4-file merge from a 40-file one, which is the number they
        # are deciding on.
        print(f"  PAIR  {p['junk']!r} -> {p['survivor']!r} [{p['via']}]: "
              f"{_n(len(p['facts']), 'fact file', 'fact files')} "
              f"of {_n(p['entries'], 'entry', 'entries')} in it{held}")
    for u in unpaired:
        print(f"  LEAVE {u['junk']!r} — {u['reason']}; nothing moved")

    records, failures = apply_pairs(root, pairs, apply=apply)
    held = [r for r in records if r["held"]]
    movable = [r for r in records if not r["held"]]
    moved = sum(r["moved"] for r in movable)
    coll = sum(len(r["collisions"]) for r in movable)

    # The second repair class, and the reason it sits HERE rather than inside
    # `apply_pairs`: that function iterates `pairs` and nothing else, and the live residue
    # reports `0 pairs ready`, so a pass hung in it would never fire on these files. It also
    # sits AFTER the walk rather than before it, because the post-condition owed is about the
    # tree a run LEAVES — no fact file may end up inside a survivor's directory still naming
    # a refused name, and a pair move can be the thing that puts it there. What that ordering
    # can hide is measured rather than argued: the class only the position distinguishes (an
    # orphan sitting inside a REFUSED dir, which the merge is about to relocate) is ZERO
    # tree-wide on 2026-12-08, so a dry run's count and its --apply's count cannot disagree
    # on the current tree, and the two files this pass exists for are reported in both modes.
    orphans = orphan_field_files(root)
    for o in orphans:
        where = o["dir"] + "/" + o["file"].name
        print(f"  ORPHAN {where!r} — its entity field names {o['field']!r}, a refused "
              f"name with no dir of its own: "
              + (f"retargeted to {o['dir']!r}" if apply
                 else f"would retarget to {o['dir']!r}"))
    n_orphans, orphans_repaired = repair_orphan_fields(orphans, apply=apply)
    print(f"[info] orphan-field fact files: {n_orphans}"
          + (f", {orphans_repaired} retargeted" if apply else ""))

    if not apply:
        print(f"[info] DRY RUN — no file moved, no directory removed. "
              f"{_n(len(movable), 'pair', 'pairs')} ready "
              f"({_n(moved, 'fact file', 'fact files')}), "
              f"{_n(len(held), 'pair', 'pairs')} held by protected entries, "
              f"{_n(len(unpaired), 'refused dir', 'refused dirs')} with no survivor, "
              f"{_n(coll, 'filename collision', 'filename collisions')} kept apart. "
              f"Re-run with --apply to move.")
    else:
        rewritten = sum(r["rewritten"] for r in movable)
        merged = [r["junk"] for r in movable
                  if r["moved"] or not (root / r["junk"]).is_dir()]
        idx = reindex(root, merged, get_store=get_store)
        print(f"[info] APPLIED — {_n(moved, 'fact file', 'fact files')} moved "
              f"({_n(rewritten, 'entity field', 'entity fields')} retargeted), "
              f"{_n(coll, 'collision', 'collisions')} left as the survivor's own, "
              f"{_n(len(held), 'pair', 'pairs')} held, "
              f"{_n(len(unpaired), 'refused dir', 'refused dirs')} left standing; "
              f"rebuilt the index over {_n(idx['indexed'], 'file', 'files')} "
              f"({_n(idx['facts'], 'row', 'rows')}), dropped "
              f"{_n(idx['entities_dropped'], 'entity row', 'entity rows')}")
        for f in failures:
            print(f"  FAIL  {f}")
    still = sum(1 for p in pairs if (root / p["junk"]).is_dir())
    print(f"[info] refused dirs still present: {still} "
          f"({_n(len(held), 'held pair', 'held pairs')}, "
          f"{_n(len(unpaired), 'unpaired dir', 'unpaired dirs')})")
    return {"pairs": len(pairs), "unpaired": len(unpaired), "held": len(held),
            "moved": moved, "collisions": coll, "failures": failures,
            "dry_run": not apply,
            "orphan_fields": n_orphans, "orphan_fields_repaired": orphans_repaired}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Merge ellipsis-truncated entity dirs into their full-name "
                    "survivors. DRY RUN unless --apply.")
    ap.add_argument("--facts-root", type=Path, default=VAULT_FACTS_ROOT,
                    help="VAULT_FACTS_ROOT — the tree that serves readers")
    ap.add_argument("--apply", action="store_true",
                    help="move the facts and remove the refused dirs")
    a = ap.parse_args(argv)
    out = run(a.facts_root, apply=a.apply)
    return 2 if out.get("error") else 0


if __name__ == "__main__":
    raise SystemExit(main())
