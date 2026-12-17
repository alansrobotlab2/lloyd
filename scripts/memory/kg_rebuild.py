#!/usr/bin/env python3
"""Rebuild the fact tree from the vault, then swap it in behind a gate.

Two defects in the current tree cannot be repaired, only re-extracted:

  * 0.37% of 205,573 facts carry `created_at` and `source_doc`. Nothing else
    can be dated, attributed, or selectively reverted.
  * 15,825 fact files hold duplicate fact IDs, because the extractor
    restarted its numbering on every run. Anything that addresses a fact by
    ID acts on whichever it finds first.

Repairing those in place means inventing provenance for facts whose source is
unknown, which is worse than not having it. Re-extracting is honest: every
fact in the new tree came from a named document at a known time.

The extraction writes to a SEPARATE tree and a SEPARATE store (LLOYD_FACTS_ROOT
/ LLOYD_KG_DB), so the live system keeps serving throughout. Nothing swaps until
`gate` passes.

    kg_rebuild.py freeze     # pause writers, snapshot, record the before-state
    kg_rebuild.py export     # carry over what re-extraction cannot reproduce
    kg_rebuild.py extract    # the long part; resumable, safe to re-run
    kg_rebuild.py import     # apply the carry-over to the new tree
    kg_rebuild.py gate       # every check, as JSON. Refuses to lie.
    kg_rebuild.py swap       # two renames + reindex. Requires a passing gate.
    kg_rebuild.py rollback   # reverse the renames, restore the store
    kg_rebuild.py status     # where a run got to
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
LLOYD = HERE.parent.parent
sys.path.insert(0, str(LLOYD))
sys.path.insert(0, str(HERE))

from app.paths import (  # noqa: E402
    EVAL_BASELINES_DIR, PIPELINE_DIR, VAULT_DERIVED_ROOT, VAULT_FACTS_ROOT, VAULT_KG_DB,
)
from app.kg_store import (  # noqa: E402
    CARRY_EDGE_ORIGINS, KGStore, attribution_counts, canonical_edge_type)
from app.data_root import vault_root
from _invocation import invocation_ledger  # noqa: E402
# The extractor writes this index (as a subprocess, with LLOYD_CONTENT_HASHES
# pointed here) and this module reads it, so the rule for what one of its entries
# means lives with the writer and is imported, not restated (#1151).
from content_hasher import count_extracted  # noqa: E402

REBUILD_FACTS = VAULT_DERIVED_ROOT / "facts-rebuild"
REBUILD_DB = VAULT_DERIVED_ROOT / "kg-rebuild.sqlite"
RUN_ROOT = PIPELINE_DIR / "backups"
MEMORY_GRAPH = PIPELINE_DIR / "memory-graph"
STATE_PATH = VAULT_DERIVED_ROOT / "rebuild-state.json"

# The gate. Every one of these must hold before the new tree replaces the old.
# `eval_*` compare against the numbers recorded by `freeze`.
GATE = {
    # Every row attributed: it names a source_doc OR carries the writer's
    # session_id (`app.kg_store.ATTRIBUTED_SQL`). Enforced as an integer
    # comparison by `provenance_check`, never as a rounded share (#5281).
    "provenance_pct": 100.0,
    "duplicate_id_files": 0,
    "contamination_dirs": 0,
    "junk_entity_dirs": 0,
    "node_coverage_pct": 30.0,     # was 14% before the extractor emitted edges
    "corpus_coverage_pct": 98.0,   # documents actually extracted, of the corpus
    "eval_mrr_slack": 0.0,         # may not fall below the frozen baseline
    "eval_ndcg_slack": 0.0,
    "eval_category_regression": 0.05,
}


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(_drop=(), **kw) -> dict:
    """Merge `kw` into rebuild-state.json, removing `_drop` first.

    The merge is the point of the function, and it is also why a key that means
    "this run is special" has to be removable: `forced` written by an overriding
    swap would otherwise sit in the file through the next clean swap and relabel
    that one as an override too. `_drop` is positional-by-name rather than a
    second function so the write, the mkdir and `updated_at` stay in one place.
    """
    state = load_state()
    for key in _drop:
        state.pop(key, None)
    state.update(kw)
    state["updated_at"] = _now()
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")
    return state


def _rebuild_env() -> dict:
    """Environment that points every child process at the REBUILD tree."""
    return dict(os.environ,
                LLOYD_FACTS_ROOT=str(REBUILD_FACTS),
                LLOYD_KG_DB=str(REBUILD_DB))


def _venv_python() -> str:
    return str(LLOYD / ".venvs" / "lloyd" / "bin" / "python")


# ── freeze ───────────────────────────────────────────────────────────────────

PAUSED_TASKS = (24, 48, 74)


def cmd_freeze(args) -> int:
    """Stop the writers, snapshot, and record what we are measured against."""
    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = RUN_ROOT / f"rebuild-{ts}"
    run_dir.mkdir(parents=True, exist_ok=True)

    st = KGStore(VAULT_KG_DB)
    before = st.stats()
    backup = st.backup(run_dir / "kg-before.sqlite")
    st.export_json(run_dir / "json-before")
    st.close()
    print(f"store snapshot: {backup}  {before}")

    paused = []
    for task_id in PAUSED_TASKS:
        for path in (vault_root() / "autonomy").glob(f"{task_id}-*.md"):
            text = path.read_text(encoding="utf-8")
            if "\nstatus: paused\n" in text:
                paused.append({"task": task_id, "path": str(path), "was": "paused"})
                continue
            import re
            new, n = re.subn(r"^status: .*$", "status: paused", text, count=1, flags=re.M)
            if n and not args.dry_run:
                path.write_text(new, encoding="utf-8")
            was = re.search(r"^status: (.*)$", text, re.M)
            paused.append({"task": task_id, "path": str(path),
                           "was": was.group(1) if was else "?"})
            print(f"  paused #{task_id} ({path.name}, was {was.group(1) if was else '?'})")

    # The write flag `_fact_add` reads. A chat turn can still add a fact while
    # the rebuild runs; without this it lands in a tree about to be renamed.
    if not args.dry_run and not args.keep_writes:
        _set_write_enabled(False)

    # A dry run has paused nothing, so it must not leave a state file saying it
    # did: `unfreeze`, `rollback` and `swap` read that list back and act on it.
    if args.dry_run:
        print(f"\ndry run: nothing paused, no state written (snapshot at {run_dir})")
        return 0

    # The baseline is the graph being replaced, however little is left of it.
    # After 2026-09-22's deletion the live store held 30 entities and no edges,
    # and the eval refuses an empty corpus by default — so the baseline came
    # back empty and `gate` could never pass. Scoring the no-graph state on
    # purpose is the honest "before": the rebuild must at least beat it.
    # `rebuild-after` never gets this allowance.
    baseline = _run_eval("rebuild-before", run_dir, allow_empty_corpus=True)
    state = save_state(run_dir=str(run_dir), frozen_at=_now(),
                       store_before=before, paused=paused,
                       eval_before=baseline, ledger=invocation_ledger())
    (run_dir / "freeze.json").write_text(json.dumps(state, indent=2))
    print(f"\nfrozen. run dir: {run_dir}")
    print(f"baseline: MRR {baseline.get('mrr_doc')} NDCG@10 {baseline.get('ndcg10')}")
    return 0


def _set_write_enabled(enabled: bool) -> None:
    """Flip `knowledge_graph.write_enabled` in config.yaml."""
    import yaml
    from app.atomic_io import atomic_write_text
    path = LLOYD / "config.yaml"
    text = path.read_text(encoding="utf-8")
    data = yaml.safe_load(text) or {}
    data.setdefault("knowledge_graph", {})["write_enabled"] = enabled
    # Rewrite only that key, so the file's comments survive.
    import re
    if re.search(r"^knowledge_graph:", text, re.M):
        text = re.sub(r"(^knowledge_graph:\n(?:[ \t]+.*\n)*?[ \t]+write_enabled: )\w+",
                      lambda m: m.group(1) + ("true" if enabled else "false"),
                      text, count=1, flags=re.M)
    else:
        text = text.rstrip("\n") + (
            "\n\n# Fact writes through the fact_add MCP tool. The rebuild sets this\n"
            "# false so a chat turn cannot add a fact to a tree about to be renamed.\n"
            f"knowledge_graph:\n  write_enabled: {'true' if enabled else 'false'}\n")
    atomic_write_text(path, text)
    print(f"  config.yaml knowledge_graph.write_enabled = {enabled}")


def _text_hash(text: str) -> str:
    """Same hash facts_idx stores, so a carried-over fact can be looked up."""
    import hashlib
    return hashlib.sha256((text or "").strip().lower().encode("utf-8")).hexdigest()[:16]


def _carryover_entities(st, entity: str) -> tuple:
    """The names a carried-over fact may be stored under.

    `fact_add` runs the entity through `_resolve_entity`, so the name a fact
    is exported under is not always the name it lands under.
    """
    names = [entity]
    try:
        canonical = st.aliases.resolve(entity)
        if canonical and canonical not in names:
            names.append(canonical)
    except Exception:
        pass
    return tuple(names)


def _carryover_present(st, fact: dict) -> bool:
    """Whether this carried-over fact is already in the target store.

    Matched on the fact's text hash and its entity **case-insensitively**.
    Case is the whole reason this is not an equality test: a rebuild builds
    its entity registry from extraction, and the export deliberately leaves
    behind the case and punctuation aliases on the grounds that the
    resolution sweep re-derives them. So the same fact exported under
    `AutoResearch` lands under `autoresearch`, and `QMD` under `qmd`. On the
    2026-09-03 rebuild that read as 21 carried-over facts missing from an
    import that dropped none, and the gate that guards the swap failed on
    facts that were sitting right there under another capitalisation.
    Folding case is what the alias layer exists to do; doing it here keeps
    the check honest until the sweep has run.
    """
    names = _carryover_entities(st, fact.get("entity", ""))
    lowered = tuple(n.lower() for n in names)
    rows = st._query(
        "SELECT 1 FROM facts_idx WHERE text_hash=? AND LOWER(entity) IN (%s) LIMIT 1"
        % ",".join("?" * len(lowered)),
        (_text_hash(fact.get("fact") or ""), *lowered))
    return bool(rows)


def _junk_named(facts: list) -> int:
    """Carry-over facts whose entity the junk predicate legitimately refuses."""
    from app.entity_naming import looks_like_junk_entity
    return sum(1 for f in facts
               if looks_like_junk_entity(f.get("entity", ""), f.get("source_doc")))


def _carryover_edge_present(st, edge: dict) -> bool:
    """Whether a carried-over edge is an ACTIVE row in the target store.

    Matched on (source, target, type) with the type folded through
    `canonical_edge_type`, because that triple is what the store's unique active
    index keys on (`app/kg_store.py:133`) and what `edges.add` itself looks up
    before inserting (`:709`). Matching the exported spelling would report a
    carried `related-to` edge as missing while its row sits right there as
    `related_to` — #1161's fragmentation re-imported as a gate that cannot pass.
    """
    src = (edge.get("source") or "").strip()
    tgt = (edge.get("target") or "").strip()
    typ = canonical_edge_type(edge.get("type") or "")
    if not src or not tgt or not typ:
        return False
    return st.edges.find_active(src, tgt, typ) is not None


def _corpus_size() -> int:
    """How many documents the allow-list selects. The denominator for
    corpus coverage — read from the same code the extractor uses, so the
    two cannot drift."""
    import importlib.util
    ngm = HERE / "next-gen-memory"
    if str(ngm) not in sys.path:
        sys.path.insert(0, str(ngm))     # nightly_extraction imports its siblings by name
    spec = importlib.util.spec_from_file_location(
        "ne_corpus", ngm / "nightly_extraction.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ne_corpus"] = mod
    spec.loader.exec_module(mod)
    return len(mod.NightlyExtraction()._eligible_files(full_mode=True))


def _run_eval(label: str, run_dir: Path, *, allow_empty_corpus: bool = False,
              env: dict | None = None) -> dict:
    """Run the retrieval eval. `env=None` measures whatever is live now; the
    gate passes `_rebuild_env()` so it measures the tree it is about to swap in."""
    try:
        out = subprocess.run(
            [_venv_python(), str(LLOYD / "eval" / "run_eval.py"),
             "--label", label, "--notes", f"kg rebuild: {label}",
             *(["--allow-empty-corpus"] if allow_empty_corpus else [])],
            cwd=str(LLOYD), capture_output=True, text=True, timeout=1800, env=env)
        if out.returncode != 0:
            print(f"  [eval] failed rc={out.returncode}: {out.stderr[-500:]}")
            return {}
        # run_eval.py inherits this environment, so it resolves the same data root.
        newest = max(EVAL_BASELINES_DIR.glob(f"{label}-*.json"),
                     key=lambda p: p.stat().st_mtime)
        rec = json.loads(newest.read_text())
        shutil.copy2(newest, run_dir / newest.name)
        summary = rec.get("summary", {})
        return {**summary.get("overall", {}),
                "by_category": summary.get("by_category", {}),
                "matches_production_defaults": rec.get("matches_production_defaults"),
                "file": str(newest)}
    except Exception as exc:
        print(f"  [eval] {type(exc).__name__}: {exc}")
        return {}


# ── export ───────────────────────────────────────────────────────────────────

CARRY_PROVENANCE = ("STATED", "INFERRED", "AMBIGUOUS")


def cmd_export(args) -> int:
    """Collect what re-extraction cannot reproduce."""
    state = load_state()
    run_dir = Path(state.get("run_dir") or (RUN_ROOT / f"rebuild-{dt.datetime.now(dt.timezone.utc):%Y%m%dT%H%M%SZ}"))
    out = run_dir / "carryover"
    out.mkdir(parents=True, exist_ok=True)

    st = KGStore(VAULT_KG_DB)

    # (a) Hand-stated and inferred facts. The extractor will never produce
    #     these: they came from a conversation, not a document.
    rows = st._query(
        "SELECT * FROM facts_idx WHERE provenance IN (?,?,?) OR source_doc LIKE '%session%'",
        CARRY_PROVENANCE)
    facts = [{k: r[k] for k in r.keys()} for r in rows]
    (out / "facts.json").write_text(json.dumps(facts, indent=2, default=str))

    # (b) Experiment records, verbatim — written by the autoresearch worker,
    #     not extracted from anything.
    exp_src = VAULT_FACTS_ROOT / "Experiments"
    n_exp = 0
    if exp_src.is_dir():
        shutil.copytree(exp_src, out / "Experiments", dirs_exist_ok=True)
        n_exp = sum(1 for _ in (out / "Experiments").rglob("*.md"))

    # (c) Aliases a human or a judge decided. Case and punct aliases are
    #     mechanical and the sweep will re-derive them.
    aliases = [a for a in st.aliases.rows() if a["kind"] in ("semantic", "suffix", "manual")]
    (out / "aliases.json").write_text(json.dumps(aliases, indent=2, default=str))

    # (d) Review state: judge verdicts, ambiguous reports, applied merges.
    review = out / "review"
    review.mkdir(exist_ok=True)
    n_review = 0
    for pattern in ("semantic-verdicts*.jsonl", "semantic-proposals*.jsonl",
                    "entity-ambiguous-*.md", "entity-merges-applied-*.json",
                    "entity-merges-reverted-*.json", "graph-baseline.json",
                    "junk-entities-review.json"):
        for p in MEMORY_GRAPH.glob(pattern):
            if p.is_file():
                shutil.copy2(p, review / p.name)
                n_review += 1

    # (e) Stated edges. Extracted ones are re-derived; a stated edge is a claim
    #     someone made. The origin list is kg_store's, not a literal here, so a
    #     writer that stamps a carried origin cannot silently fall outside it.
    edges = [e for e in st.edges.all(include_expired=False)
             if (e.get("provenance") or "") in CARRY_PROVENANCE
             or (e.get("origin") or "") in CARRY_EDGE_ORIGINS]
    (out / "edges.json").write_text(json.dumps(edges, indent=2, default=str))
    st.close()

    manifest = {"exported_at": _now(), "facts": len(facts), "experiments_files": n_exp,
                "aliases": len(aliases), "review_files": n_review, "edges": len(edges)}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2))
    save_state(run_dir=str(run_dir), carryover=str(out), export=manifest)
    print(json.dumps(manifest, indent=2))
    print(f"\ncarry-over: {out}")
    return 0


# ── extract ──────────────────────────────────────────────────────────────────

def _hashed_count() -> int:
    """Documents the rebuild has extracted END TO END.

    A failed extraction is deliberately not hashed, and since #1151 neither is a
    truncated one recorded as done: an entry can carry a coverage offset and
    `complete: false`, meaning the chunk budget stopped mid-document and the tail
    is owed. `file_count` counts those entries too, so reading the scalar here
    would let the gate's corpus-coverage check pass on unread tails — the defect
    #1151 exists to end, re-imported at the seam that promotes a whole rebuilt
    tree. `count_extracted` is that rule, and both this helper and the gate's
    `extracted` figure go through it, so the two can never disagree.
    """
    try:
        return count_extracted(json.loads(
            (VAULT_DERIVED_ROOT / "rebuild-content-hashes.json").read_text()))
    except Exception:
        return 0


def cmd_extract(args) -> int:
    """Extract the corpus into the rebuild tree.

    Resumable: the content-hash index lives with the rebuild, so a re-run
    continues where it stopped AND retries whatever failed — a failed
    document is never hashed.

    Runs up to `--passes` times, stopping early when a pass extracts nothing
    new. Individual documents time out under concurrency (3 of the first 533
    at 8 workers, all 120s LLM timeouts on long documents), and each of those
    is a document the gate's 98% coverage floor would otherwise block the
    swap on. Sweeping them up is mechanical, so it should not be manual.
    """
    REBUILD_FACTS.mkdir(parents=True, exist_ok=True)
    # Provision the rebuild database HERE, by name. The extractor reaches it
    # through the module-level `store()`, which since #1236 refuses an absent
    # path instead of letting sqlite invent one — and the extractor's
    # `except StoreUnavailable` only warns and skips indexing, so an
    # unprovisioned rebuild would quietly produce a corpus with no edges.
    KGStore(REBUILD_DB).close()
    env = _rebuild_env()
    # A hash index of its own, or the rebuild would skip every file the LIVE
    # tree has already extracted.
    env["LLOYD_CONTENT_HASHES"] = str(VAULT_DERIVED_ROOT / "rebuild-content-hashes.json")

    print(f"  LLOYD_FACTS_ROOT={REBUILD_FACTS}")
    print(f"  LLOYD_KG_DB={REBUILD_DB}")

    rc = 0
    t_all = time.perf_counter()
    for attempt in range(1, max(1, args.passes) + 1):
        before = _hashed_count()
        cmd = [_venv_python(), "nightly_extraction.py", "--full",
               "--workers", str(args.workers)]
        if args.limit:
            cmd += ["--limit", str(args.limit)]
        print(f"\n== pass {attempt}/{args.passes} — {before:,} documents extracted so far ==")
        print(f"$ {' '.join(cmd)}")
        t0 = time.perf_counter()
        proc = subprocess.run(cmd, cwd=str(HERE / "next-gen-memory"), env=env)
        rc = proc.returncode
        after = _hashed_count()
        gained = after - before
        print(f"   pass {attempt}: rc={rc}, +{gained:,} documents in {time.perf_counter() - t0:.0f}s")
        if rc != 0:
            print("   stopping: the extractor exited non-zero")
            break
        if gained == 0:
            print("   stopping: nothing new extracted — retries are not making progress")
            break
        if args.limit:
            break     # a bounded run is a bounded run

    st = KGStore(REBUILD_DB)
    stats = st.stats()
    st.close()
    extracted = _hashed_count()
    corpus = _corpus_size()
    save_state(extract_last_rc=rc,
               extract_elapsed_s=round(time.perf_counter() - t_all, 1),
               extracted=extracted, corpus=corpus,
               rebuild_stats=stats)
    pct = round(100.0 * extracted / corpus, 2) if corpus else 0.0
    print(f"\nrc={rc} in {time.perf_counter() - t_all:.0f}s")
    print(f"corpus coverage: {extracted:,}/{corpus:,} = {pct}% "
          f"(gate wants >= {GATE['corpus_coverage_pct']}%)")
    print(f"rebuild store: {stats}")
    if pct < GATE["corpus_coverage_pct"]:
        print(f"\n{corpus - extracted:,} documents still unextracted. Re-run `extract` "
              "to retry them; if the count stops moving, the failures are not transient "
              "and want looking at (check the log for `FAILED:`).")
    return rc


# ── import ───────────────────────────────────────────────────────────────────

def cmd_import(args) -> int:
    """Apply the carry-over to the rebuilt tree.

    Runs as a SUBPROCESS under LLOYD_FACTS_ROOT / LLOYD_KG_DB rather than
    reloading modules in place. `app.paths` reads those at import time and a
    dozen modules capture its constants into their own globals, so
    importlib.reload leaves some of them still pointed at the live tree —
    which for this step would mean writing the carried-over facts into the
    tree that is about to be quarantined.
    """
    state = load_state()
    carry = Path(state.get("carryover") or "")
    if not carry.is_dir():
        print("no carry-over export found; run `export` first", file=sys.stderr)
        return 2
    if not REBUILD_FACTS.is_dir():
        print(f"no rebuild tree at {REBUILD_FACTS}; run `extract` first", file=sys.stderr)
        return 2

    proc = subprocess.run(
        [_venv_python(), str(Path(__file__).resolve()), "_import_worker", "--carryover", str(carry)],
        cwd=str(LLOYD), env=_rebuild_env(), capture_output=True, text=True)
    sys.stdout.write(proc.stdout)
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr)
        return proc.returncode

    try:
        stats = json.loads(proc.stdout.strip().splitlines()[-1])
    except Exception:
        stats = {"parsed": False}
    st = KGStore(REBUILD_DB)
    save_state(import_stats=stats, rebuild_stats=st.stats())
    st.close()
    return 0


def cmd_import_worker(args) -> int:
    """The body of `import`, running with the rebuild env already applied.

    Every path this touches resolves through app.paths, which read the env
    at import — so `fact_add` here writes into the rebuild tree and the
    rebuild store, with no reloading and no globals left behind.

    `configure`, not `store`: this command BUILDS the rebuild store, and since
    #1236 the reader refuses an absent database instead of letting sqlite
    invent one. `configure` provisions it and still installs it as this
    process's default, which is what routes `fact_add` into the rebuild.
    """
    from app.kg_store import configure
    from app.paths import VAULT_FACTS_ROOT as ROOT, VAULT_KG_DB
    import agent_mcp.facts as facts_mod

    carry = Path(args.carryover)
    if ROOT.name != "facts-rebuild":
        print(f"refusing: LLOYD_FACTS_ROOT is {ROOT}, not the rebuild tree", file=sys.stderr)
        return 2

    st = configure(VAULT_KG_DB)
    stats = {"facts": 0, "already_present": 0, "rejected_junk": 0, "dropped": 0,
             "aliases": 0, "edges": 0, "edges_dropped": 0, "experiments": 0}
    dropped: list = []
    dropped_edges: list = []

    # Facts go back through fact_add so they get the new ID scheme and land in
    # the new tree's files, rather than being copied in as raw markdown.
    #
    # These are the facts re-extraction CANNOT reproduce — they came from a
    # conversation. A junk entity name is a legitimate refusal; anything else
    # is a fact about to be lost, and fails the import rather than becoming a
    # line in a stats dict.
    for f in json.loads((carry / "facts.json").read_text()):
        # This pre-check is the one that catches a re-run of `import`: it
        # matches the entity CASE-INSENSITIVELY through the alias layer, which
        # the write-time guard below cannot. `fact_add` now refuses a claim the
        # entity already carries (#499), so a second copy would be refused even
        # without this — but it would come back as a success and be counted as
        # a fact this import wrote, when it wrote none. Both the dropped-fact
        # message below and `swap`'s refusal tell you to re-run `import`, so the
        # advice this tool prints is the thing that used to corrupt the tree.
        if _carryover_present(st, f):
            stats["already_present"] += 1
            continue
        res = facts_mod._fact_add({
            "entity": f["entity"], "category": f["category"], "fact": f["fact"],
            "confidence": f.get("confidence") or 0.9,
            "provenance": f.get("provenance") or "STATED",
            "source_doc": f.get("source_doc"), "valid_at": f.get("valid_at"),
            # The stamp the attribution credit depends on (#5281). `export` read
            # it off `facts_idx` (`SELECT *`), and `_fact_add` derives it from the
            # tool call's bound session — which this worker has none of — so
            # without this line a stated row arrives in the new tree with
            # `source_doc` NULL (a chat fact has no document) AND `session_id`
            # NULL, and the gate that credits a session would refuse the tree this
            # very import wrote. The markdown row carries it, so a later
            # `reindex` reproduces it exactly.
            "session_id": f.get("session_id"),
            # A carry-over is a fact that already survived its own write; the
            # #1487 paraphrase gate must not re-judge it into a noop or expire
            # a neighbour on the way into the new tree.
            "write_gate": "off",
        })
        if res.get("skipped"):
            stats["already_present"] += 1
        elif res.get("success"):
            stats["facts"] += 1
        elif res.get("code") == "INVALID_PARAM":
            stats["rejected_junk"] += 1
            print(f"  rejected junk entity {f['entity']!r}")
        else:
            stats["dropped"] += 1
            dropped.append({**f, "error": res.get("error", "")})
            print(f"  DROPPED {f['entity']}/{f['category']}: {res.get('error', '')[:110]}")

    exp = carry / "Experiments"
    if exp.is_dir():
        shutil.copytree(exp, ROOT / "Experiments", dirs_exist_ok=True)
        files = list((ROOT / "Experiments").rglob("*.md"))
        stats["experiments"] = len(files)
        st.facts_idx.reindex(files, root=ROOT)

    with st.transaction():
        for a in json.loads((carry / "aliases.json").read_text()):
            st.aliases.set(a["surface"], a["canonical"], kind=a["kind"],
                           origin=a["origin"], report_path=a.get("report_path"))
            stats["aliases"] += 1
        # An edge that matched an existing active row is LANDED: `edges.add`
        # returns that row's id (`app/kg_store.py:709-711`), which is what makes
        # a re-run of `import` idempotent here the way it is on facts. A
        # `ValueError` is the opposite: `add` raises it only for a missing
        # endpoint/type (`app/kg_store.py:703`) or a self-loop (`:705`), so every
        # one of them is a carried edge that is not in the tree we are about to
        # promote — and it used to be swallowed by `except ValueError: pass`.
        for e in json.loads((carry / "edges.json").read_text()):
            payload = {k: v for k, v in e.items() if k not in ("id", "superseded_edge_id")}
            try:
                st.edges.add(payload, origin=e.get("origin") or "migration")
                stats["edges"] += 1
            except ValueError as exc:
                stats["edges_dropped"] += 1
                dropped_edges.append({**e, "error": str(exc)})
                # stderr, where the clause puts it and where the facts summary
                # already goes: stdout carries the progress stream and the JSON
                # the parent parses, so the one line naming which edge went
                # missing belongs next to the refusal, not under the noise.
                print(f"  DROPPED EDGE {e.get('source')} -> {e.get('target')} "
                      f"[{e.get('type')}]: {str(exc)[:110]}", file=sys.stderr)

    review = carry / "review"
    if review.is_dir():
        for p in review.iterdir():
            if p.is_file() and not (MEMORY_GRAPH / p.name).exists():
                shutil.copy2(p, MEMORY_GRAPH / p.name)

    st.entities.backfill_kinds()
    print(f"carried over: {stats}")
    # Facts and edges get the same treatment for the same reason: both are
    # carry-over the extractor cannot reproduce, and a silent one is exactly as
    # final as a loud one except that the gate then promotes the loss. Both
    # reports are written before the exit, so an import that drops both kinds
    # tells you about both in one run rather than making you discover them in
    # series.
    failed = False
    if dropped:
        report = carry / "dropped-facts.json"
        report.write_text(json.dumps(dropped, indent=2, default=str))
        print(f"\n{len(dropped)} carried-over fact(s) did not land. They came from a "
              f"conversation and re-extraction cannot reproduce them.", file=sys.stderr)
        print(f"Written to {report}. Fix the cause and re-run `import`; it is "
              f"idempotent on facts already present.", file=sys.stderr)
        failed = True
    if dropped_edges:
        ereport = carry / "dropped-edges.json"
        ereport.write_text(json.dumps(dropped_edges, indent=2, default=str))
        print(f"\n{len(dropped_edges)} carried-over edge(s) did not land. A stated "
              f"edge is a claim someone made and re-extraction cannot reproduce it.",
              file=sys.stderr)
        print(f"Written to {ereport}. Fix the cause and re-run `import`; it is "
              f"idempotent on edges already present.", file=sys.stderr)
        failed = True
    print(json.dumps(stats))     # last line, parsed by the parent
    return 4 if failed else 0


# ── gate ─────────────────────────────────────────────────────────────────────

def provenance_check(st, record, results) -> dict:
    """The gate's `provenance_pct` check: one record, judged on integers.

    Attribution is `app.kg_store.ATTRIBUTED_SQL` — a row counts if it names a
    `source_doc` OR carries the writer's `session_id` — the same definition the
    printed Provenance row publishes through `kg_hygiene.provenance_coverage`, so
    the number a person reads and the number that stops a swap are one query
    (#5281). Crediting the session stamp is what makes the gate honest about the
    writer route: `agent_mcp/facts.py` stamps a session on a `STATED` fact
    precisely because a chat turn has no document behind it, and an import worker
    carries that stamp across the swap (`cmd_import`).

    The pass condition is `attributed == total`, not a rounded share. The check
    this replaces computed `round(100.0 * both / total, 2) >= 100.0`, which at
    247,316 rows accepted any shortfall under 0.005 % — 12 unattributed rows
    passed and 13 failed — so a gate that reads 100 in the table was really a
    99.995 gate whose tolerance moved with the size of the tree. The `GATE` entry
    of 100.0 now means every row, which is what the comment beside it says.

    The integers are written into the check and into `results["provenance"]`
    because a rounded `got` alone shows a 4-row hole as `100.0`: the record is
    what a reader of `gate.json` needs to see (#5281's owed check reads these, not
    the share).
    """
    counts = attribution_counts(st)
    total, attributed = counts["facts"], counts["attributed"]
    ok = total > 0 and attributed == total
    record("provenance_pct", ok,
           f"{attributed}/{total} attributed",
           f"== {total} attributed (GATE provenance_pct {GATE['provenance_pct']})",
           f"{counts['source_doc_null']} row(s) with no source_doc, of which "
           f"{counts['unattributed_null']} carry no session_id either"
           + ("; the rebuild tree is empty" if not total else ""))
    results["checks"]["provenance_pct"].update(counts)
    results["provenance"] = counts
    return counts


def cmd_gate(args) -> int:
    """Every check, as JSON. Exit 0 only if all pass."""
    if not REBUILD_FACTS.is_dir():
        print(f"no rebuild tree at {REBUILD_FACTS}", file=sys.stderr)
        return 2
    state = load_state()
    run_dir = Path(state.get("run_dir") or RUN_ROOT)
    results: dict = {"checked_at": _now(), "facts_root": str(REBUILD_FACTS),
                     "db": str(REBUILD_DB), "checks": {}}

    st = KGStore(REBUILD_DB)
    stats = st.stats()
    results["store"] = stats

    def record(name, ok, got, want, note=""):
        results["checks"][name] = {"pass": bool(ok), "got": got, "want": want, "note": note}
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}: got {got}, want {want}"
              + (f" — {note}" if note else ""))

    # 1. Provenance — `provenance_check` so the judgement has one home and the
    #    integers land in the record beside the printed line (#5281).
    provenance_check(st, record, results)

    # 2. Duplicate fact IDs
    dup = st._query(
        "SELECT COUNT(*) n FROM (SELECT file_path, fact_id FROM facts_idx "
        "WHERE fact_id IS NOT NULL GROUP BY file_path, fact_id HAVING COUNT(*) > 1)")[0]["n"]
    record("duplicate_id_files", dup <= GATE["duplicate_id_files"], dup,
           f"<= {GATE['duplicate_id_files']}")

    # 3/4. Hygiene
    sys.path.insert(0, str(HERE))
    import kg_hygiene
    contamination = kg_hygiene.contamination(REBUILD_FACTS)
    record("contamination_dirs", contamination["dirs"] <= GATE["contamination_dirs"],
           contamination["dirs"], f"<= {GATE['contamination_dirs']}",
           "a directory holding facts about another entity means a merge went wrong")
    near = kg_hygiene.near_duplicates(REBUILD_FACTS)
    results["near_duplicates"] = near

    # 5. Junk entity names
    from app.entity_naming import looks_like_junk_entity
    src = {r["entity"]: r["source_doc"] for r in st._query(
        "SELECT entity, MIN(source_doc) source_doc FROM facts_idx "
        "WHERE source_doc IS NOT NULL GROUP BY entity")}
    junk = [d.name for d in REBUILD_FACTS.iterdir()
            if d.is_dir() and looks_like_junk_entity(d.name, src.get(d.name))]
    record("junk_entity_dirs", len(junk) <= GATE["junk_entity_dirs"], len(junk),
           f"<= {GATE['junk_entity_dirs']}", f"e.g. {junk[:3]}" if junk else "")

    # 6. Corpus coverage. Without this the gate would pass a tree built from
    #    80% of the vault: every structural check is a RATIO, and a rebuild
    #    that stopped early looks just as clean as one that finished.
    #    Documents that failed extraction are deliberately not content-hashed, and
    #    since #1151 a document whose chunk budget stopped short is hashed without
    #    being extracted either — so both go through `_hashed_count()`, which
    #    refuses an entry whose own record says the tail is owed. Reading
    #    `file_count` here counted that entry, and a rebuild of feeds capped at one
    #    pass apiece would have passed this check on ~5 % of each of them.
    extracted = _hashed_count()
    corpus = _corpus_size()
    cov = round(100.0 * extracted / corpus, 2) if corpus else 0.0
    record("corpus_coverage_pct", cov >= GATE["corpus_coverage_pct"], cov,
           f">= {GATE['corpus_coverage_pct']}",
           f"{extracted:,} of {corpus:,} documents extracted")
    results["corpus"] = {"extracted": extracted, "corpus": corpus,
                         "failed_or_pending": max(0, corpus - extracted)}

    # 7. Node coverage
    coverage = round(100.0 * len(st.edges.nodes()) / stats["entities"], 2) if stats["entities"] else 0.0
    record("node_coverage_pct", coverage >= GATE["node_coverage_pct"], coverage,
           f">= {GATE['node_coverage_pct']}", "share of entities in at least one edge")

    # 8. The carry-over landed. `import` fails loudly on a dropped fact, but
    #    the gate is what stands between a bad rebuild and the swap, and a
    #    carry-over that was never run at all would otherwise pass silently.
    carry = Path(state.get("carryover") or "")
    if (carry / "facts.json").is_file():
        want = json.loads((carry / "facts.json").read_text())
        have = sum(1 for f in want if _carryover_present(st, f))
        junk = len(want) - have
        record("carryover_facts", have + _junk_named(want) >= len(want),
               f"{have}/{len(want)}", "all present",
               f"{junk} missing" if junk else "hand-stated facts re-added")

    # 8b. Carried-over EDGES re-landed. `carryover_facts` had a counterpart for
    #     facts and nothing at all for edges — `git grep carryover_edges` was
    #     empty repo-wide — while `import` counted a raised `ValueError` and a
    #     landed row identically. A rebuild whose import never ran, or whose edge
    #     half was cut short, therefore passed the gate on an empty edge table
    #     and `swap` promoted it (#1664). A carried edge with no active row in
    #     the tree being promoted is the graph a human wrote, gone.
    if (carry / "edges.json").is_file():
        want_edges = json.loads((carry / "edges.json").read_text())
        have_edges = sum(1 for e in want_edges if _carryover_edge_present(st, e))
        missing = len(want_edges) - have_edges
        record("carryover_edges", have_edges >= len(want_edges),
               f"{have_edges}/{len(want_edges)}", "all present",
               f"{missing} missing" if missing else "stated edges re-added")
    st.close()

    # 9. Retrieval, against the tree we are about to swap in. Under the rebuild
    # env, or the eval scores the LIVE tree and store: on 2026-09-23 it read the
    # 30-entity live store, refused it as an empty corpus, and failed a gate the
    # rebuild (98k facts) was never measured for. Only `extract` and `import`
    # had ever set this env.
    before = state.get("eval_before") or {}
    after = (_run_eval("rebuild-after", run_dir, env=_rebuild_env())
             if not args.skip_eval else {})
    results["eval_before"], results["eval_after"] = before, after
    if after and before:
        for key, gate_key in (("mrr_doc", "eval_mrr_slack"), ("ndcg10", "eval_ndcg_slack")):
            got, want = after.get(key), before.get(key)
            ok = got is not None and want is not None and got >= want - GATE[gate_key]
            record(f"eval_{key}", ok, got, f">= {want}")
        worst = None
        for cat, b in (before.get("by_category") or {}).items():
            a = (after.get("by_category") or {}).get(cat, {})
            if b.get("mrr_doc") is None or a.get("mrr_doc") is None:
                continue
            delta = a["mrr_doc"] - b["mrr_doc"]
            if worst is None or delta < worst[1]:
                worst = (cat, delta)
        if worst:
            record("eval_category_regression", worst[1] >= -GATE["eval_category_regression"],
                   f"{worst[0]} {worst[1]:+.3f}", f">= -{GATE['eval_category_regression']}")
    elif not args.skip_eval:
        record("eval", False, "no result", "a completed eval run",
               "the gate cannot pass without a retrieval measurement")

    results["pass"] = all(c["pass"] for c in results["checks"].values())
    # `--skip-eval` runs the structural checks and none of the retrieval ones,
    # so its verdict may not be the one `swap` reads. Without this, skipping
    # the eval writes `gate: true` into state and the next `swap` proceeds on
    # structural evidence alone -- which is the opposite of what skipping a
    # check should do, and the branch below already refuses to pass a run
    # whose eval merely failed to produce a result. A preview stays a preview.
    results["skipped_eval"] = bool(args.skip_eval)
    authorises_swap = results["pass"] and not args.skip_eval
    out = run_dir / "gate.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, indent=2, default=str))
    save_state(gate=authorises_swap, gate_file=str(out))
    verdict = "PASS" if results["pass"] else "FAIL"
    if args.skip_eval:
        verdict += " (structural only; --skip-eval does not authorise a swap)"
    print(f"\ngate: {verdict}  ->  {out}")
    return 0 if results["pass"] else 1


# ── swap / rollback ──────────────────────────────────────────────────────────

def _facts_written_since_export(state: dict) -> list[dict]:
    """Hand-stated facts added to the LIVE tree after the carry-over export.

    The rebuild runs for hours and the system stays usable throughout, so a
    fact stated in a chat turn tonight lands in the tree that `swap` renames
    to facts-quarantine-<ts>. Anything found here has to be re-exported
    before the swap or it is lost.
    """
    exported_at = (state.get("export") or {}).get("exported_at")
    if not exported_at:
        return []
    st = KGStore(VAULT_KG_DB)
    try:
        rows = st._query(
            "SELECT entity, category, fact, created_at, provenance FROM facts_idx "
            "WHERE created_at > ? AND (provenance IN ('STATED','INFERRED','AMBIGUOUS') "
            "OR source_doc LIKE '%session%') ORDER BY created_at",
            (exported_at,))
        return [{k: r[k] for k in r.keys()} for r in rows]
    finally:
        st.close()


def _edges_written_since_export(state: dict) -> list[dict]:
    """Carry-worthy edges added to the LIVE store after the carry-over export.

    The edges counterpart of `_facts_written_since_export`, and the reason
    `swap` needed two guards rather than one: the export carries an edge whose
    provenance is in `CARRY_PROVENANCE` or whose origin is in
    `CARRY_EDGE_ORIGINS`, but only the facts half of that set was checked before
    the renames, so an edge landed during the rebuild went into the file
    `cmd_swap` renames to `kg-quarantine-<ts>` and its `-wal`/`-shm` are unlinked
    (:801-806) — destroyed, while every check above reported a clean run.

    Nothing pauses that writer. `PAUSED_TASKS` is (24, 48, 74), and autonomy task
    #51 (`conversation_relations.py --approve-strong`) is not among it; it lands
    `origin="conversation"` rows through `app.kg_store` directly, which never
    consults `knowledge_graph.write_enabled` — that gate sits in the MCP tool
    (`agent_mcp/facts.py:971-973`), not the store.

    No expiry filter, deliberately, because the facts guard has none either and
    the question this answers is "what was written into the file about to be
    quarantined", not "what would a fresh export carry". A row created and then
    expired inside the window is still a row the swap destroys.
    """
    exported_at = (state.get("export") or {}).get("exported_at")
    if not exported_at:
        return []
    st = KGStore(VAULT_KG_DB)
    try:
        prov = ",".join("?" * len(CARRY_PROVENANCE))
        orig = ",".join("?" * len(CARRY_EDGE_ORIGINS))
        rows = st._query(
            f"SELECT id, source, target, type, created_at, provenance, origin "
            f"FROM edges WHERE created_at > ? AND (provenance IN ({prov}) "
            f"OR origin IN ({orig})) ORDER BY created_at",
            (exported_at, *CARRY_PROVENANCE, *CARRY_EDGE_ORIGINS))
        return [{k: r[k] for k in r.keys()} for r in rows]
    finally:
        st.close()


# The keys a `--force` swap writes, and the keys a later clean swap has to
# remove. `save_state` merges, so an override marker left by one run would sit in
# the file through the next swap that needed no override and relabel it as one.
OVERRIDE_KEYS = ("forced", "force_reason", "force_overrode", "force_destroyed")


def cmd_swap(args) -> int:
    """Two renames and a reindex. Refuses without a passing gate.

    `--force` may cross that refusal, but only with a `--reason`, and it then
    records the override on the same surface the swap itself writes:
    ``forced: true``, the reason verbatim, which refusal was crossed
    (``force_overrode``) and how many hand-stated rows the carry-over guard had
    found (``force_destroyed``). Before that, the 2026-09-23 swap left
    ``gate: false`` beside ``swapped_at`` and nothing else — the whole record of
    the decision was a hand-written ``FORCE-SWAP-REASON.md`` in the run dir, which
    `status`, `rollback` and the next operator never read. A state that cannot
    tell a governed override from a bug is not a record of one.
    """
    state = load_state()
    reason = getattr(args, "reason", None) or ""
    if args.force and not reason.strip():
        print("--force needs --reason: an override nobody wrote down is "
              "indistinguishable from a bug. Nothing was renamed.", file=sys.stderr)
        return 2
    if reason.strip() and not args.force:
        print("note: --reason is only recorded with --force; this swap overrides "
              "nothing, so nothing was recorded", file=sys.stderr)
    if not state.get("gate") and not args.force:
        print("gate has not passed; run `gate` first (or --force --reason \"<why>\", "
              "which you should not)", file=sys.stderr)
        return 2
    if not REBUILD_FACTS.is_dir():
        print(f"no rebuild tree at {REBUILD_FACTS}", file=sys.stderr)
        return 2

    missed = _facts_written_since_export(state)
    missed_edges = _edges_written_since_export(state)
    if (missed or missed_edges) and not args.force:
        exported_at = (state.get("export") or {}).get("exported_at")
        if missed:
            print(f"REFUSING: {len(missed)} hand-stated fact(s) were added to the live tree "
                  f"after the carry-over export at {exported_at}.",
                  file=sys.stderr)
            for m in missed[:10]:
                print(f"  {m['created_at']}  {m['entity']}/{m['category']}: {(m['fact'] or '')[:70]}",
                      file=sys.stderr)
            if len(missed) > 10:
                print(f"  … and {len(missed) - 10} more", file=sys.stderr)
        if missed_edges:
            # Named by both endpoints and the type, because that triple is the
            # key the carried row is matched on — an id from the store being
            # quarantined is worthless on the other side of the swap.
            label = "edge" if len(missed_edges) == 1 else "edges"
            print(f"REFUSING: {len(missed_edges)} carry-worthy {label} were added to the "
                  f"live store after the carry-over export at {exported_at}.",
                  file=sys.stderr)
            for e in missed_edges[:10]:
                print(f"  {e['created_at']}  {e['source']} -[{e['type']}]-> {e['target']} "
                      f"(origin={e['origin']}, provenance={e['provenance']})",
                      file=sys.stderr)
            if len(missed_edges) > 10:
                print(f"  … and {len(missed_edges) - 10} more", file=sys.stderr)
        what = " and ".join(noun for noun, rows in
                            (("facts", missed), ("edges", missed_edges)) if rows)
        print(f"\nRe-run `export` then `import`, and swap after that. Those {what} came "
              "from a conversation and re-extraction cannot reproduce them.",
              file=sys.stderr)
        return 3

    # Both refusals above fire only on the non-force path, so on the force path
    # nothing has yet said what was crossed — and the rows the carry-over guard
    # found are about to be quarantined with the tree they live in, permanently.
    # `overrode` is the machine-readable answer, `overrode_words` the same for a
    # human reading the terminal, and neither exists unless a refusal happened.
    overrode, overrode_words = [], []
    if args.force and not state.get("gate"):
        overrode.append("gate")
        overrode_words.append("the failed gate verdict")
    if args.force and (missed or missed_edges):
        overrode.append("carry_over")
        overrode_words.append(
            f"the carry-over guard ({len(missed)} hand-stated fact(s) and "
            f"{len(missed_edges)} carry-worthy edge(s) it found after the export)")
    destroyed = {"hand_stated_facts": len(missed), "carryworthy_edges": len(missed_edges)}
    override_state = {}
    if overrode:
        override_state = {"forced": True, "force_reason": reason,
                          "force_overrode": overrode, "force_destroyed": destroyed}

    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    quarantine = VAULT_DERIVED_ROOT / f"facts-quarantine-{ts}"
    old_db = VAULT_DERIVED_ROOT / f"kg-quarantine-{ts}.sqlite"

    if args.dry_run:
        print(f"would move {VAULT_FACTS_ROOT} -> {quarantine}")
        print(f"would move {REBUILD_FACTS} -> {VAULT_FACTS_ROOT}")
        print(f"would move {VAULT_KG_DB} -> {old_db}")
        print(f"would move {REBUILD_DB} -> {VAULT_KG_DB}")
        return 0

    if overrode:
        # Say it before the renames: from here the hand-stated rows are gone, and
        # an operator watching the terminal needs to know a refusal was crossed
        # while there is still a chance to stop. A dry run has returned above, so
        # this only ever prints about a swap that is actually happening.
        print(f"FORCE: overriding {' and '.join(overrode_words)}. "
              f"Reason given: \"{reason}\"", file=sys.stderr)

    VAULT_FACTS_ROOT.rename(quarantine)
    REBUILD_FACTS.rename(VAULT_FACTS_ROOT)
    if VAULT_KG_DB.exists():
        VAULT_KG_DB.rename(old_db)
    for suffix in ("-wal", "-shm"):
        stale = Path(str(VAULT_KG_DB) + suffix)
        if stale.exists():
            stale.unlink()
    REBUILD_DB.rename(VAULT_KG_DB)

    st = KGStore(VAULT_KG_DB)
    st.facts_idx.reindex(root=VAULT_FACTS_ROOT)
    stats = st.stats()
    st.close()

    _set_write_enabled(True)
    # `_drop` first: a clean swap must not inherit an earlier run's marker, and a
    # forced one rewrites all four keys anyway, so one call covers both.
    save_state(_drop=OVERRIDE_KEYS, swapped_at=_now(), quarantine=str(quarantine),
               quarantine_db=str(old_db), after_swap=stats, **override_state)
    if overrode:
        print(f"OVERRIDE RECORDED in {STATE_PATH.name}: this swap is overriding "
              f"{' and '.join(overrode_words)}, and the override plus the reason are "
              f"now beside its own swapped_at: forced: true, force_overrode: {overrode}, "
              f"force_destroyed: {destroyed}, force_reason: \"{reason}\"")
    print(f"swapped. quarantine: {quarantine}\nstore: {stats}")
    print("\nRestart the backend and the aggregator when idle:")
    print("  supervisorctl -c agent-services/supervisor/supervisord.conf "
          "restart lloyd-mc:lloyd-mcp lloyd-mc:lloyd-backend")
    _unfreeze(state)
    return 0


def cmd_rollback(args) -> int:
    state = load_state()
    quarantine = Path(state.get("quarantine") or "")
    old_db = Path(state.get("quarantine_db") or "")
    if not quarantine.is_dir():
        print("no quarantined tree recorded", file=sys.stderr)
        return 2
    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    VAULT_FACTS_ROOT.rename(VAULT_DERIVED_ROOT / f"facts-rolledback-{ts}")
    quarantine.rename(VAULT_FACTS_ROOT)
    if old_db.exists():
        if VAULT_KG_DB.exists():
            VAULT_KG_DB.rename(VAULT_DERIVED_ROOT / f"kg-rolledback-{ts}.sqlite")
        old_db.rename(VAULT_KG_DB)
    _unfreeze(state)
    save_state(rolled_back_at=_now())
    print("rolled back. Restart the backend and the aggregator.")
    return 0


def _unfreeze(state: dict) -> list:
    """Restore the tasks `freeze` paused, each to the status it recorded.

    `freeze` writes this list and, until 2026-09-08, nothing ever read it.
    `swap` printed a hardcoded "Then un-pause #24, #48, #74." for a human to
    act on and `rollback` said nothing at all -- so the only path out of a
    freeze ran through a line that is printed once, on the one outcome that
    did not happen. The 2026-09-03 rebuild's gate never passed, the swap
    never ran, and #24 and #74 stayed paused for four days with no reason
    recorded in their own files. A freeze has to be able to end by itself.
    """
    import re

    restored = []
    for entry in state.get("paused") or []:
        path = Path(entry.get("path") or "")
        was = entry.get("was") or "up_next"
        # `freeze` also records tasks it found already paused, so that it can
        # leave them that way. Restoring those to "paused" is a no-op worth
        # skipping rather than a write.
        if was == "paused" or not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        new, n = re.subn(r"^status: paused$", f"status: {was}", text, count=1, flags=re.M)
        if not n:
            continue
        path.write_text(new, encoding="utf-8")
        restored.append({"task": entry.get("task"), "restored_to": was})
        print(f"  un-paused #{entry.get('task')} -> {was}")
    return restored


def cmd_unfreeze(args) -> int:
    """Undo `freeze`'s pauses without swapping or rolling back.

    The escape hatch for an abandoned rebuild: the tree stays parked and the
    scheduled jobs come back.
    """
    state = load_state()
    if not (state.get("paused") or []):
        print("nothing recorded as paused by freeze")
        return 0
    restored = _unfreeze(state)
    save_state(unfrozen_at=_now(), unfroze=restored)
    print(f"un-paused {len(restored)} task(s)")
    return 0


def cmd_status(args) -> int:
    state = load_state()
    print(json.dumps(state, indent=2, default=str))
    if REBUILD_FACTS.is_dir():
        dirs = sum(1 for d in REBUILD_FACTS.iterdir() if d.is_dir())
        files = sum(1 for _ in REBUILD_FACTS.rglob("*.md"))
        print(f"\nrebuild tree: {dirs:,} entity dirs, {files:,} fact files")
    if REBUILD_DB.exists():
        st = KGStore(REBUILD_DB)
        print(f"rebuild store: {st.stats()}")
        st.close()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("freeze")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--keep-writes", action="store_true",
                   help="Leave fact writes enabled. The extraction runs for hours and "
                        "the system stays useful; `swap` refuses if anything was stated "
                        "in the meantime and not re-exported.")
    p.set_defaults(fn=cmd_freeze)
    sub.add_parser("export").set_defaults(fn=cmd_export)
    p = sub.add_parser("extract")
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--passes", type=int, default=3,
                   help="Re-run to sweep up documents that timed out (default 3). "
                        "Stops early when a pass extracts nothing new.")
    p.set_defaults(fn=cmd_extract)
    sub.add_parser("import").set_defaults(fn=cmd_import)
    p = sub.add_parser("_import_worker", help=argparse.SUPPRESS)
    p.add_argument("--carryover", required=True)
    p.set_defaults(fn=cmd_import_worker)
    p = sub.add_parser("gate"); p.add_argument("--skip-eval", action="store_true")
    p.set_defaults(fn=cmd_gate)
    p = sub.add_parser("swap")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--force", action="store_true")
    p.add_argument("--reason", default=None,
                   help="Required with --force. Why the override is legitimate, "
                        "stored verbatim as force_reason in rebuild-state.json beside "
                        "the swapped_at it authorises.")
    p.set_defaults(fn=cmd_swap)
    sub.add_parser("rollback").set_defaults(fn=cmd_rollback)
    sub.add_parser("unfreeze").set_defaults(fn=cmd_unfreeze)
    sub.add_parser("status").set_defaults(fn=cmd_status)

    args = ap.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
