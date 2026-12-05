"""The judged pair carries its own feature vector (#4876).

A verdict in `semantic-verdicts-pairs.jsonl` is the only label this system has
ever produced for entity pairs — one LLM call each, ~0.7 s median measured on
2026-09-15 — and until now nothing about *why* the pair was a candidate survived
next to it. The eight per-pair numbers lived only in the dated candidate log, and
`scripts/groundskeeper/retention-sweep.py` deletes those at
`MEMORY_GRAPH_MAX_AGE_DAYS` (30) while holding the verdict cache itself in
`MEMORY_GRAPH_HELD_NAMES`. Measured 2026-12-04 over the live store: the cache
spans `judged_at` 2026-09-30 → 2026-12-02 (157 rows Sept / 121 Oct / 363 Nov /
846 Dec) and the oldest surviving candidate log is 2026-11-04 — so every
September and October judgment was already unjoinable, and the 2026-12-03 eval
report said so as `unjoined: 40`.

So the vector is written at judge time, into the row the sweep already holds. The
reader is `scripts/memory/eval_merge_matcher.py` (`stored_feats`,
`labels.from_cache` / `from_log`), and the two sides are pinned against each other
here because the writer's filename has hyphens and cannot be loaded as a module by
the reader, or the other way round.

What this file does NOT re-assert: `:431`'s incumbent score line and
`DEFAULT_MIN_SCORE = 4.0` staying untouched, which
`tests/test_merge_matcher_eval.py::test_eval_leaves_the_live_selection_path_intact`
greps out of the pass source; and the reader-side behaviour of the join, which
`tests/test_merge_matcher_eval.py` covers over a fixture store.
"""
import ast
import contextlib
import io
import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
SCRIPT = ROOT / "scripts" / "memory" / "semantic-entity-resolution.py"
EVAL = ROOT / "scripts" / "memory" / "eval_merge_matcher.py"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


ser = _load(SCRIPT, "ser_feats_under_test")
emm = _load(EVAL, "emm_feats_under_test")

#: The clause: one serialised verdict row may not exceed this. The bound is a
#: ceiling on the store, not an expectation: the held cache measured 678,228 B over
#: 1,487 rows (456 B mean, 583 B max) when #4876 was filed, and the vector adds
#: 129 B to the mean. At 1,536 B a row the store would be ~2.3 MB at today's row
#: count, which is still under `VERDICT_CACHE_MAX_BYTES` — the point of the bound is
#: that nothing unbounded (a definition, a reason, a neighbour name list) ever
#: rides along inside `feats`.
ROW_MAX_BYTES = 1500

# A pair `select_candidates` really produces from this fixture, with numbers that
# are hand-checkable: the two names tokenize to {intel, config} each (`pipeline`
# and `agent` are name stopwords), so jaccard is 1.0 and the stem is shared; the
# neighbours overlap on {n1, n2, n3, n4}. score = 1.0*3.0 + 1.0 + min(4,10)*0.3.
ENTITIES = ["intel-pipeline-config", "intel-agent-pipeline-config",
            "qwen3-tts-voice", "qwen3-tts-voice cloning"]
NEIGHBORS = {
    "intel-pipeline-config": {"n1", "n2", "n3", "n4", "n5"},
    "intel-agent-pipeline-config": {"n1", "n2", "n3", "n4", "n6"},
}
FACTS = {"intel-pipeline-config": 7, "intel-agent-pipeline-config": 3}
EXPECTED = {"jaccard": 1.0, "shares_stem": True, "shared_neighbors": 4,
            "deg_a": 5, "deg_b": 6, "score": 5.2}


def _drive(tmp_path, monkeypatch, argv, facts=None, candidate_rows=None,
           written=None):
    """Run the real `main()` against tmp_path; return the records it appended.

    Same seam as `tests/test_semantic_entity_resolution.py::_drive_main`: store,
    facts tree and verdict cache are all replaced, no LLM is called, and nothing is
    written outside tmp_path. `candidate_rows`, when given, is the pool main judges
    (via `--from-candidates`) instead of the one it generates — that is how a row
    missing a feature is put in front of it.
    """
    monkeypatch.setattr(ser, "PIPELINE_ROOT", tmp_path)
    monkeypatch.setattr(ser, "CANDIDATE_LOG",
                        tmp_path / "semantic-entity-candidates-2099-01-01.jsonl")
    monkeypatch.setattr(ser, "JUDGMENT_LOG", tmp_path / "judgments.jsonl")
    monkeypatch.setattr(ser, "PROPOSAL_LOG",
                        tmp_path / "semantic-proposals-2099-01-01.jsonl")
    monkeypatch.setattr(ser, "PROPOSAL_CUMULATIVE",
                        tmp_path / "semantic-proposals-cumulative.jsonl")
    monkeypatch.setattr(ser, "PROPOSAL_LATEST",
                        tmp_path / "semantic-proposals-latest.jsonl")
    monkeypatch.setattr(ser, "list_entities", lambda: list(ENTITIES))
    monkeypatch.setattr(ser, "load_aliases", lambda: {})
    monkeypatch.setattr(ser, "load_graph", lambda: {"edges": []})
    monkeypatch.setattr(ser, "build_neighbors", lambda graph: dict(NEIGHBORS))
    monkeypatch.setattr(ser, "get_store", lambda: None, raising=False)
    monkeypatch.setattr(ser, "count_facts",
                        lambda entity: (facts or FACTS).get(entity, 0))
    monkeypatch.setattr(ser, "load_verdict_cache", lambda *a, **k: {})
    collected = written if written is not None else []
    monkeypatch.setattr(ser, "append_verdict", lambda rec, *a, **k: collected.append(rec))
    monkeypatch.setattr(ser, "_definition", lambda entity: f"def of {entity}")

    def fake_judge(pair, endpoint, model, timeout):
        return {"verdict": "same", "confidence": 0.93, "reason": "test fixture"}

    monkeypatch.setattr(ser, "judge_pair", fake_judge)
    if candidate_rows is not None:
        infile = tmp_path / "in.jsonl"
        with infile.open("w", encoding="utf-8") as fh:
            for row in candidate_rows:
                fh.write(json.dumps(row) + "\n")
        argv = ["--from-candidates", str(infile), *argv]
    monkeypatch.setattr(sys, "argv", ["semantic-entity-resolution.py", *argv])
    with contextlib.redirect_stdout(io.StringIO()):
        assert ser.main() == 0
    return collected


def test_the_eight_names_agree_between_writer_and_reader():
    """The two `PAIR_FEATURE_KEYS` tuples, read out of the two files by the parser.

    They cannot share the constant — neither script can load the other as a module
    (`test_eval_leaves_the_live_selection_path_intact` in the sibling file keeps the
    reader from doing so, and the hyphenated filename stops it the other way) — so
    this is the rename guard. Drift here is silent by construction: the reader would
    find no such key on a row and fall back to the log join forever, and the
    `from_cache: 0` that reports is the same value a store of pre-#4876 rows
    produces.
    """
    def const(path: Path, name: str) -> tuple:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name) and tgt.id == name:
                        return tuple(ast.literal_eval(node.value))
        raise AssertionError(f"{name!r} is no longer a module-level tuple in {path}")

    assert const(SCRIPT, "PAIR_FEATURE_KEYS") == const(EVAL, "PAIR_FEATURE_KEYS")
    assert ser.PAIR_FEATURE_KEYS == ("jaccard", "shares_stem", "shared_neighbors",
                                     "deg_a", "deg_b", "facts_a", "facts_b", "score")


def test_the_generator_still_emits_every_named_feature():
    """The writer-side half of the contract: the row `generate_candidates` builds —
    the same dict the judge is shown and the same dict `pair_feature_vector` reads —
    carries all eight keys, and selection passes them through untouched."""
    rows = ser.generate_candidates(list(ENTITIES), {}, dict(NEIGHBORS))
    assert rows, "the fixture pool produced no candidates at all"
    for cand in rows:
        missing = [k for k in ser.PAIR_FEATURE_KEYS if k not in cand]
        assert missing == [], f"{cand['a']} x {cand['b']} lacks {missing}"
    assert ser.pair_feature_vector(rows[0]) is not None
    chosen, _eligible, _left = ser.select_candidates(rows, 0.0, 50, {})
    assert chosen, "nothing survived selection, so this proved nothing"
    for cand in chosen:
        assert ser.pair_feature_vector(cand) is not None


def test_a_judged_row_carries_the_vector_the_judge_was_shown(tmp_path, monkeypatch):
    """Main ran over the fixture pool, judged one pair, and the row it appended
    holds the same eight numbers the judgment log holds flat — same run, same pair,
    two artifacts, read back off disk."""
    written = _drive(tmp_path, monkeypatch, [])
    (rec,) = written
    assert list(rec["feats"]) == list(ser.PAIR_FEATURE_KEYS), \
        "feats gained or lost a key; the reader refuses an incomplete vector"
    a, b = rec["a"], rec["b"]
    assert rec["feats"] == {
        "jaccard": EXPECTED["jaccard"],
        "shares_stem": EXPECTED["shares_stem"],
        "shared_neighbors": EXPECTED["shared_neighbors"],
        # Each degree sits on its own side of the pair, as do the fact counts:
        # a transposed vector would score a hub as a leaf and read plausible.
        "deg_a": ser.entity_degree(a, NEIGHBORS),
        "deg_b": ser.entity_degree(b, NEIGHBORS),
        "facts_a": FACTS[a], "facts_b": FACTS[b],
        # select_candidates stores `round(score, 3)`; the arithmetic is
        # 1.0*3.0 + 1.0 + min(4,10)*0.3, which is 5.2 only after that rounding.
        "score": pytest.approx(EXPECTED["score"]),
    }
    judged = [json.loads(ln) for ln in
              (tmp_path / "judgments.jsonl").read_text(encoding="utf-8").splitlines()]
    (row,) = judged
    assert row["a"] == a and row["b"] == b
    assert rec["feats"] == {k: row[k] for k in ser.PAIR_FEATURE_KEYS}
    # The reader accepts it, and says so with a vector rather than None.
    assert emm.stored_feats(rec) is not None


def test_the_vector_holds_numbers_only(tmp_path, monkeypatch):
    """No definition, no reason string, no neighbour name list: the row-size bound
    below is only safe while `feats` stays eight scalars. 129 B on the live store's
    widest candidate rows, against a 456 B mean row."""
    written = _drive(tmp_path, monkeypatch, [])
    (rec,) = written
    blob = json.dumps(rec["feats"], separators=(",", ":"))
    for key, val in rec["feats"].items():
        assert isinstance(val, (bool, int, float)), f"{key} serialised as {val!r}"
    # Every value unquoted: a string in the object means prose got in, and prose is
    # what would break the size bound above.
    assert blob.count('"') == 2 * len(ser.PAIR_FEATURE_KEYS), blob
    assert len(blob) < 200, f"the serialised vector is {len(blob)} B; 129 B measured live"


def test_one_serialised_verdict_row_stays_under_1_5_kb(tmp_path, monkeypatch):
    """Clause 3, on a row a run actually produced, and then on a projection at the
    store's observed worst case: 300-char reason (the prompt asks for <=30), 8-hex
    definition hashes, 16-char cache key, and a name pair at the 140 characters the
    widest live row carries — doubled here to 160 so the bound is not an
    accident of today's entity names."""
    written = _drive(tmp_path, monkeypatch, [])
    (rec,) = written
    assert len(json.dumps(rec)) <= ROW_MAX_BYTES
    widest = {**rec,
              "reason": "x" * 300,
              "def_a": "0123456789abcdef" * 2, "def_b": "0123456789abcdef" * 2,
              "a": "a" * 80, "b": "b" * 80,
              "judged_at": "2026-12-04T00:00:00.123456+00:00"}
    size = len(json.dumps(widest))
    assert size <= ROW_MAX_BYTES, f"a worst-case row serialises to {size} B"


def test_a_candidate_row_missing_a_feature_stores_no_partial_vector(tmp_path,
                                                                    monkeypatch):
    """Half a vector is worse than none: the reader's `stored_feats` would return
    None for it anyway, and storing `deg_b: 0` instead would score a hub as a leaf.
    A row that did not carry every key therefore gets no `feats` at all, and the
    dated-log join stays its source."""
    row = {"a": "Alpha Model", "b": "Alpha Model V2", "jaccard": 1.0,
           "shares_stem": True, "shared_neighbors": 12, "score": 7.0,
           "deg_a": 7, "facts_a": 1, "facts_b": 1}  # no deg_b
    assert ser.pair_feature_vector(row) is None
    written = _drive(tmp_path, monkeypatch, ["--min-score", "0"], candidate_rows=[row])
    assert [r["a"] + " x " + r["b"] for r in written] == ["Alpha Model x Alpha Model V2"]
    assert "feats" not in written[0]
    assert emm.stored_feats(written[0]) is None


def test_feats_survive_a_compaction_and_still_read_back(tmp_path, monkeypatch):
    """`compact_verdict_cache` rewrites the file keeping each surviving LINE AS
    WRITTEN, which is what lets the vector live there at all. A future edit that
    rebuilt rows through a field whitelist would strip exactly this key and
    re-create the decay #4876 exists to end, and every other test here would stay
    green because they assert the writer, not the survivor."""
    cache = tmp_path / "semantic-verdicts-pairs.jsonl"
    rows = []
    for i in range(5):
        rec = {"key": f"k{i}", "a": f"Entity {i}", "b": "Counterpart",
               "def_a": "aaaaaaaa", "def_b": "bbbbbbbb",
               "verdict": "same", "confidence": 0.9, "reason": f"fixture {i}",
               "judged_at": f"2026-12-0{i}T00:00:00+00:00",
               "feats": {"jaccard": round(0.1 * i, 3), "shares_stem": i % 2 == 0,
                         "shared_neighbors": i, "deg_a": 3 + i, "deg_b": 4,
                         "facts_a": 1, "facts_b": 2, "score": round(3.0 + 0.1 * i, 3)}}
        rows.append(rec)
    for rec in rows:
        ser.append_verdict(rec, path=cache)
    before = cache.read_text(encoding="utf-8").splitlines()
    stats = ser.compact_verdict_cache(cache)
    # Nothing superseded, so the documented no-op: no rewrite and no backup. This
    # half does NOT prove the vector survives a rewrite — the supersede below does.
    assert stats == {"kept": 5, "dropped": 0, "backup": None}, stats
    assert cache.read_text(encoding="utf-8").splitlines() == before
    for line, rec in zip(before, rows):
        assert json.loads(line)["feats"] == rec["feats"]
        assert emm.stored_feats(json.loads(line)) is not None
    # A superseded pair keeps the LAST row's text, vector and all.
    newer = {**rows[0], "verdict": "distinct",
             "feats": {**rows[0]["feats"], "jaccard": 0.66}}
    ser.append_verdict(newer, path=cache)
    stats = ser.compact_verdict_cache(cache)
    assert stats["dropped"] == 1 and stats["kept"] == 5, stats
    survivors = [json.loads(ln) for ln in
                 cache.read_text(encoding="utf-8").splitlines()]
    # Survivors keep their FILE order, and the superseding row is the later one, so
    # k0 lands last — last-write-wins on the content, first-position kept on the
    # rest.
    assert [r["key"] for r in survivors] == ["k1", "k2", "k3", "k4", "k0"]
    assert survivors[-1]["verdict"] == "distinct"
    assert survivors[-1]["feats"]["jaccard"] == 0.66
    assert ser.load_verdict_cache(cache)["k0"]["feats"] == newer["feats"]


def test_the_bound_keeps_the_store_at_its_projected_size(tmp_path, monkeypatch):
    """The bound read at store scale rather than per row, so the clause-3 ceiling is
    checked against the figure #4876 quotes (678 KB / 1,487 rows today) instead of
    against nothing. `base_mean` is `wc -c` / `wc -l` over the live cache on
    2026-12-04 — 676,741 B over 1,487 rows — and `add` is measured off the row this
    run just built. A ceiling large enough to make the projection meaningless is the
    failure this catches."""
    written = _drive(tmp_path, monkeypatch, [])
    base_mean, rows_today = 455.1, 1487
    add = len(json.dumps(written[0]["feats"], separators=(",", ":")))
    assert add <= 160, f"the vector alone is {add} B; 129 B measured live"
    projected = rows_today * (base_mean + add)
    assert projected < 1_000_000, \
        f"{rows_today} rows at {base_mean + add:.0f} B project {projected / 1000:.0f} KB"
    assert ROW_MAX_BYTES * rows_today < 4_000_000, \
        "every row at the ceiling would still be a multi-megabyte held file"
