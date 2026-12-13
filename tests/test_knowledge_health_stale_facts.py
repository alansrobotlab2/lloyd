"""knowledge-health-report.py — the Stale Facts section (#841).

The detector used to age a fact from `created_at` alone and skip anything that
carried `valid_at`. On the current store `created_at` exists on ~34% of active
facts and the oldest usable one is younger than the 60-day threshold, so
`find_stale_facts` returned 0 on every run and the report printed the clean
verdict while 140,179 of 315,784 active facts carried no date at all. Every
node below pins one of those three failure modes: the missing second date
source, the `valid_at` amnesty, and the clean verdict over an undatable store.

A fourth mode arrived with the rebuild that followed (#2179, the nodes under the
stamp-cohort heading): `created_at` present on ~100% of records and meaning the
re-derivation date rather than the recording date. That is the opposite input fault —
a date on everything, on no fact informative — and it makes the store read fresh for
as long as the stamp is younger than the threshold, then stale in one day. The cohort
nodes pin the guard that reads such a date as undated, and they hold #841's own aging
path intact on the way, because a fact that carries an `event_date` still ages from it.
"""
import importlib.util
import inspect
import json
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_spec = importlib.util.spec_from_file_location("khr", ROOT / "scripts/memory/knowledge-health-report.py")
khr = importlib.util.module_from_spec(_spec); sys.modules["khr"] = khr; _spec.loader.exec_module(khr)

# A fixed clock: every age asserted below is an exact integer number of days.
NOW = datetime(2026, 9, 19, 12, 0, 0, tzinfo=timezone.utc)
THRESH = khr.STALE_DAYS_THRESHOLD  # 60


def _iso(days_ago: int) -> str:
    return (NOW - timedelta(days=days_ago)).isoformat()


def _write(root: Path, name: str, cat: str, facts: list[dict]) -> Path:
    """One fact file at <root>/<name>/<name>-<cat>.md holding `facts` verbatim."""
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    fm = {"type": "facts", "entity": name, "category": cat,
          "facts": [dict({"entity": name, "confidence": 0.9, "category": cat}, **f) for f in facts]}
    p = d / f"{name}-{cat}.md"
    p.write_text(f"---\n{yaml.dump(fm, sort_keys=False)}---\n\n# {name} - {cat}\n", encoding="utf-8")
    return p


def _report(entities: dict, now: datetime = NOW) -> str:
    return khr.generate_report(
        khr.compute_entity_stats(entities),
        khr.compute_relationship_stats([], entities),
        [],
        khr.find_stale_facts(entities, now, THRESH),
        now,
        stale_unevaluable=khr.stale_coverage(entities),
    )


def _stale_section(report: str) -> str:
    start = report.index("## Stale Facts")
    rest = report[start + len("## Stale Facts"):]
    end = rest.find("\n## ")
    return rest if end == -1 else rest[:end]


# The line the contract fixes: `STALE_UNEVALUABLE: n of m facts carry no usable
# date (x%)`. n and m render with thousands separators, so they may hold commas.
UNEVALUABLE_RE = re.compile(
    r"STALE_UNEVALUABLE: ([\d,]+) of ([\d,]+) facts carry no usable date \((\d+(?:\.\d+)?)%\)")


# ── clause 1: event_date is a usable age source ───────────────────────────────

def test_event_date_only_fact_is_stale(tmp_path):
    """A fact with no `created_at` at all used to be skipped outright."""
    root = tmp_path / "facts"
    _write(root, "Asimov", "history", [
        {"fact": "published a novel", "event_date": _iso(200)},
    ])
    entities = khr.load_entities(root)

    stale = khr.find_stale_facts(entities, NOW, THRESH)

    assert [(s["entity"], s["category"], s["age_days"]) for s in stale] == [
        ("Asimov", "history", 200)]
    assert stale[0]["preview"] == "published a novel"
    # and it is counted as evaluable, not as an unevaluable fact
    assert khr.stale_coverage(entities) == (0, 1)


def test_undatable_and_expired_facts_are_not_reported_stale(tmp_path):
    """A missing date is 'unmeasured', never stale; a retired fact is neither."""
    root = tmp_path / "facts"
    _write(root, "Nodate", "state", [{"fact": "no date anywhere"}])
    _write(root, "Retired", "state", [
        {"fact": "expired long ago", "event_date": _iso(400), "expired_at": _iso(1)},
    ])
    entities = khr.load_entities(root)

    assert khr.find_stale_facts(entities, NOW, THRESH) == []
    # only the live fact counts toward coverage; the expired one is out of the
    # denominator entirely, so m is 1 and n is 1
    assert khr.stale_coverage(entities) == (1, 1)


# ── clause 2: the older of created_at and event_date decides the age ──────────

def test_both_dates_present_ages_from_the_older_event_date(tmp_path):
    """Recorded last week, about an event 200 days old: reported at ~200 days."""
    root = tmp_path / "facts"
    _write(root, "Conference", "state", [
        {"fact": "keynote given long ago, filed recently",
         "created_at": _iso(7), "event_date": _iso(200)},
    ])
    entities = khr.load_entities(root)

    stale = khr.find_stale_facts(entities, NOW, THRESH)

    assert [(s["entity"], s["age_days"]) for s in stale] == [("Conference", 200)]


def test_both_dates_present_ages_from_the_older_created_at(tmp_path):
    """The same rule mirrored: the older date wins whichever field holds it."""
    root = tmp_path / "facts"
    _write(root, "Rebuilt", "state", [
        {"fact": "filed long ago about a recent event",
         "created_at": _iso(200), "event_date": _iso(7)},
    ])
    entities = khr.load_entities(root)

    stale = khr.find_stale_facts(entities, NOW, THRESH)

    assert [(s["entity"], s["age_days"]) for s in stale] == [("Rebuilt", 200)]


def test_recent_fact_with_no_dates_is_not_stale_but_is_unevaluable(tmp_path):
    root = tmp_path / "facts"
    _write(root, "Fresh", "state", [{"fact": "recent event", "event_date": _iso(5)}])
    _write(root, "Blank", "state", [{"fact": "undatable"}])
    entities = khr.load_entities(root)

    assert khr.find_stale_facts(entities, NOW, THRESH) == []
    assert khr.stale_coverage(entities) == (1, 2)


# ── clause 3: valid_at re-bases the age instead of exempting the fact ─────────

def test_old_valid_at_is_still_reported(tmp_path):
    """A `valid_at` older than the threshold no longer buys a permanent amnesty."""
    root = tmp_path / "facts"
    _write(root, "Idcol", "state", [
        {"fact": "recorded 250 days ago, valid since 200 days ago",
         "created_at": _iso(250), "valid_at": _iso(200)},
    ])
    entities = khr.load_entities(root)

    stale = khr.find_stale_facts(entities, NOW, THRESH)

    # the age is re-based onto valid_at, so 200 days rather than 250
    assert [(s["entity"], s["age_days"]) for s in stale] == [("Idcol", 200)]


def test_recent_valid_at_re_bases_the_age_away_from_stale(tmp_path):
    root = tmp_path / "facts"
    _write(root, "Reaffirmed", "state", [
        {"fact": "recorded 250 days ago, re-affirmed 10 days ago",
         "created_at": _iso(250), "valid_at": _iso(10)},
    ])
    entities = khr.load_entities(root)

    assert khr.find_stale_facts(entities, NOW, THRESH) == []
    assert khr.stale_coverage(entities) == (0, 1)


def test_valid_at_cannot_age_a_fresh_fact_backward(tmp_path):
    """`valid_at` moves the clock forward only: a 7-day-old record stays fresh
    even when it asserts something that became valid 250 days ago."""
    root = tmp_path / "facts"
    _write(root, "LateEntry", "state", [
        {"fact": "filed 7 days ago about a 250-day-old validity",
         "created_at": _iso(7), "valid_at": _iso(250)},
    ])
    entities = khr.load_entities(root)

    assert khr.find_stale_facts(entities, NOW, THRESH) == []


# ── clause 4: the unevaluable line, printed whenever n > 0 ────────────────────

def test_unevaluable_line_names_n_and_m_over_active_facts(tmp_path):
    """2 undatable facts of 3 active ones: the count and the share are printed."""
    root = tmp_path / "facts"
    _write(root, "Blind", "state", [
        {"fact": "no date"},
        {"fact": "also no date", "valid_at": _iso(3)},
        {"fact": "dated and fresh", "event_date": _iso(3)},
    ])
    entities = khr.load_entities(root)

    report = _report(entities)
    section = _stale_section(report)
    match = UNEVALUABLE_RE.search(section)

    assert match is not None, section
    assert match.groups() == ("2", "3", "66.7")


def test_unevaluable_line_has_no_floor_below_which_it_is_silent(tmp_path):
    """One undatable fact in ten thousand still prints: n > 0 is the only gate."""
    root = tmp_path / "facts"
    facts = [{"fact": f"dated fact {i}", "event_date": _iso(3)} for i in range(9999)]
    facts.append({"fact": "the one undatable fact"})
    _write(root, "MostlyDated", "state", facts)
    entities = khr.load_entities(root)

    assert khr.stale_coverage(entities) == (1, 10000)
    section = _stale_section(_report(entities))
    match = UNEVALUABLE_RE.search(section)

    assert match is not None, section
    assert match.groups() == ("1", "10,000", "0.0")


# ── clause 5: the clean verdict needs zero stale AND zero undatable ───────────

def test_undatable_fixture_cannot_print_the_clean_verdict(tmp_path):
    """The #841 symptom: a whole store with no dates read as 'nothing to triage'."""
    root = tmp_path / "facts"
    _write(root, "Blind", "state", [{"fact": "no date"}, {"fact": "also no date"}])
    entities = khr.load_entities(root)

    assert khr.find_stale_facts(entities, NOW, THRESH) == []
    report = _report(entities)
    section = _stale_section(report)

    assert "No stale facts found" not in report
    assert UNEVALUABLE_RE.search(section) is not None


def test_clean_verdict_survives_when_every_fact_is_dated_and_fresh(tmp_path):
    root = tmp_path / "facts"
    _write(root, "Fresh", "state", [{"fact": "recent", "event_date": _iso(3)}])
    entities = khr.load_entities(root)

    report = _report(entities)

    assert khr.find_stale_facts(entities, NOW, THRESH) == []
    assert khr.stale_coverage(entities) == (0, 1)
    assert "*No stale facts found.*" in report
    assert "STALE_UNEVALUABLE" not in report


def test_missing_coverage_measurement_is_not_read_as_clean(tmp_path):
    """A caller that never measured coverage gets no clean verdict either — the
    same defect class as a guard reporting a verdict on an input it did not read."""
    root = tmp_path / "facts"
    _write(root, "Fresh", "state", [{"fact": "recent", "event_date": _iso(3)}])
    entities = khr.load_entities(root)
    report = khr.generate_report(khr.compute_entity_stats(entities),
                                 khr.compute_relationship_stats([], entities),
                                 [], [], NOW)

    assert "No stale facts found" not in report
    assert "STALE_UNEVALUABLE: coverage not measured" in report


# ── clause 6: none of this reaches the alarm channel ──────────────────────────

#: Where the floor lives relative to `PIPELINE_DIR`, spelled by this file and not by the
#: report: `test_the_floor_path_the_alarm_names_is_the_path_main_reads` pins it against
#: the constant `main()` reads, and every node below seeds through this literal. If the
#: two ever disagree, the seeded file is not the file the report reads, the end-to-end
#: nodes fail on the alarm, and this node says which side moved.
GRAPH_FLOOR_RELPATH = "memory-graph/graph-baseline.json"


def _seed_graph_floor(tmp_path, monkeypatch, *, active_edges: int | None = None,
                      contents: str | None = None) -> Path:
    """Give `main()` a graph floor under a `PIPELINE_DIR` of this node's own.

    The report reads the floor at `PIPELINE_DIR / GRAPH_FLOOR_RELPATH`, and `PIPELINE_DIR`
    comes from `app.paths` (`$LLOYD_DATA`, the root marker, or the production root) — never
    from `$HOME`, which is why the `$HOME` patch the end-to-end nodes carry does nothing to
    it. Under pytest `tests/conftest.py` points `$LLOYD_DATA` at a scratch directory, so
    these runs had no floor at all until #3222 gave them one. `active_edges` writes a
    usable floor as the sweep writes it; `contents` writes the bytes of a broken one;
    neither writes no file, which is the wipe the new alarm exists for.
    """
    pipeline = tmp_path / "pipeline"
    floor = pipeline / GRAPH_FLOOR_RELPATH
    floor.parent.mkdir(parents=True, exist_ok=True)
    if active_edges is not None:
        floor.write_text(json.dumps(
            {"active_edges": active_edges,
             "recorded_at": "2026-10-17T15:19:37.561400+00:00"}))
    elif contents is not None:
        floor.write_text(contents)
    monkeypatch.setattr(khr, "PIPELINE_DIR", pipeline)
    return floor


def _clean_hygiene() -> dict:
    return {"contaminated": [], "contaminated_dirs": 0, "foreign_facts": 0,
            "near_dup_clusters": 0, "near_dup_dirs": 0, "near_dup_tiers": {},
            "regrown": [], "new_dirs": 0, "regrowth_days": 7, "provenance": {}}


#: The four inputs #3222 fixed for `_alarms()`, in positional order.
ALARM_PARAMS_BASE = ("store_stats", "hygiene", "duplicate_id_files", "baseline")

#: The one fifth input #3849 requires, and it is a requirement of the contract:
#: clause 4 reads "Module constant `GHOST_INDEX_ROWS_ALARM_FLOOR = 60` gates the
#: alarm: either count above it makes `_alarms()` return a line naming which
#: population and how many", and a count `_alarms()` cannot receive cannot gate
#: anything. Four nodes in this file asserted the four-tuple above as their whole
#: proof, so that clause broke all four on a signature it was right to grow. They
#: now assert what each of them was actually guarding: #3222's four inputs still
#: in place, at most `index_ghosts` after them, and no parameter whose NAME
#: carries the measurement the node keeps out of the alarm channel.
ALARM_PARAM_GHOSTS = "index_ghosts"


def _alarm_params(*, forbidding: tuple[str, ...]) -> tuple[str, ...]:
    """`_alarms()`'s parameter names, under the #3849 allowance and a forbidden topic.

    Three things have to fail here. One of #3222's four inputs renamed or
    reordered — `baseline` has to stay the fourth, because the floor alarm reads it
    positionally. A second measurement arriving beside the ghost counts, which is
    how a verdict that was report-only becomes an exit code without anybody
    editing an alarm line. And a parameter named for the topic the calling node
    forbids, which is that node's actual subject: an exact-arity pin guarded it
    only by refusing every fifth input, including the one the contract asked for.
    """
    params = tuple(inspect.signature(khr._alarms).parameters)
    assert params[:4] == ALARM_PARAMS_BASE, (
        f"`_alarms()` no longer opens with {ALARM_PARAMS_BASE} in that order: {params}")
    extra = [p for p in params[4:] if p != ALARM_PARAM_GHOSTS]
    assert extra == [], (
        f"`_alarms()` gained {extra}: only {ALARM_PARAM_GHOSTS!r}, the one input "
        f"clause 4 of #3849 names, may follow {ALARM_PARAMS_BASE}")
    hits = [p for p in params if any(t in p for t in forbidding)]
    assert hits == [], (
        f"`_alarms()` can see {hits}, naming a measurement this file keeps out of "
        "the alarm channel")
    return params


def test_alarm_inputs_do_not_include_staleness(tmp_path):
    """`_alarms` gains no stale/coverage parameter, so a non-zero stale count or
    an unevaluable line cannot reach the alarm channel or the exit code.

    Graded on parameter names since #3849, not on arity: clause 4 of that item made
    the signature five-ary deliberately, so the four-tuple equality this node
    shipped with had stopped grading staleness and started pinning a signature the
    contract had just changed. `_alarm_params` still refuses a parameter named for
    a stale or unevaluable count, and the clean-store call at the bottom still has
    to return no alarm for the reason this node exists — staleness, not a missing
    floor (#3222).
    """
    _alarm_params(forbidding=("stale", "unevaluable", "coverage"))
    assert (khr.EXIT_OK, khr.EXIT_ALARM) == (0, 2)

    # Floor at the store's own count — usable, and not below half — so the empty alarm
    # set below is a statement about staleness and not about a missing floor (#3222).
    alarms = khr._alarms({"edges_active": 53416}, _clean_hygiene(), 0, 53416)
    assert alarms == []


def test_stale_table_stays_capped_while_the_count_is_reported(tmp_path):
    """52k stale facts must not turn the report into a 52k-row table."""
    root = tmp_path / "facts"
    facts = [{"fact": f"old claim {i}", "event_date": _iso(100 + i)}
             for i in range(THRESH + 10)]
    facts.append({"fact": "undatable one"})
    _write(root, "Pile", "state", facts)
    entities = khr.load_entities(root)

    report = _report(entities)
    section = _stale_section(report)
    rows = [ln for ln in section.splitlines()
            if ln.startswith("| ") and not ln.startswith("|---")
            and "Entity | Category" not in ln and not ln.startswith("| …")]

    assert len(rows) == khr.SECTION_ROW_CAP
    assert f"*{THRESH + 10 - khr.SECTION_ROW_CAP:,} more*" in section
    assert UNEVALUABLE_RE.search(section) is not None


# ── #1543: the section shows the shape of the backlog, and lists reviewable rows ─
#
# Measured live the day these were written, over `app.paths.VAULT_FACTS_ROOT` with the
# script's own `find_stale_facts`: 15,948 stale facts, p10 82 days, **median 148**, p90
# 576, max 49,942; 88.1% inside a year and 114 (0.71%) older than ten years. Sorting by
# age descending therefore spent all 50 rows on that 0.71% — the top row was `Dual
# Process Theory lineage includes William James's distinction`, 49,942 days, a historical
# fact with a real `event_date` that no review would invalidate — while the 14,053-fact
# band just past the threshold, which is the actual backlog, was listed nowhere. A
# reader of the section came away believing the store was a pile of century-old junk.

#: The band labels the section must print: one closed band per ladder bound, then one
#: open above the largest. Derived from the module's own constant so a boundary edit
#: moves this test rather than silently disagreeing with it; the lowest band opens one
#: day AT the staleness threshold, because `find_stale_facts` selects with
#: `age >= threshold_days` and so calls an exactly-threshold-old fact stale.
BAND_LABELS = [f"{lo:,}-{hi:,}" for lo, hi in zip(
    [THRESH, *[b + 1 for b in khr.AGE_BAND_BOUNDS_DAYS[:-1]]],
    khr.AGE_BAND_BOUNDS_DAYS)] + [f">{khr.AGE_BAND_BOUNDS_DAYS[-1]:,}"]


def test_the_printed_bands_cover_the_total_without_gaps_or_overlap(tmp_path):
    """Every stale fact lands in exactly one band, so the shares sum to the whole.

    Two holes this pins, both found by running the ladder against live data rather than
    against itself. (a) One band per bound with the last open above its own edge leaves a
    gap between the second-largest bound and the largest: a 1,000-day fact sits in no
    band. (b) The floor: `find_stale_facts` selects with `age >= threshold_days`, so an
    exactly-60-day fact is stale and counted in the total, and a floor of `THRESH + 1`
    dropped the 78 such facts the live store has out of the line beside it. Either hole
    prints shares summing to less than 100% under a total that counts every fact — the
    same misreading of the backlog this item is about, one line higher up.
    """
    assert len(BAND_LABELS) == len(khr.AGE_BAND_BOUNDS_DAYS) + 1, BAND_LABELS
    ages = [THRESH, 61, 90, 91, 365, 366, 730, 731, 1000, 3650, 3651]
    section = _one_entity_section(tmp_path, ages)
    line = _band_line(section)
    for label in BAND_LABELS:
        assert label in line, f"{label} missing from {line}"
    # Three facts in the lowest band: the threshold itself, one day past it, and the
    # first bound — the two edges a floor of `THRESH + 1` would lose are the first two.
    assert f"{THRESH}-90: 3 (27.3%)" in line, line
    assert "731-3,650: 3 (27.3%)" in line, line
    assert ">3,650: 1 (9.1%)" in line, line
    counts = [int(entry.split(": ", 1)[1].split(" ")[0].replace(",", ""))
              for entry in line.split(": ", 1)[1].split(" | ")]
    assert sum(counts) == len(ages), (
        f"the bands sum to {sum(counts)} of the {len(ages)} stale facts: a fact in no "
        "band is invisible in the line while still counted in the total")
    shares = [float(entry.split("(")[1].rstrip(")%")) for entry in
              line.split(": ", 1)[1].split(" | ")]
    assert abs(sum(shares) - 100.0) <= 0.3, f"shares sum to {sum(shares)}%: {line}"


def _one_entity_section(tmp_path, ages: list[int], name: str = "Pile") -> str:
    """The Stale Facts section for exactly one entity holding one stale fact per `age`."""
    root = tmp_path / "facts"
    _write(root, name, "state",
           [{"fact": f"claim at {a} days", "event_date": _iso(a)} for a in ages])
    return _stale_section(_report(khr.load_entities(root)))


def _listed_ages(section: str) -> list[int]:
    """The ages of the listed rows, in the order printed."""
    rows = [ln for ln in section.splitlines()
            if ln.startswith("| ") and not ln.startswith("|---")
            and "Entity | Category" not in ln and not ln.startswith("| …")]
    return [int(ln.rsplit("|", 2)[-2].strip()) for ln in rows]


def _band_line(section: str) -> str:
    lines = [ln for ln in section.splitlines() if ln.startswith("Age bands (days):")]
    assert len(lines) == 1, f"expected exactly one band line, got {len(lines)}"
    return lines[0]


def test_the_reviewable_band_is_one_of_the_printed_band_edges():
    """The two constants have to stay coupled, and nothing else in the file says so.

    The table selects on `REVIEWABLE_AGE_DAYS` while the printed distribution is cut by
    `AGE_BAND_BOUNDS_DAYS`. If those drift — 365 raised to 400, say — the counts in the
    band line would no longer add up to the reviewable/older split the listing sentence
    states, and the section would contradict itself one line apart.
    """
    assert khr.REVIEWABLE_AGE_DAYS in khr.AGE_BAND_BOUNDS_DAYS, (
        f"the listing cuts at {khr.REVIEWABLE_AGE_DAYS} days but the printed bands are "
        f"cut at {khr.AGE_BAND_BOUNDS_DAYS}, so no band edge matches the split the "
        "section describes")


def test_the_section_prints_one_band_line_of_counts_and_shares(tmp_path):
    """Clause 1: one line, one entry per band, each with its count and its percentage.

    Six facts, one per band, so every share is exactly 16.7% and a fact bucketed into the
    wrong band moves two numbers at once. The counts also have to add up to the total: a
    band line that silently lost the over-3,650 tail would put clause 4's "remain visible
    as counts" back into the dark.
    """
    section = _one_entity_section(tmp_path, [70, 120, 300, 500, 1000, 5000])

    line = _band_line(section)
    for label in BAND_LABELS:
        assert f"{label}: 1 (16.7%)" in line, f"{label} missing or miscounted: {line}"

    counts = [int(entry.split(": ", 1)[1].split(" ")[0].replace(",", ""))
              for entry in line.split(": ", 1)[1].split(" | ")]
    assert sum(counts) == 6, f"the band counts sum to {sum(counts)}, not the 6 reported"


def test_the_median_age_prints_beside_the_total(tmp_path):
    """Clause 2: the median is on the total's own line, not somewhere in the section.

    15,948 is a number a reader cannot act on; 15,948 with a median of 100 days says the
    backlog is one dense band just past the threshold. Three facts, so the median is an
    actual member of the fixture and a whole-day print: a `f"{x}"` on a float median
    would show `100.0` and a mean would show 166.
    """
    section = _one_entity_section(tmp_path, [61, 100, 300])

    total_line = next(ln for ln in section.splitlines() if "in total" in ln)
    assert "**3** in total" in total_line, total_line
    assert "median **100 days**" in total_line, (
        f"the median is not on the total's line: {total_line!r}")


def test_the_listed_rows_are_the_oldest_within_the_reviewable_band(tmp_path):
    """Clause 3: the rows are the oldest *reviewable* facts, not the century tail.

    Two historical facts stand above three reviewable ones, mirroring the live shape
    that motivated the item. The over-band ages must not appear as rows — and must still
    appear as counts, which is clause 4's first half read from the other side.
    """
    over, reviewable = [5000, 49942], [300, 200, 100]
    section = _one_entity_section(tmp_path, over + reviewable)

    assert _listed_ages(section) == sorted(reviewable, reverse=True)
    assert not any(f"| {a} |" in section for a in over), (
        "a fact older than the reviewable band is listed as a row")
    assert f"{khr.REVIEWABLE_AGE_DAYS:,} days" in section
    assert "3 of 5 are reviewable" in section.replace("**", ""), (
        "the section does not say how much of the total the listing covers")
    assert ">3,650: 2 (40.0%)" in _band_line(section), (
        "the over-band facts vanished instead of being counted")


def test_the_reviewable_listing_keeps_the_cap_the_ellipsis_and_the_total(tmp_path):
    """Clause 3, second half: capping the *reviewable* rows must not shrink the count.

    70 reviewable facts (100-169 days, the fixture the existing cap test uses) plus 40
    over-band (400-439). The listing is capped at `SECTION_ROW_CAP`, but the total and
    the `*N more*` ellipsis are over all 110 stale facts: an ellipsis that started
    counting only the selected band would report 20 more when 60 exist, which is the same
    misreading of the backlog size this item is about, one line further down.
    """
    root = tmp_path / "facts"
    _write(root, "Pile", "state",
           [{"fact": f"reviewable {i}", "event_date": _iso(100 + i)} for i in range(70)]
           + [{"fact": f"historical {i}", "event_date": _iso(400 + i)} for i in range(40)])
    section = _stale_section(_report(khr.load_entities(root)))

    assert len(_listed_ages(section)) == khr.SECTION_ROW_CAP
    assert _listed_ages(section) == sorted(range(100, 170), reverse=True)[:khr.SECTION_ROW_CAP]
    assert "**110** in total" in section, "the total no longer counts all stale facts"
    assert "*60 more*" in section, "the ellipsis counted only the reviewable band"


def test_the_section_names_the_gap_when_nothing_is_reviewable(tmp_path):
    """Clause 4, second half: no reviewable fact is said, not left as an empty table.

    Three facts all older than the band. An empty table under a non-zero count reads as
    "nothing stale" one line after the section said there are three, so the oldest rows
    print anyway with the reason said out loud — the listing degrades, the visibility
    does not.
    """
    section = _one_entity_section(tmp_path, [5000, 4200, 3800])

    assert "none of the 3" in section
    assert f"{khr.REVIEWABLE_AGE_DAYS:,}-day reviewable band" in section
    assert "historical" in section, "the section does not say why the rows are not candidates"
    assert _listed_ages(section) == [5000, 4200, 3800], (
        "an empty table where the item requires the oldest rows")
    assert "*more*" not in section, "three rows are under the cap, so no ellipsis is owed"
    assert ">3,650: 3 (100.0%)" in _band_line(section)


class _FakeEdges:
    def __init__(self, edges):
        self._edges = edges

    def all(self):
        return self._edges


class _FakeStore:
    """Just enough of `app.kg_store.store` for `main()`: edges and stats."""

    def __init__(self, edges, stats):
        self.edges = _FakeEdges(edges)
        self._stats = stats

    def stats(self):
        return self._stats


def test_main_prints_the_line_and_exits_zero(tmp_path, monkeypatch):
    """End-to-end: a run with both stale facts and undatable facts writes both
    lines, exits EXIT_OK, and posts no alarm — the alarm channel is unchanged."""
    root = tmp_path / "facts"
    out = tmp_path / "out"
    _write(root, "Pile", "state", [
        {"fact": "old claim", "event_date": _iso(200)},
        {"fact": "undatable claim"},
    ])
    # HOME is patched so no fixture can reach the operator's real home. It is NOT where
    # the graph floor lives — `main()` reads that off `PIPELINE_DIR` — so the usable
    # floor this node needs, and needs since #3222 made an absent one an alarm, is
    # seeded below at the count the faked store itself reports.
    monkeypatch.setenv("HOME", str(tmp_path))
    _seed_graph_floor(tmp_path, monkeypatch, active_edges=53416)
    monkeypatch.setattr(khr, "_kg_store",
                        lambda: _FakeStore([{"source": "Pile", "target": "Other", "type": "uses"}],
                                           {"edges_active": 53416, "edges_total": 53416}))
    monkeypatch.setattr(khr, "fact_duplicate_stats",
                        lambda: {"unavailable": True, "reason": "store faked in test"})
    alerts: list = []
    monkeypatch.setattr(khr, "_alert", lambda alarms, path: alerts.append(alarms))
    monkeypatch.setattr(sys, "argv", ["knowledge-health-report.py",
                                      "--facts-dir", str(root),
                                      "--output-dir", str(out)])

    rc = khr.main()

    assert rc == khr.EXIT_OK
    assert alerts == []
    reports = list(out.glob("knowledge-health-*.md"))
    assert len(reports) == 1
    text = reports[0].read_text()
    assert UNEVALUABLE_RE.search(_stale_section(text)) is not None
    assert "old claim" in text
    assert "No stale facts found" not in text


# ── #2179: the stamp cohort — a created_at the bulk of the store shares ───────
#
# Measured live 2026-10-04 over the 130,115 active fact records: 99,707 (76.6%) carry
# `created_at: 2026-09-23` and the whole `created_at` field spans 11 days, because
# `clean_facts_directory()` (`scripts/memory/next-gen-memory/nightly_extraction.py:185`)
# wipes the entity tree and `fact_extractor.py:551` restamps every re-derived row with
# the run's date. 80,673 of those records carry no `event_date` at all, so the stamp is
# their only date and every one of them crossed the 60-day threshold on 2026-11-22
# together. The shipped rule aged them as fresh until that day and counted 2 facts
# unevaluable (`stale_coverage` returned `(2, 130115)`). These nodes pin the guard that
# reads such a date as provenance loss instead of freshness.

#: The guard's absolute floor, read from the shipped constant so a fixture is exactly at
#: the threshold the code names and one record under it is one `range()` away, not a copy
#: of a magic number.
COHORT = khr.STALE_DOMINANT_DATE_FLOOR

#: A `created_at` far enough back to be stale on the fixed clock. Every cohort fixture
#: uses it so that a guard which failed to arm is caught: the same facts, unguarded, are
#: unambiguously stale, which each node asserts before it asserts the guard held.
COHORT_AGE = 200

#: The cohort line, in the section's own words: its count, its percent of the active
#: records, the stamp date, and the ISO day the whole cohort crosses the threshold.
STAMP_RE = re.compile(
    r"STALE_STAMP_COHORT: ([\d,]+) facts \((\d+(?:\.\d+)?)% of ([\d,]+) active\) "
    r"carry no date but `created_at: (\d{4}-\d{2}-\d{2})`, a calendar date "
    r"([\d,]+) of them share.*?threshold on (\d{4}-\d{2}-\d{2})",
    re.S)


def _stamp_report(entities: dict, now: datetime = NOW) -> str:
    """`_report` plus the cohort measurement, which is what `main()` now passes."""
    return khr.generate_report(
        khr.compute_entity_stats(entities),
        khr.compute_relationship_stats([], entities),
        [],
        khr.find_stale_facts(entities, now, THRESH),
        now,
        stale_unevaluable=khr.stale_coverage(entities),
        stamp_cohort=khr.stale_stamp_cohort(entities),
    )


def test_a_dominant_created_at_cohort_is_undated_rather_than_stale(tmp_path):
    """Clause 1: an active fact with no `event_date` whose `created_at` date is carried
    by more than 25% of the store AND by at least `COHORT` records is not returned by
    `find_stale_facts` once older than the threshold, and `stale_coverage` counts it as
    unevaluable. The fixture plants exactly `COHORT` same-day records so the floor arms.
    """
    root = tmp_path / "facts"
    _write(root, "Rebuilt", "state",
           [{"fact": f"stamp claim {i}", "created_at": _iso(COHORT_AGE)}
            for i in range(COHORT)])
    _write(root, "Fresh", "state", [{"fact": "dated elsewhere", "event_date": _iso(5)}])
    # One record on the stamp day that owns dates of its own and was re-affirmed 3 days
    # ago: in the stamp date's record count, out of the cohort, and fresh under the
    # #841 rule. It is what keeps `date_records` and `cohort` from being the same number
    # in the dict below, so an implementation that reports one as the other is caught.
    _write(root, "Reaffirmed", "state",
           [{"fact": "restamped, but re-affirmed this week",
             "created_at": _iso(COHORT_AGE), "event_date": _iso(5), "valid_at": _iso(3)}])
    entities = khr.load_entities(root)

    # Not vacuous: on the shipped age rule every one of those records IS past the
    # threshold, so an absent guard would return COHORT stale facts rather than zero.
    past_threshold = [f for _name, entries in entities.items() for entry in entries
                      for f in entry["facts"]
                      if khr.stale_age_reference(f)
                      and (NOW - khr.stale_age_reference(f)).days >= THRESH]
    assert len(past_threshold) == COHORT, "the fixture must be stale without the guard"

    assert khr.find_stale_facts(entities, NOW, THRESH) == []
    # The cohort alone: both controls keep their own dates and stay evaluable, so the
    # guard sweeps up nothing it has no reason to doubt.
    assert khr.stale_coverage(entities) == (COHORT, COHORT + 2)

    cohort = khr.stale_stamp_cohort(entities)
    stamp = (NOW - timedelta(days=COHORT_AGE)).date()
    assert cohort == {"date": stamp.isoformat(), "date_records": COHORT + 1,
                      "active_total": COHORT + 2, "cohort": COHORT,
                      "flip_date": (stamp + timedelta(days=THRESH)).isoformat(),
                      # #2930: nothing in this corpus is stamped AFTER the dominant
                      # date — every `created_at` here is the cohort day — so there is
                      # no tail to name. Pinned by equality so a tail key that invented
                      # a date, or defaulted to None instead of an empty list, fails
                      # here rather than in the renderer seven files down.
                      "tail_dates": []}


def test_an_event_date_still_ages_a_fact_recorded_on_the_stamp_day(tmp_path):
    """Clause 2: the #841 aging path is not weakened. A fact carrying an `event_date`
    older than the threshold stays stale even when its `created_at` sits on the dominant
    date — excluding it would retire the very detection #841 shipped, and the 20,8xx
    stale total the live report prints is entirely `event_date`-driven (measured 0 of
    20,825 carry a null `event_date`).
    """
    root = tmp_path / "facts"
    _write(root, "Rebuilt", "state",
           [{"fact": f"stamp claim {i}", "created_at": _iso(COHORT_AGE)}
            for i in range(COHORT)])
    _write(root, "OldEvent", "state",
           [{"fact": "restamped on the rebuild, but about a 400-day-old event",
             "created_at": _iso(COHORT_AGE), "event_date": _iso(400)}])
    entities = khr.load_entities(root)

    cohort = khr.stale_stamp_cohort(entities)
    # The OldEvent row shares the stamp date, so it is in the date's record count and NOT
    # in the cohort: it owns a date of its own, which is the whole distinction.
    assert cohort["date_records"] == COHORT + 1
    assert cohort["cohort"] == COHORT

    stale = khr.find_stale_facts(entities, NOW, THRESH)
    assert [(s["entity"], s["age_days"]) for s in stale] == [("OldEvent", 400)]
    assert khr.stale_coverage(entities) == (COHORT, COHORT + 1)


def test_a_cohort_one_record_under_the_floor_still_ages_at_the_threshold(tmp_path):
    """Clause 3: under the absolute floor the guard stays silent, so a same-day corpus
    ages at exactly `STALE_DAYS_THRESHOLD` as it does today — the boundary the live store
    crosses by 99x and a hand-written fixture does not.
    """
    root = tmp_path / "facts"
    _write(root, "Rebuilt", "state",
           [{"fact": f"same-day claim {i}", "created_at": _iso(THRESH)}
            for i in range(COHORT - 1)])
    _write(root, "Fresh", "state", [{"fact": "recent", "event_date": _iso(3)}])
    entities = khr.load_entities(root)

    # One record short of the floor on 1,000 active records: 99.9% share, so the share
    # half of the guard is satisfied and the floor alone is what keeps it quiet.
    assert khr.stale_stamp_cohort(entities) is None
    stale = khr.find_stale_facts(entities, NOW, THRESH)
    assert len(stale) == COHORT - 1
    assert sorted({s["age_days"] for s in stale}) == [THRESH], \
        "facts must go stale at exactly the threshold, not a day past it"
    assert khr.stale_coverage(entities) == (0, COHORT)


def test_a_cohort_at_exactly_the_share_still_ages(tmp_path):
    """Clause 3's other half: at exactly 25.0% the share test does not fire either — the
    guard is `> STALE_DOMINANT_DATE_SHARE`, and the live cohort is at 76.6%, four times
    the line, so nothing is lost by keeping the comparison strict.
    """
    root = tmp_path / "facts"
    _write(root, "Rebuilt", "state",
           [{"fact": f"same-day claim {i}", "created_at": _iso(COHORT_AGE)}
            for i in range(COHORT)])
    _write(root, "MostlyFresh", "state",
           [{"fact": f"fresh {i}", "event_date": _iso(3)} for i in range(3 * COHORT)])
    entities = khr.load_entities(root)

    # 1,000 of 4,000 active records carry the date: above the floor, at the share.
    assert khr.stale_stamp_cohort(entities) is None
    stale = khr.find_stale_facts(entities, NOW, THRESH)
    assert len(stale) == COHORT
    assert khr.stale_coverage(entities) == (0, 4 * COHORT)


def test_the_section_names_the_cohort_and_the_day_it_flips(tmp_path):
    """Clause 4: the Stale Facts section prints the cohort on its own line — stamp date,
    count, percent of active records, and the ISO day it crosses the threshold — while
    the `STALE_UNEVALUABLE` line keeps its format and its `n`, and the stale total moves
    only by the fact that carries a real `event_date`.
    """
    root = tmp_path / "facts"
    _write(root, "Rebuilt", "state",
           [{"fact": f"stamp claim {i}", "created_at": _iso(COHORT_AGE)}
            for i in range(COHORT)])
    _write(root, "Blind", "state", [{"fact": "no date at all"}])
    _write(root, "OldEvent", "state",
           [{"fact": "old event", "created_at": _iso(COHORT_AGE), "event_date": _iso(400)}])
    entities = khr.load_entities(root)

    section = _stale_section(_stamp_report(entities))
    match = STAMP_RE.search(section)
    assert match is not None, section
    stamp = (NOW - timedelta(days=COHORT_AGE)).date()
    assert match.groups() == ("1,000", "99.8", "1,002", stamp.isoformat(), "1,001",
                              (stamp + timedelta(days=THRESH)).isoformat())

    # `n` keeps counting the facts the check cannot age, and the two populations stay
    # separable: 1,001 = the 1,000-record cohort + the one record with no date at all.
    unevaluable = UNEVALUABLE_RE.search(section)
    assert unevaluable is not None, section
    assert unevaluable.groups() == ("1,001", "1,002", "99.9")
    assert int(unevaluable.group(1).replace(",", "")) - COHORT == 1

    # The stale total is the `event_date`-driven fact alone. Had the guard swept facts
    # with real event dates in, this is the number the owed check says must not move.
    assert "**1** in total" in section, section


def test_a_stamp_day_whose_records_all_own_an_event_date_yields_no_cohort(tmp_path):
    """The empty end of the cohort: 1,000 records share one `created_at`, so a date does
    dominate the store, but every one of them carries an `event_date` of its own — so
    there is nothing undated to name, no cohort line prints, and all 1,000 age stale from
    those dates. This is the shape of the 2,533 live records that owe ruling #2, pinned as
    today's behaviour: they keep aging off the stamp and are NOT swept into the cohort.
    """
    root = tmp_path / "facts"
    _write(root, "Restamped", "state",
           [{"fact": f"restamped old event {i}", "created_at": _iso(COHORT_AGE),
             "event_date": _iso(400)} for i in range(COHORT)])
    entities = khr.load_entities(root)

    cohort = khr.stale_stamp_cohort(entities)
    assert cohort["date_records"] == COHORT and cohort["cohort"] == 0
    stale = khr.find_stale_facts(entities, NOW, THRESH)
    assert len(stale) == COHORT
    assert sorted({s["age_days"] for s in stale}) == [400]
    assert khr.stale_coverage(entities) == (0, COHORT)

    section = _stale_section(_stamp_report(entities))
    assert STAMP_RE.search(section) is None, "an empty cohort has nothing to name"
    assert f"**{COHORT:,}** in total" in section, section


def test_a_measured_cohort_suppresses_the_clean_verdict_on_its_own(tmp_path):
    """Clause 5's second half: the suppression is carried by the cohort measurement
    itself, not only by the coverage pair that counts it. Here the section is handed the
    pair every pre-#2179 caller computed — `(0, 1,000)`, the cohort still inside the
    fresh population as far as that pair knows — together with the cohort, and the clean
    verdict is still refused. Without this the verdict would hinge on one caller
    remembering to count the cohort a second time, in another function.
    """
    root = tmp_path / "facts"
    _write(root, "Rebuilt", "state",
           [{"fact": f"stamp claim {i}", "created_at": _iso(COHORT_AGE)}
            for i in range(COHORT)])
    entities = khr.load_entities(root)

    report = khr.generate_report(khr.compute_entity_stats(entities),
                                 khr.compute_relationship_stats([], entities),
                                 [], [], NOW,
                                 stale_unevaluable=(0, COHORT),
                                 stamp_cohort=khr.stale_stamp_cohort(entities))

    assert "*No stale facts found.*" not in report
    assert "No stale facts found" not in report
    assert STAMP_RE.search(_stale_section(report)) is not None


def test_the_unevaluable_line_keeps_its_n_when_no_date_dominates(tmp_path):
    """Clause 4's second half, on a corpus the guard must not touch: the shipped shape
    from `test_unevaluable_line_names_n_and_m_over_active_facts` — 2 dateless of 3 active
    — keeps the line's format, its `n` and its percent, and gains no cohort line, because
    nothing on that tree shares a date at the floor the guard names.
    """
    root = tmp_path / "facts"
    _write(root, "Blind", "state", [
        {"fact": "no date"},
        {"fact": "also no date", "valid_at": _iso(3)},
        {"fact": "dated and fresh", "event_date": _iso(3)},
    ])
    entities = khr.load_entities(root)

    assert khr.stale_stamp_cohort(entities) is None
    section = _stale_section(_stamp_report(entities))
    match = UNEVALUABLE_RE.search(section)

    assert match is not None, section
    assert match.groups() == ("2", "3", "66.7")
    assert STAMP_RE.search(section) is None, "no cohort measured, so no cohort line"


def test_a_stamp_only_corpus_cannot_print_the_clean_verdict(tmp_path):
    """Clause 5: a corpus whose only dated facts are dominant-cohort facts gets no clean
    verdict, the same way `test_undatable_fixture_cannot_print_the_clean_verdict` denies
    one to a dateless store — `find_stale_facts` returns nothing, so before #2179 this
    printed "*No stale facts found.*" over a quarter-million facts that had merely not
    reached 2026-11-22 yet.
    """
    root = tmp_path / "facts"
    _write(root, "Rebuilt", "state",
           [{"fact": f"stamp claim {i}", "created_at": _iso(COHORT_AGE)}
            for i in range(COHORT)])
    entities = khr.load_entities(root)

    assert khr.find_stale_facts(entities, NOW, THRESH) == []
    report = _stamp_report(entities)
    section = _stale_section(report)

    assert "No stale facts found" not in report
    assert STAMP_RE.search(section) is not None

    # The control that keeps this from being a size effect: the same 1,000 records, dated
    # on spread-out days instead of one stamp, is a corpus the section may call clean.
    spread = tmp_path / "spread"
    _write(spread, "Spread", "state",
           [{"fact": f"dated {i}", "created_at": _iso(1 + (i % 10))}
            for i in range(COHORT)])
    spread_entities = khr.load_entities(spread)

    assert khr.stale_stamp_cohort(spread_entities) is None
    assert khr.stale_coverage(spread_entities) == (0, COHORT)
    assert "*No stale facts found.*" in _stamp_report(spread_entities)


def test_the_nightly_run_prints_the_cohort_line_and_exits_zero(tmp_path, monkeypatch):
    """The wiring, across the process boundary the nightly job actually crosses: `main()`
    measures the cohort off the parsed tree and the dated report it writes carries the
    line — a guard only reachable from the test helper would be a guard the monitor never
    runs. Staleness still cannot reach the alarm channel or the exit code (#841 clause 6,
    which this change must not move).
    """
    root = tmp_path / "facts"
    out = tmp_path / "out"
    _write(root, "Rebuilt", "state",
           [{"fact": f"stamp claim {i}", "created_at": _iso(COHORT_AGE)}
            for i in range(COHORT)])
    _write(root, "Pile", "state", [
        {"fact": "old claim", "event_date": _iso(200)},
        {"fact": "undatable claim"},
    ])
    monkeypatch.setenv("HOME", str(tmp_path))
    # A usable floor at the count the faked store reports, so the degraded-edge
    # comparison runs and passes and `rc == EXIT_OK` stays about staleness alone (#3222).
    _seed_graph_floor(tmp_path, monkeypatch, active_edges=53416)
    monkeypatch.setattr(khr, "_kg_store",
                        lambda: _FakeStore([{"source": "Rebuilt", "target": "Other", "type": "uses"}],
                                           {"edges_active": 53416, "edges_total": 53416}))
    monkeypatch.setattr(khr, "fact_duplicate_stats",
                        lambda: {"unavailable": True, "reason": "store faked in test"})
    alerts: list = []
    monkeypatch.setattr(khr, "_alert", lambda alarms, path: alerts.append(alarms))
    monkeypatch.setattr(sys, "argv", ["knowledge-health-report.py",
                                      "--facts-dir", str(root),
                                      "--output-dir", str(out)])

    rc = khr.main()

    assert rc == khr.EXIT_OK
    assert alerts == []
    reports = list(out.glob("knowledge-health-*.md"))
    assert len(reports) == 1
    section = _stale_section(reports[0].read_text())

    match = STAMP_RE.search(section)
    assert match is not None, section
    stamp = (NOW - timedelta(days=COHORT_AGE)).date()
    # 1,000 of the 1,002 active records: the cohort, the `event_date` row and the one
    # record with no date at all.
    assert match.groups()[:2] == ("1,000", "99.8")
    assert match.group(4) == stamp.isoformat()
    assert match.group(6) == (stamp + timedelta(days=THRESH)).isoformat()
    # Only the `event_date` fact is stale; the 1,000-record cohort is not in that count.
    assert "**1** in total" in section, section
    assert UNEVALUABLE_RE.search(section).groups() == ("1,001", "1,002", "99.9")


# ── edge-type cardinality (#546) ─────────────────────────────────────────────

CARDINALITY_RE = re.compile(r"^Edge-type cardinality: (PASS|FAIL) — ", re.M)


def _drifted_edges() -> list[dict]:
    """`mentions` at 60% of 100 active edges, two count-1 types and one at 3 —
    the shape the live store had when #546 was measured."""
    edges = [{"source": f"S{i}", "target": f"T{i}", "type": "mentions"} for i in range(60)]
    edges += [{"source": f"U{i}", "target": f"V{i}", "type": "uses"} for i in range(35)]
    edges += [{"source": f"D{i}", "target": f"E{i}", "type": "depends_on"} for i in range(3)]
    edges += [{"source": "A", "target": "B", "type": "informs"},
              {"source": "C", "target": "D", "type": "ships"}]
    return edges


def test_cardinality_line_lists_rare_types_and_the_dominant_share():
    """#546's list test, with the verdict's authorship pinned (#1820 clause 5).

    This fixture always held two kinds of rare type, which is why it is the clause-5
    fixture: `informs` and `ships` are names `app.kg_store.EDGE_TYPES` does not contain,
    while `depends_on` does. Under #1658 all three sat in one bucket — the FAIL named
    whichever of them were old enough to fail. Under #1820's rule the two junk names
    still FAIL the line and are the only names in the failing conditions, and
    `depends_on (3)` is still LISTED but contributes nothing to the verdict: the line
    reports every type under the floor, because a reader who cannot see a rare approved
    type cannot tell it from a store that stopped recording them. A fixture that
    exercised only the canonical half could not tell those two behaviours apart, and
    that ambiguity is what let a floor of 5 FAIL two legitimate `fact_relate` singletons
    (`conflicts_with` 44916, `describes` 48187) for a month.

    `uses (` staying absent is #546's own clause: 35 uses is above the floor, so a
    type that passes the floor must not be decorated with a count that reads as rare.
    """
    dist = {"mentions": 60, "uses": 35, "depends_on": 3, "informs": 1, "ships": 1}
    line = khr.edge_type_cardinality(dist)
    assert CARDINALITY_RE.match(line).group(1) == "FAIL"
    for rare in ("informs (1)", "ships (1)", "depends_on (3)"):
        assert rare in line
    assert "conditions failing: types below the 5-use floor (informs (1), ships (1))" \
        in line, line
    assert "depends_on" not in line.split("conditions failing:")[1], line
    assert "uses (" not in line  # 35 uses is above the floor
    assert "dominant type mentions is 60.0% of 100 active edges" in line


def test_cardinality_passes_a_spread_vocabulary_with_no_rare_type():
    line = khr.edge_type_cardinality({"uses": 40, "part_of": 35, "related_to": 25})
    assert CARDINALITY_RE.match(line).group(1) == "PASS"
    assert "types under 5 uses: none" in line


@pytest.mark.parametrize("dist,previous", [
    # A catch-all with no rare types. #1658 made that condition a trend, so it fails
    # on the ceiling (87% > 80%) or on a rise (51% over a 49% night) — not on 51%
    # alone, which is what FAILed every night while task #74 retyped the dominant
    # type down by ~2.5k edges a night.
    ({"mentions": 87, "uses": 13}, None),
    ({"mentions": 51, "uses": 49}, {"date": "2026-09-27", "share": 0.49}),
    # A rare type with no catch-all still fails on its own, with no history at all.
    ({"uses": 50, "part_of": 50, "informs": 4}, None),
])
def test_either_signal_alone_fails(dist, previous):
    """A runaway catch-all fails, and so does a rare type with no catch-all — they
    are two different drifts and each still fails without the other."""
    assert CARDINALITY_RE.match(
        khr.edge_type_cardinality(dist, previous=previous)).group(1) == "FAIL"


def test_cardinality_fail_is_report_output_and_still_exits_zero(tmp_path, monkeypatch):
    """The verdict is printed, not alarmed: a drifted store prints FAIL in the
    report and exits EXIT_OK with no alert, so `_alarms()`'s four conditions
    stay the only ones that move the exit code."""
    root = tmp_path / "facts"
    out = tmp_path / "out"
    _write(root, "Pile", "state", [{"fact": "fresh claim", "event_date": _iso(1)}])
    monkeypatch.setenv("HOME", str(tmp_path))
    edges = _drifted_edges()
    # Floor at the store's own count. A cardinality FAIL must still exit 0, and since
    # #3222 an unseeded floor is itself an alarm — which would make this node pin the
    # floor instead of the cardinality verdict.
    _seed_graph_floor(tmp_path, monkeypatch, active_edges=len(edges))
    monkeypatch.setattr(khr, "_kg_store",
                        lambda: _FakeStore(edges, {"edges_active": len(edges),
                                                   "edges_total": len(edges)}))
    monkeypatch.setattr(khr, "fact_duplicate_stats",
                        lambda: {"unavailable": True, "reason": "store faked in test"})
    alerts: list = []
    monkeypatch.setattr(khr, "_alert", lambda alarms, path: alerts.append(alarms))
    monkeypatch.setattr(sys, "argv", ["knowledge-health-report.py",
                                      "--facts-dir", str(root),
                                      "--output-dir", str(out)])

    rc = khr.main()

    assert rc == khr.EXIT_OK
    assert alerts == []
    text = next(out.glob("knowledge-health-*.md")).read_text()
    m = CARDINALITY_RE.search(text)
    assert m is not None and m.group(1) == "FAIL"
    assert "informs (1)" in text and "mentions is 60.0%" in text


def test_alarms_take_no_edge_type_input():
    """Pinned by signature: `_alarms()` cannot see the type distribution, so no
    cardinality verdict can reach the exit code through it.

    The forbidden topic is the pin, not the arity — #3849 clause 4 legitimately
    grew this signature by `index_ghosts`, and a parameter named for an edge type
    or a cardinality share still cannot join it. The cardinality verdict stays a
    printed FAIL and `_alarms()` stays unable to see what it is printed from.
    """
    _alarm_params(forbidding=("edge", "type", "cardinal"))
    # Floor at the store's own count, so the empty list below is the cardinality verdict
    # staying out of the alarms and not #3222's floor alarm going off unremarked.
    assert khr._alarms({"edges_active": 100}, {}, 0, 100) == []


# ── #1596: the conflicts_with resolution trace is counted, and counted only ───
#
# `fact_resolve_apply` has written a `conflicts_with` trace onto each loser since
# #1544, and nothing anywhere counted the records that carry one, so the only
# answer to "is the resolve path being used, and is the number rising?" was a
# hand-run grep over ~32,000 fact files. The live corpus measures 0 today —
# `contradiction_trace_coverage` over ~/lloyd-data/_pipeline/vault-derived/facts
# returned (0, 118,343) on 2026-09-28, over 12,483 entity dirs, with
# `stale_coverage` returning (2, 118,336) on the same load as the control that says
# the walk really read the facts. A line whose first job is to print a real zero is
# a measurement, so it prints its denominator beside its count (#841/#1543) and it
# never moves the exit code.

TRACE_COVERAGE_RE = re.compile(
    r"Fact records carrying a `conflicts_with` resolution trace \| "
    r"([\d,]+) of ([\d,]+) fact records")

#: The #3849 Index-vs-tree reconciliation row, matched by its own label so a claim
#: about it cannot be satisfied by some other cell of the same Hygiene table.
GHOST_ROW_RE = re.compile(
    r"\| Index rows with no file or directory on the tree \| ([^|]*) \|")


def _settled_pair(root: Path, *, traced: bool) -> Path:
    """One entity, two records: a winner and a loser `fact_resolve_apply` settled.

    The loser carries `invalid_at` because the mark and the trace are one write, so
    a counter that walked only ACTIVE facts would report 0 over a corpus made of
    nothing but resolutions — the failure mode this fixture's shape exists to catch.
    `traced=False` is the same pair with the trace key stripped: the state the live
    corpus is in, and the state that must still print a number.
    """
    loser = {"fact": "the feature is disabled", "confidence": 0.5,
             "created_at": _iso(30), "invalid_at": _iso(1),
             "invalid_reason": "fact_resolve_apply: opposing_terms:enabled/disabled"}
    if traced:
        loser[khr.CONTRADICTION_TRACE_KEY] = {
            "type": "conflicts_with", "entity": "Lloyd",
            "file": "Lloyd/Lloyd-state.md", "fact_id": "stat-001",
            "fact": "the feature is enabled", "confidence": 0.9,
            "reason": "opposing_terms:enabled/disabled", "resolved_at": _iso(1)}
    return _write(root, "Lloyd", "state", [
        {"fact": "the feature is enabled", "confidence": 0.9, "created_at": _iso(2)},
        loser])


def _hygiene_report(entities: dict) -> str:
    """The report with the Hygiene section rendered and the trace line measured."""
    return khr.generate_report(
        khr.compute_entity_stats(entities),
        khr.compute_relationship_stats([], entities),
        [],
        khr.find_stale_facts(entities, NOW, THRESH),
        NOW,
        hygiene=_clean_hygiene(),
        stale_unevaluable=khr.stale_coverage(entities),
        trace_coverage=khr.contradiction_trace_coverage(entities))


def test_one_traced_loser_in_a_corpus_reports_one(tmp_path):
    """Clause 2: one traced loser plus untraced records reports 1, in the report."""
    root = tmp_path / "facts"
    _settled_pair(root, traced=True)
    # A record whose TEXT merely mentions the key is the live corpus's only `
    # conflicts_with` hit (SkillDAG-state.md is prose about the paper's own edge
    # vocabulary), so it is the control: counted, the number would be 2 not 1.
    _write(root, "SkillDAG", "state",
           [{"fact": "the paper's conflicts_with edge type", "created_at": _iso(3)}])
    entities = khr.load_entities(root)
    loser = [f for f in entities["Lloyd"][0]["facts"]
             if f["fact"] == "the feature is disabled"][0]
    assert not khr.is_fact_active(loser), (
        "the trace must sit on a retired record: it only ever exists on the loser "
        "of a pair, which the same write just invalidated")
    assert khr.contradiction_trace_coverage(entities) == (1, 3), (
        "counted once, over every record whether active or retired, and not out of "
        "a fact's text")
    m = TRACE_COVERAGE_RE.search(_hygiene_report(entities))
    assert m is not None, "the report prints no resolution-trace line at all"
    assert (m.group(1), m.group(2)) == ("1", "3"), m.groups()


def test_an_untraced_corpus_prints_zero_beside_its_label(tmp_path):
    """Clause 3, zero half: 0 renders as a measurement, not as an absent row."""
    root = tmp_path / "facts"
    _settled_pair(root, traced=False)
    entities = khr.load_entities(root)
    assert khr.contradiction_trace_coverage(entities) == (0, 2), (
        "the settled pair with its trace key stripped reads 0: the counter keys on "
        "the field, never on `invalid_at`, which the live corpus holds 115,911 of")
    m = TRACE_COVERAGE_RE.search(_hygiene_report(entities))
    assert m is not None, "a zero must still print the line"
    assert (m.group(1), m.group(2)) == ("0", "2"), m.groups()
    assert "not measured" not in m.group(0)


def test_the_trace_line_never_moves_the_alarm_exit_code(tmp_path, monkeypatch):
    """Clause 3, end to end: a corpus holding a real resolution exits EXIT_OK,
    posts no alarm, and `_alarms()` has no parameter able to carry the number.

    The alarm floor is seeded at the count the faked store reports (53,416), so the
    degraded-edge comparison runs and finds nothing and the exit code under test is
    about the trace and nothing else. Before #3222 this node rode an absent floor, which
    the report read as "no opinion"; that same absence is now an alarm, so the floor has
    to be a real one.

    The signature half of the proof names the trace rather than counting arguments:
    #3849 clause 4 added `index_ghosts` to `_alarms()` on purpose, so an arity
    equality here would have gone red on a legal input while saying nothing about a
    traced record. A parameter named for a trace or a `conflicts_with` count is still
    refused, which is the thing this node forbids, and the faked store below keeps
    the ghost row itself printing its not-measured reason rather than a count.
    """
    root = tmp_path / "facts"
    out = tmp_path / "out"
    _settled_pair(root, traced=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    _seed_graph_floor(tmp_path, monkeypatch, active_edges=53416)
    monkeypatch.setattr(khr, "_kg_store", lambda: _FakeStore(
        [{"source": "Lloyd", "target": "Other", "type": "uses"}],
        {"edges_active": 53416, "edges_total": 53416}))
    monkeypatch.setattr(khr, "fact_duplicate_stats",
                        lambda: {"unavailable": True, "reason": "store faked in test"})
    alerts: list = []
    monkeypatch.setattr(khr, "_alert", lambda alarms, path: alerts.append(alarms))
    monkeypatch.setattr(sys, "argv", ["knowledge-health-report.py",
                                      "--facts-dir", str(root),
                                      "--output-dir", str(out)])

    rc = khr.main()

    assert rc == khr.EXIT_OK, f"a traced record moved the exit code: rc={rc}"
    assert alerts == []
    text = next(out.glob("knowledge-health-*.md")).read_text()
    m = TRACE_COVERAGE_RE.search(text)
    assert m is not None and m.group(1) == "1", text
    # The prose above claims the faked store leaves the #3849 row unmeasured, so the
    # row is read here rather than trusted: `_FakeStore` carries `edges` and `stats()`
    # and nothing else, which is exactly the half-read store the row must refuse to
    # print `0` for. A store-shaped fixture that made the reconciliation come out
    # clean would silently retire clause 2's not-measured arm from every end-to-end
    # node in this file.
    ghost = GHOST_ROW_RE.search(text)
    assert ghost is not None, (
        "the #3849 Index-vs-tree reconciliation row is missing from a full run of "
        "`main()` — it prints on every run, zero and failure alike")
    assert "not measured" in ghost.group(0) and "AttributeError" in ghost.group(0), (
        f"the row did not name the store failure it hit: {ghost.group(0)}")
    _alarm_params(forbidding=("trace", "conflicts"))


# ── clause 5 (#1817): the counter has to see the writer that actually runs ────
# Everything above feeds the counter a corpus this file wrote by hand. That is the
# right shape for testing the counter and exactly why the line could read
# `0 of 119,167 fact records` while a daily job condemned facts: nothing in this file
# had ever asked what the improve loop's own write looks like to the report. So this
# node runs the real writer into a temp root and hands the report THAT root.

def test_the_daily_writer_s_mark_is_counted_by_the_report(tmp_path, monkeypatch):
    """One `confidence` apply by the improve loop is traced >= 1 to the report.

    Crosses the boundary the nightly line is built on: `agent_mcp.fact_improvement`
    writes the markdown, `knowledge-health-report.py` reads it back through its own
    loader. Before #1817 the pair was one-directional — the writer marked
    `invalid_at` through a text match with no extras, so the counter had nothing to
    find and the line measured a population the only writer that runs could not move.
    """
    import test_fact_improvement_confidence_trace as writer
    fi = writer.fi

    root = writer._built_tree(tmp_path, monkeypatch, list(writer._RECORDS))
    planned = fi.plan_entity("Idcol")
    action = next(a for a in planned["actions"] if a["kind"] == "confidence")
    result = fi.apply_action(action, writer._iso(1))
    assert result["expired_count"] == 1 and result["traces_written"] == 1, result

    # The report's OWN loader, pointed at the root the writer just wrote — not this
    # file's `_write`, which would only prove the counter matches this file's shape.
    entities = khr.load_entities(root)
    traced, total = khr.contradiction_trace_coverage(entities)
    assert total == 4, f"the report lost records on read: {total}"
    assert traced == 1, (
        f"the writer left a trace and the counter found {traced}: the two halves "
        "disagree about what a resolution record looks like")
    # And it is the invalidated record that carries it, so the denominator the line
    # prints (`of N fact records`) and the numerator are the same population.
    marked = [f for groups in entities.values() for group in groups
              for f in group["facts"] if f.get("invalid_at")]
    assert len(marked) == 1 and marked[0].get("conflicts_with"), marked

# ---------------------------------------------------------------------------
# #2475: the section reports TWO ages — how old the fact's CONTENT is (claim age, the
# selector's own `age_days`) and how old the RECORD is (its own `created_at`, nothing else).
#
# The reason is measured, not stylistic. Stale went 21,341 (2026-10-05) → 24,234 (2026-10-09),
# +13.5% in four days, read as a standing instruction to review 24k facts. Probed through the
# shipped selectors on 2026-10-09 over 142,362 active facts, the section total reproduced
# exactly (24,234) and split as: rows whose own `created_at` was older than the window, 0;
# rows recorded inside the window carrying an old `event_date`, 24,234. 100% of the population
# had arrived already stale, and 1,486 facts created since 10-08 were stale on arrival
# (knowledge/feeds/youtube-uncategorized.md 523, knowledge/tools/openclaw/prs.md 332,
# knowledge/tools/isaaclab/prs.md 298) against a +1,084 overnight delta. The trend was feed
# volume, and the number said "review 24k facts".
#
# Deliberately NOT asserted anywhere below: a number from the live store, and any rule about
# the 2026-09-23 stamp cohort. `find_stale_facts` skips cohort rows (#2179, `c6566e8d`), so the
# cohort enters neither count — now, nor on 2026-11-22 when its stamp date would cross the
# window, which is why the item's "3.4x in one night" is refuted by shipped code and the nodes
# above are what keep it refuted.
# ---------------------------------------------------------------------------

def test_a_fact_recorded_this_week_carries_both_ages_and_they_differ(tmp_path):
    """Clause 1: one fact recorded 2 days ago about an event 200 days old is stale on its
    CLAIM (200 days) and young on its RECORD (2 days), and the row exposes both.

    Before the split the row carried `age_days` alone, so the 2-day age was not in the data
    and the section could print only the claim. Recomputing it downstream is not the same as
    exposing it: `record_age_days` deliberately ignores `event_date` and does NOT let a newer
    `valid_at` re-base it — a fact whose claim was re-dated last week is still a record that
    has been sitting unrevisited for 200 days — and a consumer that derived the second age by
    hand would be free to apply the re-base out of habit, which is how one axis silently
    becomes the other again.

    The unparseable-`created_at` half is the other edge, and it is #841's rule carried into
    the new axis: no record age, specifically None rather than 0. Zero asserts that the record
    is new, which is a claim about the record that no one is entitled to make.
    """
    root = tmp_path / "facts"
    _write(root, "Ingest", "state", [
        {"fact": "shipped in 2024", "created_at": _iso(2), "event_date": _iso(200)},
    ])
    _write(root, "UndatedRecord", "state", [
        {"fact": "no created_at at all", "event_date": _iso(200)},
    ])
    entities = khr.load_entities(root)

    stale = khr.find_stale_facts(entities, NOW, THRESH)

    assert len(stale) == 2, stale
    by_preview = {s["preview"]: s for s in stale}
    arrived = by_preview["shipped in 2024"]
    assert arrived["age_days"] == 200, "the claim ages on the oldest usable date"
    assert arrived["record_age"] == 2, "the record is two days old and the row says so"
    assert arrived["age_days"] > THRESH > arrived["record_age"], (
        "the two axes must straddle the window for this row to make its point")
    unseen = by_preview["no created_at at all"]
    assert unseen["age_days"] == 200 and unseen["record_age"] is None, unseen

    # The axis itself, measured on facts that never went near a file.
    assert khr.record_age_days({"created_at": _iso(2)}, NOW) == 2
    assert khr.record_age_days({}, NOW) is None
    assert khr.record_age_days({"created_at": "no such date"}, NOW) is None, \
        "an unparseable created_at is UNSEEN, not zero"
    # No `valid_at` re-base: the record's age is the record's, whatever the claim was redated to.
    assert khr.record_age_days({"created_at": _iso(200), "valid_at": _iso(1)}, NOW) == 200
    # No `event_date` either: an old event does not make the record old.
    assert khr.record_age_days({"created_at": _iso(3), "event_date": _iso(400)}, NOW) == 3


def _states(split: dict) -> dict:
    """{the three states} of a split, dropping #2674's sub-count.

    `record_aged_on_stamp_date` is a breakdown of `record_aged`, not a fourth state,
    so the nodes that pin this dict by exact equality read it through here. The sum
    invariant lives on `STALE_AGE_KEYS`, which excludes the sub-count by
    construction — that difference IS the difference between annotating a bucket and
    partitioning it.
    """
    return {k: split[k] for k in khr.STALE_AGE_KEYS if k in split}


def test_the_split_counts_two_halves_that_sum_to_the_total(tmp_path):
    """Clause 2: a corpus holding one arrived-stale fact, one that rotted in place and one
    whose record age cannot be established splits 1 / 1 / 1, and the counts sum to the total.

    The sum IS the clause. A split that dropped a row or double-counted one would be worse
    than the undifferentiated number it replaced, because it would look audited — so the
    partition is checked against `find_stale_facts`' own output on every shape available
    here: the three-way corpus, an empty corpus, and a record aged exactly to the boundary,
    where the selector's operator is `>=` (#841 clause 1) so `record_age == THRESH` is rotted
    and one day younger is not.

    The live reading this shape reproduces — 24,234 arrived and 0 rotted, measured
    2026-10-09 — is NOT asserted, and that is deliberate: this file cannot read the live
    vault, and pinning a figure the store moves out of every night would make whoever ran
    the nightly job the owner of a fixture. What is pinned is the SHAPE that measurement had,
    including the part a naive clause would have forbidden — the rot half legitimately zero.
    """
    root = tmp_path / "facts"
    _write(root, "Ingest", "state", [
        {"fact": "old video digested this week", "created_at": _iso(2), "event_date": _iso(400)},
    ])
    _write(root, "Rot", "state", [
        {"fact": "went unrevisited since it was written", "created_at": _iso(90),
         "event_date": _iso(90)},
    ])
    _write(root, "Unseen", "state", [
        {"fact": "no created_at to date the record by", "event_date": _iso(400)},
    ])
    stale = khr.find_stale_facts(khr.load_entities(root), NOW, THRESH)

    assert len(stale) == 3, stale
    split = khr.stale_age_split(stale)
    assert _states(split) == {khr.STALE_ARRIVED_KEY: 1, khr.STALE_ROTTED_KEY: 1,
                     khr.STALE_RECORD_UNSEEN_KEY: 1}, split
    assert sum(split[k] for k in khr.STALE_AGE_KEYS) == len(stale), \
        "the halves must account for every row"

    line = next(ln for ln in _stale_section(_report(
        khr.load_entities(root))).splitlines() if "STALE_AGE_SPLIT" in ln)
    assert "1 arrived already stale" in line, line
    assert "1 where" in line and "the rot signal" in line, line
    assert "1 with no parseable" in line, line

    # Boundary, on the selector's own `>=`: exactly the window is rot, one day short is not.
    assert khr.stale_age_split([{"age_days": 900,
                                 "record_age": THRESH}])[khr.STALE_ROTTED_KEY] == 1
    assert khr.stale_age_split([{"age_days": 900,
                                 "record_age": THRESH - 1}])[khr.STALE_ARRIVED_KEY] == 1

    # An empty corpus splits to three zeros and the line still prints, so "no stale facts"
    # and "no split shipped" stay two different readings of the section.
    empty = khr.stale_age_split([])
    assert _states(empty) == {khr.STALE_ARRIVED_KEY: 0, khr.STALE_ROTTED_KEY: 0,
                     khr.STALE_RECORD_UNSEEN_KEY: 0}, empty
    assert sum(empty[k] for k in khr.STALE_AGE_KEYS) == 0
    assert "0 arrived already stale" in khr._stale_age_split_line([])

    # All-ingest, the live store's shape today: the rot half is 0 and that IS the report.
    all_arrived = [{"age_days": 400, "record_age": 1}, {"age_days": 250, "record_age": 5},
                   {"age_days": 90, "record_age": THRESH - 1}]
    assert _states(khr.stale_age_split(all_arrived)) == {khr.STALE_ARRIVED_KEY: 3,
                                               khr.STALE_ROTTED_KEY: 0,
                                               khr.STALE_RECORD_UNSEEN_KEY: 0}, \
        "a zero rot count must survive the split intact: it is the finding, not a gap"


def test_the_section_header_names_which_age_the_total_is_and_which_is_rot(tmp_path):
    """Clause 3: the label beside the total says the total is CLAIM age and the count beside
    it is the rot signal, so the number cannot be read on its own as a review backlog.

    The section already stated the rule — "oldest usable date … re-based by `valid_at`" — and
    the number was still read as an instruction to review 24k facts, because a rule line
    describes a function while a skimmer reads a count. So what is pinned here are words that
    name the AXIS and say which of the two numbers is about the store going bad, inside the
    section that holds the count, not in a docstring somebody has to open.

    Both label constants have to appear in the section's own source: the header, the split
    line and this test are three readers of the same two phrases, and the constant is what
    keeps them from drifting into three different claims about one number.
    """
    root = tmp_path / "facts"
    _write(root, "Ingest", "state", [
        {"fact": "old video digested this week", "created_at": _iso(2), "event_date": _iso(400)},
    ])
    section = _stale_section(_report(khr.load_entities(root)))
    flat = " ".join(section.split())

    assert khr.STALE_CLAIM_AGE_LABEL in flat, section[:600]
    assert khr.STALE_RECORD_AGE_LABEL in flat, section[:600]
    assert "the rot signal" in flat, "the label has to say WHICH count is about rot"
    assert "feed volume" in flat.lower(), "and which one is about ingest"

    script_src = (ROOT / "scripts/memory/knowledge-health-report.py").read_text(encoding="utf-8")
    section_src = script_src[script_src.index("# --- Section 6: Stale Facts ---"):
                             script_src.index("# --- Section 7")]
    for label in ("STALE_CLAIM_AGE_LABEL", "STALE_RECORD_AGE_LABEL"):
        assert label in section_src, f"the section never uses {label}"
    # #2674 added a second argument — the cohort the section already computed — so the
    # pin matches the call by its first argument and its closing paren rather than by
    # an exact string that a legitimate extra argument would break.
    assert "_stale_age_split_line(stale_facts, stamp_cohort)" in section_src, (
        "the split is not printed by the section that prints the total with the cohort "
        "that explains it, so the stamp sub-count cannot name its date")


def test_the_report_skill_describes_the_shipped_stale_semantics():
    """Clause 4: the skill that tells a job what "stale facts" means says what the code does,
    and names the record-age half.

    The shipped bullet read `(>60 days old,no valid_at update)`, which is wrong twice over and
    each wrong half has a cost. `valid_at` does not EXEMPT a fact — a newer one re-bases the
    clock forward, and a fact with no `valid_at` at all still ages on the date it carries; that
    is #841's whole finding, and a procedure that believes the exempting version expects facts
    to disappear from the count rather than be re-dated. And the bullet named one count where
    the report now prints two, so the number an operator relays onward was the claim-age one
    while they believed they were relaying a rot signal.

    Read through `vault_root()` like `tests/test_retention_sweep.py` reads its own skill node,
    which is the process boundary this clause crosses: the file lives in the vault tree, the
    semantics live in this script, and nothing in the code can fail when the prose drifts. The
    assertions are therefore against the shipped CONSTANTS and the shipped line label, not
    against phrases invented for the test — a skill that rewords itself in prose that still
    carries the same two facts stays green here, and a skill that reverts to the exempting
    wording does not.

    Deliberately not asserted: the morning-briefing claim on this skill's Notes line (#6,
    retired by #1508). That is owed 2 on #2475 — a separate ruling on a separate sentence, and
    pinning it here would decide it.
    """
    import app.data_root as _dr

    skill = _dr.vault_root() / "skills" / "knowledge-health-report" / "SKILL.md"
    if not skill.is_file():
        pytest.skip(f"the vault skill is not reachable from here: {skill}")
    lines = skill.read_text(encoding="utf-8").splitlines()

    # The stale bullet, taken WHOLE — the bullet is wrapped across eight lines, so reading one
    # line would grade a fragment and pass on whichever half happened to hold the phrase. The
    # span runs to the next bullet or heading, so a neighbouring bullet cannot satisfy the words
    # and the bullet cannot dodge the check by rewrapping.
    start = next(i for i, ln in enumerate(lines)
                 if ln.strip().startswith("- **Stale facts**"))
    end = next((i for i in range(start + 1, len(lines))
                if lines[i].startswith(("- ", "#", "\n"))), len(lines))
    bflat = " ".join(" ".join(lines[start:end]).split())

    assert "no valid_at update" not in bflat, (
        f"the exempting wording is back, and it is not what the code does: {bflat[:200]}")
    assert "oldest usable date" in bflat.lower(), bflat[:200]
    assert "re-base" in bflat.lower() or "re-based" in bflat.lower(), (
        "the bullet must say what valid_at actually does to the clock")
    assert "exempt" in bflat.lower(), (
        "and must say it does NOT exempt, since that is the belief being corrected")
    # The two axes, named the way the report names them.
    script_src = (ROOT / "scripts/memory/knowledge-health-report.py").read_text(encoding="utf-8")
    for token in ("claim age", "record age", "STALE_AGE_SPLIT"):
        assert token in bflat.lower() or token in bflat, f"{token} missing: {bflat[:200]}"
        assert token in script_src, (
            f"the skill tells a job to read {token!r}, which the report never prints")
    assert "rot" in bflat.lower(), "the record-age half has to be identified as the rot signal"
    assert "ingest" in bflat.lower(), "and the claim-age half as the ingest-driven one"
    # The numbers the skill quotes are the ones the measured split produced, not invented.
    assert "24,234" in bflat and "0" in bflat, bflat[:300]


# ══════════════════════════════════════════════════════════════════════════════
# #2674 — the stamp-dated part of the rot count, before 2026-11-22
#
# `record_age` turning 60 is the rot signal, and on one night 12,737 rows cross it
# for a reason that is not decay: the 2026-09-23 re-derivation stamp (#2179) turns 60
# days old on 2026-11-22. The live figures measured 2026-10-13: 25,814 stale rows,
# `stale_age_split` → {arrived_stale 25,814, record_aged 0, record_age_unseen 0}, and
# exactly 12,737 of the stale rows carry `created_at` on the cohort date. Left alone,
# the Stale Facts section reads that as one night of decay — #2475's own misread
# arriving one bucket over. These nodes pin the ANNOTATION: the rotted count keeps
# every row, and names how much of it the rebuild is responsible for.
#
# The process boundary is the section: `generate_report` measures the cohort once for
# its own STALE_STAMP_COHORT line and now hands that same measurement to
# `_stale_age_split_line`, so the date in the sub-count is the date in the cohort line
# rather than a second reading that can disagree with it.
# ══════════════════════════════════════════════════════════════════════════════

#: The re-derivation stamp, 200 days before this file's fixed clock, so a row created
#: on it is already rotted and the crossing itself is not what a node has to simulate.
STAMP_DAY = (NOW - timedelta(days=200)).date().isoformat()
#: A claim old enough to be stale on `event_date` whatever its record age is.
_STAMP_EVENT_DAY = (NOW - timedelta(days=300)).date().isoformat()


def _stamp_corpus(with_cohort: bool = True) -> dict:
    """Two stale rows, one stamped and one genuinely aged, plus the cohort if asked.

    `with_cohort=False` is the hand-written case `stale_stamp_cohort` refuses: with a
    thousand rows less in it no date clears `STALE_DOMINANT_DATE_FLOOR`, so there is
    no cohort to attribute anything to.

    The stamped row carries an `event_date`, which is what keeps it a STALE ROW rather
    than a cohort member — `_in_stamp_cohort` excludes an undated stamped fact from the
    stale list altogether, and a row that is not in the list cannot be rotted. The
    aged row is dated by nothing but a `created_at` on its own calendar day, which is
    the shape of real decay.
    """
    entities = {
        "Stamped": [{"category": "state", "facts": [
            {"fact": "the run wrote 41 documents",
             "created_at": f"{STAMP_DAY}T04:24:54+00:00",
             "event_date": _STAMP_EVENT_DAY, "status": "active"}]}],
        "GenuinelyAged": [{"category": "state", "facts": [
            {"fact": "an entity graph restored to 12,131 relationships",
             "created_at": _iso(300), "status": "active"}]}],
    }
    if with_cohort:
        entities["Rebuilt"] = [{
            "category": "state",
            "facts": [{"fact": f"re-derived row {n}",
                       "created_at": f"{STAMP_DAY}T00:00:0{n % 10}+00:00",
                       "status": "active"} for n in range(COHORT)]}]
    return entities


def _tagged_stale(with_cohort: bool = True) -> list[dict]:
    return khr.find_stale_facts(_stamp_corpus(with_cohort), NOW, THRESH)


def test_every_stale_row_is_tagged_with_whether_its_own_created_at_is_the_stamp_date():
    """Clause 1: the tag is on every row, and it is that ROW's date, not the cohort's.

    Two stale rows, both rotted, one stamped and one not: a cohort that named the
    whole rotted bucket as rebuild provenance would be the same error in the other
    direction, so the tag is per row and the split's sub-count is what sums it.

    `False` without a cohort is not a claim that the row is decay — with no dominant
    date there is nothing to attribute to — and a row whose `created_at` will not
    parse is `False` for the same reason it is `None` in `record_age`.
    """
    rows = _tagged_stale()
    assert len(rows) == 2, rows
    assert all(khr.STALE_STAMP_TAG_KEY in r for r in rows), (
        "a row without the tag is indistinguishable from a row the selector decided "
        "is not stamped")
    by_entity = {r["entity"]: r for r in rows}
    assert by_entity["Stamped"][khr.STALE_STAMP_TAG_KEY] is True
    assert by_entity["GenuinelyAged"][khr.STALE_STAMP_TAG_KEY] is False
    assert all(r["record_age"] >= THRESH for r in rows), (
        "both rows are rotted, so the sub-count is the only thing separating them")

    # No cohort: the same two rows, and the tag is False on both rather than missing.
    uncohorted = {r["entity"]: r for r in _tagged_stale(with_cohort=False)}
    assert khr.stale_stamp_cohort(_stamp_corpus(False)) is None, (
        "the corpus meant to have no dominant date grew one, so the False below is "
        "not testing the branch it names")
    assert all(r[khr.STALE_STAMP_TAG_KEY] is False
               for r in uncohorted.values()), uncohorted


def test_the_selector_measures_the_cohort_once_per_call_not_once_per_stale_row():
    """Clause 1's other half, and the one a future edit is most likely to break.

    Reading the cohort per row would re-scan every active record for every stale row —
    25,814 × 153,528 on the live store. `find_stale_facts` measures it once above the
    walk; this counts the calls to prove the tag came from that measurement.
    """
    calls = []
    real = khr.stale_stamp_cohort

    def counting(entities):
        calls.append(1)
        return real(entities)

    khr.stale_stamp_cohort = counting
    try:
        rows = khr.find_stale_facts(_stamp_corpus(), NOW, THRESH)
    finally:
        khr.stale_stamp_cohort = real
    assert len(rows) == 2 and len(calls) == 1, (
        f"the cohort was measured {len(calls)} times for a call returning "
        f"{len(rows)} stale rows; per-row measurement is O(stale x active)")


def test_the_stamp_sub_count_is_inside_the_rotted_state_and_the_states_still_sum():
    """Clause 2: a breakdown of one bucket, not a fourth bucket.

    The three states still account for every row passed in — the sum #2475 shipped and
    `_stale_age_split_line` asserts is taken over `STALE_AGE_KEYS`, which excludes this
    key by construction. And the sub-count cannot exceed the bucket it describes, which
    is what stops a tag landing on an arrived-stale row from being read as rot.
    """
    rows = _tagged_stale()
    split = khr.stale_age_split(rows)
    assert split[khr.STALE_ROTTED_STAMP_KEY] == 1
    assert split[khr.STALE_ROTTED_KEY] == 2
    assert sum(split[k] for k in khr.STALE_AGE_KEYS) == len(rows), (
        "the states stopped accounting for every row")
    assert split[khr.STALE_ROTTED_STAMP_KEY] <= split[khr.STALE_ROTTED_KEY]

    # A stamped tag on a row that is NOT rotted must not reach the sub-count: it is
    # counted where it belongs (arrived already stale) and simply not attributed.
    arrived = [{khr.STALE_STAMP_TAG_KEY: True, "age_days": 400, "record_age": 1}]
    s2 = khr.stale_age_split(arrived)
    assert s2[khr.STALE_ARRIVED_KEY] == 1
    assert s2[khr.STALE_ROTTED_STAMP_KEY] == 0
    assert sum(s2[k] for k in khr.STALE_AGE_KEYS) == 1


def test_the_rot_line_names_the_stamp_date_and_says_the_residual_is_the_decay_signal():
    """Clauses 3 and 4, together: rot 2, of which 1 is the rebuild.

    Asserted on the printed line rather than on a dict, because the line is the whole
    deliverable — it is what the nightly report writes and what a reader on 2026-11-22
    will either be told or not be told. The date has to be the cohort's own
    (`cohort['date']`, the date `flip_date` is derived from), and the sentence has to
    say both halves: the sub-count is rebuild provenance, the residual is decay.

    The residual is a NUMBER here as of #2930, not the phrase #2674 shipped ('the
    residual is the decay signal'), which is satisfied by a line that attributes nothing
    at all — and this corpus's residual is 1, the `GenuinelyAged` row. The parenthesis
    the clause opens is asserted closed, which is #2674's own unresolved review advisory
    (SM_20261014_014419): every assertion in this node was satisfiable by the shipped
    line, whose parenthesis never closed.
    """
    rows = _tagged_stale()
    cohort = khr.stale_stamp_cohort(_stamp_corpus())
    line = khr._stale_age_split_line(rows, cohort)
    assert f"2 where {khr.STALE_RECORD_AGE_LABEL} itself passes {THRESH} days" in line, line
    assert f"of which 1 share the {STAMP_DAY} re-derivation stamp" in line, line
    assert "rebuild provenance, not decay" in line, line
    assert "the residual 1 is the decay signal" in line, line
    assert _balanced(line), f"an unclosed parenthesis is the #2674 defect: {line}"
    assert f"2 where {khr.STALE_RECORD_AGE_LABEL} itself passes {THRESH} days —" in line, (
        "the clause must sit inside the rotted figure, not after the sentence")


def test_the_clause_prints_on_a_partial_attribution_and_is_silent_with_no_cohort():
    """Clause 4's second half, and the case the crossing day itself is NOT.

    No cohort — the hand-written corpus, or a store whose `created_at` dates are
    genuinely spread — prints the rot figure with no clause and does not raise: the
    line is byte-identical to what it printed before this sub-count existed. The
    third case below is the one that matters from 2026-11-23: a cohort, and rotted
    rows it cannot name. #2674 shipped this case with the residual named as a phrase,
    because at the time the rows it could not name were the 2026-09-24…09-30 rebuild
    tail (20,104 of them as-of 2026-11-29, measured 2026-10-17), every one of them
    under the share gate; #2930 names that tail, so what the residual states now is
    what is genuinely left over. Either way silence would present a stamp cohort and its
    residue as one undifferentiated rise, so the clause prints and counts the remainder.
    """
    rows = _tagged_stale(with_cohort=False)
    line = khr._stale_age_split_line(rows)
    assert "of which" not in line, line
    assert f"2 where {khr.STALE_RECORD_AGE_LABEL} itself passes {THRESH} days" in line, line

    # A cohort given, nothing attributed: nothing to say, and the line is unchanged.
    cohort = khr.stale_stamp_cohort(_stamp_corpus())
    plain = [{"age_days": 400, "record_age": 400}]
    assert (khr._stale_age_split_line(plain, cohort)
            == khr._stale_age_split_line(plain)), (
        "a cohort with no stamped rows changed the line, which is the no-cohort case's "
        "contract as much as the cohort case's")

    # Partial: one stamped, two genuinely rotted, all inside a real cohort corpus.
    mixed = _tagged_stale() + [{khr.STALE_STAMP_TAG_KEY: False,
                                "age_days": 500, "record_age": 500}]
    partial = khr._stale_age_split_line(mixed, cohort)
    assert "of which 1 share" in partial and "the residual 2 is the decay signal" in partial, partial


def test_the_section_prints_the_sub_count_with_the_date_its_own_cohort_line_prints():
    """The boundary: one cohort measurement, two lines, no second reading.

    `generate_report` measures the cohort for STALE_STAMP_COHORT and passes the same
    dict to `_stale_age_split_line`. If the two lines ever disagree about which date is
    the stamp, the section argues with itself about provenance on the day the question
    matters most, so this asserts the end-to-end report rather than the helper.
    """
    section = _stale_section(_stamp_report(_stamp_corpus()))
    flat = " ".join(section.split())
    stamp_line = next(ln for ln in section.splitlines()
                      if ln.startswith("STALE_STAMP_COHORT"))
    cohort_date = re.search(r"`created_at: (\d{4}-\d{2}-\d{2})`", stamp_line).group(1)
    split_line = next(ln for ln in section.splitlines()
                      if ln.startswith("STALE_AGE_SPLIT"))
    assert f"of which 1 share the {cohort_date} re-derivation stamp" in split_line, (
        split_line[:400])
    assert "rebuild provenance, not decay" in flat
    assert "0 with no parseable" in split_line, (
        "the annotation must move nobody: both rotted rows carry a parseable "
        "`created_at` and stay in the rot bucket")


def test_the_skill_names_the_stamp_sub_count_of_the_rot_figure():
    """Clause 5: the bullet has to carry the sub-count, or the rise is carried onward.

    Task #60's prompt is this file, so on 2026-11-22 the model reads the bullet and the
    line. A bullet that still calls the second count flatly "the rot signal" invites a
    report saying 12,737 facts went stale overnight, which is the sentence this item
    exists to prevent.
    """
    import app.data_root as _dr
    src = (_dr.vault_root() / "skills" / "knowledge-health-report"
           / "SKILL.md").read_text(encoding="utf-8")
    i = src.index("- **Stale facts**")
    bullet = " ".join(src[i:src.index("\n-", i + 1)].split())
    assert "re-derivation stamp" in bullet, bullet[:400]
    assert "rebuild provenance" in bullet and "decay signal" in bullet, bullet[:400]
    assert "2026-11-22" in bullet, (
        "the bullet has to name the day the rot number stops being zero, or a reader "
        "meeting the rise has no way to expect it")


# ══════════════════════════════════════════════════════════════════════════════
# #2930 — the rebuild TAIL inside the rot count, before 2026-11-22
#
# #2674 named the rows carrying the 2026-09-23 stamp date and handed everything else
# in the rotted bucket to decay. The run that wrote that stamp did not stop at one
# midnight: measured 2026-10-17 as-of 2026-11-29, `find_stale_facts` returns 49,454
# rows and `stale_age_split` gives {arrived_stale 12,657, record_aged 36,797,
# record_age_unseen 0, record_aged_on_stamp_date 16,693} — and all 20,104 rotted rows
# the sub-count does not claim carry `created_at` on 2026-09-24…09-30 (6,981 / 3,517 /
# 2,979 / 2,651 / 2,011 / 1,317 / 648). Those same dates hold between 1,317 and 6,981
# ACTIVE rows each, which is 0.82% to 4.37% of the store's 159,914 active rows — every
# one under `STALE_DOMINANT_DATE_SHARE` 0.25 — so no day of that spill can be a cohort
# of its own, and as shipped the section calls 20,104 rebuild rows decay, with a
# parenthesis that never closes.
#
# These nodes pin the tail as an ANNOTATION, exactly as #2674 pinned the stamp date:
# `tail_dates` decides nothing about cohort membership, `record_aged_on_stamp_tail`
# sits beside the other sub-count and outside `STALE_AGE_KEYS`, and the line names
# both before naming a residual. The fixture's +7 date has to carry
# `STALE_DOMINANT_DATE_FLOOR` (1,000) active rows to be tail-attributed at all, which
# is why the corpus reuses `COHORT`.
# ══════════════════════════════════════════════════════════════════════════════

#: The day the re-derivation was still writing, and the day it had genuinely stopped:
#: one inside `STALE_STAMP_TAIL_DAYS`, one outside it. Both rows are past 60 days old
#: either way, so the crossing itself is not what a node has to simulate.
TAIL_DAY = (datetime.fromisoformat(STAMP_DAY)
            + timedelta(days=khr.STALE_STAMP_TAIL_DAYS)).date().isoformat()
PAST_TAIL_DAY = (datetime.fromisoformat(STAMP_DAY)
                 + timedelta(days=khr.STALE_STAMP_TAIL_DAYS + 1)).date().isoformat()


def _tail_corpus(tail_rows: int = COHORT, past_rows: int = 1,
                 with_cohort: bool = True, cohort_rows: int = COHORT,
                 fresh_rows: int = 0) -> dict:
    """A store stamped on the cohort date, on cohort date +7, and on +8.

    The three dates are the whole argument. `Rebuilt` is the cohort itself
    (`cohort_rows` undated rows, so the gate arms and `date_records` is a real number);
    `TailRebuilt` is the spill — `tail_rows` rows on cohort date +7, which is
    `STALE_STAMP_TAIL_DAYS` days later and must be named as the same rebuild;
    `LateDay` is `past_rows` rows on +8, one day past the window, which is the
    residual the line has to keep calling decay. `Stamped` carries its own
    `event_date`, so it survives as a stale row and is the one `created_on_stamp_date`
    row.

    `fresh_rows` pads the store with recent, dated, non-stale records — half on
    `NOW-30`, half on `NOW-31`, so neither of those dates can out-carry the stamp and
    become the dominant one. They sit in `active_total` and nowhere else, which is how a
    node holds the tail's own SHARE below `STALE_DOMINANT_DATE_SHARE` while the dominant
    date still clears it — the live shape, where the cohort is 62% of the store and no
    tail day reaches 5%.

    `tail_rows=0` is a corpus whose rebuild finished on the stamp day;
    `with_cohort=False` drops the dominant thousand rows so no date clears
    `STALE_DOMINANT_DATE_FLOOR`, which is the hand-written case with no cohort to
    attribute anything to.
    """
    fresh_days = [(NOW - timedelta(days=30)).date().isoformat(),
                  (NOW - timedelta(days=31)).date().isoformat()]
    entities = {
        "Stamped": [{"category": "state", "facts": [
            {"fact": "the run wrote 41 documents",
             "created_at": f"{STAMP_DAY}T04:24:54+00:00",
             "event_date": _STAMP_EVENT_DAY, "status": "active"}]}],
        "TailRebuilt": [{"category": "state", "facts": [
            {"fact": f"tail row {n}", "created_at": f"{TAIL_DAY}T00:00:0{n % 10}+00:00",
             "status": "active"} for n in range(tail_rows)]}],
        "LateDay": [{"category": "state", "facts": [
            {"fact": f"genuinely aged late row {n}",
             "created_at": f"{PAST_TAIL_DAY}T00:00:0{n % 10}+00:00",
             "status": "active"} for n in range(past_rows)]}],
    }
    if fresh_rows:
        entities["Fresh"] = [{"category": "state", "facts": [
            {"fact": f"fresh dated record {n}",
             "created_at": f"{fresh_days[n % 2]}T10:00:00+00:00",
             "event_date": fresh_days[n % 2], "status": "active"}
            for n in range(fresh_rows)]}]
    if with_cohort:
        entities["Rebuilt"] = [{
            "category": "state",
            "facts": [{"fact": f"re-derived row {n}",
                       "created_at": f"{STAMP_DAY}T00:00:0{n % 10}+00:00",
                       "status": "active"} for n in range(cohort_rows)]}]
    return entities


def _balanced(line: str) -> bool:
    """Does every parenthesis this line opens, it also close?

    #2674's own review (SM_20261014_014419, unresolved advisory) caught the shipped
    clause at substring level only, which is satisfied by a line whose parenthesis is
    never closed — and the shipped line's is not. Any node that pins this clause's
    PROSE has to check the balance too, or the same defect re-lands green.
    """
    return line.count("(") == line.count(")")


def test_a_rebuild_that_finished_on_the_stamp_day_has_no_tail():
    """Clause 1: a corpus stamped on ONE date gives `tail_dates == []`, not None and not
    an absent key, and every other key of the cohort dict is untouched.

    This is the regression rail on #2674's corpus: the nodes there hand
    `_stale_age_split_line` cohorts from `_stamp_corpus()`, whose only `created_at`
    dates are the stamp day and one row 100 days BEFORE it. A tail that invented a
    date from those would print a range over a rebuild that never happened.
    """
    cohort = khr.stale_stamp_cohort(_stamp_corpus())

    assert cohort is not None, "the fixture must arm the cohort gate first"
    assert cohort["tail_dates"] == [], cohort
    # The five shipped keys, byte for byte, still say what they said (#2674's pins).
    assert cohort["date"] == STAMP_DAY
    assert cohort["date_records"] == COHORT + 1
    assert cohort["cohort"] == COHORT
    assert cohort["active_total"] == COHORT + 2
    assert cohort["flip_date"] == (datetime.fromisoformat(STAMP_DAY)
                                   + timedelta(days=THRESH)).date().isoformat()


def test_the_tail_is_the_stamp_days_spill_and_stops_at_the_named_window():
    """Clause 1: cohort date +7 is `tail_dates`, +8 is not, and the window is a named
    constant rather than a number in the gate.

    +7 is the last day the item is willing to call the same run; +8 is where the
    store is back inside its ordinary ingest, so including it would start relabelling
    real decay as provenance — the error in the other direction, and the one that is
    harder to notice because it makes the rot figure look even cleaner.
    """
    assert khr.STALE_STAMP_TAIL_DAYS == 7, (
        "the window is the item's stated number: widening it relabels ingest as rebuild")

    cohort = khr.stale_stamp_cohort(_tail_corpus())

    assert cohort["date"] == STAMP_DAY
    assert cohort["tail_dates"] == [TAIL_DAY], (
        f"+7 in, +8 out, sorted: {cohort['tail_dates']}")
    assert cohort["flip_date"] == (datetime.fromisoformat(STAMP_DAY)
                                   + timedelta(days=THRESH)).date().isoformat()
    # The tail changed nothing about the cohort itself: membership is decided by
    # `date` alone, so the stale headline and the 2026-11-22 crossing are untouched.
    assert cohort["date_records"] == COHORT + 1
    assert cohort["cohort"] == COHORT
    assert cohort["active_total"] == 2 * COHORT + 2


def test_the_tail_is_gated_by_the_floor_alone_never_by_the_share():
    """Clause 1: the tail's gate is `STALE_DOMINANT_DATE_FLOOR`, NOT the share gate.

    The whole reason the tail exists is that no day of the live spill clears
    `STALE_DOMINANT_DATE_SHARE` — the largest, 2026-09-24, is 4.37% of active rows
    against a 25% gate. So a tail date must be admissible at a share a quarter of that
    gate, while a day under the floor is ordinary ingest and stays in the residual.
    The gate reads the same `day_counts` histogram the dominant date is decided on, so
    the floor means one number on both sides.
    """
    ent = _tail_corpus(cohort_rows=4 * COHORT, fresh_rows=8_000)
    small = (datetime.fromisoformat(STAMP_DAY)
             + timedelta(days=khr.STALE_STAMP_TAIL_DAYS - 1)).date().isoformat()
    # A same-window day holding four rows: inside the window, under the floor.
    ent["SmallDay"] = [{"category": "state", "facts": [
        {"fact": f"a day's ordinary writing {n}", "created_at": f"{small}T09:00:00+00:00",
         "status": "active"} for n in range(4)]}]

    cohort = khr.stale_stamp_cohort(ent)

    assert cohort is not None, "the dominant date must still arm the cohort"
    assert cohort["tail_dates"] == [TAIL_DAY], (
        f"the four-row day is under the floor and must not be named: {cohort['tail_dates']}")
    # The admissible tail sits far under the SHARE gate — that is the point, and it is
    # the live store's shape: 2026-09-24 carries 4.37% of active rows against a 25% gate.
    tail_share = COHORT / cohort["active_total"]
    assert tail_share < khr.STALE_DOMINANT_DATE_SHARE, (
        f"a corpus whose tail clears the share gate tests nothing: share={tail_share:.4f}")


def test_every_stale_row_is_tagged_with_whether_it_lands_on_the_rebuild_tail():
    """Clause 2: `find_stale_facts` carries `created_on_stamp_tail` on EVERY row it
    returns, true only for a row whose own `created_at` is one of the cohort's tail days.

    The +8 row is the one that matters: it is stale, it is rotted, it is three days
    from the tail, and it must be False. Naming it would be the item inventing the
    very misreading it exists to close.
    """
    rows = khr.find_stale_facts(_tail_corpus(), NOW, THRESH)
    by_fact = {r["preview"]: r for r in rows}

    assert all(khr.STALE_STAMP_TAIL_TAG_KEY in r for r in rows), \
        "every returned row carries the tag, True or False"
    assert by_fact["tail row 0"][khr.STALE_STAMP_TAIL_TAG_KEY] is True
    assert by_fact["genuinely aged late row 0"][khr.STALE_STAMP_TAIL_TAG_KEY] is False
    assert by_fact["the run wrote 41 documents"][khr.STALE_STAMP_TAIL_TAG_KEY] is False
    # The two tags are disjoint by construction: `date` and `tail_dates` never share a
    # day, so no row can be double-attributed and push the printed residual negative.
    assert not any(r[khr.STALE_STAMP_TAG_KEY] and r[khr.STALE_STAMP_TAIL_TAG_KEY]
                   for r in rows), [r["entity"] for r in rows
                                    if r[khr.STALE_STAMP_TAG_KEY]
                                    and r[khr.STALE_STAMP_TAIL_TAG_KEY]][:3]


def test_the_tail_tag_is_false_with_no_cohort_or_no_created_at():
    """Clause 2: no cohort, or a row whose `created_at` cannot be read, and the answer is
    False — and NOT a claim that the row is decay.

    Same refusal as the stamp tag, for the same reason: a corpus with no cohort has no
    tail to be on, and a row with no parseable `created_at` has no date to match, so it
    stays unattributed in `record_age_unseen` rather than falling in by default. The
    second case sits in a corpus that DOES have a tail, so the only reason those rows are
    False is that they have no date to match, not that nothing was ever named.
    """
    no_cohort = _tail_corpus(with_cohort=False, tail_rows=0)
    rows = khr.find_stale_facts(no_cohort, NOW, THRESH)
    assert rows, "the fixture has to return rows for the absence to mean anything"
    assert khr.stale_stamp_cohort(no_cohort) is None
    assert not any(r[khr.STALE_STAMP_TAIL_TAG_KEY] for r in rows)

    ent = _tail_corpus()
    ent["Undated"] = [{"category": "state", "facts": [
        {"fact": "a row with no created_at at all", "event_date": _STAMP_EVENT_DAY,
         "status": "active"},
        {"fact": "a row whose created_at cannot be parsed",
         "created_at": "sometime in the autumn", "event_date": _STAMP_EVENT_DAY,
         "status": "active"}]}]
    by_fact = {r["preview"]: r for r in khr.find_stale_facts(ent, NOW, THRESH)}

    assert by_fact["tail row 0"][khr.STALE_STAMP_TAIL_TAG_KEY] is True, \
        "the corpus must have a tail, or the two rows below are False for the wrong reason"
    assert by_fact["a row with no created_at at all"][
        khr.STALE_STAMP_TAIL_TAG_KEY] is False
    assert by_fact["a row whose created_at cannot be parsed"][
        khr.STALE_STAMP_TAIL_TAG_KEY] is False


def test_the_split_adds_a_rebuild_tail_sub_count_that_moves_no_row():
    """Clause 3: `record_aged_on_stamp_tail` counts inside the rotted branch only, sits
    outside `STALE_AGE_KEYS`, and the partition sum still equals the row count.

    The invariant is the one the section header claims — `sum(split[k] for k in
    STALE_AGE_KEYS) == len(stale_facts)` — and the reason the sub-count has to stay out
    of the tuple. A tagged row that changed STATE would break it, which is the failure
    the rotted-branch-only placement exists to prevent.
    """
    rows = khr.find_stale_facts(_tail_corpus(), NOW, THRESH)

    split = khr.stale_age_split(rows)

    # COHORT tail rows + the stamped row + the one +8 row; the cohort's own thousand
    # undated rows never reach this function, which is what `cohort` means.
    assert split == {khr.STALE_ARRIVED_KEY: 0, khr.STALE_ROTTED_KEY: COHORT + 2,
                     khr.STALE_RECORD_UNSEEN_KEY: 0,
                     khr.STALE_ROTTED_STAMP_KEY: 1,
                     khr.STALE_ROTTED_TAIL_KEY: COHORT}, split
    assert khr.STALE_ROTTED_TAIL_KEY not in khr.STALE_AGE_KEYS, (
        "the tail is a breakdown of `record_aged`, not a fourth state")
    assert sum(split[k] for k in khr.STALE_AGE_KEYS) == len(rows)

    # Placement, not only value: arrived and unseen rows cannot be claimed by it even
    # when hand-tagged, because the increment lives inside the rotted branch.
    tagged = [{khr.STALE_STAMP_TAIL_TAG_KEY: True, "age_days": 400, "record_age": 1},
              {khr.STALE_STAMP_TAIL_TAG_KEY: True, "age_days": 400},
              {khr.STALE_STAMP_TAIL_TAG_KEY: True, "age_days": 400, "record_age": THRESH}]
    s2 = khr.stale_age_split(tagged)

    assert s2[khr.STALE_ROTTED_TAIL_KEY] == 1
    assert s2[khr.STALE_ARRIVED_KEY] == 1 and s2[khr.STALE_RECORD_UNSEEN_KEY] == 1
    assert sum(s2[k] for k in khr.STALE_AGE_KEYS) == 3

    # An untagged corpus carries the key at zero, so the section reads "no tail named"
    # and never "the tail measurement failed".
    empty = khr.stale_age_split([])
    assert empty[khr.STALE_ROTTED_TAIL_KEY] == 0
    assert empty[khr.STALE_ROTTED_STAMP_KEY] == 0
    assert sum(empty[k] for k in khr.STALE_AGE_KEYS) == 0


def test_a_rebuild_tail_row_is_attributed_and_the_late_day_stays_the_residual():
    """Clause 5: on a corpus stamped on the cohort date, +7 and +8, the +7 row is
    tail-attributed and the +8 row is the residual — residual 1.

    The live case measured 2026-10-17 as-of 2026-11-29 is this shape with different
    sizes: 36,797 rotted, 16,693 stamped, 20,104 in the tail, and the residual
    reaching zero only once the tail is named. Here the sizes are the fixture's, so the
    arithmetic closes exactly: 1 stamped + 1,000 tail + 1 late = 1,002 rotted, residual
    1. An off-by-one in the window or in the subtraction moves that number, which is
    what this node is for.
    """
    ent = _tail_corpus()
    cohort = khr.stale_stamp_cohort(ent)
    rows = khr.find_stale_facts(ent, NOW, THRESH)

    split = khr.stale_age_split(rows)
    line = khr._stale_age_split_line(rows, cohort)

    assert split[khr.STALE_ROTTED_TAIL_KEY] == COHORT
    residual = (split[khr.STALE_ROTTED_KEY] - split[khr.STALE_ROTTED_STAMP_KEY]
                - split[khr.STALE_ROTTED_TAIL_KEY])
    assert residual == 1, f"the +8 row is the only decay left: {split}"
    assert "the residual 1 is the decay signal)" in line, line


def test_the_line_names_both_sub_counts_and_closes_its_parenthesis():
    """Clause 4: the clause prints both sub-counts, takes its range from `tail_dates`,
    and calls only the leftover the decay signal — with every parenthesis it opens
    closed.

    The balance assertion is the point, not a formality: #2674's review caught the
    shipped clause by substring and the shipped line's parenthesis was never closed, so
    a substring-only node passes on the defect that is already in production. The
    residual is a NUMBER here: a phrase like 'the residual is the decay signal' is
    satisfied by a line that attributes nothing at all.
    """
    ent = _tail_corpus()
    cohort = khr.stale_stamp_cohort(ent)
    line = khr._stale_age_split_line(khr.find_stale_facts(ent, NOW, THRESH), cohort)

    assert (f"of which 1 share the {STAMP_DAY} re-derivation stamp and {COHORT:,} "
            f"the {TAIL_DAY} rebuild tail (rebuild provenance, not decay; "
            "the residual 1 is the decay signal)") in line, line
    assert _balanced(line), f"an unclosed parenthesis is the #2674 defect: {line}"
    assert "rebuild tail" in line and "rebuild provenance" in line, line


def test_the_line_names_a_whole_tail_as_a_range_and_prints_no_stamp_half():
    """Clause 4: the range is the tail's first and last date, and the stamp half of the
    clause does not have to be populated for the tail half to print.

    On the live store from 2026-11-23 the two halves arrive together, but a run that
    stamped its tail only — or a cohort whose dominant rows are all cohort members and
    never stale rows — still has to attribute what it can. The K=0 form of the shipped
    clause is 'of which 0 share …', so this keeps that shape and adds the tail to it.
    """
    rows = [{khr.STALE_STAMP_TAIL_TAG_KEY: True, "age_days": 400, "record_age": 400},
            {khr.STALE_STAMP_TAIL_TAG_KEY: True, "age_days": 400, "record_age": 400},
            {"age_days": 400, "record_age": 400}]
    cohort = {"date": "2026-09-23", "date_records": 99_433, "cohort": 82_705,
              "active_total": 159_914, "flip_date": "2026-11-22",
              "tail_dates": ["2026-09-30", "2026-09-24", "2026-09-25"]}

    line = khr._stale_age_split_line(rows, cohort)

    assert ("of which 0 share the 2026-09-23 re-derivation stamp and 2 the "
            "2026-09-24…2026-09-30 rebuild tail (rebuild provenance, not decay; "
            "the residual 1 is the decay signal)") in line, line
    assert _balanced(line), line
    # Out-of-order input is sorted before the span is taken: a range printed as the
    # store's insertion order would read as "2026-09-30…2026-09-24", backwards.
    assert "2026-09-30…" not in line, line


def test_a_tagged_tail_with_no_tail_dates_prints_no_empty_range():
    """The one shape `find_stale_facts` cannot produce, so the renderer has to survive it:
    a cohort that names no tail dates while a row still carries the tail tag.

    Reached only by hand — the tag is derived FROM `tail_dates`, so a real call cannot
    disagree with its own cohort — and it is the case where a naive `f"the {span}"`
    prints 'the  rebuild tail' over an empty sequence, or throws. The line says nothing
    about a range it does not have, still balances its parentheses, and still reports a
    residual, which is the honest half: the row is attributed, the dates are simply
    unknown.
    """
    rows = [{khr.STALE_STAMP_TAIL_TAG_KEY: True, "age_days": 400, "record_age": 400},
            {"age_days": 400, "record_age": 400}]
    cohort = {"date": "2026-09-23", "date_records": 99_433, "cohort": 82_705,
              "active_total": 159_914, "flip_date": "2026-11-22", "tail_dates": []}

    line = khr._stale_age_split_line(rows, cohort)

    assert "rebuild tail" not in line, line
    assert "the  " not in line, f"a blank where a range should be: {line}"
    assert _balanced(line), line
    assert "the residual 1 is the decay signal)" in line, line


def test_the_line_is_silent_without_a_cohort_or_without_a_tagged_row():
    """Clause 4: two absences, and the split line is byte-identical to the pre-#2674 line
    in each — no clause, no dangling parenthesis, no zero-value clause.

    Silence is what keeps a hand-written corpus reading the same as it did last week:
    the line's other three numbers and the `(the rot signal)` label are the shipped
    text, so a node that only checked "no tail phrase" would pass on a line that had
    lost the rest of the sentence too.
    """
    ent = _tail_corpus()
    rows = khr.find_stale_facts(ent, NOW, THRESH)
    cohort = khr.stale_stamp_cohort(ent)
    baseline = ("of which", "rebuild tail", "re-derivation stamp", "decay signal")

    untagged = [{"age_days": 400, "record_age": THRESH},
                {"age_days": 400, "record_age": THRESH}]

    cases = {
        "no cohort at all": khr._stale_age_split_line(rows),
        "a cohort and nothing tagged": khr._stale_age_split_line(untagged, cohort),
    }

    for name, line in cases.items():
        for phrase in baseline:
            assert phrase not in line, f"{name}: {line}"
        assert _balanced(line), f"{name}: {line}"
        assert "(the rot signal)," in line, \
            f"{name}: the shipped sentence itself must survive: {line}"

    # And the silent line is not merely short: the rot count it does print is the same
    # 1,002 rows, so nothing was dropped on the way to saying nothing about provenance.
    assert f"{COHORT + 2:,} where" in cases["no cohort at all"], cases["no cohort at all"]


def test_the_skill_names_the_rebuild_tail_instead_of_calling_it_decay():
    """Clause 6: the skill the knowledge-health agent runs names the tail sub-count, and
    stops telling that agent to report the RESIDUAL as the decay signal — the half of the
    misread that lives in prose rather than in the script.

    Read through `vault_root()` like the #2475 skill node above, because the file lives in
    the vault tree and the semantics live here: nothing in the code fails when the prose
    drifts, so only a node that reads the shipped file can catch the sentence that
    re-creates the misread. The node asserts against the SHIPPED names (`record_aged_on_
    stamp_tail`, `STALE_AGE_SPLIT`) and forbids the shipped instruction plus any row count
    it would have to hard-code — the bullet that quoted '~12,737 rows' for 2026-11-22 was
    stale on 2026-10-13, when the figure it forecast was already 16,693.
    """
    import app.data_root as _dr

    skill = _dr.vault_root() / "skills" / "knowledge-health-report" / "SKILL.md"
    if not skill.is_file():
        pytest.skip(f"the vault skill is not reachable from here: {skill}")
    lines = skill.read_text(encoding="utf-8").splitlines()

    start = next(i for i, ln in enumerate(lines)
                 if ln.strip().startswith("- **Stale facts**"))
    end = next((i for i in range(start + 1, len(lines))
                if lines[i].startswith(("- ", "#", "\n"))), len(lines))
    bflat = " ".join(" ".join(lines[start:end]).split())

    assert "Report the RESIDUAL as the decay signal" not in bflat, (
        f"the instruction that hands the rebuild tail to decay is back: {bflat[:240]}")
    assert "tail" in bflat.lower(), bflat[:240]
    # The name the agent will actually see in the line, not one invented for the test.
    script_src = (ROOT / "scripts/memory/knowledge-health-report.py").read_text(encoding="utf-8")
    assert khr.STALE_ROTTED_TAIL_KEY in script_src, (
        f"the code no longer carries {khr.STALE_ROTTED_TAIL_KEY!r}")
    assert "rebuild tail" in script_src and "rebuild tail" in bflat.lower(), (
        "the skill and the line must name the same thing")
    # A row count in this bullet is a number the skill cannot keep current. The dated
    # 2026-10-09 measurement above it stays — that one is a measurement, not a forecast.
    assert "12,737" not in bflat and "16,693" not in bflat and "20,104" not in bflat, bflat[:300]


# ── #3222: a floor that cannot be read is an alarm, not a silence ──────────────
#
# `main()` seeds `baseline = 0` and swallows every read failure of
# `_pipeline/memory-graph/graph-baseline.json`, and `_alarms` had exactly one baseline
# condition — `if baseline > 0 and active < baseline * 0.5` — so three shapes arrived as
# "no opinion": the file absent, the file unparseable, and a floor parsed at 0. The
# measured shape of the hole, taken off the live store the day this was triaged:
# `_alarms({"edges_active": 50152}, <clean hygiene>, 0, 0)` returned `[]`. So the rail
# that exists to catch the store losing half its edges was silent on the one event that
# removes the rail — a wipe taking the floor file with it — while the same page (§3 of
# `architecture/knowledge-graph.md`) records that the sweep's `--apply` and
# `backup-graph.sh` refusals were both closed on that hole (#2968, and the backup's own
# missing-input refusal). The nodes below pin the third reader of the same file closing
# it too: the alarm names the path, the four parameters of `_alarms` are unchanged, a
# usable floor moves the verdict in neither direction, and the two legitimate silences —
# an empty store and an unreadable store — stay silent.
#
# The end-to-end nodes drive `main()` with `_alert` captured rather than running the
# script as a subprocess for the same reason the hygiene file gives: a real alarm is
# posted to Discord, and no test may do that to a live channel. The exit code, the alert
# payload and the floor file are the boundary the nightly job actually crosses, and all
# three are asserted here.

#: The live floor the item quotes: 50,152 active edges, recorded 2026-10-17T15:19:37Z.
#: Every number asserted below is derived from it, so a reader can check the halves.
LIVE_FLOOR = 50152

#: The three shapes of an unusable floor, as the item names them. `None` is the file
#: absent, a non-JSON body is the unparseable file, and a floor parsed at 0 is the
#: `active_edges <= 0` shape — all three reach `_alarms` as `baseline <= 0`.
UNUSABLE_FLOOR_SHAPES = (
    ("absent", None),
    ("unparseable", "this is not json {{{"),
    ("zero-count", '{"active_edges": 0, "recorded_at": "2026-10-17T15:19:37.561400+00:00"}'),
)


def _run_main_with_a_floor(tmp_path, monkeypatch, *, shape=None, store_edges: int):
    """Run `main()` end to end over a faked store and one shape of graph floor.

    `shape` is one of `UNUSABLE_FLOOR_SHAPES` (contents, or `None` for the file absent);
    `shape=None` with a `usable_floor` count writes a real one instead. Returns the
    exit code and every captured alert payload.
    """
    root = tmp_path / "facts"
    out = tmp_path / "out"
    _write(root, "Floor", "state", [{"fact": "fresh claim", "event_date": _iso(1)}])
    if isinstance(shape, int):
        _seed_graph_floor(tmp_path, monkeypatch, active_edges=shape)
    else:
        _seed_graph_floor(tmp_path, monkeypatch, contents=shape)
    monkeypatch.setattr(khr, "_kg_store", lambda: _FakeStore(
        [{"source": "Floor", "target": "Other", "type": "uses"}],
        {"edges_active": store_edges, "edges_total": store_edges}))
    monkeypatch.setattr(khr, "fact_duplicate_stats",
                        lambda: {"unavailable": True, "reason": "store faked in test"})
    alerts: list = []
    monkeypatch.setattr(khr, "_alert", lambda alarms, path: alerts.append(alarms))
    monkeypatch.setattr(sys, "argv", ["knowledge-health-report.py",
                                     "--facts-dir", str(root),
                                     "--output-dir", str(out)])

    rc = khr.main()
    return rc, alerts


def test_an_unusable_floor_raises_one_alarm_naming_the_floor_path():
    """Clause 1, at the function: a store reporting edges and a floor giving no usable
    count is one alarm, and it names the file a human has to go and look at."""
    alarms = khr._alarms({"edges_active": LIVE_FLOOR}, _clean_hygiene(), 0, 0)

    assert len(alarms) == 1, alarms
    a = alarms[0]
    assert GRAPH_FLOOR_RELPATH in a, f"the alarm never names the file: {a}"
    assert "the degraded-edge comparison could not run" in a, a
    # The count it did see, so the alarm is falsifiable against the store rather than
    # being a bare complaint about a file.
    assert f"{LIVE_FLOOR:,} active edges" in a, a


def test_the_three_unusable_floor_shapes_agree_and_exit_alarm(tmp_path, monkeypatch):
    """Clause 1, across the boundary the nightly job crosses: all three shapes of an
    unusable floor exit `EXIT_ALARM` with the same single entry in the alert payload."""
    entries = []
    for name, contents in UNUSABLE_FLOOR_SHAPES:
        rc, alerts = _run_main_with_a_floor(
            tmp_path / name, monkeypatch, shape=contents, store_edges=LIVE_FLOOR)
        assert rc == khr.EXIT_ALARM, f"{name}: rc={rc}"
        assert len(alerts) == 1 and len(alerts[0]) == 1, f"{name}: {alerts}"
        assert GRAPH_FLOOR_RELPATH in alerts[0][0], f"{name}: {alerts}"
        assert "the degraded-edge comparison could not run" in alerts[0][0], alerts
        entries.append(alerts[0][0])

    assert entries[0] == entries[1] == entries[2], (
        f"the three shapes raised three different alarms: {entries}")


def test_the_unusable_floor_alarm_survives_a_negative_recorded_count(tmp_path,
                                                                    monkeypatch):
    """The clause says `active_edges <= 0`, and the read is `int(...)` with no floor at
    zero: a negative count is the fourth shape, and it alarms alone just the same."""
    rc, alerts = _run_main_with_a_floor(
        tmp_path, monkeypatch,
        shape='{"active_edges": -5, "recorded_at": "2026-10-17T15:19:37.561400+00:00"}',
        store_edges=LIVE_FLOOR)

    assert rc == khr.EXIT_ALARM, f"rc={rc}"
    assert len(alerts) == 1 and len(alerts[0]) == 1, alerts
    assert GRAPH_FLOOR_RELPATH in alerts[0][0], alerts


def test_a_usable_floor_moves_the_alarm_set_in_neither_direction():
    """Clause 2, at the function: the shrink line keeps its exact words, the new entry
    never rides with it, and a count at or above the floor stays as silent as it was.

    The expected strings carry the `[instant]` prefix from #5181 clause 2 — "Every clause
    returned by `_alarms()` … leaves that function marked `instant`" — which is a prefix
    and nothing else: the words after it are byte-identical to the pre-#5181 line, so this
    node still pins the `<` versus `<=` boundary and the two-entry separation it was
    written for, and now also pins that the marking added no clause and changed no word.
    """
    shrink = (f"[instant] active edges 1 is below 50% of the baseline {LIVE_FLOOR:,}")

    below = khr._alarms({"edges_active": 1}, _clean_hygiene(), 0, LIVE_FLOOR)
    assert below == [shrink], below
    assert not any("could not run" in a for a in below), below
    # Exactly half is not below half: `<`, not `<=`, and this is where that is pinned.
    assert khr._alarms({"edges_active": LIVE_FLOOR // 2}, _clean_hygiene(), 0,
                       LIVE_FLOOR) == []
    assert khr._alarms({"edges_active": LIVE_FLOOR}, _clean_hygiene(), 0,
                       LIVE_FLOOR) == []
    assert khr._alarms({"edges_active": LIVE_FLOOR + 1}, _clean_hygiene(), 0,
                       LIVE_FLOOR) == []
    # One edge under half, on the live floor, on the old line and nothing else — the
    # `[instant]` prefix being #5181 clause 2's addition to the line, not a new clause.
    assert khr._alarms({"edges_active": LIVE_FLOOR // 2 - 1}, _clean_hygiene(), 0,
                       LIVE_FLOOR) == [
        f"[instant] active edges {LIVE_FLOOR // 2 - 1:,} is below 50% of the baseline "
        f"{LIVE_FLOOR:,}"]


def test_a_floor_below_half_still_alarms_on_the_old_line_alone(tmp_path, monkeypatch):
    """Clause 2 end to end: with a usable floor the exit code still comes from the
    half-the-baseline comparison, and the entry is that line word for word — where "word
    for word" now includes the `[instant]` kind #5181 clause 2 puts on every clause this
    function returns, so what reaches the alert payload is the marked line, not a line the
    emitter marked on the way out."""
    rc, alerts = _run_main_with_a_floor(tmp_path, monkeypatch,
                                        shape=LIVE_FLOOR * 4, store_edges=100)

    assert rc == khr.EXIT_ALARM, f"rc={rc}"
    assert alerts == [["[instant] active edges 100 is below 50% of the baseline 200,608"]], alerts


def test_the_two_silent_zeros_stay_silent():
    """Clause 3, at the function: a store that legitimately holds nothing says nothing,
    and an unreadable store still says exactly the one thing it always said, marked.

    The unreadable-store clause is the one clause that leaves `_alarms` by its early
    return, and it is marked too (#5181 clause 2: EVERY clause the function returns):
    `store_stats is None` is `_kg_store().stats()` failing at run time, which is the
    definition of an instantaneous probe, and it is also the clause a reader is most
    likely to weight as "the store has been unreadable all day".
    """
    assert khr._alarms({"edges_active": 0}, _clean_hygiene(), 0, 0) == []
    assert khr._alarms(None, _clean_hygiene(), 0, 0) == [
        "[instant] the knowledge-graph store could not be read"]
    # An absent store outranks the floor: without a count there is no comparison
    # to have failed, and the report already has its one true statement.
    assert khr._alarms(None, _clean_hygiene(), 0, LIVE_FLOOR) == [
        "[instant] the knowledge-graph store could not be read"]


def test_an_empty_store_with_no_floor_still_exits_zero(tmp_path, monkeypatch):
    """Clause 3 end to end, and the shape a landing would otherwise punish: a fresh
    install has an empty store and no floor file, and must not be woken by this alarm."""
    rc, alerts = _run_main_with_a_floor(tmp_path, monkeypatch, store_edges=0)

    assert rc == khr.EXIT_OK, f"rc={rc}, alerts={alerts}"
    assert alerts == [], alerts


def test_the_unusable_state_rides_the_fourth_parameter_alone():
    """Clause 4 (#3222): no `measured=` flag. The single `baseline: int` carries the
    state because all three shapes reach it as `<= 0` — which is also why this rail did
    not need the `recorded_zero` split #2968 needed in `guard_vacuity`.

    This node's proof was an equality on the whole parameter tuple, which asserted two
    things at once: that no flag was added beside `baseline`, and that nothing ever
    would be. #3849 clause 4 disproved the second half by requiring `_alarms()` to gate
    on the index-vs-walk ghost counts, so the node now pins the half that is its own
    subject — `measured`-shaped flags refused, the four #3222 inputs still in order,
    and the one licensed addition OPTIONAL, which is what keeps the four-argument calls
    every other node in this file makes meaning what they meant before #3849.
    """
    _alarm_params(forbidding=("measured", "baseline_measured", "recorded_zero"))
    ghost = inspect.signature(khr._alarms).parameters[ALARM_PARAM_GHOSTS]
    assert ghost.default is None and ghost.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD, (
        f"`{ALARM_PARAM_GHOSTS}` is {ghost}: a required fifth parameter, or one that "
        "is keyword-only, breaks the four-argument calls this file makes everywhere")
    # And it is the parameter that carries it, not a module-level fallback: the same
    # store, the same hygiene, only the floor differing, is the whole difference.
    assert khr._alarms({"edges_active": LIVE_FLOOR}, _clean_hygiene(), 0, 0) != []
    assert khr._alarms({"edges_active": LIVE_FLOOR}, _clean_hygiene(), 0, LIVE_FLOOR) == []


def test_the_floor_path_the_alarm_names_is_the_path_main_reads():
    """The alarm sends a reader to a file. This pins that the string it names is the
    string `main()` opens, so the alarm can never point at a path nobody reads."""
    assert GRAPH_FLOOR_RELPATH == khr.GRAPH_BASELINE_RELPATH, (
        f"the test seeds {GRAPH_FLOOR_RELPATH!r} and the report reads "
        f"{khr.GRAPH_BASELINE_RELPATH!r}")
    src = (ROOT / "scripts/memory/knowledge-health-report.py").read_text(encoding="utf-8")
    assert "PIPELINE_DIR / GRAPH_BASELINE_RELPATH" in src, (
        "main() no longer reads the floor through the constant the alarm quotes")


# ══════════════════════════════════════════════════════════════════════════════
# #4220 — the cohort line's flip date names a crossing the cohort can never make
#
# The shipped line ended "…counted in the unevaluable line below, and every one
# crosses the 60-day threshold on 2026-11-22", sitting directly above the skill's
# note that "from 2026-11-22 … the rot figure can carry a provenance clause". Read
# together they forecast the rot count jumping by the cohort's ~82,703 that night.
# It cannot: `_in_stamp_cohort` carries no age test, so those rows are dropped from
# `find_stale_facts` before any bucket exists. Measured 2026-11-17 over
# `_pipeline/vault-derived/facts` through the shipped selectors, the rotted figure is
# 0 as-of 11-21, 15,784 as-of 11-22 (stamp 15,784, tail 0 — every one of them a row
# that ALSO holds an `event_date`, so already stale by claim age and only now stale as
# a record), 19,069 as-of 11-23 (stamp 16,690, tail 2,379) and 36,798 as-of 11-29
# (stamp 16,691 + tail 20,107 + residual 0). The 82,703 appear in none of them; the
# movement across 11-23…29 is the tail, one threshold-crossing per tail date.
# ══════════════════════════════════════════════════════════════════════════════

#: The live cohort's shape as the renderer sees it on 2026-11-17 — 82,703 undated rows
#: of 204,338 active (40.5%), stamped 2026-09-23, with the seven-day rebuild tail
#: spelled out because the span the line must name is derived from its two ends and a
#: comprehension would hide which is which. Hand-built so a node can render the live
#: line without writing 204,338 records.
LIVE_COHORT = {
    "date": "2026-09-23",
    "date_records": 99_429,
    "cohort": 82_703,
    "active_total": 204_338,
    "flip_date": "2026-11-22",
    "tail_dates": ["2026-09-24", "2026-09-25", "2026-09-26", "2026-09-27",
                   "2026-09-28", "2026-09-29", "2026-09-30"],
}

#: What `_stale_age_split_line` rendered for the rows and cohort below when run at the
#: round's base commit `4420d662` (`git show 4420d662:scripts/memory/knowledge-health-report.py`,
#: called on exactly these two objects). #2930's line, byte for byte: the clause the
#: reader was missing belongs in the COHORT line, so this one must not move.
SHIPPED_SPLIT_LINE = (
    "STALE_AGE_SPLIT: 1 arrived already stale — counted by claim age (content), "
    "recorded inside the 60-day window —, 2 where record age (the record's own "
    "`created_at`) itself passes 60 days — of which 1 share the 2026-09-23 "
    "re-derivation stamp and 1 the 2026-09-24…2026-09-30 rebuild tail (rebuild "
    "provenance, not decay; the residual 0 is the decay signal) (the rot signal), 1 "
    "with no parseable `created_at` to date the record by. The first count tracks "
    "INGEST volume, not rot; the second is the one that says knowledge is going stale."
)

#: One row per bucket of the split, plus one carrying both provenance tags, as
#: `SHIPPED_SPLIT_LINE` renders them.
SPLIT_ROWS = [
    {"age_days": 400, "record_age": 10},
    {"age_days": 400, "record_age": 200, khr.STALE_STAMP_TAG_KEY: True},
    {"age_days": 400, "record_age": 200, khr.STALE_STAMP_TAIL_TAG_KEY: True},
    {"age_days": 400, "record_age": None},
]


def _cohort_line_of(cohort: dict | None) -> str:
    """The STALE_STAMP_COHORT line as `generate_report` renders it for a hand-built
    cohort — the live store's shape, which no fixture is going to write 204,338 records
    for. The renderer is the contract here, not any f-string inside it, and
    `stale_unevaluable` is passed because the cohort line points at that line: a claim
    about "the unevaluable line below" needs the line to exist."""
    report = khr.generate_report(
        khr.compute_entity_stats({}),
        khr.compute_relationship_stats([], {}),
        [], [], NOW,
        stale_unevaluable=(0, 0) if cohort is None
        else (cohort["cohort"], cohort["active_total"]),
        stamp_cohort=cohort)
    return _cohort_line_from(report)


def _cohort_line_from(report: str) -> str:
    """That same line, pulled out of an already-rendered report."""
    lines = [ln for ln in report.splitlines() if ln.startswith("STALE_STAMP_COHORT")]
    assert len(lines) == 1, f"expected one cohort line in the report, got {len(lines)}: {lines}"
    return lines[0]


def test_the_cohort_line_says_its_rows_reach_neither_the_stale_total_nor_the_rot_figure():
    """Clause 1: the line that prints the cohort count also says that count is not a
    backlog in waiting. The six facts STAMP_RE pins still render — cohort, percent,
    active total, stamp date, date-carried count, flip date — so every existing
    exact-group node above stays green, and the same line now carries the exclusion:
    while the cohort gate holds, these rows are in neither this section's stale total
    nor its rot figure. The numbers are the live store's shape today, so the reading
    reconciled here is the reading a reader of tomorrow's run record gets."""
    entities = _tail_corpus()
    cohort = khr.stale_stamp_cohort(entities)
    assert cohort["cohort"] == COHORT and cohort["date"] == STAMP_DAY, cohort

    section = _stale_section(_stamp_report(entities))
    line = _cohort_line_from(section)
    match = STAMP_RE.search(line)
    assert match is not None, f"STAMP_RE no longer matches the line it was written for: {line!r}"
    # The six facts, unchanged in kind and position. Two nodes elsewhere —
    # test_the_section_names_the_stamp_cohort_as_a_counting_gap and
    # test_the_nightly_run_prints_the_cohort_line_for_the_store_that_produced_it —
    # assert all six by exact tuple on their own corpora; this one pins the fixture's.
    assert match.group(1) == f"{COHORT:,}", match.groups()
    assert match.group(3) == f"{2 * COHORT + 2:,}", match.groups()
    assert match.group(4) == STAMP_DAY, match.groups()
    assert match.group(5) == f"{COHORT + 1:,}", match.groups()
    assert match.group(6) == cohort["flip_date"], match.groups()

    # The exclusion, in the line a reader cannot skip past on the way to the rot figure.
    assert "neither this section's stale total nor its rot figure" in line, line
    assert "while the cohort gate holds" in line, line
    assert "unevaluable by design" in line, line
    assert "not a count due that night" in line, line
    # And it comes AFTER the flip date, because that is the position that answers the
    # misreading: a reader who stops at "crosses the threshold on <date>" has been told
    # where the rows go by the time they reach the end of the sentence.
    assert line.index("threshold on") < line.index("neither this section's stale total"), line

    # The line must not over-correct into "nothing moves that night". Something does
    # arrive, and it names them: the stamp-carriers that also hold an `event_date`.
    assert "also hold an `event_date`" in line, line
    assert _balanced(line)

    # The reconciliation the sentence asserts, measured on the same corpus: the section's
    # total is 1,002 rows, and the 1,000 the cohort line counts are not among them.
    stale = khr.find_stale_facts(entities, NOW, THRESH)
    assert len(stale) == COHORT + 2, f"{len(stale)} rows reached the total: {stale[:3]}"
    assert not any(r["entity"] == "Rebuilt" for r in stale), "a cohort row reached the total"
    assert f"**{COHORT + 2:,}** in total" in section, section


def test_the_cohort_line_names_the_span_the_rot_figure_moves_over():
    """Clause 2: the movement the flip date was mistaken for has a real owner and a real
    SPAN. A tail date enters the rotted bucket when its own `created_at` turns
    STALE_DAYS_THRESHOLD old, so the cohort's `tail_dates` produce one crossing each, and
    the live tail 2026-09-24…2026-09-30 is the rot movement 2026-11-23…2026-11-29 — the
    span `stale_age_split`'s attribution fills in night by night, the tail count climbing
    from 0 to its full 20,107 by the last of them."""
    shift = timedelta(days=khr.STALE_DAYS_THRESHOLD)
    first = (date.fromisoformat(LIVE_COHORT["tail_dates"][0]) + shift).isoformat()
    last = (date.fromisoformat(LIVE_COHORT["tail_dates"][-1]) + shift).isoformat()
    assert (first, last) == ("2026-11-23", "2026-11-29"), (
        "the span is the cohort's first and last tail date each + STALE_DAYS_THRESHOLD; "
        "if this pair moved, so did the figure the owed check reads back")

    line = _cohort_line_of(LIVE_COHORT)
    assert STAMP_RE.search(line) is not None, line
    assert (f" The rot figure moves instead over {first}…{last}, as the rebuild tail "
            "behind this stamp reaches that age in turn.") in line, line
    # A span, not a night: the sentence is about a range of dates and the cohort's own
    # flip date stays where STAMP_RE anchors it.
    assert line.index(f"{first}…{last}") > line.index("threshold on"), line


def test_the_rot_span_is_derived_and_absent_rather_than_empty_when_there_is_no_tail():
    """Clause 2's two failure modes. A one-day tail prints one bare date, because a span
    of one is not a span and `2026-10-08…2026-10-08` reads as a data error. A cohort with
    no tail prints no sentence at all: "moves over" beside nothing is the same empty claim
    the renderer already refuses for the cohort count itself. And nothing in the helper's
    CODE is a date — the docstring names today's live span as its worked example, but a
    literal in the body would freeze this line for the next rebuild instead of tracking
    the one that happened."""
    src = inspect.getsource(khr._stamp_rot_span)
    parts = src.split('"""', 2)
    assert len(parts) == 3, "expected exactly one docstring on the helper"
    assert re.search(r"\d{4}-\d{2}-\d{2}", parts[0] + parts[2]) is None, (
        "the span ends must be computed from `tail_dates` + STALE_DAYS_THRESHOLD")

    shift = timedelta(days=khr.STALE_DAYS_THRESHOLD)
    one_day = (date.fromisoformat(TAIL_DAY) + shift).isoformat()
    assert khr._stamp_rot_span({"tail_dates": [TAIL_DAY]}) == (
        f" The rot figure moves instead over {one_day}, as the rebuild tail behind this "
        "stamp reaches that age in turn.")
    assert "…" not in khr._stamp_rot_span({"tail_dates": [TAIL_DAY]}), (
        "a single tail date must print bare, not as D…D")

    for no_tail in (None, {}, {"tail_dates": []}, {"tail_dates": [], "date": STAMP_DAY}):
        assert khr._stamp_rot_span(no_tail) == "", (
            f"a cohort with no tail has no span to name, so it must print nothing: {no_tail}")

    line = _cohort_line_of({**LIVE_COHORT, "tail_dates": []})
    assert STAMP_RE.search(line) is not None, line
    assert "rot figure moves" not in line, line
    assert line.endswith("that also hold an `event_date`."), line
    assert not line.endswith(" —"), line
    assert not line.endswith(":"), line


def test_the_cohort_line_gains_dates_only_and_moves_no_row():
    """Clause 3: the widening is prose over dates, not a seventh number, and no
    population changed hands. After the flip date the only digits left in the line are
    the two dates of the span; `find_stale_facts` still drops the cohort unconditionally,
    so the split invariant `sum(split[k]) == len(stale_facts)` still closes; and
    STALE_AGE_SPLIT renders byte-for-byte what the base commit rendered for the same
    rows, because #2930 fixed that line and this round's whole claim is that it did."""
    line = _cohort_line_of(LIVE_COHORT)
    after_flip = line[STAMP_RE.search(line).end(6):]
    assert re.findall(r"\d{4}-\d{2}-\d{2}", after_flip) == ["2026-11-23", "2026-11-29"], (
        f"the only digits after the flip date may be the span's two ends: {after_flip!r}")
    assert not re.search(r"\d", re.sub(r"\d{4}-\d{2}-\d{2}", "", after_flip)), (
        f"a row count entered the cohort line: {after_flip!r}")

    skip = re.search(r"if _in_stamp_cohort\(fact, cohort\):\s*\n\s*continue",
                     inspect.getsource(khr.find_stale_facts))
    assert skip is not None, (
        "the cohort skip is no longer the unconditional one, so the cohort's rows can "
        "reach a bucket after all and this line's new sentence is a lie")

    entities = _tail_corpus()
    stale = khr.find_stale_facts(entities, NOW, THRESH)
    split = khr.stale_age_split(stale)
    assert sum(split[k] for k in khr.STALE_AGE_KEYS) == len(stale) == COHORT + 2, split
    assert split[khr.STALE_ROTTED_TAIL_KEY] == COHORT, (
        "the tail rows are the population the new span is about; if they left the bucket "
        "the span names a movement that does not happen")

    cohort = {**LIVE_COHORT, "tail_dates": [f"2026-09-{d:02d}" for d in range(24, 31)]}
    assert khr._stale_age_split_line(SPLIT_ROWS, cohort) == SHIPPED_SPLIT_LINE, (
        "STALE_AGE_SPLIT moved: #2930 shipped it, and this round adds its clause to the "
        "COHORT line only")


def test_the_three_docstrings_stop_sending_the_cohort_rows_to_the_rotted_bucket():
    """Clause 4: these three docstrings ARE the rule a future maintainer reads before
    touching the gate, and all three used to say the cohort proper turns 60 days old on
    the flip date and enters the bucket with it. None may still, and each must name who
    DOES arrive that night — the stamp-carriers that also hold an `event_date`, the only
    stamp-dated rows `find_stale_facts` returns at all. `STALE_ROTTED_STAMP_KEY`'s comment
    is deliberately untouched: "2026-11-22 is when it stops being 0" is true of the
    sub-count precisely because those are the `event_date` rows."""
    docs = {name: inspect.getdoc(getattr(khr, name)) or ""
            for name in ("stale_stamp_cohort", "_on_stamp_cohort_date", "find_stale_facts")}
    assert all(docs.values()), "one of the three functions lost its docstring"
    for name, doc in docs.items():
        for claim in ("become stale together",
                      "every one of those rows turns 60 days old and enters the rotted bucket",
                      "the day it flips"):
            assert claim not in doc, f"{name} still asserts {claim!r}"
        assert "event_date" in doc, (
            f"{name} must name the stamp-carriers that also hold an `event_date` as the "
            "population arriving on the flip date, instead of leaving the cohort in its place")

    src = (ROOT / "scripts/memory/knowledge-health-report.py").read_text(encoding="utf-8")
    assert "2026-11-22 is when it stops being 0" in src, (
        "STALE_ROTTED_STAMP_KEY's comment is the one flip-date claim that stays true of "
        "the count it describes, and this round leaves it alone")


# ── #5181: every clause this instrument can raise says it probed one instant ──
#
# A sampler of period T reading instantaneous state sees an event of duration d with
# probability `min(1, d/T)`. This instrument runs daily (T = 24 h) and its median
# subject — a worker run — lasts 101.35 s (measured over the 12,147 `workers.db:runs`
# rows of the 30 days to 2026-12-13), so one nightly firing holds roughly a 0.1 % sight
# of what it is reporting on. That is not a defect to fix here; it is a fact the alarm
# line has to carry, because until now a reader had nothing on the line to weigh except
# the numbers themselves.


def _all_five_input_alarms():
    """One firing of every clause `_alarms` can raise, from each of its five inputs.

    The shapes are the ones the clauses read, not a fixture with spare keys: a store at
    a tenth of its floor, contamination and untagged facts past the 5 % floor from the
    same tree walk, three duplicate-ID files, and ghost and orphan rows above the 60
    floor. That is six lines, because the ghost input alarms on both row kinds.
    """
    return khr._alarms(
        {"edges_active": 10, "nodes_total": 1},
        {"contaminated_dirs": 3, "foreign_facts": 9,
         "untagged": {"over_floor": True, "facts": 500, "share_pct": 40,
                      "records": 1200, "dirs": 30, "floor_pct": 5},
         "ghost_rows": 90, "ghost_entities": 5, "ghost_rate": 0.0, "ghost_files": 0},
        3, 100, {"facts": 90, "entities": 90, "unregistered_dirs": 0})


def test_every_clause_the_report_can_alarm_on_is_marked_instant():
    """Clause 2 of #5181: the `ALARM:` block cannot be read as a 24-hour verdict.

    Six clauses, six marks, no clause inheriting a neighbour's. The marking happens in
    `_alarms` — the producer — and not at the `print`, which is what lets the same
    string reach the report's alarm block, the notify body that joins the clauses, and
    the daily note without a transport re-deciding what was looked at.
    """
    from app.alarms import INSTANT, kind_of

    alarms = _all_five_input_alarms()
    assert len(alarms) == 6, (
        f"expected one line from each of the five inputs (the ghost input alarms on two "
        f"row kinds), got {len(alarms)}: {alarms}")
    unmarked = [a for a in alarms if kind_of(a) is None]
    assert not unmarked, (
        f"{len(unmarked)} of {len(alarms)} alarm clauses carry no observation kind, so a "
        f"reader weights a nightly sample as if it were a day of history: {unmarked!r}")
    assert all(kind_of(a) == {"kind": INSTANT, "hours": None} for a in alarms), (
        "a clause of this instrument claims a window it never read: none of its five "
        "inputs is a durable-store read")
    assert all(a.startswith(f"[{INSTANT}] ") for a in alarms), (
        "the mark is not on the clause as produced by `_alarms`, so some consumer downstream "
        "is adding it and another can drop it")

    # The mark must be produced here and not by a printer. `_alarms` has two exits, so it
    # hands both to one helper in this file rather than spelling the mark at each door;
    # the claim this checks is unchanged — the clause is marked where it is made — but the
    # name to look for moved one level down, and `mark_clause(line, INSTANT)` has to be
    # reachable from `_alarms` through that helper and through nothing else in the file
    # that only prints.
    src = inspect.getsource(khr._alarms)
    assert "_marked_instant(" in src, (
        "`_alarms` no longer routes its clauses through the marking helper, so an exit can "
        "leave unmarked and the six marks above became a property of one code path")
    helper = inspect.getsource(khr._marked_instant)
    assert "mark_clause" in helper and "INSTANT" in helper, (
        "`_marked_instant` no longer calls `mark_clause(line, INSTANT)`, so the mark became "
        "a printer's decoration rather than a property of the claim")
    assert "mark_clause" not in inspect.getsource(
        khr._alert), "the notify path marks too, which is a second mark on one clause"


def test_the_instant_mark_is_earned_by_reading_no_ledger_at_all():
    """`instant` is a claim about this file, and the claim is checked against the file.

    The honest version of the mark is the one that can be falsified: this instrument
    reads `_kg_store().stats()`, the tree walk under `compute_hygiene`,
    `count_index_ghosts`, `_duplicate_id_files` and one stored baseline integer, and
    nothing else. So it contains no ledger read, no HTTP read and no service query — the
    strings below are what a durable or remote read would have to be spelled with, and
    the node strips comments first because this file's own prose cites `workers.db` and
    `/api/autonomy/health` in three places. If a future clause does read the queue, this
    node fires and the author has to classify that clause as a window instead of letting
    the whole report keep printing `instant` by inheritance.
    """
    import io
    import tokenize

    src = (ROOT / "scripts/memory/knowledge-health-report.py").read_text(encoding="utf-8")
    code = "".join(tok.string + "\n" for tok in
                   tokenize.generate_tokens(io.StringIO(src).readline)
                   if tok.type != tokenize.COMMENT)
    for forbidden in ("workers.db", "from runs", "oldest_run_completed_at",
                      "/api/", "httpx", "requests.", "systemctl", "watermarks"):
        assert forbidden not in code, (
            f"the script now contains {forbidden!r} outside its comments, so `instant` on "
            "every clause may be a lie — classify the ledger-backed clause with "
            "`app.alarms.window_kind_from_store` and leave the rest marked instant")


def test_every_exit_from_alarms_marks_its_clauses_instant():
    """#5181 clause 2 at the door, not just at the clause: `_alarms` has two returns, and
    the one that is not the last line of the function is the one a marker gets forgotten
    on.

    The unreadable-store case returns early, before the four comparisons, so a mark added
    only where the function ends would leave the report's loudest clause — the store could
    not be read — as the single unmarked line in the file. `app.alarms.kind_of` answers
    None for an unmarked line rather than `instant`, so that bug is invisible from the
    note: the line just stops saying anything about what it looked at, and the reader
    supplies the 24 hours that are not there. Both halves are pinned because the behavioural
    half alone would not notice a THIRD exit added later, and the structural half alone
    would pass on a helper that marked nothing.
    """
    import ast
    import inspect

    # Behavioural: the early return's own clause, from the input that reaches it.
    unreadable = khr._alarms(None, _clean_hygiene(), 0, LIVE_FLOOR)
    assert len(unreadable) == 1, unreadable
    assert unreadable[0].startswith("[instant] "), unreadable
    assert unreadable[0] == "[instant] the knowledge-graph store could not be read", (
        "the store-unreadable clause changed wording while being marked, so the mark is "
        "no longer a prefix and every reader that matched the old line is blind to it")

    # Structural: every `return` in the function returns the output of the one marker
    # helper, so a new exit cannot leave by an unmarked door.
    tree = ast.parse(inspect.getsource(khr._alarms).strip())
    returns = [n for n in ast.walk(tree) if isinstance(n, ast.Return) and n.value is not None]
    assert returns, "the node's premise is dead: `_alarms` has no return to check"
    for node in returns:
        value = node.value
        is_marked_call = (isinstance(value, ast.Call)
                          and isinstance(value.func, ast.Name)
                          and value.func.id == "_marked_instant")
        assert is_marked_call, (
            f"`_alarms` line {node.lineno} returns something other than "
            "`_marked_instant(...)`, so a clause can leave that door without an "
            "observation kind and no test would say which one")
