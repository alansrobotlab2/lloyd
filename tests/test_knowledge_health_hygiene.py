"""knowledge-health-report.py — the Hygiene section computed from loaded facts."""
import ast
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import time
import tokenize
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_spec = importlib.util.spec_from_file_location("khr", ROOT / "scripts/memory/knowledge-health-report.py")
khr = importlib.util.module_from_spec(_spec); sys.modules["khr"] = khr; _spec.loader.exec_module(khr)


def _facts(root, name, cat, items):
    d = root / name; d.mkdir(parents=True, exist_ok=True)
    fm = {"type": "facts", "entity": name, "category": cat,
          "facts": [{"entity": e, "fact": t, "confidence": 0.9, "category": cat} for e, t in items]}
    p = d / f"{name}-{cat}.md"
    p.write_text(f"---\n{yaml.dump(fm, sort_keys=False)}---\n\n# {name} - {cat}\n")
    return p


def _kg_hygiene():
    """kg_hygiene by the path `compute_hygiene` imports it under, so the
    baseline seeded here is the one the report reads."""
    sys.path.insert(0, str(ROOT / "scripts" / "memory"))
    import kg_hygiene
    return kg_hygiene


def test_hygiene_from_loaded_entities(tmp_path):
    root = tmp_path / "facts"
    _facts(root, "Intel", "state", [("Intel", "chips"), ("Intel Pipeline System", "scans arxiv")])
    _facts(root, "vLLM", "state", [("vLLM", "serves")])
    _facts(root, "Alfie", "state", [("Alfie", "robot")])
    base = tmp_path / "baseline.json"
    _kg_hygiene().write_baseline(root, base)
    # the lowercase twin appears after the reference, next to its month-old sibling
    _facts(root, "vllm", "state", [("vllm", "lowercase twin")])
    now = datetime.now(timezone.utc)

    entities = khr.load_entities(root)
    h = khr.compute_hygiene(entities, now, baseline_path=base)
    assert h["contaminated"] == [("Intel", "Intel Pipeline System", 1)]
    assert h["contaminated_dirs"] == 1 and h["foreign_facts"] == 1
    assert h["near_dup_clusters"] == 1 and h["near_dup_dirs"] == 2
    assert h["near_dup_tiers"] == {"SAFE": 1}
    assert h["new_dirs"] == 1 and h["dirs_at_baseline"] == 3
    assert [(n, o) for n, o, _ in h["regrown"]] == [("vllm", "vLLM")]

    report = khr.generate_report(khr.compute_entity_stats(entities),
                                 khr.compute_relationship_stats([], entities), [], [], now, h)
    assert "## Hygiene" in report
    assert "Contaminated entity dirs" in report and "| 1 |" in report
    assert "`Intel` holds 1 fact(s) tagged `Intel Pipeline System`" in report
    assert "`vllm` next to `vLLM` (CASE)" in report


def test_hygiene_section_is_optional(tmp_path):
    now = datetime.now(timezone.utc)
    report = khr.generate_report({}, khr.compute_relationship_stats([], {}), [], [], now)
    assert "## Hygiene" not in report


def test_hygiene_regrowth_is_a_baseline_diff_not_a_created_at_window(tmp_path):
    """Both files were written just now and their `created_at` says so, which is
    the state the 2026-09-23 rebuild left the live tree in: every directory
    dated inside the window, `new_dirs` equal to the store's own size (#1535).
    The reference is the stored directory set, so exactly one directory is
    new here — the twin created after it."""
    root = tmp_path / "facts"
    now = datetime.now(timezone.utc)
    fresh_iso = now.replace(microsecond=0).isoformat()
    a = _facts(root, "vLLM", "state", [("vLLM", "serves")])
    base = tmp_path / "baseline.json"
    _kg_hygiene().write_baseline(root, base)
    b = _facts(root, "vllm", "state", [("vllm", "twin")])
    for p in (a, b):
        fm = yaml.safe_load(p.read_text().split("---")[1])
        for f in fm["facts"]:
            f["created_at"] = fresh_iso                  # rebuilt: every fact re-dated today
        p.write_text(f"---\n{yaml.dump(fm, sort_keys=False)}---\n\nbody\n")

    h = khr.compute_hygiene(khr.load_entities(root), now, baseline_path=base)
    assert h["new_dirs"] == 1 and h["dirs_at_baseline"] == 1
    assert [(n, o) for n, o, _ in h["regrown"]] == [("vllm", "vLLM")]


# ── fact-level exact duplicates (#499 clause 5) ──────────────────────────────

# #1942: the two-row fixtures below carry no `source_doc`, so the same-source
# half of the cell reads zero of their two active rows — printed, never omitted.
SAME_SOURCE_NONE = ("; same-source: 0 of 2 active rows (0.0%) share an entity and a "
                    "source document with an earlier row, in 0 groups: a population at "
                    "risk, not counted as duplicates")


def _sourced(root, name, cat, items):
    """Like `_facts`, with a `source_doc` (and optional `expired_at`) per fact."""
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    facts = []
    for text, doc, *rest in items:
        f = {"entity": name, "fact": text, "confidence": 0.9, "category": cat,
             "source_doc": doc}
        if rest:
            f["expired_at"] = rest[0]
        facts.append(f)
    fm = {"type": "facts", "entity": name, "category": cat, "facts": facts}
    p = d / f"{name}-{cat}.md"
    p.write_text(f"---\n{yaml.dump(fm, sort_keys=False)}---\n\n# {name} - {cat}\n")
    return p


def test_the_duplicate_cell_prints_same_source_rows_over_the_active_denominator(tmp_path):
    """#1942: the exact-twin number reads 0 on a store whose rows mostly
    re-assert their own source document in different words. The cell carries
    that second number with the row set it was measured on — active rows, which
    is NOT the `rows` the exact-twin number divides by (one row here is
    expired) — and names it a population at risk, never a duplicate or an error."""
    from app import kg_store

    root = tmp_path / "facts"
    _sourced(root, "vLLM", "state", [("serves the api", "knowledge/a.md"),
                                     ("answers on 8096", "knowledge/a.md"),
                                     ("holds the kv pool", "knowledge/a.md"),
                                     ("was on llama.cpp", "knowledge/old.md", "2026-02-01")])
    _sourced(root, "QMD", "state", [("indexes the vault", "knowledge/c.md")])
    kg_store.configure(tmp_path / "kg.sqlite")
    st = kg_store.store()
    st.facts_idx.reindex(sorted(root.rglob("*.md")), root=root)
    d = khr.fact_duplicate_stats()
    kg_store.reset()

    assert (d["rows"], d["active_rows"]) == (5, 4), d
    assert (d["same_source_paraphrase_groups"], d["same_source_redundant_rows"]) == (1, 2), d
    assert d["same_entity_redundant_rows"] == 0, d          # every text is distinct
    cell = khr._fact_duplicate_cell(d)
    assert "0 redundant of 5 rows" in cell, cell
    assert "2 of 4 active rows (50.0%)" in cell, cell       # the count never stands alone
    assert "population at risk" in cell and "not counted as duplicates" in cell, cell
    same_source = cell.split("same-source:", 1)[1]
    assert "error" not in same_source.lower(), cell

    now = datetime.now(timezone.utc)
    report = khr.generate_report({}, khr.compute_relationship_stats([], {}), [], [], now,
                                 fact_dups=d)
    line = [ln for ln in report.splitlines() if "Exact-duplicate fact rows" in ln]
    assert len(line) == 1 and "2 of 4 active rows" in line[0] \
        and "population at risk" in line[0], line


def test_the_duplicate_cell_reads_an_older_stats_dict_without_the_new_keys():
    """A dict without the #1942 keys (an older store build) renders the cell it
    always did rather than raising: the report degrades, it does not die."""
    cell = khr._fact_duplicate_cell({"rows": 2, "distinct_texts": 1,
                                     "same_entity_redundant_rows": 1,
                                     "entities_with_exact_dupes": 1})
    assert cell == "1 redundant of 2 rows (entities with an exact twin: 1; distinct texts: 1)"

def test_fact_level_duplicate_total_comes_from_facts_idx(tmp_path):
    """`Near-duplicate name clusters` counts entity-name DIRECTORIES
    (`kg_hygiene.near_duplicates` → `_clusters(root)`, on `d.name`), so a report
    that printed only that line had never measured a duplicated FACT. The new
    line is read from `facts_idx.text_hash`, over every row including expired
    ones, and states its denominator."""
    from app import kg_store

    root = tmp_path / "facts"
    _facts(root, "vLLM", "state", [("vLLM", "serves openai api"),
                                   ("vLLM", "serves openai api"),
                                   ("vLLM", "paged attention")])
    _facts(root, "QMD", "state", [("QMD", "indexes the vault")])
    _facts(root, "QMD", "usage", [("QMD", "serves openai api")])   # different entity
    kg_store.configure(tmp_path / "kg.sqlite")
    st = kg_store.store()
    st.facts_idx.reindex(sorted(root.rglob("*.md")), root=root)

    d = khr.fact_duplicate_stats()
    assert d["unavailable"] is False, d
    assert d["rows"] == 5, d                                       # 3 + 1 + 1 indexed rows
    assert d["distinct_texts"] == 3, d                             # 3 different texts
    assert d["duplicate_rows"] == 2, d                             # "serves openai api" lives 3 times
    assert d["groups"] == 1, d
    assert d["same_entity_redundant_rows"] == 1, d                 # the vLLM pair, same entity
    assert d["same_entity_groups"] == 1, d
    assert d["entities_with_exact_dupes"] == 1, d
    kg_store.reset()


def test_fact_level_duplicate_line_renders_distinct_from_name_clusters(tmp_path):
    """The new line is its own row of Summary Stats, so the two jobs that read this
    report as a file — research-queue-generator (#65) and entity-resolution-sweep (#48) —
    see the trend where every other total already lives, and it is textually distinct
    from the Hygiene section's name-cluster line, which stays put.

    The line used to justify itself by a 6 AM briefing that opens nothing; the job was
    retired (#1508, 2026-09-25) and the consumer prose went out of the skill and the task
    file, and this was the last copy of it (#2931)."""
    from app import kg_store

    root = tmp_path / "facts"
    _facts(root, "vLLM", "state", [("vLLM", "serves"), ("vLLM", "serves")])
    kg_store.configure(tmp_path / "kg.sqlite")
    st = kg_store.store()
    st.facts_idx.reindex(sorted(root.rglob("*.md")), root=root)

    now = datetime.now(timezone.utc)
    entities = khr.load_entities(root)
    h = khr.compute_hygiene(entities, now)
    d = khr.fact_duplicate_stats()
    kg_store.reset()

    report = khr.generate_report(khr.compute_entity_stats(entities),
                                 khr.compute_relationship_stats([], {}), [], [], now,
                                 h, fact_dups=d)
    lines = report.splitlines()
    dup_line = [ln for ln in lines if "Exact-duplicate fact rows" in ln]
    assert dup_line == ["| Exact-duplicate fact rows (facts_idx.text_hash) | 1 redundant of 2 rows "
                        "(entities with an exact twin: 1; distinct texts: 1)" + SAME_SOURCE_NONE + " |"], dup_line
    # The name-cluster line is still there and still says something different.
    cluster_line = [ln for ln in lines if "Near-duplicate name clusters" in ln]
    assert cluster_line and cluster_line != dup_line, (cluster_line, dup_line)


def test_fact_level_duplicate_line_reports_that_it_could_not_measure(tmp_path, monkeypatch):
    """A health line that reads `0` when the store was unreadable is the #499
    failure mode again — a missing denominator has to say so."""
    from app.kg_store import StoreUnavailable

    def boom():
        raise StoreUnavailable("probe: kg.sqlite is a directory")
    monkeypatch.setattr(khr, "_kg_store", boom)

    now = datetime.now(timezone.utc)
    d = khr.fact_duplicate_stats()
    assert d["unavailable"] is True and "rows" not in d, d

    report = khr.generate_report({}, khr.compute_relationship_stats([], {}), [], [], now,
                                 fact_dups=d)
    assert "| Exact-duplicate fact rows (facts_idx.text_hash) | not measured: " in report


def test_the_script_prints_the_fact_level_total(tmp_path):
    """#499 clause 5 is about the *run*, not the helper: the nightly job invokes
    `knowledge-health-report.py` as a script, so the line has to survive
    `main()` — the wiring that drops it between `fact_duplicate_stats()` and the
    file the two live readers open, research-queue-generator (#65) and
    entity-resolution-sweep (#48), is the failure a unit test cannot see."""
    import subprocess
    from app import kg_store

    root = tmp_path / "facts"
    _facts(root, "vLLM", "state", [("vLLM", "serves openai api"),
                                   ("vLLM", "serves openai api")])
    db = tmp_path / "kg.sqlite"
    st = kg_store.configure(db)
    st.facts_idx.reindex(sorted(root.rglob("*.md")), root=root)
    kg_store.reset()

    out = tmp_path / "out"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts/memory/knowledge-health-report.py"),
         "--facts-dir", str(root), "--output-dir", str(out), "--no-alarm-exit"],
        capture_output=True, text=True, timeout=300,
        env={**os.environ, "LLOYD_KG_DB": str(db), "LLOYD_FACTS_ROOT": str(root)})
    assert proc.returncode == 0, proc.stderr[-2000:]
    report = next(out.glob("knowledge-health-*.md")).read_text()
    expected = ("| Exact-duplicate fact rows (facts_idx.text_hash) | 1 redundant of 2 rows "
                "(entities with an exact twin: 1; distinct texts: 1)" + SAME_SOURCE_NONE + " |")
    assert expected in report, report[-1200:]
    # And on stdout, in that line's own form — the job log keeps stdout, which
    # is what a nightly run is actually read from.
    assert ("  Exact-duplicate fact rows (facts_idx.text_hash): 1 redundant of 2 rows "
            "(entities with an exact twin: 1; distinct texts: 1)" + SAME_SOURCE_NONE) in proc.stdout, proc.stdout[-1500:]


# ── #1289: the printed metrics are in the written report ────────────────────

def _hygiene(**over):
    h = {"contaminated_dirs": 0, "foreign_facts": 0, "near_dup_clusters": 0,
         "near_dup_dirs": 0, "near_dup_tiers": {}, "regrown": [], "new_dirs": 0,
         "regrowth_days": 7, "contaminated": [],
         # #1535: the phrase kg_hygiene formats, counts AND reference, which is
         # what the regrowth row renders.
         "regrowth_line": "0 of 0 new dirs (baseline 2026-09-26T07:27:00+00:00 "
                          "over 12,027 dirs)",
         "baseline_at": "2026-09-26T07:27:00+00:00", "dirs_at_baseline": 12027}
    h.update(over)
    return h


def _report(hygiene, **kw):
    now = datetime.now(timezone.utc)
    return khr.generate_report({}, khr.compute_relationship_stats([], {}), [], [], now,
                               hygiene, **kw)


def _row(report, label):
    rows = [l for l in report.splitlines() if l.startswith(f"| {label}")]
    assert len(rows) == 1, report
    return rows[0]


def test_provenance_coverage_row_carries_both_pct_count_and_components():
    pv = {"facts": 318396, "created_at_pct": 35.7, "source_doc_pct": 35.69,
          "both_pct": 35.69}
    row = _row(_report(_hygiene(provenance=pv), duplicate_id_files=0),
               "Provenance coverage")
    assert "35.69% of 318,396 facts" in row
    assert "created_at 35.7%" in row and "source_doc 35.69%" in row


def test_unmeasured_provenance_says_so():
    for pv in ({"error": "StoreUnavailable: locked"}, None):
        h = _hygiene() if pv is None else _hygiene(provenance=pv)
        row = _row(_report(h), "Provenance coverage")
        assert "not measured" in row and "None" not in row, row
    assert "StoreUnavailable" in _row(
        _report(_hygiene(provenance={"error": "StoreUnavailable: locked"})),
        "Provenance coverage")


def test_duplicate_fact_id_row_is_present_at_zero_and_nonzero():
    for n in (0, 4):
        row = _row(_report(_hygiene(), duplicate_id_files=n),
                   "Files with duplicate fact IDs")
        assert row.endswith(f"| {n} |"), row


# ── #1535 clause 5: the reference is printed beside the number ────────────────


def test_the_regrowth_row_prints_the_reference_beside_the_number(tmp_path):
    root = tmp_path / "facts"
    _facts(root, "Intel", "state", [("Intel", "chips")])
    _facts(root, "vLLM", "state", [("vLLM", "serves")])
    _facts(root, "Alfie", "state", [("Alfie", "robot")])
    base = tmp_path / "baseline.json"
    _kg_hygiene().write_baseline(root, base)
    _facts(root, "vllm", "state", [("vllm", "twin")])
    h = khr.compute_hygiene(khr.load_entities(root), datetime.now(timezone.utc),
                            baseline_path=base)

    row = _row(_report(h), "Near-duplicate dirs coined")
    assert "1 of 1 new dirs" in row, row
    assert h["baseline_at"] in row, row              # the moment the reference was taken
    assert "over 3 dirs" in row, row                 # and how big it was
    assert "7 days" not in row, row                  # the window bounds nothing


def test_the_regrowth_row_says_not_measured_without_a_baseline(tmp_path):
    root = tmp_path / "facts"
    _facts(root, "Intel", "state", [("Intel", "chips")])
    _facts(root, "vllm", "state", [("vllm", "twin")])
    _facts(root, "Alfie", "state", [("Alfie", "robot")])
    h = khr.compute_hygiene(khr.load_entities(root), datetime.now(timezone.utc),
                            baseline_path=tmp_path / "absent.json")
    assert h["new_dirs"] is None

    row = _row(_report(h), "Near-duplicate dirs coined")
    assert "not measured" in row, row
    assert "absent.json" in row, row                 # says which file is missing
    assert "of 3 new dirs" not in row, row           # never the store's own size


def test_a_hygiene_dict_with_no_reference_cannot_print_a_bare_count():
    """The row used to be composed from the raw keys — `{len(regrown)} of
    {new_dirs} new dirs` — so whatever a caller left in `new_dirs` was printed
    as fact with nothing beside it. 12,027 is the number #1535 was filed on: the
    entire entity store, rendered as `51 of 12027 new dirs` and read as a week's
    growth. Given counts and no reference, the row now prints no number at all."""
    h = _hygiene(new_dirs=12027, near_dup_clusters=51,
                 regrown=[("vllm", "vLLM", "CASE")] * 51)
    del h["regrowth_line"]

    row = _row(_report(h), "Near-duplicate dirs coined")
    assert "not measured" in row, row
    assert "12027" not in row and "12,027" not in row, row
    assert "51" not in row, row


def test_stdout_prints_the_reference_next_to_the_regrowth_count(tmp_path):
    """The stdout recap used to read `regrown in 7d: 1` — the same number with
    even less context than the table row above it. It prints kg_hygiene's
    phrase, which carries the reference or the reason there isn't one."""
    root = tmp_path / "facts"
    _facts(root, "Intel", "state", [("Intel", "chips")])
    env = {**os.environ, "LLOYD_FACTS_ROOT": str(root)}
    script = str(ROOT / "scripts" / "memory" / "knowledge-health-report.py")
    proc = subprocess.run([sys.executable, script, "--output-dir", str(tmp_path),
                           "--facts-dir", str(root), "--no-alarm-exit"],
                          capture_output=True, text=True, timeout=300, env=env, cwd=str(ROOT))
    assert proc.returncode == 0, proc.stderr[-1500:]
    lines = [ln for ln in proc.stdout.splitlines() if "regrowth" in ln]
    assert len(lines) == 1, proc.stdout[-1500:]
    # No baseline exists in the scratch data root this run is given, so the
    # honest rendering is the reason, not a directory count.
    assert "not measured" in lines[0] and "no baseline file at" in lines[0], lines[0]
    assert "regrown in" not in proc.stdout, proc.stdout


# ── #2474: the untagged row and the alarm that goes with it ──────────────────

def _raw_facts(root, name, cat, records):
    """A fact file whose records are written verbatim, so `entity: ''` and a
    missing `entity:` key can be built at all — `_facts` above tags every record
    it is handed, and so no fixture in this file could ever have produced the
    3,531 records #2474 was filed about."""
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    fm = {"type": "facts", "entity": name, "category": cat, "facts": records}
    p = d / f"{name}-{cat}.md"
    p.write_text(f"---\n{yaml.dump(fm, sort_keys=False)}---\n\n# {name} - {cat}\n")
    return p


def _blank_tree(root):
    """1 untagged-heavy dir plus one clean dir: 5 records parse, 4 untagged, all
    in 1 dir and 1 file, so the share is 80.0% and 0.5% is far below it. Nothing
    here is contaminated — every tagged record names its own dir."""
    _raw_facts(root, "general", "state", [
        {"entity": "", "fact": "a how-to-fail book"},
        {"entity": "", "fact": "uptake_probe field names"},
        {"entity": "", "fact": "vault redirect routes"},
        {"fact": "the key was never written at all"},
    ])
    _facts(root, "Lloyd", "state", [("Lloyd", "runs the harness")])
    return root


def test_the_hygiene_table_prints_untagged_records_with_their_denominator(tmp_path):
    """Clause: the report shows untagged records as a row of their own.

    Across the seam it was missing at: `kg_hygiene.scan` → `compute_hygiene` →
    the written report. On 2026-10-09 this same corpus printed
    `Contaminated entity dirs | 0` and `Foreign facts | 0` over 3,531 records
    that name no entity, because a blank tag is neither "this entity" nor
    "another entity" and fell out of both sides of that check.
    """
    root = _blank_tree(tmp_path / "facts")
    now = datetime.now(timezone.utc)
    entities = khr.load_entities(root)
    h = khr.compute_hygiene(entities, now)
    assert h["untagged"] == {"facts": 4, "dirs": 1, "files": 1, "records": 5,
                             "share_pct": 80.0, "floor_pct": 0.5,
                             "over_floor": True}
    assert h["contaminated_dirs"] == 0 and h["foreign_facts"] == 0, (
        "the contamination half must be untouched by the records beside it")

    report = khr.generate_report(khr.compute_entity_stats(entities),
                                 khr.compute_relationship_stats([], entities), [], [], now, h)
    row = _row(report, "Untagged fact records")
    for frag in ("4 records in 1 dirs", "1 files", "80.0% of 5 records",
                 "floor 0.5%", "ABOVE FLOOR"):
        assert frag in row, row
    assert "`entity:`" in row, "the row names the field it counts, not a vibe"


def test_the_untagged_row_is_printed_at_zero_and_when_never_measured():
    """A row that appears only when the number is nonzero could not have caught
    this: the defect was invisible partly because nothing in the table had a
    place for it. And a hand-built hygiene dict that never measured untagged must
    read as `not measured`, never as a clean 0 — the same rule the provenance and
    regrowth rows follow (#1289, #1535)."""
    zero = {"facts": 0, "dirs": 0, "files": 0, "records": 100, "share_pct": 0.0,
            "floor_pct": 0.5, "over_floor": False}
    row = _row(_report(_hygiene(untagged=zero)), "Untagged fact records")
    assert "0 records in 0 dirs" in row and "ABOVE FLOOR" not in row, row
    plain = _row(_report(_hygiene()), "Untagged fact records")
    assert "not measured" in plain and "0 records" not in plain, plain


def test_untagged_above_the_floor_makes_the_run_an_alarm(tmp_path):
    """Clause: the exit-2 rail fires on the untagged population.

    The alarm list is what `main()` prints to stderr, alerts on, and turns into
    the exit code the scheduler reads, so the condition is pinned here rather
    than at the subprocess: a run of that script that raises alarms also posts
    them to Discord, which no test should do to a live channel.
    """
    root = _blank_tree(tmp_path / "facts")
    entities = khr.load_entities(root)
    h = khr.compute_hygiene(entities, datetime.now(timezone.utc))
    # Floor at the store's own count: usable, and not below half, so the single alarm
    # below is the untagged rail and not #3222's unusable-floor alarm.
    alarms = khr._alarms({"edges_active": 100}, h, 0, 100)
    assert len(alarms) == 1, alarms
    a = alarms[0]
    for frag in ("4 fact records carry no entity tag", "80.0% of 5 records",
                 "above the 0.5% floor", "contamination rail cannot see them"):
        assert frag in a, a


def test_the_untagged_alarm_is_independent_of_the_contamination_one(tmp_path):
    """The merge alarm keeps its exact meaning and wording: 1 contaminated dir is
    still "a merge went wrong", and a tree with untagged records under the floor
    raises nothing. The two conditions are separate lines of the same list, so
    fixing the blind spot cannot silence the old one or have it stand in."""
    root = tmp_path / "facts"
    _raw_facts(root, "Intel", "state", [
        {"entity": "Intel", "fact": "released the Pro B70 GPU."},
        {"entity": "Intel Pipeline System", "fact": "Scans ArXiv nightly."},
    ])
    entities = khr.load_entities(root)
    h = khr.compute_hygiene(entities, datetime.now(timezone.utc))
    assert h["contaminated_dirs"] == 1
    assert h["untagged"] == {"facts": 0, "dirs": 0, "files": 0, "records": 2,
                             "share_pct": 0.0, "floor_pct": 0.5,
                             "over_floor": False}
    # Same usable floor as the node above, so `len(alarms) == 1` still counts the merge
    # alarm alone and not a floor alarm that arrived with #3222.
    alarms = khr._alarms({"edges_active": 100}, h, 0, 100)
    assert len(alarms) == 1 and "a merge went wrong" in alarms[0], alarms
    assert not any("entity tag" in a for a in alarms), alarms


# ─────────────────────────────────────────────────────────────────────────────
# The report's own repo prose has to name its LIVE readers (#2931)
#
# Vault 4270b5ef removed the dead 6 AM consumer from the shipped skill and from
# `autonomy/60-knowledge-health-report.md`, but three sentences in THIS repo still named
# that job as somebody who opens the report. The retired-skill prose guard could not see
# them because it keys on a quarantined skill's FOLDER SLUG, and those sentences used the
# job's human name instead, which contains no slug. Measured the day this was triaged, the
# guard read 136 paragraphs out of the report script and 36 out of this file and returned 0
# violations on both, so it was never the instrument for this fix and the nodes below are
# what it was blind to. The quarantined skill behind that slug is
# `nightly-morning-briefing`, retired by #1508 on 2026-09-25.
#
# The human name is spelled nowhere in this file on purpose: the nodes below search for it,
# so a sentence carrying it to announce its absence would be the hit. The needle is built by
# joining two words, which is also why the search can be trusted — see the injection node.

PROSE_SURFACES = ("scripts/memory/knowledge-health-report.py",
                  "tests/test_knowledge_health_hygiene.py")
#: Joined, not written: this file searches for the two-word phrase, and a file that states
#: the phrase it searches for cannot be scanned by it.
DEAD_READER_PHRASE = "morning" + " " + "briefing"
LIVE_READERS = ("research-queue-generator", "entity-resolution-sweep")
LIVE_READER_TASKS = ("#65", "#48")
#: The one repo file whose citation of the retired job's name is legitimate: it resolves an
#: entity alias, and the rewording must leave it out of its diff.
ENTITY_SWEEP_FILE = "tests/test_entity_sweep.py"


def _prose_of(text: str) -> str:
    """Every comment line and every string literal in `text`, joined into one string.

    String literals and not only docstrings: the retired claim sat in a TEST docstring, and
    its successor could equally sit in an assert message. Raises on text that does not
    compile, so a file the parse rejected is an error here and never a clean verdict.
    """
    found = [m.group(0) for m in re.finditer(r"#[^\n]*", text)]
    found += [n.value for n in ast.walk(ast.parse(text))
              if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    return "\n".join(found)


def _reader_prose(path: str) -> str:
    """`_prose_of` over a repo file, asserting the read was non-empty: a scan that read
    nothing would report every phrase as absent."""
    prose = _prose_of((ROOT / path).read_text(encoding="utf-8"))
    assert prose.strip(), f"{path}: the prose read came back empty"
    return prose


def test_the_prose_scan_finds_the_dead_reader_name_when_it_is_present():
    """Shown able to fail before its passing is believed.

    A scan that reports the name absent because it read no prose at all — wrong path, empty
    file, a walk over source that never parsed — is indistinguishable from a scan that found
    the name nowhere. So a copy of each real file gets the name injected into both a comment
    and a docstring, and the scan MUST see it there; only then does the real read below mean
    anything.
    """
    for path in PROSE_SURFACES:
        src = (ROOT / path).read_text(encoding="utf-8")
        # Appended at top level rather than spliced in at the first blank line: a splice
        # lands at whatever indentation that blank line sits at, and an indented def inside
        # a function body is a SyntaxError, which the parse below would rightly report as
        # an error instead of the injection this node is asking for.
        docstring = '"' * 3 + DEAD_READER_PHRASE + '"' * 3
        injected = (src + "\n\n# " + DEAD_READER_PHRASE + " reads this\n"
                    "def _injected_2931():\n    " + docstring + "\n")
        assert injected != src, f"{path}: nothing was injected"
        assert DEAD_READER_PHRASE in _prose_of(injected).lower(), (
            f"{path}: the scan cannot see the name even in prose written to contain it, so "
            "its verdict on the real file would mean nothing")


def test_no_comment_or_docstring_in_either_file_names_the_dead_reader():
    """Neither file mentions the retired 6 AM job anywhere — not merely in the three
    sentences #2931 named, because a fourth copy would be caught here rather than by someone
    re-reading the file. The one legitimate survivor in the repo is an entity-alias assertion
    in `tests/test_entity_sweep.py`, which resolves a real entity name and is a different
    thing; this node reads only the two surfaces above."""
    for path in PROSE_SURFACES:
        assert DEAD_READER_PHRASE not in _reader_prose(path).lower(), path


def test_the_row_cap_rationale_names_the_two_jobs_that_actually_read_the_report():
    """The comment above `SECTION_ROW_CAP` justified the cap by a page a human scrolls, in a
    report no human opens on a schedule. It has to name the two live jobs the shipped skill's
    Notes bullet names — research-queue-generator (#65) and entity-resolution-sweep (#48) —
    and keep the cap's own point, which is that the listing is cut off while the count is
    always given in full."""
    lines = (ROOT / "scripts/memory/knowledge-health-report.py").read_text(
        encoding="utf-8").splitlines()
    at = [i for i, v in enumerate(lines) if v.startswith("SECTION_ROW_CAP")]
    assert len(at) == 1, f"SECTION_ROW_CAP is defined {len(at)} times, not once"
    assert lines[at[0]] == "SECTION_ROW_CAP = 50", lines[at[0]]
    start = at[0]
    while start and lines[start - 1].lstrip().startswith("#"):
        start -= 1
    block = "\n".join(lines[start:at[0]])
    assert block.strip(), "the constant lost its rationale comment entirely"
    for want in LIVE_READERS + LIVE_READER_TASKS:
        assert want in block, f"{want} missing from the cap's rationale:\n{block}"
    assert "count" in block and ("cap" in block or "cut off" in block), block
    assert not re.search(r"\d{5,}", block), (
        f"a five-digit row count is back in the rationale, and a snapshot number in a comment "
        f"is a number nobody will re-measure:\n{block}")


def test_the_two_live_readers_are_named_where_a_reader_is_named():
    """The other half of the scan, and the control that keeps the deletion from passing on its
    own: the replacement names have to be findable by the same reading, so a rewording that
    removed the dead reader and named nobody in its place could not clear this file."""
    script = _reader_prose("scripts/memory/knowledge-health-report.py")
    for want in LIVE_READERS + LIVE_READER_TASKS:
        assert want in script, f"{want} is named nowhere in the report script's prose"


def _test_fn(name: str):
    tree = ast.parse((ROOT / "tests/test_knowledge_health_hygiene.py").read_text(
        encoding="utf-8"))
    for fn in tree.body:
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn.name == name:
            return fn
    raise AssertionError(f"{name} is gone from this file")


def test_the_two_rewritten_docstrings_keep_their_own_points():
    """Neither docstring lost the thing it was there to say.

    The first pins that the exact-duplicate line is its own row of Summary Stats, distinct
    from the Hygiene section's name-cluster line, and keeps the live reason the printed line
    matters at all: #65 and #48 read the report as a file. The second keeps that the nightly
    job INVOKES the script as a program, which is why the print has to survive `main()` and
    why that wiring is exactly what a unit test cannot see."""
    doc_a = ast.get_docstring(_test_fn(
        "test_fact_level_duplicate_line_renders_distinct_from_name_clusters"))
    doc_b = ast.get_docstring(_test_fn("test_the_script_prints_the_fact_level_total"))
    assert doc_a and doc_b, "one of the two docstrings is gone"
    assert "own row of Summary Stats" in doc_a and "name-cluster" in doc_a, doc_a
    assert "nightly job invokes" in doc_b and "unit test cannot see" in doc_b, doc_b
    for doc in (doc_a, doc_b):
        assert all(task in doc for task in LIVE_READER_TASKS), doc


def _diff_by_file(diff_text: str):
    """A unified diff as `{path: (deleted base line numbers, added head line numbers)}`.

    Per file, because a flat list of deleted line numbers is meaningless across paths: the
    first version of this helper reported the hygiene file's own docstring lines as deleted
    non-prose from the report script, since both files' deletions shared one list."""
    per = {}
    for chunk in re.split(r"(?m)^diff --git a/\S+ b/", diff_text)[1:]:
        path, _, body = chunk.partition("\n")
        removed, added, b, h = [], [], 0, 0
        for line in body.splitlines():
            head = re.match(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
            if head:
                b, h = int(head.group(1)), int(head.group(2))
            elif line.startswith(("+++", "---", "\\")):
                continue
            elif line.startswith("-"):
                removed.append(b)
                b += 1
            elif line.startswith("+"):
                added.append(h)
                h += 1
            else:
                b += 1
                h += 1
        per[path] = (removed, added)
    assert per, "the diff carried no file header, so there was nothing to split"
    return per


def _prose_lines(src: str):
    """Line numbers of `src` that are a comment, or sit inside a multi-line string."""
    spans = set()
    for tok in tokenize.generate_tokens(io.StringIO(src).readline):
        if tok.type == tokenize.COMMENT:
            spans.add(tok.start[0])
        elif tok.type == tokenize.STRING and tok.start[0] != tok.end[0]:
            spans.update(range(tok.start[0], tok.end[0] + 1))
    return spans


def _git(*args: str) -> str:
    done = subprocess.run(["git", *args], cwd=str(ROOT), capture_output=True, text=True)
    assert done.returncode == 0, f"git {' '.join(args)}: {done.stderr[:200]}"
    return done.stdout


def _phrase_removal_commit(paths):
    """The commit that took the two-word phrase out of `paths`, found by content.

    Graded against a commit located this way rather than against `HEAD^`, because the round's
    own commit is not necessarily HEAD's parent by the time the suite runs again: a rebase or
    a landing merge changes the parent, and a node that then compared against the wrong base
    would either grade an empty diff or grade someone else's change. The pickaxe lists every
    commit whose diff changed the phrase's occurrence count, and the one this node wants is
    the one where the phrase was there before and gone after.
    """
    listed = _git("log", "-S" + DEAD_READER_PHRASE, "--format=%H", "--", *paths)
    for sha in listed.split():
        parent = sha + "^"
        try:
            before = _git("show", f"{parent}:{paths[0]}")
            after = _git("show", f"{sha}:{paths[0]}")
        except AssertionError:
            continue
        if DEAD_READER_PHRASE in _prose_of(before).lower() \
                and DEAD_READER_PHRASE not in _prose_of(after).lower():
            return sha
    return ""


def test_the_rewording_removed_nothing_but_prose_and_touched_no_other_file():
    """Clause 4 as a machine check over the diff rather than a promise in a commit message.

    Every line the rewording DELETED from either file must be a comment line or a line inside
    a multi-line string of the version before it — established by tokenising that version — so
    no assertion, constant or signature can be edited away under cover of a rewording, and
    `SECTION_ROW_CAP` is asserted to be `50` on the live read above. On the added side the
    report script may gain prose only: the change there is comment-only.
    `tests/test_entity_sweep.py` must not appear in that diff at all, because its one hit for
    the phrase is an entity-alias assertion about a real entity name. The node asserts it
    found a rewording commit before it grades one, so a pickaxe that matched nothing cannot
    be reported as a clean diff.
    """
    removal = _phrase_removal_commit(list(PROSE_SURFACES))
    assert removal, (
        "no commit took the two-word phrase out of the two prose surfaces, so there is no "
        "rewording here to grade — either the fix is absent or it moved the phrase somewhere "
        "this node cannot follow")
    base = removal + "^"
    diff = _git("diff", "--unified=0", base, removal, "--", *PROSE_SURFACES,
                ENTITY_SWEEP_FILE)
    # Headers, never a substring over the diff body: this file's own prose cites that
    # filename, so a substring test here would report the citation as a touched path.
    per_file = _diff_by_file(diff)
    touched = set(per_file)
    assert ENTITY_SWEEP_FILE not in touched, (
        "the rewording touched the entity-alias assertion, which names a real entity and is "
        "not this item's prose")
    assert touched and touched <= set(PROSE_SURFACES), sorted(touched - set(PROSE_SURFACES))

    for path in sorted(touched):
        removed, added = per_file[path]
        assert removed, f"{path}: the rewording deletes no line, so that diff is empty"
        spans = _prose_lines(_git("show", f"{base}:{path}"))
        bad = [n for n in removed if n not in spans]
        assert not bad, f"{path}: deleted non-prose line(s) {bad[:6]}"
        if path == "scripts/memory/knowledge-health-report.py":
            head_spans = _prose_lines(_git("show", f"{removal}:{path}"))
            bad2 = [n for n in added if n not in head_spans]
            assert not bad2, (
                "the report script gained non-prose line(s) "
                f"{bad2[:6]}; the change there is comment-only")


# ── #3407: the human-only merge queue is printed, dated, and never an alarm ───
#
# Both members that write merge proposals write them for a person and apply
# nothing: #48's `SUFFIX_SAFE` tier is never passed to `--apply` on schedule, and
# #67 only ever proposes. The count lived only in a per-run record under
# `autonomy-runs/`, on a retention-bounded store nobody reads — so 23 approved
# clusters sat unmentioned, aged 32 days, and were re-presented as fresh.
#
# A cluster is WAITING when a dated plan file holds it with `tier ==
# "SUFFIX_SAFE"` and `status == "SAFE"`. The status filter is load-bearing: on
# the 2026-10-26 tree the tier alone matches 63 clusters, because the 40 the gate
# REFUSED share the tier and differ only in status — and dating from that set
# would date the queue from `python`, first seen 2026-09-22, a refused cluster.
# The approval date exists only in the plan FILENAME: the gate cache
# `semantic-verdicts.jsonl` carries no timestamp field at all.

import datetime as _dt                                                # noqa: E402
from datetime import date as _date                                    # noqa: E402

QUEUE_TODAY = _date(2026, 10, 30)
SUFFIX_OLDEST = "2026-09-24"          # 36 days before QUEUE_TODAY
SUFFIX_AGE = 36
PROPOSAL_OLDEST = "2026-09-23"        # 37 days, and older than any approval
PROPOSAL_AGE = 37
DRY_PLAN = "entity-merges-2026-10-30-20261030T150100Z.jsonl"
# The real apply plan of the same run carries NO marker in its name — only a
# later timestamp and a subset of the rows — which is why newest-of-the-day is
# the wrong file to read.
APPLY_PLAN = "entity-merges-2026-10-30-20261030T150213Z.jsonl"


def _plan_rows(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def _sweep_row(canonical, *, tier="SUFFIX_SAFE", status="SAFE"):
    return {"status": status, "norm_key": canonical.lower().replace(" ", ""),
            "canonical": canonical, "tier": tier, "decision": "judged",
            "variants": [[canonical, 1]], "merges": []}


def _proposal_row(canonical, variant, action, first_seen):
    return {"canonical": canonical, "variant": variant, "action": action,
            "verdict": "same", "confidence": 1.0, "cached": False,
            "first_seen_at": f"{first_seen}T02:11:00+00:00",
            "proposed_at": "2026-10-30T02:11:00+00:00",
            "last_seen_at": "2026-10-30T02:11:00+00:00"}


def _queue_store(root, *, proposals=True, extra_latest=False):
    """A memory-graph dir shaped like the live one: two run dates, the older
    holding a cluster that has since dropped out, the newer holding a dry plan
    and the apply plan of the same run."""
    graph = root / "memory-graph"
    graph.mkdir(parents=True, exist_ok=True)
    _plan_rows(graph / "entity-merges-2026-09-24-20260924T180000Z.jsonl", [
        _sweep_row("Alpha"), _sweep_row("Beta"),
        _sweep_row("Gamma"),                       # approved then, gone now
        _sweep_row("Delta", status="AMBIGUOUS"),   # refused, and stays refused
    ])
    _plan_rows(graph / DRY_PLAN, [
        _sweep_row("Alpha"), _sweep_row("Beta"),
        _sweep_row("Epsilon"),                     # approved later than Alpha
        _sweep_row("Delta", status="AMBIGUOUS"),
        _sweep_row("Kappa", tier="PUNCT"),         # applied unattended, not for a human
    ])
    _plan_rows(graph / APPLY_PLAN, [_sweep_row("Kappa", tier="PUNCT")])
    if extra_latest:
        _plan_rows(graph / "entity-merges-latest.jsonl", [_sweep_row("Zeta")])
    if proposals:
        _plan_rows(graph / "semantic-proposals-latest.jsonl", [
            _proposal_row("Gemma", "gemma", "merge", PROPOSAL_OLDEST),
            _proposal_row("Claude", "claude", "merge", "2026-10-21"),
            _proposal_row("Vllm", "vllm", "alias_only", "2026-09-20"),
        ])
    return graph


def _queue(**over):
    q = {"suffix_clusters": 3, "suffix_oldest_date": SUFFIX_OLDEST,
         "suffix_age_days": SUFFIX_AGE, "suffix_refused": 1, "suffix_tier_total": 4,
         "suffix_no_data": None, "merge_proposals": 2, "alias_only": 1,
         "proposals_oldest_date": PROPOSAL_OLDEST, "proposals_age_days": PROPOSAL_AGE,
         "proposals_no_data": None, "plans_scanned": 3,
         "newest_plan_date": "2026-10-30", "measured_on": "2026-10-30"}
    q.update(over)
    return q


def _report_line(report, needle):
    lines = [l for l in report.splitlines() if needle in l]
    assert len(lines) == 1, f"expected exactly one line containing {needle!r}"
    return lines[0]


# -- clause 1: the count is the gate-approved suffix rows, and prints at zero --

def test_the_suffix_count_is_the_safe_rows_of_the_suffix_tier(tmp_path):
    """3 waiting, not the 4 that share the tier and not the PUNCT row either.

    `Delta` is the gate-refused cluster (same tier, status AMBIGUOUS) and `Kappa`
    is a PUNCT cluster #48 applies unattended, so neither is "waiting on a
    person". `Gamma` was approved on 2026-09-24 but is absent from the newest
    run's plan, so it is no longer something a person could apply.
    """
    graph = _queue_store(tmp_path, extra_latest=True)
    q = _kg_hygiene().merge_queue_report(graph, today=QUEUE_TODAY)
    assert q["suffix_clusters"] == 3
    assert q["suffix_refused"] == 1 and q["suffix_tier_total"] == 4
    assert q["suffix_no_data"] is None
    # The `-latest` pointer is not a dated plan: it can be read as the newest
    # document while the run writing it is still going, and `Zeta` is in no
    # dated plan at all.
    assert "zeta" not in str(q)


def test_the_suffix_count_reads_the_dry_plan_not_the_apply_plan_of_the_run(tmp_path):
    """Newest-of-the-day is the apply plan, and it holds no approved suffix row.

    On the live tree 2026-10-30 the newest file is
    `entity-merges-2026-10-30-20261030T150213Z.jsonl`: 109 rows, 0 approved
    suffix clusters, written a minute after the dry plan that holds the 23. A
    newest-of-the-day reading therefore reports a drained queue.
    """
    graph = _queue_store(tmp_path)
    newest = max(graph.glob("entity-merges-*.jsonl"), key=lambda p: p.name)
    assert newest.name == APPLY_PLAN
    assert _jsonl_suffix_safe(newest) == 0
    assert _kg_hygiene().merge_queue_report(graph, today=QUEUE_TODAY)["suffix_clusters"] == 3


def _jsonl_suffix_safe(path):
    return sum(1 for l in path.read_text().splitlines() if l.strip()
               and json.loads(l).get("tier") == "SUFFIX_SAFE"
               and json.loads(l).get("status") == "SAFE")


def test_the_suffix_row_prints_the_count_and_names_the_excluded_refused_set():
    row = _report_line(_report(_hygiene(merge_queue=_queue())),
                       "| Merge proposals left for a human")
    assert "3 gate-approved suffix clusters" in row, row
    assert "1 gate-REFUSED clusters of the 4 sharing the tier are excluded" in row, row


def test_an_empty_suffix_queue_still_prints_a_zero():
    """A drained queue is a real state and must not be a missing row."""
    q = _queue(suffix_clusters=0, suffix_oldest_date=None, suffix_age_days=None,
               suffix_refused=0, suffix_tier_total=0)
    row = _report_line(_report(_hygiene(merge_queue=q)),
                       "| Merge proposals left for a human")
    assert "0 gate-approved suffix clusters" in row, row
    assert "age unknown" in row, row


def test_an_empty_but_readable_queue_is_not_reported_as_no_data(tmp_path):
    graph = tmp_path / "memory-graph"
    graph.mkdir(parents=True)
    _plan_rows(graph / DRY_PLAN, [_sweep_row("Delta", status="AMBIGUOUS")])
    q = _kg_hygiene().merge_queue_report(graph, today=QUEUE_TODAY)
    assert q["suffix_clusters"] == 0
    assert q["suffix_no_data"] is None, "a refused-only plan is readable, not absent"


# -- clause 2: the proposal count is #67's merge rows, alias_only excluded ----

def test_the_proposal_count_is_merge_rows_only(tmp_path):
    graph = _queue_store(tmp_path)
    q = _kg_hygiene().merge_queue_report(graph, today=QUEUE_TODAY)
    assert q["merge_proposals"] == 2, "the alias_only row must not join the count"
    assert q["alias_only"] == 1


def test_the_proposal_row_prints_the_count_and_names_the_excluded_alias_only():
    row = _report_line(_report(_hygiene(merge_queue=_queue())),
                       "| Merge proposals left for a human")
    assert "2 #67 merge proposals" in row, row
    assert "1 `alias_only` proposals excluded" in row, row


# -- clause 3: each number carries the age of its oldest entry ----------------

def test_the_suffix_age_is_the_oldest_dated_plan_holding_a_waiting_cluster(tmp_path):
    """36 days, from the earliest plan holding `Alpha` — not from the newest plan.

    `Gamma`'s 2026-09-24 approval does not count: it is no longer waiting. And
    the date had to come from the filename, because the gate cache that granted
    the approval stores no timestamp.
    """
    q = _kg_hygiene().merge_queue_report(_queue_store(tmp_path), today=QUEUE_TODAY)
    assert q["suffix_oldest_date"] == SUFFIX_OLDEST
    assert q["suffix_age_days"] == SUFFIX_AGE


def test_the_proposal_age_is_the_earliest_first_seen_among_merge_rows(tmp_path):
    """37 days from `first_seen_at`, and the alias_only row older than it is ignored."""
    q = _kg_hygiene().merge_queue_report(_queue_store(tmp_path), today=QUEUE_TODAY)
    assert q["proposals_oldest_date"] == PROPOSAL_OLDEST
    assert q["proposals_age_days"] == PROPOSAL_AGE


def test_an_unparseable_first_seen_loses_its_row_from_the_age_but_not_the_count(tmp_path):
    graph = _queue_store(tmp_path)
    rows = [_proposal_row("Gemma", "gemma", "merge", "not-a-date"),
            _proposal_row("Claude", "claude", "merge", "2026-10-21")]
    _plan_rows(graph / "semantic-proposals-latest.jsonl", rows)
    q = _kg_hygiene().merge_queue_report(graph, today=QUEUE_TODAY)
    assert q["merge_proposals"] == 2
    assert q["proposals_oldest_date"] == "2026-10-21"
    assert q["proposals_age_days"] == 9


def test_the_row_prints_both_ages_beside_their_dates():
    row = _report_line(_report(_hygiene(merge_queue=_queue())),
                       "| Merge proposals left for a human")
    assert f"waiting {SUFFIX_AGE} days (since {SUFFIX_OLDEST})" in row, row
    assert f"waiting {PROPOSAL_AGE} days (since {PROPOSAL_OLDEST})" in row, row


# -- clause 4: reading the queue cannot break the report or trip the alarm ----

def test_an_absent_queue_store_prints_the_row_with_a_no_data_reason(tmp_path):
    q = _kg_hygiene().merge_queue_report(tmp_path / "memory-graph", today=QUEUE_TODAY)
    assert q["suffix_clusters"] == 0 and q["merge_proposals"] == 0
    assert q["suffix_no_data"] == "no dated entity-merges-*.jsonl plan file"
    assert q["proposals_no_data"] == "semantic-proposals-latest.jsonl is absent"
    row = _report_line(_report(_hygiene(merge_queue=q)),
                       "| Merge proposals left for a human")
    assert "no data: no dated entity-merges-*.jsonl plan file" in row, row
    assert "no data: semantic-proposals-latest.jsonl is absent" in row, row


def test_an_empty_plan_and_an_empty_proposal_file_say_which(tmp_path):
    graph = tmp_path / "memory-graph"
    graph.mkdir(parents=True)
    (graph / DRY_PLAN).write_text("", encoding="utf-8")
    (graph / "semantic-proposals-latest.jsonl").write_text("", encoding="utf-8")
    q = _kg_hygiene().merge_queue_report(graph, today=QUEUE_TODAY)
    assert q["suffix_no_data"] == "no readable row in any plan file"
    assert q["proposals_no_data"] == "semantic-proposals-latest.jsonl holds no readable row"


def test_a_torn_plan_line_is_skipped_and_the_section_stands(tmp_path):
    """One corrupt line cannot cost the report its Hygiene section."""
    graph = _queue_store(tmp_path)
    with open(graph / DRY_PLAN, "a", encoding="utf-8") as fh:
        fh.write("{ this line was never closed\n")
    q = _kg_hygiene().merge_queue_report(graph, today=QUEUE_TODAY)
    assert q["suffix_clusters"] == 3 and q["suffix_no_data"] is None
    body = _report(_hygiene(merge_queue=q))
    assert "## Hygiene" in body and "| Provenance coverage" in body


def _apply_report(graph, pairs, *, day="2026-11-16",
                  name="entity-merges-applied-2026-11-16-20261116T010911Z.json"):
    """An apply report of `pairs`, the way `entity-resolution-sweep.py` writes one."""
    (graph / name).write_text(
        json.dumps({"tiers_allowed": ["SUFFIX_SAFE"], "applied_clusters": len(pairs),
                    "alias_writes": len(pairs), "report_status": "complete",
                    "date": day, "variant_to_canonical": dict(pairs)}),
        encoding="utf-8")
    return graph


def _row_for(graph, today=QUEUE_TODAY):
    """The Hygiene row as the nightly report prints it, for one graph directory."""
    q = _kg_hygiene().merge_queue_report(graph, today=today)
    return _report_line(_report(_hygiene(merge_queue=q)),
                        "| Merge proposals left for a human")


def test_an_apply_moves_the_row_because_the_row_states_the_applied_count(tmp_path):
    """#4369 clause 3: the applied number, with its date, beside the waiting number.

    Measured on the live reports across the 2026-11-19 01:09Z apply of 12 SUFFIX
    clusters, `knowledge-health-2026-11-16.md:299` read `25 gate-approved suffix
    clusters (waiting 53 days)`, and `knowledge-health-2026-11-19.md:299` — written
    13:00Z, some twenty hours AFTER that apply — read `24 … (waiting 56 days)`. Minus
    one, with a RISEN age: the row counts the gate-approved set of the newest plan, which
    had refilled with 11 freshly-approved clusters, and the clusters still waiting are the
    oldest in the store. §5's acceptance sentence, "down by N (=12) with a REDUCED oldest
    age", was unreachable for any apply, and the apply stayed invisible on the one surface
    a person reads.

    This fixture is that arithmetic at its smallest: three approved clusters in
    `_queue_store`, one of them (`Alpha`) now committed by an apply report. The waiting
    count goes 3 → 2 and the applied count goes absent → stated, with the day of the
    apply. The waiting figure may net against refills; the applied figure cannot.
    """
    graph = _apply_report(_queue_store(tmp_path), {"Alpha": "Alpha service"})

    row = _row_for(graph)

    assert "2 gate-approved suffix clusters" in row, row
    assert ", 1 applied 2026-11-16" in row, row


def test_a_row_with_no_applies_states_none_rather_than_omitting_the_field(tmp_path):
    """The field is always there, so a missing apply never reads as no apply happened.

    "none applied on record" is the state #4196 and #4008 asserted in their closures —
    "0 of 50 applied reports carry a SUFFIX tier", "Apply never ran" — and which was false
    31 hours after #4196 closed. Printing the sentence every run is what turns the first
    apply into a change in the row rather than a new field nobody notices.
    """
    row = _row_for(_queue_store(tmp_path, proposals=False))

    assert "3 gate-approved suffix clusters" in row, row
    assert "none applied on record" in row, row


def test_the_merge_queue_is_never_fed_to_the_alarm_channel():
    """A non-empty queue is the DESIGNED state, so it must not exit 2.

    The alarm channel is reserved for counts a job can repair itself: a
    contaminated dir, an untagged share, a duplicate fact ID. `SUFFIX_SAFE` is
    never applied on schedule and #67 never applies at all, so an alarm here
    would fire every night forever on a state nothing can fix, and would teach
    a reader to ignore the channel. A repairable alarm still has to fire beside
    the same queue, which is what the second half of this node pins.
    """
    queue_hygiene = _hygiene(merge_queue=_queue())
    store = {"edges_total": 100, "edges_active": 100}
    assert khr._alarms(store, queue_hygiene, 0, 80) == []
    # Contamination trips its own alarm over the SAME non-empty queue, and the
    # two wordings must not be confused: the repairable alarm's own sentence
    # contains "a merge went wrong", so the filter keys on the queue's terms.
    broken = _hygiene(merge_queue=_queue(), contaminated_dirs=2, foreign_facts=3,
                      contaminated=[("Foo", "Bar", 3)])
    alarms = khr._alarms(store, broken, 0, 80)
    assert len(alarms) == 1 and "2 directories" in alarms[0], alarms
    assert not [a for a in alarms
                if any(t in a.lower() for t in ("suffix", "proposal", "queue"))], alarms


def _run_script(tmp_path, graph, *extra):
    """`main()` as the nightly job runs it, over an ephemeral data root."""
    import subprocess
    from app import kg_store

    root = tmp_path / "facts"
    _facts(root, "vLLM", "state", [("vLLM", "serves openai api")])
    db = tmp_path / "kg.sqlite"
    st = kg_store.configure(db)
    st.facts_idx.reindex(sorted(root.rglob("*.md")), root=root)
    kg_store.reset()

    out = tmp_path / "out"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts/memory/knowledge-health-report.py"),
         "--facts-dir", str(root), "--output-dir", str(out),
         "--merge-queue-dir", str(graph), *extra],
        capture_output=True, text=True, timeout=300,
        env={**os.environ, "LLOYD_KG_DB": str(db), "LLOYD_FACTS_ROOT": str(root),
             "LLOYD_DATA": str(tmp_path)})
    dated = next(out.glob("knowledge-health-*.md"))
    run_date = _dt.datetime.strptime(
        dated.name[len("knowledge-health-"):][:10], "%Y-%m-%d").date()
    return proc, dated.read_text(), run_date


def test_a_full_human_queue_leaves_the_nightly_exit_status_at_zero(tmp_path):
    """Clause 4 end to end: the row is in the report the job writes, the number
    is on stdout where an operator reads it, and exit status stays 0 WITHOUT
    `--no-alarm-exit` — the flag is what would hide an alarm, so passing it here
    would pin nothing.

    Ages are read off the report's own run date rather than `QUEUE_TODAY`,
    because this node runs the real `main()`, which dates from the clock: the
    fixture's dates are what the queue holds, the run date is what the script
    measures them against, and a node that hardcoded today's number would rot
    tomorrow.
    """
    proc, report, run_date = _run_script(tmp_path, _queue_store(tmp_path))
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert "ALARM" not in proc.stderr, proc.stderr[-1500:]
    row = _report_line(report, "| Merge proposals left for a human")
    suffix_age = (run_date - _dt.date.fromisoformat(SUFFIX_OLDEST)).days
    proposal_age = (run_date - _dt.date.fromisoformat(PROPOSAL_OLDEST)).days
    assert "3 gate-approved suffix clusters" in row
    assert f"waiting {suffix_age} days (since {SUFFIX_OLDEST})" in row, row
    assert f"waiting {proposal_age} days (since {PROPOSAL_OLDEST})" in row, row
    assert "2 #67 merge proposals" in row
    # The same figure on the job's stdout, which is what an operator reads.
    assert ("Merge proposals left for a human: 3 gate-approved suffix clusters"
            in proc.stdout), proc.stdout[-1500:]


# --- #3849: the index measured against the walk it never compared ----------------
#
# Everything above measures the markdown tree. The store on the other side of that
# tree carried 12 fact rows and 43 entity rows the tree cannot show, and the one
# report line that denominates over the index (`Provenance coverage`, printed as
# 100.0% of 191,433) CERTIFIED those rows while every other hygiene metric ignored
# them. These tests are the comparison, in both directions, on one store read.

def _indexed_facts(root: Path, entity: str, category: str, ids: list[str]) -> Path:
    """One fact file written on disk AND indexed, so the two surfaces agree on it.

    The file is the shape `load_entities()` parses, and it reaches `facts_idx` only
    through `update_file` with the same `root` — so an agreement in these fixtures is
    a real agreement between the writer and the reader, and a disagreement is exactly
    the fault being pinned, not an artefact of a hand-made index row.
    """
    d = root / entity
    d.mkdir(parents=True, exist_ok=True)
    body = "".join(
        f'  - id: {i}\n    fact: "fact {i}"\n'
        f"    created_at: '2026-10-01T00:00:00Z'\n"
        f"    source_doc: 'knowledge/x-{i}.md'\n"
        for i in ids)
    p = d / f"{entity}-{category}.md"
    p.write_text("---\ntype: facts\n"
                 f'entity: "{entity}"\ncategory: {category}\n'
                 "source_doc: 'knowledge/x.md'\n"
                 f"facts:\n{body}---\n", encoding="utf-8")
    return p


def _two_entity_tree(tmp_path):
    """A tree the walk parses cleanly: two entity dirs, one fact file each."""
    root = tmp_path / "facts"
    a = _indexed_facts(root, "Alpha", "state", ["st-001", "st-002"])
    b = _indexed_facts(root, "Beta", "skill", ["skl-001"])
    return root, [a, b]


def _walked(root: Path) -> dict:
    """The walk's own output exactly as the report builds it: file -> records."""
    entities = khr.load_entities(root)
    return {entry["file"]: len(entry["facts"])
            for entries in entities.values() for entry in entries}


def _one_deleted_file_one_dirless_entity(tmp_path):
    """Two parsed entity dirs + an indexed file deleted from disk + a registered
    entity that never made a directory. Clause 3's fixture, one build for both tests.
    """
    from app.kg_store import KGStore

    root, files = _two_entity_tree(tmp_path)
    db = KGStore(tmp_path / "kg.sqlite")
    for f in files:
        db.facts_idx.update_file(f, root=root)
        db.entities.register(f.parent.name)
    # An indexed file vanishes. Nothing in the report noticed: `reindex()` would
    # expire the row and the nightly run never calls it.
    gone = _indexed_facts(root, "Gamma", "state", ["st-001"])
    db.facts_idx.update_file(gone, root=root)
    db.entities.register("Gamma")
    gone.unlink()
    # A registry row that never landed a directory. Gamma's DIRECTORY is still there
    # (only the file is unlinked), which is why `unregistered_dirs` stays empty here:
    # Gamma is registered, so a directory the registry lacks is what is absent.
    db.entities.register("Delta Unwritten")
    return root, db


def _unregistered_dir_and_a_short_parsed_file(tmp_path):
    """The two populations every other fixture here pins only at zero.

    - `Epsilon`: an EMPTY directory the registry has never heard of — clause 1's
      REVERSE direction, and the live shape exactly: `Databricks AI` and `Experiments`
      are the two directories with no `entities` row and each holds 0 top-level `.md`.
      Empty, because `facts_idx.update_file` registers the entity it indexes, so any
      indexed directory would be registered by construction and the reverse direction
      could never be non-empty; and an empty one keeps `unwalked_files` at 0, so each
      non-zero field below is the one this fixture set out to make non-zero.
      Without it `unregistered_dirs` is `[]` in every fixture in this file, so an
      implementation that returned `[]` unconditionally, or subtracted the dirs from
      the ghost count, would pass every test.
    - `Zeta`: indexed with three records, then rewritten on disk with two. The index
      still carries three rows for a file the walk now parses at two — the live
      `under_parsed_rows=4`, whose own cause is this report's front-matter reader
      stopping at an interior `---`, reproduced here by the benign route so the test
      pins the COUNT and not that bug.
    """
    from app.kg_store import KGStore

    root = tmp_path / "facts"
    db = KGStore(tmp_path / "kg.sqlite")
    (root / "Epsilon").mkdir(parents=True, exist_ok=True)
    zeta = _indexed_facts(root, "Zeta", "skill", ["sk-001", "sk-002", "sk-003"])
    db.facts_idx.update_file(zeta, root=root)
    db.entities.register("Zeta")      # Epsilon deliberately never registered
    _indexed_facts(root, "Zeta", "skill", ["sk-001", "sk-002"])   # 3 rows, 2 on disk
    return root, db


def test_the_reverse_direction_and_the_short_parse_are_counted_as_themselves(tmp_path):
    """Clause 1's remaining half: the reverse direction comes back as DATA, and the
    surplus living in a file the walk DID open is its own number.

    Every other fixture in this file has `unregistered_dirs == []` and
    `under_parsed_rows == 0`, which is why an implementation that always returned an
    empty list, or that netted directories against ghosts, survived the first review.
    Here one directory has no registry row while zero entities are missing a directory,
    so a netted `entities` would print `-1`, or `0` with the directories unmentioned,
    and a `unregistered_dirs` that was never populated prints nothing.

    `facts` must read 1 from `under_parsed_rows` alone with `unopened_rows` at 0: the
    two halves name different broken things. The 4 of the live 12 that sit in
    short-parsed files are this monitor going blind; the other 8 are the store holding
    rows for files nobody can open — and only the second half falls the count to 8 if
    the front-matter truncation is ever fixed.
    """
    root, db = _unregistered_dir_and_a_short_parsed_file(tmp_path)
    try:
        recon = khr.count_index_ghosts(_walked(root), root, store=db)
        assert recon.get("error") is None, recon
        assert recon["unregistered_dirs"] == ["Epsilon"], (
            f"the directory with no registry row must come back as data: {recon}")
        # Returned beside the ghost count, not folded into it: nothing is missing a
        # directory here, so any subtraction would move this number.
        assert recon["entities"] == 0 and recon["ghost_names"] == [], recon
        assert (recon["under_parsed_rows"], recon["under_parsed_paths"]) == (1, 1), recon
        assert (recon["unopened_rows"], recon["unopened_paths"]) == (0, 0), recon
        assert recon["facts"] == 1, "the surplus is the short parse, and only that"
        assert recon["unwalked_files"] == 0, (
            "Epsilon holds no file for the index to lack; the empty dir is the only "
            "thing about it the registry does not know")
        assert recon["index_short_rows"] == 0, (
            "the walk parses FEWER than the index here; the opposite tilt is a "
            "different tail and must not absorb this one")

        row = _report_line(_report(_hygiene(), index_ghosts=recon),
                           "Index rows with no file")
        assert "**1 fact rows / 0 entity rows**" in row, row
        assert "1 in files the walk parsed short over 1 path(s)" in row, row
        assert "0 in files the walk never opened" in row, row
        assert "1 dir(s) with no registry row: 'Epsilon'" in row, (
            f"the reverse direction must be printed as not-counted, not netted: {row}")
    finally:
        db.close()


def test_the_row_counts_index_rows_the_walk_never_opened_and_dirless_entities(tmp_path):
    """Clause 1: both counts come off ONE walk and ONE store read.

    The store side is built by `facts_idx.update_file` from the very files the walk
    parses, so a zero here means the two surfaces genuinely agree; then one fault per
    population is introduced and each must land in its own count.
    """
    root, db = _one_deleted_file_one_dirless_entity(tmp_path)
    try:
        recon = khr.count_index_ghosts(_walked(root), root, store=db)
        assert recon.get("error") is None, recon
        assert recon["facts"] == 1, f"the deleted file's row must count once: {recon}"
        assert recon["entities"] == 1, f"the dirless entity must count once: {recon}"
        # The attribution, not just a total: which side of the fact fault, which name.
        assert recon["unopened_rows"] == 1 and recon["unopened_paths"] == 1
        assert recon["under_parsed_rows"] == 0 and recon["under_parsed_paths"] == 0
        assert recon["unwalked_files"] == 0, "both surfaces hold the same two files"
        assert recon["ghost_names"] == ["Delta Unwritten"], recon["ghost_names"]
        assert recon["registry_rows"] == 4, "Alpha, Beta, Gamma and Delta are registered"
        # The reverse direction is reported, not dropped: Gamma's directory went with
        # the file, so no directory is left that the registry lacks.
        assert recon["unregistered_dirs"] == [], recon["unregistered_dirs"]
    finally:
        db.close()


def test_the_hygiene_row_prints_zero_and_names_the_failure_instead(tmp_path,
                                                                   monkeypatch):
    """Clause 2: the row is on the page at zero, and an unreadable store prints the
    reason rather than `0`.

    `0` on this row reads as "both surfaces agree" to every reader of the table
    including `_alarms`, so a failed read that printed `0` would be the loudest
    possible false clean. This is `KGStore.store()`'s own #1236 rule, applied to a
    second reader: never hand a caller `0` rows for an absent file.
    """
    from app.kg_store import KGStore, StoreUnavailable

    root, files = _two_entity_tree(tmp_path)
    db = KGStore(tmp_path / "kg.sqlite")
    try:
        for f in files:
            db.facts_idx.update_file(f, root=root)
            db.entities.register(f.parent.name)
        clean = khr.count_index_ghosts(_walked(root), root, store=db)
        assert (clean["facts"], clean["entities"]) == (0, 0), clean
        row = _report_line(_report(_hygiene(), index_ghosts=clean),
                           "Index rows with no file")
        assert "**0 fact rows / 0 entity rows**" in row, row
    finally:
        db.close()

    class _LockedIndex:
        def __init__(self):
            self.file_row_counts = lambda: (_ for _ in ()).throw(
                RuntimeError("database is locked"))

    class _LockedStore:
        facts_idx = _LockedIndex()

        class entities:
            @staticmethod
            def all():
                return []

    broken = khr.count_index_ghosts(_walked(root), root, store=_LockedStore())
    assert broken.get("error") and "database is locked" in broken["error"], broken
    row = _report_line(_report(_hygiene(), index_ghosts=broken),
                       "Index rows with no file")
    assert "not measured" in row and "database is locked" in row, row
    assert "fact rows" not in row, f"a failed read must never print a count: {row}"

    def _absent():
        raise StoreUnavailable("no knowledge-graph database at /x/kg.sqlite")
    monkeypatch.setattr(khr, "_kg_store", _absent)
    missing = khr.count_index_ghosts(_walked(root), root)
    assert "no knowledge-graph database" in missing["error"], missing
    row = _report_line(_report(_hygiene(), index_ghosts=missing),
                       "Index rows with no file")
    assert "not measured" in row and "knowledge-graph database" in row, row
    assert "fact rows" not in row, row
    # And a run that never measured at all (the key absent) still prints the row.
    row = _report_line(_report(_hygiene()), "Index rows with no file")
    assert "not measured" in row, row


def test_one_missing_file_and_one_missing_directory_print_one_and_one(tmp_path):
    """Clause 3: the two populations are counted separately and cannot cancel.

    Exactly the item's fixture — two entity dirs the walk parses, the index holding
    one fact row whose file was deleted, and one entity registered with no directory.
    A single reconciled total would print 0 for one fault of each kind and read as
    clean; a file that vanished and a directory that never existed are different
    faults with different remedies, so the row prints 1 and 1.
    """
    root, db = _one_deleted_file_one_dirless_entity(tmp_path)
    try:
        recon = khr.count_index_ghosts(_walked(root), root, store=db)
        assert (recon["facts"], recon["entities"]) == (1, 1), recon
        row = _report_line(_report(_hygiene(), index_ghosts=recon),
                           "Index rows with no file")
        assert "**1 fact rows / 1 entity rows**" in row, row
        # Neither population may print zero while both hold a fault. Matched on each
        # population's own phrase, because the cell bolds the pair as one run —
        # `"**0**" not in row` could not fire even under a netting implementation.
        assert "0 fact rows" not in row and "/ 0 entity rows" not in row, (
            f"the two faults netted out, which they must never do: {row}")
        # Each half names its own population, so the attributions cannot blur.
        assert "1 in files the walk never opened over 1 path(s)" in row, row
        assert "registry names: 'Delta Unwritten'" in row, row
    finally:
        db.close()


#: The dates a real `count_index_ghosts()` returns beside its entity count (#3953):
#: the live oldest and newest `created_at` of 2026-11-08, so a fixture that only
#: changes the counts still carries the shape the alarm has to read.
LIVE_OLDEST_GHOST = "2026-09-23T04:24:54+00:00"
LIVE_NEWEST_GHOST = "2026-11-08T02:41:12+00:00"


def _ghosts(facts: int, entities: int, *, newest: str | None = LIVE_NEWEST_GHOST,
            oldest: str | None = LIVE_OLDEST_GHOST) -> dict:
    """One `count_index_ghosts()` result, shaped as the shipped reader returns it.

    `newest`/`oldest` travel with the counts because that is what the module returns
    above the floor (#3953); pass `oldest=None` to hold a population with no
    registry date at all, and `without_dates=True` at the call site to drop the keys.
    """
    return {"facts": facts, "entities": entities, "error": None,
            "unopened_rows": facts, "unopened_paths": 1 if facts else 0,
            "under_parsed_rows": 0, "under_parsed_paths": 0,
            "index_short_rows": 0, "index_short_paths": 0,
            "unwalked_files": 0, "unregistered_dirs": [],
            "registry_rows": entities, "ghost_names": [],
            "newest_ghost": newest, "oldest_ghost": oldest}


def test_the_ghost_alarm_fires_only_above_the_named_floor():
    """Clause 4: `GHOST_INDEX_ROWS_ALARM_FLOOR = 60` gates the alarm.

    Today's live readings are 12 fact rows and 44 entity rows, so the nightly exit
    status on the day this lands is exactly what it was before — an alarm that fired
    on the residue would be noise from day one, and a number nobody can act on
    overnight is a footnote with a bell attached. Above the floor the line names WHICH
    population drifted and how many, because an orphaned fact row (a vanished file, or
    a scratch writer that reached the live store) and an orphaned entity row (a
    registration that never landed) are not the same repair.

    The fixture now carries the newest and oldest ghost dates #3953 adds, so the
    at-or-below-the-floor silence below is pinned WITH those dates present: a
    population that has a date to print is still not a population that may ring the
    bell, and that is what keeps the nightly exit status unchanged.
    """
    assert khr.GHOST_INDEX_ROWS_ALARM_FLOOR == 60
    store = {"edges_active": 53416}

    # Today's tree: silent, both populations, and at the floor exactly.
    assert khr._alarms(store, _hygiene(), 0, 53416, _ghosts(12, 43)) == []
    assert khr._alarms(store, _hygiene(), 0, 53416, _ghosts(60, 60)) == []

    over_facts = khr._alarms(store, _hygiene(), 0, 53416, _ghosts(61, 12))
    assert len(over_facts) == 1, over_facts
    assert "61 facts_idx rows" in over_facts[0], over_facts[0]
    assert "no directory" not in over_facts[0], (
        f"the entity population is at 12, below the floor, so its own line must not "
        f"appear: {over_facts[0]}")

    over_entities = khr._alarms(store, _hygiene(), 0, 53416, _ghosts(12, 61))
    assert len(over_entities) == 1, over_entities
    assert "61 `entities` rows" in over_entities[0], over_entities[0]
    assert "no directory" in over_entities[0], over_entities[0]

    both = khr._alarms(store, _hygiene(), 0, 53416, _ghosts(61, 121))
    assert len(both) == 2, both
    assert any("61 facts_idx rows" in a for a in both), both
    assert any("121 `entities` rows" in a for a in both), both

    # An unmeasured population cannot alarm: a row that prints `not measured` must
    # not also hand the run a clean exit code.
    assert khr._alarms(store, _hygiene(), 0, 53416,
                       {"error": "store unavailable: no such file"}) == []
    assert khr._alarms(store, _hygiene(), 0, 53416, None) == []
    # And the four-argument call every existing test uses is unaffected.
    assert khr._alarms(store, _hygiene(), 0, 53416) == []


# ── #3953: the ghost count carries the date its newest row was registered ──────────
#
# A count alone cannot tell the two stories apart. 44 directory-less `entities` rows
# measured 2026-11-08, 13 of them registered on or after 2026-09-24, is ~2 entity
# ghosts a week — a drip that reaches 60 by itself about early January 2027. A leak
# would put the same 60 rows there in days. The count is identical in both cases; the
# NEWEST registered date is not, so the number has to travel with the date it belongs
# to, and the alarm line has to print it.

def _ghost_dated_tree(tmp_path, monkeypatch):
    """Three registered entities with NO directory, dated 2026-01-01, -02 and -03,
    beside two entities that DO have a directory and are dated OUTSIDE that range.

    The registry order is chosen so the fixture cannot pass by accident: `rows()`
    returns `ORDER BY name`, which here is `Ghost One` (2026-01-02), `Ghost Three`
    (2026-01-03), `Ghost Two` (2026-01-01) — so neither end of the read is the newest
    or the oldest row, and only a comparison over the dates finds both.

    The two directory-backed entities are dated 2025-12-20 and 2026-06-15, one on each
    side of the ghost range, because that is what makes "the dates describe the counted
    ghost population" a testable claim rather than a sentence: a reader that took the
    whole registry would return 2025-12-20 and 2026-06-15 and fail on both ends.

    Dates are set through `app.kg_store._now`, the only writer of `created_at`
    (`register()` stamps it), so the rows reach the store the way production rows do.
    """
    from app import kg_store
    from app.kg_store import KGStore

    root, files = _two_entity_tree(tmp_path)          # Alpha and Beta, both on disk
    db = KGStore(tmp_path / "kg.sqlite")
    # Registered BEFORE the index write on purpose: `facts_idx.update_file` registers
    # the entity it indexes, and `register()` on an existing row leaves `created_at`
    # alone — so stamping here is the only way these rows keep the dates below.
    for f, stamp in zip(files, ("2025-12-20T10:00:00+00:00", "2026-06-15T10:00:00+00:00")):
        monkeypatch.setattr(kg_store, "_now", lambda s=stamp: s)
        db.entities.register(f.parent.name)
    for f in files:
        db.facts_idx.update_file(f, root=root)
    for name, stamp in (("Ghost One", "2026-01-02T09:00:00+00:00"),
                        ("Ghost Three", "2026-01-03T09:00:00+00:00"),
                        ("Ghost Two", "2026-01-01T09:00:00+00:00")):
        monkeypatch.setattr(kg_store, "_now", lambda s=stamp: s)
        db.entities.register(name)                    # never a directory: these are ghosts
    return root, db


def test_the_ghost_count_also_returns_its_newest_and_oldest_registered_date(tmp_path,
                                                                           monkeypatch):
    """Clauses 1 and 2: the two dates describe the GHOSTS, not the registry.

    Both ends are pinned, and against a fixture in which the rest of the registry sits
    outside the ghost date range on both sides, so an implementation that dated the
    whole population fails at each end rather than passing on one of them.
    """
    root, db = _ghost_dated_tree(tmp_path, monkeypatch)
    try:
        recon = khr.count_index_ghosts(_walked(root), root, store=db)
        assert recon.get("error") is None, recon
        assert recon["entities"] == 3, recon
        assert recon["ghost_names"] == ["Ghost One", "Ghost Three", "Ghost Two"], recon
        assert str(recon["newest_ghost"]).startswith("2026-01-03"), (
            f"the newest of the three counted ghosts, not the newest row on the "
            f"registry (Beta is dated 2026-06-15): {recon}")
        assert str(recon["oldest_ghost"]).startswith("2026-01-01"), (
            f"the oldest of the three counted ghosts, not the oldest row on the "
            f"registry (Alpha is dated 2025-12-20): {recon}")
        assert recon["entities"] == 3 and recon["registry_rows"] == 5, (
            "three ghosts out of five registered rows is the whole point of scoping "
            "the dates to the counted population")
    finally:
        db.close()


class _RowsOnlyStore:
    """A store that yields registry ROWS and refuses the name-only read.

    Clause 1's other half: `entities.all()` (`app/kg_store.py:1097`) returns bare
    names, so it cannot be where a `created_at` comes from, while `entities.rows()`
    (`app/kg_store.py:1146`) returns the dicts that carry the column. Making `all()`
    raise means a regression back to the name read cannot quietly return dates from
    somewhere else — `count_index_ghosts` catches the exception and returns its
    `{"error": ...}` value, which the node below refuses.
    """

    class _Idx:
        def file_row_counts(self):
            return {}

    class _Ent:
        def rows(self):
            return [{"name": "Ghost One", "created_at": "2026-01-02T09:00:00+00:00"},
                    {"name": "Ghost Three", "created_at": "2026-01-03T09:00:00+00:00"},
                    {"name": "Ghost Two", "created_at": "2026-01-01T09:00:00+00:00"}]

        def all(self):
            raise AssertionError("entities.all() returns names and has no created_at")

    def __init__(self):
        self.facts_idx = self._Idx()
        self.entities = self._Ent()


def test_the_ghost_dates_come_from_the_row_read_not_the_name_read(tmp_path):
    """Clause 1: the read that yields rows is the one the dates are taken from.

    A root with no directories at all, so all three stub registry names are ghosts and
    the count and the dates are about the same three rows.
    """
    recon = khr.count_index_ghosts({}, tmp_path / "no-such-facts",
                                   store=_RowsOnlyStore())
    assert recon.get("error") is None, (
        f"a registry read that yields rows must be enough; the name-only read is the "
        f"one this store refuses: {recon}")
    assert recon["entities"] == 3, recon
    assert str(recon["newest_ghost"]).startswith("2026-01-03"), recon
    assert str(recon["oldest_ghost"]).startswith("2026-01-01"), recon


def test_the_over_floor_entity_line_prints_the_newest_ghost_date_and_the_fact_one_does_not():
    """Clause 3: the date rides the entity line, and only the entity line.

    The fact-side population is `facts_idx` rows with no file — rows of an index, not
    registry entries — so they have no `created_at` to print at all, and the same
    dict-shaped ghost report is what both lines are built from. A date printed there
    would attribute the age of a registry entry to a vanished
    `/tmp/blastroute2_u9ny_mb6/A.md`.

    A ghost report with no date keys at all is the shape every caller in this file was
    written against, so it must still alarm on the count rather than raise: an alarm
    that crashes is an alarm that does not fire.
    """
    store = {"edges_active": 53416}

    over_entities = khr._alarms(store, _hygiene(), 0, 53416,
                                _ghosts(12, 61, newest="2026-01-03T09:00:00+00:00",
                                        oldest="2026-01-01T09:00:00+00:00"))
    assert len(over_entities) == 1, over_entities
    line = over_entities[0]
    assert "61 `entities` rows" in line, line
    assert "2026-01-03" in line, f"the newest ghost's date beside the count: {line}"
    assert "2026-01-01" not in line, (
        f"the line prints the NEWEST date, the one that separates a drip from a leak: "
        f"{line}")

    over_facts = khr._alarms(store, _hygiene(), 0, 53416,
                             _ghosts(61, 12, newest="2026-01-03T09:00:00+00:00"))
    assert len(over_facts) == 1, over_facts
    assert "61 facts_idx rows" in over_facts[0], over_facts[0]
    assert not re.search(r"\d{4}-\d{2}-\d{2}", over_facts[0]), (
        f"the fact side has no registry `created_at`, so its line may print no date: "
        f"{over_facts[0]}")

    # The keys absent entirely: still an alarm, still no date, and no exception.
    undated = _ghosts(12, 61)
    undated.pop("newest_ghost")
    undated.pop("oldest_ghost")
    no_keys = khr._alarms(store, _hygiene(), 0, 53416, undated)
    assert len(no_keys) == 1, no_keys
    assert "61 `entities` rows" in no_keys[0], no_keys[0]
    assert not re.search(r"\d{4}-\d{2}-\d{2}", no_keys[0]), no_keys[0]

    # A measured population whose dates are unknown (None) prints no date either —
    # the absence has to read as unknown, never as today's date.
    dated_none = khr._alarms(store, _hygiene(), 0, 53416,
                             _ghosts(12, 61, newest=None, oldest=None))
    assert len(dated_none) == 1, dated_none
    assert not re.search(r"\d{4}-\d{2}-\d{2}", dated_none[0]), dated_none[0]

    # And at or below the floor the dates do not buy the line an appearance: this is
    # the nightly exit status staying exactly where it is.
    assert khr._alarms(store, _hygiene(), 0, 53416, _ghosts(12, 60)) == []


def _comment_block_above(constant: str) -> str:
    """The contiguous `#` comment block sitting directly above a module constant.

    Read from the shipped file (`khr.__file__`), because the thing under test is the
    rationale a reader finds next to the number, which no `import` ever loads.
    """
    lines = Path(khr.__file__).read_text(encoding="utf-8").splitlines()
    at = [i for i, ln in enumerate(lines) if ln.startswith(f"{constant} =")]
    assert len(at) == 1, f"{constant} is not defined exactly once: {at}"
    block: list[str] = []
    i = at[0] - 1
    while i >= 0 and lines[i].lstrip().startswith("#"):
        block.append(lines[i])
        i -= 1
    assert block, f"nothing comments {constant}"
    return "\n".join(reversed(block))


def test_the_ghost_floor_comment_prices_the_number_on_the_measured_accrual():
    """Clause 4: the rationale beside 60 is the accrual, not the old guess.

    The sentence this replaces claimed that "crossing 60 means the accrual sped up by
    an order of magnitude". Measured 2026-11-08 through `app.kg_store`, the live entity
    ghosts accrue at ~2 a week, which reaches 60 on its own about early January 2027 —
    wrong by roughly 8x, and in the direction that leaves a real leak looking ordinary.
    The block now has to carry the rate, the projection, the fact that the floor is
    priced against the residue AFTER #3951's prune rather than the 44 on the tree
    today, and what a crossing actually means: a report to a person.
    """
    block = _comment_block_above("GHOST_INDEX_ROWS_ALARM_FLOOR")
    # Unwrapped: the rationale is hand-wrapped at ~95 columns, and a claim split across
    # two comment lines is the same claim.
    prose = " ".join(ln.strip().lstrip("#:").strip() for ln in block.splitlines())
    assert "order of magnitude" not in prose, prose
    assert "2 entity ghosts a week" in prose, (
        f"the measured accrual has to be in the rationale that prices the floor: {prose}")
    assert "13" in prose and "2026-09-24" in prose and "45 days" in prose, prose
    assert "2.02" in prose, f"the rate is stated twice, once rounded: {prose}"
    assert "January 2027" in prose, (
        f"the unpruned crossing has to be projected, so a reader can tell a drip from "
        f"a leak before the bell: {prose}")
    assert "#3951" in prose, (
        f"the residue the floor is priced against belongs to a prune that has not "
        f"landed, and the block must say so: {prose}")
    assert "44" in prose and "NOT against the 44" in prose, (
        f"the block must say the floor is not priced against today's tree: {prose}")
    assert "report to a person" in prose, prose
    assert khr.GHOST_INDEX_ROWS_ALARM_FLOOR == 60, (
        "this item re-prices the RATIONALE and deliberately leaves the number alone")
#
# `count_index_ghosts` counts `under_parsed_rows` — index rows for a file the walk
# DID open but parsed short — and the live cause of all 4 such rows was this
# report's own `parse_frontmatter`, which cut at `text.find("---", 3)`. A fact
# whose own text holds `---` therefore truncated the block inside the record list:
# `yaml.safe_load` accepted the truncation, the trailing record came back with no
# `id`, and every record after it left the walk, the Hygiene totals and every
# metric that denominates over it. Both live triggers are prose ABOUT
# fence-truncation bugs, which is how a fence got into a value: `False Absence
# Guard Pattern-state.md` (6 records on disk, parsed 4) and `Zero-width assertion
# regex bug-skill.md` (4 on disk, parsed 2). The index side never had the fault —
# `kg_store.parse_fact_file` cuts at `"\n---"` — which is exactly why the surplus
# was countable at all.
#
# The rule now is the one every other reader shares through `app.frontmatter`: the
# block ends at the first LINE that is exactly `---`.

#: Verbatim the live fact text that carried the fence, so the fixture is the shape
#: the store holds rather than an invented one: a plain scalar whose own text has a
#: quoted `---` in the middle of it.
FENCED_FACT_TEXT = ("The head-window defect where a flat 2048-byte read skipped "
                    "parsing for items with closing '---' past the limit has been "
                    "fixed.")

FENCED_IDS = ["st-001", "st-002", "st-003", "st-004", "st-005", "st-006"]


def _fenced_facts(root: Path, entity: str, category: str, ids: list[str],
                  fence_at: int) -> Path:
    """A fact file of `len(ids)` records, record `fence_at` holding a `---` MID-LINE.

    The field order is the live one — `id:` LAST, after `fact:` — because that is
    what makes the old cut leave a fragment: slicing inside the fact text drops the
    id line of the record it was cut in, which is the `id: None` the live files
    carry. The only line in the file that IS exactly `---`, besides the opener, is
    the closing fence.
    """
    d = root / entity
    d.mkdir(parents=True, exist_ok=True)
    body = ""
    for k, i in enumerate(ids):
        text = FENCED_FACT_TEXT if k == fence_at else f"fact {i}"
        body += (f"- entity: \"{entity}\"\n  fact: {text}\n"
                 f"  created_at: '2026-10-01T00:00:00Z'\n"
                 f"  source_doc: 'knowledge/x-{i}.md'\n  id: {i}\n")
    p = d / f"{entity}-{category}.md"
    p.write_text("---\ntype: facts\n"
                 f'entity: "{entity}"\ncategory: {category}\n'
                 "source_doc: 'knowledge/x.md'\n"
                 f"facts:\n{body}---\n", encoding="utf-8")
    return p


def _naive_slice(src: str) -> str:
    """What the pre-#3952 reader handed to `yaml.safe_load`: `text[3:text.find(
    '---', 3)]`, the first `---` at any column."""
    return src[3:src.find("---", 3)]


def test_a_record_whose_own_text_holds_a_fence_no_longer_cuts_the_block(tmp_path):
    """Clause 1: a block with N records and one mid-line fence parses to all N, and
    no parsed record carries `id: None`.

    The two controls come first, because a fixture that quietly lost its interior
    fence would pass this node forever: the first pins that the first `---` in the
    file sits BEFORE the closing fence line, the second that the slice the old cut
    took parses to FOUR records whose last has no `id` — the live fault, reproduced
    here rather than asserted about.
    """
    p = _fenced_facts(tmp_path / "facts", "False Absence Guard Pattern", "state",
                      FENCED_IDS, fence_at=3)
    src = p.read_text()
    assert src.find("---", 3) < src.index("\n---\n", 3), (
        "the fixture lost its interior fence: the unanchored cut and the closing "
        "fence are the same offset, so this file pins nothing")
    truncated = yaml.safe_load(_naive_slice(src))
    assert len(truncated["facts"]) == 4 and truncated["facts"][-1].get("id") is None, (
        "the naive slice no longer reproduces the fault this node is about: the live "
        f"files parsed 4 of 6 with a trailing id-less fragment, got {truncated['facts']}")

    fm = khr.parse_frontmatter(p)
    assert fm is not None, "a block with an opening and a closing fence is front matter"
    parsed = [f.get("id") for f in fm["facts"]]
    assert parsed == FENCED_IDS, (
        f"all 6 records must survive the anchored cut, got {parsed}")
    assert fm["facts"][3]["fact"] == FENCED_FACT_TEXT, (
        "the record the old cut sliced in half must come back whole, not up to its "
        f"fence: {fm['facts'][3]['fact']!r}")


def test_front_matter_needing_a_closing_fence_still_reports_none_both_ways(tmp_path):
    """Clause 2: no opening `---` -> None, and an opening with no line that is
    exactly `---` -> None.

    The second case is the one that could regress into silence: a file whose block
    never closed used to look parseable, because the unanchored cut found a
    `---segment:` inside the last record's value and returned the text before it as
    front matter. So the control asserts that naive slice PARSES — this file is
    exactly the shape the old reader accepted — before the None is believed.
    """
    root = tmp_path / "facts" / "No Close"
    root.mkdir(parents=True)
    no_opener = root / "no-opener.md"
    no_opener.write_text("# Just a body\n\nA fence here: '---' mid-line\n",
                         encoding="utf-8")
    assert khr.parse_frontmatter(no_opener) is None, "the file never opened a block"

    never_closes = root / "never-closes.md"
    never_closes.write_text(
        "---\ntype: facts\nentity: \"No Close\"\ncategory: state\nfacts:\n"
        "- entity: \"No Close\"\n  fact: a rule written as ---segment: inline\n"
        "  id: st-001\n", encoding="utf-8")
    assert "---" in never_closes.read_text()[3:], "the fixture needs its interior fence"
    assert isinstance(yaml.safe_load(_naive_slice(never_closes.read_text())), dict), (
        "the naive slice must still PARSE here: the old reader's fault on this file "
        "was returning a truncated dict, not None")
    assert khr.parse_frontmatter(never_closes) is None, (
        "a block that never closes is not front matter, however much of it loads")


def test_the_walk_returns_every_record_so_the_reconciliation_prints_zero_short(tmp_path):
    """Clause 3: the walk's record count for such a file equals the records written,
    so the reconciliation's parsed-short half is 0 and the fact total excludes it.

    The index side is built by `facts_idx.update_file` over the same file, so the
    two surfaces are measured the way the nightly job measures them — and the index
    has always read all 6 rows, because `kg_store.parse_fact_file` cuts at a
    newline-anchored `---`. One genuinely ghosted row (an indexed file deleted from
    disk) rides along so the printed row still has a non-zero fact total to
    decompose: `1 in files the walk never opened over 1 path(s), 0 in files the walk
    parsed short over 0 path(s)` is the live Hygiene row's shape with this fault
    removed, and `facts == 1` says the recovered records are not counted as ghosts.
    """
    from app.kg_store import KGStore

    root = tmp_path / "facts"
    p = _fenced_facts(root, "False Absence Guard Pattern", "state", FENCED_IDS,
                      fence_at=3)
    db = KGStore(tmp_path / "kg.sqlite")
    try:
        n_index = db.facts_idx.update_file(p, root=root)
        db.entities.register("False Absence Guard Pattern")
        gone = _indexed_facts(root, "Gamma", "state", ["st-001"])
        db.facts_idx.update_file(gone, root=root)
        db.entities.register("Gamma")
        gone.unlink()

        assert n_index == 6, "the index never had this fault; it is the walk's"
        walked = _walked(root)
        assert walked[p] == 6, (
            f"the walk must return the 6 records written, got {walked[p]}")

        recon = khr.count_index_ghosts(walked, root, store=db)
        assert recon.get("error") is None, recon
        assert (recon["under_parsed_rows"], recon["under_parsed_paths"]) == (0, 0), recon
        assert (recon["unopened_rows"], recon["unopened_paths"]) == (1, 1), recon
        assert recon["facts"] == 1, (
            "the 6 records of the fenced file are in the walk, so they are not "
            f"ghosts: the whole surplus must be the deleted file, got {recon}")

        row = _report_line(_report(_hygiene(), index_ghosts=recon),
                           "Index rows with no file")
        assert "**1 fact rows / 0 entity rows**" in row, row
        assert "0 in files the walk parsed short over 0 path(s)" in row, row
        assert "1 in files the walk never opened over 1 path(s)" in row, row
    finally:
        db.close()


# ---------------------------------------------------------------------------
# #4228 clauses 3 and 4 — the queue reaches a human surface
# ---------------------------------------------------------------------------


def _plan_run_date():
    """The day a plan file is named by. UTC, because that is the day the WRITER uses.

    `entity-resolution-sweep.run_stamps` builds both halves of a plan filename from
    one `utc_now()` instant, and its comment at :109-114 is the standing ruling on
    exactly this: "after 17:00 PDT the local day named in the same filename is the UTC
    *yesterday*", which is why the name may never be stamped from a second reading.
    `merge_queue_report` ages on the same instant (kg_hygiene.py:580). So a corpus
    dated on `_dt.date.today()` is a corpus the real writer cannot produce between
    16:00 and 24:00 local on this UTC-8 box, and the product reads it correctly: a
    cluster the fixture meant as 60 days reads as 61, which is what made
    `test_an_overdue_suffix_queue_reaches_the_daily_note_without_an_alarm` fail at
    base 0d84684b — it fails every day in that window and passes the rest of the day,
    because outside it the two dates happen to be equal.
    """
    return _dt.datetime.now(_dt.timezone.utc).date()


def _aged_graph(root, *, ages):
    """A memory-graph dir whose waiting clusters are exactly `ages` days old.

    Built relative to `_plan_run_date()` — the UTC day a plan is named by — because
    the row's whole subject is ageing: plan files dated N days back make a cluster's
    age N by the definition `merge_queue_report` uses (the earliest plan that carried
    it SAFE), so a fixture states its own expected numbers instead of inheriting a
    clock. It must inherit the SAME clock though, which is what this helper is for;
    see its docstring for the hour at which the difference was observable. `ages` must
    include 0 — the newest plan is what makes a cluster WAITING at all.
    """
    graph = Path(root) / "memory-graph"
    graph.mkdir(parents=True, exist_ok=True)
    today = _plan_run_date()
    names = [f"Cluster {i}" for i in range(len(ages))]
    by_day: dict[_dt.date, list[str]] = {}
    for name, age in zip(names, ages):
        for back in range(0, age + 1):
            by_day.setdefault(today - _dt.timedelta(days=back), []).append(name)
    for day, names_on in sorted(by_day.items()):
        stamp = day.strftime("%Y%m%dT120000Z")
        rows = [_sweep_row(n) for n in dict.fromkeys(names_on)]
        _plan_rows(graph / f"entity-merges-{day.isoformat()}-{stamp}.jsonl", rows)
    return graph


def _run_nightly(tmp_path, graph, vault, *extra):
    """`main()` as the nightly job runs it, with the VAULT redirected to a fixture.

    `LLOYD_VAULT_ROOT` is the redirect `app.paths` already offers, so clause 4 is
    crossed through the real process and the real daily-note writer rather than by
    monkeypatching the call away: what is asserted is a file under the fixture vault.
    """
    import os
    import subprocess
    from app import kg_store

    root = tmp_path / "facts"
    _facts(root, "vLLM", "state", [("vLLM", "serves openai api")])
    db = tmp_path / "kg.sqlite"
    st = kg_store.configure(db)
    st.facts_idx.reindex(sorted(root.rglob("*.md")), root=root)
    kg_store.reset()

    out = tmp_path / "out"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts/memory/knowledge-health-report.py"),
         "--facts-dir", str(root), "--output-dir", str(out),
         "--merge-queue-dir", str(graph), *extra],
        capture_output=True, text=True, timeout=300,
        env={**os.environ, "LLOYD_KG_DB": str(db), "LLOYD_FACTS_ROOT": str(root),
             "LLOYD_DATA": str(tmp_path), "LLOYD_VAULT_ROOT": str(vault),
             # `tests/conftest.py` points this at its own scratch dir, and the
             # route outranks `VAULT_ROOT/memory` in the note writer, so without
             # naming it here the line would land in the suite's scratch tree and
             # the read-back below would be looking at the wrong filesystem.
             "LLOYD_DAILY_NOTE_DIR": str(vault / "memory")})
    dated = next(out.glob("knowledge-health-*.md"))
    run_date = _dt.datetime.strptime(
        dated.name[len("knowledge-health-"):][:10], "%Y-%m-%d").date()
    return proc, dated.read_text(), run_date


def test_the_merge_queue_row_names_the_packet_and_the_over_threshold_count(tmp_path):
    """Clause 3: the row that says "left for a person" now says where the work is.

    The row used to end `left for a person, report-only and never an alarm` over a
    queue of 25 clusters, the oldest waiting 54 days — true, and useless to the person
    it named, because nothing anywhere listed the clusters or said what to run. Two
    things must now be in the row: how many have waited LONGER than the threshold,
    and the path of the file that lists them.

    3 clusters dated 60 and 12 days back means exactly 1 over 30 days — the count is
    not the queue size and not the oldest age, and a row that printed either instead
    would pass a weaker node than this one.
    """
    graph = _aged_graph(tmp_path, ages=(60, 12, 0))
    proc, text, run_date = _run_script(tmp_path, graph)

    assert proc.returncode == 0, proc.stderr
    row = _report_line(text, "Merge proposals left for a human")
    assert "3 gate-approved suffix clusters" in row, row
    assert "1 of them waiting longer than 30 days" in row, row
    assert "suffix review packet: " in row, row

    packet = _queue_packet(row, run_date)
    assert packet, f"the row does not carry a packet path: {row!r}"


def _queue_packet(row: str, run_date) -> str:
    """The packet path the Hygiene row names, or the empty string.

    Read out of the row rather than reconstructed from the run date, so the node
    proves the row NAMES a file that exists, not that such a file could be built.
    """
    hit = re.search(r"suffix review packet: (\S+)", row)
    return hit.group(1).rstrip("|").strip() if hit else ""


def test_the_packet_the_row_names_lists_every_waiting_cluster(tmp_path):
    """The row's path must open onto the queue itself, oldest first, with the command.

    A named path that pointed at an empty or unreadable file would satisfy the row
    and still leave the reviewer with nothing, so this node follows the path the row
    printed and reads it: 3 clusters, the 60-day one above the 12-day one, each with
    the apply form and its age.
    """
    graph = _aged_graph(tmp_path, ages=(60, 12, 0))
    proc, text, run_date = _run_script(tmp_path, graph)
    assert proc.returncode == 0, proc.stderr

    packet = Path(_queue_packet(_report_line(text, "Merge proposals left for a human"),
                                run_date))
    assert packet.is_file(), packet
    body = packet.read_text(encoding="utf-8")
    assert "3 gate-approved SUFFIX cluster(s)" in body, body
    assert "more than 30 days" in body, body
    assert body.count("--apply --tiers SUFFIX_SAFE") == 4, (
        f"the apply form must appear once per cluster and once in the preamble: {body}")

    ages = [int(a) for a in re.findall(r"waiting (\d+) days", body)]
    assert ages == sorted(ages, reverse=True) and len(ages) == 3, (
        f"the packet is not oldest-first: {ages}")


def test_an_overdue_suffix_queue_reaches_the_daily_note_without_an_alarm(tmp_path):
    """Clause 4: one line on the surface a human reads, and the exit code unmoved.

    The nightly row lands in `_pipeline/reflection/`, which no human opens; the
    daily note under `memory/` is where alarms already live. So an overdue queue
    writes ONE line there, naming the count, the oldest age and the packet path, and
    it does that through `app.autonomy.append_daily_alert_line` in the real child
    process — the fixture vault is redirected by `LLOYD_VAULT_ROOT`, so nothing here
    patches the writer or touches `~/obsidian`.

    The other half is what must NOT happen. `merge_queue` is deliberately out of
    `_alarms` (#3407): the exit-code channel is for counts a job can repair, and no
    job can drain this queue — only a person can. So the run exits 0 WITHOUT
    `--no-alarm-exit`, and stderr carries no ALARM block, while the note line is
    written. Age is allowed to be visible; it is not allowed to become a failure.
    """
    graph = _aged_graph(tmp_path, ages=(60, 12, 0))
    vault = tmp_path / "vault"
    (vault / "memory").mkdir(parents=True)

    proc, text, run_date = _run_nightly(tmp_path, graph, vault)

    assert proc.returncode == 0, proc.stderr
    assert "ALARM" not in proc.stderr, proc.stderr

    notes = sorted((vault / "memory").glob("*.md"))
    assert len(notes) == 1, notes
    body = notes[0].read_text(encoding="utf-8")
    hits = [ln for ln in body.splitlines() if "SUFFIX_SAFE" in ln]
    assert len(hits) == 1, f"expected exactly one queue line in the note: {hits}"
    line = hits[0]
    assert "3" in line and "60 days" in line, line
    assert "suffix review packet" in line, line
    assert "not an alarm" in line, (
        "the note line must say what it is not, or a reader files it as an alarm")


# -- #5067: a reader-facing line may publish only a durable packet path --

#: The apply instruction the daily-note line pairs with a durable packet, spelled
#: once here so a node cannot pass by asserting a looser fragment of it.
_APPLY_FORM = "--apply --tiers SUFFIX_SAFE"


def _scratch_dir(tmp_path) -> Path:
    """A directory OUTSIDE the run's data root, to aim `--suffix-packet-dir` at.

    Every node here runs the script as a subprocess with `LLOYD_DATA=<tmp_path>`, so
    anything under `tmp_path` — the facts tree, the queue, the default `<tmp_path>/out`
    — is already INSIDE the data root and pinning it would prove nothing. The sibling
    of `tmp_path` under pytest's own per-run directory is outside it, so no `/tmp`
    literal is needed: what the guard measures is containment in
    `app.paths.DATA_ROOT`, not a name, and the measured instance
    (`/tmp/khr-triage/suffix-review-2026-12-09.md`, deleted by the 2026-12-09 17:28
    boot with `/tmp` on tmpfs) is only one spelling of that containment failure.
    """
    scratch = tmp_path.parent / f"{tmp_path.name}-outside-data-root"
    scratch.mkdir(parents=True, exist_ok=True)
    return scratch


def _note_line(vault: Path) -> str:
    """The one queue line the run appended to the fixture daily note.

    Keyed on the sentence rather than on `SUFFIX_SAFE` (which the neighbouring node
    uses) because the not-durable line deliberately no longer carries that flag: a
    helper that filtered on the apply form could not see the line #5067 is about.
    """
    notes = sorted((vault / "memory").glob("*.md"))
    assert len(notes) == 1, notes
    hits = [ln for ln in notes[0].read_text(encoding="utf-8").splitlines()
            if "gate-approved suffix merge clusters are waiting" in ln]
    assert len(hits) == 1, f"expected exactly one queue line in the note: {hits}"
    return hits[0]


def _paths_outside(text: str, data_root) -> list:
    """Every absolute path `text` names that does not sit under `data_root`.

    Resolved on both sides, so a `..`-laden or symlinked path cannot claim a home
    outside the data root by spelling.
    """
    root = Path(data_root).resolve()
    outside = []
    for token in re.findall(r"(?<![\w/])/[^\s`'\"]+", text):
        target = Path(token.rstrip(".,;:")).resolve()
        if target != root and not target.is_relative_to(root):
            outside.append(token)
    return outside


def _packet_named_by_note(line: str):
    """The packet path the daily-note line names, or None when it publishes none."""
    hit = re.search(r"apply command: (\S+?)\.\s", line)
    return Path(hit.group(1)) if hit else None


def test_a_packet_written_outside_the_data_root_is_never_published_as_a_path(tmp_path):
    """Clause 1: the note line names no path a reboot can delete before it is read.

    The published value was whatever `--suffix-packet-dir` said, so a diagnostic run
    aimed at scratch wrote its scratch path straight onto the human's surface.
    Measured 2026-12-09: `memory/2026-12-09.md:14` (12:14 PST) named the packet under
    `_pipeline/reflection/` (5,470 B, still there), and `:20` (12:40 PST) published
    the identical prose with `packet: /tmp/khr-triage/suffix-review-2026-12-09.md`;
    the host booted at 17:28 that day with `/tmp` on tmpfs and the packet was gone by
    the time anyone looked. The line is an apply instruction, so the loaded rule
    about an owed ask whose evidence object lives in deletable scratch fired on a
    person for the first time.

    The run below is that invocation reproduced: the packet flag aimed outside the
    data root the child sees. The line must still be written — an overdue queue is
    still news — but it publishes no path it cannot stand behind.
    """
    graph = _aged_graph(tmp_path, ages=(60, 12, 0))
    vault = tmp_path / "vault"
    (vault / "memory").mkdir(parents=True)
    scratch = _scratch_dir(tmp_path)

    proc, _text, _run_date = _run_nightly(tmp_path, graph, vault,
                                         "--suffix-packet-dir", str(scratch))
    assert proc.returncode == 0, proc.stderr

    line = _note_line(vault)
    stray = _paths_outside(line, tmp_path)
    assert stray == [], f"the note published a path outside the data root: {stray}"
    assert str(scratch) not in line, line
    assert "packet: not durable" in line, (
        f"the line must say plainly that it publishes no packet: {line}")


def test_the_hygiene_row_publishes_no_path_outside_the_data_root_either(tmp_path):
    """Clause 2: the report's Hygiene row is a reader-facing line too.

    The row and the note interpolate the SAME value out of `merge_queue`, which is
    why the durability decision is made once where that value is composed: a guard
    on only one of the two surfaces is not a guard. This node reads the row the
    scratch-aimed run wrote, not the note, so a fix that only wrapped up the note
    sentence cannot pass it.
    """
    graph = _aged_graph(tmp_path, ages=(60, 12, 0))
    vault = tmp_path / "vault"
    (vault / "memory").mkdir(parents=True)
    scratch = _scratch_dir(tmp_path)

    proc, text, _run_date = _run_nightly(tmp_path, graph, vault,
                                        "--suffix-packet-dir", str(scratch))
    assert proc.returncode == 0, proc.stderr

    row = _report_line(text, "Merge proposals left for a human")
    stray = _paths_outside(row, tmp_path)
    assert stray == [], f"the Hygiene row published a path outside the data root: {stray}"
    assert str(scratch) not in row, row
    assert "suffix review packet: not durable" in row, row


def test_the_apply_command_and_the_packet_path_are_never_separated(tmp_path):
    """Clause 3: the command and the listing it points at travel together or not at all.

    Two edges, one node, because the defect is the pair. A scratch-aimed run must
    withhold `--apply --tiers SUFFIX_SAFE` along with the path: the packet is the only
    surface that lists which clusters are waiting with their gate verdicts, so a
    command to apply the tier while that listing has been deleted is an instruction to
    merge from memory. The default run must keep BOTH — the guard is not allowed to
    turn the nightly line into a shrug.
    """
    graph = _aged_graph(tmp_path, ages=(60, 12, 0))
    scratch = _scratch_dir(tmp_path)

    vault_aimed = tmp_path / "vault-aimed"
    (vault_aimed / "memory").mkdir(parents=True)
    proc_aimed, _t, _d = _run_nightly(tmp_path, graph, vault_aimed,
                                      "--suffix-packet-dir", str(scratch))
    assert proc_aimed.returncode == 0, proc_aimed.stderr
    aimed = _note_line(vault_aimed)
    assert "packet: not durable" in aimed, aimed
    assert _APPLY_FORM not in aimed, (
        f"the line hands over a command for a listing it refused to name: {aimed}")

    vault_default = tmp_path / "vault-default"
    (vault_default / "memory").mkdir(parents=True)
    proc_default, _t2, _d2 = _run_nightly(tmp_path, graph, vault_default)
    assert proc_default.returncode == 0, proc_default.stderr
    default = _note_line(vault_default)
    assert _APPLY_FORM in default, (
        f"the default nightly line lost the apply command: {default}")
    assert _paths_outside(default, tmp_path) == [], default


def test_a_scratch_aimed_run_still_writes_the_packet_where_the_flag_said(tmp_path):
    """Clause 4: the packet is not suppressed — only the published path changes.

    `--suffix-packet-dir` exists so an operator can point the packet somewhere, and
    the guard has no business overriding that: the file must still land in the
    directory the flag named, with the same queue in it. What changes is what the
    human-facing line is willing to vouch for.
    """
    graph = _aged_graph(tmp_path, ages=(60, 12, 0))
    vault = tmp_path / "vault"
    (vault / "memory").mkdir(parents=True)
    scratch = _scratch_dir(tmp_path)

    proc, _text, _run_date = _run_nightly(tmp_path, graph, vault,
                                         "--suffix-packet-dir", str(scratch))
    assert proc.returncode == 0, proc.stderr

    written = sorted(scratch.glob("suffix-review-*.md"))
    assert len(written) == 1, (
        f"the flag-named directory holds {written}, expected the one packet")
    body = written[0].read_text(encoding="utf-8")
    assert "3 gate-approved SUFFIX cluster(s)" in body, body


def test_the_default_run_publishes_a_packet_path_that_exists(tmp_path):
    """Clause 5: the guard must not become the default's answer.

    `not durable` printing on an ordinary nightly run would be the worse bug: the
    nodes that FOLLOW the printed path and read it as a file would go red, and the
    human-only queue would lose its listing on the one surface that has always
    carried it. So this node follows what the untouched run publishes, in both the
    note and the row, and asserts the file is there.
    """
    graph = _aged_graph(tmp_path, ages=(60, 12, 0))
    vault = tmp_path / "vault"
    (vault / "memory").mkdir(parents=True)

    proc, text, run_date = _run_nightly(tmp_path, graph, vault)
    assert proc.returncode == 0, proc.stderr

    line = _note_line(vault)
    named = _packet_named_by_note(line)
    assert named is not None, f"the note named no packet at all: {line}"
    assert named.is_file(), f"the note names a packet that is not there: {named}"
    assert _paths_outside(line, tmp_path) == [], line

    row_packet = Path(_queue_packet(_report_line(text, "Merge proposals left for a human"),
                                    run_date))
    assert row_packet.is_file(), f"the row names a packet that is not there: {row_packet}"
    assert row_packet.resolve() == named.resolve(), (
        f"the row and the note name different packets: {row_packet} vs {named}")


def test_the_aged_fixture_is_dated_on_the_day_a_plan_is_named_and_ages_as_it_claims(tmp_path):
    """The fixture's ages are the ages the product reports, on the product's OWN clock.

    #4246. This file was red at base 0d84684b for one reason: `_aged_graph` dated its
    plan files on the local date while `run_stamps` names every real plan by the UTC
    date and `merge_queue_report` ages by it too. Between 16:00 and 24:00 local on this
    UTC-8 box those are different days, so a corpus claiming "60 days back" named a
    day the writer could not have named, and the report answered 61 — which is what the
    daily-note node asserts against. Outside that window the two dates are equal, so
    the file passed all morning and failed by evening: a clock bug, not a logic bug.

    Two claims, both read out of the fixture's own bytes and the product's own answer:

    (a) every plan filename's `%Y-%m-%d` half agrees with the `%Y%m%dT%H%M%SZ` stamped
        beside it — the invariant `run_stamps` exists to hold, checked here on the
        fixture because the fixture is the thing that had two clocks;
    (b) called with NO `today`, so the default clock is the product's and not the
        test's, `merge_queue_report` returns the ages the fixture declared: the oldest
        waiting cluster 60, the queue 3 clusters, and `measured_on` the same day the
        newest plan is named for.

    (b) is what breaks if the fixture's reference day drifts off the writer's, and (a)
    is what breaks if someone "fixes" the drift by changing the stamp instead.
    """
    graph = _aged_graph(tmp_path, ages=(60, 12, 0))

    names = sorted(p.name for p in graph.glob("entity-merges-*.jsonl"))
    assert len(names) == 61, f"expected a plan per day for 60 days back: {len(names)}"
    for name in names:
        halves = re.fullmatch(
            r"entity-merges-(\d{4}-\d{2}-\d{2})-(\d{8})T\d{6}Z\.jsonl", name)
        assert halves, f"not a run_stamps-shaped plan name: {name}"
        assert halves.group(1) == "-".join(
            (halves.group(2)[:4], halves.group(2)[4:6], halves.group(2)[6:8])), (
            f"the two halves of a plan name disagree: {name}")

    report = _kg_hygiene().merge_queue_report(graph)
    utc_today = _dt.datetime.now(_dt.timezone.utc).date()
    assert report["measured_on"] == utc_today.isoformat(), report["measured_on"]
    assert report["newest_plan_date"] == report["measured_on"], (
        "the fixture's newest plan is not dated on the day the product ages from: "
        f"{report['newest_plan_date']} vs {report['measured_on']}")
    assert report["suffix_clusters"] == 3, report
    assert report["suffix_age_days"] == 60, (
        f"a cluster dated 60 days back read as {report['suffix_age_days']}: the "
        "fixture and the report are on different clocks")
    assert report["suffix_oldest_date"] == (
        (utc_today - _dt.timedelta(days=60)).isoformat()), report["suffix_oldest_date"]


def test_an_aged_but_unapproved_queue_writes_no_daily_note_line(tmp_path):
    """The threshold is the gate, and an empty queue stays silent.

    Two shapes that must not write: a queue whose clusters are all younger than the
    threshold (12 days back, so nothing is overdue), and a directory with no plans at
    all. Printing a line every night regardless is how an alarm becomes wallpaper —
    the same reason `gap_line` is suppressed when there is no gap (#3220).
    """
    young = _aged_graph(tmp_path / "young", ages=(12, 0))
    vault = tmp_path / "vault"
    (vault / "memory").mkdir(parents=True)

    proc, _text, _d = _run_nightly(tmp_path / "run1", young, vault)
    assert proc.returncode == 0, proc.stderr
    # The writer creates the note only when it has something to say, so "no file"
    # and "a file that never mentions the queue" are both the correct silence.
    bodies = [p.read_text(encoding="utf-8") for p in (vault / "memory").glob("*.md")]
    assert all("SUFFIX_SAFE" not in b for b in bodies), bodies

    empty = tmp_path / "empty-graph"
    empty.mkdir()
    vault2 = tmp_path / "vault2"
    (vault2 / "memory").mkdir(parents=True)
    proc2, text2, _d2 = _run_nightly(tmp_path / "run2", empty, vault2)
    assert proc2.returncode == 0, proc2.stderr
    assert "0 gate-approved suffix clusters" in _report_line(
        text2, "Merge proposals left for a human")
    bodies2 = [p.read_text(encoding="utf-8")
               for p in (vault2 / "memory").glob("*.md")]
    assert all("SUFFIX_SAFE" not in b for b in bodies2), bodies2


# ── #4998: the suffix line in the daily note, and who it is allowed to nag ─────

def _suffix_graph(tmp_path, rows, *, name):
    """One dated plan file holding `rows`, in the shape a real sweep writes."""
    graph = tmp_path / "memory-graph"
    graph.mkdir(exist_ok=True)
    (graph / name).write_text("\n".join(json.dumps(r) for r in rows) + "\n",
                              encoding="utf-8")
    return graph


def _suffix_rows(pairs):
    """SAFE SUFFIX_SAFE plan rows for `(canonical, variant)` pairs.

    `norm_key` comes from the sweep's own `normalize_punct`, the function that minted
    the key in the live plans and the key the packet joins on - an invented key here
    would pass against code that could not read a real plan.
    """
    np = _kg_hygiene().sweep().normalize_punct
    out = []
    for canonical, variant in pairs:
        out.append({"canonical": canonical, "norm_key": np(canonical),
                    "variants": [[canonical, 9], [variant, 4]],
                    "tier": "SUFFIX_SAFE", "status": "SAFE",
                    "decision": "SUFFIX_JUDGED — every judge: SAME",
                    "gate": {n: {"decision": "SAME",
                                 "judges": {"j1": {"verdict": "SAME",
                                                   "reason": "one thing, two names"}}}
                             for n in (canonical, variant)}})
    return out


def _hygiene_with_queue(graph, today):
    """The hygiene dict `compute_hygiene` hands `suffix_queue_note`, built the same way."""
    kh = _kg_hygiene()
    return {"merge_queue": {
        "suffix_review": kh.suffix_review_summary(graph, today=today),
        "suffix_packet": str(graph / "suffix-review.md"),
    }}


def test_the_daily_note_line_stops_nagging_about_clusters_already_ruled(tmp_path):
    """Clause 3: the note fires only for clusters no person has ruled, and not at all
    when the only over-threshold ones are held.

    Four consecutive notes (`memory/2026-12-05.md:12`, `12-06:12`, `12-07:42`,
    `12-08:12`) each carried "11 gate-approved suffix merge clusters are waiting for a
    person: 10 of them over 30 days, the oldest 75". All ten were pairs Alan ruled HOLD
    on 2026-11-09; the note's whole trigger is `over_threshold`, and that tally was
    being taken over the held population, so the line could only ever fire on decisions
    that were already made. No separate alarm-side switch was needed or wanted: with
    the held pairs subtracted upstream, `over_threshold` is 0 and this returns None.

    The second half is the other edge, and the one that must not be lost - a real
    undecided wait still gets the line, with the real number and the real age.
    """
    import datetime as dt
    today = dt.date(2026, 12, 8)
    held = [("Reviewer", "Reviewer Agent"), ("Planner", "Planner Agent"),
            ("Tessl", "Tessl Agent")]

    graph = _suffix_graph(tmp_path, _suffix_rows(held),
                          name="entity-merges-2026-09-24-20260924T160000Z.jsonl")
    hygiene = _hygiene_with_queue(graph, today)
    review = hygiene["merge_queue"]["suffix_review"]
    assert (review["waiting"], review["over_threshold"], review["held"]) == (0, 0, 3), review
    assert khr.suffix_queue_note(hygiene) is None, \
        "three 75-day-old clusters, every one of them ruled HOLD by a person on 2026-11-09"

    # Now the same store with one genuinely undecided pair past the threshold - a
    # pair this fixture invents, because the point is the mechanism and not the name: the
    # note has to come back, and it has to count only THAT pair.
    graph = _suffix_graph(tmp_path, _suffix_rows(held + [("Widget Factory", "Widget")]),
                          name="entity-merges-2026-10-01-20261001T160000Z.jsonl")
    hygiene = _hygiene_with_queue(graph, today)
    review = hygiene["merge_queue"]["suffix_review"]
    assert (review["waiting"], review["over_threshold"], review["held"]) == (1, 1, 3), review
    line = khr.suffix_queue_note(hygiene)
    assert line and line.startswith("1 gate-approved suffix merge clusters are waiting"), line
    assert "1 of them over 30 days, the oldest 68 days" in line, line
    assert "first approved 2026-10-01" in line, line
    assert "3 gate-approved" not in line, "the held count must never reach the note"


def test_a_retracted_cluster_changes_the_packet_and_not_the_daily_note_line(tmp_path):
    """#5255 across the boundary: `kg_hygiene.suffix_review_summary` is read by
    `knowledge-health-report.suffix_queue_note`, the alarm that writes the daily-note
    line. A gate re-answer must therefore show up in the figures the report reads without
    moving the number the alarm prints.

    The live pair is the reason this edge needs a test of its own: on 2026-12-16
    `Subagent` <- `subagent system` was row 1 of the packet, printed OVERDUE at 83 days,
    and `~/obsidian/memory/2026-12-16.md` carried "4 gate-approved suffix merge clusters
    are waiting for a person: 2 of them over 30 days, the oldest 83 days" - the 83 is that
    pair's age, and the live gate had already re-answered it DIFFERENT that morning. Here
    the cluster is approved on 2026-10-01 and gone from the 2026-12-16 plans, so the
    packet counts it as retracted while the note still reports the one wait that is real.

    The withdrawal this edge prints is now `Multi-Agent Pipeline` <- `Multi-Agent Pipeline
    System`, not `Subagent`: the 2026-12-16 HOLD row #5258 added to the tracked seed makes
    `Subagent` a RULED pair, and a ruled pair leaves the population by the ruler's account,
    never as a gate re-answer. Same shape, same transition, no ruling behind it - which is
    the condition for belonging in this section at all.
    """
    import datetime as dt
    today = dt.date(2026, 12, 17)
    kh = _kg_hygiene()
    graph = _suffix_graph(tmp_path, _suffix_rows(
        [("Widget Factory", "Widget"),
         ("Multi-Agent Pipeline", "Multi-Agent Pipeline System")]),
        name="entity-merges-2026-10-01-20261001T160000Z.jsonl")
    graph = _suffix_graph(tmp_path, _suffix_rows([("Widget Factory", "Widget")]),
                          name="entity-merges-2026-12-16-20261216T160115Z.jsonl")

    hygiene = _hygiene_with_queue(graph, today)
    review = hygiene["merge_queue"]["suffix_review"]
    assert (review["waiting"], review["over_threshold"], review["held"],
            review["retracted"]) == (1, 1, 0, 1), review
    assert review["derived_plan_date"] == "2026-12-16", review

    # The alarm is a WAITING-queue alarm: it reports the one real wait, and the
    # retraction neither inflates it nor silences it.
    line = khr.suffix_queue_note(hygiene)
    assert line and line.startswith("1 gate-approved suffix merge clusters are waiting"), line
    assert "1 of them over 30 days, the oldest 77 days" in line, line
    assert "first approved 2026-10-01" in line, line
    assert "RETRACTED" not in line and "Multi-Agent Pipeline" not in line, \
        "the note's number is a queue length; a withdrawal belongs in the packet"

    # And the packet the line points a person at does name the withdrawal.
    path = kh.write_suffix_review_packet(graph, today=today, out_dir=tmp_path / "pk")
    text = path.read_text(encoding="utf-8")
    assert "## Retracted by a later gate verdict" in text, text
    assert "1 cluster(s) of this tier are RETRACTED by a later gate verdict" in text, text
    numbered = text.split("## Retracted by a later gate verdict")[0]
    assert "Multi-Agent Pipeline" not in numbered, numbered


# --- #5281: the provenance figure has to be able to show its own hole ----------
#
# `provenance_coverage()` rounded every share to two decimals, so the four live
# rows in `facts/Bash/Bash-tool-contract.md` (tool-001..tool-004, stated by session
# `20261211_010039_autonomy_a13c` with no document because a chat turn has none)
# disappeared: over 247,718 rows, 4 source-less rows publish as
# `source_doc_pct 100.0`, and the Provenance row printed a clean 100% cell over a
# store with a hole in it. The integers below come from `app.kg_store
# .attribution_counts`, which is also what `kg_rebuild`'s gate judges, so the human
# surface and the promotion gate read one measurement (#5281).

_PROVENANCE_INSERT = (
    "INSERT INTO facts_idx(entity, category, fact_id, text_hash, fact, confidence, "
    "created_at, valid_at, source_doc, source_hash, provenance, expired_at, invalid_at, "
    "file_path, session_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)")


@pytest.fixture
def provenance_store(tmp_path):
    """A scratch store to measure, with the default store pointed at it."""
    from app import kg_store
    st = kg_store.configure(tmp_path / "kg.sqlite")
    yield st
    st.close()
    kg_store.reset()


def _index_provenance_rows(st, documented, session_only, unattributed):
    """`documented` rows with a `source_doc`, `session_only` rows with only a writer
    session, `unattributed` rows with neither handle. Dates on every row, as the
    rebuild carries them.

    The documented bulk goes in through one recursive-CTE insert: at live size that
    is a fraction of a second, where 247k `executemany` binds cost a quarter of a
    minute of suite time for a figure that is only ever a denominator.
    """
    if documented:
        st.conn.execute(
            "WITH RECURSIVE c(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM c WHERE i < ?) "
            "INSERT INTO facts_idx(entity, category, fact_id, text_hash, fact, confidence, "
            "created_at, source_doc, provenance, file_path) "
            "SELECT 'Widget', 'state', 'doc-' || printf('%06d', i), printf('%08x', i) || 'd', "
            "'documented fact ' || i, 0.9, '2026-12-17T01:00:00+00:00', "
            "'knowledge/x-' || i || '.md', 'EXTRACTED', 'Widget/Widget-state.md' FROM c",
            (len(documented),))
    rows = []
    for group, sess in ((session_only, "20261211_010039_autonomy_a13c"), (unattributed, None)):
        for i, _ in enumerate(group):
            rows.append(("Bash", "tool-contract", f"tool-{i:03d}", f"h{i}s{bool(sess)}",
                         f"stated fact {i} sess={bool(sess)}", 0.95,
                         "2026-12-17T01:00:00+00:00", None, None, None,
                         "STATED", None, None, "Bash/Bash-tool-contract.md", sess))
    if rows:
        st.conn.executemany(_PROVENANCE_INSERT, rows)
    st.conn.commit()


def test_provenance_coverage_publishes_integer_counts_the_percentages_cannot_show(
        provenance_store):
    """Clause 1: at live size and live proportions the integers are the only reading
    that shows the hole.

    247,714 documented rows and the four live source-less ones, exactly as
    `facts/Bash/Bash-tool-contract.md` has them: writer session stamped, no
    document. Every share rounds to `100.0`, which is what the report printed, and
    `source_doc_null` is the number that was never on any surface before #5281.
    """
    kh = _kg_hygiene()
    _index_provenance_rows(provenance_store, 247_714 * [None], [None] * 4, [])
    pv = kh.provenance_coverage()
    assert pv["facts"] == 247_718
    assert pv["source_doc_null"] == 4, pv
    assert pv["unattributed_null"] == 0, pv
    assert pv["attributed"] == 247_718, pv
    # The shares stay, and they still read clean — that is the point of the clause.
    assert pv["source_doc_pct"] == 100.0 and pv["both_pct"] == 100.0, pv


def test_the_unattributed_count_names_the_rows_no_reader_can_trace(provenance_store):
    """A row with neither handle is a different population, counted separately.

    Four source-less rows, one of them written before #1709 or by a caller with no
    session: `source_doc_null` stays 4 and `unattributed_null` becomes 1, and the
    two numbers agree with the same definition the rebuild gate judges.
    """
    kh = _kg_hygiene()
    _index_provenance_rows(provenance_store, [None], [None] * 3, [None])
    pv = kh.provenance_coverage()
    assert (pv["facts"], pv["attributed"], pv["source_doc_null"],
            pv["unattributed_null"]) == (5, 4, 4, 1), pv


def test_the_provenance_row_names_the_unattributed_count_over_a_clean_share(
        provenance_store):
    """Clause 2: no surface prints a bare `100.0%` cell while `unattributed_null` > 0.

    Measured through the real report row over a store whose every percentage rounds
    to 100.0 — 247,714 documented rows and one row with neither a document nor a
    session, the population that rounds away.
    """
    kh = _kg_hygiene()
    _index_provenance_rows(provenance_store, 247_714 * [None], [None] * 3, [None])
    pv = kh.provenance_coverage()
    assert pv["both_pct"] == 100.0 and pv["unattributed_null"] == 1, pv
    row = _row(_report(_hygiene(provenance=pv)), "Provenance coverage")
    assert "unattributed 1" in row, row
    assert "no source_doc, no session_id" in row, row
    assert "created_at and source_doc" not in row, (
        "the row is back to describing the figure as the two columns it was computed from")


def test_every_provenance_surface_carries_the_same_words_as_the_cell():
    """Clause 2, the other two surfaces: the report's CLI line and kg_hygiene's own.

    The three renderings of this figure used to differ — the cell printed the
    components, the report's stdout printed only the share, and kg_hygiene's stdout
    claimed every row carried BOTH a date and a source, which the data never said.
    They now share one renderer, so a hole is named on all three or on none.
    """
    kh = _kg_hygiene()
    pv = {"facts": 247_718, "created_at_pct": 100.0, "source_doc_pct": 100.0,
          "both_pct": 100.0, "attributed": 247_717, "source_doc_null": 4,
          "unattributed_null": 1}
    cell = khr._provenance_cell(pv)
    assert "unattributed 1" in cell and "247,718" in cell, cell
    assert "created_at and source_doc" not in cell, cell
    report_line = khr._provenance_cli_line(pv)
    assert "unattributed 1" in report_line, report_line
    assert report_line.startswith("  Provenance coverage: ")
    hygieneline = kh.provenance_cli_line(pv)
    assert "unattributed 1" in hygieneline, hygieneline
    assert "created_at and source_doc" not in hygieneline, hygieneline
    # One renderer, so the cell and the stdout phrase cannot drift again.
    assert cell in report_line and cell in hygieneline, (cell, report_line, hygieneline)


def test_the_cli_surfaces_still_say_not_measured_rather_than_none_percent():
    """The #841 convention survives the shared renderer, on every surface."""
    kh = _kg_hygiene()
    assert khr._provenance_cell(None) == "not measured"
    assert "not measured" in kh.provenance_cli_line({})
    assert "not measured" in khr._provenance_cli_line({"error": "StoreUnavailable: gone"})


def test_both_cli_entry_points_print_the_shared_line_not_a_private_one():
    """The two `main()`s render through the helpers, so a later edit cannot put a
    rounded share back on stdout on its own."""
    kh_src = (ROOT / "scripts" / "memory" / "kg_hygiene.py").read_text(encoding="utf-8")
    assert "print(provenance_cli_line(pv))" in kh_src
    assert "carry both created_at and source_doc" not in kh_src, (
        "the old claim — that every row carries both — is back on stdout")
    khr_src = (ROOT / "scripts" / "memory" / "knowledge-health-report.py").read_text(
        encoding="utf-8")
    assert "print(_provenance_cli_line(pv))" in khr_src
    assert "(created_at and source_doc)" not in khr_src
