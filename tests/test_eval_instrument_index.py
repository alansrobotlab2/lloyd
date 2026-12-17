"""Tests for the eval instrument index (#2597).

The item's claim is an aggregation, not a new measurement: one dated row over the
instruments that already emit dated artifacts, tiered, weighted, and with absence
excluded from the denominator rather than scored as a pass. Every test below is
hermetic — each instrument's artifact is a `tmp_path` fixture handed in through
`root_overrides`, the series is written into a `tmp_path` stand-in for the data
root, and the clock is pinned to 2026-10-13 so "fresh against a 1-day cadence"
means the same thing on every night the suite runs. Nothing here creates a file
under the tree it is testing, the published series included: the CLI tests launch
`python -m scripts.eval_instrument_index` as a subprocess with `--roots` pointing
at fixture stores and `--out-dir` at `tmp_path`, so no test run appends a row to
the real series — the one row that was in it before this round had been written by
a test that did exactly that.

The report-only rule is proven from three directions, and each of the three
carries a positive control, because an absence test with nothing to catch is
exactly how the previous version of this file passed while never opening the
files a violation would live in: the scanner is shown one real read and one
docstring mention, the enumeration is shown the named files it must reach and
checked against `git ls-files`, and the import probe is run once with the
publisher imported so that its `False` elsewhere is a verdict and not an inability
to see.

The table grew from seven arms to eight with #3541, which added
`gate_to_land_lag` — the gate-pass→promote p50 the #101 job appends to
`gate_to_land_lag.jsonl`. A latency is not a share, so that arm is carried in the
published table with its own unit and `averageable=False`, exactly as
`funnel_census` already is, and it carries weight 0.0. The exclusion is proven by
arithmetic rather than asserted:
`test_the_lag_arm_is_carried_in_the_table_and_excluded_from_both_totals` builds the
row twice over the same fixtures, once with the arm and once without, and requires
both composites to come out identical — so a future edit that let seconds into the
percentage total fails there whatever the entry's own flags say.

It grew to nine with #3886, which registered `behaviour_exhibit` — the daily
exhibit-rate sweep `app/behaviour_exhibit.py` writes to the store now named by
`app.paths.BEHAVIOUR_EXHIBIT_DIR`. It is reported and not averaged for a different
reason than the lag arm: its one scalar is a share POOLED over four behaviours whose
denominators differ by six orders of magnitude, so the caption arm would decide the
composite. What it is here for is the headline: an unregistered store cannot be
called missing, which is how the exhibit sweep ran once on 2026-11-04 and nobody
noticed for three days — the identical failure #2275's tool_quality is only visible
at all because it IS a row here.
`test_a_day_with_no_exhibit_artifact_prints_behaviour_exhibit_missing_or_stale` pins
that line, and `test_the_exhibit_store_is_named_by_app_paths_and_shared_with_its_writer`
pins the one-path half, including the `Path.home() / "lloyd-data"` fallback that used
to sit behind `out_dir()`.

The five clause tests are numbered to match the item's acceptance clauses:

1  `test_run_appends_one_dated_row_covering_nine_components_with_every_declared_field`
2  `test_an_absent_instrument_is_recorded_missing_and_enters_neither_numerator_nor_denominator`
   + `test_with_all_but_one_instrument_missing_the_total_refuses_rather_than_reading_100_percent`
3  `test_the_declared_weight_and_equal_weight_totals_differ_under_non_uniform_weights`
   + `test_a_sign_disagreement_between_the_two_totals_publishes_the_weights_decide_headline`
4  `test_tier_two_requires_a_named_consumer_that_compares_rows`
   + `test_the_same_fresh_component_with_the_consumer_removed_scores_tier_one`
5  `test_each_component_path_is_the_path_its_own_writer_declares`
   + `test_the_state_dir_store_and_the_in_tree_store_both_appear_with_real_newest_dates`

Run: /home/alansrobotlab/lloyd/.venvs/lloyd/bin/python -m pytest \
        tests/test_eval_instrument_index.py -q
"""
from __future__ import annotations

import ast
import json
import textwrap
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts import eval_instrument_index as EII  # noqa: E402
from scripts.maintenance import gate_to_land_lag as GTL  # noqa: E402

#: The pinned clock. Every seeded artifact below is dated 2026-10-12 (one day
#: old) or earlier, so "arriving on cadence" is decided by the code, not by the
#: date the suite happened to run on.
NOW = datetime(2026, 10, 13, 3, 40, tzinfo=timezone.utc)
FRESH = "2026-10-12"

#: The seven arms #4656 leaves in the table. Two retirements are behind this list:
#: `automod_scorecard`, until that item retired it (its store's newest row is 2026-09-12 and
#: nothing writes the file), and `uptake_probe`, until #4656 retired it (its label corpus is
#: spent and no run can write it a table — the note above `INSTRUMENTS` in the module is the
#: record). Both stay out on purpose: every test below seeds this set, so a re-added entry
#: would read `missing` through ~140 nodes and no round could tell its own work from the
#: fixture's drift.
ALL_KEYS = ("retrieval_nightly", "iv_metrics",
            "landed_outcomes", "tool_quality", "funnel_census",
            "gate_to_land_lag", "behaviour_exhibit")

#: #4656: the arm #4324's hand-run grace was measured on is retired, so the bound needs an
#: arm of its own to be pinned against. Declared HERE, in the fixture, with exactly the shape
#: the hand-run branch reads — `hand_run_by_ruling` set, `cadence_days` None, `scheduled_by`
#: None — and weight 0.0, because an arm a test invented must not be able to move a published
#: composite even by accident. It reaches `build_row` through `_row(instruments=...)` and is
#: never in `EII.INSTRUMENTS`, which is the point: the thing under test is #4324's bound on the
#: FLAG, not #4656's choice about one arm, so the bound stays pinned across whichever arm
#: carries the flag next.
HAND_RUN_KEY = "hand_run_fixture"
HAND_RUN_ARM = EII.Instrument(
    key=HAND_RUN_KEY,
    title="Fixture arm hand-run by ruling",
    artifact=lambda: Path("/fixture/hand-run-fixture"),
    pattern="hand-*.json",
    value_path="classifier.precision",
    unit="rate",
    polarity="up",
    weight=0.0,
    weight_why="fixture only: ruled like the arm it stands in for, so it cannot move a "
               "published total even if a test forgets to exclude it",
    cadence_days=None,
    hand_run_by_ruling=True,
    scheduled_by=None,
    consumer=EII.Consumer("tests/test_eval_instrument_index.py",
                          "fixture arm: it proves the hand-run grace ages an arm out; no "
                          "writer produces it",
                          compares_rows=False),
    n_path="classifier.n_positives",
)

#: A second fixture arm, for the case that used to be uptake's: a store resolving INSIDE the
#: code tree instead of under `DATA_ROOT` (#4210 — such a store is tmpfs on a box without a
#: separate data disk, so it is gone on reboot and reads `missing`, not `insufficient-series`).
#: `inside_code_tree` is published per component and stays in the module, so the case is still
#: proved by an arm that is not a lie about the live table.
CODE_TREE_KEY = "code_tree_fixture"
CODE_TREE_ARM = EII.Instrument(
    key=CODE_TREE_KEY,
    title="Fixture arm whose store resolves inside the code tree",
    artifact=lambda: Path("/fixture/code-tree"),
    pattern="probe-*.json",
    value_path="classifier.precision",
    unit="rate",
    polarity="up",
    weight=0.0,
    weight_why="fixture only: the in-tree store case needs an arm to carry it, and a weighted "
               "one would let a test fixture into the composite",
    cadence_days=7,
    hand_run_by_ruling=False,
    scheduled_by=None,
    consumer=EII.Consumer("tests/test_eval_instrument_index.py",
                          "fixture arm: nothing runs it, which is why its rows go stale",
                          compares_rows=False),
    n_path="classifier.n_positives",
)


def _fixture_row(tmp_path, day: str, *, arm: EII.Instrument, values: dict | None = None,
                 **kw):
    """One row of the real seven plus `arm`, whose newest artifact is `day`.

    `day` is the literal-date idiom every other node in this file uses, carried in as the
    arm's `days` entry. Each fixture arm has an EXPLICIT builder in `_seed` — for
    `HAND_RUN_KEY`, `hand-<day>.json` with `probe_timestamp` from that day and
    `classifier.precision` at the 1.0 this helper passes in, the document shape the retired
    `uptake_probe` arm read, so the branch under test sees what it saw in the live series on
    2026-11-19 and 2026-11-24. There is no fallthrough: a key with no builder dies at
    `_seed`'s `raise AssertionError`, which is why a fixture has to be written as one rather
    than named into the row. The live arms keep `GOOD_VALUES`, so anything a node asserts
    about the fixture arm is a difference against an otherwise identical row.
    """
    return _row(tmp_path, dict(GOOD_VALUES, **{arm.key: 1.0}, **(values or {})),
                instruments=tuple(EII.INSTRUMENTS) + (arm,),
                days={arm.key: day}, **kw)


def _instr(key: str):
    return next(i for i in EII.INSTRUMENTS if i.key == key)


def _component(row: dict, key: str) -> dict:
    return next(c for c in row["components"] if c["key"] == key)


# ── artifacts shaped exactly as each writer emits them ────────────────────────
#
# These builders are positive controls for the value pointers: a pointer that
# drifted from the writer's real document shape fails here rather than publishing
# a `no-value` row forever.

def _seed_json(store: Path, name: str, doc: dict) -> Path:
    store.mkdir(parents=True, exist_ok=True)
    (store / name).write_text(json.dumps(doc) + "\n", encoding="utf-8")
    return store / name


def _seed_series(store: Path, name: str, rows: list[dict]) -> Path:
    store.mkdir(parents=True, exist_ok=True)
    (store / name).write_text("".join(json.dumps(r) + "\n" for r in rows),
                              encoding="utf-8")
    return store / name


def _baseline_doc(rate: float, ci: list[float] | None = None, n: int = 74) -> dict:
    overall: dict = {"n_queries": 81, "doc_hit_rate": rate}
    if ci is not None:
        overall["ci95"] = {"doc_hit_rate": {"ci": ci, "n": n, "kind": "wilson"}}
    return {"label": "nightly-20261012", "summary": {"overall": overall}}


def _seed(store: Path, key: str, day: str, value) -> Path:
    """Write one instrument's artifact the way its own writer writes it."""
    if key == "retrieval_nightly":
        compact = day.replace("-", "")
        return _seed_json(store, f"nightly-{compact}-{compact}-060351.json",
                          _baseline_doc(value, [value - 0.06, value + 0.06]))
    if key == "iv_metrics":
        return _seed_series(store, "iv-metrics.jsonl", [{
            "recorded_at": f"{day}T08:00:52+00:00", "dropped_rate": value,
            "llm_calls": 754, "observations": 1420}])
    if key == "landed_outcomes":
        # `scripts/automod/landed_outcomes.py::rate` publishes a share as a RECORD,
        # never a string — {k, n, rate, ci_low, ci_high} with Wilson bounds over the
        # same n it prints — and `by_author.<arm>.later_undo_7d` stores that dict.
        # `app/tool_quality.py::rate` is the one that emits the "k / n" STRING, and
        # the tool_quality fixture below is where that form is seeded.
        k = int(round(value * 40))
        # Wilson bounds cannot leave [0,1]; this naive +/- has to be clamped, or a
        # fixture at rate 0.0 (the clause-3 weights do use one) publishes -0.05 as
        # the lower bound of a share — a document no writer emits, and one an
        # interval-validating reader would be right to reject.
        undo = {"k": k, "n": 40, "rate": round(value, 4),
                "ci_low": round(max(0.0, value - 0.05), 4),
                "ci_high": round(min(1.0, value + 0.05), 4)}
        assert 0.0 <= undo["ci_low"] <= undo["rate"] <= undo["ci_high"] <= 1.0, undo
        row = {"generated_at": f"{day}T08:00:00+00:00",
               "by_author": {"agent": {"commits": 40, "later_undo_7d": undo}}}
        return _seed_series(store, "landed_outcomes.jsonl", [row])
    if key == "tool_quality":
        # `app/tool_quality.py::rate` refuses to print a bare count: "k / n".
        return _seed_json(store, f"{day}.json", {
            "schema": 1, "date": day,
            "corpus": {"total_calls": 300, "total_empty": int(value * 300)},
            "corpus_rates": {"empty": f"{int(value * 300)} / 300"}})
    if key == "gate_to_land_lag":
        # The recorder's OWN row shape, as `scripts/maintenance/gate_to_land_lag.py`
        # appends it: `p50`/`p90`/`p99` in SECONDS at the top level beside the `n`
        # rounds they were computed over, stamped by `generated_at`. The numbers are
        # the live journal's (2026-10-29 row, 1509 rounds), because a pointer that
        # drifted from the writer's real document has to fail here, not publish a
        # `no-value` arm forever.
        return _seed_series(store, GTL.RECORD_NAME, [{
            "generated_at": f"{day}T08:06:26+00:00", "n": 1509,
            "p50": value, "p90": 147.32102589607243, "p99": 3315.6,
            "min": 0.41, "max": 4500.0, "over_bucket": 118, "over_ceiling": 0,
            "ceiling_s": 4500.0, "bucket_s": 600.0, "ledger_lines": 64147,
            "gate_pass_rows": 24899, "promoted_rows": 1509,
            "rounds_only_in_archives": 1093, "gate_without_promoted": 7,
            "ledger_files": 3, "state_dir": str(GTL.record_path().parent)}])
    if key == "behaviour_exhibit":
        # `app/behaviour_exhibit.py` writes ONE record per run into
        # `behaviour-exhibit-<YYYY-MM-DD>.jsonl`: the per-behaviour `rows`, and beside
        # them `worker_pooled` — the single pooled worker scalar this arm reads, as
        # `{k, n, rate, ci_low, ci_high}` (the `landed_outcomes` pair shape, for the same
        # reason: the interval comes from the writer, not from a re-derivation here). The
        # denominator is the live 2026-11-04 artifact's own worker N for
        # `tool-call-caption-present`, 156,286, and the ±0.00145 half-width is that N's
        # own Wilson half-width — a fixture missing a field the writer always emits is
        # where a drifted pointer hides.
        n = 156286
        k = int(round(value * n))
        return _seed_series(store, f"behaviour-exhibit-{day}.jsonl", [{
            "schema": 1, "measured_at": f"{day}T02:24:50+00:00",
            "rows": [{"id": "tool-call-caption-present", "status": "measured",
                      "by_population": {"worker": {
                          "situations_encountered": n, "exhibited": k,
                          "status": "measured"}}}],
            "worker_pooled": {"population": "worker", "k": k, "n": n,
                              "rate": round(k / n, 6),
                              "ci_low": round(max(0.0, value - 0.00145), 6),
                              "ci_high": round(min(1.0, value + 0.00145), 6)}}])
    if key == HAND_RUN_KEY:
        # The shape the retired `uptake_probe` arm read — a dated probe table whose newest
        # date is the arm's age — so the branch under test sees what it saw in the live
        # series on 2026-11-19 and 2026-11-24.
        return _seed_json(store, f"hand-{day}.json", {
            "probe_timestamp": f"{day}T09:15:00+00:00",
            "classifier": {"precision": value, "n_positives": 7}})
    if key == CODE_TREE_KEY:
        return _seed_json(store, f"probe-{day}.json", {
            "probe_timestamp": f"{day}T09:15:00+00:00",
            "classifier": {"precision": value, "n_positives": 9}})
    if key == "funnel_census":
        return _seed_json(store, f"funnel-{day}.json", {
            "artifact": "funnel-census", "version": 1, "item": "#2507",
            "measured_at": f"{day}T09:00:00+00:00",
            "stages": [{"stage": "produced", "measured": True, "unit": "artifacts",
                        "k": 90, "n": 100, "rate": 0.9, "ci95": [0.82, 0.94]},
                       {"stage": "surfaced", "measured": True, "unit": "rows",
                        "k": 30, "n": 50, "rate": value, "ci95": [0.46, 0.72]}]})
    raise AssertionError(f"no fixture builder for {key}")


def _seed_all(tmp_path: Path, values: dict, *, omit: tuple[str, ...] = (),
              days: dict | None = None) -> dict:
    """Root overrides for the real INSTRUMENTS tuple, one tmp store per key.

    A key in `values` that is not in `ALL_KEYS` is one of this file's fixture arms
    (`HAND_RUN_KEY`, `CODE_TREE_KEY`): it is seeded too, because a node that declared the arm
    through `_row(instruments=...)` still needs its artifact to exist.
    """
    days = days or {}
    roots: dict[str, Path] = {}
    for key in list(ALL_KEYS) + [k for k in values if k not in ALL_KEYS]:
        store = tmp_path / "roots" / key
        if key in omit:
            # The declared location exists in the table and holds nothing, which
            # is the real shape of a dead instrument: a store the writer never
            # reached, not a path nobody declared.
            roots[key] = tmp_path / "declared-but-empty" / key
            continue
        _seed(store, key, days.get(key, FRESH), values[key])
        roots[key] = store
    return roots


def _row(tmp_path: Path, values: dict, *, omit: tuple[str, ...] = (),
         instruments=None, days: dict | None = None, prior_rows: int = 0,
         extra_rows: list[dict] | None = None):
    out = tmp_path / "index"
    out.mkdir(parents=True, exist_ok=True)
    for row in (extra_rows or []):
        EII.append_row(row, out)
    assert len(EII.read_series(out)) == len(extra_rows or [])
    assert len(extra_rows or []) == prior_rows, "the fixture and its count agree"
    row = EII.build_row(instruments or EII.INSTRUMENTS, now=NOW,
                        root_overrides=_seed_all(tmp_path, values, omit=omit,
                                                 days=days),
                        out_dir=out, code_root=tmp_path / "code")
    path = EII.append_row(row, out)
    return row, path, out


def _prior_row(declared: float, equal: float, delta_declared: float,
               delta_equal: float, *, date: str = "2026-10-12",
               qualities: dict | None = None) -> dict:
    """A published prior row, already read: the shape `delta_vs_prior` is taken
    against, and the history the flat-headline window is cut from."""
    return {"schema": 1, "date": date, "generated_at": f"{date}T03:40:00+00:00",
            "totals": {"status": "ok", "declared_weights": declared,
                       "equal_weights": equal, "scored": 6, "of": 7},
            "delta_vs_prior": {"declared_weights": delta_declared,
                               "equal_weights": delta_equal},
            # A key `qualities` names that is not in ALL_KEYS is one of this file's
            # fixture arms; it has to appear in the prior row's components too, or a
            # flat-window reading of that arm has no history to be flat over.
            "components": [{"key": k,
                            "quality": (declared if qualities is None
                                        else qualities.get(k))}
                           for k in list(ALL_KEYS)
                           + [k for k in (qualities or {}) if k not in ALL_KEYS]]}


GOOD_VALUES = {
    "retrieval_nightly": 0.689,      # up is better
    "iv_metrics": 0.0451,            # down is better -> quality 0.955
    "landed_outcomes": 0.075,        # down is better -> quality 0.925
    "tool_quality": 0.04,            # down is better -> quality 0.96
    "funnel_census": 0.6,            # share, reported not averaged
    "gate_to_land_lag": 17.687,      # SECONDS, reported not averaged (#3541)
    # The live store's own caption-arm worker rate on 2026-11-04 (141,558 / 156,286).
    # A share pooled over the worker population, reported and never averaged (#3886).
    "behaviour_exhibit": 0.9058,
}


#: The two arms published with weight 0.0: `gate_to_land_lag` and `behaviour_exhibit`
#: are carried in the
#: table and excluded from the composite (#3541), so the "every weight is
#: positive" sweep below has to name it rather than silently pass it.
ZERO_WEIGHT_KEYS = ("gate_to_land_lag", "behaviour_exhibit")


# ── clause 1: one dated row, >=6 components, every declared field ─────────────

def test_run_appends_one_dated_row_covering_seven_components_with_every_declared_field(tmp_path):
    """Clause 1 (#2597, grown to eight arms by #3541 and nine by #3886, back to eight
    when #4169 retired `automod_scorecard` and to seven when #4656 retired
    `uptake_probe`): running the
    publisher appends ONE dated row under the data root covering >=6 components, each
    carrying its instrument path, newest-artifact date, tier, weight, unit and latest
    value.

    The count is asserted rather than sampled because an instrument that is absent from
    the published row is invisible: `behaviour_exhibit` earned its place in the table
    precisely because the sweep's store was not in it, so its death could not be
    reported. A table that quietly dropped an arm would keep printing a composite."""
    row, path, out = _row(tmp_path, GOOD_VALUES)

    assert path == out / "instrument-index.jsonl"
    rows = EII.read_series(out)
    assert len(rows) == 1, "one run appends exactly one row"
    assert row["date"] == "2026-10-13"
    assert row["item"] == "#2597"

    components = row["components"]
    assert len(components) == 7, (
        "seven instruments: the nine #3886 shipped, less the `automod_scorecard` arm "
        "#4169 retired and the `uptake_probe` arm #4656 retired — and an arm that fell out "
        "for want of an update would leave this list at six, which is the failure this "
        "count is here to catch")
    assert len(components) >= 6
    assert sorted(c["key"] for c in components) == sorted(ALL_KEYS)
    for c in components:
        assert c["instrument_path"], c["key"]
        assert c["tier"] in (0, 1, 2), c
        if c["key"] in ZERO_WEIGHT_KEYS:
            assert c["weight"] == 0.0, c
        else:
            assert 0.0 < c["weight"] <= 1.0, c
        assert c["unit"], c
        assert c["weight_why"], c
        assert c["status"], c
        # The fresh arms carry a latest value; the seeded date is the one
        # written above, read back off the file name or the row's own timestamp.
        assert c["newest_artifact"] == FRESH, c
        assert c["value"] is not None, c
    assert row["weights_sum_declared"] == 1.0

    # The interval rides along where the source carries one (#696), and the
    # funnel's unit comes out of the census's own stage denominator field.
    retrieval = _component(row, "retrieval_nightly")
    assert retrieval["ci95"] == pytest.approx([0.629, 0.749], abs=1e-3)
    assert retrieval["denominator"] == 74
    assert _component(row, "funnel_census")["unit"] == "rows"

    # #3541: the lag arm reports the recorder's own percentile, in seconds, over
    # the recorder's own `n` — a value the table shows and no total divides.
    lag = _component(row, "gate_to_land_lag")
    assert lag["value"] == pytest.approx(17.687)
    assert lag["unit"] == "seconds"
    assert lag["denominator"] == 1509
    assert lag["polarity"] == "down"
    assert lag["weight"] == 0.0 and lag["contributes"] is False
    assert lag["in_total_denominator"] is False

    # The two totals and the delta against the prior row are in the row itself.
    assert row["totals"]["status"] == "ok"
    assert row["totals"]["declared_weights"] is not None
    assert row["totals"]["equal_weights"] is not None
    assert row["delta_vs_prior"]["declared_weights"] is None, "no prior row yet"
    assert row["history_rows"] == 0


def test_the_lag_arm_reports_its_own_percentile_in_seconds_over_its_own_n(tmp_path):
    """#3541 clause 2: the arm reads `p50` out of the recorder's own newest row and
    reports it in seconds over that row's own `n`. The seeded value is 17.687 and
    the denominator 1509 — both the live journal's 2026-10-29 numbers — so a
    `value_path` or `n_path` that drifted from the recorder's real row shape fails
    here rather than publishing an empty arm.

    The status is `not-a-rate`, and that is the module's honest verdict rather than a
    defect to work around: `read_instrument` refuses any value outside 0..1, which is
    exactly what a latency of 17.687 seconds is. `funnel_census` arrives the same way
    on live data. What the arm must still publish is the number, its unit and the
    round count it was computed over — an excluded component that printed nothing
    would be indistinguishable from a dead one.

    The second half is the part a zero could fake: with the journal absent the arm
    reads `missing` with `value` None. A publisher that defaulted a missing
    percentile to 0.0 would publish a perfect 0-second gate-to-land lag on the day
    the recorder died — and `down` polarity would score that as quality 1.0."""
    row, _, _ = _row(tmp_path, GOOD_VALUES)
    lag = _component(row, "gate_to_land_lag")
    assert lag["status"] == "not-a-rate", (
        "a p50 of 17.687 s is outside 0..1 by definition, so the module's share "
        f"sanity check refuses it by design; got {lag['status']!r}")
    assert lag["value"] == pytest.approx(17.687), (
        "the value is published even though it is not scored")
    assert lag["unit"] == "seconds"
    assert lag["denominator"] == 1509, "the percentile is quoted over the recorder's n"
    assert "may not enter the total" in lag["detail"], lag["detail"]

    absent, _, _ = _row(tmp_path / "absent", GOOD_VALUES, omit=("gate_to_land_lag",))
    missing = _component(absent, "gate_to_land_lag")
    assert missing["status"] == "missing", (
        "a journal that is not there must read as absence, never as a lag of zero")
    assert missing["value"] is None and missing["quality"] is None
    assert missing["tier"] == 0, (
        "0.0 seconds would score a perfect 1.0 under `down` polarity, so absence has "
        "to arrive as absence — and an absent arm cannot be tier 2 either")


def test_the_lag_arm_is_carried_in_the_table_and_excluded_from_both_totals(tmp_path):
    """#3541 clause 3, the ruling made arithmetic: a p50 in seconds is published in
    the table and contributes nothing to either composite.

    The precedent is `funnel_census`, and the mechanism is the one it already uses
    — `weight=0.0` plus `averageable=False` — not a second exclusion. The check is
    a difference, not a reading of the flags: the same fixtures are published
    twice, once through the whole table and once with the lag arm taken
    out of it, and the two composites must be equal to the digit. (#3886 grew the
    table to nine arms underneath this test; the comparison is a difference, so it
    still says what it said — and `behaviour_exhibit` is excluded the same way, for
    which `test_the_exhibit_arm_is_excluded_from_both_totals_and_still_printed` is the
    direct form.) A `seconds` value
    that ever reached a weighted total would move that number by roughly 4 points
    (17.687 x 0.05 of weight against a ~0.6 composite), which is why equality here
    is the proof rather than the entry's own `weight=0.0`."""
    with_lag, _, _ = _row(tmp_path, GOOD_VALUES)
    without = tuple(i for i in EII.INSTRUMENTS if i.key != "gate_to_land_lag")
    assert len(without) == len(EII.INSTRUMENTS) - 1, (
        "positive control: the arm is in the table, so the reduced run is a real "
        "subtraction and not a no-op that would make the equality below vacuous")
    without_lag, _, _ = _row(tmp_path / "without", GOOD_VALUES, instruments=without)

    assert with_lag["totals"]["declared_weights"] == pytest.approx(
        without_lag["totals"]["declared_weights"])
    assert with_lag["totals"]["equal_weights"] == pytest.approx(
        without_lag["totals"]["equal_weights"])
    assert with_lag["totals"]["scored"] == without_lag["totals"]["scored"], (
        "the lag arm is reported, not scored: the denominator of both totals "
        "cannot move when it is added")

    keys = [c["key"] for c in with_lag["components"]]
    assert "gate_to_land_lag" in keys, "the published table still carries the row"
    assert len(keys) == len(EII.INSTRUMENTS) == 7, (
        "the row covers exactly the declared table: seven arms since #4656 retired "
        "`uptake_probe`, and a component dropped on the way to the row would show here "
        "rather than as a silently smaller table")
    lag = _component(with_lag, "gate_to_land_lag")
    assert lag["weight"] == 0.0
    assert lag["averageable"] is False
    assert lag["contributes"] is False and lag["in_total_denominator"] is False
    assert with_lag["weights_sum_declared"] == pytest.approx(1.0), (
        "adding the arm cannot have re-scaled the five weighted arms")
    excluded = {e["key"]: e for e in with_lag["totals"]["excluded"]}
    assert "gate_to_land_lag" in excluded, (
        "the exclusion has to be PRINTED, the same way the funnel's is — a silent "
        "omission is indistinguishable from a component that never arrived")
    assert excluded["gate_to_land_lag"]["weight"] == 0.0, (
        "the excluded block prints the weight sum it would have carried, so a "
        "non-zero weight here would be seconds entering the total")

    # The printed form, not just the JSON: `--print` is the only form a human
    # reads. The arm's own line carries its value and its unit, and it is named in
    # the excluded block — which is what makes "carried but not averaged" legible
    # rather than a reader having to diff the two totals.
    text = EII.render(with_lag)
    lag_line = next((ln for ln in text.splitlines()
                     if ln.startswith("gate_to_land_lag  ")), None)
    assert lag_line is not None, "the printed table omits the lag arm entirely"
    assert "seconds" in lag_line and "17.687" in lag_line and "1509" in lag_line, lag_line
    assert "0.00" in lag_line, f"the weight column must print 0.00: {lag_line}"
    assert "excluded from the total: gate_to_land_lag" in text, (
        "the printed exclusions must name the arm beside the funnel's")

    # And the case where `averageable=False` is the ONLY rail doing the work.
    # 17.687 s is caught by the share sanity check before any flag is consulted, so
    # a lag arm seeded at 17.687 alone would leave the flag untested; a fast day
    # whose p50 is 0.5 s passes that check and reads `measured`. There it must still
    # contribute nothing — which is the flag, exactly as `funnel_census` is pinned.
    fast = dict(GOOD_VALUES, gate_to_land_lag=0.5)
    fast_row, _, _ = _row(tmp_path / "fast", fast)
    fast_lag = _component(fast_row, "gate_to_land_lag")
    assert fast_lag["status"] == "measured", (
        "the fixture for this half must be a lag a share check would let through, "
        f"got {fast_lag['status']!r}")
    assert fast_lag["quality"] == pytest.approx(0.5), (
        "a quality IS computed for it — which is precisely why the exclusion cannot "
        "rest on the value check, and is what `funnel_census` shows too")
    assert fast_lag["contributes"] is False and fast_lag["in_total_denominator"] is False
    fast_without, _, _ = _row(tmp_path / "fast-without", fast, instruments=without)
    assert fast_row["totals"]["declared_weights"] == pytest.approx(
        fast_without["totals"]["declared_weights"])
    assert fast_row["totals"]["equal_weights"] == pytest.approx(
        fast_without["totals"]["equal_weights"])


def test_the_series_default_lives_under_the_data_root():
    """The publisher's own artifact is a store like every other one it reads."""
    from app import paths

    rel = paths.EVAL_INSTRUMENT_INDEX_DIR.relative_to(paths.DATA_ROOT)
    assert rel == Path("eval") / "instrument-index"


def test_a_component_with_a_short_series_reports_insufficient_series_not_flat(tmp_path):
    """A component whose series is shallower than the flat rule's own window may not be
    read as a flat line: with 2 prior rows plus this one the answer is
    `insufficient-series(3 of 4 rows)`, not a verdict about the metric.

    The shortness comes from the fixture's 2-row series, not from a store's file count, so
    it is a property of any component the publisher is handed — which is why the two arms
    here are `landed_outcomes` and #4656's fixture arm. The retired `uptake_probe` cannot
    stand in any more: since #4324 an arm whose newest artifact is past
    `HAND_RUN_GRACE_DAYS` is excluded before the flat check runs at all.
    """
    short_priors = [_prior_row(0.6, 0.5, 0.01, 0.01,
                                qualities={**{k: 0.5 for k in ALL_KEYS},
                                           CODE_TREE_KEY: 0.5})] * 2
    row, _, _ = _fixture_row(tmp_path, FRESH, arm=CODE_TREE_ARM,
                             extra_rows=short_priors, prior_rows=2)
    assert row["history_rows"] == 2
    for key in ("landed_outcomes", CODE_TREE_KEY):
        assert _component(row, key)["flat_check"] == "insufficient-series(3 of 4 rows)"
        assert "vanity" not in _component(row, key)["flat_check"]


def test_a_component_flat_for_four_rows_while_the_composite_moved_is_named(tmp_path):
    """The vanity-metric detector: Druid's punchline is a vanity dashboard flat at
    92% all year while the weekly score fell 83% to 60%, so a component flat across
    the whole 4-row window while the composite moved is named as a candidate. The
    window has to be deep enough first: 3 priors plus this row is 4 values.

    The flat arm is #4656's fixture arm, held at 0.5 in every row of the window. It used
    to be `uptake_probe`, and that choice had rotted before this round: since #4324 an arm
    flagged `hand_run_by_ruling` whose newest artifact is past `HAND_RUN_GRACE_DAYS` is
    excluded before the flat check ever runs, and that arm's store was 68 days stale the
    day it was retired — so a flat line asserted through it was a line the live row never
    draws. Flatness is a property of a series, so it belongs on an arm the fixture can put
    in the table.
    """
    priors = [_prior_row(declared=0.5, equal=0.5, delta_declared=0.01,
                         delta_equal=0.01, date=f"2026-10-{11 - i:02d}",
                         qualities={**{k: 0.4 for k in ALL_KEYS},
                                    CODE_TREE_KEY: 0.5})
                for i in range(3)]
    # The fixture arm holds at 0.5 in every prior row and again in this one, so its
    # series is four identical values; every other arm moves.
    values = dict(GOOD_VALUES, **{CODE_TREE_KEY: 0.5})
    row, _, _ = _row(tmp_path, values,
                     instruments=tuple(EII.INSTRUMENTS) + (CODE_TREE_ARM,),
                     days={CODE_TREE_KEY: FRESH},
                     extra_rows=priors, prior_rows=3)

    assert row["history_rows"] == 3
    assert row["delta_vs_prior"]["declared_weights"] not in (None, 0), (
        "the composite has to move for a flat component to be a finding")
    carried = _component(row, CODE_TREE_KEY)
    assert carried["quality"] == 0.5
    assert carried["flat_check"].startswith("flat over 4 rows while the composite moved")
    assert "candidate vanity metric" in carried["flat_check"]
    assert _component(row, "landed_outcomes")["flat_check"] == "moving", (
        "every arm but the pinned one moves: its quality is 1 - 0.075, against 0.4 in "
        "each of the three prior rows")


# ── clause 2: absence excludes, never penalises ───────────────────────────────

def test_an_absent_instrument_is_recorded_missing_and_enters_neither_numerator_nor_denominator(tmp_path):
    """Clause 2: a component whose declared artifact path does not exist is
    recorded `missing` and contributes to neither the numerator nor the
    denominator — it can neither add a pass nor dilute one."""
    row, _, _ = _row(tmp_path, GOOD_VALUES, omit=("tool_quality",))

    missing = _component(row, "tool_quality")
    assert missing["status"] == "missing"
    assert missing["tier"] == 0, "an instrument with no artifact is tier 0"
    assert missing["value"] is None and missing["quality"] is None
    assert missing["contributes"] is False
    assert missing["in_total_denominator"] is False
    assert missing["instrument_path"] == str(tmp_path / "declared-but-empty"
                                             / "tool_quality")

    totals = row["totals"]
    assert totals["scored"] == 3, (
        "three arms in the denominator: retrieval, iv_metrics and landed_outcomes — "
        "`funnel_census` is measured but not averageable, and the fourth scored arm this "
        "message used to name, `uptake_probe`, is retired (#4656)")
    assert [e["key"] for e in totals["excluded"] if e["status"] == "missing"] == \
        ["tool_quality"]
    # 1.0 minus the missing arm (0.13) and the non-averageable share (0.06):
    # the renormalisation is printed, not implied by a changed denominator.
    assert totals["renormalised_weight_sum"] == pytest.approx(0.81)
    assert not any(e["key"] == "tool_quality" and e["status"] == "measured"
                   for e in totals["excluded"])


def test_an_absent_instrument_cannot_contribute_a_pass_even_at_a_perfect_score(tmp_path):
    """The negative control the clause asks for: an instrument that is absent
    cannot be the reason a total reads 1.0."""
    values = dict(GOOD_VALUES, tool_quality=0.0)   # 0.0 empty-returns = perfect
    row, _, _ = _row(tmp_path, values, omit=("tool_quality",))
    assert _component(row, "tool_quality")["quality"] is None
    assert row["totals"]["declared_weights"] < 1.0


def test_with_all_but_one_instrument_missing_the_total_refuses_rather_than_reading_100_percent(tmp_path):
    """Clause 2's fixture: all but one instrument missing, and the one that
    survives scores 100% — the total must refuse, not publish that as a composite.
    Six of the seven are omitted (#3541 grew the table to eight arms, #3886 to nine,
    #4169 retired `automod_scorecard` back to eight, #4656 retired `uptake_probe` to
    seven), the surviving one being `retrieval_nightly`."""
    row, _, _ = _row(tmp_path, {"retrieval_nightly": 1.0},
                     omit=("iv_metrics", "landed_outcomes",
                           "tool_quality", "funnel_census",
                           "gate_to_land_lag", "behaviour_exhibit"))

    totals = row["totals"]
    assert totals["status"] == "refused"
    assert totals["declared_weights"] is None
    assert totals["equal_weights"] is None
    assert totals["scored"] == 1, "one survivor, and it scores a perfect 1.0"
    assert totals["min_scored"] == EII.MIN_SCORED_COMPONENTS
    assert "refuses" in row["headline"]
    assert "1.0" not in json.dumps({"declared": totals["declared_weights"]})
    assert len(row["dead_or_stale"]) == 6, (
        "every omitted arm is named, and the count is the table less its one survivor — "
        "an arm that fell out of the declaration would lower this number silently")
    assert {d["status"] for d in row["dead_or_stale"]} == {"missing"}


def test_a_stale_instrument_is_excluded_and_named_with_its_declared_cadence(tmp_path):
    """A component older than its own declared cadence contributes `stale` and
    leaves the denominator, with the renormalisation visible."""
    # `tool_quality` carries a declared cadence of 7 days and is not hand-run, so it
    # is the arm this behaviour belongs on now that `automod_scorecard` is retired
    # (#4169) — the test is about the staleness rule, never about that arm.
    row, _, _ = _row(tmp_path, GOOD_VALUES, days={"tool_quality": "2026-09-11"})

    stale = _component(row, "tool_quality")
    assert stale["status"] == "stale"
    assert stale["age_days"] == 32
    assert stale["tier"] == 1, "rows are not arriving, so nothing is tracked over time"
    assert stale["contributes"] is False and stale["in_total_denominator"] is False
    assert "cadence of 7 d" in stale["detail"]
    assert "tool_quality" in [d["key"] for d in row["dead_or_stale"]]



def test_a_hand_run_arm_inside_the_grace_still_counts(tmp_path):
    """Several instruments are hand-run by ruling, so no cadence test is applied to them
    and an arm 23 days into a 30-day grace is a measurement, not an outage.

    The arm is #4656's fixture (`HAND_RUN_ARM`): `cadence_days: None`,
    `hand_run_by_ruling: True`, `scheduled_by: None`, declared by this file and handed to
    `build_row` through `_row(instruments=...)`. The live arm #4324 measured the rule on —
    `uptake_probe`, whose probe exits 3 and writes no table below a 0.70 precision floor —
    has since been retired by #4656, and the bound belongs to the FLAG rather than to that
    arm: a declared fixture arm is what keeps it pinned whichever arm carries the flag next.
    Weight 0.0, so it is trusted and `measured` while adding nothing to the composite.
    """
    row, _, _ = _fixture_row(tmp_path, "2026-09-20", arm=HAND_RUN_ARM)
    c = _component(row, HAND_RUN_KEY)

    #: Asserted on the PUBLISHED component, not on `HAND_RUN_ARM`: the row is what a
    #: reader and the guard both act on, and a fixture that declared the shape but never
    #: had it echoed into the artifact could not tell you the publisher read it at all.
    assert c["hand_run_by_ruling"] is True and c["cadence_days"] is None, (
        "the row carries the two fields the grace branch selects on — hand-run by "
        "ruling, with no cadence of its own to be late against")
    assert c["status"] == "measured"
    assert c["age_days"] == 23
    assert c["contributes"] is True
    assert c["in_total_denominator"] is True
    assert not any(d["key"] == HAND_RUN_KEY for d in row["dead_or_stale"])


def test_a_hand_run_arm_older_than_the_grace_is_stale_and_leaves_the_total(tmp_path):
    """#4324: `hand_run_by_ruling` opts an arm out of its cadence test, not out of
    staleness. An arm whose newest artifact is older than `HAND_RUN_GRACE_DAYS` (30 d)
    publishes `stale`, drops out of the denominator, and is named in both blocks.

    That is the finding #4656 then acted on by removing the arm it was measured on: the live
    series carried it as `measured`, value 1.0, `contributes: true` at 60 d on 2026-11-19 and
    65 d on 2026-11-24, while its store held three dated tables, newest 2026-09-20. The bound
    stays asserted here on a declared fixture arm, because deleting one arm is a decision
    about that arm and this is the guard on the flag.
    """
    row, _, _ = _fixture_row(tmp_path, "2026-08-09", arm=HAND_RUN_ARM)
    c = _component(row, HAND_RUN_KEY)

    assert c["status"] == "stale", c
    assert c["contributes"] is False, c
    assert c["in_total_denominator"] is False, c
    assert c["age_days"] == 65, c
    assert any(d["key"] == HAND_RUN_KEY for d in row["dead_or_stale"]), row["dead_or_stale"]
    assert any(e["key"] == HAND_RUN_KEY for e in row["totals"]["excluded"]), (
        row["totals"]["excluded"])


def test_a_hand_run_arm_at_exactly_the_grace_counts_and_one_day_past_does_not(tmp_path):
    """The bound is `age_days > HAND_RUN_GRACE_DAYS`, not `>=`: at exactly 30 days the
    arm still measures, at 31 it is out. This is the edge the constant's own comparison
    turns on, and a bound asserted only at 65 days cannot tell you whether 30 passes.

    Two fixture dirs, two arm dates, one row each, and the same `NOW` — the only thing
    moving is the artifact's day. The arm is #4656's fixture passed through
    `instruments=`, because the edge belongs to the flag and not to the arm that happened
    to hold it; #4656 retired that arm, and this node is why the retirement did not take
    the bound with it.
    """
    inside, _, _ = _fixture_row(tmp_path / "in", "2026-09-13", arm=HAND_RUN_ARM)
    outside, _, _ = _fixture_row(tmp_path / "out", "2026-09-12", arm=HAND_RUN_ARM)

    assert EII.HAND_RUN_GRACE_DAYS == 30, EII.HAND_RUN_GRACE_DAYS
    assert _component(inside, HAND_RUN_KEY)["status"] == "measured", inside["date"]
    assert _component(inside, HAND_RUN_KEY)["age_days"] == 30
    assert _component(outside, HAND_RUN_KEY)["status"] == "stale"
    assert _component(outside, HAND_RUN_KEY)["age_days"] == 31


def test_a_scheduled_arm_is_measured_up_to_its_cadence_and_stale_one_day_past(tmp_path):
    """The half of the arm-selection rule a grace-based bound can break: a hand-run
    horizon must not move a scheduled arm's. `tool_quality` declares
    `cadence_days = 7` with `hand_run_by_ruling = False`, so 7 d is inside and 8 d is
    stale — the same strict `age > limit` comparison, against the arm's own number.
    The far-past case is pinned by
    `test_a_stale_instrument_is_excluded_and_named_with_its_declared_cadence` at 32 d."""
    inside, _, _ = _row(tmp_path / "in", GOOD_VALUES, days={"tool_quality": "2026-10-06"})
    past, _, _ = _row(tmp_path / "out", GOOD_VALUES, days={"tool_quality": "2026-10-05"})

    assert _component(inside, "tool_quality")["hand_run_by_ruling"] is False
    assert _component(inside, "tool_quality")["age_days"] == 7
    assert _component(inside, "tool_quality")["status"] == "measured"
    assert _component(inside, "tool_quality")["contributes"] is True
    assert _component(past, "tool_quality")["age_days"] == 8
    assert _component(past, "tool_quality")["status"] == "stale"
    assert "cadence of 7 d" in _component(past, "tool_quality")["detail"], (
        "a scheduled arm still names its own declared cadence, unchanged")

def test_a_hand_run_stale_detail_names_the_grace_and_prints_no_empty_cadence(tmp_path):
    """Every hand-run arm has `cadence_days = None`, so the cadence wording would
    interpolate the word `None` into a published row. A hand-run verdict states the
    grace as a number instead, and never calls it a cadence.

    The arm is #4656's fixture because the defect this node catches lived in the detail
    BRANCH that `hand_run_by_ruling` selects: that branch needs an arm to select it, and
    once the arm which proved it is retired only a declared one can. Both halves of the
    title are asserted on the published sentence, which is the form the bug took: the word
    `None` must not appear, and neither must the word `cadence` — a hand-run arm has no
    cadence, so a detail that used the word would be attributing the breach to a number the
    arm never declared rather than to the grace the ruling set.
    """
    row, _, _ = _fixture_row(tmp_path, "2026-08-29", arm=HAND_RUN_ARM)
    c = _component(row, HAND_RUN_KEY)

    assert c["status"] == "stale", c
    assert c["age_days"] == 45, c
    assert "None" not in c["detail"], c["detail"]
    assert "cadence" not in c["detail"].lower(), c["detail"]
    assert "45 d old" in c["detail"], c["detail"]
    assert "30 d hand-run grace" in c["detail"], c["detail"]
    named = [d for d in row["dead_or_stale"] if d["key"] == HAND_RUN_KEY]
    assert named, row["dead_or_stale"]
    assert "None" not in named[0]["why"], named[0]
    assert "cadence" not in named[0]["why"].lower(), named[0]


def _field_comment(source: str, field: str) -> str:
    """The `#:` block attached directly above a dataclass field — that field's own
    documentation, as this module writes it, not a substring the check finds."""
    lines = source.splitlines()
    at = next(i for i, line in enumerate(lines) if line.startswith(f"    {field}:"))
    start = at
    while start > 0 and lines[start - 1].lstrip().startswith("#:"):
        start -= 1
    return "\n".join(lines[start:at])


def test_the_cadence_field_doc_states_the_grace_bound_not_a_suppression():
    """The sentence "it is never flagged stale" is what made the suppression look
    like the design, and #4324 measured what it cost: the 2026-11-19 published row
    carried the hand-run arm as measured at 60 d — the arm #4656 has since retired, which is the other half of the same finding. The doc now states the bound, names
    the constant, and cites the ruling and the witness."""
    src = Path(EII.__file__).read_text(encoding="utf-8")

    doc = _field_comment(src, "cadence_days")
    assert "never flagged stale" not in doc, doc
    assert "HAND_RUN_GRACE_DAYS" in doc, "the doc must name what bounds the arm"
    assert "#4324" in doc, "the rule, so nobody re-litigates the flag from memory"
    assert "60 d" in doc, f"the live witness belongs in the doc that excuses it: {doc}"

    # Same claim, second home: the `automod_scorecard` retirement note said this flag
    # "suppresses the staleness test outright". Checked across the WHOLE module with
    # whitespace flattened, because both times it was written it was wrapped mid-phrase
    # and a line-boundary-sensitive grep reads it as absent — the assertion would have
    # passed on the broken text.
    flat = " ".join(src.split())
    assert "suppresses the staleness test outright" not in flat, (
        "the retirement note still asserts the suppression is total; #4324 bounded it, "
        "so that claim is false in the tree")
    assert "is never flagged stale" not in flat



def test_an_artifact_whose_pointer_yields_nothing_is_a_named_refusal_not_a_zero(tmp_path):
    """The census's own convention, applied to the index: a stage it cannot
    measure arrives with a name and a denominator, never as a rate of 0."""
    store = tmp_path / "roots" / "funnel_census"
    row_values = dict(GOOD_VALUES)
    roots = _seed_all(tmp_path, row_values)
    _seed_json(store, "funnel-2026-10-12.json", {
        "artifact": "funnel-census", "version": 1,
        "stages": [{"stage": "produced", "measured": True, "unit": "artifacts",
                    "k": 90, "n": 100, "rate": 0.9},
                   {"stage": "surfaced", "measured": False, "refusal": "empty_denominator",
                    "denominator": 0, "detail": "the window held none"}]})
    row = EII.build_row(now=NOW, root_overrides=roots, out_dir=None,
                        code_root=tmp_path / "code")

    census = _component(row, "funnel_census")
    assert census["status"] == "no-value"
    assert census["value"] is None
    assert "named refusal" in census["detail"]
    assert census["contributes"] is False


def test_a_value_that_is_not_a_share_is_reported_and_never_averaged(tmp_path):
    """Unit mismatch is the near-certain defect of a composite over mixed
    writers, so a value outside 0..1 cannot enter the total at all."""
    roots = _seed_all(tmp_path, GOOD_VALUES)
    _seed_json(tmp_path / "roots" / "retrieval_nightly", "nightly-20261012-20261012.json",
               {"summary": {"overall": {"doc_hit_rate": 650.0}}})
    row = EII.build_row(now=NOW, root_overrides=roots, out_dir=None,
                        code_root=tmp_path / "code")

    retrieval = _component(row, "retrieval_nightly")
    assert retrieval["status"] == "not-a-rate"
    assert retrieval["contributes"] is False
    assert "outside 0..1" in retrieval["detail"]


def test_funnel_census_is_carried_in_the_table_and_excluded_from_the_average(tmp_path):
    """`averageable=False` is the declared answer to the unit risk: the census's
    stages divide by artifacts and rows interchangeably, so it is reported."""
    row, _, _ = _row(tmp_path, GOOD_VALUES)
    census = _component(row, "funnel_census")
    assert census["value"] == 0.6 and census["quality"] == 0.6
    assert census["contributes"] is False and census["in_total_denominator"] is False
    excluded = next(e for e in row["totals"]["excluded"] if e["key"] == "funnel_census")
    assert "not averaged" in excluded["reason"]


# ── clause 3: two totals, provably different, and the sign headline ───────────

def test_the_declared_weight_and_equal_weight_totals_differ_under_non_uniform_weights(tmp_path):
    """Clause 3: both totals in one row, and under non-uniform weights the two
    are different numbers — the test is non-vacuous by construction."""
    values = {"retrieval_nightly": 0.0,    # quality 0.00, weight 0.37 — the heaviest arm
              "iv_metrics": 0.90,          # quality 0.10, weight 0.26
              "landed_outcomes": 0.0,      # quality 1.00, weight 0.18
              "tool_quality": 0.9,         # quality 0.10, weight 0.13 — omitted below
              "funnel_census": 0.6,
              "gate_to_land_lag": 17.687,  # weight 0.0, reported not averaged
              "behaviour_exhibit": 0.9058}  # weight 0.0 too (#3886): in neither total
    row, _, _ = _row(tmp_path, values, omit=("tool_quality",))
    totals = row["totals"]

    assert totals["status"] == "ok"
    declared, equal = totals["declared_weights"], totals["equal_weights"]
    # The three scored arms' weights sum to 0.81 (0.37 + 0.26 + 0.18) since #4656 retired
    # `uptake_probe`, so:
    # (0.0*0.37 + 0.1*0.26 + 1.0*0.18) / 0.81 = 0.206 / 0.81 = 0.2543
    assert declared == pytest.approx(0.2543, abs=1e-4)
    assert equal == pytest.approx(0.3667, abs=1e-4), "unweighted mean of three"
    assert declared != equal, "a non-uniform weighting must show up in the number"
    assert abs(declared - equal) > 0.1


def test_a_sign_disagreement_between_the_two_totals_publishes_the_weights_decide_headline(tmp_path):
    """Clause 3's deliverable, implemented: when the two weightings disagree about
    the DIRECTION of the move, the headline is the disagreement, not the number."""
    # The prior's declared total sits at 0.70 because the scored arms' qualities below
    # weight out to 0.598/0.94 = 0.6362 — down from it — while their unweighted mean is
    # 2.0/4 = 0.50, up from the prior's 0.40. Four arms are scored since #4656 retired
    # `uptake_probe`; before #4169 the 0.70 was 0.60, and the scorecard arm's 0.1-quality
    # read at weight 0.18 did the pulling instead.
    prior = _prior_row(declared=0.70, equal=0.40, delta_declared=0.02,
                       delta_equal=-0.02)
    values = {"retrieval_nightly": 0.9, "iv_metrics": 0.1,       # quality .9, .9
              "landed_outcomes": 0.9,                            # quality .1
              "tool_quality": 0.9,                                # quality .1
              "funnel_census": 0.6,
              "gate_to_land_lag": 17.687,   # weight 0.0, in neither total
              "behaviour_exhibit": 0.9058}  # weight 0.0 as well (#3886)
    row, _, _ = _row(tmp_path, values, extra_rows=[prior], prior_rows=1)
    deltas = row["delta_vs_prior"]

    assert deltas["prior_generated_at"] == prior["generated_at"]
    assert deltas["declared_weights"] < 0 < deltas["equal_weights"], deltas
    assert row["headline"].startswith("the weights decide the answer")
    assert "declared-weight total moved down" in row["headline"]
    assert "equal-weight total moved up" in row["headline"]


def test_agreeing_totals_publish_the_number_rather_than_the_disagreement_headline(tmp_path):
    """The other branch of the same rule: agreement publishes the number, and the
    weights are then named decorative rather than the finding being suppressed."""
    prior = _prior_row(declared=0.50, equal=0.40, delta_declared=0.02,
                       delta_equal=0.02)
    row, _, _ = _row(tmp_path, GOOD_VALUES, extra_rows=[prior], prior_rows=1)

    assert "the weights decide the answer" not in row["headline"]
    # `scored` is the count of arms that entered a total, not of arms that measured:
    # six components report `measured` here and four are scored, because the two shares
    # carried by ruling — `funnel_census` and `behaviour_exhibit` — are published and
    # excluded. The exclusion of the new one is asserted arithmetically in
    # `test_the_exhibit_arm_is_excluded_from_both_totals_and_still_printed`; what the
    # headline proves is that the DENOMINATOR is the table, which is the number a store
    # cannot hide from: seven arms since #4656 retired `uptake_probe`, one fewer
    # measured than the five this node used to print.
    assert row["headline"].startswith("4 of 7 instruments measured")
    assert row["weight_agreement"]["prior_rows_compared"] == 1
    assert row["weight_agreement"]["sign_disagreements"] == 0
    assert row["weight_agreement"]["decorative"] is True
    assert "decorative" in row["headline"]


def test_the_first_row_has_no_delta_and_says_so_rather_than_inventing_one(tmp_path):
    row, _, _ = _row(tmp_path, GOOD_VALUES)
    assert row["delta_vs_prior"]["declared_weights"] is None
    assert row["delta_vs_prior"]["prior_generated_at"] is None
    assert row["weight_agreement"]["decorative"] is None
    for c in row["components"]:
        assert c["movement"] in ("no-prior-row", "not-scored"), c["key"]


# ── clause 4: tier 2 needs a consumer that compares rows ─────────────────────

def test_tier_two_requires_a_named_consumer_that_compares_rows(tmp_path):
    """Clause 4: tier 2 means tracked and analysed OVER TIME, which the row can
    only claim by naming the reader that compares this artifact against a prior
    row."""
    row, _, _ = _row(tmp_path, GOOD_VALUES)
    retrieval = _component(row, "retrieval_nightly")

    assert retrieval["tier"] == 2
    assert retrieval["consumer"]["script"] == "scripts/eval_trend_stats.py"
    assert retrieval["consumer"]["compares_rows"] is True
    assert "night against the prior one" in retrieval["consumer"]["how"]
    assert _component(row, "iv_metrics")["tier"] == 2, (
        "iv_metrics_record._prior_breaching compares the last row against the "
        "median of the prior rows")


def test_the_same_fresh_component_with_the_consumer_removed_scores_tier_one(tmp_path):
    """The same component, the same fresh artifact, no named consumer: tier 1.
    Without this the tier column would be a report nicety."""
    from dataclasses import replace

    row, _, _ = _row(tmp_path, GOOD_VALUES)
    baseline = _component(row, "retrieval_nightly")
    assert baseline["tier"] == 2

    instr = _instr("retrieval_nightly")
    reading = EII.read_instrument(instr, today=NOW.date(),
                                  root_override=tmp_path / "roots"
                                  / "retrieval_nightly")
    assert reading.status == "measured" and reading.age_days == 1
    assert EII.tier_of(instr, reading) == 2
    assert EII.tier_of(replace(instr, consumer=None), reading) == 1, (
        "drop the consumer and the same fresh artifact is not tracked over time")

    no_compare = replace(instr, consumer=replace(
        instr.consumer, compares_rows=False))
    assert EII.tier_of(no_compare, reading) == 1, (
        "a consumer that only renders the newest row leaves it at tier 1")

    row2, _, _ = _row(tmp_path / "noconsumer", GOOD_VALUES,
                      instruments=[no_compare if i.key == "retrieval_nightly" else i
                                   for i in EII.INSTRUMENTS])
    assert _component(row2, "retrieval_nightly")["tier"] == 1
    assert baseline["weight"] == _component(row2, "retrieval_nightly")["weight"], (
        "the tier moved, the weight did not")


def test_a_component_with_no_artifact_is_tier_zero_and_a_stale_one_is_tier_one(tmp_path):
    from dataclasses import replace

    # The absent one (tier 0) is this file's fixture arm — the live arm that used to stand
    # in for an absent store, `uptake_probe`, is retired (#4656), and the tier rule is about
    # a component with no artifact rather than about any particular arm. `tool_quality` stays
    # the stale one (tier 1): a live arm, so the second half of the pair is a real row.
    row, _, _ = _row(tmp_path, dict(GOOD_VALUES, **{CODE_TREE_KEY: 0.9}),
                     omit=(CODE_TREE_KEY,),
                     instruments=tuple(EII.INSTRUMENTS) + (CODE_TREE_ARM,),
                     days={"tool_quality": "2026-09-11"})
    assert _component(row, CODE_TREE_KEY)["tier"] == 0, (
        "a declared arm whose store holds nothing is tier 0 wherever it came from — the "
        "fixture arm is in the table for this row only, and the tier is the same verdict a "
        "live arm gets")
    assert _component(row, "tool_quality")["tier"] == 1

    reading = EII.read_instrument(_instr("tool_quality"), today=NOW.date(),
                                  root_override=tmp_path / "roots"
                                  / "tool_quality")
    assert reading.status == "stale"
    assert EII.tier_of(_instr("tool_quality"), reading) == 1
    # Even with a row-comparing consumer, rows that are not arriving cannot be
    # "tracked over time".
    armed = replace(_instr("tool_quality"), consumer=EII.Consumer(
        "scripts/eval_trend_stats.py", "compares rows", compares_rows=True))
    assert EII.tier_of(armed, reading) == 1


# ── clause 5: the table is built from each writer's own path constant ─────────

def test_each_component_path_is_the_path_its_own_writer_declares():
    """Clause 5: the component set resolves through each instrument writer's own
    constant, so a store outside the data root and one defaulting into the code
    tree are in the table instead of silently skipped.

    #3541's `gate_to_land_lag` is the awkward case and is asserted in both
    directions below: its journal lives in the automod state dir, outside
    `DATA_ROOT`, so there is no `app.paths` constant for it to name, and the only
    way it can honour this rule is through the recorder's own `record_path()`,
    which joins that state dir with `RECORD_NAME`."""
    from app import paths
    from scripts import funnel_census, iv_metrics_record
    from scripts.automod import landed_outcomes, state

    expected = {
        "retrieval_nightly": paths.EVAL_BASELINES_DIR,
        "tool_quality": paths.TOOL_QUALITY_DIR,
        "funnel_census": paths.DATA_ROOT.joinpath(*funnel_census.FUNNEL_ARTIFACT_SUBDIR),
        "iv_metrics": iv_metrics_record.DEFAULT_SERIES_PATH,
        "landed_outcomes": landed_outcomes.landed_outcomes_path(),
        "gate_to_land_lag": GTL.record_path(),
        # #3886: the exhibit store's ONLY name, which since this round is also the one
        # `app.behaviour_exhibit.out_dir()` returns. Before it, no entry could go here —
        # there was no constant to name, and the arm could not have existed either.
        "behaviour_exhibit": paths.BEHAVIOUR_EXHIBIT_DIR,
    }
    assert set(expected) == set(ALL_KEYS) == {i.key for i in EII.INSTRUMENTS}
    for key, want in expected.items():
        assert _instr(key).artifact() == want, key

    # The two stores the clause names, specifically. `uptake_probe` was one of them until
    # #4656 retired the arm, and its writer's default still resolves inside the code tree —
    # that is WHY the module carries an `inside_code_tree` flag at all, and the case is now
    # proved through this file's fixture arm rather than through a retired arm's store.
    from app import uptake
    uptake_path = uptake.UPTAKE_ARTIFACT_DIR
    assert paths.LLOYD_HOME in uptake_path.parents, "uptake still defaults into the code tree"
    assert paths.DATA_ROOT not in uptake_path.parents
    # `landed_outcomes` is the arm that proves the state-dir case now that
    # `automod_scorecard` is retired (#4169): same dir, same reason it is not an
    # `app.paths` constant.
    assert landed_outcomes.landed_outcomes_path().parent == state.STATE_DIR
    assert paths.DATA_ROOT not in state.STATE_DIR.parents, (
        "the automod ledger dir is outside the data root")
    # And the five that ARE under the data root, so the table spans both worlds.
    # `behaviour_exhibit` joined them in #3886, and it is the one whose whole purpose is
    # living outside the tree: an artifact the sweep wrote into the repo would be a
    # tracked-file stray that `app/live_strays.py` counts, which
    # `tests/test_behaviour_exhibit_sweep.py` pins from the writer's side.
    for key in ("retrieval_nightly", "tool_quality", "funnel_census", "iv_metrics",
                "behaviour_exhibit"):
        assert paths.DATA_ROOT in expected[key].parents, key

    # #3541: the lag journal joins BOTH names the recorder owns — the state dir and
    # the file name — rather than one re-spelled string, and it is a single dated
    # series like `landed_outcomes`, not a directory of per-day files.
    lag = _instr("gate_to_land_lag")
    assert lag.artifact().parent == state.STATE_DIR
    assert lag.artifact().name == GTL.RECORD_NAME == "gate_to_land_lag.jsonl"
    assert state.STATE_DIR not in paths.DATA_ROOT.parents, (
        "the lag journal is outside the data root, which is why it could not be an "
        "`app.paths` constant and must resolve through the recorder instead")
    assert lag.pattern is None and lag.date_key == "generated_at"
    assert lag.cadence_days == 1 and lag.hand_run_by_ruling is False
    assert lag.unit == "seconds" and lag.polarity == "down"
    assert lag.value_path == "p50" and lag.n_path == "n"
    assert lag.scheduled_by == "autonomy/101-gate-to-land-lag-daily-record.md"

    # #4263: the claim-trace audit arm sits outside the ruled table (like the fitness
    # arms) and resolves through the constant its writer returns, under the data root.
    from app import claim_trace_audit
    audit = next(i for i in EII.all_instruments() if i.key == "claim_audit")
    assert audit not in EII.INSTRUMENTS
    assert audit.artifact() == paths.CLAIM_AUDIT_DIR == claim_trace_audit.out_dir()
    assert paths.CLAIM_AUDIT_DIR == paths.DATA_ROOT / "eval" / "claim-audit"
    assert audit.pattern == f"{claim_trace_audit.FILE_PREFIX}*.jsonl"
    assert audit.weight == 0.0 and audit.averageable is False
    assert audit.cadence_days == 1 and audit.hand_run_by_ruling is False
    # An EXISTING autonomy task file (the vault is not in a worktree, so the name is
    # pinned here and its existence is checked by the live-vault node below).
    assert audit.scheduled_by == "autonomy/109-behaviour-exhibit-daily.md"


@pytest.mark.live_vault
def test_the_claim_audit_arm_names_a_task_file_that_exists_in_the_vault():
    audit = next(i for i in EII.all_instruments() if i.key == "claim_audit")
    from app import paths
    assert (paths.PRODUCTION_VAULT / audit.scheduled_by).is_file(), audit.scheduled_by


def test_the_claim_audit_arm_reads_the_pooled_rate_its_writer_publishes(tmp_path):
    """The arm's pointer against a real artifact the writer just wrote, not a hand-built
    row: a `value_path` that drifted from the writer's shape would read `no-value`."""
    from app import claim_trace_audit as CTA
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    doc = {"session_id": "20261120_100000_autocode_aa11", "platform": "worker",
           "source": "autocode",
           "messages": [{"role": "user", "content": "go"},
                        {"role": "assistant", "content": "I edited `app/ghost.py`."}]}
    (sessions / "20261120_100000_autocode_aa11.json").write_text(json.dumps(doc))
    store = tmp_path / "claim-audit"
    stamp = datetime.now(timezone.utc)
    CTA.sweep(sessions, days=7, out=store, now=stamp)
    audit = next(i for i in EII.all_instruments() if i.key == "claim_audit")
    reading = EII.read_instrument(audit, today=stamp.date(), root_override=store)
    assert reading.status == "measured", reading
    assert reading.value == 1.0 and reading.denominator == 1 and reading.ci95


def test_the_lag_component_path_is_not_a_re_typed_literal():
    """#3541 clause 1's negative half: `test_each_component_path_is_the_path_its_own_writer_declares`
    proves the lag arm RESOLVES to the recorder's path, but a re-typed literal would
    satisfy that too — the equality would simply hold. This node closes the gap: the
    recorder's filename must not appear anywhere in the publisher's source, prose
    included, so the only remaining way to reach the file is `record_path()`.

    The positive control is the same probe run on the recorder, which does spell it:
    proof the check is reading a file that contains the string rather than scoring a
    search that could never hit."""
    source = (ROOT / "scripts" / "eval_instrument_index.py").read_text(encoding="utf-8")
    assert GTL.RECORD_NAME not in source, (
        f"the publisher spells `{GTL.RECORD_NAME}` somewhere; the recorder owns that "
        "name and the table must resolve through it")
    recorder = ROOT / "scripts" / "maintenance" / "gate_to_land_lag.py"
    assert GTL.RECORD_NAME in recorder.read_text(encoding="utf-8"), (
        "positive control failed: the recorder does not name its own journal, so the "
        "absence above would prove nothing")


def test_the_state_dir_store_and_the_in_tree_store_both_appear_with_real_newest_dates(tmp_path):
    """Clause 5 measured: the store outside the data root (an automod state dir
    holding `landed_outcomes.jsonl`) and the one inside the code tree are in the row, with
    the newest date each actually holds.

    The state-dir store this test seeded was `scorecard.jsonl` until #4169 retired that
    arm; `landed_outcomes` is the arm that still lives in `state.STATE_DIR`, so the case
    — a store `DATA_ROOT` does not reach, resolved through its writer's own constant —
    is proved by an arm the table actually carries. The in-tree store used to be proved
    through `uptake_probe`, whose writer's default lands inside the checkout; that arm is
    retired (#4656), so the case is carried by `CODE_TREE_ARM`, declared into this one row
    through `build_row(instruments=...)` — the flag is the module's, and a fixture arm is
    the only way left to hand it a store that resolves inside a code root."""
    state_dir = tmp_path / "state" / "lloyd-automod"
    code_tree = tmp_path / "lloyd"
    in_tree_dir = code_tree / "eval" / "fixture-store"
    _seed_series(state_dir, "landed_outcomes.jsonl", [
        {"generated_at": "2026-09-11T02:45:18+00:00",
         "by_author": {"agent": {"commits": 40, "later_undo_7d": {
             "k": 20, "n": 40, "rate": 0.5, "ci_low": 0.35, "ci_high": 0.65}}}},
        {"generated_at": "2026-10-12T20:03:00+00:00",
         "by_author": {"agent": {"commits": 50, "later_undo_7d": {
             "k": 31, "n": 50, "rate": 0.62, "ci_low": 0.48, "ci_high": 0.74}}}}])
    _seed(in_tree_dir, CODE_TREE_KEY, "2026-09-11", 0.9)
    _seed(in_tree_dir, CODE_TREE_KEY, "2026-09-20", 1.0)

    roots = _seed_all(tmp_path, GOOD_VALUES)
    roots["landed_outcomes"] = state_dir / "landed_outcomes.jsonl"
    roots[CODE_TREE_KEY] = in_tree_dir
    out = tmp_path / "index"
    row = EII.build_row(tuple(EII.INSTRUMENTS) + (CODE_TREE_ARM,),
                        now=NOW, root_overrides=roots, out_dir=out,
                        code_root=code_tree)

    landed = _component(row, "landed_outcomes")
    assert landed["newest_artifact"] == "2026-10-12", "the newest of the two rows"
    assert landed["value"] == pytest.approx(0.62)
    assert landed["outside_data_root"] is True
    assert landed["instrument_path"] == str(state_dir)

    carried = _component(row, CODE_TREE_KEY)
    assert carried["newest_artifact"] == "2026-09-20", "the later of the two tables"
    assert carried["inside_code_tree"] is True, (
        "a store under the code root is flagged in-tree, which is the property the case "
        "is about — the arm that carries it is a fixture, the flag is the module's")
    assert carried["outside_data_root"] is True
    assert carried["instrument_path"] == str(in_tree_dir)


# ── the report-only rule ──────────────────────────────────────────────────────

#: The four files allowed to name the index: the publisher itself, `app/paths.py`
#: where the store is declared, this file — whose whole job is to prove the rule, and
#: which cannot prove it without spelling the name — and, since #3979, the doc-claims
#: suite, which imports the arm *declarations* to grade §Watch the machinery's
#: read-back sentences against the code instead of against the doc's memory of it.
#: Everything else that reads the published row would be a gate, a promotion rule or a
#: rollback path, which v1 forbids. The fourth entry is the only widening of that rule
#: and it is narrowed by name, not trusted:
#: `test_the_fourth_declared_reader_touches_only_the_arm_declarations` binds it to the
#: one attribute it was granted, so being allowed to name the module never becomes a
#: route to the row.
DECLARED_IN = frozenset({
    "scripts/eval_instrument_index.py",
    "app/paths.py",
    "tests/test_eval_instrument_index.py",
    "tests/test_autonomy_jobs_doc_claims.py",
})

#: The declaration-only reader, and the single attribute of the publisher it may use.
DECLARED_DECLARATION_READER = "tests/test_autonomy_jobs_doc_claims.py"
GRANTED_SURFACE = frozenset({"INSTRUMENTS"})

#: Directories that are not Lloyd's own source: version control, throwaway
#: virtualenvs, caches, build output, and the data root as it resolves inside a
#: worktree (`.lloyd-data`). `qmd` is the separate upstream fork — its own
#: repository, gitignored by this one, and not something a round may edit. That a
#: pruned name never hides Lloyd source is asserted, not assumed, by
#: `test_the_pruned_directories_hold_no_lloyd_source`: pruning is the one way this
#: scan could shrink silently, which is precisely how the previous version of it
#: failed.
_NON_SOURCE_DIRS = frozenset({".git", ".venv", ".venvs", ".pytest_cache",
                              ".mypy_cache", ".ruff_cache", "__pycache__",
                              "node_modules", "dist", "build", "qmd",
                              ".lloyd-data"})

#: Named positives of the enumeration, asserted below. This scan used to walk a
#: hand-picked list of directories that omitted the repo root (where `server.py`
#: lives), omitted `agent_mcp/` and `tests/`, and named an `autonomy` directory
#: that does not exist in this tree at all — so it yielded nothing for a root it
#: silently skipped, and a gate wired into `server.py` would have passed a test
#: whose docstring claimed the property held over the whole tree. A property over
#: an open set is enumerated, and the enumeration gets its own control.
SCAN_SENTINELS = ("server.py",
                  "app/paths.py",
                  "app/routers/dashboard.py",
                  "scripts/eval_instrument_index.py",
                  "scripts/automod/gate.py",
                  "scripts/automod/round.py",
                  "scripts/automod/promote.py",
                  "agent_mcp/__init__.py",
                  "tests/test_eval_instrument_index.py",
                  # The declared declaration-only reader: the walk has to reach it, so
                  # that a future edit removing it from DECLARED_IN is caught by the scan
                  # rather than silently shrinking the set of files it ever opened.
                  "tests/test_autonomy_jobs_doc_claims.py")


def _python_files_in_tree() -> list[Path]:
    """Every Lloyd-owned `.py` file under the repository root, sources included."""
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = sorted(d for d in dirnames if d not in _NON_SOURCE_DIRS)
        files.extend(Path(dirpath) / name for name in filenames
                     if name.endswith(".py"))
    return sorted(files)


def _docstring_nodes(tree: ast.AST) -> set[int]:
    """The string constants that are docstrings — prose, so not reads."""
    out: set[int] = set()
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if (isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef,
                              ast.AsyncFunctionDef))
                and body and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)):
            out.add(id(body[0].value))
    return out


def _index_reads_in(path: Path) -> list[str]:
    """Every code-level reference to the index in one file.

    AST rather than grep because prose is not a read: an import, a bound name, an
    attribute, or a string that would reach the module at runtime (an `-m`
    argument, an `import_module` target — the way a scheduler's helper could wire
    itself in without tripping an import-based check). Docstrings are excluded for
    the same reason a comment is: `app/paths.py` pointing at this test in its
    comment is not the test failing.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    prose = _docstring_nodes(tree)
    hits: list[str] = []
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""] + [a.name for a in node.names]
        elif isinstance(node, (ast.Name, ast.Attribute)):
            names = [getattr(node, "id", None) or getattr(node, "attr", "")]
        elif isinstance(node, ast.Constant):
            if id(node) in prose or not isinstance(node.value, str):
                continue
            names = [node.value]
        if any("eval_instrument_index" in n or "EVAL_INSTRUMENT_INDEX" in n
               for n in names):
            hits.append(next(n for n in names
                             if "eval_instrument_index" in n
                             or "EVAL_INSTRUMENT_INDEX" in n))
    return hits


def test_the_scanner_names_a_read_and_forgives_prose(tmp_path):
    """Both controls for the scanner, because a whole-tree absence test is worth
    nothing if the scanner matches nothing. A file that imports the publisher, or
    spawns it with `-m`, must be named; a file that only mentions it in prose must
    not be."""
    imported = tmp_path / "future_gate.py"
    imported.write_text("from scripts import eval_instrument_index\n\n"
                        "def decide():\n"
                        "    return eval_instrument_index.main([])\n", encoding="utf-8")
    spawned = tmp_path / "future_runner.py"
    spawned.write_text("import subprocess\n\n"
                       "subprocess.run(['python', '-m', "
                       "'scripts.eval_instrument_index'])\n", encoding="utf-8")
    prose = tmp_path / "note.py"
    prose.write_text('"""See scripts/eval_instrument_index.py (#2597) for the index."""\n\n'
                     "X = 1\n", encoding="utf-8")
    clean = tmp_path / "other.py"
    clean.write_text("X = 1\n", encoding="utf-8")

    assert "eval_instrument_index" in _index_reads_in(imported), (
        "a file that imports the publisher must be named as an offender")
    assert _index_reads_in(spawned) == ["scripts.eval_instrument_index"], (
        "the `-m` spelling is a read too: it is how a gate would run the publisher "
        "without importing it")
    assert _index_reads_in(prose) == [], "a docstring is prose, not a read"
    assert _index_reads_in(clean) == []


def test_the_tree_scan_reaches_the_boot_path_the_gate_and_the_promoter():
    """Positive control for the enumeration itself: the files a v1 offender would
    live in are in the set the scan walks, and the set is the size of a real tree.
    Without this, an empty or truncated walk would satisfy the absence test below
    the same way the old directory list did."""
    files = {p.relative_to(ROOT).as_posix() for p in _python_files_in_tree()}
    for sentinel in SCAN_SENTINELS:
        assert sentinel in files, (
            f"{sentinel} is Lloyd source in this tree, but the scan that claims the "
            f"whole tree does not reach it")
    assert len(files) > 500, (
        f"the enumeration found {len(files)} .py files; this tree has >1300, so the "
        "walk is being truncated somewhere and the absence test is vacuous")


def test_the_pruned_directories_hold_no_lloyd_source():
    """The prune set is the one place this scan can shrink silently, so it is
    checked rather than trusted: git tracks no file under a pruned directory name.
    Anything gitignored cannot be Lloyd's shipped source, and if a pruned name ever
    did hold tracked source the whole-tree claim below would be a lie — which is
    exactly how the previous directory-list version of this scan passed on the files
    it never opened."""
    listing = subprocess.run(["git", "ls-files"], cwd=str(ROOT), capture_output=True,
                             text=True, timeout=120)
    assert listing.returncode == 0, listing.stderr[-400:]
    tracked = [line for line in listing.stdout.splitlines() if line.endswith(".py")]
    assert tracked, "git ls-files found no Python in this worktree: the control is vacuous"
    buried = [p for p in tracked
              if any(part in _NON_SOURCE_DIRS for part in Path(p).parts[:-1])]
    assert buried == [], (
        f"{len(buried)} tracked file(s) sit under a pruned directory, e.g. "
        f"{buried[:3]} — the scan is skipping source")


def test_no_gate_promotion_or_rollback_path_reads_the_index():
    """The v1 boundary, checked over every module in the tree: no gate, no
    promotion rule and no rollback path may read the published row. The text
    prefilter cannot skip an offender — any import, name or string the AST would
    report contains the substring in the file's own bytes — it only avoids
    parsing 1300 files to find three."""
    offenders: list[str] = []
    for path in _python_files_in_tree():
        rel = path.relative_to(ROOT).as_posix()
        if rel in DECLARED_IN:
            continue
        text = path.read_text(encoding="utf-8")
        if "eval_instrument_index" not in text and "EVAL_INSTRUMENT_INDEX" not in text:
            continue
        offenders.extend(f"{rel}: {hit}" for hit in _index_reads_in(path))
    assert offenders == [], f"something outside the publisher reads the index: {offenders}"


def _publisher_surface_used_by(path: Path) -> set[str]:
    """Which names of the publisher one file actually touches.

    Three spellings, because that is how a widening would arrive: a name imported
    straight out of the module is granted outright, a module bound under an alias is
    used through its attributes, and prose about the module is nothing at all. An
    allow-list entry says a file may name the module; what the v1 boundary is about is
    what it then takes from it, so the grant has to be measured on attributes and
    imports rather than on the import statement.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    aliases: set[str] = set()
    used: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            direct = (node.module or "").endswith("eval_instrument_index")
            for alias in node.names:
                if alias.name.endswith("eval_instrument_index"):
                    aliases.add(alias.asname or alias.name)
                elif direct:
                    used.add(alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.endswith("eval_instrument_index"):
                    aliases.add(alias.asname or alias.name)
    for node in ast.walk(tree):
        if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                and node.value.id in aliases):
            used.add(node.attr)
    return used


def test_the_fourth_declared_reader_touches_only_the_arm_declarations(tmp_path):
    """#3979 widened `DECLARED_IN` by one file; this node is what makes that an entry
    rather than a hole in the v1 boundary.

    §Watch the machinery's read-back sentences are graded against the arm tuple now, so
    the doc-claims suite imports the publisher — and an import is a read, which is why
    the whole-tree scan above had to be told the file exists. What it was granted is one
    attribute: `INSTRUMENTS`, the declarations. The published row stays the publisher's
    alone, so the surface that file uses is pinned to `GRANTED_SURFACE`, and a later edit
    that reaches for `read_instrument`, `build_row` or `main` reds here, in the file that
    owns the rule, instead of widening it through the allow-list. The three seeded files
    are the controls: without them an empty return from the helper — the failure mode
    `_index_reads_in` was itself written against — would satisfy the equality as well as a
    correct reading does.
    """
    reader = ROOT / DECLARED_DECLARATION_READER
    assert reader.is_file(), (
        f"{DECLARED_DECLARATION_READER} is declared as a reader but is not in this tree, "
        "which leaves the grant unowned and the boundary wider than it reads")
    used = _publisher_surface_used_by(reader)
    assert used == GRANTED_SURFACE, (
        f"{DECLARED_DECLARATION_READER} may name the publisher for one attribute and now "
        f"uses {sorted(used) or 'nothing'}; anything outside {sorted(GRANTED_SURFACE)} is "
        "the row side of the module, which v1 keeps to the publisher")

    imported_direct = tmp_path / "widened_import.py"
    imported_direct.write_text(
        "from scripts.eval_instrument_index import read_instrument\n\n"
        "def read(i):\n    return read_instrument(i)\n", encoding="utf-8")
    assert _publisher_surface_used_by(imported_direct) == {"read_instrument"}, (
        "a name imported out of the publisher is not reported as a use, so the grant "
        "above could be widened by an import that never shows up")

    via_alias = tmp_path / "widened_attr.py"
    via_alias.write_text(
        "from scripts import eval_instrument_index as eii\n\n"
        "def build():\n    return eii.build_row(eii.INSTRUMENTS)\n", encoding="utf-8")
    assert _publisher_surface_used_by(via_alias) == {"build_row", "INSTRUMENTS"}, (
        "an attribute read through an alias is not reported, which is exactly the spelling "
        "the real reader uses and the one a widening would keep")

    prose_only = tmp_path / "prose_only.py"
    prose_only.write_text(
        '"""The publisher lives in scripts/eval_instrument_index.py."""\n\nX = 1\n',
        encoding="utf-8")
    assert _publisher_surface_used_by(prose_only) == set(), (
        "a file that only names the module in prose is reported as using its surface, so "
        "a comment would redden this node and the next reader starts trusting the "
        "allow-list instead of the surface")


#: What the probe prints: whether the publisher ended up in the boot path's module
#: graph. The question is asked of every spelling the module can be registered
#: under, because `python -m scripts.eval_instrument_index` and
#: `import scripts.eval_instrument_index` both key it as
#: `scripts.eval_instrument_index` and neither matches the bare name. The previous
#: probe asked `'eval_instrument_index' in sys.modules`, an exact-key test that
#: printed False even when the publisher WAS imported — the review rung proved it
#: by importing the module in the probe and watching it still print False. A probe
#: that cannot print True is not a probe, so
#: `test_the_import_probe_reports_true_when_the_publisher_is_imported` is its
#: positive control, run through the same helper.
_IMPORT_PROBE = (
    "import sys, importlib;"
    "importlib.import_module('app.paths');"
    "{extra};"
    "importlib.import_module('app.routers.dashboard');"
    "print(any(k == 'scripts.eval_instrument_index'"
    " or k == 'eval_instrument_index'"
    " or k.endswith('.eval_instrument_index')"
    " for k in sys.modules))"
)


def _boot_path_imports_the_publisher(also_import: str = "") -> bool:
    """Ask a fresh interpreter whether importing the backend's request router
    pulls the publisher in with it. With `also_import` the same question is asked
    of a graph that DOES contain the module, which is the only way to learn the
    probe reports True when it should."""
    extra = (f"importlib.import_module({also_import!r})" if also_import else "pass")
    probe = subprocess.run(
        [sys.executable, "-c", _IMPORT_PROBE.format(extra=extra)],
        cwd=str(ROOT), capture_output=True, text=True, timeout=180)
    assert probe.returncode == 0, f"probe failed: {probe.stderr[-800:]}"
    verdict = probe.stdout.strip().splitlines()[-1]
    assert verdict in ("True", "False"), f"the probe printed {verdict!r}, not a verdict"
    return verdict == "True"


def test_the_publisher_is_not_imported_by_the_boot_path():
    """Import-proof for the same rule: the backend's own module graph must not pull
    the publisher in, so no request path can be affected by it. Meaningful only
    beside its control below."""
    assert _boot_path_imports_the_publisher() is False


def test_the_import_probe_reports_true_when_the_publisher_is_imported():
    """The control that makes the test above able to fail: importing the publisher
    into the same probe makes it report True, so the False above is a verdict and
    not the probe's inability to see."""
    assert _boot_path_imports_the_publisher("scripts.eval_instrument_index") is True


def test_the_publisher_writes_only_its_own_series(tmp_path):
    """`git status --porcelain` clean after a run: the publisher's sole output is
    one appended line in the series, and it creates nothing else."""
    out = tmp_path / "index"
    row = EII.build_row(now=NOW, root_overrides=_seed_all(tmp_path, GOOD_VALUES),
                        out_dir=out, code_root=tmp_path / "code")
    path = EII.append_row(row, out)
    created = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))
    assert path.is_file()
    assert created.count("index/instrument-index.jsonl") == 1
    assert not list(tmp_path.glob("**/*.lock"))


# ── the CLI seam ──────────────────────────────────────────────────────────────
# Every other test here drives `build_row` / `append_row` in process, which is the
# library but not the surface the daily task will invoke: `python -m
# scripts.eval_instrument_index` from the repo root, whose only report back is a
# process exit code. These tests run it as a subprocess against a `--roots`
# fixture, so they exercise the `-m` packaging AND never touch the live data root.
# The previous version of this test ran in process against the real stores and
# appended to the real series: the one row published before this round exists was
# written by pytest, not by a schedule.

def _roots_file(tmp_path, values: dict, *, omit: tuple[str, ...] = (),
                days: dict | None = None) -> Path:
    """Seed each instrument into its own tmp store and publish the `--roots`
    snapshot that points the publisher at them instead of at the live data root."""
    roots = _seed_all(tmp_path, values, omit=omit, days=days)
    roots.update({i.key: tmp_path / "no-fitness-row" / i.key for i in EII.fitness_instruments()})
    roots.update({i.key: tmp_path / "no-claim-audit" / i.key
                  for i in EII.claim_audit_instruments()})
    path = tmp_path / "roots-snapshot.json"
    path.write_text(json.dumps({k: str(v) for k, v in roots.items()}, indent=1), encoding="utf-8")
    return path


def _run_publisher(*argv, cwd=ROOT) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "scripts.eval_instrument_index", *argv],
        cwd=str(cwd), capture_output=True, text=True, timeout=180)


def test_the_module_cli_appends_one_row_and_exits_zero_on_the_ok_branch(tmp_path):
    """The `-m` seam a scheduler runs, end to end on fixtures: one row appended to
    the series named by `--out-dir`, stamped by `--now`, and exit 0 because the
    totals measured enough to publish. Every earlier test drove `main()` in
    process, so the `__main__` block and the ROOT `sys.path` bootstrap it sits
    behind were never exercised."""
    out = tmp_path / "cli-ok"
    proc = _run_publisher("--roots", str(_roots_file(tmp_path, GOOD_VALUES)),
                          "--out-dir", str(out),
                          "--now", "2026-10-13T03:40:00+00:00", "--print")
    assert proc.returncode == 0, f"exit {proc.returncode}: {proc.stderr[-1500:]}"
    assert "HEADLINE" in proc.stdout, "`--print` renders the table"

    rows = EII.read_series(out)
    assert len(rows) == 1, "one `-m` run appends exactly one row"
    assert rows[0]["totals"]["status"] == "ok", (
        "this fixture is the ok branch — the exit-1 test below is the other one, so "
        "the pair pins a mapping rather than self-consistency")
    assert rows[0]["date"] == "2026-10-13", "`--now` is what stamps the row"
    assert len(rows[0]["components"]) == (7 + len(EII.claim_audit_instruments())
                                          + len(EII.fitness_instruments())), (
        "the subprocess publishes the whole table, arms carried by ruling included — "
        "nine since #3886 added the ninth, eight since #4169 retired the scorecard arm, "
        "seven since #4656 retired `uptake_probe`")


def test_the_module_cli_exits_1_and_publishes_the_refusal_when_one_arm_survives(tmp_path):
    """The other exit branch on the same seam: six of the seven instruments
    missing, so the totals refuse, the refusal is still published as the day's
    record, and the exit code is 1 — because `main()` returning 0 whatever the
    totals said is how a scheduler ends up reading an index that measured nothing
    as a green run. Six rather than seven because #3541 grew the table to eight arms,
    #3886 to nine, #4169 retired `automod_scorecard` back to eight and #4656 retired
    `uptake_probe` down to seven, and
    `gate_to_land_lag` and `behaviour_exhibit` are both among the
    omitted ones: neither is seeded here, and a fixture that left either reading its
    live store would make this run depend on a real artifact instead of a snapshot —
    for the exhibit arm that would mean reading a store whose only artifact is dated
    2026-11-04 and silently deciding the fixture's staleness from it."""
    out = tmp_path / "cli-refused"
    proc = _run_publisher(
        "--roots", str(_roots_file(
            tmp_path, {"retrieval_nightly": 1.0},
            omit=("iv_metrics", "landed_outcomes",
                  "tool_quality", "funnel_census",
                  "gate_to_land_lag", "behaviour_exhibit"))),
        "--out-dir", str(out), "--now", "2026-10-13T03:40:00+00:00", "--print")
    assert proc.returncode == 1, (
        f"an index that refused exited {proc.returncode}: a caller that ignores the "
        "exit code cannot tell a dead series from a published verdict")
    assert "the index refuses" in proc.stdout

    rows = EII.read_series(out)
    assert len(rows) == 1, "a refused run publishes one row, not zero"
    assert rows[0]["totals"]["status"] == "refused"
    assert len(rows[0]["dead_or_stale"]) == (6 + len(EII.claim_audit_instruments())
                                             + len(EII.fitness_instruments())), (
        "every arm that measured nothing is named: the six omitted ones plus the two "
        "families the publisher appends — one fewer than the eight-arm table, because the arm "
        "#4656 retired is not here to be missing any more")


def test_no_record_prints_and_creates_nothing_even_on_the_refused_branch(tmp_path):
    """`--no-record` creates no store at all, and the exit code still follows the
    totals rather than the write that was skipped."""
    out = tmp_path / "cli-no-record"
    proc = _run_publisher("--roots", str(_roots_file(tmp_path, GOOD_VALUES)),
                          "--out-dir", str(out),
                          "--now", "2026-10-13T03:40:00+00:00", "--no-record")
    assert proc.returncode == 0, f"exit {proc.returncode}: {proc.stderr[-1500:]}"
    assert "HEADLINE" in proc.stdout
    assert not out.exists(), "--no-record creates no store and appends nothing"

    refused = _run_publisher(
        "--roots", str(_roots_file(
            tmp_path / "second", {"retrieval_nightly": 1.0},
            omit=tuple(k for k in ALL_KEYS if k != "retrieval_nightly"))),
        "--out-dir", str(out), "--no-record")
    assert refused.returncode == 1, (
        "the exit code follows the totals on a printed run too")
    assert not out.exists()


def test_a_roots_snapshot_naming_an_unknown_component_is_refused_not_ignored(tmp_path):
    """`build_row` resolves overrides by key and silently ignores one that matches
    nothing, so a typo in a snapshot would leave that arm reading the live store
    while the run looked fixture-driven — a thing that reads as overridden while it
    is not, which is the failure this index refuses in its own components."""
    out = tmp_path / "cli-bad-roots"
    roots = _roots_file(tmp_path, GOOD_VALUES)
    doc = json.loads(roots.read_text(encoding="utf-8"))
    doc["retrivel_nightly"] = str(tmp_path / "typo")
    roots.write_text(json.dumps(doc), encoding="utf-8")

    proc = _run_publisher("--roots", str(roots), "--out-dir", str(out), "--no-record")
    assert proc.returncode == 2, (
        f"a snapshot naming a component that is not in the table exited "
        f"{proc.returncode}; that is a partial override, not a run")
    assert "retrivel_nightly" in proc.stderr, "the refusal names the bad key"
    assert not out.exists(), "a refused snapshot publishes nothing"


def test_the_default_out_dir_is_the_declared_store_constant(tmp_path, monkeypatch):
    """No `--out-dir` means `app.paths.EVAL_INSTRUMENT_INDEX_DIR` — the constant,
    not a path re-spelled at the call site, which is the same rule the instrument
    table itself is built under (#2597 clause 5)."""
    from app import paths

    target = tmp_path / "declared" / "instrument-index"
    monkeypatch.setattr(paths, "EVAL_INSTRUMENT_INDEX_DIR", target)
    assert not target.exists()
    rc = EII.main(["--now", "2026-10-13T03:40:00+00:00", "--roots",
                   str(_roots_file(tmp_path, GOOD_VALUES))])
    assert rc == 0
    assert len(EII.read_series(target)) == 1, (
        "the default resolved somewhere other than the patched constant")


# ── #3886: the exhibit store gets ONE name, and a missed day gets ONE line ─────
#
# The sweep landed 2026-11-04, wrote one artifact, and was never run again. Nothing
# could have noticed: the store was named by no constant in `app.paths` — the writer
# recomputed `DATA_ROOT / "eval" / "behaviour-exhibit"` inside `out_dir()`, behind an
# `except Exception` that fell back to `Path.home() / "lloyd-data"` — and it was keyed
# in no table, so no reader could call it missing. That is #2275's tool-quality fate
# arm for arm, and the only difference is that tool_quality IS a row here, which is the
# sole reason its death is visible (`ls ~/lloyd-data/eval/tool-quality/` says `No such
# file or directory` and the index says `missing or stale: tool_quality`). These four
# tests are the two halves of the fix: one path (clause 1) and one printed line (clause
# 2). The comparison the arm's artifact carries is `app.behaviour_exhibit`'s own job —
# clauses 4 and 5 are pinned in tests/test_behaviour_exhibit_sweep.py.

#: The live store's only artifact, worker cells for `tool-call-caption-present`:
#: 141,558 exhibited of 156,286 situations = 0.9058, Wilson [0.9043, 0.9072].
_EXH_N = 156286
_EXH_K = 141558


def _exhibit_row(bid: str, k: int, n: int) -> dict:
    """One per-behaviour row, in the shape `app.behaviour_exhibit.sweep` emits it — the
    worker cells carry `exhibited` and `situations_encountered`, which is what
    `worker_pooled` sums. A fixture that renamed either would silently pool to zero."""
    return {"id": bid, "status": "measured",
            "by_population": {"worker": {
                "situations_encountered": n, "exhibited": k, "status": "measured"}}}


def _exhibit_artifact(rows: list[dict], *, measured_at: str) -> dict:
    """An artifact built with the WRITER's own pooling, not a hand-typed imitation.

    The reason to call into `app.behaviour_exhibit` here rather than write the dict: the
    index reads `worker_pooled`, so if the writer ever renames that field or changes how
    `k`/`n` are summed, this file fails on the seam instead of publishing a `no-value`
    row that looks like a missed day.
    """
    import app.behaviour_exhibit as bx
    return {"schema": 1, "item": "#3749", "measured_at": measured_at,
            "window_days": 7, "rows": rows, "worker_pooled": bx.worker_pooled(rows)}


def _plant_exhibit(store: Path, doc: dict, *, day: str) -> Path:
    store.mkdir(parents=True, exist_ok=True)
    path = store / f"behaviour-exhibit-{day}.jsonl"
    path.write_text(json.dumps(doc) + "\n", encoding="utf-8")
    return path


def test_the_exhibit_store_has_one_name_shared_by_its_writer_and_its_readers():
    """Clause 1 as a shared name, checked in the one file that can see all three parties.

    `app.paths` declares the store, `app.behaviour_exhibit.out_dir()` returns exactly that
    object, and this index's directory accessor resolves to it too. Before #3886 the
    middle and third legs could not hold: there was no constant, and `out_dir()` derived
    the path itself — so the index and the sweep each had to spell `eval/behaviour-exhibit`
    and could drift apart with nothing to notice.

    The removed fallback is asserted textually, because a behavioural test cannot reach it:
    on a box where `app.paths` imports cleanly the old `except Exception: base =
    Path.home() / "lloyd-data"` never fires, so the suite was green over a branch that
    would have written the daily artifact into a layout this machine does not use.
    """
    import app.paths as p
    import app.behaviour_exhibit as bx

    want = p.DATA_ROOT / "eval" / "behaviour-exhibit"
    assert p.BEHAVIOUR_EXHIBIT_DIR == want, (
        "the store is named under DATA_ROOT or it is not the store the rest of the "
        f"system can name; found {p.BEHAVIOUR_EXHIBIT_DIR}")
    assert bx.out_dir() == want
    assert bx.out_dir(None) == want, "the no-flag case is the scheduled run's case"
    assert bx.out_dir(Path("/tmp/planted/elsewhere.jsonl")) == Path(
        "/tmp/planted/elsewhere.jsonl"), "an explicit --out still wins"
    assert _instr("behaviour_exhibit").artifact() == want
    assert want not in Path.home().parents and str(want).startswith(str(p.DATA_ROOT))

    # The removed fallback, checked on the CODE and not the prose: `out_dir`'s own
    # docstring names `Path.home() / "lloyd-data"` to explain what used to be there, so a
    # plain substring scan of the function text would trip on its own history. The AST's
    # statements after the docstring are the behaviour.
    import ast
    import inspect

    src = inspect.getsource(bx.out_dir)
    fn = ast.parse(textwrap.dedent(src)).body[0]
    code = "\n".join(ast.get_source_segment(textwrap.dedent(src), st) or ""
                     for st in fn.body[1:])
    assert "home" not in code and "except" not in code, (
        "`out_dir()` grew back a fallback: an instrument that cannot name its own store "
        f"must raise, not quietly write somewhere else. Code was:\n{code}")
    assert "BEHAVIOUR_EXHIBIT_DIR" in code, (
        "out_dir() must RETURN the constant, not rejoin the path from DATA_ROOT — the "
        "second spelling is the bug this clause removes")
    assert code.strip().endswith("return Path(BEHAVIOUR_EXHIBIT_DIR)"), code


def test_a_day_with_no_exhibit_artifact_prints_it_in_headline_and_table(tmp_path):
    """Clause 2's observable, in both places a reader could look. See the sibling docstring."""
    others = {k: v for k, v in GOOD_VALUES.items() if k != "behaviour_exhibit"}
    row, _, _ = _row(tmp_path, others, omit=("behaviour_exhibit",))
    assert [d["key"] for d in row["dead_or_stale"]] == ["behaviour_exhibit"], (
        "the exhibit store is the one arm with no artifact, which is what the item "
        "measured on 2026-11-07: `ls ~/lloyd-data/eval/behaviour-exhibit/` -> one file, "
        "dated 2026-11-04")
    assert row["headline"].endswith("missing or stale: behaviour_exhibit"), row["headline"]
    rendered = EII.render(row)
    assert any(line.startswith("behaviour_exhibit") for line in rendered.splitlines()), (
        "the key must appear as a row of the printed table, not only inside the headline")

    # Two days old against a 1-day cadence: present, and still a missed run.
    stale = tmp_path / "stale-store"
    _plant_exhibit(stale, _exhibit_artifact(
        [_exhibit_row("tool-call-caption-present", _EXH_K, _EXH_N)],
        measured_at="2026-10-11T02:24:50+00:00"), day="2026-10-11")
    reading = EII.read_instrument(_instr("behaviour_exhibit"),
                                  today=NOW.date(), root_override=stale)
    assert reading.status == "stale" and reading.age_days == 2, vars(reading)
    assert "cadence of 1 d" in reading.detail, reading.detail
    assert "109-behaviour-exhibit-daily" in reading.detail, (
        "the line that reports a missed day must also name who was supposed to run it — "
        "that pairing is what makes `stale` actionable instead of a warning")


def test_the_exhibit_arm_reads_the_pair_its_writer_publishes(tmp_path):
    """The arm's pointers, proved against the writer's own `worker_pooled`.

    Values are the live 2026-11-04 artifact's worker cells: pooled alone over the caption
    arm the rate is 141,558 / 156,286 = 0.9058 and the interval is the writer's own
    [0.9043, 0.9072], so the index cannot disagree with the file it reports. The pair
    shape (`{value, ci_low, ci_high}`) is `landed_outcomes`' rule for the same reason: a
    re-derived interval silently re-scales to whatever N the reader assumed. The empty
    case is asserted too — a week with no scored situation is NOT a rate of zero, which
    is also why the user population (29 turns against 13,903 on the 11-04 witness, per
    #3749's owed-check ruling of 2026-11-07T10:34) is not pooled here at all.
    """
    import app.behaviour_exhibit as bx

    store = tmp_path / "exhibit-store"
    doc = _exhibit_artifact(
        [_exhibit_row("tool-call-caption-present", _EXH_K, _EXH_N)],
        measured_at="2026-10-12T02:24:50+00:00")
    assert doc["worker_pooled"]["k"] == _EXH_K and doc["worker_pooled"]["n"] == _EXH_N
    assert doc["worker_pooled"]["behaviours_scored"] == 1
    _plant_exhibit(store, doc, day=FRESH)
    reading = EII.read_instrument(_instr("behaviour_exhibit"),
                                  today=NOW.date(), root_override=store)
    assert reading.status == "measured", vars(reading)
    assert reading.value == pytest.approx(_EXH_K / _EXH_N, abs=1e-6), vars(reading)
    assert reading.denominator == _EXH_N
    assert reading.ci95 == pytest.approx(
        [doc["worker_pooled"][k] for k in ("ci_low", "ci_high")], abs=2e-6)
    lo, hi = bx.wilson_interval(_EXH_K, _EXH_N)
    assert reading.ci95[0] == pytest.approx(lo, abs=2e-6), (
        "the published interval IS wilson_interval's, not a rounded rate plus a constant")
    assert (hi - lo) / 2 * 100 == pytest.approx(0.1449, abs=0.005), (
        "the caption arm's own half-width at N=156,286, in pp — the figure #3886 "
        "correction 7 puts at ±0.15pp where the item text said ±1.5pp")

    empty = _exhibit_artifact(
        [{"id": "x", "status": "not scored: detector cannot read the transcript",
          "by_population": {"worker": {"situations_encountered": 0, "exhibited": 0,
                                       "status": "not scored: detector cannot read"}}}],
        measured_at="2026-10-12T02:24:50+00:00")
    assert empty["worker_pooled"]["rate"] is None, "an empty denominator is not a zero"
    _plant_exhibit(store, empty, day=FRESH)
    reading = EII.read_instrument(_instr("behaviour_exhibit"),
                                  today=NOW.date(), root_override=store)
    assert reading.status == "no-value", vars(reading)
    assert reading.value is None, (
        "an empty denominator reads as NO VALUE, never as a rate of 0.0 — a zero would "
        "enter the arm's history as a collapse in exhibit behaviour that did not happen")
    assert reading.status in ("missing", "stale", "no-value"), (
        "and that status is one `build_row` lists as dead or stale, so the day is named")


def test_the_exhibit_arm_is_carried_in_the_table_and_excluded_from_both_totals(tmp_path):
    """Reported, never averaged — proven by arithmetic, per the #3541 precedent.

    Same fixtures, published twice: once over the whole table and once with
    `behaviour_exhibit` removed from it. The two composites must be equal to the digit,
    which is the only thing that makes "reported, not averaged" a property instead of a
    comment. The arm is nevertheless present in the table with its own unit — being
    present is what makes a dead store a printed line.
    """
    with_arm, _, _ = _row(tmp_path / "with", GOOD_VALUES)
    without = [i for i in EII.INSTRUMENTS if i.key != "behaviour_exhibit"]
    assert sum(i.weight for i in without) == pytest.approx(1.0), (
        "the five weighted arms still sum to 1.0 — the new one adds no weight")
    without_arm, _, _ = _row(tmp_path / "without", GOOD_VALUES, instruments=without)
    assert (with_arm["totals"]["declared_weights"]
            == without_arm["totals"]["declared_weights"]), (
        "a share pooled over denominators six orders of magnitude apart may not move "
        "the composite")
    assert (with_arm["totals"]["equal_weights"]
            == without_arm["totals"]["equal_weights"])
    assert len(without_arm["components"]) == 6 and len(with_arm["components"]) == 7
    assert _component(with_arm, "behaviour_exhibit")["contributes"] is False
    assert any(x["key"] == "behaviour_exhibit" for x in with_arm["totals"]["excluded"])
    assert with_arm["totals"]["status"] == without_arm["totals"]["status"] == "ok"


# ── #4169: the automod_scorecard arm is RETIRED, not left to age out ──────────
#
# `~/.local/state/lloyd-automod/scorecard.jsonl` has had no writer since its newest
# row, 2026-09-12: the only code path that appends it is the `--record` flag of
# `python -m scripts.automod.round scorecard`, which no autonomy task file, crontab
# entry, systemd unit or workers.db queue row invokes. So the arm published `stale`
# every day and its 0.18 was renormalised away every day, while the headline kept
# printing two totals over whatever survived. Two ways out existed — name a writer,
# or remove the arm — and the ruling recorded below in the module source is removal.
# The third option the item suggested (`hand_run_by_ruling=True`, as `uptake_probe`
# carried until #4656 retired that arm) is the wrong one and is NOT taken here: at the time of that ruling the flag
# suppressed the staleness test outright, so a 65-day-old 0.7 would have come back into
# the composite as if it were current. (#4324 has since bounded the flag at
# `HAND_RUN_GRACE_DAYS`, which removes the blanket exemption but not the reason: an arm
# nobody runs still has nothing to contribute.) These three tests are the retirement made checkable: the key is gone
# from the row, the weights still add up, and the ruling is in the source where the
# next reader of the table will find it.

#: The declared weights BEFORE #4169, spelled out so the redistribution arithmetic
#: below can be checked from this block alone. The retired arm carried 0.18, so the
#: six surviving weighted arms summed to 0.82 and each was scaled by 1/0.82.
_PRE_4169_WEIGHTS = {"retrieval_nightly": 0.28, "iv_metrics": 0.20,
                     "automod_scorecard": 0.18, "landed_outcomes": 0.14,
                     "tool_quality": 0.10, "uptake_probe": 0.05,
                     "funnel_census": 0.05}
#: The sum the six survivors carried, and the arm that absorbs the rounding residue.
_SURVIVOR_WEIGHT_SUM = 0.82
_RESIDUE_ARM = "retrieval_nightly"

#: The table #4656 redistributed over: the eight arms #4169 left behind, which is also
#: what step 1 below must reproduce — so the two retirements are pinned as a chain and a
#: mis-derived first step reddens the second.
_PRE_4656_WEIGHTS = {"retrieval_nightly": 0.35, "iv_metrics": 0.24,
                     "landed_outcomes": 0.17, "tool_quality": 0.12,
                     "uptake_probe": 0.06, "funnel_census": 0.06,
                     "gate_to_land_lag": 0.0, "behaviour_exhibit": 0.0}
#: What the five weighted arms that survived #4656 summed to, over its 0.06 share.
_PRE_4656_SURVIVOR_SUM = 0.94
#: The two arms carried in the table by ruling, unweighted before #4656 and after it.
_ZERO_WEIGHT_KEYS = {"gate_to_land_lag": 0.0, "behaviour_exhibit": 0.0}


def test_the_retired_scorecard_arm_appears_nowhere_in_a_published_row(tmp_path):
    """Clause 1 (#4169): the arm is out of the table, so a published row carries
    eight components and never names `automod_scorecard` at all.

    The absence is checked over the WHOLE serialised row rather than over
    `components` alone, because the state the item was in for 65 days was precisely
    "not scored but still named": the key sat in `totals.excluded` and in
    `dead_or_stale` with a reason string, which is what made the exclusion visible
    but also permanent. A row that still lists it under either heading is an arm
    ageing out, not an arm retired."""
    keys = {i.key for i in EII.INSTRUMENTS}
    assert "automod_scorecard" not in keys
    assert len(EII.INSTRUMENTS) == 7 == len(ALL_KEYS), (
        "seven arms: nine minus the two retired ones")

    row, _, _ = _row(tmp_path, GOOD_VALUES)
    assert len(row["components"]) == 7, (
        "a published row's components list holds exactly seven entries")
    assert {c["key"] for c in row["components"]} == keys
    blob = json.dumps(row)
    assert "automod_scorecard" not in blob, (
        "the key must name nothing in the row — not a component, not an entry of "
        "`totals.excluded`, not one of `dead_or_stale`")
    assert not any(c["key"] == "automod_scorecard" for c in row["totals"]["excluded"])
    assert not any(d["key"] == "automod_scorecard" for d in row["dead_or_stale"])


def test_the_seven_declared_weights_sum_to_one_with_the_retired_share_redistributed(tmp_path):
    """Clause 2 (#4169's rule, applied a second time by #4656): dropping an arm must not
    leave the table a set of numbers that stopped adding up.

    The rule is the item's: the retired share goes back to the survivors in proportion to
    the weight each already carried (its old share over the sum the survivors carried),
    each rounded to two decimals, and the residue lands on the largest arm. Proportional
    rather than a flat split because these weights are judgements about reach and
    coverage, and a flat split would silently promote `funnel_census` — the arm the table
    calls thinnest — onto the same footing as the ones that see every prompt and every
    turn.

    Both retirements are derived here, in order, from the two tables above: #4169 took the
    scorecard's 0.18 over the 0.82 six survivors carried, and #4656 took `uptake_probe`'s
    0.06 over the 0.94 five survivors carried. Step 1's output is step 2's input, so the
    constants cannot each be retuned to fit whatever the module declares today. #4656's
    arithmetic leaves no residue at all (0.37 + 0.26 + 0.18 + 0.13 + 0.06 = 1.00 exactly),
    which is a different shape from #4169's and is why the residue arm is asserted against
    the derivation rather than against a hand-placed 0.02.
    """
    weights = {i.key: i.weight for i in EII.INSTRUMENTS}
    assert len(weights) == len(EII.INSTRUMENTS) == 7, (
        "seven arms since #4656 retired `uptake_probe`")
    assert set(weights) == set(_PRE_4656_WEIGHTS) - {"uptake_probe"}, (
        "the only arm the table lost is the one the ruling retired")
    assert weights[_RESIDUE_ARM] == max(weights.values()), (
        "the residue goes to the largest arm, so the arm that takes it has to be it")

    step1 = {key: round(old / _SURVIVOR_WEIGHT_SUM, 2)
             for key, old in _PRE_4169_WEIGHTS.items()
             if key not in (_RESIDUE_ARM, "automod_scorecard")}
    step1[_RESIDUE_ARM] = round(1.0 - sum(step1.values()), 2)
    step1.update(_ZERO_WEIGHT_KEYS)
    assert step1 == _PRE_4656_WEIGHTS, (
        "#4169's redistribution over the 0.82 its six survivors carried, which is the "
        "table #4656 then redistributed over")

    survivors = {k: v for k, v in _PRE_4656_WEIGHTS.items() if k != "uptake_probe"}
    for key, old in survivors.items():
        want = round(old / _PRE_4656_SURVIVOR_SUM, 2)
        assert weights[key] == pytest.approx(want, abs=1e-9), (
            f"{key} carried {old} of {_PRE_4656_SURVIVOR_SUM}, so its share of the "
            f"redistribution is {old / _PRE_4656_SURVIVOR_SUM:.6f} rounded to {want}")
    assert weights[_RESIDUE_ARM] == pytest.approx(
        1.0 - sum(weights[k] for k in survivors if k != _RESIDUE_ARM), abs=1e-9), (
        "the largest arm takes exactly what the other roundings leave — this time that is "
        "nothing, because the five roundings land on 1.00 on their own")
    assert (weights["gate_to_land_lag"] == 0.0
            and weights["behaviour_exhibit"] == 0.0), (
        "the two arms carried by ruling stay unweighted; a redistribution is not the "
        "place to change that")
    assert sum(weights.values()) == pytest.approx(1.0, abs=1e-9)

    row, _, _ = _row(tmp_path, GOOD_VALUES)
    assert row["weights_sum_declared"] == 1.0, (
        "published exactly, not approximately: this is the index's own honesty field, "
        "and it is the field that would have printed 0.94 the day the arm went")
    published = {c["key"]: c["weight"] for c in row["components"]}
    assert published == weights, (
        "every surviving key is still in the row and carries the weight the table "
        "declares — a component dropped on the way out would publish 0.94 here")


def _instrument_table_source(source: str) -> str:
    """The source text of the `INSTRUMENTS` assignment plus the comment block
    attached directly above it — what "beside the table" means, as the file itself
    defines it rather than as a substring the check happens to find."""
    tree = ast.parse(source)
    assign = next(n for n in tree.body
                  if isinstance(n, (ast.Assign, ast.AnnAssign))
                  and getattr(getattr(n, "target", None), "id", None) == "INSTRUMENTS")
    lines = source.splitlines()
    start = assign.lineno - 1
    while start > 0 and (lines[start - 1].lstrip().startswith("#")
                         or not lines[start - 1].strip()):
        start -= 1
    return "\n".join(lines[start:assign.end_lineno])


def test_the_module_source_records_the_retirement_ruling_beside_the_table():
    """Clause 3 (#4169): the ruling lives in the module, next to the thing it
    retired, with the route back in.

    The pairing is the deliverable. A `git log` line is not this: the next reader
    of the table reads the table, and the only reason this arm was still published
    six weeks after its store died is that nothing anywhere said whether it was
    meant to be alive."""
    source = (ROOT / "scripts" / "eval_instrument_index.py").read_text(encoding="utf-8")
    span = _instrument_table_source(source)

    assert "retrieval_nightly" in span, (
        "positive control: the span must cover the table itself, or every absence "
        "below would be a reading of an empty slice")
    assert "automod_scorecard" in span, (
        "the retirement has to be named where the table is declared")
    assert "automod_scorecard" not in {i.key for i in EII.INSTRUMENTS}, (
        "and the key must be named as history, not carried as an arm")
    assert "scorecard.jsonl" in span, "the ruling names the store it is about"
    assert "2026-09-12" in span, "the ruling names the newest row on disk"
    assert "scripts.automod.round scorecard --record" in span, (
        "the ruling names the command a future writer would run")
    assert "scheduled_by" in span, (
        "and the field to set when it comes back, so a re-added arm cannot be "
        "neither-written-nor-retired a second time")


def test_no_test_before_the_retirement_block_selects_the_retired_arm_by_key():
    """Clause 4 (#4169): the fixture machinery must not keep selecting an arm the
    table no longer carries.

    Checked on the syntax tree rather than by substring, because the distinction that
    matters is a selector versus prose: a test that says "the arm #4169 retired" in a
    comment is the record this item asked for, while `_component(row, "automod_"
    "scorecard")` is a test still asserting an arm's behaviour against a fixture and a
    table that no longer has one. So the test is a STRING CONSTANT EQUAL TO THE BARE KEY —
    that is what a dict-literal key, a `key ==` comparison, an `_instr(...)`/`_component(...)`
    argument and an `omit=` tuple member all compile to, and no sentence about the arm
    compiles to it. Every such constant in the file sits in the retirement block below,
    where its only job is to prove the key is gone.
    """
    path = ROOT / "tests" / "test_eval_instrument_index.py"
    source = path.read_text(encoding="utf-8")
    banner = source.index("# ── #4169")
    banner_line = source[:banner].count("\n") + 1

    selected = sorted({(node.lineno, node.value)
                       for node in ast.walk(ast.parse(source))
                       if isinstance(node, ast.Constant)
                       and node.value in {i.key for i in EII.INSTRUMENTS}
                       | {"automod_scorecard"}
                       and node.lineno < banner_line})
    keys_before = {k for _, k in selected}
    assert keys_before == {i.key for i in EII.INSTRUMENTS}, (
        f"keys selected by constant before the retirement block: {sorted(keys_before)} — "
        "it must be exactly the seven arms the table carries, so that no fixture still "
        "selects the retired one and no absence list quietly dropped a live arm either")
    assert "automod_scorecard" not in keys_before

    after = {node.value for node in ast.walk(ast.parse(source))
             if isinstance(node, ast.Constant) and node.lineno >= banner_line
             and node.value == "automod_scorecard"}
    assert after == {"automod_scorecard"}, (
        "positive control: the key IS still a constant in the file, below the banner, "
        "so the check above reads a file that mentions it rather than one that lost it")


# ── #4334: the exhibit arm names the window its artifact was actually swept on ───
#
# #3885 (`199d319b`) gave the sweep `--since`/`--until`/`--split-on` AND published which
# mode ran, as `window_mode`, beside the rates in the artifact. #3886 registered the arm
# in this index but wired it to the STORE only — `app.paths.BEHAVIOUR_EXHIBIT_DIR`, the
# date in the filename, `worker_pooled` — so an artifact swept on an absolute content
# window lands in the same dated store under the same `behaviour-exhibit-YYYY-MM-DD.jsonl`
# name and gets published as an ordinary 7-day mtime row. The scheduled job is barred
# from those flags by its own prompt (`autonomy/109-behaviour-exhibit-daily.md`) and
# nothing in code enforces the bar, while `out_dir()` routes a hand run's artifact into
# that same store whatever the mode: the read side is therefore where the reading is
# fixed, and read-side only — a write-time refusal is ruled out by the item on zero
# measured instances (0 `content` artifacts out of the 8 dated ones on this box).
#
# `resolve_window` returns exactly two modes, `"mtime"` (`app/behaviour_exhibit.py:426`)
# and `"content"` (`:430`), and `199d319b` is the commit that introduced the key. So an
# artifact with NO `window_mode` is not an anomaly: it predates the key, and the only
# window that could produce it is the mtime one. It is named as legacy for that reason —
# a reader comparing it against a content-windowed row needs to know which of the two
# clocks admitted its files, and "silently a 7-day row" hides the key's own birthday.
#
# Every fixture below is a `tmp_path` store handed in through `root_overrides`, exactly
# as the four #3886 tests above are: no test here writes to the live dated store.

def _exhibit_swept_on(mode: "str | None", *, day: str = FRESH) -> dict:
    """One dated exhibit artifact in the shape `sweep` publishes for one window MODE.

    Built on `_exhibit_artifact`, so the pooled scalar is still the writer's own. What
    varies is the window block the writer publishes beside it: `window_mode` is
    `Window.as_dict()["mode"]`; `window_days` is the caller's knob ONLY in mtime mode,
    because `--days 7` printed beside a ten-day `--since 2026-10-26 --until 2026-11-05`
    run is a lie the writer stopped telling in `199d319b`; and the endpoints are the
    record that made a run re-derivable after the day it ran on. `mode=None` is the
    pre-#3885 shape — `window_days: 7` and no mode key at all, which is exactly what
    `/home/alansrobotlab/lloyd-data/eval/behaviour-exhibit/behaviour-exhibit-2026-11-04.jsonl`
    still carries.
    """
    doc = _exhibit_artifact(
        [_exhibit_row("tool-call-caption-present", _EXH_K, _EXH_N)],
        measured_at=f"{day}T02:24:50+00:00")
    if mode is None:
        return doc
    doc["window_mode"] = mode
    if mode == "mtime":
        doc["window_days"] = 7
        doc["window_start"], doc["window_end"] = f"{day}T00:00:00+00:00", None
    else:
        doc["window_days"] = None
        doc["window_start"], doc["window_end"] = ("2026-10-26T00:00:00+00:00",
                                                 "2026-11-05T00:00:00+00:00")
    return doc


def _table_line(row: dict, key: str) -> str:
    """One arm's printed line of the rendered table — the surface a person reads."""
    line = next((ln for ln in EII.render(row).splitlines()
                 if ln.startswith(key + " ")), None)
    assert line is not None, f"{key} is not a row of the printed table:\n{EII.render(row)}"
    return line


def test_the_window_rule_names_a_mode_only_when_it_is_not_the_default_one():
    """`_window_note` is the whole rule, so the rule itself is pinned — every branch.

    `resolve_window` (`app/behaviour_exhibit.py:426` and `:430`) returns `"mtime"` or
    `"content"` and nothing else, so the mtime arm is the one that must stay silent: it is
    7 of the 8 dated artifacts on this box and every one the daily job writes, and an
    appended note there is clause 3 failing. The empty-string arm is in the same class as
    an absent key — a field that records no mode — while a value that is PRESENT but is
    not a mode string is named by its repr, never called absent: "absent" about a value
    that is on disk would be the same misreading in the other direction.
    """
    assert EII._window_note("mtime") == "", EII._window_note("mtime")
    assert EII.DEFAULT_WINDOW_MODE == "mtime", (
        "the default is pinned to the mode the sweep's own `Window` class uses")
    note = EII._window_note("content")
    assert "window_mode=content" in note and "--since" in note, note
    assert "not comparable" in note, note
    for nothing in (None, "", "   "):
        absent = EII._window_note(nothing)
        assert "window_mode absent" in absent and "legacy" in absent, (repr(nothing), absent)
        assert "#3885" in absent and "199d319b" in absent, (repr(nothing), absent)
    weird = EII._window_note(7)
    assert "window_mode=7" in weird and "absent" not in weird, weird


def test_a_content_window_exhibit_artifact_names_its_mode_in_the_published_row(tmp_path):
    """Clause 1 (#4334): a `window_mode: "content"` artifact is published as one.

    The reading's NUMBER is untouched — the arm still reports the writer's pooled rate
    over its own denominator — because this is a naming fix, not a rescoring: what the
    clause forbids is the row reading as a plain 7-day window, and what makes it a
    different row is the mode, stated. Both published surfaces are checked: the serialised
    component's own field and the printed table line, because the item's word is
    "published line" and a field nobody renders is the failure #460 already named here.
    """
    store = tmp_path / "content-store"
    doc = _exhibit_swept_on("content")
    assert doc["window_mode"] == "content" and doc["window_days"] is None, (
        "the fixture is the content shape: no `window_days`, because that key is only "
        "true of the mtime window")
    path = _plant_exhibit(store, doc, day=FRESH)

    reading = EII.read_instrument(_instr("behaviour_exhibit"), today=NOW.date(),
                                  root_override=store)
    assert reading.status == "measured", vars(reading)
    assert reading.value == pytest.approx(_EXH_K / _EXH_N, abs=1e-6), vars(reading)
    assert reading.denominator == _EXH_N
    assert "window_mode=content" in reading.detail, reading.detail
    assert "window_mode=content" in reading.window_note, reading.window_note
    assert reading.detail != (f"newest artifact {path.name}, 1 d old"), (
        "the plain-window string this arm used to publish is gone, byte for byte, over a "
        "content artifact — that string is what clause 1 says may not be the reading")

    row = EII.build_row([_instr("behaviour_exhibit")], now=NOW,
                        root_overrides={"behaviour_exhibit": store},
                        out_dir=None, code_root=tmp_path / "code")
    assert _component(row, "behaviour_exhibit")["window_note"] == reading.window_note, (
        "the published row carries what the reader saw")
    line = _table_line(row, "behaviour_exhibit")
    assert "window_mode=content" in line, line
    assert "--since" in line, (
        "the line has to say how such an artifact gets into a dated store, or a reader "
        "who never ran the flags cannot tell a hand sweep from a broken scheduler")

    # The `-m` seam a person actually runs, across the process boundary: the mode has to
    # reach the printed stdout and not merely the in-process dict. `--no-record` so the
    # run appends nothing to any series, and `--roots` so it reads these fixtures and
    # never the live dated store.
    roots = _seed_all(tmp_path / "cli", GOOD_VALUES)
    roots["behaviour_exhibit"] = store
    snap = tmp_path / "cli-roots.json"
    snap.write_text(json.dumps({k: str(v) for k, v in roots.items()}), encoding="utf-8")
    proc = _run_publisher("--now", "2026-10-13T03:40:00+00:00", "--roots", str(snap),
                          "--no-record", "--print")
    assert proc.returncode == 0, proc.stderr[-500:]
    cli_line = next((ln for ln in proc.stdout.splitlines()
                     if ln.startswith("behaviour_exhibit ")), None)
    assert cli_line is not None, proc.stdout
    assert "window_mode=content" in cli_line, cli_line
    assert "window_mode" not in proc.stdout.split("HEADLINE:")[1].splitlines()[0], (
        "the mode belongs to the arm's own line: the headline is the composite, and the "
        "arm carries no weight in it")


def test_a_pre_3885_exhibit_artifact_with_no_window_mode_is_named_legacy(tmp_path):
    """Clause 2 (#4334): no `window_mode` key is named as legacy, never as an ordinary row.

    The distinction the clause is built on: the key arrived with `199d319b`, so an
    artifact that predates it was definitionally an mtime run. Reporting it as an
    ordinary 7-day row hides that it was written before the window was recorded at all;
    reporting it as a NON-mtime anomaly would call a normal historical artifact broken.
    So the note says both halves — the key is absent, and the window it lacks is the
    mtime one.
    """
    store = tmp_path / "legacy-store"
    doc = _exhibit_swept_on(None)
    assert "window_mode" not in doc and doc["window_days"] == 7, (
        "the 2026-11-04 artifact's real shape, re-read from disk: `window_days: 7`, no "
        "`window_mode`, no endpoints")
    path = _plant_exhibit(store, doc, day=FRESH)

    reading = EII.read_instrument(_instr("behaviour_exhibit"), today=NOW.date(),
                                  root_override=store)
    assert reading.status == "measured", vars(reading)
    assert reading.value == pytest.approx(_EXH_K / _EXH_N, abs=1e-6), vars(reading)
    note = reading.window_note
    assert "window_mode absent" in note, note
    assert "legacy" in note and "#3885" in note, note
    assert "199d319b" in note, "the note names the commit that introduced the key"
    assert "mtime" in note, (
        "and it names the window a pre-#3885 artifact did in fact run on, so the reader "
        "is told what the absent key means rather than left to guess")
    assert reading.detail != f"newest artifact {path.name}, 1 d old", (
        "not silently an ordinary window=7d row")

    row = EII.build_row([_instr("behaviour_exhibit")], now=NOW,
                        root_overrides={"behaviour_exhibit": store},
                        out_dir=None, code_root=tmp_path / "code")
    assert "legacy" in _table_line(row, "behaviour_exhibit")


def test_an_mtime_exhibit_store_publishes_byte_identically_to_the_row_before(tmp_path):
    """Clause 3 (#4334): over the live shape — newest artifact `window_mode: mtime` — nothing changes.

    This is the clause that keeps the fix from being a re-labelling of every day of the
    series, so it is pinned at the byte level in three places: the arm's `detail` is
    required to EQUAL the exact string this arm published before the key was read (an
    appended note of any kind fails it), the whole rendered table must not contain the
    word `window_mode` or `legacy` anywhere, and the headline's stale list must not gain
    the arm. The same check was run against the real store before and after the change
    and printed identical output; this test is the hermetic half of that, and it uses no
    file outside `tmp_path`.
    """
    store = tmp_path / "mtime-store"
    doc = _exhibit_swept_on("mtime")
    assert doc["window_mode"] == "mtime" and doc["window_days"] == 7, (
        "7 of the 8 dated artifacts on this box, and every one the daily job writes, "
        "have exactly this shape")
    path = _plant_exhibit(store, doc, day=FRESH)

    reading = EII.read_instrument(_instr("behaviour_exhibit"), today=NOW.date(),
                                  root_override=store)
    assert reading.status == "measured", vars(reading)
    assert reading.window_note == "", vars(reading)
    assert reading.detail == f"newest artifact {path.name}, 1 d old", (
        "byte-for-byte the pre-#4334 string; age 1 day because the fixture is dated "
        "FRESH against the pinned NOW")

    roots = _seed_all(tmp_path, GOOD_VALUES)
    roots["behaviour_exhibit"] = store
    out = tmp_path / "index"
    out.mkdir(parents=True, exist_ok=True)
    row = EII.build_row(EII.INSTRUMENTS, now=NOW, root_overrides=roots, out_dir=out,
                        code_root=tmp_path / "code")
    rendered = EII.render(row)
    assert "window_mode" not in rendered, rendered
    assert "legacy" not in rendered.lower(), rendered
    assert row["headline"].count("behaviour_exhibit") == 0, row["headline"]
    assert row["dead_or_stale"] == [], (
        "a fresh mtime store is not missing and not stale: clause 2 of the item is that "
        "the arm stays out of the headline's dead list exactly as it is today")
    comp = _component(row, "behaviour_exhibit")
    assert comp["status"] == "measured" and comp["window_note"] == "", comp


def test_naming_the_window_leaves_the_arm_named_by_app_paths_at_zero_weight(tmp_path):
    """Clause 4 (#4334): the arm's identity is untouched — one store, no weight, no share.

    #3886 clause 1 is that the store has one name, resolved through the writer's own
    `app.paths.BEHAVIOUR_EXHIBIT_DIR` rather than a path re-spelled here, and #3886's
    ruling is that this arm is carried in the table and excluded from both composites
    (its pooled denominator is caption-arm-dominated). Reading one more field out of the
    artifact may not disturb either: the path pin, `weight == 0.0` and
    `averageable == False` are re-asserted here, and the three pre-existing pins —
    `test_the_exhibit_store_has_one_name_shared_by_its_writer_and_its_readers`,
    `test_the_exhibit_arm_is_carried_in_the_table_and_excluded_from_both_totals` and
    `test_the_seven_declared_weights_sum_to_one_with_the_retired_share_redistributed` —
    pass unchanged. The third half of the clause, that no hunk touches
    `app/behaviour_exhibit.py`, is a property of the diff: `git show --stat` over this
    round's commit names two files, and neither is the writer.
    """
    import app.paths as p

    instr = _instr("behaviour_exhibit")
    assert instr.artifact() == p.BEHAVIOUR_EXHIBIT_DIR, (
        "#3886 clause 1 still holds after the mode read is wired in")
    assert instr.weight == 0.0 and instr.averageable is False
    assert instr.window_mode_path == "window_mode", (
        "the arm declares the pointer the way it declares `value_path`; the reader is "
        "generic over any arm that carries a window, not hard-coded to one key")

    row, _, _ = _row(tmp_path, GOOD_VALUES)
    comp = _component(row, "behaviour_exhibit")
    assert comp["weight"] == 0.0 and comp["averageable"] is False
    assert comp["contributes"] is False and comp["in_total_denominator"] is False
    assert any(x["key"] == "behaviour_exhibit" for x in row["totals"]["excluded"])


# ── the behaviour-fitness arms ────────────────────────────────────────────────
#
# `scripts/automod/fitness.py` appends one `summary` row per run to
# `app.paths.FITNESS_SERIES`; the publisher reads it through one arm per bench of
# `eval/fitness/manifest.yaml`. These nodes pin the three things that could go
# quietly wrong: the arms silently entering a total, an arm reading a shape its
# writer does not write, and a night with no run reading as anything but dead.

def _fitness_mod():
    from scripts.automod import fitness
    return fitness


def test_the_fitness_arms_are_one_per_manifest_bench_and_leave_the_ruled_table_alone():
    fit = _fitness_mod()
    arms = EII.fitness_instruments()
    names = [b.name for b in fit.load_manifest()]
    assert [a.key for a in arms] == [f"fitness_{n}" for n in names]
    assert EII.all_instruments() == EII.INSTRUMENTS + EII.claim_audit_instruments() + arms
    assert len(EII.INSTRUMENTS) == 7, (
        "the ruled table is not what grew: seven arms since #4656 retired `uptake_probe`")
    assert {a.key for a in arms}.isdisjoint(ALL_KEYS)
    polarity = {b.name: ("up" if b.higher_is_better else "down") for b in fit.load_manifest()}
    for arm in arms:
        assert arm.weight == 0.0 and arm.averageable is False, (
            f"{arm.key} would enter a total with no measured noise floor behind it")
        assert arm.unit == "rate" and arm.cadence_days == 1
        assert arm.hand_run_by_ruling is False, "a nightly arm must be able to go stale"
        assert arm.polarity == polarity[arm.key.removeprefix("fitness_")]
        assert arm.date_key == "recorded_at" and arm.pattern is None
        assert arm.scheduled_by == "workers/sources/fitness.py"
        assert (ROOT / arm.scheduled_by).is_file()


def test_the_fitness_arms_name_a_consumer_that_compares_rows_and_exists():
    """Tier 2 needs a named consumer that compares an artifact against a prior
    row. The one named here has to be a real file with the comparing functions the
    sentence claims, or the tier is a claim about nothing."""
    fit = _fitness_mod()
    consumer = EII.FITNESS_CONSUMER
    assert consumer.compares_rows is True
    assert (ROOT / consumer.script).is_file()
    assert consumer.script == "scripts/automod/fitness.py"
    for name in ("moves", "deltas", "bench_delta", "render_report"):
        assert callable(getattr(fit, name)), name
    assert all(a.consumer is consumer for a in EII.fitness_instruments())


def test_the_fitness_arm_path_is_the_constant_its_writer_appends_to():
    from app import paths
    fit = _fitness_mod()
    for arm in EII.fitness_instruments():
        assert arm.artifact() == paths.FITNESS_SERIES == fit.series_path()
    assert paths.DATA_ROOT in paths.FITNESS_SERIES.parents


def _fitness_series(tmp_path, *, day: str, measured: dict) -> Path:
    """A series written by the writer's own functions: bench rows, then the
    closing summary row `execute_run` appends."""
    fit = _fitness_mod()
    stamp = datetime.fromisoformat(f"{day}T09:30:00+00:00")
    rows = []
    for name, (k, n) in measured.items():
        lo, hi = fit.wilson(k, n)
        rows.append({"schema": 1, "kind": "bench", "bench": name, "status": "measured",
                     "value": round(k / n, 6), "k": k, "n": n, "ci_low": lo, "ci_high": hi,
                     "run_id": "run-1", "commit": "abc", "ts": stamp.timestamp(),
                     "recorded_at": stamp.isoformat(timespec="seconds")})
    path = tmp_path / "fitness.jsonl"
    fit.append_rows(rows, path)
    fit.append_rows([fit.summary_row(rows, sorted(measured), run_id="run-1", now=stamp,
                                     commit="abc")], path)
    return path


def test_a_fitness_arm_reads_the_summary_row_its_writer_appends(tmp_path):
    arms = {a.key: a for a in EII.fitness_instruments()}
    series = _fitness_series(tmp_path, day=FRESH,
                             measured={"tool_choice": (15, 20), "injection_canary": (2, 16)})
    up = EII.read_instrument(arms["fitness_tool_choice"], today=NOW.date(),
                             root_override=series)
    assert up.status == "measured" and up.value == 0.75 and up.denominator == 20
    assert up.ci95 and up.ci95[0] < 0.75 < up.ci95[1], "the writer's own Wilson bounds"
    assert up.age_days == 1
    assert EII.tier_of(arms["fitness_tool_choice"], up) == 2, (
        "fresh rows plus a consumer that compares rows is the tier-2 test")

    down = EII.read_instrument(arms["fitness_injection_canary"], today=NOW.date(),
                               root_override=series)
    assert down.status == "measured" and down.value == 0.125
    assert EII.quality(down, arms["fitness_injection_canary"]) == 0.875

    # A bench the run did not measure is a named refusal, never a zero.
    absent = EII.read_instrument(arms["fitness_skill_match"], today=NOW.date(),
                                 root_override=series)
    assert absent.status == "no-value" and absent.value is None


def test_a_night_with_no_fitness_run_is_named_dead_and_moves_no_total(tmp_path):
    values = GOOD_VALUES
    plain, _, _ = _row(tmp_path / "a", values)
    roots = _seed_all(tmp_path / "b", values)
    stale = _fitness_series(tmp_path, day="2026-10-01", measured={"tool_choice": (15, 20)})
    arms = EII.fitness_instruments()
    roots.update({a.key: tmp_path / "no-such-series.jsonl" for a in arms})
    roots["fitness_tool_choice"] = stale
    row = EII.build_row(EII.all_instruments(), now=NOW, root_overrides=roots,
                        out_dir=None, code_root=tmp_path / "code")

    by = {c["key"]: c for c in row["components"]}
    assert by["fitness_tool_choice"]["status"] == "stale", "12 d old against a 1 d cadence"
    assert by["fitness_tool_choice"]["tier"] == 1
    assert by["fitness_stale_fact"]["status"] == "missing" and by["fitness_stale_fact"]["tier"] == 0
    dead = {d["key"] for d in row["dead_or_stale"]}
    assert {a.key for a in arms} <= dead, "every unmeasured bench is in the headline's list"
    assert "fitness_tool_choice" in row["headline"]

    for key in ("declared_weights", "equal_weights", "scored", "renormalised_weight_sum"):
        assert row["totals"][key] == plain["totals"][key], (
            f"the fitness arms moved `{key}`: they are reported, never averaged")
    assert row["weights_sum_declared"] == plain["weights_sum_declared"] == 1.0
    assert not any(by[a.key]["contributes"] for a in arms)


def test_a_measured_fitness_arm_is_carried_in_the_table_and_still_not_averaged(tmp_path):
    plain, _, _ = _row(tmp_path / "a", GOOD_VALUES)
    roots = _seed_all(tmp_path / "b", GOOD_VALUES)
    series = _fitness_series(tmp_path, day=FRESH, measured={
        b.name: (1, 20) for b in _fitness_mod().load_manifest()})
    roots.update({a.key: series for a in EII.fitness_instruments()})
    row = EII.build_row(EII.all_instruments(), now=NOW, root_overrides=roots,
                        out_dir=None, code_root=tmp_path / "code")
    by = {c["key"]: c for c in row["components"]}
    for arm in EII.fitness_instruments():
        assert by[arm.key]["status"] == "measured" and by[arm.key]["value"] == 0.05
        assert by[arm.key]["tier"] == 2 and by[arm.key]["contributes"] is False
    assert row["totals"]["declared_weights"] == plain["totals"]["declared_weights"]
    assert row["totals"]["equal_weights"] == plain["totals"]["equal_weights"]


def test_the_fitness_runner_never_reads_the_index():
    """The index reads the fitness series; nothing flows the other way. The runner
    lives in `scripts/automod/`, beside the gate and the promoter, so it is held to
    the same boundary the whole-tree scan above enforces — asserted on the three
    files this change added, by name, so the positive is not left to the scan."""
    for rel in ("scripts/automod/fitness.py", "workers/sources/fitness.py",
                "tests/test_automod_fitness.py"):
        assert _index_reads_in(ROOT / rel) == [], rel
        assert rel not in DECLARED_IN


# ── #4263: the claim-audit store is report-only too ───────────────────────────

#: The only files that may name the claim-audit store or its writer: the writer, its
#: path constant, the index that reports it, and tests.
CLAIM_AUDIT_DECLARED_IN = frozenset({
    "app/claim_trace_audit.py",
    "app/paths.py",
    "scripts/eval_instrument_index.py",
})


def test_no_gate_promotion_or_rollback_path_reads_the_claim_audit_store():
    """#4263 clause 5: nothing is gated on the contradicted rate. The index's own boundary
    (the node above) covers a reader of the index; this one covers a reader of the store
    or of its writer directly, so a `contradicted` row can only ever be reported."""
    needles = ("CLAIM_AUDIT_DIR", "claim_trace_audit", "claim-audit")
    offenders = []
    for path in _python_files_in_tree():
        rel = path.relative_to(ROOT).as_posix()
        if rel in CLAIM_AUDIT_DECLARED_IN or rel.startswith("tests/"):
            continue
        text = path.read_text(encoding="utf-8")
        offenders.extend(f"{rel}: {n}" for n in needles if n in text)
    assert offenders == [], f"something outside the writer reads the claim audit: {offenders}"


# ── #4765: the census arm gets the writer its cadence already claimed ─────────
#
# `funnel_census` declared `cadence_days=7` with `scheduled_by=None` while nothing on
# this box ran `scripts.funnel_census`: its store's newest artifact was
# `funnel-2026-10-18.json`, so the daily row called the arm `stale` and named it in
# `dead_or_stale` with "(scheduled_by=no task file)". Measured 2026-12-01 by building
# the row over the real stores (`--out-dir /tmp`, nothing recorded): `status=stale`,
# `age_days=45`, that exact detail string. The 0.06 weight was never the loss — the arm
# is `averageable=False`, so it sits in `totals.excluded` whatever its age — the loss is
# a cadence published as a fact and honoured by nobody. #4238's owed-check pass ruled
# "Schedule funnel_census at its declared 7 d cadence" on 2026-12-01, and this section
# pins the execution: the arm names `autonomy/113-funnel-census-weekly.md`, that file
# says weekly and writes under the data root, and no other arm's shape moved.

#: The note the arm carried until #4765, kept verbatim because the absence check below
#: needs a needle it can be shown to catch: the row republished this sentence every day
#: and the first half of it was false by the time #4765 landed.
CENSUS_NOTE_BEFORE_4765 = ("writes the census; #2507's round finding is that nothing "
                           "schedules it and nothing reads one census against the next")

#: Arms that declare a cadence nothing honours. #4765's triage measured the pair:
#: `tool_quality` was `cadence_days=7`, `hand_run_by_ruling=False`, `scheduled_by=None`
#: with weight 0.13 — the identical shape one arm above the census — and listed it here
#: as the cadence ruling owed on #4765 rather than let the guard be red on its first run.
#: #4828 made that ruling: the arm now names `autonomy/114-tool-quality-weekly.md`, the
#: store it scores was absent since the arm was declared, and the 0.13 was renormalised
#: away in the published row every day. The list is therefore EMPTY, which is the whole
#: point of keeping the name: an arm that loses its writer comes back here, and the guard
#: below fails the round that does it rather than accepting a new entry.
CADENCE_UNSCHEDULED_ALLOW_LIST = frozenset()


def _is_autonomy_task_file(value) -> bool:
    """Whether a `scheduled_by` is spelled like a vault task file: `autonomy/<id>-<slug>.md`.
    Structural rather than regex because the check has to run on a value that may be
    None, and because the only thing it must catch is a name that could not resolve."""
    if not isinstance(value, str) or not value.startswith("autonomy/"):
        return False
    stem = value[len("autonomy/"):]
    if not stem.endswith(".md") or "-" not in stem:
        return False
    return stem.split("-", 1)[0].isdigit()


def test_the_census_arm_names_the_weekly_writer_and_its_note_stops_denying_it():
    """#4765 clauses 1 and 3, hermetically: the field moved, the cadence did not, and
    the sentence the row republished daily is gone.

    `cadence_days=7` and `hand_run_by_ruling=False` are asserted as UNCHANGED because
    the fix is a writer, not a weaker deadline: an arm that reached green by dropping
    its cadence to 30 d or by raising the hand-run flag would satisfy nothing. The hand
    is what the 2026-09-12 `automod_scorecard` ruling refused for the same reason.
    """
    arm = _instr("funnel_census")

    assert arm.scheduled_by == "autonomy/113-funnel-census-weekly.md", arm.scheduled_by
    assert _is_autonomy_task_file(arm.scheduled_by), arm.scheduled_by
    assert arm.cadence_days == 7, "a scheduled writer, not a longer grace"
    assert arm.hand_run_by_ruling is False, "the arm is scheduled, not hand-run by ruling"
    assert arm.averageable is False and arm.weight == 0.06, (
        "this round names a writer; the unit-honesty exclusion and the weight are "
        "not its to touch")

    how = " ".join(arm.consumer.how.split())
    assert "nothing schedules" not in how and "nothing runs" not in how, (
        f"the arm's consumer still denies that anything schedules it: {how}")
    # Positive control for that absence: the retired sentence, run through the same
    # needles, so the check above is known to catch the wording it was written for.
    retired = " ".join(CENSUS_NOTE_BEFORE_4765.split())
    assert "nothing schedules" in retired, (
        "the control itself no longer carries the phrase, so the absence above is "
        "unmeasured rather than proven")

    assert "weekly" in how.lower() and "#4765" in how, (
        f"the note must state what now runs it and when: {how}")
    assert "nothing reads one census against the next" in how, (
        "the reading half of #2507's finding is still true — the arm stays tier 1 "
        "because no consumer compares two censuses, and the note must keep saying so")


@pytest.mark.live_vault
def test_every_named_writer_file_exists_in_the_production_vault():
    """The existence half of the guard below, against the live vault — the route
    `test_the_claim_audit_arm_names_a_task_file_that_exists_in_the_vault` established.

    It is marked `live_vault` for the same reason that one is: the vault is rewritten
    by nightly jobs no round controls, so the gate runs `-m "not live_vault"` and this
    assertion fires on the board instead of on an unrelated author.
    """
    from app import paths

    named = sorted({a.scheduled_by for a in EII.all_instruments()
                    if _is_autonomy_task_file(a.scheduled_by)})
    assert named == ["autonomy/101-gate-to-land-lag-daily-record.md",
                     "autonomy/109-behaviour-exhibit-daily.md",
                     "autonomy/113-funnel-census-weekly.md",
                     "autonomy/114-tool-quality-weekly.md",
                     "autonomy/82-nightly-retrieval-eval.md",
                     "autonomy/86-nightly-iv-metrics-series.md",
                     "autonomy/97-landed-outcomes-daily-record.md"], named
    for rel in named:
        assert (paths.PRODUCTION_VAULT / rel).is_file(), rel


@pytest.mark.live_vault
def test_the_census_writer_task_file_is_weekly_and_writes_where_the_writer_declares():
    """#4765 clause 2, read through the real loader's parse of the real task file.

    Two halves matter. `frequency: weekly` is the cadence the arm declares:
    `FREQUENCY_INTERVALS` in `app/autonomy.py` maps it to 604800 s, exactly
    `cadence_days=7`, so the scheduler's period and the staleness bound are one number
    held in two places. And the `--out-dir` must be the writer's own declared default
    under the PRODUCTION data root — the constant `funnel_census` exports, not a
    re-typed path — because `resolve_out_dir` refuses a target inside the checkout and
    a worker tree anchors `app.paths.DATA_ROOT` inside its own checkout, so a task that
    relied on the default would exit 2 on the refusal instead of writing a census.
    """
    import yaml

    from app import paths
    from scripts import funnel_census as FC

    arm = _instr("funnel_census")
    task = paths.PRODUCTION_VAULT / arm.scheduled_by
    assert task.is_file(), task

    text = task.read_text(encoding="utf-8")
    assert text.startswith("---\n"), f"{task} has no front matter"
    fm = yaml.safe_load(text.split("\n---\n", 1)[0][len("---\n"):])
    assert fm["frequency"] == "weekly", fm["frequency"]
    assert str(fm["id"]) == task.stem.split("-", 1)[0], (
        "the front-matter id must match the filename prefix the scheduler indexes on")

    command = " ".join(str(fm["command"]).split())
    assert ".venvs/lloyd/bin/python -m scripts.funnel_census" in command, command
    assert "--out-dir" in command, f"the command relies on the default: {command}"
    out = command.split("--out-dir", 1)[1].split()[0]
    want = (paths.PRODUCTION_DATA_ROOT / Path(*FC.FUNNEL_ARTIFACT_SUBDIR)).resolve()
    assert Path(out).resolve() == want, f"{out} is not the writer's declared home {want}"

    assert FC.resolve_out_dir(out) == want, (
        "the writer refuses the very directory its own task names")
    with pytest.raises(FC.CensusWriteRefused):
        # Positive control: the refusal clause 2 relies on is reachable, so the
        # explicit --out-dir above is doing work and not restating a default.
        FC.resolve_out_dir(str(paths.LLOYD_HOME / "eval" / "funnel"))


def test_an_arm_with_a_declared_cadence_names_a_writer_or_sits_in_the_allow_list():
    """#4765 clause 4: a declared cadence is a promise, so an arm that makes one and
    names no writer is a defect the suite now refuses.

    The allow-list is what made the guard satisfiable on day one (see its block):
    `tool_quality` carried the same unscheduled shape and #4765 listed it rather than go
    red on its first run. Listing was never permanent shelter — an allow-listed arm must
    still carry the UNSCHEDULED shape, so the day someone names its writer the list
    itself goes red and has to be emptied, which is what #4828 did: the list is empty
    now and the two assertions below name the writer and the cadence it promises. The
    covered-count assertion is the positive control: every arm the publisher runs
    declares a cadence and none is hand-run today, so no arm can slip the filter and
    with it the assertion.
    """
    covered, allow_listed = [], []
    for arm in EII.all_instruments():
        if arm.cadence_days is None or arm.hand_run_by_ruling:
            continue
        covered.append(arm.key)
        if arm.key in CADENCE_UNSCHEDULED_ALLOW_LIST:
            allow_listed.append(arm.key)
            assert arm.scheduled_by is None, (
                f"{arm.key} is allow-listed as unscheduled but names "
                f"{arm.scheduled_by!r} — remove it from the allow list")
            continue
        assert arm.scheduled_by, (
            f"{arm.key} declares a {arm.cadence_days} d cadence with "
            "scheduled_by=None: a deadline nothing honours, the shape #4765 ends")
        assert (_is_autonomy_task_file(arm.scheduled_by)
                or (ROOT / arm.scheduled_by).is_file()), (
            f"{arm.key} names {arm.scheduled_by!r}, which is neither a vault task "
            "file nor a repo path that exists")

    assert len(covered) == len(EII.all_instruments()), (
        "the guard silently skipped arms: the filter does not cover the whole set")
    assert set(allow_listed) == set(CADENCE_UNSCHEDULED_ALLOW_LIST), (
        f"the allow-list names {sorted(CADENCE_UNSCHEDULED_ALLOW_LIST)} but "
        f"{sorted(allow_listed)} actually carry that shape")


def test_the_writer_named_for_a_cadenced_arm_is_the_note_that_honours_it():
    """#4828 clause 3, the half the cadence guard cannot answer: the shape of
    `scheduled_by` is not its value.

    The guard above accepts any `autonomy/<digits>-<slug>.md`, so an arm re-pointed at
    some other weekly sweep would satisfy it while this store's writer went unscheduled.
    The exact strings are therefore asserted here, and unmarked.

    Why a third node for a string this file spells out twice is two checkable facts, not
    a grep claim. (a) The arm's own node,
    `test_the_tool_quality_arm_names_the_weekly_writer_and_keeps_cadence_and_weight`,
    carries `@pytest.mark.live_vault` because it reads the note the nightly jobs rewrite
    — and the gate runs `scripts/automod/gate.py::TESTS_MARK_EXPR`, which drops that
    mark, so the node is deselected in every round and an arm could be re-pointed by a
    round the gate accepted. Asserted by collecting this file both ways below, because
    the mark IS the argument and a mark can be deleted. (b) The census sibling,
    `test_the_census_arm_names_the_weekly_writer_and_its_note_stops_denying_it`, is NOT
    so marked and IS collected under the gate. An earlier draft of this docstring claimed
    both siblings were vault-only, and the collection contradicts that for the census
    one; what carries this node is the arm's mark alone, so the sentence is now a
    measurement rather than a count of neighbours.

    What the run can actually falsify, stated so nobody re-runs a claim that cannot be
    run: `git grep -l autonomy/114-tool-quality` at this commit names FOUR files —
    `scripts/eval_instrument_index.py`, this file,
    `tests/test_autonomy_jobs_doc_claims.py` and `tests/test_prefetch_cost_eval.py` —
    so "these two functions and no other" was never executable. The falsifier that is:
    point `scheduled_by` at any other `autonomy/NN-*.md` and the assertion below reddens
    while the cadence guard above stays green, which is precisely the hole this node
    exists to close.

    The cadence half is the same cross-surface claim the note's own file states: the
    sweep's period and the arm's staleness bound are one number held by two modules, so
    `FREQUENCY_INTERVALS` (`app/autonomy.py`, what the scheduler waits between runs) must
    equal `cadence_days` × a day (`scripts/eval_instrument_index.py`, how long a row may
    age before it is `stale`). Asserted across that boundary, not as
    `FREQUENCY_INTERVALS["weekly"] == 7 * 86400`, which compares two constants in one
    repo and cannot be reddened by any edit to an arm or a note.
    """
    from app.autonomy import FREQUENCY_INTERVALS

    tq = _instr("tool_quality")
    assert tq.scheduled_by == "autonomy/114-tool-quality-weekly.md", tq.scheduled_by
    assert FREQUENCY_INTERVALS["weekly"] == tq.cadence_days * 86400, (
        f"the note scheduled to run weekly is a "
        f"{FREQUENCY_INTERVALS['weekly'] // 86400}-day period but the arm declares "
        f"cadence_days={tq.cadence_days}: either the sweep re-runs inside the arm's own "
        "staleness bound, or it stops before the arm goes stale")

    census = _instr("funnel_census")
    assert census.scheduled_by == "autonomy/113-funnel-census-weekly.md", (
        census.scheduled_by)
    assert FREQUENCY_INTERVALS["weekly"] == census.cadence_days * 86400

    # (a) and (b) above, as a measurement: collect this file under the gate's own
    # selection and ask which of the three nodes survive it. The arm's vault-marked node
    # must be ABSENT (that absence is the gap this node fills) and this node must be
    # PRESENT (an unmarked node that somehow sat outside the run would justify nothing).
    from scripts.automod import gate as G

    def _collected(*extra: str) -> set[str]:
        rel = str(Path(__file__).resolve().relative_to(ROOT))
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "--collect-only", "-q", "--no-header",
             "-p", "no:cacheprovider", *extra, rel],
            cwd=ROOT, capture_output=True, text=True, timeout=600)
        assert proc.returncode == 0, (proc.stdout + proc.stderr)[-600:]
        return {ln.strip() for ln in proc.stdout.splitlines() if "::" in ln}

    here = str(Path(__file__).resolve().relative_to(ROOT))
    gated = _collected("-m", G.TESTS_MARK_EXPR)
    unfiltered = _collected()
    assert len(gated) < len(unfiltered), (
        f"`-m {G.TESTS_MARK_EXPR!r}` deselected nothing in this file, so the absence "
        "asserted below was never asked a question")
    arm_node = ("test_the_tool_quality_arm_names_"
                "the_weekly_writer_and_keeps_cadence_and_weight")
    assert f"{here}::{arm_node}" in unfiltered, (
        f"{arm_node} has left this file, so the sibling this node covers is gone")
    assert f"{here}::{arm_node}" not in gated, (
        f"{arm_node} is now collected under the gate, so the arm's exact "
        "`scheduled_by` IS checked by the gate and this node's reason for existing "
        f"(a `live_vault` sibling the run never sees) is gone: gated {len(gated)} of "
        f"{len(unfiltered)}")
    this_node = "test_the_writer_named_for_a_cadenced_arm_is_the_note_that_honours_it"
    assert f"{here}::{this_node}" in gated, (
        f"{this_node} is not collected under the gate's selection, so the exact string "
        "it asserts is asserted by no run the gate performs")


#: Every arm of the ruled table plus the claim-audit arm as #4765 found them:
#: `(weight, cadence_days, hand_run_by_ruling)`. `scheduled_by` is deliberately not in
#: the tuple — naming a writer is the one thing this round is allowed to move, and a
#: snapshot that froze it would make the round's own diff red.
_ARM_SHAPE_AT_4765 = {
    "retrieval_nightly": (0.37, 1, False),
    "iv_metrics": (0.26, 1, False),
    "landed_outcomes": (0.18, 1, False),
    "tool_quality": (0.13, 7, False),
    "funnel_census": (0.06, 7, False),
    "gate_to_land_lag": (0.0, 1, False),
    "behaviour_exhibit": (0.0, 1, False),
    "claim_audit": (0.0, 1, False),
}


def test_only_the_census_writers_name_moved_and_the_weights_still_sum_to_one(tmp_path):
    """#4765 clause 5: no other arm's weight, cadence or flag moved, and the row still
    prints `weights_sum_declared` 1.0.

    Checked as a snapshot of all eight non-fitness arms rather than as a diff of one,
    because the clause forbids a change to any of them: an edited weight here would
    change the published composite and no other node in this file would notice, since
    the retirement arithmetic test above derives the same numbers from #4169 and #4656
    and would have to be edited alongside it. The fitness arms are excluded because
    their shapes come from `eval/fitness/manifest.yaml` and are pinned by their own
    section.
    """
    arms = {a.key: a for a in EII.INSTRUMENTS}
    arms.update({a.key: a for a in EII.claim_audit_instruments()})
    assert set(arms) == set(_ARM_SHAPE_AT_4765), (
        "the snapshot no longer covers the same arms the table declares")

    for key, want in _ARM_SHAPE_AT_4765.items():
        arm = arms[key]
        assert (arm.weight, arm.cadence_days, arm.hand_run_by_ruling) == want, (
            f"{key} changed shape in the round that was only meant to name a writer")

    row, _, _ = _row(tmp_path, GOOD_VALUES)
    assert row["weights_sum_declared"] == 1.0, (
        "the index's own honesty field: this is the number that printed 0.94 for 65 "
        "days when an arm left the table without its share moving")


# ===========================================================================--
# #4801 — the claim-audit arm's prose must state a MEASURED extraction.
#
# The arm's own commentary said two things about the world that the world had
# already stopped being: `weight_why` said extraction precision "is owed a
# hand-labelled sample", and the block above `_claim_audit_dir` said task #109's
# prompt "runs exactly one command today" so that "until it is made, the arm
# reads `missing`". Both were false at landing — vault 2341b617f added the audit
# call to that prompt 111 s after the code commit that registered the arm, and
# eight dated artifacts sit behind it. #4801 ran the labelling pass, so the prose
# is now a measurement rather than a promise, and this section is what keeps it a
# measurement: every figure below is recomputed from the shipped scorer or read
# from the vault file, never typed in as a number this test could get wrong.
# ===========================================================================--

CLAIM_AUDIT_LABELS = "claim-audit-labels-2026-12-03.jsonl"
CLAIM_AUDIT_NOTE = "claim-audit-labels-2026-12-03.md"
CLAIM_AUDIT_REFERENCE = "claim-audit-2026-11-26.jsonl"
EII_CLAIM_KINDS = ("artifact", "count", "command_success", "identifier")


def _module_source() -> str:
    """`scripts/eval_instrument_index.py` as text — the file, not this test's memory."""
    return (ROOT / "scripts" / "eval_instrument_index.py").read_text(encoding="utf-8")


def _arm_comment_block() -> str:
    """The claim-audit block of the module's own commentary, read from the shipped
    file rather than restated here: prose copied into a test rots the same way one
    copy behind the source, which is the failure this clause exists to catch.

    Sliced on the heading and walked FORWARD from it. The line before the heading is
    blank, so walking backwards yields "" — and an empty block passes every `not in`
    assert below while failing the positive one, so the slice is checked for length.
    """
    lines = _module_source().splitlines()
    at = next(i for i, line in enumerate(lines)
              if "the claim-trace audit arm" in line)
    end = at + 1
    while end < len(lines) and lines[end].lstrip().startswith("#"):
        end += 1
    block = "\n".join(lines[at:end])
    assert block.count("\n#") > 5, f"the slice is empty or truncated; it grades nothing: {block!r}"
    return block


def _vault_data_dir():
    from app import paths
    return paths.PRODUCTION_VAULT / "backlog" / "data"


def test_the_claim_audit_weight_why_reports_a_measured_extraction():
    """Clause 5's first half, and the sentence that rots quietly.

    `weight_why` is the only place a reader of the index meets this arm's limits, so
    it must (a) name the labels file the measurement lives in, (b) carry the measured
    numbers, and (c) stop saying precision "is owed a hand-labelled sample" — the
    wording that let a reader conclude the pass had never happened.

    Both figures are required, not just the good one: precision is 1.0 over the 34
    proposals the arm makes on this gold and its recall is 0.3953 (#5262 widened the
    identifier arm; before it, 11 proposals and 0.1279). Quoting only the precision would
    advertise an arm whose real limitation is what the raw recall is NOT — and #4929's
    adjudication (backlog/data/claim-audit-gold-adjudication-2026-12-06.md) is what
    settled that: the misses split 31 extractor-gap to 44 correct-rejection, so the
    pooled recall is a share of a gold that includes 44 assertions this kind does not
    propose at all. The earlier
    wording of this sentence restated 0.1279 as how much of what a run states the arm can
    see, which is the refuted reading; #4975 removed that sentence from the arm and from
    this docstring together, because leaving it in the node that guards the arm would keep
    the refuted claim on file. The only place it may still appear in this file is the
    assertion below that refuses it. This field is why the arm stays at weight 0.0.
    """
    why = EII.CLAIM_AUDIT_INSTRUMENT.weight_why
    assert "is owed a hand-labelled sample" not in why, why
    assert "backlog/data/" in why and "claim-audit-labels" in why, (
        "weight_why must name the labels file the measurement lives in: " + why)
    assert "1.0" in why and "34" in why, why
    assert "0.3953" in why, (
        "the measured recall is why the arm stays unweighted; a weight_why that quotes "
        "only the perfect precision hides it: " + why)
    # The ruling this sentence sits inside is #4263's, and the shape it protects is
    # owed a separate ruling (#4801's owed list) — no round may move it here.
    assert "#4263" in why, why
    assert EII.CLAIM_AUDIT_INSTRUMENT.weight == 0.0
    assert EII.CLAIM_AUDIT_INSTRUMENT.averageable is False, (
        "measuring precision does not make the arm averageable; #4263 ruled it "
        "reported-never-averaged and #4169's weights sum to 1.0")
    # #4975: the refuted reading of the same number must not come back. "About one
    # stated claim in eight" restated raw recall as a capability, which #4929's
    # adjudication refuted; a re-word that left the sentence out by luck would let it
    # be pasted back by the next round that read the 0.1279 alone.
    assert "one stated claim in eight" not in why, why
    assert EII.CLAIM_AUDIT_INSTRUMENT.consumer is None, (
        "reported-never-averaged is also a consumer claim: #4263 left it with no "
        "consumer, and this item's acceptance keeps it that way")


#: The adjudication note #4929 produced, cited by the arm's own wording.
CLAIM_AUDIT_ADJUDICATION = "claim-audit-gold-adjudication-2026-12-06.md"

#: The vault the labels file and the cited note live in. Resolved through
#: `app.paths.vault_root()` — the same handle `automod_vault_land` validates against, and
#: what `tests/conftest.py` points at the real vault for — rather than a literal
#: `~/obsidian`, so a run against a copied vault reads its own bytes.
from app.paths import vault_root as _vault_root  # noqa: E402

VAULT = _vault_root()


def test_the_claim_audit_weight_why_states_the_adjudicated_miss_split():
    """Clause 3: raw recall is not a capability measure, and the arm must say why.

    The figures are one arithmetic, so they are asserted as a set, and #5262 is what splits
    them into the two kinds of number. The GOLD's are fixed: adjudicating the 75 misses
    found 44 of them outside the kind's referent, which leaves 42 legitimately-extractable
    assertions and caps recall at 42/86 = 0.4884 on this gold however good an extractor
    became — widening an arm changes none of that. The MEASURED ones move with the arm: it
    now finds 34 of the 86 (0.3953), which is 34/42 = 0.8095 over the extractable subset,
    eight assertions short of its own 0.4884 ceiling. An arm carrying a raw recall without
    the split beside it is the sentence that got refuted, because a recall alone reads as
    "the extractor is weak".
    """
    why = EII.CLAIM_AUDIT_INSTRUMENT.weight_why
    assert "31" in why and "44" in why, (
        "the adjudicated split over the 75 misses is what re-numbers the recall: " + why)
    assert "0.8095" in why, why          # 34 / 42 legitimately-extractable, post-#5262
    assert "0.4884" in why, why          # 42 / 86 hard ceiling on this gold
    assert "42" in why and "75" in why, (
        "the denominators the figures are over must travel with them: " + why)
    assert "34 of the 86" in why, \
        "the recall must stay stated as tp over 86, the sums the score run prints: " + why


def test_the_claim_audit_weight_why_states_the_golds_population_coverage():
    """Clause 4: the gold is one population, verified against the gold's own bytes.

    Read from the labels file rather than asserted as prose: `population` is a field on
    every row, so "30 of 30 worker, zero user" is a count a reader can redo, and a
    weight_why that said otherwise would fail here instead of lying quietly. The three
    populations are `app.claim_trace_audit.POPULATIONS`, imported not restated.
    """
    import json as _json

    from app.claim_trace_audit import POPULATIONS

    labels = VAULT / "backlog" / "data" / CLAIM_AUDIT_LABELS
    if not labels.is_file():
        pytest.skip(f"{labels} is not on this machine's vault")
    rows = [_json.loads(line) for line in
            labels.read_text(encoding="utf-8").splitlines() if line.strip()]
    populations = [row.get("population") for row in rows]
    assert len(rows) == 30, len(rows)
    assert set(populations) == {"worker"}, \
        f"the arm's population sentence is only true while the gold is all one: {set(populations)}"
    assert POPULATIONS == ("user", "worker", "unattributed"), POPULATIONS

    why = EII.CLAIM_AUDIT_INSTRUMENT.weight_why
    assert "worker" in why and "user" in why, why
    assert "30 of 30" in why, \
        "the coverage gap has to be stated as a count, not as an adjective: " + why
    assert "zero user" in why.lower(), \
        f"the sentence must say what the pooled rate does not cover: {why}"


def test_the_claim_audit_weight_why_cites_the_adjudication_note_beside_the_labels():
    """Clause 5: the note is cited, and it is the note the figures came from.

    A citation to a file that does not exist is how a figure becomes unfalsifiable
    again, so the path is checked to resolve in the vault — same route
    `tests/test_harness_doc_claims.py` takes for a doc's artifact path. The existing
    assertions already pin the labels file; this one adds the note and refuses a
    weight_why that quotes 31/44 from nowhere.
    """
    why = EII.CLAIM_AUDIT_INSTRUMENT.weight_why
    assert CLAIM_AUDIT_ADJUDICATION in why, why
    note = VAULT / "backlog" / "data" / CLAIM_AUDIT_ADJUDICATION
    assert note.is_file(), f"weight_why cites a note that is not in the vault: {note}"
    note_text = note.read_text(encoding="utf-8")
    for figure in ("31", "44", "0.2619", "0.4884", "0.1279"):
        assert figure in note_text, \
            f"the arm quotes {figure} from {CLAIM_AUDIT_ADJUDICATION}, which does not " \
            f"carry it — the citation would be decorative"


def test_the_claim_audit_figures_are_what_the_extractor_prints_on_this_gold():
    """Clause 2, across the boundary: the arm's numbers are `score_labels`' numbers.

    `weight_why` claims precision and recall "as the score run prints them". The only
    honest check is to run the scorer over the same gold in-process and do the summing
    the printed report leaves to the reader (there is no pooled key: tp and fn are added
    across the four kinds by hand, which is exactly where a stale figure hides). This
    node therefore fails if the extractor changes under the arm, or if the arm's figures
    are restated from a note instead of measured — and it is read-only:
    `score_labels` compares proposals to labels and writes nothing.

    Which is why #5262 had to move these sums in the same diff that moved the extractor:
    an arm whose published recall is a print is only honest while somebody re-runs the
    print, and this node is what makes forgetting to re-run it a red test.
    """
    from app.claim_trace_audit import KINDS, score_labels

    labels = VAULT / "backlog" / "data" / CLAIM_AUDIT_LABELS
    if not labels.is_file():
        pytest.skip(f"{labels} is not on this machine's vault")
    per = score_labels(labels)["kinds"]
    tp = sum(per[k]["tp"] for k in KINDS)
    fp = sum(per[k]["fp"] for k in KINDS)
    fn = sum(per[k]["fn"] for k in KINDS)
    assert (tp, fp, fn) == (34, 0, 52), \
        f"the printed sums the arm quotes are 34 proposals, 0 false, 52 misses: {(tp, fp, fn)}"
    assert tp / (tp + fp) == 1.0
    assert round(tp / (tp + fn), 4) == 0.3953

    # #5262's clause 5, at the same boundary: the widening was to the identifier kind
    # alone, so the kind's own cell is what has to clear tp 20 with no false positive. A
    # pooled sum could pass on another kind carrying the change, and an identifier arm
    # that gained recall by emitting the gold's 7 non-commit hex tokens would show up
    # here as fp > 0 before it showed up anywhere else.
    ident = per["identifier"]
    assert (ident["tp"], ident["fp"], ident["fn"]) == (27, 0, 46), ident
    assert ident["tp"] >= 20 and ident["precision"] == 1.0, ident

    why = EII.CLAIM_AUDIT_INSTRUMENT.weight_why
    assert "0.3953" in why and "1.0" in why and "34" in why, (
        "the arm must state what this run prints: " + why)


def test_the_claim_audit_comment_no_longer_claims_one_command_or_a_missing_arm():
    """Clause 5's second half: the comment above the arm's store.

    It read "That task's prompt runs exactly one command today; adding
    `python -m app.claim_trace_audit` to it is a person's (or owed-check's) step…
    Until it is made, the arm reads `missing`." False at landing and still false now:
    the prompt's Step 3 IS the audit call. A comment that says a live wiring is
    pending is how an arm gets "fixed" a second time by someone who believes it.
    """
    block = _arm_comment_block()
    low = block.lower()
    assert "exactly one" not in low, block
    assert "reads `missing`" not in low and "reads missing" not in low, block
    assert "person's (or owed-check's) step" not in block, block
    # And positively: it must say the arm is scheduled and measured, with the change
    # that made it so, or the next reader re-opens the same question.
    assert "scheduled_by is a live wiring" in block or "live wiring" in block, block
    assert "2341b617f" in block, (
        "the comment must name what made it true: " + block)


@pytest.mark.live_vault
def test_the_claim_audit_prompt_step_that_the_comment_cites_really_is_the_audit():
    """The thing the corrected comment now asserts, checked against the task file.

    The comment is only true if that prompt really runs the audit as the step it
    names, so the claim is graded across the repo/vault boundary rather than by the
    comment's own wording. `live_vault`: nightly jobs rewrite that file and no round
    controls it, so the gate skips this and the board runs it.
    """
    from app import paths
    task = paths.PRODUCTION_VAULT / "autonomy" / "109-behaviour-exhibit-daily.md"
    if not task.is_file():
        pytest.skip("the production vault is not reachable from this tree")
    prompt = task.read_text(encoding="utf-8")
    # The prompt labels its steps in prose — "Step 3 (the claim audit) is one call" —
    # not with headings, so the segment runs from that sentence to Step 4.
    assert "Step 3" in prompt, "the comment cites Step 3 of that prompt"
    step = prompt.split("Step 3", 1)[1].split("Step 4", 1)[0]
    assert "python -m app.claim_trace_audit" in step, step[:600]
    assert "with nothing added to it" in step, (
        "the comment says the audit is that step's ONLY command; the prompt must keep "
        "saying so: " + step[:600])


def test_score_labels_consumes_the_shape_the_labels_file_is_written_in(tmp_path):
    """The process boundary the pass actually crosses: a labels file on disk read by
    `--score-labels` in its own interpreter.

    The committed file's rows are `<session_id, population, final_text, assertions>`,
    and `assertions` is a LIST of {kind, value} pairs — while the shipped scorer test at
    `tests/test_claim_trace_audit.py:358` writes rows carrying only `final_text` and
    `assertions`, with no `session_id` and no `population`. Two writers, two row shapes,
    one scorer, which is the seam that silently scores 0 responses, so this
    node builds the committed shape, scores it in-process, then scores the SAME bytes
    through the CLI and requires the two reports to agree.

    Self-contained on purpose. An earlier draft scored the shipped sample and asserted
    it proposed at least one assertion — a guess about the data that the pass itself
    then refuted (only 5 of 30 responses carry any proposal), so an all-zero report
    had to be provable-not-here rather than assumed.
    """
    from app import claim_trace_audit as CTA

    rows = [
        {"session_id": "labels-shape-a", "population": "worker",
         "final_text": "Wrote `app/foo.py`. 121 passed.",
         "assertions": [{"kind": "artifact", "value": "app/foo.py"},
                        {"kind": "count", "value": "tests:121"}]},
        # A labelled-empty row: the list is present and empty, so the response is
        # scored (it states nothing checkable) rather than counted as unlabelled.
        {"session_id": "labels-shape-b", "population": "user",
         "final_text": "Nothing here is checkable against a trace.",
         "assertions": []},
        # A genuinely unlabelled row: null, which must land in `unlabelled`.
        {"session_id": "labels-shape-c", "population": "worker",
         "final_text": "Committed as `0d0deef`.", "assertions": None},
        # Gold spells the command in the scorer's own `cmd:` space; a labeller who
        # writes the bare command instead scores a false positive AND a false miss.
        {"session_id": "labels-shape-d", "population": "unattributed",
         "final_text": "Ran `git diff --cached` and it succeeded.",
         "assertions": [{"kind": "command_success", "value": "cmd:git diff --cached"}]},
    ]
    path = tmp_path / CLAIM_AUDIT_LABELS
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    rep = CTA.score_labels(path)
    assert rep["labelled"] == 3 and rep["unlabelled"] == 1, rep
    kinds = rep["kinds"]
    assert kinds["artifact"] == {"tp": 1, "fp": 0, "fn": 0,
                                 "precision": 1.0, "recall": 1.0}, kinds["artifact"]
    assert kinds["count"] == {"tp": 1, "fp": 0, "fn": 0,
                              "precision": 1.0, "recall": 1.0}, kinds["count"]
    assert kinds["command_success"] == {"tp": 1, "fp": 0, "fn": 0,
                                        "precision": 1.0, "recall": 1.0}, kinds["command_success"]
    assert kinds["identifier"] == {"tp": 0, "fp": 0, "fn": 0, "precision": None,
                                   "recall": None}, kinds["identifier"]
    assert rep["enough"] is False, "three labelled responses are below MIN_LABELLED"

    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    proc = subprocess.run([sys.executable, "-m", "app.claim_trace_audit",
                           "--score-labels", str(path)],
                          cwd=str(ROOT), env=env, capture_output=True, text=True,
                          timeout=180)
    assert proc.returncode == 0, proc.stderr[-1500:]
    cli = json.loads(proc.stdout[proc.stdout.index("{"):])
    assert cli == json.loads(json.dumps(rep)), (
        "the CLI and the in-process scorer disagree over the same bytes — the file "
        "shape is read twice, so one reader drifting is what this catches")


@pytest.mark.live_vault
def test_the_committed_labels_file_scores_thirty_labelled_and_enough(tmp_path):
    """Clause 1, run as the clause states it: the committed labels file through
    `--score-labels`, printing labelled >= 30, unlabelled 0 and enough true.

    The row shape is re-checked here rather than trusted, because `enough` is the
    report's own claim about how many rows are labelled, and a file whose rows lost
    the `assertions` key would print a number for the wrong thing.
    """

    labels = _vault_data_dir() / CLAIM_AUDIT_LABELS
    if not labels.is_file():
        pytest.skip("the labels pass has not landed on this box's vault")
    rows = [json.loads(l) for l in labels.read_text(encoding="utf-8").splitlines() if l]
    assert len(rows) >= 30, len(rows)
    for r in rows:
        assert isinstance(r["assertions"], list) and r["assertions"] is not None, r["session_id"]
        for a in r["assertions"]:
            assert set(a) >= {"kind", "value"}, a
            assert a["kind"] in EII_CLAIM_KINDS, a

    # The file is read by a SEPARATE interpreter, cwd the repo, exactly as the clause
    # spells the command — a tmp_path copy so a future writer cannot touch the vault.
    probe = tmp_path / CLAIM_AUDIT_LABELS
    probe.write_text(labels.read_text(encoding="utf-8"), encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    proc = subprocess.run([sys.executable, "-m", "app.claim_trace_audit",
                           "--score-labels", str(probe)],
                          cwd=str(ROOT), env=env, capture_output=True, text=True,
                          timeout=180)
    assert proc.returncode == 0, proc.stderr[-1500:]
    rep = json.loads(proc.stdout[proc.stdout.index("{"):])
    assert rep["labelled"] >= 30, rep["labelled"]
    assert rep["labelled"] == len(rows), (rep["labelled"], len(rows))
    assert rep["unlabelled"] == 0, rep["unlabelled"]
    assert rep["enough"] is True, rep


@pytest.mark.live_vault
def test_the_published_note_states_every_kind_and_settles_the_named_fp():
    """Clauses 2 and 3 together: the published note's per-kind lines, its neighbour
    row, the pooled figures, and the written ruling on the named example.

    The note is a DATED record of the 2026-12-03 pass, so its expected numbers are tied to
    the gold it scored — the labels file, which cannot move — and not to the extractor,
    which can and did: #5262 widened the identifier arm eight days later, and a node that
    re-scored the gold on every run would have made that round rewrite a published
    measurement to stay green. What stays pinned is everything the note can be wrong about
    on its own: each row's internal arithmetic, each row's `n` against the count of that
    kind in the labels file, the pooled row against the four kind rows, and the pooled
    figures against the #4929 adjudication's independent re-quote of them. The LIVE
    extractor's figures are pinned over the same labels by
    `test_the_claim_audit_figures_are_what_the_extractor_prints_on_this_gold`, which is not
    `live_vault` and runs in the gate.
    """
    data = _vault_data_dir()
    labels, note = data / CLAIM_AUDIT_LABELS, data / CLAIM_AUDIT_NOTE
    if not note.is_file():
        pytest.skip("the labels pass has not landed on this box's vault")
    text = note.read_text(encoding="utf-8")
    gold_rows = [json.loads(ln) for ln in
                 labels.read_text(encoding="utf-8").splitlines() if ln.strip()]
    stated = [a["kind"] for r in gold_rows for a in r["assertions"]]

    table = {}
    for kind in EII_CLAIM_KINDS:
        line = next((ln for ln in text.splitlines()
                     if ln.strip().startswith(f"| {kind}")), None)
        assert line is not None, f"the note has no line for {kind}"
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        precision, recall = cells[1], cells[2]
        n, proposed, tp, fp, fn = (int(c) for c in cells[3:8])
        # Both rates are stated as k/n so a reader can recompute them, and the row's `n`
        # is the gold's own count for that kind — the note stays tied to its sample.
        assert f"({tp}/{n})" in recall, (kind, recall)
        assert (tp + fn, tp + fp) == (n, proposed), (kind, cells)
        assert n == stated.count(kind), (kind, n, stated.count(kind))
        if tp + fp == 0:
            assert precision.startswith("`null — no") and "in the sample" in precision, precision
        else:
            assert precision.lstrip("*").startswith(f"{tp / (tp + fp):.1f}"), (kind, precision)
            assert f"({tp}/{tp + fp})" in precision, (kind, precision)
        table[kind] = dict(n=n, proposed=proposed, tp=tp, fp=fp, fn=fn)

    assert CLAIM_AUDIT_REFERENCE in text, "the note must name the row it sits beside"
    assert "0.0308" in text, "and the rate in that row it quotes"
    # Clause 2's conditional: withhold the pooled rate iff some kind is below 0.8.
    # The pass measured none, so the pooled precision must APPEAR and must appear as a
    # published figure — the note's first draft withheld a rate that did not need it.
    pooled_line = next(ln for ln in text.splitlines()
                       if ln.strip().startswith("| **pooled**"))
    pc = [c.strip() for c in pooled_line.strip().strip("|").split("|")]
    pooled_row = dict(zip(("n", "proposed", "tp", "fp", "fn"), (int(c) for c in pc[3:8])))
    for field in ("n", "proposed", "tp", "fp", "fn"):
        assert pooled_row[field] == sum(table[k][field] for k in EII_CLAIM_KINDS), field
    pooled_p, pooled_proposed = pooled_row["tp"], pooled_row["proposed"]
    pooled_n, pooled_fn = pooled_row["n"], pooled_row["fn"]
    # The #4929 adjudication re-quotes this pooled figure verbatim; two dated vault
    # artifacts agreeing is the check that neither was quietly edited afterwards.
    adj = (data / CLAIM_AUDIT_ADJUDICATION).read_text(encoding="utf-8")
    assert f"{pooled_p}/{pooled_n} = {pooled_p / pooled_n:.4f}" in adj, (pooled_row, adj[:200])
    below = [k for k in EII_CLAIM_KINDS
             if table[k]["tp"] + table[k]["fp"]
             and table[k]["tp"] / (table[k]["tp"] + table[k]["fp"]) < 0.8]
    if below:
        assert "withheld" in text.lower(), f"these kinds are below 0.8: {below}"
    else:
        assert f"({pooled_p}/{pooled_proposed})" in text, \
            "the pooled precision the note publishes"
        assert f"{pooled_p / pooled_proposed:.1f}" in text, text[:600]
        assert f"{pooled_p / pooled_n:.4f}" in text, (
            "and the recall beside it — tp of 86 stated is the finding")

    # Clause 3: the suspected false positive, ruled in writing inside its own section,
    # with the sentence from that response it turns on. Scoped to the section so a pass
    # means session + verdict + sentence TOGETHER, not three facts anywhere in a file.
    assert "20261122_054728_review_c051" in text
    sec = text.split("## Settling the suspected false positive", 1)
    assert len(sec) == 2, "the note has no section settling the named example"
    fp = sec[1].split("\n## ", 1)[0]
    assert "FALSE POSITIVE" in fp.upper(), fp[:300]
    assert "notes-2026-10-04-vllm.md" in fp, fp[:300]
    assert any("The node runs the shipped CLI" in ln for ln in fp.splitlines()), (
        "the ruling must quote the sentence from that response it turns on")
    # And the inventory the pass publishes as its fix list, itemised per miss.
    n_miss, n_gold = pooled_fn, pooled_n
    assert f"{n_miss} of {n_gold}" in text, (n_miss, n_gold)
    inv = text.split("## The assertion inventory", 1)
    assert len(inv) == 2, "the note publishes no inventory"
    assert sum(1 for ln in inv[1].splitlines() if ln.startswith("- `")) >= n_miss, (
        "the inventory must itemise one line per miss, not just count them")


@pytest.mark.live_vault
def test_the_reference_row_is_copied_where_the_prune_cannot_reach_it():
    """Clause 4: the artifact the numbers are published beside survives its own store.

    `app/claim_trace_audit.py` prunes its directory on every write
    (`RETENTION_DAYS = 30` at `:95`, `prune_store` called at `:904`), so the 2026-11-26
    row in `CLAIM_AUDIT_DIR` is deleted around 2026-12-26 and a published note would
    be quoting a file that no longer exists. The copy in the vault is what the note
    actually cites, so its figures are pinned here against the note that quotes them.
    """
    from app import claim_trace_audit as CTA

    assert CTA.RETENTION_DAYS == 30, CTA.RETENTION_DAYS
    ref = _vault_data_dir() / CLAIM_AUDIT_REFERENCE
    if not ref.is_file():
        pytest.skip("the labels pass has not landed on this box's vault")
    rows = [json.loads(l) for l in ref.read_text(encoding="utf-8").splitlines() if l]
    by_kind = {r["kind"]: r for r in rows}
    assert set(by_kind) == set(EII_CLAIM_KINDS), sorted(by_kind)
    for r in rows:
        assert r["date"] == "2026-11-26", r["date"]
        assert r["item"] == "#4263", r["item"]
    # The four figures the note republishes, checked against the row rather than prose.
    want = {"artifact": (65, 2, 0.0308), "count": (2906, 1, 0.0003),
            "command_success": (88, 2, 0.0227), "identifier": (562, 1, 0.0018)}
    for kind, (n, k, rate) in want.items():
        c = by_kind[kind]["contradicted"]
        assert (c["n"], c["k"], c["rate"]) == (n, k, rate), (kind, c)
    note = (_vault_data_dir() / CLAIM_AUDIT_NOTE).read_text(encoding="utf-8")
    for kind, (n, k, rate) in want.items():
        assert f"| {kind} | {n} | {k} | {rate} |" in note, (kind, rate)
    # The settled false positive is one of this row's two artifact examples, which is
    # why the note reads that kind's k as a bound rather than a count.
    ex = [e["session_id"] for e in by_kind["artifact"]["examples_contradicted"]]
    assert "20261122_054728_review_c051" in ex, ex



# ---------------------------------------------------------------------------
# #4828: the tool_quality arm's scheduled writer, and the publish its first row
# enables. The arm declared `cadence_days=7` with `scheduled_by=None` while its
# store had never existed on this machine — `ls -d ~/lloyd-data/eval/tool-quality`
# returned "No such file or directory" when #4828's triage measured it on
# 2026-12-03 — so the published row carried
# `totals.excluded[0] = {key: tool_quality, status: missing, weight: 0.13}` and
# named it first in `dead_or_stale`: 0.13 of the declared weight renormalised
# away every day, the same instrument of #4238's finding one arm over.


def _tool_quality_note() -> Path:
    """The writer note's path in the PRODUCTION vault, its id discovered by glob.

    Globbed and not typed because the filename prefix is the task id the scheduler
    indexes on: a round that retired and re-filed the task would otherwise find this
    node's pinned path rewritten to match the change, which is the direction a guard
    must never move."""
    from app import paths

    matches = sorted(paths.PRODUCTION_VAULT.glob("autonomy/*-tool-quality-weekly.md"))
    assert len(matches) == 1, (
        "expected exactly one *-tool-quality-weekly.md task file, found "
        f"{[str(m) for m in matches]} — the arm's scheduled_by names one note")
    return matches[0]


@pytest.mark.live_vault
def test_the_tool_quality_arm_names_the_weekly_writer_and_keeps_cadence_and_weight():
    """#4828 clause 4: the arm points at the note, and the two numbers did not move.

    Read through the module's own tuple and the real loader's YAML parse of the real
    note, so the claim is about what `publish` will resolve, not about a string.

    Three halves, one per thing the item forbids changing:

    * `scheduled_by` is that note's own vault-relative path, and the note's
      `frequency: weekly` matches it — `FREQUENCY_INTERVALS["weekly"]` is 604800 s,
      exactly `cadence_days=7`, so the scheduler's period and the arm's staleness
      bound stay one number held in two places (#4765 established that pairing one
      arm over).
    * `cadence_days` is still 7 and `weight` still 0.13. The point of scheduling the
      arm is that its 0.13 stops being renormalised away, not that it is repriced, and
      the sum over every arm is still exactly 1.0.
    * `hand_run_by_ruling` stays False: an arm with a writer may not also be listed as
      hand-run-only, which is the field the allow list in
      `test_an_arm_with_a_declared_cadence_names_a_writer_or_sits_in_the_allow_list`
      leans on.
    """
    import yaml
    from app.autonomy import FREQUENCY_INTERVALS

    arm = _instr("tool_quality")
    note = _tool_quality_note()
    assert arm.scheduled_by == f"autonomy/{note.name}", (
        f"the arm names {arm.scheduled_by!r}, not the note {note.name} that writes "
        "its store")

    fm = yaml.safe_load(
        note.read_text(encoding="utf-8").split("\n---\n", 1)[0][len("---\n"):])
    assert fm["frequency"] == "weekly", fm["frequency"]
    assert FREQUENCY_INTERVALS["weekly"] == arm.cadence_days * 86400, (
        f"`frequency: weekly` is {FREQUENCY_INTERVALS['weekly']} s but the arm's "
        f"cadence_days is {arm.cadence_days} — the two drift apart and the arm goes "
        "stale or never does")

    assert arm.cadence_days == 7, arm.cadence_days
    assert arm.weight == pytest.approx(0.13), arm.weight
    assert arm.hand_run_by_ruling is False, arm.hand_run_by_ruling
    assert sum(a.weight for a in EII.all_instruments()) == pytest.approx(1.0)


def test_one_dated_tool_quality_row_publishes_the_arm_measured_and_clears_both_lists(tmp_path):
    """#4828 clause 5: ONE row in the writer's shape is enough to reach `measured`.

    The row is seeded with the numbers the 2026-12-03 sweep actually printed —
    `corpus_rates.empty` = `86 / 63301` over 2,532 transcripts and 63,301 non-error
    tool calls — rather than a rounder number, because what is under test is that the
    arm's declared `value_path` resolves against the writer's real output shape:
    `_parse_value` splits that `"a / b"` string on the slash, and a fixture written as
    a float would pass a node whose target the reader could not actually parse.

    Every other arm is overridden to a path under this test's tmp_path that is never
    created, so it publishes `missing`: that makes `tool_quality`'s absence from both
    lists a fact about this arm alone. `weights_sum_declared` is the invariant the tree
    already held (the triage measured 1.0 in the live row), re-asserted here to prove
    scheduling did not reprice the panel — not as new work.
    """
    from datetime import timedelta

    art = tmp_path / "tool-quality"
    art.mkdir()
    day = (NOW - timedelta(days=1)).date().isoformat()
    (art / f"{day}.json").write_text(json.dumps({
        "schema": 1,
        "date": day,
        "window": {"days": 7, "since": (NOW - timedelta(days=8)).date().isoformat()},
        "corpus": {"files_scanned": 2532, "files_unreadable": 0, "total_calls": 63301,
                   "total_empty": 86, "total_degenerate_args": 0,
                   "total_with_pipe": 28108, "total_masked_pipeline": 2128},
        "corpus_rates": {"empty": "86 / 63301", "degenerate_args": "0 / 63301",
                         "masked_pipeline": "2128 / 28108"},
        "self_check": {"ok": True, "errors": []},
        "tools": {}, "tools_without_success_calls": [],
    }), encoding="utf-8")

    arms = EII.all_instruments()
    roots = {a.key: (art if a.key == "tool_quality"
                     else tmp_path / f"absent-{a.key}.json") for a in arms}
    row = EII.build_row(arms, now=NOW, root_overrides=roots,
                        out_dir=None, code_root=tmp_path / "code")

    assert _component(row, "tool_quality")["status"] == "measured", (
        [c for c in row["components"] if c["key"] == "tool_quality"])
    assert _component(row, "tool_quality")["value"] == pytest.approx(86 / 63301, abs=1e-5)
    assert "tool_quality" not in [e["key"] for e in row["totals"]["excluded"]], (
        row["totals"]["excluded"])
    assert "tool_quality" not in [d["key"] for d in row["dead_or_stale"]], (
        row["dead_or_stale"])
    # `weights_sum_declared` is a top-level row key — the sum over every declared
    # arm, whether or not it was readable this run — and the tree already published
    # 1.0 before this round (#4828's triage measured it beside `scored: 3` and
    # `renormalised_weight_sum: 0.81`). Asserted here so the change is proven not to
    # have repriced the panel, not as new work.
    assert row["weights_sum_declared"] == pytest.approx(1.0), row
    # Every other arm is absent in this synthetic tree, so exactly one arm is readable
    # and `totals_of` withholds the composite: `MIN_SCORED_COMPONENTS` is 2, the floor
    # #4238 left behind when one arm at 0.05 carried a `scored: 1 of 14` row to a
    # "flat" headline. The row here therefore publishes `scored: 1` and no total —
    # which is also the honest shape of what this round changed: the arm became
    # readable, and on the live tree, where three arms were measured on 2026-12-03,
    # that becomes `scored: 4`.
    assert row["totals"]["scored"] == 1, row["totals"]
    assert row["totals"]["scored"] < EII.MIN_SCORED_COMPONENTS, (
        f"one readable arm is supposed to sit under MIN_SCORED_COMPONENTS="
        f"{EII.MIN_SCORED_COMPONENTS}, or this row is no longer the below-floor case")
    assert row["totals"]["renormalised_weight_sum"] is None, (
        f"one readable arm is under MIN_SCORED_COMPONENTS="
        f"{EII.MIN_SCORED_COMPONENTS}, so publishing a total here would be the "
        "#4238 failure that floor exists to stop")
    assert row["totals"]["of"] == len(arms), row["totals"]


# ── #5000: the CLI prints which population each gold row came from ────────────

def _mixed_population_rows():
    """The same four rows as `test_score_labels_consumes_the_shape_the_labels_file_is_written_in`
    above — worker labelled, user labelled-empty, worker null, unattributed labelled.

    A copy, deliberately not a shared constant: #5000 clause 5 requires that node to pass
    UNEDITED, so its rows cannot move into a helper, and the node below asserts exact
    numbers against them, which is what keeps the two in step.
    """
    return [
        {"session_id": "labels-shape-a", "population": "worker",
         "final_text": "Wrote `app/foo.py`. 121 passed.",
         "assertions": [{"kind": "artifact", "value": "app/foo.py"},
                        {"kind": "count", "value": "tests:121"}]},
        {"session_id": "labels-shape-b", "population": "user",
         "final_text": "Nothing here is checkable against a trace.",
         "assertions": []},
        {"session_id": "labels-shape-c", "population": "worker",
         "final_text": "Committed as `0d0deef`.", "assertions": None},
        {"session_id": "labels-shape-d", "population": "unattributed",
         "final_text": "Ran `git diff --cached` and it succeeded.",
         "assertions": [{"kind": "command_success", "value": "cmd:git diff --cached"}]},
    ]


def test_the_scored_report_splits_a_mixed_gold_by_population_through_the_cli(tmp_path):
    """Clauses 3 and 4, across the boundary this scorer is actually called through: the
    printed report says which population each row came from, and the CLI's JSON is still
    byte-for-byte the in-process report.

    The published arm figure rests on a gold that is 30 of 30 rows `population: worker`,
    and `scripts/eval_instrument_index.py` states "pooled rate carries zero user-row
    coverage" as a property of the arm. That is a property of ONE file, not of the
    sampler: the behaviour-exhibit sweep captions its windows `turns user … / worker … /
    unattributed …`, so any re-score over a window that also held user turns would print a
    number shaped exactly like 0.1279 with nothing in the report saying so. Four rows
    spanning all three populations is the smallest gold where "mixed" is visible at all.

    The null row's own half (clause 4): it adds 1 to top-level `unlabelled` and 1 to its
    population's `unlabelled`, and 0 to every population's tp/fp/fn — so the file WITHOUT
    it must differ in exactly those two counters and in nothing else. A null that
    leaked into a cell's counts would show up as a tp/fp/fn difference here.
    """
    from app import claim_trace_audit as CTA

    rows = _mixed_population_rows()
    path = tmp_path / CLAIM_AUDIT_LABELS
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    rep = CTA.score_labels(path)

    zero = {"tp": 0, "fp": 0, "fn": 0}
    expected = {
        "worker": {"labelled": 1, "unlabelled": 1,
                   "kinds": {"artifact": {"tp": 1, "fp": 0, "fn": 0},
                             "count": {"tp": 1, "fp": 0, "fn": 0},
                             "command_success": zero, "identifier": zero}},
        "user": {"labelled": 1, "unlabelled": 0,
                 "kinds": {"artifact": zero, "count": zero,
                           "command_success": zero, "identifier": zero}},
        "unattributed": {"labelled": 1, "unlabelled": 0,
                         "kinds": {"artifact": zero, "count": zero,
                                   "command_success": {"tp": 1, "fp": 0, "fn": 0},
                                   "identifier": zero}},
    }
    assert rep["by_population"] == expected, rep["by_population"]
    assert rep["labelled"] == 3 and rep["unlabelled"] == 1, rep

    # Clause 4 as a differential: drop the null row and only the two unlabelled counters
    # may move; every tp/fp/fn in every cell has to be identical.
    without_null = tmp_path / "without-null.jsonl"
    without_null.write_text(
        "".join(json.dumps(r) + "\n" for r in rows if r["session_id"] != "labels-shape-c"),
        encoding="utf-8")
    rep2 = CTA.score_labels(without_null)
    assert rep2["labelled"] == rep["labelled"], rep2
    assert (rep["unlabelled"], rep2["unlabelled"]) == (1, 0), rep2
    assert rep["by_population"]["worker"]["labelled"] == \
        rep2["by_population"]["worker"]["labelled"]
    assert (rep["by_population"]["worker"]["unlabelled"],
            rep2["by_population"]["worker"]["unlabelled"]) == (1, 0), rep2
    for pop in CTA.POPULATIONS:
        assert rep["by_population"][pop]["kinds"] == \
            rep2["by_population"][pop]["kinds"], pop

    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    proc = subprocess.run([sys.executable, "-m", "app.claim_trace_audit",
                           "--score-labels", str(path)],
                          cwd=str(ROOT), env=env, capture_output=True, text=True,
                          timeout=180)
    assert proc.returncode == 0, proc.stderr[-1500:]
    cli = json.loads(proc.stdout[proc.stdout.index("{"):])
    assert cli == json.loads(json.dumps(rep)), (
        "by_population has to be IN the returned dict: the CLI dumps the report as it "
        "is, so a split printed only on stdout would not survive this equality")
    assert cli["by_population"] == expected, cli["by_population"]
