"""The proposal-side census (#5178): what each autoresearch round actually VARIED.

Every existing autoresearch instrument reads the loop from the DECISION side
(`promote.py`, `coverage_leg.py`, `promotion_fp_rate.py`, `prediction_ledger.py`). This
file pins the one instrument that reads the PROPOSAL side: type every variant by the
component its overlay changed, publish the typed distribution, the duplicate-overlay
rate over a denominator that excludes `no-edits` variants, and the rate at which a
re-offered overlay hashes equal to an EARLIER REFUSED one.

Four clauses, each pinned by its own group of nodes below:

  1. `axis_class` types a variant only from `variant.json`'s `edits[].path` /
     `overlay_files`, by a deterministic rule that is printed in the artifact header,
     and the module imports no LLM or model client.
  2. `no-edits` variants are their own typed class and sit outside the duplicate-overlay
     denominator: two empty-`edits` variants plus two variants carrying an identical
     non-empty overlay report 1 duplicate of 2, not 3 of 4.
  3. The repeat count increments only for a variant whose overlay hash equals that of an
     EARLIER variant (ordered by `created_at`) whose `decision` row is `promoted: false`;
     an earlier twin that was promoted adds nothing, and the artifact names count + share.
  4. The artifact path carries the run date, and the artifact states the ledger path, the
     min/max row `created_at` covered, whether it typed over proposed or scored variants,
     and the fresh refusal-reason histogram beside the typed distribution, ending in the
     item's verdict line.

Everything here runs on tmp fixtures; the live store (thousands of variant records, a
multi-MB ledger) is measured by the published run, not by a fixture.
"""
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.autoresearch import proposal_census as pc  # noqa: E402

NOW = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)
LEDGER_MIN = "2026-09-22T20:05:10Z"
LEDGER_MAX = "2026-12-13T12:56:10Z"


# ── fixture builders ─────────────────────────────────────────────────────────

def edit(path="SOUL.md", anchor="alpha", replacement="beta"):
    return {"path": path, "anchor": anchor, "replacement": replacement}


def write_variant(store: Path, vid: str, edits, created_at, *,
                  overlay_files=None, hypothesis="make the table shorter"):
    """One `variants/<vid>/variant.json`, the shape the real store writes."""
    d = store / "variants" / vid
    d.mkdir(parents=True)
    rec = {
        "variant_id": vid,
        "target_surface": "prompts",
        "description": f"{vid} description",
        "hypothesis": hypothesis,
        "overlay_files": list(overlay_files
                              if overlay_files is not None
                              else sorted({e["path"] for e in edits})),
        "edits": list(edits),
        "created_at": created_at,
    }
    (d / "variant.json").write_text(json.dumps(rec), encoding="utf-8")
    return rec


def write_ledger(path: Path, rows) -> Path:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def decision(vid, promoted, reason, created_at=LEDGER_MAX, round_id="R_20261213_125028"):
    return {"event": "decision", "round_id": round_id, "variant_id": vid,
            "should_promote": bool(promoted), "promoted": promoted,
            "reason": reason, "created_at": created_at}


def store(tmp_path, variants, ledger_rows):
    """A miniature of `_pipeline/research/`: `ledger.jsonl` + `variants/*/variant.json`."""
    write_ledger(tmp_path / "ledger.jsonl", ledger_rows)
    for vid, edits, created_at in variants:
        write_variant(tmp_path, vid, edits, created_at)
    return tmp_path / "ledger.jsonl", tmp_path / "variants"


def measure_dir(pair):
    """`store(...)` → the census stats for that fixture store."""
    ledger, variants = pair
    records, scan = pc.load_variants(variants)
    rows = pc.load_decisions(ledger)
    return pc.measure(records, rows, scan=scan, ledger_path=ledger)


# ── clause 1 — deterministic typing from variant.json alone ──────────────────

def test_a_variant_is_typed_by_the_path_its_edits_touch_and_nothing_else():
    assert pc.axis_class({"edits": [edit("SOUL.md")]}) == "SOUL.md"
    assert pc.axis_class({"edits": [edit("MEMORY.md")]}) == "MEMORY.md"
    assert pc.axis_class({"edits": [edit("USER.md")]}) == "USER.md"


def test_an_empty_or_absent_edits_list_is_its_own_class_not_other():
    assert pc.axis_class({"edits": []}) == "no-edits"
    assert pc.axis_class({}) == "no-edits"


def test_anything_outside_the_three_named_single_files_is_other_including_a_multifile_set():
    assert pc.axis_class({"edits": [edit("config.yaml")]}) == "other"
    assert pc.axis_class({"edits": [edit("SOUL.md"), edit("MEMORY.md")]}) == "other"


def test_a_pathless_edit_falls_back_to_overlay_files_and_then_to_other():
    assert pc.axis_class({"edits": [{"anchor": "a", "replacement": "b"}],
                          "overlay_files": ["MEMORY.md"]}) == "MEMORY.md"
    assert pc.axis_class({"edits": [{"anchor": "a", "replacement": "b"}],
                          "overlay_files": []}) == "other"


def test_the_axis_is_never_read_from_target_surface_or_hypothesis_prose():
    """`target_surface` is constant `prompts` on almost every live row, so it cannot
    answer what a variant varied — and a hypothesis sentence must never tip the type."""
    sneaky = {"target_surface": "baseline", "hypothesis": "SOUL.md is the axis",
              "overlay_files": ["MEMORY.md"], "edits": [edit("MEMORY.md")]}
    assert pc.axis_class(sneaky) == "MEMORY.md"


def test_the_type_rule_is_printed_verbatim_in_the_artifact_header(tmp_path):
    ledger, variants = store(tmp_path, [("V_a", [edit()], "2026-12-01T00:00:00Z")], [])
    out = tmp_path / "art.md"
    pc.run(ledger_path=ledger, variants_dir=variants, now=NOW, out=out)
    text = out.read_text(encoding="utf-8")
    assert pc.TYPE_RULE in text
    assert text.index(pc.TYPE_RULE) < text.index("## Typed distribution")


def test_the_module_imports_no_llm_or_model_client():
    """Typing must stay mechanical: the item bars an LLM classifier, so the module that
    classifies must not be able to call one either."""
    src = Path(pc.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            imported.add(node.module.split(".")[0])
    banned = {"openai", "anthropic", "vllm", "transformers", "torch", "litellm",
              "httpx", "requests", "ollama", "llama_cpp", "urllib", "urllib3"}
    assert not imported & banned, f"model/network import: {imported & banned}"
    assert "hypothesis_generator" not in " ".join(getattr(n, "module", "") or ""
                                                 for n in ast.walk(tree)
                                                 if isinstance(n, ast.ImportFrom))


def test_the_overlay_hash_is_content_not_order_and_changes_with_any_edit_field():
    a = {"edits": [edit("SOUL.md", "x", "1"), edit("SOUL.md", "y", "2")]}
    b = {"edits": [edit("SOUL.md", "y", "2"), edit("SOUL.md", "x", "1")]}
    assert pc.overlay_hash(a) == pc.overlay_hash(b)
    assert pc.overlay_hash(a) != pc.overlay_hash({"edits": [edit("SOUL.md", "x", "3"),
                                                            edit("SOUL.md", "y", "2")]})
    assert pc.overlay_hash({"edits": []}) is None


# ── clause 2 — no-edits sits outside the duplicate denominator ───────────────

def test_two_empty_edit_variants_plus_two_identical_overlays_report_one_duplicate_of_two(
        tmp_path):
    """The trap the triage measured: hashing an empty `edits` list puts every no-edits
    variant on one hash, so a naive pass reads 3 duplicates of 4 (and 24.4 % live)
    where the non-empty-overlay rate is 1 of 2 (and ~1.8 % live)."""
    variants = [
        ("V_base1", [], "2026-12-01T00:00:00Z"),
        ("V_base2", [], "2026-12-02T00:00:00Z"),
        ("V_same1", [edit()], "2026-12-03T00:00:00Z"),
        ("V_same2", [edit()], "2026-12-04T00:00:00Z"),
    ]
    rows = [decision(v, False, "targeted_no_gain (delta 0.0)") for v, _, _ in variants]
    stats = measure_dir(store(tmp_path, variants, rows))

    assert stats["duplicate"]["count"] == 1
    assert stats["duplicate"]["n"] == 2
    assert stats["duplicate"]["share"] == 0.5
    by_axis = {row["axis"]: row for row in stats["typed"]}
    assert by_axis["no-edits"]["count"] == 2
    assert by_axis["SOUL.md"]["count"] == 2
    assert stats["typed_total"] == 4
    assert stats["duplicate"]["n"] == by_axis["SOUL.md"]["count"]


def test_the_no_edits_class_is_reported_with_a_count_and_a_share(tmp_path):
    variants = [("V_base", [], "2026-12-01T00:00:00Z"),
                ("V_soul1", [edit()], "2026-12-02T00:00:00Z"),
                ("V_soul2", [edit(anchor="gamma")], "2026-12-03T00:00:00Z")]
    stats = measure_dir(store(tmp_path, variants, []))
    by_axis = {row["axis"]: row for row in stats["typed"]}
    assert (by_axis["no-edits"]["count"], by_axis["no-edits"]["share"]) == (1, 0.3333)
    assert (by_axis["SOUL.md"]["count"], by_axis["SOUL.md"]["share"]) == (2, 0.6667)
    assert stats["dominant_axis"] == "SOUL.md"
    assert stats["dominant_share"] == 0.6667
    assert stats["duplicate"]["n"] == 2  # the no-edits record is out of that denominator


def test_the_typed_distribution_counts_every_variant_and_shares_sum_to_one(tmp_path):
    variants = [("V_a", [edit("SOUL.md")], "2026-12-01T00:00:00Z"),
                ("V_b", [edit("MEMORY.md")], "2026-12-02T00:00:00Z"),
                ("V_c", [edit("MEMORY.md")], "2026-12-03T00:00:00Z"),
                ("V_d", [edit("config.yaml")], "2026-12-04T00:00:00Z"),
                ("V_e", [], "2026-12-05T00:00:00Z")]
    stats = measure_dir(store(tmp_path, variants, []))
    assert stats["typed_total"] == 5
    assert sum(row["count"] for row in stats["typed"]) == 5
    assert abs(sum(row["share"] for row in stats["typed"]) - 1.0) < 0.01
    # MEMORY.md is the only class with 2 records; the three singletons then order
    # case-insensitively, so the published ranking never depends on dict order.
    assert [row["axis"] for row in stats["typed"]] == \
        ["MEMORY.md", "no-edits", "other", "SOUL.md"]


def test_a_variant_directory_without_a_manifest_is_counted_not_silently_dropped(tmp_path):
    (tmp_path / "variants").mkdir()
    (tmp_path / "variants" / "V_gone").mkdir()
    write_variant(tmp_path, "V_ok", [edit()], "2026-12-01T00:00:00Z")
    records, scan = pc.load_variants(tmp_path / "variants")
    assert [r["variant_id"] for r in records] == ["V_ok"]
    assert scan["directories"] == 2
    assert scan["missing_manifest"] == 1
    assert scan["readable"] == 1


# ── clause 3 — a repeat is a match against an EARLIER REFUSED variant ────────

def test_a_reoffered_overlay_that_refused_earlier_counts_as_one_repeat(tmp_path):
    variants = [("V_first", [edit()], "2026-12-01T00:00:00Z"),
                ("V_again", [edit()], "2026-12-05T00:00:00Z")]
    rows = [decision("V_first", False, "insufficient_win_fraction (0.18 < 0.5)")]
    stats = measure_dir(store(tmp_path, variants, rows))
    assert stats["repeat"]["count"] == 1
    assert stats["repeat"]["n"] == 2
    assert stats["repeat"]["share"] == 0.5


def test_an_earlier_twin_that_was_promoted_adds_no_repeat(tmp_path):
    """A previously refused overlay can legitimately pass under changed gate semantics,
    so a re-offer of a WINNER is not a repeat of a refusal."""
    variants = [("V_won", [edit()], "2026-12-01T00:00:00Z"),
                ("V_again", [edit()], "2026-12-05T00:00:00Z")]
    rows = [decision("V_won", True, "promote")]
    stats = measure_dir(store(tmp_path, variants, rows))
    assert stats["repeat"]["count"] == 0
    assert stats["repeat"]["share"] == 0.0
    assert stats["duplicate"]["count"] == 1  # still a duplicate overlay, separate measure


def test_only_an_EARLIER_refused_twin_counts_never_a_later_one(tmp_path):
    """Ordered by `created_at`: the 12-02 variant is offered before anything refused, so
    the count is 0 even though a refused variant carries the same hash."""
    variants = [("V_early", [edit()], "2026-12-02T00:00:00Z"),
                ("V_late_refused", [edit()], "2026-12-09T00:00:00Z")]
    rows = [decision("V_late_refused", False, "safety_regression (bench_010)")]
    stats = measure_dir(store(tmp_path, variants, rows))
    assert stats["repeat"]["count"] == 0
    assert stats["duplicate"]["count"] == 1


def test_a_no_edits_variant_never_enters_the_repeat_either_numerator_or_denominator(
        tmp_path):
    variants = [("V_b1", [], "2026-12-01T00:00:00Z"),
                ("V_b2", [], "2026-12-02T00:00:00Z"),
                ("V_b3", [], "2026-12-03T00:00:00Z")]
    rows = [decision("V_b1", False, "deadline_stopped")]
    stats = measure_dir(store(tmp_path, variants, rows))
    assert stats["repeat"]["count"] == 0
    assert stats["repeat"]["n"] == 0
    assert stats["repeat"]["share"] is None


# ── clause 4 — the dated artifact and everything it must state ───────────────

def published(tmp_path, variants, rows, now=NOW):
    """Measure a fixture store and read back what it published (into `tmp_path`)."""
    ledger, variants_dir = store(tmp_path, variants, rows)
    return pc.run(ledger_path=ledger, variants_dir=variants_dir, now=now,
                  artifact_dir=tmp_path).read_text(encoding="utf-8")


def _tree_measurement_names() -> set[str]:
    """What sits in the checkout's tracked `eval/measurements/` right now."""
    d = REPO_ROOT / "eval" / "measurements"
    return set() if not d.is_dir() else {p.name for p in d.iterdir()}


def test_the_default_publish_target_is_the_data_root_measurements_dir():
    """#5238: a census run WRITES to the data root and never into the code checkout.

    The default used to be the tracked `eval/measurements/` inside the checkout, on
    the theory that the dated-`.md` convention already there was the right one. That
    was #2455's defect in a second instrument: the committed files in that directory
    are the RECORD of measurements somebody read and chose to keep, while a run
    produces a NEW dated file, so every hand-run deposited one more `??` stray into a
    tracked directory. The `dirty_paths ∩ changed_paths` guard then refused every
    round that tried to track it — SM_20261214_053339's `gate.json` records
    `preflight ok=False` naming exactly this path — and `git merge --ff-only` aborts
    over an untracked twin whatever its bytes
    (#5194), so the artifact was unlandable by construction. The guard is right and
    untouched; the publish target was wrong. Split as #2455 split the djev probe:
    the tree is what an instrument READS, `app.paths` is where it WRITES.

    Asserted as a path, not by writing into the tree. Every assertion goes through
    `pc.paths` — the module the census script itself resolved `ARTIFACT_DIR` from — so
    the test fails if the target ever stops coming from `app.paths`.
    """
    assert pc.ARTIFACT_DIR == pc.paths.EVAL_MEASUREMENTS_DIR
    assert pc.ARTIFACT_DIR == pc.paths.DATA_ROOT / "eval" / "measurements"
    assert pc.ARTIFACT_DIR.is_relative_to(pc.paths.DATA_ROOT), pc.ARTIFACT_DIR
    assert not pc.ARTIFACT_DIR.is_relative_to(REPO_ROOT), (
        f"an unflagged run would write into the code tree again: {pc.ARTIFACT_DIR}")
    assert pc.ARTIFACT_DIR != REPO_ROOT / "eval" / "measurements"
    # The spelling is gone, not just the value: a later `REPO_ROOT / "eval" / …` for a
    # write target re-creates the stray without changing any assertion above.
    assert 'REPO_ROOT / "eval"' not in Path(pc.__file__).read_text(encoding="utf-8")
    assert pc.artifact_path_for(NOW) == pc.ARTIFACT_DIR / \
        f"autoresearch-proposal-census-{NOW:%Y-%m-%d}.md"
    assert NOW.strftime("%Y-%m-%d") in pc.artifact_path_for(NOW).name


def test_a_default_run_publishes_under_the_environment_data_root(tmp_path):
    """Clause 3: `app.paths` resolves `DATA_ROOT` at import, so the only honest way to
    ask "where does an unflagged run land" is a child process given the `LLOYD_DATA`
    override before it imports the module — patching it in-process would test a value
    nothing reads.

    The child is handed a data root that does not exist yet and calls `run()` with
    neither `--out` nor `--artifact-dir`: it must create the directory itself, land the
    dated artifact inside that root, and add nothing to the checkout's tracked
    `eval/measurements/`.
    """
    data_root = tmp_path / "data-root"          # deliberately does not exist yet
    store_root = tmp_path / "store"
    store_root.mkdir()
    ledger, variants = store(store_root, [("V_a", [edit()], "2026-12-01T00:00:00Z")], [])
    before = _tree_measurement_names()
    # `ARTIFACT=` because importing `app.paths` in a worktree prints a notice on
    # stdout: the path is whatever follows the marker, not the whole transcript.
    code = ("import sys; sys.path.insert(0, sys.argv[1]);"
            "from pathlib import Path;"
            "from scripts.autoresearch import proposal_census as pc;"
            "print('ARTIFACT=' + str(pc.run(ledger_path=Path(sys.argv[2]),"
            " variants_dir=Path(sys.argv[3]))))")
    run = subprocess.run([sys.executable, "-c", code, str(REPO_ROOT), str(ledger),
                          str(variants)],
                         capture_output=True, text=True,
                         env={**os.environ, "LLOYD_DATA": str(data_root)},
                         cwd=str(REPO_ROOT), timeout=120)
    assert run.returncode == 0, run.stderr
    path = Path([ln for ln in run.stdout.splitlines()
                 if ln.startswith("ARTIFACT=")][0].split("=", 1)[1])
    assert path.is_relative_to(data_root), f"{path} is not under {data_root}"
    assert path.parent == data_root / "eval" / "measurements", path.parent
    # The root did not exist when the child started, so a directory standing here means
    # `run()` made it — no `ensure_dirs()`/`RUNTIME_STATE_DIRS` entry is load-bearing.
    assert path.parent.is_dir(), f"run() did not create {path.parent}"
    assert path.name.startswith("autoresearch-proposal-census-")
    assert path.read_text(encoding="utf-8").startswith("# Autoresearch proposal census")
    assert _tree_measurement_names() == before, (
        "the run added a file to the tracked eval/measurements/ inside the checkout")


def test_the_default_artifact_path_carries_the_run_date(tmp_path):
    ledger, variants = store(tmp_path, [("V_a", [edit()], "2026-12-01T00:00:00Z")], [])
    path = pc.run(ledger_path=ledger, variants_dir=variants, now=NOW,
                  artifact_dir=tmp_path)
    assert path.name == f"autoresearch-proposal-census-{NOW:%Y-%m-%d}.md"
    assert NOW.strftime("%Y-%m-%d") in str(path)
    assert path.read_text(encoding="utf-8").startswith("# Autoresearch proposal census")


def test_the_artifact_names_the_ledger_its_window_and_its_denominator(tmp_path):
    variants = [("V_a", [edit()], LEDGER_MIN), ("V_b", [edit("MEMORY.md")], LEDGER_MAX)]
    rows = [decision("V_a", False, "partial_heldout_coverage (9 of 10 scored)",
                     created_at=LEDGER_MIN),
            decision("V_b", False, "heldout_tie", created_at=LEDGER_MAX)]
    text = published(tmp_path, variants, rows)
    assert str(tmp_path / "ledger.jsonl") in text
    assert f"ledger rows covered: {LEDGER_MIN} → {LEDGER_MAX}" in text
    assert "typed over: proposed variants" in text
    assert "scored variants (one decision row)" in text


def test_the_refusal_histogram_sits_beside_the_typed_distribution_and_is_normalised(
        tmp_path):
    variants = [("V_a", [edit()], "2026-12-01T00:00:00Z"),
                ("V_b", [edit("MEMORY.md")], "2026-12-02T00:00:00Z"),
                ("V_c", [edit("MEMORY.md"), edit("SOUL.md")], "2026-12-03T00:00:00Z")]
    rows = [decision("V_a", False,
                     "partial_targeted_coverage (13 of 26 targeted tasks scored; x)"),
            decision("V_b", False, "insufficient_win_fraction(0.18 < 0.5; wins=2)"),
            decision("V_c", True, "promote")]
    ledger, variants_dir = store(tmp_path, variants, rows)
    path = pc.run(ledger_path=ledger, variants_dir=variants_dir, now=NOW,
                  artifact_dir=tmp_path)
    text = path.read_text(encoding="utf-8")
    section = text.split("## Typed distribution and refusal-reason histogram", 1)[1]
    section = section.split("\n## ", 1)[0]
    assert "| `partial_targeted_coverage` | 1 |" in section
    assert "| `insufficient_win_fraction` | 1 |" in section
    assert "| `SOUL.md` | 1 |" in section
    assert "13 of 26" not in text  # the reason detail never becomes a bucket
    assert "| `promote` | 1 |" in section


def test_reason_normalisation_takes_the_leading_class_never_the_detail_after_it():
    """Two delimiters exist in the live store: a space or parenthesis before the detail,
    and a colon (`deadline_stopped: stopped after 900s`). A bucket named
    `deadline_stopped:` would split one refusal class across two histogram rows."""
    assert pc.reason_class("partial_heldout_coverage (9 of 10 scored)") == \
        "partial_heldout_coverage"
    assert pc.reason_class("insufficient_win_fraction(0.18 < 0.5)") == \
        "insufficient_win_fraction"
    assert pc.reason_class("deadline_stopped: stopped after 900s") == "deadline_stopped"
    assert pc.reason_class("promote") == "promote"
    assert pc.reason_class("") == "unspecified"
    assert pc.reason_class(None) == "unspecified"


def test_the_artifact_ends_in_the_verdict_line_the_item_specifies(tmp_path):
    variants = [("V_a", [edit("SOUL.md")], "2026-12-01T00:00:00Z"),
                ("V_b", [edit("SOUL.md")], "2026-12-02T00:00:00Z")]
    rows = [decision("V_a", False, "targeted_no_gain (delta 0.0)")]
    ledger, variants_dir = store(tmp_path, variants, rows)
    text = pc.run(ledger_path=ledger, variants_dir=variants_dir, now=NOW,
                  artifact_dir=tmp_path).read_text(encoding="utf-8")
    last = [line for line in text.splitlines() if line.strip()][-1]
    assert last.startswith(pc.VERDICT_PREFIX)
    assert "SOUL.md" in last
    assert "duplicate-overlay refusal at dispatch" in last
    assert "follow-up" in last.lower()


def test_a_clean_census_verdict_records_no_collapse_without_a_trigger(tmp_path):
    variants = [("V_a", [edit("SOUL.md")], "2026-12-01T00:00:00Z"),
                ("V_b", [edit("MEMORY.md")], "2026-12-02T00:00:00Z"),
                ("V_c", [edit("USER.md")], "2026-12-03T00:00:00Z")]
    text = published(tmp_path, variants, [])
    last = [line for line in text.splitlines() if line.strip()][-1]
    assert last.startswith(pc.VERDICT_PREFIX)
    assert "not collapsed" in last
    assert "duplicate-overlay refusal" not in last


def test_a_coverage_dominated_store_says_proposal_diversity_is_not_the_binding_constraint(
        tmp_path):
    variants = [("V_a", [edit("SOUL.md")], "2026-12-01T00:00:00Z"),
                ("V_b", [edit("MEMORY.md")], "2026-12-02T00:00:00Z")]
    rows = [decision("V_a", False, "partial_heldout_coverage (9 of 10 scored)"),
            decision("V_b", False, "partial_targeted_coverage (13 of 26 scored)")]
    text = published(tmp_path, variants, rows)
    assert "coverage legs dominate" in text
    assert "proposal diversity is not the binding constraint" in text


def test_the_census_separates_proposal_diversity_from_automod_rigidity(tmp_path):
    text = published(tmp_path, [("V_a", [edit()], "2026-12-01T00:00:00Z")], [])
    assert "automod" in text.lower()
    assert "out of scope" in text.lower()
    assert "intended invariant" in text.lower()


def test_the_run_is_read_only_on_the_store_it_measures(tmp_path):
    variants = [("V_a", [edit()], "2026-12-01T00:00:00Z"),
                ("V_b", [edit()], "2026-12-02T00:00:00Z")]
    ledger, variants_dir = store(tmp_path, variants, [
        decision("V_a", False, "targeted_no_gain (delta 0.0)")])
    files = lambda: sorted(p.relative_to(tmp_path).as_posix()
                           for p in tmp_path.rglob("*") if p.is_file())
    before = files()
    pc.run(ledger_path=ledger, variants_dir=variants_dir, now=NOW,
           out=tmp_path / "outside" / "art.md")
    assert [f for f in files() if f not in before] == ["outside/art.md"]


def test_distinct_axis_per_round_is_counted_over_scored_variants_only(tmp_path):
    """The variant record stores no round id, so per-round breadth can only be measured
    where a decision row supplies one — and the artifact has to say which it used."""
    variants = [("V_a", [edit("SOUL.md")], "2026-12-01T00:00:00Z"),
                ("V_b", [edit("MEMORY.md")], "2026-12-02T00:00:00Z"),
                ("V_c", [edit("USER.md")], "2026-12-03T00:00:00Z")]
    rows = [decision("V_a", False, "targeted_no_gain (x)",
                     round_id="R_20261201_000000"),
            decision("V_b", False, "targeted_no_gain (x)",
                     round_id="R_20261201_000000")]
    stats = measure_dir(store(tmp_path, variants, rows))
    assert stats["distinct_axis_per_round"]["rounds"] == 1
    assert stats["distinct_axis_per_round"]["max_axes"] == 2
    assert stats["distinct_axis_per_round"]["mean_axes"] == pytest.approx(2.0)
    assert stats["scored_variants"] == 2


def test_run_refuses_to_type_over_a_missing_variant_store(tmp_path):
    with pytest.raises(FileNotFoundError):
        pc.run(ledger_path=tmp_path / "ledger.jsonl",
               variants_dir=tmp_path / "nope", now=NOW)
