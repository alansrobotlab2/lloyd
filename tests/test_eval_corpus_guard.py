"""eval/run_eval.py must say which corpus it scored, and refuse an empty one.

The blind spot this pins: with `RECALL_GRAPH_RERANK = False` the graph never
reorders documents, and the document leg queries the qmd daemon at an absolute
external URL. So a run against an entirely empty fact tree and an empty graph
store produces a well-formed record with `errors: 0` whose mrr_doc, ndcg10,
doc_hit_rate and every per-category mrr_doc are IDENTICAL to a real run. Only
entity_hit_rate, entity_recall_avg and fact_entity_recall_avg collapse — three
numbers nobody reads first. An empty corpus was therefore indistinguishable
from a healthy one in the headline metrics.

Everything here goes through subprocess rather than importing the module:
`app.paths` reads LLOYD_FACTS_ROOT / LLOYD_KG_DB at IMPORT time, so an
in-process test would have to win a race with the import, and the CLI contract
(exit code, message, flag) is the thing that actually protects the operator.

The interpreter is resolved, never assumed. `.venvs/` is gitignored
(.gitignore:3), so a `git worktree` — including the automod round worktree the
gate runs the suite in — has no venv of its own. The module-level skip that used
to key off `ROOT/.venvs` existing therefore removed every test in this file from
exactly the tree where a regression here would have been caught before it
landed, and the run still reported green (#498 clause 4). Use the tree's own venv
when it has one; otherwise the interpreter already running pytest, which
provably has the dependencies: the rest of this suite imports `agent_mcp` out of
this tree in-process. `SCRIPT`, `cwd` and the `LLOYD_*` env overrides still point
every subprocess at THIS tree, so only the interpreter is borrowed, never the
code under test.
"""
import contextlib
import json
import os
import re
import shutil
import statistics
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from app.paths import (ACCOUNT_HOME, LIVE_CHECKOUT, LLOYD_HOME,  # noqa: E402
                      production_data_root)

ROOT = Path(__file__).resolve().parent.parent
_VENV = ROOT / ".venvs" / "lloyd" / "bin" / "python"
PY = _VENV if _VENV.exists() else Path(sys.executable)
SCRIPT = ROOT / "eval" / "run_eval.py"
# run_eval.py writes its record under the data root the child inherits.
from app.paths import EVAL_BASELINES_DIR as BASELINES  # noqa: E402


def _queries_file(tmp_path: Path) -> Path:
    """One query, with both expectation lists populated.

    print_table formats entity_recall_avg / doc_recall_avg unconditionally, and
    `_score` returns None for an expectation list that is empty — so a query
    with no expectations would crash the summary for reasons unrelated to what
    is under test.
    """
    p = tmp_path / "queries.yaml"
    p.write_text(
        "queries:\n"
        "  - id: guard-probe\n"
        "    query: what is lloyd\n"
        "    category: single\n"
        "    expect_entities: [Lloyd]\n"
        "    expect_docs: [lloyd]\n"
    )
    return p


def _provision_store(db: Path, env: dict) -> None:
    """Create the store this run is about to score, through the named route.

    Since #1236 the reader `store()` refuses an absent database rather than
    letting sqlite invent one, so a run that means "score against this empty
    store" has to create it, the same way `_run` creates the empty facts root
    beside it. An existing file (the unreadable-store test below) is left
    exactly as it is. Subprocess for the reason in the module docstring: this
    file imports nothing out of the tree it tests.
    """
    subprocess.run(
        [str(PY), "-c",
         "import sys; from app.kg_store import KGStore; KGStore(sys.argv[1]).close()",
         str(db)],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=120,
        check=True,
    )


def _run(tmp_path: Path, *args: str,
         kg_db: Path | None = None,
         facts_root: Path | None = None,
         env_extra: dict | None = None) -> subprocess.CompletedProcess:
    """Run the eval against an empty facts root unless one is named.

    `facts_root` exists for the #1250 tests below, which need the readable fact
    tree and the store's index of it to DISAGREE — the index is what
    `corpus.facts` counts, and the read path is what produced the six zeroed
    arms. Same env either way.
    """
    facts = facts_root if facts_root is not None else tmp_path / "facts"
    facts.mkdir(exist_ok=True)
    db = kg_db if kg_db is not None else tmp_path / "kg.sqlite"
    env = dict(os.environ)
    env["LLOYD_FACTS_ROOT"] = str(facts)
    env["LLOYD_KG_DB"] = str(db)
    env["LLOYD_VOICE_ALERTS"] = "0"
    # `env_extra` exists for #1374: the document-corpus probe is pointed at a
    # health URL the test controls, so the assertions below are about what the
    # run RECORDED rather than about how busy the live index happens to be.
    env.update(env_extra or {})
    if not db.exists():
        _provision_store(db, env)
    return subprocess.run(
        [str(PY), str(SCRIPT), "--queries", str(_queries_file(tmp_path)), *args],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=300,
    )


def _cleanup(label: str) -> None:
    for f in BASELINES.glob(f"{label}-*.json"):
        f.unlink()


def test_empty_corpus_refuses_and_names_both_resolved_paths(tmp_path):
    """The refusal must name the tree it actually read.

    Both paths come from env overrides, so 'empty corpus' without them leaves
    the operator guessing which of two trees was scored — the whole failure is
    that the run read the wrong one."""
    proc = _run(tmp_path, "--label", "pytest-empty-corpus")
    out = proc.stdout + proc.stderr

    assert proc.returncode != 0, out
    assert str(tmp_path / "facts") in out, out
    assert str(tmp_path / "kg.sqlite") in out, out
    # It refused *before* scoring: no record was written, nothing was queried.
    assert not list(BASELINES.glob("pytest-empty-corpus-*.json"))
    assert "--allow-empty-corpus" in out


def test_allow_empty_corpus_completes_and_records_corpus_ok_false(tmp_path):
    """Measuring the no-graph baseline on purpose stays possible — that is how
    this blind spot was found — but the record says so."""
    label = "pytest-allow-empty"
    _cleanup(label)
    try:
        proc = _run(tmp_path, "--label", label, "--allow-empty-corpus")
        assert proc.returncode == 0, proc.stdout + proc.stderr

        written = list(BASELINES.glob(f"{label}-*.json"))
        assert len(written) == 1, written
        rec = json.loads(written[0].read_text())

        assert rec["corpus_ok"] is False
        assert rec["corpus"]["facts_root"] == str(tmp_path / "facts")
        assert rec["corpus"]["kg_db"] == str(tmp_path / "kg.sqlite")
        assert rec["corpus"]["entity_dirs"] == 0
        assert rec["corpus"]["entities"] == 0
        assert rec["corpus"]["edges_active"] == 0
        # Provenance reaches the terminal too, not only the JSON.
        assert "[info] corpus" in proc.stdout
    finally:
        _cleanup(label)


# ---------------------------------------------------------------------------
# The document half of the corpus (#1374)
#
# Everything above this line is about the fact half: an empty graph made a run
# indistinguishable from a healthy one. This section is about the OTHER input the
# headline numbers come from. `doc_hit`, `ndcg10` and `mrr_doc` are scored against
# the qmd daemon, which re-embeds continuously — 38 768 vectors at 14:11Z and
# 39 210 at 14:41Z on 2026-09-22, same process, up 54,860 s, no restart — and the
# artifact recorded none of it. So two nightlies could be compared as if the
# document corpus had held still when it had not. The keyword leg of the same
# score reads a checkout (`LLOYD_CODE_ROOT`), and that was never recorded either.
#
# A local HTTP server stands in for the daemon rather than a patched `urlopen`,
# because the thing under test is a run's answer about a service: a mock that
# replaces the client also removes the failure mode (no answer at all) that most
# of the nightly artifacts will eventually hit.
# ---------------------------------------------------------------------------

#: A daemon's `/health` body in the shape the live qmd answers with.
HEALTHY_HEALTH = {
    "status": "ok", "uptime": 57241,
    "rerank": {"ranked": 117, "fallbacks": 0},
    "vecIndex": {"vectors": 39_210, "fullBuilds": 1, "incrementalRefreshes": 243},
}


class _HealthHandler(BaseHTTPRequestHandler):
    """Answers GET /health with whatever body its server was handed."""

    def do_GET(self):
        body = json.dumps(self.server.body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        """Silence: a test fixture getting a request is not a log line."""


def _make_qmd_index(path: Path, *, rows: int = 7,
                    table: str = "content_vectors") -> Path:
    """Build a sqlite file shaped like qmd's index: a `content_vectors` table
    holding `rows` rows.

    A fixture that only *looks* like a database — a byte blob wearing a .sqlite
    suffix — makes the row-count probe return None forever. Then a renamed or
    missing table in production would be recorded as `unknown`, and every
    assertion written against the blob would still pass. The real qmd index has
    this table under this name; the recorder opens it `mode=ro`, exactly as it
    opens the live file while qmd's watcher is writing it.
    """
    import sqlite3

    con = sqlite3.connect(str(path))
    try:
        con.execute(f"create table {table} (id integer primary key, hash text)")
        con.executemany(f"insert into {table} (hash) values (?)",
                        [(f"row-{i}",) for i in range(rows)])
        con.commit()
    finally:
        con.close()
    return path


@contextlib.contextmanager
def _health_server(body: dict):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _HealthHandler)
    srv.body = body
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}/health"
    finally:
        srv.shutdown()
        srv.server_close()


@contextlib.contextmanager
def _closed_health_port():
    """A health URL on a port nothing is listening on.

    Bound then released, so the address is real and the connection is refused —
    what a stopped or restarting daemon looks like from the eval's side.
    """
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    yield f"http://127.0.0.1:{port}/health"


def _provision_healthy_corpus(tmp_path: Path) -> tuple[Path, Path]:
    """A populated fact tree AND a store that indexes it — and it stays populated.

    `test_a_zero_vector_count_...` needs the two halves of `corpus_ok` to be
    separable: the fact side has to be genuinely non-zero so that a false flag can
    only have come from the document side. `_provision_fact_tree` below is the same
    fixture emptied on purpose, which is the wrong world for that test.
    """
    facts = tmp_path / "healthy-facts"
    (facts / "lloyd").mkdir(parents=True)
    (facts / "lloyd" / "Lloyd-state.md").write_text(
        "---\n"
        "entity: Lloyd\n"
        "facts:\n"
        "- fact: Lloyd is the agent that runs this box\n"
        "  confidence: 0.9\n"
        "  provenance: STATED\n"
        "  created_at: '2026-09-01T00:00:00'\n"
        "---\n"
        "\n"
        "# Lloyd\n",
        encoding="utf-8")
    db = tmp_path / "kg-healthy.sqlite"
    env = dict(os.environ)
    env["LLOYD_FACTS_ROOT"] = str(facts)
    env["LLOYD_KG_DB"] = str(db)
    _provision_store(db, env)
    subprocess.run(
        [str(PY), "-c",
         "import sys, pathlib\n"
         "from app.kg_store import KGStore\n"
         "s = KGStore(sys.argv[1])\n"
         "s.entities.register('Lloyd', kind='system')\n"
         "s.edges.add({'source': 'Lloyd', 'target': 'Mission Control',"
         " 'type': 'documents', 'origin': 'test'})\n"
         "s.facts_idx.reindex(root=pathlib.Path(sys.argv[2]))\n"
         "st = s.stats()\n"
         "assert st['facts'] == 1 and st['edges_active'] == 1, st\n"
         "assert st['entities'] >= 1, st\n"
         "s.close()\n",
         str(db), str(facts)],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=180,
        check=True)
    return facts, db


def test_a_completed_run_records_the_document_it_scored(tmp_path):
    """Clause 1: the artifact names the corpus the document leg actually searched.

    Three things had no home in the artifact before this: how many vectors the
    daemon held, which index answered, and which checkout the keyword leg grepped.
    Each is asserted with a value only the probe could have produced — a vector
    count from the fixture daemon's own body, and a code root the child was told
    about through the same env var `agent_mcp/vault.py` reads, so the recorder
    cannot be quietly reading a different tree than the scorer did.
    """
    label = "pytest-doc-corpus"
    _cleanup(label)
    facts, db = _provision_healthy_corpus(tmp_path)
    # A REAL sqlite index carrying a `content_vectors` table, not a byte blob with
    # a .sqlite suffix — see `_make_qmd_index`. Seven rows, asserted below.
    index = _make_qmd_index(tmp_path / "evalpin-snapshot.sqlite", rows=7)
    pinned_code_root = tmp_path / "armed-tree"
    with _health_server(HEALTHY_HEALTH) as url:
        proc = _run(tmp_path, "--label", label, kg_db=db, facts_root=facts,
                    env_extra={"LLOYD_QMD_HEALTH_URL": url,
                               "LLOYD_QMD_INDEX": str(index),
                               "LLOYD_CODE_ROOT": str(pinned_code_root)})
        assert proc.returncode == 0, proc.stdout + proc.stderr
        written = list(BASELINES.glob(f"{label}-*.json"))
        assert len(written) == 1, written
        rec = json.loads(written[0].read_text())

    doc = rec["corpus"]["doc"]
    assert doc["vectors"] == HEALTHY_HEALTH["vecIndex"]["vectors"], doc
    assert doc["health_url"] == url, doc
    # The index by three identities, because the path alone does not prove the
    # file did not change underneath the run: `index_mtime` does, and
    # `content_vectors` is the file's own count beside the daemon's — the pair is
    # what distinguishes "the corpus grew and was re-embedded" from "the file grew
    # and the daemon has not read it yet".
    assert doc["index_path"] == str(index), doc
    assert doc["index_size_bytes"] == index.stat().st_size, doc
    assert doc["index_mtime"], "the index has to be identifiable by more than its path"
    assert doc["index_reason"] is None, doc
    # The file's OWN row count, recorded beside the daemon's: the pair is what
    # tells "the corpus grew and was re-embedded" from "the file grew and the
    # daemon has not read it yet". Seven is what the fixture was built with, so
    # this asserts through a read-only sqlite open of a real database — the seam
    # production crosses against a file its watcher is writing.
    assert doc["content_vectors"] == 7, doc
    assert Path(doc["code_root"]) == pinned_code_root, doc
    # Identity, not liveness — the third contract in `app/doc_corpus.py`. `uptime`,
    # the rerank leg's counters and the vecIndex's fullBuilds/incrementalRefreshes
    # all count the daemon PROCESS: a restart over an index that did not move resets
    # incrementalRefreshes to 0 and takes fullBuilds to 1 while `vectors` stands
    # still. `eval/ci_backtest.py:125` canonicalises this whole block to decide
    # whether a pair gets a PAIRED test, so shipping any of them would cost the
    # instrument its power on exactly the same-day pairs #1374 is about.
    assert "uptime" not in doc and "uptime_s" not in doc, doc
    assert not [k for k in doc if k.startswith("rerank_")], doc
    assert "full_builds" not in doc and "incremental_refreshes" not in doc, doc
    assert rec["corpus_ok"] is True
    # Stdout too: the line is where an operator reading a nightly log sees the
    # corpus, and a fact-only line is what let this go unnoticed for a month.
    assert f"vectors={HEALTHY_HEALTH['vecIndex']['vectors']}" in proc.stdout, proc.stdout


def test_a_zero_vector_count_empties_the_corpus_even_with_a_healthy_graph(tmp_path):
    """Clause 2: the document half can empty the corpus on its own.

    The fixture's fact side is provably populated (the assertions below), so a
    false `corpus_ok` here has exactly one possible source — the daemon that
    answered 0 vectors. That is the case the fact-only guard could never see: an
    index that was wiped or rebuilt-empty scores every document query as a miss
    and reported, until now, `corpus_ok: true`.
    """
    empty = {**HEALTHY_HEALTH, "vecIndex": {**HEALTHY_HEALTH["vecIndex"],
                                           "vectors": 0}}
    label = "pytest-zero-vectors"
    _cleanup(label)
    facts, db = _provision_healthy_corpus(tmp_path)
    with _health_server(empty) as url:
        proc = _run(tmp_path, "--label", label, kg_db=db, facts_root=facts,
                    env_extra={"LLOYD_QMD_HEALTH_URL": url})
        out = proc.stdout + proc.stderr
        assert proc.returncode != 0, out
        assert "empty corpus" in out, out
        # The refusal names the half that emptied, with the address and the index
        # it looked at: the fact half of this world is intact, so a message that
        # only said "empty corpus" would send the operator to the wrong store.
        assert "doc corpus = vectors=0" in out, out
        assert url in out, out
        assert "empty-document-corpus baseline" in out, out
        # Refused before scoring: an empty index would produce a run of all-miss
        # document scores, which is the indistinguishable-from-real artifact this
        # file exists to prevent.
        assert not list(BASELINES.glob(f"{label}-*.json")), out

        # The flag means "measure the empty corpus deliberately" and now governs
        # the document half as it has always governed the fact half.
        proc = _run(tmp_path, "--label", label, "--allow-empty-corpus",
                    kg_db=db, facts_root=facts,
                    env_extra={"LLOYD_QMD_HEALTH_URL": url})
        assert proc.returncode == 0, proc.stdout + proc.stderr
        written = list(BASELINES.glob(f"{label}-*.json"))
        assert len(written) == 1, written
        rec = json.loads(written[0].read_text())

    # The fact half is populated in this world: one indexed fact, one active edge,
    # and the two entities that edge joins. Every term `corpus_ok` used to consult
    # is non-zero here, so the false flag below has one possible cause.
    assert rec["corpus"]["facts"] == 1, rec["corpus"]
    assert rec["corpus"]["edges_active"] == 1, rec["corpus"]
    assert rec["corpus"]["entities"] >= 1, rec["corpus"]
    assert rec["corpus"]["doc"]["vectors"] == 0
    assert rec["corpus_ok"] is False, (
        "an empty document corpus is an empty corpus: every doc_hit, ndcg10 and "
        "mrr_doc in the artifact would be a miss scored against nothing")


def test_an_unanswerable_probe_records_null_and_still_scores(tmp_path):
    """Clause 3 at the writer's end: no answer is recorded as null, never as 0.

    The daemon being down is not an empty corpus — it is an unanswered question —
    and the two must not land in the same place in the artifact. `0` here would
    make a stopped daemon look like a wiped index (and, three days later, would
    make the pair `doc_vectors +0` and read as a still corpus on both sides).
    """
    label = "pytest-doc-unanswerable"
    _cleanup(label)
    facts, db = _provision_healthy_corpus(tmp_path)
    with _closed_health_port() as url:
        proc = _run(tmp_path, "--label", label, kg_db=db, facts_root=facts,
                    env_extra={"LLOYD_QMD_HEALTH_URL": url})
        assert proc.returncode == 0, proc.stdout + proc.stderr
        written = list(BASELINES.glob(f"{label}-*.json"))
        assert len(written) == 1, "an unanswerable probe must not stop the run"
        rec = json.loads(written[0].read_text())

    assert rec["corpus"]["doc"] is None, rec["corpus"]
    assert rec["corpus_ok"] is True, (
        "an unmeasured document corpus is unknown, not empty: the fact half still "
        "stands and the run still scored something")
    assert "vectors=unknown" in proc.stdout, proc.stdout
    assert "vectors=0" not in proc.stdout, proc.stdout


def test_the_document_block_is_the_identity_ci_backtest_pairs_on(tmp_path):
    """The process boundary #1374 does not name: this block is also a fingerprint.

    `eval/ci_backtest.py:125` canonicalises the WHOLE `corpus` dict and runs a PAIRED
    test only when two artifacts' fingerprints match; anything else falls back to an
    independent test with far less power. So the block has a second consumer with a
    demand the trend audit never made of it: equal fingerprints for an unchanged
    corpus, different ones when the vectors moved. The +442 drift this item measured
    on 2026-09-22 was invisible to that consumer as well.

    All three artifacts are REAL `run_eval` runs against the fixture daemon — two on
    one health answer, one on an answer 442 vectors higher. A `paired` assertion
    proves nothing if the artifacts it compares were assembled by this test instead
    of by the writer under test.
    """
    sys.path.insert(0, str(ROOT))
    import eval.ci_backtest as ci_backtest

    facts, db = _provision_healthy_corpus(tmp_path)
    index = _make_qmd_index(tmp_path / "index.sqlite", rows=7)
    # ONE daemon for all three runs, its body mutated in place between them. The
    # block records the `health_url` it reached as part of the corpus's identity, and
    # a fresh fixture server per run hands each run a different ephemeral port — the
    # fingerprint would then move while the corpus stood still, which is the same
    # defect as shipping `uptime` and is precisely what the equality assertion below
    # exists to catch. One daemon, one port, three answers.
    daemon_body = json.loads(json.dumps(HEALTHY_HEALTH))

    def _artifact(url: str, label: str) -> Path:
        _cleanup(label)
        proc = _run(tmp_path, "--label", label, kg_db=db, facts_root=facts,
                    env_extra={"LLOYD_QMD_HEALTH_URL": url,
                               "LLOYD_QMD_INDEX": str(index)})
        assert proc.returncode == 0, proc.stdout + proc.stderr
        written = list(BASELINES.glob(f"{label}-*.json"))
        assert len(written) == 1, written
        return written[0]

    with _health_server(daemon_body) as url:
        paths = [_artifact(url, "pytest-bt-a"), _artifact(url, "pytest-bt-b")]
        daemon_body["vecIndex"] = dict(
            HEALTHY_HEALTH["vecIndex"],
            vectors=HEALTHY_HEALTH["vecIndex"]["vectors"] + 442)
        paths.append(_artifact(url, "pytest-bt-c"))
    try:
        a, b, c = (ci_backtest.Run(pth) for pth in paths)
        assert a.corpus is not None and a.records, a.path
        # The pair has to be joinable on query ids, or `paired` below is the default
        # answer `corpus_state` falls to rather than one it earned.
        assert set(a.records) == set(b.records), "the artifacts join on ids"
        assert a.corpus == b.corpus, (
            "two runs on an unchanged corpus must produce the same fingerprint. This "
            "is the assertion that breaks if anyone re-adds a per-process counter "
            "like `uptime` or `incrementalRefreshes` to `collect`: these runs are "
            "seconds apart, so any elapsed-time or process-lifetime field would "
            "differ while the corpus did not, and the backtest would quietly stop "
            "pairing nightlies.")
        assert ci_backtest.corpus_state(a, b) == "paired"
        # +442 vectors is the drift measured between 14:11Z and 14:41Z on
        # 2026-09-22 inside one daemon process that never restarted. The backtest
        # could not see it; now it refuses the pair instead of scoring it as change.
        assert ci_backtest.corpus_state(a, c) == "unpaired-corpus", (
            "a daemon that re-embedded 442 vectors is a different corpus")
    finally:
        for pth in paths:
            pth.unlink(missing_ok=True)


def test_the_health_url_follows_the_recall_to_the_pin_port(monkeypatch):
    """The probe must describe the daemon the RECALL used, not a port named here.

    Every subprocess test above reaches the probe through `LLOYD_QMD_HEALTH_URL`, so
    none of them exercises the derivation at all: the branch that survives a
    `PinnedCorpus` — whose daemon answers on :8182 while the live one answers on
    :8181 — would never be seen. If the two ever disagreed, one artifact would carry
    two corpora's provenance and look entirely healthy, which is the failure #1374 is
    filed under rather than one it fixes.
    """
    from app import doc_corpus

    monkeypatch.delenv(doc_corpus.HEALTH_URL_ENV, raising=False)
    assert doc_corpus.health_url_for("http://localhost:8181/query") == \
        "http://localhost:8181/health"
    assert doc_corpus.health_url_for("http://localhost:8182/query") == \
        "http://localhost:8182/health", "the PIN port, not the live one"
    # An explicit override still wins, and an unusable URL falls back to the live
    # daemon rather than raising inside a run that is about to score 87 queries.
    monkeypatch.setenv(doc_corpus.HEALTH_URL_ENV, "http://127.0.0.1:9/health")
    assert doc_corpus.health_url_for("http://localhost:8181/query") == \
        "http://127.0.0.1:9/health"
    monkeypatch.delenv(doc_corpus.HEALTH_URL_ENV, raising=False)
    # An empty URL yields an empty answer, not a raise and not a guessed port: the
    # run records `doc: null` and the audit prints `unknown`, rather than dying over
    # a provenance field or describing a daemon it never queried.
    assert doc_corpus.health_url_for("") == ""
    assert doc_corpus.collect(query_url="") is None


def test_a_pinned_run_never_inherits_the_live_index_path(monkeypatch, tmp_path):
    """Under an overlay, the DEFAULT index file belongs to a different daemon.

    `PinnedCorpus.env_for` names the snapshot through `LLOYD_QMD_INDEX`; when that
    did not happen, recording `~/.cache/qmd/index.sqlite` would put the live index's
    path, mtime and row count on an artifact whose every doc number came from a
    frozen copy — a provenance field that reads as precise and is wrong. So the
    answer is null plus a reason, and the reason is a sentence a reader of the
    artifact can act on.
    """
    from app import doc_corpus

    named = tmp_path / "evalpin.sqlite"
    named.write_bytes(b"x" * 64)
    monkeypatch.setenv(doc_corpus.INDEX_PATH_ENV, str(named))
    monkeypatch.setenv(doc_corpus.CONFIG_OVERLAY_ENV, str(tmp_path / "o.yaml"))
    assert doc_corpus.index_identity()["index_path"] == str(named), \
        "an explicitly named pin is used, overlay or not"

    monkeypatch.delenv(doc_corpus.INDEX_PATH_ENV)
    ident = doc_corpus.index_identity()
    assert ident["index_path"] is None, ident
    assert doc_corpus.PIN_UNNAMED_REASON in ident["index_reason"]
    assert ident["content_vectors"] is None and ident["index_size_bytes"] is None

    monkeypatch.delenv(doc_corpus.CONFIG_OVERLAY_ENV)
    assert doc_corpus.index_identity()["index_path"] == str(doc_corpus.LIVE_INDEX), \
        "with no overlay the live default is correct, and is still used"


def test_a_missing_content_vectors_table_records_unknown_not_zero(tmp_path):
    """The row count is a probe, and a probe with no table is *unknown*.

    Recording 0 here would sit beside a live daemon's `vectors: 39575` in the same
    artifact and read as "the file has nothing in it", which is a stronger and
    falsler claim than "I could not count".
    """
    from app import doc_corpus

    index = _make_qmd_index(tmp_path / "no-table.sqlite", rows=3, table="other_stuff")
    ident = doc_corpus.index_identity(index)
    assert ident["content_vectors"] is None, ident
    assert ident["index_path"] == str(index), "the file is still identifiable"


def _production_knobs() -> dict:
    """Production's four retrieval defaults, read the way the eval reads them:
    from `agent_mcp.vault`, in a process of its own. This file is subprocess-only
    because `app.paths` reads LLOYD_FACTS_ROOT / LLOYD_KG_DB at import time, and
    restating the values here is the drift this round exists to remove."""
    code = (
        "import json;"
        "from agent_mcp import vault;"
        "print(json.dumps({'graph_rerank': vault.RECALL_GRAPH_RERANK,"
        " 'rerank_alpha': vault.RECALL_RERANK_ALPHA,"
        " 'graph_top_k': vault.RECALL_GRAPH_TOP_K,"
        " 'graph_hops': vault.RECALL_GRAPH_HOPS}))"
    )
    proc = subprocess.run([str(PY), "-c", code], cwd=str(ROOT),
                          capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_a_default_run_records_production_config(tmp_path):
    """The nightly CLI path is what the trend compares on, and #498 changed only
    how run_eval()'s defaults are DERIVED — so a default invocation must still
    record production's config for all four knobs.

    --allow-empty-corpus is here solely so the run completes without depending on
    the live fact tree; every knob asserted is still the default.

    `matches_production_defaults` is asserted True because a default run matches
    production on every knob the flag compares. Graph expansion is the exception
    and is no longer hidden inside that flag: production defaults it False, the
    eval runs it on, and #1000 moved the disagreement into its own
    `expand_graph_matches_production` field."""
    label = "pytest-default-config"
    _cleanup(label)
    try:
        proc = _run(tmp_path, "--label", label, "--allow-empty-corpus")
        assert proc.returncode == 0, proc.stdout + proc.stderr
        written = list(BASELINES.glob(f"{label}-*.json"))
        assert len(written) == 1, written
        rec = json.loads(written[0].read_text())

        for knob, value in _production_knobs().items():
            assert knob in rec, knob
            assert rec[knob] == value, (knob, rec[knob], value)
        assert rec["matches_production_defaults"] is True
        # The graph leg runs expanded by the eval's own choice, not production's.
        # Since #1000 the artifact says so beside the value rather than claiming
        # parity: RECALL_EXPAND_GRAPH is False, so this run matches production on
        # the six compared knobs and explicitly does not on this one.
        assert rec["expand_graph"] is True
        assert rec["expand_graph_matches_production"] is False
    finally:
        _cleanup(label)


def test_unreadable_store_is_its_own_failure_and_ignores_the_flag(tmp_path):
    """`StoreUnavailable` is 'I could not read it', not 'it is empty'.

    Collapsing the two would let --allow-empty-corpus — a flag that means the
    second — silently excuse the first, which is the exact substitution
    kg_store.StoreUnavailable exists to prevent."""
    bad = tmp_path / "not-a-database.sqlite"
    bad.write_bytes(b"this is not a sqlite file, not even close\n" * 64)

    for extra in ([], ["--allow-empty-corpus"]):
        proc = _run(tmp_path, "--label", "pytest-bad-store", *extra, kg_db=bad)
        out = proc.stdout + proc.stderr
        assert proc.returncode != 0, out
        assert "unreadable" in out.lower(), out
        assert str(bad) in out, out
        assert not list(BASELINES.glob("pytest-bad-store-*.json"))


CORPUS_KEYS = {"facts_root", "kg_db", "entity_dirs", "edges_total",
               "edges_active", "aliases", "entities", "facts"}


def _assert_corpus_shape(rec: dict) -> None:
    """The one assertion pair this file's shape test exists for, shared by both
    of its arms so the fallback arm cannot be a weaker test than the historical
    one."""
    assert CORPUS_KEYS <= set(rec["corpus"]), sorted(CORPUS_KEYS - set(rec["corpus"]))
    assert isinstance(rec["corpus_ok"], bool)


def test_a_healthy_run_record_carries_its_corpus(tmp_path):
    """Guards the *shape* of a run record: a reader that trusts `corpus` needs
    the keys to be there, and every baseline written before commit 60f7139 (the
    commit that added this file) has no `corpus` key at all — so anything reading
    that directory must read defensively.

    Arm 1 (the live checkout): assert on the newest historical record that has a
    `corpus` block, which costs no eval run.

    Arm 2 (a fresh tree): `eval/baselines/` is gitignored (.gitignore:92), so in
    a round worktree the directory does not exist and there is no history to
    read. There the same `_assert_corpus_shape` runs against a record this test
    writes itself, via the same empty-corpus CLI path the test above uses. A
    skip is not an alternative: skipping in a worktree is exactly how #498
    clause 4's blind spot worked — the suite stayed green in the one tree where
    the gate would have acted on a failure."""
    recs = sorted(BASELINES.glob("*.json"), key=lambda p: p.stat().st_mtime,
                  reverse=True)
    for path in recs:
        try:
            rec = json.loads(path.read_text())
        except Exception:
            continue
        if not isinstance(rec, dict) or "corpus" not in rec:
            continue
        _assert_corpus_shape(rec)
        return

    label = "pytest-shape-fallback"
    _cleanup(label)
    try:
        proc = _run(tmp_path, "--label", label, "--allow-empty-corpus")
        assert proc.returncode == 0, proc.stdout + proc.stderr
        written = list(BASELINES.glob(f"{label}-*.json"))
        assert len(written) == 1, written
        _assert_corpus_shape(json.loads(written[0].read_text()))
    finally:
        _cleanup(label)


def _latency_budgets() -> dict:
    """The two ceilings, read from the owning module in a process of its own.

    Restating the numbers here is the drift this file's `_production_knobs`
    already exists to avoid, and the owning module is in `workers/`, not in the
    eval script — which is exactly the seam #1129 joined."""
    code = (
        "import json;"
        "from workers.sources import automod_regression as R;"
        "print(json.dumps({'budgets': R.LATENCY_BUDGET_MS,"
        " 'nightly': R.CONTEXT_NIGHTLY, 'field': R.OVER_BUDGET_FIELD}))"
    )
    proc = subprocess.run([str(PY), "-c", code], cwd=str(ROOT),
                          capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_the_nightly_artifact_and_stdout_carry_the_latency_verdict(tmp_path):
    """The nightly runner is `latency_ms_avg`'s consumer, across a process seam.

    #1129's premise is that the field was written into 20 nightly artifacts and
    read by nobody, which is how #504's 708 ms -> 4,230 ms step landed with every
    rung green. A constant in `workers/` does not close that; the process that
    produces the number has to write the verdict next to it. So this drives the
    real CLI (subprocess, because `app.paths` reads LLOYD_FACTS_ROOT/LLOYD_KG_DB
    at import time) and asserts BOTH surfaces a reader has: the `latency_budget`
    block in the artifact, naming the nightly context and the ceiling the owning
    module holds, and the printed line, naming the same ceiling and the same flag.

    `--allow-empty-corpus` is here only so the run completes without the live fact
    tree; the latency is whatever the run actually took, and `over` is asserted
    against the budget rather than hardcoded — either answer is a pass here. What
    must be impossible is a nightly record with an average and no verdict.
    """
    known = _latency_budgets()
    budget = known["budgets"][known["nightly"]]
    label = "pytest-latency-verdict"
    _cleanup(label)
    try:
        proc = _run(tmp_path, "--label", label, "--allow-empty-corpus")
        assert proc.returncode == 0, proc.stdout + proc.stderr
        written = list(BASELINES.glob(f"{label}-*.json"))
        assert len(written) == 1, written
        rec = json.loads(written[0].read_text())

        verdict = rec["latency_budget"]
        avg = rec["summary"]["overall"]["latency_ms_avg"]
        assert verdict["context"] == known["nightly"]
        assert verdict["budget_ms"] == budget, (
            f"the artifact names a {verdict['budget_ms']} ms ceiling; the owning "
            f"module holds {budget}")
        assert verdict["latency_ms_avg"] == avg, (
            "the verdict was computed on a different average than the one the "
            "record reports")
        assert verdict["over"] is (avg > budget), (
            "the flag does not match its own two numbers — the ceiling is strict, "
            "so an average exactly ON it is inside budget, and `>=` here would "
            "fail the runner for a number the owning module calls compliant")

        line = [ln for ln in proc.stdout.splitlines() if "budget" in ln.lower()]
        assert line, f"nothing about the budget was printed:\n{proc.stdout}"
        printed = " ".join(line)
        assert f"{budget:,.0f} ms" in printed, printed
        assert ("OVER BUDGET" if verdict["over"] else "inside budget") in printed, printed
        assert f"{avg:,.0f} ms" in printed, printed
    finally:
        _cleanup(label)


# ---------------------------------------------------------------------------
# The fact leg (#1250)
# ---------------------------------------------------------------------------

def _provision_fact_tree(tmp_path: Path) -> tuple[Path, Path]:
    """A real fact tree AND a store that indexes it — then the tree is emptied.

    Returns (facts_root, kg_db) with the index holding one fact and the readable
    tree holding none, which is the exact disagreement that hid the six zeroed
    arms of 2026-09-18: `corpus.facts` is the store's index count and stays
    non-zero, while the read path the eval exercises returns nothing. Built
    through the named routes (`KGStore`, `facts_idx.reindex`) rather than by
    hand-writing sqlite, so the index is what a real rebuild would have written.

    The file shape is the one `agent_mcp/retrieval.py` parses: YAML frontmatter
    with a `facts:` list, under `<facts_root>/<entity-slug>/<Entity>-<category>.md`.
    """
    facts = tmp_path / "fact-tree"
    (facts / "lloyd").mkdir(parents=True, exist_ok=True)
    (facts / "lloyd" / "Lloyd-state.md").write_text(
        "---\n"
        "entity: Lloyd\n"
        "facts:\n"
        "- fact: Lloyd is the agent that runs this box\n"
        "  confidence: 0.9\n"
        "  provenance: STATED\n"
        "  created_at: '2026-09-01T00:00:00'\n"
        "---\n"
        "\n"
        "# Lloyd\n",
        encoding="utf-8")
    db = tmp_path / "kg-indexed.sqlite"
    env = dict(os.environ)
    env["LLOYD_FACTS_ROOT"] = str(facts)
    env["LLOYD_KG_DB"] = str(db)
    _provision_store(db, env)
    subprocess.run(
        [str(PY), "-c",
         "import sys, pathlib\n"
         "from app.kg_store import KGStore\n"
         "s = KGStore(sys.argv[1])\n"
         "s.entities.register('Lloyd', kind='system')\n"
         "s.edges.add({'source': 'Lloyd', 'target': 'Mission Control',"
         " 'type': 'documents', 'origin': 'test'})\n"
         "s.facts_idx.reindex(root=pathlib.Path(sys.argv[2]))\n"
         "assert s.stats()['facts'] == 1, s.stats()\n"
         "s.close()\n",
         str(db), str(facts)],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=180, check=True)
    # The index now claims a fact the readable tree no longer holds. Same shape
    # as the gate arm: the corpus is populated, the read path is not.
    shutil.rmtree(facts / "lloyd")
    (facts / "lloyd").mkdir()
    return facts, db


def test_a_zeroed_fact_leg_is_recorded_as_unscoreable_not_as_zero(tmp_path):
    """Every fact leg empty while the store indexes facts = no measurement (#1250).

    Six `automod-check` arms on 2026-09-18 recorded `fact_entity_recall_avg:
    0.0` — a number, non-null, scored — with per-query `n_facts: 0`,
    `error: null` on all 20 queries, `errors: 0` and `corpus_ok: true`, against
    a corpus naming 315,462 facts. `corpus_ok` could not catch that because it is
    `bool(corpus["edges_active"]) and bool(corpus["entities"])`: the graph half
    only. And the paired check's `evaluate()` has no zero-guard, so the 0.0
    became a regression and a rollback reason for a commit that touched nothing
    in the fact path. This drives the real CLI over a world where the index and
    the read path disagree, and asserts the artifact cannot be mistaken for a
    measurement: null metric, `corpus_ok: false`, and the resolved facts root
    printed — the line that lets a reader see WHICH root read nothing.
    """
    label = "pytest-zeroed-fact-leg"
    _cleanup(label)
    facts, db = _provision_fact_tree(tmp_path)
    try:
        proc = _run(tmp_path, "--label", label, kg_db=db, facts_root=facts)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        written = list(BASELINES.glob(f"{label}-*.json"))
        assert len(written) == 1, "the run wrote no artifact"
        rec = json.loads(written[0].read_text())

        assert rec["corpus"]["facts"] > 0, (
            "the world this test needs is a NON-EMPTY fact index beside an "
            "unreadable fact tree; a zero here means the fixture did not index")
        assert rec["summary"]["overall"]["fact_entity_recall_avg"] is None, (
            "a fact leg that read nothing was recorded as a scored number — "
            "the exact defect: 'did not measure' and 'measured zero' read alike")
        assert rec["corpus_ok"] is False, (
            "an arm that scored nothing must not report a corpus it could read; "
            "this is the flag the paired check refuses on")
        assert rec["fact_leg"]["empty"] is True
        assert rec["fact_leg"]["n_facts_total"] == 0
        assert rec["fact_leg"]["facts_in_corpus"] == rec["corpus"]["facts"]

        per_query = [r["result_summary"] for r in rec["records"]]
        assert all(q["n_facts"] == 0 for q in per_query), per_query
        # The two new per-query fields exist on a leg that read nothing, so a
        # reader can tell "0 read" from "0 matched" from the artifact alone.
        assert all("n_fact_reads_failed" in q and "fact_read_first_error" in q
                   for q in per_query), per_query

        assert "facts_root =" in proc.stderr, (
            f"the refusal must name the root it read:\n{proc.stderr}")
        assert str(facts) in proc.stderr, (
            f"the printed facts root is not the one this run was given:\n{proc.stderr}")
        # The refusal adds a verdict, it does not remove anything: a reader who
        # already depends on the `corpus` block and the `corpus_ok` flag still
        # finds both, which is what this file's shape helper checks.
        _assert_corpus_shape(rec)
    finally:
        _cleanup(label)


def test_one_query_with_a_legitimate_zero_fact_leg_keeps_its_number(tmp_path):
    """A per-query zero is a real score; only an all-zero leg is not (#1250).

    The healthy arm's per-query fact counts are nineteen 10s and one 1 — zero
    queries at 0 — so a guard keyed per-query would null a legitimate result.
    This world has two queries: one whose entity has facts, one whose entity
    directory exists but holds no fact files (an entity-resolution miss, a real
    0.0 for that query). The run must keep its numeric average — 1.0 and 0.0
    over two queries — with `corpus_ok` true and the empty query NAMED in
    `empty_fact_queries` rather than the leg declared unscorable.
    """
    label = "pytest-partial-fact-leg"
    _cleanup(label)
    facts = tmp_path / "fact-tree-partial"
    (facts / "lloyd").mkdir(parents=True, exist_ok=True)
    (facts / "lloyd" / "Lloyd-state.md").write_text(
        "---\nentity: Lloyd\nfacts:\n"
        "- fact: Lloyd is the agent that runs this box\n  confidence: 0.9\n"
        "  provenance: STATED\n  created_at: '2026-09-01T00:00:00'\n---\n\n# Lloyd\n",
        encoding="utf-8")
    (facts / "Zzzghost").mkdir()  # seedable entity, genuinely no facts: a real 0
    db = tmp_path / "kg-partial.sqlite"
    env = dict(os.environ)
    env.update({"LLOYD_FACTS_ROOT": str(facts), "LLOYD_KG_DB": str(db)})
    _provision_store(db, env)
    subprocess.run(
        [str(PY), "-c",
         "import sys, pathlib\n"
         "from app.kg_store import KGStore\n"
         "s = KGStore(sys.argv[1])\n"
         "s.entities.register('Lloyd', kind='system')\n"
         "s.entities.register('Zzzghost', kind='system')\n"
         "s.edges.add({'source': 'Lloyd', 'target': 'Mission Control',"
         " 'type': 'documents', 'origin': 'test'})\n"
         "s.facts_idx.reindex(root=pathlib.Path(sys.argv[2]))\n"
         "assert s.stats()['facts'] == 1, s.stats()\n"
         "s.close()\n",
         str(db), str(facts)],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=180, check=True)
    queries = tmp_path / "queries-mixed.yaml"
    queries.write_text(
        "queries:\n"
        "  - id: has-facts\n"
        "    query: what is lloyd\n"
        "    category: single\n"
        "    expect_entities: [Lloyd]\n"
        "    expect_docs: [lloyd]\n"
        "  - id: no-facts\n"
        "    query: what is zzzghost\n"
        "    category: single\n"
        "    expect_entities: [Zzzghost]\n"
        "    expect_docs: [lloyd]\n"
    )
    try:
        proc = _run(tmp_path, "--queries", str(queries), "--label", label,
                    kg_db=db, facts_root=facts)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        written = list(BASELINES.glob(f"{label}-*.json"))
        assert len(written) == 1, "the run wrote no artifact"
        rec = json.loads(written[0].read_text())

        per_query = {r["id"]: r for r in rec["records"]}
        assert {r["result_summary"]["n_facts"] > 0 for r in rec["records"]} == {True, False}, (
            "this test needs one query with facts and one without; the world "
            f"produced {[(k, v['result_summary']['n_facts']) for k, v in per_query.items()]}")
        scored = [r["scoring"]["fact_entity_recall"] for r in rec["records"]
                  if r["scoring"]["fact_entity_recall"] is not None]
        expected = sum(scored) / len(scored)
        assert rec["summary"]["overall"]["fact_entity_recall_avg"] == pytest.approx(expected), (
            "a run where SOME queries returned facts had its real number taken "
            "away — the guard must be total-across-queries, not per-query")
        assert rec["corpus_ok"] is True, (
            "a partial fact leg is a score, and `corpus_ok: false` would refuse "
            "a legitimately imperfect run")
        assert rec["fact_leg"]["empty"] is False
        assert rec["fact_leg"]["n_facts_total"] > 0
        assert "no-facts" in rec["fact_leg"]["empty_fact_queries"], rec["fact_leg"]
        assert rec["fact_leg"]["n_fact_reads_failed_total"] == 0, (
            "an entity that simply has no fact files is not a failed read; "
            "counting it would make every healthy arm look broken")
        assert "fact leg read NOTHING" not in proc.stderr, proc.stderr
    finally:
        _cleanup(label)


# ── #878: the ENTITY leg of the corpus is satisfiable ─────────────────────────
#
# `entity_hit` is containment: `eval/run_eval.py:_score` scores an expectation by
# `exp in got` over the entities the run actually returned, and every entity name
# a run can return exists in the entity store. So an `expect_entities` entry that
# NO entity name contains can never be true — no retrieval improvement can score
# it, and the query silently lowers `entity_hit_rate` and `entity_recall_avg`,
# which then gets read as a seed-identification defect. It did: #513's
# `Backlog Item #363` — a real vault PATH that is not a real ENTITY NAME — was 1/8
# of the measured defect behind #400, was "retargeted" on 2026-08-06 without
# landing, and by 2026-09-16 was armed in TWO queries (`backlog-363`,
# `tgs-rag-state`).
#
# The doc leg has had a satisfiability guard since #399/#504, and it covers ONE
# query (`test_the_retargeted_eval_query_is_satisfiable`, in
# `tests/test_automod_hardening.py`). Nothing guarded the entity leg for ANY
# query, which is exactly why the entity-side instance slipped through a guard
# written for the doc side. So the check below is a loop over every query, and no
# query id appears in it — naming one query is the hole this closes.
#
# Unlike the rest of this file, these tests read the store IN PROCESS. The
# subprocess rule above exists because `app.paths` reads LLOYD_FACTS_ROOT /
# LLOYD_KG_DB at import time and the CLI contract is what protects an operator;
# here the thing under test is a corpus-vs-store invariant with no CLI, and the
# store must be read through `app.kg_store` — the module that owns the one
# connection, because six programs rewriting the same JSON is what produced the
# 2026-08-22 wipe. So: `app.kg_store` only, never a sqlite handle.

import inspect  # noqa: E402

import yaml  # noqa: E402

from tests._live_data import (KG_ENTITY_FLOOR, require_live_data,
                              require_live_entity_volume)

CORPUS = ROOT / "eval" / "vault_recall_queries.yaml"
# `_pipeline/` is gitignored (.gitignore:25), so a git worktree — including the
# automod round the gate runs this suite in — has no `kg.sqlite` at all. The
# fallback is `app/uptake.py:lloyd_root`'s rule for the same fact: measure the
# live tree, because the transcripts and the store live there and the worktree's
# absence of them is not a measurement of anything. Without it this file's entity
# guard would refuse in every worktree, which is a red suite that tells you
# nothing about the corpus.
LIVE_KG_DB = production_data_root() / "_pipeline" / "vault-derived" / "kg.sqlite"


def _entity_store_names(getter=None, *, allow_live_fallback: bool = True) -> tuple[list[str], str]:
    """Every entity name in the store the eval scores against, plus where it came from.

    Every open is `app.kg_store`'s — `KGStore(path)` for a path this function
    resolved, `store()` for the refusal — so a store that will not open surfaces as
    `StoreUnavailable` rather than as an empty list. That distinction is the whole
    of clause 5: "this expectation is unreachable" and "I could not look" must not
    arrive at the same place. A test passes its own getter — one that raises, or
    one holding zero rows — to pin either side of it, and a named getter NEVER
    falls back, or the test would read the real graph behind its own fake and pass
    for the wrong reason.

    The fallback opens `KGStore(path)` rather than `configure(path)`: the latter
    repoints the process-wide default, and a test must not swap the knowledge
    graph out from under the rest of the suite. What it must not do, in either
    branch, is open the file itself — `kg.sqlite` has one opener, and the six that
    used to share it produced the 2026-08-22 wipe.
    """
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    import app.kg_store as ks

    from app.paths import VAULT_KG_DB

    if getter is not None:
        st = getter()
        return list(st.entities.all()), str(getattr(st, "path", "?"))

    # No getter: read the store THIS TREE'S eval resolves against, and nothing
    # else. Going through `store()` directly would be wrong here for a reason worth
    # naming: the rest of this file provisions throwaway stores with
    # `kg_store.configure(...)`, which repoints the process-wide default, so by the
    # time this runs the "default" store may be some closed tmp_path database from
    # another test. The path is resolved from `app.paths` — which honours
    # LLOYD_KG_DB — and opened through `KGStore`, one connection, closed here.
    # `is_file()` before opening is `kg_store._require_database`'s own rule:
    # `KGStore` CREATES an absent file, and a created-empty store is the false
    # clean bill, so an absent path is never opened, it is refused below.
    if allow_live_fallback:
        for path in (Path(VAULT_KG_DB), LIVE_KG_DB):
            if path.is_file():
                st = ks.KGStore(path)
                try:
                    names = list(st.entities.all())
                    where = str(st.path)
                finally:
                    st.close()
                # Present-but-stub is a third case that neither `require_live_data`
                # (which asks only whether the file is there) nor the zero-row
                # refusal below can see, and it is the one that blocks a promotion:
                # a 30-entity stub of unrelated rows makes 96 of this corpus's 100
                # `expect_entities` entries look unreachable, so the failure reads
                # as a corpus defect when it is a measurement of the store. The
                # helper owns the number; zero rows deliberately falls through to
                # the refusal below, and a caller that passed its own getter never
                # reaches this line, so no synthetic store can ever be skipped.
                require_live_entity_volume(names, path)
                return names, where

        # Neither route holds a store. The refusal below is still the right answer
        # for a caller that switched the fallback OFF — that caller is asserting the
        # refusal happens — but for the live route it became permanent on
        # 2026-09-22: kg.sqlite went with the tree and no copy exists on the box
        # (`find ~ -name kg.sqlite` returns nothing), so this reproduced red at base
        # in every round. The skip keeps the distinction clause 5 is about: an
        # unavailable store still does not become an unsatisfiable corpus, it just
        # says so by name instead of by blocking every promotion.
        require_live_data(LIVE_KG_DB, "the knowledge-graph store the eval scores "
                          f"against (also looked at {Path(VAULT_KG_DB)})", kind="file")

    # Nothing readable on either path (or a caller switched the fallback off):
    # the sanctioned reader produces the refusal, and it names the path it looked
    # for. Deciding "absent" here instead would be the very substitution clause 5
    # forbids — an unavailable store must not become an unsatisfiable corpus.
    st = ks.store()
    return list(st.entities.all()), str(st.path)


def _named_store(names):
    """A synthetic store holding exactly `names`, for a guard that must not read the graph.

    A guard that supplies its own corpus (`tmp_path`) has to supply its own store too.
    Before #1394 the ones below did not, so their verdict depended on how many rows
    the machine's live store happened to hold — and once a 30-row stub appeared, the
    non-vacuity probes were reading that stub and could not tell a working checker
    from a broken one. Passing a getter also puts them on the route where the live
    volume floor does not apply, which is the point: a probe that must fail can never
    be skipped out of existence by a stub on disk.
    """
    class _Entities:
        @staticmethod
        def all():
            return list(names)

    class _Store:
        path = Path("synthetic-kg.sqlite")
        entities = _Entities()

    return _Store


def _entity_satisfiability_report(corpus: Path = CORPUS, getter=None, *,
                                  allow_live_fallback: bool = True) -> dict:
    """Which expectations no entity name CONTAINS — the scorer's own rule.

    Containment, not equality: `_score` matches a normalized expectation as a
    substring of a normalized returned name, so `TGS-RAG Implementation` is
    reachable through the row `#363 TGS-RAG Implementation` even though no entity
    is named exactly that. A guard written as an equality lookup would alarm on
    satisfiable expectations and force a needless corpus edit — and the retargets
    it demanded would be substitutions of an easier target, which the 2026-08-06
    audit rule at the top of the corpus file forbids.

    Returns the report rather than asserting, so a caller can assert on the shape
    (`entity_names`, `expectations`) as well as the verdict: a 0-hit loop over a
    corpus that was never read is indistinguishable from a clean corpus unless the
    denominator is printed beside it.
    """
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from eval.run_eval import _norm  # the scorer's own normalization, not a copy

    names, where = _entity_store_names(getter, allow_live_fallback=allow_live_fallback)
    specs = yaml.safe_load(Path(corpus).read_text())["queries"]
    expectations = [(str(s["id"]), str(e))
                    for s in specs for e in (s.get("expect_entities") or [])]
    if not names:
        raise AssertionError(
            f"the entity store at {where} returned 0 entity rows while the corpus at "
            f"{corpus} carries {len(expectations)} expectations. Reporting every "
            "expectation absent from a store with no rows is not a verdict — it is "
            "the same false finding an unreadable store would produce, and #878 "
            "exists to remove that class.")
    normed = [_norm(n) for n in names]
    dead = [{"query": qid, "expect": exp} for qid, exp in expectations
            if not any(_norm(exp) in n for n in normed)]
    return {"store": where, "corpus": str(corpus), "queries": len(specs),
            "entity_names": len(names), "expectations": len(expectations), "dead": dead}


def _assert_entity_expectations_satisfiable(report: dict) -> None:
    """Name the query AND the expectation, or the failure is not actionable."""
    dead = report["dead"]
    assert not dead, (
        f"{len(dead)} of {report['expectations']} `expect_entities` entries across "
        f"{report['queries']} queries of {report['corpus']} are contained in no "
        f"entity name in {report['store']} ({report['entity_names']} rows), so the "
        "scorer can never report them as matched: they lower `entity_hit_rate` and "
        "`entity_recall_avg` no matter how retrieval improves, and the movement "
        "reads as a retrieval regression. Re-point each at a name the store "
        "resolves, or delete it if it is factually wrong — never at an easier "
        "target. Offenders: "
        + "; ".join(f"{d['query']} -> {d['expect']!r}" for d in dead))


def test_every_expect_entities_name_is_contained_in_a_store_entity_name():
    """#878: the corpus is checked against the store for its ENTITY leg, entirely.

    The failure this pins is the one that already happened twice: an expectation
    naming an entity that does not exist is armed forever, is scored as a
    retrieval failure, and the number is read as a seed-identification defect.
    `entity_recall` is halved as well as `entity_hit` lost — `backlog-363` sat at
    0.5 with `entities_matched: ["task #363"]` while reporting a pass.
    """
    report = _entity_satisfiability_report()
    assert report["queries"] >= 20, report          # the loop read the whole corpus
    assert report["expectations"] >= 40, report     # not one query, not one expectation
    _assert_entity_expectations_satisfiable(report)


def test_the_guard_loops_the_whole_corpus_and_names_no_query_id():
    """A guard naming one query id is the hole #878 exists to close.

    `test_the_retargeted_eval_query_is_satisfiable` is the doc-side precedent and
    it is a single-query assertion: the entity-side variant of the same defect
    (#513, then #878's second armed query) walked straight past it. So this pins
    the shape — every expectation examined, no corpus query id written into the
    checker's source — not just the current verdict.
    """
    report = _entity_satisfiability_report(getter=_named_store(["Knowledge Graph"]))
    specs = yaml.safe_load(CORPUS.read_text())["queries"]
    per_query = {str(s["id"]): len(s.get("expect_entities") or []) for s in specs}
    assert report["expectations"] == sum(per_query.values()), (
        "the guard examined a different number of expectations than the corpus "
        f"holds: {report['expectations']} vs {sum(per_query.values())}")

    src = inspect.getsource(_entity_satisfiability_report) + inspect.getsource(
        _assert_entity_expectations_satisfiable) + inspect.getsource(_entity_store_names)
    named = [qid for qid in per_query if qid in src]
    assert not named, f"the checker names corpus query id(s) {named}; it must loop"


def test_the_guard_fails_on_a_synthetic_query_no_entity_can_satisfy(tmp_path):
    """Non-vacuity: the checker actually fails, and says which query and which name.

    The expectation is the real historical offender, and the query id is a slug
    that exists nowhere in the corpus — so a pass here can only mean the checker
    is not looking.
    """
    corpus = tmp_path / "dead-expectation.yaml"
    corpus.write_text(
        "queries:\n"
        "  - id: unsatisfiable-probe\n"
        "    query: tell me about the thing that is not in the graph\n"
        "    category: single\n"
        "    expect_entities: [\"Backlog Item #363\"]\n"
        "    expect_docs: [lloyd]\n"
    )
    report = _entity_satisfiability_report(
        corpus, getter=_named_store(["Knowledge Graph", "Lloyd Backlog System"]))
    assert report["expectations"] == 1, report
    with pytest.raises(AssertionError) as exc:
        _assert_entity_expectations_satisfiable(report)
    msg = str(exc.value)
    assert "unsatisfiable-probe" in msg, msg
    assert "Backlog Item #363" in msg, msg


def test_a_containment_reachable_expectation_is_not_reported_unsatisfiable(tmp_path):
    """The guard is containment, or it alarms on expectations retrieval can meet.

    #513 was filed to delete a whole class of these, and a guard on strict names would
    re-file it every night against names that are not defects.

    Synthetic, with one reachable-only-by-containment gold and one reachable by no
    route, in the same report. The shipped corpus used to supply the first case
    (`TGS-RAG Implementation`, contained in the row `#363 TGS-RAG Implementation`) and
    the test read its target out of that corpus, which meant the assertion could not
    go red: once #1260 re-pointed the gold to a real row the target was simply not
    there and the test returned early. Here the assertion always runs, and one report
    proves both directions — containment is admitted, an unreachable name is still
    caught.
    """
    corpus = tmp_path / "containment.yaml"
    corpus.write_text(
        "queries:\n"
        "  - id: containment-probe\n"
        "    query: tell me about the backlog\n"
        "    category: single\n"
        '    expect_entities: ["Lloyd Backlog"]\n'
        "    expect_docs: [lloyd]\n"
        "  - id: unreachable-probe\n"
        "    query: tell me about the thing that is not in the graph\n"
        "    category: single\n"
        '    expect_entities: ["Backlog Item #363"]\n'
        "    expect_docs: [lloyd]\n"
    )

    class ContainmentOnlyStore:
        """One entity whose NAME CONTAINS the gold, and nothing else.

        `Lloyd Backlog` is neither an entity row nor an alias surface, so only the
        scorer's own containment rule reaches it — `run_eval._score` tests the
        expectation as a substring of a returned name, and `Lloyd Backlog System` is
        such a name.
        """
        class _A:
            @staticmethod
            def lookup(name):
                return None
        class _E:
            @staticmethod
            def all():
                return ["Lloyd Backlog System", "Knowledge Graph"]
        aliases = _A()
        entities = _E()
        version = 1

    report = _entity_satisfiability_report(corpus, getter=lambda: ContainmentOnlyStore)
    assert report["expectations"] == 2, report
    # A list of dicts: the report is JSON-shaped so it can travel into a run record.
    assert report["dead"] == [{"query": "unreachable-probe",
                               "expect": "Backlog Item #363"}], report
    with pytest.raises(AssertionError) as exc:
        _assert_entity_expectations_satisfiable(report)
    msg = str(exc.value)
    assert "unreachable-probe -> 'Backlog Item #363'" in msg, msg
    assert "containment-probe" not in msg, (
        f"the guard flagged a containment-reachable expectation, which is the "
        f"#513 false-positive class: {msg}")

def test_an_unreadable_store_raises_rather_than_reporting_every_name_absent(monkeypatch):
    """Clause: a store that will not open must not read as an unsatisfiable corpus.

    The failure this removes is the one a naive guard would add: an empty entity
    list makes every expectation in the corpus look dead at once, a far bigger and
    far less true alarm than the names it exists to catch. Same shape as
    `test_unreadable_store_is_its_own_failure_and_ignores_the_flag` above, one
    level down: `StoreUnavailable` means "I could not read it".

    Three spellings of the sanctioned route are exercised, and the third is the one
    the shipped corpus test uses: the DEFAULT route with the worktree fallback still
    switched ON. Patching `store` alone could not prove that route, because the
    fallback opens `KGStore(path)` — so both names in `app.kg_store` are patched,
    which is exactly the pair the checker is allowed to touch. A guard that quietly
    re-opened the live graph behind a refusing store — reaching for a path instead of
    admitting it could not read one — fails here rather than passing and reporting a
    verdict it cannot justify.
    """
    import app.kg_store as ks

    def refusing(*_args, **_kwargs):
        raise ks.StoreUnavailable("no database at /nowhere/kg.sqlite")

    monkeypatch.setattr(ks, "store", refusing)
    monkeypatch.delenv("LLOYD_KG_DB", raising=False)

    with pytest.raises(ks.StoreUnavailable):
        _entity_satisfiability_report(getter=ks.store)
    with pytest.raises(ks.StoreUnavailable):
        _entity_satisfiability_report(allow_live_fallback=False)

    monkeypatch.setattr(ks, "KGStore", refusing)
    with pytest.raises(ks.StoreUnavailable):
        _entity_satisfiability_report()          # shipped default: no escape hatch

    # The route is `app.kg_store`, never a handle of its own: no sqlite import,
    # no `.conn`, no `execute(` anywhere in the checker, and the default really is
    # `ks.store()` rather than some second opener.
    src = (inspect.getsource(_entity_store_names)
           + inspect.getsource(_entity_satisfiability_report))
    assert "sqlite3" not in src, src
    assert ".conn" not in src and ".execute(" not in src, src
    assert "ks.store()" in src, src


def test_the_default_route_is_the_live_store_the_eval_scores_against():
    """The guard reads a real store with real rows, or it guards nothing.

    A checker whose default silently resolved to an empty or synthetic store would
    report 0 expectations dead and look exactly like a healthy corpus — the
    denominator assertions in the corpus test are here for that reason, and this
    one names the store it read so the figure is attributable.
    """
    names, where = _entity_store_names()
    assert len(names) > 1000, f"{where} returned {len(names)} entity names"
    assert "kg.sqlite" in where, where
    assert yaml.safe_load(CORPUS.read_text())["queries"], CORPUS


def test_a_store_that_opens_with_no_entity_rows_is_refused_as_a_verdict(monkeypatch):
    """Zero rows is a different fact from zero matches, and must not become one.

    `KGStore(path)` CREATES an absent database, which is how a worktree run once
    reported `duplicate_rows: 0` about a store that was not there
    (`app/uptake.py:1413-1418`). An empty `entities` table would otherwise arrive
    as "every expectation is unsatisfiable" — 43 findings, all of them about the
    reader — so the refusal is on the row count as well as on the open.
    """
    class EmptyStore:
        path = Path("empty-kg.sqlite")

        class entities:  # noqa: N801 - mirrors the store's attribute spelling
            @staticmethod
            def all():
                return []

    with pytest.raises(AssertionError) as exc:
        _entity_satisfiability_report(getter=EmptyStore)
    assert "0 entity rows" in str(exc.value), exc.value
    assert "not a verdict" in str(exc.value), exc.value


class _RowStore:
    """A stand-in `KGStore` opened at `path`, holding exactly `n_rows` entity rows.

    #1394 needs to exercise the LIVE route at a chosen row count — the count is the
    thing that decides skip versus verdict — and the only live store on the box is the
    30-row stub left by the 2026-09-22 loss. So the sanctioned opener is patched, which
    is the same pair `test_an_unreadable_store_raises_rather_than_reporting_every_name_absent`
    patches: `app.kg_store` stays the one module that opens the file.
    """

    opened: list = []

    def __init__(self, path, n_rows=30, prefix="Leftover Stub Entity"):
        self.path = Path(path)
        self._n = n_rows
        self._prefix = prefix
        _RowStore.opened.append(str(path))

    class _E:
        def __init__(self, owner):
            self._owner = owner

        def all(self):
            return [f"{self._owner._prefix} {i:05d}" for i in range(self._owner._n)]

    @property
    def entities(self):
        return _RowStore._E(self)

    def close(self):
        return None


def _patch_live_store(monkeypatch, n_rows, prefix="Leftover Stub Entity"):
    """Point the sanctioned opener at a store of `n_rows` rows; `store()` still refuses."""
    import app.kg_store as ks

    def refusing(*_a, **_k):
        raise ks.StoreUnavailable("the process-wide default is not this test's store")

    monkeypatch.setattr(ks, "store", refusing)
    monkeypatch.setattr(ks, "KGStore",
                        lambda path: _RowStore(path, n_rows, prefix))
    _RowStore.opened = []


def test_a_below_floor_live_store_skips_naming_floor_count_and_path(monkeypatch):
    """Clause 1: a present store below the floor is a named skip, not a red node.

    The failure this removes is the one that blocked every promotion on 2026-09-23: a
    30-entity / 0-edge stub sat at the live path, `require_live_data` saw a file and
    said nothing, and the guard reported 96 of 100 corpus expectations as unreachable
    — a statement about the store, reproduced red at base in four consecutive rounds.
    The skip has to carry all three numbers a reader needs (floor, observed rows, the
    path it opened) or it is indistinguishable from the guard having not looked.
    """
    _patch_live_store(monkeypatch, 30)

    with pytest.raises(pytest.skip.Exception) as exc:
        _entity_satisfiability_report()
    reason = str(exc.value)
    assert "holds 30 entity rows" in reason, reason
    assert f"the {KG_ENTITY_FLOOR}-entity floor" in reason, reason
    assert _RowStore.opened, "the guard never opened a store, so the path in its " \
        "skip reason could not have come from the route that read it"
    assert _RowStore.opened[0] in reason, f"{_RowStore.opened[0]!r} missing from {reason}"


def test_a_below_floor_store_reached_through_a_getter_is_a_verdict_not_a_skip(monkeypatch):
    """Clause 3's other half: the floor lives on the live route only.

    A caller that names its own store is asserting something about a store it built.
    If the machine's stub could skip that call, the probe would be reading the graph
    behind its own fake and passing for the wrong reason — the rule the getter branch
    of `_entity_store_names` already states for refusals, extended to skips.
    """
    _patch_live_store(monkeypatch, 30)

    try:
        report = _entity_satisfiability_report(getter=_named_store(["Knowledge Graph"]))
    except pytest.skip.Exception as exc:
        pytest.fail(f"a one-row getter store was skipped by the live volume floor, "
                    f"which means the guard read the machine's graph behind its own "
                    f"fake: {exc}")
    assert report["entity_names"] == 1, report
    # And it is a verdict, not a shrug: one row against the shipped corpus leaves most
    # expectations unreachable, the containment rule still reaches the rest, and the
    # failure names BOTH halves of an offender — its corpus query id and the expectation
    # text. The offender is read out of the report instead of written here: `9b028e9`
    # re-pointed 22 gold names against the rebuilt graph and dropped 5, so a hard-coded
    # `query -> 'name'` pair in this assert would go red on the next re-extraction for a
    # reason that has nothing to do with this clause. What must not move is that the
    # message renders the pair the report holds, with the denominator beside it.
    assert report["dead"], report
    assert len(report["dead"]) < report["expectations"], (
        f"with one row named `Knowledge Graph`, containment should still reach "
        f"several expectations; every one was reported dead instead: {report}")
    offender = report["dead"][0]
    with pytest.raises(AssertionError) as exc:
        _assert_entity_expectations_satisfiable(report)
    msg = str(exc.value)
    assert f"{offender['query']} -> {offender['expect']!r}" in msg, (
        f"the failure did not name both halves of the offender it reported "
        f"({offender}): {msg}")
    assert f"{len(report['dead'])} of {report['expectations']}" in msg, msg


def test_a_live_store_at_the_floor_reports_a_verdict_and_does_not_skip(monkeypatch):
    """The floor is a floor, not an off-switch: at the floor the guard answers.

    Without this pair the skip could be widened to "always skip" and every node in
    this file would still be green, which is the failure #878 was filed against.
    """
    _patch_live_store(monkeypatch, KG_ENTITY_FLOOR)

    try:
        report = _entity_satisfiability_report()
    except pytest.skip.Exception as exc:
        pytest.fail(f"a store holding exactly the {KG_ENTITY_FLOOR}-entity floor "
                    f"skipped instead of answering: {exc}")
    assert report["entity_names"] == KG_ENTITY_FLOOR, report
    # The stub names are not in the corpus, so the verdict here is a failing one —
    # a floor-passing store must still be able to lose.
    assert report["dead"], report
    with pytest.raises(AssertionError) as exc:
        _assert_entity_expectations_satisfiable(report)
    assert "expect_entities" in str(exc.value), exc.value


def test_both_kg_guards_route_through_the_one_floor_helper():
    """Clause 4: one floor, defined once, called by both guard files.

    Source-shape in this file's existing `inspect.getsource` style, because the thing
    to pin is that the two guards cannot disagree: a second literal anywhere in either
    guard is a floor someone can change in one place, which is how a guard silently
    becomes an always-skip.
    """
    import tests._live_data as live_data

    assert live_data.KG_ENTITY_FLOOR == KG_ENTITY_FLOOR == 1000, live_data.KG_ENTITY_FLOOR

    helper = inspect.getsource(live_data.require_live_entity_volume)
    assert "KG_ENTITY_FLOOR" in helper, helper
    assert "pytest.skip" in helper, helper
    assert "0 < count < KG_ENTITY_FLOOR" in helper, (
        f"the helper must skip only ABOVE zero rows — an empty store is a failing "
        f"verdict, not a skip: {helper}")

    guard_a = inspect.getsource(_entity_store_names)
    assert "require_live_entity_volume(" in guard_a, guard_a
    assert "KG_ENTITY_FLOOR" not in guard_a and "1000" not in guard_a, (
        f"the corpus guard re-states the floor instead of calling the helper: {guard_a}")

    import tests.test_retrieval_seed_anchoring as seed_anchoring

    guard_b = inspect.getsource(seed_anchoring._run_against_the_live_corpus)
    assert "require_live_entity_volume(" in guard_b, guard_b
    assert "KG_ENTITY_FLOOR" not in guard_b and "1000" not in guard_b, (
        f"the seed-anchoring runner re-states the floor instead of calling the "
        f"helper: {guard_b}")


# ── #1319: the DOCUMENT leg gets the same guard the entity leg has ───────────
#
# `expect_docs` is scored per label — `doc_recall` is hits-over-labels
# (`eval/run_eval.py:267`) and `ndcg10` takes the label list as its ideal set
# (`:250`) — so a label that matches no vault path is not a neutral miss: it is
# a permanent subtraction from every run's measured ceiling, attributed to
# retrieval. Before this guard existed, 13 of the 50 labels in the 20-query
# corpus were code paths (`agent_mcp/vault.py`, `app/harness/loop.py`,
# `classifier-v4`) that the doc scorer could never satisfy, capping
# `doc_recall_avg` at 37/50 = 0.74 while the measured value read 0.593 — and
# nothing in the suite could see it, because the entity leg's guard below reads
# the ENTITY store and never a document path.
#
# Same rule as the scorer, deliberately re-implemented rather than imported:
# `_norm(label) in _norm(path)` with `-` folded to `_`, from
# `eval/run_eval.py:158` (`_norm`) and `:210`/`:213` (both sides normalised,
# substring test). Importing run_eval here would make the guard read the tree
# it guards, which is the discipline the module docstring keeps this file to;
# the three lines below are the whole rule and the comments name the lines to
# check it against.

def _doc_norm(s: str) -> str:
    """Mirror of `eval/run_eval.py::_norm` — lowercase, `-` and `_` equivalent."""
    return str(s or "").lower().replace("-", "_")


# #1354: labels whose answer is a doc in the LLOYD CHECKOUT, not the vault.
# `{label prefix: checkout-relative directory}`. The prefix is the name of the qmd
# collection that would index that directory, so it is exactly the path the
# scorer would see (`vault_recall` returns `<collection>/<rel>`). A label carrying
# it is resolved against the checkout ONLY: the vault holds stale copies of these
# docs (`projects/lloyd/architecture/qmd.md`, `architecture/*.md`), and a label
# satisfied by one of those would pass this guard while pointing the metric at the
# wrong document. The hyphen keeps the scorer anchored the same way —
# `lloyd_architecture/` normalised is contained in no vault path — which
# `test_a_checkout_label_is_not_satisfied_by_a_stale_vault_copy` pins.
CHECKOUT_LABEL_ROOTS = {"lloyd-architecture/": "architecture"}


#: Passed as `collections` by a caller with no collection list to check against —
#: the holdout corpus today. Distinct from `[]`, which would be an assertion that
#: NO collection is deployed, and distinct from `None`, which means the list could
#: not be read (#696's three-way shape again).
NO_COLLECTION_LIST = object()


#: qmd's own `store_collections.pattern` default, the column default in
#: `qmd/src/store.ts:1301`. A collection that declares no pattern is indexed with
#: THIS and not with `*.md`: narrowing the fallback is what would make every nested
#: gold label read unsearchable, the direction #1599's own first draft got wrong
#: (12 of 86 called unreturnable where 5 are). #4575 clause 4.
GUARD_QMD_DEFAULT_GLOB = "**/*.md"

#: A glob character the translation below does not implement — a character class, a
#: brace expansion or an extglob. fast-glob supports them; this does not, so such a
#: pattern is reported as NOT TRANSLATED and the caller walks unfiltered rather than
#: applying a mangled one.
_GUARD_GLOB_UNTRANSLATABLE = re.compile(r"[\[\]{}]|[!@+*?]\(")


def _guard_glob_regex(glob: str):
    """Compile one qmd glob to a whole-path regex, or None when it cannot be honoured.

    The guard's own copy, for the discipline at :1567-1573: `**/` spans zero or more
    components, `**` spans the rest, `*` is one component, `?` one character, matched
    with `fullmatch` against the root-relative path because fast-glob anchors a
    pattern at the root it was handed — a `search` would let `agents/**` exclude
    `x/agents/y.md`, which the daemon does not exclude.
    """
    if not glob or _GUARD_GLOB_UNTRANSLATABLE.search(glob):
        return None
    out, i = [], 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out.append("(?:[^/]*/)*")
            i += 3
        elif glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif glob[i] == "*":
            out.append("[^/]*")
            i += 1
        elif glob[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(glob[i]))
            i += 1
    try:
        return re.compile("".join(out))
    except re.error:
        return None


def _guard_ignore_list(raw) -> list[str]:
    """`ignore_patterns` as a list of glob strings; unreadable means NO ignores.

    A column that is malformed JSON, a bare string or a number is read as an empty
    list, never as a blanket exclude: an exclude that cannot be parsed is an exclude
    that is not there, which can only make a served pool larger. The other direction
    invents gold no collection can return.
    """
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return []
    return [str(g) for g in parsed] if isinstance(parsed, list) else []


def _deployed_collections(index_path: Path = None) -> list[dict]:
    """`[{name, root, pattern, ignore}]` for what the qmd index actually serves.

    Re-implemented per this file's standing convention (header at
    `tests/test_eval_corpus_guard.py:1567-1573`): the guard reads the table the
    deployment writes instead of importing the instrument's reader, so the guard
    cannot be green because it agrees with the code it guards. The two
    implementations are pinned against each other by
    `test_the_guard_and_the_eval_agree_on_which_collections_are_deployed`.

    `store_collections` is qmd's own table — the one the live proof command
    `select name, path from store_collections` answers with — opened `mode=ro`.
    #4575 adds its other two columns: `pattern` is the include glob that decides
    which files under a root the collection indexes, and `ignore_patterns` the JSON
    array it excludes. A guard that read only `name` and `path` could not see the
    difference between the vault-wide `subliminal` root and the 4 documents that
    root actually serves, which is the blindness #4575 is about: the mirror and the
    instrument had to gain the rule together or the pair would agree on a pool
    neither can defend. A `store_collections` predating those columns answers the
    fallback select with two NULLs, and both sides then read qmd's own default.
    Raises rather than returning `[]` when the file or the table is missing: an
    empty list would assert that nothing is deployed and every label in the corpus
    would read unsearchable, which is the same fabrication
    `test_an_unreadable_store_raises_rather_than_reporting_every_name_absent`
    refuses for the entity leg.
    """
    import sqlite3
    path = Path(index_path) if index_path is not None \
        else Path.home() / ".cache" / "qmd" / "index.sqlite"
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        cols = {r[1] for r in con.execute("pragma table_info(store_collections)")}
        rows = con.execute(
            "select name, path, pattern, ignore_patterns from store_collections"
            " order by name"
            if {"pattern", "ignore_patterns"} <= cols
            else "select name, path, NULL, NULL from store_collections order by name"
        ).fetchall()
    finally:
        con.close()
    return [{"name": str(n), "root": str(p),
             "pattern": str(pat) if pat else GUARD_QMD_DEFAULT_GLOB,
             "ignore": _guard_ignore_list(ign)} for n, p, pat, ign in rows]


def _served_paths(collections: list[dict]) -> list[str]:
    """Every path a deployed collection could return, shaped as the retriever shapes
    it (`<collection>/<root-relative path>`) and normalised.

    Mirrors `indexed_paths` in `eval/run_eval.py` deliberately, for the reason at
    :1567-1573: a guard and an instrument sharing an import cannot disagree, so "the
    guard waved it through and the artifact named it" is only catchable when the rule
    is held twice. The prefix is the shape: qmd returns `<name>/<path relative to that
    collection's root>`, which is why the whole-vault `subliminal` collection serves a
    vault-relative label like `projects/lloyd/architecture/qmd.md` — an earlier draft
    that matched a label's first segment against a collection NAME called that label
    unsearchable, because no collection is named `projects`.
    """
    pool = []
    for coll in collections:
        name = str(coll.get("name") or "")
        root = Path(str(coll.get("root") or coll.get("path") or "")).expanduser()
        if not name or not root.is_dir():
            continue
        pool.extend(_walk_normed(root, name + "/",
                                 coll.get("pattern") or GUARD_QMD_DEFAULT_GLOB,
                                 coll.get("ignore") or ()))
    return sorted(pool)


def _label_returnable(label: str, pool: list[str]) -> bool:
    """Could a deployed collection hand back something this gold label scores?

    Containment, which is this guard's own doc rule everywhere else (see `want in n`
    below) and the substring semantics `_doc_pair_satisfied` implements in the scorer.
    Labels are SUBSTRINGS, not paths — `expect_docs: qmd` is legal and matches
    `knowledge/qmd.md` — so a `Path.exists()` test on the label cannot ask this
    question: the first draft of #1599 did exactly that and called 12 of 86 queries
    unreturnable where only 5 are, and a finding wrong in that direction hands a
    reader a list of gold to delete, which is the corpus change the item reserves for
    a person.
    """
    want = _doc_norm(label)
    return any(want in n for n in pool)


#: Passed as `pattern` by a caller asking "does a path like this exist under here"
#: rather than "would qmd index it": no include pattern, and directories and
#: non-markdown files included, exactly as the bare `rglob("*")` did. The two
#: existence walks in `_doc_label_satisfiability_report` keep that; only a
#: collection's own served walk asks the qmd question.
NO_INCLUDE_PATTERN = object()


def _walk_normed(root: Path, prefix: str = "", pattern: str | None = NO_INCLUDE_PATTERN,
                 ignore=()) -> list[str]:
    """Every path under `root`, `prefix` + root-relative and normalised, minus any
    dot-prefixed component — qmd's own indexing rule, applied to the whole path.

    Two readings, and the caller says which. With `pattern` left at
    `NO_INCLUDE_PATTERN` this is what it always was: the whole tree, directories and
    non-markdown files included, which is the question "does a path like this exist
    here". Given a pattern it becomes what qmd indexes at that root: `**/*.md` spans
    directories and `*.md` does not, an ignore drops what it names, and only documents
    are yielded, because a pattern describes documents — the directory entries a bare
    `rglob("*")` handed over (`subliminal/plans`) are not returnable either.

    #4575 is why the served side asks the second question. Walking the root instead
    of serving the pattern made every nested vault file look returnable through the
    vault-wide `subliminal` collection, so no gold label under a subdirectory could
    ever be reported unreachable and the guard could only print zero.
    """
    out: list[str] = []
    if not root.is_dir():
        return out
    filtered = pattern is not NO_INCLUDE_PATTERN
    include = _guard_glob_regex(str(pattern or GUARD_QMD_DEFAULT_GLOB)) if filtered \
        else None
    ignores = [g for g in (_guard_glob_regex(str(g)) for g in ignore) if g is not None]
    stack = [root]
    while stack:
        here = stack.pop()
        try:
            entries = list(here.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.name.startswith("."):
                continue
            if entry.is_dir():
                stack.append(entry)
                if not filtered:
                    out.append(_doc_norm(prefix + "/".join(entry.relative_to(root).parts)))
                continue
            posix = "/".join(entry.relative_to(root).parts)
            if filtered:
                if include is not None and not include.fullmatch(posix):
                    continue
                if any(g.fullmatch(posix) for g in ignores):
                    continue
            out.append(_doc_norm(prefix + posix))
    return out


def _doc_label_satisfiability_report(
        specs_path: Path = CORPUS,
        vault_root: Path = Path.home() / "obsidian",
        checkout_root: Path = LLOYD_HOME,
        collections: list[dict] = NO_COLLECTION_LIST) -> dict:
    """Walk both roots once and return which `expect_docs` labels match no path.

    THREE states, not two (#1599). A label can match no path anywhere (`dead`, what
    this guard has always failed on); can match a path under a root while NO
    deployed, searchable qmd collection indexes that root (`unsearchable` — filed
    and green-lit for three nights because existence and searchability were the same
    question here); or match a path a deployed collection serves (`satisfied_by`).
    `unsearchable` entries carry the query id, the label and the root that resolved
    it, and are excluded from `dead` so an unresolvable label and an unservable one
    cannot be told apart by a reader who only counts.

    `collections` is what makes the middle state expressible at all: which
    collections are deployed is a fact about the machine, not this repo, so a caller
    that has no list passes `NO_COLLECTION_LIST` and gets `unsearchable: []` plus
    `collections_checked: None` — a check that did not run, which is not the same
    thing as a clean corpus. The live list comes from `_deployed_collections()`.

    Two named roots (#1354). A label that starts with a `CHECKOUT_LABEL_ROOTS`
    prefix is resolved against that directory of the lloyd checkout and nowhere
    else; every other label against the vault. `satisfied_by` records, per label,
    which root answered it (`vault` / `checkout`), so a label that silently moves
    between roots is visible; a label neither root holds is in `dead`.
    `checkout_root` defaults to `app.paths.LLOYD_HOME`, the tree this suite is
    running from — in a worktree that is the worktree, which carries the docs.

    `path` is every path under a root (files AND directories, root-relative),
    minus any path with a dot-prefixed component. That is qmd's own indexing rule
    (`qmd/src/cli/qmd.ts`, the `parts.some(part => part.startsWith("."))` filter
    after the glob), so `skills/.archived/**` is NOT a location the index can
    hold: the live index had 0 such documents on 2026-09-21, and the five labels
    this walk used to accept there could never be returned. `.git/**` falls
    under the same rule. `walked_paths` (vault) and `walked_checkout_paths` are
    returned so the zero is checkable in the same breath as the verdict — a
    denominator of zero is not a pass.
    """
    specs = yaml.safe_load(specs_path.read_text())["queries"]
    labels = [(str(s.get("id")), str(d))
              for s in specs for d in (s.get("expect_docs") or [])]
    vault_normed = _walk_normed(vault_root)
    checkout_normed = [n for prefix, sub in CHECKOUT_LABEL_ROOTS.items()
                       for n in _walk_normed(checkout_root / sub, prefix)]
    checkout_prefixes = tuple(_doc_norm(p) for p in CHECKOUT_LABEL_ROOTS)
    # The third corpus this report reads. The vault and the checkout answer "does a
    # path like this exist"; only the deployed collections answer "could one be
    # returned", and it costs one walk of every served root — the same price the two
    # root walks above already pay.
    served_pool = ([] if collections is NO_COLLECTION_LIST
                   else _served_paths(collections))
    dead, satisfied_by, unsearchable = [], [], []
    for qid, label in labels:
        want = _doc_norm(label)
        root, pool = (("checkout", checkout_normed)
                      if want.startswith(checkout_prefixes)
                      else ("vault", vault_normed))
        if any(want in n for n in pool):
            # Resolved: a root holds something the scorer could match. Whether a
            # deployed collection can RETURN such a path is the separate question
            # #1599 asks, and only the collection list can answer it.
            if (collections is NO_COLLECTION_LIST
                    or _label_returnable(label, served_pool)):
                satisfied_by.append({"query": qid, "label": label, "root": root})
            else:
                unsearchable.append({"query": qid, "label": label, "root": root})
        else:
            dead.append({"query": qid, "label": label})
    return {"vault": str(vault_root), "checkout": str(checkout_root),
            "corpus": str(specs_path),
            "queries": len(specs), "labels": len(labels),
            "walked_paths": len(vault_normed),
            "walked_checkout_paths": len(checkout_normed),
            "collections_checked": (None if collections is NO_COLLECTION_LIST
                                    else len(collections)),
            "satisfied_by": satisfied_by, "unsearchable": unsearchable,
            "dead": dead}


def test_committed_corpus_has_no_unresolvable_document_label():
    """Every `expect_docs` label in the committed corpus matches a real path.

    The failure message names the query AND the label, because a list of bare
    labels cannot be acted on: the reader has to open the query to judge whether
    the label is wrong or the note moved.
    """
    rep = _doc_label_satisfiability_report()
    assert rep["labels"] > 0, rep
    assert rep["walked_paths"] > 100, (
        f"the walk under {rep['vault']} found {rep['walked_paths']} paths; a "
        "walk that reaches nothing reports every label as dead OR as clean "
        "depending on the comparison, and neither is a verdict (#878's shape)")
    checkout_labels = [d for d in rep["satisfied_by"] + rep["dead"]
                       if any(d["label"].startswith(pfx) for pfx in CHECKOUT_LABEL_ROOTS)]
    if checkout_labels:
        assert rep["walked_checkout_paths"] > 10, (
            f"the corpus names {len(checkout_labels)} checkout labels but the walk "
            f"under {rep['checkout']} found {rep['walked_checkout_paths']} paths")
    assert rep["dead"] == [], (
        f"{len(rep['dead'])} of {rep['labels']} expect_docs labels in "
        f"{rep['corpus']} match no path under {rep['vault']} or "
        f"{rep['checkout']} (walked {rep['walked_paths']} + "
        f"{rep['walked_checkout_paths']} paths): "
        + "; ".join(f"{d['query']}: {d['label']!r}" for d in rep["dead"])
        + " — a label that cannot match is subtracted from doc_recall and "
        "ndcg@10 by every future run, so re-point it at the note the answer "
        "would cite, or delete it, rather than leaving the ceiling capped.")


def test_a_label_only_a_dot_directory_holds_is_dead(tmp_path):
    """qmd never indexes a dot-directory, so a label that resolves only there is
    unreachable and must be reported, not accepted (gold audit, 2026-09-21)."""
    vault = tmp_path / "vault"
    (vault / "skills" / ".archived" / "old-skill").mkdir(parents=True)
    (vault / "skills" / ".archived" / "old-skill" / "SKILL.md").write_text("x")
    (vault / "skills" / "live-skill").mkdir(parents=True)
    (vault / "skills" / "live-skill" / "SKILL.md").write_text("x")
    corpus = tmp_path / "q.yaml"
    corpus.write_text(yaml.safe_dump({"queries": [
        {"id": "a", "query": "q", "expect_docs": ["skills/.archived/old-skill/SKILL.md"]},
        {"id": "b", "query": "q", "expect_docs": ["skills/live-skill/SKILL.md"]}]}))
    rep = _doc_label_satisfiability_report(specs_path=corpus, vault_root=vault)
    assert rep["dead"] == [{"query": "a", "label": "skills/.archived/old-skill/SKILL.md"}], rep


def test_the_document_label_guard_fails_on_an_unresolvable_label(tmp_path):
    """A synthetic unresolvable label is caught by name, and a resolvable one is not.

    Both halves matter. The negative half is the point — a guard that never
    fires is indistinguishable from a corpus with no dead labels, which is
    exactly how 13 dead labels survived an entire month of nightly runs. The
    positive half is what stops the guard from being a tautology that flags
    everything.
    """
    vault = tmp_path / "vault"
    (vault / "knowledge" / "software").mkdir(parents=True)
    (vault / "knowledge" / "software" / "live-note.md").write_text("body\n")
    corpus = tmp_path / "queries.yaml"
    corpus.write_text(
        "queries:\n"
        "  - id: resolvable-one\n"
        "    query: what does the live note say\n"
        "    category: single\n"
        "    expect_entities: []\n"
        "    expect_docs: [knowledge/software/live-note.md]\n"
        "  - id: dead-one\n"
        "    query: what does the missing note say\n"
        "    category: single\n"
        "    expect_entities: []\n"
        "    expect_docs: [knowledge/software/never-written.md]\n"
    )
    rep = _doc_label_satisfiability_report(specs_path=corpus, vault_root=vault)
    assert rep["walked_paths"] >= 2, rep          # positive control: it walked
    assert [d["query"] for d in rep["dead"]] == ["dead-one"], rep["dead"]
    assert rep["dead"][0]["label"] == "knowledge/software/never-written.md"

    # A dead label must be named by BOTH its query and the label itself: a
    # reader who is only told "one label is dead" cannot fix it.
    rendered = "; ".join(f"{d['query']}: {d['label']!r}" for d in rep["dead"])
    assert "dead-one" in rendered and "never-written" in rendered

    # Folding `-`/`_` is the scorer's tolerance, so a label that differs from
    # the path only in that spelling must NOT be flagged — otherwise this guard
    # is stricter than the metric it predicts and alarms on a passing label.
    hyphen = tmp_path / "hyphen.yaml"
    hyphen.write_text(
        "queries:\n"
        "  - id: hyphen-spelling\n"
        "    query: what does the live note say\n"
        "    category: single\n"
        "    expect_entities: []\n"
        "    expect_docs: [knowledge/software/live_note.md]\n"
    )
    assert _doc_label_satisfiability_report(specs_path=hyphen,
                                            vault_root=vault)["dead"] == []



# #1354 clause 1: the harness, the automod gate, retrieval, qmd and djev — one
# current checkout doc each, named by the label convention above.
CHECKOUT_DOCS_REQUIRED = ("harness.md", "automod.md", "retrieval.md", "qmd.md", "djev.md")


def test_a_checkout_rooted_label_is_attributed_to_the_checkout_and_never_the_vault(
        tmp_path):
    """A checkout-prefixed label resolves against the CHECKOUT, not the vault — the
    half of #1354 clause 1 that outlives the five queries it was written on.

    This node used to read
    `test_the_corpus_asks_questions_the_checkout_architecture_docs_answer` and asserted
    ">= 5 gold queries resolve to current checkout docs", which was #1354's deliverable.
    Alan's ruling on #1662 — "(c) Drop or relabel the five now: the labels are the bug"
    — retires those five (#1354's own, whose answer lives in `~/lloyd/architecture/`,
    which no deployed collection indexes), so the presence assertion is now false by
    design and re-pointing it is required. What stays is the mechanism the presence
    happened to exercise: `projects/lloyd/architecture/qmd.md` sitting in the VAULT is a
    stale copy, and a label that matches it must never be reported satisfied by the
    vault. The trap does not need the five queries to exist to be reachable, so it is
    exercised here on a fixture tree.

    The live corpus is asserted empty of checkout-rooted labels, which is #1662's
    positive claim, and the fixture is what makes that emptiness a measurement rather
    than an untested default.
    """
    rep = _doc_label_satisfiability_report()
    by_checkout = sorted(d["label"] for d in rep["satisfied_by"] if d["root"] == "checkout")
    # Option (a) was taken on 2026-11-10 (`lloyd-architecture`), and the five #1662
    # retired are back: they, and nothing else, resolve against the checkout.
    assert by_checkout == sorted(label for _, label in RESTORED_GOLD_LABELS_1662), (
        f"labels resolved against the checkout: {by_checkout}; expected exactly the "
        "five restored on 2026-11-10. A new one needs the collection to serve it.")

    # The calibration that makes the emptiness above mean something: `root` has to be
    # capable of reading "checkout" at all, or `by_checkout == []` is a property of the
    # guard rather than of the corpus. One fixture query naming a doc the fixture
    # checkout holds — the stale-vault-copy trap is the neighbouring node's business,
    # not this one's.
    vault, checkout = _two_root_fixture(tmp_path)
    fixture = _doc_label_satisfiability_report(
        specs_path=_write_corpus(tmp_path, [
            {"id": "checkout-side", "query": "how does the harness freeze its prompt",
             "expect_docs": ["lloyd-architecture/harness.md"]},
            {"id": "vault-side", "query": "what does the live note say",
             "expect_docs": ["knowledge/live-note.md"]}]),
        vault_root=vault, checkout_root=checkout)
    resolved = {d["query"]: d["root"] for d in fixture["satisfied_by"]}
    assert resolved == {"checkout-side": "checkout", "vault-side": "vault"}, (
        f"expected the fixture's checkout-prefixed label to resolve against the "
        f"checkout and its vault-rooted label against the vault — `root` is only "
        f"evidence if it can say both; got {fixture['satisfied_by']} "
        f"/ dead={fixture['dead']}")


def _two_root_fixture(tmp_path: Path) -> tuple[Path, Path]:
    """A vault holding a stale `projects/lloyd/architecture/qmd.md` and a real
    note, and a checkout whose `architecture/` holds only `harness.md`."""
    vault = tmp_path / "vault"
    (vault / "projects" / "lloyd" / "architecture").mkdir(parents=True)
    (vault / "projects" / "lloyd" / "architecture" / "qmd.md").write_text("stale\n")
    (vault / "architecture").mkdir()
    (vault / "architecture" / "harness.md").write_text("stale too\n")
    (vault / "knowledge").mkdir()
    (vault / "knowledge" / "live-note.md").write_text("x\n")
    checkout = tmp_path / "checkout"
    (checkout / "architecture").mkdir(parents=True)
    (checkout / "architecture" / "harness.md").write_text("current\n")
    return vault, checkout


def test_a_checkout_label_is_not_satisfied_by_a_stale_vault_copy(tmp_path):
    """#1354 clause 3: a label naming a checkout doc that does not exist is dead
    even though the vault's `projects/lloyd/architecture/` holds a same-named
    file — a stale document must never be scored as the current one's answer."""
    vault, checkout = _two_root_fixture(tmp_path)
    corpus = _write_corpus(tmp_path, [
        {"id": "gone", "query": "q", "expect_docs": ["lloyd-architecture/qmd.md"]},
        {"id": "live", "query": "q", "expect_docs": ["lloyd-architecture/harness.md"]},
    ])
    rep = _doc_label_satisfiability_report(specs_path=corpus, vault_root=vault,
                                           checkout_root=checkout)
    assert rep["dead"] == [{"query": "gone", "label": "lloyd-architecture/qmd.md"}], rep
    assert rep["satisfied_by"] == [
        {"query": "live", "label": "lloyd-architecture/harness.md", "root": "checkout"}], rep

    # The scorer's own rule (`_doc_pair_satisfied`: normalised substring of the
    # returned path) is anchored by the same prefix. The stale vault copy's path,
    # as recall would return it, does not contain the label...
    stale_returned = _doc_norm("projects/lloyd/architecture/qmd.md")
    assert _doc_norm("lloyd-architecture/qmd.md") not in stale_returned
    # ...the collection's own path does...
    assert _doc_norm("lloyd-architecture/qmd.md") in _doc_norm("lloyd-architecture/qmd.md")
    # ...and the unanchored spelling is exactly the trap the prefix avoids.
    assert _doc_norm("lloyd/architecture/qmd.md") in stale_returned


def test_the_guard_names_the_root_that_satisfied_each_label_and_neither_is_dead(tmp_path):
    """#1354 clause 2: two named roots, the answering root recorded per label, and
    a label present under neither still reported dead."""
    vault, checkout = _two_root_fixture(tmp_path)
    corpus = _write_corpus(tmp_path, [
        {"id": "v", "query": "q", "expect_docs": ["knowledge/live-note.md"]},
        {"id": "c", "query": "q", "expect_docs": ["lloyd-architecture/harness.md"]},
        {"id": "neither", "query": "q",
         "expect_docs": ["knowledge/never-written.md", "lloyd-architecture/never-written.md"]},
    ])
    rep = _doc_label_satisfiability_report(specs_path=corpus, vault_root=vault,
                                           checkout_root=checkout)
    assert {(d["query"], d["root"]) for d in rep["satisfied_by"]} == {
        ("v", "vault"), ("c", "checkout")}, rep
    assert rep["dead"] == [
        {"query": "neither", "label": "knowledge/never-written.md"},
        {"query": "neither", "label": "lloyd-architecture/never-written.md"}], rep
    assert rep["walked_paths"] >= 5 and rep["walked_checkout_paths"] == 1, rep

    # A vault label is never satisfied by the checkout: `architecture/harness.md`
    # resolves in this vault, and with the vault copy gone it is dead even though
    # the checkout still has that file.
    (vault / "architecture" / "harness.md").unlink()
    (vault / "architecture").rmdir()
    only_checkout = _write_corpus(tmp_path, [
        {"id": "vault-label", "query": "q", "expect_docs": ["architecture/harness.md"]}],
        name="only.yaml")
    rep2 = _doc_label_satisfiability_report(specs_path=only_checkout, vault_root=vault,
                                            checkout_root=checkout)
    assert rep2["dead"] == [{"query": "vault-label", "label": "architecture/harness.md"}], rep2


# The 20 ids the corpus opened with, in committed file order, and the SHA-256 of
# their `query` strings joined by "\n" as of `b49a7a36` — the last commit before
# #1319 grew the set. Pinning the digest is how byte-identity is checked without
# a second copy of the answers in the tree: a re-worded original query changes
# the digest even when the new wording still resolves, so the 2026-09-04 ->
# 2026-09-17 series stays joinable on the queries it was measured with.
ORIGINAL_GOLD_IDS = [
    "backlog-363", "entity-resolution-sweep", "inner-voice", "vault-recall",
    "qmd", "kg-maintenance-tasks", "lloyd-vllm-rel", "harness-tools",
    "nightly-reflection", "qwen38-local-serving", "tgs-rag-state",
    "graph-quality", "classifier-v4", "godnode-threshold",
    "relationships-location", "memory-persistence", "autonomy-pipeline",
    "robotics-projects", "this-week-autonomy", "backlog-overview",
]
ORIGINAL_QUERY_DIGEST = \
    "sha256:2382e4eabb68242034c3b958d75aed12a7caa1131ff1aa57959240e657e29e74"

# The exact-McNemar search in scripts/eval_trend_stats.py prints this: queries
# needed for a 0.10 paired change at 80 % power, alpha 0.05. Below it the
# nightly's trend verdicts are unsupported by its own audit, which is the defect
# #1319 was filed to close — so it belongs in the corpus guard, where a later
# trim that drops back under it fails loudly instead of quietly re-decorating
# the nightly.
GOLD_SET_MIN_QUERIES = 78


def test_the_gold_set_is_big_enough_for_its_own_power_claim(tmp_path):
    """>= 78 gold queries, the original 20 first and byte-identical (#1319).

    Two halves, both from the trend audit's own arithmetic: the corpus has to
    clear the n its sizing says is required for a 0.10 paired change at 80 %
    power, and the ids the 2026-09-04 -> 2026-09-17 series was measured with have
    to remain the first 20 entries with their `query` strings unchanged.
    `expect_*` labels may legitimately be re-pointed — the dead-doc repair did
    exactly that — but the query text is what the old series joined on, so it is
    frozen by digest.
    """
    report = _gold_set_shape_report()
    assert report["n_queries"] >= GOLD_SET_MIN_QUERIES, (
        f"the gold set holds {report['n_queries']} queries, under the "
        f"{GOLD_SET_MIN_QUERIES} this script's own power search requires — the "
        "nightly would be back to emitting trend verdicts its audit withholds")
    assert report["misplaced_original_ids"] == [], report["misplaced_original_ids"]
    assert report["missing_original_ids"] == [], report["missing_original_ids"]
    assert report["query_digest"] == ORIGINAL_QUERY_DIGEST, (
        "a pre-growth query string changed. Its expect_* labels may be "
        "re-pointed; the query itself may not — the whole "
        "2026-09-04 -> 2026-09-17 series joined on that text.")

    # The shape check must be able to FAIL. A corpus that re-orders the
    # originals, or drops one, is the failure this guards, so both are injected
    # here and named in the report rather than passing silently.
    base = [{"id": qid, "query": f"query {i}", "category": "single",
             "expect_entities": ["Alpha"], "expect_docs": ["lloyd"]}
            for i, qid in enumerate(ORIGINAL_GOLD_IDS)]
    filler = [{"id": f"grown-{i}", "query": f"grown query {i}", "category": "single",
               "expect_entities": ["Alpha"], "expect_docs": ["lloyd"]}
              for i in range(GOLD_SET_MIN_QUERIES - len(ORIGINAL_GOLD_IDS))]
    good = _gold_set_shape_report(specs_path=_write_corpus(tmp_path, base + filler))
    assert good["n_queries"] == GOLD_SET_MIN_QUERIES, good
    assert good["misplaced_original_ids"] == [], good
    assert good["missing_original_ids"] == [], good

    rotated = _gold_set_shape_report(specs_path=_write_corpus(
        tmp_path, filler[:1] + base + filler[1:]))
    assert rotated["misplaced_original_ids"], (
        "the original ids are no longer the first 20 in file order and the "
        "guard did not notice")

    dropped = _gold_set_shape_report(specs_path=_write_corpus(
        tmp_path, [q for q in base if q["id"] != "qmd"] + filler))
    assert dropped["missing_original_ids"] == ["qmd"], dropped

    short = _gold_set_shape_report(specs_path=_write_corpus(
        tmp_path, base + filler[:GOLD_SET_MIN_QUERIES - len(base) - 1]))
    assert short["n_queries"] == GOLD_SET_MIN_QUERIES - 1, short


def _write_corpus(tmp_path: Path, specs: list[dict], name: str = "gold.yaml") -> Path:
    """Emit a corpus YAML with the given specs, in the given order."""
    p = tmp_path / name
    p.write_text(yaml.safe_dump({"queries": specs}, sort_keys=False))
    return p


def _gold_set_shape_report(specs_path: Path | None = None) -> dict:
    """Size, the first ids in file order, and a digest of the originals' text.

    Reads the corpus YAML only — no store, no vault, no retriever — so it cannot
    manufacture a label, and a digest of the ORIGINAL ids' query text means a
    re-worded original is caught even when the new wording still resolves.
    """
    import hashlib

    corpus = Path(specs_path or CORPUS)
    specs = yaml.safe_load(corpus.read_text())["queries"]
    ids = [str(s["id"]) for s in specs]
    originals = [s for s in specs if str(s["id"]) in ORIGINAL_GOLD_IDS]
    digest = "sha256:" + hashlib.sha256(
        "\n".join(str(s["query"]) for s in originals).encode()).hexdigest()
    first = ids[:len(ORIGINAL_GOLD_IDS)]
    return {"corpus": str(corpus), "n_queries": len(specs),
            "first_ids": first,
            "query_digest": digest,
            "misplaced_original_ids": [qid for qid in ORIGINAL_GOLD_IDS
                                       if qid not in first],
            "missing_original_ids": [qid for qid in ORIGINAL_GOLD_IDS
                                     if qid not in ids]}


# The nightly retrieval-eval autonomy task, read from the live vault. It has no
# worktree, so the only tree that can answer a question about it is the vault.
NIGHTLY_TASK_GLOB = "autonomy/82-nightly-retrieval-eval*.md"
VAULT_ROOT = Path.home() / "obsidian"

# Measured on the 20-query corpus: two consecutive nightly runs took 259.4 s and
# 260.4 s, i.e. ~13.0 s per query counting BOTH arms (the reference and its
# perturbed twin). The constant below is that measured cost per query, rounded
# up, and it is what makes the timeout claim arithmetic rather than reassurance.
MEASURED_SECONDS_PER_QUERY = 13.0
NIGHTLY_TIMEOUT_MIN_SECONDS = 1800


def test_the_nightly_timeout_fits_the_corpus_it_now_has():
    """The nightly's own ceiling has to accommodate the grown gold set.

    The task ran `timeout_seconds: 900` against a 20-query corpus that took
    ~260 s. Scaling that measured per-query cost by the corpus that exists now
    is well past 900 s, so a run would have been killed mid-flight and written
    no baseline at all — the failure mode is a silent gap in the series, not a
    loud error, which is the worst thing a nightly trend instrument can do.

    The assertion is therefore on the ARITHMETIC (ceiling vs measured cost x
    queries) and not on a bare constant: a later growth that outgrows this
    timeout fails here even though 1800 is still in the file.
    """
    task = _nightly_task_timeout()
    n_queries = _gold_set_shape_report()["n_queries"]
    needed = MEASURED_SECONDS_PER_QUERY * n_queries
    assert task["timeout_seconds"] >= NIGHTLY_TIMEOUT_MIN_SECONDS, (
        f"{task['path']} declares timeout_seconds: "
        f"{task['timeout_seconds']}, under the {NIGHTLY_TIMEOUT_MIN_SECONDS} s "
        "floor the grown corpus needs")
    assert task["timeout_seconds"] >= needed, (
        f"{task['path']} allows {task['timeout_seconds']} s for a run whose "
        f"{n_queries} queries cost ~{needed:.0f} s at the measured "
        f"{MEASURED_SECONDS_PER_QUERY} s/query (both arms). The nightly would "
        "time out and write no baseline — a gap in the series, not an error.")


def _nightly_task_timeout() -> dict:
    """timeout_seconds from the live nightly retrieval-eval autonomy task."""
    import yaml as _yaml

    matches = sorted(VAULT_ROOT.glob(NIGHTLY_TASK_GLOB))
    if not matches:
        raise AssertionError(
            f"no file matches {VAULT_ROOT / NIGHTLY_TASK_GLOB}. The nightly retrieval eval "
            "task is where the corpus's runtime budget lives; a guard that "
            "skipped when it could not find the file would report a verdict it "
            "cannot justify.")
    path = matches[0]
    text = path.read_text()
    fm = text.split("---", 2)[1]
    meta = _yaml.safe_load(fm) or {}
    timeout = meta.get("timeout_seconds")
    if not isinstance(timeout, (int, float)):
        raise AssertionError(
            f"{path} has no numeric timeout_seconds ({timeout!r}); the run's "
            "ceiling is undeclared, so nothing bounds the grown corpus")
    return {"path": str(path), "timeout_seconds": float(timeout),
            "n_matches": len(matches)}


def _production_expand_graph() -> bool:
    """`RECALL_EXPAND_GRAPH`, read in a subprocess like `_production_knobs`.

    Deliberately not folded into that helper: its caller asserts that every
    entry equals what the run recorded, and the whole claim #1000 exists to make
    honest is that this is the one knob the eval does NOT run at production's
    default. Folding it in would either fail that caller or force the eval's
    default to flip.
    """
    code = ("import json; from agent_mcp import vault; "
            "print(json.dumps(vault.RECALL_EXPAND_GRAPH))")
    proc = subprocess.run([str(PY), "-c", code], cwd=str(ROOT),
                          capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@pytest.mark.parametrize("argv, expect_expanded, expect_match", [
    # The default invocation: graph expanded (the eval's own measurement choice),
    # production defaults it closed, so the honest claim is "does not match".
    ([], True, False),
    # A run that does match production says so — the field is a comparison, not
    # a constant restatement, so it has to be able to go both ways.
    (["--no-graph"], False, True),
])
def test_the_written_baseline_never_claims_graph_parity_it_lacks(
        tmp_path, argv, expect_expanded, expect_match):
    """Unconstructable pair (#1000): the run's `expand_graph` differs from
    `RECALL_EXPAND_GRAPH` while the artifact claims production-match for it.

    Before the fix the artifact carried the run's value plus a conjunction whose
    graph term was `and not args.no_graph` — a `store_true` flag compared with
    its own absence, true on every run that did not pass the flag. Every
    baseline in the tree therefore stamped graph parity that production does not
    have, and `app/uptake.py`'s `retrieval_gate()` picks its retrieval
    non-regression pool off that field, while `scripts/memory/kg_rebuild.py`
    reports it as before/after evidence.

    Written through the real CLI to a real baseline file, because the defect was
    in the artifact rather than in a function: reading it back off disk is the
    only way a test can catch the claim rather than the code that makes it.
    """
    label = "pytest-expand-graph-honesty"
    _cleanup(label)
    try:
        proc = _run(tmp_path, "--label", label, "--allow-empty-corpus", *argv)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        written = list(BASELINES.glob(f"{label}-*.json"))
        assert len(written) == 1, written
        rec = json.loads(written[0].read_text())

        production = _production_expand_graph()
        assert rec["expand_graph"] is expect_expanded
        assert (rec["expand_graph"] == production) is expect_match
        assert rec["expand_graph_matches_production"] is expect_match
        # Both rows still match production on the six compared knobs: the knob
        # moved OUT of the conjunction, it was not folded into it. Folding it in
        # would make every nightly run report a non-production configuration.
        assert rec["matches_production_defaults"] is True
        assert not (rec["expand_graph"] != production
                    and rec["expand_graph_matches_production"] is not False), (
            "the artifact claims graph parity while running the opposite of "
            "production's default")
    finally:
        _cleanup(label)


# ---------------------------------------------------------------------------
# #1412: the HOLDOUT leg goes through the same two guards, reported as counts
# ---------------------------------------------------------------------------
# The holdout corpus is only worth having while no job reads its per-query rows,
# and a guard failure message is a per-query row: it lands in pytest output, in the
# gate's rung report and in a round's transcript. So the holdout file is checked by
# the SAME report functions as the dev file (one definition of "satisfiable"), and
# asserted through a message that carries the counts and never a query id.

HOLDOUT_CORPUS = ROOT / "eval" / "vault_recall_holdout_queries.yaml"
HOLDOUT_MIN_QUERIES = 20


def _assert_holdout_satisfiable_by_count(report: dict, what: str, total_key: str) -> None:
    # An explicit raise, not `assert not dead`: pytest's assertion rewriting prints
    # the operand, and the operand is the list of reserved ids.
    dead = report["dead"]
    if dead:
        raise AssertionError(
        f"{len(dead)} of {report[total_key]} {what} across {report['queries']} holdout "
        f"queries of {report['corpus']} cannot be satisfied — re-point or delete them "
        "WITHOUT reading the retriever's output for these queries, then rewrite the "
        "manifest (`python -m eval.retrieval_holdout write`). Ids are withheld on "
        "purpose: this file is the reserved holdout leg (#1412).")


def test_the_holdout_corpus_has_the_dev_schema_and_disjoint_ids():
    holdout = yaml.safe_load(HOLDOUT_CORPUS.read_text())["queries"]
    dev = yaml.safe_load(CORPUS.read_text())["queries"]
    assert len(holdout) >= HOLDOUT_MIN_QUERIES, len(holdout)
    for spec in holdout:
        assert {"id", "query", "category", "expect_entities", "expect_docs"} <= set(spec), (
            "a holdout query is missing a dev-schema key")
        assert isinstance(spec["expect_entities"], list) and isinstance(spec["expect_docs"], list)
        assert spec["expect_docs"], "every holdout query names at least one document"
    ids = [str(s["id"]) for s in holdout]
    assert len(set(ids)) == len(ids)
    overlap = set(ids) & {str(s["id"]) for s in dev}
    assert not overlap, f"{len(overlap)} holdout id(s) also sit in the dev corpus"


def test_every_holdout_entity_expectation_is_satisfiable_reported_as_a_count():
    report = _entity_satisfiability_report(HOLDOUT_CORPUS)
    assert report["queries"] >= HOLDOUT_MIN_QUERIES, report["queries"]
    assert report["expectations"] >= 10, report["expectations"]   # the loop read them
    _assert_holdout_satisfiable_by_count(report, "`expect_entities` entries", "expectations")


def test_every_holdout_document_label_is_satisfiable_reported_as_a_count():
    rep = _doc_label_satisfiability_report(specs_path=HOLDOUT_CORPUS)
    assert rep["labels"] >= HOLDOUT_MIN_QUERIES and rep["walked_paths"] > 100, (
        rep["labels"], rep["walked_paths"])
    _assert_holdout_satisfiable_by_count(rep, "`expect_docs` labels", "labels")


def test_the_holdout_guard_fails_on_a_dead_expectation_and_names_no_id(tmp_path):
    """Non-vacuity, and the leak shape: the failure is real and carries no id."""
    corpus = tmp_path / "holdout.yaml"
    corpus.write_text(yaml.safe_dump({"queries": [
        {"id": "reserved-probe-alpha", "query": "q", "category": "single",
         "expect_entities": ["Backlog Item #363"], "expect_docs": ["lloyd"]},
        {"id": "reserved-probe-beta", "query": "q", "category": "single",
         "expect_entities": ["Knowledge Graph"], "expect_docs": ["lloyd"]}]}))
    report = _entity_satisfiability_report(corpus, getter=_named_store(["Knowledge Graph"]))
    assert report["expectations"] == 2 and len(report["dead"]) == 1, report
    with pytest.raises(AssertionError) as exc:
        _assert_holdout_satisfiable_by_count(report, "`expect_entities` entries", "expectations")
    msg = str(exc.value)
    assert "1 of 2" in msg, msg
    assert "reserved-probe" not in msg and "Backlog Item #363" not in msg, msg


# ── #1599: a label can RESOLVE and still be unreturnable ────────────────────
#
# Until tonight this guard asked one question of a gold doc label — does some path
# under a named root match it — and answered yes for five labels that no deployed
# qmd collection indexes: `lloyd-architecture/{harness,automod,retrieval,qmd,djev}.md`
# sat in `satisfied_by` with `root: checkout`, `dead` was empty, and the test at
# `test_committed_corpus_has_no_unresolvable_document_label` was green while those
# five scored `doc_hit: false` with `docs_matched: []` on every one of the three
# nights they have existed (measured 2026-09-27: `doc_hit_rate` 0.6279 with the five
# ids, 0.6667 without). Existence and searchability were the same question, so the
# condition could not be reported. The middle state below is the second question.

def test_a_label_that_resolves_but_no_deployed_collection_covers_it_is_unsearchable(tmp_path):
    """Clause 1 of #1599: three states, not two, on a fixture corpus.

    The four labels are the four shapes that exist in the committed corpus, and the
    assertion that matters is that `dead` stays EMPTY while `unsearchable` is not:
    an unresolvable label and an unservable one are different findings, and the
    second is the one this guard was blind to.
    """
    vault, checkout = _two_root_fixture(tmp_path)
    corpus = _write_corpus(tmp_path, [
        {"id": "vault-note", "query": "q", "expect_docs": ["knowledge/live-note.md"]},
        # A vault-relative label with NO `projects` collection deployed, served by
        # the whole-vault collection. This is the false-alarm trap: `subliminal` is
        # rooted at the vault itself, so a rule that only ever matched a label's
        # first segment against a collection NAME would file this as unsearchable.
        {"id": "vault-relative", "query": "q",
         "expect_docs": ["projects/lloyd/architecture/qmd.md"]},
        # The #1599 shape: resolves against the checkout, indexes nothing.
        {"id": "checkout-doc", "query": "q",
         "expect_docs": ["lloyd-architecture/harness.md"]},
        {"id": "never-written", "query": "q",
         "expect_docs": ["knowledge/never-written.md"]},
    ])
    collections = [
        {"name": "knowledge", "root": str(vault / "knowledge")},
        {"name": "subliminal", "root": str(vault)},
        {"name": "architecture", "root": str(vault / "architecture")},
    ]
    rep = _doc_label_satisfiability_report(
        specs_path=corpus, vault_root=vault, checkout_root=checkout,
        collections=collections)
    assert rep["collections_checked"] == 3, rep
    assert rep["satisfied_by"] == [
        {"query": "vault-note", "label": "knowledge/live-note.md", "root": "vault"},
        {"query": "vault-relative", "label": "projects/lloyd/architecture/qmd.md",
         "root": "vault"},
    ], rep["satisfied_by"]
    assert rep["unsearchable"] == [
        {"query": "checkout-doc", "label": "lloyd-architecture/harness.md",
         "root": "checkout"},
    ], rep["unsearchable"]
    assert rep["dead"] == [{"query": "never-written",
                            "label": "knowledge/never-written.md"}], rep["dead"]

    # And the finding is about the DEPLOYMENT, not the label: the moment a person
    # registers the collection the label names — option (a) on #1599, which a round
    # may not do — the same corpus reports no unsearchable label at all, through the
    # same predicate. Nothing here rewrites a gold label to get that result.
    rep2 = _doc_label_satisfiability_report(
        specs_path=corpus, vault_root=vault, checkout_root=checkout,
        collections=collections + [
            {"name": "lloyd-architecture", "root": str(checkout / "architecture")}])
    assert rep2["unsearchable"] == [], rep2
    # Registering a collection moves a label from unsearchable to satisfied and
    # NOTHING else: `never-written` matches no path under either root, so it stays
    # dead under every deployment. The two findings are independent, and an
    # assertion that let this one empty would not notice a report conflating them.
    assert rep2["dead"] == rep["dead"], rep2["dead"]
    assert {"query": "checkout-doc", "label": "lloyd-architecture/harness.md",
            "root": "checkout"} in rep2["satisfied_by"], rep2["satisfied_by"]


#: Gold `(query id, expect_docs label)` pairs that no deployed qmd collection can
#: return, declared here rather than asserted away, because the finding is the
#: deliverable and the gold set is not this round's to edit.
#:
#: #4575 is what made them visible: `indexed_paths` walked each collection's ROOT with
#: `rglob("*")` and ignored its include pattern, so the vault-wide `subliminal`
#: collection — root `~/obsidian`, pattern `*.md`, 4 documents indexed — contributed
#: 11,282 nested paths and every vault file looked returnable. With the pattern
#: honoured, these two labels under `plans/` are named, which is the item's acceptance
#: check. Both were added to the corpus by `63914918` (#4357/#4551).
#:
#: The gap is owned by #4276, which indexes `plans/` into qmd. The set may only SHRINK,
#: and `test_no_gold_query_scores_a_doc_leg_no_deployed_collection_can_answer` reddens
#: if either label becomes returnable, so a tolerance cannot quietly outlive the hole
#: it tolerates. Each entry costs its query a permanent 0.00 on the document leg: 2 of
#: 81 denominators, 0.017 of `doc_hit_rate` on 2026-11-25.
#: EMPTIED 2026-11-26: #4276 indexed `plans/` (9 documents, `qmd update && qmd embed`
#: under regression.lock), both labels are returnable, and the set shrank to nothing
#: exactly as the rule above requires. A new entry needs a new ruling, not this slot.
GOLD_LABELS_AWAITING_A_COLLECTION: frozenset = frozenset()


def test_the_committed_corpus_reports_three_states_with_no_dead_label(tmp_path):
    """Clause 1's committed-corpus half: with the live collection list the corpus
    still has NO dead label, and every label lands in exactly one of the three
    states.

    The invariant is the half that cannot rot silently: `CHECKOUT_LABEL_ROOTS` makes
    a label resolvable against the checkout tree, and if no deployed collection is
    named for that prefix then EVERY label under it is a permanent doc miss — so
    they must all be reported as unsearchable, never satisfied. That conditional
    needs no knowledge of the five ids, so a sixth checkout label filed tomorrow is
    covered by the same line, which is the recurrence #1599 exists to stop.

    #1662 then retired the five, which is what the conditional was instantiated on.
    The corpus has no checkout-prefixed label left, so `under` is legitimately empty
    here and the loop reads as an implication with no antecedent — which is exactly
    how a guard goes quietly toothless. The injection at the end of this node is what
    keeps the conditional honest: a label named on a real checkout doc that no query
    ever referenced must come back `unsearchable` while no collection is named for
    the prefix, and the same label must be `satisfied_by` once one is.
    """
    colls = _deployed_collections()
    assert colls, "no deployed collection list readable; the check has no denominator"
    plain = _doc_label_satisfiability_report()
    assert plain["collections_checked"] is None, (
        "a caller that passed no list must report a check that did not run")
    assert plain["unsearchable"] == [], (
        "without a collection list there is nothing to check against; reporting "
        "labels as unsearchable would be an invented finding")
    rep = _doc_label_satisfiability_report(collections=colls)
    assert rep["labels"] > 0, rep
    assert rep["walked_paths"] > 100, rep
    assert rep["collections_checked"] == len(colls)
    assert rep["dead"] == [], (
        f"{len(rep['dead'])} of {rep['labels']} expect_docs labels match no path: "
        + "; ".join(f"{d['query']} -> {d['label']}" for d in rep["dead"]))

    states = {name: {(d["query"], d["label"]) for d in rep[name]}
              for name in ("satisfied_by", "unsearchable", "dead")}
    total = set().union(*states.values())
    assert len(total) == rep["labels"], (
        "a label reached two states or none, so the three-way split is not a "
        f"partition: {rep['labels']} labels, {len(total)} classified")
    for name in ("satisfied_by", "unsearchable"):
        for other in ("satisfied_by", "unsearchable"):
            if other != name:
                assert not (states[name] & states[other]), (name, other,
                                                            states[name] & states[other])
    for prefix in CHECKOUT_LABEL_ROOTS:
        named = [c for c in colls
                 if _doc_norm(c["name"]) == _doc_norm(prefix.rstrip("/"))]
        under = {k for k in total if k[1].startswith(prefix)}
        if not named:
            assert under <= states["unsearchable"], (
                f"{len(under)} labels resolve under the checkout prefix {prefix} "
                f"while no collection is named {prefix!r}, so each is a permanent "
                f"doc miss; reported: {sorted(states['unsearchable'])}")
            # Vacuity stated, not assumed. On the committed corpus `under` is EMPTY
            # since #1662 retired the five, so the assertion above has no antecedent
            # here — which is precisely how a guard of this shape goes silent. Two
            # things keep it honest: the injection at the end of this node, which
            # manufactures a label to prove the conditional bites, and this line,
            # which fails the moment a checkout-prefixed label reappears with no
            # collection behind it, i.e. the moment the retirement is undone.
            assert under == set(), (
                f"{sorted(k[1] for k in under)}: a checkout-prefixed label is in the "
                f"corpus while no deployed collection is named {prefix!r}. Each such "
                f"label scores a permanent doc miss — the state #1662 retired five "
                f"queries to clear. Name the collection or retire the label.")
    # Post-#1662 the corpus asserts no permanent doc miss at all. This is NOT the
    # assertion #1599 left here, which named the five query ids as the corpus's
    # instance of the condition: those queries are retired, so that set is empty by
    # construction and an `<=`-style inclusion over it would have gone red for
    # doing the work and green for not reading the file.
    # The two #4575 labels are declared, so the assertion below is about anything
    # ELSE. Tolerating them by name keeps #1662's rule live for the other 84 queries:
    # a label nobody has ruled on yet still reddens here.
    unsearched = ({(d["query"], d["label"]) for d in rep["unsearchable"]}
                  - GOLD_LABELS_AWAITING_A_COLLECTION)
    assert unsearched == set(), (
        f"{len(unsearched)} gold queries score a doc leg no deployed collection can "
        f"answer: {sorted(unsearched)}. #1662 retired the five that were "
        "here; a new one is either the same bug again or the collection still is not "
        "deployed, and both are a finding, not a corpus to keep")
    assert unsearched <= {str(s.get("id")) for s in
                          yaml.safe_load(CORPUS.read_text())["queries"]}, unsearched

    # The implication above must be able to FAIL, and after the drop nothing in the
    # corpus can make it. So the sixth label is manufactured: the first checkout doc
    # in file order under `architecture/` — a real file in this tree, one no query has
    # ever named, so it is a label that has never existed in the corpus and the
    # conditional is being asked about a case the corpus itself cannot supply — under
    # the checkout prefix, against the live list, which still names no
    # `lloyd-architecture` collection. Reported `unsearchable` is the conditional
    # firing; a label that came back `satisfied_by` here would mean the guard had
    # quietly stopped resolving the prefix, which is how the five went unnoticed for
    # four days.
    docs = sorted(p.name for p in (LLOYD_HOME / "architecture").glob("*.md"))
    assert docs, f"no checkout docs under {LLOYD_HOME / 'architecture'} to inject"
    injected_label = f"lloyd-architecture/{docs[0]}"
    corpus6 = tmp_path / "sixth-label.yaml"
    corpus6.write_text(yaml.safe_dump({"queries": [{
        "id": "sixth-checkout-label", "query": "injected", "category": "technical",
        "expect_entities": [], "expect_docs": [injected_label]}]}, sort_keys=False))
    # Asked against the deployed list with `lloyd-architecture` taken out, so the
    # conditional is exercised whether or not this box registered it (2026-11-10).
    colls_without = [c for c in colls if c["name"] != "lloyd-architecture"]
    six = _doc_label_satisfiability_report(specs_path=corpus6, collections=colls_without)
    assert [(d["query"], d["label"]) for d in six["unsearchable"]] == [
        ("sixth-checkout-label", injected_label)], six
    assert six["satisfied_by"] == [], (
        f"{injected_label} read satisfied with no collection named for the prefix, "
        "so the checkout half of the walk is not being resolved as a second root")
    # And registering the collection is the fix, not a re-label: same injected
    # corpus, one more collection, and the finding is gone through the same rule
    # #1662's whole premise rested on.
    served = _doc_label_satisfiability_report(
        specs_path=corpus6,
        collections=colls_without + [{"name": "lloyd-architecture",
                                      "root": str(LLOYD_HOME / "architecture")}])
    assert served["unsearchable"] == [], served
    assert [d["label"] for d in served["satisfied_by"]] == [injected_label], served
    # Bounded against the corpus size the way #606 insists a gold-side finding be.
    # 5 of 144 labels is a work list; 144 of 144 is an empty or broken collection
    # list, and the two must not be printable as the same sentence — a reader told
    # "every gold doc in the corpus is unreturnable" would be advised to delete the
    # gold set, which is the corpus change this item reserves for a person. A list
    # read from the wrong index, or a `store_collections` rename, trips here.
    assert len(states["unsearchable"]) <= rep["labels"] // 4, (
        f"{len(states['unsearchable'])} of {rep['labels']} labels read unsearchable "
        f"against {len(colls)} collections — past a quarter of the corpus this is a "
        "deployment fault being reported as a corpus finding, not #1599's five")


def test_the_guard_and_the_eval_agree_on_which_collections_are_deployed(tmp_path):
    """The seam between the two implementations of "is this gold returnable".

    The guard re-implements the deployed-collection read and the covering rule
    rather than importing them (the discipline at the top of this file), so the pair
    can drift: a guard that sees a collection the artifact does not green-lights a
    label the nightly then reports unreturnable, and the two instruments disagree
    about the corpus on the same night. This pins them to one answer on one fixture
    index — the only place the comparison does not also depend on the live
    deployment. The import is inside the test so this module's import-time posture
    (the guard reads the tree, never imports it) is unchanged.
    """
    import sys
    sys.path.insert(0, str(LLOYD_HOME))
    import eval.run_eval as ev

    # Roots that exist, because the pool rule walks them: a fixture pointing at
    # `/vault` would make both sides return an empty pool and every assertion about
    # a SERVED label would pass on nothing. This is the shape the live index has —
    # `subliminal` rooted at the whole vault, `knowledge` rooted inside it — which is
    # what makes a vault-relative label legal at all.
    vault = tmp_path / "vault"
    (vault / "knowledge").mkdir(parents=True)
    (vault / "knowledge" / "live-note.md").write_text("x\n")
    # A dot-prefixed directory, which qmd does not index (`parts.some(part =>
    # part.startsWith("."))` in qmd.ts) and which both sides must therefore drop
    # identically — the pool equality below is what pins that the two walks share the
    # rule, since a fixture without one would leave it untested.
    (vault / ".archived").mkdir()
    (vault / ".archived" / "old-note.md").write_text("x\n")
    db = tmp_path / "index.sqlite"
    import sqlite3
    con = sqlite3.connect(db)
    con.execute("create table store_collections (id INTEGER PRIMARY KEY, name TEXT, "
                "path TEXT, include TEXT, ignore TEXT)")
    con.executemany("insert into store_collections (name, path, include) values (?,?,?)",
                    [("knowledge", str(vault / "knowledge"), "*.md"),
                     ("subliminal", str(vault), "**/*.md")])
    con.commit()
    con.close()

    here = _deployed_collections(index_path=db)
    # Each row carries the include pattern and the ignore list beside name and root.
    # This fixture's table predates qmd's columns — it has `include`, not `pattern` —
    # so both sides must reach qmd's own default `**/*.md`, which is clause 4's
    # fallback rule read through the sqlite seam rather than through a dict literal.
    assert here == [{"name": "knowledge", "root": str(vault / "knowledge"),
                     "pattern": "**/*.md", "ignore": []},
                    {"name": "subliminal", "root": str(vault),
                     "pattern": "**/*.md", "ignore": []}], here
    # The eval reaches the index through its owner, `app.doc_corpus` — never through
    # sqlite of its own, which is what
    # `test_no_script_under_eval_opens_the_knowledge_store_file` exists to keep true.
    # So the seam to pin is guard-vs-owner: if either side's read of
    # `store_collections` changes shape, the guard can green-light a label the
    # artifact then names, and both numbers are in the same morning note.
    from app import doc_corpus
    assert doc_corpus.deployed_collections(index_path=db) == here, (
        "the guard and the module the eval reads through disagree about which "
        "collections are deployed")
    # The pool rule is duplicated on purpose (the guard's discipline), so the two
    # pools must be the same set of strings and the two verdicts the same answer on
    # the same labels — a served one and the unserved one the whole item is about.
    assert _served_paths(here) == ev.indexed_paths(here), (
        "the guard and the eval disagree about which paths a deployed collection can "
        "return, so they can disagree about the corpus on the same night")
    for label in ("knowledge/live-note.md", "live-note.md",
                  "lloyd-architecture/harness.md"):
        assert _label_returnable(label, _served_paths(here)) \
            == ev._label_returnable(label, ev.indexed_paths(here)), label
    assert _label_returnable("knowledge/live-note.md", _served_paths(here)), here
    assert not _label_returnable("lloyd-architecture/harness.md", _served_paths(here))
    # Stated as a fact about the pools and not only as their equality, because
    # equality would also hold if BOTH sides dropped everything: `live-note.md` above
    # says the pools are not empty, this says the dot-rule is the reason one file is
    # missing from them.
    assert not any("archived" in p for p in _served_paths(here)), _served_paths(here)
    # And the owner answers None, not [], for an index that is not there: `[]` would
    # assert nothing is deployed and every label in the corpus would read unreturnable.
    assert doc_corpus.deployed_collections(index_path=tmp_path / "absent.sqlite") is None


#: The five gold doc labels #1599 found unreturnable. #1662 retired them on Alan's
#: ruling — "(c) Drop or relabel the five now: the labels are the bug. File (a) as its
#: own proposal, deployed only if it measurably helps Lloyd's code-work recall" — and
#: on 2026-11-10 option (a) was taken: qmd collection `lloyd-architecture` over
#: `~/lloyd/architecture/`, joined to the recall fan-out (`vault_search.architecture:
#: both`), measured first (mrr_doc +0.061 [+0.009, +0.123] over the 79 doc-gold
#: queries; the five 0.0 -> 0.8; the 74 before them +0.011 [-0.019, +0.047]). Back in
#: `queries:` and this tuple is now the record of what was restored.
RESTORED_GOLD_LABELS_1662 = (
    ("harness-system-prompt-frozen", "lloyd-architecture/harness.md"),
    ("automod-gate-rungs", "lloyd-architecture/automod.md"),
    ("recall-doc-pool-ordering", "lloyd-architecture/retrieval.md"),
    ("qmd-embed-model-switch", "lloyd-architecture/qmd.md"),
    ("djev-rank-not-gate", "lloyd-architecture/djev.md"),
)

#: The corpus carries both notes: the 2026-09-28 retirement (history) and the
#: 2026-11-10 restoration, which must come first so a reader meets the current state.
RETIREMENT_NOTE_WHO = "checkout-doc queries: RETIRED by #1662"
RESTORATION_NOTE_WHO = "checkout-doc queries: RESTORED 2026-11-10, option (a) taken"


def test_the_five_checkout_doc_queries_are_restored_by_record_and_still_a_tripwire(
        tmp_path):
    """#1662's option (a), taken: the five are back, recorded, and the tripwire bites.

    (a) the five ids are in `queries:` with their checkout labels, and nothing else in
    the corpus is checkout-prefixed; (b) the corpus says why — the restoration note
    names the measurement and sits before the retirement note it supersedes, which
    stays as history; (c) the tripwire is unchanged in purpose: a checkout-prefixed
    label with no collection behind it is a finding, and registering the collection is
    what clears an existing doc while a name no root holds stays dead.
    """
    raw = CORPUS.read_text()
    specs = yaml.safe_load(raw)["queries"]
    by_id = {str(s.get("id")): s for s in specs}
    labels = {str(d) for s in specs for d in (s.get("expect_docs") or [])}

    missing = [qid for qid, _ in RESTORED_GOLD_LABELS_1662 if qid not in by_id]
    assert missing == [], f"{missing} are not in {CORPUS} though option (a) was taken"
    for qid, label in RESTORED_GOLD_LABELS_1662:
        assert label in [str(d) for d in by_id[qid].get("expect_docs") or []], (qid, label)
    checkout_labels = sorted(d for d in labels if any(
        d.startswith(prefix) for prefix in CHECKOUT_LABEL_ROOTS))
    assert checkout_labels == sorted(label for _, label in RESTORED_GOLD_LABELS_1662), (
        f"checkout-prefixed labels beyond the five restored: {checkout_labels}")

    assert RESTORATION_NOTE_WHO in raw and RETIREMENT_NOTE_WHO in raw
    assert raw.index(RESTORATION_NOTE_WHO) < raw.index(RETIREMENT_NOTE_WHO), (
        "the restoration note must precede the retirement it supersedes")
    absent = [b for b in (label.rsplit("/", 1)[-1]
                          for _, label in RESTORED_GOLD_LABELS_1662)
              if not (LLOYD_HOME / "architecture" / b).is_file()]
    assert absent == [], f"{absent}: a restored label names no checkout doc"
    assert ({label.rsplit("/", 1)[-1] for _, label in RESTORED_GOLD_LABELS_1662}
            == set(CHECKOUT_DOCS_REQUIRED)), CHECKOUT_DOCS_REQUIRED

    served_doc = sorted(p.name for p in (LLOYD_HOME / "architecture").glob("*.md"))
    assert served_doc, f"{LLOYD_HOME / 'architecture'} has no docs to inject"
    corpus_x = tmp_path / "tripwire.yaml"
    corpus_x.write_text(yaml.safe_dump({"queries": [
        {"id": "re-added", "query": "q", "category": "technical",
         "expect_entities": [], "expect_docs": [f"lloyd-architecture/{served_doc[0]}"]},
        {"id": "never-written", "query": "q", "category": "technical",
         "expect_entities": [], "expect_docs": ["lloyd-architecture/no-such-doc.md"]},
        {"id": "served", "query": "q", "category": "technical",
         "expect_entities": [], "expect_docs": ["knowledge/"]},
    ]}, sort_keys=False))
    colls = _deployed_collections()
    assert colls, "no deployed collection list readable; the tripwire has no denominator"
    colls_without = [c for c in colls if c["name"] != "lloyd-architecture"]
    rep = _doc_label_satisfiability_report(specs_path=corpus_x, collections=colls_without)
    fired = {d["query"] for k in ("unsearchable", "dead") for d in rep[k]}
    assert fired == {"re-added", "never-written"}, rep
    assert [d["query"] for d in rep["satisfied_by"]] == ["served"], rep
    fixed = _doc_label_satisfiability_report(
        specs_path=corpus_x,
        collections=colls_without + [{"name": "lloyd-architecture",
                                      "root": str(LLOYD_HOME / "architecture")}])
    assert "re-added" not in {d["query"] for k in ("unsearchable", "dead")
                              for d in fixed[k]}, fixed
    assert "never-written" in {d["query"] for d in fixed["dead"]}, fixed


def test_no_gold_query_scores_a_doc_leg_no_deployed_collection_can_answer():
    """#1662 clause 1: the gold set carries no `expect_docs` label a deployed
    collection could never return — run through the instrument's own predicate, not
    the guard's private copy of it.

    The guard elsewhere in this file re-implements the collection read and the
    covering rule so it cannot be green by agreeing with the code it guards, and that
    split is pinned against itself by
    `test_the_guard_and_the_eval_agree_on_which_collections_are_deployed`. This node is
    deliberately the opposite: `eval/run_eval.py::gold_docs_unreturnable` is the
    function whose output the nightly artifact prints, so the acceptance is measured on
    it, against `app.doc_corpus.deployed_collections()` — the live list, the same one
    the artifact names as its denominator. The two readings agreeing on the live corpus
    is the whole point of having both.

    `gold_docs_unreturnable` reads gold off each record's `expected.docs`, the way
    `anchorless_queries` and `gold_bearing_rates` do, so the records built here
    normalise `expect_docs` into that shape rather than feeding the function a key it
    ignores.

    An unreadable index SKIPS this node and prints no verdict. It does not pass:
    `deployed_collections()` answers None precisely so that "the index would not
    open" cannot be filed as "every label is returnable", which is the same three-state
    discipline the artifact keeps for `gold_doc_unreturnable: null`.
    """
    import eval.run_eval as ev
    from app import doc_corpus

    colls = doc_corpus.deployed_collections()
    if colls is None:
        pytest.skip(
            "no deployed qmd collection list could be read: the returnability of a "
            "gold label is a fact about the deployment, and a corpus asserted clean "
            "against an unreadable index would be a clean bill printed by the thing "
            "that could not read it")
    assert colls, "an empty collection list is not a deployment to check against"

    specs = yaml.safe_load(CORPUS.read_text())["queries"]
    records = [{"id": s.get("id"), "expected": {"docs": list(s.get("expect_docs") or [])}}
               for s in specs]
    assert records, f"{CORPUS} carries no queries to check"
    bad = ev.gold_docs_unreturnable(records, colls)
    found = {(b["query"], b["label"]) for b in bad}
    # Only the two #4575 labels are allowed, and only while the hole is open: an
    # unexpected label is a permanent doc miss, and one that has STOPPED being a miss
    # is a tolerance that should have been deleted when #4276 indexed `plans/`.
    assert found - GOLD_LABELS_AWAITING_A_COLLECTION == set(), (
        f"{len(found - GOLD_LABELS_AWAITING_A_COLLECTION)} gold labels no deployed "
        "collection can return and nobody has ruled on: "
        + "; ".join(f"{q} <- {l}"
                    for q, l in sorted(found - GOLD_LABELS_AWAITING_A_COLLECTION))
        + ". Each is a permanent doc miss: the query scores 0 on the document leg "
        "however good retrieval gets, so it drags doc_hit_rate, doc_recall_avg, "
        "mrr_doc and ndcg10 as a standing penalty and a trend can never clear it")
    assert GOLD_LABELS_AWAITING_A_COLLECTION - found == set(), (
        f"{sorted(GOLD_LABELS_AWAITING_A_COLLECTION - found)} is declared awaiting a "
        "collection but the deployed set can return it now: delete the tolerance. "
        "#4276 indexing `plans/` is the event that reddens this, and a stale "
        "tolerance is how a guard starts reading zero again")

    # The check must be able to fail. `[]` is also what a rule that matches nothing,
    # or a pool walk that found no paths, prints — so the same call is given one
    # record it must name: a retired checkout label, which is the exact string #1662
    # removed and the exact string `lloyd-architecture/harness.md` that no vault-rooted
    # collection serves.
    pool = ev.indexed_paths(colls)
    assert pool, "the deployed collections yielded no paths, so nothing below is a test"
    # Since 2026-11-10 `lloyd-architecture` is deployed and the five labels it serves
    # are back in the corpus, so the injection runs over the deployment WITHOUT it:
    # the same string is unreturnable there, and the restored rows must not be named.
    colls_without = [c for c in colls if c["name"] != "lloyd-architecture"]
    named = ev.gold_docs_unreturnable(
        [r for r in records if not any(str(d).startswith("lloyd-architecture/")
                                       for d in r["expected"]["docs"])]
        + [{"id": "injected-checkout-label",
            "expected": {"docs": ["lloyd-architecture/harness.md"]}}], colls_without)
    # The two declared #4575 labels ride along in those records — `plans/` is served
    # by no deployment, `lloyd-architecture` in it or not — so the control is about
    # the injected row alone.
    assert ({(n["query"], n["label"]) for n in named}
            - GOLD_LABELS_AWAITING_A_COLLECTION) == {
                ("injected-checkout-label", "lloyd-architecture/harness.md")}, named

    # ...and one it must not: a label copied straight out of the live pool. Without
    # this the injection above could be satisfied by a predicate that calls everything
    # unreturnable, which is the failure #1599's first draft actually had (it called 12
    # queries unreturnable off a `Path.exists()` test over substring labels, on a corpus
    # of the 86 queries the file held then).
    good = sorted(pool)[0]
    assert ev.gold_docs_unreturnable(
        [{"id": "injected-served-label", "expected": {"docs": [good]}}], colls) == [], (
        f"{good} was taken from the pool the check itself was given, so the rule is "
        "not reading that pool")


def test_the_gold_file_states_the_size_it_actually_has(tmp_path):
    """#1662 clause 5: the header's stated query count equals the count the file
    carries.

    The note #1354 left said "81 -> 86 queries ... DO NOT COMPARE ABSOLUTE VALUES
    ACROSS THIS POINT" beside the five queries it had just added. Retiring them makes
    that sentence a lie in two directions at once — the size is 81 again and the
    discontinuity it warns about is now the wrong one — and a stale size line is worse
    than none, because the next reader trusts the number instead of counting. So the
    count is asserted against the file rather than against a constant: this node passes
    at 81 today and at 82 whenever a query is added, and fails on the day the line and
    the file disagree, which is the only thing that makes the line worth keeping.

    The #1748 label-policy prose is asserted in the same read, because the edit that
    rewrites a header is the edit that casually deletes the paragraph above it.
    """
    stated, actual = _gold_header_size()
    assert stated is not None, (
        f"{CORPUS} carries no '# GOLD SET SIZE:' line; the header's count is where a "
        "reader gets the denominator before they count, and #1662 is the reason it has "
        "to be re-measured rather than re-copied")
    assert stated == actual, (
        f"the gold header states {stated} queries and the file carries {actual}")

    raw = CORPUS.read_text()
    after = raw.split("# GOLD SET SIZE:", 1)[1].split("\nqueries:", 1)[0]
    assert "DO NOT COMPARE ABSOLUTE VALUES" in after, (
        "the size line carries no do-not-compare warning, so a reader comparing "
        "tonight's doc means with 2026-09-27's has nothing telling them the "
        "denominator moved")
    assert "1662" in after, (
        "the discontinuity is not attributed to the change that caused it")
    assert "LABEL POLICY (#1748)" in raw, (
        "the one-way ratchet on gold label shape was dropped with the size note; it is "
        "what stops an unreturnable label being widened until it passes")

    # Must be able to fail, three ways a stale line actually goes stale: the count
    # left behind by a query added elsewhere, the line deleted outright, and a
    # do-not-compare note dropped while the number survives. Each is asserted on a
    # copy, because the file itself is the thing under test.
    stale = raw.replace(f"# GOLD SET SIZE: {stated} queries",
                        f"# GOLD SET SIZE: {stated + 1} queries", 1)
    assert _gold_header_size(_write_text(tmp_path, "stale.yaml", stale)) \
        == (stated + 1, actual)
    gone = raw.replace(f"# GOLD SET SIZE: {stated} queries", "# GOLD SET SIZE: ?", 1)
    assert _gold_header_size(_write_text(tmp_path, "unreadable.yaml", gone))[0] is None
    # The warning assertion above can only fail if the region it reads is the size
    # block and not the whole header — an earlier note at the top of this file carries
    # the same all-caps phrase, and a slice that ran to the end of the file would find
    # that one instead. So the slice is calibrated: it starts at the size marker, ends
    # at the body, and is a small fraction of the file.
    assert after.startswith(f" {stated} queries"), after[:80]
    assert "\nqueries:" not in after and len(after) < len(raw) // 4, (
        f"the size block was read over {len(after)} of {len(raw)} chars, so the "
        "do-not-compare phrase it found may be some other note's")
    missing_line = "\n".join(ln for ln in raw.splitlines()
                             if not ln.startswith("# GOLD SET SIZE: "))
    assert _gold_header_size(_write_text(tmp_path, "nolines.yaml", missing_line)) \
        == (None, actual), "a file with no size line must read as None, not as 0"


def _write_text(tmp_path: Path, name: str, text: str) -> Path:
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def _gold_header_size(path: Path = CORPUS) -> tuple:
    """(the count the header states, the count of `- id:` entries), or (None, n)."""
    raw = path.read_text()
    body = raw.split("\nqueries:", 1)
    actual = sum(1 for ln in (body[1] if len(body) > 1 else raw).splitlines()
                 if ln.startswith("  - id:"))
    for ln in raw.splitlines():
        if ln.startswith("# GOLD SET SIZE: "):
            head = ln.split("# GOLD SET SIZE: ", 1)[1].split(" ")[0]
            return (int(head) if head.isdigit() else None), actual
    return None, actual

# ── #1748: the gold LABEL shape is a one-way ratchet, not a whole-file rule ───
#
# #1662's clause 4 asked that EVERY `expect_docs` entry in this corpus contain a
# `/` and a `.md` basename. That is false of the file and was false before #1662
# existed: 23 of its labels are substrings, and the file's own schema line says
# "expect_docs: substrings any of which should appear in returned document paths".
# Narrowing them onto single documents would move `doc_hit_rate`, `doc_recall_avg`,
# `mrr_doc` and `ndcg10` in one step — the meaning of the metric, not a defect
# fix — so no diff can satisfy that literal without doing #1662's unrelated work.
# What the clause was FOR is the ratchet below: a round that finds a query
# unreturnable must not be able to "fix" it by widening its gold label to a
# substring, so the substring-shaped set is pinned as of #1662 and may only
# SHRINK. The 23 stay legal; a new one, or an old one re-pointed onto a
# substring, is what reddens.

_GOLD_YAML = Path(__file__).resolve().parents[1] / "eval" / "vault_recall_queries.yaml"

#: Every substring-shaped `expect_docs` label on 2026-09-28, before any part of
#: #1662 landed (`git log efcee660 -- eval/vault_recall_queries.yaml` carries none
#: of that item's work, and the corpus one-liner prints the same 86 queries / 23
#: labels this frozenset was generated from). The set may shrink — narrowing one
#: of these onto a single document is fine, and the same commit that does it
#: deletes its entry here — and may never gain a member by any other edit.
_PRE_1662_SUBSTRING_SHAPED_GOLD_LABELS = frozenset({
    "backlog-overview -> backlog/",
    "entity-resolution-sweep -> autonomy/48-entity-resolution",
    "entity-resolution-sweep -> skills/entity-resolution-sweep",
    "inner-voice -> inner_voice",
    "inner-voice -> lloyd/inner_voice",
    "kg-maintenance-tasks -> autonomy/24-",
    "kg-maintenance-tasks -> autonomy/48-",
    "kg-maintenance-tasks -> autonomy/51-",
    "kg-maintenance-tasks -> autonomy/67-",
    "kg-maintenance-tasks -> autonomy/74-",
    "nightly-reflection -> autonomy/39-",
    "nightly-reflection -> autonomy/42-",
    "nightly-reflection -> nightly-reflection",
    "qmd -> qmd",
    "qwen38-local-serving -> hybrid-gdn-qsa-inference-serving",
    "qwen38-local-serving -> qwen38-27b-local-24gb",
    "qwen38-local-serving -> qwen38-flash-next-engram",
    "robotics-projects -> GR00T",
    "robotics-projects -> robot",
    "robotics-projects -> robotics",
    "tgs-rag-state -> 363-implement-tgs-rag",
    "tgs-rag-state -> neuro-symbolic-rag",
    "tgs-rag-state -> tgs-rag",
})


def _gold_label_pairs(path: Path = _GOLD_YAML) -> set:
    """Every `query id -> expect_docs label` pair the corpus asserts."""
    import yaml

    queries = yaml.safe_load(path.read_text())["queries"]
    return {f"{q['id']} -> {d}" for q in queries for d in (q.get("expect_docs") or [])}


def _substring_shaped_gold_labels(pairs: set) -> set:
    """The pairs whose label is a substring rather than a named document.

    The predicate is #1662's clause-4 literal inverted: a label names one document
    iff it carries a `/` and its basename ends in `.md`. Kept in this file rather
    than imported so the ratchet cannot be disarmed by editing the scorer.
    """
    return {p for p in pairs
            if "/" not in p.split(" -> ", 1)[1]
            or not p.split(" -> ", 1)[1].rsplit("/", 1)[-1].endswith(".md")}


def _gold_label_ratchet_violations(pairs: set) -> tuple:
    """`(grown, narrowed)` for one corpus's label pairs — the ratchet's two halves.

    Pure over a pair set so the failure modes can be exercised on a synthetic
    corpus without touching the real one, which is what makes clause 3 checkable:
    an instrument whose only passing state is the current file has not been shown
    to be able to fail.
    """
    shaped = _substring_shaped_gold_labels(pairs)
    grown = sorted(shaped - _PRE_1662_SUBSTRING_SHAPED_GOLD_LABELS)
    narrowed = sorted(_PRE_1662_SUBSTRING_SHAPED_GOLD_LABELS - shaped)
    return grown, narrowed


def test_no_gold_label_was_widened_into_a_substring_to_pass_the_returnability_guard():
    """#1748 clauses 2 and 3: the substring-shaped label set is one-way.

    Two directions, both must be able to fail, because the failure this ratchet
    exists to prevent is a round that meets an unreturnable gold label and
    *widens* it — which turns a doc miss into a doc hit while looking like a
    label-quality improvement:

    * **Grow:** any substring-shaped label that is not one of the pinned 23 — a
      new query given `qmd`-style gold, or a pinned label re-pointed onto a
      substring — reddens the first assert.
    * **Narrow without editing the pin:** a pinned label replaced by a named
      document (legitimate work) reddens the second assert until the same commit
      deletes its entry from the frozenset, which is what keeps the pinned set
      from silently rotting into a list of labels the corpus no longer carries.
    """
    grown, narrowed = _gold_label_ratchet_violations(_gold_label_pairs())
    assert not grown, (
        f"{len(grown)} new substring-shaped expect_docs label(s): {grown[:5]} — a "
        "label added after #1662 must name one document (`<dir>/<name>.md`); "
        "widening gold is how an unreturnable query starts passing as retrieved")

    assert not narrowed, (
        f"{len(narrowed)} pinned pre-#1662 label(s) are no longer in the corpus: "
        f"{narrowed[:5]} — narrowing a legacy substring label onto a document is "
        "allowed, but delete its entry from "
        "_PRE_1662_SUBSTRING_SHAPED_GOLD_LABELS in the same commit, and expect "
        "doc_hit_rate/doc_recall_avg/mrr_doc/ndcg10 to move at that point")


def _gold_header(text: str) -> str:
    """The leading comment block of a gold-file text, up to its first data line."""
    lines = text.split("\n")
    end = next((i for i, ln in enumerate(lines)
                if ln.strip() and not ln.lstrip().startswith("#")), len(lines))
    return "\n".join(lines[:end])


def _expect_docs_block(header: str) -> str:
    """The `expect_docs:` schema entry and its continuation lines, nothing else.

    Scoped to this one entry on purpose: a guard that greps the whole comment
    region is satisfied by any sentence that happens to contain the words, which is
    the weakness #1748's own review left as an advisory on the first version of
    this pin.
    """
    lines = header.split("\n")
    start = next((i for i, ln in enumerate(lines)
                  if ln.lstrip().lstrip("#").strip().startswith("expect_docs:")), None)
    if start is None:
        return ""
    out = [lines[start]]
    for ln in lines[start + 1:]:
        body = ln.lstrip()
        if not body.startswith("#"):
            break
        # Indent is counted AFTER the leading `#`, since every comment line has zero
        # spaces before it. Schema keys sit at `#   key:`; continuations are deeper.
        after = body[1:]
        indent = len(after) - len(after.lstrip())
        if indent <= 3 and ":" in after.strip().split(" ")[0]:
            break
        out.append(ln)
    return "\n".join(out)


def _gold_header_problems(text: str) -> list:
    """Every way a gold-file header fails to carry the #1748 label policy.

    Pure over the file's text, for the same reason `_gold_label_ratchet_violations`
    is: an instrument whose only passing state is today's file has not been shown
    able to fail, and the specific state this has to reject is one where the policy
    EXISTS but the schema line above it still reads as a free pass — which is
    exactly what `eval/vault_recall_queries.yaml` looked like after the first #1748
    landing, and the reason the clause was re-offered.

    Three checks, all of them about a reader who stops at the `expect_docs:` line:
    the match rule there has to disclaim itself, the label rule has to name one
    document and the shrinking pinned set, and the count the prose quotes has to be
    the count the guard pins AND the count the corpus actually carries.
    """
    import re

    problems: list[str] = []
    block = _expect_docs_block(_gold_header(text))
    if not block:
        return ["the header has no `expect_docs:` schema entry"]
    # Flatten comment-by-comment: joining raw lines leaves each line's `#` marker in
    # the prose, and a sentence wrapped across two lines stops matching anything
    # (measured — "must name one # document").
    flat = " ".join(ln.lstrip().lstrip("#").strip()
                    for ln in block.split("\n")).lower()

    # 1. The licence itself. Split at the policy marker: what is ABOVE it is the
    #    only prose a reader of the schema line alone ever sees.
    above, sep, below = flat.partition("label policy")
    if not sep:
        problems.append("the expect_docs entry states no LABEL POLICY")
        below = ""
    if "not a licence" not in above and "not a license" not in above:
        problems.append(
            "the match rule at the expect_docs: line still licenses a substring — "
            "it must say in its own sentence that it scores a label rather than "
            "permitting one")

    # 2. What the policy has to promise, in the policy's own prose.
    for needle, what in (
            ("name one document", "a new label must name one document"),
            ("legacy", "the 23 are legacy exceptions, not a precedent"),
            ("pinned", "the legacy set is a pinned set"),
            ("shrink", "the pinned set may shrink"),
            ("never grow", "the pinned set may never grow")):
        if needle not in below:
            problems.append(f"the label policy does not state: {what}")

    # 3. The quoted count against the two instruments that carry it. A header
    #    saying 23 over a guard pinning 24 is a second instrument disagreeing with
    #    the first, and the old pin's `"23" in header` — a substring match over the
    #    whole comment region — could not tell those apart.
    counts = {int(n) for n in re.findall(
        r"(?<![\w.#-])(\d+)\s+(?:labels?\b|substrings?\b)", below)}
    pinned = len(_PRE_1662_SUBSTRING_SHAPED_GOLD_LABELS)
    in_corpus = len(_substring_shaped_gold_labels(_gold_label_pairs()))
    if counts != {pinned}:
        problems.append(
            f"the policy quotes {sorted(counts) or 'no'} legacy label count(s); "
            f"the guard pins {pinned}")
    if pinned != in_corpus:
        problems.append(
            f"the guard pins {pinned} legacy labels but the corpus carries "
            f"{in_corpus} — the ratchet and its fixture disagree")
    return problems


_HEADER_BEFORE_1748 = """\
#   expect_docs: substrings any of which should appear in returned document paths
#     (relative to ~/obsidian/) — at least one match counts as a hit
"""

_HEADER_POLICY_BENEATH_A_BARE_LICENCE = """\
#   expect_docs: substrings any of which should appear in returned document paths
#     (relative to ~/obsidian/) — at least one match counts as a hit
#     LABEL POLICY (#1748), which that match rule does not state: a NEW or
#     RE-POINTED expect_docs label must name one document — a path with a `/` and
#     a `.md` basename, e.g. `knowledge/foo.md`. The 23 labels that predate #1662
#     and are bare substrings (qmd -> qmd, robotics-projects -> robot, …) are
#     legacy: they stay legal only as the pinned set in
#     tests/test_eval_corpus_guard.py::_PRE_1662_SUBSTRING_SHAPED_GOLD_LABELS,
#     which that guard holds may SHRINK and may NEVER GROW.
"""


def test_the_gold_header_states_the_ratchet_instead_of_licensing_any_substring():
    """#1748 clause 4: the file's own schema line must not read as a free pass.

    `expect_docs: substrings any of which should appear in returned document
    paths` is still true of retrieval semantics and stays, but it is the MATCH
    rule, and until now it stood at `:12` as the whole of what a reader of that
    line sees while the label rule sat underneath it. The next round adds a
    substring for that reason, and only the ratchet catches it — after that round
    has committed and re-scored the trend. So the disclaimer lives in the match
    rule's own sentence now, and this node reads the header the way that reader
    does: the `expect_docs:` entry and nothing else.
    """
    problems = _gold_header_problems(_GOLD_YAML.read_text())
    assert problems == [], problems


def test_the_gold_header_guard_reddens_on_a_header_that_only_borrows_the_policy():
    """Clause 4's fail-both-ways half: the guard must reject the two headers that
    shipped before this, not merely pass the one that ships now.

    `_HEADER_BEFORE_1748` is the entry as it stood before #1748 touched it, and
    `_HEADER_POLICY_BENEATH_A_BARE_LICENCE` is verbatim the entry this round
    replaced — policy present, count correct, and the schema line above it still an
    unqualified licence. Both must produce the licence problem: that is the state
    the clause was re-offered over, and a node that only asserted the current
    file's prose could not have distinguished it from a fix.
    """
    bare = _gold_header_problems(_HEADER_BEFORE_1748)
    assert any("label policy" in p for p in bare), bare
    assert any("licenses a substring" in p for p in bare), bare

    borrowed = _gold_header_problems(_HEADER_POLICY_BENEATH_A_BARE_LICENCE)
    assert borrowed == [
        "the match rule at the expect_docs: line still licenses a substring — "
        "it must say in its own sentence that it scores a label rather than "
        "permitting one"], borrowed


def test_the_gold_header_guard_reddens_when_the_quoted_count_drifts():
    """Clause 4's third check, made falsifiable: prose that quotes a count the
    guard no longer pins is a problem, and so is a guard pinning a count the corpus
    does not carry.

    The count is rewritten in the fixture header rather than the frozenset, so the
    disagreement is created in exactly one of the two instruments the assert names.
    """
    drifted = _HEADER_POLICY_BENEATH_A_BARE_LICENCE.replace(
        "The 23 labels", "The 24 labels")
    problems = _gold_header_problems(drifted)
    assert any("quotes [24]" in p and "pins 23" in p for p in problems), problems

    empty = _gold_header_problems(_HEADER_POLICY_BENEATH_A_BARE_LICENCE.replace(
        "The 23 labels", "These legacy labels"))
    assert any("no legacy label count" in p for p in empty), empty


def test_the_gold_label_ratchet_reddens_on_a_new_substring_label():
    """#1748 clause 3, grow direction: an injected substring-shaped label is `grown`.

    `brand-new-query -> some-slug` is exactly what a round under pressure writes
    when a gold path turns out not to be returnable, and it is legal under the
    file's match rule — which is the whole reason the ratchet has to be the guard.
    """
    grown, narrowed = _gold_label_ratchet_violations(
        _gold_label_pairs() | {"brand-new-query -> some-slug"})
    assert grown == ["brand-new-query -> some-slug"], grown
    assert narrowed == [], narrowed


def test_the_gold_label_ratchet_reddens_when_a_pinned_label_narrows_unpinned():
    """#1748 clause 3, narrow direction: a pinned label pointed at a document, with
    the pinned frozenset left untouched, is `narrowed` — and stays legal once the
    pin is edited in the same change.
    """
    pairs = _gold_label_pairs()
    pinned = sorted(_PRE_1662_SUBSTRING_SHAPED_GOLD_LABELS)[0]
    qid, _ = pinned.split(" -> ", 1)
    narrowed_away = (pairs - {pinned}) | {f"{qid} -> knowledge/some-doc.md"}
    grown, narrowed = _gold_label_ratchet_violations(narrowed_away)
    assert grown == [], grown
    assert narrowed == [pinned], narrowed

    # The same corpus is legal once the pin is edited in the same change, which is
    # the sanctioned route: narrow the label, drop its entry from the frozenset.
    rest = _PRE_1662_SUBSTRING_SHAPED_GOLD_LABELS - {pinned}
    shaped_after = _substring_shaped_gold_labels(narrowed_away)
    assert sorted(shaped_after - rest) == [] and sorted(rest - shaped_after) == [], (
        sorted(shaped_after ^ rest))


# ---------------------------------------------------------------------------
# #3076: a label's collection has to be one the RECALL ASKS FOR, not merely one the
# index serves.
#
# The side-index A/B published at `eval/measurements/lloyd-architecture-ab-2026-10-20.md`
# built an arm whose qmd config declared `lloyd-architecture` rooted at
# `~/lloyd/architecture` (36 docs, 997 chunk vectors, `qmd --index arm ls
# lloyd-architecture` lists all 36, and a query restricted to that collection returns
# them). Scored through the real document leg, ten probe queries over those same 36
# documents came back 0.0 on every metric — on the arm exactly as on the control. The
# collection was deployed, the documents were embedded and retrievable, and the recall
# still never returned one, because `agent_mcp/vault.py:1007` sends
# `list(VAULT_SEGMENTS) + extra` as the payload's `collections:` and `VAULT_SEGMENTS`
# (:86-89) is the eleven vault segments. `app/doc_corpus.py::deployed_collections` reads
# the index's own `store_collections` table, which is a WIDER set than the one the
# retriever names: on the live index of 2026-10-20 the index serves 14 and the recall
# names 11, and `autonomy-runs`, `sessions` and `subliminal` are the three the daemon
# holds without the unrestricted search ever asking for them.
#
# So every returnability check that reads `store_collections` — including
# `eval/run_eval.py::gold_docs_unreturnable`, whose output the artifact prints as
# `gold_doc_unreturnable` — calls a label returnable when the retriever cannot request
# it. A gold label rooted at `subliminal/` would be counted available, score 0 forever,
# and read as a retrieval miss. That is #1599's permanent-miss shape arriving through a
# door the #1662 guard cannot see, and it is why the trial's arm could measure zero on
# its gain leg and look like a verdict.
RECALL_SEGMENT_SOURCE = ROOT / "agent_mcp" / "vault.py"

#: Collections the qmd index serves that the recall's unrestricted document leg never
#: names in its `collections:` list. Each is indexed on purpose and reaches an answer
#: another way: `sessions` is chat transcripts, which the recall asks for only as the
#: episodic floor (`agent_mcp/vault.py:320` `RECALL_EPISODIC_FLOOR`, gated by
#: `retrieval.recall.episodic_floors`), a route that pins one row per floor and is not a
#: lane a document label can be scored on; `subliminal` re-indexes the vault for the
#: background pass; `autonomy-runs` is run output. A gold label rooted at one of these is
#: a permanent doc miss and must be named here or the corpus gains one quietly. When the
#: owed ruling on #3076 deploys `lloyd-architecture`, its name has to join
#: `VAULT_SEGMENTS` in the same change — deploying it in qmd's config alone puts it in
#: this set, which is what
#: `test_a_collection_deployed_but_not_named_leaves_its_label_unreachable` pins.
COLLECTIONS_INDEXED_BUT_NOT_RECALLED = {"autonomy-runs", "sessions", "subliminal"}

#: The mirror of that set, and the smaller of the two by design: names the recall's
#: unrestricted list asks the daemon for while the index still serves nothing under
#: them. `plans` joined `VAULT_SEGMENTS` on 2026-11-24 (#4276) ahead of its qmd
#: collection, because the collection is a person's edit to the daemon's own
#: `~/.config/qmd/index.yml` plus `qmd update && qmd embed`, and the point of landing
#: the name first is that the recall is ready the moment the block exists. qmd answers
#: such a name with HTTP 200 and no rows (#3160, measured 2026-10-22), so the cost
#: while it stands is one dead name in the collection list, which is what the
#: `absent` check below was written to notice. A pending name the index DOES serve is
#: not an allowance — it is #3076's arm read backwards — so the node that uses this set
#: asserts the intersection is empty rather than trusting the comment. When the owed
#: live step lands `plans`, this set goes empty in the same change that edits
#: `agent-services/conf/qmd-index.yml`.
RECALLED_BUT_NOT_YET_INDEXED: set = set()  # plans indexed 2026-11-26 (#4276)


def _vault_segments_literal() -> set:
    """The collection names `vault_recall`/`vault_search` put in the qmd payload.

    Read off `agent_mcp/vault.py`'s source by AST, not imported: this file's standing
    discipline (`:1567-1573`) is that a guard may not be green by agreeing with the code
    it guards, and importing `VAULT_SEGMENTS` would let a rename in that module silently
    rename this guard's expectation with it. Parsing keeps the literal in one place while
    still failing if the assignment is deleted or stops being a list of strings.
    """
    import ast

    tree = ast.parse(RECALL_SEGMENT_SOURCE.read_text())
    for node in ast.walk(tree):
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and getattr(node.targets[0], "id", None) == "VAULT_SEGMENTS"):
            return {e.value for e in node.value.elts if isinstance(e, ast.Constant)}
    raise AssertionError(
        f"no `VAULT_SEGMENTS = [...]` literal in {RECALL_SEGMENT_SOURCE}: the guard has "
        "no denominator, and a corpus silently unchecked against a renamed list is the "
        "failure this node exists to catch")


def _recall_named_collections() -> set:
    """`VAULT_SEGMENTS` as `vault_search.architecture` leaves it at import (2026-11-10).

    The literal is read by AST as before; the config key and the checkout collection's
    name are read off config.yaml and the source the same way, never imported. `both`
    (the deployed value) adds `lloyd-architecture` beside the vault's `architecture`;
    `repo` swaps one for the other; `vault` is the literal unchanged.
    """
    import ast

    named = set(_vault_segments_literal())
    repo_name = None
    for node in ast.walk(ast.parse(RECALL_SEGMENT_SOURCE.read_text())):
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and getattr(node.targets[0], "id", None) == "REPO_ARCHITECTURE_COLLECTION"):
            repo_name = node.value.value
    assert repo_name, f"no REPO_ARCHITECTURE_COLLECTION literal in {RECALL_SEGMENT_SOURCE}"
    mode = str(((yaml.safe_load((ROOT / "config.yaml").read_text()) or {})
                .get("vault_search") or {}).get("architecture") or "vault").lower()
    if mode == "both":
        named.add(repo_name)
    elif mode == "repo":
        named.discard("architecture")
        named.add(repo_name)
    return named


def _label_root(label: str):
    """The collection a label is rooted at, or None for a bare-basename label — the same
    split the scorer's substring test (`run_eval.py:478-486`) makes against the
    `<collection>/<rel>` paths qmd returns."""
    return label.split("/", 1)[0] if "/" in label else None


def _labels_the_recall_cannot_request(pairs: set, named: set) -> list:
    """`query id -> label` pairs whose root is a collection the recall does not name.

    The one predicate both the corpus check and its mutation test call, so neither can
    drift from the other: a guard that re-implements its own negative in the test is a
    guard that cannot fail.
    """
    return sorted((qid, lab) for qid, lab in (p.split(" -> ", 1) for p in pairs)
                  if _label_root(lab) is not None and _label_root(lab) not in named)


def test_no_gold_label_names_a_collection_the_recall_never_requests():
    """#3076: every rooted gold label lives under a collection `vault_recall` names, and
    every name the recall asks for is one the index serves.

    The property fails in both directions and each is a different bug. A rooted label
    outside the recall's list is a permanent doc miss no amount of retrieval quality can
    clear — the arm of the trial above, seen from the corpus side. A name in the recall's
    list that the index does not serve is the mirror: the payload asks for a collection
    that holds nothing, and every real collection shares its candidate quota.
    """
    assert len(_vault_segments_literal()) == 12, (
        "this node's claim about the twelve vault segments and its read of "
        "`VAULT_SEGMENTS` have to be re-read together, not re-literalled")
    named = _recall_named_collections()
    assert "lloyd-architecture" in named and len(named) == 13, (
        f"the recall names {sorted(named)}; on 2026-11-10 `vault_search.architecture: "
        "both` made it the eleven vault segments plus the checkout's docs, and #4276 put "
        "`plans` in the literal on 2026-11-24, which is the twelfth")

    pairs = _gold_label_pairs()
    rooted = [lab for _, lab in (p.split(" -> ", 1) for p in pairs)
              if _label_root(lab) is not None]
    assert rooted, f"{CORPUS} carries no rooted doc label — check the corpus loaded"
    unrecalled = _labels_the_recall_cannot_request(pairs, named)
    assert unrecalled == [], (
        f"{unrecalled}: the label is rooted at a collection the recall never asks the "
        "daemon for, so the query scores 0 on the document leg forever. Either the label "
        "belongs under a named segment, or the collection joins VAULT_SEGMENTS in the "
        "same change — deploying it in qmd's config alone does not make it retrievable "
        "(#3076, eval/measurements/lloyd-architecture-ab-2026-10-20.md)")

    served = {c["name"] for c in _deployed_collections()}
    assert served, "the index reports no collections at all; the subset check is vacuous"
    absent = sorted(named - served - RECALLED_BUT_NOT_YET_INDEXED)
    assert absent == [], (
        f"{absent}: the recall asks for a collection the qmd index does not serve, so the "
        "ask is dead weight in every unrestricted search's collection list")
    # The pending set is an allowance, not a shrug: it only buys time for a name the
    # index genuinely lacks. A name listed as pending that the index DOES serve has no
    # reason to be pending, and leaving it here would silence the check above for it.
    stale_pending = sorted(RECALLED_BUT_NOT_YET_INDEXED & served)
    assert stale_pending == [], (
        f"{stale_pending} is in RECALLED_BUT_NOT_YET_INDEXED but the index already serves "
        "it — drop it from the set, or the `absent` check stops covering a real name")
    gap = served - named
    assert gap == COLLECTIONS_INDEXED_BUT_NOT_RECALLED, (
        f"the index serves {sorted(gap)} that the recall does not name, and the "
        "documented set says otherwise. A new one is a scoped-only collection no gold "
        "label may be rooted at; a removed one means the recall grew a segment, which "
        "changes the denominator of every doc-leg number in the trend")


def test_a_collection_deployed_but_not_named_leaves_its_label_unreachable():
    """The check has to be able to fail, and what fixes it is the recall's list.

    One injected corpus, two labels under the same collection name: the name deployed but
    not named by the recall (the trial's arm, exactly) and the name both deployed and
    named (what an option-(a) deploy has to look like to do any good). A rule that
    reported both rows, or neither, would be describing the deployment rather than
    retrieval, and the trial would still be reading its own zero as a verdict.
    """
    served = {c["name"] for c in _deployed_collections()}
    assert served, "no deployed collection list to inject against"
    # Re-read 2026-11-10: the ruling on #3076 deployed the two-change option — the
    # collection in qmd's config AND its name in the recall's list. Both halves hold.
    assert "lloyd-architecture" in served and "lloyd-architecture" in (
        _recall_named_collections()), (sorted(served), sorted(_recall_named_collections()))
    named = set(_recall_named_collections()) - {"lloyd-architecture"}

    injected = {"qmd -> lloyd-architecture/qmd.md", "kg -> knowledge/ai/x.md",
                "bare -> workers.md"}
    # The un-named collection's label is flagged; a named segment's is not; a bare
    # basename is not (the scorer's substring test can still reach it, which is the
    # separate #1662 substring-shape problem, not this one).
    assert _labels_the_recall_cannot_request(injected, named) == [
        ("qmd", "lloyd-architecture/qmd.md")], named
    # Name it, and the row clears with nothing else about the corpus changing. That is
    # the whole difference between the trial's zero and its ten hits.
    assert _labels_the_recall_cannot_request(injected, named | {"lloyd-architecture"}) == []
    # And it is still not reachable if the index does not serve it: naming it in
    # `VAULT_SEGMENTS` over an index without the collection is the `control_seg` row of
    # that trial — 0.0 on every metric. Both halves, or the label is a miss.


# ---------------------------------------------------------------------------
# The #3076 trial's own artifacts, pinned rather than narrated.
#
# `eval/measurements/lloyd-architecture-ab-2026-10-20.md` is a measurement, and a
# measurement quoted in prose is a claim. This node reads the twelve artifacts and the
# arm's scratch qmd config off disk and asserts the three things the note's acceptance
# depends on: the arm declared the collection rooted where the note says, the two side
# indices differ by exactly that one collection, and the note prints the 36-file listing
# rather than summarising it. Like every guard here it reads derived data, so
# `require_live_data` skips by name on a checkout that never regenerated them.
#: The trial's scratch lives in the PRODUCTION data root, not under `$HOME`: the gate
#: runs this suite with `HOME` at the round's farm, where `<round>/home/lloyd-data` is
#: its own directory holding 16 entries and NO `eval/3076`, so every node below skipped
#: instead of grading (`43 tests skipped (limit 40)`). `production_data_root()`
#: (imported at :43) is `ACCOUNT_HOME / "lloyd-data"` and names the real one, which is
#: also what the trial runner itself wrote through.
#: ...and the vault the note and the probe live in, and the qmd config the no-touch
#: proof reads, are anchored the same way for the same reason: the gate does NOT run
#: this file in the real home. `scripts/automod/gate.py:1595` sets `"HOME": str(home)`
#: with `home` = `<round>/home`, the farm `scripts/automod/worktree.py:100
#: ensure_round_home` builds. Measured in this round's farm: `obsidian` and `.config`
#: are SYMLINKS to the live ones, so a path built from `$HOME` names the same bytes but
#: a DIFFERENT STRING — which is how SM_20261020_175859 lost two nodes, comparing a
#: path the note printed verbatim: `'/home/alansrobotlab/.config/qmd/index.yml:14' !=
#: '/home/alansrobotlab/lloyd-work/SM_20261020_175859/home/.config/qmd/index.yml:14'`.
#: `lloyd-data` is not a symlink: it is its own directory, holding 16 entries and no
#: `eval/3076`, so the same reads there are absent outright — the `43 tests skipped
#: (limit 40)` that cost the round before that one its gate. Either way the read is
#: wrong: clause 5's claim is about `~/.config/qmd/index.yml`, and certifying a symlink
#: by its round-home name proves nothing about the file the daemon actually opens.
#: `ACCOUNT_HOME` is passwd-derived and ignores `$HOME` (`app/data_root.py:77`), which
#: is why `production_data_root()` was stable and these lines were not; it is also what
#: the corpus's own header rule says `~/` means —
#: `tests/test_architecture_coverage_doc_claims.py:257`.
TRIAL_VAULT = ACCOUNT_HOME / "obsidian"
TRIAL_DIR = production_data_root() / "eval" / "3076"
TRIAL_ARTIFACTS = TRIAL_DIR / "data" / "eval" / "baselines"
TRIAL_NOTE = TRIAL_VAULT / "eval" / "measurements" / "lloyd-architecture-ab-2026-10-20.md"
TRIAL_PROBE = TRIAL_NOTE.with_name("lloyd-architecture-ab-2026-10-20-probe.yaml")
#: The deploy that ended the trial's no-touch claim, and where its measurement lives.
TRIAL_SUPERSEDED_MARK = "Superseded 2026-11-10"
TRIAL_SUPERSEDED_BY = "eval/measurements/architecture-collection-2026-11-10.md"


def test_the_3076_side_index_ab_artifacts_record_what_the_note_claims():
    """One snapshot, two side indices, 14 vs 15 — and a 36-line listing, not a summary."""
    import yaml

    require_live_data(TRIAL_ARTIFACTS, "the #3076 side-index A/B artifact directory")
    require_live_data(TRIAL_NOTE, "the #3076 measurement note", kind="file")
    require_live_data(TRIAL_PROBE, "the #3076 probe set", kind="file")

    # The two scratch configs beside the two indices. The fork reads
    # `$QMD_CONFIG_DIR/<index-name>.yml`, so each side has its own file, and each was
    # written from the live config verbatim — the arm's with exactly one entry added.
    conf_dir = TRIAL_DIR / "idx" / "conf"
    live = yaml.safe_load(TRIAL_LIVE_YML.read_text())
    # The trial ran before 2026-11-10's deploy; the live set it snapshotted is today's
    # minus the one collection that deploy added.
    live_at_trial = {k: v for k, v in live["collections"].items()  # +plans 2026-11-26
                     if k not in ("lloyd-architecture", "plans")}
    ctrl_conf = yaml.safe_load((conf_dir / "control.yml").read_text())
    arm_conf = yaml.safe_load((conf_dir / "arm.yml").read_text())
    assert len(ctrl_conf["collections"]) == len(live_at_trial), (
        "the control's scratch config is not the live config's collection set, so the "
        "two arms did not start from one snapshot")
    assert len(arm_conf["collections"]) == len(ctrl_conf["collections"]) + 1, (
        f"the arm config differs from the control's by "
        f"{len(arm_conf['collections']) - len(ctrl_conf['collections'])} collection(s), "
        "not one: the A/B would be measuring something other than adding this one")
    arm = arm_conf["collections"]["lloyd-architecture"]
    assert arm["path"] == "/home/alansrobotlab/lloyd/architecture", arm
    assert arm["pattern"] == "**/*.md", arm
    assert set(arm_conf["collections"]) - set(ctrl_conf["collections"]) == {
        "lloyd-architecture"}, sorted(set(arm_conf["collections"]) ^ set(
            ctrl_conf["collections"]))
    # Re-read against the deployed collection (2026-11-10): live declares it, rooted
    # where the trial's arm rooted it, top-level only (the checkout keeps no subdirs).
    deployed = live["collections"].get("lloyd-architecture") or {}
    assert deployed.get("path") == "/home/alansrobotlab/lloyd/architecture", deployed

    def head(label_prefix):
        import glob
        files = sorted((Path(f) for f in glob.glob(
            str(TRIAL_ARTIFACTS / f"{label_prefix}-*.json"))), key=lambda f: f.stat().st_mtime)
        assert files, f"no scored artifact matching {label_prefix}"
        art = json.loads(files[-1].read_text())
        return art, files[-1]

    control, cfile = head("x3076-81-control")
    arm_art, afile = head("x3076-81-arm")
    assert control["summary"]["overall"]["n_queries"] == 81, cfile.name
    assert arm_art["summary"]["overall"]["n_queries"] == 81, afile.name
    # The 14-vs-15 count is the only evidence that the arm is the arm: without
    # LLOYD_QMD_INDEX beside LLOYD_CONFIG_OVERLAY both report None (#3076's trap).
    assert control["summary"]["overall"]["gold_doc_collections"] == 14, cfile.name
    assert arm_art["summary"]["overall"]["gold_doc_collections"] == 15, afile.name
    assert cfile.name != afile.name
    # Each side scored its OWN index, and only the arm's holds the new collection.
    import sqlite3
    for art, want in ((control, False), (arm_art, True)):
        path = (art["corpus"]["doc"]["index_path"])
        assert path.startswith(str(TRIAL_DIR / "idx")), path
        cols = [r[0] for r in sqlite3.connect(f"file:{path}?mode=ro", uri=True).execute(
            "SELECT DISTINCT collection FROM documents")]
        assert ("lloyd-architecture" in cols) is want, (path, sorted(cols))

    # The note: the same two counts, the cost leg's tie stated, and the listing printed
    # at full length — an elided "36 lines total" is a claim, 36 `qmd://` URIs are the
    # command's output.
    text = TRIAL_NOTE.read_text()
    assert "control 14, arm 15" in text
    assert text.count("qmd://lloyd-architecture/") >= 36, (
        "the note summarises the `ls` listing instead of printing it; clause 1 asks for "
        "the listing that shows 36 docs")
    probe = yaml.safe_load(TRIAL_PROBE.read_text())
    assert 8 <= len(probe["queries"]) <= 12, len(probe["queries"])
    anchored = [d for q in probe["queries"] for d in q["expect_docs"]]
    assert all(d.startswith("lloyd-architecture/") and d.endswith(".md") for d in anchored), anchored
    assert len(anchored) == len(probe["queries"]) == 10, anchored


# --------------------------------------------------------------------------- #
# 2026-10-20 round SM_20261020_175859 — #3076's five acceptance clauses, each
# pinned by a node that re-derives its numbers from the trial's own artifacts
# rather than trusting the note that prints them.
#
# WHY this section exists. The 2026-10-20T08:39 issue of
# `eval/measurements/lloyd-architecture-ab-2026-10-20.md` was landed with every
# artifact in place and still reported clauses 1-5 unmet, because the prose had
# drifted from the bytes beside it:
#   * the `qmd --index arm ls lloyd-architecture` listing was rekeyed with every
#     path printed twice — 72 `qmd://lloyd-architecture/` URIs for the 36 the
#     command emitted — and the node above accepted ANY count >= 36, so it passed
#     straight through a listing that showed each document twice;
#   * the two metric tables were a doc-gold-population (n=74) mean printed under
#     "as recorded in the artifact JSONs", and the delta columns were the paired
#     estimator over all 81, so one row read `mrr_doc 0.317 -> 0.323` beside a
#     delta of +0.0151 whose own endpoints are 0.2867 and 0.3018;
#   * the no-touch section printed output its commands cannot produce:
#     `grep -c -- '- name: '` returns **0** for both qmd configs, not 14 (this
#     fork's yml is a mapping, not a `- name:` list), and the quoted gold-set
#     header line does not exist in `eval/vault_recall_queries.yaml`.
# So each node below compares the note against an artifact, and where the clause
# is about a command's output it re-runs the command. They also carry the
# measurement's own load-bearing claims — that the arm's 36 docs are in the arm
# index and not the control's, that the probe's labels are root-anchored because
# doc matching is a substring test, and that a deployed-but-unsegmented
# collection is unreachable through `vault_recall` (#3075 option (a) as written).
# --------------------------------------------------------------------------- #

TRIAL_INGEST = TRIAL_DIR / "ingest.json"
TRIAL_SCORE = TRIAL_DIR / "score.json"
TRIAL_REACH = TRIAL_DIR / "reach.json"
TRIAL_RUNNER = TRIAL_DIR / "run_trial.py"
# The named-collection upper bound (#3086). Its `summary` is a broken tally — see the
# block above the two nodes at the end of this file — so the ONLY usable evidence in it
# is the per-query `top5`, which is what those nodes re-rank. Deliberately NOT added to
# `_3076_require_trial()`: the nodes in that block never read this file, and a guard's
# skip set has to name only what it actually opens, or an absent artifact silences
# guards that were perfectly capable of grading themselves.
TRIAL_UPPER = TRIAL_DIR / "upper.json"
# The two qmd collection configs: the one the daemon reads, and the tracked copy
# the nightly drift check compares it against. Neither may name lloyd-architecture
# while this trial's verdict is "nothing was deployed".
TRIAL_LIVE_YML = ACCOUNT_HOME / ".config" / "qmd" / "index.yml"
# The checkout the trial ran in. NOT `ROOT`, which at the gate is the round's worktree
# whose paths the note never printed, and NOT `Path.home()/"lloyd"`, which at the gate
# is `<round>/home/lloyd` — the worktree again, reached through the mirrored home.
# `app.paths.LIVE_CHECKOUT` is `ACCOUNT_HOME / "lloyd"`, the one production answer.
PRODUCTION_REPO = LIVE_CHECKOUT
TRIAL_TEMPLATE_YML = PRODUCTION_REPO / "agent-services" / "conf" / "qmd-index.yml"
DOC_METRICS = ("doc_hit_rate", "doc_recall_avg", "mrr_doc", "ndcg10")
# The arm's whole content: the checkout's architecture docs, declared in a scratch
# config. #3076 names this root and pattern verbatim, so it is not a constant to
# widen — a retry that roots the collection somewhere else is a different trial.
ARM_COLLECTION_ROOT = "/home/alansrobotlab/lloyd/architecture"
ARM_COLLECTION_PATTERN = "**/*.md"
# Every scored run the note reports, keyed by the trial's label prefix. `_arm`
# names the arm so a mislabelled artifact cannot silently swap the two sides: the
# control is the one whose index lacks the collection.
TRIAL_RUN_LABELS = {
    "x3076-81-control": "control", "x3076-81-arm": "arm",
    "x3076r-81-control": "control", "x3076r-81-arm_plain": "arm",
    "x3076r-81-arm_seg": "arm", "x3076r-81-control_seg": "control",
    "x3076-probe-control": "control", "x3076-probe-arm": "arm",
    "x3076r-probe-control": "control", "x3076r-probe-arm_plain": "arm",
    "x3076r-probe-arm_seg": "arm", "x3076r-probe-control_seg": "control",
}
# Which daemon each side was allowed to reach. Production stays at 8181; an arm
# that scored through production's daemon would be measuring the live config,
# which is the one thing this trial promises not to do.
ARM_PORTS = {"control": 8193, "arm": 8194}


def _3076_require_trial() -> None:
    """Skip by name on a machine that holds none of this trial's derived data, and
    say WHICH piece is missing: `TRIAL_NOTE` absent and `TRIAL_ARTIFACTS` absent are
    different statements, and the previous node already skips on the first of them."""
    require_live_data(TRIAL_ARTIFACTS, "the #3076 side-index A/B artifact directory")
    require_live_data(TRIAL_NOTE, "the #3076 measurement note", kind="file")
    require_live_data(TRIAL_PROBE, "the #3076 probe set", kind="file")
    require_live_data(TRIAL_INGEST, "the #3076 ingest record", kind="file")
    require_live_data(TRIAL_SCORE, "the #3076 first-pass score record", kind="file")
    require_live_data(TRIAL_REACH, "the #3076 head-to-head score record", kind="file")
    require_live_data(TRIAL_RUNNER, "the #3076 trial runner", kind="file")


def _3076_artifact(label_prefix: str):
    """The newest scored artifact JSON for a run label, with its path."""
    files = sorted(TRIAL_ARTIFACTS.glob(f"{label_prefix}-*.json"))
    assert files, f"no scored artifact matching {label_prefix}"
    return json.loads(files[-1].read_text()), files[-1]


def _3076_run_record(label_prefix: str) -> dict:
    """What the note's `run:` anchor must carry about one run, off that run's JSON:
    which file, which side, how many collections the recall could name, how many
    queries scored, how many gold docs the leg could not return, which index the
    daemon served, and which daemon answered. Clause 2's evidence, all of it."""
    art, path = _3076_artifact(label_prefix)
    assert art["label"] == label_prefix, (path.name, art["label"])
    side = TRIAL_RUN_LABELS[label_prefix]
    o = art["summary"]["overall"]
    corpus = art["corpus"]["doc"]
    assert int(corpus["health_url"].rsplit(":", 1)[1].split("/")[0]) == ARM_PORTS[side]
    assert corpus["index_path"] == str(TRIAL_DIR / "idx" / f"{side}.sqlite"), corpus
    return {"artifact": path.name, "arm": side,
            "gold_doc_collections": o["gold_doc_collections"],
            "n_queries": o["n_queries"],
            "gold_doc_unreturnable": len(o.get("gold_doc_unreturnable") or []),
            "index_path": corpus["index_path"], "health_url": corpus["health_url"]}


def _3076_table_row(label_prefix: str) -> dict:
    """One table row: the collection count, the query count, and the four doc metrics
    exactly as that artifact's `summary.overall` recorded them — no re-meaning."""
    art, _ = _3076_artifact(label_prefix)
    o = art["summary"]["overall"]
    return {"gold_doc_collections": o["gold_doc_collections"], "n_queries": o["n_queries"],
            **{m: o[m] for m in DOC_METRICS}}


def _3076_anchor_map(text: str, kind: str) -> dict:
    """`{key: payload}` for every `<!-- 3076:<kind>:<key> --> {json}` note line.

    The anchors exist so a test can find the note's copy of a number without
    regexing prose: the `file:line` of a markdown section moves the moment the
    section is edited, and a guard that greps for a heading is a guard that goes
    red on a typo.
    """
    out: dict[str, dict] = {}
    for line in text.splitlines():
        m = re.match(rf"^<!-- 3076:{re.escape(kind)}:(\S+) -->\s*(\{{.*\}})\s*$", line)
        if m:
            assert m.group(1) not in out, f"duplicate anchor {kind}:{m.group(1)}"
            out[m.group(1)] = json.loads(m.group(2))
    return out


def _3076_fenced_blocks(text: str) -> list[list[str]]:
    """The inner lines of every ```-fenced block in the note, in order."""
    blocks: list[list[str]] = []
    current = None
    for line in text.splitlines():
        if current is None and line.startswith("```"):
            current = []
        elif current is not None and line.startswith("```"):
            blocks.append(current)
            current = None
        elif current is not None:
            current.append(line)
    assert current is None, "the note ends inside an unterminated fence"
    return blocks


def _3076_listing_block(text: str) -> list[str]:
    """The note's one block that is a pure `qmd://lloyd-architecture/` listing.

    Clause 1 wants the `ls` listing printed; this finds it structurally (a fenced
    block whose every line is one of those URIs) instead of counting URIs across
    the whole file, which is what let a duplicated listing through.
    """
    found = [b for b in _3076_fenced_blocks(text)
             if b and all("qmd://lloyd-architecture/" in l for l in b)]
    assert len(found) == 1, f"expected one arm listing block, found {len(found)}"
    return found[0]


def _3076_fenced_after(text: str, marker: str) -> list[str]:
    """The fenced block that follows the note's line beginning `marker`."""
    lines = text.splitlines()
    hits = [k for k, l in enumerate(lines) if l.startswith(marker)]
    assert len(hits) == 1, f"want exactly one line starting {marker!r}, found {len(hits)}"
    rest = lines[hits[0] + 1:]
    start = next((k for k, l in enumerate(rest) if l.startswith("```")), None)
    assert start is not None, f"no fence follows {marker!r}"
    out = []
    for line in rest[start + 1:]:
        if line.startswith("```"):
            return out
        out.append(line)
    raise AssertionError(f"unterminated fence after {marker!r}")


def _3076_paired(control: dict, cand: dict) -> dict:
    """The trial's own paired estimator (`run_trial.py:278`), re-run here.

    Re-derived rather than read from `reach.json` so a note that printed a
    swapped-arm or wrong-population delta fails here even if the artifact it
    cites was regenerated to match: endpoints are the per-record means over the
    records BOTH arms scored, which for `doc_hit_rate`, `mrr_doc` and `ndcg10` is
    all 81 and for `doc_recall_avg` is only the 74 with doc gold — the #1600
    population divergence, applied deliberately, and the reason a table cell and
    a delta can legitimately disagree while both are right.
    """
    a = {r["id"]: r for r in control["records"] if not r.get("error")}
    b = {r["id"]: r for r in cand["records"] if not r.get("error")}
    out: dict[str, dict] = {}
    for metric, field in (("doc_hit_rate", "doc_hit"), ("doc_recall_avg", "doc_recall"),
                          ("mrr_doc", "rr_doc"), ("ndcg10", "ndcg10")):
        pairs = []
        for i in a:
            if i not in b:
                continue
            x, y = a[i]["scoring"].get(field), b[i]["scoring"].get(field)
            if x is None or y is None:
                continue
            pairs.append((float(x), float(y)))
        assert pairs, f"no paired {metric} values at all"
        out[metric] = {
            "control": round(statistics.fmean(x for x, _ in pairs), 4),
            "arm": round(statistics.fmean(y for _, y in pairs), 4),
            "delta": round(statistics.fmean(y - x for x, y in pairs), 4),
            "n": len(pairs),
            "wins": sum(1 for x, y in pairs if y > x),
            "losses": sum(1 for x, y in pairs if y < x),
        }
    return out


def test_the_3076_note_prints_the_arm_listing_the_command_emitted():
    """Clause 1: the dated note records one arm and one control run built from ONE
    snapshot, the arm's scratch config declaring `lloyd-architecture` rooted
    `/home/alansrobotlab/lloyd/architecture` with pattern `**/*.md`, and the arm's
    `qmd --index arm ls lloyd-architecture` printed as 36 documents.

    The listing is compared to `ingest.json`'s captured stdout line for line. The
    previous issue of the note rekeyed it and printed every path twice, and the
    count-based assertion it satisfied (`>= 36` URIs) said nothing about whether
    the 36 shown were the 36 emitted — 72 lines of 36 documents passed it.
    """
    _3076_require_trial()

    # One snapshot, two indices: the arm config is the control config plus exactly
    # the one entry the item specifies, in the same order. Anything else and the
    # two arms differ by more than the collection, which was the whole point.
    ctrl = yaml.safe_load((TRIAL_DIR / "idx/conf/control.yml").read_text())["collections"]
    arm = yaml.safe_load((TRIAL_DIR / "idx/conf/arm.yml").read_text())["collections"]
    assert list(arm) == list(ctrl) + ["lloyd-architecture"], (list(ctrl), list(arm))
    assert len(ctrl) == 14 and len(arm) == 15, (len(ctrl), len(arm))
    declared = arm["lloyd-architecture"]
    assert declared["path"] == ARM_COLLECTION_ROOT, declared
    assert declared["pattern"] == ARM_COLLECTION_PATTERN, declared

    # The command's own bytes, and the arm index's own count of what it holds.
    ing = json.loads(TRIAL_INGEST.read_text())
    ls = ing["ls_stdout"].rstrip("\n").splitlines()
    assert len(ls) == ing["ls_md_lines"] == 36, (len(ls), ing["ls_md_lines"])
    assert ing["ls_rc"] == 0, ing["ls_rc"]
    names = [l.rsplit("/", 1)[-1].strip() for l in ls]
    assert len(set(names)) == 36, "the captured stdout itself repeats a document"
    assert ing["arm_docs_in_collection"] == 36, ing["arm_docs_in_collection"]
    checkout_docs = {p.name for p in (ROOT / "architecture").rglob("*.md")}
    assert set(names) <= checkout_docs, (
        f"{sorted(set(names) - checkout_docs)}: the trial listed a doc the checkout no "
        "longer has (docs added since the trial are expected and not checked here)")
    # The retracted claim: the first issue said `workers.md` and `qmd.md` were absent
    # from the ingest and called it "a defect in the arm's ingest". Both are listed.
    for name in ("qmd.md", "workers.md"):
        assert name in names, name

    text = TRIAL_NOTE.read_text()
    listing = _3076_listing_block(text)
    assert listing == ls, (
        f"the note's listing is not the command's stdout ({len(listing)} lines against "
        f"{len(ls)}); first difference: "
        + next((f"{a!r} != {b!r}" for a, b in zip(listing, ls) if a != b), "length"))
    assert listing.count(listing[0]) == 1, "the printed listing repeats a line"
    assert "36 lines, one per document" in text, "the note's own count of the listing"
    # Clause 1's root and pattern must be readable in the note, not just on disk.
    assert ARM_COLLECTION_ROOT in text and ARM_COLLECTION_PATTERN in text


def _3076_func_body(src: str, name: str) -> str:
    """One top-level function's source, so an env var set by its neighbour cannot
    stand in for one set by it. `_run_arm` and `_run` are the two places an arm
    process is built; a slice that runs to the next `def ` is what makes the
    assertion about each of them mean what it says."""
    start = src.index(f"def {name}(")
    rest = src[start + len(f"def {name}("):]
    end = rest.index("\ndef ")
    return src[start:start + len(f"def {name}(") + end]


def test_both_3076_arms_name_the_overlay_and_the_index_and_the_note_prints_14_vs_15():
    """Clause 2: both arm run environments name `LLOYD_CONFIG_OVERLAY` AND
    `LLOYD_QMD_INDEX`, and the note prints each artifact's `gold_doc_collections`
    (control 14, arm 15) rather than None.

    The second variable is not decoration. `app/doc_corpus.py:88-96 index_path_for`
    ends `return None if os.environ.get(CONFIG_OVERLAY_ENV) else LIVE_INDEX`, so an
    overlay WITHOUT `LLOYD_QMD_INDEX` makes `deployed_collections()` return None and
    `run_eval.py:1944-1953` write `gold_doc_collections: null` — every arm then
    reports nothing, and the 14-vs-15 count is the only evidence that the arm is the
    arm. That is why this node reads the pair out of the runner source AND out of
    each artifact, and why the note's printed copy has to match, field for field.
    """
    _3076_require_trial()

    src = TRIAL_RUNNER.read_text()
    for fn in ("_run_arm", "_run"):
        body = _3076_func_body(src, fn)
        assert "LLOYD_CONFIG_OVERLAY" in body, f"{fn} sets no config overlay"
        assert "LLOYD_QMD_INDEX" in body, f"{fn} sets no index path: every artifact " \
            "would report gold_doc_collections None and the arms would be indistinguishable"

    text = TRIAL_NOTE.read_text()
    assert "LLOYD_CONFIG_OVERLAY" in text and "LLOYD_QMD_INDEX" in text
    printed = _3076_anchor_map(text, "run")
    assert set(printed) == set(TRIAL_RUN_LABELS), (
        f"note prints {sorted(set(printed) ^ set(TRIAL_RUN_LABELS))} differently")
    for label, side in TRIAL_RUN_LABELS.items():
        want = _3076_run_record(label)
        assert printed[label] == want, (label, printed[label], want)
        assert want["gold_doc_collections"] == (14 if side == "control" else 15), want
        assert want["gold_doc_collections"] is not None, label
    assert {p["gold_doc_collections"] for k, p in printed.items()
            if TRIAL_RUN_LABELS[k] == "control"} == {14}
    assert {p["gold_doc_collections"] for k, p in printed.items()
            if TRIAL_RUN_LABELS[k] == "arm"} == {15}
    assert "control 14, arm 15" in text


def test_the_3076_cost_table_is_the_artifacts_said_over_the_same_81_queries():
    """Clause 3: the note tabulates `doc_hit_rate` / `doc_recall_avg` / `mrr_doc` /
    `ndcg10` for both sides over the SAME 81 queries with the delta stated, and says
    on its face that this leg can only tie or lose.

    Three separate ways this measurement was previously mis-transcribed, and one
    invariant that is not about transcription at all:

      * the table is compared cell by cell to `summary.overall`, so a doc-gold-population
        mean can no longer be printed under the heading "as recorded in the artifact";
      * the delta rows are compared to the trial's paired estimator RE-RUN here over the
        per-record `scoring` values, so the two populations can be quoted together only
        when each is labelled — the note's own `<!-- 3076:pair:... -->` lines carry them;
      * "the same 81 queries" is checked as set equality of the scored record ids, not as
        two `n_queries` fields that happen to agree;
      * and the leg really is one-sided: `tests/test_eval_corpus_guard.py` forbids a
        `lloyd-architecture/` gold label while no such collection is deployed, so the arm
        has nothing new to hit on the 81. That is why the gain denominator is the probe.
    """
    _3076_require_trial()

    text = TRIAL_NOTE.read_text()
    cells: dict[str, dict] = {}
    for line in text.splitlines():
        m = re.match(r"^\| `(x3076r?-[\w-]+)` \|(.*)\|$", line.strip())
        if m:
            vals = [c.strip() for c in m.group(2).split("|")]
            assert len(vals) == 6, (line, vals)
            cells[m.group(1)] = dict(zip(
                ("gold_doc_collections", "n_queries", *DOC_METRICS),
                [int(vals[0]), int(vals[1])] + [float(v) for v in vals[2:]]))
    assert set(cells) == set(TRIAL_RUN_LABELS), sorted(set(cells) ^ set(TRIAL_RUN_LABELS))
    for label, row in cells.items():
        assert row == _3076_table_row(label), (label, row)

    # The same queries, not merely the same count of them.
    for corpus, want_n in (("81", 81), ("probe", 10)):
        labels = [k for k, s in TRIAL_RUN_LABELS.items()
                  if (corpus == "81") == ("81" in k)]
        id_sets = [set(r["id"] for r in _3076_artifact(l)[0]["records"]) for l in labels]
        assert all(s == id_sets[0] for s in id_sets), corpus
        assert len(id_sets[0]) == want_n, (corpus, len(id_sets[0]))

    # Each printed delta against the estimator recomputed from raw records.
    # Every delta the note shows, against the number the trial itself recorded.
    reach = json.loads(TRIAL_REACH.read_text())["corpora"]
    score = json.loads(TRIAL_SCORE.read_text())["corpora"]
    pairs = _3076_anchor_map(text, "pair")
    stored = {
        "81/x3076": score["81"]["paired"],
        "probe/x3076": score["probe"]["paired"],
        "81/x3076r/arm_plain": reach["81"]["paired_vs_control"]["arm_plain"],
        "81/x3076r/arm_seg": reach["81"]["paired_vs_control"]["arm_seg"],
        "81/x3076r/control_seg": reach["81"]["paired_vs_control"]["control_seg"],
        "probe/x3076r/arm_plain": reach["probe"]["paired_vs_control"]["arm_plain"],
        "probe/x3076r/arm_seg_vs_control_seg": reach["probe"]["paired_seg_vs_control_seg"],
        "probe/x3076r/arm_seg_vs_plainarm": reach["probe"]["paired_seg_vs_plainarm"],
    }
    assert set(pairs) == set(stored), sorted(set(pairs) ^ set(stored))
    for key, want in stored.items():
        assert pairs[key] == want, key
    recompute = {
        "81/x3076r/arm_plain": ("x3076r-81-control", "x3076r-81-arm_plain"),
        "81/x3076r/arm_seg": ("x3076r-81-control_seg", "x3076r-81-arm_seg"),
        "probe/x3076r/arm_seg_vs_control_seg": ("x3076r-probe-control_seg",
                                               "x3076r-probe-arm_seg"),
    }
    for key, (ctrl_label, arm_label) in recompute.items():
        mine = _3076_paired(_3076_artifact(ctrl_label)[0], _3076_artifact(arm_label)[0])
        for metric in DOC_METRICS:
            got, printed = mine[metric], pairs[key][metric]
            for field in ("control", "arm", "delta", "n", "wins", "losses"):
                assert printed[field] == got[field], (key, metric, field,
                                                      printed[field], got[field])

    # The one-sidedness the clause asks the note to admit out loud, plus the fact
    # that makes it true and the denominators the two populations actually have.
    assert "can only tie or lose" in text
    # The corpus has moved on since: 2026-11-10 deployed the collection and restored
    # the five, which is exactly the "only legal after a deployed collection" case.
    corpus_labels = [d for q in yaml.safe_load(CORPUS.read_text())["queries"]
                     for d in (q.get("expect_docs") or [])]
    assert sorted(l for l in corpus_labels if l.startswith("lloyd-architecture/")) == sorted(
        label for _, label in RESTORED_GOLD_LABELS_1662), corpus_labels
    assert "lloyd-architecture" in {c["name"] for c in _deployed_collections()}


def test_the_3076_gain_probe_is_root_anchored_outside_the_repo_and_its_twins_are_quoted():
    """Clause 4: an 8-12 query probe over the 26 checkout-only basenames, stored
    OUTSIDE `~/lloyd` and passed via `--queries`, scored on both sides, every label
    root-anchored `lloyd-architecture/<basename>`, with the control's returned paths
    quoted for `qmd.md` and `workers.md`.

    The anchoring is the clause. `_doc_pair_satisfied` (`eval/run_eval.py:478-486`)
    matches doc paths with a SUBSTRING test, and `qmd.md` and `workers.md` also exist
    at `~/obsidian/projects/lloyd/architecture/` — indexed by the deployed `projects`
    collection on BOTH arms — so a bare `workers.md` label would be satisfied by the
    stale vault twin and reported as a gain for a collection that returned nothing.
    The node checks the control's quoted top-10 in both directions: no
    `lloyd-architecture/` path may appear in it, and the twin
    `projects/lloyd/architecture/workers.md` MUST appear, which is the false pass and
    the proof that the anchor is what killed it.
    """
    _3076_require_trial()

    assert TRIAL_PROBE.resolve().is_relative_to(TRIAL_VAULT), TRIAL_PROBE
    assert not TRIAL_PROBE.resolve().is_relative_to(ROOT), (
        "the probe lives in the repo, which the item's step 2 forbids")
    assert TRIAL_PROBE.name == "lloyd-architecture-ab-2026-10-20-probe.yaml"
    probe = yaml.safe_load(TRIAL_PROBE.read_text())
    assert 8 <= len(probe["queries"]) <= 12, len(probe["queries"])
    labels = [d for q in probe["queries"] for d in q["expect_docs"]]
    assert len(labels) == len(probe["queries"]), "one gold doc per probe query"
    assert all(l.startswith("lloyd-architecture/") for l in labels), labels

    checkout = {p.name for p in (ROOT / "architecture").rglob("*.md")}
    vault_twins = {p.name for p in (TRIAL_VAULT / "architecture").rglob("*.md")}
    checkout_only = checkout - vault_twins
    assert len(checkout_only) >= 26, sorted(checkout_only)  # 26 at the trial
    got = {l.split("/")[-1] for l in labels}
    assert got <= checkout_only, sorted(got - checkout_only)
    assert {"qmd.md", "workers.md"} <= checkout_only
    # The stale twins that make the anchoring load-bearing live one directory
    # deeper, under the deployed `projects` collection — not in the vault's own
    # `architecture` segment, which is what the 26 are measured against.
    projects_twins = {p.name for p in (TRIAL_VAULT / "projects" / "lloyd" / "architecture").rglob("*.md")}
    assert {"qmd.md", "workers.md"} <= projects_twins, sorted(projects_twins)

    assert '"--queries"' in TRIAL_RUNNER.read_text(), "the runner never passes --queries"

    twins = json.loads(TRIAL_REACH.read_text())["corpora"]["probe"]["twins"]
    text = TRIAL_NOTE.read_text()
    for side in ("control", "arm_plain", "arm_seg"):
        for query_id in ("qmd", "workers"):
            want = twins[side][query_id]["doc_paths_top10"]
            quoted = _3076_fenced_after(
                text, f"<!-- 3076:twin:{side}:{query_id} -->")
            assert quoted == want, (side, query_id, quoted, want)
            head = [l for l in text.splitlines()
                    if l.startswith(f"<!-- 3076:twin:{side}:{query_id} -->")][0]
            assert f"doc_hit={twins[side][query_id]['doc_hit']}" in head, head
            assert f"expected_docs=['lloyd-architecture/{query_id}.md']" in head, head
    control_paths = twins["control"]["workers"]["doc_paths_top10"]
    assert not [p for p in control_paths if p.startswith("lloyd-architecture/")], control_paths
    assert "projects/lloyd/architecture/workers.md" in control_paths, (
        "the vault twin is gone from the control's top-10, so this node no longer "
        "proves the anchored label is what prevented the false pass")
    for side in ("arm_plain",):
        for query_id in ("qmd", "workers"):
            assert not [p for p in twins[side][query_id]["doc_paths_top10"]
                        if p.startswith("lloyd-architecture/")], side
    for query_id in ("qmd", "workers"):
        arm_seg = twins["arm_seg"][query_id]["doc_paths_top10"]
        assert arm_seg[0] == f"lloyd-architecture/{query_id}.md", arm_seg


def test_the_3076_note_states_the_two_numbers_and_the_live_config_is_untouched():
    """Clause 5: the decision is two numbers over their own denominators (cost =
    delta over the 81, gain = delta over the probe) with the ship/revert rule beside
    them, and the note proves `~/.config/qmd/index.yml` was never edited.

    The no-touch proof is re-measured here, not believed. The first issue printed
    `grep -c -- '- name: '` output claiming 14 and 14 for the two qmd configs; that
    command returns **0** for them, because this fork's `index.yml` is a mapping
    (`memory:` / `path:` / `pattern:`), not a `- name:` list — a no-touch section that
    prints numbers its commands cannot produce is worse than no section. So this node
    runs its own checks: the string `lloyd-architecture` occurs in neither config, the
    live config still parses to 14 collections, the template still agrees with it, the
    gold file still says 81 and has 81 entries, and every number in the note's own
    no-touch block equals what the same command says now.
    """
    _3076_require_trial()

    text = TRIAL_NOTE.read_text()
    deployed = [path for path in (TRIAL_LIVE_YML, TRIAL_TEMPLATE_YML)
                if "lloyd-architecture" in path.read_text()]
    if deployed:
        # 2026-11-10: the collection was deployed, so the no-touch claim is history.
        # The note has to say so at its head and point at the measurement that
        # licensed the deploy; the two numbers below are still checked.
        head = text.split("\n## ", 1)[0]
        assert TRIAL_SUPERSEDED_MARK in head and TRIAL_SUPERSEDED_BY in head, (
            f"{deployed} declare the collection: the trial's no-touch claim is over "
            "and the note must be superseded, not re-asserted")
    else:
        live = yaml.safe_load(TRIAL_LIVE_YML.read_text())["collections"]
        assert len(live) == 14, sorted(live)
        block = _3076_fenced_after(text, "Re-run fresh at")
        # Commands and their outputs, in the order they appear: a block of `$ cmd` lines
        # followed by the lines that cmd printed. Read sequentially, because a dict built
        # by filtering the whole tail is a dict whose first command "prints" every number
        # in the block — which is how the previous issue's no-touch section could stand.
        cmds: list[tuple[str, list[str]]] = []
        for line in block:
            stripped = line.strip()
            if stripped.startswith("$ "):
                cmds.append((stripped[2:], []))
            elif stripped and cmds:
                cmds[-1][1].append(stripped)
        assert len({c for c, _ in cmds}) == len(cmds), [c for c, _ in cmds]
        printed = dict(cmds)

        def says(command: str, *expected: str):
            hits = [k for k in printed if command in k]
            assert len(hits) == 1, (command, sorted(printed))
            assert printed[hits[0]] == list(expected), (command, printed[hits[0]], expected)

        says("grep -c lloyd-architecture ~/.config/qmd/index.yml", "0", "rc=1")
        says("grep -c lloyd-architecture ~/lloyd/agent-services/conf/qmd-index.yml", "0", "rc=1")
        says("grep -cE '^  [A-Za-z0-9_-]+:$'",
             f"{TRIAL_LIVE_YML}:14", f"{PRODUCTION_REPO}/agent-services/conf/qmd-index.yml:14")
        says("qmd collection list | head -1", "Collections (14):")
        says("qmd collection list | grep -c 'qmd://'", "14")
        says("qmd collection list | grep -c 'lloyd-architecture'", "0")
        says("grep -c '^  - id: ' ~/lloyd/eval/vault_recall_queries.yaml", "81")
        says("find ~/lloyd/architecture -name '*.md' | wc -l",
             str(len(list((PRODUCTION_REPO / "architecture").rglob("*.md")))))
        header = [l for l in CORPUS.read_text().splitlines() if "GOLD SET SIZE" in l]
        assert len(header) == 1 and " 81 queries" in header[0], header
        says('grep -n "GOLD SET SIZE"', header[0].strip())

    # The two numbers, each over its own denominator, and the rule they are read by.
    cost = _3076_paired(_3076_artifact("x3076r-81-control_seg")[0],
                        _3076_artifact("x3076r-81-arm_seg")[0])
    gain = _3076_paired(_3076_artifact("x3076r-probe-control_seg")[0],
                        _3076_artifact("x3076r-probe-arm_seg")[0])
    lines = text.splitlines()
    for word, stats in (("COST", cost), ("GAIN", gain)):
        at = [k for k, l in enumerate(lines)
              if l.startswith(f"{word}  over the") and "paired bootstrap" in l]
        assert len(at) == 1, (word, len(at))
        # A set note may write a negative with a typographic minus; the number is
        # the number, so fold it rather than forbidding the typography.
        body = lines[at[0] + 1].replace("\u2212", "-")
        for metric in DOC_METRICS:
            assert f"{metric} {stats[metric]['delta']:+.4f}" in body, (word, metric, body)
    assert "COST  over the 81-query gold set" in text and "GAIN  over the 10-query probe" in text
    for phrase in ("Ship is licensed only", "Revert / close #3075"):
        assert phrase in text, phrase


"""Append the node that pins the ANCHORING itself across a process boundary.

Why this node exists: the previous round of #3076 failed its `tests` rung at the gate
with two nodes red, and the reason was not the measurement — it was that the note and
the probe set were read through `Path.home()`, and the gate runs this file with `HOME`
pointed at `<round>/home`, whose `obsidian` is a clone of the vault taken when the
round OPENED (`gate.py:1595` sets `"HOME": str(home)`; `worktree.ensure_round_home:78`
builds the farm). The trial's note was repaired by a vault land AFTER the code round
opened, so the gate graded superseded prose, and an earlier configuration skipped all
six nodes for the same reason. `ACCOUNT_HOME` / `production_data_root()` are the
production answer whatever `$HOME` says.

A node that merely asserts `TRIAL_VAULT == ACCOUNT_HOME / "obsidian"` in-process is
graded on the same interpreter that got it right by luck; the failure mode lives in a
CHILD process whose environment differs. So this node launches `python -c` with a
deliberately bogus `HOME` and asks the module, imported in that child, which paths it
resolves — the exact seam the gate crosses.
"""
from pathlib import Path

PROBE = r"""
import sys, json
sys.path.insert(0, %(rootr)s)
import tests.test_eval_corpus_guard as m
print(json.dumps({
    "home": __import__("os").path.expanduser("~"),
    "vault": str(m.TRIAL_VAULT),
    "note": str(m.TRIAL_NOTE),
    "probe": str(m.TRIAL_PROBE),
    "live_yml": str(m.TRIAL_LIVE_YML),
    "repo": str(m.PRODUCTION_REPO),
    "dir": str(m.TRIAL_DIR),
    "account": str(m.ACCOUNT_HOME),
}))
"""


def test_the_3076_trial_paths_survive_the_home_the_gate_runs_them_under():
    """The six #3076 nodes must resolve the SAME production paths in a child whose
    `$HOME` is not the real one, because the gate runs this file under exactly such a
    `$HOME` (`scripts/automod/gate.py:1595`) — so a trial read that follows `$HOME`
    resolves through the round's farm instead of the account home, which is where
    SM_20261020_175859's two nodes failed and the six before them skipped.

    The child prints eight values. Six are the trial's own paths and each must equal
    the constant this module holds however the child's `$HOME` is set: `TRIAL_VAULT`
    (the vault the note and probe live in), `TRIAL_NOTE` and `TRIAL_PROBE` (clause 1
    and clause 4's documents), `TRIAL_DIR` (the trial's scratch, production-anchored at
    `ecddc4d3`), `TRIAL_LIVE_YML` (`~/.config/qmd/index.yml`, the no-touch proof's
    subject — a mirrored copy would let the guard "prove" the file was untouched by
    reading a clone of it) and `PRODUCTION_REPO` (`app.paths.LIVE_CHECKOUT`, whose paths
    the note prints verbatim). The seventh is the child's `os.path.expanduser("~")`,
    which must be the bogus one — proof the environment took — and the eighth is the
    child's `ACCOUNT_HOME`, which under that bogus `$HOME` must still equal THIS
    process's `ACCOUNT_HOME`: `app/data_root.py:77` derives it from `getpwuid`. That
    difference between two homes inside one dict is the whole property the six anchors
    lean on, and the reason the comparison is against the constant and never against
    `Path.home()` — at the gate those two are different directories.
    """
    import json
    import subprocess

    bogus = Path("/tmp/definitely-not-the-real-home-3076")
    assert bogus != Path.home(), "the fixture home must differ from the real one"

    proc = subprocess.run(
        [str(PY), "-c", PROBE % {"rootr": repr(str(ROOT))}],
        cwd=str(ROOT), env={"PATH": "/usr/bin:/bin", "HOME": str(bogus),
                            "PYTHONPATH": str(ROOT)},
        capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr[-2000:]
    got = json.loads(proc.stdout.strip().splitlines()[-1])

    assert got["home"] == str(bogus), got
    # Each expectation is built from the constant THIS MODULE anchored, never from
    # `Path.home()`. The gate runs this file with `$HOME` at the round's mirrored home
    # (`scripts/automod/gate.py:1595` → `<round>/home`), so there the parent's
    # `Path.home()` is NOT the account home, and a claim written with `Path.home()`
    # accuses a correctly-anchored child of following the bogus `$HOME`. That is this
    # node's own defect restated inside the assertion meant to catch it: its first gate
    # run failed at `account`, then at
    # `got["vault"] == str(Path.home() / "obsidian")` — `'/home/alansrobotlab/obsidian'
    # != '/home/alansrobotlab/lloyd-work/<round>/home/obsidian'` — so on a bare shell it
    # could only ever pass where the bug is invisible. A $HOME-independence claim needs
    # a $HOME-independent name on BOTH sides of the `==`.
    assert got["account"] == str(ACCOUNT_HOME), (
        f"the child's ACCOUNT_HOME ({got['account']}) is not this process's "
        f"({ACCOUNT_HOME}), so app.data_root stopped being $HOME-independent and "
        "every anchor below is a lie")
    for key, mine in (("vault", TRIAL_VAULT), ("note", TRIAL_NOTE),
                      ("probe", TRIAL_PROBE), ("live_yml", TRIAL_LIVE_YML),
                      ("repo", PRODUCTION_REPO), ("dir", TRIAL_DIR)):
        assert got[key] == str(mine), (key, got[key], str(mine))
    assert got["note"].endswith("/eval/measurements/lloyd-architecture-ab-2026-10-20.md"), got
    assert got["probe"].endswith("-probe.yaml") and got["probe"].startswith(got["vault"]), got
    # The case that exists only at the gate: when this process is itself under a
    # steered `$HOME`, an anchored path and a `$HOME`-built path are different FILES, so
    # "nothing followed it" becomes a claim that can fail. On a bare shell
    # `Path.home() == ACCOUNT_HOME` and this adds nothing to the loop above.
    if Path.home() != ACCOUNT_HOME:
        for key in ("vault", "note", "probe", "live_yml", "repo", "dir"):
            assert not Path(got[key]).is_relative_to(Path.home()), (
                key, got[key], f"resolves under the steered home {Path.home()}, so the "
                "gate would be grading a mirror of the very file it is certifying")
    # And the anchored files are really readable: a guard that "passes" because it
    # skipped is what cost the previous round its gate.
    for key in ("note", "probe", "live_yml"):
        assert Path(got[key]).is_file(), (key, got[key])


# --------------------------------------------------------------------------- #
# 2026-10-20 round SM_20261020_234603 — #3086: the one tally #3076's repair left
# behind. §3 of the measurement note asserts "The upper bound is genuinely high"
# and prints, three lines under that assertion, the artifact's own summary as
# `{"queries":10,"gold_in_top10":0,"gold_top1":0,"mean_reciprocal_rank":0.0}`.
# That zero is not a measurement. The trial's runner ranks each query with
#     rank = next((i + 1 for i, f in enumerate(files) if f.endswith("/" + gold)), None)
# (`run_trial.py:527`), and the `files` it tests are the RAW hits the fork returned:
# `qmd://lloyd-architecture/<name>?index=arm`. It is the `?index=arm` SUFFIX, not the
# `qmd://` scheme, that defeats every `endswith`, so all ten `rank_in_named_collection`
# values are null and the summary counts 0 / 0 / 0.0 for a run that was in fact finding
# the gold document. Read past the bug, the SAME artifact's per-query `top5` puts gold
# in the top five for 9 of 10 queries and at rank 1 for 7 of 10. The runner is untracked
# runtime scratch under `~/lloyd-data/eval/3076/` — outside the repo and outside the
# vault — so its summary will keep reading zero, and the note is the only durable place
# the correction can live. Which is also the hazard: a re-run regenerates `upper.json`,
# and then the quoted zero ages out together with the explanation beside it. So the
# note quotes both numbers, and the node below recomputes them from the artifact and
# goes red the moment the note's copy stops matching — a stale zero becomes a failing
# test, not a silent citation.
#
# What the tally may NOT say: anything about rank 6-10. `top5` is truncated at five
# hits, so the one miss (`research-pipeline`) is only ever shown as "not in the first
# five". A note sentence writing the recomputed count as `gold_in_top10 = 9` would put
# a new unbacked number where the old one was corrected, so clause 4's ban is checked
# over the whole section rather than only over the sentences that carry a figure.
# --------------------------------------------------------------------------- #

#: The spellings that would turn a top-5 tally into a ten-deep claim. Checked against
#: every non-anchor line of §3, so the bound holds across the section's prose and not
#: just across the one sentence that quotes the figures.
UPPER_OVERREACH = ("top-10", "top 10", "top ten", "in 10", "in ten")

#: The §3 needles that make the artifact's own zero explainable rather than merely
#: quoted: the file that computes it, the line that computes it, the expression that is
#: wrong, the suffix that makes it wrong, and the field that comes back null.
UPPER_BUG_NEEDLES = ("run_trial.py", "run_trial.py:527", "endswith", "?index=arm",
                     "rank_in_named_collection", "untracked")

#: The anchor key §3 carries its recomputed copy under, and the keys it must carry.
UPPER_RECOMPUTED_KEYS = ("queries", "gold_in_top5", "gold_top1", "misses")

#: Attribute names through which a guard could read a steered `$HOME`. `Path.home` and
#: `os.path.expanduser`/`expandvars` are the three spellings that resolve to whatever
#: home the interpreter was handed, so refusing these ATTRIBUTES — rather than a
#: rendered call string — is the ban that can actually fire. See the node that uses it.
HOME_READER_ATTRS = ("home", "expanduser", "expandvars")


def _3076_home_reads(tree) -> set[str]:
    """The attribute names in `tree` through which a path could be built off a steered
    `$HOME` — the ONLY spelling of this ban that can fail.

    The first attempt of this round wrote it as `not [c for c in called if
    c.endswith("home()")]` over `ast.unparse(node.func)`, and `ast.unparse` of a
    `Path.home()` call's FUNC is `Path.home`: the parentheses belong to the Call node,
    not to its func, so no source has ever produced a rendered func ending in
    `home()`. Review caught it; the review rung is right that an assertion which cannot
    fail is worse than none, because it reads as coverage. Matching the ATTRIBUTE is the
    same ban with a failure mode: whatever you do to the result — call it, divide it
    into a path, assign it — the read of `home`/`expanduser`/`expandvars` is an
    `ast.Attribute` node in the source. It is a helper rather than an inline expression
    so the node can run it against a positive control, not only against the node it is
    guarding.
    """
    import ast

    return {node.attr for node in ast.walk(tree)
            if isinstance(node, ast.Attribute) and node.attr in HOME_READER_ATTRS}


def _3076_upper_names(top5) -> list[str]:
    """One hit list as the basenames it names, gold-comparable.

    `run_trial.py:528-530` already strips the `qmd://lloyd-architecture/` prefix on its
    way into `top5`, so the stored strings are `<name>?index=arm` and the `?index=`
    suffix is ALL that is left to strip. The trailing split on `/` is a deliberate
    no-op today: it keeps this reader correct if a re-run ever stores the raw URI, and
    it means a node never fails for the wrong reason by insisting on a prefix the
    artifact stopped writing.
    """
    return [h.split("?index=")[0].split("/")[-1] for h in (top5 or [])]


def _3076_upper_tally(artifact: dict) -> dict:
    """gold-in-top-5 and rank-1 over `queries[].top5` — the artifact read past its own
    broken summary, from the per-query lists rather than from any `rank` field (every
    one of which is null, which is the bug, not the result)."""
    queries = artifact["queries"]
    hit5, rank1, misses = 0, 0, []
    for q in queries:
        names = _3076_upper_names(q.get("top5"))
        # The shape the arithmetic above depends on, asserted rather than assumed: a
        # hit list that came back longer than five, or still carrying a scheme or a
        # suffix, would make `gold_in_top5` a number computed on junk.
        assert len(names) <= 5, (q["id"], names)
        assert all("?" not in n and "/" not in n for n in names), (q["id"], names)
        if q["gold"] in names:
            hit5 += 1
        else:
            misses.append(q["id"])
        if names and names[0] == q["gold"]:
            rank1 += 1
    return {"queries": len(queries), "gold_in_top5": hit5, "gold_top1": rank1,
            "misses": sorted(misses)}


def _3076_section(text: str, heading: str) -> str:
    """The note's one section that opens with `heading`, up to the next `## ` heading.

    A section, not a `file:line` slice: this note has already been re-issued once
    (`aeaceeae` repaired its listing, its tables and its no-touch block), and every
    line number in it moved. The heading is the address that survives an edit.
    """
    lines = text.splitlines()
    at = [k for k, l in enumerate(lines) if l.startswith(heading)]
    assert len(at) == 1, f"want exactly one line starting {heading!r}, found {len(at)}"
    rest = lines[at[0] + 1:]
    end = next((k for k, l in enumerate(rest) if l.startswith("## ")), len(rest))
    return "\n".join(rest[:end])


def test_the_3076_note_requotes_the_upper_bound_the_summary_cannot_report():
    """Clauses 1-4: §3 quotes the named-collection upper bound as `upper.json` actually
    supports it — gold in top-5 for 9 of 10 queries and gold at rank 1 for 7 of 10 — on
    a `<!-- 3076:upper:recomputed -->` anchor the existing anchor parser reads, keeps the
    artifact's own all-zero summary verbatim beside it, and says in the same section why
    that zero is a path-form bug in the untracked runner.

    Both directions are pinned. The note's anchor must equal the tally recomputed here
    from `queries[].top5`, so a re-run that changes the artifact turns this node red
    instead of leaving the note quoting a stale number; and the note's copy of the
    artifact's `summary` must equal the artifact's `summary`, so the zero the note
    prints stays the zero the file holds. Neither figure may be worded as a ten-deep
    result: `top5` stops at five hits, so the artifact cannot support a rank 6-10 claim
    about the one miss, `research-pipeline`.
    """
    require_live_data(TRIAL_UPPER, "the #3076 named-collection upper-bound artifact",
                      kind="file")
    require_live_data(TRIAL_NOTE, "the #3076 measurement note", kind="file")

    art = json.loads(TRIAL_UPPER.read_text())
    want = _3076_upper_tally(art)
    # The ANCHOR MAP IS READ OUT OF §3, NOT OUT OF THE WHOLE NOTE. Both clauses are
    # §3-clauses: clause 1 asks for the recomputed line in that section and clause 2
    # asks for the zero "in the same section" as its explanation, so an anchor lifted
    # into §4 or an appendix has to be red, not green-and-shelved. The parser scans the
    # text it is handed, so handing it the section is what makes placement checkable;
    # the first attempt of this round parsed the whole file and the review rung named
    # it as the one clause-1 gap. (The zero line is separately re-checked as a §3 line
    # below, so a §3-scoped map and a §3-scoped line test cannot disagree.)
    sec = _3076_section(TRIAL_NOTE.read_text(), "## 3.")
    anchors = _3076_anchor_map(sec, "upper")

    # Clause 1: the recomputed figures are there, on an anchor line, and they are the
    # artifact's own numbers — 9 of 10 in top-5 and 7 of 10 at rank 1 as this run stands.
    assert "recomputed" in anchors, (
        f"§3 carries no `<!-- 3076:upper:recomputed -->` anchor (keys present: "
        f"{sorted(anchors)}), so the section still quotes only the broken summary")
    rec = anchors["recomputed"]
    assert tuple(rec) == UPPER_RECOMPUTED_KEYS, sorted(rec)
    assert rec == want, (
        f"the note's anchor says {rec} but recomputing upper.json's per-query top5 "
        f"gives {want}: the tally in the note is not the artifact's tally")
    assert want["queries"] == 10, want
    assert (want["gold_in_top5"], want["gold_top1"]) == (9, 7), (
        f"the artifact now tallies {want['gold_in_top5']}/{want['queries']} in top-5 and "
        f"{want['gold_top1']}/{want['queries']} at rank 1, not the 9 and 7 the note and "
        "the item both quote — the trial was re-run, and §3 has to be rewritten, not "
        "this assertion widened")
    assert want["misses"] == ["research-pipeline"], want

    # Clause 2: the artifact's own summary is still quoted, verbatim, still zero, and
    # still the artifact's own — and the section states why it reads that way.
    assert "summary" in anchors, f"the verbatim zero line was dropped: {sorted(anchors)}"
    assert anchors["summary"] == art["summary"], (
        f"the note prints {anchors['summary']} where upper.json holds {art['summary']}: "
        "a re-run changed the artifact and the note's quotation of it is now stale")
    assert anchors["summary"]["gold_in_top10"] == 0 == anchors["summary"]["gold_top1"], (
        "the summary stopped being the broken one — if the runner was fixed at source, "
        "§3's explanation is obsolete and has to be rewritten, not left beside a zero "
        "that no longer exists")
    assert anchors["summary"]["mean_reciprocal_rank"] == 0.0, anchors["summary"]
    assert [q.get("rank_in_named_collection") for q in art["queries"]] == [None] * len(
        art["queries"]), "some rank is no longer null, so the endswith bug is gone"
    for needle in UPPER_BUG_NEEDLES:
        assert needle in sec, f"§3 no longer names {needle!r}: the zero is quoted but " \
                              "no longer explained, and a reader is left to cite it"
    assert any(l.startswith("<!-- 3076:upper:summary -->") for l in sec.splitlines()), \
        "the zero must stay visible as its own line in §3, not paraphrased into prose"

    # Clause 1 again, in prose: the two figures are quoted as counts of ten queries,
    # each beside the window that supports it — 9 next to top-5, 7 next to rank 1.
    for num, windows in ((want["gold_in_top5"], ("top-5", "top 5", "top five")),
                         (want["gold_top1"], ("rank 1", "rank-1", "first place"))):
        quoting = [l for l in sec.splitlines()
                   if re.search(rf"\b{num} of {want['queries']}\b", l)]
        assert quoting, f"§3 never states {num} of {want['queries']} in words"
        for line in quoting:
            assert any(w in line for w in windows), (num, windows, line)

    # Clause 4: nowhere in the section does any figure become a ten-deep claim. Only
    # anchor lines are exempt, and they are the artifact's own key names.
    for line in sec.splitlines():
        if line.startswith("<!-- 3076:"):
            continue
        assert not any(s in line for s in UPPER_OVERREACH), (
            f"§3 says something ten-deep on a source truncated at five hits: {line!r}")


def test_the_3076_upper_bound_guard_is_anchored_read_only_and_launches_nothing():
    """Clause 5, read off the AST of the node above rather than off its prose: it opens
    `upper.json` and the note through production-anchored constants, skips BY NAME
    through `require_live_data` when either is absent, imports no way to launch a
    process, and calls no `$HOME`-derived path constructor — the gate runs this file
    with `HOME` at the round's farm (`scripts/automod/gate.py:1595`), where a steered
    home names a mirror or nothing at all.

    `ast` and not a substring scan, because the node's own docstring has to be ALLOWED
    to name the things it must not do: a `grep`-style check would fail for writing this
    paragraph. What is checked is the call graph of the compiled function, which is the
    thing that could actually re-run a trial or spend a GPU.
    """
    import ast
    import inspect

    target = test_the_3076_note_requotes_the_upper_bound_the_summary_cannot_report
    tree = ast.parse(inspect.getsource(target))
    called = [ast.unparse(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)]
    imported = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import)
                for alias in node.names}
    imported |= {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}

    # No way to run anything: clause 3 is a read of an existing artifact, and a node
    # that shells out is a node that could re-run the trial the item forbids.
    assert not [c for c in called if c.split(".")[0] in
                {"subprocess", "os", "pty", "signal"}], called
    assert not {"subprocess", "os", "pty"} & imported, sorted(imported)
    # No path built from the environment: `ROOT` is this tree, and at the gate that is
    # the round's worktree, not the trial's scratch or the vault.
    assert "ROOT" not in names, sorted(names)
    # Finding (a), the review rung's own words: the previous commit's
    # `not [c for c in called if c.endswith("home()")]` could never fail, because
    # `ast.unparse` of a `Path.home()` call's func is `Path.home` — the parens are the
    # Call's, not the func's. The ban now reads the ATTRIBUTE, and runs against a
    # positive control in the same breath: a snippet holding all three steerable-home
    # spellings has to be flagged by the same helper, or the assertion below is being
    # satisfied by absence rather than by detection. The control is the part an
    # unfalsifiable assertion was missing.
    assert not _3076_home_reads(tree), _3076_home_reads(tree)
    control = ast.parse(
        "from pathlib import Path\nimport os\n"
        "a = Path.home() / 'lloyd-data'\n"
        "b = os.path.expanduser('~/lloyd-data')\n"
        "c = os.path.expandvars('$HOME/lloyd-data')\n"
        "d = Path.home().joinpath('x')\n")
    assert _3076_home_reads(control) == {"home", "expanduser", "expandvars"}, (
        _3076_home_reads(control), "the ban detects nothing, so it bans nothing")

    # Skips by name, on both of the two files it reads, both of which are files.
    guards = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
              and isinstance(node.func, ast.Name) and node.func.id == "require_live_data"]
    guarded = {ast.unparse(call.args[0]) for call in guards if call.args}
    assert {"TRIAL_UPPER", "TRIAL_NOTE"} <= guarded, (sorted(guarded), len(guards))
    for call in guards:
        kwargs = {kw.arg: ast.unparse(kw.value) for kw in call.keywords}
        assert kwargs.get("kind") == "'file'", ast.unparse(call)
    assert all(isinstance(call.args[-1], ast.Constant) for call in guards
               if call.args), "each skip names WHICH piece is missing"

    # And the constants it reads through are production-anchored, whatever `$HOME`
    # the interpreter was started with.
    assert TRIAL_UPPER == TRIAL_DIR / "upper.json"
    assert TRIAL_DIR == production_data_root() / "eval" / "3076"
    for path in (TRIAL_UPPER, TRIAL_NOTE):
        assert path.is_absolute() and path.is_relative_to(ACCOUNT_HOME), (
            path, ACCOUNT_HOME, "not anchored at the account home, so at the gate this "
            "guard would be certifying a mirror of the file it is certifying")


# ── #3342: the witness behind §3's upper bound, committed ──────────────────────
#
# §3 of `eval/measurements/lloyd-architecture-ab-2026-10-20.md` prints two tallies of the
# same trial: the artifact's own `{"gold_in_top10":0,"gold_top1":0}` and, eight lines
# later, the recomputed `{"gold_in_top5":9,"gold_top1":7}`. The node above this section
# re-derives both figures from `~/lloyd-data/eval/3076/upper.json` and SKIPS BY NAME when
# that file is absent — it calls `require_live_data(TRIAL_UPPER, ..., kind="file")`, and the
# meta-node ending just above this header is what pins those two named skips — so on a
# fresh checkout, another machine, or once the scratch has been swept it stays silent
# instead of confirming anything. The node that reads the tracked copy UNCONDITIONALLY,
# skipping on nothing but the note, is
# `test_the_committed_3076_upper_bound_witness_still_reproduces_the_quoted_tally` below: no
# tree is green on the strength of the live reading alone, and §3's own "What is pinned, and
# by which guard" paragraph says this in the same order. Both readings are correct where
# they run, and the live one was the whole hazard: `upper.json` is the trial's scratch, and
# the trial regenerates it. The provenance of the copy committed here is therefore the
# provenance of the run it witnessed, fixed at the moment it was copied:
#
#   * source: `/home/alansrobotlab/lloyd-data/eval/3076/upper.json`, mtime
#     `2026-10-20T08:09:08-0700` (the artifact's own `ran_at` is
#     `2026-10-20T15:09:06.694580+00:00`, the same instant), 120 lines, 2,452 bytes,
#     md5 `dc939960a33f1a68e5baed5895f25f03`;
#   * the runner that wrote it, `~/lloyd-data/eval/3076/run_trial.py`, is UNTRACKED
#     runtime scratch: `~/lloyd-data` is not a git repository at all, so nothing under it
#     is versioned and neither file is fixable in-repo or in-vault;
#   * its `summary` is a path-form bug, not a measurement: `run_trial.py:527` ranks a
#     query with `f.endswith("/" + gold)` over the raw hits the qmd fork returned —
#     `qmd://lloyd-architecture/<name>?index=arm` — and the `?index=arm` SUFFIX defeats
#     every `endswith`, so all ten `rank_in_named_collection` values are null and the
#     summary counts 0 / 0 / 0.0 for a run that was finding the gold document.
#
# So the bytes had no history: a re-run, a sweep or a deleted scratch directory ages both
# the quoted zero and the recomputed tally with nothing left to check them against. They
# are committed as witness — `tests/fixtures/eval_3076_upper.json`, admitted past the root
# `*.json` rule by one scoped negation in `tests/fixtures/.gitignore`, in the tree rather
# than in the vault's `backlog/data/` store because a pin has to travel with the code that
# reads it. Being a witness is a limit on what these nodes may claim: the guard on the
# LIVE artifact stays where it is, reading `TRIAL_UPPER`, so a trial re-run still turns it
# red. Nothing here repoints it, and nothing here re-runs it.
#
# Four nodes below, one hazard each: the tracking node asks git whether these bytes are
# admissible AND in the index; the re-derive node reads only the committed copy and compares
# its tally with §3's anchor; the meta-node pins that re-derive node's skip set to the note
# alone; and `test_the_committed_3076_upper_bound_witness_is_the_bytes_its_provenance_records`
# hashes the copy against the md5 above and pins this block's own numbers, so the provenance
# cannot be softened into prose about a different run. No node here opens the live scratch to
# compare it with the copy — that comparison would go red the first time the trial is re-run,
# which is the ordinary future of an UNTRACKED scratch directory, and the durable form of the
# claim is the hash of the bytes we chose to keep.
#
# The fixture path is built from `ROOT`, and that is not the `$HOME`-steering the block
# above forbids: the ban there exists because `ROOT` at the gate is the round's worktree,
# which is the WRONG place for the trial's scratch and the vault. For a file that lives in
# the tree, the round's worktree is exactly the right place — it is the tree the diff was
# made in, and the only one in which "is this committed?" has an answer.

#: The committed witness, and the name it has in this tree's index.
EVAL_3076_FIXTURE_REL = "tests/fixtures/eval_3076_upper.json"
EVAL_3076_FIXTURE = ROOT / "tests" / "fixtures" / "eval_3076_upper.json"
#: A sibling name no negation rescues, so it exists to be ignored. Without it, a
#: `check-ignore` answer of "the negation covers it" is indistinguishable from a
#: `check-ignore` that answers that way to everything — which is what a broken positive
#: control always looks like.
EVAL_3076_FIXTURE_CONTROL_REL = "tests/fixtures/eval_3076_upper.control.json"
#: The witness's own recorded shape: `wc -l -c` of the source, and the instant the trial
#: stamped into it. Both are assertions, not decoration: the line count is what
#: re-deriving the report from the copy means, and the stamp is what makes a re-run's
#: file count as a different run rather than as an edit of this one.
EVAL_3076_FIXTURE_LINES = 120
EVAL_3076_FIXTURE_BYTES = 2452
EVAL_3076_FIXTURE_RAN_AT = "2026-10-20T15:09:06.694580+00:00"
#: Byte-identity as a hash rather than as prose. The line/byte counts, the stamp, the tally
#: and the summary together do NOT pin these bytes: renaming the second hit of the `qmd`
#: query `"subliminal.md?index=arm"` → `"sublimina1.md?index=arm"` — same length, and a
#: NON-gold name, so no gold position moves — keeps 120 lines, 2,452 bytes, the `ran_at`, all
#: ten null ranks and the tally at 9 / 7, and would pass every other node in this section
#: while no longer being the file the trial wrote.
EVAL_3076_FIXTURE_MD5 = "dc939960a33f1a68e5baed5895f25f03"
#: The source of these bytes, as a path under the data root. Kept as a constant so the
#: block's prose and the path the landed node reads can be compared by ALGEBRA: the provenance
#: node below asserts this is where `TRIAL_UPPER` sits under `production_data_root()`, so the
#: block cannot name some other file and stay green — and it does that without opening the
#: artifact, which is the bound the rest of this section honours.
EVAL_3076_SOURCE_REL = "eval/3076/upper.json"
#: The source's recorded mtime, and why it is a constant and not a live `stat()`: the whole
#: premise of committing these bytes is that the scratch they came from is expected to be
#: regenerated or deleted, so an assertion that opened it would go red in the ordinary case
#: and train readers to delete the assertion. The mtime is therefore witness prose, pinned to
#: appear beside the constant that spells it, and the live check that keeps a re-run visible
#: belongs to the node clause 4 leaves where it is.
EVAL_3076_SOURCE_MTIME = "2026-10-20T08:09:08-0700"
#: The section header of this block, and the header of the section that follows it — the
#: bounds the provenance reader slices on. Named here rather than spelled inside a node so a
#: reworded header makes the reader fail loudly instead of reading an empty span and reporting
#: a clean block.
EVAL_3076_PROVENANCE_HEADER = "# ── #3342: the witness behind §3's upper bound, committed"
EVAL_3076_NEXT_SECTION = "# ── #3166: the #1599 block in `eval/run_eval.py`"
#: What this section must keep saying, and how often. A needle has to appear at least TWICE,
#: which is the difference between a record and a claim: once is where the block says it, once
#: is the constant or assert message that checks it. Deleting the block, or retyping a figure
#: out of it, drops a count to 1 and fails. The cautionary case is the section that follows
#: this one: a block claiming a config drift in the present tense, which had already ended the
#: day after it was written and stayed in the file for three weeks because nothing in the tree
#: compared the comment to the config it described.
EVAL_3076_PROVENANCE_NEEDLES = (
    EVAL_3076_SOURCE_REL,                                    # where the bytes came from
    EVAL_3076_SOURCE_MTIME,                                  # when the source last changed
    EVAL_3076_FIXTURE_RAN_AT,                                # when the trial stamped them
    EVAL_3076_FIXTURE_MD5,                                   # which bytes they are
    "run_trial.py:527",                                      # the ranking line
    "endswith",                                              # the failed predicate
    "UNTRACKED",                                             # what the runner is
)
#: And the one thing this section must never say. #3736 found the block claiming the live §3
#: node re-derives its tallies unconditionally, every single time the suite runs, when the node
#: in fact skips by name — false from `e9e707d4` to `6782277b` (2026-11-03) with nothing in the
#: tree to catch it, which is why the reword alone is not the fix. Spelled as TWO ADJACENT
#: LITERALS, which Python joins at compile time: the value IS the phrase, while this file keeps
#: no copy of the string it forbids — a ban written as one literal would land inside the span it
#: bans, and would add a sixth hit to the repo-wide grep this item keeps at five. If you reach
#: this constant because the assert below fired, reword the comment; do not edit the constant.
EVAL_3076_ALWAYS_RUNS_PHRASE = "on every gate" " run"


def _3076_provenance_span(src: str) -> str:
    """This section's own source: its header up to the next section's header.

    The end bound is searched for at a LINE START, because the string it looks for is also the
    value of a constant defined inside this very span — an unanchored `index` would stop the
    span at that definition and the node would then be grading a fragment and reporting the
    tail of the section as clean.
    """
    start = src.index(EVAL_3076_PROVENANCE_HEADER)
    return src[start:src.index("\n" + EVAL_3076_NEXT_SECTION, start)]


def _3076_provenance_missing(span: str) -> tuple[str, ...]:
    """Which provenance needles the given source says fewer than twice."""
    return tuple(n for n in EVAL_3076_PROVENANCE_NEEDLES if span.count(n) < 2)


def _3076_always_runs_claimed(span: str) -> bool:
    """Whether the given source text reclaims the unconditional-runs claim #3736 deleted.

    A helper rather than a bare `not in` at the assert site, the way `_3076_provenance_missing`
    is one, so the node can run it against a planted positive control: a reader that cannot see
    the phrase — a constant whose literals stopped spelling one string — would report a clean
    block for a block that has taken the falsified claim back, and an inert ban is worse than no
    ban because it reads as coverage.
    """
    return EVAL_3076_ALWAYS_RUNS_PHRASE in span


def _3076_guarded_reads(tree) -> set[str]:
    """The paths one guard skips ON — the first argument of each of its
    `require_live_data(...)` calls, as written in the source.

    A helper, not an inline comprehension, so the node that uses it can run it against a
    positive control: a skip-set reader that detects nothing would report an empty set
    for a guard that skips on six files, and "its skip set names the note only" would be
    satisfied by the reader being broken rather than by the guard being lean.
    """
    import ast

    return {ast.unparse(call.args[0]) for call in ast.walk(tree)
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
            and call.func.id == "require_live_data" and call.args}


def test_the_3076_upper_bound_witness_is_tracked_despite_the_root_json_rule():
    """Clause 1, asked of the real mechanism on every run rather than assumed.

    The root `.gitignore` ends every new JSON in the tree (`.gitignore:42` is `*.json`),
    so this fixture is admissible only through one scoped negation in
    `tests/fixtures/.gitignore` — and `git add` of an ignored path is SILENT: it exits 0
    and commits nothing. That is family #11's failure mode in this directory: #2282's first
    round `git add`ed its calibration bytes past `*.calibration.json` without complaint, the
    suite stayed green, the fixture was not in the index, and the pin that was supposed to
    stop a claim aging stopped nothing at all.

    So ask `git check-ignore` what it resolves, and read the ANSWER rather than the exit
    status: `-v` exits 0 for ANY matching rule, a negation included, and prints the
    winning rule as `file:line:pattern` — a leading `!` on that pattern is what "the last
    rule says this is NOT ignored" looks like. The sibling name with no negation of its
    own is checked first and must come back ignored by a rule that is not the fixtures
    file, or "negation" for the fixture would mean nothing. `ls-files` then carries the
    half no ignore rule can prove: that these bytes are in this tree's index. That they are
    THOSE bytes — the clause's other word — is the hash the provenance node below asserts.
    """
    def rule(rel: str) -> tuple[int, str]:
        p = subprocess.run(["git", "-C", str(ROOT), "check-ignore", "--no-index", "-v", rel],
                           capture_output=True, text=True)
        return p.returncode, (p.stdout.strip().split("\t")[0] if p.stdout.strip() else "")

    ctl_code, ctl_rule = rule(EVAL_3076_FIXTURE_CONTROL_REL)
    assert ctl_code == 0 and ctl_rule and not ctl_rule.endswith(":!"), (
        f"positive control broken: {EVAL_3076_FIXTURE_CONTROL_REL} resolved to "
        f"{ctl_rule!r} (exit {ctl_code}), so `check-ignore` is not grading these paths at "
        "all and the assertion below is being satisfied by silence")
    assert not ctl_rule.startswith("tests/fixtures/"), (
        f"the control is being ignored by tests/fixtures/.gitignore itself ({ctl_rule}), so "
        "the negation block in that file is no longer a last-match-wins tail")

    code, matched = rule(EVAL_3076_FIXTURE_REL)
    assert code == 0 and matched.endswith(":!eval_3076_upper.json"), (
        f"{EVAL_3076_FIXTURE_REL} resolves to {matched!r} (exit {code}): the scoped "
        "negation is not the last matching rule, so `git add` of the witness would commit "
        "nothing and §3's figures would be back to having no history")

    tracked = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "--error-unmatch", EVAL_3076_FIXTURE_REL],
        capture_output=True, text=True)
    assert tracked.returncode == 0, (
        f"{EVAL_3076_FIXTURE_REL} is admissible but not in the index: "
        f"{tracked.stderr.strip() or tracked.stdout.strip()}")


def test_the_committed_3076_upper_bound_witness_still_reproduces_the_quoted_tally():
    """Clauses 2 and 3: §3's recomputed figures are derivable from the committed copy
    ALONE, and this node runs on a machine that has no `~/lloyd-data/eval/3076/`.

    `gold_in_top5` and `gold_top1` are re-ranked out of the copy's own `queries[].top5` —
    strip any `?index=` suffix, take the basename, compare it with that query's own
    `gold` — through the same helper the live-artifact node uses, so the two readings
    cannot disagree by arithmetic. They are then compared with the
    `<!-- 3076:upper:recomputed -->` anchor read out of §3 of the note: today both say 10
    queries, gold in the top five for 9 and at rank 1 for 7, one miss
    (`research-pipeline`), and any drift between the witness and the note's copy is this
    node going red. The note's verbatim quotation of the artifact's all-zero `summary` is
    pinned against the copy's `summary` too, so the zero stays the zero the file holds.

    The copy is read unconditionally and is in NO skip set: its absence is a deletion of a
    tracked file, which is a fact about the tree, not a machine that never had the trial's
    derived data — so it fails here rather than skipping into the same silence that
    `TRIAL_UPPER`'s absence already causes for the node above. The note is the only thing
    this node skips on, and the meta-node below pins that.
    """
    require_live_data(TRIAL_NOTE, "the #3076 measurement note", kind="file")
    assert EVAL_3076_FIXTURE.is_file(), (
        f"{EVAL_3076_FIXTURE_REL} is absent from a tree whose index carries it: the "
        "witness behind §3's upper bound is tracked bytes, not derived data")

    text = EVAL_3076_FIXTURE.read_text(encoding="utf-8")
    # NEWLINES, not `splitlines()`: the artifact's last byte is `}` with no newline after
    # it, so `wc -l` — which counts newline characters — says 120 where `splitlines()`
    # would count 121 fragments. The clause's re-derive is `wc -l -c` of the copy, so this
    # is the reading that has to be pinned, and an off-by-one here would be a witness that
    # cannot reproduce the figure the item quotes for it.
    assert text.count("\n") == EVAL_3076_FIXTURE_LINES, (
        f"the committed witness holds {text.count(chr(10))} newlines, not the "
        f"{EVAL_3076_FIXTURE_LINES} `wc -l` reports for the source it was copied from")
    assert len(text.encode("utf-8")) == EVAL_3076_FIXTURE_BYTES, (
        f"the committed witness is {len(text.encode('utf-8'))} bytes, not the "
        f"{EVAL_3076_FIXTURE_BYTES} `wc -c` reports for the source")

    art = json.loads(text)
    assert art["ran_at"] == EVAL_3076_FIXTURE_RAN_AT, (
        f"the copy's own stamp is {art['ran_at']}, not the trial's "
        f"{EVAL_3076_FIXTURE_RAN_AT}: these are no longer the bytes of that run, so they "
        "witness a different measurement and the block above this node is stale")
    want = _3076_upper_tally(art)
    assert (want["queries"], want["gold_in_top5"], want["gold_top1"]) == (10, 9, 7), want
    assert want["misses"] == ["research-pipeline"], want

    # The witness still witnesses the BUG as well as the correction: the summary is the
    # broken one, and every rank is still null. Were either to change, these bytes would
    # be from a run whose runner had been fixed, and §3's explanation would be prose about
    # a file that no longer behaves that way.
    assert art["summary"]["gold_in_top10"] == 0 == art["summary"]["gold_top1"], art["summary"]
    assert [q.get("rank_in_named_collection") for q in art["queries"]] == [None] * len(
        art["queries"]), "some rank is no longer null, so these are not the endswith-bug bytes"

    anchors = _3076_anchor_map(_3076_section(TRIAL_NOTE.read_text(), "## 3."), "upper")
    assert "recomputed" in anchors, f"§3 carries no recomputed anchor: {sorted(anchors)}"
    assert anchors["recomputed"] == want, (
        f"§3's anchor says {anchors['recomputed']} while the committed witness tallies "
        f"{want}: the note and the bytes it quotes have come apart")
    assert tuple(anchors["recomputed"]) == UPPER_RECOMPUTED_KEYS, anchors["recomputed"]
    assert anchors["summary"] == art["summary"], (
        f"§3 quotes {anchors['summary']} where the witness holds {art['summary']}: the "
        "verbatim zero is no longer the artifact's own")


def test_the_3076_witness_guard_skips_for_nothing_but_the_note():
    """Clause 3's bound, read off the AST of the node above rather than off its prose.

    The whole point of committing the bytes is a guard that still runs once the trial's
    scratch is gone, and that scratch is untracked data on one disk: a checkout that never
    ran the trial is ordinary, and so is the sweep or the re-run that replaces the directory.
    The gate's farm is a third case and a live one — its `<round>/home/lloyd-data` is its own
    tree with no `eval/3076` in it, which is why the sibling node's paths are production-
    anchored instead of `$HOME`-derived, as the comment above that node explains. A node that
    asked `require_live_data` about the fixture, or that called `_3076_require_trial()`, or
    that named `TRIAL_UPPER` at all, would go quiet exactly when the live data is gone — which
    is the only case in which it is load-bearing. So its skip set is asserted to name the
    NOTE AND NOTHING ELSE, and the same check is run over the whole module for the
    fixture's name: `TRIAL_UPPER` was left out of `_3076_require_trial()` for this reason
    (the comment at its definition says a guard's skip set has to name only what it
    actually opens), and a witness added to it later would silence itself.

    `ast`, for the reason the sibling meta-node gives: the skip set is a property of the
    compiled call graph, and a node's docstring must be allowed to name the things it must
    not do. The helper is run against a positive control in the same breath, because an
    assertion that detects nothing is the failure this file has been refused for twice.
    """
    import ast
    import inspect

    control = ast.parse(
        "def f():\n"
        "    require_live_data(A_NOTE, 'note', kind='file')\n"
        "    require_live_data(B_DIR, 'dir')\n")
    assert _3076_guarded_reads(control) == {"A_NOTE", "B_DIR"}, (
        _3076_guarded_reads(control), "the skip-set reader detects nothing, so the "
        "assertion below is satisfied by a broken helper rather than by a lean guard")

    target = test_the_committed_3076_upper_bound_witness_still_reproduces_the_quoted_tally
    tree = ast.parse(inspect.getsource(target))
    assert _3076_guarded_reads(tree) == {"TRIAL_NOTE"}, (
        _3076_guarded_reads(tree),
        "the witness guard skips on something besides the note, so it goes quiet in "
        "precisely the case it exists to grade")
    for call in [c for c in ast.walk(tree) if isinstance(c, ast.Call)
                 and isinstance(c.func, ast.Name) and c.func.id == "require_live_data"]:
        kwargs = {kw.arg: ast.unparse(kw.value) for kw in call.keywords}
        assert kwargs.get("kind") == "'file'", ast.unparse(call)
        assert isinstance(call.args[-1], ast.Constant), "each skip names WHICH piece"

    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    assert "EVAL_3076_FIXTURE" in names, (
        "the guard no longer reads the committed witness, so nothing re-derives the "
        "figures from the bytes this round committed")
    assert not {"TRIAL_UPPER", "TRIAL_DIR", "TRIAL_ARTIFACTS"} & names, (
        sorted(names), "the guard reached the live trial data, which is the sibling "
        "node's job and the thing that would make this one skip")
    called = [ast.unparse(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)]
    assert "_3076_require_trial" not in called, called
    assert not [c for c in called if c.split(".")[0] in
                {"subprocess", "os", "pty", "signal"}], called
    imported = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import)
                for alias in node.names}
    imported |= {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert not {"subprocess", "os", "pty"} & imported, sorted(imported)
    assert not _3076_home_reads(tree), _3076_home_reads(tree)

    # And the two skip sets this round must not have grown: the trial helper's, and every
    # `require_live_data` call in this file, none of which may name the witness.
    trial_guarded = _3076_guarded_reads(ast.parse(inspect.getsource(_3076_require_trial)))
    assert "TRIAL_UPPER" not in trial_guarded, sorted(trial_guarded)
    assert not any("EVAL_3076" in g for g in trial_guarded), sorted(trial_guarded)
    module_guarded = _3076_guarded_reads(ast.parse(Path(__file__).read_text(encoding="utf-8")))
    assert not any("EVAL_3076" in g for g in module_guarded), (
        sorted(module_guarded), "the committed witness was added to some guard's skip "
        "set, which makes a tracked file's absence read as a machine with no data")


def test_the_committed_3076_upper_bound_witness_is_the_bytes_its_provenance_records():
    """Clause 5 made gradable: the copy IS the bytes the block above says it is, and that
    block cannot be softened, retyped or deleted without this node failing.

    A hash of the committed file, not a re-read of the live scratch — and that choice is the
    substance of the node. The scratch is UNTRACKED and regenerates, so a node comparing the
    two would go red the first time the trial is re-run, which is the ordinary future of a
    scratch directory, and would teach whoever saw it to "fix" the failure by replacing the
    witness with the newer bytes. That is how a copy stops witnessing the run it was copied
    from, and it is why clause 4 leaves the live-artifact guard to the node already reading
    it. Hashing what we chose to keep is the durable half of "byte-identical to the source",
    and the rest of this section's pins do not add up to it between them: renaming a NON-gold
    hit keeps 120 newlines, 2,452 bytes, the `ran_at`, all ten null ranks and the tally at
    9 / 7, and would leave every other node green on bytes the trial never wrote.

    Then the prose, because a provenance that lives only in a comment is the failure the
    section after this one documents: each fact has to appear at least twice inside this
    section — once where the block records it, once in the constant or assert message that
    checks it — and the reader is run against a mangled copy in the same breath, since a
    needle count that detects nothing reports a clean provenance for provenance with its
    numbers deleted.
    """
    import hashlib

    digest = hashlib.md5(EVAL_3076_FIXTURE.read_bytes()).hexdigest()
    assert digest == EVAL_3076_FIXTURE_MD5, (
        f"the committed witness hashes to {digest}, not {EVAL_3076_FIXTURE_MD5}: these are no "
        "longer the bytes `run_trial.py:527` wrote, so §3's quoted zero and its recomputed "
        "tally have a witness in name only")

    assert TRIAL_UPPER == production_data_root() / EVAL_3076_SOURCE_REL, (
        TRIAL_UPPER, EVAL_3076_SOURCE_REL,
        "the source this section's provenance names is not the artifact the landed node reads, "
        "so the block is describing some other file")

    span = _3076_provenance_span(Path(__file__).read_text(encoding="utf-8"))
    assert "def test_the_3076_witness_guard_skips_for_nothing_but_the_note" in span, (
        f"the provenance span stops {len(span)} characters short of the end of this section, "
        "so the needle counts below are taken over a fragment and report its tail as clean — "
        "the end bound has to be the next section's header, matched at a line start")
    assert not _3076_provenance_missing(span), (
        _3076_provenance_missing(span),
        "a provenance fact of this witness is now stated only once in this section: the record "
        "and the assertion that checks it are meant to be two places, so that deleting or "
        "retyping one of them fails something")

    mangled = span.replace(EVAL_3076_SOURCE_MTIME, "")
    assert mangled != span, "the mtime needle is not in the span the reader is grading"
    assert _3076_provenance_missing(mangled) == (EVAL_3076_SOURCE_MTIME,), (
        _3076_provenance_missing(mangled), "the needle reader does not notice a provenance "
        "figure being deleted, so it pins none of them")

    planted = span.replace(EVAL_3076_FIXTURE_MD5, EVAL_3076_ALWAYS_RUNS_PHRASE, 1)
    assert planted != span and _3076_always_runs_claimed(planted), (
        "the control cannot plant the banned phrase into the span, so the absence assert below "
        "could never fire and pins nothing: `EVAL_3076_ALWAYS_RUNS_PHRASE` no longer spells one "
        "string, or the span stops before the text it would have to match")

    assert not _3076_always_runs_claimed(span), (
        EVAL_3076_ALWAYS_RUNS_PHRASE,
        "#3736: an unconditional-runs phrase is back inside this section's provenance, and it "
        "reads as false here because the live node the block describes is not a reading the "
        "gate is guaranteed to get — it calls "
        "`require_live_data(TRIAL_UPPER, ..., kind='file')` and the same for "
        "`TRIAL_NOTE`, so BOTH skip by name whenever the scratch `upper.json` is absent, which "
        "is what the meta-node "
        "`test_the_3076_witness_guard_skips_for_nothing_but_the_note` exists to pin. A fresh "
        "checkout, another machine, or one swept scratch and the live reading stays silent: "
        "#3736 deleted this wording on 2026-11-03 (`6782277b`) and this ban is what keeps the "
        "reword from rotting back. Say it skips by name. The ban is span-scoped, not repo-wide: "
        "the five legitimate uses elsewhere in `tests/` and `architecture/`, two of them this "
        "same prefix in the sense of a gate rung, are not this failure.")


# ── #3166: the #1599 block in `eval/run_eval.py` stated a drift that ended ─────
#
# The block said, in the present tense, that the tracked template declared fifteen
# collections where the live config declared fourteen. That disagreement died at
# `72112b77` (#1652, 2026-09-28) — the day AFTER #1599 wrote the sentence — so the
# file has been asserting a drift the nightly reports as zero for three weeks:
# `~/lloyd-data/_pipeline/reflection/qmd-index-maintenance-2026-10-22.json` records
# `config_drift.drift_count = 0` with `drift: []`, and the template and the live
# config parse to one identical set of fourteen names.
#
# Nothing could catch it, which is why it survived. `_suite_sweep()` in
# `tests/test_qmd_single_build.py` greps `-- tests/` only, and its collection-count
# phrase check is file-scoped on purpose — its own docstring says a suite-wide ban
# "would collide with a guard that is doing its job", namely the rail at
# `tests/test_qmd_index_template.py:163` that writes the forbidden literal into an
# assertion in order to forbid it — while `test_qmd_index_template.py:176` pins only
# the template's own count. So `eval/` was never swept, and a stale claim about a
# machine read as documentation. These nodes are the missing sweep for that
# directory. They read the block out of the file instead of trusting a line number,
# because line numbers move the moment anyone adds a sentence — the same reason
# #3161's sibling pins cut the watcher's comment positionally.

#: The retired figure, assembled from two pieces so this file cannot be its own hit.
#: `STALE_COLLECTION_COUNT` in `tests/test_qmd_single_build.py` is assembled for the
#: identical reason, and here it matters more: the acceptance check is a `git grep`
#: over `eval/`, a directory this diff edits.
STALE_COLLECTION_COUNT = "15" + " collections"

#: The last commit that changed `eval/run_eval.py`'s executable surface as `_executable`
#: in the re-stamp node below defines it — every line whose stripped form is not a `#`
#: comment, which INCLUDES a docstring line. `63d46756` (#3505) is a prose commit and the
#: anchor anyway for exactly that reason: it re-dated `indexed_paths`' cost figure and
#: touched nothing else, and a sentence dated inside a docstring moves this projection by
#: itself. #3166's `c2a57f9b` left the anchor at `7bf6db35` untouched because its edit sat
#: in the `#:` comment block above the `def`. A code change moves it deliberately, in the
#: shape `NON_COMMENT_SURFACE_ANCHOR` already takes in `tests/test_automod_code_rules.py`.
#: #3754 is that code change: `eval/run_eval.py` now writes an `observed_ranker` field
#: into every run artifact, read from `app/qmd_health.observed_ranker_record()` instead of
#: from `args.djev_rerank`, so the harness genuinely scores a richer record than the one
#: `63d46756` stamped and the anchor moves in the commit that did it, as the re-stamp node
#: below instructs. The named commit is the one carrying that field, so the projection
#: compares the file against itself by a different name: if the round's commit was rebased
#: on the way to `main`, the value below names the pre-rebase object, which still resolves
#: and still holds the same bytes — `63d46756` was itself such a name for its first weeks.
#: The harness moved a second time since: `15bc6fc5` ("information reach") added the
#: `documents_error(err)` fallback to `write_json`'s error payload, an executable line, and
#: left this value at `618a4b23` — which is why the re-stamp node went red on a tree whose
#: only eval change since was prose. It moves here, in the shape the node instructs; the
#: projection at `15bc6fc5` was byte-identical to that tree (1,980 executable lines, zero
#: moved). #4050 moved it a third time, by exactly one line: the refused `ceiling` node
#: gained a `remediation` — the labeler invocation and who may run it — beside every null
#: `ceiling.kind`. The counts are deliberately unchanged (1,980 executable lines, 2,735
#: total) because `architecture/` cites this file by absolute line number three times, one
#: of them content-checked by
#: `tests/test_eval_scorer.py::test_the_doc_s_citation_still_lands_on_the_conjunction`;
#: `tests/test_eval_ceiling_fields.py::test_the_harness_stays_line_count_neutral_for_cited_prose`
#: now pins all three. #4404 moved it a fourth time, and this time the move is the whole
#: point of the change rather than a side effect of one: `eval/run_eval.py` gained the
#: episodic-floor leg (`attach_episodic_floor_leg`, its `episodic_proxy_items` helper and
#: the `main()` call that files `episodic_floor_leg` into the artifact) plus the
#: collection-rooted slot resolver, so the harness genuinely scores and reads a surface
#: `fa88f11f` never had. No gold label was added to reach it — the corpus is still 86 `- id:` rows
#: with 0 `sessions/` labels — so the executable surface moved while the scored population
#: did not. The anchor names `d0eed5d6`, the commit carrying the leg, stamped in the commit
#: beside it because a commit cannot carry its own name; that object holds the bytes this
#: tree has, and the projection compares the file against itself by that name.
#:
#: #4580 moves it a fifth time, for the reason #4404's move was legitimate: the
#: `skills_search` nightly arm is behaviour, not prose — `score_skill_arm`,
#: `attach_skill_arm`, `skill_arm_line`, the `SkillArmUnavailable` refusal and the
#: `SKILL_ARM_*` constants above `build_parser`, the `--skill-arm` declaration itself,
#: and `main()`'s call that files `skill_hit_at_1` into `summary.overall` plus the line
#: it prints. Nothing was added to the scored corpus to reach it: the retrieval gold set
#: is still 86 `- id:` rows and the arm reads its own file,
#: `eval/skill_match_queries.yaml`, so the executable surface moved while the population
#: the retrieval metrics divide by did not — `git show --stat` on the landed commit below
#: lists no file under `eval/` but `run_eval.py`. It names `01766790`, the commit that
#: ARRIVED ON MAIN carrying the arm, stamped one commit later for that same self-naming
#: reason. Two shas were rejected to get here, and they failed differently:
#: `0003db69` (the arm's first upstream writing) is reachable from no ref at all, and
#: `307d4fb9` — the pre-squash sha #4580's round carried — was reachable from exactly one
#: ref, `refs/automod/rounds/SM_20261125_182723`, which `_rotate_refs` prunes to the last
#: 40. Reaching a rotating ref is the trap: `git show` succeeds and the bytes match, so
#: every projection above passes, until the ref ages out and the whole node goes red on a
#: tree nobody edited. `test_the_executable_surface_anchor_is_reachable_from_main` now
#: refuses that shape, and `01766790` passes it: `git merge-base --is-ancestor 01766790
#: HEAD` exits 0 and `git show 01766790:eval/run_eval.py` is byte-identical to this tree's.
#:
#: The 2026-11-25 hand sweep moves it a sixth time, for behaviour again: #4285's matched
#: ceiling population (`ceiling_population`, `attach_ceiling_population`, `_matched_halves`,
#: `_matched_suffix`, and the line-for-line rewiring of `ceiling_context`,
#: `_normalize_against_ceiling`, `summarize` and `print_table`) and #4297's
#: `escalate_refused_ceiling` plus its call below the baseline write. No scored query and
#: no scorer changed. It names `ee8fb7e3`, the #4297 commit, stamped one commit later for
#: the self-naming reason above. If the sweep lands rewritten (rebased, cherry-picked or
#: squashed) that sha is not an ancestor of main and must be re-stamped at the landed one.
#:
#: The 2026-11-26 hand sweep moves it a seventh time: #4033's opt-in `--linked-notes
#: {off,tail,inline}` (default `off`, so every baseline stays comparable) and its helpers
#: appended after `main`. No scored query and no scorer changed. It names `12d885ae`, the
#: #4033 commit, stamped one commit later; a rewritten landing must re-stamp it.
#:
#: The 2026-11-26 #4603 round moves it an eighth time, for behaviour again: the
#: machine-readable veto record (`BELOW_VETO`, `below_veto_record`, `attach_below_veto`,
#: wired into `ceiling_context` and `_ceiling_absent_fields`) and the reasons beside every
#: null ratio (`NO_CEILING`, `NO_SCORE`, `capless_reason`, `_explain_null_ratio`, called
#: from the guard that used to `continue` silently). The five edits above `main` are each
#: line-for-line — the guard gains one call, the two attaches gain one call each, and two
#: literal `0.80` become `lac.AGREEMENT_VETO` — so 1784-1785, 2210 and 2974 still hold and
#: every `architecture/` line citation still reads. No scored query and no scorer changed.
#: It named `985f44ea`, the #4603 commit, stamped one commit later for the self-naming
#: reason above; `git diff --name-only HEAD~1 HEAD -- eval/run_eval.py` is empty there. The
#: sentence that closed it is the one that came due: the landing arrived on `main` SQUASHED,
#: as `af6d7213`, which rewrote the sha both of that round's commits had carried. So
#: `985f44ea` was reachable from nothing but that round's rotating ref — the exact #4580
#: shape the node below refuses — and `test_the_executable_surface_anchor_is_reachable_from_main`
#: was red on `main` with no round's diff present: measured in this round's worktree at base
#: `af6d7213`, `pytest -m "not live_vault and not fault_injection"
#: tests/test_eval_corpus_guard.py` returned 1 failed, 84 passed, that node alone.
#:
#: #4606 moves it a ninth time, and moves only the stamp. No line of `eval/run_eval.py`
#: differs between `af6d7213` and this tree, so the executable projection, both corpus
#: function bodies, and the file's 3,482-line total are all `af6d7213`'s own bytes — this
#: round changes no harness code, it repairs the name that points at them. It names
#: `af6d7213`, the landed commit itself, which is why this re-stamp is complete in ONE commit
#: where the last three needed a second: a stamp naming an ALREADY-landed sha cannot be
#: rewritten by the landing of the commit that carries it, which is what made the eighth
#: stamp fragile. Verify: `git merge-base --is-ancestor af6d7213 HEAD` exits 0;
#: `git show af6d7213:eval/run_eval.py` is byte-identical to this tree's copy;
#: `git log -1 --format=%h af6d7213` prints the short sha this constant carries.
#:
#: #4701 moves it a tenth time, and this time the harness genuinely changed, which is the
#: only reason the projection above allows: the gold-set lexical-leakage block appends 284
#: lines below `main` and its four edits above `main` are line-for-line, so the executable
#: surface has new bytes and the anchor has to name the commit that carries them. It names
#: `6e045fb8`, its own round's change commit, stamped one commit later for the self-naming
#: reason the eighth stamp gave — a stamp cannot name its own sha — and
#: `git diff --name-only HEAD~1 HEAD -- eval/run_eval.py` is empty across the two, so the
#: tree this file reads is `6e045fb8`'s bytes exactly. That is also why this re-stamp is
#: NOT complete in one commit the way #4606's was: the landing arrives squashed and rewrites
#: the sha, so the re-stamp at the landed `main` commit stays owed (precedent `c6c07ab0`,
#: "#4399 re-stamp RUN_EVAL_CODE_ANCHOR at the landed commit"). The same leg is owed on the
#: stamp above, and that is measurable rather than predicted: at this round's base
#: `779f94bf`, `git merge-base --is-ancestor 018c66f0 HEAD` exits 1, so
#: `test_the_executable_surface_anchor_is_reachable_from_main` is red on `main` today with
#: no #4701 diff present — a #4702 owed leg, not a red this round introduces.
#: #4715 moves it an eleventh time, and for behaviour again: the report-only arm's absence
#: now counts itself (`skill_arm_absent_streak`, `skill_arm_absent_streaks_before`,
#: `_skill_arm_relabel`, and the streak argument `skill_arm_line` takes) and the `#4399`
#: comment above `SKILL_ARM_KEY` is re-typed line-for-line, so the executable surface has
#: new bytes and the anchor has to name the commit that carries them. It names `a862ab3a`,
#: the #4715 change commit, stamped one commit later for the self-naming reason above, and
#: `git diff --name-only HEAD~1 HEAD -- eval/run_eval.py` is empty across the two. The stamp
#: it replaces, `d07e24ed`, was that same change commit BEFORE `automod_start`'s resume
#: rebased the branch onto live main: a rebase rewrites shas just as a squash does, so the
#: old name stopped being an ancestor of HEAD — in this worktree `git merge-base
#: --is-ancestor d07e24ed HEAD` exits 1 where the same command on `a862ab3a` exits 0 and
#: `git show a862ab3a:eval/run_eval.py` is byte-identical here. So the hop is structural:
#: the squashed landing owes it again at the landed `main` commit (precedent `c6c07ab0`),
#: and until then the leg reads red as it already reads on `main` today (`6e045fb8`).
#:
#: #4710 moves it a twelfth time, and moves only the stamp. No line of `eval/run_eval.py`
#: differs between `7e8fb5dc` and this tree, so the executable projection and both corpus
#: function bodies below are `7e8fb5dc`'s own bytes — this round changes no harness code, it
#: repairs the name that points at them. It names `7e8fb5dc`, the landed `main` commit that
#: #4715's `a862ab3a` became when the landing squashed it: exactly the owed leg the two
#: paragraphs above predict, and the same one #4606 paid (`af6d7213`). One commit is enough
#: here for the reason #4606 gave — a stamp naming an ALREADY-landed sha cannot be rewritten
#: by the landing of the commit that carries it, which is what made the eighth and tenth
#: stamps fragile.
#:
#: That the old name was past hop-behind is measured, not assumed: at this round's base
#: `5081625d`, `git merge-base --is-ancestor a862ab3a HEAD` exits 1 AND
#: `git for-each-ref --contains a862ab3a --format='%(refname)'` prints nothing at all, so
#: #4715's round ref had already been rotated away by `ledger.py::_rotate_refs` when this was
#: read and the only thing keeping the `git show` assertions below green was a loose object
#: that `git cat-file -t a862ab3a` still resolves. That is #4580's shape one rotation further
#: along: the projection green, the lineage the prose asserted already gone, and the
#: reachability node the only thing reading the difference.
#: Its own three checks, true of `7e8fb5dc` as the twelfth stamp's target: `git merge-base
#: --is-ancestor 7e8fb5dc HEAD` exited 0 there, `git diff 7e8fb5dc HEAD -- eval/run_eval.py`
#: was empty, and `git log -1 --format=%h 7e8fb5dc` printed the short sha that constant then
#: carried. It is the newest stamp that carries the Verify block below.
#:
#: #4821 moves it a thirteenth time, and for behaviour again: `summary.overall` gains the
#: `ceiling_breach` dict (`CEILING_BREACH_KEY` and `_publish_ratio_and_breach`, which takes
#: over the ratio's final write inside `_normalize_against_ceiling`), and the agreement band
#: between `AGREEMENT_VETO` and 0.90 prints `AMBIGUOUS_BAND_VERDICT` instead of naming the
#: normalized gap. Everything new is appended after `main` and above the entry guard, and the
#: two edits above `main` are single-line swaps, so the file's `architecture/` line citations
#: still land and only the executable surface moved. It names `fb7ce41c0`, this round's change
#: commit, stamped one commit later for the self-naming reason the eighth stamp gave — a stamp
#: cannot name its own sha — and `git diff --name-only HEAD~1 HEAD -- eval/run_eval.py` is
#: empty across the two, so the tree this file reads is `fb7ce41c0`'s bytes exactly.
#:
#: Two earlier rounds of this same item were refused for writing that name down before the
#: lineage under it had settled, which is what the reachability node below exists for. The
#: first stamped `25bdaa6b8` and `automod_start`'s resume rebase rewrote the commit it named;
#: the second stamped `483eec396` and the landing's `promote._regate_after_move` rebase rewrote
#: its own — each round's `tests` rung failed on this one node, and the second's report is
#: `~/.local/state/lloyd-automod/rounds/SM_20261203_194926/gate.json`, the `rungs` entry named
#: `tests`. Re-measured here at `fb7ce41c0`, both names are #4580's shape exactly as the
#: twelfth-stamp paragraph above describes it: `git cat-file -e <sha>^{commit}` still exits 0
#: for each, because a rewritten commit survives as a loose object for a while, while
#: `git branch -a --contains <sha>` prints NOTHING for either one — where the same command on
#: the twelfth stamp's `7e8fb5dc` prints `main` — and `git merge-base --is-ancestor <sha> HEAD`
#: exits 1 for both.
#: The projection assertions therefore stay green on an object no ref can reach, which is the
#: asymmetry this node reads. A rebase rewrites shas just as a squash does, so a stamp taken
#: before the LAST rebase is a stamp that cannot outlive it. This one is taken last, after the
#: resume rebase had already run (the round's base `25906509` IS that rebase's output, and
#: nothing of mine is rebased after it), which is what makes this round's own gate green by
#: construction rather than by `main` happening to stand still for the length of a ladder.
#:
#: What it does not settle is the landing. `merge_round` arrives on `main` squashed, which
#: rewrites `fb7ce41c0` the same way a rebase does, so the re-stamp at the landed `main` commit
#: stays owed (precedent `c6c07ab0`, `af6d7213`, `7e8fb5dc`) and until it is paid this node
#: reads red on `main` with no #4821 diff present — the leg the item records, not a red this
#: round introduces.
#: Its own three checks were true in the tree that stamped them and are not all true here:
#: `git merge-base --is-ancestor fb7ce41c0 HEAD` exited 0 there and exits 1 at this round's
#: base, `git diff fb7ce41c0 HEAD -- eval/run_eval.py` is empty in both trees, and
#: `git log -1 --format=%h fb7ce41c0` printed the short sha that constant then carried. The
#: bytes still match while the lineage is gone — the asymmetry the node below exists to read.
#: It is the newest stamp that carries the Verify block below.
#:
#: #4825 moves it a fourteenth time, and moves only the stamp. No line of `eval/run_eval.py`
#: differs between `40ed482ce` and this tree, so the executable projection and both corpus
#: function bodies below are `40ed482ce`'s own bytes — this round changes no harness code, it
#: repairs the name that points at them. It names `40ed482ce`, the landed `main` commit that
#: #4821's `fb7ce41c0` became when `merge_round` squashed it: the owed leg the two paragraphs
#: above predict, and the same leg #4606 and #4710 paid (`af6d7213`, `7e8fb5dc`). One commit
#: is enough here for the reason #4606 gave — a stamp naming an ALREADY-landed sha cannot be
#: rewritten by the landing of the commit that carries it, which is what made the eighth,
#: tenth and thirteenth stamps fragile. Measured at this round's base `40ed482ce`:
#: `git branch -a --contains fb7ce41c0` prints nothing while `git cat-file -e
#: fb7ce41c0^{commit}` exits 0, so the retired name is #4580's shape again; and `main`'s tip
#: `6970e208b` (#4824) touches no line of this path, so `40ed482ce` is still the newest commit
#: carrying these bytes.
#: 2026-12-05 — stamp moved to 162aa2e01, #4888's second commit on this file: two comment
#: corrections inside the scan arm, one of them claiming `ask_sync` refuses an oversized
#: question set when its own docstring says it does NOT and the canvas silently drops the
#: excess, the other replacing an unmeasured sqlite-variable claim with the figure read
#: off this build. The stamp it replaced is `40ed482ce`'s successor e8d488efc, named here
#: rather than as a bare constant line because the history node below reads everything
#: from the constant's own line down as the tail, and a retired sha in the tail is the
#: #4715 defect. The entry naming 40ed482ce itself sits above, as that node requires.
#: Both names are retired by the two paragraphs below and neither is the constant's value.
#:
#: #4888 moved it a fifteenth time for the reason #4715 exists: the round resumed its own
#: refused branch, `automod_start`'s rebase onto live `main` rewrote every sha that branch
#: carried, and the name went dead while the bytes it pointed at survived — reachability
#: and projection disagreeing is the defect, so a stamp is worth only what its legs measure.
#:
#: 2026-12-06 — a sixteenth and a seventeenth move, and still only the stamp moves. The
#: review rung refused the previous commit for two default-path defects — a store hop
#: returning the `app.kg_store` module instead of `store()`'s `KGStore`, and a `timeout_s`
#: keyword `ask_sync` does not take — and repairing them edited `eval/run_eval.py` again,
#: which made the name then held dead one commit later; the next round then resumed this
#: branch, and `automod_start`'s rebase onto live `main` rewrote every sha that branch
#: carried, so the name died a second time over bytes that had not moved since. It then
#: named `8b7c309c`, the newest commit that writes `eval/run_eval.py` and
#: an ancestor of HEAD — the row-type repair under construction there changed that file's
#: projection, which dead-named `0043203b3` a third time seven commits and one rebase in,
#: and this round's own review refusal changed it a fourth time: that commit's verdict
#: reader scored `"true"`/`"false"` where `app/djev.py:307` emits `"yes"`/`"no"`, and the
#: repair that made an answering engine readable grew the same appended block again.
#: The commit that re-stamps touches no line of that file, which is
#: why a stamp can name a commit and still project empty. `merge_round` will squash the
#: named commit the way it squashed every stamp before it, so the re-stamp at the landed
#: `main` commit stays owed (precedent `c6c07ab0`, `af6d7213`, `7e8fb5dc`), and until it
#: is paid the reachability leg reads red on `main` with no #4888 diff present.
#: #4909 moves it an eighteenth time, and moves only the stamp. No line of `eval/run_eval.py`
#: differs between `9303df8ac` and this tree, so the executable projection compared below is
#: `9303df8ac`'s own bytes — this round changes no harness code, it repairs the name that
#: points at them. The name it replaces is #4888's pre-landing commit, and the file is red on
#: `main` for exactly the reason the node below exists: measured at this round's base
#: `3e429b9b3`, `git merge-base --is-ancestor 8b7c309c HEAD` exits 1,
#: `git branch -a --contains 8b7c309c` prints nothing, and
#: `git for-each-ref --contains 8b7c309c --format='%(refname)'` prints only
#: `refs/automod/rounds/SM_20261206_043749` — the rotating ref `ledger.py::_rotate_refs` prunes
#: to the last 40 — while `git cat-file -e 8b7c309c^{commit}` still exits 0. That is #4580's
#: shape one rotation further along: the projection green over a lineage no branch can reach,
#: and the item is the node that reads the difference. It names `9303df8ac`, the landed `main`
#: commit that writes `eval/run_eval.py` (#4677's eval-only `--djev-scan` arm) and is an
#: ancestor of `refs/heads/main` — the same leg #4606, #4710 and #4825 paid (`af6d7213`,
#: `7e8fb5dc`, `40ed482ce`). One commit is enough here for the reason those three gave: a stamp
#: naming an ALREADY-landed sha cannot be rewritten by the landing of the commit that carries
#: it, and `9303df8ac` already stood on `main` as the parent of the base this round opened on.
#: The leg comes due again only for the next round that changes the harness's executable
#: surface: such a round
#: must stamp at a commit whose new bytes exist only on its own branch, so `merge_round`'s
#: squash rewrites that name and the re-stamp at the landed sha is owed once more.
#: Verify: `git merge-base --is-ancestor 9303df8ac HEAD` exits 0, so 9303df8ac resolves here;
#: `git diff 9303df8ac HEAD -- eval/run_eval.py` is empty, so 9303df8ac also projects the bytes
#: HEAD has — `git log -1 --format=%h 9303df8ac` prints the short sha this constant carries.
RUN_EVAL_CODE_ANCHOR = "9303df8ac"

#: Two lines of the #1599 block that were already correctly dated on 2026-10-22 and
#: that #3166's one-sentence edit leaves byte-identical. Quoted in full because
#: "unchanged" has to mean byte-for-byte or the assertion is a wish: the first is the
#: line the item names by number, the second the measurement whose date a rewrap could
#: silently break.
DATED_BLOCK_LINES = (
    "#: `store_collections` held 14 rows on 2026-09-27, every one rooted in `~/obsidian`,",
    "#: five basenames. Measured cost on `nightly-20260927`: `doc_hit_rate` 0.6279 with",
)


def _collection_history_block() -> tuple[list[str], str]:
    """The contiguous `#:` block sitting directly above `indexed_paths`, as raw lines
    and as one joined prose string.

    Cut positionally — walk up from the unique `def indexed_paths(` — rather than by
    keyword, so rewording the history cannot step around the nodes below it. The blank
    lines PEP 8 requires before a `def` are stepped over and nothing else is, so an
    executable line inserted between the prose and the function stops the walk and the
    assert beside it fires, rather than a statement being swept into a block that is then
    asserted to be all comments. The length floor is the shape of a guard that has quietly
    stopped guarding: three asserts against `""` all pass, so a deleted block would read
    as green.

    The prose string strips the `#:` marker from every line before joining, because the
    sentence the clause-3 assert needs spans four of them — and stripping the marker
    rather than `lstrip("#")` matters, since a leftover `": "` at each line start breaks
    exactly the phrase a reader would quote.
    """
    lines = SCRIPT.read_text(encoding="utf-8").splitlines()
    hits = [i for i, ln in enumerate(lines) if ln.startswith("def indexed_paths(")]
    assert len(hits) == 1, f"expected exactly one `def indexed_paths(`, got {hits}"
    above = hits[0]
    start = above
    while start > 0 and not lines[start - 1].strip():
        start -= 1
    while start > 0 and lines[start - 1].startswith("#:"):
        start -= 1
    assert start < above and lines[start].startswith("#:"), (
        "no `#:` block sits above `indexed_paths`, so the cut found nothing to read")
    block = [ln for ln in lines[start:above] if ln.strip()]
    size = sum(len(ln) for ln in block)
    assert size > 400, (
        f"the #1599 collection block is down to {size} chars: the prose these nodes "
        "exist to read is gone, and an assertion against it would pass by absence")
    prose = re.sub(r"\s+", " ", " ".join(ln.removeprefix("#:").strip() for ln in block))
    return block, prose


def test_no_eval_file_states_the_stale_collection_count():
    """#3166 clause 1: nothing under `eval/` still says the tracked template declares
    the count #1652 retired.

    Run as the item states its own verification — `git grep -n --fixed-strings` over
    `eval/` — so the node goes red on exactly the commit the item's check would. It runs
    the command rather than scanning one path because that is how the sibling round got
    told its scan was too narrow: a node reading only its own file is green over a tree
    whose harness still carries the claim. Exit status 1 is grep's "no match", which is
    the outcome wanted, hence `(0, 1)` instead of `check=True`; anything louder is
    reported rather than read as clean. The figure is assembled above because a rail that
    quotes its own quarry can only ever report itself.
    """
    run = subprocess.run(
        ["git", "grep", "-n", "--fixed-strings", "-e", STALE_COLLECTION_COUNT, "--", "eval/"],
        cwd=ROOT, capture_output=True, text=True)

    assert run.returncode in (0, 1), (
        f"git grep could not sweep eval/ (rc={run.returncode}): {run.stderr.strip()}")
    hits = [ln for ln in run.stdout.splitlines() if ln.strip()]
    assert hits == [], (
        f"eval/ is stating a collection count that describes no config on this box, "
        f"while the nightly that owns the comparison reports zero drift: {hits}")


def test_the_collection_drift_is_kept_as_dated_history():
    """#3166 clause 2: the sentence was re-stamped, not deleted — the retired count
    survives with the day it was true, and the drop is attributed to the change that did it.

    Three co-occurrences, each asserted on ONE raw line rather than across the block,
    because that is the only shape that stops a dated figure drifting back into an
    undated one: SM_20261022_163807's review graded a `partial` on precisely this split,
    and the sibling node in `tests/test_qmd_single_build.py` demands the same of the
    watcher's timed figure. A window of a few hundred characters would let an edit
    scatter the tokens over a paragraph and still read as attributed.
    """
    raw, prose = _collection_history_block()

    dated = [ln for ln in raw if re.search(r"\b15\b", ln)]
    assert len(dated) == 1, (
        f"the block states the retired count on {len(dated)} lines and exactly one is "
        f"expected — a date can only ride on a line that carries the number: {dated}")
    assert "2026-09-27" in dated[0], (
        f"the retired count is quoted on a line that never says when it was true, which "
        f"is the present-tense reading #3166 exists to remove: {dated[0]!r}")

    dropped = [ln for ln in raw if "#1652" in ln]
    assert len(dropped) == 1, (
        f"expected exactly one line attributing the drop, got {dropped}")
    assert re.search(r"\b14\b", dropped[0]), (
        f"#1652 is named without the count it cut the template to, leaving the reader to "
        f"infer the outcome: {dropped[0]!r}")
    assert "2026-09-28" in dropped[0] and "72112b77" in dropped[0], (
        f"the drop is attributed to neither a day nor a commit, so it cannot be "
        f"re-checked: {dropped[0]!r}")

    assert re.search(r"both configs declare 14", prose), (
        "the block no longer says the two configs agree today — which is the fact that "
        "makes the rest read as history rather than as an open question")


def test_the_block_still_says_where_the_deployed_collections_are_read_from():
    """#3166 clause 3: #1599's mechanism outlives the history note written into it.

    The drift was never the point of the block; it was the demonstration. So the text has
    to keep naming the table it reads (`store_collections`) and keep the conclusion that
    the deployed set comes from the index the run scores rather than from a list in this
    file. A rewrite leaving only "it used to be fifteen, now it is fourteen" would hand
    the next reader a dated anecdote with no rule attached — which is what this clause
    exists to prevent. Checked on the joined prose because the conclusion is one sentence
    across four lines, and a line-scoped assert would fail on the wrap, not on the
    meaning.
    """
    _raw, prose = _collection_history_block()

    assert "store_collections" in prose, (
        "the block no longer names the table the deployed collection set is read out of")
    assert "Which collections exist" in prose, (
        "the block no longer frames the question it answers, so the answer below it has "
        "no subject")
    assert "read from the index the run scores" in prose, (
        "the block no longer says the deployed set comes from the index this run scores")
    assert "rather than kept as a list in this file" in prose, (
        "the block no longer forbids the list it replaced — and a reader who thinks a "
        "list is acceptable here is the reader who reintroduces the drift")


def test_the_re_stamped_history_is_module_comment_and_the_dated_lines_survive():
    """#3166 clause 4, first half: the re-stamp is comment, and it swallowed nothing.

    Every line the extraction returned must start with `#:`, which it would not if a
    rewrite had turned the history into a module-level string or pushed a sentence into
    `indexed_paths`' docstring — the cut walks up from that `def`, so either move trips
    it. Then the two already-dated lines are pinned verbatim, because #3166's scope was
    one sentence and the line recording when `store_collections` was counted is the one a
    future reader follows to date the figure. Last, the two functions the clause names are
    still module-level functions: a comment edit that ate one of them would leave the
    template test green and break the harness at import.
    """
    import ast

    raw, _prose = _collection_history_block()

    not_comment = [ln for ln in raw if not ln.startswith("#:")]
    assert not_comment == [], f"non-comment lines inside the collection block: {not_comment}"
    for ln in DATED_BLOCK_LINES:
        assert ln in raw, f"the block no longer carries this line byte-identical: {ln!r}"

    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    names = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
    missing = {"indexed_paths", "gold_docs_unreturnable"} - names
    assert not missing, f"{sorted(missing)} is no longer a module-level function"


def test_the_re_stamp_moved_no_executable_line_of_the_eval_harness():
    """#3166 clause 4, second half: `run_eval.py`'s executable surface is byte-identical
    to the anchor's, so the run scores exactly what it scored before the prose changed.

    #2809's comment-only rail (`NON_COMMENT_SURFACE_ANCHOR`,
    `tests/test_automod_code_rules.py`) applied to a Python file. The projection drops
    every line whose *stripped* form is a comment — `lstrip()`, where the .toml original
    could use `startswith("#")`, because this file has comments indented inside function
    bodies and those are prose too — and keeps everything else, so `indexed_paths` and
    `gold_docs_unreturnable` are compared as bytes instead of as a promise. Changing this
    harness's code is legitimate and moves the anchor on purpose, in the commit that
    changes it; a round moving it as an unremarked side effect is the thing under guard.
    #3505 is the case that is neither: its edit was inside `indexed_paths`' docstring,
    which this projection keeps, so the move was unavoidable and is recorded in the
    anchor's own comment rather than left to look like an accident.
    """
    shown = subprocess.run(
        ["git", "-C", str(ROOT), "show", f"{RUN_EVAL_CODE_ANCHOR}:eval/run_eval.py"],
        capture_output=True, text=True)
    assert shown.returncode == 0, (
        f"`{RUN_EVAL_CODE_ANCHOR}` does not resolve in this tree: {shown.stderr.strip()}")

    def _executable(text: str) -> list[str]:
        return [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]

    before = _executable(shown.stdout)
    after = _executable(SCRIPT.read_text(encoding="utf-8"))
    assert before, f"{RUN_EVAL_CODE_ANCHOR} shipped an empty eval/run_eval.py"
    moved = [(i, b, a) for i, (b, a) in enumerate(zip(before, after)) if b != a]
    assert not moved and len(before) == len(after), (
        f"the executable surface differs from {RUN_EVAL_CODE_ANCHOR}: "
        f"{moved[:3] or f'{len(after)} lines vs {len(before)}'} — a `#:` block edit leaves "
        "this projection alone and a docstring edit moves it on purpose (#3505), so if the "
        "harness genuinely changed, move RUN_EVAL_CODE_ANCHOR in the commit that changed it")


def test_the_executable_surface_anchor_is_reachable_from_main():
    """#4399 clause 5, the half the byte projection cannot check: the anchor SURVIVES.

    Every assertion above asks a question of `git show <anchor>:eval/run_eval.py`, so all
    of them go red together the moment the anchor stops resolving — and an anchor stamped
    at a sha that lives only on a round's ref does stop resolving, because
    `scripts/automod/ledger.py::_rotate_refs` prunes `refs/automod/rounds/*` to the last 40
    and a refused round's branch is deleted outright. That is what #4580's landing did
    here: the arm arrived on `main` squashed, which rewrote the sha its own commits had
    carried, and the stamp was left pointing at the pre-squash object — reachable, on the
    day it was graded, from nothing but that round's ref. So the projection passed and the
    file it reads was byte-identical, while the sentence above the constant asserted a
    lineage the commit did not have.

    A squash therefore has to be survivable by construction, not by luck: the anchor names
    a commit that is an ancestor of HEAD, which a rewritten sha never is and a landed one
    always is. This is the assertion that would have made the previous round red instead of
    quietly installing a time bomb keyed to a ref rotation.
    """
    shown = subprocess.run(
        ["git", "-C", str(ROOT), "rev-parse", "--verify", f"{RUN_EVAL_CODE_ANCHOR}^{{commit}}"],
        capture_output=True, text=True)
    assert shown.returncode == 0, (
        f"`{RUN_EVAL_CODE_ANCHOR}` is not a commit object in this tree at all — "
        f"{shown.stderr.strip()}")

    ancestry = subprocess.run(
        ["git", "-C", str(ROOT), "merge-base", "--is-ancestor",
         RUN_EVAL_CODE_ANCHOR, "HEAD"],
        capture_output=True, text=True)
    assert ancestry.returncode == 0, (
        f"`{RUN_EVAL_CODE_ANCHOR}` resolves but is not an ancestor of HEAD, so it exists "
        "only on a ref that the ledger rotates and `git gc` will eventually prune — "
        "re-stamp RUN_EVAL_CODE_ANCHOR at the landed commit that carries these bytes")


def _anchor_history_block() -> list[str]:
    """The contiguous `#:` block sitting directly above `RUN_EVAL_CODE_ANCHOR`, as raw lines.

    Cut positionally — walk up from the unique assignment — rather than by keyword, so a
    reworded history cannot step around the node that reads it. The blank lines PEP 8 requires
    before a statement are stepped over and nothing else is, so an executable line inserted
    between the prose and the constant stops the walk and the assert beside it fires rather
    than a statement being swept into a block that is then asserted to be all comments. The
    length floor is the shape of a guard that has quietly stopped guarding: thirteen stamps of
    history is 194 lines as of this writing, and a block trimmed to three would still contain
    any one string an assert went looking for.
    """
    lines = Path(__file__).read_text(encoding="utf-8").splitlines()
    hits = [i for i, ln in enumerate(lines) if ln.startswith("RUN_EVAL_CODE_ANCHOR = ")]
    assert len(hits) == 1, f"RUN_EVAL_CODE_ANCHOR is assigned {len(hits)} times in this file"
    i = hits[0] - 1
    while i >= 0 and lines[i].strip() == "":
        i -= 1
    end = i
    while i >= 0 and lines[i].startswith("#:"):
        i -= 1
    block = lines[i + 1:end + 1]
    assert len(block) > 150, (
        f"the anchor's history block is down to {len(block)} lines — the node below reads "
        "its tail, so a trimmed block would leave that read nothing to read")
    return block


def test_the_anchor_history_verifies_the_sha_the_constant_actually_carries():
    """#4825 clause 1, the half the two nodes above cannot check: the prose and the constant
    name the SAME commit.

    Every assertion beside the anchor asks a question of `git show <constant>:eval/run_eval.py`,
    so all of them keep passing after a stamp moves the constant past the block above it — the
    reader is then handed a `Verify:` block whose commands are about a sha no guard uses. That
    is the state this item was filed against: RUN_EVAL_CODE_ANCHOR was `40ed482ce` then, and the block's last three lines
    verified `fb7ce41c0`, and the first of its three commands, `git merge-base --is-ancestor
    fb7ce41c0 HEAD`, exits 1 there. The projection and the corpus-body nodes were green over
    those bytes the whole time, which is why a stale *claim* is the one failure mode
    `test_the_executable_surface_anchor_is_reachable_from_main` does not cover: it reads the
    constant, never the sentence above it.

    Two facts, both about the block this file owns. First, the trailing `Verify:` block names
    the constant's own sha on every line, so the three commands a reader is told to run are
    commands about the commit the guard actually resolves. Second, a stamp whose sha
    `refs/heads/main` cannot reach — a round's own pre-landing commit, which is what #4580 and
    #4821 each left behind — has to say in the block that the landing owes a re-stamp, because
    that leg is what keeps leaving `main` red with no diff present, and an unremarked one is
    invisible to whoever arrives next.
    """
    block = _anchor_history_block()
    tail = block[-3:]
    assert tail[0].startswith("#: Verify:"), (
        f"the block's last three lines are no longer a Verify block: {tail!r}")
    stale = [ln for ln in tail if RUN_EVAL_CODE_ANCHOR not in ln]
    assert not stale, (
        f"the Verify block above RUN_EVAL_CODE_ANCHOR still speaks of a sha other than "
        f"{RUN_EVAL_CODE_ANCHOR}: {stale} — a stamp that moved the constant and left its "
        "commands behind sends the reader to verify a commit no guard resolves")

    landed = subprocess.run(
        ["git", "-C", str(ROOT), "merge-base", "--is-ancestor",
         RUN_EVAL_CODE_ANCHOR, "refs/heads/main"],
        capture_output=True, text=True)
    if landed.returncode != 0:
        owed = [ln for ln in block if "owed" in ln]
        assert owed, (
            f"`{RUN_EVAL_CODE_ANCHOR}` is reachable from HEAD but not from `main`, so it is a "
            "pre-landing stamp and `merge_round` will rewrite it: the block has to carry the "
            "owed-re-stamp sentence the way #4821's does (`stays owed (precedent ...)`), or "
            "the red this leaves on `main` arrives with nobody's note attached to it")


def test_the_green_this_item_demands_is_a_pass_and_not_a_dodge():
    """#4606 clause 2, pinned rather than asserted by the author: this file's node count is
    its own, the named node carries no marker at all, and the gate's selection keeps every
    node the file has.

    Four ways to make a red node stop being red without fixing it, and the item forbids each:
    `skip`, `skipif` or `xfail`; a `live_vault` or `fault_injection` mark, which the gate's
    `-m "not live_vault and not fault_injection"` would drop; deleting or renaming the node;
    and a file-wide mark, which drops all 90 at once. So the node checks three facts:

    - the named def is parsed out of this file's own source and has NO decorator, so there is
      no marker for the one node this item is about to hide behind;
    - the gate's selection collects the same 90 nodes as no selection at all, which is what a
      run that deselects nothing looks like — 90 is this file's full node count as of this
      round and was 85 at the base the item was filed at, so a deletion moves the first
      number and a deselected mark the second. #4702 re-counts it on 2026-11-29 (86 → 89)
      for the three nodes its clauses 1 and 2 need — the paraphrase field's presence and id
      whitelist, the zero-content-word-overlap rule, and the unresolvable-gold failure —
      which is the same bookkeeping this node asks for, done in the commit that adds them;
      #4825 re-counts it again on 2026-12-03 (89 → 90) for the one node its clause needs,
      `test_the_anchor_history_verifies_the_sha_the_constant_actually_carries`, added in the
      same commit that moves the stamp it pins;
    - the named node id is in the selected list, so "green" cannot mean "absent".

    The two conditional `pytest.skip` calls elsewhere in this file are precondition readings
    (an unreadable deployed collection list, an unreachable served count), not dodges, and
    this node neither permits nor forbids them: it counts collection, which happens before
    any of them could fire.
    """
    import ast

    named = "test_the_executable_surface_anchor_is_reachable_from_main"
    defs = [n for n in ast.parse(Path(__file__).read_text(encoding="utf-8")).body
            if isinstance(n, ast.FunctionDef) and n.name == named]
    assert len(defs) == 1, f"{named} is defined {len(defs)} times in this file"
    assert not defs[0].decorator_list, (
        f"{named} now carries {len(defs[0].decorator_list)} decorator(s): a skip, an xfail "
        "or a mark the gate's selection drops would make this item green without its fix")

    def _collected(*selection: str) -> int:
        ran = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "--collect-only", *selection,
             str(Path(__file__))],
            cwd=str(ROOT), capture_output=True, text=True, timeout=600)
        out = ran.stdout + ran.stderr
        # `no tests collected` is the file-wide-marker case: every node deselected. Read it
        # as zero so the mismatch message below names the count that moved, which is the
        # fact a reader has to act on, rather than "reported no count".
        if "no tests collected" in out:
            return 0
        found = re.search(r"(\d+) tests? collected", out)
        assert found, f"collection under {selection or 'no selection'} printed no summary " \
                      f"line at all: {out[-300:]}"
        return int(found.group(1))

    selected = _collected("-m", "not live_vault and not fault_injection")
    assert (selected, _collected()) == (90, 90), (
        "this file must collect 90 nodes and the gate's selection must keep all 90: a "
        "deleted node moves the second number, a mark the selection drops moves the first, "
        "and a node added here has to be counted here the way "
        "`test_the_harness_stays_line_count_neutral_for_cited_prose` counts the harness")
    listed = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--collect-only", "-m",
         "not live_vault and not fault_injection", str(Path(__file__))],
        cwd=str(ROOT), capture_output=True, text=True, timeout=600)
    assert f"::{named}" in listed.stdout, (
        "the node this item names is not in the gate's selection, so a green file would "
        "not be evidence that it passes")


# ── #3505: `indexed_paths` prices the walk with a dated figure, not a memory ────
#
# The sentence above the walk read `over ~14 roots: ~2 seconds on the live vault` and
# had not been re-run since the commit that wrote it: `git log -S'~2 seconds on the'
# -- eval/run_eval.py` on 2026-10-27 returned `6186e6e4` (#1599) alone. Re-measured
# from the main checkout on 2026-11-04 the same call is 0.70, 0.70 and 0.72 s over a
# pool of 21,256 paths from 14 roots, so for the last weeks of that sentence's life the
# harness quoted a price near 3x the thing it described, to readers who had no command
# with which to notice. #3166 (`c2a57f9b`) dated the `#:` block above the `def` and left
# this line deliberately; SM_20261022_163807's review had already graded a `partial` on
# precisely that figure/date split for #3161's 7.5 s, and `41b1a752` fixed the watcher's
# copy of the shape by handing the reader a command instead of a number. These nodes are
# the same rule, applied here.
#
# What the sweep below deliberately does NOT claim: that no docstring under `eval/` may
# carry an undated duration. An ast walk over the 100 `.py` files under `eval/` on
# 2026-11-04 found 26 undated duration lines in 13 files, 25 of them in the 12 files that
# are not this one — an incident's `16.652 s of wall clock`, a lease `refreshed every
# 60 s`, audio crops of `1/2/3/4 s` — and not one of those prices a call its reader is
# about to make. Whether they owe the same dating is the scope ruling this item left
# owed. What is pinned here is a figure that prices a walk of the corpus, in whichever
# `eval/` docstring states one — the reach `_suite_sweep()` in
# `tests/test_qmd_single_build.py` never had, because it greps `-- tests/` and stops at
# that directory, which is how this line stayed current for five weeks after it stopped
# being true.
#
# Why the replacement is exactly three long lines rather than a paragraph and a command
# block: the edit had to be line-neutral. Two rails pin a *line number* of this file to
# prose elsewhere — `architecture/autonomy-jobs.md:1217` cites `eval/run_eval.py:2448`,
# checked by `test_every_live_prose_citation_resolves_to_the_symbol_beside_it` in
# `tests/test_autonomy_jobs_doc_claims.py`, and `test_the_doc_s_citation_still_lands_on_
# the_conjunction` in `tests/test_eval_scorer.py` reads the same number out of the same
# doc. The first gate this round went on came back red on both, because the dated sentence
# arrived as eight lines of prose plus a fenced command where three lines had been and
# pushed everything from 531 down by sixteen. A docstring fix that grows this file is
# therefore not a documentation-only change: it re-points a citation held in another file,
# and the second gate buys its green back only by editing that file too. Three lines in,
# three lines out, and the whole dated-discipline fix stays inside the span clause 3
# confines it to.
# for five weeks after it stopped being true.

#: The retired figure, assembled from two pieces so this file cannot be its own hit: the
#: discipline of `STALE_COLLECTION_COUNT` above, for the same reason — the check that
#: closes this item is a grep over `eval/`, and a rail that quotes its quarry reports
#: itself.
RETIRED_WALK_FIGURE = "~2 " + "seconds"

#: A duration: a number, whitespace, then a unit. The whitespace is load-bearing — drop
#: it and every `f"{arm:15s}"`-style format spec in `eval/` reads as a duration.
DURATION_FIGURE = re.compile(r"\d[\d.]*\s+(?:seconds|second|secs|s)(?![A-Za-z0-9_])")

#: The only thing that makes a figure checkable by someone who did not take it: the day
#: it was measured, spelled the way the `#:` history above already spells it.
MEASUREMENT_DATE = re.compile(r"\b20\d{2}-\d{2}-\d{2}\b")

#: The prose these nodes police — a sentence pricing a corpus walk, as against the
#: one-off observations listed in the block above.
WALK_COST_PROSE = re.compile(r"one walk|per call|walk of the whole|against a nightly", re.I)


def _docstring_nodes(text: str) -> list[tuple[int, int]]:
    """`(first, last)` 1-based line spans of every string docstring in `text`, outermost
    nodes first. Empty for text that does not parse — a sweep must not turn a syntax
    error in one file into a false statement about the other ninety-nine.
    """
    import ast

    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    spans = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        head = node.body[0] if node.body else None
        if (isinstance(head, ast.Expr) and isinstance(head.value, ast.Constant)
                and isinstance(head.value.value, str)):
            spans.append((head.lineno, head.end_lineno))
    return spans


def _undated_walk_cost_lines(text: str) -> list[str]:
    """Lines of `text` that price a corpus walk while stating no date for the figure.

    The marker is matched against the whole docstring, never line by line, because that
    is exactly how the retired sentence hid: `...: ~2 seconds on the` wrapped onto
    `live vault, against a nightly that takes minutes`, so the line carrying the number
    carried no marker of its own and a line-scoped test would have walked past the bug
    these nodes exist for. Once a docstring is admitted as a walk-cost docstring, every
    duration line inside it must date itself — the one-line rule SM_20261022_163807's
    review graded #3161 `partial` for breaking, and the reason
    `test_the_corpus_walk_price_dates_its_figure_on_the_same_line` insists on it too.
    """
    lines = text.splitlines()
    out = []
    for start, end in _docstring_nodes(text):
        body = lines[start - 1:end]
        if not WALK_COST_PROSE.search(" ".join(body)):
            continue
        for offset, line in enumerate(body, start):
            if DURATION_FIGURE.search(line) and not MEASUREMENT_DATE.search(line):
                out.append(f"{offset}: {line.strip()}")
    return out


def _indexed_paths_docstring_lines() -> list[str]:
    """`indexed_paths`' docstring as raw lines, cut by the AST rather than by line
    number — line numbers move the moment anyone adds a sentence, which is the reason
    `_collection_history_block` above walks the file too.
    """
    import ast

    src = SCRIPT.read_text(encoding="utf-8")
    tree = ast.parse(src)
    fns = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "indexed_paths"]
    assert len(fns) == 1, f"expected exactly one `def indexed_paths`, got {len(fns)}"
    head = fns[0].body[0]
    assert isinstance(head, ast.Expr) and isinstance(head.value, ast.Constant), (
        "`indexed_paths` has no docstring to date, so every claim below about its cost "
        "line would be a claim about nothing")
    return src.splitlines()[head.lineno - 1:head.end_lineno]


def test_the_corpus_walk_price_dates_its_figure_on_the_same_line():
    """#3505 clause 1: the walk's price carries the day it was measured, on the line
    that states it — and the retired figure is gone rather than commented out.

    The date has to ride the figure's own line, not the paragraph: a date one sentence
    away is a figure the next reader quotes as today's cost, which is the reading
    SM_20261022_163807's review refused #3161 for and the sibling nodes in
    `tests/test_qmd_single_build.py` enforce on the watcher's 7.5 s. The token below is
    the pointer that replaces the memory — `deployed_collections` is what to time this
    walk on — so the sentence cannot be rewritten back into a bare figure without
    deleting the means to re-measure it. It is the only thing the three-line budget
    (`test_the_prose_edit_left_both_corpus_function_bodies_untouched`'s comment says why
    the budget is three lines) allowed to survive out of the full command.
    """
    doc = _indexed_paths_docstring_lines()
    text = " ".join(doc)

    assert RETIRED_WALK_FIGURE not in text, (
        f"`{RETIRED_WALK_FIGURE}` is back in the docstring, undated as written: "
        f"{[ln for ln in doc if RETIRED_WALK_FIGURE in ln]}")
    priced = [ln for ln in doc if DURATION_FIGURE.search(ln)]
    assert len(priced) == 1, (
        f"the walk's cost is stated on {len(priced)} lines where exactly one is expected "
        f"— two figures in one docstring is two readers quoting two prices: {priced}")
    assert MEASUREMENT_DATE.search(priced[0]), (
        f"the cost line never says when it was measured, which is the shape this item was "
        f"filed on: {priced[0]!r}")
    for token in ("deployed_collections", "timing"):
        assert token in text, (
            f"the docstring no longer names `{token}`, so the instruction to re-measure "
            "the figure is no longer there to follow: "
            "it has to say what to time this walk on, not just what it once cost")


def test_no_eval_docstring_prices_a_corpus_walk_without_a_date():
    """#3505 clause 4: the sweep, over `eval/`, plus its own proof that it bites.

    Run over every `.py` under `eval/` rather than over `SCRIPT`, because the gap this
    item names is a directory, not a file: `_suite_sweep()` in
    `tests/test_qmd_single_build.py` passes `-- tests/` to its grep and never reaches
    here. The two controls below are the point, not decoration: a guard whose only
    green path is an empty tree is indistinguishable from a guard that stopped reading,
    so the same helper has to flag the retired sentence as it stood at `6186e6e4` and
    stay quiet when the date rides the figure's line. Without the second control the
    node would be asking for something no prose can satisfy.
    """
    files = sorted((ROOT / "eval").rglob("*.py"))
    assert len(files) > 50, (
        f"the sweep walked {len(files)} files under eval/, so it is reading a directory "
        "that is not the one this item was filed about")

    hits = [f"{p.relative_to(ROOT)} {h}" for p in files
            for h in _undated_walk_cost_lines(p.read_text(encoding="utf-8"))]
    assert hits == [], (
        f"an eval/ docstring is pricing a corpus walk with an undated figure, which is "
        f"exactly what nobody re-runs: {hits}")

    retired = (
        "def indexed_paths(collections):\n"
        '    """One walk of the whole deployed corpus per call, over ~14 roots: '
        + RETIRED_WALK_FIGURE + ' on the\n'
        "    live vault, against a nightly that takes minutes.\n"
        '    """\n'
        "    return []\n")
    flagged = _undated_walk_cost_lines(retired)
    assert len(flagged) == 1, (
        f"the sweep read the retired sentence and called it clean ({flagged}), so it "
        "would call this tree clean for the same reason")
    assert DURATION_FIGURE.search(retired.splitlines()[1]), (
        "the control's figure is no longer a duration the pattern recognises, so the "
        "control above proves nothing")

    dated = retired.replace(" on the\n", " on 2026-11-04 on the\n")
    assert _undated_walk_cost_lines(dated) == [], (
        "the sweep rejects the same sentence a date was added to, so it is not asking "
        "for a date — it is forbidding a figure")


def test_the_walk_still_states_its_root_count_verbatim():
    """#3505 clause 2: `over ~14 roots` survives byte for byte, because this item is a
    dating fix and not a count audit.

    The count was measured correct on both 2026-10-27 and 2026-11-04 (14 collections,
    14 of them directories), and the only thing an undated *count* has to learn from an
    undated *cost* is the date — not a rewrite. Pinned as one exact substring plus a
    count inventory, because a rewrap that renders it `~14 roots (2026-11-04)` inside
    the same sentence is still a count the item did not authorise.
    """
    text = " ".join(_indexed_paths_docstring_lines())

    assert "over ~14 roots" in text, (
        f"`over ~14 roots` no longer appears verbatim in the docstring: {text[:200]!r}")
    counts = re.findall(r"~?\d[\d,]* roots", text)
    assert counts == ["~14 roots"], (
        f"the docstring now states its root count as {counts}; one count, as written")


def test_the_prose_edit_left_both_corpus_function_bodies_untouched():
    """#3505 clause 3: every changed line of the docstring fix lies inside a docstring,
    so both corpus functions are byte-identical to the anchor apart from their prose.

    `RUN_EVAL_CODE_ANCHOR` cannot check this, and that is the trap the item's own clause
    spelled out: `_executable` above drops only `#` comments, so a docstring line IS in
    that projection — which is why a prose-only edit had to re-stamp the anchor at all,
    where #3166's comment-block edit did not. This node takes the complement: it drops
    each function's docstring and compares what is left against the anchor's, so a round
    that reaches one line past the closing triple quote fails here on its first gate rather than
    landing a behavioural change under a documentation headline.
    """
    import ast

    shown = subprocess.run(
        ["git", "-C", str(ROOT), "show", f"{RUN_EVAL_CODE_ANCHOR}:eval/run_eval.py"],
        capture_output=True, text=True)
    assert shown.returncode == 0, (
        f"`{RUN_EVAL_CODE_ANCHOR}` does not resolve in this tree: {shown.stderr.strip()}")

    def _bodies(text: str) -> dict[str, list[str]]:
        tree = ast.parse(text)
        lines = text.splitlines()
        out: dict[str, list[str]] = {}
        for node in tree.body:
            if not isinstance(node, ast.FunctionDef):
                continue
            if node.name not in {"indexed_paths", "gold_docs_unreturnable"}:
                continue
            head = node.body[0]
            has_doc = (isinstance(head, ast.Expr) and isinstance(head.value, ast.Constant)
                       and isinstance(head.value.value, str))
            out[node.name] = lines[head.end_lineno if has_doc else head.lineno - 1:node.end_lineno]
        return out

    before, after = _bodies(shown.stdout), _bodies(SCRIPT.read_text(encoding="utf-8"))
    assert set(after) == {"indexed_paths", "gold_docs_unreturnable"}, (
        f"only {sorted(after)} is a module-level function now, so the anchor comparison "
        "below would be grading a tree that lost one of them")
    for name in sorted(before):
        assert before[name] == after[name], (
            f"{name}'s body differs from {RUN_EVAL_CODE_ANCHOR} even though only its "
            f"docstring was cleared to change: "
            f"{[(i, b, a) for i, (b, a) in enumerate(zip(before[name], after[name])) if b != a][:3]}"
            " — move RUN_EVAL_CODE_ANCHOR in the commit that changes behaviour instead")


# ── #4404: the episodic-floor leg legalises no gold label ────────────────────

def test_the_episodic_floor_leg_legalises_no_gold_label():
    """The nightly now scores `sessions/…` transcripts, and the corpus still may not.

    #4404 gives the nightly a floor leg because no gold row can name a sessions
    document: `sessions` is scoped-only, and the two guards above pin that
    twice over. The leg runs OUTSIDE the corpus, in the artifact field
    `episodic_floor_leg`, so the corpus's doc-leg means cannot move because their
    population did. This node is what refuses the tempting shortcut — the leg's
    own label shape, `sessions/<date>/<run>.md`, is asserted to be exactly the
    shape `_labels_the_recall_cannot_request` refuses, so a future "just add a
    few sessions rows to the new leg's corpus" fails here rather than silently
    re-basing every doc-leg number in the trend (`eval/vault_recall_queries.yaml`
    header, the re-base rule at lines 75-84).

    Four facts, all re-read, none carried:
      1. the leg exists, and it is a field in the artifact rather than a corpus;
      2. the corpus still holds ZERO labels rooted at `sessions`, and the string
         `sessions/` appears nowhere in the file at all;
      3. `sessions` is still served-but-unrecalled and still absent from the
         recall's named collections — the leg did not widen `VAULT_SEGMENTS`;
      4. the size the header states is still the count of `- id:` rows, and that
         count is still the 86 the leg was added against.
    """
    import eval.run_eval as ev

    text = CORPUS.read_text()

    # 1 — a leg, not a second corpus.
    assert ev.EPISODIC_FLOOR_KEY == "episodic_floor_leg"
    assert ev.EPISODIC_FLOOR_KEY not in text, (
        "the leg lives in the run artifact; a corpus that names it has become a "
        "second benchmark with a second denominator")

    # 2 — no sessions-rooted label, and no `sessions/` string anywhere in the file.
    assert text.count("sessions/") == 0, (
        "the corpus names the sessions collection, which the recall never requests")
    pairs = _gold_label_pairs()
    sessions_labels = sorted({lab for _, lab in
                              (p.split(" -> ", 1) for p in pairs)
                              if _label_root(lab) == "sessions"})
    assert sessions_labels == [], f"_sessions-rooted gold labels: {sessions_labels}_"

    # 3 — the collection is still scoped-only: served, unrecalled, and NOT one of
    # the segments the recall puts in an unrestricted payload.
    assert "sessions" in COLLECTIONS_INDEXED_BUT_NOT_RECALLED
    named = _recall_named_collections()
    assert "sessions" not in named, (
        "the floor leg is a reason to leave `sessions` out of VAULT_SEGMENTS, not "
        "a reason to add it: putting chat transcripts into every unrestricted "
        "search is the state the guard documents as deliberate")

    # 4 — the corpus's stated size still matches its rows, and is still the count
    # the floor leg was added against, moved only by an announced growth. #4357
    # (2026-11-24) is such a growth: 86 → 88, two rows naming one plan-mode document
    # each, and it re-based the document leg — which is exactly what this count is
    # here to make loud rather than to prevent.
    shape = _gold_set_shape_report()
    stated = re.search(r"GOLD SET SIZE: (\d+) queries", text)
    assert stated, f"{CORPUS} lost the GOLD SET SIZE line the guard re-counts"
    assert int(stated.group(1)) == shape["n_queries"] == 88, (
        f"header says {stated.group(1)}, the rows count {shape['n_queries']}, and "
        "the floor leg was added against 86, re-based to 88 by #4357. A growth is "
        "allowed but it is a re-base point and must update the header and this "
        "count together")

    # The leg's own label shape is what the guards refuse — this is the clause's
    # teeth: the leg scores labels of exactly the class the corpus may never hold.
    leg_label = "sessions/2026-09-22/20260922_203910_iv4437.md"
    assert _label_root(leg_label) == "sessions"
    assert _labels_the_recall_cannot_request({f"floor-leg -> {leg_label}"}, named) == [
        ("floor-leg", leg_label)]


# --------------------------------------------------------------------------------
# #4575 — a returnability pool is a set of SERVED paths, not a walk of every root.
#
# `indexed_paths` built the pool with `root.rglob("*")` and never looked at the
# collection's include pattern, so the deployed `subliminal` collection — root
# `~/obsidian`, pattern `*.md`, 4 documents indexed — contributed 11,282 pool paths on
# 2026-11-25 and every nested vault file looked returnable. The guard therefore could
# not report an unreachable gold label anywhere under a vault subdirectory: it read 0
# for the whole tree, the same blindness #1662 hit from the other side.
#
# Six nodes: the two pattern rules on a fixture (clauses 1 and 2), the owner's read of
# the two columns (clause 3), the fallback that keeps #1599's false-alarm trap shut
# (clause 4), the mirror walking the same rule (clause 5), and the guard-level
# acceptance — the pool is what the index returns, and the two `plans/*` labels are
# named on the archived artifact that printed zero.
# --------------------------------------------------------------------------------


def _served_fixture(tmp_path: Path) -> Path:
    """A root holding one top-level note, one nested note, and two ignore targets.

    `top.md` / `sub/nested.md` is the pair clause 1 is about; `agents/inner.md` and
    `templates/page.md` are the two paths the deployed `subliminal` collection ignores,
    so a pattern that matches them at all still has to be filtered by the ignore list.
    """
    root = tmp_path / "vaultroot"
    for rel in ("top.md", "sub/nested.md", "agents/inner.md", "templates/page.md",
                "notes/deep/thing.md"):
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("# " + rel + "\n")
    (root / ".hidden.md").write_text("# ignored by qmd's dot rule\n")
    return root


def test_a_collection_declaring_a_root_level_pattern_contributes_only_top_level_files(tmp_path):
    """Clause 1: pattern `*.md` is an include at the root, not a recursive filter.

    The deployed shape, measured 2026-11-25: `select name, path, pattern from
    store_collections` gives `subliminal` root `/home/alansrobotlab/obsidian` with
    pattern `*.md`, and `select count(*) from documents where collection='subliminal'`
    gives 4 — the four notes sitting at the vault root. The pool said 11,282. Four
    collections are narrower than qmd's default (`subliminal`, `autonomy`,
    `lloyd-architecture`, and `autonomy-runs` with `*/run_*.md`), so the guard was
    blind for all four, not only for the vault-wide one.
    """
    import eval.run_eval as ev
    from app import doc_corpus

    root = _served_fixture(tmp_path)
    narrow = {"name": "flat", "root": str(root), "pattern": "*.md", "ignore": []}
    broad = {"name": "deep", "root": str(root), "pattern": "**/*.md", "ignore": []}

    for pool_fn in (ev.indexed_paths, _served_paths):
        pool = pool_fn([narrow])
        assert "flat/top.md" in pool, pool
        assert "flat/sub/nested.md" not in pool, pool
        assert "flat/notes/deep/thing.md" not in pool, pool
        assert all(not p.startswith("flat/.") for p in pool), pool
        assert len(pool) == 1, f"`*.md` over that root indexes exactly one file: {pool}"

        pool = pool_fn([broad])
        assert {"deep/top.md", "deep/sub/nested.md",
                "deep/notes/deep/thing.md"} <= set(pool), pool
        # A directory is not a document: honouring an include pattern also drops the
        # entries `rglob("*")` handed over that no qmd result could ever name.
        assert "deep/sub" not in pool and "deep/notes" not in pool, pool
        # Five `.md` files in the fixture, plus nothing else: the dot file and the
        # directories are out, and this collection declares no ignores.
        assert len(pool) == 5, pool

    # The two readings agree on the same fixture, which is what makes the live-pool
    # equality above worth anything.
    assert _served_paths([narrow, broad]) == sorted(ev.indexed_paths([narrow, broad]))
    # An empty or absent pattern is clause 4's question, not this one; asserted apart
    # so a change to the fallback cannot quietly become a change to this clause.
    assert doc_corpus.QMD_DEFAULT_GLOB == "**/*.md"


def test_a_collections_ignore_patterns_drop_matching_paths_from_its_contribution(tmp_path):
    """Clause 2: `ignore_patterns` removes what it names, and is anchored at the root.

    Anchoring is the half that can be got wrong in the permissive direction: matching
    an ignore with a substring or an unanchored search would drop `x/agents/y.md` too,
    which qmd keeps. The deployed value is `["agents/**","templates/**"]` on
    `subliminal` (`select ignore_patterns from store_collections where
    name='subliminal'`, 2026-11-25), so both spellings of the rule are live on this
    box and only the anchored one matches the index.
    """
    import eval.run_eval as ev

    root = _served_fixture(tmp_path)
    coll = {"name": "subliminal", "root": str(root), "pattern": "**/*.md",
            "ignore": ["agents/**", "templates/**"]}
    for pool_fn in (ev.indexed_paths, _served_paths):
        pool = pool_fn([coll])
        assert not any("/agents/" in p for p in pool), pool
        assert not any("/templates/" in p for p in pool), pool
        assert {"subliminal/top.md", "subliminal/sub/nested.md",
                "subliminal/notes/deep/thing.md"} == set(pool), pool

    # An ignore that is anchored deeper must not fire at the root either.
    deep_only = {"name": "subliminal", "root": str(root), "pattern": "**/*.md",
                 "ignore": ["sub/agents/**"]}
    pool = ev.indexed_paths([deep_only])
    assert "subliminal/agents/inner.md" in pool, pool

    # Malformed JSON in the column reads as NO ignores, never as a blanket exclude:
    # the safe direction for a returnability guard, whose job is to refuse to call a
    # label unreachable on a reading it cannot defend.
    broken = {"name": "subliminal", "root": str(root), "pattern": "**/*.md",
              "ignore": _guard_ignore_list('["agents/**"')}
    assert "subliminal/agents/inner.md" in ev.indexed_paths([broken])


def test_the_owner_of_the_collection_read_returns_pattern_and_ignore_and_none_not_empty(tmp_path):
    """Clause 3: `deployed_collections` carries both columns, and None is not [].

    `None` is the three-state answer #696 established and #1599 depends on: an index
    that will not open is not a deployment with no collections, and `[]` would make
    every gold label in the corpus read unreturnable — the false-positive direction
    #1599's first draft actually shipped (12 of 86 called unreturnable where 5 were).
    """
    from app import doc_corpus
    import sqlite3

    root = _served_fixture(tmp_path)
    db = tmp_path / "qmd-shaped.sqlite"
    con = sqlite3.connect(str(db))
    con.execute("""create table store_collections (
                       name TEXT PRIMARY KEY,
                       path TEXT NOT NULL,
                       pattern TEXT NOT NULL DEFAULT '**/*.md',
                       ignore_patterns TEXT,
                       include_by_default INTEGER DEFAULT 1)""")
    con.executemany("insert into store_collections (name, path, pattern, ignore_patterns)"
                    " values (?,?,?,?)",
                    [("subliminal", str(root), "*.md", '["agents/**","templates/**"]'),
                     ("knowledge", str(root / "notes"), "**/*.md", None),
                     ("broken", str(root), "**/*.md", "not json")])
    con.commit()
    con.close()

    got = {c["name"]: c for c in doc_corpus.deployed_collections(index_path=db)}
    assert got["subliminal"] == {
        "name": "subliminal", "root": str(root), "pattern": "*.md",
        "ignore": ["agents/**", "templates/**"]}, got["subliminal"]
    # A pattern the deployment never overrode comes back as qmd's column default, the
    # same string the fallback for a dict with no pattern key at all uses — clause 4.
    assert got["knowledge"]["pattern"] == doc_corpus.QMD_DEFAULT_GLOB == "**/*.md"
    assert got["knowledge"]["ignore"] == []
    assert got["broken"]["ignore"] == [], "unreadable JSON is no ignore, not a blanket exclude"

    # None, never [], for the two ways an index fails to answer.
    assert doc_corpus.deployed_collections(index_path=tmp_path / "absent.sqlite") is None
    garbage = tmp_path / "not-a-db.sqlite"
    garbage.write_bytes(b"definitely not sqlite")
    assert doc_corpus.deployed_collections(index_path=garbage) is None
    # And a store with the table missing entirely, which is a store with no
    # collections published rather than an empty deployment.
    empty = tmp_path / "no-table.sqlite"
    con = sqlite3.connect(str(empty))
    con.execute("create table other (x int)")
    con.commit()
    con.close()
    assert doc_corpus.deployed_collections(index_path=empty) is None


def test_a_collection_with_no_declared_pattern_still_serves_nested_labels(tmp_path):
    """Clause 4: a collection dict with no pattern key falls back to `**/*.md`.

    The label is the shape this file already holds at :2527 and :2439 —
    `projects/lloyd/architecture/qmd.md`, reachable only through a whole-vault
    collection's NESTED walk, which is exactly what a fallback of `*.md` would cut.
    Every fixture in this file hands collections as `{name, root}` with no pattern key
    (#1599's own set, which the shipped reader still answers with qmd's default), so a
    nested label flipping to `unsearchable` over such a fixture is #1599's original
    false-positive direction reborn — the pass that called 12 of 86 labels unreturnable
    where 5 are.

    Asserted on a fixture vault rather than the live one so the two arms differ only by
    the key under test: the same collection, the same tree, the same label.
    """
    import eval.run_eval as ev
    from app import doc_corpus

    vault = tmp_path / "vault"
    note = vault / "projects" / "lloyd" / "architecture" / "qmd.md"
    note.parent.mkdir(parents=True)
    note.write_text("# qmd\n")
    (vault / "top.md").write_text("# top\n")
    corpus = tmp_path / "corpus.yaml"
    corpus.write_text(
        "queries:\n"
        "  - id: nested-only-label\n"
        "    query: qmd\n"
        "    expect_docs:\n"
        "      - 'projects/lloyd/architecture/qmd.md'\n")

    bare = {"name": "subliminal", "root": str(vault)}
    assert "pattern" not in bare, "the fixture must declare nothing to test a fallback"
    rep = _doc_label_satisfiability_report(specs_path=corpus, vault_root=vault,
                                           checkout_root=tmp_path / "empty-checkout",
                                           collections=[bare])
    assert [(d["query"], d["label"]) for d in rep["satisfied_by"]] == [
        ("nested-only-label", "projects/lloyd/architecture/qmd.md")], rep
    assert rep["unsearchable"] == [] and rep["dead"] == [], rep

    # The same tree, the same label, and a pattern that says root-level only: this is
    # the arm that proves the assertion above is about the fallback and not about a
    # walk that ignores the pattern entirely.
    narrow = {"name": "subliminal", "root": str(vault), "pattern": "*.md"}
    rep = _doc_label_satisfiability_report(specs_path=corpus, vault_root=vault,
                                           checkout_root=tmp_path / "empty-checkout",
                                           collections=[narrow])
    assert [d["query"] for d in rep["unsearchable"]] == ["nested-only-label"], rep

    # And both copies agree on the fallback without going through the report at all.
    assert ev._label_returnable("projects/lloyd/architecture/qmd.md",
                                ev.indexed_paths([bare]))
    assert _label_returnable("projects/lloyd/architecture/qmd.md", _served_paths([bare]))
    assert doc_corpus.QMD_DEFAULT_GLOB == GUARD_QMD_DEFAULT_GLOB == "**/*.md"


def test_the_guards_mirror_walk_honours_the_same_rule_the_instrument_walks(tmp_path):
    """Clause 5: the private copy walks pattern and ignore identically, live included.

    The mirror exists so the guard cannot be green by agreeing with the code it guards
    (:1567-1573), which means it now carries the same rule twice and can drift again.
    Two checks: identical pools on a fixture with every shape in it (root-level
    include, recursive include, an ignore, a dot directory, a non-markdown file), and
    identical pools over the DEPLOYED collections, which is the case that matters
    because it is the pool the artifact prints a verdict from.
    """
    import eval.run_eval as ev

    root = _served_fixture(tmp_path)
    (root / "notes" / "raw.txt").write_text("not a document\n")
    (root / ".archived").mkdir()
    (root / ".archived" / "old.md").write_text("not indexable\n")
    colls = [
        {"name": "flat", "root": str(root), "pattern": "*.md", "ignore": []},
        {"name": "deep", "root": str(root), "pattern": "**/*.md",
         "ignore": ["agents/**"]},
        {"name": "runs", "root": str(root), "pattern": "*/run_*.md", "ignore": []},
        {"name": "bare", "root": str(root)},
    ]
    (root / "run_top.md").write_text("# not matched by */run_*.md\n")
    (root / "sub" / "run_7.md").write_text("# matched by */run_*.md\n")

    assert _served_paths(colls) == sorted(ev.indexed_paths(colls)), (
        "the guard's walk and the instrument's walk disagree about the same fixture, "
        "so one of them is not honouring pattern or ignore")
    pool = _served_paths(colls)
    assert "runs/sub/run_7.md" in pool, pool
    assert "runs/run_top.md" not in pool, "`*/run_*.md` is one directory deep"
    assert "deep/top.md" in pool and "deep/agents/inner.md" not in pool, pool
    assert "flat/top.md" in pool and "flat/sub/nested.md" not in pool, pool
    assert not any("/.archived/" in p or p.split("/", 1)[1].startswith(".")
                   for p in pool), pool
    assert not any(p.endswith(".txt") for p in pool), pool
    # `bare` declares no pattern and therefore reaches the nested files: the fallback,
    # walked by both copies.
    assert "bare/sub/nested.md" in pool, pool

    colls_live = _deployed_collections()
    assert _served_paths(colls_live) == sorted(ev.indexed_paths(colls_live)), (
        "the guard and the eval disagree about the deployed pool, so they can disagree "
        "about the corpus on the same night — the same failure the collection-list "
        "parity node refuses, one function later")


#: The rows qmd can return. A document whose file disappears is kept with `active = 0`
#: rather than dropped, and every read qmd serves filters on `active = 1`
#: (`qmd/src/cli/qmd.ts`, `qmd/src/vecindex.ts`), so a bare `count(*)` over `documents`
#: counts rows no search will ever answer with. The daily retention sweep deletes
#: `autonomy-runs/<id>/run_*.md` past 30 days, so on 2026-11-25 the bare count read
#: `autonomy-runs` 1,157 against the walk's 1,121 — exactly its 36 soft-deleted rows — and
#: the node below was red one swept run record at a time (#4590). Both the per-collection
#: query and the total read through this one predicate, so the two stay in one namespace.
_SERVED_DOCUMENTS = "from documents where active = 1"


def _served_index_counts(con) -> tuple[dict[str, int], int]:
    """`({collection: served documents}, served total)` off an open qmd index."""
    indexed = {str(r[0]): int(r[1]) for r in con.execute(
        f"select collection, count(*) {_SERVED_DOCUMENTS} group by collection")}
    total = int(con.execute(f"select count(*) {_SERVED_DOCUMENTS}").fetchone()[0])
    return indexed, total


def _assert_pool_is_the_served_index(pooled: dict[str, int], indexed: dict[str, int],
                                     total: int) -> None:
    """The pool equals the served index, collection by collection and in total."""
    indexed_keys = {_doc_norm(k): k for k in indexed}
    assert len(indexed_keys) == len(indexed), (
        f"two collection names normalise to one key: {sorted(indexed)}")
    for key, name in sorted(indexed_keys.items()):
        assert pooled.get(key, 0) == indexed[name], (
            f"collection {name!r}: the walk contributes {pooled.get(key, 0)} paths and "
            f"the index holds {indexed[name]} documents. One of the two rules is not "
            "qmd's, and the guard's verdict is worth only as much as this equality")
    assert sum(pooled.values()) == total, (
        f"pool {sum(pooled.values())} against the index's {total} with every "
        "per-collection count passing: a collection is pooled under two names, or the "
        "index moved between the two reads and this node cannot tell which")


def test_the_honoured_pool_is_what_the_live_index_can_return():
    """#4575's mechanism, guard level: honouring the two columns reproduces the
    deployment exactly, collection by collection, instead of approximating it.

    Before the fix the pool held 24,139 paths against the index's 11,383 on
    2026-11-25, 11,282 of them under `subliminal/` against that collection's 4
    documents. After it the two readings agree per collection, which is the only
    claim that makes the guard's zero mean anything: a pool that cannot be counted
    against the store it claims to model is a pool that prints whatever it likes.

    The index grows as notes are written, so both readings are taken inside one
    second of each other and the per-collection loop is the real teeth; the total is
    asserted apart so a double-pooled collection name cannot hide behind per-collection
    counts that were taken a moment earlier.
    """
    import eval.run_eval as ev
    import sqlite3
    from app import doc_corpus

    colls = doc_corpus.deployed_collections()
    if colls is None:
        pytest.skip("no deployed collection list could be read. The pool's denominator "
                    "is a fact about the deployment, and this node's claim is that it "
                    "equals the store's; with no store to read there is no claim here. "
                    "`_running_in_a_round_worktree` is not the reason: the index is a "
                    "HOME path, not a checkout path, so this skips only when qmd is "
                    "genuinely absent from the box running the suite")
    pool = ev.indexed_paths(colls)
    pooled: dict[str, int] = {}
    for path in pool:
        head = path.split("/", 1)[0]
        pooled[head] = pooled.get(head, 0) + 1
    # The pool is name-normalised (`autonomy-runs` pools as `autonomy_runs`), and the
    # index stores the raw name, so the two sides are compared in one namespace.
    indexed_keys = None

    con = sqlite3.connect(f"file:{doc_corpus.LIVE_INDEX}?mode=ro", uri=True,
                          timeout=10)
    try:
        indexed, total = _served_index_counts(con)
    finally:
        con.close()

    assert total > 5000, f"a {total}-document index is not this deployment"
    _assert_pool_is_the_served_index(pooled, indexed, total)
    assert pooled.get("subliminal", 0) == indexed.get("subliminal", 0) <= 8, (
        "the vault-wide collection is what the whole item is about; if it is contributing "
        "its root's whole tree again, `*.md` stopped being honoured")


def test_the_served_count_drops_soft_deleted_rows_and_the_comparison_still_bites_on_one():
    """#4590: the live node's two counts read only what qmd can return, and correcting the
    denominator did not soften the equality it guards.

    A fixture index with qmd's own `documents` columns: `autonomy-runs` holds three served
    rows and two soft-deleted ones (a swept run record's shape), `knowledge` two served. The
    served counts must read 3 and 5 where a bare `count(*)` reads 5 and 7; the exact pool
    passes; and a pool off by one document in either direction in either collection — or
    one that pools the soft-deleted rows the way the old count did — still raises.
    """
    import sqlite3

    con = sqlite3.connect(":memory:")
    try:
        con.execute("create table documents (id integer primary key autoincrement, "
                    "collection text not null, path text not null, "
                    "active integer not null default 1, unique(collection, path))")
        rows = ([("autonomy-runs", f"86/run_86_2026110{i}_000000.md", 1) for i in range(3)]
                + [("autonomy-runs", f"86/run_86_2026100{i}_000000.md", 0) for i in range(2)]
                + [("knowledge", f"note-{i}.md", 1) for i in range(2)])
        con.executemany("insert into documents (collection, path, active) values (?, ?, ?)",
                        rows)
        bare_total = con.execute("select count(*) from documents").fetchone()[0]
        indexed, total = _served_index_counts(con)
    finally:
        con.close()

    assert bare_total == 7, "fixture: two soft-deleted rows beside five served ones"
    assert indexed == {"autonomy-runs": 3, "knowledge": 2} and total == 5, (
        f"the served count read {indexed}, {total}: it is counting rows qmd marks "
        "`active = 0` and will never return")

    exact = {"autonomy_runs": 3, "knowledge": 2}
    _assert_pool_is_the_served_index(exact, indexed, total)

    off_by_one = [
        {"autonomy_runs": 2, "knowledge": 2},
        {"autonomy_runs": 4, "knowledge": 2},
        {"autonomy_runs": 3, "knowledge": 1},
        {"autonomy_runs": 3, "knowledge": 3},
        {"autonomy_runs": 3, "knowledge": 2, "stray": 1},
        {"autonomy_runs": 5, "knowledge": 2},       # the soft-deleted rows pooled
    ]
    for pool in off_by_one:
        with pytest.raises(AssertionError):
            _assert_pool_is_the_served_index(pool, indexed, total)


#: ── #4702: the paraphrase-invariance arm on the document leg ──────────────────
#: `eval/counterfactual.py` scores the eval's only two-sided rater at entity/fact
#: level — its docstring says ``documents`` is never consulted, and all 88
#: perturbations (entity 39 / qualifier 36 / artifact 12 / date 1) hold the rest of
#: the surface fixed, so a surface bag-of-words retriever passes it by construction.
#: The direction that was never asked is invariance: same meaning, different
#: vocabulary, and the document answer must STAY. The 2026-11-29 scout
#: (`knowledge/synthesis/probes/2026-11-29-heldout-view-render.py`) could not answer
#: it mechanically — masking the query's gold-shared words took `doc_hit` 0.541 →
#: 0.108 but destroys meaning along with vocabulary, so that figure is a floor and not
#: a novel-view rate. Which means the arm is only worth having if the second pose is
#: HAND-AUTHORED, and a hand-authored pair is worth exactly one property mechanically:
#: it must share no CONTENT WORD with the document it is supposed to still find. A
#: pair that leaks a content word is answerable from the gold document's own surface
#: and measures nothing.
#:
#: 37 of the scout's 67 queries were renderable at all (the other 30 use no word that
#: is not already in their gold document, which is the finding, not a failure), and
#: `#4702_BEARERS` below pins the 19 that carry a `paraphrase` today: the id must be
#: one of the 37, and pose A — the `query`, `expect_entities` and `expect_docs` the
#: whole series since 2026-09-23 is measured on — must not move underneath it.

#: The 37 probe ids whose gold document was renderable at all. A `paraphrase` field on
#: any other id is out of scope by construction: the scout never established that a
#: zero-overlap pose of that question is even writable.
PROBE_4702_RENDERABLE_IDS = frozenset({
    "alarm-comes-back-after-fixed", "ambient-prefetch-ttl-reclaim", "autonomy-pipeline",
    "autonomy-task-to-skill", "browser-tool-falls-back", "browser-tool-validation",
    "classifier-v4", "collection-overlap-rung-handoff", "docker-volumes-uv-cache",
    "eval-artifact-absolute-path", "facts-that-contradict", "git-signals-in-async-code",
    "gpu-daemon-ipc-timeout", "gpu-model-naming-collision", "graph-rerank-ab-cache",
    "groundskeeper-queue-corruption", "guardian-alert-to-retraction",
    "guardian-to-backlog", "json-filter-epoch-vs-iso", "kg-dedup-key",
    "kg-rebuild-abandoned", "memory-line-contradicts-vault", "memory-md-clobber-to-guard",
    "memory-persistence", "numbers-differ-after-rebuild", "primary-ram-floor-changed",
    "prompt-surface-open-set", "retrieval-seed-anchoring-contract",
    "self-referential-check-catalogue", "skill-that-never-improves",
    "stop-auto-merging-entities", "this-week-autonomy", "thunderbird-mcp-toolset",
    "voice-session-to-room", "write-that-ate-the-memory-file",
    "wrong-thing-broke-simultaneously", "yaml-scalar-block-indent",
})

#: Every paraphrase-bearing entry, with the pose-A values it may never disturb.
#: Pinned verbatim rather than read back from the same file: the arm is an ADDITION to
#: the dev corpus, and a change that quietly re-worded one of these 19 queries would
#: re-base the doc leg's series while publishing `doc_hit_rate` as though it had not
#: (#1600 and #1663 are what this series got for having its denominator move under it).
#: If one of these queries is legitimately re-worded later, its paraphrase pair has to
#: be re-authored against the new pose A and the row updated in the same commit — which
#: is the point of naming the values here rather than a digest.
PROBE_4702_BEARERS = {
    "classifier-v4": (
        "how does the v4 mention classifier decide what to upgrade?",
        ["KG Mention Classifier", "Knowledge Graph v4 Classifier"],
        ["knowledge/2026-05-04-knowledge-graph-v4-classifier-audit.md",
         "skills/kg-mention-classifier/SKILL.md"]),
    "autonomy-pipeline": (
        "describe the autonomy pipeline end to end",
        ["Autonomy Data Pipeline", "Data Pipeline", "Conversation Relation Linking"],
        ["architecture/autonomy-system.md", "architecture/staged-pipeline.md"]),
    "this-week-autonomy": (
        "what changed in the autonomy system this week?",
        ["Autonomy Data Pipeline", "KG Mention Classifier", "Entity Resolution Sweep"],
        ["architecture/autonomy-system.md"]),
    "thunderbird-mcp-toolset": (
        "Which tools does the Thunderbird MCP server expose for mail, calendar and contacts?",
        ["Thunderbird MCP"],
        ["skills/thunderbird-mcp-implementation/SKILL.md"]),
    "gpu-model-naming-collision": (
        "Why does the hardware inventory report two different GPUs for the same machine?",
        ["GPU"],
        ["knowledge/hardware/gpu-hardware-inventory.md"]),
    "browser-tool-validation": (
        "How do I tell a browser tool that is wired wrong from one that is simply not configured?",
        ["Playwright"],
        ["skills/browser-tool-validation/SKILL.md",
         "knowledge/misc/browser-automation.md"]),
    "groundskeeper-queue-corruption": (
        "What corrupted the groundskeeper survey queue, and what now guards its size?",
        ["Groundskeeper"],
        ["memory/learnings/2026-03-30-groundskeeper-queue-corruption.md"]),
    "kg-rebuild-abandoned": (
        "Why was the 2026-09-03 knowledge graph rebuild abandoned instead of fixed?",
        ["Knowledge Graph"],
        ["knowledge/ai/2026-08-22-entity-graph-incident.md"]),
    "guardian-to-backlog": (
        "What does the guardian do after it detects a failure, and where does the backlog item it files come from?",
        ["Guardian", "Backlog"],
        ["knowledge/software/guardian-alert-retraction-asymmetry.md"]),
    "autonomy-task-to-skill": (
        "What does an autonomy task actually execute, and how is a recurring pipeline different from a one-off task?",
        ["Autonomy Data Pipeline", "Skill Library"],
        ["backlog/810-the-autonomy-board-and-the-scheduler-resolve-depen.md",
         "architecture/autonomy-system.md", "architecture/staged-pipeline.md"]),
    "yaml-scalar-block-indent": (
        "Why does my YAML block scalar lose its content when I use a colon in the first line?",
        [],
        ["backlog/1006-blocks-484-its-frontmatter-is-yaml-broken-so-no-ro.md"]),
    "docker-volumes-uv-cache": (
        "How do I keep uv from re-downloading wheels on every container build?",
        [],
        ["knowledge/inference/docker-container-failover-patterns.md"]),
    "gpu-daemon-ipc-timeout": (
        "Why does a GPU daemon report a monotonic timeout against a process that is clearly alive?",
        ["GPU"],
        ["backlog/314-qmd-daemon-gpu-oom-monitoring-alerting.md"]),
    "stop-auto-merging-entities": (
        "where we decided to stop automatically merging entities that looked alike",
        ["Entity Resolution Sweep"],
        ["knowledge/entity-resolution-ambiguous-review.md",
         "skills/entity-resolution-sweep/SKILL.md"]),
    "write-that-ate-the-memory-file": (
        "the time a write swallowed the whole memory file and how it was got back",
        ["Memory"],
        ["knowledge/software/memory-md-clobber-2026-09-10.md"]),
    "browser-tool-falls-back": (
        "why the browser tool sometimes quietly gives up and uses a raw HTTP request instead",
        ["Playwright"],
        ["skills/browser-tool-validation/SKILL.md",
         "knowledge/misc/browser-automation.md"]),
    "alarm-comes-back-after-fixed": (
        "the alert keeps coming back after I fixed it which note explains an alarm that outlives its cause",
        ["Guardian"],
        ["knowledge/software/guardian-alert-retraction-asymmetry.md"]),
    "primary-ram-floor-changed": (
        "what moved the memory floor a model boot is allowed to start above, and what does the abort line still name?",
        [],
        ["knowledge/software/oomd-primary-restart-ram-gate.md"]),
    "collection-overlap-rung-handoff": (
        "How does the nightly qmd index maintenance run measure cross-collection duplication, and what did its handoff say about a vault-wide collection swallowing the others?",
        [],
        ["plans/handoff-2180-collection-overlap.md"]),
}

#: Function words, plus the connectives a question is built out of. Held to
#: everything-but-content-words: a paraphrase that reuses `against` or `what` shares no
#: INFORMATION, and requiring a paraphrase to avoid such words would only select for
#: ungrammatical ones. Words of length < 3 are not content words at all.
PROBE_4702_STOP = frozenset("""a about above after again against all also am an and any are as at
be because been before being below between both but by can cannot could did do does doing down
during each few for from further had has have having he her here hers herself him himself his
how i if in into is it its itself just may might must me more most my myself no nor not now of
off on once only or other our ours ourselves out over own shall she should so some such than
that the their theirs them themselves then there these they this those through to too under
until up very was we were what when where which while who whom why will with would you your
yours yourself yourselves one two three many much every another since still however therefore
thus hence onto per via etc versus within without across toward towards albeit although though
unless whereas whatever whichever whoever whomever""".split())

_PARA_WORD = re.compile(r"[a-z0-9][a-z0-9_+.\-']*")


def _para_content_words(text: str) -> set[str]:
    """The content words of a piece of text: lowercased tokens, STOP-filtered.

    Deliberately NOT a stemmer. The claim being checked is 'this question shares no
    surface vocabulary with that document', which is what a bag-of-words retriever eats;
    stemming would weaken the check (a paraphrase could smuggle `retrieval` as
    `retriev`), and stemming is exactly the semantics the doc leg is being asked whether
    it has. So the test is stricter than linguistics would be, and a pair that passes it
    is a pair whose overlap a lexical matcher cannot exploit.
    """
    out = set()
    for m in _PARA_WORD.findall(str(text).lower()):
        w = m.strip("_+.-'")
        if len(w) < 3 or w in PROBE_4702_STOP:
            continue
        out.add(w)
    return out


def _para_walk(root: Path, prefix: str = "") -> list[tuple[str, Path]]:
    """`(normed_path, file)` for every FILE under `root` — `_walk_normed`'s rule, kept
    beside the path so its words can be read.

    Files only, where the report above yields directories too: content words live in
    documents, and a gold label that resolves only to a directory has no vocabulary to
    compare against, which the caller reports as a failure rather than passing it
    vacuously. The dot-component skip is the same rule, so a label under
    `skills/.archived/**` is as dead here as it is in the scorer.
    """
    out: list[tuple[str, Path]] = []
    if not root.is_dir():
        return out
    stack = [root]
    while stack:
        here = stack.pop()
        try:
            entries = list(here.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.name.startswith("."):
                continue
            if entry.is_dir():
                stack.append(entry)
                continue
            out.append((_doc_norm(prefix + "/".join(entry.relative_to(root).parts)), entry))
    return out


def _para_gold_paths(spec: dict, vault_root: Path = Path.home() / "obsidian",
                    checkout_root: Path = LLOYD_HOME) -> list[tuple[str, Path]]:
    """The files this entry's `expect_docs` labels resolve to, under one rule.

    `_doc_label_satisfiability_report`'s resolution, and deliberately not a second one:
    a `_doc_norm`ed label is a SUBSTRING of a walked path, and a `CHECKOUT_LABEL_ROOTS`
    prefix sends it to the checkout rather than the vault, because the vault holds stale
    copies of the architecture docs. What the report answers is "does a path like this
    exist"; this answers "which file's words are the gold document's", so the walk keeps
    the paths. A label that resolves to nothing returns nothing for that label, and the
    caller fails on it: an overlap test that skipped an unreadable gold document would
    let a deleted note make the arm green.
    """
    out: list[tuple[str, Path]] = []
    labels = [str(d) for d in (spec.get("expect_docs") or [])]
    checkout_prefixes = tuple(_doc_norm(p) for p in CHECKOUT_LABEL_ROOTS)
    for label in labels:
        want = _doc_norm(label)
        if want.startswith(checkout_prefixes):
            roots = [(prefix, checkout_root / sub)
                     for prefix, sub in CHECKOUT_LABEL_ROOTS
                     if want.startswith(_doc_norm(prefix))]
        else:
            roots = [("", vault_root)]
        for prefix, root in roots:
            out.extend((n, path) for n, path in _para_walk(root, prefix) if want in n)
    return out


def test_every_paraphrase_field_sits_on_a_renderable_probe_id_and_disturbs_nothing():
    """Clause 1: the arm is an addition, and an addition has two edges to pin.

    Every bearer must be one of the scout's 37 renderable ids — an authored pose for a
    query whose gold document could not even be rendered is a guess about whether such a
    pose is writable — and pose A of every bearer must read exactly as it did before the
    field existed, because `doc_hit_rate` 0.704 (n=88) is the series that change would
    silently re-base.
    """
    specs = {str(s["id"]): s for s in yaml.safe_load(CORPUS.read_text())["queries"]}
    bearers = {qid: s for qid, s in specs.items()
               if str(s.get("paraphrase") or "").strip()}
    assert len(bearers) >= 15, (
        f"the arm publishes over {len(bearers)} paraphrases; the item's floor is 15 "
        "and below it the figure is an anecdote about one or two notes")
    assert set(bearers) <= PROBE_4702_RENDERABLE_IDS, (
        f"paraphrases on ids the scout never rendered: {sorted(set(bearers) - PROBE_4702_RENDERABLE_IDS)}")
    assert set(bearers) == set(PROBE_4702_BEARERS), (
        f"the bearer set moved: +{sorted(set(bearers) - set(PROBE_4702_BEARERS))} "
        f"-{sorted(set(PROBE_4702_BEARERS) - set(bearers))}")
    for qid, (query, entities, docs) in PROBE_4702_BEARERS.items():
        spec = specs[qid]
        assert spec["query"] == query, f"{qid}: pose A's query was edited under the arm"
        assert list(spec.get("expect_entities") or []) == entities, (
            f"{qid}: expect_entities moved under the arm")
        assert list(spec.get("expect_docs") or []) == docs, (
            f"{qid}: expect_docs moved under the arm")
        assert str(spec["paraphrase"]).strip() != query, (
            f"{qid}: pose B is a copy of pose A, which measures nothing")


def test_no_paraphrase_shares_a_content_word_with_the_gold_document_it_must_still_find():
    """Clause 2: the one property a hand-authored pair can have mechanically.

    An authored pair that leaks a content word is answerable from the gold document's own
    surface, so it is a second pose in name only — the arm would report invariance the
    retriever earned for free. Over the 19 bearers today, every one of them.

    Two failures are treated as failures rather than as absences, because both were the
    defect in the instruments this series has already retired: a gold document that does
    not resolve (the overlap test would then be checking an entry against nothing, which
    is `_leg_rate_records`' 1.0 over an empty denominator in another costume), and a
    paraphrase with no content words at all.
    """
    specs = {str(s["id"]): s for s in yaml.safe_load(CORPUS.read_text())["queries"]}
    bearers = {qid: s for qid, s in specs.items()
               if str(s.get("paraphrase") or "").strip()}
    offenders, unreadable, empty = [], [], []
    for qid in sorted(bearers):
        spec = bearers[qid]
        words = _para_content_words(spec["paraphrase"])
        if not words:
            empty.append(qid)
            continue
        matched = _para_gold_paths(spec)
        if not matched:
            unreadable.append((qid, list(spec.get("expect_docs") or [])))
            continue
        gold = set()
        for _, path in matched:
            try:
                gold |= _para_content_words(path.read_text(errors="replace"))
            except OSError as e:
                unreadable.append((qid, f"{path}: {e}"))
        if gold & words:
            offenders.append((qid, sorted(gold & words)))
    assert not unreadable, (
        "these entries' gold document does not resolve (or cannot be read), so the "
        f"overlap check had nothing to compare against: {unreadable}")
    assert not empty, f"paraphrase carries no content word at all: {empty}"
    assert not offenders, (
        "these poses share vocabulary with the document they must find anyway, so the "
        f"arm would credit the retriever for surface matching: {offenders}")


def test_the_arm_is_not_enrolled_in_the_denominator_that_would_rebase_it():
    """`doc_hit_paraphrase` divides the paraphrase-bearing subset, so it must not appear
    in either place that re-defines a rate over the gold-bearing queries.

    Both restatements are named because they are two files: `eval/run_eval.py` writes the
    artifact and `scripts/eval_trend_stats.py` restates the same map to read it (#1600's
    trend tool re-based a rate exactly once already, by knowing a leg the writer did not).
    """
    src = (LLOYD_HOME / "eval" / "run_eval.py").read_text()
    trend = (LLOYD_HOME / "scripts" / "eval_trend_stats.py").read_text()
    for name, text in (("eval/run_eval.py", src), ("scripts/eval_trend_stats.py", trend)):
        table = text.split("GOLD_BEARING_LEGS = {", 1)[1].split("\n}", 1)[0]
        assert "doc_hit_paraphrase" not in table, (
            f"{name}'s denominator table enrolls the arm; its n is its own")
        assert '"doc_hit_rate": "docs"' in table, (
            f"{name}'s doc-leg row vanished — this guard is not enrolled, but it does "
            "depend on the row it stands beside still being the row it was")
