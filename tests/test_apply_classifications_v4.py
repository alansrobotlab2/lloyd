"""#1246 clause 4: apply-classifications-v4 does not re-type a pair whose
verdict is already live.

The extractor used to mint a `mentions` row beside an active classifier-typed
edge on the same (source, target) (the guard is `_index_and_link`'s, pinned in
`tests/test_fact_extractor.py`), and that row put the pair back through
`retype`: the live `uses` was expired and a `uses` inserted again, 3-29% of
each nightly apply's output. Such a record is now counted as `already_typed`
and gets no retype in either mode. Under `--apply` the redundant `mentions`
row is retired on its own, so the pair converges to the one active relation
`retype` guarantees instead of being counted again on every run.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.kg_store import KGStore  # noqa: E402


def _load():
    path = ROOT / "scripts" / "memory" / "apply-classifications-v4.py"
    spec = importlib.util.spec_from_file_location("apply_classifications_v4", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


apply_mod = _load()


@pytest.fixture
def store(tmp_path):
    """A tmp store holding one pair the classifier already typed (with the
    extractor's redundant mentions row beside it) and one bare mentions pair."""
    db = tmp_path / "kg.sqlite"
    st = KGStore(db)
    typed_id = st.edges.add({"source": "Lloyd", "target": "vLLM", "type": "uses",
                             "confidence": 0.9, "provenance": "EXTRACTED_CLASSIFIER_V4"},
                            origin="classifier")
    redundant_id = st.edges.add({"source": "Lloyd", "target": "vLLM", "type": "mentions",
                                 "confidence": 0.8, "provenance": "EXTRACTED"},
                                origin="extractor")
    bare_id = st.edges.add({"source": "Lloyd", "target": "Isaac Lab", "type": "mentions",
                            "confidence": 0.8, "provenance": "EXTRACTED"},
                           origin="extractor")
    st.close()
    classified = tmp_path / "classified"
    classified.mkdir()
    rows = [
        {"source": "Lloyd", "target": "vLLM", "new_type": "uses", "confidence": 0.95,
         "classified_at": "2026-09-24T00:00:00+00:00", "reason": "already live"},
        {"source": "Lloyd", "target": "Isaac Lab", "new_type": "uses", "confidence": 0.95,
         "classified_at": "2026-09-24T00:00:00+00:00", "reason": "real upgrade"},
    ]
    (classified / "classified-v4-batch.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows))
    return {"db": db, "classified": classified, "typed_id": typed_id,
            "redundant_id": redundant_id, "bare_id": bare_id}


def _run(monkeypatch, store, *flags):
    monkeypatch.setattr(sys, "argv", ["apply-classifications-v4.py",
                                      "--classified-dir", str(store["classified"]),
                                      "--db", str(store["db"]), *flags])
    return apply_mod.main()


def _stat(out, name):
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == name:
            return int(parts[1])
    raise AssertionError(f"no `{name}` row in the plan:\n{out}")


def test_dry_run_reports_the_already_typed_pair_and_writes_nothing(
        monkeypatch, store, capsys):
    assert _run(monkeypatch, store, "--dry-run") == 0
    out = capsys.readouterr().out
    assert _stat(out, "already_typed") == 1, out
    assert _stat(out, "upgrades") == 1, "the bare pair is still a real upgrade"

    st = KGStore(store["db"])
    on_pair = {(e["id"], e["type"]) for e in st.edges.active(source="Lloyd", target="vLLM")}
    assert on_pair == {(store["typed_id"], "uses"), (store["redundant_id"], "mentions")}, (
        "a dry run wrote something")
    assert st.edges.by_id(store["bare_id"])["expired_at"] is None
    st.close()


def test_apply_keeps_the_live_verdict_and_retires_only_the_redundant_row(
        monkeypatch, store, capsys):
    """Against the pre-fix tree the typed `uses` is expired with reason
    `... pair re-typed as uses` and a new `uses` row takes its id's place —
    the churn the item measured. Now the typed edge is untouched, the
    redundant mentions row is retired with a reason that says why, and the
    bare pair is upgraded as before."""
    assert _run(monkeypatch, store, "--apply") == 0
    out = capsys.readouterr().out
    assert _stat(out, "already_typed") == 1, out

    st = KGStore(store["db"])
    typed = st.edges.by_id(store["typed_id"])
    assert typed["expired_at"] is None and typed["type"] == "uses"
    on_pair = st.edges.active(source="Lloyd", target="vLLM")
    assert [e["id"] for e in on_pair] == [store["typed_id"]], on_pair
    redundant = st.edges.by_id(store["redundant_id"])
    assert redundant["expired_at"] is not None
    assert "already typed as uses" in redundant["expired_reason"], redundant
    assert "re-typed" not in (typed.get("expired_reason") or "")

    bare = st.edges.by_id(store["bare_id"])
    assert bare["expired_at"] is not None, "the bare pair still gets its upgrade"
    upgraded = st.edges.active(source="Lloyd", target="Isaac Lab")
    assert [e["type"] for e in upgraded] == ["uses"]
    assert upgraded[0]["superseded_edge_id"] == store["bare_id"]
    st.close()


# ── #1453: a pair that carries a human or inferred edge is not this pass's to re-type ──
#
# The v4 guard rail ("human-authored `STATED`, `INFERRED` and already-classifier-
# judged edges are never re-typed by this pass") lived only in the candidate
# filters — `ELIGIBLE_PROVENANCES` and the `type == "mentions"` selection — while
# `EdgeSet.retype` expires *every* other active edge on the pair whatever its
# provenance (`app/kg_store.py`, `pair re-typed as`). Nothing asserted the rail on
# the write path, so one `fact_relate` landing a typed edge on a pair that still
# holds an un-judged `mentions` row was enough: 29,299 pairs sat in that state on
# 2026-09-24, with 0 of them carrying a second active edge yet (live damage zero,
# exposure one write away).
#
# The fix is a plan lane, not a change to `retype`: #925 forbids relaxing the
# one-active-relation-per-pair invariant, and
# `tests/test_kg_store.py::test_retype_keeps_history_and_collapses_the_pair`
# asserts that a retype *does* expire a co-resident `STATED` stray edge. So the
# pass now refuses to issue the retype instead of softening the sweep.

@pytest.fixture
def guarded_store(tmp_path):
    """A tmp store with one pair per lane the v4 apply distinguishes.

    `Lloyd → Obsidian` holds an eligible `EXTRACTED` `mentions` row AND a
    hand-authored `STATED` `uses` row, and the classifier's verdict for that
    pair is `uses` — the violation in its cleanest form: before #1453 the apply
    re-typed the mentions row, the collateral sweep expired the human row with
    reason `v4 reclassified mentions → uses: pair re-typed as uses`, and the
    relation on the pair did not change at all. `Lloyd → Home Assistant` is the
    same shape with an `INFERRED` co-resident. `vLLM → CUDA` carries a prior
    classifier verdict of a *different* type (a re-judgment, which the pass
    still supersedes) and `Lloyd → vLLM` one of the *same* type, so the
    classifier's own lanes stay pinned beside the new one.
    """
    db = tmp_path / "kg.sqlite"
    st = KGStore(db)
    ids: dict[str, int] = {}
    ids["ob_mentions"] = st.edges.add(
        {"source": "Lloyd", "target": "Obsidian", "type": "mentions",
         "confidence": 0.8, "provenance": "EXTRACTED"}, origin="extractor")
    ids["ob_stated"] = st.edges.add(
        {"source": "Lloyd", "target": "Obsidian", "type": "uses",
         "confidence": 0.99, "provenance": "STATED"}, origin="stated")
    ids["ha_mentions"] = st.edges.add(
        {"source": "Lloyd", "target": "Home Assistant", "type": "mentions",
         "confidence": 0.8, "provenance": "EXTRACTED"}, origin="extractor")
    ids["ha_inferred"] = st.edges.add(
        {"source": "Lloyd", "target": "Home Assistant", "type": "depends_on",
         "confidence": 0.7, "provenance": "INFERRED"}, origin="inferred")
    ids["bare"] = st.edges.add(
        {"source": "Lloyd", "target": "Isaac Lab", "type": "mentions",
         "confidence": 0.8, "provenance": "EXTRACTED"}, origin="extractor")
    ids["cuda_mentions"] = st.edges.add(
        {"source": "vLLM", "target": "CUDA", "type": "mentions",
         "confidence": 0.8, "provenance": "EXTRACTED"}, origin="extractor")
    ids["cuda_classifier"] = st.edges.add(
        {"source": "vLLM", "target": "CUDA", "type": "uses",
         "confidence": 0.9, "provenance": "EXTRACTED_CLASSIFIER_V4"}, origin="classifier")
    ids["vllm_mentions"] = st.edges.add(
        {"source": "Lloyd", "target": "vLLM", "type": "mentions",
         "confidence": 0.8, "provenance": "EXTRACTED"}, origin="extractor")
    ids["vllm_classifier"] = st.edges.add(
        {"source": "Lloyd", "target": "vLLM", "type": "uses",
         "confidence": 0.9, "provenance": "EXTRACTED_CLASSIFIER_V4"}, origin="classifier")
    st.close()

    classified = tmp_path / "classified"
    classified.mkdir()
    rows = [
        {"source": "Lloyd", "target": "Obsidian", "new_type": "uses",
         "confidence": 0.95, "classified_at": "2026-09-24T00:00:00+00:00",
         "reason": "same type as the human edge"},
        {"source": "Lloyd", "target": "Home Assistant", "new_type": "depends_on",
         "confidence": 0.95, "classified_at": "2026-09-24T00:00:00+00:00",
         "reason": "same type as the inferred edge"},
        {"source": "Lloyd", "target": "Isaac Lab", "new_type": "uses",
         "confidence": 0.95, "classified_at": "2026-09-24T00:00:00+00:00",
         "reason": "real upgrade"},
        {"source": "vLLM", "target": "CUDA", "new_type": "depends_on",
         "confidence": 0.95, "classified_at": "2026-09-24T00:00:00+00:00",
         "reason": "classifier re-judges its own earlier verb"},
        {"source": "Lloyd", "target": "vLLM", "new_type": "uses",
         "confidence": 0.95, "classified_at": "2026-09-24T00:00:00+00:00",
         "reason": "verdict already live"},
    ]
    (classified / "classified-v4-batch.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows))
    return {"db": db, "classified": classified, "ids": ids}


def test_a_pair_holding_a_stated_or_inferred_edge_is_its_own_plan_lane(
        monkeypatch, guarded_store, capsys):
    """The lane exists and is counted; nothing else's count moves.

    Against the pre-fix tree `protected_pair` is absent from the plan entirely
    and the two guarded pairs are booked as `upgrades` — 4 instead of 2 —
    because the only co-resident index the planner reads
    (`_build_live_typed_index`) filters on `provenance.startswith(
    "EXTRACTED_CLASSIFIER")`, so a `STATED` or `INFERRED` row is invisible to
    it and the pair falls through to `retype`.
    """
    assert _run(monkeypatch, guarded_store, "--dry-run") == 0
    out = capsys.readouterr().out
    assert _stat(out, "protected_pair") == 2, out
    assert _stat(out, "upgrades") == 2, (
        "only the bare pair and the classifier's own re-judgment upgrade")
    assert _stat(out, "already_typed") == 1, out
    assert _stat(out, "total_records") == 5, out
    # Existing lane names are unchanged, so the nightly report still parses.
    for key in ("below_threshold", "still_mentions", "no_eligible_edge",
                "duplicate_pair"):
        assert _stat(out, key) == 0, out

    st = KGStore(guarded_store["db"])
    assert st.edges.by_id(guarded_store["ids"]["ob_stated"])["expired_at"] is None
    assert st.edges.by_id(guarded_store["ids"]["bare"])["expired_at"] is None, (
        "a dry run wrote something")
    st.close()


def test_apply_leaves_the_stated_and_inferred_co_residents_active(
        monkeypatch, guarded_store, capsys):
    """#1453's acceptance check: no retype for a guarded pair, both rows live.

    The pre-fix run expires `ob_stated` and `ha_inferred` with a
    `pair re-typed as` reason and leaves a single classifier row on each pair;
    the human/inferred statement is gone and the relation is unchanged.
    """
    assert _run(monkeypatch, guarded_store, "--apply") == 0
    out = capsys.readouterr().out
    assert _stat(out, "protected_pair") == 2, out

    st = KGStore(guarded_store["db"])
    ids = guarded_store["ids"]
    for pair, held, mentions in (("Obsidian", ids["ob_stated"], ids["ob_mentions"]),
                                 ("Home Assistant", ids["ha_inferred"], ids["ha_mentions"])):
        human = st.edges.by_id(held)
        assert human["expired_at"] is None, f"{pair}: the human row was expelled"
        row = st.edges.by_id(mentions)
        assert row["expired_at"] is None, f"{pair}: the mentions row was re-typed"
        assert "re-typed" not in (human.get("expired_reason") or ""), human
        assert "re-typed" not in (row.get("expired_reason") or ""), row
        on_pair = sorted(e["id"] for e in st.edges.active(source="Lloyd", target=pair))
        assert on_pair == sorted([held, mentions]), (
            f"{pair}: expected exactly the two pre-existing rows, got {on_pair}")
    st.close()


def test_apply_still_upgrades_a_bare_mentions_pair(
        monkeypatch, guarded_store, capsys):
    """The guard is a carve-out, not a freeze: a pair whose only active edge
    is an eligible `mentions` row is upgraded as before, counted in `upgrades`,
    and the new row points back at the expired one."""
    assert _run(monkeypatch, guarded_store, "--apply") == 0
    assert _stat(capsys.readouterr().out, "upgrades") == 2, "both real upgrades land"

    st = KGStore(guarded_store["db"])
    bare = st.edges.by_id(guarded_store["ids"]["bare"])
    assert bare["expired_at"] is not None, bare
    upgraded = st.edges.active(source="Lloyd", target="Isaac Lab")
    assert [e["type"] for e in upgraded] == ["uses"], upgraded
    assert upgraded[0]["superseded_edge_id"] == guarded_store["ids"]["bare"]
    assert upgraded[0]["provenance"] == "EXTRACTED_CLASSIFIER_V4"
    st.close()


def test_apply_still_supersedes_the_classifier_s_own_co_resident_edges(
        monkeypatch, guarded_store, capsys):
    """`EXTRACTED_CLASSIFIER*` co-residents keep both of their lanes.

    `vLLM → CUDA` carries a prior classifier verdict of a *different* type, so
    it is still an upgrade and `retype`'s sweep still expires that stale verb —
    one active relation per pair, which #925 requires and
    `test_retype_keeps_history_and_collapses_the_pair` pins for `STATED` too.
    `Lloyd → vLLM` carries the *same* type, so it counts `already_typed` and
    only the redundant `mentions` row is retired.
    """
    assert _run(monkeypatch, guarded_store, "--apply") == 0
    out = capsys.readouterr().out
    assert _stat(out, "already_typed") == 1, out
    assert _stat(out, "upgrades") == 2, out

    st = KGStore(guarded_store["db"])
    ids = guarded_store["ids"]

    stale = st.edges.by_id(ids["cuda_classifier"])
    assert stale["expired_at"] is not None, "a classifier's own stale verb must still move"
    assert "pair re-typed as depends_on" in (stale["expired_reason"] or ""), stale
    cuda = st.edges.active(source="vLLM", target="CUDA")
    assert [e["type"] for e in cuda] == ["depends_on"], cuda
    assert cuda[0]["superseded_edge_id"] == ids["cuda_mentions"]

    live = st.edges.by_id(ids["vllm_classifier"])
    assert live["expired_at"] is None, live
    redundant = st.edges.by_id(ids["vllm_mentions"])
    assert redundant["expired_at"] is not None, redundant
    assert "already typed as uses" in redundant["expired_reason"], redundant
    st.close()


# ── #5366: a fresh directional verb must not be expelled by an older reverse `related_to` ──
#
# Two records can resolve to ONE live key. `_plan` folds a record whose own
# direction holds no eligible `mentions` edge onto the live edge whenever its
# verb is symmetric (`new_type == "related_to"`), and only afterwards asks
# whether the key is already taken. Until #5366 the first record to reach the
# key always kept it, and arrival order is `_load_v4_records`' JSONL first-seen
# order — neither confidence nor recency. The losers the
# `kg-mention-classifier` run-log named across three cycles: 2026-12-19
# `vllm → NVIDIA uses@0.95`, 2026-12-20 `Swe_Bench → SWE-bench uses@0.90` and
# `LLM → KV Cache uses@0.95`, and 2026-12-21 `AI Agents → Co-RL discusses@0.90`
# (judged that evening, direction_check confirmed) against a reverse
# `related_to@0.85` judged fifteen days earlier.
#
# Only the 2026-12-21 shape is reproducible from the code, and so is the only
# one pinned below: a reverse record can reach another record's key ONLY through
# the symmetric fold, because a directional verb whose own direction holds no
# eligible `mentions` edge is routed to `still_mentions` and books nothing. The
# collision surface is therefore exactly `related_to` versus a directional verb —
# which is why the fix compares verb class before anything else.
#
# The precedence rule now: verb class first (a directional verb takes the key
# from `related_to` at >= the symmetric claim's confidence), then confidence,
# then arrival. Recency is NOT a criterion — 8 of the 9 fresh records that
# disagreed with their own reverse record on 2026-12-21 were the opposite shape
# (a fresh `related_to@0.9` against `Context Windows → Anders Swanson
# discusses@0.95` from 2026-11-09), so a newer-wins rule would promote
# `related_to` over the informative verb 8 times out of 9.


def _edge(src: str, tgt: str, typ: str, conf: float, prov: str) -> dict:
    return {"source": src, "target": tgt, "type": typ, "confidence": conf,
            "provenance": prov}


def _verdict(src: str, tgt: str, new_type: str, conf: float, judged: str,
             reason: str) -> dict:
    return {"source": src, "target": tgt, "new_type": new_type,
            "confidence": conf, "classified_at": judged, "reason": reason,
            "direction_check": "confirmed", "verdict_adjustment": "none"}


def _colliding_store(tmp_path, edges: list[dict], records: list[dict]) -> dict:
    """A tmp store plus a classified dir whose RECORD ORDER is the fixture's.

    `_load_v4_records` returns records in first-seen order, so the record listed
    first here is the record that reaches the key first — the condition that
    used to decide the loss."""
    db = tmp_path / "kg.sqlite"
    st = KGStore(db)
    ids: dict[str, int] = {}
    for e in edges:
        ids[f"{e['source']}->{e['target']}"] = st.edges.add(
            e, origin="classifier"
            if e["provenance"].startswith("EXTRACTED_CLASSIFIER") else "extractor")
    st.close()
    classified = tmp_path / "classified"
    classified.mkdir()
    (classified / "classified-v4-batch.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in records))
    return {"db": db, "classified": classified, "ids": ids}


def _transition_count(out: str, new_type: str) -> int:
    """The plan's `mentions → <new_type>` row, 0 when the table has no such row.

    `_print_plan` prints `  {count:>5}  {old:<10} → {new}`; a displaced booking
    must leave no row behind, not even a zero one."""
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 4 and parts[1:3] == ["mentions", "→"] and parts[3] == new_type:
            return int(parts[0])
    return 0


def test_a_reverse_related_to_loses_the_key_to_a_directional_verdict_reaching_it_later(
        monkeypatch, tmp_path, capsys):
    """Clauses 1 and 2, on the exact shape the 2026-12-21 apply lost.

    The pair held one eligible `mentions` edge (`AI Agents → Co-RL
    mentions@0.75 EXTRACTED`) and a prior classifier verdict in the OTHER
    direction, so only the `related_to` record can fold onto the live key — and
    it reached that key first. The plan still books exactly one change for the
    pair (`upgrades` 1, `duplicate_pair` 1) and that change is `discusses` at
    0.90, with no trace of the displaced booking left in the transition table.
    All eight lane names are still printed, so the nightly report parses as it
    did before.
    """
    store = _colliding_store(tmp_path, [
        _edge("AI Agents", "Co-RL", "mentions", 0.75, "EXTRACTED"),
        _edge("Co-RL", "AI Agents", "related_to", 0.85, "EXTRACTED_CLASSIFIER_V4"),
    ], [
        _verdict("Co-RL", "AI Agents", "related_to", 0.85,
                 "2026-12-06T19:03:54.190612+00:00", "reached the key first"),
        _verdict("AI Agents", "Co-RL", "discusses", 0.90,
                 "2026-12-21T19:03:10.129972+00:00", "directional, at higher confidence"),
    ])
    assert _run(monkeypatch, store, "--dry-run") == 0
    out = capsys.readouterr().out
    assert _stat(out, "total_records") == 2, out
    assert _stat(out, "duplicate_pair") == 1, (
        "the collision is counted whether it was won or lost")
    assert _stat(out, "upgrades") == 1, "one key still books exactly one retype"
    assert _transition_count(out, "discusses") == 1, out
    assert _transition_count(out, "related_to") == 0, (
        "the displaced booking must not stay in the table:\n" + out)
    for name in ("below_threshold", "still_mentions", "no_eligible_edge",
                 "already_typed", "protected_pair"):
        assert _stat(out, name) == 0, out


def test_the_directional_verdict_is_what_lands_under_apply(monkeypatch, tmp_path, capsys):
    """Clause 1's write half, plus clause 2's one-active-edge invariant.

    The edge comes back `discusses` at the directional record's OWN confidence;
    the ordered pair is left with exactly one active edge, as `retype`
    guarantees; and the prior verdict in the reverse direction is untouched —
    re-typing (A,B) never reaches (B,A), which
    `tests/test_apply_classifications_v4_convergence.py::test_a_typed_edge_on_the_reverse_direction_survives_every_pass`
    pins for the pass loop.
    """
    store = _colliding_store(tmp_path, [
        _edge("AI Agents", "Co-RL", "mentions", 0.75, "EXTRACTED"),
        _edge("Co-RL", "AI Agents", "related_to", 0.85, "EXTRACTED_CLASSIFIER_V4"),
    ], [
        _verdict("Co-RL", "AI Agents", "related_to", 0.85,
                 "2026-12-06T19:03:54.190612+00:00", "reached the key first"),
        _verdict("AI Agents", "Co-RL", "discusses", 0.90,
                 "2026-12-21T19:03:10.129972+00:00", "directional, at higher confidence"),
    ])
    assert _run(monkeypatch, store, "--apply") == 0
    out = capsys.readouterr().out
    assert _stat(out, "duplicate_pair") == 1, out
    assert _stat(out, "upgrades") == 1, out

    st = KGStore(store["db"])
    on_pair = st.edges.active(source="AI Agents", target="Co-RL")
    assert [e["type"] for e in on_pair] == ["discusses"], (
        "expected exactly one active edge on the pair: " + str(on_pair))
    landed = on_pair[0]
    assert landed["confidence"] == 0.90, "the winner lands at its own confidence"
    assert landed["provenance"] == "EXTRACTED_CLASSIFIER_V4", landed
    assert landed["superseded_edge_id"] == store["ids"]["AI Agents->Co-RL"], landed
    expired = st.edges.by_id(store["ids"]["AI Agents->Co-RL"])
    assert "v4 reclassified mentions → discusses" in (expired["expired_reason"] or ""), expired
    reverse = [e["type"] for e in st.edges.active(source="Co-RL", target="AI Agents")]
    assert reverse == ["related_to"], reverse
    st.close()


def test_a_fresher_related_to_does_not_displace_a_directional_claim_already_booked(
        monkeypatch, tmp_path, capsys):
    """Clause 4: recency is not a criterion, and the loser is still counted.

    The folded `related_to` arrives later AND at higher confidence (0.95 against
    a booked `uses@0.90`) and still loses, because a directional claim is more
    informative than the symmetric one whatever the calendar said. The displaced
    record is counted in `duplicate_pair` all the same, so the lane keeps
    counting every collision — the ones it wins and the ones it loses.

    This is the one clause whose outcome the pre-fix code already got right (the
    first arrival won, and here the first arrival was the directional verb), so
    it passes against `HEAD`. It is the guard against the wrong fix: a
    prefer-the-newer-record rule takes this pair and lands `related_to@0.95`.
    Freshness-first is not a hypothetical rule — of the 9 records judged on
    2026-12-21 that disagreed with their own reverse record, 8 were exactly this
    shape, a fresh `related_to` against an older directional verb."""
    store = _colliding_store(tmp_path, [
        _edge("Router", "LiteLLM", "mentions", 0.80, "EXTRACTED"),
        _edge("LiteLLM", "Router", "related_to", 0.95, "EXTRACTED_CLASSIFIER_V4"),
    ], [
        _verdict("Router", "LiteLLM", "uses", 0.90,
                 "2026-11-15T19:03:54+00:00", "directional, booked first"),
        _verdict("LiteLLM", "Router", "related_to", 0.95,
                 "2026-12-21T19:03:54+00:00", "fresher and higher-scoring, still symmetric"),
    ])
    assert _run(monkeypatch, store, "--dry-run") == 0
    out = capsys.readouterr().out
    assert _stat(out, "duplicate_pair") == 1, out
    assert _stat(out, "upgrades") == 1, out
    assert _transition_count(out, "uses") == 1, out
    assert _transition_count(out, "related_to") == 0, out

    assert _run(monkeypatch, store, "--apply") == 0
    capsys.readouterr()
    st = KGStore(store["db"])
    landed = [(e["type"], e["confidence"])
              for e in st.edges.active(source="Router", target="LiteLLM")]
    assert landed == [("uses", 0.90)], landed
    st.close()


def test_between_two_directional_claims_on_one_key_confidence_decides_and_a_tie_keeps_first(
        tmp_path):
    """Clause 3, asserted on `_plan` itself.

    `_load_v4_records` keeps ONE record per exact (source, target) — the newest
    `classified_at` — so two records sharing a key exactly never reach the
    planner from the JSONL; the collisions it really sees arrive through the
    reverse fold, pinned through `main()` above and below. Calling `_plan` with
    both records is how the same-class branch of the rule gets pinned with no
    loader in the way: the higher-confidence claim takes the key, and at equal
    confidence the record that reached the key first keeps it, which is today's
    behaviour and stays today's behaviour.
    """
    db = tmp_path / "kg.sqlite"
    st = KGStore(db)
    st.edges.add(_edge("Isaac Lab", "Newton", "mentions", 0.8, "EXTRACTED"),
                 origin="extractor")
    st.close()
    st = KGStore(db)
    now = "2026-12-21T12:00:00+00:00"

    changes, stats, transitions, new_types, redundant = apply_mod._plan(st, [
        _verdict("Isaac Lab", "Newton", "uses", 0.80,
                 "2026-12-01T00:00:00+00:00", "first to reach the key"),
        _verdict("Isaac Lab", "Newton", "depends_on", 0.95,
                 "2026-12-21T00:00:00+00:00", "same verb class, stronger claim"),
    ], 0.6, now)
    assert (stats["duplicate_pair"], stats["upgrades"]) == (1, 1), stats
    assert len(changes) == 1, changes
    assert (changes[0]["new_type"], changes[0]["confidence"]) == ("depends_on", 0.95), changes
    assert transitions[("mentions", "depends_on")] == 1, transitions
    assert ("mentions", "uses") not in transitions, (
        "the displaced transition must leave no zero row in the report")
    assert new_types["depends_on"] == 1 and "uses" not in new_types, new_types
    assert not redundant, redundant

    tied_changes, tied_stats = apply_mod._plan(st, [
        _verdict("Isaac Lab", "Newton", "uses", 0.90,
                 "2026-12-01T00:00:00+00:00", "first to reach the key"),
        _verdict("Isaac Lab", "Newton", "depends_on", 0.90,
                 "2026-12-21T00:00:00+00:00", "equal confidence, so the tie keeps first"),
    ], 0.6, now)[:2]
    assert (tied_stats["duplicate_pair"], tied_stats["upgrades"]) == (1, 1), tied_stats
    assert (tied_changes[0]["new_type"], tied_changes[0]["confidence"]) == ("uses", 0.90), (
        tied_changes)
    st.close()


def test_two_symmetric_claims_on_one_key_the_stronger_confidence_lands(
        monkeypatch, tmp_path, capsys):
    """Clause 3's same-class branch on the input the loader really produces.

    Both records are `related_to` — one on the live direction, one folded onto it
    from the reverse — so verb class cannot decide and confidence does: 0.95
    takes the key from 0.60 even though it arrived second. Equal confidence
    keeps the first arrival, pinned on the direct-`_plan` path above.
    """
    store = _colliding_store(tmp_path, [
        _edge("NotebookLM", "Obsidian", "mentions", 0.80, "EXTRACTED"),
        _edge("Obsidian", "NotebookLM", "related_to", 0.60, "EXTRACTED_CLASSIFIER_V4"),
    ], [
        _verdict("NotebookLM", "Obsidian", "related_to", 0.60,
                 "2026-11-01T00:00:00+00:00", "booked first, weaker claim"),
        _verdict("Obsidian", "NotebookLM", "related_to", 0.95,
                 "2026-12-21T00:00:00+00:00", "folded in later, stronger claim"),
    ])
    assert _run(monkeypatch, store, "--apply") == 0
    out = capsys.readouterr().out
    assert _stat(out, "duplicate_pair") == 1, out
    assert _stat(out, "upgrades") == 1, out

    st = KGStore(store["db"])
    landed = [(e["type"], e["confidence"])
              for e in st.edges.active(source="NotebookLM", target="Obsidian")]
    assert landed == [("related_to", 0.95)], landed
    st.close()
