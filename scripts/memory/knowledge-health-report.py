#!/usr/bin/env python3
"""
Knowledge Health Report Generator

Analyzes the fact store and relationship graph to produce a markdown
health report. Designed to be run by the nightly cron system.

Inputs:
  - Facts dir + relationships index resolved via app.paths.VAULT_FACTS_ROOT
    (currently ~/lloyd-data/_pipeline/vault-derived/facts/)

Output:
  - ~/lloyd-data/_pipeline/reflection/knowledge-health-YYYY-MM-DD.md
"""

import argparse
import json
import re
import statistics
import sys
from collections import defaultdict, Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from app.frontmatter import split_frontmatter
from app.paths import (DATA_ROOT, PIPELINE_DIR, VAULT_FACTS_ROOT as FACTS_DIR,
                       VAULT_KG_DB, VAULT_ROOT)
from app.kg_store import (EDGE_TYPES, StoreUnavailable, canonical_edge_type,
                          store as _kg_store)
# The mint gate's own truncated-name decision, imported rather than re-spelled as a
# second regex here: the report and `looks_like_junk_entity` must not hold different
# spellings of the shape, and this file already carries its own list (#4361).
from app.entity_naming import is_ellipsis_truncated_name
# The observation kind an alarm clause carries (#5181). Imported rather than spelled
# here so the marker text and, for a window-backed clause, the hours stay defined in one
# place. This instrument raises no ledger-backed clause: no statement in it reads
# `workers.db`, queries a `runs` table, calls `/api/`, or asks a service — its three
# prose mentions of those stores are commentary about other instruments — so every clause
# `_alarms` can raise is a probe taken at run time and must be marked `instant`, not read
# as a 24-hour verdict. `tests/test_knowledge_health_stale_facts.py` re-checks that
# against this file's tokens, so a clause that later does read the queue cannot inherit
# the mark by silence.
from app.alarms import INSTANT, mark_clause
from scripts.reflection_archive import (EXPECTED_MTIME_WITNESSES,
                                        REPORT_CYCLE_LOOKBACK_DAYS,
                                        RETIRED_COPY_WINDOW_DAYS,
                                        copy_gaps as _copy_gaps,
                                        missing_health_reports as _missing_health_reports,
                                        mtime_witness as _mtime_witness,
                                        pattern_staleness as _pattern_staleness,
                                        pointer_mtime_lag as _pointer_mtime_lag,
                                        reports_in as _reports_in)
from scripts.maintenance.phase_i_window import (
    PHASE_I_WINDOW_ABSENT, phase_i_window_marker,
)


def phase_i_window_absence() -> bool:
    """Report the frozen window's absence without inventing a control verdict."""
    return phase_i_window_marker() == PHASE_I_WINDOW_ABSENT

DEFAULT_OUTPUT_DIR = PIPELINE_DIR / "reflection"

#: What a reader-facing line prints where a packet path would otherwise go (#5067).
#: A sentinel and never a path, so no surface can open it and no node can mistake it
#: for a file: `publishable_packet_path` returns it when the packet it just wrote lies
#: outside `DATA_ROOT`, and `suffix_queue_note` reads the same value to decide whether
#: the apply command may be handed over with it.
PACKET_NOT_DURABLE = "not durable"

# Rows rendered per long section. The report's readers are the two jobs that open the file
# it writes — research-queue-generator (#65), which surveys these numbers before proposing
# research topics, and entity-resolution-sweep (#48), which folds the Hygiene totals into its
# own run — and a human who opens it occasionally. None of them reads a table tens of
# thousands of rows deep, so the LISTING is cut off; the count is always given in full,
# because a truncated table with no total reads as a smaller corpus. No row count is quoted
# here on purpose: the live figure is whatever this script prints today.
SECTION_ROW_CAP = 50

GOD_ENTITY_THRESHOLD = 20
THIN_ENTITY_MAX_FACTS = 2
STALE_DAYS_THRESHOLD = 60
#: Either ghost population above this count makes the run an alarm rather than a
#: footnote (#3849).
#:
#: Above the residue, below a leak — and priced on the accrual, not on a point count.
#: Measured 2026-11-08 through `app.kg_store`: 44 `entities` rows name no directory,
#: 31 of them minted on 2026-09-23 (the migrate-and-rebuild day) and 13 registered on
#: or after 2026-09-24 — the 45 days to the measurement, which is ~2 entity ghosts a
#: week (2.02). Left unpruned that drip reaches 60 by itself in roughly eight more
#: weeks, so the first crossing lands about early January 2027 with nothing having
#: sped up at all; a leak accruing ten times as fast would be over the floor inside a
#: week. The alarm line prints the newest ghost's registered date beside the count
#: exactly because the two cases arrive at the same count on different dates.
#:
#: So the floor is priced against the residue a prune leaves behind, NOT against the
#: 44 standing on the tree today: the prune is #3951 and it is still `draft`, so
#: nothing expires these rows yet and no post-prune residue figure is measurable. When
#: #3951 lands the residue is projected at ~0-4 and the owed-check job re-prices 60
#: against it; that ruling is deliberately not taken here. A fact side above 60 says
#: rows are being orphaned nightly rather than left behind once, which is the item's
#: own rule for the alarm case.
#:
#: `entities.register()` never prunes (`app/kg_store.py:1037`) and the nightly reindex
#: only registers (`app/kg_store.py:1328`), so no reindex can clear an entity ghost.
#: This row cannot heal itself, which is why a crossing is a report to a person rather
#: than proof the accrual sped up.
GHOST_INDEX_ROWS_ALARM_FLOOR = 60
#: Share of ACTIVE records that have to carry one `created_at` calendar date before
#: that date stops being a recording date and is a re-derivation stamp (#2179).
#:
#: Measured live 2026-10-04 over the 130,115 active fact records: 99,707 of them
#: (76.6%) carry `created_at: 2026-09-23`, one day, and the whole field spans 11 days
#: (`2026-09-23 .. 2026-10-04`) — `clean_facts_directory()`
#: (`scripts/memory/next-gen-memory/nightly_extraction.py:185`) wipes the entity tree
#: and `fact_extractor.py:551` restamps every re-derived row with the run's date. A
#: date two thirds of the store shares says when the store was rebuilt, not when the
#: claim was recorded, so a fact whose ONLY date is that stamp has no age signal.
STALE_DOMINANT_DATE_SHARE = 0.25
#: How many records must share that date before the guard arms, beside the share.
#:
#: The share alone cannot carry it: every fixture in
#: `tests/test_knowledge_health_stale_facts.py` is 1-3 facts, where the single
#: `created_at` present is trivially 100% of the store, and a share-only guard would
#: file those fixtures' facts as undated — `test_old_valid_at_is_still_reported`
#: (one record, `created_at` 250 days old) among them. The live cohort is 99,707
#: records, so a floor two orders of magnitude below that arms on the real store and
#: stays silent on a hand-written corpus.
STALE_DOMINANT_DATE_FLOOR = 1_000
#: How many days past the dominant stamp date a `created_at` may sit and still be the
#: same rebuild rather than decay (#2930).
#:
#: A re-derivation run does not stamp in one midnight. Measured live 2026-10-17 as-of
#: 2026-11-29, 20,104 of the 36,797 rows `stale_age_split` counts as rotted carry
#: `created_at` on 2026-09-24…09-30 — the seven days after the 2026-09-23 stamp — and
#: each of those days holds between 0.82% and 4.37% of active rows, every one under
#: `STALE_DOMINANT_DATE_SHARE`, so none of them can arm `stale_stamp_cohort` and all of
#: them printed as decay. Seven days covers that spill and stops there: by day 8 the
#: store is back inside its own ordinary volume (2026-10-01 carries 2,294 active rows,
#: inside the 1,236–4,713 every later October day runs), so a wider window would start
#: relabelling ordinary recording as rebuild provenance.
STALE_STAMP_TAIL_DAYS = 7
#: Past how many days a stale fact stops being a review candidate.
#:
#: `STALE_DAYS_THRESHOLD` decides *whether* a fact is stale; this decides whether a
#: stale fact is worth a reader's row. Measured live 2026-09-27 over the 15,948 active
#: stale facts the section reports: median 148 days, 88.1% within a year, 114 facts
#: (0.71%) older than ten years. Sorting by age descending therefore spent every one of
#: the 50 rows on that 0.71% — top row `Dual Process Theory lineage includes William
#: James's distinction`, 49,942 days, a historical fact with a real `event_date` that no
#: review would invalidate — while the 14,053-fact band just past the threshold, where
#: the backlog actually sits, was never listed at all. So the table lists the oldest
#: *reviewable* facts and the rest stay visible as a count (#1543).
REVIEWABLE_AGE_DAYS = 365
#: Upper edge in days of each age band, ascending; the last band is open above its own
#: edge. The band below the first edge is `STALE_DAYS_THRESHOLD` to that edge, since
#: nothing younger reaches this section. `REVIEWABLE_AGE_DAYS` must be one of these
#: edges or the printed distribution would not show the cut the table selects on —
#: pinned by `test_the_reviewable_band_is_one_of_the_printed_band_edges`.
AGE_BAND_BOUNDS_DAYS = (90, 180, 365, 730, 3650)
# Edge-type cardinality (#546): a type used fewer than this many times is a
# one-off, and one type holding this share of active edges is a catch-all
# absorbing relations that should have been typed.
#: What makes a type a defect (#1820, #1931) is its name not being in
#: `app.kg_store.EDGE_TYPES`, imported here so the report and the writer cannot
#: disagree about what a real relation is — judged on `canonical_edge_type(t)`,
#: because this report's histogram counts the RAW row type and a pre-#1161
#: `related-to` is an approved type's old spelling, not a defect. Two writers can
#: persist a name that `_Edges.add` only spell-checks — `conversation_relations.py:1119`
#: (the Stage-2 classifier's proposed type) and `kg_rebuild.py:597` (a migration
#: payload) — because the vocabulary refusal lives in `_fact_relate` alone
#: (`agent_mcp/facts.py:1025`), and nothing else catches it. Since #1931 the count
#: gates nothing about that verdict (an off-vocabulary name FAILs at any count;
#: measured 2026-09-30, `ships` at exactly 5 uses printed PASS until then) — this
#: floor only chooses WHICH failing condition names it. A name that IS in the set
#: is a legitimate rare use, and is named on the line without failing it: the
#: 2026-09-30 store measured 38,551 active edges across 13 types with nothing
#: outside `EDGE_TYPES` (witness: vault `backlog/data/kg-health-2026-09-30T222931Z.json`),
#: so a count-based floor was firing on approved types alone.
EDGE_TYPE_MIN_USES = 5
#: The ceiling on one type's share of active edges. It was 0.5 until #1658, and 0.5
#: is not a bound that anything can act on: `mentions` sat at 69-92% for every night
#: measured (09-23 92.2%, 09-24 83.9%, 09-25 84.6%, 09-26 76.3%, 09-27 69.4-69.8%)
#: while autonomy task #74 retyped ~2.5k of those edges a night, so the line said
#: FAIL nightly about a number that was falling — a constant verdict carries no
#: information, and the reader stops reading. What IS informative is the two things
#: this replaces it with: a level that is alarming on its own (0.8), and a share
#: that is RISING against the previous night's measurement. Under those rules 09-24
#: and 09-25 still FAIL (>0.8) and 09-26 and 09-27 PASS, so this is a looser bound
#: with a sharper trigger, not a switch to always-green.
EDGE_TYPE_MAX_SHARE = 0.8
#: The rise over the matched-phase baseline the trend clause needs before it may FAIL,
#: in share units — 0.005 is 0.5 percentage points (#2760). It exists because #74
#: (`kg-mention-classifier`, daily in the EVENING UTC window, `depends_on: 48`) retires
#: `mentions` edges every night while #60 measures at ~11:00Z on the refilled rising
#: leg, so the share is a 24-hour sawtooth: measured intra-day spread 0.35-2.64 pp over
#: 2026-10-08 to 10-15 (0.70/1.34/0.67/2.64/1.74/0.80/0.69/0.35), the same order as the
#: rise the clause was calling a trend. Comparing this cycle's peak with the previous
#: cycle's trough is what made the line FAIL six nights running
#: (`grep -c 'conditions failing: dominant'` over
#: `~/lloyd-data/_pipeline/reflection/knowledge-health-2026-10-*.md` printed 1 for each
#: of 10-10 to 10-15) while the level it judged FELL from 34.2% to 31.8% — #1658's own
#: failure mode, in the half of the clause #1658 left bare. Phase-alignment alone
#: removes five of those six nights; the tolerance covers the residue, so a rise has to
#: clear the cycle's own noise to be reported as one. At matched phase over the same
#: window the clause still fires on 10-11 (+2.64 pp) and passes 10-12 to 10-15
#: (33.08 → 31.93 → 31.85 → 31.69), so this is a quieter trigger, not an always-green
#: one. Whether 0.5 pp is the right size, or should be derived from the spread, is owed
#: to the owed-check job once post-landing nights exist.
EDGE_TYPE_TREND_TOLERANCE = 0.005
#: What the floor rules on since #1820: the store's own type vocabulary, imported from
#: `app.kg_store` so the report and the writer cannot disagree about what a real
#: relation is. An under-floor type is a defect when its name is not in here —
#: `conversation_relations.py:1119` (the classifier's proposed type) and
#: `kg_rebuild.py:597` (a migration payload) can persist a name that
#: `_Edges.add` only spell-checks, because the vocabulary refusal lives in
#: `_fact_relate` alone (`agent_mcp/facts.py:1025`) — and a legitimate rare use when it
#: is. The 2026-09-29 store measured 38,069 active edges across 12 types with nothing
#: outside this set, which is why the floor was firing on approved types only.
#: How far back to look for the previous night's share. Seven because the report is
#: nightly and three nights of history is enough to catch a store that stopped being
#: written; beyond a week the "previous night" is not a night anymore.
EDGE_TYPE_SHARE_HISTORY_NIGHTS = 7
#: Where `kg_health.py` writes its snapshots. The share trend is read from there
#: rather than from the report's own previous run because the report overwrites its
#: dated file and keeps no share history, and because the snapshots run 3-5 times a
#: day — which is precisely why the comparison below is DAY-aligned: `mentions` grew
#: between CONSECUTIVE snapshots every hour of 2026-09-27 (+149, +152, +152, +84,
#: +68), so a snapshot-to-snapshot trend would FAIL on every single run.
EDGE_TYPE_METRICS_DIR = PIPELINE_DIR / "metrics"

#: The entity-resolution sweep's output dir: the degraded-edge floor, the dated
#: merge plans and #67's proposals all live in it. One spelling for all three, so
#: the merge-queue row can never be read off a tree the floor alarm is not
#: looking at (#3407).
MEMORY_GRAPH_RELPATH = "memory-graph"

# Questions, not a listing — 20 is plenty for the section a research worker
# reads out of `## Suggested Research Questions`.
RESEARCH_QUESTION_COUNT = 20

# Below this many names that survive the artifact filter there is no ranking to
# report, and the section says so instead of filling the slot with whatever the
# extractor left behind (#954). 10 = half the section: fewer than that and the
# questions would be dominated by whatever passed, not by what is thinnest.
MIN_USABLE_RESEARCH_QUESTIONS = 10

# Entity names that are an extraction artifact rather than a thing anyone can
# research. On 2026-09-19 every one of the 20 questions in the live report
# matched one of these: 20 of 20 were `#NNN` backlog ids that had been minted as
# entities (`#160`, `#165`, `#222` …), each of which resolves to an existing
# `~/obsidian/backlog/<id>-*.md`. `#` is byte 0x23 — the lowest printable
# character — so under the old alphabetical-by-load order they were *always* at
# the top of the section. Stopping the minting is #743; this filter is what
# makes the section useless-to-useful before that gate lands and harmless after
# it.
#
# The two shapes #954 never covered, added by #1542. The extractor mints a test
# node id and a dotted config key as entities (`test_iv_loop_guards.pytest_…`,
# `inner_voice.todo_stewardship.enabled`), and a bare line number too (`255` was
# row 40 of the 2026-09-26 thin table); all three dominated the thin list. The
# dotted leg keys on an underscore beside the dot, not on the dot itself, because
# `jail.nix` — a nix flake, a real tool, row 27 of the same table — is dotted with
# no underscore and is a researchable thing. Whitespace stops that leg: a code
# path is one token, so a name with a space in it is prose and is left alone.
EXTRACTION_ARTIFACT_NAME_RES = (
    re.compile(r"^#\d"),                # '#441' — a backlog id, not an entity
    re.compile(r"^--"),                 # '--continue' — a CLI flag
    re.compile(r"\.md$"),               # '03-linear-representation-hypothesis.md' — a filename
    re.compile(r"^\d{4}-\d{2}-\d{2}"),  # '2026-09-11' — a date
    re.compile(r"[^.\s]*_[^.\s]*\.|\.[^.\s]*_"),  # 'guards._strip_cd_prefix', 'a.b_c.enabled'
    re.compile(r"^\d+$"),               # '255' — a bare number, not an entity
)


def is_extraction_artifact_name(name: str) -> bool:
    """True when an entity name is a shape the extractor minted, not a concept.

    The shapes are the four mints #954 named plus the two #1542 adds — an
    underscore-bearing dotted path and a bare number — which is why the section's
    verdict line can call everything it rejects "artifact-shaped". #2000 adds
    one that is not a pattern: an all-lowercase name of several words
    (`is_lowercase_prose_fragment`). #4361 adds the clipped table cell — a name
    whose last characters are an ellipsis (`comm...`, `Dan ...`) — which is not a
    pattern of this file's either but the extractor's own
    `is_ellipsis_truncated_name`, so the mint gate and this read-side filter
    cannot drift to two different shapes. The 24 such dirs on the live tree put
    `- What does **comm...** relate to?` into the 2026-11-17 and 2026-11-19
    sections, a question no researcher can act on, and `research-queue-generator`
    reads this section as its input.

    Only the questions are filtered by this. The `## Thin Entities` table is not:
    it is the surface on which a regrowth in `#NNN` minting becomes visible, so
    hiding those rows would destroy the very signal #743 needs.
    """
    return (any(pattern.search(name) for pattern in EXTRACTION_ARTIFACT_NAME_RES)
            or is_lowercase_prose_fragment(name)
            or is_ellipsis_truncated_name(name))


def is_lowercase_prose_fragment(name: str) -> bool:
    """True for a name of two or more words with no capital letter in it (#2000).

    The six shapes above are all punctuation- or digit-shaped, so a noun phrase
    the extractor clipped out of a sentence passed them as a researchable
    concept: `cartpole camera presets task` (from an Isaac Lab PR note) headed
    the 2026-10-01 section twice, because `thin_entity_rank` puts the newest
    fact first and the newest thin entities are whatever last night's
    extraction mis-minted. The rule is structural, a shape and not a list of
    names: a named thing of several words is written with a capital somewhere
    (`Isaac Lab`, `NVIDIA Jetson`, `DiffusionGemma Technical Report`), a
    clipped phrase is not.

    Two things it deliberately does not do. A single lowercase token is left
    alone, since `certifi` and `gh-pages` are real and nothing in a name alone
    tells them from `unrelated`. And "the name is a substring of its own fact"
    is not used: measured on the same section it matched 11 of 20 entities,
    real ones included, and missed this rule's own witness. Known cost: a real
    subsystem written all in lowercase (`djev shadow-mode score logs`) loses
    its two questions and keeps its `## Thin Entities` row.
    """
    return len(name.split()) >= 2 and name == name.lower() and any(c.isalpha() for c in name)


def thin_entity_rank(item) -> tuple:
    """Order thin entities by how thin they are, then by recency, then by name.

    Every thin entity has the same `active_facts` (the section selects
    `< THIN_ENTITY_MAX_FACTS`, so it is 0 or 1), which made the old key
    `x[1]["active_facts"]` a total tie: the sort is stable, `load_entities` fills
    its dict from `sorted(facts_dir.iterdir())`, and the surviving order — and so
    the whole questions section — was alphabetical by entity directory name
    (#954). `latest_created` is the fix: it is computed from facts already
    loaded, so the tie now breaks on "newest fact first" with no extra I/O. An
    entity with no dated fact sorts after every dated one, and the name is the
    final key so the order never depends on dict insertion order.
    """
    name, stats = item
    newest = stats.get("latest_created")
    return (stats["active_facts"], -(newest.timestamp() if newest else float("-inf")), name)


def parse_frontmatter(file_path: Path) -> dict | None:
    """Parse YAML frontmatter from a markdown file.

    The block runs from its opening fence line to the first LINE that is exactly
    `---`, which is `app.frontmatter.split_frontmatter`'s rule (#1146) and the
    anchored cut this file's own `count_index_ghosts` needs: cutting instead at the
    first `---` at any column let a record whose own text holds `---` mid-line
    truncate the block inside the record list, so the walk returned the leading
    records plus one fragment with `id: None` and every fact after it silently
    disappeared from the report (#3952, the `under_parsed_rows` half of #3849).

    Returns the parsed dict or None if no valid frontmatter is found: no opening
    `---`, no line that closes the block, or YAML that will not load.
    """
    try:
        text = file_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None

    if not text.startswith("---"):
        return None

    split = split_frontmatter(text)
    if split is None:
        return None

    frontmatter_text = split[0]
    try:
        return yaml.safe_load(frontmatter_text)
    except yaml.YAMLError:
        return None


def is_fact_active(fact: dict) -> bool:
    """A fact is active if it has no expired_at and no invalid_at set."""
    expired = fact.get("expired_at")
    invalid = fact.get("invalid_at")
    return not expired and not invalid


def load_entities(facts_dir: Path) -> dict:
    """Load all entities and their facts from the facts directory.

    Returns a dict mapping entity name -> list of dicts, each with:
      { "category": str, "facts": list[dict], "file": Path }
    """
    entities: dict[str, list[dict]] = defaultdict(list)

    if not facts_dir.is_dir():
        print(f"Warning: facts directory not found: {facts_dir}", file=sys.stderr)
        return entities

    for entity_dir in sorted(facts_dir.iterdir()):
        if not entity_dir.is_dir():
            continue
        # Skip hidden/internal directories
        if entity_dir.name.startswith(".") or entity_dir.name.startswith("_"):
            continue

        entity_name = entity_dir.name

        for md_file in sorted(entity_dir.glob("*.md")):
            fm = parse_frontmatter(md_file)
            if not fm or fm.get("type") != "facts":
                continue

            category = fm.get("category", "unknown")
            facts_list = fm.get("facts", [])
            if not isinstance(facts_list, list):
                facts_list = []

            entities[entity_name].append({
                "category": category,
                "facts": facts_list,
                "file": md_file,
            })

    return entities


def load_relationships(_unused: Path | None = None) -> list[dict]:
    """Every edge in the store, expired ones included (the report counts both).

    Raises `StoreUnavailable` if the store cannot be read — this report is a
    monitor, and a monitor that silently reports zero edges when it cannot
    see the graph is worse than one that fails.
    """
    return _kg_store().edges.all()


def is_edge_active(edge: dict) -> bool:
    """An edge is active if it has no expired_at set."""
    return not edge.get("expired_at")


def compute_entity_stats(entities: dict) -> dict:
    """Compute per-entity aggregate statistics."""
    stats = {}
    for entity_name, category_entries in entities.items():
        all_facts = []
        categories = set()
        for entry in category_entries:
            all_facts.extend(entry["facts"])
            categories.add(entry["category"])

        active = [f for f in all_facts if is_fact_active(f)]
        expired = [f for f in all_facts if not is_fact_active(f)]
        # The newest `created_at` on the entity — when this entity was last
        # touched. A max, not the first one found, and None when no fact carries
        # a parseable date. Thin entities are all tied on `active_facts`, so this
        # is the field that gives the ranking in `thin_entity_rank` anything to
        # break a tie with (#954).
        fact_dates = [
            parse_date(fact.get("created_at"))
            for fact in all_facts if isinstance(fact, dict)
        ]
        dated = [d for d in fact_dates if d]

        stats[entity_name] = {
            "total_facts": len(all_facts),
            "active_facts": len(active),
            "expired_facts": len(expired),
            "latest_created": max(dated) if dated else None,
            "categories": sorted(categories),
            "facts": all_facts,
            "category_entries": category_entries,
        }
    return stats


def compute_relationship_stats(edges: list[dict], entities: dict) -> dict:
    """Compute relationship statistics.

    Returns a dict with:
      - entity_edge_counts: {entity_name: count_of_active_edges}
      - type_distribution: {type: count}
      - active_count: int
      - expired_count: int
      - entities_in_graph: set of entity names appearing in edges
    """
    entity_edge_counts: dict[str, int] = defaultdict(int)
    type_distribution: dict[str, int] = defaultdict(int)
    active_count = 0
    expired_count = 0
    entities_in_graph: set[str] = set()

    for edge in edges:
        source = edge.get("source", "")
        target = edge.get("target", "")
        edge_type = edge.get("type", "unknown")

        entities_in_graph.add(source)
        entities_in_graph.add(target)

        if is_edge_active(edge):
            active_count += 1
            entity_edge_counts[source] += 1
            entity_edge_counts[target] += 1
            type_distribution[edge_type] += 1
        else:
            expired_count += 1

    return {
        "entity_edge_counts": dict(entity_edge_counts),
        "type_distribution": dict(type_distribution),
        "active_count": active_count,
        "expired_count": expired_count,
        "entities_in_graph": entities_in_graph,
    }


def parse_date(date_str: str | None) -> datetime | None:
    """Parse an ISO-format date string into a datetime object."""
    if not date_str:
        return None
    try:
        dt = datetime.fromisoformat(str(date_str))
        # Ensure timezone-aware for comparison
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (ValueError, TypeError):
        return None


def stale_age_reference(fact: dict) -> datetime | None:
    """The date a fact's age is measured from, or None when it has no usable one.

    `created_at` is when the row was recorded; `event_date` is when the claim was
    true in the world. The oldest usable date wins, so a fact recorded last week
    about an event 200 days ago ages at ~200 days. Reading only `created_at` was
    the #841 defect: the 2026-09-03 rebuild stamped it on roughly a third of the
    store and on nothing older than the rebuild itself, so the 60-day threshold
    was unreachable by construction and the detector returned 0 on every run.

    `valid_at` RE-BASES the clock rather than exempting the fact: a claim
    re-affirmed inside the threshold is young again, but one whose `valid_at` is
    itself older than the threshold stays reportable. The old code skipped every
    fact carrying `valid_at`, which made the field a permanent amnesty — 19,916
    active facts on 2026-09-16 were invisible for that reason alone.

    A re-affirmation can only move the clock FORWARD: `created_at`/`event_date`
    alone decide the base, and `valid_at` overrides it only when it is the newer
    of the two. A fact recorded last week that asserts something which became
    valid 250 days ago is a week old, not 250.
    """
    dates = [d for d in (parse_date(fact.get("created_at")),
                         parse_date(fact.get("event_date"))) if d]
    if not dates:
        return None
    reference = min(dates)
    valid_at = parse_date(fact.get("valid_at"))
    if valid_at and valid_at > reference:
        return valid_at
    return reference


def _created_at_day(fact: dict) -> str | None:
    """The `created_at` calendar date as `YYYY-MM-DD`, or None when there is none."""
    recorded = parse_date(fact.get("created_at"))
    return recorded.date().isoformat() if recorded else None


def record_age_days(fact: dict, now: datetime) -> "int | None":
    """How old the RECORD is: days since its own `created_at`, and nothing else. The
    other axis from `stale_age_reference` (#2475).

    The claim-age axis ages on the OLDEST usable date, so a fact written last week about a
    video published two years ago is stale the night it lands — which is how that section
    reached 24,234 with no record having aged in place. This axis asks what a reader of that
    number means when they hear "stale": has this row been sitting here unrevisited past the
    window. It is measured from `created_at` alone — no `event_date`, and no `valid_at`
    re-base, because either one would move the record's age with the claim's and there would
    be one axis again, which is the thing being fixed.

    `None` when `created_at` is absent or unparseable, NOT zero. Zero reads as "this record
    is new", a claim about the record that cannot be made; the absence is what
    `stale_age_split` counts as a third state and the section prints, for the same reason
    #841's fact with a missing `created_at` is never silently aged at today.
    """
    created = parse_date(fact.get("created_at"))
    if created is None:
        return None
    return (now - created).days


def _has_event_date(fact: dict) -> bool:
    """True when `event_date` gives the fact an age of its own.

    `parse_date` rather than `is not None`, so an `event_date` that will not parse
    (absent, `""`, the literal string `"null"`) counts as ABSENT: it carries no age
    signal either, and letting such a value disqualify a fact from the stamp cohort
    would leave that fact aging off the stamp and flipping on the cohort's day
    anyway — the blindness this guard exists to name.
    """
    return parse_date(fact.get("event_date")) is not None


def stale_stamp_cohort(entities: dict) -> dict | None:
    """The facts dated by nothing but a `created_at` the bulk of the store shares.

    Returns `{date, date_records, cohort, active_total, flip_date, tail_dates}`, or None
    when no `created_at` date clears both `STALE_DOMINANT_DATE_SHARE` and
    `STALE_DOMINANT_DATE_FLOOR` — which is every hand-written corpus, and was every
    corpus before a rebuild. `cohort` counts ACTIVE records with no `event_date` whose
    `created_at` falls on `date`, the dominant date: the most-carried one, earliest on
    a tie. `flip_date` is `date` + `STALE_DAYS_THRESHOLD`.

    `tail_dates` is the spill of the same rebuild: the `created_at` dates STRICTLY after
    `date`, no more than `STALE_STAMP_TAIL_DAYS` days later, whose own active count
    clears `STALE_DOMINANT_DATE_FLOOR`, read off the same `day_counts` histogram the
    dominant-date gate is decided on — sorted, and `[]` when there is none (#2930). It exists because the run that stamped
    2026-09-23 was still writing afterwards: measured 2026-10-17 as-of 2026-11-29,
    20,104 rotted rows carry `created_at` on 2026-09-24…09-30, and each of those days
    sits under `STALE_DOMINANT_DATE_SHARE`, so no cohort can name them and the rot
    figure called the lot decay. `tail_dates` is an ANNOTATION, not a second gate: it
    changes no cohort membership (only `date` does, through `_in_stamp_cohort`), moves no
    row across `find_stale_facts`, and is not in `STALE_AGE_KEYS`.

    This is the #841 survivor condition, and the opposite case. #841 fixed aging on a
    MISSING `created_at`; here the field is present on effectively every record and
    means the re-derivation date. Measured live 2026-10-04: the oldest `created_at` in
    the whole active store is 11 days old, so `min(created_at, event_date)` can only
    cross 60 days through `event_date` — of the 20,825 facts the section reports, 0
    have a null `event_date`, and 80,673 active facts have no age signal but the stamp.
    `stale_coverage` reported `(2, 130115)` over them, because the stamp parses as a
    perfectly usable date. Those 80,673 do not become reviewable one by one, and they do
    not become STALE either: `find_stale_facts` drops them at `_in_stamp_cohort`, which
    carries no age test, so they enter neither the stale total nor the rotted bucket for
    as long as this gate holds — the pass that would show them aging is the one that skips
    them, and the next full re-derivation resets the field to that run's date anyway
    (#4220). `flip_date` is therefore not a day this cohort arrives on. What it is the
    threshold for is the OTHER population dated by that run: the rows that carry an
    `event_date` beside the stamp, which age normally and cross 60 days of RECORD age on
    it, moving from `arrived_stale` into the rotted bucket.

    A date the store shares is provenance loss, not freshness, so the cohort is
    reported as undated and given the day it would flip. Which facts are NOT in it:
    anything carrying a real `event_date`, which keeps aging from that date exactly as
    #841 established, and every fact on a date below either gate.
    """
    day_counts: dict[str, int] = {}
    undated_counts: dict[str, int] = {}
    active_total = 0
    for _entity_name, category_entries in entities.items():
        for entry in category_entries:
            for fact in entry["facts"]:
                if not is_fact_active(fact):
                    continue
                active_total += 1
                day = _created_at_day(fact)
                if day is None:
                    continue
                day_counts[day] = day_counts.get(day, 0) + 1
                if not _has_event_date(fact):
                    undated_counts[day] = undated_counts.get(day, 0) + 1
    if not day_counts or not active_total:
        return None
    # Most-carried date wins; a tie goes to the earlier date, since the older stamp is
    # the one whose cohort has been aging (unseen) longest.
    stamp = min(day_counts, key=lambda d: (-day_counts[d], d))
    carried = day_counts[stamp]
    if carried < STALE_DOMINANT_DATE_FLOOR:
        return None
    if carried / active_total <= STALE_DOMINANT_DATE_SHARE:
        return None
    # The rebuild's spill, decided on the SAME per-date active counts the gate above is
    # decided on: strictly after the stamp, within `STALE_STAMP_TAIL_DAYS`, and big enough
    # on its own day to be a run rather than a night's ordinary ingest. `>=` matches the
    # dominant gate's own floor test (`carried < FLOOR` refuses), so one number means one
    # thing on both sides (#2930).
    stamp_day = date.fromisoformat(stamp)
    tail_dates = sorted(
        day for day, day_total in day_counts.items()
        if day_total >= STALE_DOMINANT_DATE_FLOOR
        and 0 < (date.fromisoformat(day) - stamp_day).days <= STALE_STAMP_TAIL_DAYS)
    return {
        "date": stamp,
        "date_records": carried,
        "cohort": undated_counts.get(stamp, 0),
        "active_total": active_total,
        "flip_date": (date.fromisoformat(stamp)
                      + timedelta(days=STALE_DAYS_THRESHOLD)).isoformat(),
        "tail_dates": tail_dates,
    }


def _in_stamp_cohort(fact: dict, cohort: dict | None) -> bool:
    """Whether `fact` is one of `cohort`'s stamp-dated, event-date-less records."""
    return (cohort is not None and not _has_event_date(fact)
            and _created_at_day(fact) == cohort["date"])


def _on_stamp_cohort_date(fact: dict, cohort: dict | None) -> bool:
    """Did this fact's own `created_at` land on the stamp cohort's dominant date?

    A fact stamped 2026-09-23 was not recorded on 2026-09-23: that is the day the
    field was re-derived (#2179), and 64.8% of active rows carry it. The rows this tag
    can fire on are the stamp-carriers that ALSO hold an `event_date`, because those are
    the only stamp-dated rows `find_stale_facts` returns at all — the cohort proper is
    dropped by `_in_stamp_cohort` upstream and can never reach a bucket here (#4220). On
    2026-11-22 those `event_date` rows turn 60 days old as RECORDS and cross from
    `arrived_stale` into the rotted bucket of `stale_age_split` in a single night, which is
    what this tag is for: the split names that part as provenance without moving a single
    row out of the count.

    False whenever the attribution would be a guess: no cohort (the hand-written
    corpus, the store whose dates are genuinely spread), or no parseable `created_at`
    on this row. A `False` from a missing date is not a claim that the row is decay —
    the same rows are `None` in `record_age` for the same reason — and where a row is
    both rotted and untagged this sub-count stays silent rather than imply a residual.
    """
    if not cohort:
        return False
    return _created_at_day(fact) == cohort["date"]


def _on_stamp_cohort_tail(fact: dict, cohort: dict | None) -> bool:
    """Did this fact's own `created_at` land on one of the cohort's rebuild TAIL dates?

    The tail is the part of a re-derivation the cohort gate structurally cannot name
    (#2930): the days AFTER the stamp on which the same run was still writing, each one
    individually far below `STALE_DOMINANT_DATE_SHARE` — 0.82% to 4.37% of active rows
    on the 2026-09-24…09-30 spill, measured 2026-10-17 — so no day of it can be a
    cohort, while all of it is the rebuild rather than the record aging. Read from the
    cohort's own `tail_dates`, the measurement this call already made, never a second
    scan of the store.

    The same refusals as `_on_stamp_cohort_date`: no cohort, or no parseable
    `created_at` on this row, and the answer is False, which is NOT a claim that the row
    is decay. A cohort dict carrying no `tail_dates` key has no tail to be on, so the
    answer is False for every row rather than a crash in the middle of the report. The
    two tags name different dates and can never both be true of one row: `date` and
    `tail_dates` are disjoint by construction, since a tail date is STRICTLY after it.
    """
    if not cohort:
        return False
    day = _created_at_day(fact)
    return day is not None and day in (cohort.get("tail_dates") or ())


def find_stale_facts(entities: dict, now: datetime, threshold_days: int) -> list[dict]:
    """Active facts whose oldest usable date is older than threshold_days.

    A fact carrying no usable date is NOT returned: it is not fresh, it is
    unmeasured. `stale_coverage` counts those so the report can name them
    instead of printing a clean verdict over an unseen share of the store.

    Neither is a fact in the stamp cohort (#2179): its only date is a `created_at`
    `STALE_DOMINANT_DATE_SHARE` of the store shares, which measures the rebuild, not
    the claim. Returning it would dress provenance loss up as a review backlog of
    80,673 rows appearing in one night; the cohort is reported on its own line and
    counted unevaluable by `stale_coverage`. The skip carries no age test, so it does not
    lapse on the cohort's flip date, and that date is not a due date for this function
    (#4220): what does arrive on it is the stamp-dated rows that ALSO carry an
    `event_date`, which age from that date and reach 60 days of record age then.
    """
    cohort = stale_stamp_cohort(entities)
    stale = []
    for entity_name, category_entries in entities.items():
        for entry in category_entries:
            category = entry["category"]
            for fact in entry["facts"]:
                if not is_fact_active(fact):
                    continue
                if _in_stamp_cohort(fact, cohort):
                    continue

                reference = stale_age_reference(fact)
                if reference is None:
                    continue

                age = (now - reference).days
                if age >= threshold_days:
                    fact_text = str(fact.get("fact", ""))
                    preview = fact_text[:60] + ("..." if len(fact_text) > 60 else "")
                    # `age_days` is the CLAIM's age (oldest usable date, as the section
                    # header says); `record_age` is the RECORD's, from its own `created_at`
                    # alone, and None when there is no parseable one (#2475). Both travel on
                    # the row because the section's entire point is that they diverge, and a
                    # reader holding one stale row has to be able to say which of the two it
                    # is stale in — which is not derivable from `age_days` plus `created_at`
                    # without re-implementing `record_age_days`' no-`valid_at`-re-base rule a
                    # second time, somewhere else, where it can drift.
                    stale.append({
                        "entity": entity_name,
                        "category": category,
                        "preview": preview,
                        "age_days": age,
                        "record_age": record_age_days(fact, now),
                        # #2674: whether the record's rot is its own age or the
                        # re-derivation stamp's. Read from the `cohort` this call
                        # computed once at the top — recomputing it per fact would
                        # re-scan 153,528 rows per stale row.
                        STALE_STAMP_TAG_KEY: _on_stamp_cohort_date(
                            fact, cohort),
                        # #2930: the other half of the same rebuild — a `created_at` in
                        # the days AFTER the stamp, too small a share on any one day to
                        # be a cohort of its own. Read from the same single `cohort`
                        # measurement, for the same O(stale x active) reason.
                        STALE_STAMP_TAIL_TAG_KEY: _on_stamp_cohort_tail(
                            fact, cohort),
                    })
    return stale


def stale_age_bands(stale_facts: list[dict]) -> list[tuple[str, int, float]]:
    """[(band label, count, percent of the total)] over the AGE_BAND_BOUNDS_DAYS ladder.

    The shape a bare total hides (#1543): of the 15,948 stale facts measured live on
    2026-09-27, 88.1% were inside a year and 0.71% older than ten, so "the 50 oldest"
    sampled that tail and none of the backlog. The first band opens AT
    `STALE_DAYS_THRESHOLD`, not one day past it, because `find_stale_facts` selects with
    `age >= threshold_days` — an exactly-threshold-old fact is stale, and a floor of
    `THRESH + 1` dropped 78 of them from the live line while the total beside it still
    counted them. Pinned by
    `test_the_printed_bands_cover_the_total_without_gaps_or_overlap`.
    """
    total = len(stale_facts)
    ages = [sf["age_days"] for sf in stale_facts]
    out: list[tuple[str, int, float]] = []
    low = STALE_DAYS_THRESHOLD
    for high in AGE_BAND_BOUNDS_DAYS:
        count = sum(1 for a in ages if low <= a <= high)
        out.append((f"{low:,}-{high:,}", count,
                    round(count / total * 100, 1) if total else 0.0))
        low = high + 1
    # Closed band per bound, then one open band above the largest: the loop above
    # leaves no gap, so the shares always sum to 100% of the total.
    count = sum(1 for a in ages if a > AGE_BAND_BOUNDS_DAYS[-1])
    out.append((f">{AGE_BAND_BOUNDS_DAYS[-1]:,}", count,
                round(count / total * 100, 1) if total else 0.0))
    return out


def _stale_band_line(stale_facts: list[dict]) -> str:
    """The distribution as one markdown line: every band, its count and its share."""
    return "Age bands (days): " + " | ".join(
        f"{label}: {count:,} ({share}%)"
        for label, count, share in stale_age_bands(stale_facts))


#: The two axes, spelled once. The section header, the split line and this file's tests all
#: quote these strings, so the words the label uses and the words the counts use cannot drift
#: apart — which matters because the failure being fixed was a reader taking the header's
#: "oldest usable date" and the total beneath it as one instruction about the store (#2475).
STALE_CLAIM_AGE_LABEL = "claim age (content)"
STALE_RECORD_AGE_LABEL = "record age (the record's own `created_at`)"

#: The three states the split counts stale rows into. The renderer, the section's own sum
#: check and this file's tests read these names, so a fourth state cannot be added in one
#: place and silently missed in the other two.
STALE_ARRIVED_KEY, STALE_ROTTED_KEY, STALE_RECORD_UNSEEN_KEY = (
    "arrived_stale", "record_aged", "record_age_unseen")

#: The three states, in the order the line prints them. `sum(split[k] for k in
#: STALE_AGE_KEYS) == len(stale_facts)` is the invariant #2475 shipped and
#: `_stale_age_split_line` still asserts; the two rebuild sub-counts below are
#: deliberately NOT in it, which is why the sum is taken over this tuple and not over
#: `split.values()`.
STALE_AGE_KEYS = (STALE_ARRIVED_KEY, STALE_ROTTED_KEY, STALE_RECORD_UNSEEN_KEY)

#: The first sub-count key `stale_age_split` returns: of the rows counted as rotted, how
#: many are there because their own `created_at` is the 2026-09-23 re-derivation stamp
#: (#2674). A SUB-count of `record_aged`, never a fourth state: it annotates the rot
#: figure, it does not partition the rows again, so it stays out of `STALE_AGE_KEYS`
#: and out of the sum invariant. 2026-11-22 is when it stops being 0 — the day the
#: stamp itself turns 60 — and a reader who cannot see it reads 12,737 rebuild rows
#: as one night of decay, which is #2475's misread arriving one bucket over.
STALE_ROTTED_STAMP_KEY = "record_aged_on_stamp_date"

#: The tail's counterpart (#2930): of the rows counted as rotted, how many are there
#: because their own `created_at` is one of the cohort's `tail_dates` — the days the
#: re-derivation run was still writing after it stamped the dominant date. A SUB-count of
#: `record_aged` exactly like the one above, and for exactly the same reason NOT in
#: `STALE_AGE_KEYS`: measured 2026-10-17 as-of 2026-11-29, the rotted bucket holds
#: 16,693 rows the stamp clause names and 20,104 more it hands to decay, so a reader on
#: 2026-11-23 is being told the rebuild was one night's work and the rest was rot, which
#: is the same misread one bucket over.
STALE_ROTTED_TAIL_KEY = "record_aged_on_stamp_tail"

#: The tag `find_stale_facts` puts on every row it returns, and the only route by
#: which the split can know a row is stamp-dated: `stale_age_split` receives rows,
#: not facts, so a created_at dropped on the way through cannot be recovered there.
STALE_STAMP_TAG_KEY = "created_on_stamp_date"

#: The tail's counterpart of that tag (#2930): the row's own `created_at` is one of
#: `tail_dates`. Every returned row carries it, `True` or `False`, for the same reason
#: the tag above does — a missing key cannot be told apart from a decided `False`.
STALE_STAMP_TAIL_TAG_KEY = "created_on_stamp_tail"


def stale_age_split(stale_facts: list[dict]) -> dict:
    """{arrived already stale / the record itself is older / record age unseen} over the
    SAME rows `stale_age_bands` spreads, summing to the number of rows it is given.

    Why this exists and is not just a nicer label on the total (#2475): the headline aged
    21,341 → 24,234 in four days and read as a standing instruction to review 24k facts.
    Measured through the shipped selectors, every one of those 24,234 rows had a
    `created_at` inside the 60-day window and an `event_date` far outside it — the number was
    tracking how much feed content got digested overnight, and the rot component was exactly
    zero. Split, the two halves say different things, and only one of them is about the store
    going bad.

    `record_age_unseen` is the third state `record_age_days` returns None for: a row whose
    own record age cannot be established is neither new nor old, and folding it into either
    count would be an unsupported claim about it. It prints beside the other two for the same
    reason #2179 prints the stamp cohort above this section instead of folding it in.
    
    Two extra keys beside those three, both SUB-counts of `record_aged` and neither a
    fourth state: STALE_ROTTED_STAMP_KEY, of the rows counted as rotted how many are
    there because their own `created_at` is the stamp cohort's dominant date (#2674),
    and STALE_ROTTED_TAIL_KEY, how many because it falls on one of that cohort's
    `tail_dates` — the days the same re-derivation run was still writing (#2930). No
    row moves, so `sum(split[k] for k in STALE_AGE_KEYS)` still equals the
    number of rows passed in. Callers that total the states must therefore read
    `STALE_AGE_KEYS`, not `split.values()`: these keys are in the dict precisely so the
    rot figure can name its own provenance from 2026-11-22, when the stamp cohort and
    the rebuild tail behind it enter the bucket together instead of being read as one
    night of decay.
    """
    arrived = rotted = unseen = rotted_stamp = rotted_tail = 0
    for sf in stale_facts:
        record_age = sf.get("record_age")
        if record_age is None:
            unseen += 1
        elif record_age >= STALE_DAYS_THRESHOLD:
            rotted += 1
            # Counted inside the rotted branch only, so the sub-count can never be a
            # partition of the other two states even if a row were tagged wrongly.
            # `.get(..., False)`: a row built by hand or by an older caller has no
            # tag, and an untagged rotted row is unattributed, not stamped.
            rotted_stamp += bool(sf.get(STALE_STAMP_TAG_KEY, False))
            # The rebuild tail, counted the same way in the same branch (#2930). The two
            # sub-counts sum to no more than `rotted` because a row has one
            # `created_at` date and the stamp date and the tail dates are disjoint, so
            # the residual the split line prints can never be pushed negative by
            # double-attribution.
            rotted_tail += bool(sf.get(STALE_STAMP_TAIL_TAG_KEY, False))
        else:
            arrived += 1
    return {STALE_ARRIVED_KEY: arrived, STALE_ROTTED_KEY: rotted,
            STALE_RECORD_UNSEEN_KEY: unseen,
            STALE_ROTTED_STAMP_KEY: rotted_stamp,
            STALE_ROTTED_TAIL_KEY: rotted_tail}


def _stale_tail_span(tail_dates) -> str:
    """The rebuild tail as the range the reader has to recognise: `first…last`.

    Both ends are `tail_dates`' own ISO strings, so the span printed beside the rot
    figure is literally the same dates the cohort measured, and one date prints bare
    rather than as `D…D` (#2930).
    """
    first, last = tail_dates[0], tail_dates[-1]
    return first if first == last else f"{first}…{last}"


def _stamp_rot_span(cohort: dict | None) -> str:
    """The cohort line's clause naming when the ROT figure actually moves, or `""`.

    The cohort's own rows never move it: `_in_stamp_cohort` drops them from
    `find_stale_facts` with no age test, so while the gate holds they are in neither the
    section's stale total nor its rotted bucket, on the flip date or any date after it
    (#4220). What moves the rot figure is the rebuild tail behind the stamp, and it moves
    over a SPAN: a tail day enters the bucket when its own `created_at` turns
    `STALE_DAYS_THRESHOLD` old, so each of `tail_dates` contributes on its own day and the
    two ends are the first and last of them, each shifted by the threshold. The live tail
    2026-09-24…2026-09-30 is therefore the rot movement 2026-11-23…2026-11-29 — a span of
    dates, not the cohort's single flip date.

    Both ends are COMPUTED from the cohort dict the section already measured, shifted by
    the shipped constant; no date is written here, so a re-derivation on a different day
    moves this span with it. `_stale_tail_span` formats the two shifted ends and prints a
    single-day tail bare rather than as `D…D`. `tail_dates` empty, missing, or no cohort at
    all yields `""`, which is the renderer's signal to leave the sentence out entirely —
    a store with no tail has no span to name, and printing "over " beside nothing is the
    same empty claim as the cohort line's own count going missing.
    """
    tail_dates = sorted((cohort or {}).get("tail_dates") or ())
    if not tail_dates:
        return ""
    shift = timedelta(days=STALE_DAYS_THRESHOLD)
    ends = [(date.fromisoformat(tail_dates[0]) + shift).isoformat(),
            (date.fromisoformat(tail_dates[-1]) + shift).isoformat()]
    return (f" The rot figure moves instead over {_stale_tail_span(ends)}, as the rebuild "
            f"tail behind this stamp reaches that age in turn.")


def _stale_age_split_line(stale_facts: list[dict],
                          cohort: dict | None = None) -> str:
    """`STALE_AGE_SPLIT: 24,234 arrived already stale, 0 the record itself is older, …`.

    `arrived + rotted + unseen == len(stale_facts)` is asserted, not assumed: the whole value
    of the line is that the halves sum to the total the section just printed (#2475 clause 2),
    and a split that quietly dropped or double-counted a row would be WORSE than the
    undifferentiated number it replaced, because it would look audited.

    The trailing clause is the sentence that keeps the total from being read as a backlog. A
    bare count rots into `stale: 24,234` in someone's summary within a week, which is how the
    number became a standing instruction to review 24k facts in the first place.
    
    From #2674 the rotted figure can carry a stamp clause naming the cohort's own date,
    and from #2930 that clause names the rebuild tail beside it: "of which K share the
    <date> re-derivation stamp and L the <first>…<last> rebuild tail (rebuild provenance,
    not decay; the residual N is the decay signal)". It is printed when `cohort` is given
    AND at least one rotted row carries one of the two tags; the tail half of the clause
    needs a rotted tail row as well, since the range it prints comes from the cohort's
    `tail_dates`. The clause states the residual as a number rather than as a
    phrase, so a partial attribution still tells the reader exactly what is left over —
    which is the whole point on 2026-11-23, when the bucket holds the stamp cohort, the
    tail behind it, and only then the rows whose records genuinely aged. Two cases print
    no clause and the line is otherwise byte-identical: no cohort (the hand-written
    corpus, a store whose `created_at` dates are genuinely spread), or rotted rows that
    carry neither tag. `cohort` is the caller's — the section computes it once for its
    own cohort line and passes it here, because the row tags say WHICH rows are
    rebuild-dated and only the cohort says the DATES to name. Every parenthesis this
    clause opens it also closes: the pre-#2930 line opened one before *rebuild
    provenance* and never closed it, so the reader met two open parens and a decay claim
    over rows the same clause had just called provenance (#2674's own unresolved review
    advisory).
    """
    split = stale_age_split(stale_facts)
    total = sum(split[k] for k in STALE_AGE_KEYS)
    assert total == len(stale_facts), (
        f"the split counts {total} of {len(stale_facts)} stale rows, so the numbers under "
        "it cannot be read against the section total")
    # The attribution. Printed whenever there is a cohort to name AND at least one rotted
    # row carrying either rebuild tag; silent otherwise. A partial attribution is the
    # honest case, not the risky one — the clause prints the residual as a number, which
    # is what a reader needs on 2026-11-23 onward, when the bucket holds the cohort, the
    # tail behind it and rows whose records genuinely aged. Silence there is what would
    # let a rebuild cohort read as one night of decay.
    attribution = ""
    stamped = split[STALE_ROTTED_STAMP_KEY]
    tailed = split[STALE_ROTTED_TAIL_KEY]
    if cohort and (stamped or tailed):
        named = [f"{stamped:,} share the {cohort['date']} re-derivation stamp"]
        tail_dates = sorted(cohort.get("tail_dates") or ())
        if tailed and tail_dates:
            named.append(f"{tailed:,} the {_stale_tail_span(tail_dates)} rebuild tail")
        residual = split[STALE_ROTTED_KEY] - stamped - tailed
        attribution = (
            f" — of which {' and '.join(named)} (rebuild provenance, not decay; "
            f"the residual {residual:,} is the decay signal)")
    return (
        f"STALE_AGE_SPLIT: {split[STALE_ARRIVED_KEY]:,} arrived already stale — counted by "
        f"{STALE_CLAIM_AGE_LABEL}, recorded inside the {STALE_DAYS_THRESHOLD}-day window —, "
        f"{split[STALE_ROTTED_KEY]:,} where {STALE_RECORD_AGE_LABEL} itself passes "
        f"{STALE_DAYS_THRESHOLD} days{attribution} (the rot signal), "
        f"{split[STALE_RECORD_UNSEEN_KEY]:,} with no parseable `created_at` to date the "
        "record by. The first count tracks INGEST volume, not rot; the second is the one "
        "that says knowledge is going stale.")


def stale_coverage(entities: dict) -> tuple[int, int]:
    """Return (active facts with no usable date, active facts) — the blind share.

    The denominator the stale check cannot evaluate. A monitor that reports
    "No stale facts found" while 45% of the store carries no date is reporting a
    verdict on an input it could not read, which is the #841 defect class; this
    is the number that makes that state visible instead of clean. Counted over
    active facts, the same population `find_stale_facts` walks.

    Two populations land in `n`, and both are facts this check cannot age: the ones
    with no date at all, and the stamp cohort (`stale_stamp_cohort`, #2179) whose only
    date is a `created_at` the bulk of the store shares. The second is why the live
    store no longer returns `(2, 130115)`: it returns the 80,673 stamp-dated facts as
    well, because a date two thirds of the corpus shares measures the rebuild and tells
    nothing about the claim. `stale_stamp_cohort`'s own count is the difference, so the
    two are separable by a reader — and the section prints it, so they are separated
    before anyone has to subtract.
    """
    cohort = stale_stamp_cohort(entities)
    unevaluable = 0
    active_total = 0
    for _entity_name, category_entries in entities.items():
        for entry in category_entries:
            for fact in entry["facts"]:
                if not is_fact_active(fact):
                    continue
                active_total += 1
                if stale_age_reference(fact) is None or _in_stamp_cohort(fact, cohort):
                    unevaluable += 1
    return unevaluable, active_total


#: The key a resolved contradiction leaves on the loser
#: (`agent_mcp.facts._CONTRADICTION_TRACE`), spelled exactly as the canonical edge
#: type it stands for (`app.kg_store.EDGE_TYPES`), so this count and the edge table
#: are counting one relation (#1596).
CONTRADICTION_TRACE_KEY = "conflicts_with"


def contradiction_trace_coverage(entities: dict) -> tuple[int, int]:
    """Return (fact records carrying a `conflicts_with` trace, all fact records).

    The trace shipped in #1544 with nothing counting it, so "is the number rising?"
    was answered by a hand-run grep over ~32k files and the instrument that would
    answer it nightly did not exist (#1596). This is that measurement.

    Over EVERY fact record, active or retired, and that is deliberate: a trace only
    ever exists on the loser of a pair, which the same write has just marked
    `invalid_at`. A counter filtered through `is_fact_active` would report 0 over a
    corpus made entirely of resolutions, which is the #841 class — a verdict printed
    for an input the check silently excluded. `is_fact_active` is not called here.

    Report-only by construction: `_alarms()` takes `(store_stats, hygiene,
    duplicate_id_files, baseline)` and none of those is this, so the line can rise
    from 0 to 10,000 without touching the exit code the scheduler reads. It measures
    whether resolutions are happening at all; it does not judge them.
    """
    traced = 0
    total = 0
    for _entity_name, category_entries in entities.items():
        for entry in category_entries:
            for fact in entry["facts"]:
                if not isinstance(fact, dict):
                    continue
                total += 1
                if fact.get(CONTRADICTION_TRACE_KEY):
                    traced += 1
    return traced, total


def _trace_coverage_cell(tc: tuple[int, int] | None) -> str:
    """The row's cell: the count beside its denominator, zero printed as zero.

    `0 of 118,343 fact records` is a measurement; a blank or an omitted row is what
    a zero would otherwise read as, and the whole point of counting a store-wide
    zero is that it is the state a first real resolution moves.
    """
    if tc is None:
        return "not measured"
    traced, total = tc
    return f"{traced:,} of {total:,} fact records"


def publishable_packet_path(packet) -> str:
    """The packet path a reader-facing line may name, or `PACKET_NOT_DURABLE`.

    Two surfaces interpolate this value and both address a human: the daily-note line
    (#4228) and the Hygiene row. So what goes into it has to be an object that still
    exists when the reader acts on it, and the packet's directory is an INVOCATION
    FLAG — `--suffix-packet-dir`, defaulting to `--output-dir` — not a constant. Measured
    2026-12-09: `memory/2026-12-09.md:14` (12:14 PST) named the packet under
    `_pipeline/reflection/`, and `:20` (12:40 PST) published the identical prose with
    `packet: /tmp/khr-triage/suffix-review-2026-12-09.md`; the host booted at 17:28 that
    same day with `/tmp` on tmpfs, so by the time anyone looked the packet the apply
    instruction pointed at was gone (the durable copy beside the 12:14 line was 5,470 B).
    The loaded rule about an owed ask whose evidence object lives in deletable scratch,
    firing for the first time on a line that tells a person to run a merge.

    The file itself is neither moved nor suppressed — it still lands wherever the flag
    said, which is what the flag is for. Only what the LINE publishes changes, and it
    changes once, here, so the note and the row cannot disagree about it and a guard
    cannot be bolted to one surface and missed on the other.

    Durability is containment in `app.paths.DATA_ROOT` — the tree with a retention
    policy and no reboot — judged on RESOLVED paths, so a `..`-laden or symlinked
    spelling cannot claim a home outside the data root. The returned string is the path
    as given, not its resolved form: an ordinary nightly run publishes exactly the
    bytes it always published, and the nodes that follow the printed path and read it
    as a file stay true.
    """
    try:
        target = Path(packet).resolve()
        root = Path(DATA_ROOT).resolve()
    except OSError:
        # An unresolvable path is not a promise a human can act on.
        return PACKET_NOT_DURABLE
    if target == root or target.is_relative_to(root):
        return str(packet)
    return PACKET_NOT_DURABLE


def compute_hygiene(entities: dict, now: datetime, regrowth_days: int = 7,
                    baseline_path=None, merge_queue_dir=None,
                    suffix_packet_dir=None) -> dict:
    """Contamination, untagged records, near-duplicate clusters and regrowth.

    Also carries `merge_queue`: the two proposal queues that only a person can
    drain, measured by `kg_hygiene.merge_queue_report` (#3407). It rides in this
    dict rather than a section of its own because the Hygiene table is the one
    graph surface a human already reads, and the queue's numbers are meaningless
    apart from the merge counts they sit beside.

    Delegates to `kg_hygiene`, which is the measured definition of all four.
    This module had its own re-implementation of each — same intent, different
    code — so the report and `kg_health --json` could disagree about the same
    tree and there was no way to tell which was right. The shapes the report
    renders are kept, including `regrowth_line`: the one phrase kg_hygiene
    formats for every human surface, counts AND the baseline they are a delta
    against, so this row can no longer print `1 of 12027 new dirs` with the
    12,027 being the whole store (#1535).

    `merge_queue` also carries `suffix_review` and `suffix_packet` (#4228): the
    ageing summary the Hygiene row and the daily-note line quote, and the dated
    review packet that lists every waiting gate-approved SUFFIX cluster oldest
    first. The row used to end "left for a person" while naming no file — a
    reader was told a queue existed and handed nothing to work from. Building the
    packet opens the plan JSONL and writes one markdown file: no store, no fact
    directory, no merge. It is written into `suffix_packet_dir`, which defaults
    to `merge_queue_dir`; the queue directory itself is still read-only, so
    pointing the packet elsewhere keeps that promise wherever it matters. What the
    reader-facing surfaces are TOLD about is not the same fact: `suffix_packet` holds
    the packet's path when it lies inside `DATA_ROOT` and `PACKET_NOT_DURABLE` when it
    does not, so a run aimed at a scratch directory cannot publish that directory to a
    person (#5067).
    """
    import importlib.util
    here = Path(__file__).resolve().parent
    sys.path.insert(0, str(here))
    import kg_hygiene  # noqa: E402

    root = _facts_root_for(entities)
    # Each of these walks the tree parsing YAML. Call scan ONCE and derive the
    # counts, the detail and the untagged tally from it — `snapshot` would run it
    # again internally, and at 60,622 files that is a minute of pure re-read.
    detail = kg_hygiene.scan(root)
    c = {k: v for k, v in detail.items() if k not in ("items", "untagged")}
    n = kg_hygiene.near_duplicates(root)
    r = kg_hygiene.regrowth(root, regrowth_days, baseline_path=baseline_path)
    contaminated = [(item["dir"], tag, slot["facts"])
                    for item in detail["items"]
                    for tag, slot in item["foreign"].items()]

    sweep = kg_hygiene.sweep()
    regrown: list[tuple[str, str, str]] = []
    for name in r.get("samples", []):
        older = [o for o in entities
                 if o != name
                 and sweep.normalize_full(o) == sweep.normalize_full(name)]
        if older:
            regrown.append((name, older[0], sweep.classify_pair(name, older[0])[0]))

    queue_dir = (Path(merge_queue_dir) if merge_queue_dir is not None
                 else PIPELINE_DIR / MEMORY_GRAPH_RELPATH)

    hygiene = {
        "contaminated": contaminated,
        "contaminated_dirs": c["dirs"],
        "foreign_facts": c["foreign_facts"],
        # A third state, not a third of the first two: records whose `entity:`
        # tag is blank or absent. `contaminated_dirs` has never counted them and
        # must keep not counting them, which is why the rail needed its own
        # number and its own alarm condition (#2474).
        "untagged": detail["untagged"],
        "near_dup_clusters": n["clusters"],
        "near_dup_dirs": n["dirs"],
        "near_dup_tiers": n["by_tier"],
        "regrown": regrown,
        # None when no baseline exists, which is the point: the alternative was
        # the store's own size wearing a growth number (#1535).
        "new_dirs": r["new_dirs"],
        "regrowth_days": r["days"],
        "regrowth_line": kg_hygiene.describe(r),
        "baseline_at": r.get("baseline_at"),
        "dirs_at_baseline": r.get("dirs_at_baseline"),
        "provenance": kg_hygiene.provenance_coverage(root),
    }
    queue_today = now.date() if hasattr(now, "date") else now
    # The queue that CANNOT be zero by any job's action: #48's approved
    # suffix tier and #67's merge proposals, both waiting on a person who
    # until now was never told the queue existed, how big it was, or how old
    # its oldest entry. Read-only, and deliberately absent from `_alarms`
    # (#3407) — the alarm channel is for counts a job can repair.
    merge_queue = kg_hygiene.merge_queue_report(queue_dir, today=queue_today)
    # The suffix half of that queue, LISTED and not only counted (#4228). The row
    # printed "gate-approved suffix clusters: 25 (waiting 54 days)" and ended "left
    # for a person", but a reader cannot dispose of a cluster from a count, and no
    # surface anywhere carried the clusters, their gate verdicts, or the command
    # that drains them. `suffix_review` is the ageing tally the row and the note
    # quote; `suffix_packet` is a dated file listing every waiting cluster oldest
    # first with its verdict, age and apply command. Written nightly by this job,
    # so the file the row names is as fresh as the row beside it; building it
    # opens the plan JSONL and writes one markdown file — no store, no fact
    # directory, no merge.
    merge_queue["suffix_review"] = kg_hygiene.suffix_review_summary(
        queue_dir, today=queue_today)
    # The write goes where the flag says; what is PUBLISHED is filtered by
    # `publishable_packet_path`, because this key is interpolated verbatim into the
    # daily-note line and the Hygiene row (#5067).
    merge_queue["suffix_packet"] = publishable_packet_path(
        kg_hygiene.write_suffix_review_packet(
            queue_dir, today=queue_today,
            out_dir=(Path(suffix_packet_dir) if suffix_packet_dir is not None
                     else queue_dir)))
    hygiene["merge_queue"] = merge_queue
    return hygiene


def suffix_queue_note(hygiene: dict) -> str | None:
    """One line for today's daily note while the suffix queue is overdue (#4228).

    The queue was invisible by construction, in three ways at once. `merge_queue`
    is deliberately absent from `_alarms`, so no age can raise it to the exit code;
    the one alert route in this script (`_alert`, below) posts to a Discord channel
    `config.yaml` keeps unset by standing ruling; and the row that measures the
    queue lands in `_pipeline/reflection/`, a machine directory no human opens.
    Measured 2026-11-17: tonight's row read "25 gate-approved suffix clusters
    (waiting 54 days ...)" in `knowledge-health-2026-11-17.md` while the day's
    note under `~/obsidian/memory/` carried zero mentions of the queue.

    So the line goes to the note a human reads, and says the three things needed
    to act: how many are waiting, how long the oldest has waited, and which file
    lists them with their gate verdicts and the apply command.

    A NOTE, never an alarm: nothing here reaches `_alarms`, so the report's exit
    code cannot move because the queue is old. That is #3407's decision and #4228
    keeps it — the alarm channel is for counts a job can repair, and no job may
    repair this one.
    """
    queue = hygiene.get("merge_queue") or {}
    review = queue.get("suffix_review") or {}
    if not review.get("over_threshold"):
        return None
    packet = queue.get("suffix_packet") or ""
    # The apply instruction and the path are ONE instruction, not two facts on the
    # same line (#5067). The packet is the only surface anywhere that lists WHICH
    # clusters are waiting, with their gate verdicts and ages; telling a person to run
    # `--apply --tiers SUFFIX_SAFE` while the listing named beside it has been deleted
    # by a reboot is an instruction to merge from memory. So the command rides the
    # durable path or it stays home — and the line says which of the two it got, in
    # words a reader cannot mistake for a published location.
    if packet == PACKET_NOT_DURABLE:
        where = (f"Suffix review packet: {PACKET_NOT_DURABLE} — this run wrote the "
                 f"packet outside the data root, so no location is published here and "
                 f"the apply command is withheld with it. The run that names a packet "
                 f"path is the one to act on.")
    else:
        where = (f"The suffix review packet — oldest first, "
                 f"each cluster with its gate verdict and apply command: "
                 f"{packet}. A person applies with `{review['apply_form']}`")
    return (f"{review['waiting']} gate-approved suffix merge clusters are waiting "
            f"for a person: {review['over_threshold']} of them over "
            f"{review['threshold_days']} days, the oldest "
            f"{review['oldest_age_days']} days (first approved "
            f"{review['oldest_first_approved']}). {where} — a report, not an alarm: "
            f"no job can drain this queue, and its age changes nothing about this run.")


def write_suffix_queue_note(hygiene: dict) -> bool:
    """Append that line to today's daily note. Never raises.

    An unreachable vault must not fail a hygiene report — the report's own row is
    the record either way — so the whole call is guarded. Returns whether the line
    was written AND read back, the contract `append_daily_alert_line` already has,
    so a caller can tell "none was due" from "the vault was unreachable".
    """
    line = suffix_queue_note(hygiene)
    if line is None:
        return False
    try:
        from app.autonomy import append_daily_alert_line
        return bool(append_daily_alert_line(line))
    except Exception:
        return False


def _facts_root_for(entities: dict) -> Path:
    """The tree the loaded entities came from."""
    for files in entities.values():
        for entry in files:
            return Path(entry["file"]).parent.parent
    return FACTS_DIR


def fact_duplicate_stats() -> dict:
    """Exact-duplicate FACT totals, read from `facts_idx.text_hash`.

    Nothing else in this report measures a duplicated fact. The line that reads
    "Near-duplicate name clusters" comes from `kg_hygiene.near_duplicates`,
    which clusters entity-name DIRECTORIES (`_clusters(root)`, on `d.name`) — so
    a report could print zero near-duplicates while the store held thousands of
    rows whose text was identical (#499: 11,775 duplicate rows measured
    2026-09-12). This is the fact-level number the trend is read on.

    Counted over every indexed row, expired and invalid included: a retired row
    is still a row ingestion wrote, and #499's guard forbids expiring anything,
    so retirement is not in this denominator either way.

    An unreadable store reports `unavailable` with the reason, never a 0 —
    a check that prints a verdict for an input it could not read is the exact
    defect class #499 is catalogued under.
    """
    try:
        return {"unavailable": False, **_kg_store().facts_idx.exact_duplicate_stats()}
    except StoreUnavailable as e:
        return {"unavailable": True, "reason": str(e)}


def _fact_duplicate_cell(d: dict) -> str:
    """One table cell: the total, with the denominator it is a fraction of."""
    if d.get("unavailable"):
        return f"not measured: {d.get('reason', 'store unavailable')}"
    return (f"{d['same_entity_redundant_rows']} redundant of {d['rows']} rows "
            f"(entities with an exact twin: {d['entities_with_exact_dupes']}; "
            f"distinct texts: {d['distinct_texts']}){_same_source_clause(d)}")


def _same_source_clause(d: dict) -> str:
    """The second denominator of the fact-duplicate cell (#1942).

    The exact-twin number beside it reads 0 on a store where two thirds of the
    active rows re-assert something their own source document already said
    about that entity, because every one of those rows is worded differently.
    So the count is printed with the ACTIVE-row denominator it was measured on
    (never `rows`, which includes retired ones) and named for what it is: a
    population at risk. One document supports many distinct claims about one
    entity; the share that is one claim twice was measured on recent writes
    only (#1487, about a third), not on this row set.
    """
    if "same_source_redundant_rows" not in d or "active_rows" not in d:
        return ""
    n, active = d["same_source_redundant_rows"], d["active_rows"]
    pct = f"{100.0 * n / active:.1f}%" if active else "no active rows"
    return (f"; same-source: {n} of {active} active rows ({pct}) share an entity and "
            f"a source document with an earlier row, in "
            f"{d['same_source_paraphrase_groups']} groups: a population at risk, "
            f"not counted as duplicates")


def _untagged_cell(u: dict | None) -> str:
    """The Untagged row: fact records whose `entity:` tag is blank or absent.

    Deliberately its own row rather than a third contamination figure. The two
    rows above it read as "a merge went wrong", and 0 beside them on 2026-10-09
    was a true statement about a corpus with 3,531 unattributable records in it
    — the alarm was green because the check could not see them (#2474). The
    denominator is the count of records the same walk parsed, not the store's
    `facts_idx` total, so numerator and denominator cannot disagree the way two
    walks did on 2026-09-25 (#1535).
    """
    if not u or "facts" not in u:
        return "not measured"
    return (f"{u['facts']:,} records in {u['dirs']:,} dirs / {u['files']:,} files "
            f"({u['share_pct']}% of {u['records']:,} records parsed by this walk; "
            f"floor {u['floor_pct']}%{' — ABOVE FLOOR' if u.get('over_floor') else ''})")


def _provenance_cell(pv: dict | None) -> str:
    """The Provenance row, rendered by `kg_hygiene.describe_provenance` — the
    one renderer this figure has, so the report's cell, the report's CLI line and
    kg_hygiene's own CLI line can never render it with three different wordings.

    `both_pct` alone cannot tell "no date" from "no source", so the components
    ride with it, and the integer `unattributed` tally rides with those: at
    ~248k rows a 4-row hole rounds to `source_doc_pct 100.0`, so this row printed
    a clean 100% over a store that had one (#5281). An unmeasured store says so
    rather than printing `None%` (the STALE_UNEVALUABLE convention, #841).
    """
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import kg_hygiene  # noqa: E402

    return kg_hygiene.describe_provenance(pv)


def _provenance_cli_line(pv: dict | None) -> str:
    """The stdout rendering of the same figure (`main` prints it verbatim), so
    the two human surfaces for this number are one measurement and one wording."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import kg_hygiene  # noqa: E402

    return f"  Provenance coverage: {kg_hygiene.describe_provenance(pv)}"


_EPOCH_AWARE = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _created_at_sortable(value: object) -> datetime:
    """One registry `created_at` as an aware datetime, to pick newest and oldest.

    `app.kg_store._now()` is the only writer and always emits UTC `isoformat()` with a
    `+00:00` offset, so a string compare would already order them; parsing anyway,
    because a `Z`-suffixed or hand-made row would sort lexicographically wrong against
    a `+00:00` one, and `max()` over mixed-awareness datetimes raises outright — which
    is why an unparseable value becomes the epoch rather than a bare `None` that would
    take the whole comparison down with it.
    """
    text = str(value or "").strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return _EPOCH_AWARE
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _ghost_date_label(value: object) -> str:
    """A ghost's `created_at` as it should read on an alarm line, or `""` for none.

    The calendar date is the whole signal here — a drip and a leak differ by weeks, not
    hours — and an unknown date prints nothing at all rather than today's, which on an
    alarm line would be a fabricated age.
    """
    text = str(value or "").strip()
    if not text:
        return ""
    return text[:10] if re.fullmatch(r"\d{4}-\d{2}-\d{2}.*", text) else text


def count_index_ghosts(parsed_paths: dict[Path, int], root: Path,
                       store=None) -> dict:
    """Index rows and registry entities the markdown tree cannot show, counted against
    the walk that produced them (#3849).

    `parsed_paths` is the walk's own output — `{path: records}` from `load_entities()`
    — and `store` defaults to the process store, so the two sides of this comparison
    are one walk and one store handle, not two measurements taken at different times.

    It exists because the report measured both surfaces and never between them.
    `Provenance coverage` denominates over `facts_idx.count()` and
    `exact_duplicate_stats()` reads the index, while every other hygiene metric —
    contamination, the untagged share, duplicate fact IDs, near-duplicates — is
    measured over the walk. A guard on only one of two surfaces guards neither: an
    index row whose file the walk never opened is certified by the provenance claim
    and inspected by no other check, and an `entities` row with no directory is
    invisible to the god/thin/orphan sections entirely.

    The fact side, in two halves
    ----------------------------
    An index surplus is one of two things and they need different remedies, so both
    are counted into the printed total and named separately:

    - `unopened_rows` — the index holds a `file_path` the walk never opened. Two
      causes live here. A file that no longer exists: 6 rows on four
      `/tmp/blastroute2_u9ny_mb6/*.md` paths, leaked into the live store by an
      uncommitted script on 2026-10-19 and all 6 since retired (4 `invalid_at` of
      2026-10-19, 2 `expired_at` of 2026-11-09), so `for_entity` reaches none of
      them — the count is 6 retired, 0 live, not 6 live. The writer that leaked
      them is closed: `KGStore.facts_idx` now refuses a file outside the root it is
      given (#4227), and the rows themselves stay for
      `scripts/groundskeeper/retention-sweep.py::_kg_index_residue` to retire, not
      to delete. And a file the walk cannot reach at all: the fact writer builds
      `<root>/<entity>/<entity>-<category>.md`, so an entity name containing a `/`
      mkdir-parents a nested tree, while `load_entities()` and
      `KGStore.facts_idx.reindex()` both walk exactly `root.iterdir()` +
      `d.glob("*.md")` — so those files are invisible to the monitor AND to a full
      rebuild. Two such files, 2 rows, on the live tree.
    - `under_parsed_rows` — the index holds more rows for a file the walk DID open
      than the walk parsed out of it. This half WAS, up to #3952, `parse_frontmatter()`'s
      `text.find("---", 3)`: a fact whose own text contains `---` cut the front
      matter inside the record list, `yaml.safe_load` still succeeded, and everything
      after the interior fence was dropped (measured 2026-11-06: one file with 6 index
      rows parsed as 4, another 4 as 2, each leaving an `id: None` fragment). The
      reader now cuts at the closing fence LINE, through
      `app.frontmatter.split_frontmatter`, so those 4 rows are back in the walk and
      the fact side reads 8 rather than 12 — which means a NON-ZERO count from here
      on is some other reader losing records, not that truncation.

    Counting the second half is what stops this row reading as "the files are gone"
    when the real story is that the reader loses records. Which of the two halves
    moved is how they are told apart in the field.

    What is deliberately NOT counted
    --------------------------------
    - **Files the walk parsed that the index does not hold.** 0 paths on the live
      tree (the index is a strict superset). A walk-side surplus would be the index
      lagging the tree — the opposite fault with its own fix — so it is returned as
      `unwalked_files` for the cell to name, never folded into either count.
    - **Files the walk parsed MORE records from than the index holds.** Same reason:
      `index_short_rows`, named, not counted.
    - **Directories with no `entities` row.** `unregistered_dirs`: 2 today,
      `Databricks AI` (whose only content is the nested `BI Genie`) and `Experiments`.
      The reverse direction of the entity side, and the only thing that makes `dirs`
      16,654 against `entities` 16,695 explicable, so it is returned rather than
      dropped — but the count here is about registry rows the tree cannot show.

    The dates that travel with the count
    ------------------------------------
    `oldest_ghost` and `newest_ghost` (#3953) are the `created_at` extremes of the
    entity ghosts THIS call counted, read off the same `entities.rows()` result as the
    names — not of the registry, whose extremes sit outside the ghost range in both
    directions. They are what makes a count readable: `created_at` is when the entity
    was registered, so a newest date of 2026-09-23 says the residue is the
    migrate-and-rebuild leftover and nothing new is being orphaned, while a newest date
    of this morning says rows are being orphaned now. The over-floor alarm line prints
    the newest one for exactly that reason. Either is `None` when the counted
    population is empty or carries no date, which the alarm renders as no date at all.

    Failure is a value, never a zero
    --------------------------------
    A store that cannot be read yields `{"error": ...}` naming the cause, and the
    caller must not print `0` for it. `KGStore.store()` raises `StoreUnavailable`
    rather than opening an absent file precisely so a reader cannot get `0 rows` out
    of nothing (#1236); a reconciliation that caught that and printed `0` would be the
    loudest possible false clean, because `0` on this row reads as "both surfaces
    agree".
    """
    from app.kg_store import StoreUnavailable

    if store is None:
        try:
            store = _kg_store()
        except StoreUnavailable as exc:
            return {"error": f"store unavailable: {exc}"}
        except Exception as exc:                       # a failed read is never a 0
            return {"error": f"store could not be read: {type(exc).__name__}: {exc}"}

    try:
        index_counts: dict[str, int] = store.facts_idx.file_row_counts()
        # The registry read has to be the one that yields ROWS. `entities.all()`
        # (`app/kg_store.py:1097`) returns bare names — every registered name, expired
        # or not — and carries no `created_at`, which is the column the over-floor
        # alarm line prints (#3953); `entities.rows()` (`app/kg_store.py:1146`) is
        # `SELECT *` over that same population in that same order, so one read serves
        # the name set and the dates and the two cannot disagree about what was
        # counted. One read of the root is also what the #3849 advisory asked for.
        registry_rows = list(store.entities.rows())
    except Exception as exc:                           # a half-read store is a failure
        return {"error": f"store read failed: {type(exc).__name__}: {exc}"}

    # Both sides resolved, and both in the same call: `facts_idx.file_path` is a path
    # relative to the root the WRITE happened under, and the walk's keys are built as
    # `facts_dir / …`. Resolving only one of them makes a symlinked data root — the
    # class of thing that has already moved under `~/lloyd-data/` once (#3095) — raise
    # here, so the row prints its not-measured text rather than pairing a resolved
    # walk against an unresolved index and calling 191,433 rows unopened.
    root = Path(root)
    try:
        root_r = root.resolve()
        walk_counts = {p.resolve().relative_to(root_r).as_posix(): n
                       for p, n in parsed_paths.items()}
    except ValueError as exc:
        return {"error": f"a walked file is not under the facts root: {exc}"}

    unopened_rows = under_parsed_rows = short_rows = 0
    unopened_paths = under_parsed_paths = short_paths = 0
    for fp, n_index in index_counts.items():
        n_walk = walk_counts.get(fp)
        if n_walk is None:
            unopened_rows += n_index
            unopened_paths += 1
        elif n_index > n_walk:
            under_parsed_rows += n_index - n_walk
            under_parsed_paths += 1
        elif n_index < n_walk:
            short_rows += n_walk - n_index
            short_paths += 1
    unwalked = sum(1 for fp in walk_counts if fp not in index_counts)

    # The directories the WALK can see, applying `load_entities()`' own skip rule, so
    # a registry name whose only "directory" is one the walk ignores (`.`- or
    # `_`-prefixed) still reads as a ghost rather than being legitimated by a tree the
    # monitor never opens. 0 such directories exist on the live tree today (16,654
    # subdirectories, none hidden or underscored), so this is not why the count is 43.
    dirs = {d.name for d in root.iterdir()
            if d.is_dir() and not d.name.startswith((".", "_"))} if root.is_dir() else set()
    names = {n for n in (str(r.get("name") or "") for r in registry_rows) if n}
    ghosts = sorted(n for n in names if n not in dirs)
    ghost_set = set(ghosts)

    # Dated against the GHOSTS just counted, never the registry at large: on
    # 2026-11-08 that is 44 rows out of 16,910, and the whole-registry extremes
    # (2026-09-23 in, and tonight's registrations out) are both outside the ghost
    # range, so a reader that dated the full population would print a pair of dates
    # about a different set of rows than the count beside them (#3953). `None`, not
    # `0` and never today's date, when the counted population carries no date.
    dated = [(_created_at_sortable(r.get("created_at")), str(r["created_at"]))
             for r in registry_rows
             if str(r.get("name") or "") in ghost_set and r.get("created_at")]
    newest_ghost = max(dated)[1] if dated else None
    oldest_ghost = min(dated)[1] if dated else None

    return {
        "facts": unopened_rows + under_parsed_rows,
        "entities": len(ghosts),
        "unopened_rows": unopened_rows, "unopened_paths": unopened_paths,
        "under_parsed_rows": under_parsed_rows,
        "under_parsed_paths": under_parsed_paths,
        "index_short_rows": short_rows, "index_short_paths": short_paths,
        "unwalked_files": unwalked,
        "unregistered_dirs": sorted(dirs - names),
        "registry_rows": len(names),
        "ghost_names": ghosts,
        "newest_ghost": newest_ghost, "oldest_ghost": oldest_ghost,
    }


def _index_ghost_cell(recon: dict | None) -> str:
    """The Index-vs-tree reconciliation row (#3849).

    Prints both counts on every run, including `0 fact rows / 0 entity rows` — a
    reconciliation that disappeared when clean could not show the delta was FLAT over
    consecutive reports, and a flat delta is the only evidence that separates residue
    from a nightly leak. A store it could not read prints the reason rather than `0`:
    `0` here means the two surfaces agree, so a failed read must never borrow it.

    The fact surplus is decomposed because its halves name different broken things —
    `N in files the walk never opened` (deleted files, plus files below the walk's
    depth that neither the monitor nor a rebuild can reach) versus `N in files the
    walk parsed short` (this report's own front-matter reader losing records after an
    interior `---`). Which half moved says whether the store leaked or the monitor
    went blind.
    """
    if recon is None:
        return "not measured (no store read was attempted on this run)"
    if "error" in recon:
        return f"not measured ({recon['error']})"
    out = (f"**{recon['facts']:,} fact rows / {recon['entities']:,} entity rows** with "
           "no file or directory on the tree")
    if recon["facts"]:
        out += (f" ({recon['unopened_rows']:,} in files the walk never opened over "
                f"{recon['unopened_paths']} path(s), {recon['under_parsed_rows']:,} in "
                f"files the walk parsed short over {recon['under_parsed_paths']} path(s))")
    if recon["entities"]:
        out += (f" (registry names: {', '.join(repr(n) for n in recon['ghost_names'][:3])}"
                f"{', …' if recon['entities'] > 3 else ''})")
    tails = []
    if recon["unwalked_files"]:
        tails.append(f"{recon['unwalked_files']:,} walked file(s) absent from the index")
    if recon["index_short_rows"]:
        tails.append(f"{recon['index_short_rows']:,} row(s) the walk parsed beyond the "
                     f"index over {recon['index_short_paths']} path(s)")
    if recon["unregistered_dirs"]:
        tails.append(f"{len(recon['unregistered_dirs'])} dir(s) with no registry row: "
                     f"{', '.join(repr(d) for d in recon['unregistered_dirs'][:3])}"
                     f"{', …' if len(recon['unregistered_dirs']) > 3 else ''}")
    if tails:
        out += ". Not counted as ghosts: " + "; ".join(tails)
    return out


def _age_phrase(days, date_str) -> str:
    """"waiting 37 days (since 2026-09-24)", or what it cannot say instead.

    The age is the whole point of the row: a count with no age cannot tell a
    queue that filled yesterday from one a person has been ignoring for five
    weeks, which is how a September approval kept being re-presented as fresh
    (#3407)."""
    if days is None:
        return "age unknown" if date_str is None else f"since {date_str}, age unknown"
    return f"waiting {days} day{'s' if days != 1 else ''}" + (
        f" (since {date_str})" if date_str else "")


def _merge_queue_cell(mq: dict | None) -> str:
    """The human-only merge queue: both counts, each with the age of its oldest.

    Printed even at zero and even with no data, in which case it says WHY there is
    no data — "0" and "I could not read the queue" are different statements, and
    the row that goes silent is the reason the queue was invisible (#3407).
    """
    if not mq:
        return ("not measured (no merge-queue dir was named)"
                if mq is None else "not measured")
    suffix = (f"{mq['suffix_clusters']} gate-approved suffix cluster"
              f"{'' if mq['suffix_clusters'] == 1 else 's'} "
              f"({_age_phrase(mq.get('suffix_age_days'), mq.get('suffix_oldest_date'))})")
    # The applied figure, named on the same breath as the waiting one (#4369). The
    # waiting count alone moves by −1 when 12 clusters are merged, because the plans of
    # the newest run date refill with freshly-approved clusters while the age of the
    # survivors keeps rising: measured across the 2026-11-19 01:09Z apply of 12, the row
    # went 25 (waiting 53 days) → 24 (waiting 56 days), which reads as a queue that
    # barely moved. A count of what has been MERGED, with the date of that apply, is
    # what makes the apply legible — without it #4196 and #4008 were able to close
    # asserting the apply had never run.
    applied = int(mq.get("suffix_applied") or 0)
    if not applied:
        suffix += ", none applied on record"
    elif mq.get("suffix_applied_on"):
        suffix += f", {applied} applied {mq['suffix_applied_on']}"
    else:
        suffix += f", {applied} applied (apply date unknown)"
    if mq.get("suffix_refused"):
        # Names the exclusion, because the tier total (23 approved + 40 refused =
        # 63 on 2026-10-26) is the number a reader would otherwise arrive at.
        suffix += (f"; the {mq['suffix_refused']} gate-REFUSED clusters of the "
                   f"{mq['suffix_tier_total']} sharing the tier are excluded")
    review = mq.get("suffix_review") or {}
    if review:
        # The ageing (#4228). The row already said the queue was "left for a
        # person", and the person it named had nothing to open: no count of how
        # long the wait had become, and no list of the clusters. The threshold is
        # quoted with the count so the reader can see the bar it is measured
        # against rather than trust the number.
        suffix += (f"; {review['over_threshold']} of them waiting longer than "
                   f"{review['threshold_days']} days")
    if mq.get("suffix_no_data"):
        suffix += f" — no data: {mq['suffix_no_data']}"
    proposals = (f"{mq['merge_proposals']} #67 merge proposal"
                 f"{'' if mq['merge_proposals'] == 1 else 's'} "
                 f"({_age_phrase(mq.get('proposals_age_days'), mq.get('proposals_oldest_date'))})")
    if mq.get("alias_only"):
        proposals += f"; {mq['alias_only']} `alias_only` proposals excluded"
    if mq.get("proposals_no_data"):
        proposals += f" — no data: {mq['proposals_no_data']}"
    # The packet goes last (#4228): the row is a markdown table cell, and a path
    # dropped between the two queues would be read as belonging to whichever one it
    # landed next to. As a clause of its own it says plainly which queue it serves.
    packet = (f" — suffix review packet: {mq['suffix_packet']}"
              if mq.get("suffix_packet") else "")
    return (f"{suffix}, and {proposals} — left for a person, "
            f"report-only and never an alarm{packet}")


#: #94's referential-integrity ledger: the one report of the only job that notices
#: when loaded memory starts pointing at files that are not there.
#:
#: The resolver has written it nightly since it was armed, and nothing read it: the
#: 2026-10-15 dated copy read `361 cites, 23 dangling, 8 exempt, 0 newly dangling`
#: against the 2026-10-04 copy's `206 cites, 12 dangling, 5 exempt`, with no open
#: backlog item on the population, and #2795 closed `done` on 2026-10-16 — two nights
#: after the total reached 23 — with its exemption cleanup taken from 13 to 8 while the
#: dangling count rose. Counts move nightly (the 2026-10-16 copy is 372/23/9), so every
#: figure quoted here names the dated copy it came from. The resolver is forbidden to
#: file an item or inject context, so "a person opens the file" was the entire alert
#: surface, and it was not being opened (#2821).
#:
#: This path is the reader half of that. `git grep -n referential-integrity-latest`
#: used to name only the generator, two OKF/segment exclusions and a step-conformance
#: note; the numbers now also reach the one file in this area that both a downstream
#: job and a person already read.
REFERENTIAL_LEDGER = VAULT_ROOT / "autonomy/referential-integrity-latest.md"

#: The three files the sweep weighs, in the resolver's own order. Spelled out rather
#: than imported from `scripts/maintenance/referential_integrity.py` so this report
#: does not gain a dependency on the job it reports about;
#: `tests/test_knowledge_health_referential_integrity.py::test_the_corpus_the_section_names_is_the_resolver_s_own`
#: reads the resolver's `CORPUS` literal out of its source and fails if the two drift.
REFERENTIAL_CORPUS = ("lloyd/USER.md", "lloyd/MEMORY.md", "memory/mental-models.md")

#: The four counts, matched on the exact lines `render_report` emits. Anchored to the
#: start of a bullet because the front-matter `summary:` carries the same counts in
#: prose ("361 cites, 23 dangling, 8 exempt, 0 newly dangling" on 2026-10-15), and a
#: loose pattern would read that prose as a second measurement of its own.
_LEDGER_COUNT_PATTERNS = {
    "cites": re.compile(r"^- total cites: (\d+)$", re.M),
    "dangling": re.compile(r"^- dangling: (\d+)$", re.M),
    "exempt": re.compile(r"^- exempt: (\d+)$", re.M),
    "newly": re.compile(r"^- newly dangling since the previous report: (\d+|n/a)", re.M),
}


def read_referential_ledger(path: Path | None = None) -> dict:
    """Read #94's four counts out of its ledger. Never raises.

    Returns `{"state": "measured", "cites": n, "dangling": n, "exempt": n,
    "newly": n | None, "stamp": str | None, "path": Path}` — `newly` is None for the
    resolver's `n/a (no previous report)` — or `{"state": "absent" | "unreadable",
    "path": Path, "reason": str}`.

    Three states because the difference is what a reader acts on. `absent` means the
    nightly wrote nothing, which #94's run of 2026-10-13 did while recording
    `status: success`; `unreadable` covers both an `OSError` on the path and a file
    whose four count lines are not there, which is a truncated write, not a clean
    sweep. Collapsing either into zeros would report health from what the parser
    failed to find — the failure this section exists to avoid (#2821 clause 2).
    """
    ledger = REFERENTIAL_LEDGER if path is None else Path(path)
    try:
        text = ledger.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return {"state": "absent", "path": ledger,
                "reason": "the file does not exist"}
    except OSError as exc:
        return {"state": "unreadable", "path": ledger,
                "reason": f"{type(exc).__name__}: {exc}"}

    found = {}
    for key, pattern in _LEDGER_COUNT_PATTERNS.items():
        m = pattern.search(text)
        found[key] = m.group(1) if m else None
    missing = sorted(k for k, v in found.items() if v is None)
    if missing:
        return {"state": "unreadable", "path": ledger,
                "reason": "no parseable counts: no line matched for "
                          + ", ".join(missing)}

    stamp = re.search(r'^generated_at: "([^"]+)"', text, re.M)
    return {
        "state": "measured", "path": ledger,
        "cites": int(found["cites"]), "dangling": int(found["dangling"]),
        "exempt": int(found["exempt"]),
        "newly": None if found["newly"] == "n/a" else int(found["newly"]),
        "stamp": stamp.group(1) if stamp else None,
    }


def _referential_integrity_lines(ledger: dict) -> list[str]:
    """The Loaded-memory referential integrity section for one ledger read.

    The corpus and the resolver's edit authority are printed in every state,
    including the two not-measured ones: they describe the instrument, not tonight's
    measurement, and a reader who only ever sees `ledger absent` would otherwise
    learn the scope of a check they cannot see (#2821 clause 4).
    """
    corpus = ", ".join(f"`{c}`" for c in REFERENTIAL_CORPUS)
    corpus_plain = ", ".join(REFERENTIAL_CORPUS)
    out = ["## Loaded-memory referential integrity", ""]
    out.append(f"Weighed corpus: {corpus}. The resolver "
               "(`scripts/maintenance/referential_integrity.py`, job #94) **edits "
               "nothing** — report-only by its own contract — so every cite its ledger "
               "names is still dangling after this section prints, and no line below is "
               "a fix that has already happened.")
    out.append("")

    state = ledger.get("state")
    if state == "absent":
        out.append(
            f"referential integrity: ledger absent — `{ledger['path']}` "
            f"{ledger.get('reason', 'is not there')}. Nothing was measured tonight, so "
            f"the four counts that normally cover {corpus_plain} are absent from this "
            "night's report. An absent "
            "ledger is not a clean sweep: #94's run of 2026-10-13 recorded "
            "`status: success` and made neither this file nor its dated copy, and the "
            "acceptance-grade regex that would have caught it graded 0.4 in a record "
            "nobody reads. Absent means the measure did not happen.")
        out.append("")
        return out
    if state != "measured":
        out.append(
            f"referential integrity: ledger unreadable — `{ledger['path']}`: "
            f"{ledger.get('reason', 'unreadable')}. No counts are printed for the "
            f"corpus named above ({corpus_plain}), because the alternative is reporting "
            "whatever the parser failed to find as a measurement.")
        out.append("")
        return out

    stamp = f", run {ledger['stamp']}" if ledger.get("stamp") else ""
    out.append(f"Ledger: `{ledger['path']}` — read from disk while this report was "
               f"generated{stamp}.")
    out.append("")
    newly_text = "n/a (no previous report)" if ledger["newly"] is None else str(ledger["newly"])
    out.append(f"- total cites: {ledger['cites']}")
    out.append(f"- dangling: {ledger['dangling']}")
    out.append(f"- exempt: {ledger['exempt']}")
    out.append(f"- newly dangling since the previous report: {newly_text}")
    out.append("")

    # The delta is the finding; the total is the standing population. Printed as a
    # marker only for a real nonzero count, so that the standing baseline — the
    # population the item was filed against — never arrives as news. Whether the
    # delta should ever become an alarm, a filed item, or a blocked write is #882's
    # `>=14 runs` revisit and is not this section's call (#2821's owed clause).
    if ledger["newly"]:
        out.append(f"NEWLY DANGLING: {ledger['newly']}")
        out.append("")
        out.append("These resolved in the previous report and do not resolve now: the "
                   "part of the population that moved since the last sweep, and the "
                   "only part of it that says anything about today.")
    elif ledger["newly"] is None:
        out.append("No previous report to compare against, so no delta was measured: "
                   "the counts above are a baseline with no change attached, not a "
                   "clean sweep.")
    else:
        out.append("Nothing newly dangling since the previous report, so this section "
                   "carries no finding today.")
    out.append("")
    # No count of the population is typed into this sentence (#4173). It used to carry
    # a baked pair — the endpoints as they stood on 2026-10-16, the day #2821's contract
    # was written — and a literal cannot follow a store that moves nightly, so the pair
    # was false in every report from that of 2026-10-24 onward, printed eight lines under
    # the live total the same block emits. The population is the `- dangling:` line
    # above, read from the ledger; this sentence carries only the ruling on how to read
    # it, so it cannot disagree with the number it is printed under.
    out.append("The `dangling` total above is a BASELINE, not a finding: cites go "
               "stale when a file moves rather than when a memory breaks, and the "
               "population drifts with no single night's damage in it. The reportable "
               "change is the `newly dangling` delta printed above.")
    out.append("")
    return out


def _retired_of(pointer_lag) -> list:
    """The pointers `pointer_lag` classified retired, or [] for anything that has none.

    A helper because the section needs the same reading twice: once to decide what its
    zero sentence is allowed to claim, once to print the rows. Plain `getattr` on a bare
    list — the shape every pre-#3632 caller and test passes — is the fallback, and
    `Unmeasured` has no `.retired` either, so both read as none.
    """
    return list(getattr(pointer_lag, "retired", []) or [])


def _non_regular_of(pointer_lag) -> list:
    """The pointers `pointer_lag` found that are not regular files, or [] for none.

    The same `getattr` shape as `_retired_of`, for the same two reasons: a caller passing
    a bare list — every pre-#3632 caller and test — must read as "no findings" rather than
    raise, and `Unmeasured` carries this attribute while `pattern_staleness`'s declines
    do not, so both must fall back quietly. The fallback matters more here than for
    `.retired`: this section's whole failure before #3626 was printing a confident zero
    over a directory it had measured with `Path.stat()`, which follows the link.
    """
    return list(getattr(pointer_lag, "non_regular", []) or [])


def generate_report(
    entity_stats: dict,
    rel_stats: dict,
    edges: list[dict],
    stale_facts: list[dict],
    now: datetime,
    hygiene: dict | None = None,
    fact_dups: dict | None = None,
    stale_unevaluable: tuple[int, int] | None = None,
    duplicate_id_files: int | None = None,
    copy_gaps: list | None = None,
    missing_health_reports: list | None = None,
    trace_coverage: tuple[int, int] | None = None,
    stamp_cohort: dict | None = None,
    pattern_staleness: list | None = None,
    pointer_lag: list | None = None,
    mtime_witness=None,
    referential_ledger: Path | None = None,
    index_ghosts: dict | None = None,
) -> str:
    """Generate the markdown health report.

    `duplicate_id_files` is `main()`'s `_duplicate_id_files` count. It and the
    hygiene dict's `provenance` go into the Hygiene table because the dated
    file is what the briefing and the sweep read; both used to be printed after
    the file was written, so neither reached any reader (#1289).

    `stale_unevaluable` is the `(n, m)` pair from `stale_coverage`: how many of
    the m active facts carry no date the stale check can age them from. Omitting
    it means the caller did not measure it, and the section says so rather than
    claiming the store is clean. Since #2179 its `n` holds the stamp cohort as well
    as the dateless facts, which is why the pair and `stamp_cohort` are passed
    together: the cohort's own count is printed beside them, so the two are never
    read as two separate losses.

    `stamp_cohort` is `stale_stamp_cohort`'s dict (#2179): the facts whose only date
    is a `created_at` more than `STALE_DOMINANT_DATE_SHARE` of the store shares. The
    section names them on their own line — stamp date, count, share of active records,
    and the day they all cross the threshold at once — because a store where two thirds
    of the corpus shares one `created_at` has lost those facts' age signal, and neither
    "fresh" nor a 80,673-row stale backlog is a true report of that. None means the
    caller did not measure it. No line prints when no date dominated the corpus, and
    none when a dominated date's records all carry an `event_date` of their own: an
    empty cohort has nothing to name.

    `copy_gaps` is `reflection_archive.copy_gaps` over the reflection directory:
    a report naming an archive copy the directory lacks is a lost cycle (#1227).
    None means not measured, and the section says that too.

    `missing_health_reports` is `reflection_archive.missing_health_reports` over the
    same directory (#4180): ISO dates of the previous `REPORT_CYCLE_LOOKBACK_DAYS` UTC
    days holding no `knowledge-health-<date>.md`. It is the question `copy_gaps`
    structurally cannot ask — that check walks the reports that EXIST, so a night on
    which the job never ran names no copy and cannot be a gap, which is how
    `knowledge-health-2026-11-16.md` came to print `no cycle is missing a copy` over
    three absent nights. The report's own UTC day is never in the window, because
    `main()` renders this section before writing this file. A `None` here means the
    caller never measured, and the row is then omitted entirely rather than printed as
    a zero — the convention `referential_ledger` immediately below uses, which is the
    right one for this row: a render that did not read the directory has no finding to
    report, and printing a clean zero for a check that did not run is the exact failure
    #4180 is about. Like the ledger row below and `index_ghosts` above, it is
    REPORT-ONLY: it is not an input to `_alarms`, because a skipped night is usually a
    fleet-wide scheduler gap this job neither owns nor can remedy.

    `pattern_staleness` is `reflection_archive.pattern_staleness` over the same
    directory (#2413): a §2e pattern file whose newest dated archive copy predates
    the newest `knowledge-write-*` report. It is the answer to the shape `copy_gaps`
    cannot see — a run that skipped the archive step names no copy in its report, so
    no pointer goes missing and the pointer check is silent while the file on disk is
    a cycle behind. Task 39's run of 2026-10-07 did exactly that and reported
    `status: success`. None means not measured.

    `pointer_lag` is `reflection_archive.pointer_mtime_lag` over the same directory
    (#2996): a `*-patterns-latest.md` whose own mtime predates the newest
    `knowledge-write-*` report's day. It is what `pattern_staleness` above structurally
    cannot see, because that check reads name stamps and never stats the pointer —
    #2832 reproduced a bare `cp` of a stem printing `Pattern files behind the newest
    report: 0 — every §2e archive is current.` over a pointer five days stale. None
    means not measured, and the section says that rather than imply currency (#1227).

    `mtime_witness` is `reflection_archive.mtime_witness` over the same directory: how
    many `mtime=` lines the newest completion note carries, against the
    `EXPECTED_MTIME_WITNESSES` §2e prescribes. It is a check on the NOTE, not on the
    corpus — 2026-10-16, -17 and -18 each printed none — so its row is worded as a
    reporting gap and never as lag. None, or a note that could not be read, means not
    measured.

    `trace_coverage` is the `(n, m)` pair from `contradiction_trace_coverage`: how
    many of the m fact records carry a `conflicts_with` resolution trace (#1596).
    It rides in the Hygiene table because it is a corpus measurement with a real
    zero, not a verdict: the row prints `0 of 118,343 fact records` rather than
    disappearing, since the zero is the finding. None means the caller did not
    measure it.
    """
    lines: list[str] = []
    date_str = now.strftime("%Y-%m-%d")

    lines.append(f"# Knowledge Health Report - {date_str}")
    lines.append("")

    # --- Section 1: Summary Stats ---
    total_entities = len(entity_stats)
    total_facts = sum(s["total_facts"] for s in entity_stats.values())
    active_facts = sum(s["active_facts"] for s in entity_stats.values())
    expired_facts = sum(s["expired_facts"] for s in entity_stats.values())
    active_rels = rel_stats["active_count"]
    expired_rels = rel_stats["expired_count"]
    total_rels = active_rels + expired_rels

    lines.append("## Summary Stats")
    lines.append("")
    lines.append(f"| Metric | Count |")
    lines.append(f"|--------|-------|")
    lines.append(f"| Total entities | {total_entities} |")
    lines.append(f"| Total facts | {total_facts} |")
    lines.append(f"| Active facts | {active_facts} |")
    lines.append(f"| Expired facts | {expired_facts} |")
    # Fact-level duplicates, from `facts_idx.text_hash`. Kept apart from the
    # Hygiene section's "Near-duplicate name clusters" line on purpose: that one
    # counts entity-name directories, this one counts rows whose text is the
    # same claim twice. See `fact_duplicate_stats`.
    lines.append(f"| Exact-duplicate fact rows (facts_idx.text_hash) | "
                 f"{_fact_duplicate_cell(fact_dups or {'unavailable': True, 'reason': 'not computed'})} |")
    lines.append(f"| Total relationships | {total_rels} |")
    lines.append(f"| Active relationships | {active_rels} |")
    lines.append(f"| Expired relationships | {expired_rels} |")
    lines.append("")

    # --- Section 2: God Entities ---
    god_entities = [
        (name, s)
        for name, s in entity_stats.items()
        if s["total_facts"] > GOD_ENTITY_THRESHOLD
    ]
    god_entities.sort(key=lambda x: x[1]["total_facts"], reverse=True)

    lines.append("## God Entities")
    lines.append("")
    lines.append(f"Entities with >{GOD_ENTITY_THRESHOLD} facts. May need splitting or are heavily documented.")
    lines.append("")

    if god_entities:
        lines.append(f"| Entity | Fact Count | Categories |  <!-- top {SECTION_ROW_CAP} -->")
        lines.append("|--------|-----------|------------|")
        for name, s in god_entities[:SECTION_ROW_CAP]:
            cats = ", ".join(s["categories"])
            lines.append(f"| {name} | {s['total_facts']} | {cats} |")
        if len(god_entities) > SECTION_ROW_CAP:
            lines.append(f"| … | *{len(god_entities) - SECTION_ROW_CAP} more* | |")
    else:
        lines.append("*No god entities found.*")
    lines.append("")

    # --- Section 3: Thin Entities ---
    edge_counts = rel_stats["entity_edge_counts"]
    thin_entities = [
        (name, s)
        for name, s in entity_stats.items()
        if s["active_facts"] < THIN_ENTITY_MAX_FACTS
        and edge_counts.get(name, 0) == 0
    ]
    # Not `key=active_facts`: that key was a total tie across every thin entity,
    # which left the section ordered by entity name and rendered the same 20
    # ASCII-first names — all of them `#NNN` backlog ids — every single night
    # (#954). See `thin_entity_rank` for what the tie now breaks on.
    thin_entities.sort(key=thin_entity_rank)

    lines.append("## Thin Entities")
    lines.append("")
    lines.append(f"Entities with <{THIN_ENTITY_MAX_FACTS} active facts and 0 active relationships. Knowledge gaps.")
    lines.append("")

    if thin_entities:
        lines.append(f"**{len(thin_entities):,}** in total; the {min(SECTION_ROW_CAP, len(thin_entities))} thinnest:")
        lines.append("")
        lines.append("| Entity | Active Facts |")
        lines.append("|--------|-------------|")
        for name, s in thin_entities[:SECTION_ROW_CAP]:
            lines.append(f"| {name} | {s['active_facts']} |")
        if len(thin_entities) > SECTION_ROW_CAP:
            lines.append(f"| … | *{len(thin_entities) - SECTION_ROW_CAP:,} more* |")
    else:
        lines.append("*No thin entities found.*")
    lines.append("")

    # --- Section 4: Orphan Entities ---
    entities_in_graph = rel_stats["entities_in_graph"]
    orphan_entities = [
        (name, s)
        for name, s in entity_stats.items()
        if name not in entities_in_graph
        and s["total_facts"] > 0
    ]
    orphan_entities.sort(key=lambda x: x[1]["total_facts"], reverse=True)

    lines.append("## Orphan Entities")
    lines.append("")
    lines.append("Entities with facts but zero relationships. Candidates for relationship wiring.")
    lines.append("")

    if orphan_entities:
        lines.append(f"**{len(orphan_entities):,}** in total; the {min(SECTION_ROW_CAP, len(orphan_entities))} largest:")
        lines.append("")
        lines.append("| Entity | Fact Count |")
        lines.append("|--------|-----------|")
        for name, s in orphan_entities[:SECTION_ROW_CAP]:
            lines.append(f"| {name} | {s['total_facts']} |")
        if len(orphan_entities) > SECTION_ROW_CAP:
            lines.append(f"| … | *{len(orphan_entities) - SECTION_ROW_CAP:,} more* |")
    else:
        lines.append("*No orphan entities found.*")
    lines.append("")

    # --- Section 5: Relationship Type Distribution ---
    type_dist = rel_stats["type_distribution"]

    lines.append("## Relationship Type Distribution")
    lines.append("")
    # The one input the line still takes comes from data the report can already read:
    # the previous night's share, from the kg_health snapshot series, DAY-aligned. The
    # floor's other input since #1820 is `EDGE_TYPES`, imported from the store itself.
    lines.append(edge_type_cardinality(type_dist,
                                       previous=previous_dated_share(now)))
    lines.append("")

    if type_dist:
        lines.append("| Type | Count |")
        lines.append("|------|-------|")
        for edge_type, count in sorted(type_dist.items(), key=lambda x: x[1], reverse=True):
            lines.append(f"| {edge_type} | {count} |")
    else:
        lines.append("*No relationships found.*")
    lines.append("")

    # --- Section 6: Stale Facts ---
    lines.append("## Stale Facts")
    lines.append("")
    # The header IS the label on the headline number, so it names which of the two ages it
    # is and which one beside it is the rot signal (#2475 clause 3). Before the split this
    # line described the rule and nothing else, and the total under it — 24,234, +13.5% in
    # four days — was read as a standing instruction to review 24k facts when every row in
    # it had been recorded inside the window. Stating the semantics was not enough; the
    # number needs its axis named where a skimmer reads.
    lines.append(f"Active facts whose oldest usable date — `created_at` or `event_date`, "
                 f"re-based by `valid_at` — is older than {STALE_DAYS_THRESHOLD} days.")
    lines.append("")
    lines.append(f"**{STALE_CLAIM_AGE_LABEL}** (the total below) and **{STALE_RECORD_AGE_LABEL}** "
                 f"(the count beside it) are two different ages of the same rows: the first is "
                 "how old the fact's CONTENT is, so a fact written last week about a two-year-old "
                 "video lands stale and this total moves with feed volume; the second is how old "
                 "the RECORD is, aged from its own `created_at` alone, and it is the rot signal — "
                 "this is the only number here that says knowledge is going stale.")
    lines.append("")
    # Always printed, including at a zero total: a line that vanishes with the stale count
    # cannot distinguish "no stale facts" from "no split shipped", and 0 rot is exactly the
    # reading worth having when the total is large.
    lines.append(_stale_age_split_line(stale_facts, stamp_cohort))
    lines.append("")

    # The stamp cohort first, because it is the reason the two numbers under it are not
    # the whole store (#2179). Printed above the unevaluable line, which now counts these
    # facts too, so the reader sees which part of that n is a rebuild's date.
    if stamp_cohort and stamp_cohort["cohort"]:
        cohort_pct = (round(100.0 * stamp_cohort["cohort"] / stamp_cohort["active_total"], 1)
                      if stamp_cohort["active_total"] else 100.0)
        lines.append(
            f"STALE_STAMP_COHORT: {stamp_cohort['cohort']:,} facts ({cohort_pct}% of "
            f"{stamp_cohort['active_total']:,} active) carry no date but "
            f"`created_at: {stamp_cohort['date']}`, a calendar date "
            f"{stamp_cohort['date_records']:,} of them share — a re-derivation stamp, "
            "not a recording date. Undated, not fresh: counted in the unevaluable line "
            f"below, and every one crosses the {STALE_DAYS_THRESHOLD}-day threshold on "
            f"{stamp_cohort['flip_date']}. Those rows reach neither this section's stale "
            "total nor its rot figure while the cohort gate holds — counted unevaluable "
            "by design, not a count due that night; the stamp-carriers that DO arrive "
            f"that night are the ones that also hold an `event_date`.{_stamp_rot_span(stamp_cohort)}")
        lines.append("")

    # The clean verdict is earned only when both numbers are zero. An unmeasured
    # or undatable share is a finding in its own right, not a pass (#841).
    if stale_unevaluable is None:
        lines.append("STALE_UNEVALUABLE: coverage not measured, so no clean verdict is available "
                     "from this section.")
        lines.append("")
    else:
        n_unevaluable, n_active = stale_unevaluable
        if n_unevaluable:
            pct = round(100.0 * n_unevaluable / n_active, 1) if n_active else 100.0
            lines.append(f"STALE_UNEVALUABLE: {n_unevaluable:,} of {n_active:,} facts carry no usable "
                         f"date ({pct}%). These are unmeasured, not fresh.")
            lines.append("")

    if stale_facts:
        stale_sorted = sorted(stale_facts, key=lambda x: x["age_days"], reverse=True)
        within = [sf for sf in stale_sorted if sf["age_days"] <= REVIEWABLE_AGE_DAYS]
        over_band = len(stale_sorted) - len(within)
        # Total and median on one line: 15,948 alone reads as a mountain, and 15,948
        # with a median of 148 days says one dense band just past the threshold
        # (#1543). The `g` format prints a whole-day median as 148, not 148.0.
        lines.append(f"**{len(stale_sorted):,}** in total; median **"
                     f"{statistics.median([sf['age_days'] for sf in stale_sorted]):g} "
                     f"days** old.")
        lines.append(_stale_band_line(stale_sorted))
        if within:
            lines.append(f"the {min(SECTION_ROW_CAP, len(within))} oldest within "
                         f"{REVIEWABLE_AGE_DAYS:,} days — {len(within):,} of "
                         f"{len(stale_sorted):,} are reviewable; the {over_band:,} older "
                         f"than that are counted in the bands above, not listed:")
            listed = within[:SECTION_ROW_CAP]
        else:
            # An empty table one line after a five-figure count would read as "nothing
            # stale", so the oldest rows still print with the reason said out loud.
            lines.append(f"none of the {len(stale_sorted):,} is within the "
                         f"{REVIEWABLE_AGE_DAYS:,}-day reviewable band, so the "
                         f"{min(SECTION_ROW_CAP, len(stale_sorted))} oldest overall are "
                         f"listed below — every one is historical rather than a review "
                         f"candidate.")
            listed = stale_sorted[:SECTION_ROW_CAP]
        lines.append("")
        lines.append("| Entity | Category | Fact Preview | Age (days) |")
        lines.append("|--------|----------|-------------|-----------|")
        for sf in listed:
            # Escape pipe characters in preview text
            preview = sf["preview"].replace("|", "\\|")
            lines.append(f"| {sf['entity']} | {sf['category']} | {preview} | {sf['age_days']} |")
        if len(stale_sorted) > SECTION_ROW_CAP:
            lines.append(f"| … | | *{len(stale_sorted) - SECTION_ROW_CAP:,} more* | |")
    elif (stale_unevaluable is not None and stale_unevaluable[0] == 0
          and not (stamp_cohort and stamp_cohort["cohort"])):
        # Reached only with no stale facts AND nothing left unevaluable: every
        # active fact was aged and none crossed the threshold. That is the whole
        # of what this verdict is allowed to claim. The cohort is tested here as
        # well as through `stale_unevaluable`, which already counts it (#2179), so a
        # caller that measured the cohort but passed a dateless-only coverage pair —
        # or no pair at all, which takes the branch above — still cannot call a store
        # whose dates are all one rebuild stamp clean.
        lines.append("*No stale facts found.*")
    lines.append("")

    # --- Section 7: Suggested Research Questions ---
    # --- Hygiene ---
    if hygiene:
        lines.append("## Hygiene")
        lines.append("")
        lines.append("| Metric | Count |")
        lines.append("|--------|-------|")
        lines.append(f"| Contaminated entity dirs (facts tagged with another entity) | {hygiene['contaminated_dirs']} |")
        lines.append(f"| Foreign facts | {hygiene['foreign_facts']} |")
        # Untagged sits under the two contamination rows it is NOT, and is printed
        # even at zero: a row that appears only when non-zero is how this defect
        # stayed invisible — the table had no place for a number the check could
        # not produce (#2474). `.get` because a hand-built hygiene dict (the
        # stale-facts and duplicate-id tests) must read as unmeasured, not as 0.
        lines.append(f"| Untagged fact records (`entity:` blank or absent) | "
                     f"{_untagged_cell(hygiene.get('untagged'))} |")
        lines.append(f"| Near-duplicate name clusters | {hygiene['near_dup_clusters']} ({hygiene['near_dup_dirs']} dirs; {hygiene['near_dup_tiers']}) |")
        # kg_hygiene's own phrase, reference and all. The row this replaces said
        # "born in the last 7 days | 51 of 12027 new dirs", where 12,027 was the
        # entire store and the window covered it because a rebuild had re-dated
        # every file (#1535). `.get` because a caller that hand-builds a hygiene
        # dict (the stale-facts tests do) must not turn a missing reference into
        # a bare number.
        lines.append(f"| Near-duplicate dirs coined since the baseline | {hygiene.get('regrowth_line') or 'not measured: no baseline was named'} |")
        # The old label named the two columns the share was computed from rather
        # than the property anyone is asking about: a row is attributable if it
        # names a document OR the session that wrote it, and the cell now carries
        # that integer count beside the share (#5281).
        lines.append(f"| Provenance coverage (attributed to a document or a session) | {_provenance_cell(hygiene.get('provenance'))} |")
        # Printed on EVERY run, zero included, and never as a bare `0` when the store
        # could not be read. Both populations share one row because they are one
        # question — does the index claim more than the tree holds — and their counts
        # are never netted, because a missing file and a missing directory are
        # different faults (#3849).
        lines.append(f"| Index rows with no file or directory on the tree | {_index_ghost_cell(index_ghosts)} |")
        dup_cell = ("not measured" if duplicate_id_files is None
                    else str(duplicate_id_files))
        lines.append(f"| Files with duplicate fact IDs | {dup_cell} |")
        # The count of resolved contradictions the corpus actually holds. Kept in
        # this table rather than Summary Stats because it belongs beside the other
        # two corpus-wide fact counts, and because Summary Stats is read as the
        # store's size while this is read as its activity (#1596). It is the number
        # `fact_resolve_apply`'s `traces_written` reports per call and nobody
        # totalled: 0 on the live corpus as of 2026-09-28, and a rising line is the
        # first evidence that the resolve path is being used at all.
        lines.append(f"| Fact records carrying a `conflicts_with` resolution trace | "
                     f"{_trace_coverage_cell(trace_coverage)} |")
        # The queue that no job can drain, on the table a person already reads.
        # Both members that write merge proposals write them for a human and
        # apply nothing, and the count lived only in a per-run record under
        # `autonomy-runs/` that no process reads — so 23 clusters sat unmentioned
        # while the mechanical tiers ran down to single digits. Printed at zero,
        # printed with no data, and never fed to `_alarms`: the queue being
        # non-empty is the designed state, the un-reported growth is the defect
        # (#3407).
        lines.append(f"| Merge proposals left for a human "
                     f"(`SUFFIX_SAFE` approved but never applied; #67 `merge`) | "
                     f"{_merge_queue_cell(hygiene.get('merge_queue'))} |")
        lines.append("")
        if hygiene["contaminated"]:
            lines.append("**Contamination must be 0.** A rise means an entity merge fused two different things; "
                         "revert it with `scripts/memory/revert-suffix-merges.py`. Worst offenders:")
            lines.append("")
            for name, tag, n in sorted(hygiene["contaminated"], key=lambda x: -x[2])[:10]:
                lines.append(f"- `{name}` holds {n} fact(s) tagged `{tag}`")
            lines.append("")
        if hygiene["regrown"]:
            lines.append("Recent near-duplicates (extraction coined a name next to an existing one):")
            lines.append("")
            for n, o, tier in hygiene["regrown"][:10]:
                lines.append(f"- `{n}` next to `{o}` ({tier})")
            lines.append("")

    # --- Reflection retention ---
    # The one automated check that a nightly `-latest` overwrite kept its dated
    # copy; before it, a lost cycle surfaced only to a human's `grep -c` (#436).
    lines.append("## Reflection Retention")
    lines.append("")
    if copy_gaps is None:
        lines.append("*Not measured: the reflection directory was not checked for missing archive copies.*")
    elif not copy_gaps:
        lines.append("Reports naming an archive copy that is missing: 0 — no cycle is missing a copy.")
    else:
        lines.append(f"Reports naming an archive copy that is missing: {len(copy_gaps)}")
        lines.append("")
        lines.append("| Report | Missing copy |")
        lines.append("|--------|--------------|")
        for gap in copy_gaps[:SECTION_ROW_CAP]:
            lines.append(f"| `{gap.report.name}` | `{gap.copy}` |")
        if len(copy_gaps) > SECTION_ROW_CAP:
            lines.append(f"| … | *{len(copy_gaps) - SECTION_ROW_CAP:,} more* |")

    # Expected-vs-present cycles (#4180), beside the pointer check rather than in a
    # section of its own: the two answer different questions about the same directory,
    # and a reader who has to leave the section to learn that three nights produced
    # nothing is a reader who will not leave it. `copy_gaps` above cannot say this at
    # all — it walks the reports that EXIST, so a night that never ran names no copy
    # and cannot be a gap. REPORT-ONLY by ruling: not an input to `_alarms`, and not
    # able to move the exit code, because a skipped night is usually somebody else's
    # outage — nothing on this box dispatched at all on 2026-11-14, and 2026-11-10's
    # gap was a person-set queue hold. The window excludes the day this report is
    # written on, which is the difference between a useful row and one that names
    # itself as missing on every first run of a UTC day.
    window_days = REPORT_CYCLE_LOOKBACK_DAYS
    if missing_health_reports is not None:
        lines.append("")
        if missing_health_reports:
            lines.append("- Knowledge-health reports expected and absent in the previous "
                         f"{window_days} UTC days: {', '.join(missing_health_reports)}")
        else:
            lines.append("- Knowledge-health reports expected and absent in the previous "
                         f"{window_days} UTC days: 0 — every expected nightly cycle has "
                         f"its report.")
    lines.append("")

    # The same retention question, asked of the directory rather than of the
    # report's own pointer (#2413). A run that skipped §2e's `cp` names no copy, so
    # the rows above are empty and the pattern file is still a cycle behind.
    lines.append("### §2e pattern files behind the newest report")
    lines.append("")
    if pattern_staleness is None:
        lines.append("*Not measured: the pattern files were not checked for a stale archive.*")
    elif getattr(pattern_staleness, "reason", ""):
        # An empty list here would print "0 — every §2e archive is current", which is a
        # claim about the corpus the check never got to make (#3596).
        lines.append(f"*Not measured: {pattern_staleness.reason} — so no note on disk sets "
                     "the day the pattern archives are compared against.*")
    elif not pattern_staleness:
        lines.append("Pattern files behind the newest report: 0 — every §2e archive is current.")
    else:
        lines.append(f"Pattern files behind the newest report: {len(pattern_staleness)}")
        lines.append("")
        lines.append("| Pattern file | Newest dated copy | Newest report |")
        lines.append("|--------------|-------------------|---------------|")
        for stale in pattern_staleness[:SECTION_ROW_CAP]:
            lines.append(f"| `{stale.stem}.md` | `{stale.newest_copy or 'none on disk'}` "
                         f"| `{stale.report}` |")
        if len(pattern_staleness) > SECTION_ROW_CAP:
            lines.append(f"| … | *{len(pattern_staleness) - SECTION_ROW_CAP:,} more* |")
    lines.append("")

    # The section's own zero above is computed from names, and a name is not a write:
    # #2832 reproduced a bare `cp` of a stem clearing it while the pointer held an
    # earlier cycle's bytes. This is the same retention question asked of the
    # filesystem, which is the only witness that survives a copy.
    if pointer_lag is None:
        lines.append("*Not measured: the pattern pointers were not stat'ed, so nothing "
                     "here says whether they were advanced.*")
    elif getattr(pointer_lag, "reason", ""):
        lines.append(f"*Not measured: {pointer_lag.reason} — so no note on disk sets the day "
                     "the pattern pointers are compared against.*")
    elif not pointer_lag:
        # The two zeros are different claims. "No lag" is not "nothing is behind": a
        # retired pointer IS behind, and printing "every pointer in the directory is
        # current" above a file dated 2026-10-13 is the false sentence #3636 exists to
        # stop, so the qualifying clause is only earned when there is none.
        #
        # A third state voids the sentence outright. Zero lag over a symlinked pointer is
        # not "no lag" at all — the count is empty because the one line that could see the
        # file refused to read a date belonging to something else, which is exactly what
        # happened to both governed pointers from 2026-10-28 08:09 UTC until the 2026-10-31
        # hand repair (#3626). So when any pointer has a type finding, this row says the
        # measurement was not taken rather than claiming the corpus is current.
        if _non_regular_of(pointer_lag):
            lines.append("Pattern pointers behind their newest report (by mtime): 0 — NOT "
                         "measured for every pointer: the type findings below name entries "
                         "whose date a link would have answered for them.")
        elif _retired_of(pointer_lag):
            lines.append("Pattern pointers behind their newest report (by mtime): 0 — every "
                         "pointer whose stem is still producing was written on or after the "
                         "newest completion note's day.")
        else:
            lines.append("Pattern pointers behind their newest report (by mtime): 0 — every "
                         "`*-patterns-latest.md` in the directory was written on or after "
                         "the newest completion note's day.")
    else:
        lines.append(f"Pattern pointers behind their newest report (by mtime): "
                     f"{len(pointer_lag)}")
        lines.append("")
        lines.append("| Pattern pointer | Pointer mtime (UTC) | Newest report day |")
        lines.append("|-----------------|---------------------|-------------------|")
        for lag in pointer_lag[:SECTION_ROW_CAP]:
            lines.append(f"| `{lag.stem}.md` | `{lag.mtime_date}` | `{lag.report_day}` |")
        if len(pointer_lag) > SECTION_ROW_CAP:
            lines.append(f"| … | *{len(pointer_lag) - SECTION_ROW_CAP:,} more* |")
        lines.append("")
        lines.append("*A dated copy's name can be current while the pointer behind it is "
                     "not: `pattern_staleness` above reads name stamps and never stats "
                     "the pointer (#2832).*")
    # Retired pointers print below the count, never inside it. A pointer whose stem has
    # written no dated archive copy for `RETIRED_COPY_WINDOW_DAYS` days is the residue of a
    # rename, not a cycle that failed to archive — the distinction #3636 established after
    # this section's ONLY finding on the live tree was `tool-failure-patterns-latest`, a
    # name no producer owns since the cycle moved to `tool-patterns-latest.md`. Counting it
    # as lag trained the reader past the row that can carry a real failure; hiding it
    # outright would be the other wrong answer, because the file is still on disk and the
    # day it stopped is what lets a human retire it.
    retired = _retired_of(pointer_lag)
    if retired:
        lines.append("")
        lines.append(f"Retired pattern pointers, not counted above: {len(retired)} — each "
                     f"wrote no dated archive copy within {RETIRED_COPY_WINDOW_DAYS} days "
                     "of the newest report, so its stem has stopped producing")
        for rp in retired[:SECTION_ROW_CAP]:
            lines.append(f"- `{rp.stem}.md` — pointer stopped at `{rp.mtime_date}`, last "
                         f"dated copy: {rp.newest_copy or 'none at all'}")
    # A pointer that is not a regular file prints below the count too, never inside it: it
    # is not lag and it has no `mtime_date` for the table. It is also the only finding in
    # this section that neither check above can produce, because both read a date and the
    # date behind a link belongs to the file the link names — which is why this row printed
    # zero over two symlinked governed pointers for three days (#3626). The finding names
    # the defect; repairing it is `cp -L --remove-destination <dated copy> <pointer>`, the
    # §2e prose's own instruction, and this report never moves a file.
    non_regular = _non_regular_of(pointer_lag)
    if non_regular:
        lines.append("")
        lines.append(f"Pattern pointers that are NOT regular files: {len(non_regular)} — an "
                     "entry with a pointer's name whose type `stat()` follows, so no date "
                     "read anywhere in this directory describes the pointer itself")
        for nr in non_regular[:SECTION_ROW_CAP]:
            lines.append(f"- `{nr.name}` is a {nr.kind}"
                         + (f", pointing at `{nr.target}`" if nr.target else ""))
        if len(non_regular) > SECTION_ROW_CAP:
            lines.append(f"- … *{len(non_regular) - SECTION_ROW_CAP:,} more*")
        lines.append("")
        lines.append("*A symlinked pointer is the §2e archive-eating shape: the cycle's "
                     "`Write` travels through the link into the dated copy meant to "
                     "preserve the previous night, and the link is left standing (#3626).*")
    lines.append("")

    # Separate from the row above on purpose. Pointer mtimes measure the corpus; this
    # counts how loudly the cycle that changed them said so in its own note. Three
    # consecutive post-§2e-fix cycles (2026-10-16, -17, -18) printed none of the lines
    # while their pointers were being written, which is a hole in the report and not a
    # finding about the corpus — so it must never read as lag.
    lines.append("### §2e `mtime=` witness in the newest completion note")
    lines.append("")
    if mtime_witness is None or mtime_witness.note is None:
        lines.append("*Not measured: no dated completion note was readable (one that "
                     "clears 512 bytes with a `status:` other than `in-progress` counts "
                     "as readable), so whether its §2e lines were written is unknown.*")
    else:
        lines.append(f"`mtime=` witness lines in `{mtime_witness.note}`: "
                     f"{mtime_witness.count} of {EXPECTED_MTIME_WITNESSES} expected"
                     + ("" if mtime_witness.count >= EXPECTED_MTIME_WITNESSES else
                        " — a REPORTING GAP in the completion note, NOT a lag in the "
                        "pattern corpus: the pointer mtimes above are the measurement "
                        "of that."))
    lines.append("")

    # #94's referential-integrity ledger, read here at generate time so the numbers in
    # the dated file are the ones on disk this morning rather than a transcription that
    # can age (#2821).
    lines.extend(_referential_integrity_lines(read_referential_ledger(referential_ledger)))

    lines.append("## Suggested Research Questions")
    lines.append("")

    if not thin_entities:
        lines.append("*No thin entities to generate questions for.*")
    else:
        usable = [(name, s) for name, s in thin_entities
                  if not is_extraction_artifact_name(name)]
        artifact_count = len(thin_entities) - len(usable)
        if len(usable) < MIN_USABLE_RESEARCH_QUESTIONS:
            # A missing usable input is a finding, not a pass — the same rule the
            # stale section applies to an undatable store (#906 clause 11). Printing
            # the survivors anyway would hand `research-queue-generator` a section
            # that reads as a ranking and is not one.
            lines.append(f"RESEARCH_QUESTIONS_UNEVALUABLE: {artifact_count} of "
                         f"{len(thin_entities)} thin entities carry an artifact-shaped name")
            lines.append("")
            lines.append(f"*Only {len(usable)} of {len(thin_entities):,} thin entities carry a name "
                         f"that survives the artifact filter, below the "
                         f"{MIN_USABLE_RESEARCH_QUESTIONS} needed to call this a ranking. The "
                         f"population is still listed in full above, and the minting that "
                         f"produced these names is owned by #743.*")
        else:
            for name, s in usable[:RESEARCH_QUESTION_COUNT]:
                lines.append(f"- What does **{name}** relate to?")
                lines.append(f"- Is **{name}** still relevant?")
    lines.append("")

    # Footer
    lines.append("---")
    lines.append(f"*Generated at {now.isoformat()} by knowledge-health-report.py*")
    lines.append("")

    return "\n".join(lines)


# A monitor that reports success when it cannot see the thing it monitors is
# worse than no monitor. These are the states that mean "stop and look".
EXIT_OK = 0
EXIT_ALARM = 2

#: Marker line naming this script's real exit code, printed just before exit.
#:
#: A scheduled run's exit code died inside the agent turn's Bash call: task 60
#: has raised this alarm every night since 2026-10-10 and `workers.db` recorded
#: `status: success` beside every one of them, because the runner records the
#: TURN's outcome, and the pipe the skill's own invocation uses
#: (`... 2>&1 | tail -80; echo EXIT=$?`) hands the shell exit code 0 even when
#: this script returned 2 (#2619). The line is therefore the machine-readable
#: half of the alarm: `app/autonomy.py` scans every tool result in the turn for
#: it and records the pair in that run's `meta_json.script_alarm`, which is what
#: `/api/autonomy/health` (`script_alarm_runs`) and the queue-health watchdog
#: read. It goes to BOTH stdout and stderr — emitted last, so any `tail` worth
#: reading keeps it, and `2>&1` merges it — and it changes nothing about the
#: exit code: `EXIT_ALARM = 2` still leaves the process, still pinned by
#: `tests/test_knowledge_health_stale_facts.py`.
EXIT_SENTINEL_PREFIX = "LLOYD_SCRIPT_EXIT: "


def emit_exit_sentinel(script: str, code: int) -> None:
    """Print the exit-code marker line on both streams. See EXIT_SENTINEL_PREFIX."""
    line = f"{EXIT_SENTINEL_PREFIX}{script} exit={code}"
    print(line)
    print(line, file=sys.stderr)


def _parse_edge_ts(value) -> datetime | None:
    """A `created_at` string as a UTC datetime, or None when it cannot be stated.

    The store writes `2026-09-26T05:11:43Z`; the snapshots write
    `2026-09-28T11:33:56.877016+00:00`, and a snapshot name carries no offset at all.
    A value that parses to None is treated as UNKNOWABLE rather than as epoch-zero:
    an unparseable first-seen must not silently buy a grace, and must not silently
    lose one either — it is reported as no history, which is a different claim.
    """
    if not value:
        return None
    text = str(value).strip().replace(" ", "T")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        out = datetime.fromisoformat(text)
    except ValueError:
        return None
    if out.tzinfo is None:
        out = out.replace(tzinfo=timezone.utc)
    return out


def previous_dated_share(now: datetime | None = None,
                         metrics_dir: Path | None = None) -> dict | None:
    """The last night's dominant-type share, DAY-aligned AND PHASE-aligned, or None.

    `{"date": "2026-09-27", "share": 0.698}` for the most recent snapshot whose
    UTC date is strictly before `now`'s date, and within that date the snapshot whose
    TIME OF DAY is nearest `now`'s — #2760. A tie in that distance takes the EARLIER
    snapshot, so the pick never depends on which file the glob happened to yield last.

    Phase-aligned is as much a detail as day-aligned was. #74
    (`kg-mention-classifier`) retires `mentions` edges every night in the EVENING UTC
    window while #60 measures at ~11:00Z on the refilled rising leg, so the share is a
    24-hour sawtooth whose intra-day spread measured 0.35-2.64 pp over 2026-10-08 to
    10-15. Taking the date's LAST snapshot — what this function did until #2760, via a
    plain max on `(day, stamp)` — therefore always compared this cycle's peak with the
    previous cycle's trough and reported "rising" every night whatever the store did:
    six consecutive FAILs (2026-10-10 to 10-15) while the level fell 34.2% to 31.8%.
    The two halves are not interchangeable. The tolerance ALONE would not have stopped
    it — 2026-10-15's rise over the trough was +0.62 pp, above 0.5 — whereas
    phase-alignment alone leaves one FAIL (10-11, +2.64 pp, a real rise) and passes
    10-12 to 10-15 (33.08 → 31.93 → 31.85 → 31.69). The tolerance is the second line of
    defence for the thin days, where nearest-neighbour is hours from the run instant and
    a phase gap of the store's own could otherwise be read as a rise again.

    Day-aligned is not a detail either. `kg_health` runs 3-5 times a day, and `mentions`
    grew between CONSECUTIVE snapshots in every hour measured on 2026-09-27 (+149,
    +152, +152, +84, +68): a snapshot-to-snapshot trend would report "rising" on
    every single nightly run and FAIL nightly for the same reason the old 50% limit
    did. Comparing only across a date boundary asks the question the ruling is about
    — did the share come down overnight, against #74's ~2.5k-a-night retype. The most
    recent PRIOR DAY still wins outright however well the phase of an older night
    matches: "the previous night" is a night first and a phase second.

    A thin day is possible — 2026-10-10 holds two snapshots (earliest 15:50Z) and
    10-15 three (latest 08:40Z) — so nearest-neighbour is deliberately a fallback that
    can land hours from the run instant rather than a window that returns nothing.

    Returns None when no snapshot in `EDGE_TYPE_SHARE_HISTORY_NIGHTS` carries a
    readable date and `edges.by_type`, and the caller says so on the line rather
    than defaulting the missing comparison to "not rising".
    """
    moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    root = metrics_dir or EDGE_TYPE_METRICS_DIR
    if not root.exists():
        return None
    today = moment.date()
    floor_date = today - timedelta(days=EDGE_TYPE_SHARE_HISTORY_NIGHTS)
    run_minute = moment.hour * 60 + moment.minute
    best: "tuple | None" = None
    for path in sorted(root.glob("kg-health-*.json")):
        try:
            snap = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        stamp = _parse_edge_ts(snap.get("captured_at")) or _parse_edge_ts(
            path.stem.replace("kg-health-", ""))
        if stamp is None:
            continue
        stamp = stamp.astimezone(timezone.utc)
        by_type = ((snap.get("edges") or {}).get("by_type") or {})
        total = sum(int(v) for v in by_type.values())
        if not total:
            continue
        day = stamp.date()
        if day >= today or day < floor_date:
            continue
        share = max(int(v) for v in by_type.values()) / total
        gap = abs((stamp.hour * 60 + stamp.minute) - run_minute)
        # Ranking keys, not printed spellings: the same instant arrives both as
        # `+00:00` and as a `...Z` filename stem, so the stamp is ranked as an instant
        # (`timestamp()` of the UTC-normalised datetime) exactly as #1658 clause 3
        # settled. #2760's order on top of it: the NIGHT first (the most recent prior
        # day wins outright), the phase gap second, and on an equal gap the EARLIER
        # snapshot wins via the negated stamp, so the pick cannot depend on which file
        # the glob yielded first.
        key = (day, -gap, -stamp.timestamp())
        if best is None or key > best[0]:
            best = (key, {"date": day.isoformat(), "share": share})
    return best[1] if best else None


def edge_type_cardinality(type_dist: dict[str, int], *,
                          previous: dict | None = None) -> str:
    """The `Edge-type cardinality: PASS|FAIL` verdict line (#546, #1658, #1820).

    Report output only, never an alarm: the store as measured holds a dominant
    type and one-off types on most nights, and alarming on that pages about the
    graph's shape rather than about the store being broken. The two conditions are
    attributed separately on the FAIL line so a reader sees which one drifted.

    Conditions, each stated as a fact about the graph that can be checked:

    * VOCABULARY decides the verdict on types (#1820, #1931): a name outside
      `EDGE_TYPES` FAILs the line AT ANY COUNT, named with its count. The floor
      chooses only WHICH failing condition names it — under it, #1820's
      `types below the {EDGE_TYPE_MIN_USES}-use floor (…)` (wording byte-identical
      from #1544 on); at or above it, #1931's `types outside the edge-type
      vocabulary (…)`. Before #1931 the count was tested first, so a junk name an
      above-floor count of uses — the shape of a classifier that mints one
      repeatedly — printed PASS (measured 2026-09-30: `ships` at exactly 5 uses);
      the store's own refusal (`agent_mcp/facts.py:1025`) covers `fact_relate`
      only, and the writers that can persist such a name
      (`conversation_relations.py:1119`, `kg_rebuild.py:597`) do not consult it.
    * Membership is judged on `canonical_edge_type(t)`, the store's spelling fold
      matching the one `kg_health.py` applies to its snapshot: this report's
      histogram counts the RAW row type, so without the fold a pre-#1161
      `related-to` — an approved relation's old spelling — would FAIL as
      off-vocabulary, and the check would fire on spelling instead of on names.
    * A name inside `EDGE_TYPES` never contributes to the verdict — `fact_relate`
      refuses anything else, so a canonical singleton is by construction a
      legitimate first use — and every type under the floor, canonical or not, is
      named in the `types under {EDGE_TYPE_MIN_USES} uses:` column as ever.
    * The share condition is a TREND, not a level: FAIL when the leader exceeds
      `EDGE_TYPE_MAX_SHARE`, or when it exceeds the previous night's share by more than
      `EDGE_TYPE_TREND_TOLERANCE` (0.5 pp, #2760). A constant FAIL teaches nothing; a
      level that is falling while the line says FAIL nightly trains the reader to skip
      the section. That is #1658's ruling, and #2760 had to apply it a second time in
      the same clause: #1658 fixed WHICH direction counts (falling is not a failure)
      but left any rise at all failing, and compared against a baseline that was the
      prior day's LAST snapshot — always the post-#74 trough — so the line still FAILed
      six nights running (2026-10-10 to 10-15) while the level fell 34.2% to 31.8%.
      The baseline is now phase-aligned (see `previous_dated_share`) and the rise has to
      clear the tolerance. Neither #1820 nor #1931 changed this half; #2760 did.

    Measured 2026-09-30 over the witness committed as vault
    `backlog/data/kg-health-2026-09-30T222931Z.json`: all 38,551 active edges
    carry names inside `EDGE_TYPES` across 13 types, and the only under-floor
    types are the approved `conflicts_with (1)`, `derived_from (3)` and
    `describes (1)` — the pure vocabulary test moves no live line. `tests/
    test_edge_type_vocabulary.py` asserts the DECLARED vocabularies agree with
    `EDGE_TYPES`, and this line is where the STORED rows are checked against it.
    `EDGE_TYPE_MAX_SHARE` still catches a runaway catch-all at 0.8 on its own, a rise of
    more than 0.5 pp over the matched-phase baseline still FAILs, and the measured
    dominant type, share and active-edge total are printed on every PASS, so the bound
    quoted in the text is the one that can fail the line.
    """
    total = sum(type_dist.values())
    if not total:
        return "Edge-type cardinality: PASS — no active edges"

    # Canonical types are sorted with the rest and named on the line; only a name
    # outside the vocabulary may contribute to the verdict (#1820), and since #1931
    # at ANY count — the floor no longer gates the vocabulary condition, it only
    # chooses which failing condition names an off-vocabulary type. The fold is the
    # store's own (`canonical_edge_type`, as `kg_health.py` does before counting),
    # because this histogram holds raw row spellings: membership is a question about
    # the relation, not about the hyphens.
    under = sorted(t for t, n in type_dist.items() if n < EDGE_TYPE_MIN_USES)
    off_vocab = [t for t in type_dist if canonical_edge_type(t) not in EDGE_TYPES]
    below = sorted(t for t in off_vocab if type_dist[t] < EDGE_TYPE_MIN_USES)
    at_or_above = sorted(t for t in off_vocab if type_dist[t] >= EDGE_TYPE_MIN_USES)

    rare = ", ".join(f"{t} ({type_dist[t]})" for t in under) or "none"
    dominant, top = max(type_dist.items(), key=lambda kv: kv[1])
    share = top / total

    failing = []
    if below:
        failing.append(f"types below the {EDGE_TYPE_MIN_USES}-use floor "
                       f"({', '.join(f'{t} ({type_dist[t]})' for t in below)})")
    if at_or_above:
        failing.append("types outside the edge-type vocabulary "
                       f"({', '.join(f'{t} ({type_dist[t]})' for t in at_or_above)})")

    # The trend bound needs `previous`; without it only the level can fail, and the
    # line says the comparison was not available rather than implying it passed.
    if share > EDGE_TYPE_MAX_SHARE:
        failing.append(f"dominant type share ({dominant} {share:.1%} > "
                       f"{EDGE_TYPE_MAX_SHARE:.0%})")
    elif (previous and
          share - previous["share"] > EDGE_TYPE_TREND_TOLERANCE):
        # More than the tolerance, not merely "higher", since #2760: the baseline
        # `previous_dated_share` returns is now phase-aligned, and even so the cycle's
        # own noise measured 0.35-2.64 pp, so ANY rise was the same permanent-FAIL
        # trigger #1658 removed from the level. The segment keeps the exact wording it
        # printed before — both operands, the date and the baseline share included —
        # because which night was compared is what a reader checks this line against,
        # and `test_both_conditions_are_attributed_together_…` pins that spelling.
        failing.append(f"dominant type share ({dominant} {share:.1%} > previous "
                       f"night {previous['date']} {previous['share']:.1%})")

    verdict = "FAIL" if failing else "PASS"
    limit = f"ceiling {EDGE_TYPE_MAX_SHARE:.0%}"
    if previous:
        limit += f", previous night {previous['date']} {previous['share']:.1%}"
    else:
        limit += ", no previous night's share available"
    return (f"Edge-type cardinality: {verdict} — types under {EDGE_TYPE_MIN_USES} "
            f"uses: {rare}; dominant type {dominant} is {share:.1%} of "
            f"{total:,} active edges ({limit}) — conditions failing: "
            f"{', '.join(failing) or 'none'}\n")


#: Where the degraded-edge floor lives, relative to ``PIPELINE_DIR``. One spelling for
#: the read in `main()` and for the text of the alarm that names it (#3222), so the
#: alarm can never point a reader at a path the report does not actually read.
GRAPH_BASELINE_RELPATH = f"{MEMORY_GRAPH_RELPATH}/graph-baseline.json"


def _alarms(store_stats: dict | None, hygiene: dict, duplicate_id_files: int,
            baseline: int, index_ghosts: dict | None = None) -> list[str]:
    """Conditions that make this run an alarm rather than a report.

    Its five inputs are the whole of what can alarm, and the #4180 absent-night row is
    not one of them: a report-only line stays report-only by not being reachable from
    here, so a night the scheduler skipped cannot page about somebody else's outage.

    Every clause comes back marked `[instant]` (#5181): each of those five inputs is
    read at run time, so one run of this instrument sees the state at one instant, not
    the day. A clause that reads a durable store would be marked `window:<hours>` with
    the hours from `app.autonomy._health_window_fields`, and this file can raise none —
    that is the point of the mark, not an omission.
    """
    out = []
    # The frozen Phase-I manifest is evidence for a future band, not a control verdict.
    # Emit its absence as an informational alarm without changing any floor comparison.
    if phase_i_window_absence():
        out.append(f"{PHASE_I_WINDOW_ABSENT}: frozen Phase-I window missing or invalid; "
                   "no control-band claim")
    if store_stats is None:
        out.append("the knowledge-graph store could not be read")
        # Marked on this exit as well as the last one. This is the clause that fires when
        # the store is unreadable — the loudest thing the report can say — and a mark the
        # happy path alone carried would leave exactly that line free to be read as a
        # day-long verdict. Both exits go through `_marked_instant`, so a clause cannot
        # pick an exit that skips the kind.
        return _marked_instant(out)
    active = store_stats.get("edges_active", 0)
    if baseline > 0 and active < baseline * 0.5:
        out.append(f"active edges {active:,} is below 50% of the baseline {baseline:,}")
    if baseline <= 0 and active > 0:
        # #3222: an absent floor is not a satisfied floor, and until now the two were
        # one code path. `main()` seeds `baseline = 0` and swallows every read failure,
        # so a missing file, an unparseable file and a recorded `active_edges` of 0 all
        # arrive here as `<= 0` — indistinguishable from a comparison that ran and
        # found the store healthy. The rail therefore alarmed on a store losing half
        # its edges while being silent on the one event that removes the rail: a wipe
        # that takes the floor file with it. The class #2968 closed: the sweep's
        # `--apply` and `backup-graph.sh` both stopped failing open on a missing floor.
        # `active > 0` keeps a legitimately empty store silent (it has no edges to
        # compare, and the unreadable store already returned above), and the floor count
        # is quoted so the alarm reports which shape it found rather than asserting one.
        out.append(f"the degraded-edge comparison could not run: no usable floor in "
                   f"{GRAPH_BASELINE_RELPATH} (read as {baseline}) while the store "
                   f"reports {active:,} active edges — the half-the-baseline rail is "
                   f"blind tonight, and the run that removed the floor file would "
                   f"report clean")
    if hygiene.get("contaminated_dirs"):
        out.append(f"{hygiene['contaminated_dirs']} directories hold facts about another entity "
                   f"({hygiene['foreign_facts']} facts) — a merge went wrong")
    # The condition this rail could not express before (#2474): 2,507 blank
    # `entity:` tags and 1,024 missing ones — 3,531 records in 531 dirs, measured
    # 2026-10-09 — sat inside the same walk that printed
    # `contamination 0 dirs hold 0 facts`, because a blank tag
    # is neither "this entity" nor "another entity" and fell out of both sides of
    # the test above. `over_floor` is kg_hygiene's own verdict against
    # UNTAGGED_ALARM_SHARE, so the report never re-derives a threshold.
    u = hygiene.get("untagged") or {}
    if u.get("over_floor") and "facts" in u:
        out.append(f"{u['facts']:,} fact records carry no entity tag — "
                   f"{u['share_pct']}% of {u['records']:,} records parsed, in "
                   f"{u['dirs']} dirs, above the {u['floor_pct']}% floor: the "
                   f"contamination rail cannot see them and neither can a merge audit")
    if duplicate_id_files:
        out.append(f"{duplicate_id_files} fact files carry duplicate fact IDs")
    # The index claiming more than the tree holds, past the floor (#3849). Only the
    # over-floor case alarms: today's 12 and 44 are residue a person has to decide
    # about, and a bell rung nightly over a number nobody can act on is a footnote with
    # noise attached. Each population gets its own line naming WHICH store drifted,
    # because the two have different remedies — an orphaned fact row is a writer or a
    # vanished file, an orphaned entity row is a registration that never landed. An
    # unmeasured population cannot alarm, the same convention that keeps an unreadable
    # store from becoming a `0 edges` verdict above.
    #
    # Only the entity line carries a date, and only the newest one (#3953). The fact
    # side is `facts_idx` rows with no file — rows of an index, which has no registry
    # `created_at` to print — so an age printed there would attribute the age of an
    # entity registration to a vanished `/tmp/blastroute2_u9ny_mb6/A.md`. The newest
    # date is the one that separates the two stories a bare count cannot tell apart: 60
    # ghosts spread over eight weeks is the drip the floor is priced against, 60 dated
    # this week is the leak. A report with the key absent still alarms on the count —
    # an alarm that raises is an alarm that does not fire.
    g = index_ghosts or {}
    if g and not g.get("error"):
        for key, phrase, newest_key in (
                ("facts", "facts_idx rows whose file_path the walk parsed no fact file "
                          "for", None),
                ("entities", "`entities` rows naming no directory under the facts tree",
                             "newest_ghost")):
            n = g.get(key) or 0
            if n > GHOST_INDEX_ROWS_ALARM_FLOOR:
                when = _ghost_date_label(g.get(newest_key)) if newest_key else ""
                out.append(
                    f"{n:,} {phrase}"
                    + (f" (newest registered {when})" if when else "")
                    + f" — above the {GHOST_INDEX_ROWS_ALARM_FLOOR} floor: rows are "
                       f"being orphaned, not left behind once. "
                       f"`entities.register()` never prunes, so only a "
                       f"referentially-checked prune clears them")
    # Every clause leaves this one door carrying its observation kind (#5181). Marked
    # here rather than at the `ALARM:` print so the transport that joins the clauses into
    # the notify body carries the kind too, and marked per clause rather than once for
    # the report: all five inputs are run-time probes — `_kg_store().stats()`, the tree
    # walk under `compute_hygiene`, `count_index_ghosts`, `_duplicate_id_files` and one
    # stored baseline int — so a daily run of this instrument is a ~0.1 %-duty-cycle
    # sample of what it claims about, and the line must say so where a reader weights it.
    return _marked_instant(out)


def _marked_instant(lines: list[str]) -> list[str]:
    """Put the observation kind on every clause, at the one place both exits pass.

    A function rather than a comprehension repeated at each return, because this report
    leaves `_alarms` by two doors and the failure of the repeated version is invisible:
    `app.alarms.kind_of` reads an unmarked line as NO KIND, never as `instant`, so a
    clause that escaped the mark would look like a clause nobody marked rather than like
    the bug it is. #5181's clause is that every clause this instrument can raise carries
    its kind, and `tests/test_knowledge_health_stale_facts.py`
    ::test_every_clause_the_report_can_alarm_on_is_marked_instant walks both doors.
    """
    return [mark_clause(line, INSTANT) for line in lines]


def _duplicate_id_files(entities: dict) -> int:
    """Fact files where one ID names two facts.

    43% of files were in this state on 2026-09-03 because the extractor
    restarted its numbering each run. Anything that addresses a fact by ID
    then acts on whichever it finds first.
    """
    bad = 0
    for files in entities.values():
        for entry in files:
            ids = [f.get("id") for f in entry["facts"] if isinstance(f, dict) and f.get("id")]
            if len(ids) != len(set(ids)):
                bad += 1
    return bad


def main():
    parser = argparse.ArgumentParser(
        description="Generate a Knowledge Health Report from the fact store and relationship graph."
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help=f"Output directory for the report (default: {DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument(
        "--facts-dir",
        type=Path,
        default=FACTS_DIR,
        help=f"Facts directory (default: {FACTS_DIR})",
    )
    parser.add_argument(
        "--referential-ledger",
        type=Path,
        default=REFERENTIAL_LEDGER,
        help="Read #94's referential-integrity ledger from here (default: "
             f"{REFERENTIAL_LEDGER}). Read, never written: this job does not "
             "resolve cites, and a missing ledger prints `ledger absent` rather "
             "than an exit code.",
    )
    parser.add_argument(
        "--merge-queue-dir",
        type=Path,
        default=PIPELINE_DIR / MEMORY_GRAPH_RELPATH,
        help="Read the human-only merge queue (the dated entity-merges plans and "
             f"#67's semantic proposals) from here (default: "
             f"{PIPELINE_DIR / MEMORY_GRAPH_RELPATH}). Read, never written: the "
             "row it produces is a report to a person, and the figures that drive "
             "the merge itself live with the jobs that write them.",
    )
    parser.add_argument(
        "--suffix-packet-dir",
        type=Path,
        default=None,
        help="Where to write the dated SUFFIX_SAFE review packet #4228 builds each run "
             "(default: --output-dir, beside the report whose Hygiene row names it). "
             "The packet is this job's only write besides its own report, and it "
             "contains no merge: the apply stays a person's command.",
    )
    parser.add_argument(
        "--no-alarm-exit", action="store_true",
        help="Always exit 0, even on an alarm condition (for ad-hoc runs)",
    )

    args = parser.parse_args()

    now = datetime.now(timezone.utc)
    date_str = now.strftime("%Y-%m-%d")

    # Load data
    print(f"Loading entities from {args.facts_dir} ...")
    entities = load_entities(args.facts_dir)
    print(f"  Found {len(entities)} entities")

    store_stats = None
    try:
        edges = load_relationships()
        store_stats = _kg_store().stats()
        print(f"  Store: {store_stats}")
    except StoreUnavailable as exc:
        edges = []
        print(f"  STORE UNAVAILABLE: {exc}", file=sys.stderr)
    print(f"  Found {len(edges)} edges")

    # Compute stats
    entity_stats = compute_entity_stats(entities)
    rel_stats = compute_relationship_stats(edges, entities)
    stale_facts = find_stale_facts(entities, now, STALE_DAYS_THRESHOLD)

    # The same walk and the same store, now compared to each other (#3849). Built from
    # the entries `load_entities` already parsed — its own `Path` objects and its own
    # record counts, which are the totals `Total facts` sums — so the row cannot be
    # measuring a different tree from the one the report just described. Read-only: the
    # index and the entity registry are never written here, and expiring what this
    # counts is a decision for a person (27 `edges` rows name a ghost entity on one
    # side, so a delete needs a referential check first).
    index_ghosts = count_index_ghosts(
        {entry["file"]: len(entry["facts"])
         for entries in entities.values() for entry in entries},
        args.facts_dir,
    )
    stale_unevaluable = stale_coverage(entities)
    # Named again for the section's own line: `stale_unevaluable`'s n already carries
    # these facts (#2179), and printing the count that makes up the difference is what
    # keeps the two from being read as two separate losses. Like the two calls above,
    # this walks the parsed dict, not the tree.
    stamp_cohort = stale_stamp_cohort(entities)

    hygiene = compute_hygiene(entities, now, merge_queue_dir=args.merge_queue_dir,
                              suffix_packet_dir=(args.suffix_packet_dir
                                                 or args.output_dir))
    fact_dups = fact_duplicate_stats()
    dup_id_files = _duplicate_id_files(entities)
    # Over the entities already parsed above — no second walk of the tree.
    trace_coverage = contradiction_trace_coverage(entities)
    reflection_dir = DEFAULT_OUTPUT_DIR
    gaps = _copy_gaps(reflection_dir, _reports_in(reflection_dir))
    # The directory listing only — no second read of the report bodies, which the
    # line above already did for the pointer check (#2413).
    stale_patterns = _pattern_staleness(reflection_dir)
    # Two more readings of the same directory listing, both read-only (#2996). The
    # pointer mtimes are what a dated copy's name cannot show — #2832 cleared the check
    # above with a bare `cp` and no pointer write — and the witness count says whether
    # the cycle that did write them said so in its own note.
    pointer_lag = _pointer_mtime_lag(reflection_dir)
    witness = _mtime_witness(reflection_dir)
    # One more reading of the same listing, and the only one that asks a calendar
    # question (#4180): which of the previous UTC days in the window have no report
    # file at all — one `is_file()` stat per day, no file is read. Report-only, so it
    # stops here and in the section: it is deliberately NOT an input to `_alarms`
    # below, and a caller that never measures passes None.
    absent_reports = _missing_health_reports(reflection_dir, now)

    # Generate report
    report = generate_report(entity_stats, rel_stats, edges, stale_facts, now, hygiene,
                             fact_dups=fact_dups, stale_unevaluable=stale_unevaluable,
                             duplicate_id_files=dup_id_files, copy_gaps=gaps,
                             missing_health_reports=absent_reports,
                             trace_coverage=trace_coverage,
                             stamp_cohort=stamp_cohort,
                             pattern_staleness=stale_patterns,
                             pointer_lag=pointer_lag,
                             mtime_witness=witness,
                             referential_ledger=args.referential_ledger,
                             index_ghosts=index_ghosts)

    # Write output
    output_dir = args.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    output_file = output_dir / f"knowledge-health-{date_str}.md"
    output_file.write_text(report, encoding="utf-8")

    print(f"Report written to {output_file}")
    print(f"  Entities: {len(entity_stats)}")
    print(f"  God entities: {sum(1 for s in entity_stats.values() if s['total_facts'] > GOD_ENTITY_THRESHOLD)}")
    print(f"  Thin entities: {sum(1 for name, s in entity_stats.items() if s['active_facts'] < THIN_ENTITY_MAX_FACTS and rel_stats['entity_edge_counts'].get(name, 0) == 0)}")
    print(f"  Orphan entities: {sum(1 for name in entity_stats if name not in rel_stats['entities_in_graph'] and entity_stats[name]['total_facts'] > 0)}")
    # The count above is CLAIM age and moves with ingest; the split under it is what says
    # whether any of it is rot (#2475). Printed on the console too, because a job's stdout is
    # what an operator pastes into a summary — and a number quoted from here with no axis on
    # it is exactly how 24,234 came to read as a review backlog.
    print(f"  Stale facts: {len(stale_facts)}")
    _split = stale_age_split(stale_facts)
    print(f"    of which: {_split[STALE_ARRIVED_KEY]:,} arrived already stale (ingest), "
          f"{_split[STALE_ROTTED_KEY]:,} the record itself is older (rot), "
          f"{_split[STALE_RECORD_UNSEEN_KEY]:,} no parseable created_at")
    # On its own line because the count above is only a verdict on the dated
    # share; this is the share it could not age (#841).
    print(f"  Stale unevaluable: {stale_unevaluable[0]:,} of {stale_unevaluable[1]:,} active facts "
          f"carry no usable date")
    print(f"  Contaminated dirs: {hygiene['contaminated_dirs']} ({hygiene['foreign_facts']} foreign facts)")
    # Its own stdout line for the same reason it has its own table row: 0 in the
    # line above does not mean "nothing misattributed" (#2474).
    print(f"  Untagged fact records: {_untagged_cell(hygiene.get('untagged'))}")
    # On stdout too, because the job log is what an operator reads: the whole
    # point of #3407 is that this number had never been printed anywhere a human
    # looks, only inside a run record under `autonomy-runs/`.
    print(f"  Merge proposals left for a human: "
          f"{_merge_queue_cell(hygiene.get('merge_queue'))}")
    # Not "regrown in 7d": with #1535 the count is a delta against the stored
    # entity-dir baseline, so the stdout line prints kg_hygiene's own phrase,
    # which carries the date that delta runs from.
    print(f"  Near-dup clusters: {hygiene['near_dup_clusters']}; regrowth: "
          f"{hygiene.get('regrowth_line') or 'not measured: no baseline was named'}")
    # On its own line, right under the name-cluster line, because the two are
    # different measurements and the #499 trend is read from this one.
    print(f"  Exact-duplicate fact rows (facts_idx.text_hash): {_fact_duplicate_cell(fact_dups)}")
    print(f"  Files with duplicate fact IDs: {dup_id_files}")
    # The same measurement twice, deliberately: this stdout line and the report's
    # section are the two places a human reads the verdict, and they must not be
    # computed from different inputs — the report's copy takes the previous night's
    # trend, so a bare call here would print a second, laxer verdict on the run.
    stdout_cardinality = edge_type_cardinality(
        rel_stats["type_distribution"],
        previous=previous_dated_share(now))
    print(f"  {stdout_cardinality}")
    print(f"  Reflection copies named but missing: {len(gaps)}")
    pv = hygiene.get("provenance") or {}
    if "both_pct" in pv:
        print(_provenance_cli_line(pv))

    # The bare `except` stays, because the value it defaults to is no longer read as
    # "no opinion": a 0 reaching `_alarms` over a store that reports edges is now the
    # alarm below, so an absent, unparseable or non-positive floor costs the run its
    # clean exit code instead of its silence (#3222). One spelling of the path with the
    # alarm's own text, so the two cannot drift apart.
    if phase_i_window_absence():
        print(f"  {PHASE_I_WINDOW_ABSENT}: frozen Phase-I window missing or invalid; "
              "no control-band claim")

    baseline = 0
    try:
        baseline = int(json.loads(
            (PIPELINE_DIR / GRAPH_BASELINE_RELPATH).read_text())["active_edges"])
    except Exception:
        pass

    alarms = _alarms(store_stats, hygiene, dup_id_files, baseline, index_ghosts)
    rc = EXIT_OK
    if alarms:
        print("\nALARM:", file=sys.stderr)
        for a in alarms:
            print(f"  - {a}", file=sys.stderr)
        _alert(alarms, output_file)
        if not args.no_alarm_exit:
            rc = EXIT_ALARM

    # The daily-note line for the human-only queue: after the alarm block, and
    # outside it (#4228). The merge queue is no input to `_alarms`, so no age can
    # move the exit code, and `--no-alarm-exit` does not silence the line either —
    # that flag is for operators muting noise they can repair, and this is a queue
    # only a person may repair.
    write_suffix_queue_note(hygiene)
    emit_exit_sentinel("knowledge-health-report.py", rc)
    return rc


def _alert(alarms: list[str], report_path: Path) -> None:
    """Post the alarm to Discord. Best effort — a failed notification must not
    change the exit code, which is the signal the scheduler reads."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
        import asyncio
        from app.discord_notify import _discord_notify_task_complete
        body = ("Knowledge-graph health alarm:\n"
                + "\n".join(f"• {a}" for a in alarms)
                + f"\n\nReport: {report_path}")
        asyncio.run(_discord_notify_task_complete(60, "Knowledge Health Report", body))
    except Exception as exc:
        print(f"[alert] could not notify: {exc}", file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
