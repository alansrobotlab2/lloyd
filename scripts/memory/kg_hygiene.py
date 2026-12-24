"""Knowledge-graph hygiene metrics. READ-ONLY over the facts root.

Four things the 2026-09-03 audit had to compute by hand, now measured on
demand and by kg_health.py:

  contamination   entity directories holding facts whose own `entity:` tag names
                  a DIFFERENT entity — the residue of a wrong merge. Every one of
                  the 63 found on 2026-09-03 came from the sweep's suffix tier
                  fusing distinct things (`Intel Pipeline System` into `Intel`).
  untagged        fact records whose `entity:` tag says NOTHING — the key absent,
                  or a value that strips to empty. Measured 2026-10-09: 3,531 of
                  142,819 records (2.47%) across 531 entity dirs — 2,507 blank
                  strings, 1,024 with no key at all. Empty is a THIRD state,
                  neither "this entity" nor "another entity", so it fell into
                  neither side of the check above and the contamination rail
                  printed 0 while 2.47% of the corpus could not be attributed to
                  anything; `general` is where it collects, 365 untagged records
                  in the sixth-largest fact dir (#2474).
  near_duplicates directories that collapse to the same name after
                  normalisation, by tier — the sweep's input.
  regrowth        directories created since a STORED BASELINE of the entity-dir
                  name set, and how many of them are near-dups of a name that
                  already existed at that baseline — the rate at which
                  extraction re-creates duplicates, i.e. the number
                  extraction-time linking is meant to drive down.

The only file this module writes is that baseline (`write_baseline`, under the
data root, never under the facts root). It exists because dating dirs was not
measurable: every rebuilt `created_at` sits behind the whole tree, so a window
could not tell new from old (#1535, in `regrowth` below).

Usage:
  python scripts/memory/kg_hygiene.py                 # human summary
  python scripts/memory/kg_hygiene.py --json          # raw JSON
  python scripts/memory/kg_hygiene.py --write-baseline  # store today's dir set as the reference
"""
from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from app.paths import PIPELINE_DIR, VAULT_FACTS_ROOT  # noqa: E402
from app.kg_store import StoreUnavailable, attribution_counts, store  # noqa: E402

_SWEEP_PATH = Path(__file__).resolve().parent / "entity-resolution-sweep.py"
_sweep_mod = None


def sweep():
    """The sweep script owns the name normalisers; load it once by path."""
    global _sweep_mod
    if _sweep_mod is None:
        spec = importlib.util.spec_from_file_location("entity_resolution_sweep", _SWEEP_PATH)
        mod = importlib.util.module_from_spec(spec)
        sys.modules["entity_resolution_sweep"] = mod
        spec.loader.exec_module(mod)
        _sweep_mod = mod
    return _sweep_mod


def iter_entity_dirs(root: Path) -> list[Path]:
    if not root.exists():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith(("_", ".")))


def parse_frontmatter(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    if not text.startswith("---"):
        return {}
    parts = text.split("---", 2)
    if len(parts) < 3:
        return {}
    try:
        fm = yaml.safe_load(parts[1]) or {}
    except Exception:
        return {}
    return fm if isinstance(fm, dict) else {}


def _same_entity(a: str, b: str) -> bool:
    s = sweep()
    return s.normalize_punct(a) == s.normalize_punct(b)


# ── contamination, and the records that carry no entity at all ───────────────

#: Untagged records as a percentage of the records this walk parsed, above which
#: an unattributable corpus is an alarm rather than a line in a table.
#:
#: A share, not an absolute count: an absolute floor loses strictness on its own
#: every time extraction adds records, which is precisely the growth being
#: watched. 0.5% of the 2026-10-09 corpus is ~714 records, against the 3,531
#: measured that day, so the rail goes red today and goes quiet if the historical
#: records are re-tagged — which is the ruling #2474 leaves open, and this floor
#: is one line to change if that ruling re-sets it instead.
UNTAGGED_ALARM_SHARE = 0.5


def _tag_of(x: Any) -> str | None:
    """What a fact record says about who it is about: '' for untagged, None for
    a record that is not a mapping at all.

    `x.get("entity")` — the test this section shipped with — is falsy for BOTH
    "the key is missing" and "the value is empty", and truthy-but-whitespace
    slipped through it as a name. Each is checked separately here so the
    distinction survives: a missing key is `extraction never wrote the field`, an
    empty value is `it wrote the field blank`, and both are untagged.
    """
    if not isinstance(x, dict):
        return None
    if "entity" not in x:
        return ""
    v = x["entity"]
    return "" if v is None else str(v).strip()


def scan_entity_dir(d: Path) -> tuple[dict[str, dict[str, Any]], dict[str, Any], int]:
    """(foreign, untagged, records) for one entity directory, ONE parse per file.

    `foreign` is `{foreign_entity: {"facts": n, "files": [...]}}`. `untagged` is
    `{"facts": n, "files": [...]}` for records with nothing in their `entity:`
    tag. `records` is every fact record parsed here, the denominator for
    untagged's share.

    They are measured in the same walk deliberately: this walk parses 37,442
    frontmatters holding 142,819 fact records (measured 2026-10-09), and
    `compute_hygiene` already refuses to walk the tree twice for that reason. But
    sharing a walk does not mean sharing a tally — see `foreign_facts_in_dir`,
    which hands out only the first of these.
    """
    foreign: dict[str, dict[str, Any]] = {}
    u_facts = 0
    u_files: list[str] = []
    records = 0
    for f in d.glob("*.md"):
        fm = parse_frontmatter(f)
        if not fm:
            continue
        names: Counter[str] = Counter()
        top = str(fm.get("entity") or "").strip()
        facts = fm.get("facts") or []
        file_untagged = 0
        if isinstance(facts, list) and facts:
            for x in facts:
                records += 1
                tag = _tag_of(x)
                if tag is None or not tag:
                    file_untagged += 1
                    continue
                names[tag] += 1
        elif top:
            names[top] += 1          # overview / factless file: the file-level tag
        for name, n in names.items():
            # Only a real tag can reach here, and only a DIFFERENT one is foreign.
            if _same_entity(name, d.name):
                continue
            slot = foreign.setdefault(name, {"facts": 0, "files": []})
            slot["facts"] += n
            if f.name not in slot["files"]:
                slot["files"].append(f.name)
        if file_untagged:
            u_facts += file_untagged
            u_files.append(f.name)
    return foreign, {"facts": u_facts, "files": u_files}, records


def foreign_facts_in_dir(d: Path) -> dict[str, dict[str, Any]]:
    """{foreign_entity: {"facts": n, "files": [...]}} for one entity directory.

    FOREIGN ONLY, and that exclusion is load-bearing (#2474). Both consumers of
    this read every key as the residue of a wrong merge — `kg_rebuild` gates the
    rebuild on `contamination()["dirs"]`, and the knowledge report's alarm says
    "a merge went wrong" — so a record with a blank tag must never appear in it:
    blank is not "another entity". Untagged records are counted, and alarmed on,
    through `scan()["untagged"]` instead.
    """
    return scan_entity_dir(d)[0]


def scan(root: Path = VAULT_FACTS_ROOT) -> dict[str, Any]:
    """The whole facts tree in one walk: foreign detail plus the untagged tally.

    The untagged share is computed over `records`, the count THIS walk parsed,
    never over a second measurement like `facts_idx.count()`. Two walks over the
    same corpus disagreed by 5 directories on 2026-09-25 (#1535), and a
    percentage whose numerator and denominator come from different passes cannot
    be checked by anyone reading the row.
    """
    s = sweep()
    items = []
    by_tier: Counter[str] = Counter()
    total_facts = 0
    u = {"facts": 0, "dirs": 0, "files": 0}
    records = 0
    for d in iter_entity_dirs(root):
        foreign, u_dir, n = scan_entity_dir(d)
        records += n
        if u_dir["facts"]:
            u["facts"] += u_dir["facts"]
            u["dirs"] += 1
            u["files"] += len(u_dir["files"])
        if not foreign:
            continue
        for name, slot in foreign.items():
            by_tier[s.classify_pair(name, d.name)[0]] += 1
            total_facts += slot["facts"]
        items.append({"dir": d.name, "foreign": foreign})
    share = round(100.0 * u["facts"] / records, 2) if records else 0.0
    untagged = {**u, "records": records, "share_pct": share,
                "floor_pct": UNTAGGED_ALARM_SHARE,
                "over_floor": share > UNTAGGED_ALARM_SHARE}
    return {"dirs": len(items), "foreign_facts": total_facts,
            "by_tier": dict(by_tier), "items": items, "untagged": untagged}


def contamination(root: Path = VAULT_FACTS_ROOT) -> dict[str, Any]:
    """The foreign half of `scan`, with exactly the keys it has always had.

    `untagged` is not a fourth contamination number and stays out of this dict:
    `kg_rebuild` gates on `dirs`, `kg_health` prints it, and the knowledge report
    alarms on it, all reading every one as a wrong merge. Untagged facts have
    their own line and their own alarm condition (#2474).
    """
    return {k: v for k, v in scan(root).items() if k != "untagged"}


# ── near-duplicates and regrowth ──────────────────────────────────────────────

def _clusters(root: Path) -> dict[str, list[Path]]:
    s = sweep()
    by: dict[str, list[Path]] = defaultdict(list)
    for d in iter_entity_dirs(root):
        by[s.normalize_full(d.name)].append(d)
    return {k: v for k, v in by.items() if len(v) > 1}


def near_duplicates(root: Path = VAULT_FACTS_ROOT) -> dict[str, Any]:
    s = sweep()
    cl = _clusters(root)
    tiers = Counter(s.cluster_tier([d.name for d in v]) for v in cl.values())
    return {"clusters": len(cl), "dirs": sum(len(v) for v in cl.values()),
            "by_tier": dict(tiers),
            "samples": [[d.name for d in v] for v in list(cl.values())[:8]]}


# ── the baseline regrowth diffs against (#1535) ───────────────────────────────

#: The stored reference for `regrowth()`: next to the kg_health snapshots it
#: feeds, under the data root. Not the repo — `data/**` is a human-only path —
#: and not the facts root, which this module never writes.
BASELINE_PATH = PIPELINE_DIR / "metrics" / "kg-entity-dirs-baseline.json"

BASELINE_SCHEMA = 1


def write_baseline(root: Path = VAULT_FACTS_ROOT,
                   baseline_path: Path | str | None = None) -> dict[str, Any]:
    """Store the current set of entity-directory NAMES as regrowth's reference.

    The name set, deliberately, and not their timestamps. The 2026-09-23 KG
    rebuild re-derived every fact's `created_at`, so nothing in the tree dated
    older than three days and a 7-day window necessarily covered all of it:
    `new_dirs` read 11,959 of 11,959 and 12,027 of 12,027 on the snapshots
    taken after it (#1535). A rebuild can re-date a directory; it cannot make a
    name that was absent from a stored set have been present in it.

    Atomic replace, because the reader is a health run in the same minute: a
    truncated list here would make every directory look new.
    """
    p = Path(baseline_path) if baseline_path else BASELINE_PATH
    rec = {"schema": BASELINE_SCHEMA,
           "captured_at": dt.datetime.now(dt.timezone.utc).isoformat(),
           "facts_root": str(Path(root).resolve()),
           "dirs": sorted(d.name for d in iter_entity_dirs(root))}
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(rec, indent=2))
    tmp.replace(p)
    return {"path": str(p), "dirs": len(rec["dirs"]), "captured_at": rec["captured_at"]}


def _read_baseline(root: Path, path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """(baseline, why-not). Never guesses: an unusable reference is reported as
    one by `regrowth`, which is the whole point of having a reference.

    A baseline taken over a DIFFERENT tree is rejected rather than diffed
    against — the report runs over whatever `--facts-dir` names, and subtracting
    some other tree's directory set would print a confident wrong number, which
    is the defect this section was rewritten to stop printing."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, f"no baseline file at {path} (run `kg_health.py -o` or `kg_hygiene.py --write-baseline`)"
    except (OSError, ValueError) as e:
        return None, f"baseline at {path} is unreadable: {type(e).__name__}: {e}"
    dirs = raw.get("dirs") if isinstance(raw, dict) else None
    if not isinstance(dirs, list) or not dirs:
        return None, f"baseline at {path} names no directories"
    taken_over = str(raw.get("facts_root") or "")
    if taken_over and Path(taken_over).resolve() != Path(root).resolve():
        return None, f"baseline at {path} was taken over {taken_over}, not {Path(root).resolve()}"
    return ({"dirs": [str(x) for x in dirs],
             "captured_at": raw.get("captured_at"),
             "schema": raw.get("schema")}, None)


def regrowth(root: Path = VAULT_FACTS_ROOT, days: int = 7,
             baseline_path: Path | str | None = None) -> dict[str, Any]:
    """Entity directories created since the stored baseline of that name set.

    `new_dirs` is a set difference against the baseline `write_baseline`
    stores, never a count of directories whose `created_at`/mtime falls inside a
    window. A window over mutable timestamps is unfalsifiable: after the
    2026-09-23 rebuild every stamp sat behind the whole tree, so all 12,027
    directories were "born in the last 7 days" and `new_dirs` equalled
    `entities.count` on every snapshot — no amount of contamination regrowth
    could have made it read differently, and a reader took it as "the store grew
    by 12,027 this week" (#1535). With no usable baseline this section reports
    `new_dirs: None` and `no_baseline_reason` rather than the size of the store.

    The number carries its own denominator: `dirs_at_baseline` over
    `baseline_at`, both from the same `iter_entity_dirs` walk that produced the
    live set, so it can never disagree with `entities.count` the way two
    separate walks did (11,812 against 11,807 on 2026-09-25). `days` stays in
    the section for continuity with every snapshot already on disk; it bounds
    nothing now, which is why no printed line quotes it.

    `near_dup_new` counts the baseline-new directories whose normalised name
    equals one that was ALREADY there at the baseline — extraction coining a
    twin next to an existing entity. Two twins that both postdate the baseline
    are not regrowth: neither one is the older. `samples` names those twins,
    which is what the report renders as the regrown pairs.
    """
    s = sweep()
    path = Path(baseline_path) if baseline_path else BASELINE_PATH
    base, why = _read_baseline(root, path)
    live = iter_entity_dirs(root)
    if base is None:
        return {"days": days, "new_dirs": None, "near_dup_new": None,
                "by_tier": {}, "samples": [], "skipped_vanished": 0,
                "dirs_at_baseline": None, "baseline_at": None,
                "baseline_path": str(path), "no_baseline_reason": why}
    at_baseline = set(base["dirs"])
    older_by: dict[str, list[str]] = defaultdict(list)
    for name in at_baseline:
        older_by[s.normalize_full(name)].append(name)

    new: list[str] = []
    vanished = 0
    for d in live:
        if d.name in at_baseline:
            continue
        # Re-check the dirs this is about to call new: the entity sweep renames
        # directories while the pass runs, and a monitor that dies on its
        # subject being edited reports nothing at all (#1404).
        try:
            still_there = d.is_dir()
        except OSError:
            still_there = False
        if not still_there:
            vanished += 1
            continue
        new.append(d.name)

    dups: list[str] = []
    tiers: Counter[str] = Counter()
    for n in new:
        older = sorted(o for o in older_by.get(s.normalize_full(n), []) if o != n)
        if older:
            dups.append(n)
            tiers[s.classify_pair(n, older[0])[0]] += 1

    return {"days": days, "new_dirs": len(new), "near_dup_new": len(dups),
            "by_tier": dict(tiers), "samples": dups[:8],
            # A dir renamed mid-pass is skipped, not fatal; counted so a mass
            # skip reads as one and not as a quietly smaller denominator.
            "skipped_vanished": vanished,
            "dirs_at_baseline": len(at_baseline), "baseline_at": base["captured_at"],
            "baseline_path": str(path), "no_baseline_reason": None}


def describe(r: dict[str, Any]) -> str:
    """The counts and the reference they are a delta against, in one phrase.

    Every human surface that prints regrowth — kg_health's summary, the
    knowledge report's Hygiene row, this module's own summary — goes through
    here, because what #1535 actually leaked was a bare `of 12027 new dirs` on
    two of them with nothing beside it to say what that 12,027 was a count of.
    A snapshot written before the baseline existed renders as well, and says
    its number has no recorded reference instead of presenting it as a delta.
    """
    new = r.get("new_dirs")
    if new is None:
        return f"not measured: {r.get('no_baseline_reason') or 'no baseline was named'}"
    near = r.get("near_dup_new")
    at, dirs_at = r.get("baseline_at"), r.get("dirs_at_baseline")
    if at and isinstance(dirs_at, int):
        ref = f"baseline {at} over {dirs_at:,} dirs"
    else:
        ref = "no baseline recorded — this snapshot predates the entity-dir baseline (#1535)"
    return f"{near if near is not None else '?'} of {new:,} new dirs ({ref})"


def snapshot(root: Path = VAULT_FACTS_ROOT, days: int = 7,
             baseline_path: Path | str | None = None) -> dict[str, Any]:
    s = scan(root)
    out = {
        "captured_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "facts_root": str(root),
        "contamination": {k: v for k, v in s.items() if k not in ("items", "untagged")},
        # Its own section, its own alarm: an untagged record is not a contaminated
        # one, and a snapshot that folded the two would put both numbers back
        # under the reader that treats every key as a wrong merge (#2474).
        "untagged": s["untagged"],
        "near_duplicates": near_duplicates(root),
        "regrowth": regrowth(root, days, baseline_path=baseline_path),
    }
    out["provenance"] = provenance_coverage()
    return out


def provenance_coverage(root: Path = VAULT_FACTS_ROOT) -> dict[str, Any]:
    """Share of indexed facts that say where they came from and when, plus the
    integer counts a share cannot carry.

    99.7% of the 205k facts in the pre-rebuild tree had neither `created_at`
    nor `source_doc`, so nothing could be dated, attributed or selectively
    reverted. The rebuild gate requires every row to be attributed.

    The percentages are the historical shape and stay; what was missing is the
    integers. `attributed`/`source_doc_null`/`unattributed_null` come from
    `app.kg_store.attribution_counts` — the same definition
    `kg_rebuild.provenance_check` gates on — because at ~248k rows a 4-row hole
    rounds to `source_doc_pct 100.0`, so a store with a hole published a clean
    100% and the rebuild gate was the only thing that could have noticed (#5281).
    `unattributed_null` is the population with neither handle: a row no reader can
    trace to a document or to the session that wrote it.
    """
    try:
        st = store()
        counts = attribution_counts(st)
        total = counts["facts"]
        if not total:
            return {"facts": 0, "created_at_pct": 0.0, "source_doc_pct": 0.0, "both_pct": 0.0,
                    "attributed": 0, "source_doc_null": 0, "unattributed_null": 0}
        rows = st._query(
            "SELECT SUM(created_at IS NOT NULL) AS c, SUM(source_doc IS NOT NULL) AS s, "
            "SUM(created_at IS NOT NULL AND source_doc IS NOT NULL) AS b FROM facts_idx")[0]
        pct = lambda n: round(100.0 * (n or 0) / total, 2)  # noqa: E731
        return {"facts": total, "created_at_pct": pct(rows["c"]),
                "source_doc_pct": pct(rows["s"]), "both_pct": pct(rows["b"]),
                "attributed": counts["attributed"],
                "source_doc_null": counts["source_doc_null"],
                "unattributed_null": counts["unattributed_null"]}
    except StoreUnavailable as e:
        return {"error": f"{type(e).__name__}: {e}"}


def describe_provenance(pv: dict[str, Any]) -> str:
    """The provenance figure as one sentence, for every surface that prints it.

    One renderer so the report's cell, the report's CLI line and this script's
    own CLI line cannot describe the same measurement in three strengths — the
    report used to print the components and the CLI only the share, and neither
    named the rows that carry neither a document nor a session, which is the
    only number that is not rounded away at this store size (#5281).

    An unmeasured store says so rather than printing `None%`.
    """
    if not pv or "both_pct" not in pv:
        why = (pv or {}).get("error")
        return "not measured" + (f" ({why})" if why else "")
    unattr = pv.get("unattributed_null")
    hole = (f"unattributed {unattr:,} (no source_doc, no session_id)"
            if isinstance(unattr, int) else "unattributed not measured")
    src_null = pv.get("source_doc_null")
    no_source = (f", {src_null:,} with no source_doc"
                 if isinstance(src_null, int) and src_null else "")
    return (f"{pv['both_pct']}% of {pv['facts']:,} facts carry a date and a source "
            f"(created_at {pv['created_at_pct']}%, source_doc {pv['source_doc_pct']}%"
            f"{no_source}; {hole})")


def provenance_cli_line(pv: dict[str, Any]) -> str:
    """This script's own CLI rendering of the figure (`main` prints it verbatim)."""
    return f"  provenance      {describe_provenance(pv)}"


# ── the human-only merge queue (#3407) ───────────────────────────────────────

#: Both queues that are left for a person live in the sweep's output dir under
#: the pipeline root, beside the graph baseline the health report already reads.
MERGE_QUEUE_PLANS_GLOB = "entity-merges-*.jsonl"
MERGE_QUEUE_PLANS_PREFIX = "entity-merges-"
#: A run writes its dry plan and then a second plan holding only what it
#: applied; the applied one carries this marker in its name.
MERGE_QUEUE_APPLY_MARKER = "-apply-"
MERGE_QUEUE_PROPOSALS_FILENAME = "semantic-proposals-latest.jsonl"
#: The tier `--apply` never touches on schedule, so every approval in it is by
#: construction waiting on a person.
SUFFIX_TIER = "SUFFIX_SAFE"
#: The sweep's APPLY REPORT — one per run that merged anything, holding
#: `variant_to_canonical`, the pair set it committed. A plan says what the gate
#: APPROVED and stays on disk afterwards, so a plan-only reading keeps presenting
#: a merged pair as waiting: measured 2026-11-19, 12 of the 24 rows the review
#: packet printed named a pair the 01:09Z SUFFIX apply had already committed,
#: each still ending `to apply: --apply --tiers SUFFIX_SAFE` (#4369).
MERGE_APPLY_REPORTS_GLOB = "entity-merges-applied-*.json"
#: An ISO day anywhere in a name or field. Matched for "is this value already a
#: date", searched for "what day does this filename say".
_DATE_RE = re.compile(r"(20\d\d-\d\d-\d\d)")


def _plan_date(name: str) -> dt.date | None:
    """The run date a plan filename carries, or None when it carries none.

    The date exists ONLY in the filename. The semantic gate's own cache
    (`semantic-verdicts.jsonl`) has keys `a,b,decision,def_a,def_b,judges,key`
    and no timestamp field at all, so an approval carries no date where it was
    written and the age of a waiting queue cannot be derived from the verdict
    that granted it (#3407). A pointer like `entity-merges-latest.jsonl` is not
    a dated plan and returns None: it can be read as the newest document while
    the run that writes it is still going.
    """
    if not name.startswith(MERGE_QUEUE_PLANS_PREFIX) or not name.endswith(".jsonl"):
        return None
    if MERGE_QUEUE_APPLY_MARKER in name:
        return None
    try:
        return dt.date.fromisoformat(name[len(MERGE_QUEUE_PLANS_PREFIX):][:10])
    except ValueError:
        return None


def _jsonl_rows(path: Path) -> list[dict]:
    """Every object row of a JSONL file; an unreadable file is an empty list.

    A torn line is skipped rather than raised: this feeds one report row, and
    the queue's own shape must never be able to take the report down (#3407
    clause 4).
    """
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    rows: list[dict] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _parse_seen(value) -> dt.date | None:
    """The UTC date of an ISO timestamp, or None when it has no readable one."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return dt.datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def applied_merges(memory_graph_dir: Path) -> dict[str, dict]:
    """Every merge the sweep has ACTUALLY APPLIED, keyed by normalised variant name.

    The source is the apply report (`entity-merges-applied-*.json`), not a plan:
    a plan records an approval and outlives the merge, so after an apply the plan
    is a stale document that still tells a person to run the command that has
    already run. Each report's `variant_to_canonical` is the pair set that run
    committed — 12 pairs in `entity-merges-applied-2026-11-19-20261119T010911Z.json`.

    Keys go through the sweep's own `normalize_punct`, the normaliser that mints a
    plan row's `norm_key` (`entity-resolution-sweep.py:632`), so a name spelled
    slightly differently in the two artifacts still meets; `normalize_full` is
    deliberately NOT used because it strips the safe suffixes, which would collapse
    `agent-supervisord` onto `agent-supervisord.service` and let one apply silence
    every cluster that shares a root word. `applied_on` is the EARLIEST report date
    naming the pair — the day it stopped being applicable. An unreadable report is
    skipped rather than raised: the queue's shape must not take the report down
    (#3407 clause 4).
    """
    out: dict[str, dict] = {}
    for path in sorted(Path(memory_graph_dir).glob(MERGE_APPLY_REPORTS_GLOB)):
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        pairs = report.get("variant_to_canonical") if isinstance(report, dict) else None
        if not isinstance(pairs, dict):
            continue
        # The report carries its own `date`; a report written without that field is
        # dated by the ISO day inside its own filename — SEARCHED, not sliced at a
        # fixed offset, because this glob's names put `applied-` between the shared
        # `entity-merges-` prefix and the day.
        day = str(report.get("date") or "")
        if not _DATE_RE.match(day):
            found = _DATE_RE.search(path.name)
            day = found.group(0) if found else ""
        for variant, canonical in pairs.items():
            key = sweep().normalize_punct(str(variant))
            if not key:
                continue
            # One entry per applied variant, and the EARLIEST date among reports that
            # name it: two reports saying a pair was merged cannot move the date of the
            # merge forward, and an undated report never overwrites a dated one.
            prev = out.get(key)
            if prev is None or (day and (not prev["applied_on"] or day < prev["applied_on"])):
                out[key] = {"variant": str(variant), "canonical": str(canonical),
                            "applied_on": day or None, "report": path.name}
    return out


def _row_merge_variants(row: dict) -> list[str]:
    """The names a plan row would consume, as an apply report names them.

    `merges` is the sweep's own list of what it would merge, and its entries are the
    same names that end up as the keys of an apply report's `variant_to_canonical`.
    When it is present it is the whole answer, and the canonical is deliberately NOT
    matched: a report that merged some other variant INTO this cluster's canonical left
    this cluster's own merge unmade, and excluding it would cost the queue a real item.

    Plans written before `merges` existed carry only `variants`, which also holds the
    sweep's chosen canonical, and there is no way to tell from them which name the merge
    consumed — so any name that appears as applied drops the row. The asymmetry is
    deliberate in both directions: an old row cannot prove its merge is still owed, and a
    new row can.
    """
    named = [str(m.get("variant")) for m in (row.get("merges") or [])
             if isinstance(m, dict) and m.get("variant")]
    if named:
        return named
    # A row with no `merges` list names no variant to consume, so EVERY name it
    # carries is as likely to be the one that was merged, canonical included: a
    # report entry `"Session Enrichment Pipeline" -> "Session enrichment"` consumes
    # that directory and leaves an alias, and a plan row that still offers either
    # name describes a merge that cannot be made again.
    return [str(v[0]) for v in (row.get("variants") or []) if isinstance(v, (list, tuple)) and v]


def _row_applied_record(row: dict, applied: dict[str, dict]) -> dict | None:
    """The apply record that consumed one of this row's names, or None.

    Which names count is `_row_merge_variants`' decision, so the count and the packet
    join a plan row to a report the same way. When a row's several names were applied on
    different days the LATEST record is returned: that is the most recent moment the
    queue lost this cluster, which is the date a reader of the row needs.
    """
    if not applied:
        return None
    norm = sweep().normalize_punct
    hits = [applied[norm(v)] for v in _row_merge_variants(row) if norm(v) in applied]
    if not hits:
        return None
    return max(hits, key=lambda r: r["applied_on"] or "")


def suffix_apply_ledger(memory_graph_dir: Path) -> dict[str, dict]:
    """Clusters a SUFFIX plan APPROVED and an apply report has since COMMITTED.

    Keyed by the plan row's own key (`norm_key`, else `canonical`, else `old`), so a
    caller holding the plan population can subtract or annotate it without a second
    normalisation step. This is ONE definition of "already applied", read by the
    count, the packet and the packet's preamble alike: two readings of that phrase is
    how the Hygiene row and the packet came to disagree about who was waiting.

    The intersection is with the plan population on purpose. An apply report names
    every pair its run merged, including the CASE and PUNCT tiers #48 drains nightly,
    and those clusters were never in the human queue — counting them would inflate the
    number that exists to say "a SUFFIX apply happened".
    """
    applied = applied_merges(memory_graph_dir)
    out: dict[str, dict] = {}
    if not applied:
        return out
    for path in sorted(Path(memory_graph_dir).glob(MERGE_QUEUE_PLANS_GLOB)):
        if _plan_date(path.name) is None:
            continue
        for row in _jsonl_rows(path):
            if row.get("tier") != SUFFIX_TIER or row.get("status") != "SAFE":
                continue
            key = row.get("norm_key") or row.get("canonical") or row.get("old")
            if not key:
                continue
            hit = _row_applied_record(row, applied)
            if hit is None:
                continue
            prev = out.get(key)
            if prev is None or (hit["applied_on"] or "") > (prev["applied_on"] or ""):
                out[key] = {"key": key, "canonical": str(row.get("canonical") or ""),
                            "variant": hit["variant"], "applied_on": hit["applied_on"],
                            "report": hit["report"]}
    return out


def merge_queue_report(memory_graph_dir: Path,
                       *,
                       today: dt.date | None = None) -> dict[str, Any]:
    """The two proposal queues that are left for a person — counted, and dated.

    Two members of the entity-resolution fleet write *proposals* and apply
    nothing: #48's suffix tier (`SUFFIX_SAFE` is never passed to `--apply` on
    schedule, per `architecture/autonomy-jobs.md` §Canonicalize) and #67, which
    only ever proposes. That boundary is deliberate. What was not deliberate is
    that the waiting is unwatched: until now the number existed only inside a
    per-run record under `autonomy-runs/<id>/`, a retention-bounded store nobody
    opens unless a human goes looking, so there was no surface where "N clusters
    have waited M days" was ever printed, and with no age bound a cluster the
    gate approved in September was re-presented as fresh in November (#3407).

    Two figures, each carrying the age of its oldest entry:

    `suffix_clusters` — clusters approved but never applied: plan rows of tier
        `SUFFIX_SAFE` whose `status` is `SAFE`. The status filter is
        load-bearing. On the 2026-10-26 tree the tier ALONE matches 63 clusters
        because the 40 the gate refused share the tier and differ only in
        `status` (`SAFE` vs `AMBIGUOUS`), so an unfiltered tier walk counts the
        refused set as waiting — and dates it from `python`, first seen
        2026-09-22, which is a REFUSED cluster.
        The queue is read across the plan files of the NEWEST run DATE, never
        from "the newest file": a run also writes a plan of what it applied, and
        newest-of-the-day is that file, whose suffix-approved count is 0
        (measured 2026-10-31: `entity-merges-2026-10-30-20261030T150213Z.jsonl`,
        109 rows, 0 approved suffix clusters, written a minute after the dry
        plan that holds the 23). The applied plan is a subset of its run's dry
        plan, so a union across one date cannot invent a cluster the dry plan
        lacked.
        A cluster that an apply report has since MERGED is not waiting and is not
        counted here — see `suffix_applied`, which carries that number instead.
        Measured 2026-11-19: the plans of the newest date held 24 approved suffix
        clusters and 12 of them had been committed by the 01:09Z SUFFIX apply, so
        this figure is 12 and not 24.
        Age: the earliest DATED plan in which each waiting cluster appears
        approved; the figure carries the oldest of those.
    `suffix_applied` / `suffix_applied_on` — how many clusters of this tier an
        `entity-merges-applied-*.json` report has committed, and the most recent
        apply DATE among them. The plans and the packet are both assembled from the
        plan files, so before this field existed there was no number anywhere that
        an apply had happened at all: #4196 and #4008 closed asserting "the apply
        has never run" while 12 suffix merges were live in the store (#4369).
    `merge_proposals` — rows of `semantic-proposals-latest.jsonl` whose `action`
        is `merge`. `alias_only` rows are excluded: they ask for an alias, not a
        merge, and reach the same human at a different cost.
        Age: the earliest `first_seen_at` among the merge rows — #67 stamps its
        own proposals, so this queue needs no filename archaeology.

    An absent or empty store yields a zero with an explicit `*_no_data` reason,
    never a missing figure and never an exception: a drained queue and an
    unreadable queue are different claims, and a silent row is precisely how a
    queue of 23 came to read as a queue of none.

    Nothing here is an alarm. A non-empty queue is the designed steady state of
    a human-only merge step; the defect was the un-reported growth. The caller
    must keep these numbers out of the report's exit-code channel, which is
    reserved for counts a job can repair itself.
    """
    graph = Path(memory_graph_dir)
    today = today or dt.datetime.now(dt.timezone.utc).date()

    plans: dict[dt.date, list[Path]] = {}
    for path in graph.glob(MERGE_QUEUE_PLANS_GLOB):
        day = _plan_date(path.name)
        if day is not None:
            plans.setdefault(day, []).append(path)
    newest = max(plans) if plans else None

    # The queue is what is LEFT after the applies, so the apply reports are read
    # alongside the plans (#4369). Measured 2026-11-19: 24 suffix clusters passed as
    # waiting while `entity-merges-applied-2026-11-19-20261119T010911Z.json` had
    # already committed 12 of them, so the row netted to −1 (25 → 24) for an apply of
    # 12, and the closed items #4196 and #4008 could still assert "the apply has
    # never run" because nothing in the human-facing surfaces could see it.
    ledger = suffix_apply_ledger(graph)
    applied_keys = set(ledger)
    applied_dates = [r["applied_on"] for r in ledger.values() if r["applied_on"]]

    first_approved: dict[str, dt.date] = {}
    waiting: set[str] = set()
    refused: set[str] = set()
    any_plan_row = False
    for day in sorted(plans):                        # oldest first, so the first
        for path in sorted(plans[day]):              # date seen is the earliest
            rows = _jsonl_rows(path)
            any_plan_row = any_plan_row or bool(rows)
            for row in rows:
                if row.get("tier") != SUFFIX_TIER:
                    continue
                key = row.get("norm_key") or row.get("canonical") or row.get("old")
                if not key:
                    continue
                if row.get("status") == "SAFE":
                    first_approved.setdefault(key, day)
                    if day == newest:
                        waiting.add(key)
                elif day == newest:
                    refused.add(key)

    # Subtracted after the walk, and against EVERY dated plan rather than the newest
    # one only: a merged cluster drops out of the next day's plan, so an apply read
    # against the newest file alone would become invisible one run after it landed.
    waiting -= applied_keys

    approved_dates = [first_approved[k] for k in waiting if k in first_approved]
    oldest_approved = min(approved_dates) if approved_dates else None
    if not plans:
        suffix_no_data = f"no dated {MERGE_QUEUE_PLANS_PREFIX}*.jsonl plan file"
    elif not any_plan_row:
        suffix_no_data = "no readable row in any plan file"
    else:
        suffix_no_data = None

    proposals_path = graph / MERGE_QUEUE_PROPOSALS_FILENAME
    proposal_rows = _jsonl_rows(proposals_path)
    merge_rows = [r for r in proposal_rows if r.get("action") == "merge"]
    seen = [d for d in (_parse_seen(r.get("first_seen_at")) for r in merge_rows)
            if d is not None]
    oldest_seen = min(seen) if seen else None
    if not proposals_path.exists():
        proposals_no_data = f"{MERGE_QUEUE_PROPOSALS_FILENAME} is absent"
    elif not proposal_rows:
        proposals_no_data = f"{MERGE_QUEUE_PROPOSALS_FILENAME} holds no readable row"
    else:
        proposals_no_data = None

    def _age(day):
        return None if day is None else max(0, (today - day).days)

    return {
        "suffix_clusters": len(waiting),
        "suffix_oldest_date": oldest_approved.isoformat() if oldest_approved else None,
        "suffix_age_days": _age(oldest_approved),
        # The other half of #4369: the row is the only place a SUFFIX apply is
        # visible to a human, so it states what HAS been merged and when, beside
        # what waits. A count that only ever goes down cannot distinguish "12 applied"
        # from "the gate changed its mind", which is how an apply that ran read as
        # "never ran" to the two items that closed on that premise.
        "suffix_applied": len(applied_keys),
        "suffix_applied_on": max(applied_dates) if applied_dates else None,
        # The refused set is counted so the printed figure can say what it
        # EXCLUDED: the most likely misreading of this number is the tier total.
        "suffix_refused": len(refused - waiting),
        "suffix_tier_total": len(waiting | refused),
        "suffix_no_data": suffix_no_data,
        "merge_proposals": len(merge_rows),
        "alias_only": sum(1 for r in proposal_rows if r.get("action") == "alias_only"),
        "proposals_oldest_date": oldest_seen.isoformat() if oldest_seen else None,
        "proposals_age_days": _age(oldest_seen),
        "proposals_no_data": proposals_no_data,
        "plans_scanned": sum(len(v) for v in plans.values()),
        "newest_plan_date": newest.isoformat() if newest else None,
        "measured_on": today.isoformat(),
    }


#: The command a person runs to apply one cluster from the review packet (#4228).
#: #4197 (3ead517a) made naming the tier the ONLY route — an `--apply` with no
#: `--tiers` now refuses and returns 4 — so a list of clusters waiting for a human has
#: to state the tier with every row, and the packet cannot be read as a command to run
#: unattended.
SUFFIX_APPLY_FORM = "--apply --tiers SUFFIX_SAFE"

#: A gate-approved SUFFIX cluster that has waited this long with no decision is
#: overdue (#4228). 30 is the item's contract choice, not a measurement: the ageing
#: threshold is Alan's call, so every surface that uses it names the number it used.
SUFFIX_AGE_THRESHOLD_DAYS = 30

#: The machine-readable home for a human verdict on a gate-approved SUFFIX cluster
#: (#4998). The 2026-11-09 hand-split ruled 12 APPLY and 13 HOLD, and HOLD was never a
#: state anywhere a machine could read it: the ruling existed only as prose in one
#: markdown table, so a pair Alan had decided NOT to merge aged on the same counter as
#: a pair nobody had looked at, printed `OVERDUE` at him every night for four nights,
#: and stayed inside the population a whole-tier apply would merge.
#:
#: TWO copies, one logical record, read by `suffix_hold_rulings`:
#:   * `SHIPPED_SUFFIX_RULINGS_PATH` — the seed, tracked in the tree beside this module.
#:     It has to be: the durable cache the 2026-11-09 record told the operator to make
#:     (`_pipeline/memory-graph/suffix-hold-cache.jsonl`) is not on disk today, because a
#:     ruling kept in a deletable scratch directory is gone the moment the scratch is.
#:   * `<memory_graph_dir>/suffix-rulings.json` — a later ruling, written by a person
#:     beside the plans it concerns. It wins per key and may add keys; the seed is never
#:     rewritten, so a wiped pipeline directory cannot silently un-hold a pair.
SUFFIX_RULINGS_FILENAME = "suffix-rulings.json"
SHIPPED_SUFFIX_RULINGS_PATH = Path(__file__).resolve().parent / SUFFIX_RULINGS_FILENAME
#: The only verdict this module acts on. An APPLY pair needs no row: a merged cluster is
#: already subtracted by the sweep's apply report (#4369), so a row would be redundant.
SUFFIX_HOLD_VERDICT = "HOLD"


def suffix_ruling_key(value: object) -> str:
    """Fold a ruling key for lookup: lowercase, alphanumerics only.

    Both sides of this join are already in the sweep's own space. The packet's key is
    the plan's `norm_key`, which the sweep mints with `normalize_punct(canonical)`
    (`entity-resolution-sweep.py`), and the shipped record's keys were computed with
    that same function rather than typed — so the fold is identity for every key the
    seed carries. It is here for the runtime file a person writes by hand, where
    `Youtube-Content Pipeline` must still land on `youtubecontentpipeline`.
    """
    return re.sub(r"[^0-9a-z]+", "", str(value).casefold())


def _rulings_rows(path: Path) -> list[dict]:
    """The rows of one rulings file, or none. An unreadable file is an empty list.

    Both shapes are accepted: a bare JSON list, or an object with a `rulings` list,
    which is the shape the shipped seed carries because it also carries its provenance
    (`source`, `ruled_on`, `ruled_by`). Never raises — this feeds a report row and one
    malformed file must not take the whole hygiene report down (#3407's rule).
    """
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if isinstance(doc, dict):
        doc = doc.get("rulings")
    return [r for r in doc if isinstance(r, dict)] if isinstance(doc, list) else []


def suffix_hold_rulings(memory_graph_dir: Path | None = None) -> dict[str, dict]:
    """Every pair a human has ruled HOLD, keyed by the packet's own join key.

    Keyed by the folded `key` field (the sweep's cluster key) so a caller holding a
    plan population can test membership without a second normalisation step, and
    missing either way is never fatal: an absent or unparseable file yields the seed,
    and an absent seed yields `{}` — which fails OPEN on the report and fails the apply
    only in the direction of the pre-fix behaviour. That asymmetry is why the seed is
    tracked rather than generated: it is the copy that has to survive.

    This is the ONE reader of the ruling. `suffix_review_packet`, the daily-note line
    that follows from it, and `apply_merges` all ask this function; a ruling read by
    only one of the three is how a report can say "held" while the apply merges it.
    """
    out: dict[str, dict] = {}
    paths = [SHIPPED_SUFFIX_RULINGS_PATH]
    if memory_graph_dir is not None:
        paths.append(Path(memory_graph_dir) / SUFFIX_RULINGS_FILENAME)
    for path in paths:
        for row in _rulings_rows(path):
            if str(row.get("verdict") or "").strip().upper() != SUFFIX_HOLD_VERDICT:
                continue
            key = suffix_ruling_key(row.get("key") or row.get("canonical") or "")
            if key:
                out[key] = {**row, "key": key}
    return out


def _suffix_plan_key(row: dict) -> str:
    """The packet's join key for one plan row: `norm_key`, else canonical, else old."""
    return str(row.get("norm_key") or row.get("canonical")
               or row.get("old") or "").strip()


def _suffix_gate_reasons(row: dict) -> dict[str, str]:
    """One reason string per variant, flattened out of the plan's nested gate dict.

    The plan nests a variant's reason at `gate[variant]["judges"][judge]["reason"]`
    (measured on the live 2026-11-17 plans), one judge per cluster there, and
    `gate[variant]["decision"]` is that judge's own verdict. Flattened because the
    reviewer reads a sentence, not a dict.
    """
    return {
        str(name): "; ".join(
            str(judge.get("reason") or "")
            for judge in ((gate or {}).get("judges") or {}).values()
            if judge.get("reason"))
        for name, gate in (row.get("gate") or {}).items()}


def _suffix_dated_plans(memory_graph_dir: Path) -> dict[dt.date, list[Path]]:
    """Every dated sweep plan file, grouped by the run DATE carried in its name.

    Apply-marker plans are skipped exactly as `_plan_date` skips them, and an undated
    name (`entity-merges-latest.jsonl`, a pointer a run may still be writing) is not a
    document. ONE walk, read by the waiting population, the retracted population and
    the packet's evidence date alike, so all three stand on the same files (#5255).
    """
    plans: dict[dt.date, list[Path]] = {}
    for path in sorted(Path(memory_graph_dir).glob(MERGE_QUEUE_PLANS_GLOB)):
        if MERGE_QUEUE_APPLY_MARKER in path.name:
            continue
        date = _plan_date(path.name)
        if date is not None:
            plans.setdefault(date, []).append(path)
    return plans


def _suffix_safe_rows(plans: dict[dt.date, list[Path]],
                      on_date: dt.date,
                      already_merged: set[str]) -> dict[str, dict]:
    """The tier's SAFE rows of ONE plan date, first-seen first, minus applied clusters.

    Every plan file of that date, not just the last one. A sweep writes several plans
    per run date (measured 2026-11-17: three, at 160037Z/160053Z/160101Z) and the last
    can be a run that EXCLUDED the tier, which rewrites all 66 statuses to AMBIGUOUS
    while leaving the keys alone. `merge_queue_report` counts those keys as waiting
    anyway, so reading only the final file would print a queue of 24 and a packet of 0
    clusters — the two surfaces have to be the same 24.
    `already_merged` is the same set `merge_queue_report` subtracts, so the two surfaces
    cannot disagree about who is waiting — and a row dropped here is a row an apply
    report says is MERGED, never a row that merely aged out.
    """
    safe: dict[str, dict] = {}
    for path in sorted(plans.get(on_date, [])):
        for row in _jsonl_rows(path):
            if row.get("tier") != SUFFIX_TIER or row.get("status") != "SAFE":
                continue
            key = _suffix_plan_key(row)
            if key and key not in already_merged:
                safe.setdefault(key, row)
    return safe


def _suffix_latest_verdict(plans: dict[dt.date, list[Path]],
                           latest: dt.date,
                           key: str) -> dict[str, Any]:
    """What the plans of the NEWEST date say about one cluster key.

    Reads only those plan files, and returns a witness of the reading rather than a
    guess: the row's `status` and `decision`, the per-variant judge reasons, and the
    NAMES OF THE FILES the verdict came from. When the newest date holds no row for the
    key at all, `found` is False and the caller has to say so — "the gate withdrew it"
    and "the gate stopped mentioning it" are different claims, and #5255's retraction
    row must not blur them.
    """
    files = [path.name for path in sorted(plans.get(latest, []))]
    rows = [row for path in sorted(plans.get(latest, []))
            for row in _jsonl_rows(path) if _suffix_plan_key(row) == key]
    named = [row for row in rows if str(row.get("norm_key") or "").strip() == key]
    row = (named or rows or [None])[0]
    if row is None:
        return {"found": False, "status": None, "decision": None,
                "reasons": {}, "files": files, "date": latest.isoformat()}
    return {"found": True,
            "status": str(row.get("status") or ""),
            "decision": str(row.get("decision") or ""),
            "reasons": _suffix_gate_reasons(row),
            "files": files, "date": latest.isoformat()}


def _suffix_waiting_and_retracted(memory_graph_dir: Path,
                                  today: dt.date | None = None) -> tuple[
        list[dict], list[dict], dt.date | None]:
    """(waiting records, retracted records, the plan date the population came from).

    Split out of `suffix_review_packet` so ONE walk of the plans and apply reports can
    feed every population the packet reports — waiting, held, and the departure this
    function adds (#5255). The definition of the waiting population, and the
    subtractions it carries, is documented once on the public `suffix_review_packet`.

    A cluster can leave the waiting population three ways, and the packet named two of
    them: an apply report committed it (`suffix_apply_ledger`, printed as ALREADY
    APPLIED), or a person ruled HOLD (#4998, printed under its own heading). The way
    nobody named is the gate changing its answer. `Subagent` ← `subagent
    system` was the first row to need it: row 1 of `suffix-review-2026-12-16.md` printed
    it as `SUFFIX_JUDGED — every judge: SAME`, OVERDUE, 83 days, while all five plans
    written that day carry it as `AMBIGUOUS` / `SUFFIX_SAFE — semantic gate: review` with
    the judge answering DIFFERENT — and the next packet dropped the row with no retraction
    and no count. `suffix_held_review_records`' reason for existing is the reason for this
    one too: a population that is only subtracted is invisible.

    The comparison is second-newest plan date against newest, which is exactly the pair of
    sweeps two consecutive packets stand on. #60 writes the packet at 04:06 local and #48
    writes the day's first plan at 08:01 (measured 2026-12-16: packet 04:06:29, first plan
    08:01:15; same shape 12-13, -14, -15), so at packet time the newest plan on disk is
    the previous sweep's and the population always comes from that newest date. The
    PREVIOUS packet therefore published the second-newest date's SAFE population, and any
    key that date holds SAFE and the newest no longer does left the queue between the two
    packets — which is the departure a reader of the earlier packet is owed.
    """
    today = today or dt.date.today()
    memory_graph_dir = Path(memory_graph_dir)
    plans = _suffix_dated_plans(memory_graph_dir)
    if not plans:
        return [], [], None
    dates = sorted(plans)
    newest = dates[-1]
    previous = dates[-2] if len(dates) > 1 else None

    # Same keys `merge_queue_report` subtracts, so the two surfaces cannot disagree
    # about who is waiting — and the exclusion is the ledger's, so a row dropped here
    # is a row an apply report says is MERGED, never a row that merely aged out.
    already_merged = set(suffix_apply_ledger(memory_graph_dir))
    newest_safe = _suffix_safe_rows(plans, newest, already_merged)

    first_approved: dict[str, dt.date] = {}
    ever_refused: set[str] = set()
    for date in dates:
        for path in sorted(plans[date]):
            for row in _jsonl_rows(path):
                if row.get("tier") != SUFFIX_TIER:
                    continue
                key = _suffix_plan_key(row)
                if not key:
                    continue
                if row.get("status") == "SAFE" and key not in first_approved:
                    first_approved[key] = date
                if row.get("status") == "REFUSED":
                    ever_refused.add(key)

    waiting: list[dict] = []
    for key, row in newest_safe.items():
        if key not in first_approved or key in ever_refused:
            continue
        first = first_approved[key]
        waiting.append({
            "key": key,
            "canonical": str(row.get("canonical") or row.get("old") or ""),
            "variants": [str(v[0]) for v in (row.get("variants") or [])
                         if isinstance(v, (list, tuple)) and v],
            "gate_decision": str(row.get("decision") or ""),
            "gate_reasons": _suffix_gate_reasons(row),
            "first_approved": first.isoformat(),
            "age_days": (today - first).days,
            "overdue": (today - first).days > SUFFIX_AGE_THRESHOLD_DAYS,
            "apply": SUFFIX_APPLY_FORM,
        })
    waiting.sort(key=lambda r: (r["first_approved"], r["canonical"], r["key"]))

    # The silent departure, PUBLISHED: a key the second-newest date approved (SAFE, not
    # committed by an apply report) which the newest date does not approve. `ever_refused`
    # is deliberately NOT applied here, unlike the waiting list. A key the NEWEST plan
    # marks REFUSED is one of the two shapes of departure this section exists to name —
    # `Ghost` in the fixture is exactly that — and the waiting list's `ever_refused` test
    # is set off by that very newest row, so reusing it here would erase the only case the
    # section is for. `Subagent` ← `subagent system` is the other shape: `AMBIGUOUS` /
    # `semantic gate: review`, judge DIFFERENT, in all five plans of 2026-12-16.
    retracted: list[dict] = []
    if previous is not None:
        previous_safe = _suffix_safe_rows(plans, previous, already_merged)
        for key, row in previous_safe.items():
            if key in newest_safe:
                continue
            first = first_approved.get(key, previous)
            verdict = _suffix_latest_verdict(plans, newest, key)
            retracted.append({
                "key": key,
                "canonical": str(row.get("canonical") or row.get("old") or ""),
                "variants": [str(v[0]) for v in (row.get("variants") or [])
                             if isinstance(v, (list, tuple)) and v],
                "first_approved": first.isoformat(),
                "age_days": (today - first).days,
                "population_date": previous.isoformat(),
                "population_status": str(row.get("status") or ""),
                "population_decision": str(row.get("decision") or ""),
                "population_files": [p.name for p in sorted(plans[previous])],
                "newest_date": verdict["date"],
                "newest_found": verdict["found"],
                "newest_status": verdict["status"],
                "newest_decision": verdict["decision"],
                "newest_reasons": verdict["reasons"],
                "newest_files": verdict["files"],
            })
        retracted.sort(key=lambda r: (r["first_approved"], r["canonical"], r["key"]))

    return waiting, retracted, newest


def _suffix_cluster_records(memory_graph_dir: Path,
                            today: dt.date | None = None) -> list[dict]:
    """The plan-side population in full, before any human ruling is applied to it.

    Split out of `suffix_review_packet` so ONE walk of the plans and apply reports can
    feed every population the packet reports (waiting, held, retracted). The definition
    of the population — and the subtractions it carries — is documented once, on the
    public `suffix_review_packet`; it is not restated here.
    """
    return _suffix_waiting_and_retracted(memory_graph_dir, today=today)[0]


def suffix_review_packet(memory_graph_dir: Path,
                         today: dt.date | None = None, *,
                         hold_rulings: dict[str, dict] | None = None) -> list[dict]:
    """One record per WAITING gate-approved SUFFIX cluster, oldest first (#4228).

    `merge_queue_report` answers "how big is the queue"; this answers "what is in it",
    because a reviewer handed a count of 24 cannot dispose of one. Each record carries
    what a decision needs: the canonical and variant names, the semantic gate's
    decision and its per-judge reasons, the first date the cluster was approved, how
    long it has waited since, and the apply command that drains it.

    The population is `merge_queue_report`'s, re-derived the same way from the same
    files, so the two can never disagree about who is waiting: rows of tier
    SUFFIX_SAFE with status SAFE in the plan that wins the walk (the last
    `_plan_date`-bearing file, apply plans excluded), keyed by `norm_key` then
    canonical then old, first approved in some earlier plan, and never since refused.
    A REFUSED row is the gate having answered no — 42 of the tier as at 2026-11-17 —
    and a person working this packet must never be handed one.

    `SAFE` is the semantic gate's unanimous SAME, which is why every record's
    `gate_decision` reads `SUFFIX_JUDGED — every judge: SAME`. Opens the plan JSONL
    files and the sweep's APPLY REPORTS and nothing else: no `kg.sqlite`, no fact
    directory, no merge.

    A cluster an apply report has committed is NOT a row here (#4369). The plans are
    the only other thing the packet used to read, and a plan keeps a merged cluster in
    its population for as long as the file is on disk, so the 2026-11-19 13:00Z packet
    printed 24 rows of which 12 named a pair the 01:09Z apply had already merged — each
    still headed `OVERDUE` and each ending with the command to re-run the whole tier.
    A queue that never loses a row is not a queue, and a person following its top rows
    would have been told to merge 12 clusters that are already merged.

    A pair a person has ruled HOLD is NOT a row here either (#4998), and this is the
    third subtraction for the same reason as the other two: the gate's `SAFE` says the
    NAMES denote one thing, and it says nothing about whether the two entity
    directories should be joined. The 2026-11-09 hand-split decided that second
    question — 12 APPLY, 13 HOLD — and because the verdict lived only as prose, every
    one of the 10 still-approved HOLD pairs kept printing here as `OVERDUE`, oldest 75
    days, while the one cluster genuinely awaiting a ruling (`Decider Service` ←
    `Decider`, approved 2026-11-11, after the split) sat under the threshold with no
    marker at all. The alarm was asking for ten decisions already made and never named
    the one not made. What this returns is therefore the ACTIONABLE population:
    unapplied, unrefused, unheld. `suffix_held_review_records` is the held population,
    and `suffix_review_summary` counts the two apart.
    """
    held = (suffix_hold_rulings(memory_graph_dir) if hold_rulings is None
            else {suffix_ruling_key(k): v for k, v in hold_rulings.items()})
    return [r for r in _suffix_cluster_records(memory_graph_dir, today=today)
            if suffix_ruling_key(r["key"]) not in held]


def suffix_held_review_records(memory_graph_dir: Path,
                               today: dt.date | None = None, *,
                               hold_rulings: dict[str, dict] | None = None) -> list[dict]:
    """Every standing HOLD ruling, oldest approval first (#4998, #5301).

    The ruling file, not the newest SAFE population, defines this arm. A ruling can
    predate every plan or a pair can have left the plans since it was ruled; both still
    have to be named. Existing waiting/retracted walks supply plan evidence when they
    have it. Otherwise the record is built from the ruling and any historical plan row,
    with explicit no-row/no-approval fields rather than invented approval ages.

    Every record also carries the newest plan verdict (`newest_date`, `newest_found`,
    `newest_status`, `newest_decision`, `newest_reasons`, `newest_files`). A standing
    HOLD therefore cannot be mistaken for work still waiting, and a ruled departure is
    published here rather than in RETRACTED. The ruling itself remains under `ruling`.
    """
    today = today or dt.date.today()
    memory_graph_dir = Path(memory_graph_dir)
    held = (suffix_hold_rulings(memory_graph_dir) if hold_rulings is None
            else {suffix_ruling_key(k): v for k, v in hold_rulings.items()})
    waiting, retracted, newest = _suffix_waiting_and_retracted(
        memory_graph_dir, today=today)
    planned = {r["key"]: r for r in waiting + retracted}
    plans = _suffix_dated_plans(memory_graph_dir)
    out: list[dict] = []
    for key, ruling in held.items():
        rec = dict(planned.get(key) or {})
        if not rec:
            # No current or previous-packet population row: use any historical row for
            # names and approval evidence, folding the join key exactly as the ruling
            # loader does. A pair absent from every plan is still published from its
            # ruling, with no fabricated approval date.
            first = None
            latest_row = None
            for date in sorted(plans):
                rows = [
                    row for path in sorted(plans[date])
                    for row in _jsonl_rows(path)
                    if row.get("tier") == SUFFIX_TIER
                    and suffix_ruling_key(_suffix_plan_key(row)) == key
                ]
                if rows:
                    latest_row = rows[0]
                    if first is None and any(
                            row.get("status") == "SAFE" for row in rows):
                        first = date
            canonical = str((latest_row or {}).get("canonical")
                            or ruling.get("canonical") or key)
            variants = [
                str(v[0]) for v in ((latest_row or {}).get("variants") or [])
                if isinstance(v, (list, tuple)) and v
            ]
            if not variants and ruling.get("variant"):
                variants = [str(ruling["variant"])]
            rec.update({
                "key": key,
                "canonical": canonical,
                "variants": variants,
                "gate_decision": str((latest_row or {}).get("decision") or ""),
                "gate_reasons": _suffix_gate_reasons(latest_row or {}),
                "first_approved": first.isoformat() if first else None,
                "age_days": (today - first).days if first else 0,
                "overdue": False,
                "apply": SUFFIX_APPLY_FORM,
            })
        if "newest_date" not in rec:
            verdict = (_suffix_latest_verdict(plans, newest, key) if newest else {
                "found": False, "status": None, "decision": None,
                "reasons": {}, "files": [], "date": None,
            })
            rec.update({
                "newest_date": verdict["date"],
                "newest_found": verdict["found"],
                "newest_status": verdict["status"],
                "newest_decision": verdict["decision"],
                "newest_reasons": verdict["reasons"],
                "newest_files": verdict["files"],
            })
        rec["ruling"] = ruling
        out.append(rec)
    out.sort(key=lambda r: (
        r["first_approved"] or r["ruling"].get("ruled_on") or "",
        r["canonical"], r["key"]))
    return out


def suffix_retracted_review_records(memory_graph_dir: Path,
                                    today: dt.date | None = None, *,
                                    hold_rulings: dict[str, dict] | None = None) -> list[dict]:
    """Clusters that left the packet because the gate's answer changed (#5255).

    The departure nobody named, stated instead of silently applied. A cluster is in here
    when
    the plan date the PREVIOUS packet stood on approved it (tier SUFFIX_SAFE, status
    SAFE, not committed by an apply report) and the newest plan date no longer does. It
    is NOT in the waiting list and NOT in the held list: a row that leaves because the
    single judge answered DIFFERENT this morning is neither owed work nor a human's
    standing HOLD, and until now it left with no line anywhere — so the person who read
    "`Subagent` ← `subagent system`, OVERDUE, 83 days, apply with the tier command" in
    `suffix-review-2026-12-16.md` was never told the gate had withdrawn it that same
    day, and the packet's own claim that every row was judged SAFE kept standing over a
    row that was not.

    Each record carries the previous population's row (`population_status`,
    `population_decision`, `population_date`) AND the newest verdict (`newest_status`,
    `newest_decision`, `newest_reasons`, `newest_found`) with the plan files both came
    from, so a reader can re-derive the retraction without opening a JSONL. A cluster a
    person has ruled HOLD is excluded here: that departure already names itself, and one
    row cannot belong to two populations that explain it differently.
    """
    held = (suffix_hold_rulings(memory_graph_dir) if hold_rulings is None
            else {suffix_ruling_key(k): v for k, v in hold_rulings.items()})
    return [rec for rec in _suffix_waiting_and_retracted(memory_graph_dir, today=today)[1]
            if suffix_ruling_key(rec["key"]) not in held]


def suffix_review_summary(memory_graph_dir: Path,
                          today: dt.date | None = None, *,
                          hold_rulings: dict[str, dict] | None = None) -> dict:
    """The queue as a reviewer needs it: how many, how long, and where the packet is.

    `over_threshold` counts clusters waiting LONGER than `SUFFIX_AGE_THRESHOLD_DAYS`,
    strictly — a cluster at exactly 30 days is not yet overdue. `oldest_age_days` is
    the age of the longest wait, 0 when nothing waits.
    `derived_plan_date` is the plan date the population was read from (#5255): the
    newest on disk, which is the PREVIOUS sweep's whenever the packet is written before
    the day's plan lands. `retracted` counts the departure nobody named (#5255), beside
    `held`, because a queue figure that only goes down cannot tell an apply and a HOLD
    from the gate changing its answer.

    Every one of those four figures is the ACTIONABLE population only, and `held` is
    reported beside them as its own count rather than folded into any of them (#4998).
    That partition is load-bearing and not cosmetic: `over_threshold` is the sole
    trigger of the daily-note line (`suffix_queue_note` returns None when it is 0), so
    before this split the line fired off the held population and nothing else — four
    consecutive nights, every cluster it nagged about already ruled HOLD, and the age it
    quoted (`oldest_age_days`) was the age of a pair whose wait is over by definition
    because a person has answered it. Subtract the held pairs and today's
    `over_threshold` is 0, which is why the alarm needs no switch of its own.
    """
    # None means the production standing rulings; an explicitly supplied dict (including
    # {}) is the complete population for this read. That boundary keeps isolated fixtures
    # from inheriting the tracked seed while production keeps publishing all standing HOLDs.
    held = (suffix_hold_rulings(memory_graph_dir) if hold_rulings is None
            else {suffix_ruling_key(k): v for k, v in hold_rulings.items()})
    records = suffix_review_packet(memory_graph_dir, today=today, hold_rulings=held)
    held_records = suffix_held_review_records(memory_graph_dir, today=today,
                                              hold_rulings=held)
    retracted_records = suffix_retracted_review_records(memory_graph_dir, today=today,
                                                        hold_rulings=held)
    # Filenames only: the newest plan DATE is a property of the file set, so this costs
    # a glob and no row read, and it stays the ONE definition of the evidence date.
    dates = sorted(_suffix_dated_plans(memory_graph_dir))
    return {
        "waiting": len(records),
        "over_threshold": sum(1 for r in records if r["overdue"]),
        "threshold_days": SUFFIX_AGE_THRESHOLD_DAYS,
        "apply_form": SUFFIX_APPLY_FORM,
        "oldest_age_days": records[0]["age_days"] if records else 0,
        "oldest_first_approved": records[0]["first_approved"] if records else None,
        "held": len(held_records),
        "retracted": len(retracted_records),
        "derived_plan_date": dates[-1].isoformat() if dates else None,
    }


#: #5255: the packet's own words for the plan date its population came from. #60 writes
#: the packet at 04:06 local and #48 writes the day's first plan at 08:01 (measured
#: 2026-12-16: packet 04:06:29, first plan 08:01:15; the same shape on 12-13, -14 and
#: -15), so at packet time the newest plan on disk is always the PREVIOUS sweep's. The
#: header used to print no date at all, so `waiting 83 days` aged against `today` while
#: the verdict printed beside it came from a plan a day old, and a reader had no way to
#: see that the queue they were handed is one sweep behind.
SUFFIX_EVIDENCE_LINE_PREFIX = "Population derived from the plan files of "

#: #5255: the header figure for the departure nobody named, so a row that left because the gate
#: re-answered is counted where an apply and a HOLD are counted.
SUFFIX_RETRACTED_LABEL = "RETRACTED by a later gate verdict"


def _suffix_evidence_line(derived: dt.date | None, today: dt.date) -> str:
    """The header sentence naming the plan date the population was read from.

    Stated in words for the two ways it can be wrong-looking, because both are claims a
    reader must not have to re-derive: EARLIER when the packet is standing on yesterday's
    sweep (the nightly case), LATER if a plan file is somehow dated ahead of the packet.
    The gap is in days and the packet's own date is spelled out, so "one sweep behind" is
    arithmetic the reader can check rather than a tone word.
    """
    if derived is None:
        return (SUFFIX_EVIDENCE_LINE_PREFIX + "NONE: no dated "
                "entity-merges-*.jsonl plan file exists, so no row below has a verdict "
                "behind it")
    if derived == today:
        return SUFFIX_EVIDENCE_LINE_PREFIX + derived.isoformat() \
            + " - this packet's own date"
    gap = (today - derived).days
    if gap > 0:
        return (SUFFIX_EVIDENCE_LINE_PREFIX + derived.isoformat()
                + f" - EARLIER THAN THIS PACKET'S DATE ({today.isoformat()}) by "
                f"{gap} day(s): the packet is written before the day's sweep plan "
                "exists, so every verdict below is the previous sweep's answer and "
                "today's sweep may already have re-answered it")
    return (SUFFIX_EVIDENCE_LINE_PREFIX + derived.isoformat()
            + f" - LATER THAN THIS PACKET'S DATE ({today.isoformat()}) by "
            f"{-gap} day(s): a plan file on disk is dated ahead of this packet")


def write_suffix_review_packet(memory_graph_dir: Path,
                               today: dt.date | None = None,
                               out_dir: Path | None = None, *,
                               hold_rulings: dict[str, dict] | None = None) -> Path:
    """Write the waiting queue as a dated human-readable packet; return its path.

    The queue is gate-approved and still sitting there: 24 clusters as at 2026-11-17,
    the oldest waiting since 2026-09-24, every one already judged SAFE by the semantic
    gate. `architecture/knowledge-graph.md` rule 2 says a SUFFIX merge "is never
    applied on schedule" and the write-chain ends "a SUFFIX merge waits for a human" —
    true, and the corollary was never scheduled: nothing listed the waiting clusters
    with the command a person would run, and the only printed row went to a machine
    directory under `_pipeline/` that no human reads (#4228).

    Every record states `--apply --tiers SUFFIX_SAFE`, so the packet is executable by
    a person and cannot be mistaken for something to run without the tier (#4197
    refuses that). The writer opens the plan JSONL files and the sweep's apply reports
    and writes one markdown file; it never opens `kg.sqlite`, never touches a fact
    directory, and merges nothing — draining the queue stays a human act (#4009).

    The header states what has ALREADY been applied, with its date, so a reader can
    tell a queue that has been worked from one that has never been touched. The
    2026-11-19 13:00Z packet could not: it announced 24 waiting clusters twelve hours
    after 12 of them had been merged, and every one of those 12 rows told the reader to
    run the tier apply that had just run (#4369).

    It now states the third population the same way (#4998): what a person has already
    ruled HOLD, counted beside the applied figure and listed with the ruling's date and
    reason at the foot of the file. A packet that silently dropped 10 of its own rows
    would leave the next reader unable to tell a held cluster from a lost one — which is
    how #4998's predecessor concluded the queue had "no owner".

    The way a row could leave that no section claimed until #5255, and the row that
    proved it was needed, was row 1 of `suffix-review-2026-12-16.md`: `Subagent` <- `subagent
    system`, printed `SUFFIX_JUDGED — every judge: SAME`, OVERDUE, waiting 83 days,
    while all five plan files written that same day carry the pair as `AMBIGUOUS` /
    `SUFFIX_SAFE — semantic gate: review` with the judge answering DIFFERENT. That
    happens by construction and not by bad luck: this file is written at 04:06 local and
    the day's first plan lands at 08:01 (measured 2026-12-16: packet 04:06:29, first plan
    08:01:15), so the population is always the previous sweep's and the next packet drops
    the row with no retraction and no count. So the header now opens by naming the plan
    date the population came from and says in words when that date is earlier than the
    packet's own, carries a `RETRACTED by a later gate verdict` count beside ALREADY
    APPLIED and HELD, and lists each departure under `## Retracted by a later gate
    verdict` with its newest status, gate decision, judge reason and the plan file the
    verdict was read from. A retraction row prints no apply command: it exists to withdraw
    an ask, not to repeat one.
    """
    today = today or dt.date.today()
    # An explicit complete ruling set overrides the tracked seed; None preserves the
    # production default and publishes every standing HOLD (#5392).
    # Public callers may provide rows keyed by display labels or normalized keys. Normalize
    # once at this boundary so explicit sets use the same identity as the plan readers.
    rulings = (suffix_hold_rulings(memory_graph_dir) if hold_rulings is None
               else {suffix_ruling_key(k): v for k, v in hold_rulings.items()})
    # Three public readers, three populations: the numbered rows, the held rows and the
    # retracted rows all come out of the functions a caller outside this file also uses,
    # so the packet can never print a population its own API disagrees with. The evidence
    # date is a property of the file set, so naming it costs a glob and no row read.
    records = suffix_review_packet(memory_graph_dir, today=today, hold_rulings=rulings)
    held_records = suffix_held_review_records(memory_graph_dir, today=today,
                                              hold_rulings=rulings)
    retracted_records = suffix_retracted_review_records(memory_graph_dir, today=today,
                                                        hold_rulings=rulings)
    plan_dates = sorted(_suffix_dated_plans(memory_graph_dir))
    derived = plan_dates[-1] if plan_dates else None
    ledger = suffix_apply_ledger(memory_graph_dir)
    applied_dates = sorted({r["applied_on"] for r in ledger.values() if r["applied_on"]})
    dest = Path(out_dir) if out_dir is not None else Path(memory_graph_dir)
    path = dest / f"suffix-review-{today.isoformat()}.md"
    overdue = [r for r in records if r["overdue"]]
    oldest = records[0]["age_days"] if records else 0
    lines = [
        f"# SUFFIX_SAFE review packet - {today.isoformat()}",
        "",
        _suffix_evidence_line(derived, today),
        "",
        f"{len(records)} gate-approved SUFFIX cluster(s) are waiting for a person. "
        f"{len(overdue)} of them have waited more than "
        f"{SUFFIX_AGE_THRESHOLD_DAYS} days; the oldest has waited {oldest}. "
        "Oldest first.",
        "",
        f"{len(ledger)} cluster(s) of this tier are ALREADY APPLIED"
        + (f" - most recent apply {applied_dates[-1]}" if applied_dates else ""),
        "",
        f"{len(held_records)} cluster(s) of this tier are HELD by a human ruling"
        + (f" - not waiting, not applicable; ruled by {held_records[0]['ruling'].get('ruled_by', 'a person')}"
           f" on {held_records[0]['ruling'].get('ruled_on', 'unknown date')}"
           if held_records else ""),
        "",
        f"{len(retracted_records)} cluster(s) of this tier are {SUFFIX_RETRACTED_LABEL}"
        + (f" - not waiting; {retracted_records[0]['population_date']} approved "
           f"{len(retracted_records)} of them and the newest plans "
           f"({retracted_records[0]['newest_date']}) no longer do"
           if retracted_records else " - none since the previous packet"),
        "",
        "Every numbered cluster below is status SAFE in the plan files named above, and",
        "the decision printed beside each row is the verdict that made it so.",
        *(["A cluster the newest plans no longer approve without a HOLD ruling is NOT in",
           "this list: it is in the retraction section at the foot of the file."]
          if retracted_records else []),
        "The rule is that a SUFFIX merge is never",
        "applied on schedule",
        "(`architecture/knowledge-graph.md` rule 2), so each one waits here until a",
        f"person runs `{SUFFIX_APPLY_FORM}` for it. Writing this packet applied",
        "nothing: it opens the entity-merge plan files and the apply reports that",
        "say which clusters have already been merged, never the store.",
        "",
    ]
    for i, rec in enumerate(records, start=1):
        variants = ", ".join(f"`{v}`" for v in rec["variants"]) or "(none named)"
        lines.append(f"{i}. `{rec['canonical']}` <- {variants}")
        lines.append(
            f"   - gate decision: {rec['gate_decision'] or '(none recorded)'}; "
            f"first approved {rec['first_approved']}; waiting {rec['age_days']} days"
            + (" - OVERDUE" if rec["overdue"] else ""))
        for name, reason in sorted(rec["gate_reasons"].items()):
            lines.append(f"   - judge reason ({name}): {reason}")
        lines.append(f"   - to apply: `{SUFFIX_APPLY_FORM}`")
        lines.append("")
    if held_records:
        lines += [
            "## Held by a human ruling",
            "",
            "Not waiting. The semantic gate agreed the two NAMES denote one system, and a",
            "person then decided the two entity directories must still stay apart - a",
            "skill versus the run it defines, a mechanism versus the service implementing",
            "it, a crate versus the library holding it. Those pairs are excluded from every",
            f"count and every age above, and `{SUFFIX_APPLY_FORM}` will not merge them:",
            "the apply reads the same rulings record this section is generated from",
            "(#4998).",
            "",
        ]
        for i, rec in enumerate(held_records, start=1):
            ruling = rec["ruling"]
            variants = ", ".join(f"`{v}`" for v in rec["variants"]) or "(none named)"
            lines.append(f"{i}. `{rec['canonical']}` <- {variants}")
            lines.append(
                f"   - {ruling.get('verdict', 'HOLD')}"
                + (f" by {ruling['ruled_by']}" if ruling.get("ruled_by") else "")
                + (f" on {ruling['ruled_on']}" if ruling.get("ruled_on") else ""))
            if rec.get("first_approved"):
                lines.append(
                    f"   - first approved {rec['first_approved']}, "
                    f"approved {rec['age_days']} days ago")
            else:
                lines.append("   - no plan row approves this pair; the standing ruling is the evidence")
            if rec["newest_found"]:
                lines.append(
                    f"   - newest plan files ({rec['newest_date']}): status "
                    f"{rec['newest_status'] or '(blank status)'}, gate decision "
                    f"\"{rec['newest_decision'] or '(none recorded)'}\"; the standing HOLD, "
                    "not this verdict, decides whether to merge")
            else:
                lines.append(
                    f"   - no row in the newest plan files ({rec['newest_date']}); "
                    "the standing HOLD is the only decision")
            if ruling.get("reason"):
                lines.append(f"   - why: {ruling['reason']}")
            lines.append("")
    if retracted_records:
        pop_date = retracted_records[0]["population_date"]
        new_date = retracted_records[0]["newest_date"]
        lines += [
            "## Retracted by a later gate verdict",
            "",
            "Not waiting, and not a decision anybody made. Every cluster below was",
            f"approved in the plan files of {pop_date} - the population the packet before",
            f"this one stood on - and the newest plan files ({new_date}) no longer mark it",
            "SAFE. The gate answered a different way this time, and the gate is ONE judge",
            "today (`secondary_enabled: false`), so an unstable pair can leave the queue",
            "and come back on a later night. This is the departure no section used to",
            "claim (#5255): a person who read one of these rows as `OVERDUE` in an earlier",
            "packet is not being asked to merge it now, because the newest plan no longer",
            "offers it and the tier apply works from that plan. Nothing here was applied",
            "and nothing was ruled on.",
            "",
        ]
        for i, rec in enumerate(retracted_records, start=1):
            variants = ", ".join(f"`{v}`" for v in rec["variants"]) or "(none named)"
            lines.append(f"{i}. `{rec['canonical']}` <- {variants}")
            lines.append(
                f"   - in the population of {rec['population_date']}: status "
                f"{rec['population_status']}, gate decision "
                f"\"{rec['population_decision'] or '(none recorded)'}\" "
                f"({', '.join(rec['population_files']) or 'no plan file of that date'})")
            if rec["newest_found"]:
                lines.append(
                    f"   - newest plans ({rec['newest_date']}): status "
                    f"{rec['newest_status'] or '(blank status)'}, gate decision "
                    f"\"{rec['newest_decision'] or '(none recorded)'}\" "
                    f"({', '.join(rec['newest_files'])})")
            else:
                lines.append(
                    f"   - newest plans ({rec['newest_date']}): NO ROW for this cluster "
                    f"({', '.join(rec['newest_files']) or 'no plan file of that date'}) "
                    "- the sweep stopped proposing it")
            for name, reason in sorted(rec["newest_reasons"].items()):
                if reason:
                    lines.append(f"   - judge reason ({name}): {reason}")
            lines.append(
                f"   - first approved {rec['first_approved']}; {rec['age_days']} days old "
                f"as of {today.isoformat()}, which is how long a person had been asked")
            lines.append("")
    dest.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    return path

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--items", action="store_true", help="list contaminated dirs")
    ap.add_argument("--baseline", type=Path, default=None,
                    help=f"entity-dir baseline to diff against (default: {BASELINE_PATH})")
    ap.add_argument("--write-baseline", action="store_true",
                    help="store today's entity-dir set as the reference regrowth diffs against, and stop")
    args = ap.parse_args()
    if args.items:
        c = contamination()
        for it in c["items"]:
            for name, slot in it["foreign"].items():
                print(f"{it['dir']!r:40} holds {slot['facts']:>3} fact(s) for {name!r}  ({', '.join(slot['files'])})")
        print(f"\n{c['dirs']} dirs, {c['foreign_facts']} foreign facts, by tier {c['by_tier']}")
        return
    if args.write_baseline:
        rec = write_baseline(baseline_path=args.baseline)
        print(f"wrote baseline {rec['path']}: {rec['dirs']:,} entity dirs at {rec['captured_at']}")
        return
    s = snapshot(days=args.days, baseline_path=args.baseline)
    if args.json:
        print(json.dumps(s, indent=2))
        return
    c, n, r = s["contamination"], s["near_duplicates"], s["regrowth"]
    u = s["untagged"]
    print("Knowledge-graph hygiene")
    print(f"  contamination   {c['dirs']:>6} dirs hold {c['foreign_facts']} facts about another entity  {c['by_tier']}")
    print(f"  untagged        {u['facts']:>6} fact records carry no entity tag "
          f"({u['share_pct']}% of {u['records']:,} parsed, {u['dirs']} dirs, "
          f"{u['files']} files; floor {u['floor_pct']}%"
          f"{' — EXCEEDED' if u['over_floor'] else ''})")
    print(f"  near-duplicates {n['clusters']:>6} clusters over {n['dirs']} dirs  {n['by_tier']}")
    print(f"  regrowth        {describe(r)}  {r['by_tier']}")
    pv = s.get("provenance") or {}
    if "facts" in pv:
        print(provenance_cli_line(pv))


if __name__ == "__main__":
    main()
