"""Every quality aggregate is reported beside a gold-side ceiling and a ratio (#654).

Clause 4 of item #654. `entity_hit_rate` was a bare number: it read 0.50 on 2026-09-09
and 0.37 on 2026-09-23 over a corpus whose labels had been re-pointed in between, and
nothing in the artifact could say whether the labels or the retriever had moved. This
adds the ceiling that turns a rate into a position on a scale, and pins the four ways
such a field goes wrong:

  * it is DROPPED when unmeasured, so the next reader cannot tell "no ceiling exists
    for this metric" from "the instrument has never run" — to a tool reading this
    file, an absent key and a measured zero are the same reading, which is the failure
    the field exists to close;
  * it shadows or renames the seed-side ceiling (`anchorless_query_count`) that
    automod's armed regression already reads (#1164);
  * it changes the raw numbers it is supposed to divide, which would make every prior
    baseline incomparable with tonight's;
  * it silently inherits an artifact written by a plumbing stub, or one whose gold
    labels no longer exist.

The in-process tests build a small synthetic corpus so they run with no engine and no
live store — a gate on a worktree has neither, and a clause pinned only by tests that
skip there is not pinned. The subprocess tests are the serialisation seam (the nightly
is `run_eval.py → JSON file → automod_regression`, and a unit test on `summarize` alone
cannot show the field survives `json.dump` and lands under `summary.overall`); they need
a live engine and follow the same `LLOYD_CI` gate as `tests/test_eval_ci_reporting.py`.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_VENV = ROOT / ".venvs" / "lloyd" / "bin" / "python"
PY = _VENV if _VENV.exists() else Path(sys.executable)
SCRIPT = ROOT / "eval" / "run_eval.py"
SKILL_DIR = Path.home() / "obsidian" / "skills" / "retrieval-eval"
SKILL = SKILL_DIR / "SKILL.md"
#: This module as an object, so a node can point `SKILL_DIR`/`SKILL` at a throwaway folder
#: and still call the real vault-reading node below — the only way to pin #4192's skip arm.
_SELF = sys.modules[__name__]

sys.path.insert(0, str(ROOT))
# Imported at module level on purpose. `tests/conftest.py` points LLOYD_DATA at a
# scratch root before anything imports `app.paths`, so `BASELINES` here is the same
# scratch directory the child process writes into — the arrangement
# tests/test_eval_ci_reporting.py runs under.
from app.paths import EVAL_BASELINES_DIR as BASELINES  # noqa: E402
import eval.run_eval as ev  # noqa: E402
import eval.label_agreement_ceiling as lac  # noqa: E402
from tests.skill_folder import disk_skill_folder  # noqa: E402


def skill_folder_text(folder: Path) -> str:
    """The skill's text as `SKILL.md` plus the sibling `.md` files beside it (#4192).

    #4190 spills whole sections of `SKILL.md` into those siblings to get the body under the
    vault's size cap, so a reader of one file starts reporting the spilled keywords as
    deleted prose. The folder is read off disk, exactly as this module always read it — not
    from HEAD, which would be a second change to what a pass here means; the two
    HEAD-reading fixtures are widened in `tests/test_eval_trend_stats.py` instead.
    """
    return disk_skill_folder(folder)[1]

CI = os.environ.get("LLOYD_CI", "") == "1"
#: Said out loud at every skip because nothing on this box sets that variable: the
#: promotion pipeline's `tests` rung runs pytest with no LLOYD_CI, and
#: `grep -rn LLOYD_CI scripts/ workers/ agent-services/` is empty (measured
#: 2026-09-24), so these nodes skip in EVERY run here, not only in a gate worktree.
#: The gate report's "engine-absent condition (LLOYD_CI=1)" wording describes the
#: intent, not a job that exists. The written-JSON contract those nodes would have
#: pinned is therefore pinned hermetically by
#: `test_a_measured_ceiling_survives_the_json_round_trip_into_summary_overall`, which
#: needs no engine; what remains engine-only is the live retrieval QUALITY, and the
#: skip below names which node it stands in for.
#: What the permanence costs the promotion gate, said in the reason itself (#4711): a
#: node that skips in every run on this box can never be exercised by a round that
#: leaves this file alone, so it is a hole the baseline never reported either, and the
#: `tests` rung's predating differential has to excuse it as inherited instead of
#: naming it "newly forbidden" — which is the trap that refused five rounds at
#: d274f23c, because a refusal writes no green run and only a green run moves the
#: baseline. Pinned by `test_the_permanent_skip_reason_names_the_differential_it_defeats`.
CI_SKIP = ("retrieval eval needs a live engine and LLOYD_CI=1; nothing sets "
           "LLOYD_CI on this box (scripts/, workers/, agent-services/ all 0 hits), "
           "so this is a permanent skip here, not a transient one — it therefore "
           "permanently defeats the `tests` rung's predating differential (#4711) and "
           "must be excused there as inherited, not newly forbidden; the written-"
           "baseline contract is covered hermetically by "
           "test_a_measured_ceiling_survives_the_json_round_trip_into_summary_overall")

#: the seven metrics every run reports; each gets a normalized value and a kind
METRICS = ["entity_hit_rate", "doc_hit_rate", "entity_recall_avg",
           "doc_recall_avg", "mrr_doc", "ndcg10", "fact_entity_recall_avg"]

RAW_KEYS = ["n_queries", "entity_hit_rate", "doc_hit_rate", "entity_recall_avg",
            "doc_recall_avg", "mrr_doc", "ndcg10", "fact_entity_recall_avg",
            "anchorless_query_count", "anchorless_query_ids", "errors",
            "counterfactual_moved_rate", "counterfactual_pinned_rate"]

# ── #4603: the published strings, spelled as the artifact carries them ─────────
#
# Literals, not `ev.BELOW_VETO`/`ev.NO_CEILING`/`ev.NO_SCORE`, so a node here fails on the
# text it is pinning instead of on an `AttributeError` naming a constant the tree under test
# has not landed yet — and because a consumer of `summary.overall` reads these bytes, not
# the Python names. `test_the_veto_and_reason_constants_are_the_published_strings` is what
# ties the two spellings together.
BELOW_VETO_KEY = "below_veto"
NO_CEILING_TEXT = "no ceiling"
NO_SCORE_TEXT = "no score"


# ── the semantics, with no engine and no live store ──────────────────────────

def test_ceiling_context_names_the_absent_state():
    """`ceiling: null` arrives with the reason naming which state it is — absent,
    stub, stale labels, or an artifact that does not recompute. Every key is present
    as null: an absent key and a measured zero are the same reading to the next tool,
    which is the failure this field exists to close."""
    fields = ev._ceiling_absent_fields("no label-agreement artifact under /tmp/x")
    assert fields["ceiling"]["kind"] is None
    assert "artifact" in fields["ceiling"]["reason"]
    assert fields["label_agreement"]["entity_label_agreement"] is None
    for metric in METRICS:
        assert f"{metric}_normalized" in fields
        assert fields[f"{metric}_normalized"] is None
        assert fields[f"{metric}_ceiling_kind"] is None


def test_ceiling_context_without_an_artifact_on_disk():
    """The state the landing is in right now: the instrument exists, no labeler has
    been authorized, so no artifact is on disk. Null plus a reason, never a 0.0 and
    never a missing key."""
    fields = ev.ceiling_context(lac.load_corpus()[:2])
    assert fields["ceiling"]["kind"] is None
    assert fields["ceiling"]["reason"], "a null with no reason is a dead field"
    assert fields["label_agreement"]["labeler"] is None


def test_summarize_keeps_the_keys_when_no_ceiling_was_computed():
    """`summarize` is called by the promotion gate's baseline arm, the CI runner and
    the profile probes, none of which compute a ceiling. The keys must exist there
    too, or 'absent' is once again a missing key."""
    rec = {"id": "x", "category": "c", "latency_ms": 10, "error": None,
           "scoring": {"entity_hit": True, "doc_hit": False, "entity_recall": 1.0,
                       "doc_recall": 0.0, "rr_doc": 0.0, "ndcg10": 0.0,
                       "fact_entity_recall": None, "entities_matched": ["a"],
                       "counterfactual_moved_rate": None,
                       "counterfactual_pinned_rate": None}}
    o = ev.summarize([rec])["overall"]
    for metric in METRICS:
        assert f"{metric}_normalized" in o and o[f"{metric}_normalized"] is None
        assert f"{metric}_ceiling_kind" in o
    assert o["label_agreement"] is None and o["ceiling"] is None
    # The seed-side ceiling is untouched by any of this: it predates #654 and
    # automod's armed regression reads it (#1164).
    assert "anchorless_query_count" in o


def test_zero_ceiling_normalizes_to_null_with_a_note():
    """A ceiling of 0.0 means no answer at all could satisfy these gold labels. The
    ratio is 0/0, and a printed 0.0 would claim a scored position where there is a
    division by nothing."""
    fields = {"ceiling": {"kind": lac.CEILING_KIND, **{m: 0.0 for m in METRICS[:-1]},
                          "fact_entity_recall_avg": None}}
    for metric in METRICS:
        fields[f"{metric}_normalized"] = None
        fields[f"{metric}_ceiling_kind"] = lac.CEILING_KIND
    scores = {"entity_hit_rate": 0.5, "doc_hit_rate": 0.4, "entity_recall_avg": 0.3,
              "doc_recall_avg": 0.2, "mrr_doc": 0.1, "ndcg10": 0.1,
              "fact_entity_recall_avg": None}
    ev._normalize_against_ceiling(fields, scores)
    assert fields["entity_hit_rate_normalized"] is None
    assert "undefined" in fields["ceiling_notes"]["entity_hit_rate"]


def test_normalization_divides_and_names_the_kind():
    """`<metric>_normalized = score / ceiling`, and the number names which kind of
    ceiling it used. A metric with no ceiling must not acquire a ratio — silently
    borrowing another leg's ceiling is what makes a normalized number lie."""
    fields = {"ceiling": {"kind": lac.CEILING_KIND, "entity_hit_rate": 0.5,
                          "doc_hit_rate": None, "entity_recall_avg": 0.25,
                          "doc_recall_avg": None, "mrr_doc": None, "ndcg10": None,
                          "fact_entity_recall_avg": None}}
    for metric in METRICS:
        fields[f"{metric}_normalized"] = None
        fields[f"{metric}_ceiling_kind"] = None
    ev._normalize_against_ceiling(
        fields, {"entity_hit_rate": 0.35, "doc_hit_rate": 0.8,
                 "entity_recall_avg": 0.3, "doc_recall_avg": 0.5, "mrr_doc": 0.4,
                 "ndcg10": 0.5, "fact_entity_recall_avg": 0.2})
    assert fields["entity_hit_rate_normalized"] == pytest.approx(0.7)
    assert fields["entity_hit_rate_ceiling_kind"] == lac.CEILING_KIND
    assert fields["entity_recall_avg_normalized"] == pytest.approx(1.2)
    assert fields["doc_hit_rate_normalized"] is None
    # #2406's harness invariant is that this node's `overall` is missing the
    # `dup_slot_share`/`*_carried` keys, so those keys are NOT what divides here — the six
    # assertions above all pass on metrics whose score is present. #4603 changed what the
    # missing ones do: `_normalize_against_ceiling` now states them as null WITH the reason
    # that no ceiling was ever computed for them, in the shared `ceiling_notes` dict, rather
    # than `continue`ing past both. So the dict is expected, and the thing that would make
    # this node lie about the division it pins is a ratio appearing for a metric the ceiling
    # block has no value for — which the two assertions below hold shut.
    assert set(fields["ceiling_notes"]) <= set(ev.CI_METRICS)
    assert "entity_hit_rate" not in fields["ceiling_notes"]
    for metric in ("dup_slot_share", "superseded_slot_share",
                   "entity_hit_rate_retrieval_carried"):
        assert fields[f"{metric}_normalized"] is None, metric
        assert fields["ceiling_notes"][metric].startswith(f"{NO_CEILING_TEXT}: "), metric


# ── #2014: a ratio is never emitted from two different query sets ────────────

def _ceilinged(ceil_n: dict | None) -> dict:
    fields = {"ceiling": {"kind": lac.CEILING_KIND, "entity_hit_rate": 0.5094,
                          "doc_hit_rate": 0.6122, "entity_recall_avg": 0.0,
                          "doc_recall_avg": None, "mrr_doc": None, "ndcg10": None,
                          "fact_entity_recall_avg": None}}
    if ceil_n is not None:
        fields["ceiling"]["n"] = ceil_n
    for metric in METRICS:
        fields[f"{metric}_normalized"] = None
        fields[f"{metric}_ceiling_kind"] = None
    return fields


def _scored(entity_n, doc_n) -> dict:
    return {"entity_hit_rate": 0.652, "doc_hit_rate": 0.716, "entity_recall_avg": 0.3,
            "doc_recall_avg": 0.5, "mrr_doc": 0.4, "ndcg10": 0.5,
            "fact_entity_recall_avg": None,
            "ci95": {"entity_hit_rate": {"n": entity_n}, "doc_hit_rate": {"n": doc_n},
                     "entity_recall_avg": {"n": entity_n}}}


def test_a_ratio_is_withheld_when_the_two_halves_cover_different_query_sets():
    """The 2026-10-01 nightly, in miniature: entity_hit_rate 0.652 over 66 queries
    against a ceiling of 0.5094 over 53 printed 1.2799 — a population gap read as
    retrieval above its ceiling. The ratio is null and the note names both n's."""
    fields = _ceilinged({"entity_hit_rate": 53, "doc_hit_rate": 49, "entity_recall_avg": 38})
    ev._normalize_against_ceiling(fields, _scored(66, 74))
    for metric, (sn, cn) in {"entity_hit_rate": (66, 53), "doc_hit_rate": (74, 49)}.items():
        assert fields[f"{metric}_normalized"] is None, metric
        note = fields["ceiling_notes"][metric]
        assert note.startswith(ev.POPULATION_MISMATCH), note
        assert f"n={sn}" in note and f"n={cn}" in note, note
        assert fields[f"{metric}_ceiling_kind"] == lac.CEILING_KIND
    # A side that cannot say how many queries it covered is a mismatch, not a match.
    half = _ceilinged({"entity_hit_rate": 53})
    scores = _scored(53, 74)
    del scores["ci95"]
    ev._normalize_against_ceiling(half, scores)
    assert half["entity_hit_rate_normalized"] is None
    assert "n=None" in half["ceiling_notes"]["entity_hit_rate"]


def test_a_ratio_is_still_emitted_when_both_halves_cover_the_same_query_set():
    """The guard is a population guard, not a retirement of the field: equal n's
    divide, exactly as before."""
    fields = _ceilinged({"entity_hit_rate": 66, "doc_hit_rate": 74, "entity_recall_avg": 66})
    ev._normalize_against_ceiling(fields, _scored(66, 74))
    assert fields["entity_hit_rate_normalized"] == round(0.652 / 0.5094, 4)
    assert fields["doc_hit_rate_normalized"] == round(0.716 / 0.6122, 4)
    # The zero-ceiling leg answers first and keeps its own note, n's equal or not.
    assert fields["entity_recall_avg_normalized"] is None
    assert "undefined" in fields["ceiling_notes"]["entity_recall_avg"]
    # A metric that divided has no note; every one that did not has exactly one. #4603 is
    # what made the second half of that sentence true — before it the metrics with no
    # divisor were silent.
    assert set(fields["ceiling_notes"]) == set(ev.CI_METRICS) - {
        "entity_hit_rate", "doc_hit_rate"}, (
        "the note set stopped being the complement of the divided metrics")
    # No ceiling for a metric: still null, still no ratio borrowed. What #4603 added is the
    # reason, never a ratio, so this stays the load-bearing assertion of this node.
    assert fields["doc_recall_avg_normalized"] is None
    assert fields["ceiling_notes"]["doc_recall_avg"].startswith(f"{NO_CEILING_TEXT}: ")


def test_the_page_prints_null_for_a_ratio_over_two_populations(capsys):
    """The printed page is what the nightly reporter copies: a mismatched metric
    shows `score/ceiling=null` with both n's on its own line, never a number."""
    fields = ev._ceiling_absent_fields("unused")
    fields["ceiling"] = {"kind": lac.CEILING_KIND, "entity_hit_rate": 0.8,
                         "doc_hit_rate": 0.9, "entity_recall_avg": 0.7,
                         "doc_recall_avg": 0.8, "mrr_doc": 0.6, "ndcg10": 0.7,
                         "fact_entity_recall_avg": None,
                         "n": {"entity_hit_rate": 7, "doc_hit_rate": 10,
                               "entity_recall_avg": 7, "doc_recall_avg": 10,
                               "mrr_doc": 10, "ndcg10": 10}}
    records, summary = _printed_summary(fields)
    assert summary["overall"]["ci95"]["entity_hit_rate"]["n"] == 10
    ev.print_table(records, summary)
    lines = _page_lines(capsys.readouterr().out)
    assert "score/ceiling=null (ceiling=0.8 kind=gold_label_surrogate)" in lines["entity_hit"]
    assert "n=10" in lines["entity_hit"] and "n=7" in lines["entity_hit"], lines["entity_hit"]
    assert "score/ceiling=0." not in lines["entity_hit"], lines["entity_hit"]
    # Control on the same page: doc_hit's halves agree (10 and 10), so it divides.
    assert "score/ceiling=1.1111 (ceiling=0.9" in lines["doc_hit"], lines["doc_hit"]


# ── the printed page: what the nightly reporter actually reads ───────────────

PRINTED = (("entity_hit", "entity_hit_rate"), ("doc_hit", "doc_hit_rate"),
           ("fact_entity_recall", "fact_entity_recall_avg"))


def _printed_records(n: int = 10, entity_hits: int = 4) -> list[dict]:
    """Records whose `entity_hit_rate` is exactly `entity_hits / n`."""
    return [{"id": f"p{i}", "category": "single", "latency_ms": 100.0, "error": None,
             "scoring": {"entity_hit": i < entity_hits, "doc_hit": True,
                         "entity_recall": 0.5, "doc_recall": 0.5, "rr_doc": 0.5,
                         "ndcg10": 0.5, "fact_entity_recall": 0.5,
                         "first_doc_rank": 1}} for i in range(n)]


def _printed_summary(overall_extra: dict, *, n: int = 10,
                     entity_hits: int = 4) -> tuple[list[dict], dict]:
    records = _printed_records(n, entity_hits)
    summary = ev.summarize(records)
    summary["overall"].update(overall_extra)
    ev._normalize_against_ceiling(overall_extra, summary["overall"])
    summary["overall"].update(overall_extra)
    return records, summary


def _page_lines(text: str) -> dict:
    return {label: next(ln for ln in text.splitlines()
                        if ln.strip().startswith(label + " "))
            for label, _ in PRINTED}


def test_the_reported_line_shows_the_ratio_not_the_divisor(capsys):
    """`score/ceiling=` must be followed by the RATIO, with the divisor behind it.

    The printed page is the seam: the nightly reporter reads this text, not the
    JSON, and an earlier draft printed the ceiling in the ratio's slot
    (`score/ceiling=0.8=0.5`) — two numbers one `=` apart, one of which is the
    position a reader is here to copy. The three candidate numbers are deliberately
    all different here (score 0.4, ceiling 0.8, ratio 0.5) so a swap is caught
    rather than absorbed. Clause 5's "prints score / ceiling beside
    `entity_hit_rate` with the ceiling kind named" is this line.
    """
    fields = ev._ceiling_absent_fields("unused")
    fields["ceiling"] = {"kind": lac.CEILING_KIND, "entity_hit_rate": 0.8,
                         "doc_hit_rate": 0.9, "entity_recall_avg": 0.7,
                         "doc_recall_avg": 0.8, "mrr_doc": 0.6, "ndcg10": 0.7,
                         "fact_entity_recall_avg": None}
    records, summary = _printed_summary(fields)
    ev.print_table(records, summary)
    lines = _page_lines(capsys.readouterr().out)
    assert "score/ceiling=0.5 (ceiling=0.8 kind=gold_label_surrogate)" \
        in lines["entity_hit"], lines["entity_hit"]
    assert "score/ceiling=0.8" not in lines["entity_hit"], (
        "the divisor printed in the ratio's slot: a reader copying the number "
        f"after score/ceiling= off this page copies {0.8}, not the position\n"
        f"{lines['entity_hit']}")
    # The leg with no gold-side ceiling says null rather than borrowing a number.
    assert "score/ceiling=null" in lines["fact_entity_recall"], lines["fact_entity_recall"]


def test_the_page_names_the_labeler_and_the_disagreement_set(capsys):
    """A sub-0.80 agreement on this page comes with the labels that caused it.

    Clause 5's second half, on the run_eval page (the labeler's own `--print` is
    pinned in tests/test_eval_label_agreement.py): a low ceiling printed alone is
    an excuse, and the same number printed with its disagreement set is a work
    list. The labeler identity rides along because a ceiling from an unnamed model
    is a number about nobody.
    """
    fields = ev._ceiling_absent_fields("unused")
    fields["ceiling"] = {"kind": lac.CEILING_KIND, "entity_hit_rate": 0.8,
                         "doc_hit_rate": 0.9, "entity_recall_avg": 0.7,
                         "doc_recall_avg": 0.8, "mrr_doc": 0.6, "ndcg10": 0.7,
                         "fact_entity_recall_avg": None}
    fields["label_agreement"] = {
        "entity_label_agreement": 0.72, "doc_label_agreement": 0.95,
        "labeler": {"model": "stub-model-x", "endpoint": "in-process"},
        "entity_disagreements": ["backlog-363 gold=Backlog Item #363",
                                 "qwen38-local-serving gold=Qwen3.8-27B"],
        "doc_disagreements": []}
    records, summary = _printed_summary(fields)
    ev.print_table(records, summary)
    out = capsys.readouterr().out
    assert "stub-model-x@in-process" in out, out
    assert "disagreement set" in out, out
    assert "backlog-363 gold=Backlog Item #363" in out, out
    assert "qwen38-local-serving gold=Qwen3.8-27B" in out, out
    assert "too ambiguous to call it a retrieval defect" in out, out


def test_the_page_says_why_there_is_no_ceiling(capsys):
    """The null state is reported, not hidden: an absent ceiling and an
    unmeasured ceiling are different facts, and neither is a bare blank."""
    fields = ev._ceiling_absent_fields("no label-agreement artifact on disk")
    records, summary = _printed_summary(fields)
    ev.print_table(records, summary)
    out = capsys.readouterr().out
    assert "gold_ceiling" in out and "no label-agreement artifact on disk" in out, out
    assert "score/ceiling=null (ceiling=null kind=null)" in out, out


# ── refusal states, on a synthetic corpus so no live store is needed ─────────

def _synth_corpus() -> list[dict]:
    """Five queries with hand-written gold, in the same shape the real corpus loads
    into. Synthetic so these tests run with no engine and no live store — a gate on a
    worktree has neither, and a clause pinned only by tests that skip there is not
    pinned. Ids and labels are invented, the SHAPE is the real one."""
    return [
        {"id": "alpha", "query": "which service hosts the wake word audio room",
         "category": "entity", "expect_entities": ["LiveKit"],
         "expect_docs": ["knowledge/software/livekit-node.md"]},
        {"id": "beta", "query": "what does the guardian watch after a landing",
         "category": "safety", "expect_entities": ["Guardian"],
         "expect_docs": ["knowledge/software/guardian.md"]},
        {"id": "gamma", "query": "where is the retrieval eval corpus described",
         "category": "retrieval", "expect_entities": ["Mission Control"],
         "expect_docs": ["knowledge/software/mc-dashboard.md"]},
        {"id": "delta", "query": "which model runs structured decisions on gpu two",
         "category": "eval", "expect_entities": ["djev"],
         "expect_docs": ["knowledge/software/djev-head.md"]},
        {"id": "epsilon", "query": "what consolidates memory overnight",
         "category": "memory", "expect_entities": ["Dream Consolidation"],
         "expect_docs": ["skills/dream-consolidation/SKILL.md"]},
    ]


def _synthetic_artifact(**mutate):
    """A real artifact over the synthetic corpus, built through the real labelling
    pass with an engine-shaped identity so the loader admits it."""
    corpus = _synth_corpus()
    names = [e["expect_entities"][0] for e in corpus] + [
        "Inner Voice", "Knowledge Graph", "Backlog Item #363", "vLLM", "Whisper"]
    paths = [d["expect_docs"][0] for d in corpus] + [
        "memory/2026-09-24.md", "knowledge/software/unrelated-a.md",
        "knowledge/software/unrelated-b.md", "projects/lloyd/x.md",
        "projects/lloyd/y.md"]
    art = lac.label_corpus(
        labeler=lac.stub_labeler(),
        labeler_identity={"kind": "engine", "model": "fixture-ceiling-model",
                          "endpoint": "fixture://local"},
        queries=corpus, entity_names=names, vault_paths=paths,
        entity_cap=len(names), doc_cap=len(paths))
    for key, value in mutate.items():
        if value is _DROP:
            art.pop(key, None)
        elif key == "entity_labels" and value == "moved":
            art["corpus"]["labels_sha256"] = "deadbeefdeadbeef"
        elif key == "kind" and value == "stub":
            art["labeler"]["kind"] = "stub"
        elif key == "recompute" and value == "broken":
            # Hand-edit the STORED ceiling so it stops following from the rows. The
            # loader re-derives the ceiling from the per-query surrogates and refuses
            # a stored value it cannot reproduce — this is the DIVISOR, so a number
            # nothing in the file supports must never divide tonight's score.
            art["ceiling"]["values"]["entity_hit_rate"] = 0.999
    return art


class _Drop:
    pass


_DROP = _Drop()


def _write(art: dict, directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "label-agreement-20260924-000000.json").write_text(
        json.dumps(art), encoding="utf-8")


# ── #1655: an ENGINE-labelled artifact all the way to a divided score ─────────

#: The identity `resolve_engine("djev")` yields after #1655's fix — the pair that
#: `test_resolve_engine_learns_the_served_djev_name_over_a_real_socket` (same dir,
#: `test_eval_label_agreement.py`) pins — recorded here rather than invented, because
#: the artifact's provenance is
#: what makes its number mean anything: `run_eval` writes `labeler.model` into every
#: baseline, and the item's own ruling note is that "which model produced the ceiling
#: changes what the number means".
DJEV_IDENTITY = {"kind": "engine", "model": "djev",
                 "endpoint": "http://127.0.0.1:8010/v1/chat/completions"}

#: Three queries, one gold name each, and a two-name pool so every gold is always
#: OFFERED: an unofferable gold is excluded from the ceiling rather than counted
#: against it, which would let the instrument's own cap move the number this file
#: exists to keep honest.
_CEIL_CORPUS = [
    {"id": "q-alive", "query": "what did the nightly reflection knowledge write decide",
     "expect_entities": ["Research"], "expect_docs": []},
    {"id": "q-disagree", "query": "which godnode index lists the research notes",
     "expect_entities": ["Research"], "expect_docs": []},
    {"id": "q-miss", "query": "where is the research note about the reflection write",
     "expect_entities": ["Research"], "expect_docs": []},
]


def _engine_artifact(directory: Path, *, disagree_on=()):
    """Run the real labelling pass over `_CEIL_CORPUS` with a second rater that agrees
    everywhere except the ids in `disagree_on`.

    Nothing here is hand-written JSON: the artifact comes out of `lac.label_corpus`,
    so its per-query rows, its `labels_sha256` and its stored ceiling are all things
    `load_artifact` can recompute. An artifact assembled by hand would clear the loader
    by construction and prove nothing about the file a real djev pass writes.

    `corpus_path` is a file this helper wrote into `directory`, not the shipped 86-query
    yaml: the artifact records `corpus.path` and its sha as its provenance, and a file
    that named the shipped corpus while carrying three rows would be a fixture lying
    about where it came from.
    """
    corpus_file = directory / "three-query-corpus.yaml"
    if not corpus_file.exists():
        corpus_file.write_text(
            "".join(f"- id: {q['id']}\n  query: {q['query']}\n"
                    f"  expect_entities: [{q['expect_entities'][0]}]\n"
                    for q in _CEIL_CORPUS), encoding="utf-8")

    def labeler(request: dict) -> dict:
        want = "Godnodes" if request["id"] in set(disagree_on) else "Research"
        cands = request["entity_candidates"]
        idx = cands.index(want) if want in cands else 0
        # 1-based, as an OpenAI-style reply is; no docs, so the doc leg stays
        # unmeasured rather than measured against an empty pool.
        return {"text": json.dumps({"entities": [idx + 1], "docs": []})}
    return lac.label_corpus(
        labeler=labeler, labeler_identity=dict(DJEV_IDENTITY),
        queries=[dict(q) for q in _CEIL_CORPUS],
        entity_names=["Research", "Godnodes"], vault_paths=[],
        entity_cap=2, doc_cap=0, corpus_path=corpus_file)


def test_an_engine_artifact_clears_all_four_refusals_and_divides_the_score(
        tmp_path, monkeypatch):
    """Clause 4: the file a real djev pass would write, admitted by the loader, and
    the score it produces divided by the ceiling it measured.

    Why this node exists at all: `--print` has exited 2 since the module landed, so
    every guard in `load_artifact` has only ever been exercised against a
    hand-assembled stub artifact from a test. The state the item is about — a real
    engine's file on disk — is the one state no node had seen, and a loader that
    refuses everything looks identical to one that refuses only what it should.

    Three queries, one gold name each; the second rater disagrees on `q-disagree`, so
    measured `entity_label_agreement` is 2/3 = 0.6667 and the ceiling it implies for
    `entity_hit_rate` is the same 0.6667 (the surrogate of a query whose gold is not
    reproducible is floored at half, so 1 + 0.5 + 1 over 3). Retrieval that hits the
    gold on two of the three then scores 0.6667 raw and 0.9999 of the ceiling — not
    1.0, because the stored ceiling is rounded to four places (0.6667) while the score
    is 2/3 exact, and the residual is that rounding, not a shortfall. The reading is
    the veto's whole point: a miss on a query two labelers cannot agree about is not a
    retrieval defect.

    The control is the same corpus with a labeler that agrees everywhere: ceiling
    1.0, normalized 0.6667. Same retrieval, same queries, same scorer — only the
    labels differ, which is what shows the divisor came from the labels and not from
    the seed blocks or the corpus size.
    """
    art = _engine_artifact(tmp_path, disagree_on={"q-disagree"})
    assert art["agreement"]["entity_label_agreement"] == 0.6667
    assert art["agreement"]["doc_label_agreement"] is None, (
        "no doc labels were offered, so the doc leg is unmeasured — not zero")
    assert not any(row["parse_failed"] for row in art["queries"]), (
        "0 of 3 replies failed to parse: a ceiling computed from rows the parser "
        "gave up on is an instrument reading, not a label disagreement, and #1655's "
        "owed ruling is to check exactly this number on the real pass")
    ids = [q["id"] for q in _CEIL_CORPUS]
    gold_queries = [dict(q) for q in _CEIL_CORPUS]
    gold = lac.labels_sha256(gold_queries)
    art_dir = tmp_path / "label-agreement"
    art_dir.mkdir()

    def load(artifact, *, labels_sha=gold):
        """Put ONE artifact on disk and load it. The unlink matters twice over: the
        loader takes the NEWEST file in the directory, so a previous step's mutant left
        behind would be what the next assertion reads — which is exactly how the
        gold-moved refusal here first reported a stub refusal instead."""
        for stale in art_dir.glob("label-agreement-*.json"):
            stale.unlink()
        (art_dir / "label-agreement-20260928-090000.json").write_text(
            json.dumps(artifact), encoding="utf-8")
        return lac.load_artifact(directory=art_dir, expect_labels_sha256=labels_sha)

    # Refusal 1, absent — the state production has been in since this module landed and
    # the reason `--print` exits 2. Named first because it is the state this item exists
    # to end, and because a loader that refused everything would be indistinguishable
    # from one that refuses only what it should unless something gets PAST it.
    with pytest.raises(lac.ArtifactRefused) as exc:
        lac.load_artifact(directory=tmp_path / "nothing-here",
                          expect_labels_sha256=gold)
    assert "no label-agreement artifact under" in str(exc.value)

    # …and the file a real pass writes gets through all four.
    good = load(art)
    assert good["labeler"]["model"] == "djev" and good["labeler"]["kind"] == "engine"
    assert good["ceiling"]["values"]["entity_hit_rate"] == 0.6667

    stub = json.loads(json.dumps(art))
    stub["labeler"]["kind"] = "stub"
    with pytest.raises(lac.ArtifactRefused) as exc:
        load(stub)
    assert "labelled by a stub" in str(exc.value), "refusal 2: a stub agrees with itself"

    with pytest.raises(lac.ArtifactRefused) as exc:
        load(art, labels_sha="f" * 64)
    assert "the gold labels moved" in str(exc.value), (
        "refusal 3: `9b028e9` re-pointed 22 gold names under an unchanged id set")

    edited = json.loads(json.dumps(art))
    edited["ceiling"]["values"]["entity_hit_rate"] = 0.999
    with pytest.raises(lac.ArtifactRefused) as exc:
        load(edited)
    assert "does not reproduce from the artifact" in str(exc.value), (
        "refusal 4: this is the DIVISOR, so a stored value the rows do not support "
        "must never divide tonight's score")
    stripped = json.loads(json.dumps(art))
    stripped["queries"] = []
    with pytest.raises(lac.ArtifactRefused) as exc:
        load(stripped)
    assert "does not reproduce from its own contents" in str(exc.value), (
        "refusal 4's other half: rows removed, so the agreement cannot recompute")

    # ── and the same file through the nightly's own route ─────────────────────
    # Re-write the good artifact first: the battery above left its last MUTANT on
    # disk, and the loader takes the newest file in the directory, so without this the
    # run below would be annotating a score with the rows-removed file's refusal.
    load(art)
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(art_dir))
    fields = ev.ceiling_context(gold_queries, scored_ids=ids)
    assert fields["ceiling"]["kind"] == lac.CEILING_KIND, (
        "the ceiling is the gold-label surrogate, not the seed-side anchorless count")
    assert fields["ceiling"]["entity_hit_rate"] == 0.6667
    assert fields["ceiling"]["labeler"] == DJEV_IDENTITY, (
        "the baseline records WHICH ENGINE produced the divisor — #1655's own note is "
        "that the model changes what the number means — and `ceiling_context` carries "
        "kind, model AND endpoint straight out of the artifact")
    assert fields["label_agreement"]["entity_disagreements"] == [
        "q-disagree gold=Research"], (
        "a sub-1.0 agreement cannot be read without the labels that caused it")
    assert fields["entity_hit_rate_normalized"] is None, (
        "before there are scores there is nothing to divide: the field is present "
        "and null, which is the shape that keeps a null from reading as a zero")

    # The score's own denominator travels with it, as `summarize` writes it (#2014):
    # all three queries were offered their gold, so both halves are over the same three.
    assert fields["ceiling"]["n"]["entity_hit_rate"] == 3
    overall = {"entity_hit_rate": 2 / 3, "ci95": {"entity_hit_rate": {"n": 3}}}
    ev._normalize_against_ceiling(fields, overall)
    assert fields["entity_hit_rate_normalized"] == pytest.approx(1.0, abs=1e-3), (
        "0.6667 / 0.6667: at the ceiling, because the one query it missed is the one "
        "the two labelers disagree on")
    assert fields["entity_hit_rate_ceiling_kind"] == lac.CEILING_KIND

    ctl_dir = tmp_path / "control" / "label-agreement"
    ctl_dir.mkdir(parents=True)
    agreeing = _engine_artifact(ctl_dir)
    assert agreeing["agreement"]["entity_label_agreement"] == 1.0, (
        "same three queries, same gold, a labeler that never dissents")
    assert agreeing["ceiling"]["values"]["entity_hit_rate"] == 1.0
    (ctl_dir / "label-agreement-20260928-090001.json").write_text(
        json.dumps(agreeing), encoding="utf-8")
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(ctl_dir))
    ctl = ev.ceiling_context([dict(q) for q in _CEIL_CORPUS], scored_ids=ids)
    ev._normalize_against_ceiling(ctl, overall)
    assert ctl["entity_hit_rate_normalized"] == pytest.approx(0.6667, abs=1e-3), (
        "identical retrieval, labels that agree: 0.6667 of the ceiling, not 1.0 — the "
        "difference between these two numbers is the labels, and only the labels")


def test_a_present_artifact_produces_a_measured_ceiling(tmp_path, monkeypatch):
    art = _synthetic_artifact()
    _write(art, tmp_path)
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(tmp_path))
    fields = ev.ceiling_context(_synth_corpus())
    assert fields["ceiling"]["kind"] == lac.CEILING_KIND
    assert fields["label_agreement"]["labeler"]["model"] == "fixture-ceiling-model", (
        "the run records WHICH labeler produced the ceiling: a ceiling from one model "
        "is a different claim from a ceiling from another, and the item's decision "
        "rule turns on what the number means")
    for metric in ("entity_hit_rate", "entity_recall_avg", "doc_hit_rate",
                   "doc_recall_avg", "mrr_doc", "ndcg10"):
        assert fields["ceiling"][metric] is not None, metric
        assert fields[f"{metric}_ceiling_kind"] == lac.CEILING_KIND
    assert fields["ceiling"]["fact_entity_recall_avg"] is None, (
        "metric values sit flat beside kind/n/excluded, reached by name")
    assert "fact" in fields["ceiling"]["unmeasured"]["fact_entity_recall_avg"]
    assert fields["label_agreement"]["artifact"], (
        "the run records which artifact the ceiling came from")


def test_a_measured_ceiling_survives_the_json_round_trip_into_summary_overall(
        tmp_path, monkeypatch):
    """The measured state, serialised — which is the state automod reads.

    `nightly-*.json → summary.overall` is the boundary the acceptance check is
    written against, and until now the only tests that crossed it were the
    subprocess pair behind `LLOYD_CI=1`, which a gate worktree skips (no live
    engine, no KG store). A clause pinned only by tests that skip where the change
    is verified is not pinned there, so this covers the measured half hermetically:
    a real artifact on disk, `ceiling_context` for real, `summarize` for real, then
    `json.dump` and a re-read. What it can refuse to let happen: a value that only
    exists in the in-process dict, a raw aggregate the division moved, and the
    seed-side `anchorless_query_count` disappearing beside the new keys.
    """
    art = _synthetic_artifact()
    _write(art, tmp_path)
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(tmp_path))
    # Records whose ids ARE the artifact's ids: `ceiling_context` re-averages the
    # ceiling over `scored_ids`, so records named p0..p9 against an artifact about
    # alpha..epsilon would score an empty intersection and quietly assert on nothing.
    queries = _synth_corpus()
    records = [dict(r, id=q["id"]) for r, q in
               zip(_printed_records(len(queries), 2), queries)]
    summary = ev.summarize(records)
    raw_before = {m: summary["overall"][m] for m in METRICS}
    anchorless_before = (summary["overall"]["anchorless_query_count"],
                         list(summary["overall"]["anchorless_query_ids"]))
    fields = ev.ceiling_context(_synth_corpus(), scored_ids=[r["id"] for r in records])
    ev._normalize_against_ceiling(fields, summary["overall"])
    summary["overall"].update(fields)

    path = tmp_path / "nightly-roundtrip.json"
    path.write_text(json.dumps({"summary": summary}), encoding="utf-8")
    o = json.loads(path.read_text(encoding="utf-8"))["summary"]["overall"]

    assert o["ceiling"]["kind"] == lac.CEILING_KIND, (
        "a measured ceiling that does not survive `json.dump` is indistinguishable "
        "from an absent one to the next tool that reads this file")
    assert o["label_agreement"]["entity_label_agreement"] is not None
    assert o["label_agreement"]["labeler"]["model"] == "fixture-ceiling-model"
    # The entity leg is the clause's own metric, so IT specifically must carry a
    # ratio — a loop over all six whose `if cap and score` guard could otherwise
    # skip every metric and still report success. On this fixture the stub labeler
    # never picks a gold doc, so all four doc ceilings are 0.0 and their ratios are
    # null by the zero-cap rule; that half is asserted too rather than skipped,
    # because "0.0 ceiling" and "no ceiling" must stay distinguishable on disk.
    assert o["ceiling"]["entity_hit_rate"] == pytest.approx(0.2)
    assert o["entity_hit_rate"] == pytest.approx(0.4)
    assert o["entity_hit_rate_normalized"] == pytest.approx(2.0), (
        "the one number clause 4 names did not survive the write, or was never "
        "divided")
    assert o["entity_hit_rate_ceiling_kind"] == lac.CEILING_KIND
    assert o["entity_recall_avg_normalized"] == pytest.approx(2.5)
    for metric in ("doc_hit_rate", "doc_recall_avg", "mrr_doc", "ndcg10"):
        assert o["ceiling"][metric] == 0.0, metric
        assert o[f"{metric}_normalized"] is None, metric
        assert "undefined" in o["ceiling_notes"][metric], metric
    assert o["ceiling"]["fact_entity_recall_avg"] is None
    assert o["fact_entity_recall_avg_normalized"] is None
    assert {m: o[m] for m in METRICS} == raw_before, (
        "reporting a normalized score changed a raw score")
    assert (o["anchorless_query_count"], o["anchorless_query_ids"]) == anchorless_before, (
        "the seed-side ceiling is automod's armed-regression contract (#1164); the "
        "gold-side one coexists with it")


def test_stale_labels_are_refused(tmp_path, monkeypatch):
    """The corpus's labels moved under the ceiling — commit `9b028e9` re-pointed 22
    gold entity names with the query ids untouched, which a join on query id cannot
    see. A ceiling measured against labels that no longer exist must not divide
    tonight's score."""
    art = _synthetic_artifact(entity_labels="moved")
    _write(art, tmp_path)
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(tmp_path))
    fields = ev.ceiling_context(_synth_corpus())
    assert fields["ceiling"]["kind"] is None
    assert "labels" in fields["ceiling"]["reason"].lower()


def test_the_gold_moved_refusal_names_the_command_that_re_bases_it(tmp_path, monkeypatch):
    """Clause 1 of #4050: the diagnosis and the fix have to travel in one string.

    Production has been in exactly this state since commit `15bc6fc5` restored five
    checkout-doc queries (81 → 86) on 2026-11-10 and so moved the corpus labels under
    the 2026-10-14 artifact: `--print` exits 2 and every `*_normalized` is null. The
    refusal was right and still useless to a reader — it ended at "re-run the labeler",
    which names an act without naming the invocation that performs it, and the
    invocation is not obvious because `--engine` has no default on purpose. Both
    fingerprints stay in the message: the whole diagnosis is that two sets of labels are
    in question, and the reader has to be able to tell which side of the division moved.
    """
    art = _synthetic_artifact(entity_labels="moved")
    _write(art, tmp_path)
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(tmp_path))
    corpus_sha = lac.labels_sha256(_synth_corpus())
    with pytest.raises(lac.ArtifactRefused) as exc:
        lac.load_artifact(expect_labels_sha256=corpus_sha)
    msg = str(exc.value)
    assert "the gold labels moved" in msg, (
        "the refusal's own words are what a nightly log gets grepped for")
    assert "deadbeefdeadbeef" in msg and corpus_sha in msg, (
        "artifact-side and corpus-side fingerprint, both — one number cannot say which "
        "side moved")
    assert lac.LABELER_REMEDIATION_COMMAND in msg, (
        "the fix travels with the refusal, so one log line is enough to act on")
    assert "eval/label_agreement_ceiling.py --engine" in msg, (
        "clause 1 names the engine argument explicitly: without it the command cannot "
        "run, because the labeler refuses to choose an engine for you")


def test_a_refused_ceiling_carries_a_person_authorised_remediation(tmp_path, monkeypatch):
    """Clause 2 of #4050: a reader of the BASELINE alone must learn both what would fix
    it and that the fix is not theirs to run.

    The 2026-11-10 witness baseline says `ceiling.kind = null` and its reason ends
    "— re-run the labeler", and that is all a reader of the file gets: the same words as
    every other ceiling refusal, with nothing machine-readable to tell a person the
    invocation is `eval/label_agreement_ceiling.py --engine <engine>` or to tell a job
    that running it is not its step. The field is structured rather than prose bolted
    onto the reason, so a reader can branch on it; `kind` stays null, because naming the
    fix must not turn the refusal into a warning.
    """
    art = _synthetic_artifact(entity_labels="moved")
    _write(art, tmp_path)
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(tmp_path))
    fields = ev.ceiling_context(_synth_corpus())
    assert fields["ceiling"]["kind"] is None, (
        "a ceiling whose labels no longer exist stays refused")
    remediation = fields["ceiling"]["remediation"]
    assert remediation, "the refused node must carry the fix, not only the diagnosis"
    assert remediation["command"] == lac.LABELER_REMEDIATION_COMMAND
    assert "eval/label_agreement_ceiling.py --engine" in remediation["command"], (
        "with the engine argument, which is the half that has no default")
    authority = remediation["authorisation"].lower()
    assert "person" in authority and "nightly" in authority, (
        "the field has to say WHO may run it, or it reads as a nightly step that simply "
        "got skipped")

    # …and through the writer, because the baseline file is what the next reader
    # actually opens: `summarize` → `json.dump` → re-read is the same boundary
    # `test_a_measured_ceiling_survives_the_json_round_trip_into_summary_overall`
    # pins for the measured state.
    queries = _synth_corpus()
    records = [dict(r, id=q["id"]) for r, q in
               zip(_printed_records(len(queries), 2), queries)]
    summary = ev.summarize(records)
    summary["overall"].update(fields)
    path = tmp_path / "nightly-refused.json"
    path.write_text(json.dumps({"summary": summary}), encoding="utf-8")
    o = json.loads(path.read_text(encoding="utf-8"))["summary"]["overall"]
    assert o["ceiling"]["kind"] is None
    assert o["ceiling"]["remediation"]["command"] == lac.LABELER_REMEDIATION_COMMAND, (
        "a remediation that exists only in the in-process dict never reaches the reader "
        "this item is about")
    for metric in METRICS:
        assert o[f"{metric}_normalized"] is None, (
            f"{metric} gained a ratio from a ceiling that was refused")


def test_a_stub_artifact_is_refused(tmp_path, monkeypatch):
    """The instrument's own guard at the reporter boundary: a nightly that inherited a
    stub artifact would print a fabricated ceiling as tonight's measurement."""
    art = _synthetic_artifact(kind="stub")
    _write(art, tmp_path)
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(tmp_path))
    fields = ev.ceiling_context(_synth_corpus())
    assert fields["ceiling"]["kind"] is None
    assert "stub" in fields["ceiling"]["reason"].lower()


def test_an_artifact_that_does_not_recompute_is_refused(tmp_path, monkeypatch):
    """A ceiling number is only a ceiling if it is the number the scorer produces. An
    artifact whose stored surrogate cannot be recomputed from its rows — hand-edited,
    or written by a scorer of a different shape — is refused rather than divided by."""
    art = _synthetic_artifact(recompute="broken")
    _write(art, tmp_path)
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(tmp_path))
    fields = ev.ceiling_context(_synth_corpus())
    assert fields["ceiling"]["kind"] is None
    assert "recomput" in fields["ceiling"]["reason"].lower()


def test_the_ceiling_is_re_averaged_over_the_queries_actually_scored(tmp_path,
                                                                     monkeypatch):
    """`--limit 3` scores three queries. Dividing a three-query rate by an
    eighty-one-query ceiling yields a number shaped like a position on a scale and
    nothing of the kind, so the divisor is recomputed over the scored ids."""
    art = _synthetic_artifact()
    whole = lac.ceiling(art)
    part = lac.ceiling(art, ids=["alpha", "beta", "gamma"])
    assert whole["n"]["entity_hit_rate"] == 5
    assert part["n"]["entity_hit_rate"] == 3
    assert part["values"] != whole["values"], (
        "restricting the ids changed nothing, so the restriction is not applied")
    _write(art, tmp_path)
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(tmp_path))
    fields = ev.ceiling_context(_synth_corpus(),
                                scored_ids=["alpha", "beta", "gamma"])
    assert fields["ceiling"]["n"]["entity_hit_rate"] == 3


def test_the_two_ceilings_are_named_as_distinct_instruments():
    """Reading one as the other is the conflation this clause exists to prevent: a
    query the seeds cannot anchor cannot be hit by any retriever, while a query the
    two labelers disagree on can be hit and still be noise."""
    # The kind string has ONE owner — the module that measures the ceiling. run_eval
    # passes it through from the artifact rather than keeping its own copy, because a
    # second copy of the string is the drift bug this item is about.
    assert lac.CEILING_KIND == "gold_label_surrogate"
    assert set(ev.CEILING_UNMEASURED) == set(lac.UNMEASURED_METRICS)
    assert "anchorless" not in lac.CEILING_KIND
    assert ev._ceiling_absent_fields("x")["ceiling"]["kind"] is None


# ── the serialisation seam: a real run, the real artifact, real paths ────────

def _live_pools_or_skip(why: str):
    """Entity names and vault paths from the live store, or a skip naming its nodes.

    Read-only, and deliberately not routed through `app.kg_store.store()`: the point
    is the real entity-name table, and `configure` here is reached only when the
    production database already exists, so nothing is provisioned. Inside a gate
    worktree `LLOYD_DATA` points at the round's own data root, which has no KG store
    at all — provisioning one there is the exact defect
    `tests/test_eval_label_agreement.py::
    test_restoring_the_default_store_never_provisions_an_absent_database` now pins.
    """
    from app.data_root import PRODUCTION_DATA_ROOT
    kg = PRODUCTION_DATA_ROOT / "_pipeline" / "vault-derived" / "kg.sqlite"
    vault = Path.home() / "obsidian"
    if not kg.exists() or not vault.is_dir():
        pytest.skip(f"no live KG/vault to build a matching artifact from; stands in "
                    f"for {why}")
    import app.kg_store as kg_store
    store = kg_store.configure(kg)
    paths = sorted(str(p.relative_to(vault)) for p in vault.rglob("*.md")
                   if ".git" not in p.parts)[:4000]
    return store.entities.all(), paths


def _run(label: str, artifact_dir: Path) -> tuple[dict, str]:
    env = dict(os.environ)
    env["LLOYD_LABEL_AGREEMENT_DIR"] = str(artifact_dir)
    proc = subprocess.run([str(PY), str(SCRIPT), "--label", label, "--limit", "3"],
                          capture_output=True, text=True, timeout=900,
                          cwd=str(ROOT), env=env)
    assert proc.returncode == 0, proc.stderr[-2500:]
    files = sorted(BASELINES.glob(f"{label}-*.json"), key=lambda p: p.stat().st_mtime)
    assert files, "the run wrote no baseline record"
    return json.loads(files[-1].read_text(encoding="utf-8")), proc.stdout


@pytest.fixture(scope="module")
def with_artifact(tmp_path_factory) -> tuple[dict, str]:
    if not CI:
        pytest.skip(CI_SKIP + "; stands in for with_artifact, which 3 nodes take "
                    "(test_baseline_carries_ceiling_label_agreement_and_normalized, "
                    "test_seed_side_anchorless_fields_present_and_unmodified, "
                    "test_raw_values_unchanged_by_the_ceiling)")
    names, paths = _live_pools_or_skip(
        "the same 3 nodes: test_baseline_carries_ceiling_label_agreement_and_"
        "normalized, test_seed_side_anchorless_fields_present_and_unmodified, "
        "test_raw_values_unchanged_by_the_ceiling")
    art = lac.label_corpus(
        labeler=lac.stub_labeler(),
        labeler_identity={"kind": "engine", "model": "fixture-ceiling-model",
                          "endpoint": "fixture://local"},
        queries=lac.load_corpus(), entity_names=names, vault_paths=paths,
        entity_cap=len(names), doc_cap=len(paths))
    directory = tmp_path_factory.mktemp("ceiling-present")
    _write(art, directory)
    return _run("ceiling-present", directory)


@pytest.fixture(scope="module")
def without_artifact(tmp_path_factory) -> tuple[dict, str]:
    if not CI:
        pytest.skip(CI_SKIP + "; stands in for without_artifact -> "
                    "test_no_artifact_emits_ceiling_null_with_a_reason and its 2 "
                    "sibling nodes")
    return _run("ceiling-absent", tmp_path_factory.mktemp("ceiling-absent"))


def test_baseline_carries_ceiling_label_agreement_and_normalized(with_artifact):
    """The clause's own check, on the written file: the keys are present, the ratio
    is the division, and the ceiling kind is named."""
    out, stdout = with_artifact
    o = out["summary"]["overall"]
    assert o["label_agreement"], "an artifact was present, so agreement is measured"
    assert o["label_agreement"]["labeler"]["model"] == "fixture-ceiling-model"
    assert o["ceiling"]["kind"] == lac.CEILING_KIND
    for metric in METRICS:
        assert f"{metric}_normalized" in o, (
            f"{metric}: a dropped key is not a null")
        assert f"{metric}_ceiling_kind" in o
    cap = o["ceiling"]["entity_hit_rate"]
    assert cap is not None
    if o["entity_hit_rate"] is not None and cap:
        assert o["entity_hit_rate_normalized"] == pytest.approx(
            o["entity_hit_rate"] / cap, abs=1e-3)
        assert o["entity_hit_rate_ceiling_kind"] == lac.CEILING_KIND
    assert lac.CEILING_KIND in stdout, (
        "the printed line names the ceiling kind, not just the JSON")
    # The ceiling dict carries its per-metric values FLATTENED beside `kind`
    # (`ceiling.entity_hit_rate`), not nested under a `values` key — the shape the
    # artifact itself uses is nested, so this is the one place the two diverge and
    # the place a reader's `ceiling["values"]` KeyError comes from. Pinned in the
    # written file because that is where the nightly reads it.
    assert "values" not in o["ceiling"], (
        "the baseline's ceiling dict grew a nested `values` while the artifact keeps "
        f"the same numbers flat: readers now have two shapes for one field {list(o['ceiling'])}")
    assert o["ceiling"]["fact_entity_recall_avg"] is None
    assert o["fact_entity_recall_avg_normalized"] is None
    assert o["label_agreement"]["artifact"]


def test_no_artifact_emits_ceiling_null_with_a_reason(without_artifact):
    out, stdout = without_artifact
    o = out["summary"]["overall"]
    assert o["ceiling"]["kind"] is None
    assert o["ceiling"]["reason"]
    assert "reason" in o["label_agreement"]
    for metric in METRICS:
        assert o[f"{metric}_normalized"] is None
        assert o[f"{metric}_ceiling_kind"] is None
    assert "null" in stdout, "a null and a 0.0 must not print the same"


def test_seed_side_anchorless_fields_present_and_unmodified(without_artifact,
                                                            with_artifact):
    """`anchorless_query_count` is in automod's armed-regression contract (#1164). The
    gold-side ceiling coexists with it — it does not rename, reshape or shadow it — and
    it is identical with and without a ceiling artifact, because the two bound
    different failures and the reader needs both."""
    a = with_artifact[0]["summary"]["overall"]
    b = without_artifact[0]["summary"]["overall"]
    assert isinstance(b["anchorless_query_count"], int)
    assert isinstance(b["anchorless_query_ids"], list)
    assert len(b["anchorless_query_ids"]) == b["anchorless_query_count"]
    assert a["anchorless_query_ids"] == b["anchorless_query_ids"], (
        "the seed-side field moved once a gold-side ceiling was available")


def test_raw_values_unchanged_by_the_ceiling(with_artifact, without_artifact):
    """The ceiling is a divisor reported beside the number, never folded into it. The
    two runs are the same three queries over the same tree, so any movement here is
    the instrument changing what it measures."""
    a = with_artifact[0]["summary"]["overall"]
    b = without_artifact[0]["summary"]["overall"]
    for k in RAW_KEYS:
        assert a.get(k) == b.get(k), f"{k} moved once a ceiling was available"


def test_the_skill_names_the_ceiling_and_the_veto():
    """Clause 5. The report is where the next reader learns which ceiling is which and
    what a low agreement forbids, so it lives in the skill, not only in code. Skipped
    when the vault is not mounted here; the same arrangement as
    `tests/test_automod_skill_maps_the_radius`, which asserts on vault prose too.

    #4192: the text is the whole skill folder, so a token #4190 spills to a sibling is
    still named here. `tests/test_a_spilled_ceiling_token_still_names_the_ceiling` is the
    pin that this widening kept all four tokens rather than quietly losing one of them."""
    if not SKILL.exists():
        pytest.skip("no vault skills tree here")
    text = skill_folder_text(SKILL_DIR)
    assert lac.CEILING_KIND in text, "the skill names the gold-side ceiling"
    assert "anchorless" in text, "and names the seed-side ceiling beside it"
    assert "entity_label_agreement" in text
    assert "0.80" in text, (
        "below 0.80 the disagreement set must be named, so a low ceiling is never "
        "reported without the labels that caused it")


# ── #1823: `labels_unofferable`, the field the `_narrow` docstring promised ────
#
# `_narrow`'s docstring closed with "Raising the cap is the knob that converts exclusions
# back into measurements, and `labels_unofferable` beside the ceiling says how many the
# caps caused." `git grep -n "labels_unofferable"` before this round found that one
# docstring line and nothing else: the field was never written, and the 2026-09-29
# artifact's `ceiling` block carried only `kind`, `values`, `n`, `excluded`, `unmeasured`.
# So the one number that tells a person whether widening `ENTITY_CAP` is worth a re-run
# did not exist anywhere in the artifact.




def _labeled_row(qid: str, ent_gold: list[str], ent_menu: list[str],
                 ent_pick: list[str], doc_gold: list[str], doc_menu: list[str],
                 doc_pick: list[str], **extra) -> dict:
    """One row in the shape `label_corpus` writes, so `ceiling()` reads it as a real run.

    `label_corpus` is driven over in `tests/test_eval_label_agreement.py`; what this file
    owns is the artifact-as-consumed, and `ceiling()` is the function that assembles the
    block, so the field is pinned where it is written and where disk hands it back.
    """
    return {"id": qid, "query": f"query {qid}", "category": "project",
            "primary_entities": ent_gold, "primary_docs": doc_gold,
            "entity_candidates": ent_menu, "doc_candidates": doc_menu,
            "second_entities": ent_pick, "second_docs": doc_pick,
            "entity_labels_offered": sum(
                1 for g in ent_gold
                if any(lac.entity_label_satisfied(g, [c]) for c in ent_menu)),
            "doc_labels_offered": sum(
                1 for g in doc_gold
                if any(lac.doc_label_satisfied(g, [c]) for c in doc_menu)),
            **extra}


def test_ceiling_carries_labels_unofferable_per_leg_under_the_promised_name():
    """Clause 2: the name the docstring uses is the name the block carries, per leg.

    Both legs are present even when one has nothing to report, because a consumer reading
    `ceiling["labels_unofferable"][leg]` must not KeyError on a quiet leg, and the split
    beside the count is what makes the count actionable: 1 label excluded says little,
    1-of-1 outside the cap says a wider cap recovers it.
    """
    art = {"queries": [
        _labeled_row(
            "a", ["Robot", "Raspberry Pi 5"], ["Robot"], ["Robot"],
            ["memory/entities/robot.md"], ["memory/entities/robot.md"],
            ["memory/entities/robot.md"],
            entity_labels_unofferable=[
                {"gold": "Raspberry Pi 5", "kind": lac.OUTSIDE_CAP}],
            doc_labels_unofferable=[]),
        # Nothing unofferable on this query: the legs' counts must still be there, at 0.
        _labeled_row("b", ["Vision System"], ["Vision System"], ["Vision System"],
                     ["memory/entities/vision.md"], ["memory/entities/vision.md"],
                     ["memory/entities/vision.md"],
                     entity_labels_unofferable=[], doc_labels_unofferable=[]),
    ]}
    block = lac.ceiling(art)
    assert "labels_unofferable" in block, sorted(block)
    assert block["labels_unofferable"] == {"entity": 1, "doc": 0}, \
        block["labels_unofferable"]
    detail = block["labels_unofferable_detail"]["entity"]
    assert detail["total"] == 1 and detail["outside_cap"] == 1 \
        and detail["absent_from_namespace"] == 0 and detail["unclassified"] == 0, detail
    assert block["labels_unofferable_detail"]["doc"]["total"] == 0, \
        block["labels_unofferable_detail"]["doc"]


def test_labels_unofferable_survives_the_disk_round_trip_and_a_legacy_artifact():
    """The field must read the same after JSON, and stay honest when it was never written.

    A run writes the ceiling block once and every later reader — `--print`, the nightly
    reporter, the owed-check job that decides whether to widen the cap — reads it out of
    JSON, so a leg that recorded zero exclusions must not come back as missing and be
    mistaken for an old artifact. The genuinely old shape is different and must not be
    flattened into the same number: a pre-#1823 artifact carries no per-label field at
    all, and reads as `None` (unmeasured), not as the reassuring 0 that a run with no
    exclusions also produces. Collapsing those two is how an instrument reports a
    measurement it never took.
    """
    art = {"queries": [_labeled_row(
        "a", ["Robot"], ["Robot"], ["Robot"], ["memory/entities/robot.md"],
        ["memory/entities/robot.md"], ["memory/entities/robot.md"],
        entity_labels_unofferable=[], doc_labels_unofferable=[])]}
    art["ceiling"] = lac.ceiling(art)

    revived = json.loads(json.dumps(art))
    assert revived["ceiling"]["labels_unofferable"] == {"entity": 0, "doc": 0}
    assert lac.ceiling(revived)["labels_unofferable"] == {"entity": 0, "doc": 0}

    legacy = {"queries": [{k: v for k, v in row.items()
                           if "labels_unofferable" not in k}
                          for row in art["queries"]]}
    legacy["queries"][0]["primary_entities"] = ["Robot", "Nonexistent Entity"]
    assert all("entity_labels_unofferable" not in row for row in legacy["queries"])
    assert lac.ceiling(legacy)["labels_unofferable"] == {"entity": None, "doc": None}, \
        "a run that recorded no reasons must not report that there were none"
    assert lac.ceiling(legacy)["labels_unofferable_detail"] == {"entity": None,
                                                                "doc": None}


# ── #1938: the offered-only reading reaches the baseline block and the page ───

#: The four #1823 figures #1938 carries into `summary.overall.label_agreement`. The
#: all-gold rate stays the #654 veto figure; these two pairs are the reading that
#: tells a cap artefact from a labelling disagreement. The block has carried the
#: offered-only DENOMINATOR (`entity_labels_offered`) since #1823 without its rate or
#: its numerator, so nothing downstream of this JSON could say which reading any
#: printed rate was — and the veto verdict is read on this page, not in the labeler's
#: own `--print`.
OFFERED_KEYS = ("entity_label_agreement_when_offered",
                "entity_labels_agreed_when_offered",
                "doc_label_agreement_when_offered",
                "doc_labels_agreed_when_offered")

#: `summary.overall.label_agreement` exactly as the 2026-09-30 nightly wrote it: 13
#: keys, no `when_offered` among them. An extract of the vault witness
#: `backlog/data/nightly-20260930-20260930-060339.json` (`wc -l` 12790), committed here
#: because the gate's HOME has no `~/obsidian` and a node that read the vault copy would
#: skip rather than pin.
WITNESS = (Path(__file__).resolve().parent / "fixtures"
           / "nightly-20260930-label_agreement.json")


def _cap_narrowed(art: dict) -> dict:
    """The same artifact with every AGREED entity gold dropped from its offered menu,
    and the two derived blocks re-stamped from the mutated queries.

    This is the shape #1823 measured on the live store — 52 of the 53 unofferable
    entity gold names were this instrument's own `ENTITY_CAP`, not a name missing from
    the namespace — and it is the only fixture that separates the two readings. With
    the shipped synthetic menu every gold is offered, so `*_when_offered` equals the
    all-gold figure and a block that merely copied the all-gold rate into the
    offered-only slot would pass; narrowed this way, the entity leg reads 0.2 all-gold
    against 0.0 offered-only. Re-stamping `agreement` and `ceiling` is what keeps
    `load_artifact`'s two recompute guards admitting the file rather than refusing an
    artifact whose stored figure no longer follows from its own rows.
    """
    for q in art["queries"]:
        agreed = [g for g in (q.get("primary_entities") or [])
                  if lac.entity_label_satisfied(g, q.get("second_entities") or [])]
        if agreed:
            q["entity_candidates"] = [
                c for c in (q.get("entity_candidates") or [])
                if not any(lac.entity_label_satisfied(g, [c]) for g in agreed)]
    art["agreement"] = lac.agreement(art)
    art["ceiling"] = lac.ceiling(art)
    return art


def _veto_page_fields(entity_all_gold: float, entity_offered: float) -> dict:
    """A measured ceiling block for the printed page.

    The doc leg is the 2026-09-29 artifact's RECORDED doc leg, copied out of
    ``WITNESS``: all-gold 0.259 over 139 gold labels (36 agreed) against 0.5714 among
    the 63 that were offered. The two entity figures are arguments because clause 4
    needs rates on both sides of 0.80, and the callers pass that artifact's recorded
    pair (0.3404 all-gold = 32/94, 0.7273 offered-only = 32/44) wherever the page is
    being read rather than the veto being probed. Every figure here is therefore a
    recorded one except the two entity rates clause 4 deliberately moves.
    """
    fields = ev._ceiling_absent_fields("unused")
    fields["ceiling"] = {"kind": lac.CEILING_KIND, "entity_hit_rate": 0.8,
                         "doc_hit_rate": 0.9, "entity_recall_avg": 0.7,
                         "doc_recall_avg": 0.8, "mrr_doc": 0.6, "ndcg10": 0.7,
                         "fact_entity_recall_avg": None}
    fields["label_agreement"] = {
        "entity_label_agreement": entity_all_gold,
        "entity_label_agreement_when_offered": entity_offered,
        "doc_label_agreement": 0.259,
        "doc_label_agreement_when_offered": 0.5714,
        "entity_labels": 94, "entity_labels_agreed": 32,
        "entity_labels_agreed_when_offered": 32, "entity_labels_offered": 44,
        "doc_labels": 139, "doc_labels_agreed": 36,
        "doc_labels_agreed_when_offered": 36, "doc_labels_offered": 63,
        "labeler": {"model": DJEV_IDENTITY["model"],
                    "endpoint": DJEV_IDENTITY["endpoint"]},
        "entity_disagreements": [], "doc_disagreements": []}
    return fields


def _verdict_line(text: str) -> str:
    """The agreement verdict line of a printed page — both readings have to sit on
    that one line, so a test that searched the whole page could be satisfied by the
    offered-only figure turning up anywhere else on it."""
    hits = [ln for ln in text.splitlines()
            if ln.strip().startswith("entity_label_agreement=")]
    assert len(hits) == 1, f"expected exactly one agreement verdict line, got {hits}"
    return hits[0]


def test_the_emitted_block_carries_the_offered_only_rate_and_numerator(tmp_path,
                                                                       monkeypatch):
    """Clause 1: `summary.overall.label_agreement` carries both readings, per leg.

    Until now the offered-only rate existed only inside `label_agreement_ceiling
    --print`. The baseline JSON carried `entity_labels_offered` — 44 on the 2026-09-29
    artifact — with neither `entity_label_agreement_when_offered` (0.7273) nor its
    numerator (32), while the veto line printed the all-gold 0.3404 with nothing beside
    it. Each value is asserted against `lac.agreement()` over the very artifact the
    block was built from, so the block cannot invent a number, and against a menu
    narrowed by the cap, so it cannot copy the all-gold rate into the offered-only slot
    either.
    """
    art = _cap_narrowed(_synthetic_artifact())
    _write(art, tmp_path)
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(tmp_path))
    fields = ev.ceiling_context(_synth_corpus())
    la = fields["label_agreement"]
    fresh = lac.agreement(lac.load_artifact(
        directory=tmp_path,
        expect_labels_sha256=lac.labels_sha256(_synth_corpus())))
    for key in OFFERED_KEYS:
        assert key in la, f"{key} absent from the block: to the next reader an " \
                          "absent key and a measured zero are the same reading"
        assert la[key] == fresh[key], (
            f"{key}: block says {la[key]!r}, the artifact's own rows compute "
            f"{fresh[key]!r}")
    assert (la["entity_label_agreement"],
            la["entity_label_agreement_when_offered"]) == (0.2, 0.0), (
        "this fixture only tests clause 1 while the two readings differ: 1 of 5 gold "
        "labels agreed, and that label's name was outside the narrowed menu")
    assert (la["entity_labels_agreed"], la["entity_labels_agreed_when_offered"],
            la["entity_labels_offered"]) == (1, 0, 4), (
        "the numerator that belongs to the offered-only denominator, not the "
        "all-gold one beside it")
    # And in the WRITTEN bytes, which is the artefact the acceptance names: the nightly
    # serialises this block with `json.dump` and the next reader opens the file, so a
    # key that exists only in the in-process dict never reached anyone.
    summary = ev.summarize(_printed_records(3, 1))
    summary["overall"].update(fields)
    written = tmp_path / "written-baseline.json"
    written.write_text(json.dumps({"summary": summary}), encoding="utf-8")
    on_disk = json.loads(written.read_text(encoding="utf-8"))["summary"]["overall"]
    for key in OFFERED_KEYS:
        assert key in on_disk["label_agreement"], (
            f"{key} did not survive the write into summary.overall.label_agreement")
    assert on_disk["label_agreement"]["entity_label_agreement_when_offered"] == 0.0


def test_an_artifact_stored_without_them_gets_them_back_filled_not_nulled(tmp_path,
                                                                          monkeypatch):
    """Clause 2: the shape of every artifact on disk today.

    `label-agreement-20260929-005508.json` — the only one on this box — predates #1823
    and stores none of the four keys. So a copy written as a raw
    `art["agreement"][key]` raises KeyError on tonight's nightly, and one written as
    `.get(key)` emits a null for the very reading the verdict line now prints beside the
    veto figure. `lac._agreement_for_print` fills ONLY the absent keys, by deterministic
    recomputation over the stored rows with no engine call, which is the same
    measurement the labeler would have written rather than a new one.
    """
    art = _cap_narrowed(_synthetic_artifact())
    for key in OFFERED_KEYS:
        art["agreement"].pop(key)
    _write(art, tmp_path)
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(tmp_path))
    fields = ev.ceiling_context(_synth_corpus())
    la = fields["label_agreement"]
    for key in OFFERED_KEYS:
        assert la.get(key) is not None, (
            f"{key} came back {la.get(key)!r}; the labeler's own --print has a number "
            "here, so a null in the baseline is the asymmetry this item closes")
    assert (la["entity_label_agreement_when_offered"],
            la["entity_labels_agreed_when_offered"]) == (0.0, 0), (
        "back-filled by recomputation and not copied across: the all-gold numerator is "
        "1 on this artifact and the offered-only one is 0")


def test_the_agreement_verdict_line_names_both_readings(capsys):
    """Clause 3: the all-gold rate and the offered-only rate on the verdict's own line.

    The page is the seam: the nightly reporter reads this text, and a reader who
    copies 0.3404 off it cannot otherwise tell a labelling disagreement from
    `ENTITY_CAP` narrowing a namespace that does hold the name. Both figures have to be
    on the agreement line itself, each named by which reading it is.
    """
    ev.print_table(*_printed_summary(_veto_page_fields(0.3404, 0.7273)))
    line = _verdict_line(capsys.readouterr().out)
    assert "0.3404" in line and "0.7273" in line, line
    assert "all-gold" in line and "offered" in line, (
        f"two rates with nothing naming which is which is the original defect:\n{line}")


def test_the_veto_still_consumes_the_all_gold_rate_alone(capsys):
    """Clause 4: the offered-only figure is diagnostic only, never the veto input.

    Pinned in both directions, because one direction alone cannot say which of the two
    printed figures the sub-0.80 comparison reads: all-gold 0.72 with offered-only 0.95
    must still call the labels too ambiguous, and all-gold 0.95 with offered-only 0.55
    must still let the entity hit rate stand. #654's veto asks whether the gold can be
    trusted at all, and a gold that was never offered cannot be; relaxing it on the
    offered-only reading is a person's call (#1823 owed entry 3), not a print change.
    """
    ev.print_table(*_printed_summary(_veto_page_fields(0.72, 0.95)))
    out = capsys.readouterr().out
    assert "labels too ambiguous to call it a retrieval defect" in out, out
    ev.print_table(*_printed_summary(_veto_page_fields(0.95, 0.55)))
    out2 = capsys.readouterr().out
    assert "labels hold; the entity hit rate stands as a retrieval result" in out2, out2
    assert "too ambiguous" not in out2, out2


def test_the_witness_block_re_derives_and_the_four_keys_are_pure_addition(tmp_path,
                                                                          monkeypatch):
    """Clause 5: the quoted figures have committed bytes behind them, and #1938 adds
    keys without moving one.

    The witness is a vault commit — `backlog/data/nightly-20260930-20260930-060339.json`,
    `wc -l` 12790, sha256 `b037d9751b243c4b…` — and no node in this repo can read it: the
    gate runs with HOME at the round home, where `~/obsidian` does not exist, so a node
    that opened the vault copy would skip, and a skipping node pins nothing. What is
    pinned here is the extract of that single block, committed in this repo and holding
    the identical values, for both halves of the clause.

      * every figure this item quotes re-derives out of the extract's own counts: entity
        32/94 = 0.3404 all-gold against 32/44 = 0.7273 offered-only, doc 36/139 = 0.259
        against 36/63 = 0.5714. That is the whole argument for keeping the all-gold rate
        as the veto figure and printing the other beside it — the doc leg moves by more
        than half again on the same 36 agreed labels;
      * the block #1938 emits is these keys plus exactly the four offered-only ones, so
        nothing a reader took off last night's baseline is missing from tonight's.
    """
    witness = json.loads(WITNESS.read_text(encoding="utf-8"))
    assert not [k for k in witness if "when_offered" in k], (
        "the extract has stopped being the pre-fix baseline it is quoted as")
    assert witness["entity_label_agreement"] == 0.3404
    assert witness["doc_label_agreement"] == 0.259
    assert round(witness["entity_labels_agreed"] / witness["entity_labels"], 4) == 0.3404
    assert round(witness["entity_labels_agreed"]
                 / witness["entity_labels_offered"], 4) == 0.7273
    assert round(witness["doc_labels_agreed"] / witness["doc_labels"], 4) == 0.259
    assert round(witness["doc_labels_agreed"]
                 / witness["doc_labels_offered"], 4) == 0.5714
    art = _synthetic_artifact()
    _write(art, tmp_path)
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(tmp_path))
    emitted = ev.ceiling_context(_synth_corpus())["label_agreement"]
    assert set(witness) <= set(emitted), (
        f"a key the 2026-09-30 baseline wrote has stopped being emitted: "
        f"{sorted(set(witness) - set(emitted))}")
    assert set(emitted) - set(witness) == set(OFFERED_KEYS), (
        "the new block is not a superset of last night's — either a key went missing or "
        f"something besides the four offered-only figures arrived: "
        f"{sorted(set(emitted) - set(witness))}")


# ── #1937: `--print` says what a wider cap does NOT recover, and who built the menu ──

_M_NS = ["Robot", "Vision System", "Raspberry Pi 5", "GPU", "Backlog"]
_M_VAULT = ["memory/entities/robot.md", "memory/entities/gpu.md", "notes/other.md"]
_M_QUERIES = [{"id": "m1", "query": "what does the robot run on",
               "expect_entities": ["Robot", "Raspberry Pi 5", "Nonexistent Entity"],
               "expect_docs": ["memory/entities/robot.md", "memory/entities/gpu.md"]},
              # No token shared with its gold, so the cap of 1 offers nothing and the
              # query is excluded — which is what makes the unofferable line print.
              {"id": "m2", "query": "which board", "expect_entities": ["Raspberry Pi 5"],
               "expect_docs": []}]


def _menu_artifact() -> dict:
    return lac.label_corpus(
        queries=_M_QUERIES, entity_names=_M_NS, vault_paths=_M_VAULT,
        labeler=lambda req: {"text": '{"entities": [1], "docs": [1]}'},
        labeler_identity={"command": "test"}, seed=7, entity_cap=1, doc_cap=1)


def _printed(art: dict, capsys) -> str:
    lac.print_summary(art)
    return capsys.readouterr().out


def test_the_unofferable_line_states_what_stays_unoffered_uncapped(capsys):
    """Clause 2. The line used to end at the outside_cap / absent split, and the
    module said a wider cap "converts those labels back into measurements" — true
    only at cap = namespace. It now states the count no cap recovers and the rungs
    between, while the two existing counts keep their meaning and their values."""
    art = _menu_artifact()
    detail = art["ceiling"]["labels_unofferable_detail"]["entity"]
    assert (detail["outside_cap"], detail["absent_from_namespace"]) == (2, 1), detail
    assert art["ceiling"]["excluded"]["entity"] == ["m2"]
    out = _printed(art, capsys)
    line = next(l for l in out.splitlines() if l.startswith("  labels_unofferable (entity)"))
    assert "of 3 unofferable in total (1 absent from the namespace)" in line, line
    assert "1 remain unoffered even with the ranking uncapped" in line, line
    assert "offered 1/4 at cap 1, 3/4 at cap 8, 3/4 uncapped" in line, line
    assert "hidden by the builder's order, not by the cap" in line, line
    assert "Raising it is the knob that turns them back into measurements" not in out

    # An artifact that predates the block does not invent a ladder.
    legacy = {k: v for k, v in art.items() if k not in ("offered", "menu_builder")}
    old = _printed(legacy, capsys)
    line = next(l for l in old.splitlines() if l.startswith("  labels_unofferable (entity)"))
    assert "1 remain unoffered even with the ranking uncapped" in line, line
    assert "unrecorded by this artifact" in line and "at cap 8" not in line, line


def test_the_artifact_and_the_page_name_the_menu_builder(capsys):
    """Clause 5. The builder's identity is recorded beside `caps` and printed, so a
    ceiling made by another builder cannot be read as comparable with one made by
    this one — and the one artifact on disk, which predates the key, says so."""
    art = _menu_artifact()
    assert art["menu_builder"] == lac.MENU_BUILDER == "query-token-overlap/v1"
    out = _printed(art, capsys)
    assert "menu builder: query-token-overlap/v1   caps entity=1 doc=1" in out, out

    other = dict(art, menu_builder="alias-expanded/v1")
    assert "menu builder: alias-expanded/v1" in _printed(other, capsys)

    legacy = {k: v for k, v in art.items() if k != "menu_builder"}
    old = _printed(legacy, capsys)
    assert "menu builder: unrecorded" in old and "query-token-overlap/v1" in old, old


# ── #2358: the pair audit on the counterfactual line, out of the query total ──

def _cf_page(overall_extra: dict, capsys, *, n: int = 4) -> str:
    """The printed `counterfactual:` line for a page carrying `overall_extra`."""
    records, summary = _printed_summary(overall_extra, n=n)
    ev.print_table(records, summary)
    return next(ln for ln in capsys.readouterr().out.splitlines()
                if ln.strip().startswith("counterfactual:"))


def test_the_pair_audit_prints_beside_moved_pinned_over_its_own_denominator(capsys):
    """`unverified=x/M` shares the counterfactual line but not its denominator.

    `moved` and `pinned` divide over this run's queries (4 here); the audit divides
    over the 39 entity-axis swaps in the COMMITTED plan, a number no query count
    changes. Rendering it as `2/4` would fold a property of the instrument into the
    run's population — the exact `POPULATION_MISMATCH` shape this file exists to
    police, and the reason the ceiling block puts both n's on the metric's own line
    instead of dividing across two populations. So 4 and 39 both appear on the line,
    39 only beside `unverified=`, and no `x/4` form of the count exists anywhere.
    """
    fields = ev._ceiling_absent_fields("unused")
    fields.update({"counterfactual_moved_rate": 0.5, "counterfactual_n_moved": 2,
                   "counterfactual_pinned_rate": 0.25, "counterfactual_n_pinned": 1,
                   "counterfactual_n_unobserved_pins": 0,
                   "counterfactual_unverified_pairs": 2,
                   "counterfactual_axis_size": 39})
    line = _cf_page(fields, capsys, n=4)
    assert "moved=" in line and "pinned=" in line, line
    assert "unverified=2/39" in line, line
    assert line.index("pinned=") < line.index("unverified="), (
        f"the audit belongs beside the two rates, not on a line of its own: {line}")
    # The run's own denominator on this page is 4, and the audit never borrows it:
    # `moved`'s `n=2/4` is over queries, the audit's `/39` is over frozen pairs.
    assert "(n=2/4)" in line, f"fixture: this page's query total is 4: {line}"
    assert line.count("/39") == 1, line
    assert "unverified=2/4" not in line, line


def test_an_unaudited_pair_count_prints_absent_and_never_zero(capsys):
    """Both keys null ⇒ the page says `unverified=absent`, never `0/…`.

    Null means the alias table could not be opened — the automod-worktree case, and
    any machine whose derived store was never built. `0/0` on that page would read
    as a rebuild that kept every pair, which is the reading that let fourteen unfair
    swaps sit unseen for 12 days in August 2026, so the absence gets its own word and
    a zero is never reachable from a null. A MISSING key (a baseline written before
    #2358, an artifact from the field's own history) takes the same rendering: no
    field is not a measurement of zero either.
    """
    fields = ev._ceiling_absent_fields("unused")
    fields.update({"counterfactual_moved_rate": 0.5, "counterfactual_n_moved": 2,
                   "counterfactual_pinned_rate": 0.25, "counterfactual_n_pinned": 1,
                   "counterfactual_n_unobserved_pins": 0})
    null_line = _cf_page(dict(fields, counterfactual_unverified_pairs=None,
                              counterfactual_axis_size=None), capsys, n=4)
    assert "unverified=absent" in null_line, null_line
    assert "unverified=0" not in null_line and "0/0" not in null_line, null_line

    missing_line = _cf_page(fields, capsys, n=4)
    assert "unverified=absent" in missing_line, missing_line


# ── #2485: the emitted block names the instrument behind the divisor, and its age ──

#: The one artifact on disk as of 2026-10-09 is `label-agreement-20260929-005508.json`,
#: stamped `2026-09-29T00:55:08.374936+00:00`, and it carries no `menu_builder` key
#: while the writer has emitted one since #1937. The nightly that consumed it,
#: `nightly-20261009-20261009-060422.json`, ran at 13:04:22Z on 2026-10-09 — ten whole
#: days later. Those two stamps are used verbatim below so the arithmetic pinned here
#: is the arithmetic the nightly actually does.
_LIVE_RAN_AT = "2026-09-29T00:55:08.374936+00:00"
_LIVE_RUN_AT = "2026-10-09T13:04:22.835855+00:00"


def _iso(stamp: str):
    from datetime import datetime
    return datetime.fromisoformat(stamp)


def _stamped_artifact(tmp_path, **mutate) -> dict:
    """A real artifact carrying the live artifact's timestamp, on disk, env-pointed."""
    art = _synthetic_artifact(**mutate)
    art["ran_at"] = _LIVE_RAN_AT
    _write(art, tmp_path)
    return art


def test_the_ceiling_block_names_the_builder_that_made_the_divisor(tmp_path, monkeypatch):
    """Clause 1, recorded half. The artifact has named its builder since #1937 and the
    instrument's own `--print` has printed it since then; the emitted block never
    carried it, so `summary.overall` could not say which instrument made the divisor
    its ratios divide by."""
    art = _stamped_artifact(tmp_path)
    assert art["menu_builder"] == lac.MENU_BUILDER == "query-token-overlap/v1"
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(tmp_path))
    fields = ev.ceiling_context(_synth_corpus(), now=_iso(_LIVE_RUN_AT))
    assert fields["ceiling"]["menu_builder"] == "query-token-overlap/v1", (
        "the builder name must travel out of the artifact into the baseline verbatim, "
        "not be re-derived from whatever this checkout's MENU_BUILDER constant says — "
        "a ceiling re-based by a future builder would otherwise read as this one")
    assert ev.MENU_BUILDER_NOTE not in (fields.get("ceiling_notes") or {}), (
        "an artifact that names its builder must not carry the unverified-builder "
        "warning: the note is the predating state, not a standing caption")


def test_a_ceiling_from_another_builder_is_recorded_as_that_builder(tmp_path, monkeypatch):
    """The identity field reports the artifact, not the constant. `alias-expanded/v1`
    is a real builder name `test_the_artifact_and_the_page_name_the_menu_builder`
    above uses for the same purpose, so the two nodes cannot drift apart."""
    art = _stamped_artifact(tmp_path)
    art["menu_builder"] = "alias-expanded/v1"
    _write(art, tmp_path)
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(tmp_path))
    fields = ev.ceiling_context(_synth_corpus(), now=_iso(_LIVE_RUN_AT))
    assert fields["ceiling"]["menu_builder"] == "alias-expanded/v1"


def test_an_artifact_that_predates_the_key_emits_null_and_survives_the_round_trip(
        tmp_path, monkeypatch):
    """Clause 1, unrecorded half, across the seam the acceptance check is written
    against: `menu_builder` must be PRESENT AND NULL in the written JSON. An absent
    key and a null one are the same reading to a tool that only checks membership, and
    the whole subject of this block is that an unmeasured ceiling must not read as a
    measured one."""
    art = _stamped_artifact(tmp_path, menu_builder=_DROP)
    assert "menu_builder" not in art
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(tmp_path))
    fields = ev.ceiling_context(_synth_corpus(), now=_iso(_LIVE_RUN_AT))
    assert "menu_builder" in fields["ceiling"]
    assert fields["ceiling"]["menu_builder"] is None
    path = tmp_path / "nightly-menu-builder.json"
    path.write_text(json.dumps({"summary": {"overall": fields}}), encoding="utf-8")
    o = json.loads(path.read_text(encoding="utf-8"))["summary"]["overall"]
    assert "menu_builder" in o["ceiling"] and o["ceiling"]["menu_builder"] is None, (
        "`null` dropped on the way to disk is a missing field again")
    assert o["ceiling"]["artifact_age_days"] == 10, (
        "the age is the other half of what makes this block readable without "
        "re-opening the artifact, and the only written-file nodes that used to "
        "cover that field are gated behind LLOYD_CI, which nothing on this box sets")


def test_the_ceiling_block_carries_the_artifact_age_in_whole_days(tmp_path, monkeypatch):
    """Clause 2. The 2026-10-09 triage had to do this subtraction by hand to notice the
    divisor it was dividing by was ten days old; it is now a field."""
    _stamped_artifact(tmp_path)
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(tmp_path))
    age = ev.ceiling_context(_synth_corpus(),
                             now=_iso(_LIVE_RUN_AT))["ceiling"]["artifact_age_days"]
    assert age == 10, f"the live gap is 10 days 12:09:14; got {age!r}"
    assert isinstance(age, int) and not isinstance(age, bool)
    # Same instant is zero days, not null: zero is a measured "brand new".
    assert ev.ceiling_context(_synth_corpus(), now=_iso(_LIVE_RAN_AT)
                              )["ceiling"]["artifact_age_days"] == 0
    # A run one minute after the artifact is a sub-day gap: whole days, so 0.
    from datetime import timedelta
    assert ev.ceiling_context(_synth_corpus(), now=_iso(_LIVE_RAN_AT) + timedelta(minutes=1)
                              )["ceiling"]["artifact_age_days"] == 0
    # The clamp, on the branch that needs it: an artifact stamped AFTER this run.
    # Clock skew or a hand-edited stamp makes the gap negative, and -1 is
    # indistinguishable from a subtraction bug, so a negative gap reads as 0.
    late = _synthetic_artifact()
    late["ran_at"] = (_iso(_LIVE_RUN_AT) + timedelta(minutes=1)).isoformat()
    _write(late, tmp_path / "late")
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(tmp_path / "late"))
    assert ev.ceiling_context(_synth_corpus(),
                              now=_iso(_LIVE_RUN_AT))["ceiling"]["artifact_age_days"] == 0
    # And the default clock: an artifact minted moments ago is zero days old.
    fresh = _synthetic_artifact()
    _write(fresh, tmp_path / "fresh")
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(tmp_path / "fresh"))
    assert ev.ceiling_context(_synth_corpus())["ceiling"]["artifact_age_days"] == 0


def test_an_unreadable_timestamp_ages_to_none_and_never_to_zero(tmp_path, monkeypatch):
    """`_artifact_age_days` is a reporter, not a gate: a stamp it cannot parse is
    reported as unmeasured. 0 would claim a divisor minted this second."""
    assert ev._artifact_age_days(None) is None
    assert ev._artifact_age_days("") is None
    assert ev._artifact_age_days("yesterday") is None
    # A naive stamp in a machine-facing payload means UTC, so it is read as UTC.
    from datetime import datetime, timezone
    assert ev._artifact_age_days("2026-09-29T00:55:08", now=datetime(
        2026, 10, 9, 13, 4, 22, tzinfo=timezone.utc)) == 10
    _stamped_artifact(tmp_path)
    (tmp_path / "label-agreement-20260924-000000.json").write_text(
        json.dumps(dict(json.loads((tmp_path / "label-agreement-20260924-000000.json")
                                   .read_text(encoding="utf-8")), ran_at="garbage")),
        encoding="utf-8")
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(tmp_path))
    assert ev.ceiling_context(_synth_corpus(),
                              now=_iso(_LIVE_RUN_AT))["ceiling"]["artifact_age_days"] is None


def test_an_artifact_without_the_builder_key_puts_the_regeneration_command_in_the_notes(
        tmp_path, monkeypatch):
    """Clause 3. The #654 veto has fired on every nightly since 2026-09-29 without one
    word about what would retire it, because the notes carried only per-metric
    population-mismatch reasons. The note has to survive `_normalize_against_ceiling`,
    which writes into the same dict by `setdefault` — that shared dict is the seam."""
    _stamped_artifact(tmp_path, menu_builder=_DROP)
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(tmp_path))
    fields = ev.ceiling_context(_synth_corpus(), scored_ids=[q["id"] for q in
                                                             _synth_corpus()],
                                now=_iso(_LIVE_RUN_AT))
    note = fields["ceiling_notes"][ev.MENU_BUILDER_NOTE]
    assert "unverified" in note, note
    assert ("cd ~/lloyd && .venvs/lloyd/bin/python eval/label_agreement_ceiling.py "
            "--engine djev") in note, (
        "the note must name a command that runs today: `--engine secondary` refuses "
        "while secondary_enabled is false, and the on-disk ceiling is djev's")
    assert "menu_builder" in note, note
    overall = ev.summarize([dict(r, id=q["id"]) for r, q in
                            zip(_printed_records(5, 2), _synth_corpus())])["overall"]
    ev._normalize_against_ceiling(fields, overall)
    assert ev.MENU_BUILDER_NOTE in fields["ceiling_notes"], (
        "the per-metric notes were written into a dict that replaced the provenance one")
    # #2406's bound is "a note key names a metric a reader can look up", not "a metric the
    # printed page has a line for": since #4603 the seven metrics the ceiling never covers
    # carry reasons too, keyed by their own metric name and reachable from the JSON. The
    # printed page still shows notes for only the seven `METRICS` it prints a line per, so
    # those seven reasons are for a tool reading the artifact, not for the nightly page.
    for metric, reason in fields["ceiling_notes"].items():
        if metric != ev.MENU_BUILDER_NOTE:
            assert metric in ev.CI_METRICS, (
                f"{metric!r} is neither a metric nor the provenance slot; a stray key "
                "here would never be printed and never be found")


def test_predating_the_builder_key_cannot_blank_the_agreement(tmp_path, monkeypatch):
    """Clause 4. Exactly four states null a ceiling (no artifact; stub labeler;
    `labels_sha256` mismatch; stored agreement that does not recompute —
    the states `ceiling_context`'s own docstring enumerates under its Four states it
    distinguishes heading), and a missing provenance key is deliberately not a
    fifth: it would take the raw agreement down with it, which is the reading the veto
    consumes. So the identity fields are a pure addition: the whole `ceiling` block
    and both agreement figures are identical once the two new fields are stripped."""
    recorded = _stamped_artifact(tmp_path)
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(tmp_path))
    corpus = [dict(q) for q in _synth_corpus()]
    before = ev.ceiling_context(corpus, now=_iso(_LIVE_RUN_AT))
    # One artifact at a time in the same directory: `_stamped_artifact` writes over the
    # fixed filename `_write` uses, so the second call REPLACES the file instead of
    # leaving a newer one for `newest_artifact` to pick.
    _stamped_artifact(tmp_path, menu_builder=_DROP)
    after = ev.ceiling_context(corpus, now=_iso(_LIVE_RUN_AT))
    agree = lac.agreement(recorded)
    for leg in ("entity_label_agreement", "doc_label_agreement"):
        assert after["label_agreement"][leg] == agree[leg] == \
            before["label_agreement"][leg], leg
    assert after["ceiling"]["kind"] == lac.CEILING_KIND, (
        "the ceiling went null on an artifact that only lost a provenance key")
    strip = {"menu_builder", "artifact_age_days"}
    assert ({k: v for k, v in after["ceiling"].items() if k not in strip}
            == {k: v for k, v in before["ceiling"].items() if k not in strip}), (
        "something besides the two identity fields moved, and the added provenance is "
        "no longer a pure addition")
    for metric in METRICS:
        assert after[f"{metric}_normalized"] == before[f"{metric}_normalized"], metric
        assert after[f"{metric}_ceiling_kind"] == before[f"{metric}_ceiling_kind"], metric


# ── #4050: the refused node's coverage, and the line numbers `architecture/` cites ──

#: Every `eval/run_eval.py:N` citation `architecture/*.md` makes, with the fragment each
#: one is standing in for. The numbers were written against a 2,735-line file —
#: `git show 15bc6fc5:eval/run_eval.py | wc -l` and `git show 116e25df:… | wc -l` are both
#: 2,735 — and `tests/test_eval_scorer.py::test_the_doc_s_citation_still_lands_on_the_conjunction`
#: already content-checks the first. This file's own change is the second writer to that
#: file, so the same property is asserted here for the whole set.
CITED_PROSE_LINES: list[tuple[int, str]] = [
    (128, "def _corpus_provenance"),        # architecture/retrieval.md:87
    (2844, '"matches_production_defaults": ('),  # architecture/autonomy-jobs.md:1303
    (3097, "EVAL_BASELINES_DIR"),           # architecture/measurement.md:38
]


def test_the_harness_stays_line_count_neutral_for_cited_prose():
    """#4050: naming the fix in the REPORT must not move a line `architecture/` cites.

    The first shape of this change added fifteen lines to `eval/run_eval.py` — a docstring
    and a three-line dict entry — and the suite went red on
    `test_the_doc_s_citation_still_lands_on_the_conjunction`, because
    `architecture/autonomy-jobs.md:1274` cites `eval/run_eval.py:2702` for the knob
    conjunction and 2702 had become `djev_rerank`. The doc bucket is not editable from a
    `code` round, so the cheaper and better instrument is the code: the refused `ceiling`
    node gains its `remediation` in one changed line, and the prose that carries the
    rationale lives in `eval/label_agreement_ceiling.py`, the module that owns the
    command. A round that genuinely has to move the harness re-numbers the citations in
    `architecture/` AND this list, in the commit that does it.

    #4399 is such a round: the `skills_search` nightly arm put 156 lines above the
    conjunction (the `score_skill_arm`/`attach_skill_arm`/`skill_arm_line` block, its
    constants, the `--skill-arm` declaration and the `main()` call), so both citations
    moved — 2702→2844 and 2947→3097 — and the two `architecture/` pages were re-numbered
    in the same commit as this list, which is the only order in which the rule holds.

    #4285 took the third road: its edits above `main` are line-for-line replacements and
    its new helpers (`ceiling_population` and its three companions) are appended after
    `main`, so no cited line moved and only the total below did (3,131 → 3,218). #4297
    did the same with the refused-ceiling escalation: one call below the baseline write
    (line 3097, the last line cited) and the function after `main` (3,218 → 3,301).
    #4033 (2026-11-26) took it too: `--linked-notes` is five line-for-line edits above
    `main` and its helpers are appended after it (3,301 → 3,348). #4603 took the road a
    fourth time: its five edits above `main` are each line-for-line (the silent `continue`
    becomes one call, `ceiling_context` and `_ceiling_absent_fields` chain one attach each,
    and the two literals `0.80` become `lac.AGREEMENT_VETO`), and the three constants plus
    four helpers that build the veto record and the null-ratio reasons are appended after
    `main` (3,348 → 3,482), so no `architecture/` citation moved and only this total did.
    #4702 took it a fifth time on 2026-11-29: the paraphrase-invariance arm is TWO lines of
    behaviour above the last cited line — the `_attach_paraphrase_arm` call shares the
    `records.append(rec)` line with a `;`, and the published `**_paraphrase_arm_fields(...)`
    expansion sits where the two-line `counterfactual_n_unobserved_pins` ternary was joined
    into one — and its constants and three helpers are appended after `main` (3,482 → 3,578).
    #4701 took it a sixth time the same day, on top of that total: the gold-set lexical-leakage
    block is 284 lines appended after `main`, and its four edits above it are line-for-line
    (the `indexed_paths` body becomes a projection of `served_document_pairs`, `gold_docs_unreturnable`
    gains a keyword-only `pool=`, the `summarize` gold block becomes one `overall.update(...)`
    behind the same comment, and `print_table` prints two gold-side lines where it printed one),
    so 3,578 → 3,862 and no `architecture/` citation moved.
    #4715's absent-arm streak appended after `main` the same way again (3,862 → 3,950), and
    #4821's `ceiling_breach` constant, `_publish_ratio_and_breach` and `AMBIGUOUS_BAND_VERDICT`
    went after `main` too (3,950 → 4,000): above that line its diff is two single-line swaps —
    the ratio publication becomes one call, and the ambiguous-band verdict becomes a name — so
    `:128`, `:2844` and `:3097` still point where they should.
    #4888 took the same road a seventh time on 2026-12-05: the `--djev-scan` arm is its
    eight `DJEV_SCAN_*` constants and ten helpers (`_djev_scan_n`, `add_djev_scan_arg`,
    `djev_scan_requested`, `_djev_scan_store`, `djev_scan_candidates`,
    `djev_scan_resolve`, `_djev_scan_default_ask`, `_djev_scan_label`, `djev_scan_ask`,
    `attach_djev_scan_arm`) appended after `main` and above the entry guard, so the
    CLI path sees them, and its diff above the last cited line is eight hunks that are
    each one line for one line — the signature's new `djev_scan: int = 0` shares
    `counterfactual`'s line, the per-query loop's `attach_djev_scan_arm` call shares the
    `records.append(rec)` line with a `;`, `build_parser` returns on the same line as
    `add_djev_scan_arg(ap)`, and the config field and the parity term each ride a line
    that already existed. The review rung then refused its first commit for a verdict
    reader that scored `"true"` where `app/djev.py:307` emits `"yes"`, and that repair —
    the two `_DJEV_SCAN_YES`/`_DJEV_SCAN_NO` constants, the record's `other` and
    `no_response` fields, and a resolver seam that canonicalises once per name — is every
    line of the further growth, still inside the same appended block (4,000 → 4,331).
    Every `architecture/` citation therefore still lands, and only this total moved.
    """
    lines = SCRIPT.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4331, (
        f"eval/run_eval.py is {len(lines)} lines, not the 4,331 #4888 left it at by appending its "
        "`--djev-scan` arm's constants and helpers after `main` — its eight edits above the last "
        "cited line are each one line for one line — on top of the 4,000 #4821 left it at by appending its "
        "`ceiling_breach` constant and helper after `main` — the two edits above that line are "
        "single-line swaps — on top of the 3,950 #4715 left it at by appending "
        "the absent-arm streak after `main`, on top of the 3,862 #4701 left it at by "
        "appending its 284-line gold-leakage block after `main`, on top of the 3,578 #4702 "
        "left (every `architecture/` line citation and this list were "
        "re-numbered to 3,131 on 2026-11-25, when #4399's "
        "skills_search arm grew it from the 2,975 #4404's episodic-floor leg had reached "
        "on 2026-11-20 (from 2,735 before that) — behaviour, not prose, so the rule was "
        "the re-number this node documents rather than line-neutrality). Re-number in the "
        "one commit that moves the harness again, or make the change line-neutral like "
        "#4050's")
    for n, fragment in CITED_PROSE_LINES:
        assert fragment in lines[n - 1], (
            f"architecture/ cites eval/run_eval.py:{n} for {fragment!r} and that line "
            f"reads {lines[n - 1]!r}")


def test_every_refused_ceiling_node_names_the_invocation_and_its_owner(tmp_path, monkeypatch):
    """Clause 2's coverage, across the refusals rather than only the one in production.

    `ceiling_context` funnels every `ArtifactRefused` through `_ceiling_absent_fields`, and
    the refusals differ in what a reader must DO next: no artifact on the box at all, a gold
    that moved under an artifact that exists, and a stub artifact that must not be read as a
    measurement. The last is the interesting one — its own fix is the `--allow-stub-ceiling`
    flag, so a node naming only the labeler command would send a reader to re-label when the
    real choice is a deliberate one-off exemption. All three carry the same command and the
    same statement of who may run it, and `kind` is null in all three: naming the fix does
    not promote a refused ceiling.
    """
    corpus = _synth_corpus()

    # 1. No artifact at all: an empty directory behind OUT_DIR_ENV.
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(empty))
    states = {"no artifact": ev.ceiling_context(corpus)}

    # 2. The gold moved under an artifact that exists.
    moved = tmp_path / "moved"
    moved.mkdir()
    _write(_synthetic_artifact(entity_labels="moved"), moved)
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(moved))
    states["gold moved"] = ev.ceiling_context(corpus)

    # 3. A stub artifact, and the run does not claim the exemption.
    stub = tmp_path / "stub"
    stub.mkdir()
    _write(_synthetic_artifact(kind="stub"), stub)
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(stub))
    states["stub read as a measurement"] = ev.ceiling_context(corpus)

    for name, got in states.items():
        assert got["ceiling"]["kind"] is None, f"{name} produced a ceiling"
        rem = got["ceiling"]["remediation"]
        assert rem and rem["command"] == lac.LABELER_REMEDIATION_COMMAND, (
            f"{name}: a baseline reader with no way to find the fix")
        assert "eval/label_agreement_ceiling.py --engine" in rem["command"], (
            f"{name}: the command without its engine argument cannot be run")
        assert "person" in rem["authorisation"].lower(), (
            f"{name}: a remediation that does not say who may run it reads as a nightly "
            "step that got skipped")
    # The stub refusal still points at its own flag as well: the remediation node is in
    # addition to that reason, never instead of it.
    assert "allow-stub-ceiling" in states["stub read as a measurement"]["ceiling"]["reason"]


# ── #4192: the folder read keeps every token and keeps its skip ───────────────
#
# Widening a reader can always be done by weakening it, so the two nodes below are the
# difference between the two: a token that lives only in a sibling still satisfies the
# ceiling node, and a missing vault is still a skip rather than a pass. Both run on a folder
# in `tmp_path` — the live vault holds one file today, so it can show neither. The
# section-scoped half of the widening (a keyword under the WRONG heading must not count) is
# pinned where the section helper lives, in
# `tests/test_retrieval_eval_skill_ci_contract.py`; this module's ceiling node always made
# a whole-file claim about four tokens, and a whole-file claim is what it still grades.

#: One `SKILL.md` in the shape #4190's spill leaves: the headings and a pointer remain, the
#: Step 2b prose — with two of the four tokens — lives in the sibling.
_SPILL_MAIN = """# retrieval-eval

## Step 2b: Read each number against the gold-side ceiling (#654)
The ceiling and the veto are specified in `step2b-detail.md`.

## Notes
`anchorless` is the seed-side ceiling, a different thing. 0.80 appears here too, as a
historical note about another number.
"""

_SPILL_STEP2B = """## Step 2b: Read each number against the gold-side ceiling (#654)
The ceiling is `gold_label_surrogate`; below `entity_label_agreement` 0.80 the veto holds.
"""


def _spilled_folder(tmp_path: Path, siblings: dict[str, str]) -> Path:
    folder = tmp_path / "skills" / "retrieval-eval"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(_SPILL_MAIN, encoding="utf-8")
    for name, body in siblings.items():
        (folder / name).write_text(body, encoding="utf-8")
    return folder


def test_a_spilled_ceiling_token_still_names_the_ceiling(tmp_path, monkeypatch):
    """Clause 5: the real ceiling node, run against a folder whose tokens are split.

    This calls `test_the_skill_names_the_ceiling_and_the_veto` itself, with this module's two
    paths pointed at the throwaway folder — not at the reader helper, which would stay green
    while the node still opened one file. An earlier shape of this node asserted against
    `skill_folder_text(folder)` and did exactly that; measured, reverting the node's own read
    to `SKILL.read_text()` failed nothing until this shape was in place.

    All four of the node's tokens are here. `lac.CEILING_KIND` (`gold_label_surrogate`) and
    `entity_label_agreement` live only in the sibling, `0.80` in the sibling and in
    `## Notes`, and `anchorless` only in `SKILL.md` — so the node passes on the folder and
    would fail on either file alone, from two directions.
    """
    folder = _spilled_folder(tmp_path, {"step2b-detail.md": _SPILL_STEP2B})
    main = (folder / "SKILL.md").read_text(encoding="utf-8")
    assert "gold_label_surrogate" not in main and "entity_label_agreement" not in main, (
        "the throwaway spill kept the tokens in `SKILL.md`, so nothing below is graded")
    assert "anchorless" in main and "anchorless" not in _SPILL_STEP2B, (
        "the fixture's `SKILL.md`-only token moved, so a one-file read would pass")
    monkeypatch.setattr(_SELF, "SKILL_DIR", folder)
    monkeypatch.setattr(_SELF, "SKILL", folder / "SKILL.md")
    test_the_skill_names_the_ceiling_and_the_veto()


def test_no_vault_still_skips_the_ceiling_node(tmp_path, monkeypatch):
    """Clause 5's other half: the widening did not turn the skip arm into a pass.

    The real node is called, with this module's two paths pointed at an empty folder —
    `pytest.skip` inside it surfaces as `Skipped` here, which is the whole assertion. A
    version of this node catching `FileNotFoundError` instead would pass while the skip was
    being replaced by an error, which is the difference this assert names.
    """
    empty = tmp_path / "no-such-skill"
    empty.mkdir()
    monkeypatch.setattr(_SELF, "SKILL_DIR", empty)
    monkeypatch.setattr(_SELF, "SKILL", empty / "SKILL.md")
    with pytest.raises(pytest.skip.Exception):
        test_the_skill_names_the_ceiling_and_the_veto()


# ── #4285: one population per ceiling ratio ──────────────────────────────────

#: The six metrics `lac.ceiling` measures (the seventh, the fact leg, is unmeasured).
CEILINGED = ("entity_hit_rate", "entity_recall_avg", "doc_hit_rate",
             "doc_recall_avg", "mrr_doc", "ndcg10")


def _goldless_corpus() -> list[dict]:
    """The synthetic corpus plus `eta`, a query with doc gold and NO entity gold — the
    row shape that makes the two populations differ on a real nightly: the run's
    scorer drops it from every entity rate (`_counts_on_leg`, #1663), the ceiling
    admits it to `ent_ok` unconditionally."""
    return _synth_corpus() + [
        {"id": "eta", "query": "which note records the overnight backup window",
         "category": "docs", "expect_entities": [],
         "expect_docs": ["knowledge/software/backup-window.md"]}]


def _artifact_over(corpus: list[dict]) -> dict:
    names = [e["expect_entities"][0] for e in corpus if e["expect_entities"]] + [
        "Inner Voice", "Knowledge Graph", "vLLM", "Whisper"]
    paths = [d["expect_docs"][0] for d in corpus] + [
        "memory/2026-09-24.md", "projects/lloyd/x.md"]
    return lac.label_corpus(
        labeler=lac.stub_labeler(),
        labeler_identity={"kind": "engine", "model": "fixture-ceiling-model",
                          "endpoint": "fixture://local"},
        queries=[dict(q) for q in corpus], entity_names=names, vault_paths=paths,
        entity_cap=len(names), doc_cap=len(paths))


def _run_records(corpus: list[dict], hits: dict[str, bool]) -> list[dict]:
    """One scored record per query, carrying the `expected` block every nightly record
    has carried since nightly-20260925, so the run's gold-bearing filter is live."""
    out = []
    for q in corpus:
        hit = hits.get(q["id"], False)
        has_ent = bool(q.get("expect_entities"))
        out.append({
            "id": q["id"], "category": q.get("category", "c"), "latency_ms": 100.0,
            "error": None,
            "expected": {"entities": list(q.get("expect_entities") or []),
                         "docs": list(q.get("expect_docs") or [])},
            "scoring": {"entity_hit": hit if has_ent else False, "doc_hit": hit,
                        "entity_recall": (1.0 if hit else 0.0) if has_ent else None,
                        "doc_recall": 1.0 if hit else 0.0,
                        "rr_doc": 1.0 if hit else 0.0, "ndcg10": 1.0 if hit else 0.0,
                        "fact_entity_recall": None, "first_doc_rank": 1}})
    return out


def _mean_over(records: list[dict], metric: str, ids: list[str]) -> float:
    by_id = {r["id"]: r for r in records}
    vals = [ev._metric_value(by_id[i], metric) for i in ids]
    return sum(vals) / len(vals)


def test_the_ceiling_states_the_exact_ids_it_averaged_each_metric_over():
    """Clause 1: `n[metric]` is reported as a population, not inferred from `excluded`.

    `eta` is in the entity leg's `ent_ok` (no entity gold to be unoffered) but scores no
    entity recall, so `entity_hit_rate` averages over it and `entity_recall_avg` does
    not — a difference `excluded` (empty here) cannot express."""
    art = _artifact_over(_goldless_corpus())
    ceil = lac.ceiling(art)
    assert set(ceil["ids"]) == set(ceil["n"]), "every metric with an n states its ids"
    for metric, n in ceil["n"].items():
        assert n == len(ceil["ids"][metric]), metric
    assert ceil["excluded"] == {"entity": [], "doc": []}
    assert "eta" in ceil["ids"]["entity_hit_rate"]
    assert "eta" not in ceil["ids"]["entity_recall_avg"]
    assert ceil["ids"]["fact_entity_recall_avg"] == []
    # Restricted to a subset, the stated ids are inside that subset.
    part = lac.ceiling(art, ids=["alpha", "eta"])
    assert part["ids"]["entity_hit_rate"] == ["alpha", "eta"]
    assert part["ids"]["entity_recall_avg"] == ["alpha"]
    assert part["n"]["entity_recall_avg"] == 1


def test_a_ratio_divides_over_the_ceilings_ids_when_they_are_a_strict_subset(
        tmp_path, monkeypatch):
    """Clauses 2 and 4: the run scored six queries, the ceiling measured five of them
    (`zeta` post-dates the artifact). Before #4285 every ratio was withheld as 6 vs 5;
    now each is the run's mean over the ceiling's five ids divided by the ceiling
    re-averaged over those same five, and that matched reading is published beside a
    headline that still carries the full six-query score."""
    corpus = _synth_corpus()
    art = _artifact_over(corpus)
    _write(art, tmp_path)
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(tmp_path))
    zeta = {"id": "zeta", "query": "which unit keeps the guardian alive",
            "category": "safety", "expect_entities": ["Guardian"],
            "expect_docs": ["knowledge/software/guardian.md"]}
    hits = {"alpha": True, "beta": True, "gamma": False, "delta": True,
            "epsilon": False, "zeta": False}
    records = _run_records(corpus + [zeta], hits)
    summary = ev.summarize(records)
    full = {m: summary["overall"][m] for m in CEILINGED}
    fields = ev.ceiling_context(corpus, scored_ids=[r["id"] for r in records],
                                records=records)
    ev._normalize_against_ceiling(fields, summary["overall"])
    summary["overall"].update(fields)
    path = tmp_path / "nightly-4285.json"
    path.write_text(json.dumps({"summary": summary}), encoding="utf-8")
    o = json.loads(path.read_text(encoding="utf-8"))["summary"]["overall"]

    ceiling_ids = lac.ceiling(art)["ids"]
    checked = 0
    for metric in CEILINGED:
        ids = ceiling_ids[metric]
        assert set(ids) < {r["id"] for r in records}, metric   # a STRICT subset
        assert o["ci95"][metric]["n"] == 6, metric
        divisor = lac.ceiling(art, ids=ids)["values"][metric]
        pop = o["ceiling_population"][metric]
        assert pop["ids"] == ids and pop["n"] == len(ids) == pop["ceiling_n"], metric
        assert pop["score"] == pytest.approx(_mean_over(records, metric, ids), abs=1e-4)
        assert pop["ceiling"] == divisor, metric
        assert o[metric] == full[metric], "the headline keeps the full-population score"
        if not divisor:
            continue        # the zero-ceiling rule answers first, as before
        assert o[f"{metric}_normalized"] is not None, metric
        assert o[f"{metric}_normalized"] == pytest.approx(
            _mean_over(records, metric, ids) / divisor, abs=1e-3), metric
        assert ev.POPULATION_MISMATCH not in (o.get("ceiling_notes") or {}).get(metric, "")
        checked += 1
    assert checked >= 2, "the fixture must leave at least the entity leg divisible"
    assert o["entity_hit_rate_normalized"] is not None


def test_the_matched_population_is_the_intersection_not_the_ceilings_set(
        tmp_path, monkeypatch):
    """The triage's finding: the ceiling's set is NOT a subset of the run's on a real
    nightly — a gold-less row (`eta`) sits in the ceiling's entity population as a hard
    zero and nowhere in the run's. The population is the intersection, and the divisor
    is re-averaged over it, so that zero leaves the ceiling too (on nightly-20261118 it
    moved `entity_hit_rate`'s divisor from 0.4364 to 0.6857)."""
    corpus = _goldless_corpus()
    art = _artifact_over(corpus)
    _write(art, tmp_path)
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(tmp_path))
    records = _run_records(corpus, {"alpha": True, "beta": True, "delta": True})
    summary = ev.summarize(records)
    fields = ev.ceiling_context(corpus, scored_ids=[r["id"] for r in records],
                                records=records)
    ev._normalize_against_ceiling(fields, summary["overall"])
    assert "eta" in lac.ceiling(art)["ids"]["entity_hit_rate"]
    pop = fields["ceiling_population"]["entity_hit_rate"]
    assert "eta" not in pop["ids"] and len(pop["ids"]) == 5
    assert pop["ceiling"] == lac.ceiling(art, ids=pop["ids"])["values"]["entity_hit_rate"]
    assert pop["ceiling"] > fields["ceiling"]["entity_hit_rate"], (
        "the gold-less hard zero left the divisor with the query it belongs to")
    assert fields["entity_hit_rate_normalized"] == pytest.approx(
        _mean_over(records, "entity_hit_rate", pop["ids"]) / pop["ceiling"], abs=1e-3)


def test_the_guard_still_withholds_a_matched_pair_whose_two_ns_differ():
    """Clause 3: the matched halves go through the #2014 guard unchanged, so a
    population entry whose two n's disagree — or whose score half cannot state its n —
    is withheld with both n's in the note rather than divided. A ceiling with no
    population entry (hand-built, or a caller without records) is judged on the full
    halves exactly as before; the two existing #2014 nodes above pin that edge."""
    fields = _ceilinged({"entity_hit_rate": 53, "doc_hit_rate": 49, "entity_recall_avg": 38})
    fields["ceiling_population"] = {
        "entity_hit_rate": {"score": 0.9, "ceiling": 0.6, "n": 35, "ceiling_n": 34,
                            "ids": []},
        "doc_hit_rate": {"score": 0.8, "ceiling": 0.7, "n": None, "ceiling_n": 42,
                         "ids": []},
    }
    ev._normalize_against_ceiling(fields, _scored(66, 79))
    for metric, (sn, cn) in {"entity_hit_rate": (35, 34), "doc_hit_rate": (None, 42)}.items():
        assert fields[f"{metric}_normalized"] is None, metric
        note = fields["ceiling_notes"][metric]
        assert note.startswith(ev.POPULATION_MISMATCH) and f"n={sn}" in note, note
        assert f"n={cn}" in note, note
    # Equal matched n's divide, over the matched halves and not the full ones.
    fields["ceiling_population"]["entity_hit_rate"]["ceiling_n"] = 35
    del fields["ceiling_notes"]
    ev._normalize_against_ceiling(fields, _scored(66, 79))
    assert fields["entity_hit_rate_normalized"] == round(0.9 / 0.6, 4)


# ── #4297: a refused gold-side ceiling reaches the daily note, once per corpus ──

def _la_today():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("America/Los_Angeles")).date()


@pytest.fixture
def daily_notes(tmp_path, monkeypatch):
    """Today's note in a scratch dir of its own, with the witness ledger beside it (both
    or neither: `app.autonomy._witness_daily_note_append` refuses the half pair)."""
    notes = tmp_path / "daily"
    notes.mkdir()
    monkeypatch.setenv("LLOYD_DAILY_NOTE_DIR", str(notes))
    monkeypatch.setenv("LLOYD_DAILY_NOTE_APPEND_LEDGER", str(tmp_path / "appends.jsonl"))
    return notes


def _refused_overall(tmp_path, monkeypatch, corpus=None) -> dict:
    """The 2026-11-14 shape: an artifact on disk whose gold moved under it."""
    art = _synthetic_artifact(entity_labels="moved")
    art_dir = tmp_path / "label-agreement"
    _write(art, art_dir)
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(art_dir))
    corpus = corpus or _synth_corpus()
    fields = ev.ceiling_context(corpus)
    assert fields["ceiling"]["kind"] is None, "the fixture must be a refused ceiling"
    records = [dict(r, id=q["id"]) for r, q in
               zip(_printed_records(len(corpus), 2), corpus)]
    summary = ev.summarize(records)
    summary["overall"].update(fields)
    return summary["overall"]


def _escalation_lines(notes: Path) -> list[str]:
    return [ln for f in sorted(notes.glob("*.md"))
            for ln in f.read_text(encoding="utf-8").splitlines()
            if ev.CEILING_ESCALATION_HEAD in ln]


def test_a_refused_ceiling_appends_one_daily_note_line_naming_both_fingerprints(
        tmp_path, monkeypatch, daily_notes):
    """Clauses 1 and 2: one line, through the shared writer and nothing else, carrying
    the artifact fingerprint, the corpus fingerprint and the remediation command."""
    import app.autonomy as autonomy

    overall = _refused_overall(tmp_path, monkeypatch)
    calls: list[str] = []
    real = autonomy.append_daily_alert_line

    def spy(body):
        calls.append(body)
        return real(body)

    monkeypatch.setattr(autonomy, "append_daily_alert_line", spy)
    assert ev.escalate_refused_ceiling(overall, _synth_corpus(),
                                       baseline="nightly-x.json") is True
    assert len(calls) == 1, calls
    assert [p.name for p in daily_notes.iterdir()] == [f"{_la_today().isoformat()}.md"], (
        "the escalation wrote somewhere other than today's note")
    lines = _escalation_lines(daily_notes)
    assert len(lines) == 1, lines
    line = lines[0]
    assert "artifact labels_sha256 deadbeefdeadbeef" in line, line
    assert f"corpus labels_sha256 {lac.labels_sha256(_synth_corpus())}" in line, line
    assert overall["ceiling"]["remediation"]["command"] == lac.LABELER_REMEDIATION_COMMAND
    assert lac.LABELER_REMEDIATION_COMMAND in line, line
    assert "nightly-x.json" in line


def test_one_corpus_is_one_line_and_a_corpus_move_is_a_second(
        tmp_path, monkeypatch, daily_notes):
    """Clause 3, across nights: the key is the corpus `labels_sha256`, read back from
    today's note and the notes before it, so a second refused night on the same corpus
    adds nothing — not even a note — and a moved corpus adds exactly one line."""
    from datetime import timedelta

    overall = _refused_overall(tmp_path, monkeypatch)
    corpus_sha = lac.labels_sha256(_synth_corpus())
    # Last night's run already told someone, in last night's note.
    yesterday = daily_notes / f"{(_la_today() - timedelta(days=1)).isoformat()}.md"
    yesterday.write_text(f"- 06:04 PST — {ev.CEILING_ESCALATION_HEAD} — corpus "
                         f"labels_sha256 {corpus_sha}\n", encoding="utf-8")
    today = daily_notes / f"{_la_today().isoformat()}.md"
    assert ev.escalate_refused_ceiling(overall, _synth_corpus()) is False
    assert not today.exists(), "a second refused night on one corpus created a note"

    yesterday.unlink()
    assert ev.escalate_refused_ceiling(overall, _synth_corpus()) is True
    assert ev.escalate_refused_ceiling(overall, _synth_corpus()) is False
    assert len(_escalation_lines(daily_notes)) == 1

    moved = _synth_corpus()
    moved[0] = dict(moved[0], expect_entities=["Inner Voice"])
    assert lac.labels_sha256(moved) != corpus_sha
    assert ev.escalate_refused_ceiling(overall, moved) is True
    lines = _escalation_lines(daily_notes)
    assert len(lines) == 2 and lac.labels_sha256(moved) in lines[1], lines


def test_a_measured_ceiling_appends_nothing_and_leaves_the_note_alone(
        tmp_path, monkeypatch, daily_notes):
    """Clause 4: neither creates today's note nor modifies an existing one."""
    art = _synthetic_artifact()
    _write(art, tmp_path / "label-agreement")
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(tmp_path / "label-agreement"))
    fields = ev.ceiling_context(_synth_corpus())
    assert fields["ceiling"]["kind"] == lac.CEILING_KIND
    today = daily_notes / f"{_la_today().isoformat()}.md"
    assert ev.escalate_refused_ceiling(fields, _synth_corpus()) is False
    assert not today.exists()
    today.write_text("- 05:00 PST — something else\n", encoding="utf-8")
    before = (today.read_bytes(), today.stat().st_mtime_ns)
    assert ev.escalate_refused_ceiling(fields, _synth_corpus()) is False
    assert (today.read_bytes(), today.stat().st_mtime_ns) == before
    # `summarize` alone (no ceiling computed) is not a refusal either.
    assert ev.escalate_refused_ceiling({"ceiling": None}, _synth_corpus()) is False
    assert (today.read_bytes(), today.stat().st_mtime_ns) == before


# ── #4603: the veto verdict in JSON, and a reason beside every null ratio ──────

#: The `CI_METRICS` keys that can never receive a divisor: the ceiling artifact's
#: `values` block carries `lac.ENTITY_METRICS` + `lac.DOC_METRICS` + `lac.UNMEASURED_METRICS`
#: — seven names — and these seven of the fourteen are not among them. Listed in full
#: because clause 2 names them individually, and because
#: `test_no_normalized_key_is_a_silent_null_whether_or_not_a_ceiling_was_computed`
#: re-derives the set from the artifact and goes red if this list and that block part.
CAPELESS = ("entity_hit_rate_retrieval_carried", "entity_hit_rate_seed_carried",
            "entity_hit_rate_fact_carried", "entity_hit_rate_graph_expanded_fact_carried",
            "entity_hit_rate_graph_neighbor_carried", "dup_slot_share",
            "superseded_slot_share")

#: The ceiling block's own bookkeeping, as opposed to the metric keys it carries a divisor
#: for. `below_veto` is one of these as of #4603, so it must never read as a metric.
_CEILING_BOOKKEEPING = ("kind", "artifact", "n", "excluded", "unmeasured",
                        "menu_builder", "artifact_age_days", "reason", "remediation",
                        BELOW_VETO_KEY)


def _measured_run(tmp_path, monkeypatch, *, disagree_on=()):
    """A whole normalised run — artifact on disk, `ceiling_context`, `summarize`, the
    division, and the JSON round trip — returned as `summary.overall` re-read from disk.

    The round trip is the seam clause 1 is written against: the veto is only useful to a
    tool that never opens the printed page, so the verdict has to survive `json.dump` into
    `summary.overall.ceiling`. `_engine_artifact` builds the artifact through the real
    labelling pass, so its agreement figure, its ceiling values and its `labels_sha256`
    are all things `load_artifact` recomputes rather than admits. No published nightly can
    stand in for this: every artifact under the baselines directory has a REFUSED ceiling
    (the gold labels moved), so a below-veto record there would be reading a refusal.
    """
    out = tmp_path / "label-agreement"
    out.mkdir(parents=True, exist_ok=True)
    art = _engine_artifact(out, disagree_on=disagree_on)
    _write(art, out)
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(out))
    ids = [q["id"] for q in _CEIL_CORPUS]
    records = [dict(r, id=q["id"]) for r, q in
               zip(_printed_records(len(ids), 2), _CEIL_CORPUS)]
    summary = ev.summarize(records)
    fields = ev.ceiling_context([dict(q) for q in _CEIL_CORPUS], scored_ids=ids,
                                records=records)
    ev._normalize_against_ceiling(fields, summary["overall"])
    summary["overall"].update(fields)
    path = tmp_path / "nightly-4603.json"
    path.write_text(json.dumps({"summary": summary}), encoding="utf-8")
    o = json.loads(path.read_text(encoding="utf-8"))["summary"]["overall"]
    assert o["ceiling"]["kind"] == lac.CEILING_KIND, (
        "the fixture's ceiling was refused, so every assertion below would be reading a "
        "refusal as a measurement")
    return o


def _metrics_the_ceiling_has_values_for(ceiling: dict) -> set:
    return {k for k in ceiling if k in ev.CI_METRICS and k not in _CEILING_BOOKKEEPING}


def test_a_sub_veto_ceiling_puts_the_verdict_and_blameable_false_in_the_baseline(
        tmp_path, monkeypatch):
    """Clause 1, sub-veto half: the #654 veto as a node a JSON reader can act on.

    The entity leg here is labelled at 0.6667 all-gold — under `AGREEMENT_VETO`, the same
    side of the line the live instrument is on today (0.3511 on
    `label-agreement-20261126-175819.json`) — so the record has to say the run is below
    veto and that its raw `entity_hit_rate` is not blameable. `sub_veto_advisory` has said
    this in prose since #1374 and `print_table`'s `_verdict` since #654; neither ever wrote
    down the threshold or the consequence anywhere a tool could read, which is why
    `git grep -i below_veto` returned nothing at the sha this item was filed at.
    """
    o = _measured_run(tmp_path, monkeypatch, disagree_on=("q-disagree",))
    assert o["label_agreement"]["entity_label_agreement"] == pytest.approx(0.6667), (
        "the fixture's all-gold entity agreement has to sit under the veto or this node is "
        "pinning the wrong state")
    rec = o["ceiling"][BELOW_VETO_KEY]
    assert rec == {
        "threshold": lac.AGREEMENT_VETO,
        "agreement_key": "entity_label_agreement",
        "below_veto": True, "blameable": False,
        "legs": {"entity": {"measured": True, "below_veto": True, "blameable": False,
                            "agreement_key": "entity_label_agreement"},
                 "doc": {"measured": False, "below_veto": None, "blameable": None,
                         "agreement_key": "doc_label_agreement"}}}, (
        "the record is the whole decision: threshold, which key was judged, the verdict and "
        "the consequence. The doc leg is null here because `doc_cap=0` measured no doc "
        "labels, and an unmeasured leg must not borrow the entity leg's excuse")
    assert rec["threshold"] == 0.80, (
        "clause 1 names 0.80: the record carries the number, not a pointer to a constant "
        "the reader would have to import")
    # The figure itself stays where it already lives. The item's own scope forbids a second
    # copy of it, and a copy is the shape that later disagrees with the original.
    assert rec["agreement_key"] == "entity_label_agreement"
    assert o["label_agreement"][rec["agreement_key"]] == pytest.approx(0.6667)
    assert [k for k, v in rec.items()
            if isinstance(v, (int, float)) and not isinstance(v, bool)] == ["threshold"], (
        "only the threshold is a number in the record: the measured agreement must not be "
        "restated here")
    assert not any(isinstance(v, (int, float)) and not isinstance(v, bool)
                   for leg in rec["legs"].values() for v in leg.values()), (
        "no leg restates the figure it was judged on either")


def test_an_at_or_above_veto_ceiling_states_that_the_run_is_not_below_veto(
        tmp_path, monkeypatch):
    """Clause 1, control half: the same record, on a labeler the run can be held to.

    A flag that only ever says `blameable: false` is not a flag. The control artifact is
    the identical three queries with a second rater that never dissents (agreement 1.0), so
    the ONLY difference between this node and the sub-veto one is which side of 0.80 the
    measured figure lands on.
    """
    o = _measured_run(tmp_path, monkeypatch)
    assert o["label_agreement"]["entity_label_agreement"] == 1.0
    rec = o["ceiling"][BELOW_VETO_KEY]
    assert rec["below_veto"] is False and rec["blameable"] is True, (
        "labels that agree leave the entity hit rate blameable, which is the whole point of "
        "the veto having an opposite")
    assert rec["legs"]["entity"] == {
        "measured": True, "below_veto": False, "blameable": True,
        "agreement_key": "entity_label_agreement"}


def test_the_veto_record_is_the_threshold_comparison_and_nulls_when_unmeasured():
    """Clause 1's boundary and its third state, at the unit that produces them.

    Three things the run-level nodes cannot reach through a labelling pass: a figure of
    exactly 0.80 is NOT below veto — the veto fires on `agreement < AGREEMENT_VETO`, the
    same comparison `print_table` performs on `_ent`; the step below it; and the unmeasured
    state every published nightly is in, where both figures are null and the record has to
    make no claim rather than default to the reassuring one.
    """
    at = ev._below_veto_record({"entity_label_agreement": lac.AGREEMENT_VETO,
                                "doc_label_agreement": 0.95})
    assert at["below_veto"] is False and at["blameable"] is True
    assert at["legs"]["doc"] == {"measured": True, "below_veto": False,
                                 "blameable": True,
                                 "agreement_key": "doc_label_agreement"}, (
        "the doc leg is judged on its own figure, not folded into the entity headline")
    under = ev._below_veto_record({"entity_label_agreement": lac.AGREEMENT_VETO - 0.01})
    assert under["below_veto"] is True and under["blameable"] is False
    for absent in (None, {}, {"entity_label_agreement": None},
                   {"entity_label_agreement": "0.35"}):
        rec = ev._below_veto_record(absent)
        assert rec["below_veto"] is None and rec["blameable"] is None, absent
        assert rec["legs"]["entity"]["measured"] is False, absent
        assert rec["threshold"] == lac.AGREEMENT_VETO, absent


def test_no_normalized_key_is_a_silent_null_whether_or_not_a_ceiling_was_computed(
        tmp_path, monkeypatch):
    """Clause 2: a null ratio always carries a reason, across all 14 `CI_METRICS` keys.

    The 2026-11-26 nightly is the witness this node exists to make impossible: 14
    `*_normalized` keys, every one null, and `ceiling_notes` holding no entry for any of
    them, because `_normalize_against_ceiling` `continue`d before writing the kind or a
    note. Seven of those keys can never receive a divisor at all, so the silent null was
    not a one-off but the permanent state of half the reported surface. The refused run is
    checked in the same node because it is the state every published baseline is actually
    in, and a reason-less null there is the same defect on 14 keys instead of 7.
    """
    measured = _measured_run(tmp_path, monkeypatch)
    assert set(CAPELESS) == set(ev.CI_METRICS) - _metrics_the_ceiling_has_values_for(
        measured["ceiling"]), (
        "CAPELESS no longer names the keys the ceiling has no value for, and clause 2 "
        "counts them")

    def _every_key_is_a_number_or_says_why(o: dict) -> None:
        notes = o["ceiling_notes"]
        silent = [m for m in ev.CI_METRICS
                  if o[f"{m}_normalized"] is None and not (notes.get(m) or "").strip()]
        assert not silent, f"{silent} publish a null ratio with no reason beside it"

    o = _measured_run(tmp_path, monkeypatch, disagree_on=("q-disagree",))
    _every_key_is_a_number_or_says_why(o)
    notes = o["ceiling_notes"]
    for metric in CAPELESS:
        assert o[f"{metric}_normalized"] is None, (
            f"{metric} divided by something it has no ceiling for")
        assert notes[metric].startswith(f"{NO_CEILING_TEXT}: "), (
            f"{metric}'s null says something other than that it has no divisor")
    assert set(CAPELESS) <= set(notes), (
        "the seven keys clause 2 names are not all present in ceiling_notes")

    empty = tmp_path / "no-artifact"
    empty.mkdir()
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(empty))
    summary = ev.summarize(_printed_records(3, 2))
    fields = ev.ceiling_context(_synth_corpus(), scored_ids=["p0", "p1", "p2"])
    ev._normalize_against_ceiling(fields, summary["overall"])
    summary["overall"].update(fields)
    refused = summary["overall"]
    assert refused["ceiling"]["kind"] is None
    _every_key_is_a_number_or_says_why(refused)
    carried = refused["ceiling"]["reason"].strip()
    assert carried and all(n == f"{NO_CEILING_TEXT}: {carried}"
                           for n in refused["ceiling_notes"].values()), (
        "a refused ceiling's per-metric reason has to be the refusal the ceiling itself "
        "states, not a paraphrase of it")


def test_the_three_null_ratio_reasons_stay_three_distinct_texts(tmp_path, monkeypatch):
    """Clause 3: the two reasons that already exist keep their exact text, and the new
    capless reason is a third, distinguishable one.

    All three classes in one `ceiling_notes` dict, from one real ceiling: the 0.0-cap text
    (this artifact's doc ceilings are 0.0 and the score half does have doc scores), the
    `population mismatch` text (the #2014 guard, fired by handing it a score half over 99
    queries against a `ceiling.n` of 3 — the real guard reading real numbers, with
    `ceiling_population` removed so the full halves are the pair compared), and the new text
    on the metrics that have no divisor. What must not happen is a capless metric inheriting
    one of the two existing sentences: each names a different owner of the problem, and the
    reason field is where a reader decides whose bug to open.
    """
    out = tmp_path / "label-agreement"
    out.mkdir(parents=True, exist_ok=True)
    _write(_engine_artifact(out, disagree_on=("q-disagree",)), out)
    monkeypatch.setenv(lac.OUT_DIR_ENV, str(out))
    fields = ev.ceiling_context([dict(q) for q in _CEIL_CORPUS],
                                scored_ids=[q["id"] for q in _CEIL_CORPUS])
    del fields["ceiling_population"]
    scores = {"entity_hit_rate": 0.6667, "entity_recall_avg": 0.5, "doc_hit_rate": 0.5,
              "doc_recall_avg": 0.5, "mrr_doc": 0.5, "ndcg10": 0.5,
              "fact_entity_recall_avg": 0.5,
              "ci95": {m: {"n": 99} for m in ev.CI_METRICS}}
    ev._normalize_against_ceiling(fields, scores)
    notes = fields["ceiling_notes"]

    assert notes["doc_hit_rate"] == "ceiling is 0.0; score/ceiling undefined", (
        "clause 3 keeps the 0.0 reason's exact text and its key")
    assert notes["entity_hit_rate"].startswith(f"{ev.POPULATION_MISMATCH}: ")
    assert "n=99" in notes["entity_hit_rate"] and "n=3" in notes["entity_hit_rate"], (
        "the population reason still names both n's, which is how a 1.2799 was diagnosable "
        "as a population gap rather than as a score")
    for metric in CAPELESS:
        note = notes[metric]
        assert note.startswith(f"{NO_CEILING_TEXT}: ") and len(note) > len(NO_CEILING_TEXT) + 3
        assert "undefined" not in note and not note.startswith(ev.POPULATION_MISMATCH), (
            f"{metric}'s reason reuses a text that belongs to another class")
    assert notes["fact_entity_recall_avg"].startswith(f"{NO_CEILING_TEXT}: ")
    assert "fact" in notes["fact_entity_recall_avg"], (
        "the one metric the instrument declares unmeasurable has its own line in "
        "`ceiling.unmeasured`, and the reason carries those words rather than restating them")
    assert notes["mrr_doc"] == "ceiling is 0.0; score/ceiling undefined", (
        "the doc leg's ceilings are measured at 0.0 by this artifact, so the 0.0 reason "
        "belongs to those metrics too and the capless text must not swallow them")
    assert notes["doc_recall_avg"].startswith(f"{NO_CEILING_TEXT}: "), (
        "a metric whose ceiling artifact measured nothing still needs a reason, and the "
        "artifact's null is not one")
    assert len({notes["doc_hit_rate"][:15], notes["entity_hit_rate"][:15],
                notes["dup_slot_share"][:15]}) == 3, (
        "the three classes' texts are not distinguishable by their opening")


def test_the_veto_and_reason_constants_are_the_published_strings():
    """The names in `eval/run_eval.py` and the bytes in the artifact are one fact, twice
    spelled. This node is what notices when they part: a consumer that keys on
    `"below_veto"` and a producer that renames `BELOW_VETO` to something else are both
    green until someone asserts the pair."""
    assert ev.BELOW_VETO == BELOW_VETO_KEY
    assert ev.NO_CEILING == NO_CEILING_TEXT and ev.NO_SCORE == NO_SCORE_TEXT
    assert ev.NO_CEILING != ev.POPULATION_MISMATCH != "ceiling is 0.0" != ev.NO_SCORE, (
        "the four reason classes have to be four distinguishable heads")


def test_a_score_side_missing_value_is_never_reported_as_a_missing_ceiling():
    """The fourth text, and the reason it is not folded into the third.

    `NO_CEILING` blames the instrument; this state is about the run — the divisor exists and
    the run measured nothing on that leg. Guessing either way puts the wrong owner on the one
    field whose whole job is to name the right one, so `dup_slot_share`-shaped silence must
    not be reachable by dropping a score either.
    """
    fields = {"ceiling": {"kind": lac.CEILING_KIND, "entity_hit_rate": 0.5,
                          "entity_recall_avg": 0.25}}
    for metric in ev.CI_METRICS:
        fields[f"{metric}_normalized"] = None
    ev._normalize_against_ceiling(fields, {"entity_hit_rate": 0.35})
    assert fields["entity_recall_avg_normalized"] is None
    assert fields["ceiling_notes"]["entity_recall_avg"].startswith(f"{NO_SCORE_TEXT}: ")
    assert "0.25" in fields["ceiling_notes"]["entity_recall_avg"], (
        "the note names the divisor that was there, which is what distinguishes this state "
        "from having no divisor at all")
    assert fields["entity_hit_rate_normalized"] == pytest.approx(0.35 / 0.5), (
        "the metric that does have both halves still divides, unaffected by the fix")


def test_the_veto_record_and_the_null_reasons_touch_neither_cap_nor_the_guard(tmp_path,
                                                                             monkeypatch):
    """Clause 4: the scope this item closed. `ENTITY_CAP`/`DOC_CAP`, the #2014 population
    guard and the published baselines are all three left alone, and this node is what
    notices if a later edit reaches one of them.

    The caps are pinned by `eval/label_agreement_ceiling.py`'s own bytes and by the imported
    values, because the entity leg's offered-only figure turns on them and this round is a
    reporting change only. The guard is pinned by its own executable lines inside
    `_normalize_against_ceiling`, read out of the file on disk, because a clause that says
    "unchanged" can only be graded against the bytes. And no part of the normalising path
    may write a baseline: the item forbids back-filling published nightlies, and everything
    here is reached from `main`, so a stray write there is the change that rewrites history.
    """
    labeler = (ROOT / "eval" / "label_agreement_ceiling.py").read_text(encoding="utf-8")
    assert "ENTITY_CAP = 40" in labeler and "DOC_CAP = 40" in labeler, (
        "clause 4 forbids moving either cap")
    assert (lac.ENTITY_CAP, lac.DOC_CAP) == (40, 40)

    body = SCRIPT.read_text(encoding="utf-8").split(
        "def _normalize_against_ceiling", 1)[1].split("\ndef cf_pair_audit_fields")[0]
    for line in (
            '        score_n = ((overall.get("ci95") or {}).get(metric) or {}).get("n")',
            '        ceil_n = (ceil.get("n") or {}).get(metric) if "n" in ceil else None',
            '        if "n" in ceil and (score_n is None or ceil_n is None '
            'or score_n != ceil_n):',
            '            fields[f"{metric}_normalized"] = None',
            '            continue'):
        assert line in body.splitlines(), (
            f"the #2014 guard's line left `_normalize_against_ceiling`: clause 4 leaves it "
            f"alone — {line!r}")

    out = tmp_path / "baselines"
    monkeypatch.setattr(ev, "EVAL_BASELINES_DIR", out)
    _measured_run(tmp_path, monkeypatch, disagree_on=("q-disagree",))
    assert not out.exists(), (
        "normalising a run wrote into the baselines directory, the tree this item forbids "
        "touching")


# ── #4701: gold-set lexical leakage, published as an instrument property ──────
#
# The four fields describe the gold corpus, not the retriever: a query written from the
# target note can be scored by re-projecting the note's own words, which RAISES
# `doc_hit_rate` with no semantic transfer. The direction is the reason this exists at
# all — `gold_doc_unreturnable` (#1599) drags the headline DOWN when the corpus is bad,
# so a corpus drifting toward doc-vocabulary reads as a better retriever, and the nightly
# has no line saying so. Measured on 2026-11-29 against the live corpus: mean query→gold
# overlap 0.756, 19 of 81 with every content word present verbatim, 4 below 0.40, over a
# resolved denominator of 81 of 88 scored queries — and masked, `doc_hit` fell
# 0.541 → 0.108 (n=37). Hermetic throughout: a throwaway vault under `tmp_path`, no
# engine, no live store, so these nodes run in a gate worktree where the engine-absent
# nodes above do not.

#: The published names, spelled as `summary.overall` carries them. Literals, not
#: `ev.GOLD_LEAKAGE_FIELDS`, for the reason #4603's published strings above give: a node
#: here must fail on the TEXT a consumer reads, not on an `AttributeError` naming a
#: constant the tree under test has not landed.
LEAKAGE_KEYS = ("gold_query_gold_doc_overlap_mean", "gold_all_terms_present_count",
                "gold_overlap_below_040_count", "gold_leakage_n")

#: Where the synthesis pass preserved the read-only measurement these fields restate.
#: `test_the_tokenizer_matches_the_probe_that_measured_the_figure` reads it, so the
#: published figure stays the measurement rather than a restatement of it.
LEAKAGE_PROBE = (Path.home() / "obsidian" / "knowledge" / "synthesis" / "probes"
                 / "2026-11-29-lexical-leakage-probe.py")


def _leakage_collections(tmp_path: Path) -> list[dict]:
    """A served corpus under `tmp_path` and the deployed-collection list over it.

    One helper writes the files and names them, because every node below needs both and a
    node that names the collection without creating it would silently measure an empty
    pool — the state that makes every other assertion here pass for the wrong reason. The
    list is the shape `doc_corpus.deployed_collections()` returns: a name, a root, and the
    collection's own patterns, which is what `served_document_pairs` walks (#4575: a
    pattern-less root walk is not a deployed collection's serving rule).
    """
    vault = tmp_path / "vault"
    docs = {
        # The gold of `retrieval-eval`: prose that reuses the query's own words.
        "knowledge/retrieval-eval.md": "the retrieval eval scores nightly gold queries\n",
        # Two legacy pre-#1662 substring shapes: `qmd` and `autonomy/48-` are exactly the
        # shapes pinned in `tests/test_eval_corpus_guard.py`.
        "qmd/SKILL.md": "qmd indexes collections and serves documents to the eval\n",
        "autonomy/48-notes.md": "the autonomy task ran nightly and wrote notes\n",
        # Second match for the `retrieval-eval` label, with disjoint prose: whichever path
        # the resolver picks is therefore readable in the published number.
        "deep/nested/tree/knowledge/retrieval-eval.md": "zzz qqq unrelated prose wholly\n",
        "misc/unlabelled.md": "nothing in the gold set names this file at all\n",
    }
    for rel, text in docs.items():
        path = vault / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return [{"name": "vault", "root": str(vault), "pattern": "**/*.md", "ignore": []}]


def _leakage_record(qid: str, query: str, docs: list[str]) -> dict:
    """One scored record carrying the `expected.docs` block every nightly record has had
    since nightly-20260925, so the leakage reading sees what the scorer saw."""
    return {"id": qid, "query": query, "category": "single", "latency_ms": 10.0,
            "error": None,
            "expected": {"entities": [], "docs": docs},
            "scoring": {"entity_hit": False, "doc_hit": True, "entity_recall": None,
                        "doc_recall": 1.0, "rr_doc": 1.0, "ndcg10": 1.0,
                        "fact_entity_recall": None, "first_doc_rank": 1}}


def _leakage_overall(overall: dict, **over) -> dict:
    """A printed-page `overall` for the line's unmeasured arms, with `n_queries` present
    because that is the denominator printed after the slash."""
    page = {"n_queries": 88}
    page.update(overall)
    page.update(over)
    return page


def _leakage_fields(tmp_path, records):
    return ev.gold_leakage_fields(records, ev.served_document_pairs(
        _leakage_collections(tmp_path)))


def test_the_four_leakage_fields_publish_into_summary_overall_and_survive_the_round_trip(
        tmp_path):
    """Clause 1: all four reach `summary.overall` with their types, through the artifact
    boundary and back.

    The boundary is the one the nightly is written across — `summarize`'s dict, assembled
    into `main`'s `out = {...}`, `json.dumps`, and a re-read — and it is crossed in-process
    because the subprocess pair in this file skips on every box here (`LLOYD_CI` is set by
    nothing, as the skip string at the top of the file records). A gate worktree therefore
    cannot let the pin slip by having the fields live only in the in-process dict: what is
    asserted here is that the JSON on disk, which is what `gold-leakage-history.md` and the
    report template read, still carries them.

    Types are asserted, not just presence, because a mean serialised as `0.756` and one
    serialised as the string `"0.756"` look identical on a printed page and are not
    identical to the next tool. And `gold_leakage_n` is asserted to DIFFER from
    `n_queries` on this fixture — five records, three resolving — since a field that
    quietly became the record count would pass a presence check and destroy the meaning of
    the other three.
    """
    records = [
        _leakage_record("a", "retrieval eval nightly gold queries",
                        ["knowledge/retrieval-eval.md"]),
        _leakage_record("b", "qmd indexes collections", ["qmd"]),
        _leakage_record("c", "autonomy notes nightly", ["autonomy/48-"]),
        _leakage_record("d", "a doc no collection serves", ["memory/gone.md"]),
        _leakage_record("e", "no gold doc at all", []),
    ]
    direct = _leakage_fields(tmp_path, records)
    summary = ev.summarize(records, collections=_leakage_collections(tmp_path))
    out = {"summary": summary, "records": records}          # `main`'s artifact shape
    o = json.loads(json.dumps(out))["summary"]["overall"]

    for key in LEAKAGE_KEYS:
        assert key in o, f"{key} never reached summary.overall: {sorted(o)[:5]}…"
        assert o[key] == direct[key], (
            f"{key} changed crossing the JSON boundary: {o[key]!r} vs {direct[key]!r}")
    mean, all_terms, below, n = (o[k] for k in LEAKAGE_KEYS)
    assert isinstance(mean, float) and 0.0 <= mean <= 1.0, (
        f"the mean is not a rate in [0, 1] on its way to a trend line: {mean!r}")
    for name, value in (("gold_all_terms_present_count", all_terms),
                        ("gold_overlap_below_040_count", below),
                        ("gold_leakage_n", n)):
        assert isinstance(value, int) and not isinstance(value, bool), (
            f"{name} is {value!r}, which a reader cannot count with")
    assert all_terms <= n and below <= n, (
        "a count larger than its own denominator, which is what comparing these against "
        "`doc_hit_rate` over every record would produce")
    assert n == 3 and o["n_queries"] == 5, (
        "the denominator is the three queries whose gold text resolved, never the five "
        "records the run scored")


def test_gold_leakage_n_counts_resolved_gold_and_never_the_query_count(tmp_path):
    """Clause 2: three of five resolve, and the published denominator is 3.

    The fixture is the item's own: five queries, three of them naming a document the
    collection serves, two naming one it does not (`memory/gone.md`) or none at all. The
    two unscored ones must leave the denominator rather than join it as a zero-overlap
    observation: a query with no resolvable gold has not been measured for leakage, and
    counting it as overlap 0.0 would push the mean DOWN while teaching nothing — the
    mirror of the inflated reading this instrument exists to catch, and a reader would
    see it as a corpus that had been re-authored for honesty.

    The mean is recomputed by hand here, over the three resolved queries, so the node
    fails if the implementation divides by 5 (0.756/0.45 style), by the record count, or
    by a denominator that includes the unresolved.
    """
    records = [
        _leakage_record("a", "retrieval eval nightly gold queries",
                        ["knowledge/retrieval-eval.md"]),
        _leakage_record("b", "qmd indexes collections", ["qmd"]),
        _leakage_record("c", "autonomy notes nightly", ["autonomy/48-"]),
        _leakage_record("d", "unresolvable gold doc", ["memory/gone.md"]),
        _leakage_record("e", "no gold doc at all", []),
    ]
    fields = _leakage_fields(tmp_path, records)
    assert fields["gold_leakage_n"] == 3, (
        "the denominator must be the three queries whose gold text resolved; the run "
        f"published {fields['gold_leakage_n']} — the record count is 5")

    # By hand, over the resolved three only, with the probe's tokenizer.
    prose = {
        "knowledge/retrieval-eval.md": "the retrieval eval scores nightly gold queries\n",
        "qmd": "qmd indexes collections and serves documents to the eval\n",
        "autonomy/48-": "the autonomy task ran nightly and wrote notes\n",
    }
    overlaps = []
    for rec in records[:3]:
        label = rec["expected"]["docs"][0]
        terms = [t for t in ev._leakage_tokens(rec["query"])]
        hits = sum(1 for t in terms if t in set(ev._leakage_tokens(prose[label])))
        overlaps.append(hits / len(terms))
    assert fields["gold_query_gold_doc_overlap_mean"] == pytest.approx(
        round(sum(overlaps) / 3, 3)), (
        "the mean is not the average overlap over the resolved queries alone")
    # The three queries of this fixture share their gold's every content word, so both
    # band counts are 3 and 0: the all-terms count is the >= 0.999 band and `below_0.40`
    # is the probe's fourth band, and pinning them here on values a reader can verify by
    # eye is what keeps the two band edges from drifting.
    assert fields["gold_all_terms_present_count"] == 3
    assert fields["gold_overlap_below_040_count"] == 0


def test_a_substring_gold_label_resolves_and_the_shortest_served_path_wins(tmp_path):
    """Clause 3: the legacy shapes count, and one label matching several paths picks one.

    First half is why the denominator cannot come from a path join. `qmd` and
    `autonomy/48-` are pre-#1662 gold: substring shapes, pinned in
    `tests/test_eval_corpus_guard.py`, that the scorer's own rule
    (`_doc_pair_satisfied`: the normalized label is a substring of a normalized returned
    path) grades against a returned document every night. Joining a path instead of
    asking that rule is exactly what the synthesis probe did, and it resolved 67 of 88 —
    21 short, because those are the pinned shapes and not dead labels. So both queries
    below must appear in `gold_leakage_n`: if the implementation cannot resolve a
    substring label it is measuring a different corpus from the one the run scores.

    Second half is the ambiguity those shapes create. `retrieval-eval` matches BOTH
    `knowledge/retrieval-eval.md` and `deep/nested/tree/knowledge/retrieval-eval.md`; the
    two files carry disjoint prose, one containing every word of the query and the other
    none, so the published mean says which one was read. Shortest wins — 14 of the 117
    distinct labels on the 2026-11-29 corpus match more than one of the 11,618 served
    paths, `backlog/` alone matching 4,791, and averaging a query against all of them
    would call most of the vault its gold document.
    """
    records = [
        _leakage_record("legacy-qmd", "qmd indexes collections", ["qmd"]),
        _leakage_record("legacy-autonomy", "autonomy nightly notes", ["autonomy/48-"]),
    ]
    fields = _leakage_fields(tmp_path, records)
    assert fields["gold_leakage_n"] == 2, (
        f"a substring-shaped gold label resolved to no document, so the denominator is "
        f"{fields['gold_leakage_n']} and not the 2 the scorer could grade: this is the "
        "path-join the synthesis probe fell into")

    both = _leakage_fields(tmp_path, [
        _leakage_record("ambiguous", "retrieval eval nightly gold queries",
                        ["retrieval-eval"])])
    assert both["gold_leakage_n"] == 1
    assert both["gold_query_gold_doc_overlap_mean"] == pytest.approx(1.0), (
        "the label matched two served documents and the shorter path was not the one "
        "read: the overlap would be 0.5 (or lower) if the longer, disjoint one won, or "
        "0.667 if both were averaged")
    assert both["gold_all_terms_present_count"] == 1, (
        "the shortest served path is the one whose vocabulary the query was measured "
        "against, and it contains every content word of this query")


def test_the_three_leakage_states_stay_three_states(tmp_path, capsys):
    """Clause 4: `n=0` with null figures, four nulls with `[no verdict]`, and a measured
    reading — three readings a reader must be able to tell apart.

    The states differ in what a person does next, which is why a zero cannot stand in for
    either absence:
      * figures with `n=0/N` — the resolver ran against a deployed corpus and NO gold
        document resolved. The figures are null, never `0.0` and `0`: a `mean=0.000`
        would claim that not one query shares its gold's vocabulary, over a denominator
        of zero, which is the opposite of what this corpus measures (0.756 on
        2026-11-29) and indistinguishable from a retriever that got harder to fool.
      * four `null`s and the line reading `[no verdict]` — no deployed collection list at
        all, the same rule `gold_doc_line` prints (#1599) and `skill_arm_line` prints as
        `skill=absent` (#4399).
      * the measured state, asserted in the two nodes above.

    Both unmeasured arms are asserted on the PRINTED line as well as the dict, because
    `gold-leakage-history.md` promises the printed line says `[no verdict]`, and the page
    is what the nightly reporter reads at 06:30.
    """
    nothing = _leakage_fields(tmp_path, [
        _leakage_record("x", "retrieval eval nightly", ["memory/gone.md"])])
    assert nothing["gold_leakage_n"] == 0, (
        "an unresolved gold document must not enter the denominator")
    for key in LEAKAGE_KEYS[:3]:
        assert nothing[key] is None, (
            f"{key} is {nothing[key]!r} over a denominator of zero: a rendered zero "
            "claims a measured position where there is nothing measured")

    no_list = ev.gold_instrument_fields(
        [_leakage_record("x", "retrieval eval nightly", ["knowledge/retrieval-eval.md"])],
        None)
    for key in LEAKAGE_KEYS + ("gold_doc_unreturnable", "gold_doc_collections"):
        assert no_list[key] is None, f"{key} is {no_list[key]!r} with no collection list"

    printed_unresolved = ev.gold_leakage_line(_leakage_overall({}, **nothing))
    assert "mean=null" in printed_unresolved and "n=0/88" in printed_unresolved, (
        f"the page hides the empty denominator: {printed_unresolved!r}")
    assert "[no verdict]" not in printed_unresolved and "0.000" not in printed_unresolved
    printed_no_list = ev.gold_leakage_line(_leakage_overall({}, **no_list))
    assert "[no verdict]" in printed_no_list, (
        f"the unmeasured arm must read as no verdict, as the sibling section says: "
        f"{printed_no_list!r}")
    assert "null" in printed_no_list and "0.000" not in printed_no_list

    records = [_leakage_record("a", "retrieval eval nightly gold queries",
                              ["knowledge/retrieval-eval.md"])]
    ev.print_table(records, ev.summarize(
        records, collections=_leakage_collections(tmp_path)))
    page = capsys.readouterr().out
    assert "[no verdict]" in ev.gold_doc_line(
        ev.summarize(records)["overall"]), (
        "the fixture's own collection list is now being read as deployed, which would "
        "make the no-verdict arm untestable from this node")
    assert "gold_leakage" in page, f"the measured line is absent from the page:\n{page}"


def test_the_published_figures_are_recomputed_and_no_level_is_hard_coded(tmp_path):
    """The pin the item asks for, in the one form that holds.

    The Constraints ask to "pin the three figures in a test the way
    `matches_production_defaults` is pinned", so a re-authoring pass that RAISES leakage
    is booked rather than absorbed. A test over the live values cannot do that: the mean
    is computed over vault prose that is edited daily, so it would go red on nights
    unrelated to any gold change. What does hold is a pin on the two properties that make
    the trend line mean something — that the figures are recomputed from the corpus in
    front of them, and that no level is asserted anywhere — because the failure this
    instrument exists to catch is a corpus drifting toward doc-vocabulary queries while
    the nightly number keeps looking fine.

    So: the same five records over a corpus whose gold prose reuses MORE of the query's
    words must publish a HIGHER mean, and over one that reuses fewer, a LOWER one. A
    hard-coded figure, or a value cached across runs, cannot do that. And the band edges
    are the probe's, not a fresh choice: `LEAKAGE_LOW_BAND` is the probe's fourth band and
    `LEAKAGE_ALL_TERMS_EPS` its `>= 0.999` cut, so a re-band has to change the field name
    `gold_overlap_below_040_count` too, which is the point of naming it in the constant.
    """
    records = [_leakage_record("q", "retrieval eval nightly gold queries",
                              ["knowledge/leak.md"])]

    def _mean_with(prose: str) -> float:
        root = tmp_path / "corpus"
        root.mkdir(parents=True, exist_ok=True)
        (root / "knowledge").mkdir(parents=True, exist_ok=True)
        (root / "knowledge" / "leak.md").write_text(prose, encoding="utf-8")
        return ev.gold_leakage_fields(
            records, ev.served_document_pairs(
                [{"name": "vault", "root": str(root), "pattern": "**/*.md",
                  "ignore": []}]))["gold_query_gold_doc_overlap_mean"]

    leaked = _mean_with("retrieval eval nightly gold queries verbatim here\n")
    opaque = _mean_with("an unrelated note about sourdough and trains\n")
    assert leaked == pytest.approx(1.0) and opaque == pytest.approx(0.0), (
        f"the figures did not move with the corpus they are computed from: leaked "
        f"{leaked!r}, opaque {opaque!r} — a published constant would read the same on "
        "both")
    assert ev.LEAKAGE_LOW_BAND == 0.40 and ev.LEAKAGE_ALL_TERMS_EPS == 0.999, (
        "the band edges moved away from the synthesis probe's, so the figure named "
        "`below_040` no longer describes the probe's fourth band")


def test_the_tokenizer_matches_the_probe_that_measured_the_figure():
    """`_leakage_tokens` is the probe's tokenizer, held equal rather than promised.

    The published figures have to BE the 2026-11-29 measurement restated — mean 0.743 over
    the 67 the probe could reach, 19 of 81 all-terms under the resolver — and the module
    comment above `_LEAKAGE_STOP` claims the function-word list is copied verbatim. A
    tokenizer that quietly dropped one more function word would move the mean without
    touching the corpus, and the trend line would move for a reason no reader could name,
    which is the exact failure mode the field is published to make visible.

    The probe is a script (`GOLD = sys.argv[1]`), so importing it would run it; its
    `STOP` set and `toks` function are cut out of the source by `ast` and compiled into a
    bare namespace instead, and the two tokenizers are compared over strings chosen to
    separate the two implementations — a hand-rolled tokenizer typically differs on
    hyphenated and underscored identifiers, apostrophes, leading punctuation, digits, and
    non-ASCII.

    It reads the file from the live vault because the probe is where the measurement lives
    and the vault is a hard dependency of this eval anyway — the gold corpus IS the vault.
    """
    assert LEAKAGE_PROBE.exists(), (
        f"the preserved probe is gone from {LEAKAGE_PROBE}, so the figures published "
        "nightly no longer have a measurement to be a restatement of")
    import ast
    import re as _re

    tree = ast.parse(LEAKAGE_PROBE.read_text(encoding="utf-8"))
    keep = [n for n in tree.body
            if (isinstance(n, ast.Assign)
                and any(getattr(t, "id", "") == "STOP" for t in n.targets))
            or (isinstance(n, ast.FunctionDef) and n.name == "toks")]
    assert len(keep) == 2, (
        f"expected the probe's `STOP` and `toks` in its source, cut {len(keep)} nodes — "
        "the probe was rewritten, and this node's claim about what it measured has to be "
        "re-read rather than assumed")
    ns: dict = {"re": _re}
    exec(compile(ast.Module(body=keep, type_ignores=[]), str(LEAKAGE_PROBE), "exec"), ns)

    battery = [
        "Which note records the overnight backup window",
        "retrieval-eval gold set doc_hit_rate",
        "the automod_vault_land payload's verdict",
        "_PRE_1662_SUBSTRING_SHAPED_GOLD_LABELS",
        "vLLM 0.11.0 serving NVFP4 on 2 GPUs",
        "e.g. tell me how to check nightly-20261128-060507.json",
        "it's own — non-ASCII ünïcode café",
        "--- ---__ x 1 2 3 a b c",
        "qmd",
        "Run `supervisorctl status` and read /api/autonomy/health",
    ]
    for text in battery:
        assert ev._leakage_tokens(text) == ns["toks"](text), (
            f"the harness tokenizer and the probe's disagree on {text!r}: "
            f"{ev._leakage_tokens(text)} vs {ns['toks'](text)} — the published mean is "
            "no longer the published measurement")

    import yaml
    corpus = [q.get("query") or "" for q in
              yaml.safe_load((ROOT / "eval" / "vault_recall_queries.yaml").read_text(
                  encoding="utf-8"))["queries"]]
    assert len(corpus) == 88, (
        f"this battery is the gold corpus the figure divides over, and it has "
        f"{len(corpus)} queries — the count in this sentence and in the skill prose are "
        "both claims about the corpus and have to be re-read together")
    for text in corpus:
        assert ev._leakage_tokens(text) == ns["toks"](text), (
            f"disagreement on a real gold query: {text!r}")


def test_nothing_gates_on_the_leakage_fields(tmp_path):
    """The four describe the instrument, so no promotion or regression check reads them.

    `workers/sources/automod_regression.py` is the armed check over the baseline series,
    and `gold_leakage_n` is precisely the number a well-meaning later pass would be
    tempted to gate on. It must not be there: gating on the corpus's own wording teaches
    someone to re-word the gold set (or to lower a band edge) rather than fix retrieval,
    which is the inverse mistake the sibling section names three weeks of. The check is
    the tracked-tree one — `git grep`, which excludes the vendored trees by construction —
    run over the two directories that could consume a baseline, and it fails on the exact
    commit a later round would introduce the read.
    """
    import subprocess

    run = subprocess.run(
        ["git", "grep", "-l", "-e", "gold_query_gold_doc_overlap_mean",
         "-e", "gold_all_terms_present_count", "-e", "gold_overlap_below_040_count",
         "-e", "gold_leakage_n", "--", "workers/", "scripts/"],
        cwd=str(ROOT), capture_output=True, text=True)
    assert run.returncode in (0, 1), f"git grep failed (rc={run.returncode}): {run.stderr}"
    assert run.stdout.strip() == "", (
        "a gating or reporting consumer now reads the leakage fields, which is how an "
        f"instrument property becomes a target: {run.stdout}")


def test_the_permanent_skip_reason_names_the_differential_it_defeats():
    """#4711: the skip has to say what it costs the promotion gate, not just why it skips.

    Four nodes here (`test_baseline_carries_ceiling_label_agreement_and_normalized`,
    `test_no_artifact_emits_ceiling_null_with_a_reason`,
    `test_seed_side_anchorless_fields_present_and_unmodified`,
    `test_raw_values_unchanged_by_the_ceiling`) take this skip in every run on this box,
    because `LLOYD_CI` is set nowhere in `scripts/`, `app/`, `workers/` or `eval/`. The
    `tests` rung's predating differential used to read exactly that node-as-skip as
    "newly forbidden node(s)" whenever the newest green round happened to have edited
    this file — and a refused round writes no green run, so the baseline could not move
    and every later round was refused on the same four ids. That is the trap #4711 had to
    be filed for; the rung now excuses a hole its own baseline never exercised, and names
    how many it excused.

    What this node keeps is the REASON's honesty, since it is the only place a reader of
    a skipped run learns the cost: it names the variable, says the skip is permanent
    rather than transient, and says which rail it permanently defeats. It does not set
    `LLOYD_CI`, and none of the four nodes is deleted or moved — the skip stays exactly
    where the engine requirement is.
    """
    assert "LLOYD_CI=1" in CI_SKIP, CI_SKIP
    assert "permanent skip here, not a transient one" in CI_SKIP, CI_SKIP
    assert "predating differential" in CI_SKIP, (
        "the reason must name the rail this skip defeats, or a reader of a skipped run "
        f"sees a benign skip where the gate sees a hole: {CI_SKIP}")
    assert "#4711" in CI_SKIP, CI_SKIP
    assert "excused" in CI_SKIP and "newly forbidden" in CI_SKIP, CI_SKIP


def test_a_published_over_ceiling_ratio_says_so_without_arithmetic():
    """#4821: `summary.overall` carries a `ceiling_breach` dict whose keys are exactly the
    metrics PUBLISHED above their ceiling, while the ratio itself is untouched.

    Before this field an artifact's `1.2799` and its `0.7551` were the same kind of object: a
    four-decimal float whose meaning — retrieval ABOVE its ceiling, or an ordinary position
    under one — lived only in the reader's head. #2014 is what it looked like when a reader
    got that arithmetic wrong on a nightly at 04:13 with no second source to check against,
    and the 2026-10-01 reading of 1.2799 is the one that went wrong. A breach is a state, so
    the value stays unclamped under its unchanged key and unchanged divisor and the STATE
    goes beside it: a script branches on the dict instead of dividing, which is what the
    clause asks for ("without arithmetic").

    `doc_hit_rate` is the other half of the clause. Both metrics are published here from
    matched populations — each half divides over 13 and 24 queries, so the #2014 guard lets
    both through — and only the one whose score exceeds its ceiling is marked. So the dict is
    not a flag on the artifact that reads "something here was over": a ratio published under
    its ceiling stays unmarked beside one that is not. The ratio arithmetic itself is
    `test_a_ratio_is_still_emitted_when_both_halves_cover_the_same_query_set`'s to pin; this
    node re-asserts the two values only to prove the marker arrived WITHOUT clamping them.

    The block after the asserts crosses the boundary instead of the function: it runs the same
    publication through the merge `main` performs into `summary["overall"]`, because that dict
    is the one the artifact JSON is written from, and it gets its at-ceiling case from a real
    `summarize(records)` — `doc_hit_rate` is 1.0 over a 1.0 ceiling there, a value this fixture
    could only invent, and inventing it as a literal would let a `>=` slip in unnoticed.
    """
    fields = {"entity_hit_rate": 0.652, "doc_hit_rate": 0.40,
              "ceiling": {"entity_hit_rate": 0.5094, "doc_hit_rate": 0.5297,
                          "kind": lac.CEILING_KIND,
                          "n": {"entity_hit_rate": 13, "doc_hit_rate": 24}}}
    overall = {"entity_hit_rate": 0.652, "doc_hit_rate": 0.40,
               "ci95": {"entity_hit_rate": {"n": 13}, "doc_hit_rate": {"n": 24}}}

    ev._normalize_against_ceiling(fields, overall)

    assert fields[ev.CEILING_BREACH_KEY] == {"entity_hit_rate": True}, (
        "the marker's keys must be exactly the breaching metrics: "
        f"{fields[ev.CEILING_BREACH_KEY]}")
    assert fields["entity_hit_rate_normalized"] == round(0.652 / 0.5094, 4) == 1.2799, \
        "the marker is only honest if the value beside it is still the unclamped ratio"
    assert fields["doc_hit_rate_normalized"] == round(0.40 / 0.5297, 4) == 0.7551
    assert "entity_hit_rate" not in (fields.get("ceiling_notes") or {}), (
        "a ratio published over its ceiling is a PUBLISHED one, so it must not also carry a "
        f"withhold reason: {fields.get('ceiling_notes')}")

    # The second half is the boundary, not the function. `main` fills these fields on a
    # separate dict and then does `summary["overall"].update(_ceiling_fields)`
    # (eval/run_eval.py:2976) — the object the artifact JSON is written from and the object
    # `print_table` reads — so asserting only on the dict `_normalize_against_ceiling` mutates
    # would leave that one line untraversed, and the clause is about what a consumer of
    # `summary.overall` can see. `_printed_summary` mirrors that merge over a REAL
    # `summarize(records)`: entity_hit_rate comes out 0.4 against a 0.30 ceiling (over), and
    # doc_hit_rate comes out exactly 1.0 against a 1.0 ceiling (at it, which is not over it —
    # the predicate is `>`), while `mrr_doc`, which has no ceiling at all here, keeps the null
    # and the note the withheld node pins.
    merged_fields = ev._ceiling_absent_fields("unused")
    merged_fields["ceiling"] = {"kind": lac.CEILING_KIND,
                                "entity_hit_rate": 0.30, "doc_hit_rate": 1.0,
                                "n": {"entity_hit_rate": 10, "doc_hit_rate": 10}}
    _records, merged = _printed_summary(merged_fields)
    assert merged["overall"][ev.CEILING_BREACH_KEY] == {"entity_hit_rate": True}, (
        "the marker did not survive the merge into `summary.overall`: "
        f"{merged['overall'].get(ev.CEILING_BREACH_KEY)}")
    assert merged["overall"]["entity_hit_rate_normalized"] == round(0.4 / 0.30, 4) == 1.3333
    assert merged["overall"]["doc_hit_rate_normalized"] == 1.0, (
        "a ratio AT its ceiling is 1.0 and is not a breach; clamping or a `>=` would put "
        f"doc_hit_rate in the dict: {merged['overall'][ev.CEILING_BREACH_KEY]}")
    assert set(merged["overall"][ev.CEILING_BREACH_KEY]) == {"entity_hit_rate"}, (
        "the merged dict's keys must still be exactly the breaching metric")
    assert merged["overall"]["mrr_doc_normalized"] is None and \
        "mrr_doc" not in merged["overall"][ev.CEILING_BREACH_KEY] and \
        "mrr_doc" in merged["overall"]["ceiling_notes"], (
        "a metric with no ceiling reaches summary.overall as a null with its reason, "
        "never as a breach")


def test_a_withheld_ratio_is_never_marked_and_keeps_its_own_reason():
    """`ceiling_breach` marks PUBLISHED ratios only, so the three arms that withhold one each
    return a null carrying their existing `ceiling_notes` reason and write no marker.

    The asymmetry is the point. The dict answers "did this published number come from above
    its ceiling?", and a withheld number cannot answer that: #2014's 1.28 was computed across
    two query sets and describes neither population, which is why the mismatch arm nulls the
    value instead of publishing it. Written before the withhold checks rather than after them,
    one artifact would assert `None` and a breach for the same metric at once — an instrument
    contradicting itself on the page it exists to make trustworthy. Each arm gets its own
    fixture because each `continue`s for a different reason, and the three reasons below are
    the strings this file already pins elsewhere: the zero ceiling (#4285), the population
    mismatch (#2014) and the absent divisor (#4603, whose `ceiling` block exists but computes
    no value for this metric — the `artifact absent` arm belongs to the caller, not here).
    """
    def fixture(cap, ceil_n, score_n):
        # An absent divisor is modelled as an EMPTY ceiling block, not as a block with a
        # null in it: `_no_ceiling_reason` reads the block's own keys to decide which of
        # its two sentences to write, so a `{entity_hit_rate: None}` would narrate a
        # different arm than the one under test here.
        ceiling = {} if cap is None else {
            "entity_hit_rate": cap, "n": {"entity_hit_rate": ceil_n}}
        return ({"entity_hit_rate": 0.652, "ceiling": ceiling},
                {"entity_hit_rate": 0.652, "ci95": {"entity_hit_rate": {"n": score_n}}})

    for label, (fields, overall), reason in [
        ("zero ceiling", fixture(0.0, 13, 13),
         "ceiling is 0.0; score/ceiling undefined"),
        ("population mismatch", fixture(0.5094, 10, 13),
         f"{ev.POPULATION_MISMATCH}: score over n=13 queries, ceiling over n=10"),
        ("no divisor", fixture(None, 0, 13),
         "no ceiling: the gold-label ceiling computes no value for entity_hit_rate"),
    ]:
        ev._normalize_against_ceiling(fields, overall)
        assert ev.CEILING_BREACH_KEY not in fields, f"{label}: {fields}"
        # `.get`, not `[...]`, because the three arms do not withhold identically: the
        # absent-divisor and mismatch arms WRITE the ratio as None, while the zero-ceiling
        # arm writes only its note and leaves the key to `summarize`'s preset of all 14
        # ratios (#4603 is what made even those nulls carry a reason). Either way the ratio
        # a reader of the page sees is null, and no marker arrives on any of the three.
        assert fields.get("entity_hit_rate_normalized") is None, f"{label}: {fields}"
        assert fields["ceiling_notes"]["entity_hit_rate"].startswith(reason), \
            f"{label}: {fields['ceiling_notes']['entity_hit_rate']}"


def test_the_ambiguous_band_points_at_the_raw_rate_and_not_at_the_ratio(capsys):
    """#4821, the reading a human is handed. In the band between `AGREEMENT_VETO` (0.80) and
    0.90 the page used to print "read the normalized gap, not the raw" — the one instruction
    #4640 ruled out while the ceiling's `kind` is `gold_label_surrogate`.

    That verdict was the only place on the page that assigned priority in prose, and it sent
    the reporter to the number the same round's ruling had just disqualified: a menu-recall
    floor bounds what a paraphrase could be OFFERED, not what retrieval deserved to find, so a
    position on it cannot rank what to fix (Step 2b of `skills/retrieval-eval/SKILL.md`). The
    replacement names the raw `entity_hit_rate` with its ci95, read beside
    `entity_label_agreement_when_offered`, and states that the normalized ratio is NOT the
    priority input while the kind is that surrogate.

    Printed rather than returned, because the page is the surface the skill tells the reporter
    to quote — the reason `test_the_agreement_verdict_line_names_both_readings` prints too. The
    predicate reads the ALL-GOLD leg (`_ent`, the figure the line itself prints as
    `=0.8462 all-gold`), so that leg is the one set inside the band; the offered-only leg stays
    the artifact's recorded 0.7273 and is asserted present on the line, since a verdict that
    names a number this page does not print is a pointer to nothing. The other two bands are
    asserted here because clause 3 asks that they keep their meaning while this one changes.
    """
    ev.print_table(*_printed_summary(_veto_page_fields(0.8462, 0.7273)))
    line = _verdict_line(capsys.readouterr().out)

    assert lac.AGREEMENT_VETO == 0.80 and 0.80 < 0.8462 < 0.90, \
        "the fixture must sit in the band this node is about"
    assert "read the normalized gap" not in line, line
    assert "entity_hit_rate" in line and "ci95" in line, line
    assert "entity_label_agreement_when_offered" in line, line
    assert "NOT the priority input" in line, line
    assert lac.CEILING_KIND in line, f"the disqualification must name its own condition: {line}"
    assert "entity_label_agreement_when_offered=0.7273" in line, line

    ev.print_table(*_printed_summary(_veto_page_fields(0.55, 0.95)))
    low = _verdict_line(capsys.readouterr().out)
    ev.print_table(*_printed_summary(_veto_page_fields(0.95, 0.92)))
    high = _verdict_line(capsys.readouterr().out)
    assert "labels too ambiguous to call it a retrieval defect" in low, low
    assert "labels hold; the entity hit rate stands as a retrieval result" in high, high
    for other, arm in ((low, "below-0.80"), (high, "above-0.90")):
        assert "NOT the priority input" not in other, \
            f"the band this round changed leaked into the {arm} arm: {other}"
        assert "read the normalized gap" not in other, \
            f"the retired wording reappeared in the {arm} arm: {other}"


def test_the_ceiling_cycle_order_still_loads_the_harness_and_both_new_names():
    """#4821's one process boundary, pinned across it in the order that actually breaks.

    `eval/label_agreement_ceiling.py:103` does `import eval.run_eval as ev` while this harness
    reads `lac.*` — so whichever of the two is imported first is the one that gets to finish,
    and a module-level read of `lac` inside `run_eval.py` is a load-order bomb that only the
    other order detonates. The first shape of `AMBIGUOUS_BAND_VERDICT` was exactly that, an
    f-string over `lac.CEILING_KIND`, and this round's first attempt was green in-process while
    15 child nodes in `tests/test_eval_corpus_guard.py` and `tests/test_eval_ci_reporting.py`
    failed.

    Measured, not assumed, at `d2b781f69` (the commit one before this file's literal fix) in a
    throwaway worktree: the child below exits 1 with `AttributeError: partially initialized
    module 'eval.label_agreement_ceiling' has no attribute 'CEILING_KIND'` and prints nothing,
    where at this tree it exits 0 and prints the two constants. The reverse order —
    `import eval.run_eval` alone — exits 0 at BOTH commits, because `run_eval`'s own body
    imports `lac` and lets it finish; that order is a test that cannot fail, so it is not the
    one pinned. Nor is it reachable in-process here: this file imports `ev` at :52 before `lac`
    at :53, which is the innocent order, and the subprocess pair higher in this file sits behind
    `LLOYD_CI` and skips on this box. The child prints ASCII only because a gate box's child
    locale can refuse the em dash the verdict carries, and a UnicodeEncodeError there would read
    for the next reader exactly like this bug.
    """
    proc = subprocess.run(
        [str(PY), "-c",
         "import eval.label_agreement_ceiling as lac; "
         "import eval.run_eval as ev; "
         "print(ev.CEILING_BREACH_KEY, lac.CEILING_KIND); "
         "v = ev.AMBIGUOUS_BAND_VERDICT; "
         "print(all(('entity_hit_rate' in v, 'ci95' in v, "
         "'entity_label_agreement_when_offered' in v, "
         "'gold_label_surrogate' in v, 'read the normalized gap' not in v)))"],
        cwd=str(ROOT), capture_output=True, text=True)
    assert proc.returncode == 0, (
        "`run_eval.py` cannot be loaded after `label_agreement_ceiling`, so every child that "
        "imports the ceiling module first dies before `main` — a module-level read of `lac` is "
        f"the cycle: {proc.stderr[-500:]}")
    first, _, rest = proc.stdout.partition("\n")
    assert first == f"ceiling_breach {lac.CEILING_KIND}", (
        f"summary.overall's marker key or the ceiling kind moved: {proc.stdout!r}")
    assert rest.strip() == "True", (
        f"the ambiguous-band verdict lost a required name in the child: {proc.stdout!r}")
