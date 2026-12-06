"""The eval-only `--djev-scan N` arm (#4677 steps 2-4, #4888).

Three shapes this arm's first two drafts got wrong, all pinned here:

  * the candidate scan is a DECIDE ask, not a wider rank pool. #1345's
    distinction is code, not style: `djev.RANK_MAX_N` is 16 and `rank()`
    REFUSES anything above the derived canvas split, so N candidates are
    ceil(N/32) one-question-each `ask_sync` requests. A round that
    "simplifies" this into `djev.rank(..., max_n=64)` cannot run at all.
  * the ACTIVE filter is the measurement. The headroom classifier counts an
    entity only when an ACTIVE row files it from a retrieved doc, and ACTIVE
    for a fact row is BOTH `expired_at IS NULL` and `invalid_at IS NULL` —
    the contradiction route marks a losing fact `invalid_at` without expiring
    it. An arm reading only `expired_at` offers candidates the classifier never
    counted, and the A/B then measures a different set than the headroom.
  * names go through `entity_naming.resolve(name, mode="write")` and nowhere
    else. Write mode has no fuzzy arm by design (#340): the fuzzy route is how a
    write landed on the wrong entity, and a scan that snapped a candidate onto a
    near-miss would ask the engine about something the graph never filed from
    that document.

Nothing here touches the live knowledge graph or the real engine: the SQL runs
against a throwaway in-memory sqlite behind a `_query` shim — no `connect` here
names a store, which is what the whole-tree control in
`tests/test_automod_code_rules.py` reports on — and every ask is an injected
fake. The A/B the arm exists for (four draws `off`/`off_b`/`on_a`/`on_b` labelled
`djevscan-YYYYMMDD-*`, ON draws pooled by per-query mean, exact McNemar with the
class-(a) `n` re-derived from the artifact scored) is owed after landing and is
not run here.
"""

from __future__ import annotations

import argparse
import inspect
import sqlite3
from pathlib import Path

import pytest


@pytest.fixture()
def ev():
    import eval.run_eval as mod
    return mod


ARM_FUNCTIONS = ("djev_scan_candidates", "djev_scan_resolve", "djev_scan_ask",
                 "attach_djev_scan_arm", "djev_scan_requested", "add_djev_scan_arg",
                 "_djev_scan_store")


def _arm_source(ev):
    return "\n".join(inspect.getsource(getattr(ev, n)) for n in ARM_FUNCTIONS)


# ── the throwaway graph behind a `_query` shim ───────────────────────────────
# Real sqlite semantics, no store path: the arm is only ever handed an object
# with `_query(sql, params)`, which is exactly what `app.kg_store` offers it in
# production. Column names match the live schema because the arm's SQL is
# written against it — `edges.source_doc` beside its endpoints, `facts_idx.entity`
# beside both of its end columns.
def _graph(*, expired_edge: bool = True, invalidated_fact: bool = True):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE edges (id INTEGER PRIMARY KEY, source TEXT, target TEXT,
                            type TEXT, source_doc TEXT, expired_at TEXT);
        CREATE TABLE facts_idx (id INTEGER PRIMARY KEY, entity TEXT,
                                source_doc TEXT, expired_at TEXT, invalid_at TEXT);
        """)
    conn.execute("INSERT INTO edges (source, target, type, source_doc, expired_at) "
                 "VALUES ('Qmd Index', 'lloyd', 'related_to', 'doc/hit.md', NULL)")
    if expired_edge:
        conn.execute("INSERT INTO edges (source, target, type, source_doc, expired_at) "
                     "VALUES ('Retracted Edge Entity', 'lloyd', 'related_to', "
                     "'doc/hit.md', '2026-01-01T00:00:00Z')")
    conn.execute("INSERT INTO edges (source, target, type, source_doc, expired_at) "
                 "VALUES ('From An Unretrieved Doc', 'lloyd', 'related_to', "
                 "'doc/missed.md', NULL)")
    conn.execute("INSERT INTO facts_idx (entity, source_doc, expired_at, invalid_at) "
                 "VALUES ('lloyd', 'doc/hit.md', NULL, NULL)")
    conn.execute("INSERT INTO facts_idx (entity, source_doc, expired_at, invalid_at) "
                 "VALUES ('Shared By Both Arms', 'doc/hit.md', NULL, NULL)")
    if invalidated_fact:
        conn.execute("INSERT INTO facts_idx (entity, source_doc, expired_at, invalid_at) "
                     "VALUES ('Contradicted Entity', 'doc/hit.md', NULL, "
                     "'2026-01-01T00:00:00Z')")
    conn.execute("INSERT INTO facts_idx (entity, source_doc, expired_at, invalid_at) "
                 "VALUES ('Expired Fact Entity', 'doc/hit.md', "
                 "'2026-01-01T00:00:00Z', NULL)")
    conn.commit()

    class Shim:
        def _query(self, sql, params=()):
            # The store's own return type, unconverted: `KGStore._query` is declared
            # `-> list[sqlite3.Row]` (app/kg_store.py:303) and a Row has no `.get`. The
            # first draft of this shim did `dict(r) for r in …`, so the arm could read
            # rows by `.get(column)` and every node here stayed green while the same
            # call on the live store raised `AttributeError: 'sqlite3.Row' object has
            # no attribute 'get'`. `test_the_graph_shim_hands_back_the_store_s_own_row_
            # type` is the control that keeps it that way.
            return conn.execute(sql, tuple(params)).fetchall()

    return Shim()


def _row(*values, names=("a", "b")):
    """Rows of the store's OWN type, for a spy that must not hand the arm a dict.

    `sqlite3.Row` is subscriptable by index and by name and has no `.get`; a plain dict
    is the opposite on the second point, which is how a `.get(column)` reader in the arm
    survived every green run of this file until the same call met the live store."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    proj = ", ".join(f"? AS {n}" for n in names[:len(values)])
    return conn.execute(f"SELECT {proj}", tuple(values)).fetchall()


def _answer(qid: str, is_yes: bool):
    """A `djev.Answer` built by the CLIENT'S OWN `_normalize`, from the wire shape a
    `noul` answer actually arrives in (`{"type": "noul", "noul": P(yes)}`).

    This is the second half of the defect the review rung named. The first draft
    hand-rolled `Answer(label="true")` for a `type="noul"` question, and
    `app/djev.py:307` hard-codes `label="yes" if p >= 0.5 else "no"` — so the fake
    carried a label the real client can never emit, and an arm that scored `"true"`
    passed every node in this file while an answering engine would have been booked as
    `answered: false`. Constructing through `_normalize` removes the option: the fake's
    label IS the engine's, because the same four lines write both.
    """
    from app.djev import _normalize
    p = 0.9 if is_yes else 0.1
    out = _normalize(qid, {"type": "noul", "noul": p},
                     {"label_mass": 0.9, "argmax_is_label": True})
    assert out is not None and out.label in ("yes", "no"), (
        "the client stopped emitting a two-valued noul label, so the fake below it is "
        "no longer a witness to anything")
    return out


def _fake_ask(labels=(), *, split=None, engine_down=False, skip_all=False):
    """Stand-in for `djev.ask_sync` that keeps BOTH its signature and its return shape.

    `ask_sync(state, questions, *, timeout, seam, floor, samples, instructions, seed,
    reject)` returns `Answers | None` and carries no `error` key on any path: an
    unreachable engine IS `None` (`djev.py:570-596`). So this returns `None` when
    `engine_down` and a real `Answers` otherwise, with `chunks` derived from `split`
    the way the server derives its canvas split, and it accepts only `ask_sync`'s own
    keywords. The previous draft's fake took `**kwargs` and returned
    `{"answers", "cross_chunk", "error"}` — a shape `ask_sync` can never send and a
    keyword it does not take — which is how a `timeout_s` that raised TypeError at the
    one real call site, and a store hop that handed back the module instead of
    `store()`, both read green.

    `labels` are booleans, not strings, for the reason given on `_answer`: a string
    label in this file's own vocabulary is exactly how the arm got to score a spelling
    the engine does not send. `skip_all` is the third shape — the server answered and
    returned a null for every question, which `_normalize` reports as `None` per answer
    (`djev.py:291-296`) and which is neither an outage nor a found-nothing.
    """
    from app.djev import Answers
    calls = []

    def ask(state, questions, *, timeout=15.0, seam="", floor=None, samples=None,
            instructions=None, seed=None, reject=None):
        calls.append({"state": state, "questions": dict(questions), "seam": seam,
                      "timeout": timeout, "floor": floor})
        if engine_down:
            return None
        ids = list(questions)
        out = ({qid: None for qid in ids} if skip_all else
               {qid: _answer(qid, labels[i % len(labels)]) for i, qid in enumerate(ids)})
        cut = len(ids) if split is None else split
        return Answers(answers=out, latency_ms=12.0, server_ms=9.0,
                       prompt_tokens=40 * len(ids),
                       chunks=[ids[i:i + cut] for i in range(0, len(ids), cut)] or [[]],
                       uninformative=False, floor=floor, seam=seam)

    ask.calls = calls
    return ask


def _cands(n, start=0):
    return [{"name": f"E{start + i}", "canonical": f"E{start + i}", "is_new": False}
            for i in range(n)]


# ── clause 1: the flag, off by default, and what it does to parity ───────────

def test_the_flag_defaults_to_off_and_a_default_run_asks_the_engine_nothing(ev):
    """`--djev-scan` absent must not reach for a client it will not use.

    The default is 0, and at 0 the arm returns before the engine is imported, so
    an ordinary nightly run is the run it was before this flag existed. The
    injected ask below is the tripwire: the default path must not reach it once.
    """
    ns = ev.build_parser().parse_args([])
    assert ns.djev_scan == ev.DJEV_SCAN_OFF == 0

    def tripwire(*a, **kw):
        raise AssertionError("the default path must not ask the engine")

    rec, result = {"query_id": "q"}, {"indexed_paths": ["doc/hit.md"]}
    ev.attach_djev_scan_arm(rec, result, cap=ns.djev_scan, ask=tripwire,
                            store=_graph())
    assert ev.DJEV_SCAN_KEY not in rec, "an off arm still publishing a record is a cost"


def test_the_flag_alone_asks_for_the_default_cap_and_a_value_asks_for_that_one(ev):
    """`--djev-scan` with no value is the arm's own default (64), not a parse
    error and not "on with no cap" — the number has to be stated somewhere."""
    assert ev.build_parser().parse_args(["--djev-scan"]).djev_scan == 64
    assert ev.DJEV_SCAN_DEFAULT_N == 64
    assert ev.build_parser().parse_args(["--djev-scan", "8"]).djev_scan == 8


def test_n_above_the_hard_max_is_refused_at_parse_time(ev):
    """129 candidates is five canvas requests per query on an 88-query run; that
    is a decision, not a typo, so argparse refuses it rather than clamping."""
    with pytest.raises(SystemExit) as boom:
        ev.build_parser().parse_args(["--djev-scan", "129"])
    assert boom.value.code == 2
    assert ev.build_parser().parse_args(["--djev-scan", "128"]).djev_scan == 128
    with pytest.raises(SystemExit):
        ev.build_parser().parse_args(["--djev-scan", "-1"])


def test_an_on_run_is_recorded_and_breaks_parity_against_an_eval_side_default(ev):
    """#1000's defect is a flag compared with its own absence, and production
    serves no scan at all, so the term compares against `DJEV_SCAN_OFF`, an
    eval-side constant living in this file beside the flag."""
    on = ev.build_run_config(ev.build_parser().parse_args(["--djev-scan", "16"]))
    # The config block is the REQUESTED cap, an int: a reader of the artifact never
    # has to guess whether an absent key meant off or an unbuilt arm.
    assert on[ev.DJEV_SCAN_KEY] == 16
    assert on["matches_production_defaults"] is False
    off = ev.build_run_config(ev.build_parser().parse_args([]))
    assert off[ev.DJEV_SCAN_KEY] == ev.DJEV_SCAN_OFF
    assert off["matches_production_defaults"] is True


def test_a_hand_built_namespace_still_builds_a_config(ev):
    """A recorder driven with a namespace that has never heard of the scan knob must
    read the default, not raise (#2271's reason for `getattr`). The namespace below is
    today's real parser defaults with the scan key DELETED, so the scan is the only
    field it lacks and `args.djev_scan`, read straight off, would raise here."""
    ns = argparse.Namespace(**{k: v for k, v in vars(ev.build_parser().parse_args([])).items()
                               if k != ev.DJEV_SCAN_KEY})
    cfg = ev.build_run_config(ns)
    assert cfg[ev.DJEV_SCAN_KEY] == ev.DJEV_SCAN_OFF


def test_no_production_constant_exists_for_an_eval_only_arm(ev):
    """`agent_mcp/vault.py` is off limits to #4888, so inventing a
    `RECALL_DJEV_SCAN` there would be #1000's defect wearing a new name. The
    parity term's right-hand side is a constant defined in this file."""
    src = Path(ev.__file__).read_text(encoding="utf-8")
    assert "RECALL_DJEV_SCAN" not in src
    block = src[src.index('"matches_production_defaults": ('):]
    block = block[:block.index("),")]
    assert "DJEV_SCAN_OFF" in block, "the seventh term compares against the eval default"
    import agent_mcp.vault as vault
    assert not hasattr(vault, "RECALL_DJEV_SCAN")


# ── clause 2: the candidate set and the resolver ─────────────────────────────

def test_candidates_are_the_active_doc_join_union(ev):
    """Both arms, over the docs THIS query retrieved, ACTIVE only.

    The expired edge endpoint, the invalidated fact entity, the entity whose only
    row comes from a document the run did not retrieve — each absent — and the
    name both arms file is counted once.
    """
    got = ev.djev_scan_candidates(["doc/hit.md", "doc/hit.md"], store=_graph())
    assert sorted(got["union"]) == ["Qmd Index", "Shared By Both Arms", "lloyd"]
    for absent in ("Retracted Edge Entity", "Contradicted Entity",
                   "Expired Fact Entity", "From An Unretrieved Doc"):
        assert absent not in got["union"], absent
    assert got["union"].count("Shared By Both Arms") == 1, "union, not concatenation"
    assert got["n_docs"] == 1, "the pool is the run's own docs, deduplicated"


def test_the_fact_arm_filters_on_expired_at_AND_invalid_at(ev):
    """One predicate per column, and the graph arm reads only `expired_at`:
    `edges` has no `invalid_at` column, so a query that added one there would be
    an SQL error rather than a silent widening — the fact arm is where skipping
    it would be silent, and this node keeps that visible."""
    seen = []

    class Spy:
        def _query(self, sql, params=()):
            seen.append(sql)
            return []

    ev.djev_scan_candidates(["doc/a.md"], store=Spy())
    assert len(seen) == 2, seen
    edge_sql = [s for s in seen if "FROM edges" in s][0]
    fact_sql = [s for s in seen if "FROM facts_idx" in s][0]
    assert "expired_at IS NULL" in edge_sql and "invalid_at" not in edge_sql
    assert "expired_at IS NULL" in fact_sql and "invalid_at IS NULL" in fact_sql


def test_the_endpoint_pair_is_read_as_two_columns_and_both_are_candidates(ev):
    """`edges` files an entity in `source` and `target`, never a column called
    `entity` — reading one column silently halves the arm, which is why the
    classifier exists twice for this table."""
    class Spy:
        def _query(self, sql, params=()):
            return _row("Left", "Right")   # a REAL store row: a dict here is what let
                                           # `.get` read green and die on the live store

    got = ev.djev_scan_candidates(["doc/a.md"], store=Spy())
    assert got["edges"] == ["Left", "Right"]


def test_docs_wider_than_sqlite_s_variable_limit_are_chunked(ev):
    """One statement per chunk, the classifier's own trick: a run with a large
    `--limit` would otherwise hit sqlite's max variables and the arm would read
    as 'no candidates'."""
    seen = []

    class Spy:
        def _query(self, sql, params=()):
            seen.append(len(params))
            return []

    ev.djev_scan_candidates([f"doc/{i}.md" for i in range(900)], store=Spy())
    assert len(seen) == 6, seen  # 2 arms x ceil(900 / 400)
    assert max(seen) <= ev.DJEV_SCAN_DOC_CHUNK


def test_names_resolve_through_entity_naming_write_and_nowhere_else(ev, monkeypatch):
    """`mode="write"`, once per candidate; an unresolvable name is kept verbatim
    and REPORTED unresolved rather than snapped onto a near-miss."""
    from app import entity_naming

    calls = []

    def fake_resolve(name, *, mode):
        calls.append((name, mode))
        return ("Qmd Index", False) if name == "qmd index" else (name, True)

    monkeypatch.setattr(entity_naming, "resolve", fake_resolve)
    import agent_mcp._shared as shared
    forbidden = ("_resolve_entity", "_fuzzy_entity_match")
    for fname in forbidden:
        monkeypatch.setattr(
            shared, fname,
            lambda *a, _f=fname, **kw: (_ for _ in ()).throw(
                AssertionError(f"{_f} is not the sanctioned resolver for a scan")))

    out = ev.djev_scan_resolve(["qmd index", "Brand New Thing"])
    assert [c[1] for c in calls] == ["write", "write"]
    assert out == [{"name": "qmd index", "canonical": "Qmd Index", "is_new": False},
                   {"name": "Brand New Thing", "canonical": "Brand New Thing",
                    "is_new": True}]
    src = _arm_source(ev)
    for fname in forbidden:
        assert fname not in src, f"{fname} must not appear in the arm"


def test_an_injected_resolver_is_called_once_per_candidate_too(ev):
    """The seam's own count, because the injected branch is where the double call lived.

    `djev_scan_resolve` used to build an injected resolver's entries with `resolve(n)[0]`
    and then `resolve(n)[1]` — twice per name, the first of them against the module-level
    `resolve` — so a node that counted how often a candidate is canonicalised would have
    read 6 for a 3-candidate pool, and the two paths differed in entry shape as well as in
    cost. One call per name is now the contract on both sides of the seam, and the resolver
    is the only thing an injected run gets to be.
    """
    seen = []

    def resolver(name):
        seen.append(name)
        return (name.title(), False)

    rec = {"query_id": "q"}
    ev.attach_djev_scan_arm(rec, {"documents": [{"path": "doc/hit.md"}]}, cap=64,
                            ask=_fake_ask([True]), store=_graph(), resolver=resolver)
    got = rec[ev.DJEV_SCAN_KEY]
    assert len(seen) == got["asked_n"] == 3, f"resolver saw {seen}"
    assert sorted(got["asked"]) == ["Lloyd", "Qmd Index", "Shared By Both Arms"]
    assert got["unresolved"] == 0, "every name resolved, so none is reported unresolved"


# ── clause 3: ceil(N/32) decide requests, cross_chunk, and the dropped count ─

def test_a_scan_of_n_candidates_issues_ceiling_n_over_32_requests(ev, monkeypatch):
    """One yes/no question per candidate, packed 32 to a request — the #1345
    shape. `RANK_MAX_N` stays 16 and `rank()` is never called."""
    import app.djev as djev
    assert djev.RANK_MAX_N == 16, "the arm must not widen the rank pool to fit"
    monkeypatch.setattr(djev, "rank", lambda *a, **kw: (_ for _ in ()).throw(
        AssertionError("a scan is decide-shaped, not a wider rank pool (#1345)")))
    for n, want in ((1, 1), (32, 1), (33, 2), (64, 2), (65, 3)):
        ask = _fake_ask([True])
        got = ev.djev_scan_ask("what indexes the vault?", _cands(n), cap=n, ask=ask)
        assert got["requests"] == want == -(-n // 32), (n, got)
        # Every request full at the chunk size except the last, which carries the
        # remainder: a scan that re-asked the head or padded a short chunk still
        # comes out at `want` calls, so the per-request sizes are the assertion.
        assert [len(c["questions"]) for c in ask.calls] == [min(32, max(n - 32 * k, 0))
                                                            for k in range(want)]
        assert got["asked_n"] == n


def test_every_question_is_one_yes_no_about_one_candidate(ev):
    """`type: noul` with `criteria` true/false — the same decide shape
    `agent_mcp/fact_write_gate.py` sends — and the candidate's own name is in the
    instructions its question is asked with."""
    ask = _fake_ask([True])
    ev.djev_scan_ask("what indexes the vault?", _cands(3), cap=3, ask=ask)
    questions = ask.calls[0]["questions"]
    assert len(questions) == 3
    for spec in questions.values():
        assert spec["type"] == "noul"
        assert set(spec["criteria"]) == {"true", "false"}
    named = [spec["instructions"] for spec in questions.values()]
    assert sum("E0" in t and "E1" not in t and "E2" not in t for t in named) == 1
    assert sum("E1" in t for t in named) == 1 and sum("E2" in t for t in named) == 1
    # A `noul` question's `criteria` keys are `true`/`false` because that is the only
    # rubric the engine reads (`agent_mcp/djev.py:261-266` renders from
    # `crit.get("true")`), while the STATE is the shape `ask_sync` has ever been sent: a
    # string (`djev.py:741-746` `rank_state`, `fact_write_gate.py:466-471` `state_for`).
    # It carries the query and no candidate, so one name per question is the only route
    # a verdict can be attributed through.
    state = ask.calls[0]["state"]
    assert isinstance(state, str) and "what indexes the vault?" in state
    assert "E1" not in state and "E2" not in state


def test_cross_chunk_is_recorded_and_nothing_is_ordered_across_the_split(ev):
    """The engine splits a request at the derived canvas boundary; the record
    says so and the names stay in candidate order. Ordering across a split would
    compare scores from different canvas passes, which is what #1345 refused, so
    there is no rank field on this record at all. `cross_chunk` is the SERVER'S split,
    so the fake reports it as `chunks` and the arm only reads it back."""
    ask = _fake_ask([False, True], split=16)  # the server halved each 32-question pass
    got = ev.djev_scan_ask("q", _cands(40), cap=40, ask=ask)
    assert got["requests"] == 2
    assert got["cross_chunk"] is True
    assert got["asked"] == [f"E{i}" for i in range(40)], "input order, not score order"
    assert "rank" not in " ".join(str(k) for k in got).lower(), "no rank field on the record"


def test_the_cap_drops_candidates_and_says_how_many(ev):
    """`dropped` is what the cap cost, not what the join produced — the two
    numbers are different and the A/B needs both."""
    ask = _fake_ask([True])
    got = ev.djev_scan_ask("q", _cands(40), cap=8, ask=ask)
    assert got["asked_n"] == 8 and got["candidates"] == 40 and got["dropped"] == 32
    assert got["asked"] == [f"E{i}" for i in range(8)]
    # The pool width the cap was applied to is the record's `candidates` field above, and
    # the one canvas state the 8 questions share is a string that names none of them — a
    # dict here is a payload shape no other `ask_sync` caller on this box has ever sent.
    assert isinstance(ask.calls[0]["state"], str) and "CAND" not in ask.calls[0]["state"]


def test_an_engine_that_never_answers_is_not_a_found_nothing_run(ev):
    """The fail-open half. `answered` is False and every candidate unlabelled
    when the engine did not answer; a run where it answered and nothing matched
    has the same yes-count (0) and must not be scored as the same outcome.

    The down shape is `ask_sync` returning `None` (`djev.py:576,595-598`), not an
    error field: `ask_sync` reports a failure by returning nothing at all, so the
    record must carry the distinction itself and `error` stays None — a key the arm
    only fills when its OWN guard caught something."""
    down = ev.djev_scan_ask("q", _cands(5), cap=5, ask=_fake_ask([], engine_down=True))
    assert down["answered"] is False and down["yes"] == 0 and down["unlabelled"] == 5
    assert down["requests"] == 1 and down["error"] is None

    none_matched = ev.djev_scan_ask("q", _cands(5), cap=5, ask=_fake_ask([False]))
    assert none_matched["answered"] is True and none_matched["yes"] == 0
    assert none_matched["unlabelled"] == 0
    assert down["answered"] != none_matched["answered"]


def test_the_record_names_the_candidates_and_the_engine_s_verdicts(ev):
    """And the verdicts are booked under the spelling the CLIENT emits, not the rubric's.

    `"yes"`/`"no"` here are the strings `app/djev.py:307` puts on a `noul` answer. The
    first draft asserted `"true"`/`"false"` and passed, because the fake it drove was
    built with those same strings — so the record this node pins, and the `yes`/`no`
    counts an A/B would pool out of it, described an answer shape that has never existed
    on this box. `test_a_noul_verdict_is_scored_in_the_spelling_the_client_emits` below
    is the node that cannot be written this way by accident."""
    ask = _fake_ask([True, False])
    got = ev.djev_scan_ask("q", _cands(4), cap=4, ask=ask)
    assert got["asked"] == ["E0", "E1", "E2", "E3"]
    assert got["yes"] == 2 and got["no"] == 2
    assert got["labels"] == {"E0": "yes", "E1": "no", "E2": "yes", "E3": "no"}
    # The identity that stops a candidate being lost between asking and scoring.
    assert got["yes"] + got["no"] + got["other"] + got["unlabelled"] == got["asked_n"]
    assert got["answered"] is True


def test_a_noul_verdict_is_scored_in_the_spelling_the_client_emits(ev):
    """The engine answers a `noul` question `yes`/`no`; the arm books it that way.

    Two spellings are in play and the first draft confused them. The RUBRIC a question is
    sent with has keys `true`/`false` — `agent_mcp/djev.py:261-266` renders its prompt
    from `crit.get("true")` / `crit.get("false")` — but the ANSWER comes back with those
    keys discarded: `app/djev.py:307` sets `label="yes" if p >= 0.5 else "no"` from P(yes)
    alone. Scoring the verdicts against the rubric spellings, as this arm did until the
    review rung read the engine rather than the plan, recorded an engine that answered all
    64 candidates as `answered: false, yes: 0, no: 0, unlabelled: 64` — the exact shape of
    a dead socket, which is the one ambiguity the `answered` field exists to remove.

    The node cannot be satisfied by a compliant-looking fake: `_answer` builds every
    verdict through the client's own `_normalize`, so the only way to make it see a
    `"true"` label is to change what `app/djev.py` emits.
    """
    assert ev._djev_scan_label(_answer("c0", True)) == "yes"
    assert ev._djev_scan_label(_answer("c0", False)) == "no"

    got = ev.djev_scan_ask("q", _cands(5), cap=5, ask=_fake_ask([True]))
    assert got["answered"] is True
    assert got["yes"] == 5 and got["no"] == 0 and got["unlabelled"] == 0
    assert got["other"] == 0
    assert got["labels"] == {f"E{i}": "yes" for i in range(5)}


def test_two_names_that_canonicalise_to_one_entity_are_still_two_asked_slots(ev):
    """The counts are per SLOT, not per canonical name.

    `edges.source` and `facts_idx.entity` can hand the same entity under two spellings —
    `qmd index` and `Qmd Index` — and both become one key once resolved. A verdict map
    keyed by canonical name would then hold 3 entries for 4 asked slots, so the identity
    that says nothing was lost between asking and scoring (`yes + no + other + unlabelled
    == asked_n`) would be false on a run that lost nothing, and an A/B would chase a
    missing candidate that never existed. The counts walk the asked slots in order; the
    name-keyed map is published beside them as the per-name view it is."""
    cands = [{"name": "qmd index", "canonical": "Qmd Index", "is_new": False},
             {"name": "Qmd Index", "canonical": "Qmd Index", "is_new": False},
             {"name": "lloyd", "canonical": "lloyd", "is_new": False},
             {"name": "Qmd", "canonical": "Qmd Index", "is_new": True}]
    got = ev.djev_scan_ask("what indexes the vault?", cands, cap=4,
                           ask=_fake_ask([True, False]))
    assert got["asked_n"] == 4 and got["asked"] == ["Qmd Index", "Qmd Index", "lloyd",
                                                    "Qmd Index"]
    assert got["yes"] == 2 and got["no"] == 2
    assert got["yes"] + got["no"] + got["other"] + got["unlabelled"] == got["asked_n"]
    assert len(got["labels"]) == 2, "the per-name view collapses, the counts do not"


def test_a_verdict_in_an_unknown_spelling_is_answered_but_never_counted_as_a_no(ev):
    """Schema drift is booked as `other`, and still counts as an engine that answered.

    The label here is hand-built rather than `_normalize`-made, which is the point: no
    current code path produces `"maybe"`, and the question is what the arm does if one
    ever does. A reader that filed unknown labels under `no` would turn a server-side
    schema change into a measured 0% entity-anchored rate — the arm's own headline result
    rewritten by a spelling — and a reader that keyed `answered` off the yes/no counts
    would report the same run as an outage.
    """
    from app.djev import Answer, Answers

    def ask(state, questions, *, timeout=15.0, seam="", floor=None, samples=None,
            instructions=None, seed=None, reject=None):
        out = {qid: Answer(id=qid, type="noul", value=0.5, label="maybe", confidence=0.5,
                           probabilities={}, label_mass=0.5, argmax_is_label=True)
               for qid in questions}
        return Answers(answers=out, latency_ms=12.0, server_ms=9.0, prompt_tokens=40,
                       chunks=[list(questions)], uninformative=False, floor=floor,
                       seam=seam)

    got = ev.djev_scan_ask("q", _cands(4), cap=4, ask=ask)
    assert got["yes"] == 0 and got["no"] == 0 and got["unlabelled"] == 0
    assert got["other"] == 4
    assert got["answered"] is True, ("a server that answered in words this reader does "
                                     "not know is not an outage")
    assert got["yes"] + got["no"] + got["other"] + got["unlabelled"] == got["asked_n"]


def test_a_server_that_answers_with_nothing_is_not_the_same_as_a_down_engine(ev):
    """Three zero-verdict shapes, and the record tells them apart without a yes-count.

    An unreachable engine (`ask_sync` → `None`), a server that answers the request and
    returns a null for every question (`_normalize` → `None` per answer, `djev.py:291-296`,
    which is what a malformed or empty completion becomes), and a scan that genuinely
    matched nothing all carry `yes: 0`. `no_response` is the outage half — requests the
    server did not answer at all — and `unlabelled` is the asked-but-skipped half, so the
    outage and the skip are separable from each other and from the found-nothing, which is
    what an A/B needs before it can write a run off as a dead window.
    """
    down = ev.djev_scan_ask("q", _cands(4), cap=4, ask=_fake_ask([], engine_down=True))
    skipped = ev.djev_scan_ask("q", _cands(4), cap=4, ask=_fake_ask([], skip_all=True))
    assert down["answered"] is False and skipped["answered"] is False
    assert down["unlabelled"] == 4 and skipped["unlabelled"] == 4
    assert down["no_response"] == 1, "the socket died and the record should say so"
    assert skipped["no_response"] == 0, "the server answered, just with nothing"
    assert down["requests"] == skipped["requests"] == 1


def test_the_guarded_record_publishes_every_key_the_success_path_does(ev):
    """One record shape, whether or not the scan completed.

    A reader that walks an artifact with `rec["djev_scan"]["other"]` must not KeyError on
    the one query whose store raised, and a sweep summing `no_response` over 88 queries
    must not silently skip the failed one. The two counts the failed scan never made are
    null rather than zero, because `docs: 0` is the sentence "it looked and there was
    nothing", which is the claim this arm refuses to make about an absence.
    """
    class Boom:
        def _query(self, sql, params=()):
            raise RuntimeError("store offline")

    good, bad = {"query_id": "g"}, {"query_id": "b"}
    ev.attach_djev_scan_arm(good, {"documents": [{"path": "doc/hit.md"}]}, cap=64,
                            ask=_fake_ask([True]), store=_graph(),
                            resolver=lambda name: (name, True))
    ev.attach_djev_scan_arm(bad, {"documents": [{"path": "doc/hit.md"}]}, cap=64,
                            ask=_fake_ask([True]), store=Boom())
    g, b = good[ev.DJEV_SCAN_KEY], bad[ev.DJEV_SCAN_KEY]
    assert b["error"] and not g["error"]
    assert set(g) == set(b), f"record keys differ: {set(g) ^ set(b)}"
    assert b["docs"] is None and b["unresolved"] is None
    assert g["docs"] == 1 and g["unresolved"] == 3


# ── the seam: one record, built end to end, with no live anything ────────────

def test_the_record_lands_on_the_query_record_with_the_names_it_asked(ev):
    # The retrieval result's OWN returned-document list, with a repeated slot to show
    # the pool is a set: `_doc_paths` is the reader the scorer uses, so the scan is
    # joined over exactly the documents the query was served.
    rec, result = {"query_id": "q1"}, {"documents": [{"path": "doc/hit.md"},
                                                     {"path": "doc/hit.md"}]}
    ask = _fake_ask([True])
    ev.attach_djev_scan_arm(rec, result, cap=64, ask=ask, store=_graph(),
                            resolver=lambda name: (name, True))
    got = rec[ev.DJEV_SCAN_KEY]
    assert sorted(got["asked"]) == ["Qmd Index", "Shared By Both Arms", "lloyd"]
    assert got["candidates"] == 3 and got["dropped"] == 0 and got["cap"] == 64
    assert got["answered"] is True and got["yes"] == 3 and got["requests"] == 1


def test_the_pool_is_the_served_documents_and_not_the_lists_beside_them(ev):
    """`_doc_paths` is the reader, and here both of its neighbours disagree with it.

    A pool is a set of document paths, and the retrieval result carries path-shaped things
    in two other places. Each served document has its own `linked_notes` list, attached
    in place by `agent_mcp/_document_links.py:92-109` (#4033), and the runner writes a
    truncated `doc_paths_top10` copy onto the query record (`eval/run_eval.py:900`) on the
    same line the arm is then called (`:931`). Scraping every path in the result would widen the join
    with documents the query was never served — the exact opposite of "the docs that run
    retrieved" — and reading the stored copy instead caps the pool at 10 whatever the
    retrieval returned, which is the headroom classifier's own recorded blind spot. So the
    arm reads through `_doc_paths`, the same reader the scorer uses, and this node makes
    both neighbours name a document the pool must not contain."""
    rec = {"query_id": "q", "doc_paths_top10": [f"doc/other-{i}.md" for i in range(10)]}
    result = {"documents": [{"path": "doc/hit.md", "linked_notes": ["doc/missed.md"]}]}
    ev.attach_djev_scan_arm(rec, result, cap=64, ask=_fake_ask([True]), store=_graph(),
                            resolver=lambda name: (name, True))
    got = rec[ev.DJEV_SCAN_KEY]
    assert got["docs"] == 1, "one served document, whatever the two decoy lists say"
    assert sorted(got["asked"]) == ["Qmd Index", "Shared By Both Arms", "lloyd"], (
        "'From An Unretrieved Doc' hangs off doc/missed.md, which was never served")


def test_a_query_with_no_candidates_is_recorded_as_zero_not_omitted(ev):
    """`found nothing` and `the arm never ran` are different facts, and after
    landing an A/B has to tell them apart per query."""
    class Empty:
        def _query(self, sql, params=()):
            return []

    rec, result = {"query_id": "q2"}, {"indexed_paths": []}
    ev.attach_djev_scan_arm(rec, result, cap=64, ask=_fake_ask([True]), store=Empty())
    got = rec[ev.DJEV_SCAN_KEY]
    assert got["candidates"] == 0 and got["asked_n"] == 0 and got["dropped"] == 0
    assert got["answered"] is False and got["requests"] == 0


def test_the_arm_never_raises_out_of_a_query_record(ev):
    """A scan that cannot reach the graph or the engine must leave the scored
    record intact and say so in the arm's own field — an eval arm that can take
    down the 88-query run teaches the next operator to delete it."""
    class Boom:
        def _query(self, sql, params=()):
            raise RuntimeError("store offline")

    rec, result = {"query_id": "q3"}, {"documents": [{"path": "doc/hit.md"}]}
    ev.attach_djev_scan_arm(rec, result, cap=64, ask=_fake_ask([True]), store=Boom())
    assert rec["query_id"] == "q3"
    assert rec[ev.DJEV_SCAN_KEY]["error"]
    assert rec[ev.DJEV_SCAN_KEY]["answered"] is False


# ── clause 4: the store seam, and the control that counts connections ────────

def test_the_arm_reaches_the_graph_only_through_app_kg_store(ev, monkeypatch):
    """The default store hop is RUN, not read out of the source. `app.kg_store` is the
    only module the arm may name, and the product it queries is `store()`'s `KGStore`
    INSTANCE — `_query` is a method of that class (`kg_store.py:303`) reached through
    the `store()` factory (`:1776`), NOT a module-level function. The previous round
    shipped `return kg_store` here, which read as correct text and raised
    `AttributeError` on every query that had a retrieved doc; the arm's own guard
    swallowed it and the record said `candidates: 0`, so a text-only assertion of this
    clause stayed green over an arm that never once reached the graph. The whole-tree
    control in `tests/test_automod_code_rules.py` is the other half: it reports a
    `connect` whose path names the knowledge-graph store, and that round also went red
    on it by opening a probe database named after the real one."""
    from app import kg_store

    shim = _graph()
    monkeypatch.setattr(kg_store, "store", lambda: shim)
    assert ev._djev_scan_store() is shim, "the hop must be the store() factory's product"
    got = ev.djev_scan_candidates(["doc/hit.md"])  # store=None: the default path itself
    assert sorted(got["union"]) == ["Qmd Index", "Shared By Both Arms", "lloyd"], (
        "a default path that raises into the guard reports candidates:0, which is the "
        "failure this node exists to catch")

    src = _arm_source(ev)
    assert "sqlite3" not in src, "the arm must not open its own connection"
    assert "kg_store" in src, "the only store this arm may hold is app.kg_store"
    assert "_s." not in src and "._s" not in src, (
        "the KGStore's `_query` is the seam; its connection attribute is not")


def test_the_graph_shim_hands_back_the_store_s_own_row_type(ev):
    """A stand-in is worth exactly what the real object refuses. `KGStore._query` is
    declared `-> list[sqlite3.Row]` (`app/kg_store.py:303`) and `sqlite3.Row` supports
    subscript by name or index but has NO `.get` — so a shim that hands back `dict`
    rows lets a `.get(column)` reader pass every node in this file and then die with
    `AttributeError: 'sqlite3.Row' object has no attribute 'get'` on the live store,
    which is the defect this round fixed by reading rows positionally. The shim's rows
    are asserted to be the real type, and the type's missing attribute is asserted too,
    so neither half of the pair can drift back on its own."""
    import sqlite3

    rows = _graph()._query(
        "SELECT source AS a, target AS b FROM edges WHERE source_doc = ?", ["doc/hit.md"])
    assert rows, "the fixture must return rows or this node proves nothing"
    assert all(isinstance(r, sqlite3.Row) for r in rows), (
        "the shim converted the rows: a dict-shaped fixture is what hid the real "
        "store's row type from the arm")
    assert not hasattr(sqlite3.Row, "get"), (
        "if Row ever grows a .get, the reader below stops being the falsifier")


def test_the_keywords_the_arm_passes_are_ask_s_own_and_its_ask_is_the_real_client(ev,
                                                                                  monkeypatch):
    """The injected fakes in this file are only as good as their signature, so the
    keywords at the one real call site are read out of the arm's OWN syntax tree and
    checked against `ask_sync`'s parameters, and the default ask — the one the CLI
    path uses, with no injection — is driven through a client that accepts nothing
    else. This is the node the previous round lacked: its call site passed
    `timeout_s`, `ask_sync` takes `timeout` (`djev.py:570-575`), the call raised
    TypeError into the arm's guard, and every query of the A/B would have recorded
    zero engine requests while the injected `**kwargs` fake read green."""
    import ast
    import inspect
    from app import djev

    tree = ast.parse(Path(ev.__file__).read_text(encoding="utf-8"))
    scan = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
                and n.name == "djev_scan_ask")
    call = next(n for n in ast.walk(scan) if isinstance(n, ast.Call)
                and getattr(n.func, "id", "") == "ask")
    passed = {k.arg for k in call.keywords}
    assert "timeout" in passed and "timeout_s" not in passed, passed
    assert passed <= set(inspect.signature(djev.ask_sync).parameters), (
        f"ask_sync takes {sorted(inspect.signature(djev.ask_sync).parameters)}, "
        f"the arm passes {sorted(passed)}")
    assert djev.RANK_MAX_N == 16, "the ask is decide-shaped; the rank pool is NOT widened"

    seen = {}

    def strict(state, questions, *, timeout=djev.DEFAULT_TIMEOUT_S, seam="", floor=None,
               samples=None, instructions=None, seed=None, reject=None):
        seen.update(timeout=timeout, seam=seam, floor=floor, n=len(questions))
        return None

    monkeypatch.setattr(djev, "ask_sync", strict)
    got = ev.djev_scan_ask("what indexes the vault?", _cands(2), cap=2)  # no injected ask
    assert seen == {"timeout": 15.0, "seam": "eval_djev_scan", "floor": None, "n": 2}, seen
    assert got["answered"] is False and got["requests"] == 1 and got["error"] is None, (
        "an unreachable engine is the record's `answered: false`, not the arm's error")


def test_the_scan_is_called_once_per_query_record_and_above_the_entry_guard(ev):
    """The CLI path has to see it. A block appended below `if __name__` would
    parse the flag and never run the scan, which would read as 'the arm found
    nothing' for every query of the A/B."""
    src = Path(ev.__file__).read_text(encoding="utf-8")
    assert src.index("def attach_djev_scan_arm") < src.index('if __name__ == "__main__":')
    assert src.count("attach_djev_scan_arm(rec, result") == 1, "one call site, in the loop"
    assert src.index("attach_djev_scan_arm(rec, result") < src.index("def main")


def test_the_cited_lines_of_this_file_are_still_where_the_docs_say(ev):
    """Three lines of `eval/run_eval.py` are cited by line number in durable
    documents and re-stamped by `tests/test_eval_corpus_guard.py`; this arm is
    allowed to grow only in one-line-for-one-line hunks above the last of them."""
    lines = Path(ev.__file__).read_text(encoding="utf-8").splitlines()
    assert "matches_production_defaults" in lines[2843], (
        "architecture/autonomy-jobs.md:1303 cites this line")
    assert "EVAL_BASELINES_DIR" in lines[3096] and "strftime" in lines[3096]
