"""The paraphrase-invariance arm on the document leg (#4702).

The retrieval eval's only two-sided rater is `eval/counterfactual.py`, whose own
docstring says its metrics are "entity/fact-level only … ``documents`` is never
consulted" — so a surface bag-of-words retriever passes it by construction and the
document leg has never been asked the invariance direction: change the vocabulary,
keep the meaning, assert the answer STAYS. This file pins the instrument that asks
it: one extra `vault_recall` call per paraphrase-bearing query, through the same
params and the same doc-label resolver, publishing `doc_hit_paraphrase` with its
own `n`.

Two properties are worth the bytes they cost, because both were the failure mode of
an earlier instrument change:

- **One call, same params.** #843's lesson is that an arm scored at a different
  width than the arm it is compared against is a comparison of two truncations. The
  arm here may differ from pose A in the query text and nothing else.
- **Report-only, over its own denominator.** #4399's `skill_hit_at_1` rule: an
  untrended arm must not be able to move a promotion verdict, and #1600/#1663's
  denominator rule: `doc_hit_paraphrase` divides the paraphrase-bearing subset, so
  enrolling it in `GOLD_BEARING_LEGS` would silently re-base it onto the 88
  doc-gold queries. `doc_hit_rate` 0.704 (n=88) and this figure are different
  denominators and must never be read as the same questions rescored.

`_vault_recall` is stubbed throughout: the arm's contract is the SHAPE of the call
and of the record, not what qmd answers, and a test that needed the index could not
tell a wrong call from a slow one.
"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import eval.run_eval as ev  # noqa: E402

PARA = "doc_hit_paraphrase"
PARA_N = "doc_hit_paraphrase_n"

GOLD = "knowledge/synthesis/gold-note.md"


def _spec(qid, *, para=None, docs=(GOLD,)):
    spec = {
        "id": qid,
        "category": "technical",
        "query": "which routine walked the storage and wrecked its own waiting list",
        "expect_entities": [],
        "expect_docs": list(docs),
    }
    if para is not None:
        spec["paraphrase"] = para
    return spec


def _result(paths):
    """A `vault_recall` reply shaped like the real one: ranked `documents` slots."""
    return {"documents": [{"path": p} for p in paths], "facts": [],
            "graph_expanded_facts": [], "graph_neighbors_used": [],
            "n_fact_reads_failed": 0, "fact_read_first_error": None}


class _Recall:
    """Stub transport that records every call and answers from a per-query table."""

    def __init__(self, answers, *, raise_on=None):
        self.answers = answers
        self.raise_on = raise_on or set()
        self.calls = []

    def __call__(self, params, *, seed_top_k=None):
        self.calls.append({"params": dict(params), "seed_top_k": seed_top_k})
        query = params["query"]
        if query in self.raise_on:
            raise RuntimeError("stub transport refused")
        return _result(self.answers.get(query, ["unrelated/other.md"]))

    @property
    def queries(self):
        return [c["params"]["query"] for c in self.calls]


PARA_TEXT = "what did the write-up conclude about a catch-all basket engulfing the specialised ones?"


# ── clause 3: one extra call, same params, the existing resolver ─────────────

def test_a_paraphrase_bearing_query_costs_exactly_one_more_recall_call(monkeypatch):
    """Clause 3, first half: one additional call per bearer, and none for a query
    with no `paraphrase` field — the arm may not tax the 69 entries that carry
    nothing."""
    rec = _Recall({})
    monkeypatch.setattr(ev, "_vault_recall", rec)
    specs = [_spec("bearer", para=PARA_TEXT), _spec("non-bearer")]
    records = ev.run_eval(specs, counterfactual=False)
    assert len(records) == 2
    assert rec.queries == [specs[0]["query"], PARA_TEXT, specs[1]["query"]], (
        "pose B must follow its own query's pose A and must not be issued for a "
        f"query with no paraphrase: {rec.queries}")


def test_the_second_call_differs_from_the_first_in_the_query_text_only(monkeypatch):
    """Clause 3, same-params half (#843): the two arms must differ in the one
    transformation and nothing else, including the seed width, which is not a
    `recall_params` key and so has to be carried across separately."""
    rec = _Recall({})
    monkeypatch.setattr(ev, "_vault_recall", rec)
    ev.run_eval([_spec("bearer", para=PARA_TEXT)], counterfactual=False,
                seed_top_k=7)
    assert len(rec.calls) == 2
    a, b = rec.calls
    assert a["seed_top_k"] == b["seed_top_k"] == 7
    assert b["params"]["query"] == PARA_TEXT
    assert {k: v for k, v in b["params"].items() if k != "query"} == \
           {k: v for k, v in a["params"].items() if k != "query"}, (
        "a second difference would make the two poses a comparison of two "
        "configurations rather than of two wordings")


def test_pose_b_is_scored_by_the_same_doc_label_resolver_and_no_new_one(monkeypatch):
    """Clause 3, resolver half: the published figure must be the SAME rule's verdict
    on pose B's retrieval — computed here by calling `_score` directly on the reply
    the arm was given — and no second hit/miss formula may exist for it."""
    answer = [f"projects/other/{GOLD}", "knowledge/zz.md"]
    rec = _Recall({PARA_TEXT: answer})
    monkeypatch.setattr(ev, "_vault_recall", rec)
    spec = _spec("bearer", para=PARA_TEXT)
    # Pose A misses (the gold path is absent), pose B hits (it is ranked first):
    # the direction is not the point, the resolver is.
    records = ev.run_eval([spec], counterfactual=False)
    scored_direct = ev._score(spec, _result(answer))
    assert records[0]["scoring"]["doc_hit"] == 0.0
    assert records[0]["scoring"][PARA] == 1.0
    assert bool(scored_direct["doc_hit"]) is True, (
        "the arm's figure is no longer what `_score` says about this reply")
    assert records[0]["paraphrase_arm"]["doc_paths_top10"] == answer[:10]
    assert records[0]["paraphrase_arm"]["first_doc_rank"] == \
        scored_direct["first_doc_rank"]


def test_a_query_with_no_doc_gold_records_null_not_a_zero(monkeypatch):
    """An entry whose `expect_docs` is empty asks NOTHING of the document leg, so
    pose B can neither hit nor miss it. `_score` answers `doc_hit: False` for such a
    query and `summarize` then drops it from the leg by `_counts_on_leg` (#1663) —
    so the arm has to apply that same absence rule itself, or a bearer with no doc
    gold would land in its denominator as a manufactured miss."""
    rec = _Recall({PARA_TEXT: [GOLD]})
    monkeypatch.setattr(ev, "_vault_recall", rec)
    records = ev.run_eval([_spec("entity-only", para=PARA_TEXT, docs=())],
                          counterfactual=False)
    assert records[0]["expected"]["docs"] == []
    assert records[0]["scoring"][PARA] is None, (
        "a query that asks nothing of the leg is absent from the arm's denominator")
    assert ev.summarize(records)["overall"][PARA_N] == 0


def test_a_failed_pose_b_call_is_recorded_as_null_and_not_as_a_miss(monkeypatch):
    """A transport exception is a harness failure, not a retrieval failure: scoring
    it would put a retriever bug report on a transport bug, and writing 0.0 would
    make an outage read as a semantic finding."""
    rec = _Recall({}, raise_on={PARA_TEXT})
    monkeypatch.setattr(ev, "_vault_recall", rec)
    records = ev.run_eval([_spec("bearer", para=PARA_TEXT)], counterfactual=False)
    assert records[0]["scoring"]["doc_hit"] == 0.0, "pose A still scored normally"
    assert records[0]["scoring"][PARA] is None
    assert "RuntimeError" in records[0]["paraphrase_arm_error"]


# ── clause 4: the published figures, over their own denominator ──────────────

def _records(monkeypatch, specs, answers):
    rec = _Recall(answers)
    monkeypatch.setattr(ev, "_vault_recall", rec)
    out = ev.run_eval(specs, counterfactual=False)
    return out, rec


def test_summary_publishes_the_rate_with_its_own_n_beside_doc_hit_rate(monkeypatch):
    """Clause 4: `doc_hit_paraphrase` and `doc_hit_paraphrase_n` ride in
    `summary.overall`, and `doc_hit_rate` keeps its value and its `ci95` n — the
    arm adds a denominator, it does not join the existing one."""
    a = _spec("hit-both", para=PARA_TEXT)
    b = _spec("hit-a-only", para=PARA_TEXT)
    c = _spec("no-paraphrase-carried")
    records, _ = _records(
        monkeypatch, [a, b, c],
        {a["query"]: [GOLD], PARA_TEXT: [GOLD],
         b["query"]: [GOLD], c["query"]: [GOLD]})
    overall = ev.summarize(records)["overall"]
    assert overall["doc_hit_rate"] == 1.0
    assert overall[PARA] == 1.0
    assert overall[PARA_N] == 2, "n is the paraphrase-bearing subset, not the 3 queries"
    assert (overall.get("ci95") or {}).get("doc_hit_rate", {}).get("n") == 3
    keys = list(overall)
    assert keys[keys.index("doc_hit_rate") + 1] == PARA, (
        "the arm belongs beside the rate it is the invariance direction of")
    assert keys[keys.index(PARA) + 1] == PARA_N


def test_the_rate_divides_the_paraphrase_bearing_subset_alone(monkeypatch):
    """Pose A at 3/3 while pose B hits one of two: the two numbers must stay
    distinguishable, which is the whole reason the arm has its own `n`."""
    a = _spec("a", para=PARA_TEXT)
    b = _spec("b", para=PARA_TEXT)
    c = _spec("c")
    records, _ = _records(
        monkeypatch, [a, b, c],
        {a["query"]: [GOLD], b["query"]: [GOLD], c["query"]: [GOLD],
         PARA_TEXT: [GOLD]})
    # Both bearers share the one paraphrase string here, so pose B hits twice: what
    # is being pinned is the DENOMINATOR (2), not the value.
    overall = ev.summarize(records)["overall"]
    assert overall[PARA_N] == 2
    assert overall["doc_hit_rate"] == 1.0
    assert overall[PARA] == 1.0


def test_with_no_paraphrase_anywhere_the_key_is_null_and_never_zero(monkeypatch):
    """Clause 4, second half: today's corpus state (no `paraphrase` field at all)
    must read as NO VERDICT. A 0.0 here would be indistinguishable from 'the doc
    leg has no semantics', which is precisely the finding this arm exists to
    establish — and a 0.0 on a night that asked nothing is the #1663 defect again."""
    records, _ = _records(monkeypatch, [_spec("only"), _spec("other")], {})
    overall = ev.summarize(records)["overall"]
    assert overall[PARA] is None, "an arm that scored nothing is null, never 0.0"
    assert overall[PARA_N] == 0
    assert overall["doc_hit_rate"] == 0.0, (
        "the existing leg still scores its own subset; only the new arm is null")


#: The names in `summary.overall` that come from the wall clock rather than from the corpus:
#: `latency_ms_avg` is summed over per-query `perf_counter` windows taken inside `run_eval`,
#: and the two ratio keys divide that same total. `retrieval_latency_ms_avg` is a
#: `recall_params` name, listed so a future key of that shape is caught by the same rule.
CLOCK_KEYS = {"latency_ms_avg", "retrieval_latency_ms_avg", "mrr_latency_ms",
              "ndcg10_latency_ms"}


def test_the_arm_leaves_every_existing_figure_byte_identical(monkeypatch):
    """The arm must be a pure addition to `summary.overall`: strip its two keys and
    the rest of the block has to be what the same records produced without it.

    The four `CLOCK_KEYS` are the one exception, and they are compared under a bound
    rather than for equality because they measure the process, not the corpus: pose A's
    window is taken inside `run_eval`, and pose B's call for the SAME query runs before the
    next query's window, so the two `summarize` calls cannot be expected to time each
    other's wall clock identically — measured at authoring as 0.05 ms against 0.0 ms. The
    bound is not a loosening: an implementation that charged pose B's wall time to pose A's
    total (the defect this exception could otherwise hide) adds 19 real vault reads per
    run and trips 1 ms on this tiny fixture before it ever reached a nightly.
    """
    specs = [_spec("a", para=PARA_TEXT), _spec("b")]
    answers = {specs[0]["query"]: [GOLD], PARA_TEXT: ["elsewhere/x.md"],
               specs[1]["query"]: [GOLD]}
    with_arm, _ = _records(monkeypatch, specs, answers)
    summary = ev.summarize(with_arm)["overall"]
    stripped = {k: v for k, v in summary.items() if k not in (PARA, PARA_N)}
    without, _ = _records(monkeypatch, [_spec("a"), _spec("b")],
                          {specs[0]["query"]: [GOLD], specs[1]["query"]: [GOLD]})
    base = ev.summarize(without)["overall"]
    base = {k: v for k, v in base.items() if k not in (PARA, PARA_N)}
    clock = {k: stripped[k] for k in CLOCK_KEYS if k in stripped}
    assert clock, "the summary stopped carrying any wall-clock key, so the bound below is vacuous"
    quality = {k: v for k, v in stripped.items() if k not in clock}
    qbase = {k: v for k, v in base.items() if k not in clock}
    assert quality == qbase, {k: (quality[k], qbase.get(k))
                              for k in quality if quality[k] != qbase.get(k)}
    for key in clock:
        assert abs(clock[key] - base[key]) < 1.0, (
            f"{key} moved {base[key]} -> {clock[key]} ms, more than the 1 ms of scheduling a "
            "second in-process call can cost: pose B's time is landing on pose A's total")


# ── clause 5: nothing gates on it, and no denominator absorbs it ────────────

def test_the_new_key_is_enrolled_in_no_denominator_or_gate():
    """Clause 5's code half, and #4399's rule for `skill_hit_at_1`: an untrended
    arm must be unable to move a promotion verdict or be re-based onto a
    denominator that is not its own.

    `GOLD_BEARING_LEGS` re-defines a rate over the gold-bearing subset in
    `eval/run_eval.py`, and `scripts/eval_trend_stats.py` restates the same table
    independently — a key missing from the first and present in the second would
    re-base it in the trend tool while the writer left it alone, which is the
    silent half of the defect. Both are asserted here, plus the two lists that
    would put it under a confidence interval or under the automod gate.
    """
    assert PARA not in ev.GOLD_BEARING_LEGS
    from scripts.eval_trend_stats import GOLD_BEARING_LEGS as TREND_LEGS
    assert PARA not in TREND_LEGS, (
        "the trend tool restates the denominator table independently of the writer; "
        "a key enrolled in one and not the other is re-based silently")
    assert PARA not in ev.CI_METRICS, (
        "an arm with no interval of its own may not sit in the CI table")
    assert PARA not in ev.HIT_RATE_METRICS
    src = (ROOT / "workers" / "sources" / "automod_regression.py").read_text()
    assert PARA not in src, "the automod regression gate may not compare an untrended arm"


def test_the_arm_is_not_printed_as_part_of_a_gated_line(monkeypatch):
    """The printed doc line is the sentence the nightly quotes in a regression
    claim; `doc_hit_rate` 0.704 (n=88) must not be rendered beside the arm's figure
    in one bracket, because the two divide different subsets and the item forbids
    reading them as the same questions rescored."""
    printed = (ROOT / "eval" / "run_eval.py").read_text()
    for line in printed.splitlines():
        if "doc_hit_rate=" in line and "PARA" in line.upper():
            pytest.fail(f"the doc line mixes the two denominators: {line}")
    assert "doc_hit_paraphrase" in printed, "the arm must be published at all"
