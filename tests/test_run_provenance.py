"""#4969 clauses 1, 2, 3 and 5: one provenance record per production, three fields kept apart.

The instrument's whole value is in a distinction, so that is what is pinned here:
what a run *consumed* and what its own output *cited* are two different lists, and
a reference that is in one and not the other is the finding the fleet cannot ask
about today. A test that only checked "the record has the fields" would pass on an
implementation that merged them, which is the one thing this must never become.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sqlite3
from pathlib import Path

from app import paths
from app import run_provenance as rp

REPO_ROOT = Path(__file__).resolve().parents[1]

# A note path that canonicalises to `vault:knowledge/foo.md`, an item id, and a
# round id: three of the four ref anchors, so a merge between the two lists would
# have to be caught in three grammars rather than one.
NOTE_A = "/home/alansrobotlab/obsidian/knowledge/foo.md"
NOTE_B = "/home/alansrobotlab/obsidian/knowledge/bar.md"


def _transcript(session_id: str, *, prompt: str, read_paths: tuple[str, ...] = (),
                write_paths: tuple[str, ...] = (), cited: str = "",
                summary_free: bool = False) -> dict:
    """A transcript shaped like a real session: user turn, tool calls, final text."""
    calls = []
    for index, path in enumerate(read_paths):
        calls.append({"role": "assistant", "content": "",
                      "tool_calls": [{"function": {"name": "Read",
                                                   "arguments": json.dumps(
                                                       {"file_path": path})}},
                                     {"id": f"c{index}"}]})
    for index, path in enumerate(write_paths):
        calls.append({"role": "assistant", "content": "",
                      "tool_calls": [{"function": {"name": "Write",
                                                   "arguments": json.dumps(
                                                       {"file_path": path})}}]})
    messages = [{"role": "user", "content": prompt}] + calls
    if cited:
        messages.append({"role": "assistant",
                         "content": [{"type": "text", "text": cited}]})
    return {"session_id": session_id, "messages": messages}


def _sessions(tmp_path: Path, *transcripts: dict) -> Path:
    root = tmp_path / "sessions"
    root.mkdir(parents=True, exist_ok=True)
    for transcript in transcripts:
        (root / f"{transcript['session_id']}.json").write_text(
            json.dumps(transcript), encoding="utf-8")
    return root


def _workers_db(tmp_path: Path, rows: list[dict]) -> Path:
    path = tmp_path / "workers.db"
    conn = sqlite3.connect(path)
    conn.execute("""CREATE TABLE runs (
        run_id TEXT PRIMARY KEY, source TEXT NOT NULL, task_id TEXT, status TEXT NOT NULL,
        started_at TEXT NOT NULL, completed_at TEXT NOT NULL, duration_seconds REAL,
        summary TEXT, artifact_path TEXT, response_json TEXT, meta_json TEXT,
        claims_json TEXT, kind TEXT)""")
    conn.executemany(
        "INSERT INTO runs (run_id, source, status, started_at, completed_at, summary,"
        " artifact_path, meta_json, kind) VALUES (?, ?, 'success', ?, ?, ?, ?, ?, 'note')",
        [(row["run_id"], row.get("source", "youtube-digest"), "2026-12-01T00:00:00+00:00",
          row.get("completed_at", "2026-12-06T00:00:00+00:00"), row.get("summary", ""),
          row.get("artifact_path"), json.dumps(row.get("meta", {}))) for row in rows])
    conn.commit()
    conn.close()
    return path


def _usage_db(tmp_path: Path, rows: list[tuple]) -> Path:
    """A `usage.db`; each row is `(session_id, in, out)` priced at 0.02, or
    `(session_id, in, out, cost_usd)` to pin a price - including a zero, which is
    what every live row looks like (see `test_priced_rows_...`)."""
    path = tmp_path / "usage.db"
    conn = sqlite3.connect(path)
    conn.execute("""CREATE TABLE usage (id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT, input_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0, cost_usd REAL DEFAULT 0)""")
    conn.executemany(
        "INSERT INTO usage (session_id, input_tokens, output_tokens, cost_usd)"
        " VALUES (?, ?, ?, ?)",
        [tuple(r[:3]) + (r[3] if len(r) > 3 else 0.02,) for r in rows])
    conn.commit()
    conn.close()
    return path


def _run(*, run_id: str = "run_1", artifact_path: str | None = None,
         session_ids: tuple[str, ...] = (), session_id: str | None = None,
         summary: str = "", completed_at: str = "2026-12-06T00:00:00Z") -> dict:
    """A `runs` row in the live shape: `completed_at` is ISO-8601 with a `Z`."""
    meta: dict = {}
    if session_ids:
        meta["session_ids"] = list(session_ids)
    if session_id:
        meta["session_id"] = session_id
    return {"run_id": run_id, "source": "youtube-digest", "status": "success",
            "completed_at": completed_at, "summary": summary,
            "artifact_path": artifact_path, "meta": meta}


# --- clause 1: one record, three fields, never merged -------------------------

def test_one_record_per_production(tmp_path):
    """One run naming one artifact publishes exactly one record - not two, not zero."""
    sessions = _sessions(tmp_path, _transcript(
        "s1", prompt=f"Digest of {NOTE_A}", read_paths=(NOTE_A,), cited="done"))
    db = _workers_db(tmp_path, [_run(artifact_path=NOTE_A, session_ids=("s1",))])

    records = list(rp.extract_records(workers_db=db, sessions_dir=sessions,
                                      usage_db=_usage_db(tmp_path, [("s1", 10, 3)])))

    assert len(records) == 1
    record = records[0]
    assert record["run_id"] == "run_1"
    for field in ("produced_ref", "parent_refs", "cited_refs"):
        assert field in record, field
    assert record["parent_refs"] != record["cited_refs"]


def test_ref_in_prompt_and_not_output_lands_in_parent_refs_only(tmp_path):
    """Clause 1's half: read-but-not-cited stays a parent and never a citation."""
    sessions = _sessions(tmp_path, _transcript(
        "s1", prompt=f"Read {NOTE_A} first", read_paths=(NOTE_A,), cited="nothing to report"))
    db = _workers_db(tmp_path, [_run(artifact_path=NOTE_B, session_ids=("s1",))])

    record = next(rp.extract_records(workers_db=db, sessions_dir=sessions,
                                     usage_db=_usage_db(tmp_path, [])))

    assert "vault:knowledge/foo.md" in record["parent_refs"]
    assert "vault:knowledge/foo.md" not in record["cited_refs"]
    assert record["parents_only"] == ["vault:knowledge/foo.md"]
    assert record["cited_only"] == []


def test_ref_in_output_and_not_input_lands_in_cited_refs_only(tmp_path):
    """Clause 1's other half: cited-but-never-read is visible, not absorbed.

    This is the paper's poorly-grounded step in Lloyd's own records - an output
    that names a note the run never opened. A union of the two lists would hide it
    by construction, which is why this asserts the asymmetry rather than membership.
    """
    sessions = _sessions(tmp_path, _transcript(
        "s1", prompt="Write the note", read_paths=(NOTE_A,),
        cited=f"Supersedes {NOTE_B}, which was not opened"))
    db = _workers_db(tmp_path, [_run(artifact_path=NOTE_A, session_ids=("s1",))])

    record = next(rp.extract_records(workers_db=db, sessions_dir=sessions,
                                     usage_db=_usage_db(tmp_path, [])))

    assert "vault:knowledge/bar.md" in record["cited_refs"]
    assert "vault:knowledge/bar.md" not in record["parent_refs"]
    assert record["cited_only"] == ["vault:knowledge/bar.md"]
    assert record["parents_only"] == ["vault:knowledge/foo.md"]


def test_ref_in_both_lists_appears_in_both_not_once(tmp_path):
    """Independently computed sets: a read-and-cited note is in both, undiminished."""
    sessions = _sessions(tmp_path, _transcript(
        "s1", prompt=f"Use {NOTE_A}", read_paths=(NOTE_A,), cited=f"Wrote over {NOTE_A}"))
    db = _workers_db(tmp_path, [_run(artifact_path=NOTE_A, session_ids=("s1",))])

    record = next(rp.extract_records(workers_db=db, sessions_dir=sessions,
                                     usage_db=_usage_db(tmp_path, [])))

    assert "vault:knowledge/foo.md" in record["parent_refs"]
    assert "vault:knowledge/foo.md" in record["cited_refs"]
    assert record["parents_only"] == [] and record["cited_only"] == []


def test_a_write_tool_call_never_counts_as_a_parent(tmp_path):
    """Parents are what the run looked at. Writing a note is not reading it."""
    sessions = _sessions(tmp_path, _transcript(
        "s1", prompt="Produce the note", write_paths=(NOTE_B,), cited=""))
    db = _workers_db(tmp_path, [_run(artifact_path=NOTE_A, session_ids=("s1",))])

    record = next(rp.extract_records(workers_db=db, sessions_dir=sessions,
                                     usage_db=_usage_db(tmp_path, [])))

    assert record["parent_refs"] == []


def test_backlog_and_round_refs_are_canonical(tmp_path):
    """`backlog#4967` and a bare `SM_...` id survive as joinable refs, not prose."""
    sessions = _sessions(tmp_path, _transcript(
        "s1", prompt="Implement backlog #4967 per round SM_20261201_101010",
        read_paths=(), cited="landed for backlog#4967"))
    db = _workers_db(tmp_path, [_run(artifact_path="backlog#4967", session_ids=("s1",))])

    record = next(rp.extract_records(workers_db=db, sessions_dir=sessions,
                                     usage_db=_usage_db(tmp_path, [])))

    assert "backlog#4967" in record["parent_refs"]
    assert "round:SM_20261201_101010" in record["parent_refs"]
    assert record["cited_refs"] == ["backlog#4967"]


def test_tokens_are_joined_from_usage_db_per_named_session(tmp_path):
    """The record carries the run's price, read off usage.db - read-only."""
    sessions = _sessions(tmp_path, _transcript("s1", prompt="x", cited="y"))
    db = _workers_db(tmp_path, [_run(session_ids=("s1",), artifact_path=NOTE_A)])

    record = next(rp.extract_records(workers_db=db, sessions_dir=sessions,
                                     usage_db=_usage_db(tmp_path, [("s1", 100, 40),
                                                                   ("other", 999, 999)])))

    assert record["tokens_in"] == 100 and record["tokens_out"] == 40


def test_priced_rows_separate_a_free_run_from_an_unpriced_store(tmp_path):
    """`cost_usd = 0` with tokens spent is the live shape, and it is not a free run.

    Read-only on 2026-12-07, `select count(*), sum(cost_usd), sum(cost_usd>0) from
    usage` over `~/lloyd-data/usage.db` returns `31380|0.0|0`: the price column is
    populated nowhere. A record that published only `cost_usd: 0.0` would therefore
    tell the next reader the fleet repeated itself for free. `priced_rows` is what
    makes the two cases differ in the published bytes, which is why the assertion
    here is that a zero-priced row and a priced row produce different records while
    both still carry their token counts.
    """
    sessions = _sessions(tmp_path, _transcript("s_free", prompt="x", cited=""),
                         _transcript("s_paid", prompt="x", cited=""))
    db = _workers_db(tmp_path, [_run(run_id="run_free", artifact_path=NOTE_A,
                                     session_ids=("s_free",)),
                                _run(run_id="run_paid", artifact_path=NOTE_B,
                                     session_ids=("s_paid",))])
    usage = _usage_db(tmp_path, [("s_free", 100, 40, 0.0), ("s_paid", 100, 40, 0.02)])

    records = {r["run_id"]: r for r in rp.extract_records(
        workers_db=db, sessions_dir=sessions, usage_db=usage)}

    assert records["run_free"]["tokens_in"] == 100
    assert records["run_free"]["cost_usd"] == 0.0
    assert records["run_free"]["priced_rows"] == 0
    assert records["run_paid"]["cost_usd"] == 0.02
    assert records["run_paid"]["priced_rows"] == 1


def test_both_meta_shapes_are_read(tmp_path):
    """`session_ids` (a list) and `session_id` (a string) both reach the transcript.

    youtube-digest writes the singular form; reading only the list form would
    silently lose every run of the one source kind this item starts with.
    """
    sessions = _sessions(tmp_path, _transcript("s2", prompt=f"open {NOTE_A}", cited=""))
    db = _workers_db(tmp_path, [_run(run_id="run_singular", artifact_path=NOTE_A,
                                     session_id="s2")])

    record = next(rp.extract_records(workers_db=db, sessions_dir=sessions,
                                     usage_db=_usage_db(tmp_path, [])))

    assert record["session_ids"] == ["s2"]
    assert record["parent_refs"] == ["vault:knowledge/foo.md"]


def test_window_reads_the_live_iso_timestamp_shape(tmp_path):
    """A `2026-12-06T00:00:00Z` row is inside the window, as every live row is.

    `completed_at` is written ISO-8601 with a `T`, while SQLite's `datetime('now')`
    renders with a space, and `T` is a higher byte than a space - so a window that
    compared the two as strings ranked every live row above *now* and returned
    nothing. A zero that looks like a clean measurement is the worst failure an
    instrument over the fleet can have, which is why the row is stored in the live
    shape here and the count asserted rather than the list merely iterated.
    """
    db = _workers_db(tmp_path, [
        _run(run_id="run_live_shape", artifact_path=NOTE_A, session_ids=("s1",),
             completed_at="2026-12-06T00:00:00Z"),
        _run(run_id="run_ancient", artifact_path=NOTE_A, session_ids=("s1",),
             completed_at="2025-01-01T00:00:00Z")])

    run_ids = [run["run_id"] for run in rp.iter_runs(db, days=30)]

    assert run_ids == ["run_live_shape"]


def test_every_record_names_the_tree_it_was_measured_in(tmp_path):
    """A record says which checkout its counts came from, `tree=live` or `tree=worktree`.

    A canary or worktree run resolves `DATA_ROOT` inside its own checkout, where
    `SESSIONS_DIR` is empty or partial - so its parent counts are a measurement of
    nothing. `paths.describe_tree()` exists precisely so "no parents cited" cannot be
    read as "no parents cited" when it means "wrong tree", and a fleet-level share
    assembled from rows of both kinds is not a share at all.
    """
    sessions = _sessions(tmp_path, _transcript("s1", prompt=f"see {NOTE_A}", cited="ok"))
    db = _workers_db(tmp_path, [_run(artifact_path=NOTE_A, session_ids=("s1",))])

    record = next(rp.extract_records(workers_db=db, sessions_dir=sessions,
                                     usage_db=_usage_db(tmp_path, [])))

    assert "tree=" in record["tree"]
    assert str(paths.DATA_ROOT) in record["tree"]
    assert record["tree"] == paths.describe_tree()


# --- clause 2: three artifact_path states, three published values ------------

def test_produced_ref_is_verbatim_from_artifact_path(tmp_path):
    """The published ref is the stored string, not a rewriting of it."""
    sessions = _sessions(tmp_path, _transcript("s1", prompt="x", cited=""))
    db = _workers_db(tmp_path, [_run(artifact_path=NOTE_B, session_ids=("s1",))])

    record = next(rp.extract_records(workers_db=db, sessions_dir=sessions,
                                     usage_db=_usage_db(tmp_path, [])))

    assert record["produced_ref"] == NOTE_B
    assert record["produced_ref_state"] == rp.STATE_NAMED


def test_three_artifact_path_states_publish_three_different_values():
    """Named, the literal `__none__`, and empty/absent are distinguishable outputs.

    322 of board-steward's 30-day runs write `__none__` to say "I produced
    nothing"; 4,022 autotriage and 959 automod-review rows leave the column empty,
    which is a different fact - the source never wrote the field. Collapsing them
    would make a declared-none run indistinguishable from an unstated one, and any
    later share would silently change meaning between sources.
    """
    named = rp.produced_ref("backlog#4967")
    declared = rp.produced_ref("__none__")
    empty = rp.produced_ref("")
    absent = rp.produced_ref(None)

    published = {named["produced_ref"], declared["produced_ref"], empty["produced_ref"]}
    assert len(published) == 3, published
    assert named["produced_ref"] == "backlog#4967"
    assert declared["produced_ref"] == rp.PRODUCED_NONE == "__none__"
    assert empty["produced_ref"] is None
    assert absent["produced_ref"] is None
    assert [named["produced_ref_state"], declared["produced_ref_state"],
            empty["produced_ref_state"], absent["produced_ref_state"]] == [
        rp.STATE_NAMED, rp.STATE_DECLARED_NONE, rp.STATE_UNSTATED, rp.STATE_UNSTATED]


# --- clause 3: a missing transcript is a measured silence, not a skip --------

def test_run_with_missing_transcript_still_yields_a_record(tmp_path):
    """automod-review (949 runs) and backlog-cluster (173) have no transcript.

    Their rows must still be published, with an empty parent list and an explicit
    marker, or the denominator of any share computed downstream is "the runs whose
    transcripts happen to exist" - a number that moves with retention, not with
    behaviour.
    """
    empty_sessions = _sessions(tmp_path)
    db = _workers_db(tmp_path, [_run(run_id="run_no_transcript", artifact_path="",
                                     session_ids=("gone",))])

    record = next(rp.extract_records(workers_db=db, sessions_dir=empty_sessions,
                                     usage_db=_usage_db(tmp_path, [])))

    assert record["run_id"] == "run_no_transcript"
    assert record["parent_refs"] == []
    assert record["parent_refs_state"] == rp.PARENTS_TRANSCRIPT_MISSING
    assert record[rp.PARENTS_UNSAID] == rp.UNSAID_TRANSCRIPT_MISSING


def test_unparseable_transcript_is_reported_apart_from_a_missing_one(tmp_path):
    """Two silences with different causes: nothing on disk, vs junk on disk."""
    sessions = _sessions(tmp_path)
    (sessions / "junk.json").write_text("{not json", encoding="utf-8")
    db = _workers_db(tmp_path, [_run(run_id="run_junk", artifact_path="",
                                     session_ids=("junk",))])

    record = next(rp.extract_records(workers_db=db, sessions_dir=sessions,
                                     usage_db=_usage_db(tmp_path, [])))

    assert record["parent_refs"] == []
    assert record["parent_refs_state"] == rp.PARENTS_TRANSCRIPT_UNREADABLE
    assert record[rp.PARENTS_UNSAID] == rp.UNSAID_TRANSCRIPT_UNREADABLE


def test_a_run_with_no_session_id_at_all_is_not_dropped(tmp_path):
    """No session key is its own shape of "parents unsaid", not an absent run."""
    db = _workers_db(tmp_path, [_run(run_id="run_no_session", artifact_path="")])

    records = list(rp.extract_records(workers_db=db, sessions_dir=_sessions(tmp_path),
                                      usage_db=_usage_db(tmp_path, [])))

    assert [r["run_id"] for r in records] == ["run_no_session"]
    assert records[0]["parent_refs"] == []
    assert records[0]["parent_refs_state"] == rp.PARENTS_TRANSCRIPT_MISSING


def test_batch_never_drops_the_run_without_a_transcript(tmp_path):
    """The published share's denominator is the production count, so rows are kept."""
    sessions = _sessions(tmp_path, _transcript("s1", prompt=f"see {NOTE_A}", cited="ok"))
    db = _workers_db(tmp_path, [
        _run(run_id="run_with", artifact_path=NOTE_A, session_ids=("s1",)),
        _run(run_id="run_without", artifact_path=NOTE_B, session_ids=("missing",))])

    records = list(rp.extract_records(workers_db=db, sessions_dir=sessions,
                                      usage_db=_usage_db(tmp_path, [])))

    assert [r["run_id"] for r in records] == ["run_with", "run_without"]


# --- clause 5: where it may be written, and what may never read it -----------

def test_provenance_dir_follows_the_data_root_and_never_the_code_tree(tmp_path, monkeypatch):
    """Clause 5's join is to `DATA_ROOT`, so the store cannot land inside a checkout.

    Pinned against a redirected root rather than against this process's own resolved
    path, because the resolved path is a different shape in every tree: rule 3 of
    `app/paths.py` gives a non-production checkout — this suite's, a round's worktree
    — a data root INSIDE itself (`.lloyd-data/`) on purpose, so "the resolved
    directory is not under the tree" is false here by construction and would only
    go green on a box that happened to export `LLOYD_DATA`. What is true in every
    tree, and is what clause 5 asks, is that the directory moves when the data root
    moves and never when the code tree moves: a fresh import with `LLOYD_DATA` at
    `tmp_path` — `__file__`, and so `LLOYD_HOME`, still the real checkout — puts it
    under `tmp_path` and not under the repo. A constant joined off `LLOYD_HOME`, or
    a bare literal under the tree, fails the last two assertions here.
    """
    assert paths.RUN_PROVENANCE_DIR == paths.PIPELINE_DIR / "run-provenance"
    assert paths.PIPELINE_DIR == paths.DATA_ROOT / "_pipeline"
    assert paths.RUN_PROVENANCE_DIR.is_relative_to(paths.DATA_ROOT)

    redirected = tmp_path / "data"
    monkeypatch.setenv("LLOYD_DATA", str(redirected))
    spec = importlib.util.spec_from_file_location("paths_redirected", REPO_ROOT / "app" / "paths.py")
    assert spec and spec.loader, "cannot re-import app/paths.py to redirect its root"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module.DATA_ROOT == redirected, "the root did not move, so nothing below can fail"
    assert module.RUN_PROVENANCE_DIR == redirected / "_pipeline" / "run-provenance"
    assert not module.RUN_PROVENANCE_DIR.is_relative_to(REPO_ROOT), (
        f"{module.RUN_PROVENANCE_DIR} is inside the code tree")
    # And the tree that will actually publish it: production's data root is outside
    # the checkout, so what production writes is outside the repo.
    assert not (paths.PRODUCTION_DATA_ROOT / "_pipeline" / "run-provenance"
                ).is_relative_to(paths.LIVE_CHECKOUT)


def test_published_records_land_under_the_provenance_dir(tmp_path):
    """The writer's own target: dated JSONL inside `RUN_PROVENANCE_DIR`, nothing in the repo."""
    target = tmp_path / "pipeline" / "run-provenance"
    records = [{"run_id": "r1", "gated_on": None}, {"run_id": "r2", "gated_on": None}]

    path = rp.write_jsonl(records, out_dir=target, source="youtube-digest",
                          as_at="20261207T120000Z")

    assert path.parent == target
    assert path.name == "20261207T120000Z.youtube-digest.provenance.jsonl"
    assert path.read_text(encoding="utf-8").strip().count("\n") == 1
    assert all(json.loads(line)["gated_on"] is None
               for line in path.read_text(encoding="utf-8").splitlines())
    assert not list(REPO_ROOT.rglob("*.provenance.jsonl"))


def test_every_published_row_says_nothing_acted_on_it(tmp_path):
    """`gated_on: null` on every row - the field a reader checks to confirm the record is inert."""
    sessions = _sessions(tmp_path, _transcript("s1", prompt="x", cited="y"))
    db = _workers_db(tmp_path, [_run(artifact_path=NOTE_A, session_ids=("s1",)),
                                _run(run_id="run_2", artifact_path="", session_ids=("gone",))])

    records = list(rp.extract_records(workers_db=db, sessions_dir=sessions,
                                      usage_db=_usage_db(tmp_path, [])))

    assert len(records) == 2
    assert all(record["gated_on"] is None for record in records)


def test_the_new_modules_open_nothing_read_write_and_never_touch_kg_sqlite():
    """No handle to the fact store anywhere, and every database line is read-only.

    Nothing but `app.kg_store` opens the fact store on this machine, and both stores
    this instrument reads belong to other subsystems: `workers.db` is the live job
    queue and `usage.db` is the accounting row behind the cost reports. An instrument
    that measures the fleet must not be able to write it. The detector module opens
    no database at all - it consumes JSONL - so the count is pinned per module rather
    than as a fleet total that a second read-only handle could hide inside.
    """
    from app import run_rediscovery as rr_module

    for module in (rp, rr_module):
        source = Path(module.__file__).read_text(encoding="utf-8")
        assert "kg.sqlite" not in source, module.__name__
        assert "kg_store" not in source, module.__name__
        handles = [line for line in source.splitlines() if "sqlite3.connect(" in line]
        assert all("mode=ro" in line and "uri=True" in line
                   for line in handles), (module.__name__, handles)

    def handle_count(module) -> int:
        source = Path(module.__file__).read_text(encoding="utf-8")
        return sum(1 for line in source.splitlines() if "sqlite3.connect(" in line)

    assert handle_count(rp) == 1, "one read-only helper, and no second connection route"
    assert handle_count(rr_module) == 0, "the detector reads JSONL and opens no store"


def test_no_engine_or_gate_module_imports_the_provenance_modules():
    """Zero behaviour change, checked structurally rather than asserted in prose.

    The instrument's source states that pathology detectors are diagnostic
    instruments and not optimisation objectives, and #588 was closed once a
    provenance lookup turned out to be worth less as a dispatch rule than as a
    measurement. If a gate, promotion, dispatch or memory-write path ever starts
    importing this, that import is the change being made and it belongs in its own
    round with its own evidence.
    """
    importer = re.compile(r"^\s*(?:from|import)\s+app\.run_(?:provenance|rediscovery)\b",
                          re.MULTILINE)
    allowed = {REPO_ROOT / "app" / "run_provenance.py", REPO_ROOT / "app" / "run_rediscovery.py"}
    offenders = []
    for root in ("app", "scripts", "agent_mcp", "web"):
        for path in (REPO_ROOT / root).rglob("*.py"):
            if path in allowed:
                continue
            if importer.search(path.read_text(encoding="utf-8", errors="replace")):
                offenders.append(str(path.relative_to(REPO_ROOT)))
    assert offenders == []
