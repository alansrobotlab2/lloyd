"""Query-seed extraction resolves through the store's alias table (#1260).

The eval's entity leg sat at 0.5 across eight nightly runs while its doc leg
saturated at 1.0. The legs diverged because six of twenty queries had NO expected
entity among the seeds `_extract_entities_from_query` produced: the extractor
ranked entity DIRECTORY names by substring and token overlap and never asked the
store what a name IS, so `Relationship Graph` seeded on `Relationship Graph` and
left `Knowledge Graph` — where that entity's facts, edges and documents live —
unreachable at any seed budget. `app/kg_store.py` holds ~4,000 alias rows saying
exactly that, and `store().resolve` was not called on this path.
"""
import json
import os
import subprocess
import sys
from pathlib import Path



ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402

import app.kg_store as ks  # noqa: E402
from agent_mcp import retrieval  # noqa: E402

from tests._live_data import (KG_ENTITY_FLOOR, require_live_data,
                              require_live_entity_volume, require_live_volume)
from app.paths import KG_DB_RELATIVE, production_data_root  # noqa: E402

# `_pipeline/` is gitignored, so a git worktree — the automod round this runs in —
# has neither `kg.sqlite` nor a fact tree. Same rule `app/uptake.py:lloyd_root` and
# `tests/test_eval_corpus_guard.py` apply: measure the live tree, because a
# worktree's absence of the store is not a measurement of the corpus.
LIVE = production_data_root() / "_pipeline" / "vault-derived"
LIVE_FACTS = LIVE / "facts"
LIVE_KG_DB = LIVE / "kg.sqlite"


# The extractor's own alias-map reader, captured before any test patches it. A folded
# call rebinds to THIS: it reads `retrieval.store`, which the fixture has already
# pointed at the tmp store, so a folded call folds against the fixture's alias rows.
REAL_ALIAS_SURFACE_MAP = retrieval._alias_surface_map


def _write_entity(root: Path, name: str, fact: str) -> None:
    """One entity's fact file, in the shape `agent_mcp/retrieval.py` parses."""
    (root / name).mkdir(parents=True, exist_ok=True)
    (root / name / f"{name}-state.md").write_text(
        "---\n"
        f"entity: {name}\n"
        "facts:\n"
        f"- fact: {fact}\n"
        "  confidence: 0.9\n"
        "  provenance: STATED\n"
        "  created_at: '2026-09-01T00:00:00'\n"
        "---\n"
        f"\n# {name}\n",
        encoding="utf-8")


def _point_the_extractor_at(tmp_path, monkeypatch, entities, aliases=()):
    """A fact tree over `entities` plus a store holding `aliases`, wired in.

    Built through the named routes (`KGStore`, `entities.register`, `aliases.set`)
    rather than hand-written sqlite, so an alias row is what a real sweep would
    write. `retrieval` imports `FACTS_ROOT` and `store` into its own namespace, so
    BOTH names are patched there — patching only `app.kg_store.store` would leave
    the extractor holding the old function and the test would pass or fail for the
    wrong reason.

    The name list comes from the real directory read, not from a stand-in. The fold
    gates a canonical on "does a directory by that name exist", and that answer
    comes from `agent_mcp._shared._get_entity_dirs_cached` — a cached scan whose
    validity is decided by the mtime of the `FACTS_ROOT` it was last pointed at
    (`_shared.py:577-599`). So this patches `_shared.FACTS_ROOT` (the root the scan
    walks) and resets that cache: the fold is then exercised through the same
    code path production uses, including the cache's staleness rule. Patching
    `_get_entity_dirs_cached` itself would have tested the fold's reaction to a
    list of names, which is narrower than the claim being made and would have
    stayed green if the real read never saw the tmp tree. `agent_mcp.facts` holds
    its own import of the name and is repointed too, because `_vault_recall` reads
    facts through it.
    """
    import agent_mcp._shared as shared
    import agent_mcp.facts as facts_mod

    facts = tmp_path / "facts"
    facts.mkdir(parents=True)
    for name in entities:
        _write_entity(facts, name, f"{name} holds the facts about itself")
    db = tmp_path / "kg.sqlite"
    st = ks.KGStore(db)
    for name in entities:
        st.entities.register(name, kind="system")
    for surface, canonical in aliases:
        st.aliases.set(surface, canonical, kind="semantic", origin="test")
    st.close()
    st = ks.KGStore(db)
    for mod in (retrieval, shared, facts_mod):
        monkeypatch.setattr(mod, "FACTS_ROOT", facts, raising=False)
    monkeypatch.setattr(retrieval, "store", lambda: st)
    # Setup-side reset is enough: the cache's own validity rule compares the mtime
    # of the root it last scanned, so once monkeypatch restores the real root the
    # next reader rescans rather than reusing this test's names.
    shared._invalidate_entity_dirs_cache()
    return st


def test_a_query_phrased_as_an_alias_seeds_on_the_alias_canonical(tmp_path, monkeypatch):
    """Clause 1's mechanism: an alias surface seeds on the entity's canonical.

    `Relationship Graph` is in the alias table pointing at `Knowledge Graph`, so a
    query worded with the alias must put the canonical into the seed list. Before
    this the query seeded only on the alias surface and on substring neighbours of
    it, and the canonical appeared only if the query happened to contain it.
    """
    _point_the_extractor_at(
        tmp_path, monkeypatch, ["Knowledge Graph", "Relationship Graph"],
        [("Relationship Graph", "Knowledge Graph")])
    seeds = [n for n, _ in retrieval.extract_entities_from_query(
        "what is the quality of the relationship graph") or []]
    assert "Knowledge Graph" in seeds, (
        f"the alias surface was scored and its canonical never reached the list: {seeds}")


def test_the_alias_seed_is_kept_beside_its_canonical(tmp_path, monkeypatch):
    """The fold is additive, because the doc leg must not move.

    The alias's own directory holds facts too. Substituting the canonical for the
    surface would trade a seed the doc leg already hits for the entity-leg gain,
    and the nightly trend cannot read an entity number that moved the doc number.
    """
    _point_the_extractor_at(
        tmp_path, monkeypatch, ["Knowledge Graph", "Relationship Graph"],
        [("Relationship Graph", "Knowledge Graph")])
    seeds = [n for n, _ in retrieval.extract_entities_from_query(
        "what is the quality of the relationship graph") or []]
    assert "Knowledge Graph" in seeds and "Relationship Graph" in seeds, seeds


def test_an_alias_to_a_name_with_no_facts_never_becomes_a_seed(tmp_path, monkeypatch):
    """The canonical has to be readable, or the fold seeds on nothing.

    `Dangling Index` is an alias whose target has no directory. Seeding on it would
    spend a slot on an entity with no facts to read — turning an alias hit into a
    guaranteed fact-leg miss, which is a worse failure than the one being fixed.
    """
    _point_the_extractor_at(
        tmp_path, monkeypatch, ["Relationship Index", "Dangling Index"],
        [("Dangling Index", "Nowhere Entity")])
    seeds = [n for n, _ in retrieval.extract_entities_from_query(
        "what is in the dangling index") or []]
    assert "Nowhere Entity" not in seeds, seeds


def test_an_unreadable_store_seeds_lexically_rather_than_reporting_no_seeds(tmp_path, monkeypatch):
    """No store must not read as "this query names no entity".

    `_alias_surface_map` folds nothing when the store will not open, and the
    extractor still ranks directory names. A path that raised instead would take
    the seed list — and with it every entity-leg score — to zero on a broken store,
    reporting an infrastructure fault as a retrieval regression.
    """
    _point_the_extractor_at(tmp_path, monkeypatch, ["Knowledge Graph"])

    def _refuse():
        raise ks.StoreUnavailable("no store on this path")

    monkeypatch.setattr(retrieval, "store", _refuse)
    out = retrieval.extract_entities_from_query("what is the knowledge graph")
    assert any("knowledge graph" in n.lower() for n, _ in out), out


def _run_against_the_live_corpus(script: str) -> dict:
    """Run `script` with the corpus, the fact tree and the store the eval scores.

    A subprocess because `agent_mcp._shared.FACTS_ROOT` and the configured store
    path are process-global: setting them in-process would repoint every later test
    in the suite, which is the failure `tests/test_kg_store.py` keeps visible. The
    `LLOYD_*` env vars are read at import, so this is the only route in.
    """
    # The assert this replaces said it itself — "an absent store is not a verdict
    # about the corpus and must not be reported as one" — and then reported it as
    # one anyway, which after the 2026-09-22 deletion is a red node at base in every
    # round. The fact markdown was re-derived from the vault; kg.sqlite was not,
    # because its edges were classified over time and no run reproduces them.
    require_live_data(LIVE_FACTS, "the derived fact tree")
    require_live_data(LIVE_KG_DB, "the knowledge-graph store", kind="file")
    # Absent and present-but-stub are different facts, and only the first was handled.
    # With a 30-entity / 0-edge sqlite at this path every gold `expect_entities` name
    # resolves to nothing (`unresolvable` listed 96 of 100 on 2026-09-23) and the
    # anchorless residue is a measurement of the stub, so all three guards that read
    # the live corpus reported red at base and blocked the automod `tests` rung on
    # every tree. The row count is read through `app.kg_store`, the one opener, and
    # handed to the SAME floor the corpus guard uses, so the two files cannot
    # disagree about what "too small to discriminate" means. Zero rows is not taken
    # here: an empty table stays the caller's failing verdict, never a skip.
    _store = ks.KGStore(LIVE_KG_DB)
    try:
        _rows = list(_store.entities.all())
    finally:
        _store.close()
    require_live_entity_volume(_rows, LIVE_KG_DB)
    env = dict(os.environ)
    env["LLOYD_FACTS_ROOT"] = str(LIVE_FACTS)
    env["LLOYD_KG_DB"] = str(LIVE_KG_DB)
    res = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=600)
    assert res.returncode == 0, f"{res.stdout}\n{res.stderr}"
    return json.loads(res.stdout.strip().splitlines()[-1])


def _recall_fact_entities(monkeypatch, tmp_path, entities, aliases, query, width, *, fold=True):
    """Ask `vault._vault_recall` what facts it returns at an explicit seed width.

    This is the seam the fold's extra seed is spent on. `RECALL_SEED_TOP_K` is a
    slice in a different module from the one that builds the ranking, so a test that
    stopped at `extract_entities_from_query` would have verified a list nobody
    consumes: the ranking is additive only up to the width, and past it a canonical
    takes a slot a lexically-matched name used to hold. Driving the real tool tells us
    which happened, and the observable is the returned FACTS — a seed that survives
    the cut contributes its entity's facts, one that does not contributes nothing and
    leaves no trace in the seed list.
    """
    import agent_mcp.vault as vault

    # Its own tree per call: a test that reads the fold off and then on re-enters here
    # with the same `tmp_path`, and a second `facts/` under the same root would collide.
    _point_the_extractor_at(tmp_path / ("folded" if fold else "unfolded"),
                            monkeypatch, entities, list(aliases.items()))
    # Bound on BOTH branches. A `monkeypatch` patch lives for the whole test, so setting
    # it only on the unfolded branch leaves the folded call reading an empty map — the
    # reading comes out as a no-op fold and the test fails claiming the fold is free.
    # The folded branch therefore rebinds to the module's real function.
    monkeypatch.setattr(retrieval, "_alias_surface_map",
                        (lambda: {}) if not fold else REAL_ALIAS_SURFACE_MAP)
    monkeypatch.setattr(vault, "_qmd_daemon_search", lambda *a, **k: [])
    out = vault._vault_recall({"query": query, "limit": 5, "grep_code": False},
                              seed_top_k=width)
    assert "error" not in out, out
    return {f.get("entity") for f in out.get("facts") or []}


# Three entity directories, a query that names two of them, and one alias row. The
# two names the query spells out score 5.9 and 5.55 — the width decides, not the score.
_SEAM_ENTITIES = ["Relationship Graph", "Knowledge Graph", "Noise Floor"]
_SEAM_ALIASES = {"relationship graph": "Knowledge Graph"}
_SEAM_QUERY = "what's the noise floor in our relationship graph?"


def test_the_folded_canonical_reaches_the_facts_the_real_seeder_asks_for(tmp_path, monkeypatch):
    """Finding 1 of the review, additive half: the canonical is a seed `vault` uses.

    With room for all three names the fold changes the recall's OUTPUT and not only
    its input: the canonical's own fact file is retrieved, because `vault` asked for
    that entity's facts by name and the store answered. This is the reading the #1199
    fix depends on — a query phrased as an alias reaching the entity it means.
    """
    got = _recall_fact_entities(monkeypatch, tmp_path, _SEAM_ENTITIES, _SEAM_ALIASES,
                                _SEAM_QUERY, width=3)
    assert {"Knowledge Graph", "Relationship Graph", "Noise Floor"} <= got, got


def test_the_fold_costs_a_seed_when_the_width_has_no_room_for_it(tmp_path, monkeypatch):
    """Finding 1 of the review, priced half: at a tight width the extra seed is not free.

    Cut the width to two and the fold's canonical takes a slot — `Noise Floor`'s fact
    stops coming back, and the test asserts that rather than excusing it. The bound
    that keeps the price honest, and what the comment in `extract_entities_from_query`
    claims, is that a canonical is scored IDENTICALLY to the alias surface that earned
    it and never above it, so the seed it displaces is one the ranking had already
    placed no higher than it. The unfolded pair is the control: without the fold
    `Noise Floor` held that slot because nothing had folded `Knowledge Graph` in.
    """
    without = _recall_fact_entities(monkeypatch, tmp_path, _SEAM_ENTITIES, _SEAM_ALIASES,
                                    _SEAM_QUERY, width=2, fold=False)
    assert without == {"Relationship Graph", "Noise Floor"}, without
    with_fold = _recall_fact_entities(monkeypatch, tmp_path, _SEAM_ENTITIES, _SEAM_ALIASES,
                                      _SEAM_QUERY, width=2)
    assert "Knowledge Graph" in with_fold, with_fold
    assert "Noise Floor" not in with_fold, (
        "the fold is supposed to cost the tail seed at this width — if nothing is "
        "displaced any more this test is asserting a price nobody pays")


_WIDTH_SCRIPT = """
import json, sys, yaml
sys.path.insert(0, '.')
from agent_mcp import retrieval
from agent_mcp.vault import RECALL_SEED_TOP_K

qs = yaml.safe_load(open('eval/vault_recall_queries.yaml'))['queries']
real = retrieval._alias_surface_map
displaced = []
for q in qs:
    retrieval._alias_surface_map = lambda: {}
    base = retrieval.extract_entities_from_query(q['query']) or []
    retrieval._alias_surface_map = real
    now = retrieval.extract_entities_from_query(q['query']) or []
    bs, ns = dict(base), dict(now)
    bk = [e for e, _ in base[:RECALL_SEED_TOP_K]]
    nk = [e for e, _ in now[:RECALL_SEED_TOP_K]]
    # Evicted from the window, and everything the fold put INTO the window at a score
    # it did not previously hold there — either a name absent from the unfolded
    # ranking entirely, or one the fold raised. Both are what a lost seed gave its
    # slot to, and they are scored differently, so both carry their two scores.
    lost = [(e, bs[e]) for e in bk if e not in nk]
    gained = [(e, bs.get(e), ns[e]) for e in nk
              if e not in bk or ns[e] > bs.get(e, 0.0) + 1e-9]
    if lost:
        displaced.append({'id': q['id'],
                     'lost': [[e, round(s, 4)] for e, s in lost],
                     'gained': [[e, (None if b is None else round(b, 4)), round(f, 4)]
                                for e, b, f in gained]})
print(json.dumps({'width': RECALL_SEED_TOP_K, 'displaced': displaced}))
"""


def test_the_fold_never_costs_a_seed_that_outscored_the_canonical_that_replaced_it():
    """The bound, measured over the shipped corpus at the shipped width.

    `RECALL_SEED_TOP_K` truncates in another module, so "the fold is additive" is only
    true where there is room. This reads the real store and real entity tree through
    the real extractor and asks, for every shipped query, which seeds the fold
    actually costs at production width — then checks the strongest statement that
    survives contact with the tie-break: a seed the fold displaces never scored higher
    than the best seed the fold seated. Where that is false the fold is spending a
    matched seed to buy a weaker canonical, and the fold needs a score floor — which is
    exactly the question the seam-unverified finding raised.
    """
    out = _run_against_the_live_corpus(_WIDTH_SCRIPT)
    displaced = out["displaced"]
    assert out["width"] == 10, out["width"]
    for row in displaced:
        max_lost = max(s for _e, s in row["lost"])
        max_gained = max(after for _e, _before, after in row["gained"])
        assert max_gained >= max_lost - 1e-9, (
            f"{row['id']}: the fold evicted {row['lost']} (best {max_lost}) for "
            f"{row['gained']} (best {max_gained}) — a matched seed spent on a weaker "
            "canonical, which means a canonical is now being scored ABOVE the alias "
            "surface that earned it")
    # Positive control: a displacement really is being paid, so the loop above is not a
    # green over an empty list. `autonomy-pipeline` is the query that pays, and its
    # exact shape is pinned: `Autonomy Data Pipeline` was already in the ranking at
    # 0.3333 (rank 12, token overlap), the fold raised it to 0.5 (its alias surface
    # `Pipeline`), and the width then dropped `Lloyd's autonomy pipeline` at 0.3333.
    # The gold entity was promoted and the tail name gave way to it — the ordering
    # doing its job, not a match traded away.
    #
    # That shape was a property of the pre-2026-09-22 store. The graph rebuilt on
    # 2026-09-23 holds no `Lloyd's autonomy pipeline` row and its corpus displaces
    # nothing at production width, so the loop above has nothing to check. That is
    # a named skip, not a pass: an empty `displaced` is exactly the vacuous green
    # this control exists to refuse. When a displacement reappears, pin its shape.
    require_live_volume(displaced, 1, LIVE_KG_DB, "the fold's live displacement set",
                        noun="displacements")


_CORPUS_SCRIPT = """
import json, sys
sys.path.insert(0, '.')
import yaml
from agent_mcp.retrieval import extract_entities_from_query
from agent_mcp import vault
import eval.run_eval as ev
from app.kg_store import store

qs = yaml.safe_load(open('eval/vault_recall_queries.yaml'))['queries']
recs = []
for q in qs:
    seeds = [e for e, _ in (extract_entities_from_query(q['query']) or [])
             [:vault.RECALL_SEED_TOP_K]]
    recs.append({'id': q['id'], 'category': q.get('category', '?'),
                 'seeds_extracted': seeds,
                 'expected': {'entities': q.get('expect_entities') or []}})
anchorless = ev.anchorless_queries(recs)
# The pre-#1319 half is the first 20 entries in file order, which
# tests/test_eval_corpus_guard.py::test_the_gold_set_is_big_enough_for_its_own_power_claim
# pins as exactly the original 20 ids. Splitting here rather than re-listing them
# keeps one source of truth for what "the original corpus" means.
anchorless_first20 = [a for a in anchorless if a in {q["id"] for q in qs[:20]}]

st = store()
names = set(st.entities.all())
unresolvable = []
for q in qs:
    for e in (q.get('expect_entities') or []):
        c = st.resolve(e)
        if c is None or c not in names:
            unresolvable.append({'id': q['id'], 'expect': e, 'resolved': c})
print(json.dumps({'anchorless': anchorless,
                  'anchorless_first20': anchorless_first20,
                  'n_queries': len(qs),
                  'unresolvable': unresolvable}))
"""


def test_the_anchorless_residue_survives_the_corpus_growth_and_is_pinned():
    """#1260's five are still exactly the anchorless ones among the original 20.

    Clause 1's number was 6 → 5 over the 20-query corpus: `graph-quality` is the
    alias case that contract removed (the query says `relationship graph`, the
    alias table resolves that to `Knowledge Graph`, and the gold entity IS
    `Knowledge Graph`), and the five survivors have gold entities related to the
    query only semantically — no lexical path exists at any seed budget.

    #1319 grew the corpus to 87 queries and 19 of the 67 additions are anchorless
    for the same reason — a gold entity no seed extractor can reach lexically — so
    the residue is 24 of 87 and the entity leg's measured ceiling moves from
    (20−5)/20 = 0.750 to (87−24)/87 = 0.724 — 23 of 81, (81−23)/81 = 0.716, since
    the 2026-09-21 gold audit dropped six queries the vault cannot answer. Both halves are pinned: the original
    five by id (a gold that silently stops, or starts, being lexically reachable is
    exactly what #1260 watches), and the grown residue in full, because that count
    is the denominator every baseline artifact carries. Reaching zero remains
    #1164's recall arm, not this contract.

    Re-pinned 2026-09-23 against the graph rebuilt after the 2026-09-22 deletion:
    25 of 81, ceiling 0.691, and 8 of the original 20. The store is re-extracted
    rather than grown, so entity names moved (21 gold labels were re-pointed in
    `eval/vault_recall_queries.yaml`) and the alias table restarted at 49 rows,
    which is why `graph-quality` is back: its `relationship graph` alias is gone.

    2026-09-24 (#1354): five queries answered by the checkout's architecture docs
    carry no gold entities, so they cannot be anchorless — the residue stays 25 and
    only the denominator moves, 25 of 86, ceiling 0.709.

    2026-09-28 (#1662): those five queries are retired, and the same thing happens
    again for the same reason — they never carried entity gold, so no id joins or
    leaves the residue and only the denominator moves, now 25 of 81, ceiling 0.691.
    The id list above is unchanged byte for byte, which is what makes that safe to
    re-pin: a residue that changed MEMBERSHIP is a different finding and needs its own
    argument, not a tuple edit.

    2026-11-06 (#3844): the membership moved, so here is the argument. `nightly-cannot-tell`
    ("why the nightly retrieval run always says it cannot tell whether anything
    changed", gold `Nightly Retrieval Eval`) is no longer anchorless because the seed
    extractor now emits `Retrieval` for its own text, and the live store carries an
    entity by exactly that name — measured at HEAD: `extract_entities_from_query`
    returns `["Retrieval"]` for that query and `store().resolve("Retrieval")` is
    `Retrieval`. #1260's rule counts a seed that is a SUBSTRING of a gold name as an
    anchor, and "retrieval" sits inside "nightly retrieval eval", so the query leaves
    the residue: 24 of 81, ceiling (81−24)/81 = 0.704. Neither the corpus nor the
    extractor moved — the gold is still `Nightly Retrieval Eval` in
    `eval/vault_recall_queries.yaml`, `agent_mcp/retrieval.py` was last touched
    2026-09-26 and this pin 2026-09-28 — so it is the nightly-re-extracted graph that
    grew the name, the same mechanism that put `graph-quality` back on 2026-09-23.

    Name that anchor rather than celebrate it: the seed is the generic word
    `Retrieval`, reached from the query's own wording, and it is not a path to the
    note the gold names. The ceiling therefore rose because the vocabulary gained a
    one-word entity, not because retrieval got better, and every baseline artifact
    carrying this denominator inherits the move. Whether a fragment seed should count
    as an anchor at all is #1260's rule and not this round's to change;
    `test_a_fragment_seed_anchors_only_a_gold_that_contains_it` pins the rule as it
    stands in both directions, so a reader can see which word moved the number and
    what still keeps a query in the residue.
    """
    out = _run_against_the_live_corpus(_CORPUS_SCRIPT)
    assert out["anchorless_first20"] == [
        "backlog-363", "kg-maintenance-tasks", "qwen38-local-serving", "graph-quality",
        "godnode-threshold", "relationships-location", "memory-persistence",
        "robotics-projects"], out["anchorless_first20"]
    assert out["anchorless"] == [
        "backlog-363", "kg-maintenance-tasks", "qwen38-local-serving", "graph-quality",
        "godnode-threshold", "relationships-location", "memory-persistence",
        "robotics-projects", "gpu-model-naming-collision", "browser-tool-validation",
        "three-d-printing-calibration", "automod-to-entity-guard",
        "job-that-changes-its-own-code", "stop-auto-merging-entities",
        "cheaper-model-every-turn", "facts-that-contradict",
        "browser-tool-falls-back", "gpu-ram-thin-should-not-reboot",
        "alarm-comes-back-after-fixed", "numbers-differ-after-rebuild",
        "djev-decision-engine-integration", "ambient-prefetch-ttl-reclaim",
        "isaac-gr00t-n17", "graph-rerank-ab-cache",
    ], out["anchorless"]
    ceiling = (out["n_queries"] - len(out["anchorless"])) / out["n_queries"]
    # 2026-11-10: the five checkout-doc queries came back (81 -> 86). None joins the
    # residue — the list above is unchanged — so only the denominator moves:
    # (86-24)/86 = 0.721.
    # 2026-11-25, #4551: #4357's two `plans` rows — `collection-overlap-rung-handoff`
    # (plans/handoff-2180-collection-overlap.md) and `browser-upload-files-spec`
    # (plans/browser-upload-files.md) — are the whole of the next growth, 86 -> 88, and
    # neither joins the residue: the list above is byte-identical at 24 ids, so again
    # only the denominator moves, (88-24)/88 = 0.727. Re-measured from the corpus by
    # this node's own run, not typed in: the assertion below failed at (24, 88, 0.727)
    # before this line was moved.
    assert (len(out["anchorless"]), out["n_queries"], round(ceiling, 3)) == (
        24, 88, 0.727
    ), f"{len(out['anchorless'])} anchorless of {out['n_queries']} queries"


def test_a_fragment_seed_anchors_only_a_gold_that_contains_it():
    """#1260's anchor rule, pinned in both directions, because #3844's re-pin rests
    on it: a seed counts as an anchor when it IS a gold name or is a SUBSTRING of one.

    That substring arm is what let `nightly-cannot-tell` out of the residue — the
    extractor's generic `Retrieval` is inside the gold `Nightly Retrieval Eval` — so
    the first case pins the rule that moved the number. The second case is what keeps
    the metric from having quietly become "did the extractor say anything at all": a
    query whose only seed is that same `Retrieval` but whose gold is `Knowledge Graph`
    has no lexical path to its answer and stays in the residue. The third is the
    original meaning, an exact-name anchor.

    Synthetic records, deliberately: this is the rule, not the corpus, and it must
    still discriminate on a graph that has been rebuilt out from under the live pin
    above. `_run_against_the_live_corpus` re-measures the residue; this node makes
    the reason a residue change is admissible checkable without the store.
    """
    from eval.run_eval import anchorless_queries

    recs = [
        # #3844's case: fragment of the gold, reached from the query's own words.
        {"id": "nightly-cannot-tell", "seeds_extracted": ["Retrieval"],
         "expected": {"entities": ["Nightly Retrieval Eval"]}},
        # Same seed, an unrelated gold: still nowhere to start.
        {"id": "seeds-but-none-of-them-hers", "seeds_extracted": ["Retrieval"],
         "expected": {"entities": ["Knowledge Graph"]}},
        # The rule's original case: the seed is the gold.
        {"id": "exact-anchor", "seeds_extracted": ["Knowledge Graph"],
         "expected": {"entities": ["Knowledge Graph"]}},
        # Nothing extracted at all, with gold to reach.
        {"id": "no-seeds", "seeds_extracted": [],
         "expected": {"entities": ["Knowledge Graph"]}},
        # Gold-free: unscorable on this leg, so never in the residue (#1354).
        {"id": "no-gold", "seeds_extracted": [], "expected": {"entities": []}},
        # Field absent rather than empty — not an observation (#1260).
        {"id": "unrecorded", "expected": {"entities": ["Knowledge Graph"]}},
    ]
    assert anchorless_queries(recs) == [
        "seeds-but-none-of-them-hers", "no-seeds"], (
        "the substring arm admitted a query it should not have, or the rule stopped "
        "requiring any overlap at all")


_SEEDING_SCRIPT = """
import json, sys
sys.path.insert(0, '.')
import yaml
from agent_mcp import vault
from agent_mcp.retrieval import recall_seeds, extract_entities_from_query
import eval.run_eval as ev

qs = yaml.safe_load(open('eval/vault_recall_queries.yaml'))['queries']
def recs(fn):
    return [{'id': q['id'], 'expected': {'entities': q.get('expect_entities') or []},
             'seeds_extracted': fn(q['query'])} for q in qs]
off = ev.anchorless_queries(recs(lambda t: [e for e, _ in (extract_entities_from_query(
    t, semantic=False) or [])][:vault.RECALL_SEED_TOP_K]))
on = ev.anchorless_queries(recs(lambda t: recall_seeds(t, vault.RECALL_SEED_TOP_K)))
print(json.dumps({'off': off, 'on': on}))
"""


def test_regenerated_aliases_plus_semantic_seeding_reduce_the_anchorless_count(tmp_path):
    """#1486 clause 5: over the checked-in gold set, the regenerated alias table
    (applied to a COPY of the live store) plus `retrieval.entity_seeding`'s
    alias-surface matching and semantic seeds strictly reduce the count
    `eval/run_eval.py` reports as `anchorless_query_count` — and anchor no query
    the lexical seeds anchored that they now lose.

    Measured 2026-09-25 against the 2026-09-25 store: 25 → 16 of 66 (the eval's
    own rule), `eval/measurements/entity-anchoring-2026-09-25.md`. Needs the
    entity-vector index (`scripts/memory/build_entity_vectors.py`) and the
    Qwen3-Embedding-0.6B weights; a machine without either is a named skip.
    """
    require_live_data(LIVE_FACTS, "the derived fact tree")
    require_live_data(LIVE_KG_DB, "the knowledge-graph store", kind="file")
    from app import paths
    vec = Path(os.environ.get("LLOYD_ENTITY_VECTORS") or paths.ENTITY_VECTORS_DIR)
    if not (vec / "vectors.npy").exists():
        pytest.skip(f"no entity-vector index at {vec}: build it with "
                    "scripts/memory/build_entity_vectors.py (or point LLOYD_ENTITY_VECTORS at one)")
    try:
        from app import qwen3_embed
        qwen3_embed.model_dir()
    except FileNotFoundError as exc:
        pytest.skip(str(exc))
    copy = tmp_path / "kg-copy.sqlite"
    live = ks.KGStore(LIVE_KG_DB)
    try:
        require_live_entity_volume(list(live.entities.all()), LIVE_KG_DB)
        live.backup(copy)
    finally:
        live.close()
    env = dict(os.environ, LLOYD_FACTS_ROOT=str(LIVE_FACTS), LLOYD_KG_DB=str(copy),
               LLOYD_ENTITY_VECTORS=str(vec))
    env.pop("LLOYD_ENTITY_SEEDING", None)   # conftest's kill switch: this test IS the feature
    regen = subprocess.run([sys.executable, "scripts/memory/regenerate_aliases.py", "--apply"],
                           cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=300)
    assert regen.returncode == 0, regen.stderr
    overlay = tmp_path / "seeding.yaml"
    overlay.write_text("retrieval:\n  entity_seeding:\n    alias_surfaces: true\n"
                       "    semantic:\n      enabled: true\n      k: 3\n")
    env["LLOYD_CONFIG_OVERLAY"] = str(overlay)
    res = subprocess.run([sys.executable, "-c", _SEEDING_SCRIPT], cwd=str(ROOT), env=env,
                         capture_output=True, text=True, timeout=900)
    assert res.returncode == 0, res.stderr[-2000:]
    out = json.loads(res.stdout.strip().splitlines()[-1])
    assert len(out["on"]) < len(out["off"]), out
    assert set(out["on"]) <= set(out["off"]), sorted(set(out["on"]) - set(out["off"]))


def test_every_gold_entity_name_resolves_to_an_entity_the_store_can_return():
    """Clause 3: no expectation names something the store cannot return.

    Every `expect_entities` string must resolve through `store().resolve` onto a
    name that IS an entity row. `Nightly Reflection` was the last offender — a real
    directory, but an ALIAS row whose canonical is `Nightly Reflection Pipeline`, so
    the scorer was asked to find a spelling retrieval does not emit. Query TEXT is
    unchanged throughout: the audit rule at the top of the corpus file forbids
    substituting an easier question, and editing a query would silently change what
    every other test in this file measures.
    """
    out = _run_against_the_live_corpus(_CORPUS_SCRIPT)
    assert out["unresolvable"] == [], out["unresolvable"]


# ── #1394: a store that exists but is too small to discriminate ───────────────
#
# These three guards call the same runner, so one gate covers all three, and the
# three below pin that gate. They are deliberately hermetic — the roots are pointed
# at a tmp file and the sanctioned opener is patched — because the point is the
# runner's DECISION at a given row count, not what the machine's store happens to
# hold today. `tests/test_eval_corpus_guard.py::
# test_both_kg_guards_route_through_the_one_floor_helper` pins that both files reach
# this through the one shared helper rather than a second copy of the number.

class _RowCountStore:
    """A stand-in store opened at `path`, holding exactly `n_rows` entity rows."""

    def __init__(self, path, n_rows: int = 30):
        self.path = Path(path)
        self.n_rows = n_rows

    class _Entities:
        def __init__(self, owner):
            self._owner = owner

        def all(self):
            return [f"Leftover Stub Entity {i:05d}" for i in range(self._owner.n_rows)]

    @property
    def entities(self):
        return _RowCountStore._Entities(self)

    def close(self):
        return None


def _point_the_runner_at_a_stub_store(monkeypatch, tmp_path, n_rows):
    """Give the runner a present fact tree, a present sqlite file, and `n_rows` rows."""
    facts = tmp_path / "facts"
    facts.mkdir()
    db = tmp_path / "kg.sqlite"
    db.write_text("not really sqlite\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "LIVE_FACTS", facts)
    monkeypatch.setattr(sys.modules[__name__], "LIVE_KG_DB", db)
    monkeypatch.setattr(ks, "KGStore", lambda path: _RowCountStore(path, n_rows))
    return db


_LIVE_CORPUS_NODES = (
    test_the_fold_never_costs_a_seed_that_outscored_the_canonical_that_replaced_it,
    test_the_anchorless_residue_survives_the_corpus_growth_and_is_pinned,
    test_every_gold_entity_name_resolves_to_an_entity_the_store_can_return,
)


@pytest.mark.parametrize("node", _LIVE_CORPUS_NODES, ids=lambda f: f.__name__)
def test_a_below_floor_live_store_skips_the_guard_naming_floor_count_and_path(
        node, monkeypatch, tmp_path):
    """Clause 2: each of the three seed guards skips by name, with all three numbers.

    The defect this pins is narrower than the one it replaces. Total absence already
    skipped: `SM_20260923_034250` promoted at 03:51:45Z with `kg.sqlite` missing and
    39 named skips. It was the 30-entity stub appearing at that same path that turned
    those skips into five hard failures — this file's three plus two in
    `test_eval_corpus_guard.py` — so a guard that only asks "is the file there" is the
    guard that blocks every promotion after a partial rebuild.
    """
    db = _point_the_runner_at_a_stub_store(monkeypatch, tmp_path, 30)

    with pytest.raises(pytest.skip.Exception) as exc:
        node()
    reason = str(exc.value)
    assert "holds 30 entity rows" in reason, f"{node.__name__}: {reason}"
    assert f"the {KG_ENTITY_FLOOR}-entity floor" in reason, f"{node.__name__}: {reason}"
    assert str(db) in reason, f"{node.__name__} skipped without naming the store: {reason}"


def test_a_store_at_the_floor_answers_rather_than_skipping(monkeypatch, tmp_path):
    """The floor admits a real index: at the number, the runner runs.

    Paired with the skip above so the gate cannot be widened to "always skip" without
    going red here — the same non-vacuity discipline the corpus guard holds itself to.
    """
    _point_the_runner_at_a_stub_store(monkeypatch, tmp_path, KG_ENTITY_FLOOR)

    try:
        out = _run_against_the_live_corpus("import json; print(json.dumps({'ran': True}))")
    except pytest.skip.Exception as exc:
        pytest.fail(f"a store holding exactly the {KG_ENTITY_FLOOR}-entity floor "
                    f"skipped instead of answering: {exc}")
    assert out == {"ran": True}, out


def test_a_zero_row_live_store_is_not_skipped_by_this_gate(monkeypatch, tmp_path):
    """Zero rows is a failing verdict in the caller, never a skip in the gate.

    `sqlite3.connect` CREATES an absent database and `_init_schema()` fills it with
    empty tables — the false-clean `tests/test_kg_store.py::
    test_default_store_refuses_an_absent_database_and_creates_no_file` exists to stop.
    So "the file is there and holds no rows" is a fact worth failing on, and this gate
    hands the count to the shared helper and stays out of the way; the guard's own
    refusal is what answers.
    """
    _point_the_runner_at_a_stub_store(monkeypatch, tmp_path, 0)

    # The script is trivial on purpose: this pins that the GATE does not fire at 0
    # rows, so the verdict it lets through is the guard's own, downstream.
    try:
        out = _run_against_the_live_corpus("import json; print(json.dumps({'ran': True}))")
    except pytest.skip.Exception as exc:
        pytest.fail(f"a 0-row store must not skip: {exc}")
    assert out == {"ran": True}, out


# ── #3907 clause 2: the loader reports what it is reading, and changes nothing ──

#: Row count AND embedding dimension: the fixture writes `np.eye(_VEC_ROWS)` and an
#: _VEC_ROWS-long query vector, so the two must stay equal or `semantic_candidates` fails
#: its `q.shape[0] != mat.shape[1]` check and returns []. There is NO production row floor —
#: `app/entity_linker.py` bounds nothing about how many rows an index holds (grep it for a
#: row count and the only comparison is `len(names) != mat.shape[0]`), so this is not the
#: leg's minimum, only a fixture size that comfortably exceeds k=3. The first version of
#: this comment claimed a `rows < 200` floor that does not exist in the code, which is the
#: same defect this item is fixing: a number attributed to a rule its writer never wrote.
_VEC_ROWS = 200
_VEC_NAMES = ["Alpha", "Bravo"] + [f"E{i}" for i in range(_VEC_ROWS - 2)]
#: The leg matches `name.lower()` against `allowed`, which is why the call sites pass a
#: lowercased set: passing the display names would seed nothing and read as a broken
#: fixture rather than as the case-mismatch it actually is.
_VEC_ALLOWED = {n.lower() for n in _VEC_NAMES}


class _StubLiveStore:
    """An `entities` table holding the given names and nothing else.

    `artifact_status` issues exactly one query — `SELECT name FROM entities` — so this
    stands in for the coverage half only. The artifact itself stays real bytes on disk,
    because rows and age are the facts under test.
    """

    def __init__(self, names):
        self._names = list(names)

    def _query(self, sql):
        # `_live_entity_names` calls `_query` on the STORE, not on a table accessor, so
        # the method lives here; a stub that put it one level deeper made coverage read
        # "store unreadable" and the test would have passed on the wrong branch.
        assert "entities" in sql, sql
        return [{"name": n} for n in self._names]


def _entity_vector_artifact(root: Path, monkeypatch, *, age_days: float,
                            live_extra=()):
    """A 200-row index of basis vectors on disk, pointed at, with the store stubbed.

    Basis vectors make the seed set exact rather than a ranking: a query embedded as
    [1,0,…] can only score onto `Alpha`, so a change to seeds or scores surfaces as a
    different tuple instead of a nudge. `live_extra` names live entities the index does
    NOT carry — the unseedable half of the coverage figure.
    """
    import os
    import time as _t

    import numpy as np

    from app import entity_linker as EL
    from app import paths

    d = Path(root) / "entity-vectors"
    d.mkdir(parents=True)
    (d / "names.json").write_text(json.dumps(_VEC_NAMES))
    np.save(d / "vectors.npy", np.eye(_VEC_ROWS, dtype=np.float32))
    old = _t.time() - age_days * 86400.0
    os.utime(d / "vectors.npy", (old, old))
    monkeypatch.setattr(paths, "ENTITY_VECTORS_DIR", d)
    EL.set_embedder(lambda text: np.array([1.0] + [0.0] * (_VEC_ROWS - 1),
                                          dtype=np.float32))
    EL.reset_cache()
    monkeypatch.setattr(ks, "store",
                        lambda: _StubLiveStore(list(_VEC_NAMES) + list(live_extra)))
    return d


def test_a_cold_load_reports_the_index_age_and_coverage_exactly_once(
        tmp_path, monkeypatch, caplog):
    """`_load_index` read the mtime for ONE reason — cache invalidation — and said
    nothing else, so an artifact 42 days old and 71.2% deep served every `vault_recall`
    with no trace of either fact anywhere in the process. The load now reports both.

    The COUNT is pinned, not merely the presence: "once per load" is what keeps a log
    line out of the per-query recall path, and one line per query would itself be the
    behaviour change this item promised the reporting would not be.
    """
    import logging

    from app import entity_linker as EL

    _entity_vector_artifact(tmp_path, monkeypatch,
                            age_days=EL.MAX_INDEX_AGE_DAYS + 5,
                            live_extra=("Ghost1", "Ghost2"))
    with caplog.at_level(logging.INFO, logger="app.entity_linker"):
        seeds = EL.semantic_candidates("what is Alpha", 3, allowed=_VEC_ALLOWED)
    hit = [r for r in caplog.records if r.name == "app.entity_linker"]
    st = EL.index_status()
    assert st is not None, "the accessor reports nothing after a cold load"
    # 200 index rows against 202 live entities: the two Ghosts are live but unvectorised.
    assert st["rows"] == _VEC_ROWS and st["live_entities"] == _VEC_ROWS + 2, st
    assert st["coverage_pct"] == round(100 * _VEC_ROWS / (_VEC_ROWS + 2), 1), st
    assert st["stale"] is True and st["age_days"] > EL.MAX_INDEX_AGE_DAYS, st
    # The fixture must have seeded SOMETHING or the one-line count above is vacuous. The
    # earlier form was `== ["Alpha"] or seeds`, which is unconditionally true — `seeds` is
    # the very list being tested — and so asserted nothing. Pinned instead on what is
    # actually determinable here: the exact match anchors the top seed at cosine 1.0, and
    # the leg returns k entries. Which zero-score ties fill the remaining slots is
    # numpy's argsort order over an identity matrix and is NOT a claim this file makes —
    # measured on 2026-11-07 as [('Alpha',1.0),('Bravo',0.0),('E0',0.0)], stable across
    # five cold loads, but stable-by-accident rather than by contract.
    assert seeds, "the fixture seeded nothing, so the once-per-load count is vacuous"
    assert len(seeds) == 3, f"asked for k=3, got {seeds}"
    assert seeds[0][0] == "Alpha" and seeds[0][1] == pytest.approx(1.0), seeds
    assert len(hit) == 1, f"one cold load printed {len(hit)} lines, not one"
    msg = hit[0].getMessage()
    for frag in (f"{_VEC_ROWS} rows", f"{st['age_days']} days old",
                 f"coverage {st['coverage_pct']}%", "STALE", "build.json ABSENT"):
        assert frag in msg, f"{frag!r} missing from the load line: {msg}"

    # Warm cache: no second line, and the same seeds.
    again = EL.semantic_candidates("what is Alpha", 3, allowed=_VEC_ALLOWED)
    later = [r for r in caplog.records if r.name == "app.entity_linker"]
    assert len(later) == 1, f"a warm query logged {len(later) - 1} more time(s)"
    assert again == seeds, f"a warm call seeded differently: {again} vs {seeds}"


def test_the_new_report_changes_no_seed_and_no_score_even_past_the_bound(
        tmp_path, monkeypatch):
    """The same artifact seeded twice: with the reporting live, and with it suppressed at
    its single call site. Identical output is the whole claim of clause 2 — a status that
    moved a seed would be a behaviour change smuggled in as observability.

    The bound is crossed on purpose, in the age pair: `MAX_INDEX_AGE_DAYS` must never
    enter the resolution path, so a 400-day artifact and a one-day artifact answer
    identically. Failing closed on age is the OTHER decision — whether the leg is on at
    all — which is a human's to make in config.yaml, not a loader's to make silently.
    """
    from app import entity_linker as EL

    _entity_vector_artifact(tmp_path, monkeypatch,
                            age_days=EL.MAX_INDEX_AGE_DAYS + 5)
    EL.reset_cache()
    stale_seeds = EL.semantic_candidates("what is Alpha", 3, allowed=_VEC_ALLOWED)
    assert stale_seeds, "the fixture seeds nothing; the pair would prove nothing"
    assert EL.index_status() is not None, "no report was taken, so nothing is compared"

    # Age pair: a stale index and a fresh one resolve the same query identically.
    young = None
    for days in (1.0, 400.0):
        _entity_vector_artifact(tmp_path / f"root-{days}", monkeypatch, age_days=days)
        got = EL.semantic_candidates("what is Alpha", 3, allowed=_VEC_ALLOWED)
        st = EL.index_status()
        if days == 1.0:
            young = got
            assert st["stale"] is False, f"a 1-day index read as stale: {st}"
        else:
            assert got == young, f"a {days}-day index seeds differently: {got} vs {young}"
            assert got == stale_seeds, (
                f"age is not the only difference and yet the stale fixture disagreed: "
                f"{got} vs {stale_seeds}")
            assert st["stale"] is True, f"the {days}-day index is not stale: {st}"

    # Suppression pair, last: `_report_index` is the one call site the loader makes, and
    # with it gone the bytes on disk answer exactly as they did with it.
    monkeypatch.setattr(EL, "_report_index", lambda *a, **k: {})
    EL.reset_cache()
    without_report = EL.semantic_candidates("what is Alpha", 3, allowed=_VEC_ALLOWED)
    assert without_report == stale_seeds, (
        f"taking the status changed the seeds: {stale_seeds} vs {without_report}")
    assert not EL.index_status(), "the suppressed arm still reported"


# ── #4034: the alias regenerator is deliberately unscheduled, and says why ──────
#
# The decision lives where a reader of the script meets it (its docstring) and in the
# two records that measured it; `--gold-check` is the seconds-long, read-only probe
# that re-tests it as the registry grows. These nodes are hermetic: the store and the
# gold file are built here, never the live ones.

REGEN_SCRIPT = ROOT / "scripts" / "memory" / "regenerate_aliases.py"
_STALE_OWED_PHRASE = "optional and owed to a human"


def _regen_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("regenerate_aliases_4034", REGEN_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_regenerator_docstring_records_that_it_is_deliberately_unscheduled():
    doc = _regen_module().__doc__ or ""
    assert "Deliberately unscheduled" in doc, doc[:400]
    for evidence in ("zero ``regen:`` rows", "arm E", "control G", "86-query gold set",
                     "moved no metric"):
        assert evidence in doc, f"the decision no longer names {evidence!r}"


def _fixture_store_and_gold(tmp_path: Path, expect: list[str]) -> tuple[Path, Path]:
    db = tmp_path / "kg.sqlite"
    st = ks.KGStore(db)
    for name in ("TGS-RAG", "Knowledge Graph"):
        st.entities.register(name, kind="system")
    st.close()
    gold = tmp_path / "gold.yaml"
    gold.write_text(
        "queries:\n"
        "- id: tgs-rag-state\n"
        "  query: what is the current state of tgs rag research?\n"
        f"  expect_entities: {json.dumps(expect)}\n", encoding="utf-8")
    return db, gold


def _tree_state(root: Path) -> dict:
    """Every file's bytes, except sqlite's WAL sidecars, which are reported apart.

    A `?mode=ro` reader of a WAL-mode database still maps `-shm` (the readers'
    lock index) and may leave an empty `-wal` beside a store whose writer had
    closed — the live store always has both, its writers hold them open. Neither
    is a write of data, so they are held to the stricter fact that matters: the
    `-wal` carries no frame, i.e. zero bytes.
    """
    out = {}
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        if p.name.endswith("-shm"):
            continue
        if p.name.endswith("-wal"):
            out[str(p.relative_to(root))] = ("wal-bytes", p.stat().st_size)
            continue
        out[str(p.relative_to(root))] = (p.stat().st_size, p.read_bytes())
    return out


def _no_new_wal_frames(state: dict) -> dict:
    return {k: v for k, v in state.items() if v != ("wal-bytes", 0)}


def _gold_check(tmp_path: Path, db: Path, gold: Path, *extra: str):
    env = dict(os.environ, LLOYD_KG_DB=str(db))
    return subprocess.run([sys.executable, str(REGEN_SCRIPT), "--gold-check",
                           "--gold", str(gold), *extra],
                          cwd=str(tmp_path), env=env, capture_output=True, text=True,
                          timeout=120)


@pytest.mark.parametrize("expect,relevant", [(["TGS-RAG"], 1), (["Knowledge Graph"], 0)],
                         ids=["gold-names-the-canonical", "gold-names-another-entity"])
def test_gold_check_counts_a_surface_only_where_its_canonical_is_that_querys_gold(
        tmp_path, expect, relevant):
    """`TGS RAG` (the punct rule's spelling of `TGS-RAG`) sits in the query either way;
    it is gold-relevant only when that query's gold is the canonical it routes to."""
    db, gold = _fixture_store_and_gold(tmp_path, expect)
    before = _tree_state(tmp_path)
    res = _gold_check(tmp_path, db, gold)
    assert res.returncode == 0, res.stderr[-1500:]
    out = res.stdout
    assert "planned_rows: 1" in out, out
    assert "surface_hits: 1" in out, out
    assert f"gold_relevant_rows: {relevant}" in out, out
    assert _no_new_wal_frames(_tree_state(tmp_path)) == _no_new_wal_frames(before), (
        "--gold-check wrote something")
    st = ks.KGStore(db)
    try:
        assert st.aliases.count() == 0, "--gold-check wrote alias rows"
    finally:
        st.close()


def test_gold_check_refuses_apply_and_report(tmp_path):
    db, gold = _fixture_store_and_gold(tmp_path, ["TGS-RAG"])
    before = _tree_state(tmp_path)
    for extra in (("--apply",), ("--report", str(tmp_path / "out.json"))):
        res = _gold_check(tmp_path, db, gold, *extra)
        assert res.returncode == 2, (extra, res.stdout, res.stderr[-500:])
    assert _no_new_wal_frames(_tree_state(tmp_path)) == _no_new_wal_frames(before)


def test_the_alias_records_carry_the_decided_state_with_both_counts():
    measurement = (ROOT / "eval" / "measurements" / "entity-anchoring-2026-09-25.md").read_text(
        encoding="utf-8")
    retrieval_md = (ROOT / "architecture" / "retrieval.md").read_text(encoding="utf-8")
    sec37 = retrieval_md.split("### 3.7 ", 1)[1].split("\n### 3.8 ", 1)[0]
    assert _STALE_OWED_PHRASE not in measurement
    for where, text in (("the 09-25 measurement", measurement), ("retrieval.md §3.7", sec37)):
        assert "deliberately unscheduled" in text, where
        assert "3,065 planned rows" in text, where
        assert "1 of 86 gold queries reachable" in text, where


# ── #4764: the live-store guard, across the CLI boundary ───────────────────────
#
# `tests/test_entity_linking.py` holds the in-process arms of this guard. What this
# file holds is the process boundary — `--apply` as a user runs it — and the record
# that says the guard exists, because the sentence it replaces WAS the enforcement
# and a reader of the script must meet the mechanism, not the exhortation.
#
# The built-in store in these nodes is always a fixture: a data root of tmp_path's,
# which is what `app.data_root` rule 1 (`LLOYD_DATA`) makes the script's
# `VAULT_KG_DB_DEFAULT`. The live file is never opened here — a round has no business
# writing it, and #4764's post-landing check against the real store is owed to the
# owed-check job, not to a test.


def _apply_cli(env: dict, cwd: Path, *extra: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(REGEN_SCRIPT), "--apply", *extra],
                          cwd=str(cwd), env=env, capture_output=True, text=True,
                          timeout=300)


def _built_in_fixture(tmp_path: Path) -> tuple[Path, Path]:
    """A data root of its own, so the script's BUILT-IN store is this file."""
    root = tmp_path / "data"
    db = root / KG_DB_RELATIVE
    db.parent.mkdir(parents=True)
    st = ks.KGStore(db)
    try:
        for name in ("Causal Agent Replay (CAR)", "Qwen3.8-Flash-Next", "SWE bench"):
            st.entities.register(name)
    finally:
        st.close()
    return root, db


def _alias_state(db: Path) -> list[tuple[str, str, str]]:
    st = ks.KGStore(db)
    try:
        return sorted((r["surface"], r["canonical"], r["origin"]) for r in st.aliases.rows())
    finally:
        st.close()


def test_apply_refuses_the_built_in_store_and_names_the_copy_route(tmp_path):
    """Un-flagged `--apply` against the store the script resolves as its built-in
    exits 2, names the `LLOYD_KG_DB` copy route, and leaves the alias table exactly
    as it found it; `--allow-live-store` is the only thing that writes it."""
    root, db = _built_in_fixture(tmp_path)
    env = dict(os.environ, LLOYD_DATA=str(root))
    env.pop("LLOYD_KG_DB", None)
    before = _alias_state(db)
    assert before == [], "the fixture store did not start with an empty alias table"
    res = _apply_cli(env, tmp_path)
    assert res.returncode == 2, (res.stdout[-500:], res.stderr[-1500:])
    assert "LLOYD_KG_DB" in res.stderr, (
        f"exit 2 without naming the copy route: {res.stderr[-800:]}")
    assert str(db) in res.stderr, f"the refusal does not name the store it refused: {res.stderr}"
    assert _alias_state(db) == before, "the refused --apply wrote alias rows"
    flagged = _apply_cli(env, tmp_path, "--allow-live-store")
    assert flagged.returncode == 0, (flagged.stdout[-500:], flagged.stderr[-1500:])
    out = json.loads(flagged.stdout)
    assert out["written"] == out["planned"] > 0, out
    after = _alias_state(db)
    assert len(after) == out["written"], (len(after), out)
    assert all(origin.startswith("regen:") for _s, _c, origin in after), after


def test_the_docstring_states_the_guard_it_now_enforces():
    """The reopen threshold is settled (#4034's owed-check, 2026-12-01) and the guard
    is code, so the docstring records both instead of exhorting: the refusal, the
    flag that lifts it, the copy route that needs no flag, and the numbers. Every
    string #4034 pins in `__doc__` is held by
    ``test_the_regenerator_docstring_records_that_it_is_deliberately_unscheduled``."""
    doc = _regen_module().__doc__ or ""
    guard = [p for p in doc.split("\n\n") if "refuses the live store" in p]
    assert guard, f"the docstring states no guard: {doc[-1000:]}"
    stated = guard[0]
    assert "--allow-live-store" in stated, stated
    assert "LiveStoreRefusal" in stated, "the guard does not name what it raises"
    assert "LLOYD_KG_DB" in stated, "the guard sentence does not name the copy route"
    for settled in ("gold_relevant_rows >= 8", "gold_queries_reachable >= 8"):
        assert settled in doc, f"the settled reopen threshold {settled!r} is not recorded"
    assert "earns its cost is Alan's ruling" not in doc, (
        "the docstring still defers the reopen threshold to Alan")
    assert "Alan's ruling" in doc, "arming a recurring job must stay Alan's ruling"
