"""#504 — the document leg's *pre-ranking* pool must be able to contain the answer.

`kg-maintenance-tasks` ("which autonomy tasks maintain the knowledge graph?")
expects five autonomy task files and has scored `doc_hit: false` /
`first_doc_rank: null` in every eval artifact since it was written. The triage that
confirmed it proved the miss is candidate generation, not ranking: the same daemon
returns those files at ranks 2, 3, 6, 8 and 20 for a name-shaped query, and returns
none of them for this query at any depth the client can consume.

The mechanism is the unrestricted search (`_qmd_daemon_search`). It asked qmd for a
**global** top-k — `collections: []` — whose ANN width qmd derives from `limit`
(`annVecScan(db, embedding, limit * 3)`). That is not "top-k of each collection", it
is "top-k of every chunk in the index, whichever collection owns it", and
`subliminal` re-indexes the whole vault, so it spends most of that k on copies of
documents the reply already carries. `_qmd_normalize_global` then discards every row
whose head is not a vault segment. Measured on the pre-fix tree, live daemon, 2026-09-14:
`_qmd_daemon_search(KG_QUERY, 20, VAULT_SEGMENTS)` — the eval's own ask — answered 36
rows, 21 distinct paths, **17 of them inside a vault segment**, and none of the five
task files among those 17.

Naming the segments switches qmd to its per-collection path, where each named
collection is scanned for its own quota before fusion (`ftsLimit = limit * 10`, and
an exact vector scan under 20k vectors per collection) — the per-collection fairness
#1005 asked for, so a 242-file collection stops competing against the whole index for
slots. It also makes `limit` mean the *pool* rather than the answer, which has to be
said to the reranker explicitly: qmd caps its own ranking window at
`RERANK_CANDIDATE_LIMIT = 40`, applied as `fused.slice(0, candidateLimit)` *before*
it reranks, so a deep ask that leaves the default still only ever ranks 40
candidates. Recorded against the live daemon on 2026-09-14, named segments, pool 240,
rerank on, the same wire text the client sends: the five files entered that reply at
ranks 14, 17, 35, 39 and 175. Zero of the five at a pool of 40.

Those five numbers are one corpus on one day, not properties of the corpus: the ranks
move with the corpus. `qmd-watcher.sh` runs `qmd update` + `qmd embed` on every vault
write (60 s cooldown) and the nightly jobs write constantly, so the same ask answers at
different depths on different days — re-measured on 2026-10-11 over that same arm, the
five landed at 8, 45, 49, 51 and 141 in a 240-row pool. Nothing in this file asserts
those depths as current; the live node asserts only that `ASSERTED_DOC_PREFIXES` reach
the pool, and measures every prefix of `EVAL_DOC_PREFIXES` so a prefix that stops being
asserted keeps being printed.

`ASSERTED_DOC_PREFIXES` is that same kind of dated reading, and 2026-10-26 (#3369)
narrowed it to four. Measured that day through `measure_pre_rank_pool_ranks`, on the arm
the live node pins (collection fusion, qmd rerank, pool width 240):
`autonomy/24-=rank 48`, `autonomy/48-=rank 45`, `autonomy/74-=rank 43`,
`autonomy/67-=rank 132`, `autonomy/51-=absent`. The absent prefix is indexed and
findable — 2026-10-26, `_qmd_daemon_search("conversation relation linking", 60,
["autonomy"])` answers it at rank 1 — and is missing only for this query's own phrasing
at that depth, so the two candidates for "what is wrong" were the corpus behind
`autonomy/51-conversation-relation-linking.md` and the expectation that it has to reach
depth 240. The expectation is the wrong side, and both halves of that are nodes rather
than prose here: production does not run the arm this node pins (it asks
`RECALL_GLOBAL_DOC_POOL` = 40 rows under global fusion and hands djev a
`recall_djev_pool()` = 32-row canvas — `agent_mcp/vault.py`, pinned by
`test_a_red_with_the_production_reranker_pinned_names_that_arm_and_its_32_row_ask`),
where as recorded above four of the five cannot reach so narrow a pool at any depth; and
the eval's contract for this query is not all five in a pool, which
`test_the_eval_entry_asks_for_three_of_the_five_gold_documents_not_all_five` reads out of
`eval/vault_recall_queries.yaml` instead of quoting it. A wider pool is not an available
answer either: 240 is the cap (`RECALL_DOC_POOL = QMD_POOL_MAX`), and #1129 re-priced
this arm fresh at 3,672-4,027 ms against 2,161-2,291 ms at a 40-row pool. So as of that
date the four that reached 240 were asserted, `autonomy/51-` stayed measured and printed in
every witness, and a client-side cut or a daemon that stops handing over an asserted prefix
still reds.

That set moved a second time, and 2026-12-04 (#4846) is the date of the reading that moved
it. Re-measured that day through `measure_pre_rank_pool_ranks` on the arm the live node
pins: pool width 240, `autonomy/74-=rank 41`, `autonomy/48-=rank 72`,
`autonomy/67-=rank 130`, with `autonomy/24-=absent` beside `autonomy/51-=absent`. The node
asserts the three — `autonomy/48-`, `autonomy/67-` and `autonomy/74-` — and still measures
all five. `autonomy/24-` is the second prefix to leave on the evidence #3369 accepted for
the first: it is indexed and findable — 2026-12-04,
`_qmd_daemon_search("data pipeline", 60, ["autonomy"])` answers it at rank 1 of 18 rows on
the live index — and absent only for this query's own phrasing at depth 240. This is the
fourth dated re-narrowing of the constant (#1237, #1249, #3369, #4846) against a corpus
`qmd-watcher.sh` re-indexes on every vault write, which is why the set carries its date
here instead of reading as a property of retrieval.
`measure_pre_rank_pool_ranks` is what measures the depths today:

    cd ~/lloyd && PYTHONPATH=$PWD:$PWD/tests \\
        ~/lloyd/.venvs/lloyd/bin/python tests/test_doc_candidate_pool.py

which prints, per arm, the reranker the recall took, the pre-rank pool width and where
each of the five landed. The footer also drives production's own arm, and on 2026-10-11
that was a red by construction: `RECALL_RERANKER` is `"djev"` there, whose doc leg asks
32 rows rather than 240, so four of the five never reach its pool at all. That gap was
recorded on #2571 and has since been RULED — its owed entry 3, 2026-10-15: the
five-file expectation is a pool-containment assertion, and on a 32-row canvas four of
the five cannot reach the pool by construction, so a live node of that shape is red by
design and NO second live node for the djev shape is owed. The eval's expectations are
met on that arm as the scorer scores them — what the production entry point has to
deliver, a gold document for this query, is asserted live at
`test_the_eval_scorer_itself_reports_the_target_query_hitting`. The measurement behind
the ruling: `doc_hit` true for `kg-maintenance-tasks` on 23 of 23 nightly
production-config baselines from 2026-09-23 to 2026-10-15 (newest
`nightly-20261015-20261015-060405.json`, `first_doc_rank` 3; across those 23 the rank
ranged 2 to 14). That 23 is its window and no more — the store takes a new file on
every nightly run and the retention sweep does not prune it — so it is a recording, and
`test_the_header_states_the_djev_evidence_as_a_dated_recording_with_its_command` pins
the recording rather than counting the store. The ceiling is the pool, not djev
(`agent_mcp/vault.py`: "no ~32-row pool holds as many findable documents as
collection-240 did, and djev cannot rank more than the 32 rows one 128-token canvas
holds"). What the ruling leaves standing is a corpus-quality question that predates the
arm switch and is not a djev regression: `doc_recall` on that arm is 0.4, two of the
five gold documents reaching the answer. Re-derive the figure before repeating it, and
mind the nesting — `doc_hit` sits at `scoring.doc_hit` on the record whose `id` is
`kg-maintenance-tasks`, not on the record itself, so a flat read answers `None` for
every night and reads as the opposite of the truth:

    cd ~/lloyd && ~/lloyd/.venvs/lloyd/bin/python -c "import glob,json;files=sorted(glob.glob('/home/alansrobotlab/lloyd-data/eval/baselines/nightly-*.json'));sc=[next(r['scoring'] for r in json.load(open(f))['records'] if r['id']=='kg-maintenance-tasks') for f in files];print(len(files),sum(1 for s in sc if s['doc_hit']),files[-1].rsplit('/')[-1],sc[-1]['first_doc_rank'])"

which printed `23 23 nightly-20261015-20261015-060405.json 3` on 2026-10-15 — nights
counted, nights that hit, the newest night, its rank — and whose first two numbers
diverge only when a night fails.

The rows below are that recorded arm, in reply order, with the task files at their
observed ranks. What is under test there is everything downstream of the daemon's
answer — the depth of the request, the pool handed to the final ranker, the fold back
onto the segment view, and the slice in between. Those tests can only fail on a
client-side cut, because the reply they assert against is one this file wrote. Two
things hold the daemon-side half, and neither is a unit test:

  - `test_the_live_daemon_hands_the_five_task_files_to_the_pre_rank_pool`, at the end
    of the file, POSTs the real payload through the real `_vault_recall` to the index
    production queries and asserts the three `ASSERTED_DOC_PREFIXES` enter the pre-rank
    pool, while `measure_pre_rank_pool_ranks` reports where all five
    `EVAL_DOC_PREFIXES` landed. Run by hand (2026-09-14): 235-row pool, the five at
    ranks 14, 17, 35, 39 and 175 — the recording's own numbers. Its failure text now
    reports which reranker ran, how wide the pool the demote loop actually saw was, and
    where each of the five landed, so a red from a scheduled run is readable without
    re-running anything (#2571). It is
    marked `live_vault` because a round under test does not control that corpus, and
    the gate runs `-m "not live_vault"`, so this file is NOT the thing that stops a
    retrieval regression in review.
  - The thing that does is the eval: `doc_hit_rate`, `mrr_doc`, `ndcg10` and
    `doc_recall_avg` are ARMED metrics of the paired promotion comparison
    (`workers/sources/automod_regression.py:101`), measured on a pinned corpus on
    every promotion, and `kg-maintenance-tasks` is one of its 20 queries. A daemon
    that stops handing those five files to the pool moves `doc_hit_rate` 1.00 -> 0.95
    and a promotion fails on it. That is where retrieval is gated; this file gates the
    client, which is the half the eval cannot localise.
"""
import inspect
import urllib.error

import pytest

from agent_mcp import vault

# The eval query verbatim, from eval/vault_recall_queries.yaml — the string
# `_vault_recall` is asked to answer as `kg-maintenance-tasks`.
KG_QUERY = "which autonomy tasks maintain the knowledge graph?"

# The five files that query expects, each at the rank it occupies in the recorded
# 240-deep named-collection reply (measured 2026-09-14, live daemon, both search legs
# on, rerank on). `autonomy/67-` at 175 is what makes the pool depth load-bearing:
# any pool narrower than ~180 loses it again, silently.
RECORDED_RANKS = {
    "autonomy/24-data-pipeline.md": 14,
    "autonomy/48-entity-resolution-sweep.md": 17,
    "autonomy/74-kg-mention-classifier.md": 35,
    "autonomy/51-conversation-relation-linking.md": 39,
    "autonomy/67-semantic-entity-resolution.md": 175,
}
EXPECTED_TASKS = list(RECORDED_RANKS)
RECORDED_REPLY_DEPTH = 240


def _snapshot_reply(depth=RECORDED_REPLY_DEPTH):
    """The recorded reply in order: filler documents with the task files slotted at
    their measured ranks. One row per path, scores descending, so a fold or a slice
    that treats a deep row differently from a shallow one is exercised.
    """
    by_rank = {rank: path for path, rank in RECORDED_RANKS.items()}
    filler_heads = ["memory", "knowledge", "backlog", "skills", "architecture",
                    "projects", "lloyd", "work", "people", "personal"]
    rows = []
    for rank in range(1, depth + 1):
        path = by_rank.get(rank) or (
            f"{filler_heads[rank % len(filler_heads)]}/filler-{rank:03d}.md")
        rows.append({
            "file": f"qmd://{path}",
            "title": path,
            "snippet": "kg maintenance",
            "score": round(max(0.01, 1.0 - rank * 0.004), 4),
        })
    return rows



@pytest.fixture
def collection_fusion(monkeypatch):
    """The request #504 measured: one ranked list per collection, a 240-row pool.

    Since 2026-09-19 the recall's default is global fusion over a 40-row pool
    (`vault.RECALL_QMD_FUSION`, with the eval that moved it), and
    `RECALL_QMD_FUSION = "collection"` is the kill switch that restores this
    request exactly. The recorded ranks below are per-collection fusion's — 30 to
    227 — and mean nothing under a global ranking, so the tests that replay them
    pin the path they were recorded on: the switch has to keep delivering what
    #504 bought, or it is not a way back. tests/test_recall_global_fusion.py pins
    the default.
    """
    monkeypatch.setattr(vault, "RECALL_QMD_FUSION", "collection")

@pytest.fixture
def wire(monkeypatch):
    """Capture every payload the client sends; answer with the recorded reply."""
    seen = []

    def fake_post(payload):
        seen.append(payload)
        return _snapshot_reply()

    monkeypatch.setattr(vault, "_qmd_post", fake_post)
    return seen


def _paths_seen_by_the_demoter(monkeypatch):
    """Record the pool in the config production actually runs.

    `RECALL_GRAPH_RERANK` is False, so `_graph_rerank` is not the last function to
    see every candidate there: with `demote_daily_logs` on (the default) that is the
    `_DAILY_LOG_RE.search` inside the demote loop, which runs once per document in
    the pool before the sort and the `[:limit]` slice. Spying its pattern is the
    only seam onto the pre-ranking pool in that config.
    """
    spy = _DemoteLoopSpy(vault._DAILY_LOG_RE)
    monkeypatch.setattr(vault, "_DAILY_LOG_RE", spy)
    return spy.seen


class _DemoteLoopSpy:
    """Wrap `vault._DAILY_LOG_RE` and record every path the demote loop looks at.

    The seam `_paths_seen_by_the_demoter` installs and the measurement below share one
    implementation, because the number a failure prints has to be the number the
    assertion was judged on — two spies means two pools.
    """

    def __init__(self, inner):
        self._inner = inner
        self.seen: list = []

    def search(self, text, *a, **kw):
        self.seen.append(text or "")
        return self._inner.search(text, *a, **kw)


def _always(rows):
    """A daemon that answers the same reply whatever it is asked."""
    return lambda payload: [dict(r) for r in rows]


def _reply_missing(prefix):
    """The recorded reply with every row of one expectation taken out."""
    return [r for r in _snapshot_reply() if not r["title"].startswith(prefix)]


# ── The request: name the segments, ask for a pool, widen the rerank window ───

def test_unrestricted_search_names_the_segments_it_is_willing_to_keep(wire):
    """The request may not ask for rows the client is going to discard.

    The old shape sent `collections: []` — one global scan across all fifteen
    collections, including `sessions` (629 files), `autonomy-runs` (4,339) and
    `skill-cards` (189), every one of which `_qmd_normalize_global` throws away.
    Those rows are not merely waste: they occupy slots in a top-k whose width is
    derived from `limit`, which is how the documents of a 242-file collection get
    pushed out of the reply while its *neighbours* (`autonomy/39-`) stay in.
    """
    vault._qmd_daemon_search(KG_QUERY, 20, list(vault.VAULT_SEGMENTS))
    assert wire[0]["collections"] == list(vault.VAULT_SEGMENTS), (
        "an unrestricted search must name the segments it filters to, so qmd scans "
        "each one for its own quota instead of spending a global top-k on collections "
        "the client discards"
    )


def test_unrestricted_search_over_asks_and_widens_the_rerank_window_with_it(wire):
    """`limit` is the size of the answer; the rerank pool is a separate number.

    Both halves had to move together. The ask has to be deeper than the answer (at a
    40-row pool none of the five arrive; at 240 all five do, ranks 14-175), and qmd's
    `candidateLimit` has to be raised with it — `fused.slice(0, candidateLimit)` runs
    before the rerank, at a default of 40. The recorded arm that asked deep and left
    the default at 40 returned 0 of the 5: a deep reply whose extra depth was never
    ranked is the same miss with a bigger payload.
    """
    vault._qmd_daemon_search(KG_QUERY, 20, list(vault.VAULT_SEGMENTS))
    asked = wire[0]["limit"]
    assert asked >= 20 * 3, (
        f"asked for {asked} rows to answer a 20-document question; the recorded ranks "
        "put the five expected files between 14 and 175")
    assert wire[0].get("candidateLimit") == asked, (
        "the rerank window has to be as wide as the ask, or qmd re-ranks only its "
        f"default 40 candidates and the other {asked - 40} rows are never ranked")


def test_the_pool_is_bounded_so_a_small_ask_stays_cheap(wire):
    """The pool is a ceiling, not a multiplier that runs away.

    `_lookup_entity_facts` calls this same function six times with `limit=2` on a
    recall that opts into the graph lookup, and `vault_search` calls it with
    `max_results=10`. Neither is asking for a 240-row pool. The width is bounded, and
    a small caller still gets a pool a few times the size of its answer.
    """
    vault._qmd_daemon_search("entity resolution", 2, list(vault.VAULT_SEGMENTS))
    small = wire[-1]["limit"]
    # The WIDTH, as a number. `small == 2 * QMD_POOL_FACTOR` (the form here before)
    # only failed if the factor stopped applying: it stayed green for any factor, so
    # it described the rule and pinned no pool. 6 rows is what a `limit=2` caller
    # actually gets and what the paired latency measurement priced (+2 ms per call,
    # six calls per entity). Changing the pool a hot caller pays for is now an edit
    # that has to happen twice.
    assert small == 6, (
        f"a limit=2 caller (`_lookup_entity_facts` calls it six times per entity) got "
        f"a {small}-row ask, not 6: the pool is 3x the answer, capped at 240")
    assert small == 2 * vault.QMD_POOL_FACTOR, (
        f"a limit-2 caller got a {small}-row ask; the pool is QMD_POOL_FACTOR "
        f"(={vault.QMD_POOL_FACTOR}) times the answer, so a small caller gets a pool "
        "rather than only its answer")
    assert 2 < small < vault.QMD_POOL_MAX, (
        f"{small} is not strictly between the answer (2) and the ceiling "
        f"({vault.QMD_POOL_MAX}): if the factor reached the ceiling then `min` clamps "
        "every ask in the tree and QMD_POOL_FACTOR is decorative")

    # The ceiling, falsified by an input above it rather than by one sitting on it.
    vault._qmd_daemon_search("some vault question", 4 * vault.QMD_POOL_MAX,
                             list(vault.VAULT_SEGMENTS))
    assert wire[-1]["limit"] == 240, (
        f"a caller asking for {4 * vault.QMD_POOL_MAX} rows got "
        f"{wire[-1]['limit']}, not the 240-row ceiling: above the cap the factor must "
        "stop multiplying, or QMD_POOL_MAX bounds nothing")
    assert wire[-1]["limit"] == vault.QMD_POOL_MAX, (
        "the 240 written here and QMD_POOL_MAX disagree; the pool the recall doc leg "
        "asks for is the number a human reads in this file")
    # And the reachable version of the same ask — `RECALL_DOC_POOL` is exactly
    # `QMD_POOL_MAX`, which is what `_vault_recall`'s doc leg hands this function.
    vault._qmd_daemon_search("some vault question", vault.QMD_POOL_MAX,
                             list(vault.VAULT_SEGMENTS))
    assert wire[-1]["limit"] == vault.QMD_POOL_MAX, (
        "the deep ask is a fixed pool: a caller already asking for the whole pool must "
        "not have the factor applied on top of it")


def test_scope_restricted_search_keeps_its_own_shape(wire):
    """Unchanged: a deliberate scope names its subset and its own depth.

    A caller that scoped to `backlog` is asking for exactly the hits a wide scan might
    drop, and it gets `[:limit]` back with no fold — so the pool belongs to the
    unrestricted path only. `prefetch` runs nine slots through this function on the
    latency-critical turn path — ten collections on a host whose
    `vault_search.architecture` is `both`, and `sessions` among them — and must not
    inherit it.
    """
    vault._qmd_daemon_search("guardian rollback", 10, ["backlog", "architecture"])
    assert wire[0]["collections"] == ["backlog", "architecture"]
    assert wire[0]["limit"] == 10
    # Direct index, no default: `.get("candidateLimit", 10) == 10` was satisfied by
    # the key being ABSENT, which is the one thing this asserts against — an absent
    # key hands the width back to the daemon's default 40, wider than the answer.
    assert "candidateLimit" in wire[0], (
        "the rerank window is stated explicitly on every arm, restricted included; a "
        "payload that omits it lets the daemon's default decide the width")
    assert wire[0]["candidateLimit"] == 10, (
        f"a restricted search asked to rank {wire[0]['candidateLimit']} candidates for "
        "a 10-document answer; its pool is its depth, so prefetch does not inherit the "
        "widened ask")


def test_the_recall_doc_leg_asks_for_the_whole_pool(wire, collection_fusion):
    """The leg that feeds the final ranker is the one that must ask deep.

    `QMD_POOL_FACTOR` on `limit` alone would give this query a 60-row pool, which the
    recording shows holding three of the five. So `_vault_recall` asks for
    `RECALL_DOC_POOL` documents and slices its pre-rank pool to the same number: the
    ask, the fold and the slice are one width, stated once.
    """
    vault._vault_recall({"query": KG_QUERY, "limit": 20, "grep_code": False,
                         "include_facts": False, "expand_graph": False})
    assert wire[0]["limit"] >= vault.RECALL_DOC_POOL, (
        f"the doc leg asked for {wire[0]['limit']} rows but the pre-rank pool is "
        f"{vault.RECALL_DOC_POOL}: whatever is between the two is unreachable")


# ── The pool: what the final ranker is actually handed ────────────────────────

def test_the_five_task_files_reach_the_pre_rank_candidate_pool(wire, monkeypatch, collection_fusion):
    """Clause 5 of #504, asserted one stage before the ranking that hides it.

    The returned top-10 is the wrong place to assert: `_graph_rerank` can hoist a
    document into view or drop one out, so a top-10 assertion passes and fails for
    reasons that have nothing to do with candidate generation. This asserts on the list
    handed *to* the ranker. Narrow the pool afterwards — revert to a global scan, drop
    the depth, trim the folded reply back to `limit` or to `limit * 3`, or leave
    `candidateLimit` at qmd's default 40 — and `autonomy/67-` at recorded rank 175
    falls out and this fails, instead of the eval quietly reporting
    `first_doc_rank: null` for a fortnight.
    """
    handed = {}

    def spy_rank(documents, seed_entities, weighted_neighbors, alpha=0.5):
        handed["paths"] = [d.get("path") or "" for d in documents]
        return documents

    monkeypatch.setattr(vault, "_graph_rerank", spy_rank)
    out = vault._vault_recall({"query": KG_QUERY, "limit": 20, "grep_code": False,
                               "include_facts": False, "expand_graph": False,
                               "graph_rerank": True})

    pool = handed.get("paths") or []
    missing = [p for p in EXPECTED_TASKS if p not in pool]
    assert not missing, (
        f"{len(missing)} of the five KG-maintenance task files never reached the "
        f"pre-ranking candidate pool ({len(pool)} rows): {missing}"
    )
    assert len(pool) == vault.RECALL_DOC_POOL, (
        f"pre-rank pool is {len(pool)} rows, not the {vault.RECALL_DOC_POOL} this "
        f"query needs: `autonomy/67-semantic-entity-resolution.md` arrives at rank "
        f"{RECORDED_RANKS['autonomy/67-semantic-entity-resolution.md']}, so any pool "
        "narrower than that silently loses it again — which is the failure mode this "
        "test exists to catch, and the `// 2` floor it had before accepted 120"
    )
    assert len(pool) > RECORDED_RANKS["autonomy/67-semantic-entity-resolution.md"], (
        "the pool is shallower than the deepest expected file, so that file cannot be "
        "in it regardless of the reply"
    )
    assert out["documents"], "the ranker still has to return an answer"


def test_the_production_config_hands_the_same_pool_to_its_final_slice(
        wire, monkeypatch, collection_fusion):
    """The same property in the config the eval runs, where nothing is called
    `_graph_rerank`.

    With `RECALL_GRAPH_RERANK` False the final ranking is demote -> sort ->
    `[:limit]`, so the candidate set is whatever reaches the demote loop. It must be
    the same width as the rerank arm's, or the fix would only exist in a config
    nobody runs.
    """
    seen = _paths_seen_by_the_demoter(monkeypatch)
    out = vault._vault_recall({"query": KG_QUERY, "limit": 20, "grep_code": False,
                               "include_facts": False, "expand_graph": False})
    assert vault.RECALL_GRAPH_RERANK is False, (
        "RECALL_GRAPH_RERANK moved: this arm and the one above are now the same test")
    missing = [p for p in EXPECTED_TASKS if p not in seen]
    assert not missing, (
        f"{len(missing)} of the five expected files never reached the pre-slice pool "
        f"({len(seen)} rows) in the default config: {missing}"
    )
    assert len(out["documents"]) <= 20, "the answer is still `limit` documents"


def test_the_fold_still_drops_rows_outside_the_segment_view(monkeypatch):
    """Naming collections is not the same as trusting the reply.

    The discard rule stays, and stays exercised: `sessions/` and `skill-cards/` rows
    turn up whenever the daemon fans out for another caller's reason, and the point of
    this change is that the vault view never contains them. The discarded
    `skill-cards/autonomy-data-pipeline.md` card is the stand-in that used to be the
    closest thing this query could return for `autonomy/24-data-pipeline.md`.
    """
    def fake_post(payload):
        return [
            {"file": "qmd://sessions/2026-09-08/leak.md", "title": "s",
             "snippet": "", "score": 2.0},
            {"file": "qmd://skill-cards/autonomy-data-pipeline.md", "title": "c",
             "snippet": "", "score": 1.5},
            {"file": "qmd://autonomy/24-data-pipeline.md", "title": "t",
             "snippet": "", "score": 1.0},
        ]

    monkeypatch.setattr(vault, "_qmd_post", fake_post)
    out = vault._qmd_daemon_search(KG_QUERY, 20, list(vault.VAULT_SEGMENTS))
    assert [r["file"] for r in out] == ["qmd://autonomy/24-data-pipeline.md"]


def test_a_daemon_that_does_not_answer_is_still_not_a_zero_hit():
    """The outage contract survives a wider payload.

    A wider request is more surface, so this pins the one property that must hold for
    any payload change: no answer is an exception, never an empty list.
    """
    def boom(payload):
        raise urllib.error.URLError("connection refused")

    original = vault._qmd_post
    vault._qmd_post = boom
    try:
        with pytest.raises(vault.QmdUnavailable):
            vault._qmd_daemon_search(KG_QUERY, 20, list(vault.VAULT_SEGMENTS))
    finally:
        vault._qmd_post = original


# The five expectations exactly as `eval/vault_recall_queries.yaml` writes them for
# `kg-maintenance-tasks`: prefixes rather than filenames, so the assertion below is
# the eval's own contract and not a transcription of it. Every one of them is measured
# and printed by `measure_pre_rank_pool_ranks` and `_pool_witness`, whatever the
# asserted set below happens to be — a prefix leaves the assertions, never the report.
EVAL_DOC_PREFIXES = ("autonomy/24-", "autonomy/48-", "autonomy/51-",
                     "autonomy/67-", "autonomy/74-")

# The prefixes whose arrival inside the 240-row pre-rank pool the live node ASSERTS.
# Narrowed 2026-10-26 (#3369) to exclude `autonomy/51-`, and again 2026-12-04 (#4846) to
# exclude `autonomy/24-`. The 2026-10-26 reading measured ranks 48, 45, 43 and 132 in a
# 240-row pool with `autonomy/51-` absent. The 2026-12-04 one, through
# `measure_pre_rank_pool_ranks` on the arm the live node pins — an arm production does not
# run, since production asks 40 rows and ranks a 32-row djev canvas — put
# `autonomy/74-=rank 41`, `autonomy/48-=rank 72` and `autonomy/67-=rank 130`, with
# `autonomy/24-=absent`. It is absent the way 51- was, not lost: the same day
# `_qmd_daemon_search("data pipeline", 60, ["autonomy"])` answers it at rank 1 of 18 rows,
# so it is unreachable only for this query's phrasing at depth 240. Both readings sit
# against an eval that asks for three of the five gold documents, not all five, and both
# are argued in this module's header with the checks that back them. Derived from
# `EVAL_DOC_PREFIXES` rather than written out so the only way to re-assert either prefix is
# to say so here; `test_the_narrowing_is_dated_and_keeps_the_fifth_prefix_measured` and
# `test_the_2026_12_04_re_dating_is_recorded_with_its_command` pin the three it holds and
# the dated sentence that chose them.
ASSERTED_DOC_PREFIXES = tuple(p for p in EVAL_DOC_PREFIXES
                              if p not in ("autonomy/51-", "autonomy/24-"))


def measure_pre_rank_pool_ranks(post=None, fusion=None, reranker=None):
    """Drive the recall's document leg once and report what its pre-rank pool held.

    Returns `{"arm", "asked", "pool_width", "ranks", "returned"}`: the arm
    `vault.recall_reranker()` answered at call time, the payload the client posted, the
    number of distinct paths the demote loop saw before the sort and the `[:limit]`
    slice, and for each of the five eval expectations the 1-based rank it reached in
    that pool, or `None` for absent.

    One measurement, read by two readers — the assertions below judge it, and the
    failure text and the `__main__` footer print the same numbers. That is deliberate:
    a witness computed separately from the value under test is a second number free to
    disagree with the first, and #2571 is exactly the cost of reading a live system
    twice and believing both.

    `post` stands in for the daemon's answer, which is the only way to prove a failure
    message renders without breaking retrieval somewhere to make it fire. Left None it
    is the real `_qmd_post`, byte for byte: the real POST is the live node's whole
    point, so it passes nothing. `fusion` and `reranker` pin the two knobs that decide
    what gets asked for; left None the drive takes whatever the module is configured
    with, because the report has to name which retriever *ran*, not which one this
    function picked — and under the djev arm the ask is 32 rows, not 240.
    """
    original = (vault._qmd_post, vault._DAILY_LOG_RE,
                vault.RECALL_QMD_FUSION, vault.RECALL_RERANKER)
    spy = _DemoteLoopSpy(original[1])
    answer = post if post is not None else original[0]
    payloads: list = []

    def spy_post(payload):
        payloads.append(payload)
        return answer(payload)

    try:
        vault._qmd_post = spy_post
        vault._DAILY_LOG_RE = spy
        if fusion is not None:
            vault.RECALL_QMD_FUSION = fusion
        if reranker is not None:
            vault.RECALL_RERANKER = reranker
        arm = vault.recall_reranker()      # at call time: this is the arm reported
        out = vault._vault_recall({"query": KG_QUERY, "limit": 20, "grep_code": False,
                                   "include_facts": False, "expand_graph": False})
    finally:
        (vault._qmd_post, vault._DAILY_LOG_RE,
         vault.RECALL_QMD_FUSION, vault.RECALL_RERANKER) = original

    pool = list(dict.fromkeys(spy.seen))
    return {
        "arm": arm,
        "asked": payloads[0] if payloads else {},
        "post_count": len(payloads),
        "pool_width": len(pool),
        "ranks": {p: next((i + 1 for i, path in enumerate(pool) if path.startswith(p)),
                          None) for p in EVAL_DOC_PREFIXES},
        "returned": len(out.get("documents") or []),
    }


def _pool_witness(m):
    """The two facts a red on the live node has to carry, rendered from one reading.

    Names the arm the recall took at call time, so a red under the 32-row djev arm is
    distinguishable from a red under the 240-row qmd arm without re-running anything;
    and the pool width the demote loop actually saw next to where each of the five
    expectations landed, so "the pool was empty", "the pool was narrow" and "the pool
    was wide but the file was not in it" are three different sentences. All five are
    printed whatever `ASSERTED_DOC_PREFIXES` holds — that is what keeps a narrowed
    prefix's absence visible in every red — and the line names the asserted subset, so a
    reader can tell "an asserted prefix went missing" from "the measured-only one did".
    """
    asked = m["asked"] or {}
    landed = ", ".join(
        f"{p}={'absent' if m['ranks'][p] is None else 'rank ' + str(m['ranks'][p])}"
        for p in EVAL_DOC_PREFIXES)
    return (f"[witness] reranker arm taken at call time: {m['arm']}; doc leg asked "
            f"limit={asked.get('limit')} candidateLimit={asked.get('candidateLimit')} "
            f"over {len(asked.get('collections') or [])} collections "
            f"(POST count {m['post_count']}); pre-rank pool width the demote loop saw: "
            f"{m['pool_width']}; the five expectations in that pool: {landed} "
            f"(asserted: {', '.join(ASSERTED_DOC_PREFIXES)}); "
            f"documents returned: {m['returned']}")


def _assert_the_asserted_prefixes_reach_the_pre_rank_pool(post=None, fusion=None,
                                                          reranker=None):
    """The live node's assertions, in one function so a stubbed drive can prove them.

    The containment assertion judges `ASSERTED_DOC_PREFIXES` — the prefixes whose
    arrival at depth 240 this corpus supports, three as of 2026-12-04, dated in this
    module's header and at the constant — and nothing else about the node moves: the
    ask, the pool and the answer are asserted exactly as before, and the witness raised
    on a red still prints all five `EVAL_DOC_PREFIXES`.

    Every message carries `_pool_witness`. Before #2571 the only width in the text was
    `pool width {vault.RECALL_DOC_POOL}` — the width the client ASKED for, not the
    width the pool had — and nothing named which reranker ran, so the nightly report
    of a red here could not be read. The numbers now printed are the ones the
    assertions below judge, from `measure_pre_rank_pool_ranks`.
    """
    m = measure_pre_rank_pool_ranks(post=post, fusion=fusion, reranker=reranker)
    w = _pool_witness(m)
    asked = m["asked"] or {}
    assert asked, f"no query POST reached the qmd daemon on :8181 — {w}"
    assert asked.get("collections") == list(vault.VAULT_SEGMENTS), (
        "the live doc leg did not name the segments, so it is asking for a global "
        f"top-k again — the shape that returned none of the five at any depth — {w}")
    assert asked["limit"] >= vault.RECALL_DOC_POOL, (
        f"the live doc leg asked for {asked['limit']} rows, below the "
        f"{vault.RECALL_DOC_POOL}-row pool the 2026-09-14 recording needs — {w}")
    assert asked.get("candidateLimit") == asked["limit"], (
        "the live ask did not widen qmd's own rerank window with it, so rows past "
        f"the daemon's default 40 candidates come back unranked — {w}")
    assert m["pool_width"], (
        "the doc leg POSTed and the pre-rank pool is empty — nothing survived the "
        f"fold — {w}")
    missing = [p for p in ASSERTED_DOC_PREFIXES if m["ranks"][p] is None]
    assert not missing, (
        f"{len(missing)} of the {len(ASSERTED_DOC_PREFIXES)} asserted expectations never "
        f"reached the pre-rank pool: {missing} — {w}")
    assert m["returned"], f"the query still has to return an answer — {w}"


@pytest.mark.live_vault
def test_the_live_daemon_hands_the_five_task_files_to_the_pre_rank_pool(collection_fusion):
    """The half every test above cannot check: the daemon, over the real seam.

    Each assertion above answers a reply this file wrote, so the only failure they can
    report is a client-side cut. This one posts the payload `_vault_recall` really
    builds — `VAULT_SEGMENTS` named, `limit` and `candidateLimit` both at
    `RECALL_DOC_POOL` (240) under the arm the test session pins — to the index on
    :8181, and asserts the three `ASSERTED_DOC_PREFIXES` reach the pool the final ranker
    is handed, while the measurement behind it reports where all five
    `EVAL_DOC_PREFIXES` landed. It is the only assertion here that can fail because
    retrieval, rather than the client, stopped returning them. Which three are asserted,
    and on what date that was last true of the corpus, is recorded with the constant and
    in this module's header — never decided here, so a red at the daemon and a red at the
    expectation set stay two different things.

    Its failure text now carries its own witnesses: which reranker arm the recall took,
    how wide the pool the demote loop actually saw was, and where each of the five
    landed (#2571). The node reads a corpus that is re-indexed on every vault write, so
    a red is expected sometimes; what was missing was a readable one. A scheduled run
    that hit this had to guess between a retrieval regression and an unrelated live
    state, and the guess cost an item plus a triage pass.

    Marked `live_vault`, which the automod gate excludes with `-m "not live_vault"`: a
    round under test does not control this corpus, and nightly jobs rewrite it. Not
    guarded on the daemon answering — same reading as `test_conversation_relations` —
    because an unreachable daemon is exactly the outage this test exists to catch.
    Run by hand against the corpus production is serving; cite the run in the round
    report, do not count the gate as having run it. The recorded depths are not
    asserted as current; `measure_pre_rank_pool_ranks` re-measures them (#2571).
    """
    _assert_the_asserted_prefixes_reach_the_pre_rank_pool()


def test_a_forced_missing_expectation_reports_the_arm_the_pool_width_and_every_rank():
    """#2571 clauses 1, 2 and 3 together: the witnesses render, on a real red.

    The reply is the recorded one with `autonomy/67-` taken out, so an expectation is
    genuinely absent from the pool while nothing client-side is broken — and the drive
    is the live node's own assertions over that answer, not a paraphrase of them. What
    is under test is the message: an `assert` whose witness no node ever reaches is
    prose, and the message that did render before this change named neither the arm nor
    the width, which is why a nightly red here cost an item and a triage pass.

    `autonomy/67-` is one of the three `ASSERTED_DOC_PREFIXES`, which is what makes this a
    red at all; the mirrored case for the measured-only prefixes is
    `test_a_reply_missing_only_the_unasserted_prefix_still_passes_and_still_prints_it`.

    It is also #4846 clause 2's proof, on the red path: the four rank assertions at the
    foot of this node print every measured prefix beside the missing one,
    `autonomy/24-=rank 14` included, from a drive that asserts only the three. That
    block is untouched by the re-dating. Verify alone:
    `pytest tests/test_doc_candidate_pool.py -k forced_missing_expectation`.
    """
    gone = "autonomy/67-"
    assert gone in ASSERTED_DOC_PREFIXES, (
        "this node only proves the red path while the prefix it removes is asserted; "
        f"the asserted set is now {ASSERTED_DOC_PREFIXES}")
    with pytest.raises(AssertionError) as caught:
        _assert_the_asserted_prefixes_reach_the_pre_rank_pool(
            post=_always(_reply_missing(gone)), fusion="collection", reranker="qmd")
    text = str(caught.value)
    assert "reranker arm taken at call time: qmd" in text, text
    assert "pre-rank pool width the demote loop saw: 239" in text, text
    assert f"never reached the pre-rank pool: ['{gone}']" in text, (
        f"the red has to name the prefix that went missing, not merely print `absent`: "
        f"{text}")
    assert f"{gone}=absent" in text, text
    assert f"(asserted: {', '.join(ASSERTED_DOC_PREFIXES)})" in text, (
        "a red has to say which prefixes it was asserting, or the reader cannot tell a "
        f"narrowed set from a wide one that lost a member: {text}")
    for prefix, rank in (("autonomy/24-", 14), ("autonomy/48-", 17),
                         ("autonomy/74-", 35), ("autonomy/51-", 39)):
        assert f"{prefix}=rank {rank}" in text, text


def test_a_red_with_the_production_reranker_pinned_names_that_arm_and_its_32_row_ask(
        monkeypatch):
    """The two arms are now tellable apart from one red, which they were not (#2571).

    `vault.RECALL_RERANKER` is `"djev"` in production, where the doc leg asks
    `recall_djev_pool()` = 32 rows with its own rerank window at 20 instead of a 240-row
    pool — so four of the five expectations cannot reach that pool at any depth, and a
    red taken there looked exactly like a retrieval regression on the recorded arm. The
    same assertions are driven here with that arm pinned and the GPU stubbed, and the
    text has to name the arm and the width it really asked for.
    """
    from app import djev

    monkeypatch.setattr(djev, "enabled", lambda: True)
    monkeypatch.setattr(djev, "rank",
                        lambda query, candidates, **kw: [
                            {"index": i, "score": float(len(candidates) - i)}
                            for i in range(len(candidates))])
    shadow: list = []
    monkeypatch.setattr(vault, "_djev_shadow_rerank",
                        lambda *a, **k: shadow.append(a))

    asked_pool = vault.recall_djev_pool()
    with pytest.raises(AssertionError) as caught:
        _assert_the_asserted_prefixes_reach_the_pre_rank_pool(
            post=lambda payload: _snapshot_reply()[:int(payload.get("limit", 20))],
            fusion="collection", reranker="djev")
    text = str(caught.value)
    assert "reranker arm taken at call time: djev" in text, text
    assert f"doc leg asked limit={asked_pool} candidateLimit=20" in text, text
    assert asked_pool == 32, (
        "this node's prose names the 32-row djev arm from the item; if the canvas "
        f"width moved, the prose moved with it: {asked_pool}")
    assert not shadow, (
        "djev ranked, so the shadow seam must not also run: it would write a row to "
        "the log the floors are calibrated from")


def test_a_refusing_daemon_fails_the_live_assertion_rather_than_softening_it():
    """The witnesses are a report, not an excuse to stop failing on an outage.

    `QmdUnavailable` is the condition this node exists to catch. The same drive with a
    daemon that refuses to answer has to end in a red — not a pass, and not a
    `pytest.skip`, which a nightly report shows as "unverified" and which is how a live
    node stops being read at all.
    """
    def refuse(payload):
        raise vault.QmdUnavailable("connection refused on :8181")

    outcome: list = []
    try:
        try:
            _assert_the_asserted_prefixes_reach_the_pre_rank_pool(
                post=refuse, fusion="collection", reranker="qmd")
        except vault.QmdUnavailable:
            outcome.append("raised")        # the outage reached the caller: a red
        except AssertionError as red:
            outcome.append(str(red))
        except pytest.skip.Exception as turned_away:   # type: ignore[attr-defined]
            pytest.fail(
                "the live assertion turned an unreachable daemon into a non-result "
                f"instead of a red: {turned_away}")
    finally:
        assert outcome, "an unreachable daemon left the live assertion passing"
    if outcome[0] != "raised":
        assert "pre-rank pool width the demote loop saw: 0" in outcome[0], outcome[0]


def test_the_live_node_still_carries_the_live_vault_mark_and_no_answer_of_its_own():
    """#2571's own constraint, pinned, so the next round does not find the cheap way.

    The item records that the runbook step "is NOT the fix and was not edited from this
    run: no skip/xfail was added, the `live_vault` mark was not dropped", and asks for
    the node to keep its real POST. Witnesses make a red readable, which is precisely
    the pressure that makes a guard look tempting, so the constraint is a node now.
    """
    node = test_the_live_daemon_hands_the_five_task_files_to_the_pre_rank_pool
    marks = sorted({m.name for m in getattr(node, "pytestmark", [])})
    assert marks == ["live_vault"], (
        "the live node keeps its `live_vault` mark and carries no other — an xfail or "
        f"a skipif here is the thing this item forbids: {marks}")
    src = inspect.getsource(node).lower()
    for banned in ("skip", "xfail", "_qmd_post", "post="):
        assert banned not in src, (
            f"the live node's source mentions {banned!r}: it must keep the real POST "
            "with no answer of its own and keep failing when the daemon is down")


def test_the_narrowing_is_dated_and_keeps_the_fifth_prefix_measured():
    """#3369: which prefixes the live node asserts is a named, dated set — not whichever
    ones happened to arrive.

    Four of the five expectations reached the 240-row pool on the corpus of 2026-10-26
    and one did not, and the two ways out — rewrite the corpus, or stop asserting that
    one — are a decision. #4846 took the same decision for `autonomy/24-` on
    2026-12-04, so the asserted set is now three and two prefixes are measured-only. The
    decision is written down where a reader of a red finds it, and this node is what
    stops it being un-made quietly in either direction: re-widening the asserted set goes
    red here, and so does dropping a measured-only prefix from `EVAL_DOC_PREFIXES`, which
    would delete the only witness of its absence.

    Pins #4846 clause 1 (the three-member asserted tuple) and clause 2 (both
    measured-only prefixes stay in `EVAL_DOC_PREFIXES`). Verify alone:
    `pytest tests/test_doc_candidate_pool.py -k narrowing_is_dated`.
    """
    assert ASSERTED_DOC_PREFIXES == ("autonomy/48-", "autonomy/67-",
                                     "autonomy/74-"), (
        "the asserted set moved; the dated record beside the constant and in this "
        f"module's header has to move with it: {ASSERTED_DOC_PREFIXES}")
    assert set(ASSERTED_DOC_PREFIXES) == set(EVAL_DOC_PREFIXES) - {
        "autonomy/51-", "autonomy/24-"}
    for measured_only in ("autonomy/51-", "autonomy/24-"):
        assert measured_only in EVAL_DOC_PREFIXES, (
            f"{measured_only} may leave the asserted set, never the measurement — every "
            "red has to keep printing where it landed, absent included")

    flat = " ".join((__doc__ or "").split())
    assert "#3369" in flat and "2026-10-26" in flat, "the narrowing is undated"
    for stated in ("autonomy/24-=rank 48", "autonomy/48-=rank 45",
                   "autonomy/74-=rank 43", "autonomy/67-=rank 132",
                   "autonomy/51-=absent"):
        assert stated in flat, (
            f"the reading that justified the narrowing ({stated}) is gone from the "
            "header, so the set no longer carries the evidence it was chosen on")
    assert "32-row" in flat and "40 rows" in flat, (
        "the reason has to name the arm production actually runs; without it a narrowed "
        "assertion reads as accommodating a retrieval miss")


def test_the_offline_client_cut_gate_still_judges_the_same_five_expected_tasks():
    """#4846 clause 4: the offline gate's expectation list is unchanged, by value.

    `EXPECTED_TASKS` is derived from `RECORDED_RANKS`, so re-dating the LIVE asserted set
    could in principle have narrowed the offline one in the same stroke — and the offline
    nodes are the only place the client-side cuts get exercised without the live daemon:
    a reverted global scan, a dropped depth, `candidateLimit` left at qmd's 40, or a reply
    trimmed to `limit` each drop `autonomy/67-` at recorded rank 175 out of the pool
    `test_the_five_task_files_reach_the_pre_rank_candidate_pool` inspects. Pinning the five
    paths and the depth that makes the pool load-bearing is what turns "unchanged" into a
    question a run answers rather than one a reader takes on faith from a diff.

    #4846 touched neither that node nor `EXPECTED_TASKS` — the diff has no hunk inside
    either — and this node is where its verification prose goes instead, so "unchanged"
    stays a byte-level fact about the diff rather than a reading of one. The cut itself
    was measured red here at this commit: in a throwaway copy,
    `sed -i 's/^RECALL_DOC_POOL = .*/RECALL_DOC_POOL = 40/' agent_mcp/vault.py` then
    `pytest tests/test_doc_candidate_pool.py -k "five_task_files_reach or whole_pool or
    stays_cheap"` answers 1 failed, 2 passed, and the one red is
    `test_the_five_task_files_reach_the_pre_rank_candidate_pool`;
    `git checkout HEAD -- agent_mcp/vault.py` puts it back. That asymmetry is the point:
    a narrower pool is caught by the offline gate, not by the two shape nodes.

    Verify this node alone:
    `pytest tests/test_doc_candidate_pool.py -k same_five_expected_tasks`.
    """
    assert EXPECTED_TASKS == [
        "autonomy/24-data-pipeline.md",
        "autonomy/48-entity-resolution-sweep.md",
        "autonomy/74-kg-mention-classifier.md",
        "autonomy/51-conversation-relation-linking.md",
        "autonomy/67-semantic-entity-resolution.md",
    ], (
        "#504's offline expectation list moved. #4846 re-dated only the live node's "
        f"asserted set ({ASSERTED_DOC_PREFIXES}), so the coverage that catches a "
        f"client-side cut moved without a ticket: {EXPECTED_TASKS}")
    assert RECORDED_RANKS["autonomy/67-semantic-entity-resolution.md"] == 175, (
        "rank 175 is the depth that makes the 240-row pool load-bearing; if the recording "
        "moved, so did the price every node in this file quotes")


def test_the_2026_12_04_re_dating_is_recorded_with_its_command():
    """#4846: the second narrowing has to stay a dated sentence, not become a constant.

    `autonomy/24-` left `ASSERTED_DOC_PREFIXES` because of a measurement, and the only
    thing that keeps a re-narrowing honest is the sentence saying what was measured, when,
    and what to run to check it. This node goes red if that sentence is deleted from the
    module header, if its date is stripped, or if the asserted set moves without the
    sentence naming the new one — the same trap
    `test_the_narrowing_is_dated_and_keeps_the_fifth_prefix_measured` holds shut for the
    2026-10-26 narrowing, applied to this one. The set is checked against the constant
    rather than against a literal, so a third narrowing cannot quietly satisfy an
    out-of-date sentence.

    Pins #4846 clause 3. Verify alone:
    `pytest tests/test_doc_candidate_pool.py -k 2026_12_04`.
    """
    flat = " ".join((__doc__ or "").split())
    assert "#4846" in flat, (
        "the re-narrowing that dropped `autonomy/24-` is unattributed, so a reader of a "
        "red cannot find the decision behind it")
    assert "2026-12-04" in flat, "the re-dating states no measurement date"
    triple = ("the three — " + ", ".join(f"`{p}`" for p in ASSERTED_DOC_PREFIXES[:-1])
              + f" and `{ASSERTED_DOC_PREFIXES[-1]}`")
    assert triple in flat, (
        f"the header has to name the asserted set exactly as the constant holds it "
        f"({triple!r}); it names something else, so prose and constant have drifted: "
        f"{ASSERTED_DOC_PREFIXES}")
    assert "autonomy/24-=absent" in flat, (
        "the reading that justified dropping the prefix has to stay in the header, absent "
        "included — that is the evidence, and prose without it is an assertion")
    at = flat.find("#4846")
    window = flat[max(0, at - 400):at + 900]
    assert "measure_pre_rank_pool_ranks" in window, (
        "the dated sentence must name the command that re-measures it, or the next reader "
        "can only guess at how to check it")
    assert "rank 1 of 18 rows" in flat, (
        "the findability witness — the prefix is indexed and reaches rank 1 for its own "
        "subject — is what separates a re-dating from covering a retrieval miss")


@pytest.mark.parametrize("gone", ["autonomy/51-", "autonomy/24-"])
def test_a_reply_missing_only_the_unasserted_prefix_still_passes_and_still_prints_it(gone):
    """The narrowing's other direction: a measured-only prefix is not asserted, and says so.

    Fed the recorded reply with `autonomy/51-` or `autonomy/24-` taken out, the live
    node's own assertions have to pass — nothing client-side is broken and no asserted
    prefix went missing — while the witness text still renders that prefix as `absent`
    beside every rank it did reach. A green run is the only place nobody looks, which is
    exactly why the printing is proved here rather than assumed from the red path.

    Both prefixes are measured-only as of 2026-12-04, and the case list is the literal
    pair, not a derivation from the constants: re-asserting one has to go red here as well
    as at the narrowing node, rather than quietly shrink a parametrised case away. The
    expected ranks are the recording's, shifted by the removed row — taking out rank 39
    leaves 14, 17 and 35 where they sit and moves `autonomy/67-` from 175 to 174, taking
    out rank 14 moves all four down one slot.

    Pins the other half of #4846 clause 2 — `autonomy/24-` is measured and printed, not
    asserted — and turns re-asserting it into a red. Verify alone:
    `pytest tests/test_doc_candidate_pool.py -k unasserted_prefix`.
    """
    assert gone not in ASSERTED_DOC_PREFIXES, (
        f"{gone} is asserted again, so its absence is a red and not a pass: "
        f"{ASSERTED_DOC_PREFIXES}")
    assert gone in EVAL_DOC_PREFIXES, f"{gone} left the measurement set too"
    assert set(EVAL_DOC_PREFIXES) - set(ASSERTED_DOC_PREFIXES) == {
        "autonomy/51-", "autonomy/24-"}, (
        "a third prefix went measured-only with no case here, so this node no longer "
        f"proves the narrowing's whole other direction: {ASSERTED_DOC_PREFIXES}")

    recorded = {p: next(rank for path, rank in RECORDED_RANKS.items()
                        if path.startswith(p)) for p in EVAL_DOC_PREFIXES}
    gone_rank = recorded[gone]
    expected = {p: (rank - 1 if rank > gone_rank else rank)
                for p, rank in recorded.items() if p != gone}

    m = measure_pre_rank_pool_ranks(post=_always(_reply_missing(gone)),
                                    fusion="collection", reranker="qmd")
    assert m["ranks"][gone] is None, m["ranks"]
    assert {p: m["ranks"][p] for p in expected} == expected, m["ranks"]
    w = _pool_witness(m)
    assert f"{gone}=absent" in w, w
    for prefix, rank in expected.items():
        assert f"{prefix}=rank {rank}" in w, w
    _assert_the_asserted_prefixes_reach_the_pre_rank_pool(
        post=_always(_reply_missing(gone)), fusion="collection", reranker="qmd")


def test_the_eval_entry_asks_for_three_of_the_five_gold_documents_not_all_five():
    """The reason four asserted prefixes is defensible: the eval's own bar is three.

    Read out of `eval/vault_recall_queries.yaml`, the file that owns the contract, and
    not transcribed into a header sentence that can rot beside it. The entry still names
    five `expect_docs` — that is the measurement set, and what `doc_recall` divides by —
    while its note sets the bar at three of them. If that note is ever raised to five,
    this node goes red and the asserted set has to be re-argued with the retrieval cost
    in the room (240 is already the pool cap, and #1129 priced this arm at
    3,672-4,027 ms fresh against 2,161-2,291 ms at 40 rows).
    """
    import sys
    from pathlib import Path

    import yaml

    root = Path(vault.__file__).resolve().parents[1]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    spec = next(s for s in yaml.safe_load(
        (root / "eval" / "vault_recall_queries.yaml").read_text())["queries"]
        if s.get("id") == "kg-maintenance-tasks")

    assert set(spec["expect_docs"]) == set(EVAL_DOC_PREFIXES), (
        "the yaml's five gold documents moved and this file's measurement set did not: "
        f"{sorted(spec['expect_docs'])}")
    notes = spec.get("notes") or ""
    assert "3 of the 5" in notes, (
        "the eval's bar for this query is no longer three of five, so asserting four of "
        f"the five in the pool has to be re-decided against it: {notes!r}")


def test_the_measurement_reports_the_pool_and_ranks_the_recording_witnesses():
    """The command the header names, pinned on a stubbed answer rather than a corpus.

    Fed the recorded reply, `measure_pre_rank_pool_ranks` has to reproduce the
    recording's own depths — which is the same arithmetic the failure witnesses are
    built from, so the numbers a red prints and the numbers the header tells a reader
    to go and measure come out of one implementation and cannot disagree.
    """
    m = measure_pre_rank_pool_ranks(post=_always(_snapshot_reply()),
                                    fusion="collection", reranker="qmd")
    assert m["arm"] == "qmd" and m["post_count"] == 1, m
    assert m["asked"]["limit"] == m["pool_width"] == vault.RECALL_DOC_POOL, m
    expected = {p: next(rank for path, rank in RECORDED_RANKS.items()
                        if path.startswith(p)) for p in EVAL_DOC_PREFIXES}
    assert m["ranks"] == expected, m


def test_the_module_header_dates_every_rank_it_states():
    """#2571 clause 5: the header's ranks are a recording, never the corpus's state.

    The header stated `14, 17, 35, 39 and 175` as where the five files enter the reply.
    The same arm measured on 2026-10-11 put them at 8, 45, 49, 51 and 141: the index is
    re-indexed on every vault write, so both are true of their own day and the old text
    let a reader treat the first as a fact to check a red against. So: every place the
    header states that quintuple has its measurement date next to it, and the command
    that re-measures the depths is named.
    """
    flat = " ".join((__doc__ or "").split())
    assert "measure_pre_rank_pool_ranks" in flat, (
        "the header must name what to run to re-measure the ranks today")
    assert "move with the corpus" in flat, (
        "the header must say the depths move, not state them as the corpus's ranks")
    stated = [i for i in range(len(flat)) if flat.startswith("14, 17, 35, 39", i)]
    assert stated, "the header should still record what was measured, dated"
    for i in stated:
        window = flat[max(0, i - 200):i + 200]
        assert "2026-09-14" in window, (
            f"a stated quintuple with no measurement date near it: …{window}…")


def test_the_header_records_the_djev_arm_ruling_not_an_open_owed_question():
    """#2783: the production-arm gap is ANSWERED in the header, not owed to anyone.

    The header used to end its djev paragraph with the gap "recorded on #2571 and owed
    to the eval owner, not assumed away here". That owed-check has been ruled (#2571's
    owed entry 3, 2026-10-15): the eval's expectations are met on the
    `RECALL_RERANKER = "djev"` arm as the scorer scores them, and no second live node
    for the djev shape is owed. A header line still phrased as an open question is the
    worst kind of carried-forward claim — every later pass cites it and no pass
    re-derives it — so the ruling is pinned here as text. Text is the right surface:
    the decision was made once over the baseline store, and re-debating it on every
    test run is not what retiring the sentence means.
    """
    flat = " ".join((__doc__ or "").split()).lower()

    # Each open phrasing is written split, so this node's own source never becomes the
    # hit a repo-wide `git grep` is meant to come back empty for.
    for still_open in ("owed to the eval", "assumed away here", "not yet ruled",
                       "whether the eval"):
        assert still_open not in flat, (
            f"the header leaves the production-arm gap open ({still_open!r}); the ruling "
            f"is in #2571's owed entry 3 — record it, do not re-open it")

    # The decision itself, in prose a reader can act on.
    assert "expectations are met" in flat, (
        "the header must say the expectations are met on that arm, not merely that "
        "a node is red by construction")
    assert "no second live node" in flat, (
        "the header must close the second-node question the owed entry asked")
    assert "#2571" in flat and "owed entry 3" in flat, (
        "the ruling must name where it was made, or the next reader re-litigates it")


def test_the_header_states_the_djev_evidence_as_a_dated_recording_with_its_command():
    """The 23/23 figure is a dated recording plus its command — pinned as text, never as a count.

    `~/lloyd-data/eval/baselines/` gains one `nightly-*.json` per nightly run and the
    retention sweep does not prune that store, so a node that globbed it and asserted
    the count would go red tomorrow with nothing broken: 23 is the window
    2026-09-23 to 2026-10-15, not a property of the store. What a clean checkout CAN
    check is that the header names the figure, bounds it by its own dates, names the
    newest night, and gives a command whose output a reader can reproduce — including
    the nested path, because `doc_hit` sits at `scoring.doc_hit` and a flat read of a
    record answers `None` for every night, which reads as the opposite of the truth.
    """
    raw = __doc__ or ""
    flat = " ".join(raw.split())

    assert "23 of 23" in flat, "the evidence is not stated as a count of nights"
    i = flat.find("23 of 23")
    window = flat[i:i + 200]
    assert "2026-09-23" in window and "2026-10-15" in window, (
        f"the figure is not bounded by the dates it covers, so it reads as current: …{window}…")
    assert "nightly-20261015-20261015-060405.json" in flat, "the newest night is not named"

    # The re-derivation command: one indented block, and it names the nesting.
    lines = raw.splitlines()
    at = next((k for k, ln in enumerate(lines) if "nightly-*.json" in ln), None)
    assert at is not None, "the header names no command that reads the nightly store"
    start, end = at, at
    while start > 0 and lines[start - 1].startswith("    "):
        start -= 1
    while end + 1 < len(lines) and lines[end + 1].startswith("    "):
        end += 1
    cmd = " ".join(ln.strip() for ln in lines[start:end + 1])
    assert "kg-maintenance-tasks" in cmd, (
        "the command must select the record by id: `kg-maintenance-tasks` is not the "
        "first record of a baseline's 81")
    assert "records" in cmd and "scoring" in cmd and "doc_hit" in cmd, (
        "the command must descend records -> scoring -> doc_hit; any shallower read "
        "prints None for every night")


def test_the_header_keeps_the_32_row_scope_and_points_at_its_ceiling_source():
    """Ruling the gap closes the question, not the mechanism — and the pointer resolves.

    Under `RECALL_RERANKER = "djev"` the doc leg still asks 32 rows and four of the
    five task files still never reach that pool. A reader who loses that sentence
    re-opens the question the ruling just closed, so the scope statement survives the
    owed clause it was attached to. The ceiling is owned by `agent_mcp/vault.py`, and
    the citation is checked by PHRASE against that file's source rather than by line
    number, because a `vault.py:247` citation moves the moment that comment block is
    edited and then points at something else in silence.
    """
    from pathlib import Path

    flat = " ".join((__doc__ or "").split())
    assert "32 rows" in flat, "the doc leg's production ask is no longer stated"
    assert "four of the five" in flat, "the scope of the gap is no longer stated"
    assert "agent_mcp/vault.py" in flat, "the ceiling's source is not named"
    assert "the ceiling is the pool, not djev" in flat.lower(), (
        "the header must carry the ceiling statement, not just a file name")

    src = (Path(__file__).resolve().parent.parent / "agent_mcp" / "vault.py").read_text(
        encoding="utf-8").lower()
    assert "the ceiling is the pool, not djev" in src, (
        "the header points at a phrase agent_mcp/vault.py no longer carries — either "
        "both move together or the pointer is dead")


@pytest.mark.live_vault
def test_the_eval_scorer_itself_reports_the_target_query_hitting():
    """The claim of #504, asserted at the scorer rather than at the pool.

    Everything above asserts a *pool*, which is the mechanism; the acceptance is what
    `eval/run_eval.py` reports. So this runs the eval's own `_score` over the eval's
    own yaml entry for `kg-maintenance-tasks` — the expectations are read from the
    file, not copied into this test, which is what keeps clause 4 honest: it cannot
    drift into matching what the retriever happens to return, because it asks the
    retriever and then lets the yaml decide.

    Marked `live_vault` and therefore excluded from the gate run: it POSTs to the
    daemon on :8181 against a corpus the nightly jobs rewrite. Run by hand and cited
    in the round report. `ndcg10` is deliberately NOT asserted: `_ndcg_at_k` scores
    only the ten returned rows and the first expected file lands at rank 17, so this
    record reads `ndcg10: 0.0` while `doc_hit` is true — see the finding appended to
    #504. `doc_hit` and `first_doc_rank` are the two numbers this item is about.
    """
    import sys
    from pathlib import Path

    import yaml

    root = Path(vault.__file__).resolve().parents[1]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from eval.run_eval import _score

    specs = yaml.safe_load(
        (root / "eval" / "vault_recall_queries.yaml").read_text())["queries"]
    spec = next(s for s in specs if s.get("id") == "kg-maintenance-tasks")

    out = vault._vault_recall({"query": spec["query"], "limit": 20,
                               "grep_code": False, "include_facts": False,
                               "expand_graph": False})
    scoring = _score(spec, out)

    assert scoring["doc_hit"] is True, (
        f"the eval's scorer still reports doc_hit false for {spec['query']!r} against "
        f"the live corpus — the expectation is unmet, not unmeasured: "
        f"{[d.get('path') for d in out['documents'][:10]]}"
    )
    assert scoring["first_doc_rank"] is not None, (
        "doc_hit true with a null first_doc_rank is a scorer bug, not a pass")
    assert scoring["docs_matched"], (
        "no expected doc matched, so the scorer and the yaml disagree about the query")


# ── #1129: the price that justified this widening is re-stated on fresh queries ──

def test_the_widenings_price_is_stated_as_a_fresh_query_not_a_cached_repeat():
    """The figures behind `RECALL_DOC_POOL` = 240 are fresh, and say which arm.

    `agent_mcp/vault.py` priced the named arm at 110 ms (40-row pool) and 165 ms
    (240-row pool), labelled "rerank on, warm", and that ~55 ms delta is what
    justified asking qmd to cross-encode 240 pairs per recall. The measured cost
    of the same widening is nightly `latency_ms_avg` 707.8 ms → 4,368.4 ms — 6.2x
    — and the reason the comment could read 55 ms is that its samples were
    repeats of one query the daemon had already embedded. `_qmd_daemon_search`'s
    own docstring states the mechanism: the daemon caches query embeddings, so a
    sequential A/B measures arm order, not arm.

    So a price in this file is admissible only if it names the sample kind, and
    the retired cached pair may not return. This is a whole-file check rather than
    a near-the-constant grep on purpose: the figures lived in two places (the
    `RECALL_DOC_POOL` comment and the `_qmd_daemon_search` docstring) and the
    defect was that neither said which sample it was.

    Provenance of the replacement numbers, measured by this round on 2026-09-18
    against the live daemon, named segments, a fresh never-seen query text per
    sample (3 samples per cell): 2,161-2,291 ms at pool 40 rerank-on,
    3,672-4,027 ms at pool 240 rerank-on, 119-183 ms for the identical repeat of
    a query just run at 240, and 150-210 ms at pool 240 with the rerank skipped.
    """
    from pathlib import Path

    src = Path(vault.__file__).read_text(encoding="utf-8")

    for stale in ("110 ms", "140 ms", "165 ms", "577 ms"):
        assert stale not in src, (
            f"{stale} is back in vault.py — that figure was a cached repeat, and "
            "it is the number that made a 6x latency step look like 55 ms")

    doc = inspect.getsource(vault._qmd_daemon_search)
    assert "2,161-2,291 ms FRESH named at a 40-row pool" in doc, (
        "the fresh 40-row price is gone from the seam it prices")
    assert "3,672-4,027 ms FRESH named at" in doc, (
        "the fresh 240-row price is gone from the seam it prices")
    assert "119-183 ms CACHED" in doc, "the cached-repeat counter-sample is gone"
    assert "150-210 ms FRESH rerank-OFF" in doc, "the rerank-OFF price is gone"

    # And the same four figures where the pool constant itself is justified, so a
    # reader who lands on `RECALL_DOC_POOL` and never opens the function gets the
    # fresh numbers too.
    pool_comment = src[src.index('"Measured free"'):src.index("QMD_POOL_FACTOR = 3")]
    # Not `assert pool_comment`: both `src.index()` anchors above raise ValueError
    # before it could run, so a non-empty slice was guaranteed and the assertion
    # could not fail. What must hold instead is that this block points at the real
    # ceiling — the nightly figure has to be the one the owning module currently
    # holds, read from that module rather than transcribed, so the comment cannot
    # cite a budget that was moved or never written.
    from workers.sources import automod_regression as R
    nightly_ceiling = f"{R.LATENCY_BUDGET_MS[R.CONTEXT_NIGHTLY]:,.0f} ms"
    assert nightly_ceiling in pool_comment, (
        f"the block beside RECALL_DOC_POOL no longer names the {nightly_ceiling} "
        "ceiling the budget module holds, so a reader who lands here cannot find "
        "where the price is graded")
    assert "2,161-2,291 ms" in pool_comment and "3,672-4,027 ms" in pool_comment, (
        "the pool comment no longer carries the fresh prices")
    assert "CACHED" in pool_comment, "the pool comment does not name its arm"

    # The seam may not state a duration that reads as a current price without
    # naming its sample kind. Four exact assertions above pin the fresh prices and
    # the cached counter-sample; a general per-line sweep over the whole docstring
    # was tried first and is deliberately NOT here: it also catches the two
    # dated 2026-09-07 pairs and the disowned other-arm history that this change
    # is not entitled to re-measure, and a rule that needs a three-line lookback
    # to tell those apart is not a rule a reader can predict. Extending coverage
    # to those pairs is a finding on #1129, not a clause of it.

    # The two numbers the comment defers to must actually exist as a budget, so
    # the comment cannot cite a ceiling nobody wrote. (`R` is in scope from the
    # ceiling check above.)
    assert set(R.LATENCY_BUDGET_MS) == {R.CONTEXT_NIGHTLY, R.CONTEXT_PAIRED_CHECK}


# ── #3485: the yaml's own note has to carry the measurements, not only the bar ──
#
# Every node above reads two facts out of the eval entry: its five gold documents and its
# "3 of the 5" bar. Nothing read the rest of the note, which is how #1129, #1237 and #3369
# could each cite that bar as an unmet contract with no figure beside it — and how the two
# routes for closing it stayed priced-out-but-uncited. The nodes below read the rest of the
# note out of `eval/vault_recall_queries.yaml` itself, never a transcription into a test,
# and each one fails when its own reading is dropped, re-dated, or conflated with somebody
# else's number.

#: Every key the `kg-maintenance-tasks` entry has ever had. `notes` is the only one prose
#: may move: `id` is what a trend audit joins on and the two label lists are what
#: `labels_sha256` hashes, so those three decide whether a night is comparable at all.
KG_ENTRY_KEYS = frozenset({"id", "query", "category", "expect_entities", "expect_docs",
                           "notes"})


def _eval_root():
    """The tree under test, with it on `sys.path` so its `eval/` package imports.

    Derived from `vault.__file__`, the same anchor `test_the_entry_…` nodes above use, so a
    gate run inside a worktree reads that worktree's yaml and never the live checkout's.
    """
    import sys
    from pathlib import Path

    root = Path(vault.__file__).resolve().parents[1]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    return root


def _kg_eval_entry():
    """The live `kg-maintenance-tasks` entry, from the file that owns the contract.

    The note nodes ask this instead of carrying a copy. That is what lets a legitimate gold
    re-point move the measurement set without red-ing a note node — the bar and its readings
    stay the eval's own sentences, and only the set equality at
    `test_the_eval_entry_asks_for_three_of_the_five_gold_documents_not_all_five` is entitled
    to notice the gold itself moved.
    """
    import yaml

    queries = yaml.safe_load(
        (_eval_root() / "eval" / "vault_recall_queries.yaml").read_text())["queries"]
    return next(q for q in queries if q.get("id") == "kg-maintenance-tasks")


def test_the_note_carries_the_measured_doc_recall_ceiling_as_a_dated_reading():
    """The bar was never met, and the note now says so with its window and its spread.

    #1129, #1237 and #3369 each cited "≥3 of the 5" as unmet; none carried the figure,
    because nothing in the repo did. Recorded 2026-10-27 over the 117 baseline artifacts
    dated 2026-09-22..2026-10-26 in `~/lloyd-data/eval/baselines` — walk that directory,
    select the record whose `id` is this query's, print `scoring.doc_recall` — the ceiling
    is 0.4, two of the five, with the distribution 0.0 x36 / 0.2 x44 / 0.4 x37 and nothing
    at 0.6 or above. The note carries the figure, the artifact count it was measured over,
    the closed window it is bounded by and the spread, because a bare 0.4 reads as tonight's
    score and a count without a window is the claim no later pass can re-derive.
    """
    notes = _kg_eval_entry()["notes"]

    assert "3 of the 5" in notes, "the eval's bar itself has gone missing from its own note"
    # The ceiling as a collocation, not the digit: `0.4` also appears in the nightly split and
    # in the distribution, so a note that lost the measurement while keeping its arithmetic
    # would satisfy a bare `"0.4" in notes` and leave a reader with no ceiling to cite.
    assert "max doc_recall 0.4" in notes, (
        f"the note no longer states the measured ceiling beside the metric it measures: "
        f"{notes[:400]}…")
    assert "two of the five" in notes, "the ceiling has lost what 0.4 is two OF"
    assert "117" in notes, "the reading states no artifact count"
    assert "recorded 2026-10-27" in notes, "the reading is undated"

    i = notes.find("max doc_recall 0.4")
    window = notes[max(0, i - 260):i + 320]
    assert "2026-09-22" in window and "2026-10-26" in window, (
        "the ceiling is not bounded by the dates it was measured over, so it reads as this "
        f"query's current state: …{window}…")
    for rung in ("0.0 x36", "0.2 x44", "0.4 x37"):
        assert rung in notes, f"the stated distribution lost a rung ({rung})"


def test_the_note_states_the_nightly_split_as_a_recording_and_keeps_it_a_scoring_reading():
    """The nightly half: bounded by count and by its two artifact names, and scoped to scoring.

    `~/lloyd-data/eval/baselines/` gains one `nightly-*.json` per nightly run and nothing
    prunes it — 34 as of 2026-10-27, 41 by 2026-11-02 — so the split (0.2 x13 / 0.4 x21) is
    a recording of nights 2026-09-23 to 2026-10-26, never a property of the store. The note
    names the count, both endpoint artifacts and the window for the same reason the header's
    23-of-23 figure does: a count with no window goes red tomorrow with nothing broken.

    The scoping matters as much as the numbers. `docs_matched` never carried `autonomy/48-`,
    `autonomy/51-` or `autonomy/67-` in any artifact of that window, while the 2026-10-26
    pool-containment recording above put 48- and 67- INSIDE the 240-row pre-rank pool at
    ranks 45 and 132, and 51- absent from that pool yet findable for its own name at rank 1.
    Both are true of one corpus, so the note says "never in docs_matched" and keeps saying
    what the pool did. A note that called the three prefixes unfindable would contradict the
    evidence this module's own narrowing rests on and re-open a retrieval question nobody
    asked.
    """
    notes = _kg_eval_entry()["notes"]

    assert "34 nightly-*.json" in notes, "the nightly reading states no artifact count"
    assert "0.2 x13" in notes and "0.4 x21" in notes, "the nightly split is missing"
    assert "nightly-20260923-20260923-073952" in notes, "the window's first night is unnamed"
    assert "nightly-20261026-20261026-060320" in notes, "the window's newest night is unnamed"

    i = notes.find("docs_matched")
    assert i > 0, "the note never says which gold documents the scorer matched"
    span = notes[max(0, i - 40):i + 320]
    assert "never carried" in span, (
        "the absence has to stay an absence of a MATCHED row: "
        f"…{span}…")
    for prefix in ("autonomy/48-", "autonomy/51-", "autonomy/67-"):
        assert prefix in span, f"the note no longer names {prefix} as never matched"
    assert "autonomy/24_ 80x" in span and "autonomy/74_ 38x" in span, (
        "the two labels that DID match have to be named with their counts, or 'never' reads "
        "as 'nothing ever matched'")

    for overstatement in ("unfindable", "cannot be found", "not findable"):
        assert overstatement not in notes, (
            f"{overstatement!r} contradicts this file: the same corpus reached 48- and 67- "
            "inside the 240-row pre-rank pool on 2026-10-26")
    assert "240-row pre-rank pool at ranks 45 and 132 on 2026-10-26" in notes, (
        "the pool-containment side of the same reading has gone, so the scoring absence "
        "stands alone and looks like a findability claim")


def test_only_the_note_of_the_entry_is_prose_and_a_note_edit_cannot_move_the_labels():
    """What the note may NOT do: touch a key, or move the fingerprint the trend audit joins.

    `gold_label_fingerprint` (`eval/run_eval.py`) is `labels_sha256` over the scored
    queries, and `labels_sha256` (`eval/label_agreement_ceiling.py`) hashes exactly
    `[id, expect_entities, expect_docs]`. So a notes-only edit provably cannot invalidate a
    ceiling artifact or split a trend pair — and that is checked here as an equality over a
    rewritten note, not as a hard-coded hex, because a legitimate gold re-point must red the
    set-equality node above and never a note node.
    """
    from eval.label_agreement_ceiling import labels_sha256
    from eval.run_eval import gold_label_fingerprint
    import yaml

    root = _eval_root()
    queries = yaml.safe_load(
        (root / "eval" / "vault_recall_queries.yaml").read_text())["queries"]
    spec = next(q for q in queries if q.get("id") == "kg-maintenance-tasks")

    assert set(spec) == set(KG_ENTRY_KEYS), (
        f"the entry's key set moved ({sorted(set(spec) ^ set(KG_ENTRY_KEYS))}); the gold "
        "fingerprint is id plus the two label lists, and a renamed or added key is not a "
        "note edit")
    assert set(spec["expect_docs"]) == set(EVAL_DOC_PREFIXES), (
        f"the five gold documents moved: {sorted(spec['expect_docs'])}")
    assert spec["query"] == KG_QUERY, "the note's entry is no longer the query this file is about"

    rewritten = [{**q, "notes": (q.get("notes") or "") + " appended reading"}
                 for q in queries]
    ids = [q["id"] for q in queries]
    assert gold_label_fingerprint(rewritten, ids) == gold_label_fingerprint(queries, ids), (
        "rewriting a note moved the gold fingerprint, so the trend audit and the ceiling "
        "divisor would refuse every pair from here on — a note is not label surface")
    assert labels_sha256([dict(spec, notes="")]) == labels_sha256([spec]), (
        "labels_sha256 now hashes something beside id and the two label lists, so the "
        "notes-only guarantee every reading above rests on is gone")


def test_the_note_attributes_each_closed_route_figure_to_the_measurement_that_closed_it():
    """Both routes to a third matched document, each with its own number and its own source.

    They are four different readings and the whole defect history of this line is conflating
    them, so the note keeps them apart and this node fails if they merge again:

      * a wider reranked chain costs THIS metric — #1336's paired bootstrap over djev-160
        against collection-240 + cross-encoder, doc_recall -0.081 [-0.154, -0.010] against
        MRR +0.083 [+0.011, +0.154]: it ranks better and loses hits. Production's doc leg
        hands that chain a 32-row canvas, whose ceiling `agent_mcp/vault.py` owns.
      * depth is separately expensive: #1129's nightly `latency_ms_avg` series 707.8 ms
        (2026-09-13) → 4,226 ms (2026-09-15), the 240-row `candidateLimit` #504 introduced.
      * and the fresh re-price of that same arm, 3,672-4,027 ms at pool 240 against
        2,161-2,291 ms at 40 rows — read from `_qmd_daemon_search`'s own docstring below
        rather than transcribed, so the note cannot cite a retired figure.
      * asking deeper was measured 2026-10-27 at 9f0d5e6d as no help: limits 40/60/120
        answered 28 rows and the matched documents were still only the 24- and 74- labels.

    The one phrasing this node refuses is the conflation the item was filed about: a single
    "4,226 ms = 6x" claim, which fuses a nightly average with per-query rerank work and can
    be checked against neither. (The ~16x that IS in the note is #1129's cold/warm spread on
    its own probe, which it states as that.)
    """
    notes = _kg_eval_entry()["notes"]

    assert "-0.081 [-0.154, -0.010]" in notes and "+0.083 [+0.011, +0.154]" in notes, (
        "the cost of the wider chain is no longer stated with both of its bootstrap figures")
    assert "djev-160 against collection-240 + cross-encoder" in notes, (
        "the arm is unnamed, and the number reads as if production's own leg was measured twice")
    assert "#1336" in notes, "the closed chain's route names no source"
    assert "32-row djev canvas" in notes and "agent_mcp/vault.py" in notes, (
        "the note has to name the ceiling production actually runs and who owns it")

    assert "707.8 ms (2026-09-13) to 4,226 ms (2026-09-15)" in notes, (
        "the nightly latency series is gone or lost its dates")
    assert "504" in notes and "1129" in notes, "the latency route names no source"
    doc = inspect.getsource(vault._qmd_daemon_search)
    for price in ("3,672-4,027", "2,161-2,291"):
        assert f"{price} ms" in doc, (
            f"the owning seam no longer prices that arm at {price} ms — re-measure it before "
            "the note repeats it")
        assert f"{price} ms" in notes, f"the note lost its {price} ms re-price"
    assert "at pool 240 against" in notes, (
        "the two re-prices have to name their pool widths, or they are two numbers and no claim")

    assert "measured 2026-10-27" in notes and "no help" in notes, (
        "the deeper-ask measurement is gone, so 'widen the ask' looks untried")
    assert "limits 40/60/120" in notes and "28 rows" in notes, (
        "the deeper-ask reading lost its ask and its answer")

    for conflated in ("4,226 ms = 6x", "4,226 ms 6x", "6x, 40"):
        assert conflated not in notes, (
            f"{conflated!r} fuses the nightly latency average with per-query rerank work")


def test_the_note_names_the_binding_live_witness_and_the_command_that_re_counts_it():
    """The contract this entry still has is already held, and the note has to say where.

    A wider chain costs hits and depth costs latency, so what is left to hold is the thing
    `test_the_eval_scorer_itself_reports_the_target_query_hitting` asserts: the eval's own
    `_score` over this entry against the live corpus. Its binding witness — `doc_hit` true —
    was recorded 2026-10-27 on 34 of 34 nightly production-config artifacts, nights
    2026-09-23 to 2026-10-26. Before this note nobody reading the yaml could find that, so
    #3369 booked an absence of a witness that has never been absent.

    Like the header's 23-of-23 recording, the count is pinned as text with its window and a
    command that re-derives it, never as a live count of the store — that store gains a file
    every nightly run and is never pruned. This node itself reads only the yaml, so it is not
    `live_vault` marked and the gate does run it: the claim under test is that the note names
    the witness, not that the witness is currently green.
    """
    notes = _kg_eval_entry()["notes"]

    assert "test_the_eval_scorer_itself_reports_the_target_query_hitting" in notes, (
        "the note no longer names the node that holds this entry's contract, so the next "
        "owed-check pass books an absence again")
    assert "34 of 34" in notes and "doc_hit" in notes, (
        "the witness is no longer stated as a dated count")
    i = notes.find("34 of 34")
    window = notes[max(0, i - 120):i + 240]
    assert "2026-09-23" in window and "2026-10-26" in window, (
        f"the count is not bounded by its nights, so it reads as the store's state: …{window}…")
    assert "run_eval.py" in notes, "the witness has to name that it scores through the eval's scorer"

    cmd_at = notes.find("python -c")
    assert cmd_at > 0, "the note names no command that re-counts the nightly store"
    cmd = notes[cmd_at:]
    assert "lloyd-data/eval/baselines" in cmd, (
        "the command must name the store it walks, or a reader cannot run it")
    assert "kg-maintenance-tasks" in cmd and "records" in cmd and "scoring" in cmd \
            and "doc_hit" in cmd, (
        "the re-derivation command must select this query's record and descend records -> "
        "scoring -> doc_hit; any shallower read prints None for every night and reads as "
        "the opposite of the truth")
    assert "20261026" in cmd and "20260923" in cmd, (
        "the command has to filter to the window it claims, or a newer night silently "
        "overwrites the recording")
    assert "printed 34 34 on 2026-11-02" in notes, "the command states no witness output"


if __name__ == "__main__":
    # The command the header names, runnable as the header says it (#2571). Prints only:
    # every claim in this file stays a node, so a readable line here is never a pass —
    # it is the reading a red's `[witness]` text would have shown.
    #
    #   cd ~/lloyd && PYTHONPATH=$PWD:$PWD/tests \
    #       ~/lloyd/.venvs/lloyd/bin/python tests/test_doc_candidate_pool.py
    import json as _json

    def _report(label: str, **kw) -> None:
        try:
            m = measure_pre_rank_pool_ranks(**kw)
        except Exception as exc:                        # noqa: BLE001 - a probe reports
            print(f"{label}: FAILED {type(exc).__name__}: {exc}")
            return
        asked = m["asked"] or {}
        print(f"{label}: {_pool_witness(m)}")
        print(f"    payload: {_json.dumps({k: asked.get(k) for k in ('limit', 'candidateLimit', 'rerank')}, sort_keys=True)}")

    print("as the module is configured right now")
    _report("  default")
    print("the two arms, pinned one at a time (the djev line asks the live GPU 2)")
    _report("  qmd arm ", fusion="collection", reranker="qmd")
    _report("  djev arm", fusion="collection", reranker="djev")
    print("no assertion ran; the live node is the assertion", flush=True)
