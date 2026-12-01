"""Groundskeeper retention sweep (scripts/groundskeeper/retention-sweep.py).

Pins the retention contract: old task logs are deleted, stale sessions are
gzipped (round-trip-validated, original removed), and anything younger than
the thresholds is untouched in both dry-run and apply modes.

Pins the root those stores live under, too — which root a `--apply` reaches is a
retention contract like any other, because the wrong answer here is a real sweep
of the wrong tree (`#1415`); see the section at the bottom of this file.
"""
import gzip
import importlib.util
import inspect
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import types
from pathlib import Path

import pytest

import app.data_root as dr
import app.paths as paths
from app.autonomy import _parse_task_file
# #4463: the credential this sweep now recognises belongs to the aggregator, so the
# matcher's two facts — the header name and where the secret lives — are imported from
# that module here too, and `test_the_credential_is_resolved_by_the_aggregators_own_
# resolver` holds the sweep's copy against these same objects.
from agent_mcp.aggregator_auth import AUTH_HEADER as AGG_AUTH_HEADER
from agent_mcp.aggregator_auth import TOKEN_FILE_ENV as AGG_TOKEN_FILE_ENV
from agent_mcp.aggregator_auth import token_path as agg_token_path

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "groundskeeper" / "retention-sweep.py"


#: Module-level `Path` constants that are not delete targets, so they may stay where
#: the module resolved them, each with the reason:
#:
#:   DATA_ROOT  the root every other store is derived from, pinned against `app.paths`
#:              by name below; the sweep removes things inside it, never the root
#:   _TREE      the checkout the script itself lives in, used only to find `app/` on
#:              sys.path — it is never passed to a delete
#:   FACT_WRITE_GATE_PIN_CONFIG
#:              the checkout's own `config.yaml`, which store 30 only READS for the
#:              write_gate pin (#4206 clause 5); nothing opens it for writing, and the
#:              floor nodes pass a fixture config through `pin_config=` instead

#: Anything else UPPER_CASE-ish and a `Path` is assumed to be something a test could
#: delete from until it says otherwise here. (The name test is deliberately case-blind:
#: a `_FOO` private constant holding a path is just as deletable as a public one.)
NON_TARGET_PATHS = frozenset({"DATA_ROOT", "_TREE", "FACT_WRITE_GATE_PIN_CONFIG"})


def _unredirected_destructive_paths(mod, keep_under: Path,
                                    exempt=NON_TARGET_PATHS) -> list[str]:
    """Names of `mod`'s module-level path constants that do not live under `keep_under`.

    The rule is "every UPPER_CASE module constant that is a `Path`", not a list of name
    suffixes. A suffix rule (`_DIR`, then `_DIR` + `_DB`) is only as wide as the last
    name somebody thought of: `WORKERS_DB_FILE`, `QUEUE_DB` or `SPILL_ROOT` would each
    have reached a live store with this guard nodding, because a suffix records how a
    constant is *named*, not what it *points at*. A constant that genuinely is not a
    delete target has to be exempted by name, which turns each such gap into a decision
    somebody wrote down.

    One predicate, used by the fixture below to fail loudly and by
    `test_the_guard_names_any_unredirected_path_constant` to prove it names a file
    constant and a name that does not exist in the script yet. A second copy written
    inside the test would pass whatever the fixture did, which is the thing asserted.
    """
    return sorted(
        name for name, value in vars(mod).items()
        if isinstance(value, Path) and not name.startswith("__") and name not in exempt
        and not (value == keep_under or keep_under in value.parents)
    )


@pytest.fixture
def rs(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("retention_sweep", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # Redirect EVERY path this module can delete from. Patching only some of
    # them means a test that touches an unpatched root silently operates on real
    # data — sweep_autonomy_runs(apply=True) did exactly that and removed 844
    # live run records during development.
    for attr, sub, make_dir in (
        ("TASKS_DIR", "tasks", True),
        ("SESSIONS_DIR", "sessions", True),
        ("AUTONOMY_RUNS_DIR", "autonomy-runs", True),
        ("AUTONOMY_TASKS_DIR", "autonomy", True),
        ("CANDIDATES_DIR", "skill-candidates", True),
        ("TRANSCRIPT_SCRATCH_DIR", "transcript-scratch", True),
        # A database FILE, not a directory — and deliberately not created. The
        # absent-file path is both the state a fresh install, a sandbox and a
        # round's tree are in and the case clause 1 must not turn into a schema
        # repair; a `mkdir` here would hand every test a directory where a
        # database should be, which sqlite reports as "unable to open".
        ("WORKERS_DB", "workers.db", False),
        # The retired survey's queue pair (#1574): two FILES, both deliberately not
        # created. Their absence is the state a fresh tree is in and the state clause 3
        # must report as `0 deleted`; a fixture that mkdir'd or touched them would hand
        # every test in this file a candidate it did not ask for.
        ("GROUNDSKEEPER_QUEUE_FILE", "groundskeeper-queue.json", False),
        ("GROUNDSKEEPER_WRITES_FILE", "groundskeeper-writes.jsonl", False),
        # The automod stores (#1644). The worktree homes get created — an absent
        # `~/lloyd-work` is the state of a machine that has never run the loop, and
        # every test here is about what happens to directories that exist. The other
        # three are not created: a loop that has never written a ledger row must read
        # as "no round has settled", and the guard in
        # `test_a_round_dir_with_no_ledger_row_is_never_deleted_and_is_named` turns on
        # a MISSING row, which a fixture that pre-wrote one would erase.
        # `AUTOMOD_STATE_ROUNDS` is redirected although no rung writes there: the test
        # that holds it to surviving an `--apply` needs it somewhere a test can seed.
        ("AUTOMOD_WORK_ROOT", "lloyd-work", True),
        ("AUTOMOD_LEDGER", "automod-state/promotions.jsonl", False),
        ("AUTOMOD_CURRENT", "automod-state/current.json", False),
        ("AUTOMOD_STATE_ROUNDS", "automod-state/rounds", False),
        # The checkout the branch arm is allowed to delete refs from. Redirected to a
        # path with no git repository behind it, which is the safest default a fixture
        # can hold for a store this file exists to bound: a ref store it cannot
        # enumerate is a store it will not delete. Every node that wants refs builds
        # its own repo and names it here.
        ("AUTOMOD_REPO", "repo", False),
        # Store 14, the install-provenance journal (#2225). A FILE and deliberately not
        # created, for the same reason as the ledger above: an absent journal is the
        # state of a machine whose guard has never fired, and
        # `test_a_dry_run_reports_the_provenance_store_and_leaves_every_byte` needs the
        # parent directory absent-or-empty to prove the rung creates nothing. The
        # archive gzips land beside it, so redirecting this one path redirects the
        # whole store — there is no second root to list.
        ("PROVENANCE_JOURNAL", "supply-chain/provenance.jsonl", False),
        # Store 15, the spoken-turn latency rows (#2273). A FILE, not created: an
        # absent store is the state of a box that has not spoken yet, and the two
        # clauses this store is pinned by are that the sweep CREATES no file where none
        # existed (`test_the_turn_store_is_created_by_the_writer_never_by_the_sweep`)
        # and that it prunes the file the WRITER writes. The archives land beside it, so
        # this one path redirects the whole store — `turns_path()` is the writer's own
        # resolver, and `VOICE_TURNS_FILE` is built from it, so the two cannot name
        # different files.
        ("VOICE_TURNS_FILE", "voice/turns.jsonl", False),
        # Store 16, pytest's own basetemp roots (#2418). Created, because this is a
        # DIRECTORY store and an empty one is the state of a box whose suite has run
        # lately: the rung reads it as "the bound holds", which is what every
        # `_store_report` comparison below has to see to mean what it says. It is the one
        # path here that lives outside `DATA_ROOT` — `/tmp`, named by neither the resolved
        # data root nor `$HOME` — so nothing but this line would keep a test from
        # collecting the real 65 directories the box is holding tonight, including the
        # four that carry 98% of its inodes. A node that wants the ABSENT root passes
        # `root=` to the rung; a fixture that left this one unredirected would not be
        # testing an absent root, it would be emptying /tmp.
        ("PYTEST_TMP_ROOT", "pytest-of-testuser", True),
        # Store 17, the tool-quality measurement rows (#2472). The one store here that
        # this sweep only COUNTS, and deliberately NOT created: the directory is absent
        # on a box whose writer has never run, which is this box's real state today
        # (nothing schedules `app/tool_quality.py`), and the two facts this store is
        # pinned by are that an absent store reports `0 files` without raising and that
        # the sweep creates nothing where it only counts. A fixture that mkdir'd it
        # would hand every `_store_report` comparison below a seeded store and erase the
        # absent case entirely. One path redirects the whole store: the writer puts its
        # dated files in this directory and nowhere else.
        ("TOOL_QUALITY_DIR", "eval/tool-quality", False),
        # #2559's store, and the only one in this list whose *name* is not the name of
        # the directory it holds: the store is a set of siblings of the facts tree, so the
        # redirected root is `vault-derived` and every seeded quarantine dir is made by the
        # node that needs it. Created here because an absent root is a state every node has
        # to be able to distinguish from an empty one — the sweep's own `present` flag.
        ("FACTS_QUARANTINE_ROOT", "vault-derived", True),
        # #4592's snapshot store is the SAME directory as the entry above, so it redirects to
        # the same tmp subdir: the whole point of the arm is that it bounds the other tenant of
        # a root store 18 already walks, and the fixture's own guard at the bottom of this
        # fixture refuses to let a `*_ROOT` constant that deletes reach the real filesystem.
        # Unregistered, every node in this file would error rather than run.
        ("FACTS_SNAPSHOT_ROOT", "vault-derived", True),
        # Store 18, the injection-canary corpus (#2862). The one store in this file that
        # lives in the CHECKED-OUT TREE, so unlike every entry above it there IS a real
        # directory at `eval/measurements/injection-canary/` in the very repo these tests
        # run against — 112 rows / 433 KB as filed, growing ~30 rows every Monday. Left
        # alone, every `main()` report here would carry whatever the corpus holds that day
        # and the count guards would read a different number per machine. NOT created: an
        # absent store is the state the fixture wants, and it is also the `0 rows` case
        # clause 3 pins. The clause nodes write their own fixture into it.
        ("INJECTION_CANARY_DIR", "eval/measurements/injection-canary", False),
        # Store 19 (the 21st printed line), the ceiling's per-Bash-call sample rows
        # (#2924). A FILE, deliberately
        # NOT created: an absent store is the state of a box whose MCP service has never
        # finished a Bash call under this build, and two of the facts this store is pinned
        # by are that the sweep creates nothing where it prunes (#2354 — `_append_sample`
        # owns the mkdir) and that the absent case reports without raising. The one path
        # redirects the whole store; `_rewrite_live_ledger` writes its temp file beside it,
        # so the graft lands in tmp too.
        ("CEILING_SAMPLES_FILE", "ceiling/ceiling-samples.jsonl", False),
        # #3188's per-arm tool-call captures. The production root is
        # `<data root>/logs/services` — two segments — but the mkdir below has no
        # `parents=True`, so a two-segment name here would raise FileNotFoundError out of
        # the fixture and take every node in this file with it. The redirected root is
        # therefore the single segment `services`. It IS created, because the store is a
        # directory this sweep globs and may unlink from: the absent case is a real state
        # (a box that has never run the leg) and belongs to its own node, not to the
        # census every other node reads this fixture's empty directory into.
        ("CANARY_TOOLCALLS_DIR", "services", True),
        # Store 21 (#3209), the per-session Bash start directories. Created, because this
        # is a directory store whose census every `_store_report` comparison below reads:
        # an EMPTY root is the bounded state, and the absent-root case belongs to its own
        # node rather than to the census. It is a sibling of `SESSIONS_DIR` by
        # construction — the store's rule is a PAIR, transcript to directory — and both
        # redirects land under the same tmp root, so a node that seeds a transcript beside
        # a scratch dir is seeding the pair production has, and a node that seeds one
        # WITHOUT the other is seeding the orphan this store exists to reclaim.
        ("SESSION_CWD_DIR", "session-cwd", True),
        # Store 22 (#3379), the loop's scratch at the TOP LEVEL of the system temp dir.
        # Without this line the store's root is `tempfile.gettempdir()` — the real `/tmp` — so
        # one node reaching `main()` with `--apply` would collect the live tmpfs: the
        # supervisor's socket tree, the display locks, another uid's chrome profiles and every
        # pytest basetemp on the box. `_unredirected_destructive_paths` reddens on this
        # constant for exactly that reason.
        #
        # The SECOND deletable root here that does not live under `DATA_ROOT`; store 16's
        # `PYTEST_TMP_ROOT` is the other, and for the same reason — the tmpfs IS the store and
        # no data-root arithmetic moves it (`resolve_data_root` #1415 decides which tree an
        # `--apply` may reach and has nothing to say about `/tmp`). The constant is named
        # `*_ROOT` like store 16's, so it stays outside the `_DIR`/`_FILE` set in
        # `test_the_one_resolution_owns_every_directory_the_sweep_touches`; the suffix-free
        # guard is the one that must see it.
        #
        # Redirected to a CHILD of `tmp_path`, deliberately not to `tmp_path` itself even
        # though production has `pytest-of-<user>` as a DIRECT child of the temp dir: the other
        # stores' fixture roots are children of `tmp_path`, so making the scratch root that
        # directory would make each of them a candidate for this store and let an aged-mtime
        # node `rmtree` its neighbour's root mid-test. The nested-root hold against the real
        # topology is exercised by passing `root=` explicitly.
        ("TMP_SCRATCH_ROOT", "tmp-scratch", True),
        # Store 23 (#3499), the dated semantic-* recordings the weekly entity-resolution job
        # writes. Created, because this is a directory store the sweep globs and unlinks from:
        # an EMPTY root is the bounded state every `_store_report` comparison below reads, and
        # the absent-root case (`no memory-graph store yet`) belongs to its own node. Single
        # segment for the same reason as `CANARY_TOOLCALLS_DIR` two entries above — the mkdir
        # below has no `parents=True`, and the production path
        # (`<data root>/_pipeline/memory-graph`) is two segments deep.
        ("MEMORY_GRAPH_DIR", "memory-graph", True),
        # Store 26 (#3789), the guard-refusal journal. A FILE and deliberately NOT created,
        # for store 14's reason: an absent journal is the state of a box whose guards have
        # never refused, and one of the four facts this store is pinned by is that the sweep
        # prints `no journal yet` and creates nothing in that case. The month archives land
        # beside it — `_archive_append` and `_rewrite_live_ledger` both write into
        # `journal.parent` — so this one path redirects the whole store, siblings included.
        ("SAFETY_DENIALS_JOURNAL", "safety/denials.jsonl", False),
        # Store 27 (#3951), the knowledge store's index residue. The database is a FILE and
        # deliberately NOT created: an absent store is the state of a tree that has never
        # run the extractor, and the fact this file's shape guards depend on is that the arm
        # prints `no store yet` and opens nothing in that case — which is also what keeps the
        # thirty-odd `main()` runs below from reading the live 195,082-row store, the one
        # thing here a wrong redirect could not undo. The facts tree IS created: an empty tree
        # beside an absent database is the bounded state, and a node that wants residue seeds
        # both itself. Single segment each, because the mkdir below has no `parents=True`, and
        # `KG_FACTS_ROOT` is derived from `KG_DB_PATH` in the module while these two are
        # redirected independently — a node that cares about the join passes both explicitly.
        ("KG_DB_PATH", "kg.sqlite", False),
        ("KG_FACTS_ROOT", "facts", True),
        # Store 29 (#4205), the ceiling's unread per-call report files. Created, because this
        # is a directory store the sweep globs and unlinks from: an EMPTY root is the bounded
        # state every `_store_report` comparison below reads, and the absent case (`no ceiling
        # report dir yet`) belongs to its own node, which passes `root=` — the same shape
        # #3188's capture store and #3499's memory-graph store use. Single segment for their
        # reason too: the mkdir below has no `parents=True`, and the production path
        # (`<data root>/_pipeline/ceiling`) is two segments deep. It is NOT the same directory
        # as store 19's `CEILING_SAMPLES_FILE` above (that file sits one level UP, in
        # `_pipeline/`), so the two redirects are independent by construction.
        ("CEILING_REPORT_DIR", "ceiling-reports", True),
        # Store 30 (#4206), the fact write-gate's decision journal. A FILE and deliberately
        # NOT created, for store 14's and store 26's reason: an absent journal is the state of
        # a box whose gate has never been ASKED about a write, and one of the facts this store
        # is pinned by is that the sweep prints `no journal yet` and creates nothing in that
        # case — the writer's own `mkdir` owns the path (#2167). The month archives land
        # BESIDE it and `_rewrite_live_ledger` writes its `.fact-write-gate.jsonl.archiving`
        # temp file there too, so this one path redirects the whole store, siblings included.
        # Its parent is the `vault-derived` directory the `FACTS_QUARANTINE_ROOT` entry above
        # already creates, which is the production topology: the journal sits beside the facts
        # tree, both of them beside the store `app/paths.py` resolves.
        ("FACT_WRITE_GATE_JOURNAL", "vault-derived/fact-write-gate.jsonl", False),
        # Store 32 (#4427): the data root AS THAT STORE READS IT — the parent of `tmp/` and
        # of the three held names. Created, because the store's whole contract is about the
        # top-level names of a data root a node seeds; its `tmp/` child is deliberately NOT
        # created, since an absent `<DATA_ROOT>/tmp` is the state the box is in and the
        # store's absent-root clause is that the sweep never makes one.
        ("DATA_ROOT_TMP_PARENT", "data-root", True),
        # Store 33 (#4674): the data pipeline's Step 1 run logs, and the watermark whose
        # `data_pipeline.last_log` the store holds. The directory IS created, because this is a
        # directory store the arm globs and unlinks from and an EMPTY root is the bounded state
        # every `_store_report` comparison below reads; the absent case (`no run-logs/ store`)
        # belongs to its own node, which removes it first — store 29's, 31's and 32's shape. The
        # watermark is a FILE and deliberately NOT created: an absent pointer is the state of a
        # box whose pipeline has never written one, and the nodes that need a pointer seed the
        # JSON themselves, because a pre-seeded pointer would erase the very state the inert-
        # pointer clause is about. Both single segment: the mkdir below has no `parents=True`,
        # and production puts the directory two segments deep (`_pipeline/run-logs`) and the
        # pointer one (`_pipeline/autonomy-watermarks.json`).
        ("PIPELINE_RUN_LOGS_DIR", "run-logs", True),
        ("AUTONOMY_WATERMARKS_PATH", "autonomy-watermarks.json", False),
    ):
        if hasattr(mod, attr):
            monkeypatch.setattr(mod, attr, tmp_path / sub)
            if make_dir:
                (tmp_path / sub).mkdir(exist_ok=True)
    # The verdict ledger (#3632) is the one store path this module reaches WITHOUT owning the
    # constant — `skill_verdicts.store_path` resolves it — so the loop above cannot redirect
    # it and `$SKILL_VERDICTS_STORE` is the only handle. Pointed at a file that does not
    # exist: that is the state of a box whose nightly has never recorded a verdict, it holds
    # nothing, and every node below then prunes on the plain age rule unless it seeds rows of
    # its own (see `_cv_verdict`). Left unredirected, the LIVE ledger — 195 keys, 148 terminal
    # as measured on 2026-11-03 — would decide the candidate nodes below, and a nightly
    # append would change this file's results for somebody else's change.
    monkeypatch.setenv("SKILL_VERDICTS_STORE", str(tmp_path / "verdicts.jsonl"))
    # The redirected ref store gets `git init`'d, rather than left as a plain directory.
    # A store the rung cannot enumerate makes every node below print a SKIPPED line
    # whose message quotes the store path — and that path is a pytest tmp dir NAMED
    # AFTER THE TEST, so a node that selects its own report line by a substring of the
    # store name (`"spill" in ln`) would match three lines and fail on another store's
    # skip. An empty repository is the true default state of a machine with no rounds:
    # zero branches, no registrations, and nothing to reclaim.
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path / "repo")],
                   capture_output=True, text=True, check=True)
    # `--allow-empty`, and a commit that exists: an empty repository has no `main` at
    # all, so the branch arm's `git rev-list main` dies and the report line for that
    # store becomes a SKIPPED quoting the store path — and that path is a pytest tmp dir
    # NAMED AFTER THE TEST, so a node selecting its own line by a substring of the store
    # name (`"spill" in ln`) matched three lines and failed on another store's skip.
    subprocess.run(["git", "-C", str(tmp_path / "repo"),
                    "-c", "user.email=lloyd@example.invalid", "-c", "user.name=lloyd",
                    "commit", "-q", "--allow-empty", "-m", "empty root"],
                   capture_output=True, text=True, check=True)
    # Fail loudly if the module grows a new destructive root that this fixture
    # does not cover, rather than letting it reach the real filesystem.
    unredirected = _unredirected_destructive_paths(mod, tmp_path)
    assert not unredirected, (
        f"{unredirected} not redirected into tmp_path — add them to the fixture "
        f"before writing tests that touch them")
    # The patching above says only that each dir is patchable. Before the patch,
    # the module resolved a root for itself; every destructive test in this file
    # runs against the module that resolved it, so pin what it resolved: the
    # scratch root this process exported, identical to `app.paths`' answer for the
    # same tree, and not the machine's live root (#1415).
    assert mod.DATA_ROOT == paths.DATA_ROOT, (
        f"the sweep resolved {mod.DATA_ROOT}, app.paths resolved {paths.DATA_ROOT}")
    assert mod.DATA_ROOT != paths.PRODUCTION_DATA_ROOT
    # The two automod rungs ask a question the data root does not: is THIS TREE the
    # production checkout, since its refs are shared by every worktree cut off it? In
    # here the honest answer is no — the suite runs inside a linked worktree — and
    # `test_an_automod_rung_refuses_outside_the_production_checkout` is the node that
    # pins that refusal, with those two predicates left alone. This fixture answers
    # yes anyway, because otherwise a node about `sessions/*.json` ends on exit 2 for
    # a branch delete it never asked about. It is safe to answer that way only because
    # every automod path constant above is redirected: the tree these rungs reach has
    # no refs and no rounds in it.
    monkeypatch.setattr(dr, "live_checkout", lambda: mod._TREE)
    monkeypatch.setattr(dr, "tree_is_worktree", lambda tree: False)
    return mod


def _backdate(path: Path, days: float) -> None:
    ts = time.time() - days * 86400
    os.utime(path, (ts, ts))


def _write_session(dir: Path, name: str, last_active_days: float,
                   platform: str | None = None) -> Path:
    from datetime import datetime, timedelta
    ts = (datetime.now() - timedelta(days=last_active_days)).isoformat()
    doc = {
        "session_id": name,
        "last_active": ts,
        "messages": [{"role": "user", "content": "hi"}],
    }
    if platform:
        doc["platform"] = platform
    p = dir / f"{name}.json"
    p.write_text(json.dumps(doc, indent=2))
    return p


def _write_spill(dir: Path, session_id: str, *, newest_days: float,
                 oldest_extra_days: float = 0.0, size: int = 1000) -> Path:
    """Create `<session_id>.tool-results/` holding spilled results whose NEWEST file is
    `newest_days` old, plus (optionally) an older one `oldest_extra_days` old.

    Returns the directory. The caller backdates nothing afterwards: mtime is set on the
    files only, which is the state the rung ages on — and the reason an `oldest_extra_days`
    argument exists at all. Backdating the directory too would leave the rule under
    `dir.stat().st_mtime` un-falsified.
    """
    d = dir / f"{session_id}.tool-results"
    d.mkdir(parents=True, exist_ok=True)
    (d / "toolu_newest.txt").write_text("n" * size)
    _backdate(d / "toolu_newest.txt", newest_days)
    if oldest_extra_days:
        (d / "toolu_oldest.txt").write_text("o" * size)
        _backdate(d / "toolu_oldest.txt", oldest_extra_days)
    return d


def test_old_task_logs_deleted_recent_kept(rs):
    now = time.time()
    old = rs.TASKS_DIR / "bg-old.log"
    old.write_text("x" * 100)
    _backdate(old, 45)
    recent = rs.TASKS_DIR / "bg-recent.log"
    recent.write_text("y" * 100)

    n, freed = rs.sweep_task_logs(apply=False, now=now)
    assert (n, freed) == (1, 100)
    assert old.exists()  # dry run touches nothing

    n, _ = rs.sweep_task_logs(apply=True, now=now)
    assert n == 1
    assert not old.exists()
    assert recent.exists()


def test_stale_session_gzipped_and_roundtrips(rs):
    now = time.time()
    stale = _write_session(rs.SESSIONS_DIR, "stale", last_active_days=120)
    fresh = _write_session(rs.SESSIONS_DIR, "fresh", last_active_days=5)

    n, _ = rs.sweep_sessions(apply=False, now=now)
    assert n == 1
    assert stale.exists()  # dry run touches nothing

    n, _ = rs.sweep_sessions(apply=True, now=now)
    assert n == 1
    assert not stale.exists()
    assert fresh.exists() and not fresh.with_suffix(".json.gz").exists()
    with gzip.open(rs.SESSIONS_DIR / "stale.json.gz", "rt") as fh:
        assert json.load(fh)["session_id"] == "stale"


def test_session_age_prefers_last_active_over_mtime(rs):
    # Recently-rewritten file (fresh mtime) with an old last_active must
    # still count as stale — mtime lies after reprocessing.
    p = _write_session(rs.SESSIONS_DIR, "rewritten", last_active_days=200)
    assert rs._session_age_days(p, time.time()) > 190


def _run_record(runs: Path, run_id: str, now: float, days_ago: float) -> Path:
    """Write one run record dated `days_ago` before `now`, named and stamped from it.

    The name and the `completed_at` are both formatted from the same instant, so a reader
    checking the fixture can see the file agrees with its own frontmatter. The frontmatter
    carries the `+00:00` form the sweep parses, not a local wall-clock time: a naive stamp
    is read as UTC by `_run_record_age_seconds`, and a fixture written from local time
    would put the machine's offset into an age the node is about to assert on.
    """
    ts = now - days_ago * 86400
    p = runs / f"run_24_{time.strftime('%Y%m%d_%H%M%S', time.gmtime(ts))}.md"
    p.write_text(f"---\nrun_id: {run_id}\ncompleted_at: "
                 f"'{time.strftime('%Y-%m-%dT%H:%M:%S+00:00', time.gmtime(ts))}'\n"
                 f"status: success\n---\n\nbody\n")
    return p


def test_run_records_age_by_frontmatter_not_mtime(rs, tmp_path):
    """A bulk operation on 2026-08-22 reset every run record's mtime, which made
    this sweep silently inert — 0 of 3,350 files matched. Age must come from the
    record's own frontmatter.

    Both records are dated from the same `now` handed to the sweep, one at four times
    `RUN_RECORD_MAX_AGE_DAYS` and one at half of it, because a record that has to stay
    *inside* a 30-day window cannot be a calendar date. The literal this node carried for
    three weeks — `completed_at: '2026-09-03T12:00:00+00:00'` — was 12 days old when it
    was written and stopped being a fresh record at 2026-10-03T12:00Z, that date plus the
    window to the second; the sweep then found two candidates instead of one and the node
    went red on the calendar while the code it pins had not changed. A retention sweep's
    own test going red for that reason reads exactly like the inertness this node exists to
    catch, which is the opposite of what a regression test is for.
    """
    runs = tmp_path / "autonomy-runs" / "24"
    runs.mkdir(parents=True)
    monkey = rs.AUTONOMY_RUNS_DIR
    assert monkey  # fixture wired it

    now = time.time()
    horizon = rs.RUN_RECORD_MAX_AGE_DAYS
    old = _run_record(runs, "x", now, 4 * horizon)
    fresh = _run_record(runs, "y", now, horizon / 2)
    # Both look brand-new on disk, exactly like the post-bulk-operation state.
    for p in (old, fresh):
        os.utime(p, (now, now))

    count, _ = rs.sweep_autonomy_runs(apply=False, now=now)
    assert count == 1, (
        f"the {4 * horizon}-day record should be selected despite a fresh mtime")

    rs.sweep_autonomy_runs(apply=True, now=now)
    assert not old.exists()
    assert fresh.exists()


@pytest.mark.parametrize("shift_days", [0, 400, 4000])
def test_run_record_ages_track_the_clock_the_sweep_is_handed(rs, tmp_path,
                                                             shift_days):
    """#2122 clause 2: the pass above is not a date-dependent accident.

    `test_run_records_age_by_frontmatter_not_mtime` was green for three weeks and red on
    2026-10-03T12:00Z with its code untouched, because one of its records had to be inside
    `RUN_RECORD_MAX_AGE_DAYS` and was written as a calendar date instead. Here the same two
    records are built against three different clocks — today, 400 days on (past the date
    that killed the old fixture), and 4,000 days on — and the sweep is handed the clock its
    records were dated against each time, so a candidate count of 1 has to hold whatever
    day the suite runs. Reintroducing an absolute `completed_at` puts a fixed instant
    beside a moving `now`, and the 400- and 4,000-day parameters are what catch it.
    """
    runs = tmp_path / "autonomy-runs" / "24"
    runs.mkdir(parents=True)
    assert rs.AUTONOMY_RUNS_DIR  # fixture wired it

    horizon = rs.RUN_RECORD_MAX_AGE_DAYS
    now = time.time() + shift_days * 86400
    old = _run_record(runs, "x", now, 4 * horizon)
    fresh = _run_record(runs, "y", now, horizon / 2)
    for p in (old, fresh):
        os.utime(p, (now, now))

    count, _ = rs.sweep_autonomy_runs(apply=False, now=now)
    assert count == 1, (
        f"at {shift_days} days on, the {4 * horizon}-day record is the only candidate")


def test_legacy_epoch_named_records_are_swept(rs, tmp_path):
    """844 records from the pre-2026-03 scheduler were named <epoch_ms>.md and
    were permanently exempt: the glob only matched run_*.md."""
    runs = tmp_path / "autonomy-runs" / "37"
    runs.mkdir(parents=True)
    legacy = runs / "1774837994780.md"
    legacy.write_text("---\nrun_id: 1774837994780\n"
                      "started_at: '2026-03-30T01:40:05'\nstatus: success\n---\n\nx\n")
    keep = runs / "wiki-sweep-latest.json"
    keep.write_text("{}")
    now = time.time()
    os.utime(legacy, (now, now))

    count, _ = rs.sweep_autonomy_runs(apply=True, now=now)
    assert count == 1
    assert not legacy.exists()
    assert keep.exists(), "non-record files must be left alone"


def test_transcript_scratch_old_deleted_recent_kept(rs, capsys):
    """Backlog #566: the raw transcript scratch home is a bounded store. Measured on the
    live directory 2026-09-14: 5 files, 208,885 B, oldest mtime 2026-09-08 — nothing had
    ever been deleted, because nothing owned the directory. Deleting is licence the video
    note grants it (transcript_path + transcript_md5 ride along), not a guess.

    Every non-target here is backdated past the window, so each guard is falsifiable: an
    entry that is young can survive a sweep that has no guard at all, which is how a
    `recent.exists()` assertion starts checking nothing.

    Round SM_20260914_184202's review found the first draft still left one guard unfalsifiable,
    and it was right: `Path.unlink()` on a directory raises OSError, which the `except OSError`
    below catches and prints as a skip — so deleting `sweep_transcript_scratch`'s `is_file()`
    check changed neither the (1, 500) counts nor a `subdir.exists()`. Two things close that,
    both aimed at what a recursive or exception-fed implementation would actually do:
    a backdated file INSIDE the stray directory (a recursive sweep deletes it, and the byte
    count grows), and a check that the stray directory was never reported as a skip (a
    guard-less loop "survives" only by catching the EISDIR it caused, so it logs one)."""
    now = time.time()
    old = rs.TRANSCRIPT_SCRATCH_DIR / "T2v2pf_uypE.txt"
    old.write_text("t" * 500)
    _backdate(old, 45)
    recent = rs.TRANSCRIPT_SCRATCH_DIR / "1_8pzU44n-M.txt"
    recent.write_text("n" * 100)
    # A stray per-video subdir of the kind `/tmp/yt/0NvD6qNapiU/` was, aged past the window,
    # holding an aged file. Order matters: creating an entry inside a directory rewrites that
    # directory's mtime, so the inner file has to be written BEFORE the directory is backdated —
    # backdate first and the directory comes out young, which silently un-tests every guard
    # below (self-caught: the first draft did exactly that, and a mutation removing the sweep's
    # is_file() guard passed green).
    subdir = rs.TRANSCRIPT_SCRATCH_DIR / "0NvD6qNapiU"
    subdir.mkdir()
    # Out of reach of `iterdir()` — so it survives ONLY because the sweep does not walk. This is
    # the assertion that bites a recursive implementation; `subdir.exists()` alone could not,
    # because unlinking a directory raises and the sweep's OSError handler swallows it.
    stale_inside = subdir / "chunks.txt"
    stale_inside.write_text("c" * 700)
    _backdate(stale_inside, 45)
    _backdate(subdir, 45)
    outside = rs.TRANSCRIPT_SCRATCH_DIR.parent / "not-in-scratch.txt"
    outside.write_text("x")
    _backdate(outside, 45)
    link = rs.TRANSCRIPT_SCRATCH_DIR / "escape.txt"
    link.symlink_to(outside)

    n, freed = rs.sweep_transcript_scratch(apply=False, now=now)
    assert (n, freed) == (1, 500)
    assert old.exists(), "dry run must touch nothing"

    n, freed = rs.sweep_transcript_scratch(apply=True, now=now)
    # Exactly one file's worth of bytes: the dir, the symlink and the target outside it are
    # all past the window and none of them may count. This count is what pins the symlink
    # skip; the assertions below catch the variants that delete or follow anyway.
    assert (n, freed) == (1, 500)
    assert not old.exists()
    assert recent.exists(), "a transcript inside the window must survive"
    assert subdir.exists(), "a stray directory is not a transcript; leave it"
    assert stale_inside.exists(), "the sweep must not walk into a stray subdir and delete it"
    assert link.is_symlink(), "the sweep must skip a symlink, not unlink it"
    assert outside.exists(), "nothing outside the scratch dir may be unlinked through a link"

    # A second, independent net for the same defect, and the one that survives a change of
    # implementation: the only way the stray directory can reach the `except OSError` handler is
    # with the `is_file()` guard gone and `unlink()` raising EISDIR on it. An implementation that
    # counts only after a successful unlink keeps (1, 500) intact through that path — the counts
    # above then say nothing and this is what remains.
    # Verified to fire, 2026-09-14, because the first draft of this check passed green for the
    # wrong reason (see the backdating note above): with the guard removed the handler really does
    # print `! skip 0NvD6qNapiU: [Errno 21] Is a directory`, and the assertion below rejects it.
    # With the count assertions relaxed, that mutation fails on THIS assertion alone.
    logged = capsys.readouterr().err
    assert subdir.name not in logged, (
        f"sweep logged a skip for the stray directory — it is being rejected by an exception, "
        f"not by the is_file() guard:\n{logged}")


def test_transcript_scratch_missing_dir_is_zero(rs):
    """The scratch dir is created by an extraction session, not installed — first boot and
    every box that never extracted a video has no directory at all. That reports 0, it does
    not crash the sweep the rest of the stores depend on."""
    shutil.rmtree(rs.TRANSCRIPT_SCRATCH_DIR)
    assert rs.sweep_transcript_scratch(apply=True, now=time.time()) == (0, 0)


def test_dry_run_reports_the_transcript_store(rs, capsys, monkeypatch):
    """#566 clause 6's second half: the operator approves `--apply` from the dry run's printed
    line, so a store the sweep bounds but never prints is a store nobody can see being bounded.
    Run through `main()` with every deletable root redirected into tmp_path by the fixture, which
    is also what makes this safe to execute — the printed number has to come from the same call
    path an operator runs, not from a re-implementation of it."""
    stale = rs.TRANSCRIPT_SCRATCH_DIR / "cpqC9ib0-Kw.txt"
    stale.write_text("z" * 2048)
    _backdate(stale, 45)
    monkeypatch.setattr("sys.argv", ["retention-sweep.py"])

    assert rs.main() == 0
    lines = [ln for ln in capsys.readouterr().out.splitlines() if "transcript scratch" in ln]
    assert len(lines) == 1, f"expected exactly one transcript-scratch line, got {lines}"
    assert f">{rs.TRANSCRIPT_MAX_AGE_DAYS}d" in lines[0], lines[0]
    assert "1 deleted" in lines[0] and "2 KiB freed" in lines[0], \
        f"the dry run must report the store's count and bytes like the others: {lines[0]!r}"


# --------------------------------------------------------------------------------------
# The seventh rung: ~/lloyd/sessions/*.tool-results (backlog #1174).
#
# The store is the harness's spill sidecar: `app/harness/tool_result_spill.py` writes
# `<session_id>.tool-results/<tool_use_id>.{txt,json}` into the SAME directory rung 2
# bounds with `glob("*.json")`, so 130.1 MiB of the 544.3 MiB store (measured 2026-09-16)
# has been invisible to every age rule since the spill module landed. These cases run on
# tmp_path via the `rs` fixture, which already redirects SESSIONS_DIR — the rung deletes
# from that same root, so no new `*_DIR` had to be added to the fixture, and the fixture's
# loop at the top of this file would have failed for one that was not.
#
# Every non-target below is backdated PAST the window. That is deliberate and is the same
# discipline the transcript-scratch cases above follow: a younger control survives a rung
# that has no guard at all, so `survives.exists()` alone checks nothing.
# --------------------------------------------------------------------------------------


def test_spill_dir_older_than_the_window_is_deleted_and_younger_is_not(rs):
    """Clause 1: age is the NEWEST file inside the directory, against
    SPILL_MAX_AGE_DAYS = 30, and only --apply removes anything."""
    now = time.time()
    assert rs.SPILL_MAX_AGE_DAYS == 30

    # Over the window, every file in it: the delete case. 1000 + 512 B of it, so the
    # byte total is checkable rather than merely non-zero.
    gone = rs.SESSIONS_DIR / "over.tool-results"
    gone.mkdir()
    (gone / "toolu_a.txt").write_text("a" * 1000)
    (gone / "toolu_b.json").write_text("b" * 512)
    _backdate(gone / "toolu_a.txt", 45)
    _backdate(gone / "toolu_b.json", 40)

    # Under the window: must survive on its own merits, not on the guard's.
    keep_fresh = _write_spill(rs.SESSIONS_DIR, "under", newest_days=10, size=700)

    # The falsifier for "newest": a directory whose FIRST spill is over the window but
    # which a session has written into since. Aged on the oldest file, or on the
    # directory's own mtime (which is the age of the first file added to it), this one is
    # deleted — and it is the read-back target of a session that is still running.
    keep_mixed = _write_spill(rs.SESSIONS_DIR, "mixed", newest_days=5,
                              oldest_extra_days=90, size=800)

    n, freed = rs.sweep_session_spills(apply=False, now=now)
    assert (n, freed) == (1, 1512), \
        f"expected exactly the over-window dir and its exact bytes, got {(n, freed)}"
    assert gone.exists(), "dry run must touch nothing"

    n, freed = rs.sweep_session_spills(apply=True, now=now)
    assert (n, freed) == (1, 1512)
    assert not gone.exists(), "a dir whose newest spill is 45 d old must be reclaimed"
    assert keep_fresh.exists(), "a spill dir inside the window must survive"
    assert keep_mixed.exists(), (
        "a spill dir with a fresh file in it must survive even though it also holds a "
        "90-day-old spill — the rule is the NEWEST inner mtime")


def test_spill_dir_with_no_transcript_is_still_swept(rs):
    """Clause 2: the unjoinable id class. 372 of the 804 live spill dirs (61.4 MiB,
    measured 2026-09-16) name an id that has no `sessions/<id>.json` at all — task
    subagents, bench trials and the e2e harness spill under ids that never get a Lloyd
    transcript. Any rule of the form "the json is gone, so delete the siblings" cannot
    see them either, so the age rule must apply to them with nothing to join to.

    The three ids below are the live shapes, taken verbatim from the directory listing in
    the item: a task-subagent id, a bench trial id, an e2e id."""
    now = time.time()
    orphans = [
        _write_spill(rs.SESSIONS_DIR, "4743eb87c1f04de5a3f6be1e12c3f2a1", newest_days=31),
        _write_spill(rs.SESSIONS_DIR, "task:general-purpose:6ff2b13d", newest_days=40),
        _write_spill(rs.SESSIONS_DIR, "bench_baseline_1789237343_bench_006_06f26c32",
                     newest_days=60),
    ]
    for o in orphans:
        assert not (rs.SESSIONS_DIR / f"{o.name[:-len(rs.SPILL_DIR_SUFFIX)]}.json").exists(), \
            "the fixture must really be the unjoinable class, not a joinable one"
    # A sibling json belonging to some OTHER session proves the rung is not sweeping the
    # whole directory because it gave up on joining.
    other = _write_session(rs.SESSIONS_DIR, "some-session", last_active_days=1)

    n, freed = rs.sweep_session_spills(apply=False, now=now)
    assert n == 3, f"all three orphan classes must be candidates, got {n}"
    assert freed == 3 * 1000, f"one spill file's bytes per dir: {freed}"
    assert all(o.exists() for o in orphans), "dry run must touch nothing"

    n, freed = rs.sweep_session_spills(apply=True, now=now)
    assert (n, freed) == (3, 3000)
    for o in orphans:
        assert not o.exists(), f"{o.name} is over the window and joinable to nothing"
    assert other.exists(), "a transcript is not a spill dir; leave it alone"


def test_spill_dir_of_a_session_still_in_window_survives(rs):
    """Clause 3: the read-back guarantee. Spill exists precisely so the model can re-read
    a large tool result from disk with `Read` (`tool_result_spill.py:10-14`), so a
    directory that is over the sidecar window must NOT be taken while its own transcript
    is still inside that transcript's archive window. 30 < 90, so a long-running
    conversation reaches the spill window first and would otherwise lose the files its
    own prompt is pointing at."""
    now = time.time()
    # A conversation 60 d into its 90 d archive window, spill dir older than the 30 d sidecar
    # window: exactly the state a long-running chat reaches. This is the clause.
    spare = _write_spill(rs.SESSIONS_DIR, "conv", newest_days=45)
    _write_session(rs.SESSIONS_DIR, "conv", last_active_days=60)

    # Past its own archive line the same session gets no protection: the transcript is
    # about to leave the listings, so there is nothing left that can re-read the spill.
    archived = _write_spill(rs.SESSIONS_DIR, "oldconv", newest_days=45)
    _write_session(rs.SESSIONS_DIR, "oldconv", last_active_days=120)

    # And the window followed is the SESSION's own: a background run is archived at 30 d, so
    # a 40-day-old worker session is already past its line and its spill goes. Proves the
    # guard consults `_archive_age_for`, not a hard-coded 90.
    bg = _write_spill(rs.SESSIONS_DIR, "bgrun", newest_days=45)
    _write_session(rs.SESSIONS_DIR, "bgrun", last_active_days=40, platform="worker")

    n, freed = rs.sweep_session_spills(apply=False, now=now)
    assert n == 2, f"expected the archived conversation and the archived background run, got {n}"
    assert spare.exists() and archived.exists() and bg.exists()

    rs.sweep_session_spills(apply=True, now=now)
    assert spare.exists(), (
        "the read-back target of a session still inside its archive window must survive: "
        "the model's prompt points at this file by path")
    assert not archived.exists(), "a session past its archive line keeps no read-back right"
    assert not bg.exists(), (
        "a background run archived at 40 d follows its own 30 d window, not the 90 d "
        "conversation window")


def test_spill_dir_pattern_is_pinned_to_the_real_writer(tmp_path, monkeypatch):
    """Clause 4: the directory pattern must be pinned to `app.harness.tool_result_spill`,
    not to a string the sweep invented.

    This is the exact failure mode this script's own docstring records for run records —
    "a bulk operation on 2026-08-22 reset every run record's mtime, which made this sweep
    silently inert". A rung whose target drifts from the writer's reports `0 deleted` and
    reads as bounded. So the assertion is against the writer's own function, and on a
    module loaded with UNMODIFIED constants: patching SESSIONS_DIR into tmp_path and then
    reading the pattern off the patched module would compare the fixture against itself.

    No skip marker: a checkout that cannot import the writer has to fail here, because an
    unpinnable pattern is the regression under test, not a reason to pass.
    """
    import fnmatch
    import importlib.util

    unpatched = importlib.util.spec_from_file_location(
        "retention_sweep_unpatched", _SCRIPT)
    mod = importlib.util.module_from_spec(unpatched)
    unpatched.loader.exec_module(mod)  # module level only; nothing walks the filesystem

    from app.harness.tool_result_spill import _spill_dir

    sid = "20260917_040301_4743eb87"
    written = _spill_dir(sid)

    assert fnmatch.fnmatch(written.name, mod.SPILL_DIR_GLOB), (
        f"the writer puts spills at {written.name!r} but the sweep sweeps "
        f"{mod.SPILL_DIR_GLOB!r} — the rung is now silently inert")
    assert written.parent.name == mod.SESSIONS_DIR.name, (
        f"the writer spills into {written.parent} but the sweep walks "
        f"{mod.SESSIONS_DIR} — the rung is now silently inert")
    # The guard that spares an in-window session finds the transcript by stripping the
    # suffix off the directory name; if that no longer returns the session id, the guard
    # silently never matches and every live session's spill becomes a candidate.
    assert written.name[: -len(mod.SPILL_DIR_SUFFIX)] == sid, (
        "stripping SPILL_DIR_SUFFIX no longer recovers the session id, so the in-window "
        "guard cannot match anything")
    # And the boundary in the other direction: the change ledger's sidecar shares this
    # directory and shares the `<id>.<suffix>` shape, and must never match.
    assert not fnmatch.fnmatch(f"{sid}.changes", mod.SPILL_DIR_GLOB), \
        "the ledger's *.changes pre-images must not fall inside the spill glob"
    assert mod.SPILL_MAX_AGE_DAYS == 30


def test_empty_spill_dir_is_reclaimed_by_the_directorys_own_age(rs):
    """A spill dir with nothing in it has no inner mtime to age by, and holds nothing worth
    keeping; the directory is the only signal. Untested, this branch is where an
    '0 candidates' reading of a partly-drained store would hide."""
    now = time.time()
    empty = rs.SESSIONS_DIR / "emptied.tool-results"
    empty.mkdir()
    _backdate(empty, 45)
    young_empty = rs.SESSIONS_DIR / "just-spilled.tool-results"
    young_empty.mkdir()

    assert rs.sweep_session_spills(apply=True, now=now) == (1, 0)
    assert not empty.exists(), "an empty spill dir older than the window is dead weight"
    assert young_empty.exists()


def test_spill_store_is_reported_and_apply_removes_what_dry_run_counted(
        rs, capsys, monkeypatch):
    """Clause 5: `--apply` and dry-run print the same line with the same numbers, and the
    dry run removes nothing — so a reported `0 deleted` can only mean "nothing over
    window", never "no rule", which is how the old `run_*.md` glob sat inert over 3,350
    records. Run through `main()`, because the operator approves `--apply` from the line
    this call path prints, not from a re-implementation of it.

    The `.changes` sibling is in here too: same parent, same `<id>.<suffix>` shape, and
    owned by the change ledger's own `prune()` — a sweep that reached it would delete the
    pre-images the ledger exists to protect."""
    stale = _write_spill(rs.SESSIONS_DIR, "task:general-purpose:6ff2b13d", newest_days=45,
                         size=2048)
    fresh = _write_spill(rs.SESSIONS_DIR, "still-running", newest_days=2, size=4096)
    changes = rs.SESSIONS_DIR / "some-session.changes"
    changes.mkdir()
    (changes / "turn-1").write_text("pre-image" * 200)
    _backdate(changes / "turn-1", 45)
    _backdate(changes, 45)

    def spill_line() -> str:
        lines = [ln for ln in capsys.readouterr().out.splitlines() if "spill" in ln]
        assert len(lines) == 1, f"expected exactly one spill line, got {lines}"
        return lines[0]

    monkeypatch.setattr("sys.argv", ["retention-sweep.py"])
    assert rs.main() == 0
    dry = spill_line()
    assert f">{rs.SPILL_MAX_AGE_DAYS}d" in dry, dry
    assert "1 deleted" in dry and "2 KiB freed" in dry, \
        f"the dry run must report the store's count and bytes like the other six: {dry!r}"
    assert stale.exists(), "dry run must remove nothing"

    monkeypatch.setattr("sys.argv", ["retention-sweep.py", "--apply"])
    assert rs.main() == 0
    applied = spill_line()
    assert "1 deleted" in applied and "2 KiB freed" in applied, \
        f"--apply must report the same counts the dry run promised: {applied!r}"
    assert not stale.exists()
    assert fresh.exists()
    assert changes.exists() and (changes / "turn-1").exists(), \
        "the change ledger's pre-images are its own to prune; the sweep must not reach them"

    # And the line goes to 0 on a drained store — the number an operator sees on the run
    # after this one, which is the difference between an inert rule and a finished one.
    monkeypatch.setattr("sys.argv", ["retention-sweep.py"])
    assert rs.main() == 0
    assert "0 deleted" in spill_line(), "a drained store must report 0, and mean it"


# --------------------------------------------------------------------------------------
# Which root the sweep resolves (backlog #1415)
#
# Every test above reaches the stores through the `rs` fixture, which patches the
# directories into `tmp_path`. That is the right shape for testing what gets
# deleted and the wrong shape for testing WHERE: the fixture supplies the paths, so
# it cannot observe the resolution that produced them — and the resolution is the
# thing that was wrong.
#
# The script used to resolve the root itself as `${LLOYD_DATA:-~/lloyd-data}`: rule
# 2 of `app.paths`' three rules with neither the marker check nor rule 3.
# `LLOYD_DATA` is exported by the gate, the canary and the test suite, and by
# nothing in production (nothing should export it, and nothing does), so an unset
# variable is the normal condition of every shell — including a sandbox's and a
# round worktree's — and the answer from ANY tree was `<account home>/lloyd-data`:
# the marked live root, 56,272 files on 2026-09-23, which is precisely what
# `sweep_sessions` and `sweep_session_spills` unlink. Nothing downstream would have
# caught it either: the harness's delete guard parses Bash command strings and
# never sees a Python `unlink`, and `vaultwatch`'s tripwire needs 10 % AND 200 files
# gone inside 900 s — roughly 5,600 removals from a root that size.
#
# The fix is that the script imports the rules instead of restating them, so these
# cases load the module fresh with the resolution's inputs under control: the
# environment variable, the tree the script lives in, and whether the account's
# production root carries its marker.
# --------------------------------------------------------------------------------------

#: The checkout the script resolves itself in — `parents[2]` of
#: `scripts/groundskeeper/retention-sweep.py`, the same arithmetic the script uses.
_SWEEP_TREE = _SCRIPT.resolve().parents[2]


def _load(monkeypatch, *, lloyd_data=None, production_root=None, marker=False):
    """Import the script fresh, with the inputs the resolution reads controlled.

    `lloyd_data` is the value for `LLOYD_DATA`; leaving it None takes the variable
    away, which is the state of every production shell and the state the three
    rules turn on. `production_root` makes the tree the script lives in be the
    production checkout for the duration of the load, with its
    `<account home>/lloyd-data` standing at that path — nothing else on this machine
    can be the production checkout, and what is on trial is the rule, not this box.
    Two inputs say "production" and both are pinned, because both are inputs on
    purpose: the tree matching the live checkout, AND that tree not being a linked
    worktree — which is what keeps a worktree cut off the live path on its own data.
    This suite runs inside exactly such a worktree, so leaving the second one real
    would answer rule 3 no matter what the first said. `marker` says whether that
    root carries `.lloyd-data-root`.
    """
    if lloyd_data is None:
        monkeypatch.delenv("LLOYD_DATA", raising=False)
    else:
        monkeypatch.setenv("LLOYD_DATA", str(lloyd_data))
    if production_root is not None:
        prod = Path(production_root)
        if marker:
            (prod / dr.DATA_ROOT_MARKER).write_text("{}")
        monkeypatch.setattr(dr, "live_checkout", lambda: _SWEEP_TREE)
        monkeypatch.setattr(dr, "tree_is_worktree", lambda tree: False)
        monkeypatch.setattr(dr, "production_data_root", lambda: prod)
    spec = importlib.util.spec_from_file_location("retention_sweep_fresh", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_env_unset_in_a_non_production_tree_resolves_inside_that_tree(monkeypatch):
    """Clause 1: with the variable absent and a tree that is not the production
    checkout, the root is `<tree>/.lloyd-data` — the sandbox or the round sweeps its
    own data — and never `<account home>/lloyd-data`.

    The tree here is a real checkout on disk, because the script is loaded from its
    own path rather than from a fixture: which tree a script lives in is a fact about
    it, and a test that passes a fake tree would pin the resolver, not the script.
    """
    assert (_SWEEP_TREE != dr.live_checkout().resolve()
            or dr.tree_is_worktree(_SWEEP_TREE)), (
        "this suite is running from the production checkout, where rule 2 is the"
        " right answer and clause 1 has nothing to falsify here")
    root_in_tree = _SWEEP_TREE / ".lloyd-data"
    existed_before = root_in_tree.exists()

    mod = _load(monkeypatch)

    assert mod.DATA_ROOT == root_in_tree
    assert mod.DATA_ROOT.is_relative_to(_SWEEP_TREE)
    assert not mod.DATA_ROOT.is_relative_to(dr.PRODUCTION_DATA_ROOT)
    # The store this script unlinks, checked on its own: a root that is right while
    # the dirs are derived from somewhere else is the bug all over again.
    assert mod.SESSIONS_DIR == root_in_tree / "sessions"
    # Importing must leave the filesystem as it found it. `app.paths` does create
    # `SESSIONS_DIR` at import; this module must not, or a mere import outside the
    # venv starts a second data tree.
    assert root_in_tree.exists() is existed_before, (
        "importing the sweep created the root it resolved")


def test_the_production_checkout_still_resolves_to_the_account_root(tmp_path, monkeypatch):
    """Clause 2: with the variable absent and the production tree whose root carries
    its marker, the same resolution returns `<account home>/lloyd-data`.

    This is the weekly run's exact state: autonomy task #79's skill is
    `~/lloyd/.venvs/lloyd/bin/python ~/lloyd/scripts/groundskeeper/retention-sweep.py
    --apply` — the production checkout, nothing exported, so rule 2. A red here
    would not mean the sweep had been made safe; it would mean the sweep had become
    a no-op reporting `0 deleted` against an empty `.lloyd-data/` while the live
    stores keep growing.
    """
    prod = tmp_path / "home" / "lloyd-data"
    prod.mkdir(parents=True)
    # What the stand-in stands in for: the second rule's answer is the passwd
    # home's `lloyd-data`, which is what `production_data_root()` is.
    assert dr.PRODUCTION_DATA_ROOT == dr.ACCOUNT_HOME / "lloyd-data"

    mod = _load(monkeypatch, production_root=prod, marker=True)

    assert mod.DATA_ROOT == prod
    assert mod.SESSIONS_DIR == prod / "sessions"
    assert mod.TASKS_DIR == prod / "_pipeline" / "tasks"
    assert mod.AUTONOMY_RUNS_DIR == prod / "autonomy-runs"
    assert mod.TRANSCRIPT_SCRATCH_DIR == prod / "_pipeline" / "tmp"


def test_production_root_without_the_marker_refuses_before_any_delete(tmp_path, monkeypatch,
                                                                     capsys):
    """Clause 3: a production checkout whose root has lost `.lloyd-data-root` is
    refused, with a non-zero exit, before a single store is opened.

    Two wrong answers are on either side of this one. Falling back to the tree
    starts the second copy of everything inside the code checkout that the whole
    data move exists to prevent; falling back to an empty `.lloyd-data` and reporting
    `0 deleted` is worse than refusing, because it looks like a clean sweep. The
    refusal has to be the resolution's own — if a later change caught
    `DataRootMissing` and carried on, `pytest.raises` here is what fails.
    """
    prod = tmp_path / "home" / "lloyd-data"
    (prod / "sessions").mkdir(parents=True)
    stale = prod / "sessions" / "20260101_000000_oldsession.json"
    stale.write_text(json.dumps({"session_id": "oldsession",
                                 "last_active": "2026-01-01T00:00:00"}))
    _backdate(stale, 400)          # far past the 90 d archive window

    with pytest.raises(SystemExit) as excinfo:
        _load(monkeypatch, production_root=prod)      # marker absent
    assert excinfo.value.code == 2, "refusal must be a non-zero exit, not a traceback"

    err = capsys.readouterr().err
    assert "REFUSING" in err, f"the sweep must say it refused: {err!r}"
    assert dr.DATA_ROOT_MARKER in err, f"and name what is missing: {err!r}"
    assert stale.exists(), "the refusal precedes any store being opened"


def test_the_resolved_root_is_printed_in_both_modes(rs, capsys, monkeypatch):
    """Clause 4: the dry run and `--apply` both print the root their numbers
    describe.

    The operator approves `--apply` from the dry run's eight counts, and every one
    of them is a count of whatever root this run resolved — a value that depends on
    the caller's tree, its environment and its `$HOME`, and appeared nowhere in the
    report until #1415. Through `main()`, like the two reporting tests above: the
    line has to come out of the path an operator runs, not a re-implementation of it.
    """
    def root_line() -> str:
        lines = [ln for ln in capsys.readouterr().out.splitlines() if "data root" in ln]
        assert len(lines) == 1, f"expected exactly one data-root line, got {lines}"
        return lines[0]

    monkeypatch.setattr("sys.argv", ["retention-sweep.py"])
    assert rs.main() == 0
    dry = root_line()
    assert str(rs.DATA_ROOT) in dry, f"a dry run must name the root it counted: {dry!r}"

    monkeypatch.setattr("sys.argv", ["retention-sweep.py", "--apply"])
    assert rs.main() == 0
    applied = root_line()
    assert str(rs.DATA_ROOT) in applied, f"--apply must name the root it deleted from: {applied!r}"
    assert applied == dry, "both modes must label their numbers with the same root"


def test_a_bare_interpreter_reports_the_root_it_resolved(tmp_path):
    """The same claim across the boundary that matters: cron and autonomy task #79
    run this file as a program, so the printed root and the exit status are the ones
    a shell sees — and with `python3`, not the project venv, which is the whole
    reason `app/data_root.py` has to be stdlib-only.

    Run from this checkout, which is not the production one, with `LLOYD_DATA`
    removed from the child's environment: the answer must be `<tree>/.lloyd-data`.
    A dry run writes nothing, and `LLOYD_VAULT_ROOT` keeps the one vault-touching
    rung pointed at a directory that does not exist.
    """
    python = shutil.which("python3")
    assert python, "the stdlib-only claim is a claim about a bare interpreter"
    env = {k: v for k, v in os.environ.items() if k != "LLOYD_DATA"}
    env["LLOYD_VAULT_ROOT"] = str(tmp_path / "no-vault-here")

    proc = subprocess.run([python, str(_SCRIPT)], env=env, cwd=str(_SWEEP_TREE),
                          capture_output=True, text=True, timeout=180)

    assert proc.returncode == 0, f"bare python3 could not run the sweep: {proc.stderr}"
    assert "DRY RUN" in proc.stdout, proc.stdout
    assert f"data root: {_SWEEP_TREE / '.lloyd-data'}" in proc.stdout, \
        f"the invocation resolved a different root than rule 3 gives it:\n{proc.stdout}"
    assert str(dr.PRODUCTION_DATA_ROOT) not in proc.stdout, \
        "a non-production invocation named the live root as its target"


def test_the_one_resolution_owns_every_directory_the_sweep_touches(tmp_path, monkeypatch):
    """Clause 5: `LLOYD_DATA` at a scratch root puts `DATA_ROOT` and every
    module-level `*_DIR` or `*_FILE` beneath it.

    The `rs` fixture patches each dir and then fails on an unpatched one, which
    catches a new root escaping the fixture but cannot catch the eight drifting apart,
    because the fixture is what places them. This loads the module with nothing
    patched and reads where its own arithmetic put them — the only way a
    `SOMETHING_DIR = Path.home() / ...` added beside the others becomes a test
    failure rather than a live-data incident. `AUTONOMY_TASKS_DIR` is in the set on
    purpose: it is the one store outside the data root (the vault's task files), and
    it lands under the scratch root here only because the test sends
    `LLOYD_VAULT_ROOT` there, which is the knob that keeps a round's `--apply` out of
    the live activity logs.
    """
    root = tmp_path / "scratch-root"
    monkeypatch.setenv("LLOYD_VAULT_ROOT", str(root / "vault"))

    mod = _load(monkeypatch, lloyd_data=root)

    assert mod.DATA_ROOT == root
    swept = {name: value for name, value in vars(mod).items()
             if (name.endswith("_DIR") or name.endswith("_FILE"))
             and isinstance(value, Path)}
    assert set(swept) == {"AUTONOMY_RUNS_DIR", "AUTONOMY_TASKS_DIR", "CANDIDATES_DIR",
                          "SESSIONS_DIR", "TASKS_DIR", "TRANSCRIPT_SCRATCH_DIR",
                          "GROUNDSKEEPER_QUEUE_FILE", "GROUNDSKEEPER_WRITES_FILE",
                          "VOICE_TURNS_FILE",
                          # #2472's store joins the set even though this sweep never writes
                          # there: the hazard this guard exists for is a store whose path the
                          # sweep resolved WRONG and then walked or deleted outside every
                          # root, and a read-only store resolves through the same DATA_ROOT as
                          # a writable one. Exempting it because it is reported-only would
                          # leave the one class of bug this node catches uncaught for the one
                          # store that is new.
                          # #2862's store joins the set for the same reason #2472's did: the
                          # hazard this guard exists for is a store whose path the sweep
                          # resolved WRONG, and a reported-only store resolves through a
                          # root like any writable one. Its root is the CHECKED-OUT TREE
                          # rather than the data root, which is what the assertion below
                          # pins rather than `is_relative_to(root)`.
                          "TOOL_QUALITY_DIR", "INJECTION_CANARY_DIR",
                          # #2924's sample store joins through the same DATA_ROOT as every
                          # writable store here, and unlike #2472's and #2862's it IS
                          # writable: this rung rewrites a file the MCP service appends to
                          # under no lock, so a wrongly-resolved path here deletes rows of
                          # the live distribution rather than counting the wrong directory.
                          # A `_FILE` and not a `_DIR` because the writer's resolver names
                          # the one file it appends to, exactly like store 15's turns file.
                          "CEILING_SAMPLES_FILE",
                          # #3188's capture store is a writable DATA_ROOT directory this
                          # sweep DELETES files from, which is the exact shape this guard
                          # exists for: a `CANARY_TOOLCALLS_DIR = Path.home() / ...` added
                          # beside the others would have an `--apply` unlinking captures
                          # from outside every root this file holds it to.
                          "CANARY_TOOLCALLS_DIR",
                          # #3209's scratch store is a writable DATA_ROOT directory this
                          # sweep DELETES ENTIRE SUBTREES from, which makes it the worst
                          # shape in the set: a root resolved away from the data root would
                          # not merely count the wrong directory, an `--apply` would `rmtree`
                          # a sibling of `sessions/` full of live sessions' scratch. Its path
                          # also reaches the data root through a SECOND module's arithmetic —
                          # `app.session_cwd.SCRATCH_ROOT` is `app.paths.SESSIONS_DIR.parent /
                          # "session-cwd"`, imported rather than restated — which is exactly
                          # the drift this set exists to catch, since the two modules can
                          # disagree without either line looking wrong.
                          "SESSION_CWD_DIR",
                          # #3499's memory-graph store joins for CANARY_TOOLCALLS_DIR's reason
                          # two entries above: it is a writable DATA_ROOT directory this sweep
                          # UNLINKS files from, so a `MEMORY_GRAPH_DIR = Path.home() / ...`
                          # spelled beside the others would have an `--apply` deleting the
                          # weekly resolution job's recordings from outside every root this
                          # file holds it to. The hazard is a wrongly-resolved PATH, not a
                          # wrongly-chosen pattern, so the five held names do not exempt it.
                          "MEMORY_GRAPH_DIR",
                          # #4205's ceiling report store joins for MEMORY_GRAPH_DIR's reason
                          # above it, and with one extra stake: this rung unlinks files from a
                          # directory the MCP service mkdir's and writes into, so a
                          # `CEILING_REPORT_DIR = Path.home() / ...` spelled beside the others
                          # would have an `--apply` deleting the live per-call reports from
                          # outside every root this file holds it to — and the store's own
                          # rationale is that those files are unread, which is exactly what a
                          # wrongly-resolved root would make silently untrue.
                          "CEILING_REPORT_DIR",
                          # #4674's run-log store joins for MEMORY_GRAPH_DIR's reason six
                          # entries above: a writable DATA_ROOT directory this sweep UNLINKS
                          # files from, so a
                          # `PIPELINE_RUN_LOGS_DIR = Path.home() / ...` spelled beside the
                          # others would have an `--apply` deleting the data pipeline's Step 1
                          # logs from outside every root this file holds it to — and the one
                          # file the watermark still cites would be among them, which is the
                          # exact loss this store's pointer hold exists to prevent. It resolves
                          # to `_pipeline/run-logs/`, two segments deep, so a `DATA_ROOT`
                          # resolved at the wrong level would still leave the directory
                          # reachable under the OLD name and the sweep would report a store
                          # that is not the one the skill writes to.
                          "PIPELINE_RUN_LOGS_DIR"}, \
        f"the sweep gained or lost a store dir; update this set deliberately: {sorted(swept)}"
    for name, value in sorted(swept.items()):
        if name == "INJECTION_CANARY_DIR":
            # The one store here that is NOT under the data root, and it must stay that way
            # (#2862): the corpus is git-tracked, so anchoring it to `$LLOYD_DATA` would
            # report `0 rows` over a directory that is still growing, in the one direction
            # of drift that reads as a clean result.
            assert value == _SWEEP_TREE / "eval" / "measurements" / "injection-canary", (
                f"{name} = {value} moved off the tree it is tracked in")
            continue
        assert value.is_relative_to(root), f"{name} = {value} is outside the root {root}"
    assert swept["AUTONOMY_TASKS_DIR"] == root / "vault" / "autonomy"
    # The two files, not just the directories: the pair is deleted by name, so a
    # `GROUNDSKEEPER_QUEUE_FILE = Path.home() / ...` beside the others would put a
    # `--apply` outside every root this file otherwise holds it to.
    assert swept["GROUNDSKEEPER_QUEUE_FILE"] == root / "_pipeline" / "groundskeeper-queue.json"
    assert swept["GROUNDSKEEPER_WRITES_FILE"] == root / "_pipeline" / "groundskeeper-writes.jsonl"
    # The reported-only store is checked to its full join, not just to the root: `0 files`
    # from an empty directory and `0 files` from a directory nobody writes are the same
    # string, and only the join says which store the line is about (#2472).
    assert swept["TOOL_QUALITY_DIR"] == root / "eval" / "tool-quality"


def test_the_vault_rung_reads_the_override_the_guardian_already_reads(tmp_path, monkeypatch):
    """The sweep's one write outside the data root used to be
    `Path.home() / "obsidian" / "autonomy"` with no knob at all. Under a gate's HOME
    that is the round's `~/obsidian`, which `scripts/automod/worktree.py`
    `ensure_round_home` links into the live vault — `HOME_LINK_SKIP` covers `lloyd`
    and `lloyd-data`, not `obsidian` — and the same file says the symlink exists to
    survive `rmtree`, which does nothing about `write_text`. So `--apply` in a round
    pruned the LIVE activity logs. The override is not a new invention: it is
    `LLOYD_VAULT_ROOT`, the name `vaultwatch.py:46` and `scripts/backup/
    backup-vault.sh:28` already read. With it unset the default must still equal
    `app.paths.VAULT_ROOT`, or the sweep would bound a different vault than the
    system writes to.
    """
    monkeypatch.delenv("LLOYD_VAULT_ROOT", raising=False)
    assert dr.vault_root() == paths.VAULT_ROOT
    mod = _load(monkeypatch, lloyd_data=tmp_path / "root")
    assert mod.AUTONOMY_TASKS_DIR == paths.VAULT_ROOT / "autonomy"

    copy = tmp_path / "vault-copy"
    monkeypatch.setenv("LLOYD_VAULT_ROOT", str(copy))
    assert dr.vault_root() == copy
    redirected = _load(monkeypatch, lloyd_data=tmp_path / "root")
    assert redirected.AUTONOMY_TASKS_DIR == copy / "autonomy"


def test_the_sweep_imports_the_resolver_instead_of_restating_it(monkeypatch):
    """The shape of #1415 was never a wrong constant; it was a second
    implementation of the rules, one copy per stdlib job. Pinning the outcome
    without pinning the sharing would let the next change fix this script and leave
    `agent-services/guardian/{policy,datawatch}.py`, `idle-worker.py`,
    `livekit_worker.py` and the two backup scripts holding their own copies — the
    list `architecture/data-home.md` still names as unresolved.

    The three names the script imports must be the same objects `app.data_root`
    exports, `app.paths` must export them too, and the old formula must not come
    back as a string in the file.
    """
    mod = _load(monkeypatch, lloyd_data=Path("/tmp/whatever-root"))

    assert mod.resolve_data_root_for_tree is dr.resolve_data_root_for_tree
    assert mod.DataRootMissing is dr.DataRootMissing
    assert mod.vault_root is dr.vault_root
    # One implementation behind both spellings is the half that makes a fix here a
    # fix for the system, rather than for one script.
    assert paths.resolve_data_root is dr.resolve_data_root
    assert paths.data_root_for_tree is dr.data_root_for_tree
    assert paths.production_data_root is dr.production_data_root
    assert paths.DataRootMissing is dr.DataRootMissing
    assert paths.DATA_ROOT_MARKER == dr.DATA_ROOT_MARKER

    src = _SCRIPT.read_text(encoding="utf-8")
    assert 'Path.home() / "lloyd-data"' not in src, (
        "the second implementation of rule 2 is back in the script that deletes")


# ---------------------------------------------------------------------------
# The eighth rung: workers.db table `runs` (backlog #1018).
#
# The queue appended a row per run and nothing in this repository ever deleted
# one — `DELETE FROM runs` appears in no commit in its history, so the store the
# architecture doc called unbounded stayed unbounded. These tests seed a real
# sqlite database holding the queue's real schema and drive both the rung and the
# CLI that reports it, because every prior claim about this store was made from
# the other side: from the doc, or from a dry-run line that printed nothing.
# ---------------------------------------------------------------------------

#: (run_id, age in days). 31 is one day past the horizon, 29 is one day inside it;
#: the pair is the boundary, and a rule that got the comparison backwards would
#: keep the first and delete the second.
_RUNS_ROWS = (("run-past", 31.0), ("run-inside", 29.0), ("run-today", 0.0))


def _seed_runs_db(path: Path, rows=_RUNS_ROWS) -> Path:
    """Create a database carrying the queue's own schema, with `rows` in `runs`.

    The schema is `workers.queue._SCHEMA` — the same string `WorkQueue` runs
    through `executescript` — not a hand-written lookalike. A `runs` table
    invented here would let this whole section pass against a database whose
    `completed_at` had been renamed, dropped, or made nullable, and the column
    being `TEXT NOT NULL` is load-bearing: the horizon compares ISO strings, and
    a NULL would sort before all of them.
    """
    from datetime import datetime, timedelta, timezone

    from workers.queue import _SCHEMA

    conn = sqlite3.connect(path)
    conn.executescript(_SCHEMA)
    now = datetime.now(timezone.utc)
    for run_id, age_days in rows:
        ts = (now - timedelta(days=age_days)).isoformat()
        conn.execute(
            "INSERT INTO runs (run_id, source, status, started_at, completed_at,"
            " duration_seconds, summary) VALUES (?,?,?,?,?,?,?)",
            (run_id, "scheduled-task", "success", ts, ts, 1.0, run_id),
        )
    conn.commit()
    conn.close()
    return path


#: The exit status a bare `--apply` ends on from the tree this suite runs in, which is
#: a linked git worktree: 2, where it was 0 before #1644. The nine data-root stores were
#: bounded by that run; the two automod stores refused, because a round's worktree
#: shares the live repository's refs and `git branch -D` from inside a gate would delete
#: production branches. A zero there would be the bug — task #79 reads the status and
#: reports success on one, so a sweep that did only part of its job has to be loud.
#: `test_an_automod_rung_refuses_outside_the_production_checkout` is the clause that
#: asks for it, and it names the root the refusal resolved.
_APPLY_STATUS_FROM_A_WORKTREE = 2


def _store_line(stdout: str, store: str) -> str:
    """The one report line naming `store`, from a captured `main()` stdout.

    Asserting exactly one line rather than the first match: a store reported twice
    means two different numbers on screen for the same table, which is the failure
    mode an operator reading a dry run cannot see.
    """
    lines = [ln for ln in stdout.splitlines() if store in ln]
    assert len(lines) == 1, f"expected one {store} line, got {lines}"
    return lines[0]


def _run_ids(path: Path) -> set[str]:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return {row[0] for row in conn.execute("SELECT run_id FROM runs")}
    finally:
        conn.close()


def test_runs_older_than_the_horizon_are_deleted_and_younger_kept(rs):
    """#1018 clause 1: one `--apply` deletes every row past `WORKER_RUN_MAX_AGE_DAYS` and
    leaves a row completed 29 days ago untouched.

    `WORKER_RUN_MAX_AGE_DAYS` is asserted to be 30 rather than assumed: the horizon
    is a policy the operator reads off the report line and the skill's table, so a
    constant that drifted would drift the report with it and stay self-consistent.
    """
    assert rs.WORKER_RUN_MAX_AGE_DAYS == 30
    path = _seed_runs_db(rs.WORKERS_DB)
    now = time.time()

    rows, freed, skip = rs.sweep_worker_runs(apply=False, now=now, db=path)
    assert (rows, freed, skip) == (1, 0, "")
    assert _run_ids(path) == {"run-past", "run-inside", "run-today"}, (
        "a dry run must not remove a row it counted")

    rows, freed, skip = rs.sweep_worker_runs(apply=True, now=now, db=path)
    assert (rows, skip) == (1, "")
    assert _run_ids(path) == {"run-inside", "run-today"}


def test_dry_run_and_apply_print_the_same_workers_store_line(rs, capsys, monkeypatch):
    """#1018 clause 2: dry-run deletes nothing and prints the store with its `>30d`
    horizon in the form the other store lines use, and `--apply` prints the same
    numbers it promised.

    Run through `main()`, which is what task #79 and cron invoke: the operator
    approves `--apply` from the dry run's eight lines, so a line that only exists
    in one mode, or counts differently in the two, is a number nobody can approve
    against.
    """
    path = _seed_runs_db(rs.WORKERS_DB)

    def store_line() -> str:
        lines = [ln for ln in capsys.readouterr().out.splitlines() if "workers.db runs" in ln]
        assert len(lines) == 1, f"expected exactly one workers.db line, got {lines}"
        return lines[0]

    monkeypatch.setattr("sys.argv", ["retention-sweep.py"])
    assert rs.main() == 0, "dry run must exit 0"
    dry = store_line()
    assert f">{rs.WORKER_RUN_MAX_AGE_DAYS}d" in dry, dry
    assert "1 deleted" in dry, f"dry run must count the row the apply will remove: {dry!r}"
    assert _run_ids(path) == {"run-past", "run-inside", "run-today"}

    monkeypatch.setattr("sys.argv", ["retention-sweep.py", "--apply"])
    assert rs.main() == 0, "--apply must exit 0"
    applied = store_line()
    assert "1 deleted" in applied, (
        f"--apply must report what it removed, not restate the dry run: {applied!r}")
    assert _run_ids(path) == {"run-inside", "run-today"}


def test_the_store_is_reached_through_the_queue_configured_path(monkeypatch):
    """Clause 3, first half: the module's one database constant equals
    `workers.queue.configured_db_path()`.

    Loaded unpatched, on purpose — the `rs` fixture redirects `WORKERS_DB`
    precisely so tests cannot reach the live queue, which also makes it unable to
    say what the constant would have been. This is the resolution the sweep runs
    with, and the reason it is an import rather than a literal: a second rule
    here would prune a file the queue never writes and report success about it.
    """
    from workers.queue import configured_db_path

    mod = _load(monkeypatch)
    assert mod.WORKERS_DB == Path(configured_db_path())


def test_the_path_fallback_when_the_queue_module_cannot_be_imported(rs, monkeypatch):
    """Clause 3, second half: with no venv the constant is `DATA_ROOT / "workers.db"`.

    Cron and autonomy task #79 run this script with a bare `python3`, and
    `workers.queue` pulls in `app.config`, which needs the project venv — which is
    why `app/data_root.py` is stdlib-only (#1415). So the import failing is the
    normal case for the one invocation that prunes real rows, and its answer has
    to be the same file, reached through the resolver this module already trusts.
    """
    monkeypatch.setitem(sys.modules, "workers.queue", None)
    assert rs._resolve_workers_db() == rs.DATA_ROOT / "workers.db"


#: Run by a child process: take the write lock and hold it open, uncommitted, until
#: stdin closes. `BEGIN IMMEDIATE` plus an uncommitted INSERT is what `WorkQueue` does
#: from the backend, so the contention is the real one — and it crosses a process
#: boundary, which two connections inside one interpreter cannot guarantee: they share
#: the same sqlite handle table and one process's locking quirks.
_LOCK_HOLDER = """
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1], timeout=30)
conn.execute("BEGIN IMMEDIATE")
conn.execute("INSERT INTO runs (run_id, source, status, started_at, completed_at)"
             " VALUES ('holder', 'scheduled-task', 'success', 'x', 'x')")
print("HELD", flush=True)
sys.stdin.readline()
conn.rollback()
"""


@pytest.fixture
def db_write_lock_holder():
    """Hold a write transaction open on a database from a SECOND PROCESS."""
    procs = []

    def hold(db_path):
        proc = subprocess.Popen(
            [sys.executable, "-c", _LOCK_HOLDER, str(db_path)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        first = proc.stdout.readline().strip()
        assert first == "HELD", f"holder child never took the write lock: {first!r}"
        procs.append(proc)
        return proc

    yield hold
    for proc in procs:
        proc.stdin.close()
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:      # never leave a lock holder running
            proc.kill()
            proc.wait(timeout=20)


def test_a_database_the_queue_holds_open_is_skipped_not_a_failure(rs, db_write_lock_holder):
    """#1018 clause 4: a db another PROCESS holds is a skip with a bounded wait.

    The contention that matters is the backend's queue pool writing the live database
    while the weekly sweep runs — two processes, no shared state — so the lock is held
    by a child process, not by a second connection in this interpreter. The wait is
    timed as well as checked: the clause's whole promise is that the sweep yields in
    about `DB_BUSY_TIMEOUT_MS` rather than hanging the job that is supposed to report
    the skip, and a `busy_timeout_ms` nobody asserts is a constant that can silently
    drift back to blocking.
    """
    assert rs.DB_BUSY_TIMEOUT_MS == 5000, (
        "the bound is a 5 s yield to the live queue; the elapsed-time assertion below "
        "is written against this constant, so it has to be pinned, not assumed")
    path = _seed_runs_db(rs.WORKERS_DB)
    db_write_lock_holder(path)

    started = time.monotonic()
    rows, freed, skip = rs.sweep_worker_runs(apply=True, now=time.time(), db=path)
    waited = time.monotonic() - started

    assert (rows, freed) == (0, 0)
    assert skip.startswith("SKIPPED (database locked"), (
        f"a locked store must report the reason the skill documents: {skip!r}")
    assert 4.5 <= waited < 60, (
        f"waited {waited:.2f}s — the default must be one bounded wait of about "
        f"{rs.DB_BUSY_TIMEOUT_MS} ms, not a no-try and not a hang")
    assert "run-past" in _run_ids(path), "a skip must not have deleted anything"


def test_main_reports_the_skip_and_still_exits_zero(rs, capsys, monkeypatch,
                                                   db_write_lock_holder):
    """Clause 4, across the process boundary the operator sees: `main()` reports
    `SKIPPED` on the store line and returns 0.

    Exit status is the contract task #79's run record is graded on — a non-zero
    exit makes the weekly job fail and hides which store could not be swept, while
    exit 0 with the word on the line says both that the job ran and that this
    particular store is still unbounded. `SKIPPED` replaces the counts rather than
    sitting beside a `0`, because the skill tells the operator that a `0` on this
    store means the window genuinely held nothing.
    """
    path = _seed_runs_db(rs.WORKERS_DB)
    db_write_lock_holder(path)
    monkeypatch.setattr("sys.argv", ["retention-sweep.py", "--apply"])
    assert rs.main() == 0, "a locked store must not fail the whole sweep"

    lines = [ln for ln in capsys.readouterr().out.splitlines() if "workers.db runs" in ln]
    assert len(lines) == 1, lines
    assert "SKIPPED" in lines[0], lines[0]
    assert "database locked" in lines[0], lines[0]
    assert "0 deleted" not in lines[0], (
        f"a skip must not read as an empty window: {lines[0]!r}")
    assert "run-past" in _run_ids(path)


def test_an_absent_database_or_table_is_zero_deleted_not_a_repair(rs):
    """An absent db, and a db with no `runs` table, are both `0 deleted` with no skip.

    The acceptance names this explicitly to keep the change small: the sweep is a
    cleanup tool, and schema creation or migration belongs to `WorkQueue` — a
    cleanup job that repairs schema is a second owner of the schema, which is how
    the store got two definitions of itself in the first place.
    """
    assert not rs.WORKERS_DB.exists()
    assert rs.sweep_worker_runs(apply=True, now=time.time()) == (0, 0, "")
    assert not rs.WORKERS_DB.exists(), "the sweep must not create a queue database"

    other = rs.WORKERS_DB.parent / "other.db"
    sqlite3.connect(other).close()
    assert rs.sweep_worker_runs(apply=True, now=time.time(), db=other) == (0, 0, "")
    conn = sqlite3.connect(other)
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    assert "runs" not in tables, "the sweep must not create the runs table either"


# ---------------------------------------------------------------------------
# The ninth rung: workers.db table `queue`, terminal rows only (#1466).
#
# #1018 bounded `runs` and left the sibling `queue` table's horizon open. Terminal
# rows (completed / poisoned / quarantined) go at QUEUE_MAX_AGE_DAYS; a live row
# (queued / claimed / running) is never touched, however old — an ancient `queued`
# row is work waiting, and a `running` one is work in flight.
# ---------------------------------------------------------------------------

#: (state, age in days, stamp completed_at?). Every live state is seeded far past the
#: horizon on purpose: age alone must never reach them.
_QUEUE_ROWS = (
    ("completed", 31.0, True), ("completed", 29.0, True),
    ("poisoned", 45.0, True), ("quarantined", 60.0, True),
    ("completed", 40.0, False),          # terminal with no stamp: aged by enqueued_at
    ("queued", 90.0, False), ("claimed", 90.0, False), ("running", 90.0, False),
)


def _seed_queue_db(path: Path, rows=_QUEUE_ROWS) -> Path:
    from datetime import datetime, timedelta, timezone

    from workers.queue import _SCHEMA

    conn = sqlite3.connect(path)
    conn.executescript(_SCHEMA)
    now = datetime.now(timezone.utc)
    for n, (state, age_days, stamped) in enumerate(rows):
        ts = (now - timedelta(days=age_days)).isoformat()
        conn.execute(
            "INSERT INTO queue (source, kind, payload_json, dedup_key, state,"
            " enqueued_at, completed_at) VALUES (?,?,?,?,?,?,?)",
            ("scheduled-task", "run", "{}", f"k{n}", state, ts,
             ts if stamped else None),
        )
    conn.commit()
    conn.close()
    return path


def _queue_rows(path: Path) -> list[tuple[str, str]]:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return sorted(conn.execute("SELECT dedup_key, state FROM queue"))
    finally:
        conn.close()


def test_the_queue_state_names_are_the_queues_own():
    """The terminal set is written against the states `workers/queue.py` writes; a
    state renamed there would silently stop matching here and the table would grow
    again with the sweep reporting `0 deleted`."""
    src = (Path(__file__).resolve().parents[1] / "workers" / "queue.py").read_text()
    for state in ("queued", "claimed", "running", "completed", "poisoned", "quarantined"):
        assert f"state='{state}'" in src, state


def test_terminal_queue_rows_past_the_horizon_go_and_live_rows_never_do(rs):
    assert rs.QUEUE_MAX_AGE_DAYS == 30
    assert set(rs.QUEUE_TERMINAL_STATES) == {"completed", "poisoned", "quarantined"}
    path = _seed_queue_db(rs.WORKERS_DB)
    before = _queue_rows(path)
    now = time.time()

    rows, freed, skip = rs.sweep_queue_rows(apply=False, now=now, db=path)
    assert (rows, freed, skip) == (4, 0, "")
    assert _queue_rows(path) == before, "a dry run must not remove a row it counted"

    rows, _freed, skip = rs.sweep_queue_rows(apply=True, now=now, db=path)
    assert (rows, skip) == (4, "")
    assert _queue_rows(path) == [("k1", "completed"), ("k5", "queued"),
                                 ("k6", "claimed"), ("k7", "running")]


def test_the_queue_line_is_reported_in_both_modes_beside_the_runs_line(
        rs, capsys, monkeypatch):
    path = _seed_queue_db(rs.WORKERS_DB)

    def queue_line() -> str:
        lines = [ln for ln in capsys.readouterr().out.splitlines()
                 if "workers.db queue" in ln]
        assert len(lines) == 1, lines
        return lines[0]

    monkeypatch.setattr("sys.argv", ["retention-sweep.py"])
    assert rs.main() == 0
    dry = queue_line()
    assert f">{rs.QUEUE_MAX_AGE_DAYS}d" in dry and "4 deleted" in dry, dry
    assert "completed/poisoned/quarantined" in dry, dry

    monkeypatch.setattr("sys.argv", ["retention-sweep.py", "--apply"])
    assert rs.main() == 0
    assert "4 deleted" in queue_line()
    assert len(_queue_rows(path)) == 4


def test_a_locked_queue_is_skipped_not_a_failure(rs, db_write_lock_holder):
    path = _seed_queue_db(rs.WORKERS_DB)
    db_write_lock_holder(path)
    rows, freed, skip = rs.sweep_queue_rows(apply=True, now=time.time(), db=path,
                                            busy_timeout_ms=200)
    assert (rows, freed) == (0, 0)
    assert skip.startswith("SKIPPED (database locked"), skip
    assert len(_queue_rows(path)) == len(_QUEUE_ROWS)


def test_an_absent_queue_table_is_zero_not_a_repair(rs):
    assert rs.sweep_queue_rows(apply=True, now=time.time()) == (0, 0, "")
    assert not rs.WORKERS_DB.exists()
    other = rs.WORKERS_DB.parent / "other.db"
    sqlite3.connect(other).close()
    assert rs.sweep_queue_rows(apply=True, now=time.time(), db=other) == (0, 0, "")


def test_the_header_no_longer_calls_the_queue_unpruned():
    src = _SCRIPT.read_text(encoding="utf-8")
    assert "NOT pruned" not in src
    assert "QUEUE_MAX_AGE_DAYS" in src.split('"""', 2)[1], (
        "the header must name the queue rung's constant")


def test_the_bare_invocation_prunes_the_store_it_resolves(tmp_path):
    """#1018 clauses 1-3 across the boundary the weekly job actually runs on.

    Task #79 invokes `python3 retention-sweep.py --apply` under cron — an
    interpreter with no project venv, so the `workers.queue` import inside
    `_resolve_workers_db` fails and the fallback resolves the store as
    `DATA_ROOT / "workers.db"`. Every other test in this file runs in the venv, where
    that import *succeeds*, so none of them exercises the fallback that production
    actually takes; and the dry-run subprocess test only proves the line prints.

    This one runs the shipped script the way cron does — system `python3`, no venv, no
    pytest — against a data root of its own, and asserts the whole claim: the store
    line names its `>30d` horizon in both modes, `--apply` deletes the 31-day-old row
    and keeps the 29-day one, and nothing printed a path outside this test's tree.
    """
    py3 = shutil.which("python3")
    if not py3:
        pytest.skip("no bare python3 to prove the no-venv path against")
    root = tmp_path / "data"
    root.mkdir()
    db = root / "workers.db"
    _seed_runs_db(db)

    env = dict(os.environ)
    env["LLOYD_DATA"] = str(root)
    # An empty vault root: `AUTONOMY_TASKS_DIR` is derived from it, and the apply pass
    # must not reach the live board's task bodies while this test is proving a store.
    env["LLOYD_VAULT_ROOT"] = str(tmp_path / "no-vault")

    dry = subprocess.run([py3, str(_SCRIPT)], capture_output=True, text=True,
                         env=env, cwd="/", timeout=120)
    assert dry.returncode == 0, dry.stderr[-800:]
    dry_line = _store_line(dry.stdout, "workers.db runs")
    assert ">30d" in dry_line, (
        f"the bare interpreter reports the store without its horizon, so an operator "
        f"approving `--apply` cannot see how far back it reaches: {dry_line}")
    assert "1 deleted" in dry_line, (
        "dry-run must count exactly the one row past the horizon, because that number "
        f"is what the operator approves: {dry_line}")
    assert _run_ids(db) == {"run-past", "run-inside", "run-today"}, "dry run deleted rows"

    applied = subprocess.run([py3, str(_SCRIPT), "--apply"], capture_output=True,
                             text=True, env=env, cwd="/", timeout=120)
    assert applied.returncode == _APPLY_STATUS_FROM_A_WORKTREE, applied.stderr[-800:]
    assert _store_line(applied.stdout, "REFUSED"), applied.stdout[-400:]
    assert "Traceback" not in applied.stdout + applied.stderr
    assert _store_line(applied.stdout, "workers.db runs") == dry_line, (
        "the line an operator approved in dry-run must be the line apply prints")
    assert _run_ids(db) == {"run-inside", "run-today"}, (
        "the store the venv tests cover is not the store cron prunes: with no venv the "
        "`workers.queue` import fails, and the fallback resolved somewhere other than "
        "the data root this run was given")


def test_the_guard_names_any_unredirected_path_constant(rs):
    """#1018 clause 3, third half: the fixture's fail-loud guard catches any path.

    Before #1018 the guard looked only at names ending `_DIR`, so a `WORKERS_DB`
    that was never redirected would have been caught by nothing — and the
    consequence is not a failed assertion but a `DELETE` against the live queue,
    which is the one store a user's Background tab reads. A suffix list is not an
    answer either: it is only as wide as the last name somebody thought of. So the
    shipped rule is "every module-level `Path` that is not exempted by name", and
    this proves it by naming three constants no suffix rule would have seen — a
    `_FILE` variant of the name that already exists, a second store's database, and
    a root that is neither.

    The predicate is `_unredirected_destructive_paths`, the same function the fixture
    calls, so this exercises the shipped rule rather than a paraphrase of it.
    """
    tmp = rs.WORKERS_DB.parent

    # The shipped rule, applied to the module as the fixture left it: nothing
    # deletable is still pointing outside tmp_path.
    assert _unredirected_destructive_paths(rs, tmp) == []

    # The same rule against a module carrying the shapes this round found and the
    # shapes the next store might take, none of them redirected.
    class Unredirected:
        SESSIONS_DIR = rs.DATA_ROOT / "sessions"
        WORKERS_DB = rs.DATA_ROOT / "workers.db"
        WORKERS_DB_FILE = rs.DATA_ROOT / "workers.db"
        QUEUE_DB = rs.DATA_ROOT / "queue.db"
        SPILL_ROOT = rs.DATA_ROOT / "spill"
        SPILL_DIR_SUFFIX = ".tool-results"  # not a Path; never a candidate

    found = _unredirected_destructive_paths(Unredirected, tmp)
    assert found == ["QUEUE_DB", "SESSIONS_DIR", "SPILL_ROOT",
                     "WORKERS_DB", "WORKERS_DB_FILE"], (
        f"the guard reaches only {found} — a path constant still slips past it")

    # And the exemption is a written-down decision, not a blind spot: an exempted
    # name stops being reported, which is what `DATA_ROOT` and the script's own tree
    # root are for.
    assert _unredirected_destructive_paths(Unredirected, tmp,
                                          exempt=frozenset({"WORKERS_DB"})) == [
        "QUEUE_DB", "SESSIONS_DIR", "SPILL_ROOT", "WORKERS_DB_FILE"]


def test_the_skill_table_names_the_constant_and_split_the_code_uses(rs):
    """Clause 5, first half: `skills/retention-sweep/SKILL.md` agrees with the script.

    The skill is the operator's procedure for the weekly task, and its table already
    promised this prune with a `SKIPPED` form and a `WORKER_RUN_MAX_AGE_DAYS`
    constant while no code defined either — a procedure describing a rung that does
    not exist is worse than one that omits it, because the operator reads `0
    deleted` and believes the bound held. This pins the agreement in both
    directions: the name and age the code uses appear in the row, and the row for
    the spill store names the suffix and horizon the code uses.
    """
    skill = rs.vault_root() / "skills" / "retention-sweep" / "SKILL.md"
    if not skill.is_file():
        pytest.skip(f"the vault skill is not reachable from here: {skill}")

    rows = {ln.split("|")[1].strip(): ln
            for ln in skill.read_text(encoding="utf-8").splitlines()
            if ln.startswith("| ") and ln.count("|") >= 3}

    # Matched on `workers.db`, not on "runs": `autonomy-runs/<id>/run_*.md` is a
    # different store, on a different horizon, in the same table.
    runs_row = next((ln for store, ln in rows.items() if "workers.db" in store), None)
    assert runs_row is not None, f"no `runs` row in the skill's store table: {list(rows)}"
    assert "WORKER_RUN_MAX_AGE_DAYS" in runs_row, (
        "the skill names a constant the script does not define")
    assert f">{rs.WORKER_RUN_MAX_AGE_DAYS}d" in runs_row, runs_row
    assert "SKIPPED" in runs_row, runs_row

    spill_row = next((ln for store, ln in rows.items() if "tool-results" in store), None)
    assert spill_row is not None, (
        f"the skill omits the spill store the script sweeps: {list(rows)}")
    assert "SPILL_MAX_AGE_DAYS" in spill_row, spill_row
    assert f">{rs.SPILL_MAX_AGE_DAYS}d" in spill_row, spill_row


# ---------------------------------------------------------------------------
# The tenth store: the groundskeeper survey's queue pair (#1574).
#
# `201901b4` (#1012) deleted `scripts/groundskeeper/queue_io.py` along with the survey
# that called it and the weekly summary, and task #36 is archived, so the two files the
# writer left behind are opened by nothing in the tree — `git grep -n "groundskeeper.queue"`
# returns comments about them and no `open()`. On the day this store was added they were
# 3,128,444 bytes (queue, `generated_at` 2026-09-23T02:41:48, 8,000 items) and 250 bytes
# (write ledger, whose last record names `writer: groundskeeper-survey.py`, a file that
# commit deleted), and `scripts/backup/backup-graph.sh` copies `_pipeline` wholesale, so
# every backup carried both. The nine stores bounded here did not include them, which is
# how "every growing file is bounded" stayed true in the report while one file grew to
# 3.1 MB with no reader and no writer at all.
# ---------------------------------------------------------------------------

def _seed_groundskeeper_pair(rs, *, queue_days: float, writes_days: float,
                             queue_bytes: int = 4096) -> tuple[Path, Path]:
    """Write the pair with the ages the rung ages on: their own mtimes.

    Nothing else is backdated. mtime is the only age a file whose writer is deleted can
    have, and touching anything beside it would leave a rule under some other signal
    un-falsified.
    """
    queue, writes = rs.GROUNDSKEEPER_QUEUE_FILE, rs.GROUNDSKEEPER_WRITES_FILE
    queue.parent.mkdir(parents=True, exist_ok=True)
    queue.write_bytes(b"x" * queue_bytes)
    writes.write_text(json.dumps({"writer": "groundskeeper-survey.py",
                                  "path": str(queue)}) + "\n", encoding="utf-8")
    _backdate(queue, queue_days)
    _backdate(writes, writes_days)
    return queue, writes


def _groundskeeper_line(stdout: str) -> str:
    lines = [ln for ln in stdout.splitlines() if "groundskeeper queue" in ln]
    assert len(lines) == 1, f"exactly one report line for this store: {lines}"
    return lines[0]


def test_the_pair_past_the_horizon_goes_and_younger_stays(rs):
    """Clause 1: each file leaves on its own mtime, past the rung's own horizon."""
    assert rs.GROUNDSKEEPER_QUEUE_MAX_AGE_DAYS == 30, (
        "the pair is bounded by the same window as the other mtime stores here; a "
        "different number is a different policy and has to be a decision, not a drift")
    queue, writes = _seed_groundskeeper_pair(rs, queue_days=31, writes_days=29)
    now = time.time()
    queue_bytes = queue.stat().st_size

    count, freed = rs.sweep_groundskeeper_queue(apply=False, now=now)
    assert (count, freed) == (1, queue_bytes), (count, freed)
    assert queue.is_file() and writes.is_file(), "a dry run deleted a file it counted"

    count, freed = rs.sweep_groundskeeper_queue(apply=True, now=now)
    assert (count, freed) == (1, queue_bytes), (count, freed)
    assert not queue.exists(), "the file past the window survived the apply"
    assert writes.is_file(), "a file two days inside the window was deleted"


def test_both_groundskeeper_files_leave_and_the_count_is_files(rs):
    """The count is files, not bytes and not one line for the pair: `2 deleted` is the
    whole store, and it is what the operator approves from the dry run."""
    queue, writes = _seed_groundskeeper_pair(rs, queue_days=400, writes_days=400,
                                             queue_bytes=8192)
    total = queue.stat().st_size + writes.stat().st_size
    assert total == 8192 + writes.stat().st_size

    count, freed = rs.sweep_groundskeeper_queue(apply=True, now=time.time())
    assert (count, freed) == (2, total), (count, freed)
    assert not queue.exists() and not writes.exists()


def test_a_symlinked_groundskeeper_path_is_passed_over_not_unlinked(rs, tmp_path):
    """The store's path is not a place to aim an `unlink` at whatever it points at."""
    outside = tmp_path / "not-the-store.json"
    outside.write_bytes(b"y" * 128)
    _backdate(outside, 400)
    rs.GROUNDSKEEPER_QUEUE_FILE.parent.mkdir(parents=True, exist_ok=True)
    rs.GROUNDSKEEPER_QUEUE_FILE.symlink_to(outside)

    count, freed = rs.sweep_groundskeeper_queue(apply=True, now=time.time())
    assert (count, freed) == (0, 0), (count, freed)
    assert rs.GROUNDSKEEPER_QUEUE_FILE.is_symlink(), "the sweep unlinked the store's path"
    assert outside.is_file(), "the sweep deleted through the link into a foreign file"


def test_the_groundskeeper_line_is_byte_identical_across_the_two_modes(rs, capsys,
                                                                      monkeypatch):
    """Clause 2: the line approved in dry run is the line `--apply` prints."""
    queue, writes = _seed_groundskeeper_pair(rs, queue_days=31, writes_days=31,
                                             queue_bytes=4096)
    total = queue.stat().st_size + writes.stat().st_size

    monkeypatch.setattr("sys.argv", ["retention-sweep.py"])
    assert rs.main() == 0
    dry = _groundskeeper_line(capsys.readouterr().out)
    assert f">{rs.GROUNDSKEEPER_QUEUE_MAX_AGE_DAYS}d" in dry, dry
    assert "2 deleted" in dry, dry
    assert f"{total / 1024:.0f} KiB freed" in dry, dry
    assert queue.is_file() and writes.is_file(), "the dry run removed a candidate"

    monkeypatch.setattr("sys.argv", ["retention-sweep.py", "--apply"])
    assert rs.main() == 0
    assert _groundskeeper_line(capsys.readouterr().out) == dry, (
        "a report whose shape changes between the modes is not approvable from the "
        "dry run, which is the only thing an operator has to approve from")
    assert not queue.exists() and not writes.exists()


def test_the_groundskeeper_store_reports_zero_and_exits_zero_when_it_holds_nothing(
        rs, capsys, monkeypatch):
    """Clause 3, both states that produce it: a tree that never had the pair (a fresh
    install, a round's checkout, a sandbox) and a tree that has already reclaimed it.
    Both report `0 deleted` on their own line and exit 0 — never an error, never a
    skip — because a `0` that could also mean `not reached` stops meaning anything.
    """
    assert not rs.GROUNDSKEEPER_QUEUE_FILE.exists()
    assert not rs.GROUNDSKEEPER_WRITES_FILE.exists()
    assert rs.sweep_groundskeeper_queue(apply=True, now=time.time()) == (0, 0)

    monkeypatch.setattr("sys.argv", ["retention-sweep.py"])
    assert rs.main() == 0
    dry = _groundskeeper_line(capsys.readouterr().out)
    assert "0 deleted" in dry and "0 KiB freed" in dry, dry

    _seed_groundskeeper_pair(rs, queue_days=31, writes_days=31)
    monkeypatch.setattr("sys.argv", ["retention-sweep.py", "--apply"])
    assert rs.main() == 0
    assert "2 deleted" in _groundskeeper_line(capsys.readouterr().out)
    assert not rs.GROUNDSKEEPER_QUEUE_FILE.exists()

    monkeypatch.setattr("sys.argv", ["retention-sweep.py", "--apply"])
    assert rs.main() == 0
    after = _groundskeeper_line(capsys.readouterr().out)
    assert "0 deleted" in after, (
        f"the line the owed-check reads after the reclaim: {after}")


def test_the_bare_invocation_deletes_the_pair_it_resolves(tmp_path):
    """The boundary the weekly job actually runs on: task #79 calls
    `python3 retention-sweep.py --apply` from cron, an interpreter with no project venv,
    against the data root `LLOYD_DATA` gives it. Every in-process test above runs under
    pytest with the constants redirected; this one runs the shipped file with no venv,
    no pytest and a root of its own, and asserts the deletes are the ones the report
    counted — including the `0 deleted` on the run after the pair is gone.
    """
    py3 = shutil.which("python3")
    if not py3:
        pytest.skip("no bare python3 to prove the no-venv path against")
    root = tmp_path / "data"
    pipeline = root / "_pipeline"
    pipeline.mkdir(parents=True)
    queue = pipeline / "groundskeeper-queue.json"
    writes = pipeline / "groundskeeper-writes.jsonl"
    queue.write_bytes(b"x" * 4096)
    writes.write_text('{"writer": "groundskeeper-survey.py"}\n', encoding="utf-8")
    _backdate(queue, 31)
    _backdate(writes, 29)
    keep = pipeline / "not-the-store.json"
    keep.write_bytes(b"z" * 64)
    _backdate(keep, 400)

    env = dict(os.environ)
    env["LLOYD_DATA"] = str(root)
    env["LLOYD_VAULT_ROOT"] = str(tmp_path / "no-vault")

    dry = subprocess.run([py3, str(_SCRIPT)], capture_output=True, text=True,
                         env=env, cwd="/", timeout=120)
    assert dry.returncode == 0, dry.stderr[-800:]
    dry_line = _groundskeeper_line(dry.stdout)
    assert ">30d" in dry_line and "1 deleted" in dry_line, dry_line
    assert queue.is_file() and writes.is_file() and keep.is_file(), "dry run deleted"

    applied = subprocess.run([py3, str(_SCRIPT), "--apply"], capture_output=True,
                             text=True, env=env, cwd="/", timeout=120)
    assert applied.returncode == _APPLY_STATUS_FROM_A_WORKTREE, applied.stderr[-800:]
    assert _store_line(applied.stdout, "REFUSED"), applied.stdout[-400:]
    assert "Traceback" not in applied.stdout + applied.stderr
    assert _groundskeeper_line(applied.stdout) == dry_line, (
        "the line cron approved in dry run is not the line its --apply printed")
    assert not queue.exists(), "the file past the window is still there"
    assert writes.is_file(), "a file inside the window was deleted"
    assert keep.is_file(), "the sweep deleted a `_pipeline` file this store never named"

    again = subprocess.run([py3, str(_SCRIPT), "--apply"], capture_output=True,
                           text=True, env=env, cwd="/", timeout=120)
    assert again.returncode == _APPLY_STATUS_FROM_A_WORKTREE, again.stderr[-800:]
    assert "0 deleted" in _groundskeeper_line(again.stdout)


def _skill_table_rows(text: str) -> dict[str, str]:
    """The skill's store table as {first cell: the whole row}, header row dropped.

    Keyed by the first cell because that is the cell an operator reads to learn WHICH
    file a row bounds; the rest of the row is the policy, and the shipped node quotes it
    field by field. A row whose first cell begins with `store` is the header and names no
    store, so it is not counted.
    """
    return {ln.split("|")[1].strip(): ln
            for ln in text.splitlines()
            if ln.startswith("| ") and ln.count("|") >= 3
            and not ln.split("|")[1].strip().lower().startswith("store")}


def _assert_table_rows_match_report(rows: dict[str, str], report: list[str],
                                    where: str) -> None:
    """Raise `AssertionError` unless the table carries exactly one row per printed line.

    One comparison, and it is the whole coverage claim: a line the sweep prints with no
    row is a bound the operator's procedure never mentions, and a row with no line is a
    bound nothing makes. Both directions are the same event with its sign flipped, so one
    count check catches them — which is why this is a function the shipped node CALLS
    rather than an `assert` inside it: a planted table can only prove the guard that the
    green node actually runs, and #1835's drift survived precisely because the guard that
    existed was counting a different thing than the node that disagreed with it.

    `where` names the file or fixture in the message, and the message carries the printed
    labels beside the row keys, because the failing case is a person reading a diff and
    asking which store lost its row.
    """
    if len(rows) != len(report):
        raise AssertionError(
            f"{where}: the skill lists {len(rows)} stores against {len(report)} report "
            f"lines ({[_store_label(line) for line in report]}) — table rows: "
            f"{sorted(rows)}")


def test_the_skill_says_twenty_stores_and_its_table_has_a_row_per_report_line(
        rs, _store_report):
    """Clause 4 of #2418, carried by #2472, widened by #2615, #2862, #2924 and #3188: the
    skill says 22,
    and its table's
    rows are the report's lines.

    The table is the operator's list of what the weekly sweep bounds, and it said nine
    with the groundskeeper queue bounded by nothing — so a reader who saw `0 deleted`
    on nine lines could still conclude the tree was bounded. Counting the rows against
    the lines the script actually prints is the check that keeps them together: a store
    added on one side and not the other fails here rather than reading as coverage.

    It went stale anyway, in the direction this node was blind to: #1644 added two
    stores and the prose stayed at ten for nine commits, because the count of report
    lines came from the suffix selector that could not see them (`#1835`). The report
    side of the comparison is now the `_store_report` fixture — the 24 lines
    `main()` prints with all three automod rungs in play — so this node reads one
    measurement, not two.
    """
    skill = rs.vault_root() / "skills" / "retention-sweep" / "SKILL.md"
    if not skill.is_file():
        pytest.skip(f"the vault skill is not reachable from here: {skill}")
    text = skill.read_text(encoding="utf-8")
    flat = " ".join(text.split())

    rows = _skill_table_rows(text)

    report = _store_report
    assert len(report) == 33, f"the sweep prints {len(report)} store lines: {report}"
    _assert_table_rows_match_report(rows, report, "skills/retention-sweep/SKILL.md")
    # "29 stores", not "29 unbounded-growth stores": the 28th store is held by ruling and
    # measured, so the skill's description bounds 28 of the 29 and a phrase that said
    # otherwise would be a count paid for with a falsehood (#4060).
    assert "33 stores" in text, (
        "the skill's description states a store count other than 32")
    assert "33 in all" in text, "the skill's body states a store count other than 33"

    pair_row = next((ln for store, ln in rows.items()
                     if "groundskeeper-queue.json" in store), None)
    assert pair_row is not None, f"no row names the queue the sweep now bounds: {sorted(rows)}"
    assert "groundskeeper-writes.jsonl" in pair_row, pair_row
    assert "GROUNDSKEEPER_QUEUE_MAX_AGE_DAYS" in pair_row, pair_row
    assert f">{rs.GROUNDSKEEPER_QUEUE_MAX_AGE_DAYS}d" in pair_row, pair_row

    # The two stores #1644 added, which are the two this node's own count drifted on.
    # Each row has to name the constant that decides its window, because the row is how
    # an operator knows which knob a `0 reclaimed` was produced under.
    dirs_row = next((ln for store, ln in rows.items() if "lloyd-work" in store), None)
    assert dirs_row is not None, (
        f"no row names the round directories the sweep reclaims: {sorted(rows)}")
    assert "WORKTREE_DIR_MAX_AGE_DAYS" in dirs_row, dirs_row
    assert f">{rs.WORKTREE_DIR_MAX_AGE_DAYS}d" in dirs_row, dirs_row

    branch_row = next((ln for store, ln in rows.items()
                       if "automod" in store and "round_id" in store), None)
    assert branch_row is not None, (
        f"no row names the round branches the sweep deletes: {sorted(rows)}")
    assert "BRANCH_MAX_AGE_DAYS" in branch_row, branch_row
    assert f">{rs.BRANCH_MAX_AGE_DAYS}d" in branch_row, branch_row
    # The row states the #1644 ruling as SETTLED, with the two counts the line prints,
    # because a row that calls a decided question open is an alarm that outlives its
    # retraction: the retraction is never reprinted and only the ask is.
    assert "never deleted" in branch_row.lower(), branch_row
    assert "held_unreachable" in branch_row, branch_row
    assert "due_ruling" in branch_row, branch_row
    assert f"{rs.BRANCH_UNREACHABLE_HOLD_DAYS}d" in branch_row, branch_row
    assert str(rs.BRANCH_UNREACHABLE_REOPEN_TIPS) in branch_row, branch_row

    # The store #1975 added, and the one the two rows above read on every pass. Its row
    # has to name both the window and the archive it moves rows into, because "archived"
    # and "deleted" are different promises and the table is where an operator reads which
    # one the weekly run makes.
    ledger_row = next((ln for store, ln in rows.items()
                       if "promotions.jsonl" in store), None)
    assert ledger_row is not None, (
        f"no row names the promotion ledger the sweep now bounds: {sorted(rows)}")
    assert "LEDGER_ARCHIVE_AGE_DAYS" in ledger_row, ledger_row
    assert f">{rs.LEDGER_ARCHIVE_AGE_DAYS}d" in ledger_row, ledger_row
    assert "promotions-archive-" in ledger_row, ledger_row
    assert str(rs.BRANCH_UNREACHABLE_REOPEN_GIT_MB) in branch_row, branch_row

    # Store fourteen (#2225), added by the round that bounded the install-provenance
    # journal. Like the ledger row above it, the row has to name the constant that decides
    # the window AND the archive rows move into, because "archived" and "deleted" are
    # different promises and the table is where an operator reads which one is made.
    prov_row = next((ln for store, ln in rows.items()
                     if "provenance.jsonl" in store), None)
    assert prov_row is not None, (
        f"no row names the provenance journal the sweep now bounds: {sorted(rows)}")
    assert "PROVENANCE_ARCHIVE_AGE_DAYS" in prov_row, prov_row
    assert f">{rs.PROVENANCE_ARCHIVE_AGE_DAYS}d" in prov_row, prov_row
    assert "provenance-archive-" in prov_row, prov_row

    # Sixteenth store (#2418), and the one row whose cell cannot name an age: the bound is
    # a count, so a row that said `>Nd` here would be describing a rule the script does
    # not run. The constant has to appear because it is the number an operator would
    # change, and the path because it is outside `DATA_ROOT` — the table is where a reader
    # learns which roots the sweep reaches.
    pytest_row = next((ln for store, ln in rows.items() if "pytest-of-" in store), None)
    assert pytest_row is not None, (
        f"no row names the pytest basetemp root the sweep now bounds: {sorted(rows)}")
    assert "PYTEST_TMP_MAX_DIRS" in pytest_row, pytest_row
    assert f"{rs.PYTEST_TMP_MAX_DIRS} " in pytest_row, pytest_row

    # Seventeenth store (#2472), and the row that cannot name a window THIS sweep holds:
    # its bound is the writer's, so like the count-bounded row above it the cell has to
    # say so in words instead of `>Nd`. `RETENTION_DAYS` and `app/tool_quality.py` are
    # what an operator needs to see to know which file to open before deleting anything by
    # hand, and the `never`/`0 files` pair is what stops a `0 files` line reading as a
    # store that leaked.
    tq_row = next((ln for store, ln in rows.items() if "eval/tool-quality" in store), None)
    assert tq_row is not None, (
        f"no row names the tool-quality store the sweep now reports: {sorted(rows)}")
    assert "RETENTION_DAYS" in tq_row, tq_row
    assert "app/tool_quality.py" in tq_row, tq_row
    assert f"{rs._TOOL_QUALITY_MODULE.RETENTION_DAYS}" in tq_row, (
        f"the row's window is not the number the line the sweep prints quotes: {tq_row}")
    assert "deletes nothing" in tq_row.lower(), tq_row
    assert "0 files" in tq_row, tq_row

    # Store 29 (#4205), the ceiling's unread report files. The row has to name BOTH name
    # classes it takes — `*.report` and the `.report.tmp` write-then-replace residue a
    # `*.report` glob cannot match — because a row that named only the first would be an
    # operator reading a bounded store while half the directory stayed unbounded, and it
    # has to name the constant, since that is the number a `0 deleted` was produced under.
    ceiling_row = next((ln for store, ln in rows.items()
                        if "lloyd-bash-ceiling-" in ln), None)
    assert ceiling_row is not None, (
        f"no row names the ceiling report dir the sweep now bounds: {sorted(rows)}")
    assert "CEILING_REPORT_MAX_AGE_DAYS" in ceiling_row, ceiling_row
    assert f">{rs.CEILING_REPORT_MAX_AGE_DAYS}d" in ceiling_row, ceiling_row
    assert "lloyd-bash-ceiling-*.report" in ceiling_row, ceiling_row
    assert ".report.tmp" in ceiling_row, ceiling_row
    assert "symlink" in ceiling_row.lower(), ceiling_row

    # And what a run from anywhere else prints, since that reader holds a report
    # without these two rows in it and has to be able to tell that from a broken sweep.
    assert "automod stores: REFUSED" in flat, (
        "the skill never says what a non-production run prints in place of the two rows")
    # Thirty, not twenty-nine: the three automod rungs collapse into one refusal line, so a
    # refused run prints 33 - 3 = 30 store lines, and this sentence has gone stale on every
    # store that prints outside the guard (#3789, #3951, #4060, #4205, #4206 and #4592 each
    # moved it). #4592's snapshot store joins that set for the same reason as the journals:
    # an undo tree past its horizon and outside the newest 7 is a reclaim the refusal does
    # not exist to stop, so it prints from a worktree too — and #4674's run-log store for the
    # same reason again: it deletes files out of a data-root directory, which a refusal that
    # exists to protect a shared `refs` store has nothing to say about. Re-derive it by
    # counting the stores that print outside `if refusal`, never by copying the previous
    # number.
    assert "thirty store lines plus that line" in flat, (
        "the skill does not say that a refusal run reports thirty stores by design: "
        "the three automod rungs collapse into one refusal line, and every data-root "
        "store — #3789's safety denials, #4205's ceiling reports, #4206's fact write-gate "
        "journal, #4592's facts-snapshot trees and #4674's pipeline run logs among them — "
        "prints there anyway")


#: A row shaped exactly like the table's own, naming a path the sweep does not print a
#: line for. The first cell has to be a path because that is the cell the guard keys on,
#: and the rest of the row is the shape an operator would read as a promise.
_PHANTOM_ROW = ("| `~/lloyd-data/_pipeline/not-a-store.jsonl` | delete rows >30d old, "
                "planted by a test |")


def test_the_table_guard_refuses_a_row_short_and_a_row_long(rs, _store_report):
    """#2225 clause 5: the row-per-line comparison can actually fire, both ways.

    The shipped table agrees with the report today, and an agreement proves nothing by
    itself: the drift #1835 recorded ran nine commits green because the guard in place
    counted the report through a suffix selector that could not see the two store lines
    #1644 had just added, so it reconciled two prose surfaces against a report of its own
    making. Hence two rules about how this node is written. It plants the disagreement in
    the REAL text and runs it through `_assert_table_rows_match_report`, the guard the
    green node calls — a planted table proves nothing about a node that never ran the same
    comparison. And its expected counts come from the same `_store_report` fixture as the
    green node's, so the two cannot disagree about how many lines there are.

    Two mutations, each the way a real edit gets it wrong, and both cut out of or spliced
    into the shipped bytes so the expected counts are `len(report) ± 1` and never a
    hand-copied fourteen:

    (a) store fourteen's row deleted — the code landed the store and the operator's table
        never heard, which is exactly what a `mixed` item's two halves drift into;
    (b) a phantom row added — the table promises a bound no line reports, the direction a
        deleted store leaves behind.

    The unedited text is the control, so a guard that raised on everything would be
    caught here and not on the green node's next pass.
    """
    skill = rs.vault_root() / "skills" / "retention-sweep" / "SKILL.md"
    if not skill.is_file():
        pytest.skip(f"the vault skill is not reachable from here: {skill}")
    text = skill.read_text(encoding="utf-8")
    # Read off the fixture, never written here. This node's whole claim is that a table
    # one row off from the printed lines is refused, and a fixture holding its own
    # hand-copied count goes stale in exactly the direction it exists to catch — which is
    # how #1835's twelve-line drift reached the fixture of the guard above it. The literal
    # fourteen belongs to the shipped node alone, and is clause 5's to hold.
    report = _store_report

    _assert_table_rows_match_report(_skill_table_rows(text), report,
                                    "control: the shipped skill table")

    prov_row = next(ln for ln in text.splitlines()
                    if ln.startswith("| ") and "provenance.jsonl" in ln.split("|")[1])
    dropped = "\n".join(ln for ln in text.splitlines() if ln != prov_row)
    assert len(_skill_table_rows(dropped)) == len(report) - 1, (
        "deleting the row did not shorten the table — the fixture proved nothing")
    with pytest.raises(AssertionError,
                       match=rf"lists {len(report) - 1} stores against {len(report)}"
                             rf" report lines") as short:
        _assert_table_rows_match_report(_skill_table_rows(dropped), report,
                                        "fixture: store fourteen's row deleted")
    # The message names the store that lost its row, not merely the two counts: with
    # seventeen lines and sixteen rows the counts cannot say WHICH store drifted, and the
    # reader has to be able to answer that from the failure alone.
    assert "provenance journal" in str(short.value), (
        f"the refusal does not name the printed line left without a row: {short.value}")

    added = text.replace(prov_row, prov_row + "\n" + _PHANTOM_ROW, 1)
    assert len(_skill_table_rows(added)) == len(report) + 1, (
        "the phantom row did not reach the table — the fixture proved nothing")
    with pytest.raises(AssertionError,
                       match=rf"lists {len(report) + 1} stores against {len(report)}"
                             rf" report lines") as long:
        _assert_table_rows_match_report(_skill_table_rows(added), report,
                                        "fixture: a phantom row added")
    assert "not-a-store.jsonl" in str(long.value), (
        f"the refusal does not name the row with no line behind it: {long.value}")


# ---------------------------------------------------------------------------
# The third surface: what the worker is TOLD. (#1734)
#
# `app/autonomy.py::_build_task_prompt` splices the skill body AND
# `Task description: {description}` into ONE prompt, so the weekly run of task #79 is
# handed both counts in the same turn. #1734 caught the first such pair — SKILL.md said
# "ten unbounded-growth stores" while the task file said "Report all nine lines.",
# because `b3afdb99` (#1573) enumerated nine stores a day before `d24c7ecd` bounded the
# groundskeeper queue pair as the tenth and no commit re-numbered the list. The same
# shape recurred: #1644 bounded two more stores and both surfaces sat at ten against
# twelve printed lines until #1835. The reason the second one hid is above
# `_store_report_lines` — the guard compared the two prose surfaces against a report it
# counted by a suffix rule that could not see the two new lines, so a check with three
# surfaces to reconcile measured none of them.
# ---------------------------------------------------------------------------

#: The two sentences in the description that state a count. Both are load-bearing:
#: the first is what the worker is told the sweep bounds, the second is the
#: instruction it obeys when it writes its report.
_STORE_CLAIM_PATTERNS = (
    # "are bounded" OR "are reported", because #4060 added a store the sweep does NOT
    # bound: `~/.local/state/lloyd-automod/rounds/` is held by a ruling and only
    # measured, so a task whose description said "28 stores are bounded" would be false
    # prose graded by a guard that only ever wanted the COUNT. Widening the verb costs the
    # guard nothing it was checking — it still demands a stated count and still compares
    # that count to the lines the sweep prints — and refusing to widen it would have
    # pushed a wrong word into the operator's own procedure.
    re.compile(r"(\w+) stores are (?:bounded|reported)"),
    re.compile(r"Report all\s+(\w+) lines"),
)
#: The literal that opens the hand-written enumeration, and the word that closes it.
#: The guard requires both, so a rewrite that drops either makes it raise rather than
#: silently find nothing to compare.
_STORE_ORDER_ANCHOR = "in this order:"
_STORE_ORDER_TAIL = "Report all"
_STORE_COUNT_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
                      "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11,
                      "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
                      "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
                      # #2862 added the twentieth store. `twenty` is six letters, so the
                      # name guard's `[a-z]{9,}` scan never asks for it and this entry is
                      # read only by the prose side (`_store_count_claimed`): a vault file
                      # that says "twenty stores are bounded" would otherwise raise
                      # `unrecognised store-count numeral` at the guard instead of being
                      # graded against the twenty the sweep prints.
                      # #3379 added the twenty-fourth store (the loop's top-level /tmp
                      # scratch), so a vault file saying "24 unbounded-growth stores" is now
                      # graded against the 24 lines the sweep prints rather than raising
                      # `unrecognised store-count numeral`.
                      "twenty": 20, "21": 21, "22": 22, "23": 23, "24": 24,
                      # #3499 added the twenty-fifth store (the dated semantic-*
                      # recordings under `_pipeline/memory-graph/`), so a vault file saying
                      # "25 unbounded-growth stores" is graded against the 25 lines the sweep
                      # prints rather than raising `unrecognised store-count numeral`.
                      "25": 25,
                      # #3789 added the twenty-sixth store (the guard-refusal journal under
                      # `safety/`), so a vault file saying "26 unbounded-growth stores" is
                      # graded against the 26 lines the sweep prints rather than raising
                      # `unrecognised store-count numeral`.
                      "26": 26,
                      # #3951 added the twenty-seventh store (the kg index residue arm), so a vault
                      # file saying "27 unbounded-growth stores" is graded against the 27 lines the sweep
                      # prints rather than raising `unrecognised store-count numeral`.
                      "27": 27,
                      # #4060 added the twenty-eighth store (the HELD `rounds/` store, which
                      # the sweep reports and does not bound), so a vault file saying
                      # "28 unbounded-growth stores" is graded against the 28 lines the sweep
                      # prints rather than raising `unrecognised store-count numeral`.
                      "28": 28,
                      # #4205 added the twenty-ninth store (the ceiling's unread per-call
                      # report files under `_pipeline/ceiling/`), so a vault file saying
                      # "29 stores are reported" is graded against the 29 lines the sweep
                      # prints rather than raising `unrecognised store-count numeral`.
                      "29": 29,
                      # #4206 added the thirtieth store (the fact write-gate's decision
                      # journal, `$LLOYD_DATA/_pipeline/vault-derived/fact-write-gate.jsonl`),
                      # so a vault file saying "30 stores are reported" is graded against the
                      # 30 lines the sweep prints rather than raising
                      # `unrecognised store-count numeral`.
                      "30": 30,
                      # #4592 added the thirty-first store (the `facts-snapshot-*` undo trees
                      # `skills/retag-untagged-facts/SKILL.md` Step 1 takes in the SAME
                      # `vault-derived` root store 18 walks, which nothing bounded until this
                      # arm), so a vault file saying "31 stores are reported" is graded against
                      # the 31 lines the sweep prints rather than raising
                      # `unrecognised store-count numeral`.
                      "31": 31,
                      # #4427 added the thirty-second store (`<DATA_ROOT>/tmp/` entries, with the
                      # three report-only held scratch names on the same line).
                      "32": 32,
                      # #4674 added the thirty-third store (the data pipeline's Step 1 run logs
                      # under `_pipeline/run-logs/`, with the `data_pipeline.last_log` pointer
                      # held outside the newest-14 keep).
                      "33": 33,

                      "1": 1, "2": 2, "3": 3, "4": 4,
                      "5": 5, "6": 6, "7": 7, "8": 8, "9": 9, "10": 10, "11": 11,
                      "12": 12, "13": 13}


#: The only two indented report lines that are not a store: the header naming the root
#: the numbers describe, and the one line a refused automod run prints in place of its
#: three stores. Everything else `main()` indents is a store line, whatever it ends in.
_NON_STORE_REPORT_PREFIXES = ("data root:", "automod stores:")


def _store_report_lines(out: str) -> list[str]:
    """One line per bounded store, in the order `main()` printed them.

    The rule is POSITIVE: every indented report line is a store except the two named in
    `_NON_STORE_REPORT_PREFIXES`. It used to be a suffix test — a line counted as a store
    only if it ended `freed`, `candidate` or `removed (keep last 200)` — and a suffix
    records how a line happens to be worded today, not what it is, so it failed both ways:

    * **false green.** The two stores #1644 added print `~/lloyd-work round dirs >7d: …
      (kept: …)` and `automod/* branches >30d & ancestor of main: …`, and matched no
      suffix, so the selector reported ten stores against the twelve lines the sweep
      printed then (thirteen today, with #1975's ledger) and every count comparison below
      agreed with stale prose instead of the
      report (`#1835`).
    * **false red.** The lock-skip forms print `workers.db runs >30d: SKIPPED (database
      locked …) — nothing pruned` and the automod equivalents end `— nothing reclaimed` /
      `— nothing deleted`, none of them a recognised suffix either. On a locked
      `workers.db` the old selector returned fewer lines than the skill's table has rows,
      and the table node went red for a reason with nothing to do with the diff under
      review.

    A positive rule fails in neither direction: a new store is counted whatever its
    wording, and a line that changes its wording while staying a store line stays
    counted. This is the definition the skill-table node and the task-description node
    both use, so the two sides of a count comparison cannot be two different measurements.
    """
    return [ln.strip() for ln in out.splitlines()
            if ln.startswith("  ")
            and not ln.strip().startswith(_NON_STORE_REPORT_PREFIXES)]


def test_the_line_rule_counts_both_automod_stores_the_suffix_test_missed(
        rs, _store_report):
    """#1835 clause 1, carried by #2472, widened by #2615, #2862, #2924, #3188, #3209 and #3379:
    the 24 lines `main()` prints are 24 stores, and the three the loop leaves outside the data root
    are among them.

    This is the acceptance check itself, run against the real `main()`: the count a
    full sweep reports, taken through the selector every count comparison in this file
    reads. It exists because #1644's two stores printed `(kept: …)` and
    `& ancestor of main: …` forms the suffix test could not see, so the sweep printed
    twelve lines and the guard said ten for nine commits, agreeing with stale prose
    rather than with the script.
    """
    # #3499 added the twenty-fifth store line (the dated semantic-* recordings), #3789 the
    # twenty-sixth (the guard-refusal journal under `safety/`), #3951 the twenty-seventh (the
    # kg index residue), #4060 the twenty-eighth (the HELD `rounds/` store, which is a
    # line the sweep reports and never bounds) and #4205 the twenty-ninth (the ceiling's
    # unread report files), #4206 the thirtieth (the fact write-gate's decision journal) and
    # #4592 the thirty-first (the `facts-snapshot-*` undo trees sharing store 18's root), so
    # the census this guard compares prose against moved 24 → 25 → 26 → 27 → 28 → 29 → 30 → 31.
    assert len(_store_report) == 33, (
        f"the sweep prints {len(_store_report)} store lines, not the 31 its report "
        f"has had since #4592 added the facts-snapshot store: {_store_report}")

    printed = [ln.split(":")[0] for ln in _store_report]
    dirs_line = f"~/lloyd-work round dirs >{rs.WORKTREE_DIR_MAX_AGE_DAYS}d"
    branch_line = (f"automod/* branches >{rs.BRANCH_MAX_AGE_DAYS}d "
                   f"& ancestor of {rs.MAIN_REF}")
    assert dirs_line in printed, f"the round-directory store is not in the report: {printed}"
    assert branch_line in printed, f"the round-branch store is not in the report: {printed}"

    # The mechanism of the drift, pinned rather than narrated: the lines the OLD suffix
    # rule could not see are exactly these seven. `len(report) == 17` alone would still
    # pass if somebody reintroduced a suffix test alongside a wording change, and it is
    # the coincidence of a store line's wording with a store line's identity that made the
    # count unreadable in the first place. The third is #1975's ledger line, which ends in
    # a byte count and so is invisible to that selector too, and #2273's turn-row line
    # joins it for the same reason — the set grows when a store is added, which is the
    # point of naming it rather than counting it.
    ledger_line = "promotions ledger"
    assert ledger_line in printed, f"the promotion ledger is not in the report: {printed}"
    prov_line = f"provenance journal >{rs.PROVENANCE_ARCHIVE_AGE_DAYS}d"
    assert prov_line in printed, f"the provenance journal is not in the report: {printed}"
    turn_line = f"voice turn rows >{rs.VOICE_TURNS_MAX_AGE_DAYS}d"
    assert turn_line in printed, f"the spoken-turn store is not in the report: {printed}"
    # #2418's line joins the set for a third reason: it ends in a parenthesised count
    # rather than a byte count, because the store it reports is bounded on a dir COUNT and
    # has no bytes to give back until it deletes something.
    pytest_line = f"pytest tmp dirs (keep newest {rs.PYTEST_TMP_MAX_DIRS})"
    assert pytest_line in printed, f"the pytest basetemp store is not in the report: {printed}"
    # #2472's line joins for a reason none of the seven share: it never ends in a freed
    # word in EITHER mode, because the sweep has no delete transition in that store at all.
    # So this set is now the only place the fact that a store is reported-but-never-touched
    # is pinned against the selector — and it is the seventh member whose absence would make
    # the count below silently wrong rather than loudly wrong. Head taken from the renderer,
    # because the label carries the directory's own name and this file does not decide it.
    tq_line = rs._tool_quality_line(rs.sweep_tool_quality(False))
    assert tq_line.split(":")[0].strip() in printed, f"the tool-quality store is not in the report: {printed}"
    # Store 18 (#2862) joins the invisible set on the same evidence: its renderer has no
    # delete verb either, so the selector cannot see it, and a count taken through that
    # selector silently under-reports by one from the day it was added.
    _canary_line = rs._injection_canary_line(rs.sweep_injection_canary(False))
    assert _canary_line.split(":")[0].strip() in printed, (
        f"the injection-canary store is not in the report: {printed}")
    invisible = [ln for ln in _store_report
                 if not ln.endswith(("freed", "candidate", "removed (keep last 200)"))]
    assert sorted(ln.split(":")[0] for ln in invisible) == sorted([dirs_line,
                                                                  branch_line,
                                                                  ledger_line,
                                                  # #3951 store 27: its line ends in the
                                                  # dry-run parenthetical or a bracketed
                                                  # name list, never a freed word.
                                                  # #4060 store 28 joins for #2862's reason:
                                                  # its line has no delete verb in either
                                                  # mode, and it ends in the reopen-bound
                                                  # tail — the one store on this list a
                                                  # ruling forbids deleting at all.
                                                  "kg index residue", ROUNDS_STORE_LABEL,
                                                                  prov_line,
                                                                  turn_line,
                                                                  pytest_line,
                                                                  tq_line.split(":")[0].strip(),
                                                                  # #2862's store is invisible
                                                                  # to the same rule for the
                                                                  # same reason: no delete verb
                                                                  # in either mode.
                                                                  _canary_line.split(":")[0].strip(),
                                                                  # #2924's store is invisible
                                                                  # for a third reason again:
                                                                  # it DOES carry a delete
                                                                  # verb, but its line ends in
                                                                  # the undated-row tail, which
                                                                  # matches none of the three
                                                                  # suffixes — so a count taken
                                                                  # through that selector is
                                                                  # one short in EITHER mode.
                                                                  rs._ceiling_samples_line(
                                                                      rs.sweep_ceiling_samples(False, time.time())
                                                                  ).split(":")[0].strip(),
                    # #3789 opens its line with the store name and ends it in the
                    # month-archive bracket, so it matches none of the three suffixes:
                    # a count taken through that selector is one short of the 26 lines.
                    rs._safety_denials_line(
                        rs.sweep_safety_denials(False, time.time(),
                                                journal=rs.SAFETY_DENIALS_JOURNAL)
                    ).split(":")[0].strip(),
                    # #4206 does the same thing #3789 did — opens with the store name and ends
                    # in the month-archive bracket, with the undated-row tail ahead of it — so
                    # it matches none of the three suffixes and the selector is one short again.
                    rs._fact_write_gate_line(
                        rs.sweep_fact_write_gate(False, time.time())
                    ).split(":")[0].strip(),
                    # #4592's snapshot store is invisible for #4206's reason with one
                    # difference: the renderer DOES carry a delete verb, but it puts
                    # `candidate`/`freed` in the HEAD and appends its notes after it, so the
                    # line ends in `no vault-derived root` on a box with no such root yet and
                    # in the keep/hold note on a box with snapshots in it — never in the
                    # suffix. A count taken through that selector is one short in EITHER mode,
                    # which is the drift this node exists to catch. Head taken from the
                    # renderer, as the three above do, so a wording change moves here first.
                    rs._facts_snapshot_line(
                        rs.sweep_facts_snapshot(False, time.time())
                    ).split(":")[0].strip(),
                    # #4427's data-root tmp store ends on the held-names segment
                    # (`… _tmp_reviewprobe absent`), never on a suffix, in either mode.
                    rs._data_root_tmp_line(
                        rs.sweep_data_root_tmp(False, time.time())
                    ).split(":")[0].strip()]), (
        "these store lines are invisible to an endswith(('freed','candidate',"
        "'removed (keep last 200)')) rule, which is how #1835's drift happened: "
        f"{[ln.split(':')[0] for ln in invisible]}")


def test_an_indented_report_line_is_a_store_whatever_it_ends_in():
    """#1835 clause 2: the rule cannot quietly become a suffix test again.

    A synthetic report, so the case can be a wording no rung prints today: a thirteenth
    store whose line ends `… awaiting the operator's ruling`, which matches none of the
    three suffixes the old selector keyed on. The clause this replaces asked for a
    mutate-and-restore — add a thirteenth `print` to `main()`, watch a node go red —
    which no reviewer can grade out of a diff. This is the same protection with the
    mutation folded into the fixture: any further indented line `main()` prints is a
    store here the moment it exists, and a store line that rewords itself (a
    `SKIPPED (database locked …) — nothing pruned`, an automod `— nothing reclaimed`)
    stays counted instead of turning the table node red for an unrelated reason.
    """
    synthetic = "\n".join([
        "[retention-sweep] DRY RUN",
        "  data root: /home/alansrobotlab/lloyd-data",
        "  task logs >30d:  0 deleted, 0 KiB freed",
        "  ~/lloyd-work round dirs >7d: 0 reclaimed, 0.0 MiB freed (kept: 1 <7d)",
        "  automod/* branches >30d & ancestor of main: 0 deleted (kept: 4 <30d)",
        "  thirteenth store >1d: 3 looked at, awaiting the operator's ruling",
        "  automod stores: REFUSED: not the production checkout — nothing touched",
    ])
    extra = "thirteenth store >1d: 3 looked at, awaiting the operator's ruling"
    assert not extra.endswith(("freed", "candidate", "removed (keep last 200)")), (
        "the fixture line has to be one the old suffix rule could not see, or this "
        "node is testing nothing")

    report = _store_report_lines(synthetic)

    assert extra in report, f"an indented store line was dropped for how it ends: {report}"
    assert len(report) == 4, (
        f"expected the four store lines and neither the data-root header nor the "
        f"automod refusal: {report}")
    assert not any(ln.startswith(("data root:", "automod stores:")) for ln in report), (
        f"the rule counted a line that is not a store: {report}")


def test_a_run_outside_the_production_checkout_reports_twenty_eight_stores_and_one_refusal_line(
        rs, monkeypatch, capsys):
    """The other direction of the same rule: a refused rung prints one refusal line, and
    that line is not a store.

    Outside the production checkout all three automod rungs collapse into
    `  automod stores: REFUSED: …`, so a reader holding that output sees twenty-four store
    lines while the skill says 23 — and SKILL.md now says so in those words. This
    pins the fact that sentence describes, so the note cannot rot into the reassuring half
    (just "23", which makes every sandbox run look like it lost three stores) or the
    alarming half ("the sweep is broken"). `test_an_automod_rung_refuses_outside_the_production_checkout`
    owns the predicate itself and the `NOT_PRODUCTION_EXIT` half; what is new here is the
    COUNT, which is the number a report is written from.

    The ledger rung is inside this guard too, and deliberately so: it rewrites no ref, so
    the predicate's original reason (a worktree shares the live repo's refs) does not
    literally cover it, but a tree that is not the live checkout has no business deciding
    to compress the loop's own audit trail, and one guard that covers all three stores is
    the rule. A refused run therefore still prints twenty-eight store lines plus one refusal
    line: neither the pytest basetemp root #2418 added, the tool-quality store #2472 added,
    nor the injection-canary corpus #2862 added is one of the three guarded stores, so all
    three print here whatever the tree is, and the last two of those are asserted below
    rather than left to the count — a store this sweep never deletes has no reason to sit
    behind the production-checkout guard at all, and if somebody moved one there the count
    alone would not say which store went.
    """
    out = _dry_run_report(rs, monkeypatch, capsys, refused=True)
    report = _store_report_lines(out)

    assert len(report) == 30, f"a refusal run should report thirty stores: {report}"
    assert any("tool-quality rows" in ln for ln in report), (
        f"the reported-only store vanished from a refused run, so a sandbox reader cannot "
        f"tell a store that never deletes from a store that went missing: {report}")
    assert any("injection-canary corpus" in ln for ln in report), (
        f"the tracked-tree store vanished from a refused run: it is a directory inside "
        f"`_TREE`, present in every checkout, and a run that may delete nothing has no "
        f"reason to stop counting it: {report}")
    refusal = [ln.strip() for ln in out.splitlines()
               if ln.strip().startswith("automod stores:")]
    assert len(refusal) == 1, f"expected one automod refusal line, got: {refusal}"
    assert "REFUSED" in refusal[0], refusal[0]
    assert not any("automod stores:" in ln for ln in report), (
        f"the refusal line was counted as a store: {report}")
    assert not any("lloyd-work round dirs" in ln or "automod/* branches" in ln
                   for ln in report), (
        f"a refused rung's store line appeared in the report: {report}")


def _store_label(line: str) -> str:
    """The words the REPORT uses to name the store on this line.

    Cut at the age window or the file list, whichever comes first: `sessions >90d
    inactive (background >30d): 0 gzipped, 0.0 MiB candidate` → `sessions`,
    `groundskeeper queue (groundskeeper-queue.json + groundskeeper-writes.jsonl)
    >30d: …` → `groundskeeper queue`.
    """
    head = line.split(":")[0]
    head = re.split(r"\s>", head, maxsplit=1)[0]
    return head.split("(")[0].strip()


def _assert_description_names_the_reported_stores(description: str, report: list[str],
                                                  where: str) -> list[tuple[int, str]]:
    """Raise `AssertionError` unless `description` enumerates and claims `report`.

    Three comparisons, all against lines that were actually printed:

    * every count sentence in the description equals `len(report)`;
    * the enumeration carries exactly `len(report)` items, numbered 1..N with no gap
      and no repeat, so inserting a store without re-numbering the tail (or vice
      versa) raises instead of quietly reporting one line short;
    * item *i* names the store the *i*-th printed line names, which is what pins the
      ORDER as well as the count. A store is matched by the first and last word of
      its report label, tolerant of a description that words the middle differently
      (`workers.db table runs` for the printed `workers.db runs`), and strict enough
      that swapping two adjacent items fails on the word the other line owns.

    `where` names the file or fixture in every message, because the failing case is
    a person reading a diff at 23:00.
    """
    def _count(token: str, sentence: str) -> int:
        word = token.lower().strip(".;,")
        if word not in _STORE_COUNT_WORDS:
            raise AssertionError(
                f"{where}: '{sentence}' states a store count as {token!r}, which is "
                f"neither a digit nor one of the words the guard knows")
        return _STORE_COUNT_WORDS[word]

    for pattern in _STORE_CLAIM_PATTERNS:
        m = pattern.search(description)
        if m is None:
            raise AssertionError(
                f"{where}: the description never states {pattern.pattern!r}, so the "
                f"guard cannot read the count the worker is being handed")
        claimed = _count(m.group(1), m.group(0))
        if claimed != len(report):
            raise AssertionError(
                f"{where}: the description says {m.group(1)} ({claimed}) but the sweep "
                f"prints {len(report)} store lines: "
                f"{[_store_label(l) for l in report]}")

    start = description.find(_STORE_ORDER_ANCHOR)
    if start < 0:
        raise AssertionError(
            f"{where}: no {_STORE_ORDER_ANCHOR!r} enumeration to compare against the "
            f"{len(report)} lines the sweep prints")
    region = description[start + len(_STORE_ORDER_ANCHOR):]
    end = region.find(_STORE_ORDER_TAIL)
    if end < 0:
        raise AssertionError(
            f"{where}: the {_STORE_ORDER_ANCHOR!r} enumeration never closes — no "
            f"{_STORE_ORDER_TAIL!r} after it, so the guard cannot tell where the "
            f"store list ends")
    # Stripped: the enumeration opens as `in this order: 1 task logs`, and item 1 is
    # matched at the start of the region, so the leading space belongs to it.
    region = region[:end].strip()

    items: list[tuple[int, str]] = []
    for m in re.finditer(r"(?:^|; )(\d{1,2})\s+([^;]+)", region):
        items.append((int(m.group(1)), m.group(2).split(",")[0].strip()))
    if not items:
        raise AssertionError(
            f"{where}: {_STORE_ORDER_ANCHOR!r} is followed by no numbered items")
    numbers = [n for n, _ in items]
    if numbers != list(range(1, len(items) + 1)):
        raise AssertionError(
            f"{where}: the enumeration is numbered {numbers} — items must be numbered "
            f"1..{len(items)} in the order the sweep prints them, so an inserted or "
            f"retired store leaves the list self-evidently wrong")
    if len(items) != len(report):
        raise AssertionError(
            f"{where}: the description enumerates {len(items)} stores "
            f"({[label for _, label in items]}) but the sweep prints {len(report)} "
            f"store lines ({[_store_label(l) for l in report]})")

    for (number, label), line in zip(items, report):
        printed = _store_label(line)
        words = printed.split()
        want = {words[0], words[-1]}
        have = set(label.lower().replace("(", " ").replace(")", " ").split())
        missing = want - have
        if missing:
            raise AssertionError(
                f"{where}: item {number} of the description is {label!r} but store "
                f"{number} of the report is {printed!r} — the enumeration is out of "
                f"step with the printed order (missing {sorted(missing)})")
    return items


#: The sentence `main()` prints in place of the two automod store lines when the tree it
#: runs in is not the production checkout — shaped as `automod_rung_refusal` shapes its
#: own, since the report line is the operator's only notice of the refusal.
_REFUSAL_SENTENCE = ("REFUSED: this sweep is running from /somewhere/else/lloyd, not the "
                     "production checkout /home/alansrobotlab/lloyd — no branch or round "
                     "directory was touched")


def _dry_run_report(rs, monkeypatch, capsys, *, refused: bool = False) -> str:
    """`main()`'s whole stdout as a dry run, over the fixture's redirected stores.

    `refused=True` stands in for the one tree this suite cannot itself be: a run
    somewhere that is not the production checkout, where `automod_rung_refusal` declines
    all three automod rungs because a round's worktree shares the live repository's refs.
    The plain `rs` fixture already answers that question *yes* — deliberately, over
    redirected constants, so a node about `sessions/*.json` does not end on exit 2 for a
    branch delete it never asked about — which is what lets the twenty-five lines below be
    produced from `tmp_path` alone: `AUTOMOD_WORK_ROOT` is an empty directory,
    `AUTOMOD_REPO` an empty repository, and the ledger trio absent files, so all three
    rungs are reading a machine that has never run the loop, and the ledger rung has no
    file to archive. This is a dry run, which deletes nothing from any tree by design
    (#1415).
    """
    if refused:
        monkeypatch.setattr(rs, "automod_rung_refusal", lambda tree=None: _REFUSAL_SENTENCE)
    monkeypatch.setattr("sys.argv", ["retention-sweep.py"])
    assert rs.main() == 0
    return capsys.readouterr().out


@pytest.fixture()
def _store_report(rs, monkeypatch, capsys) -> list[str]:
    """The store lines production `main()` prints: thirteen, both automod rungs among them.

    The two stores #1644 added print only where a run is allowed to touch them, so the
    count the skill table and the task description are compared against has to come from
    a run that is — see `_dry_run_report` for what makes that safe here.
    """
    return _store_report_lines(_dry_run_report(rs, monkeypatch, capsys))


def _task79_front_matter(rs) -> tuple[str, str] | None:
    """(front-matter text, description) for task #79, or None if the vault is away.

    Read through the engine's own loader, not a hand-rolled split, because the
    `description` the guard checks has to be the string `_build_task_prompt` puts in
    front of the worker; a second parser here would be a second answer. The path is
    the real vault, not `rs.AUTONOMY_DIR` — that constant is redirected into
    `tmp_path` by the `rs` fixture and holds a synthetic task, and the file under
    test is the one the weekly run is actually dispatched from.
    """
    path = rs.vault_root() / "autonomy" / "79-retention-sweep.md"
    if not path.is_file():
        return None
    parsed = _parse_task_file(path)
    if not parsed or not parsed.get("description"):
        return None
    return path.read_text(encoding="utf-8").split("---\n", 2)[1], parsed["description"]


def test_the_task_description_names_every_store_the_sweep_prints(
        rs, _store_report):
    """#1734 clauses 1–3, at #1835's twelve: the prompt-rendered description and the
    report are one list.

    Task #79's front matter is half of the prompt the weekly worker gets. #1734 caught
    it enumerating nine stores while the sweep printed ten, so the run was instructed,
    in the same turn it was told about ten stores, to report nine lines; #1835 caught
    the same drift a second time, with both sides at ten against twelve printed lines.
    This reads the shipped file through the loader the scheduler uses and compares its
    counts and its order against the lines `main()` printed above — which is why the
    comparison target is the twelve-line `_store_report`, not a number written here.
    """
    fm = _task79_front_matter(rs)
    if fm is None:
        pytest.skip("autonomy/79-retention-sweep.md is not reachable from the vault")
    front, description = fm

    # "nine stores are bounded" is the retired claim; the count words that CONTAIN it
    # are stripped first, as the sibling guard strips its own, because the report's
    # count is nineteen since #2615 added the hold journal and a naive substring check
    # would read that as the stale nine.
    _front = front.lower()
    for _w in ("nineteen", "seventeen", "eighteen", "fourteen", "fifteen", "twenty"):
        _front = _front.replace(_w, "")
    assert "nine" not in _front, (
        "the front matter still says nine somewhere, and the prompt the worker gets "
        "is built from this file: "
        + "; ".join(ln for ln in front.splitlines() if "nine" in ln.lower()))

    items = _assert_description_names_the_reported_stores(description, _store_report,
                                                          "autonomy/79-retention-sweep.md")
    assert len(items) == len(_store_report) == 33, (
        f"the guard compared {len(items)} items against {len(_store_report)} lines")

    # Clause 5 of #1835: the two stores the self-modification loop leaves behind it are
    # enumerated LAST because they print last, and each item carries the words the
    # printed line uses for it — `~/lloyd-work` + `dirs`, `automod/*` + `branches` —
    # since the guard matches item i against the i-th line by first and last word. They
    # sit at items 15 and 16 (0-based 14 and 15) because #2273's turn-row store joined
    # the data-root group as store 12, #2418's pytest basetemp store came next as 13, and
    # #2472's tool-quality store as 14 — three stores hanging off `DATA_ROOT`, all ahead of
    # everything the loop leaves outside it.
    # #2615 took position 11 — the hold journal prints ELEVENTH, under the two
    # workers.db lines it shares the file and the lock with — so every data-root
    # item after it moves up one index.
    assert "pause_journal" in items[10][1] and items[10][0] == 11, items[10]
    assert items[11][0] == 12 and items[12][0] == 13, items[11:]
    assert "voice" in items[12][1] and "rows" in items[12][1], items[12]
    assert "pytest" in items[13][1] and "dirs" in items[13][1], items[13]
    # #2559's store is item 15: the sweep prints it immediately below the pytest line,
    # so the item list carries it there and every item after it moves up one number.
    assert "facts quarantine" in items[14][1], items[14]
    assert items[14][0] == 15, items[14]
    # The reported-only store in the same position rule: it prints with the data-root
    # stores, below the pytest line and above the loop's three, because it is the one line
    # an operator is NOT approving an `--apply` for.
    assert "tool-quality" in items[15][1] and "rows" in items[15][1], items[15]
    assert "~/lloyd-work" in items[16][1] and "dirs" in items[16][1], items[16]
    assert "automod/*" in items[17][1] and "branches" in items[17][1], items[17]
    assert items[16][0] == 17 and items[17][0] == 18 and items[18][0] == 19, items[16:]
    # #2924 adds the ceiling sample store as item 21, printed after #2862's canary at 20,
    # and #3188's capture store takes the last slot as item 22. Appending rather than
    # inserting is what keeps every positional pin above pointing at the store it always
    # named — which is why a store whose shape resembles the loop's three is still appended.
    assert "ceiling" in items[20][1] and "rows" in items[20][1], items[20]
    assert items[20][0] == 21, items[20]
    assert "canary" in items[21][1] and "captures" in items[21][1], items[21]
    assert items[21][0] == 22, items[21]
    # Store 22 was this file's append point, so item 23 is #3209's per-session Bash scratch
    # directory. Its label has to carry the printed label's first and last word and the
    # constant that decides its window — the store has no path in its name to recognise it by,
    # since the directory is `session-cwd/` and nothing else in the report is.
    assert items[22][0] == 23, items[22]
    assert "session" in items[22][1] and "dirs" in items[22][1], items[22]
    assert items[23][0] == 24, items[23]
    # #3499's memory-graph store is the new append point: item 25, printed last, named by
    # the printed label's first and last word (`memory-graph`, `jsonl`) as every append
    # since #2862 has been.
    # #3499's memory-graph store is the new append point: item 25, printed last, named by
    # the printed label's first and last word (`memory-graph`, `jsonl`) as every append
    # since #2862 has been. `items` holds only each item's FIRST comma segment (that is the
    # half the matcher compares to the report), so the window and the hold are asserted
    # against the item's full text, which `_assert_description_names_the_reported_stores`
    # above has already flattened.
    assert items[24][0] == 25, items[24]
    assert "memory-graph" in items[24][1] and "jsonl" in items[24][1], items[24]
    item25 = re.sub(r"\s+", " ", description[description.index("25 memory-graph"):
                                             description.index("Report all")])
    assert "MEMORY_GRAPH_MAX_AGE_DAYS" in item25, (
        "the item names no window, so a reader of the prompt cannot tell what ages")
    assert "MEMORY_GRAPH_PROPOSALS_KEEP" in item25 and "semantic-verdicts-pairs.jsonl" in item25, (
        f"the item states neither the witness floor nor the five held names: {item25}")
    # #3789's safety denial journal is the new append point: item 26, printed last, named by
    # the printed label's first and last word (`safety`, `denials`) as every append since
    # #2862 has been. Its item must name BOTH the window constant and the archive naming:
    # this store's entire promise is that a folded row is readable back out of
    # `denials-archive-<YYYYMM>.jsonl.gz`, and the worker writing the daily report is the
    # reader who has to be able to say where the rows went.
    assert items[25][0] == 26, items[25]
    assert items[26][0] == 27, items[26]
    assert "safety" in items[25][1] and "denials" in items[25][1], items[25]
    # #4205's ceiling report store is the new append point: item 29, printed last, named by
    # the printed label's first and last word (`ceiling`, `files`) like every append since
    # #2862. The worker that runs the sweep writes the daily report from this enumeration, so
    # the item has to carry the three things the line cannot: the constant that decides the
    # window, the `.report.tmp` residue a `*.report` glob never matches (the store's whole
    # second half, and the reason the item would otherwise re-file itself in six months), and
    # the `no ceiling report dir yet` wording that is a bounded-empty state rather than a
    # failure — the same three duties item 25 and item 26 take for their stores.
    assert items[28][0] == 29, items[28]
    assert "ceiling" in items[28][1] and "files" in items[28][1], items[28]
    # The full item text, not `items[28][1]`: the enumerator keeps only the words up to the
    # first comma, which are the label the positional matcher needs, and everything the
    # worker actually reads lives after it — the same slice item25 and item26 take.
    item29 = re.sub(r"\s+", " ", description[description.index("29 ceiling report files"):
                                             description.index("Report all")])
    assert "CEILING_REPORT_MAX_AGE_DAYS" in item29, (
        "the item names no window, so a reader of the prompt cannot tell what ages")
    assert ".report.tmp" in item29, (
        f"the item omits the crash residue the sweep now bounds: {item29}")
    assert "no ceiling report dir yet" in item29, (
        f"the item never says what an absent store prints, which is the one line the worker "
        f"must not report as a failure: {item29}")
    item26 = re.sub(r"\s+", " ", description[description.index("26 safety denials"):
                                             description.index("Report all")])
    assert "SAFETY_DENIALS_ARCHIVE_AGE_DAYS" in item26, (
        "the item names no window, so a reader of the prompt cannot tell what ages")
    assert "denials-archive-" in item26 and ".jsonl.gz" in item26, (
        f"the item does not name the gzip the rows are folded into, which is the one fact a "
        f"report about an archive-only store has to state: {item26}")
    # #3379's temp-scratch store: the item must name its own window constant, the same
    # rule item 21 and item 22 above take. "/tmp" is the FIRST word of the printed label,
    # so it is one of the two words the positional matcher requires — the item cannot be
    # worded without it.
    assert "TMP_SCRATCH_MAX_AGE_DAYS" in items[23][1], (
        f"item 24 of the description does not name the script's window constant: {items[23][1]!r}")
    assert "SESSION_CWD_MAX_AGE_DAYS" in items[22][1], (
        f"item 23's label names no horizon constant, so a worker reading the enumeration "
        f"cannot tell which of the sweep's constants bounds it: {items[22][1]!r}")
    # The three things no OTHER store here has, read from the shipped item's own text (the
    # enumerator's label stops at the first comma): the transcript PAIR that decides whether
    # a directory may go, the root that is never reclaimed — the failure mode where a
    # "bounded" store silently hands every Bash call the server's cwd instead — and the gzip
    # ruling that makes ageing with the transcript behaviour-preserving rather than a loss of
    # reachability. Drop any one and the operator's procedure describes a store that does not
    # exist, which is the drift this node exists to catch.
    item23 = description[description.index("23 session scratch dirs"):
                         description.index("Report all")]
    assert "sessions/<name>.json" in item23, item23
    assert "ONLY" in item23, item23
    assert "THE ROOT IS NEVER REMOVED" in item23, item23
    assert ".json.gz" in item23, item23
    # Clause 2, on the tenth store's own terms: the groundskeeper pair sits where the
    # sweep prints it, between the session spill dirs and `workers.db runs`, and names
    # both files plus the constant that decides its window, so the description says
    # what the line means rather than just how many there are.
    printed_groundskeeper = next(
        i for i, line in enumerate(_store_report) if "groundskeeper" in line)
    number, label = items[printed_groundskeeper]
    assert "groundskeeper" in label.lower(), (
        f"store {number} prints as groundskeeper but the description's item "
        f"{number + 1} is {label!r}")
    # Anchored on the enumeration rather than on the first `"{number} "` anywhere in the
    # description: #4060's 28th store made the opening state the count, and the `8` inside
    # `28 stores are reported` is the same two characters this extractor was hunting for, so
    # an unanchored split handed this node the front matter and reported item 8 missing.
    _region = description[description.index(_STORE_ORDER_ANCHOR) + len(_STORE_ORDER_ANCHOR):]
    _m = re.search(rf"(?:^|; ){number}\s+(.*?)(?=; {number + 1}\s)", _region, re.S)
    assert _m, f"item {number} is not in the description's enumeration: {_region[:120]}"
    item_text = _m.group(1)
    assert "groundskeeper-queue.json" in item_text, item_text
    assert "groundskeeper-writes.jsonl" in item_text, item_text
    assert "GROUNDSKEEPER_QUEUE_MAX_AGE_DAYS" in item_text, item_text
    assert str(rs.GROUNDSKEEPER_QUEUE_MAX_AGE_DAYS) in item_text, item_text
    assert "workers.db" in items[printed_groundskeeper + 1][1], items
    assert "queue" in items[printed_groundskeeper + 2][1].lower(), items


def test_the_store_count_guard_refuses_a_description_that_disagrees_with_the_report(
        _store_report):
    """#1734 clause 4: the guard can fire, in both directions of the drift.

    The real file agrees, which is why a guard over it proves nothing on its own — so
    the same function is run against fixture strings that disagree with the printed
    lines three ways, each the way a real edit gets it wrong. All three raise; the
    unedited fixture does not, which is the control that says the raises are about the
    mismatch and not about the guard's shape.
    """
    labels = [_store_label(line) for line in _store_report]
    # The count word is read off the lines the sweep printed, never written here: this
    # fixture is the control that says the guard's shape is sound, and a control whose own
    # number is hand-copied goes stale in exactly the way it exists to detect (#1835's
    # twelve-line drift reached the fixture too, when the report went from twelve stores to
    # thirteen with #1975's ledger).
    # A spelled count word where one exists, the digit spelling otherwise: 21 has no
    # compound this scanner can read (`_number_words` splits "twenty-one" into TWO counts
    # and returns None), so a fixture that insisted on a word would either raise or plant a
    # number the guard cannot parse. Task 79's real description uses the same digit spelling
    # this line falls back to, which is what keeps the control a control.
    count_word = next((word for word, n in _STORE_COUNT_WORDS.items()
                       if n == len(labels) and not word.isdigit()), str(len(labels)))
    good = (f"The script is the only actor. {count_word} stores are bounded, and the "
            "report names them in this order: "
            + "; ".join(f"{i + 1} {lab}, bounded at the window in the line"
                        for i, lab in enumerate(labels))
            + f". Report all {count_word} lines.")
    _assert_description_names_the_reported_stores(good, _store_report, "control fixture")

    # (a) the #1734 drift itself, one store-count down: the prose says nine where the
    # sweep prints what it prints. Both the control and the lie are stated as a `replace`
    # off the same string, so this fixture cannot keep passing on a stale count of its own
    # if the report grows again.
    nine = good.replace(f"{count_word} stores are bounded", "nine stores are bounded")
    with pytest.raises(AssertionError, match="says nine") as raised:
        _assert_description_names_the_reported_stores(nine, _store_report, "fixture nine")
    assert f"{len(_store_report)} store lines" in str(raised.value), raised.value

    # (b) the same lie on the instruction half only: counts in prose fixed, the
    # sentence the worker obeys left at nine.
    tell_nine = good.replace(f"Report all {count_word} lines", "Report all nine lines")
    with pytest.raises(AssertionError, match="says nine"):
        _assert_description_names_the_reported_stores(tell_nine, _store_report,
                                                      "fixture report-all")

    # (c) the count claimed and the items enumerated disagree: item 8 is dropped and
    # 9/10 left in place, so the numbering itself is the tell.
    dropped = good.replace(f"8 {labels[7]}, bounded at the window in the line; ", "")
    with pytest.raises(AssertionError, match="numbered"):
        _assert_description_names_the_reported_stores(dropped, _store_report,
                                                      "fixture dropped item")

    # (d) and the order half, where every count is right: swapping two adjacent items
    # keeps twelve claimed and twelve enumerated, but puts the queue's words on the runs
    # line.
    swapped = (good.replace(f"9 {labels[8]},", f"9 {labels[9]},")
                   .replace(f"10 {labels[9]},", f"10 {labels[8]},"))
    with pytest.raises(AssertionError, match="out of step"):
        _assert_description_names_the_reported_stores(swapped, _store_report,
                                                      "fixture swapped order")


# ---------------------------------------------------------------------------
# The cadence the skill states, against the cadence the task declares. (#2456)
#
# `_build_task_prompt` (`app/autonomy.py`) splices SKILL.md into the prompt of every
# run of task #79, in the same turn it splices the front-matter description there, so
# the skill's own sentences are instructions the dispatched worker is handed. Four of
# them state THIS sweep's cadence, and all four said `weekly` while
# `autonomy/79-retention-sweep.md` declared `frequency: daily` and logged a run at
# ~05:00Z on six of the seven days to 2026-10-09 — the same drift #2071 caught one
# store over, where a weekly pass could not hold `promotions.jsonl` inside its size
# budget and the sweep kept reporting a clean run. No constant in the script knows how
# often it is run, so the front matter is the only cadence the code has and the skill
# is the only copy a worker or an operator reads: prose is the whole surface, and
# nothing pinned it.
# ---------------------------------------------------------------------------

#: The four sentences that state this sweep's own cadence, each with the cadence word
#: as its one capture group. Each is anchored on the words around the word, never on
#: `weekly` alone, because three other `weekly`s in the file are about something else
#: (`_SKILL_WEEKLY_PROSE`) and a guard that searched the file for the word could not
#: tell the four from the three. Every pattern also has to MATCH: a claim that gets
#: reworded away leaves the guard nothing to compare, which is the same drift quieter.
_SKILL_CADENCE_CLAIMS = (
    # The closing sentence of the front-matter `description:`. It is a folded YAML
    # scalar, so it sits across two physical lines in the file and one phrase in the
    # prompt — which is why grepping this file for `weekly retention sweep` exits 1
    # both before the fix and after it.
    re.compile(r"Use for the (\w+) retention sweep autonomy task"),
    re.compile(r"So the (\w+) sweep cannot silently expire the hand-labeled"
               r" uptake corpus"),
    re.compile(r"a skip on a (\w+) sweep is worth one retry later in the day"),
    re.compile(r"It is no longer the expected (\w+) output"),
)

#: The `weekly` sentences that are NOT this sweep's cadence, quoted in full. A rewrite
#: that flattened them is the mirror error of one that missed a real claim: #2071's
#: first sentence is the ruling that the ledger fold has to run daily and its
#: neighbour is the byte measurement behind that ruling, and the third is the retired
#: groundskeeper survey's own weekly summary — a different subject, in a store nothing
#: sweeps any more.
_SKILL_WEEKLY_PROSE = (
    "Run the promotions-ledger fold **daily**, not weekly",
    "a weekly pass put the peak at 42,748,015 bytes",
    "the survey and the weekly summary",
)


def _task79_frequency(rs) -> str | None:
    """The cadence task #79's own front matter declares, or None if the vault is away.

    Read through `_task79_front_matter`, which reads the file with the engine's own
    `_parse_task_file`, because that word is what `app/autonomy.py`'s frequency table
    turns into `next_run` — a second parser written here would be a second answer.
    """
    front = _task79_front_matter(rs)
    if front is None:
        return None
    m = re.search(r"(?m)^frequency:[ \t]*([^\s#]+)", front[0])
    return m.group(1) if m else None


def _assert_skill_cadence_matches_the_task(skill_text: str, frequency: str,
                                           where: str) -> None:
    """Raise `AssertionError` unless every cadence sentence in `skill_text` says `frequency`.

    One measurement, read both ways. `skill_text` is whitespace-normalised before a
    pattern runs, because the front matter is a folded scalar and the sentence the
    worker reads is spread over two physical lines in the file; the loader joins it the
    same way on its way into the prompt. Matching raw bytes instead would pass on the
    defect: the shipped phrase wraps between `weekly retention` and `sweep autonomy
    task.`, so a check written as one literal string is green before the fix and green
    after it, and so was #2456's own draft of that check.

    The three deliberate `weekly` sentences are required to still be present for the
    other half of the same reason. A guard whose only move is to strike the word would
    have deleted #2071's measurement while reporting the drift fixed, and a check that
    only ever sees agreement proves nothing either — the shape #1734 left behind.
    """
    flat = " ".join(skill_text.split())
    for claim in _SKILL_CADENCE_CLAIMS:
        m = claim.search(flat)
        assert m is not None, (
            f"{where}: no sentence matches {claim.pattern!r}, so the guard has nothing "
            "to compare here. A cadence claim reworded out of existence is the same "
            "drift as one left wrong: the worker is still told a cadence, by whichever "
            "sentence now carries it")
        assert m.group(1) == frequency, (
            f"{where}: the skill calls this a {m.group(1)!r} sweep ({m.group(0)!r}) but "
            f"task #79's front matter declares `frequency: {frequency}` — that word is "
            "what the scheduler turns into `next_run`, and this file is the copy that "
            "goes into the same prompt")
    for prose in _SKILL_WEEKLY_PROSE:
        assert prose in flat, (
            f"{where}: {prose!r} is no longer in the skill. That sentence states a "
            "cadence which is not this sweep's, and the ruling it carries loses its "
            "support when the cadence guard flattens it")


def test_the_skill_calls_the_sweep_by_the_cadence_the_task_declares(rs):
    """#2456 clauses 1-3: the skill's cadence sentences and task #79's `frequency:` agree.

    Both sides are the shipped files, read live: the skill from the vault the sweep
    resolves through `rs.vault_root()`, the cadence from the front matter the scheduler
    dispatches on. That is the pair a 05:00Z run is actually handed, and the only pair
    worth comparing — a fixture here would agree with itself.
    """
    skill = rs.vault_root() / "skills" / "retention-sweep" / "SKILL.md"
    if not skill.is_file():
        pytest.skip(f"the vault skill is not reachable from here: {skill}")
    frequency = _task79_frequency(rs)
    if frequency is None:
        pytest.skip("autonomy/79-retention-sweep.md is not reachable from the vault")

    _assert_skill_cadence_matches_the_task(skill.read_text(encoding="utf-8"), frequency,
                                           "skills/retention-sweep/SKILL.md")


def test_the_cadence_guard_refuses_a_skill_that_disagrees_with_the_task(rs):
    """#2456 clause 4: the cadence guard can fire, in every direction the drift goes.

    The live pair agrees, which is precisely why the node above proves nothing on its
    own — so the same assertion runs against the real text with the word planted back to
    `weekly` in each of the four sentences in turn, then with the front matter flipped to
    `weekly` instead, then with one claim reworded out of the file. All six raise; the
    unedited pair does not, which is the control that says the raises are about the
    mismatch and not about the guard's shape. Every plant is a splice of the live file
    rather than a typed-out copy of it, so none of them can go stale when the prose is
    reworded — the mistake #1835 caught in the store-count fixture.
    """
    skill = rs.vault_root() / "skills" / "retention-sweep" / "SKILL.md"
    if not skill.is_file():
        pytest.skip(f"the vault skill is not reachable from here: {skill}")
    frequency = _task79_frequency(rs)
    if frequency is None:
        pytest.skip("autonomy/79-retention-sweep.md is not reachable from the vault")
    flat = " ".join(skill.read_text(encoding="utf-8").split())
    _assert_skill_cadence_matches_the_task(flat, frequency, "control: the shipped pair")

    def plant(claim: "re.Pattern[str]", word: str) -> str:
        m = claim.search(flat)
        assert m is not None, (
            f"the shipped skill has no {claim.pattern!r} left to plant a lie in, so this "
            "fixture has stopped testing the thing it exists to test")
        return flat[:m.start(1)] + word + flat[m.end(1):]

    # (a) the shipped defect, one sentence at a time: the word back to `weekly` under a
    # `daily` front matter. Four sentences, four raises — a guard that only looked at the
    # description would let the other three drift on their own.
    for claim in _SKILL_CADENCE_CLAIMS:
        with pytest.raises(AssertionError, match=r"a 'weekly' sweep"):
            _assert_skill_cadence_matches_the_task(plant(claim, "weekly"), "daily",
                                                   "fixture weekly claim")

    # (b) the same disagreement read from the other side: the skill keeps the shipped
    # word and the task is what moved. A `weekly` front matter under a `daily` skill is
    # the same lie about the same prompt, and the guard has to see it from both ends.
    with pytest.raises(AssertionError, match=r"a 'daily' sweep"):
        _assert_skill_cadence_matches_the_task(flat, "weekly", "fixture weekly task")

    # (c) the claim reworded away: the sentence stops stating a cadence at all, and a
    # guard that found nothing there could only report agreement.
    m = _SKILL_CADENCE_CLAIMS[0].search(flat)
    gone = (flat[:m.start()] + "Use for the retention sweep autonomy task"
            + flat[m.end():])
    with pytest.raises(AssertionError, match="no sentence matches"):
        _assert_skill_cadence_matches_the_task(gone, frequency, "fixture reworded claim")


# ---------------------------------------------------------------------------
# The seventh rung: the activity logs in the vault's `autonomy/*.md` (#845).
#
# The cap kept the last ACTIVITY_LOG_MAX_ENTRIES entry bullets and reported a
# healthy prune, but it built that list from `- ` bullets only, so a line the
# writer had leaked into the file was in neither set: not an entry the cap could
# count, not a line any branch removed. `autonomy/24-data-pipeline.md` carried 359
# of them through every weekly sweep of that exact file while its own marker
# counted 6,841 entries pruned. So the rung now removes both shapes, and counts
# them apart, because a report of "6,841 entries pruned" about a file that shed
# junk points at failure loops that never happened.
# ---------------------------------------------------------------------------

#: A non-entry line of exactly the kind a multi-line note leaks: continuation text
#: at column 0, so not a bullet. This is the string the live corpus is full of.
BARE_JUNK = "Error output: Check stderr output for details"
#: The other leak shape: a nested bullet, which is a bullet under Markdown's rules
#: and under `lstrip()` — the reading that made the junk unremovable.
INDENTED_JUNK = " - 2026-09-20T07:55Z: nested continuation of one note"


def _entry(n: int) -> str:
    """Entry `n` of a synthetic log, shaped as `autonomy.append_activity_line` writes it.

    Stamped one minute apart and strictly increasing, so "the window kept the
    newest entries" is a check rather than a coincidence of duplicated text, and so
    no two seeds are equal and the collapse at the append site cannot fire inside
    these files.
    """
    hh, mm = divmod(n, 60)
    stamp = f"2026-09-20T{hh:02d}:{mm:02d}:00Z"
    return f"- {stamp}: Run run_24_20260920_{hh:02d}{mm:02d}00 — success (61s)"


def _activity_task(entries: int, *, bare_after: int = 0, bare_between: int = 0,
                   indented_between: int = 0, prior_marker: str = "") -> str:
    """A task body: `## Activity Log` with `entries` bullets, interleaved with the
    junk a note carrying newlines leaves behind.

    `prior_marker` is the line an earlier sweep wrote. Its counts are history the
    new marker carries forward, not something this sweep re-derives.
    """
    head = ["---", "id: 24", "name: Data pipeline", "status: up_next", "---", "",
            "# Data pipeline", "",
            "Overview prose, above the heading, that no sweep may touch.", "",
            "## Activity Log", ""]
    if prior_marker:
        head.append(prior_marker)
    lines = []
    for n in range(entries):
        lines.append(_entry(n))
        lines.extend([BARE_JUNK] * bare_between)
        lines.extend([INDENTED_JUNK] * indented_between)
    lines.extend([BARE_JUNK] * bare_after)
    return "\n".join(head + lines) + "\n"


def _activity_region(path: Path) -> list[str]:
    """Every non-blank line after `## Activity Log`, verbatim.

    The same reading the fleet check uses (`awk NR>heading`, drop blank, drop
    `/^- /`), because that expression is the one that has to fall to zero across
    the live vault — a test that read the file by some other rule could pass on a
    shape the real sweep leaves standing.
    """
    lines = path.read_text(encoding="utf-8").split("\n")
    start = next(i for i, ln in enumerate(lines)
                 if ln.strip().lower() == "## activity log")
    return [ln for ln in lines[start + 1:] if ln.strip()]


def _seed(rs, body: str, name: str = "24-data-pipeline.md") -> Path:
    path = rs.AUTONOMY_TASKS_DIR / name
    path.write_text(body, encoding="utf-8")
    return path


def test_a_sweep_removes_activity_lines_the_entry_cap_cannot_count(rs):
    """Clause 1: one `--apply` sweep removes every non-blank line under the heading
    that is neither an entry bullet nor the prune marker.

    The seed is deliberately *under* the cap — 3 entries, 7 junk lines — because
    that is where the old rung failed loudest: it computed `excess` from entry
    bullets, found none, and `continue`d before reaching anything that removed a
    line, so a file whose only defect was junk was counted clean and left standing.
    Junk has to go whether or not there is also something to prune.
    """
    path = _seed(rs, _activity_task(3, bare_after=4, indented_between=1))
    seeded = _activity_region(path)
    assert len(seeded) == 3 + 4 + 3, f"the seed lost its junk: {len(seeded)}"
    assert len([ln for ln in seeded if not ln.startswith("- ")]) == 7

    files, pruned, dropped = rs.sweep_activity_logs(apply=True)

    assert files == 1, "a file with junk and nothing to prune was skipped"
    after = _activity_region(path)
    assert [ln for ln in after if not ln.startswith("- ")] == [], (
        f"non-entry lines survived the sweep: "
        f"{[ln for ln in after if not ln.startswith('- ')]}")
    # Removing the leak must not remove the log: every real entry survives, in
    # order, and the prose above the heading was never in scope.
    assert [ln for ln in after if ln.startswith("- ") and not ln.startswith("- …")] \
        == [ln for ln in seeded if ln.startswith("- ")]
    assert "Overview prose, above the heading" in path.read_text(encoding="utf-8")
    # The two counts stay apart, and here nothing was pruned: reporting 7
    # "entries" for a file that ran 3 times is the misreport the marker carries.
    assert pruned == 0, f"junk counted as pruned entries: {pruned}"
    assert dropped == 7, f"non-entry lines removed: {dropped}"


def test_an_activity_log_cannot_exceed_its_cap_by_lines_the_cap_ignores(rs):
    """Clause 2: after the sweep, the non-blank lines following the heading are at
    most `ACTIVITY_LOG_MAX_ENTRIES + 1` — the retained entries plus one marker.

    Seeded over the cap *and* seeded with junk, which is the state that made the
    bound a lie: 200 retained entries plus 260 leaked lines is more than twice
    `ACTIVITY_LOG_MAX_ENTRIES`, on a file whose marker said "keeping last 200".
    """
    limit = rs.ACTIVITY_LOG_MAX_ENTRIES
    seeded_junk = (limit + 40) + 20
    path = _seed(rs, _activity_task(limit + 40, bare_after=20, bare_between=1))
    before = _activity_region(path)
    assert len(before) == (limit + 40) + seeded_junk
    assert len(before) > limit + 1, f"the seed is not over the bound: {len(before)}"

    files, pruned, dropped = rs.sweep_activity_logs(apply=True)

    after = _activity_region(path)
    assert files == 1
    assert len(after) <= limit + 1, (
        f"{len(after)} non-blank lines under the heading against a declared bound "
        f"of {limit} entries plus one marker")
    assert pruned == 40, f"entries past the cap: {pruned}"
    assert dropped == seeded_junk, f"non-entry lines removed: {dropped}"
    # And the window is the NEWEST entries: keeping the first 200 would satisfy
    # the size bound while throwing away the point of a rolling log.
    kept = [ln for ln in after if ln.startswith("- ") and not ln.startswith("- …")]
    assert kept == [_entry(n) for n in range(40, limit + 40)], kept[:3]
    assert kept[-1] == _entry(limit + 39)


def test_the_prune_marker_counts_pruned_entries_and_removed_lines_apart(rs):
    """The marker must not report junk as runs, and it stays one line.

    Guidance in the acceptance, pinned anyway, because the marker is the number a
    human reads and it is what made the old report unreadable. The marker carries
    the lifetime totals — what the cap has ever removed, and what has ever been
    recognised as leaked — which is why the fold must round-trip through the suffix
    form rather than drop it and restart at this run's number. The return carries
    what *this* run removed, which is what gets printed beside the other rungs and
    compared against last week's. One marker line, so the bound in clause 2 stays
    `MAX + 1`.
    """
    limit = rs.ACTIVITY_LOG_MAX_ENTRIES
    prior = (f"- … 6764 older entries pruned by retention sweep "
             f"(keeping last {limit}); non-entry lines removed: 12")
    path = _seed(rs, _activity_task(limit + 10, bare_after=5, prior_marker=prior))

    files, pruned, dropped = rs.sweep_activity_logs(apply=True)

    markers = [ln for ln in _activity_region(path) if ln.startswith("- …")]
    assert files == 1
    assert len(markers) == 1, f"markers were not folded into one: {markers}"
    assert markers[0] == (
        f"- … {6764 + 10} older entries pruned by retention sweep "
        f"(keeping last {limit}); non-entry lines removed: {12 + 5}"), markers[0]
    assert (pruned, dropped) == (10, 5), (
        f"the rung must report what this run removed, not the folded history: "
        f"{(pruned, dropped)}")


def test_the_activity_rung_reports_both_numbers_in_dry_run_without_writing(rs):
    """Dry run is what an operator approves `--apply` from, on both halves.

    The bound and the junk rule are new behaviour on a job the operator has run
    weekly for months, so the part that must not change is the promise: the same
    numbers, the file untouched, both shapes named — a dry run that printed only
    the entry count would leave the junk's size unknown before it was deleted.
    """
    path = _seed(rs, _activity_task(3, bare_after=4))

    files, pruned, dropped = rs.sweep_activity_logs(apply=False)

    assert (files, pruned, dropped) == (1, 0, 4), "the dry run counted something else"
    assert path.read_text(encoding="utf-8") == (
        _activity_task(3, bare_after=4)), "a dry run wrote the file"


def test_a_section_below_the_activity_log_is_not_swept(rs):
    """The region the junk rule reads is bounded at the next heading.

    Every live task file happens to end with its Activity Log, so "remove to
    end of file" reads as harmless today. It is not: a file that grows one
    section below its log would have that section's prose deleted as leaked note
    text, by a rung whose stated job is to remove only lines the cap cannot count.
    """
    body = _activity_task(2, bare_after=3) + (
        "\n## Notes\n\nA paragraph of real notes below the log.\n\n"
        "- a bullet in that section\n")
    path = _seed(rs, body)

    files, pruned, dropped = rs.sweep_activity_logs(apply=True)

    text = path.read_text(encoding="utf-8")
    assert files == 1
    assert dropped == 3, f"the sweep reached past the next heading: {dropped}"
    assert "A paragraph of real notes below the log." in text
    assert "- a bullet in that section" in text
    assert BARE_JUNK not in text



# ── #1644: the two automod stores — round worktree homes, and round branches ───
#
# Everything below runs against a fixture git repository and a fixture `~/lloyd-work`,
# and the deletes are real: `git branch -D` here removes a ref that actually exists,
# which is the only honest way to test an irreversible operation whose whole safety
# story is a reachability proof. A mock would keep passing with that proof deleted.

def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=lloyd@example.invalid",
         "-c", "user.name=lloyd", *args],
        capture_output=True, text=True)


def _git_ok(repo: Path, *args: str) -> None:
    r = _git(repo, *args)
    assert r.returncode == 0, f"git {' '.join(args)} failed: {r.stderr[:300]}"


@pytest.fixture
def automod(rs, tmp_path, monkeypatch):
    """A repository to hold round branches, alongside the fixture work root and ledger
    the `rs` fixture already redirected.

    The branch arm needs a real repo and needs it NAMED: `AUTOMOD_REPO` is the one
    constant in this module that a `git branch -D` can be aimed at, and leaving it at
    its default would point every node below at the live checkout's 233 branches.
    `rs` leaves the tree reading as non-production, which is the state every node here
    inherits unless it says otherwise; the refusal is pinned by its own node rather
    than assumed away by this fixture.
    """
    repo = tmp_path / "branch-store"      # not `repo`: `rs` already owns that name
    repo.mkdir()
    _git_ok(repo, "init", "-q", "-b", "main")
    (repo / "file.txt").write_text("first\n")
    _git_ok(repo, "add", "-A")
    _git_ok(repo, "commit", "-q", "-m", "first")
    rs.AUTOMOD_LEDGER.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(rs, "AUTOMOD_REPO", repo)
    return repo


def _say_this_tree_is_production(rs, monkeypatch, tree: Path) -> None:
    """Answer yes to the one question the automod rungs ask before deleting anything:
    is `tree` the production checkout? `rs` already answers it that way for the whole
    file, so this exists for the node that has to answer NO and for prose that says
    which state a node is in.

    Named as a claim rather than left to the fixture on purpose: the refusal node's
    subject is exactly this answer, and a helper that quietly handed it out would leave
    the guard untested while every other node stayed green.
    """
    monkeypatch.setattr(dr, "live_checkout", lambda: tree)
    monkeypatch.setattr(dr, "tree_is_worktree", lambda path: False)


def _settle(rs, rid: str, days: float, event: str = "round_aborted") -> None:
    """One ledger row: the round's NEWEST event happened `days` ago.

    Written the way the ledger writes — `ts` epoch plus `event` plus `round_id` —
    because `_settle_times` reads `ts` and a fixture that invented its own key would
    test the fallback rather than the store.
    """
    with rs.AUTOMOD_LEDGER.open("a") as fh:
        fh.write(json.dumps({"ts": time.time() - days * 86400, "event": event,
                             "round_id": rid}) + "\n")


def _workdir(rs, rid: str, *, size: int = 100, registered_at: Path | None = None) -> Path:
    """`~/lloyd-work/<rid>/home/lloyd` holding `size` bytes, as `worktree.create`
    leaves it.

    The nested `home/lloyd` is not ceremony: it is the path `git worktree list` prints
    for a round, and a flat fixture could not tell a registered round from an
    unregistered one. Pass `registered_at` (the fixture repository) to make that
    registration real rather than described: the directory is created BY
    `git worktree add`, which refuses a path that exists, and both rungs decide
    liveness from what `git worktree list` answers — not from anything this file can
    see.

    Returns `<rid>`'s own directory, the thing the rung is being asked about.
    """
    home = rs.AUTOMOD_WORK_ROOT / rid
    inner = home / "home" / "lloyd"
    if registered_at is not None:
        inner.parent.mkdir(parents=True)
        _git_ok(registered_at, "worktree", "add", "-q", "--detach", str(inner), "main")
    else:
        inner.mkdir(parents=True)
    (inner / "payload.txt").write_text("x" * size)
    return home


def _branch(repo: Path, rid: str, *, landed: bool) -> str:
    """Create `automod/<rid>` at `main`'s tip (landed) or at a commit of its own, and
    return its tip sha.

    `landed=True` is the state the 30-day arm acts on: the tip is an ancestor of
    `main`, the content is already in the tree, and the branch is scaffolding.
    `landed=False` is a refused or aborted round — its tip exists nowhere else, which
    is what the 90-day hold is for.
    """
    if landed:
        _git_ok(repo, "branch", f"automod/{rid}", "main")
        return _git(repo, "rev-parse", f"automod/{rid}").stdout.strip()
    # `git worktree add` creates the directory itself and refuses one that exists, so
    # the attempt's checkout is written INTO the tree git just made.
    work = repo.parent / f"attempt-{rid}"
    _git_ok(repo, "worktree", "add", "-q", "--detach", str(work), "main")
    (work / "attempt.txt").write_text("work that never landed\n")
    _git_ok(work, "add", "-A")
    _git_ok(work, "commit", "-q", "-m", f"{rid}: unlanded attempt")
    tip = _git(work, "rev-parse", "HEAD").stdout.strip()
    _git_ok(repo, "branch", f"automod/{rid}", tip)
    _git_ok(repo, "worktree", "remove", "--force", str(work))
    return tip


def _branches(repo: Path) -> set[str]:
    return set(_git(repo, "for-each-ref", "--format=%(refname:lstrip=2)",
                    "refs/heads/automod/").stdout.split())


def test_both_automod_stores_get_one_line_each_in_both_modes(rs, automod, capsys,
                                                            monkeypatch):
    """Clause 1: one report line per automod store in dry run and in `--apply`, and the
    dry run moves nothing.

    Both modes are asserted against the SAME seeded state in one node, because the
    failure this guards is mode-dependent in two opposite directions: a line printed
    only under `--apply` is invisible to the dry run task #79 shows the operator
    before approving a delete, and a line printed only in dry run reports numbers that
    no run ever acted on.
    """
    _say_this_tree_is_production(rs, monkeypatch, rs._TREE)
    _settle(rs, "SM_RECLAIM", 10)
    _workdir(rs, "SM_RECLAIM")
    _settle(rs, "SM_RECENT", 1)
    _workdir(rs, "SM_RECENT")
    _settle(rs, "SM_HELD", 40)
    _branch(automod, "SM_HELD", landed=False)      # aged, but its tip is nowhere in main
    _settle(rs, "SM_LANDED", 31)
    _branch(automod, "SM_LANDED", landed=True)     # aged AND its tip is inside main

    before_dirs = sorted(p.name for p in rs.AUTOMOD_WORK_ROOT.iterdir())
    before_branches = _branches(automod)
    assert "automod/SM_HELD" in before_branches

    monkeypatch.setattr("sys.argv", ["retention-sweep.py"])
    assert rs.main() == 0, "a dry run must exit 0 (#1415)"
    dry = capsys.readouterr().out
    dirs_line = _store_line(dry, "lloyd-work round dirs")
    branch_line = _store_line(dry, "automod/* branches")
    assert "DRY RUN" in dry
    assert "1 reclaimed" in dirs_line, dirs_line
    assert "1 deleted" in branch_line, branch_line
    assert "1 unreachable held" in branch_line, branch_line
    # The hold is a settled decision, so the line states it (#1837): a weekly report that
    # keeps naming an open item number after the item closed is the alarm that outlives
    # its own retraction, because only the ask is ever reprinted.
    assert "never deleted" in branch_line, branch_line
    assert "#1644" not in branch_line, branch_line
    assert "ruling" not in branch_line.lower(), branch_line
    assert sorted(p.name for p in rs.AUTOMOD_WORK_ROOT.iterdir()) == before_dirs, \
        "a dry run removed a round home"
    assert _branches(automod) == before_branches, "a dry run deleted a branch"

    monkeypatch.setattr("sys.argv", ["retention-sweep.py", "--apply"])
    assert rs.main() == 0, "an `--apply` that was not refused must exit 0"
    applied = capsys.readouterr().out
    assert "1 reclaimed" in _store_line(applied, "lloyd-work round dirs")
    # The same numbers as the dry run above: a store whose dry count and apply count
    # differ, when neither tree changed between them, is a count nobody approved.
    assert _store_line(applied, "automod/* branches") == branch_line, applied
    assert not (rs.AUTOMOD_WORK_ROOT / "SM_RECLAIM").exists()
    assert (rs.AUTOMOD_WORK_ROOT / "SM_RECENT").is_dir()
    surviving = _branches(automod)
    assert "automod/SM_LANDED" not in surviving, (
        "the branch the report counted as deleted is still a ref")
    # The unreachable branch is still there after `--apply` at 40 days: the 30-day arm
    # needs the age AND a tip inside `main`, and this one has only the age.
    assert "automod/SM_HELD" in surviving


def test_a_round_dir_is_reclaimed_at_the_horizon_and_never_while_registered(rs,
                                                                           automod):
    """Clause 2: `~/lloyd-work/<rid>` goes at 7 days after the round's newest ledger
    event, and a directory `git worktree list` names is never removed whatever its age.

    The registered round is seeded 400 days past the horizon deliberately. A guard that
    only has to beat a young directory passes by accident; this one fails the moment
    the age test is weighted above the registration test, because on this state the
    age says `reclaim` and only the registration can say `no`.
    """
    assert rs.WORKTREE_DIR_MAX_AGE_DAYS == 7, "#1037's ruled horizon, as carried by #1644"
    now = time.time()
    _settle(rs, "SM_OVER", 8)
    _workdir(rs, "SM_OVER")
    _settle(rs, "SM_UNDER", 6)
    _workdir(rs, "SM_UNDER")
    # Two live rounds, both far past the horizon, distinguished only by HOW they are
    # live: one is registered in `git worktree list`, the other is the round
    # `current.json` names. Clause 2 names the first and clause 4 the second, and a
    # 400-day-old directory of either kind is a round that exists.
    _settle(rs, "SM_LIVE", 400)
    live = _workdir(rs, "SM_LIVE", registered_at=automod)
    _settle(rs, "SM_IN_FLIGHT", 400)
    in_flight = _workdir(rs, "SM_IN_FLIGHT")
    rs.AUTOMOD_CURRENT.write_text(json.dumps({"round_id": "SM_IN_FLIGHT",
                                             "branch": "automod/SM_IN_FLIGHT"}))

    counted = rs.sweep_automod_worktrees(apply=False, now=now, repo=automod)
    assert counted["reclaimed"] == 1, counted
    assert counted["young"] == 1 and counted["registered"] == 1, counted
    assert counted["live"] == 1, counted
    assert counted["bytes"] == 100, (
        "only the due round's bytes count as freed; counting the registered one would "
        "overstate what `--apply` gives back")
    assert (rs.AUTOMOD_WORK_ROOT / "SM_OVER").is_dir(), "a dry run deleted"

    out = rs.sweep_automod_worktrees(apply=True, now=now, repo=automod)
    assert out["reclaimed"] == 1 and out["failed"] == 0, out
    assert not (rs.AUTOMOD_WORK_ROOT / "SM_OVER").exists()
    assert (rs.AUTOMOD_WORK_ROOT / "SM_UNDER").is_dir()
    assert (live / "home" / "lloyd" / "payload.txt").is_file(), (
        "a registered worktree is a round that exists, whatever the ledger says")
    assert in_flight.is_dir(), (
        "the round current.json names is mid-flight: its worktree is where the gate is "
        "running, and reclaiming it would destroy the round in progress")
    assert out["registered"] == 1 and out["live"] == 1, out


def test_a_round_dir_with_no_ledger_row_is_never_deleted_and_is_named(rs, capsys,
                                                                     monkeypatch,
                                                                     automod):
    """Clause 3: no `promotions.jsonl` row means the round cannot be dated, so the
    directory is kept and its count gets its own words in the report line.

    `SM_20260920_105946` is the measured case #1644 cites: 27 MB on disk and zero rows
    in the ledger, which is why the skip has to be a named number. Both halves are
    asserted, because the failure has two halves: deleting these directories would
    destroy the only local record of a round the sweep cannot date, and reporting
    `0 reclaimed` with no further word would read to task #79 as "nothing is due" —
    the zero-denominator class this file keeps being called back for.
    """
    _say_this_tree_is_production(rs, monkeypatch, rs._TREE)
    now = time.time()
    _settle(rs, "SM_DATED", 10)
    _workdir(rs, "SM_DATED")
    orphan = _workdir(rs, "SM_20260920_105946")     # no ledger row, as in the field
    scratch = _workdir(rs, "SM_TEST")               # the loop's own scratch directories
    _backdate(orphan, 30)
    _backdate(scratch, 30)

    # The report line first, from a dry run: after an `--apply` the dated round is gone
    # and the line correctly says `0 reclaimed`, which is not the number this node is
    # about. One state per observation, so neither mode can be graded off the other's.
    monkeypatch.setattr("sys.argv", ["retention-sweep.py"])
    assert rs.main() == 0
    line = _store_line(capsys.readouterr().out, "lloyd-work round dirs")
    assert "2 no ledger row" in line, line
    assert "1 reclaimed" in line, line

    out = rs.sweep_automod_worktrees(apply=True, now=now, repo=automod)
    assert out["reclaimed"] == 1 and out["untracked"] == 2, out
    assert orphan.is_dir() and scratch.is_dir(), "a round that cannot be dated was deleted"
    assert not (rs.AUTOMOD_WORK_ROOT / "SM_DATED").exists()


# --------------------------------------------------------------------------------------
# #2099: the NON-round half of `~/lloyd-work`, which had no window at all.
#
# `_workdir` above builds the round layout (`<rid>/home/lloyd/`) because that is the path
# `git worktree list` prints for a round. The residue this store is actually made of is not
# that shape, so the nodes below seed it with `_scratchdir` instead: a flat directory with a
# payload, aged by its own mtime, registered only when the node says so.
# --------------------------------------------------------------------------------------


def _scratchdir(rs, name: str, *, size: int = 100, days: float | None = None,
                registered_at: Path | None = None) -> Path:
    """A non-round `~/lloyd-work/<name>` entry, as #2099 measured it.

    Flat on purpose: `cand-1914`, `cand2-1914` and `review-1914-clean` are `cp -a` copies of
    the tree with no `.git` entry at all, which is why `git worktree prune` cannot reach them
    and why reusing `_workdir` here would seed a round home dressed up as scratch. Pass
    `registered_at` to seed the one exception on the live box — `base1961`, a plainly-named
    directory that IS a registered detached worktree — and the directory is created BY
    `git worktree add`, the only way that fact becomes something the rung can read.

    `days` ages the entry's OWN mtime, which is the clock
    `sweep_automod_worktrees` reads for a name with no ledger row.
    """
    entry = rs.AUTOMOD_WORK_ROOT / name
    if registered_at is not None:
        _git_ok(registered_at, "worktree", "add", "-q", "--detach", str(entry), "main")
        # Untracked ON PURPOSE, because a `check-$` a test run leaves behind is full of
        # untracked files and plain `git worktree remove` refuses those ("contains
        # untracked files (use 'force' if sure)") — which is why the call passes `--force`.
        # What the flag is NOT is the safety net, and no node here pretends it is: with
        # `--force` dropped from the call, `-k registration` stays green, because a git
        # refusal falls through to the `rmtree` and the count comes from a fresh
        # `git worktree list` either way. That re-list is what the nodes assert.
        (entry / "payload.txt").write_text("x" * size)
    else:
        entry.mkdir(parents=True)
        (entry / "payload.txt").write_text("x" * size)
    if days is not None:
        _backdate(entry, days)
    return entry


def test_a_non_round_dir_is_reclaimed_at_the_scratch_horizon_and_kept_inside_it(rs,
                                                                               automod):
    """Clause 1: an entry with no ledger row, no registration and no live round is bounded
    by an mtime window, and the SAME entry inside the window is kept.

    Two directories, identical but for their age — 8 days against 6, around the horizon the
    constant names — because the failure this node is about is one-sided: a window that only
    ever keeps makes the store unbounded again (the state at triage: 18,287 MiB counted
    `not a round id` and kept with no window at all), and a window that only ever deletes
    takes a copy somebody made yesterday. Both halves are asserted on the same state, and
    the dry run is asserted first so the apply below cannot be graded off a filesystem the
    dry run already changed.

    The horizon is asserted equal to the round one, not merely close: the ordering argument
    for that number is that a settled round home carries a ledger row dating it and is still
    kept only 7 days as forensics, so an entry with no row has a weaker claim, never a
    stronger one.
    """
    assert rs.SCRATCH_DIR_MAX_AGE_DAYS == rs.WORKTREE_DIR_MAX_AGE_DAYS == 7, (
        "#2099's window is the same order as #1037's round horizon, on the argument in "
        "the constant's own comment")
    now = time.time()
    over = _scratchdir(rs, "cand-1914", days=8)
    under = _scratchdir(rs, "review-1914-clean", days=6)

    counted = rs.sweep_automod_worktrees(apply=False, now=now, repo=automod)
    assert counted["reclaimed"] == 1 and counted["reclaimed_scratch"] == 1, counted
    assert counted["reclaimed_rounds"] == 0, (
        f"nothing here is a round, so the round window must report nothing: {counted}")
    assert counted["scratch_kept"] == 1, counted
    assert counted["bytes"] == 100, (
        "only the due entry's bytes count as freed, or the report overstates what "
        "`--apply` gives back")
    assert over.is_dir(), "a dry run deleted a scratch directory"

    out = rs.sweep_automod_worktrees(apply=True, now=now, repo=automod)
    assert out["reclaimed"] == 1 and out["failed"] == 0, out
    assert not over.exists(), (
        "an 8-day-old entry with no ledger row, no registration and no live round was kept "
        "— which is the unbounded store #2099 was filed against")
    assert under.is_dir(), (
        "a 6-day-old entry, inside the window, was deleted")


def test_the_liveness_rails_are_asked_of_a_non_round_name_too(rs, automod, capsys,
                                                             monkeypatch):
    """Clause 2: `git worktree list` and `current.json` are consulted for EVERY name.

    This is the half the old code got wrong in the dangerous direction. `base1961` is a
    registered detached worktree on the live box and is not `SM_`-prefixed, so the prefix
    test counted it `not a round id` and never reached the registration rail — the report
    line's `0 registered` was false as a statement about the root. Once a window exists on
    that path, the same short-circuit stops being merely misleading and becomes a `rmtree`
    over a checkout git still believes in.

    The live round is seeded 400 days old, far outside every window in this store, so the
    ONLY thing that can keep it is the rail it is named for: age says delete here, and a
    node that passes on a young fixture would prove nothing. The registered entry sits
    inside `REGISTERED_DIR_MAX_AGE_DAYS` for the same node's own question — #3003 made a
    registered non-round checkout reclaimable past that window, so what this node pins is
    that BOTH rails are consulted for a non-round name before the age window is, and the
    age itself is not what is doing the keeping. Its companion,
    `test_a_registered_non_round_dir_is_reclaimed_past_the_registration_window_and_kept_inside_it`,
    owns the window. The `not_a_dir` count is asserted zero as well — that bucket is where
    the prefix test used to put them, and a non-zero count is the short-circuit still
    being there.
    """
    _say_this_tree_is_production(rs, monkeypatch, rs._TREE)
    now = time.time()
    # Inside the registration window #3003 opened: this node pins the ORDER of the
    # rails, and a registered non-round entry that is also past that window is now
    # reclaimed, which is the other node's subject. The live round has no window at
    # all, so it stays at 400 days — age cannot be what keeps it.
    registered = _scratchdir(rs, "base1961", registered_at=automod, days=1)
    rs.AUTOMOD_CURRENT.write_text(json.dumps({"round_id": "cand-in-flight",
                                              "branch": "automod/cand-in-flight"}))
    in_flight = _scratchdir(rs, "cand-in-flight", days=400)

    # The buckets on the report line first, from a dry run, then the rails from `--apply`.
    monkeypatch.setattr("sys.argv", ["retention-sweep.py"])
    assert rs.main() == 0
    line = _store_line(capsys.readouterr().out, "lloyd-work round dirs")
    assert "1 registered" in line and "1 live round" in line, line

    out = rs.sweep_automod_worktrees(apply=True, now=now, repo=automod)
    assert out["registered"] == 1 and out["live"] == 1, out
    assert out["reclaimed"] == 0 and out["reclaimed_scratch"] == 0, out
    assert out["not_a_dir"] == 0, (
        f"a non-round directory landed in the bucket the prefix test used to short-circuit "
        f"into, before either rail was consulted: {out}")
    assert registered.is_dir(), (
        "`git worktree list` names this directory and the sweep removed it anyway")
    assert in_flight.is_dir(), (
        "`current.json` names this round and the sweep removed its home anyway")
    assert "base1961" in _git(automod, "worktree", "list").stdout, (
        "the fixture did not actually register the directory this node says is "
        "registered, so the rail above was never being asked of anything")


def test_the_unrowed_round_rail_outranks_the_scratch_window_at_any_age(rs, automod,
                                                                      capsys, monkeypatch):
    """Clause 3: #1644's clause-3 rail is UNCHANGED, and the new window does not reach it.

    The risk #2099 introduces is exactly this: a window on the path that used to say
    "not a round, keep forever" is one `elif` away from also applying to `SM_`-prefixed
    directories the ledger cannot date. So the two entries that must survive are seeded at
    400 days, 57x the window, and the third entry — a non-round dir of the SAME age, which
    has no row by construction rather than by accident — is reclaimed on the same call. One
    state, three entries, opposite outcomes: that is what makes a node that cannot fail
    impossible here.

    `SM_20260920_105946` is the measured case (27 MB, zero ledger rows). `-drill` is
    `rehearse.py:133`'s spelling, which is `SM_`-prefixed with no row of its own and so
    falls under this rail today; whether it should join the window is the ruling #2099 owes,
    and this node pins the current ruling rather than choosing a new one.
    """
    _say_this_tree_is_production(rs, monkeypatch, rs._TREE)
    now = time.time()
    unrowed = _workdir(rs, "SM_20260920_105946")
    drill = _workdir(rs, "SM_20260920_105946-drill")
    scratch = _scratchdir(rs, "whatever-42", days=400)
    _backdate(unrowed, 400)
    _backdate(drill, 400)

    monkeypatch.setattr("sys.argv", ["retention-sweep.py"])
    assert rs.main() == 0
    line = _store_line(capsys.readouterr().out, "lloyd-work round dirs")
    assert "2 no ledger row" in line, (
        f"the `no ledger row` count is the words #1644 clause 3 reports in, and they are "
        f"gone from the line: {line}")
    assert "1 reclaimed" in line and "1 scratch" in line, line

    out = rs.sweep_automod_worktrees(apply=True, now=now, repo=automod)
    assert out["untracked"] == 2, out
    assert out["reclaimed"] == 1 and out["reclaimed_scratch"] == 1, out
    assert out["reclaimed_rounds"] == 0, out
    assert unrowed.is_dir() and drill.is_dir(), (
        "an SM_-prefixed directory with no promotion-ledger row was deleted at 400 days — "
        "clause 3 of #1644 says its age is unknowable, so it is never a candidate")
    assert not scratch.exists(), (
        "the same rung kept a non-round entry of the same age, so the two rails have been "
        "merged into one and #1644's ruling is now deciding #2099's store too")


def test_the_scratch_window_cares_what_an_entry_is_not_what_it_is_called(rs, automod):
    """Clause 4: no hand-written spelling list is part of the decision.

    Four entries, all 8 days old, none of which any pattern list would have covered in
    advance: `cand-1914` and `review-1914-clean` are the spellings the item suggested
    allowlisting, `review_1914` is the underscore `review_tools.py:136` actually writes, and
    `whatever-42` is the one that defeats an allowlist outright — no code in the tree creates
    the three 6 GiB dirs found at triage (they are ad-hoc `cp -a` copies), so no list
    enumerates the next spelling. All four go. Add a name filter to the rung and
    `whatever-42` survives this node red, which is why the assertion is on the count and on
    each directory, not on the source text.
    """
    now = time.time()
    entries = [_scratchdir(rs, name, days=8) for name in
               ("cand-1914", "cand2-1914", "review-1914-clean", "review_1914",
                "whatever-42")]

    out = rs.sweep_automod_worktrees(apply=True, now=now, repo=automod)
    assert out["reclaimed"] == len(entries), out
    assert out["reclaimed_scratch"] == len(entries), out
    assert out["reclaimed_rounds"] == 0 and out["scratch_kept"] == 0, out
    assert out["bytes"] == 100 * len(entries), (
        f"every seeded entry holds 100 bytes, so the freed total is the entry count times "
        f"that: {out}")
    for entry in entries:
        assert not entry.exists(), (
            f"{entry.name} was kept, which is what a name filter looks like from here")


def test_the_scratch_outcome_is_its_own_count_and_a_dry_run_deletes_nothing(rs, automod,
                                                                           capsys,
                                                                           monkeypatch):
    """Clause 5: the line names aged scratch as its own number, and one state prints one
    line whatever mode asked for it.

    Three counts have to stay distinguishable on one line, because the whole reason the
    store read as bounded while it was not is that one bucket covered all three: two aged
    scratch dirs (`2 scratch` inside the reclaimed split), one young scratch dir
    (`1 scratch <7d` among the kept), and two entries this rung never touches — a plain file
    and a symlink — which are the only things `not a directory` is now about. The retired
    wording `not a round id` is asserted GONE: it was the catch-all that reported 18 GiB as
    kept-forever residue, and a line that still carries it has folded scratch back into it.

    The dry run asserts the directory list is byte-for-byte unchanged, and then the SAME
    state goes through `--apply` and must print the identical line — the equality is only
    meaningful because the dry run provably moved nothing.
    """
    _say_this_tree_is_production(rs, monkeypatch, rs._TREE)
    aged_a = _scratchdir(rs, "cand-1914", days=8)
    aged_b = _scratchdir(rs, "mut-review-1879", days=9)
    young = _scratchdir(rs, "restore-tmp", days=1)
    (rs.AUTOMOD_WORK_ROOT / "c3_probe.py").write_text("pass\n")
    (rs.AUTOMOD_WORK_ROOT / "restore-hf").symlink_to(aged_a)
    before = sorted(p.name for p in rs.AUTOMOD_WORK_ROOT.iterdir())

    monkeypatch.setattr("sys.argv", ["retention-sweep.py"])
    assert rs.main() == 0, "a dry run must exit 0"
    dry_line = _store_line(capsys.readouterr().out, "lloyd-work round dirs")
    assert "2 reclaimed (0 round home, 2 scratch)" in dry_line, dry_line
    assert "1 scratch <7d" in dry_line, dry_line
    assert "2 not a directory" in dry_line, dry_line
    assert "not a round id" not in dry_line, (
        f"aged scratch is once again inside the catch-all that made this store read as "
        f"bounded: {dry_line}")
    assert sorted(p.name for p in rs.AUTOMOD_WORK_ROOT.iterdir()) == before, (
        "a dry run deleted something")

    monkeypatch.setattr("sys.argv", ["retention-sweep.py", "--apply"])
    assert rs.main() == 0
    applied = capsys.readouterr().out
    assert _store_line(applied, "lloyd-work round dirs") == dry_line, (
        "the dry-run line the operator approved and the apply line that acted on it are "
        "different numbers")
    assert not aged_a.exists() and not aged_b.exists(), applied
    assert young.is_dir(), applied
    assert (rs.AUTOMOD_WORK_ROOT / "c3_probe.py").is_file(), applied
    assert (rs.AUTOMOD_WORK_ROOT / "restore-hf").is_symlink(), (
        "a symlink is not a directory and this rung never touches it, even when its target "
        "has just been reclaimed")


def test_a_registered_non_round_dir_is_reclaimed_past_the_registration_window_and_kept_inside_it(
        rs, automod, capsys, monkeypatch):
    """Clauses 1 and 2 together: #3003 bounds what #2099 left unbounded.

    `tests/conftest.py:246-248` tells every agent that runs the suite to `git worktree
    add --detach ~/lloyd-work/check-$$ … and git worktree remove it after`, and the
    second half of that sentence is the half nobody completes: at filing the rung printed
    `0 reclaimed … 36 registered`, and `git -C ~/lloyd worktree list` named 38 linked
    worktrees totalling 3,191 MiB, 12 to 18 days old. `prune_orphans`
    (`automod/worktree.py:422-426`) could not reach one of them either — it only
    deregisters a worktree whose directory is ALREADY gone, so `git worktree prune
    --dry-run --verbose` printed nothing over all 38. The two rails excluded each
    other's case exactly: the registered rail answered before the age window, and the
    age window only ever saw unregistered names.

    One node seeds both sides of the new horizon, because the two halves are one
    statement: an 8-day-old forgotten checkout goes, a 1-day-old one stays and is counted
    `registered`. A rule that deleted everything passes a delete-only assertion, and a
    rule that deleted nothing passes a keep-only one, so only the pair pins the window.
    """
    _say_this_tree_is_production(rs, monkeypatch, rs._TREE)
    now = time.time()
    due = _scratchdir(rs, "check-2882", days=8, registered_at=automod)
    inside = _scratchdir(rs, "chk2245", days=1, registered_at=automod)
    assert rs._names_registered(due, rs._registered_worktrees(automod)), \
        "the fixture did not register a worktree git can see"

    dry = rs.sweep_automod_worktrees(apply=False, now=now, repo=automod)
    assert dry["reclaimed"] == 1 and dry["deregistered"] == 1, (
        f"a dry run must count the pending deregistration as the reclaim it is, the way "
        f"the scratch rail counts a due entry, not file it under `kept:`: {dry}")
    assert due.is_dir() and inside.is_dir(), (
        f"a dry run DELETED something: due={due.exists()} inside={inside.exists()}")

    out = rs.sweep_automod_worktrees(apply=True, now=now, repo=automod)
    assert out["reclaimed"] == 1 and out["deregistered"] == 1 and out["failed"] == 0, out
    assert out["reclaimed_rounds"] == 0 and out["reclaimed_scratch"] == 0, (
        f"taking a registration down is neither existing window's decision: {out}")
    assert out["registered"] == 1, (
        f"the 1-day entry must be kept and counted `registered`: {out}")
    assert not due.exists(), (
        "a registered non-round dir 8 days old was kept, which is the held-forever rail "
        "#3003 was filed against")
    assert inside.is_dir(), (
        f"an entry inside the {rs.REGISTERED_DIR_MAX_AGE_DAYS}-day window went while its "
        "producer may still be running")
    # Clause 2's first half: the registration went WITH the directory.
    left = rs._registered_worktrees(automod)
    assert not rs._names_registered(due, left), (
        f"`git worktree list` still names the reclaimed path — the dangling registration "
        f"a bare rmtree leaves: {sorted(left)}")
    assert rs._names_registered(inside, left), (
        "the kept entry lost its registration while keeping its directory")


def test_the_registration_removal_leaves_no_admin_dir_behind(rs, automod, capsys,
                                                             monkeypatch):
    """Clause 2 at git's own level, where a bare `rmtree` is caught by evidence.

    `.git/worktrees/<name>/` IS the registration. A `shutil.rmtree` of the working tree
    frees the bytes, reports the freed megabytes, and leaves that admin directory, so the
    NEXT `git worktree list` names a tree that is not on disk — a store that looks bounded
    while the repo's own inventory is wrong. `git worktree prune` would clear it one sweep
    too late, after the report has already been read. So this node asks git twice: the
    path must be gone from `git worktree list --porcelain`, and the admin directory must
    have gone with it.
    """
    _say_this_tree_is_production(rs, monkeypatch, rs._TREE)
    now = time.time()
    due = _scratchdir(rs, "owed2016", days=9, registered_at=automod)
    admin = automod / ".git" / "worktrees" / due.name
    assert admin.is_dir(), (
        "the fixture's `git worktree add` left no admin dir, so this node would prove "
        "nothing about the thing it is checking")

    out = rs.sweep_automod_worktrees(apply=True, now=now, repo=automod)
    assert out["deregistered"] == 1 and out["failed"] == 0, out
    assert not due.exists(), "the directory survived a reported deregistration"
    porcelain = subprocess.run(["git", "-C", str(automod), "worktree", "list",
                                "--porcelain"], capture_output=True, text=True,
                               check=True).stdout
    assert str(due) not in porcelain, f"git still names the reclaimed path: {porcelain!r}"
    assert not admin.exists(), (
        f"bytes freed, registration left behind at {admin} — exactly what clause 2 "
        "forbids, and what the next `git worktree list` would report as a missing tree")
    assert (automod / "file.txt").is_file(), (
        "removing a linked worktree touched the main working tree")


def test_the_registration_window_never_outranks_the_round_rails(rs, automod, capsys,
                                                                monkeypatch):
    """Clause 3: what a registration is LOAD-BEARING for stays at any age.

    Both entries are seeded 400 days old — far outside `REGISTERED_DIR_MAX_AGE_DAYS` — so
    age says delete both and only a rail can keep them: the home `current.json` names,
    and an `SM_` home the ledger can date. That round case is the one this store cannot
    afford to get wrong: removing a registered round home while its round is gated or
    landing is the destruction #2099's clause 5 was written to make unreachable, and a
    window added for forgotten `check-*` dirs must not reopen it.

    The protection is on the resolved PATH, never on a basename or an admin-dir name:
    `~/lloyd/.git/worktrees/` holds a directory literally named `lloyd`, and it belongs to
    an out-of-tree checkout rather than to the main working tree (which has no admin dir at
    all), so a rule keyed to registration NAMES would aim at the wrong tree.
    """
    _say_this_tree_is_production(rs, monkeypatch, rs._TREE)
    now = time.time()
    rs.AUTOMOD_CURRENT.write_text(json.dumps({"round_id": "SM_LIVE",
                                              "branch": "automod/SM_LIVE"}))
    live = _workdir(rs, "SM_LIVE", registered_at=automod)
    settled = _workdir(rs, "SM_SETTLED", registered_at=automod)
    _settle(rs, "SM_SETTLED", days=400)
    _backdate(live, 400)
    _backdate(settled, 400)
    before = sorted(rs._registered_worktrees(automod))
    assert rs._names_registered(live, before) and rs._names_registered(settled, before), \
        "the fixtures did not register worktrees the rung can see"

    out = rs.sweep_automod_worktrees(apply=True, now=now, repo=automod)
    assert out["live"] == 1, (
        f"the round `current.json` names did not land in the `live round` bucket: {out}")
    assert out["deregistered"] == 0 and out["reclaimed"] == 0, (
        f"the registration window outranked a rail: {out}")
    assert out["registered"] == 1, (
        "the settled round's home belongs in `registered`, because this store asks the "
        "registered rail BEFORE it reads the ledger for any name — so it is the "
        "registration, not its 400-day settle row, that is keeping it here. The row is "
        "what dates the same home once it is deregistered, which is #1644 clause 3's own "
        f"node's subject, not this line's: {out}")
    assert live.is_dir(), (
        "the live round's home was removed — a round that was gating or landing lost its "
        "tree, which is the destruction #2099 clause 5 forbids")
    assert settled.is_dir(), (
        "a settled round's forensic home was removed while its registration held it")
    assert sorted(rs._registered_worktrees(automod)) == before, (
        "the sweep deregistered something it never removed")
    assert (automod / "file.txt").is_file() and (rs._TREE / "scripts").is_dir(), (
        "the main working tree was touched")


def test_the_registration_outcome_is_its_own_count_and_one_state_prints_one_line(
        rs, automod, capsys, monkeypatch):
    """Clause 4: a `0 reclaimed` says WHY, and the mode must not change the answer.

    The line #2099 shipped put every registered entry in one bucket meaning "held by a
    rail forever", so nothing on it distinguished a store working as designed from one
    where a forgotten checkout had simply never been bounded — which is how 3,191 MiB sat
    there reporting a clean sweep. The new outcome therefore gets its own named number
    beside the existing kept counts, and one state prints one line whatever mode asked:
    the dry run and the `--apply` over an identical store print the SAME line: the
    pending deregistration is already counted as `1 reclaimed (0 round home, 0 scratch,
    1 deregistered)` while the directory is still on disk. `reclaimed` means "removed
    (--apply) or due for removal (dry run)" in this rung's own key list, which is how the
    scratch rail and `_branch_line` already read it, and a pending delete that only shows
    up AFTER it happened cannot inform the mode whose whole job is showing an operator
    what they are about to approve. The count is a value inside the reclaimed split, not
    a twelfth automod line: a new line would move this file's 22-line production census
    and its 19-line refused census for no operator gain.
    """
    _say_this_tree_is_production(rs, monkeypatch, rs._TREE)
    now = time.time()
    due = _scratchdir(rs, "check-9999", days=8, registered_at=automod)
    monkeypatch.setattr("sys.argv", ["retention-sweep.py"])

    dry = rs.sweep_automod_worktrees(apply=False, now=now, repo=automod)
    assert rs.main() == 0                       # argv says dry run
    dry_line = _store_line(capsys.readouterr().out, "lloyd-work round dirs")
    assert "1 reclaimed (0 round home, 0 scratch, 1 deregistered)" in dry_line, dry_line
    assert dry["reclaimed"] == 1 and dry["deregistered"] == 1, dry
    assert due.is_dir(), f"a dry run deleted the worktree it was only reporting: {due}"

    out = rs.sweep_automod_worktrees(apply=True, now=now, repo=automod)
    applied = rs._worktree_line(out)
    assert applied == dry_line, (
        f"one state, one line — the dry run and `--apply` over an identical store must "
        f"not disagree, or the dry-run line is not an approval prompt:\n  dry:     "
        f"{dry_line}\n  applied: {applied}")
    assert out["deregistered"] == 1 and out["reclaimed"] == 1 and out["failed"] == 0, out
    assert not due.exists(), (
        "the entry the dry run reported as due was not reclaimed by `--apply`")
    assert "FAILED" not in applied, applied


# ---------------------------------------------------------------------------
# The credential rail on `~/lloyd-work`'s LOOSE files (#4463).
#
# `~/lloyd-work/dwproof-agg-info.json`: 317 B, mode 644, carrying a value byte-equal
# to the live aggregator request credential. `GET http://127.0.0.1:56223/state`
# answers 401 with no header and 200 with that file's value in
# `X-Lloyd-Aggregator-Token`, so the copy is live, not expired — and
# `agent_mcp/aggregator_auth.py:17-21` is what makes it worth having: the grant gate
# is a PreToolUse hook upstream of that process, plan mode only removes tools from the
# advertised list, and the bench/eval sandbox keys on a session id a caller simply
# omits. An out-of-band request carrying the secret therefore skips every gate the
# harness owns.
#
# Nothing reaped it, because this rung never saw it: a non-directory returns
# `not_a_dir += 1; continue` ABOVE both age cutoffs, so a loose file under the work
# root is untouched at any age. The rail below therefore TIGHTENS AND NEVER DELETES.
# This store is where other sessions leave in-flight patches, probe scripts and logs;
# a sweep that began deleting loose files in order to fix one leaked credential would
# be the worse bug. Every node here points `LLOYD_MCP_TOKEN_FILE` at a fixture file,
# so none of them reads or touches the live credential — the item's clause 5 rules
# that file out of scope, mode 600 and unchanged hash prefix.
# ---------------------------------------------------------------------------

def _mode(path: Path) -> int:
    """`path`'s permission bits, the way the assertions below read them."""
    return path.stat().st_mode & 0o777


def _agg_credential(tmp_path, monkeypatch, token: str) -> Path:
    """A credential file the aggregator's own resolver will find, and nothing else.

    `LLOYD_MCP_TOKEN_FILE` is the knob `agent_mcp.aggregator_auth.token_path` reads, so
    setting it is both the isolation and the thing clause 4 asks for: a fixture that
    invented its own environment name would leave the sweep free to keep restating the
    production location.
    """
    path = tmp_path / "agg-state" / "credential"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(token + "\n", encoding="utf-8")   # the file's own shape: value + \n
    path.chmod(0o600)
    monkeypatch.setenv(AGG_TOKEN_FILE_ENV, str(path))
    return path


def _leaky_scratch(rs, *, token: str, header: bool = True,
                   name: str = "dwproof-agg-info.json") -> Path:
    """A loose work-root file in the shape of the measured leak, left at mode 0644.

    Both spellings the real emitter wrote — the credential inside a `headers` map under
    the header's own name, and again flat under `token_env` — because
    `~/lloyd-work/dwproof-agg-driver.py:19` used `write_text(json.dumps(info))` with no
    `chmod`, which is where the 644 came from. `header=False` drops the literal, which
    leaves the credential value as the only possible match.
    """
    body = {"url": "http://127.0.0.1:56223", "token_env": token}
    if header:
        body["headers"] = {AGG_AUTH_HEADER: token}
    path = rs.AUTOMOD_WORK_ROOT / name
    path.write_text(json.dumps(body, indent=2), encoding="utf-8")
    path.chmod(0o644)
    return path


def test_a_loose_file_carrying_the_credential_is_tightened_and_counted(rs, automod,
                                                                      tmp_path,
                                                                      monkeypatch):
    """Clause 1: a top-level non-directory entry whose bytes carry the credential is
    set to mode 0600 under `--apply` and reported as its own bucket.

    The fixture carries BOTH needles (the header literal and the credential), like the
    file this item filed, so a matcher that implemented only one half still fails
    nothing here — the two halves are pinned apart in
    `test_the_credential_is_resolved_by_the_aggregators_own_resolver` (value only) and
    `test_an_unreadable_credential_file_falls_back_to_the_header_literal` (literal
    only). `not_a_dir` still counts the entry: the rung did not make it a directory, and
    shrinking that bucket would move the existing `2 not a directory` census node.
    """
    token = "dwproof-" + "a" * 35
    _agg_credential(tmp_path, monkeypatch, token)
    leak = _leaky_scratch(rs, token=token)

    out = rs.sweep_automod_worktrees(apply=True, now=time.time(), repo=automod)

    assert out["credential_tightened"] == 1, out
    assert _mode(leak) == 0o600, (
        f"the copy that authenticates against the live aggregator is still group- or "
        f"other-readable: mode {oct(_mode(leak))}")
    assert out["not_a_dir"] == 1, out


def test_the_tighten_is_gated_on_apply_and_never_deletes(rs, automod, tmp_path,
                                                        monkeypatch):
    """Clause 2: the mode change waits for `--apply`, the count does not, and the file
    survives.

    The gating is not an invention of this rail: `_worktree_line`'s own docstring and
    `main()`'s header say an operator approves `--apply` against the dry run's numbers,
    so a chmod that fired in the dry run would mutate the very store the dry run exists
    to describe. The COUNT is therefore in both modes — the same number the operator
    approves is the number that gets done — while the mutation is apply-only. And the
    file still exists afterwards with `reclaimed == 0`: this rail tightens, and a rail
    that also deleted would be reading one bucket as two decisions.
    """
    token = "dwproof-" + "b" * 35
    _agg_credential(tmp_path, monkeypatch, token)
    leak = _leaky_scratch(rs, token=token)
    now = time.time()

    dry = rs.sweep_automod_worktrees(apply=False, now=now, repo=automod)

    assert dry["credential_tightened"] == 1, dry
    assert _mode(leak) == 0o644, (
        f"a dry run changed a store byte: mode is now {oct(_mode(leak))}, so the "
        f"numbers the operator approved and the state they approved them about are "
        f"not the same state")

    out = rs.sweep_automod_worktrees(apply=True, now=now, repo=automod)

    assert out["credential_tightened"] == 1, out
    assert leak.is_file(), "the credential rail deleted the file it was told to tighten"
    assert out["reclaimed"] == 0 and out["bytes"] == 0, out
    assert _mode(leak) == 0o600, out


def test_the_tighten_strips_group_and_other_and_keeps_the_owner_bits(rs, automod,
                                                                    tmp_path,
                                                                    monkeypatch):
    """The tightening is `chmod go-rwx`, not `chmod 600`.

    The clause names 0600, and for the 0644 JSON dump that started this the two
    spellings are the same answer — which is exactly why the difference needs its own
    node rather than riding on the one above. A dry run against the live store today
    flags a second entry, a 64,178-byte scratch script that carries the header literal
    and not the credential; the owner bits on a file like that are the difference between
    a script its author can still run and one the rail quietly disarmed while nobody was
    looking. Group and other are the audience this rail exists to exclude.
    """
    token = "dwproof-" + "f" * 35
    _agg_credential(tmp_path, monkeypatch, token)
    script = rs.AUTOMOD_WORK_ROOT / "pristine-script.py"
    script.write_text(f"# {AGG_AUTH_HEADER}: {token}\n", encoding="utf-8")
    script.chmod(0o755)

    out = rs.sweep_automod_worktrees(apply=True, now=time.time(), repo=automod)

    assert out["credential_tightened"] == 1, out
    assert _mode(script) == 0o700, (
        f"the tighten reset the owner bits instead of narrowing the audience: mode "
        f"{oct(_mode(script))}, expected 0700 from 0755")
    assert not script.stat().st_mode & 0o077, out


def test_the_rail_leaves_every_other_loose_entry_alone(rs, automod, tmp_path,
                                                      monkeypatch):
    """Clause 3: nothing else under the work root is chmodded, and nothing inside a
    directory is reached at all.

    Four states, each one the reason the rail must not be a scan-and-chmod:

      * a loose file that carries neither needle keeps its 0644 and is not counted —
        the other sessions' patches and probe scripts this store is full of;
      * a loose file that DOES carry the credential but is already 0600 is not counted,
        because the bucket is work this run has outstanding, not a headcount of tight
        files: a store that is already correct prints nothing rather than naming the
        same file every night forever;
      * a directory holding a credential copy keeps its own mode and is not counted —
        this walk is `root.iterdir()` and never descends, so a nested copy is outside
        this rail's reach at any age, which is the scope the clause names;
      * a symlink is never chmodded. This one is the load-bearing case: `chmod` follows
        a symlink to its TARGET, so a rail keyed on the link's own bytes would take a
        0644 file outside the work root down to 0600 without being asked to — an edit to
        another session's file through a name in this one.
    """
    token = "dwproof-" + "c" * 35
    _agg_credential(tmp_path, monkeypatch, token)
    quiet = rs.AUTOMOD_WORK_ROOT / "4135-msg.txt"
    quiet.write_text("notes about an unrelated item\n", encoding="utf-8")
    quiet.chmod(0o644)
    already = rs.AUTOMOD_WORK_ROOT / "tight-leak.log"
    already.write_text(f"{AGG_AUTH_HEADER}: {token}\n", encoding="utf-8")
    already.chmod(0o600)
    holder = rs.AUTOMOD_WORK_ROOT / "4171-witness"
    holder.mkdir()
    (holder / "info.json").write_text(f"{AGG_AUTH_HEADER}: {token}\n", encoding="utf-8")
    holder.chmod(0o755)
    elsewhere = tmp_path / "other-session-in-flight.patch"
    elsewhere.write_text(f"{AGG_AUTH_HEADER}: {token}\n", encoding="utf-8")
    elsewhere.chmod(0o644)
    (rs.AUTOMOD_WORK_ROOT / "link-to-it").symlink_to(elsewhere)

    out = rs.sweep_automod_worktrees(apply=True, now=time.time(), repo=automod)

    assert out["credential_tightened"] == 0, out
    assert out["failed"] == 0, out
    assert _mode(quiet) == 0o644, "a file carrying neither needle was chmodded"
    assert _mode(already) == 0o600, "an already-tight file was recounted as work"
    assert _mode(holder) == 0o755, (
        "the rail descended into a directory it was only asked to look at")
    assert (holder / "info.json").is_file(), "the rail reached inside a directory"
    assert _mode(elsewhere) == 0o644, (
        "a chmod reached through a symlink changed a file outside the work root")
    assert out["not_a_dir"] == 3, out   # quiet, already, the link — `holder` is a dir


def test_the_credential_is_resolved_by_the_aggregators_own_resolver(rs, automod,
                                                                   tmp_path,
                                                                   monkeypatch):
    """Clause 4, first half: the secret's location is the aggregator's to say.

    `#1415`'s shape, restated for a new file: the failure was never a wrong constant,
    it was a second implementation of where things live. `aggregator_auth.py:46` says
    the credential is "written once by the first process", and the same module documents
    `LLOYD_MCP_TOKEN_FILE` as the way to move it — a literal here would keep tightening
    against wherever the sweep guessed the file was while the real one moved, and report
    success. So the sweep holds the resolver OBJECT, pinned against this module's own
    import the way `test_the_sweep_imports_the_resolver_instead_of_restating_it` pins
    the data-root trio, and the file's own name appears nowhere in its source.

    The behavioural half is a fixture credential and a scratch file that carries ONLY
    that value — no header literal — so a tightening here is proof the resolver was
    consulted and the fixture's value was the needle.
    """
    assert rs._aggregator_token_path is agg_token_path, (
        "the sweep holds a copy of the resolver instead of the aggregator's own")
    src = _SCRIPT.read_text(encoding="utf-8")
    assert '"aggregator-token"' not in src and "'aggregator-token'" not in src, (
        "the credential's location is restated in the script that chmods, so a "
        "LLOYD_MCP_TOKEN_FILE redirect leaves the rail matching a file nobody uses")

    token = "dwproof-" + "d" * 35
    _agg_credential(tmp_path, monkeypatch, token)
    leak = _leaky_scratch(rs, token=token, header=False)

    out = rs.sweep_automod_worktrees(apply=True, now=time.time(), repo=automod)

    assert out["credential_tightened"] == 1, out
    assert _mode(leak) == 0o600, out
    assert out["why"] == "", (
        f"the credential WAS readable, so the run has no reason to report: {out['why']}")


def test_an_unreadable_credential_file_falls_back_to_the_header_literal(rs, automod,
                                                                       tmp_path,
                                                                       monkeypatch):
    """Clause 4, second half: no credential must not mean no rail and must not mean a
    traceback.

    A weekly sweep that dies on a missing file reports nothing at all, which reads as
    "the store is fine" — the standing failure mode of this whole file. So the run
    carries on matching the header literal alone: a file that prints the header it is
    about to send is carrying the credential beside it whatever the secret is now. And
    the fallback is a NARROWER matcher, not a wider one — a foreign token with no
    header literal stays at 0644, because with no credential there is nothing to match
    it against and tightening every loose file in the store would be clause 3's
    violation in the name of safety. The reason rides in `why`, the key this rung
    already documents as "the first reason verbatim".
    """
    monkeypatch.setenv(AGG_TOKEN_FILE_ENV, str(tmp_path / "no-such-dir" / "credential"))
    leaked = _leaky_scratch(rs, token="a value this box never issued",
                            name="agg-driver-info.json")
    stranger = _leaky_scratch(rs, token="a value this box never issued", header=False,
                              name="some-other-run-info.json")

    out = rs.sweep_automod_worktrees(apply=True, now=time.time(), repo=automod)

    assert out["credential_tightened"] == 1, out
    assert _mode(leaked) == 0o600, "the header literal alone stopped deciding the match"
    assert _mode(stranger) == 0o644, (
        "with no credential to compare, the rail widened instead of narrowing")
    assert "unreadable" in out["why"] and "header literal" in out["why"], out


def test_the_credential_count_rides_the_work_root_line_in_both_modes(rs, automod,
                                                                    capsys,
                                                                    monkeypatch,
                                                                    tmp_path):
    """Clause 5: the bucket is on the `~/lloyd-work` store line, and one state prints
    one line — the pair every other count on this line is held to.

    `main()` is the boundary here, not the rung: a count the rung returns and `main()`
    does not print is a verdict only the process that computed it ever reads. The item's
    own clause 4 said "row 17", which belongs to the scorecard's install-provenance row
    (`scripts/automod/scorecard.py`, `_render_provenance`); this store's line is
    unnumbered, and `_worktree_line` is what prints it. The dry run's line is also the
    approval prompt, so it must carry the tightening BEFORE the mode changes and equal
    the applied line after — which is only meaningful because the directory list is
    provably unchanged across the dry run.
    """
    _say_this_tree_is_production(rs, monkeypatch, rs._TREE)
    token = "dwproof-" + "e" * 35
    _agg_credential(tmp_path, monkeypatch, token)
    leak = _leaky_scratch(rs, token=token)
    before = sorted(p.name for p in rs.AUTOMOD_WORK_ROOT.iterdir())

    monkeypatch.setattr("sys.argv", ["retention-sweep.py"])
    assert rs.main() == 0, "a dry run must exit 0"
    dry_line = _store_line(capsys.readouterr().out, "lloyd-work round dirs")
    assert "1 credential tightened" in dry_line, dry_line
    assert sorted(p.name for p in rs.AUTOMOD_WORK_ROOT.iterdir()) == before, (
        "a dry run deleted something")
    assert _mode(leak) == 0o644, (
        f"the dry run printed a tightening it was only due to do: mode "
        f"{oct(_mode(leak))}")

    monkeypatch.setattr("sys.argv", ["retention-sweep.py", "--apply"])
    assert rs.main() == 0
    applied = _store_line(capsys.readouterr().out, "lloyd-work round dirs")
    assert applied == dry_line, (
        f"one state, one line — the number the operator approved and the number that "
        f"was done must be the same line:\n  dry:     {dry_line}\n  applied: {applied}")
    assert _mode(leak) == 0o600, (
        "the line reported a tightening the applied run did not perform")
    assert leak.is_file(), "the applied run deleted the file the line said it tightened"


# ── #4697: `~/lloyd-work/.t/`, the gate's per-round child TMPDIR root ─────────
#
# Two processes own one directory and neither bounded it: `scripts/automod/gate.py` MAKES
# `~/lloyd-work/.t/<10 hex>` and the `.owner` marker inside it, and this sweep is what has
# to bound what is left behind. The seam is the on-disk convention, not a call — the gate's
# prune reads the marker and drops only a child whose round home is gone, so an owner-less
# child (73 of the 82 measured on 2026-11-29) is invisible to it, and the sweep aged the
# CONTAINER on an mtime every gate run renews. So every node below seeds the fixture's
# `.t` with the writer's real directory name and real marker filename, read from that file
# by the first node rather than invented here.

def _childtmp(rs, name: str, *, days: float = 8, size: int = 100,
              owner: str | None = None) -> Path:
    """One direct child of the fixture `~/lloyd-work/.t/`, as the gate leaves it.

    Names below are NOT all the 10-hex form `_child_tmpdir` writes: 68 of the 82 children
    measured at filing were ad-hoc agent spellings (`gzwin`, `rev3849`, `retag-replay`,
    `1858-base`), and the bound must not care. `owner` writes the marker the gate writes —
    pass it for a round's own tmpdir, omit it for the residue.
    """
    root = rs.AUTOMOD_WORK_ROOT / rs.CHILD_TMP_DIRNAME
    root.mkdir(parents=True, exist_ok=True)
    child = root / name
    child.mkdir(parents=True)
    (child / "payload.txt").write_text("x" * size)
    if owner is not None:
        (child / rs._CHILD_TMP_OWNER).write_text(owner, encoding="utf-8")
    _backdate(child, days)
    return child


def test_the_child_tmp_names_are_the_ones_the_gate_that_writes_them_declares(rs):
    """The seam: the sweep's two literals are the writer's, read from its source.

    `gate.py` creates the root and the marker; the sweep descends into the root and reads
    the marker. Nothing imports anything across that boundary, so if the gate ever renames
    `.t` or `.owner` the sweep silently stops reclaiming — it would find no such directory,
    report `0 child tmp`, and the store would be unbounded again while every node here
    stayed green, because they seed the fixture's `.t` by the sweep's own spelling.

    `gate.py` is a heavy import in a sweep that runs under cron, which is why the value is
    restated rather than shared; that makes this node the only thing keeping the two
    spellings honest.
    """
    gate = _SCRIPT.parent.parent / "automod" / "gate.py"
    text = gate.read_text(encoding="utf-8")
    for pattern, mine, label in ((r'^CHILD_TMP_DIRNAME = "(.*)"$',
                                  rs.CHILD_TMP_DIRNAME, "the child tmp root"),
                                 (r'^_CHILD_TMP_OWNER = "(.*)"$',
                                  rs._CHILD_TMP_OWNER, "the owner marker")):
        found = re.search(pattern, text, re.MULTILINE)
        assert found, f"{gate} no longer declares {pattern}: {label} has no writer"
        assert found.group(1) == mine, (
            f"{gate.name} writes {found.group(1)!r} but the sweep bounds {mine!r}, so the "
            f"rung finds nothing to descend into and reports a clean sweep over a store "
            f"that keeps growing")


def test_a_child_tmpdir_past_the_scratch_horizon_is_reclaimed_and_a_younger_one_is_kept(
        rs, automod):
    """Clause 1: a direct child of `~/lloyd-work/.t/` past `SCRATCH_DIR_MAX_AGE_DAYS` is
    due in a dry run and deleted under `--apply`, with its bytes measured; one inside the
    window is kept.

    Two children, 8 days and 6 days, one constant either side of the same horizon the
    `~/lloyd-work` siblings use — the clause asks for the SAME window, so the two
    constants' equality is asserted first and the ages straddle it. Both sides are
    necessary: a rule that only ever deletes takes a scratch dir a round created this
    morning, and a rule that only ever keeps is the store as filed (59 children past the
    horizon, oldest 60 d, 713 MB under one container the report called `scratch <7d`).

    The byte count is asserted exactly, because `bytes` is what the line prints as freed
    and an overcount would overstate what the operator approved.
    """
    assert rs.SCRATCH_DIR_MAX_AGE_DAYS == 7, "the horizon the clause names"
    now = time.time()
    aged = _childtmp(rs, "gzwin", days=8)
    young = _childtmp(rs, "rev3849", days=6)

    counted = rs.sweep_automod_worktrees(apply=False, now=now, repo=automod)
    assert counted["reclaimed"] == 1 and counted["child_tmp_reclaimed"] == 1, counted
    assert counted["bytes"] == 100, counted
    assert counted["child_tmp_kept"] == 1, counted
    assert counted["child_tmp_names"] == ["gzwin"], counted
    assert aged.is_dir(), "a dry run deleted a child tmpdir"

    out = rs.sweep_automod_worktrees(apply=True, now=now, repo=automod)
    assert out["reclaimed"] == 1 and out["failed"] == 0, out
    assert not aged.exists(), (
        "an 8-day-old child tmpdir with no owner claim survived the sweep #4697 exists to "
        "bound — this is the 713 MB store, one child at a time")
    assert young.is_dir(), "a 6-day-old child, inside the window, was deleted"
    assert (rs.AUTOMOD_WORK_ROOT / rs.CHILD_TMP_DIRNAME).is_dir(), out


def test_a_child_tmpdir_whose_owner_round_home_exists_is_kept_at_any_age(rs, automod,
                                                                        tmp_path):
    """Clause 2: the marker is a rail, and it is a rail only while what it names exists.

    Three children past the window, on one state, so the two halves of the clause are
    graded against each other rather than each passing alone:

    * one at 400 days whose `.owner` names a round home that is ON DISK — kept, and
      counted in its own named bucket. 400 days is 57x the horizon on purpose: age says
      delete, so the only thing that can keep it is the rail, and a node seeded young
      would pass on a rung that never reads the marker at all. This is the gate's own
      in-flight `TMPDIR` — the gate writes the marker immediately after `mkdir`
      (`gate.py`, `_child_tmpdir`) and re-points it at the same path every round — and
      taking it is the failure that breaks a run rather than freeing bytes.
    * one at 8 days whose `.owner` names a round home that is GONE — reclaimed at the same
      age as the next one, which has no marker. A settled round's tmpdir is the residue
      the store is full of; holding it because a marker exists is what gate.py's prune
      already declines to drop and what left 713 MB standing.
    * one at 8 days whose `.owner` names a directory that exists but sits OUTSIDE the
      work root — also reclaimed. A marker from a moved root or a different `$HOME` names
      a real path and means nothing here, and without containment it pins a stale tmpdir
      forever, which is the shape of a store that is never reclaimed.
    """
    now = time.time()
    live_home = rs.AUTOMOD_WORK_ROOT / "SM_LIVE" / "home" / "lloyd"
    live_home.mkdir(parents=True)
    held = _childtmp(rs, "aabbccddee", days=400, owner=str(live_home))
    gone = _childtmp(rs, "deadbeef00", days=8,
                     owner=str(rs.AUTOMOD_WORK_ROOT / "SM_GONE" / "home" / "lloyd"))
    ownerless = _childtmp(rs, "1858-base", days=8)
    elsewhere = tmp_path / "other-tree"
    elsewhere.mkdir()
    stray = _childtmp(rs, "moved-root", days=8, owner=str(elsewhere))

    counted = rs.sweep_automod_worktrees(apply=False, now=now, repo=automod)
    assert counted["child_tmp_owner"] == 1, counted
    assert counted["child_tmp_reclaimed"] == 3, counted
    assert "aabbccddee" not in counted["child_tmp_names"], counted

    out = rs.sweep_automod_worktrees(apply=True, now=now, repo=automod)
    assert out["child_tmp_owner"] == 1 and out["failed"] == 0, out
    assert held.is_dir(), (
        "a round whose home is still on disk lost the TMPDIR its marker claims: the live "
        "or recently-settled round is left writing into a deleted directory")
    assert out["child_tmp_reclaimed"] == 3, out
    assert not gone.exists(), (
        "a marker naming a gone round home held its child forever, so the store is "
        "bounded only until the first round ever settles")
    assert not ownerless.exists(), out
    assert not stray.exists(), (
        "a marker naming a path outside the work root pinned a stale tmpdir forever")


def test_a_registered_child_tmpdir_survives_however_stale_the_temp_rule_says(rs,
                                                                            automod):
    """The #3003 registration rail is asked at the child level too, before any age.

    `git worktree add ~/lloyd-work/.t/<name>` is a legal thing to do inside this store — the
    container is just a directory — and a bound that keyed on age plus a missing `.owner`
    alone would `shutil.rmtree` a checkout `git` still believes in. That is #3003's exact
    hazard one level down: the bytes go, the admin dir under `~/lloyd/.git/worktrees/` does
    not, and the store's byte count is bounded while its registration count is not.

    So the child walk asks the rails in the same order the container walk does — live, then
    registered, then the marker, then the clock — and this node holds the middle one with
    the worst possible inputs for the other two: a 400-day-old child carrying no marker at
    all, so both the temp rule and the owner rail would let it go.
    """
    now = time.time()
    child = _childtmp(rs, "check-42", days=400)

    out = rs.sweep_automod_worktrees(apply=True, now=now, repo=automod,
                                     registered=[str(child)])
    assert out["reclaimed"] == 0 and out["child_tmp_reclaimed"] == 0, out
    assert out["registered"] == 1, out
    assert child.is_dir(), (
        "a registered checkout inside the child TMPDIR root was rmtree'd and its admin dir "
        "left behind, which is the half-bounded store #3003 was filed for")


def test_the_child_tmp_root_is_never_reclaimed_however_quiet_its_own_mtime_is(rs,
                                                                             automod):
    """Clause 3: the container is exempt in code, and the exemption is not the children.

    `.t` itself is backdated to 400 days with all its children young — the exact state a
    week of paused automod produces, since nothing renews the root while the loop is
    stopped. Before #4697 that was the dangerous edge rather than the harmless one: `.t`
    is not a round id, so the scratch window aged the CONTAINER on that mtime and handed
    the whole thing to `shutil.rmtree` — every other session's scratch and any in-flight
    gate's `TMPDIR` gone in one call, with no `.owner` read and no registration rail asked
    first (retention-sweep.py's `elif dir.stat().st_mtime > scratch_cutoff`, and
    `grep -c 'CHILD_TMP|child_tmp'` over this file answered 0 at triage).

    So the node asserts the directory exists AFTER an `--apply` and that the run reclaimed
    nothing at all — a rung that kept `.t` by emptying it would satisfy `exists()` while
    destroying what the clause is about. The empty-container case follows in the same
    node, because `never` has to hold for the root the gate recreates on its next run too.
    """
    now = time.time()
    root = rs.AUTOMOD_WORK_ROOT / rs.CHILD_TMP_DIRNAME
    young = _childtmp(rs, "fresh-scratch", days=1)
    _backdate(root, 400)

    out = rs.sweep_automod_worktrees(apply=True, now=now, repo=automod)
    assert out["reclaimed"] == 0 and out["failed"] == 0, out
    assert root.is_dir(), (
        "the child TMPDIR root itself was reclaimed — every other session's scratch under "
        "it went with it, which is the worse half of #4697")
    assert young.is_dir(), out
    assert root in list(rs.AUTOMOD_WORK_ROOT.iterdir()), out

    shutil.rmtree(young)
    empty = rs.sweep_automod_worktrees(apply=True, now=now, repo=automod)
    assert empty["reclaimed"] == 0 and empty["child_tmp_reclaimed"] == 0, empty
    assert root.is_dir(), (
        "an empty 400-day-old container was taken, so the exemption rides on the children "
        "being there rather than on a rule about the name")


def test_the_work_root_line_names_the_child_tmpdirs_it_reclaimed_and_kept(rs, automod,
                                                                        capsys,
                                                                        monkeypatch):
    """Clause 4: the line names the children it took and counts the ones it kept, in both
    modes identically.

    The report line is the only surface an operator of the nightly task reads before
    approving `--apply`, and this store's line was the reason the store survived: one aged
    container printed `1 scratch <7d`, which is a statement about the CONTAINER and says
    nothing about the 82 entries inside it. So the assertions are that the aged child's
    NAME appears on the line, that the young ones are counted as their own bucket, and that
    the container is no longer inside `scratch <7d` at all (`0 scratch <7d`, asserted
    because the fixture's work root holds nothing else).

    The dry-run and `--apply` lines are then required to be byte-identical, which is the
    contract every other bucket in this line keeps: the numbers an operator approves must
    be the numbers that were done.
    """
    _say_this_tree_is_production(rs, monkeypatch, rs._TREE)
    aged = _childtmp(rs, "gzwin", days=8)
    _childtmp(rs, "rev3849", days=1)
    _childtmp(rs, "retag-replay", days=6)
    live_home = rs.AUTOMOD_WORK_ROOT / "SM_LIVE" / "home" / "lloyd"
    live_home.mkdir(parents=True)
    held = _childtmp(rs, "aabbccddee", days=400, owner=str(live_home))

    monkeypatch.setattr("sys.argv", ["retention-sweep.py"])
    assert rs.main() == 0, "a dry run must exit 0 (#1415)"
    dry = capsys.readouterr().out
    line = _store_line(dry, "lloyd-work round dirs")
    assert "1 child tmp" in line, line
    assert "2 child tmp <7d" in line, line
    assert "1 child tmp owned by a round" in line, line
    assert "gzwin" in line, (
        f"the reclaimed child is counted but not named, so nobody can tell whose scratch "
        f"the sweep took: {line}")
    assert "0 scratch <7d" in line, (
        f"the container is back in the bucket that reported it alone for two months: "
        f"{line}")
    assert "1 reclaimed (0 round home, 0 scratch, 1 child tmp)" in line, line

    monkeypatch.setattr("sys.argv", ["retention-sweep.py", "--apply"])
    assert rs.main() == 0
    applied = _store_line(capsys.readouterr().out, "lloyd-work round dirs")
    assert applied == line, (
        f"one state, one line:\n  dry:     {line}\n  applied: {applied}")
    assert not aged.exists(), applied
    assert held.is_dir(), applied


def test_a_branch_goes_only_at_thirty_days_and_only_when_its_tip_is_in_main(rs,
                                                                           automod):
    """Clause 4: the 30-day arm requires `git merge-base --is-ancestor <tip> main`; an
    unreachable tip is held past the 90-day hold rather than deleted; and neither the
    round named in `current.json` nor a round with a registered worktree is touched.

    The rung decides reachability by membership in one `git rev-list main` — a call
    cost measured at 0.09 s against 233 tips, where 233 subprocesses would be
    minutes — so the first assertions below check that set against the command the
    clause names, for every branch this node seeds. That is the process boundary: two
    git commands that agree today disagree the moment one is handed a wrong ref, and
    the disagreement is a branch deleted that should have been kept.
    """
    assert rs.BRANCH_MAX_AGE_DAYS == 30 and rs.BRANCH_UNREACHABLE_HOLD_DAYS == 90, \
        "#1037's ruled horizons, as carried by #1644"
    now = time.time()
    tips = {
        "SM_DUE": _branch(automod, "SM_DUE", landed=True),
        "SM_YOUNG": _branch(automod, "SM_YOUNG", landed=True),
        "SM_HELD": _branch(automod, "SM_HELD", landed=False),
        "SM_ANCIENT": _branch(automod, "SM_ANCIENT", landed=False),
        "SM_CURRENT": _branch(automod, "SM_CURRENT", landed=True),
        "SM_WORKING": _branch(automod, "SM_WORKING", landed=True),
    }
    for rid, days in (("SM_DUE", 31), ("SM_YOUNG", 29), ("SM_HELD", 40),
                      ("SM_ANCIENT", 120), ("SM_CURRENT", 40), ("SM_WORKING", 40)):
        _settle(rs, rid, days)
    rs.AUTOMOD_CURRENT.write_text(json.dumps({"round_id": "SM_CURRENT",
                                             "branch": "automod/SM_CURRENT"}))
    _workdir(rs, "SM_WORKING", registered_at=automod)

    reachable = rs._commits_reachable_from(automod, rs.MAIN_REF)
    for rid, tip in tips.items():
        check = _git(automod, "merge-base", "--is-ancestor", tip, rs.MAIN_REF)
        assert (tip in reachable) is (check.returncode == 0), (
            f"{rid}: membership in `git rev-list {rs.MAIN_REF}` disagrees with "
            f"`git merge-base --is-ancestor {tip[:8]} {rs.MAIN_REF}` — the rung and the "
            f"clause no longer test the same predicate")

    out = rs.sweep_automod_branches(apply=True, now=now, repo=automod)
    assert out["deleted"] == 1 and out["failed"] == 0, out
    surviving = _branches(automod)
    assert "automod/SM_DUE" not in surviving, "a 31-day branch whose tip is in main survived"
    for rid, why in (("SM_YOUNG", "29 days is inside the 30-day horizon"),
                     ("SM_HELD", "an unreachable tip is held at 40 days, not deleted"),
                     ("SM_ANCIENT", "an unreachable tip is never deleted, whatever its age"),
                     ("SM_CURRENT", "current.json names this round as in flight"),
                     ("SM_WORKING", "a registered worktree means the round is live")):
        assert f"automod/{rid}" in surviving, f"{why} — but the branch was deleted"
    assert out["young"] == 1, out
    assert out["held_unreachable"] == 2, out
    assert out["due_ruling"] == 1, (
        "SM_ANCIENT is past the 90-day reporting threshold and must be counted as its "
        "own number, not folded into the held total")
    assert out["live"] == 1 and out["registered"] == 1, out


def test_an_automod_rung_refuses_outside_the_production_checkout(rs, automod, capsys,
                                                                monkeypatch,
                                                                tmp_path):
    """Clause 5: run from anywhere but the production checkout, the automod rungs refuse
    BEFORE any delete, name the root they resolved, and `--apply` exits non-zero.

    The hazard is not the data root. A round's worktree shares the live repository's
    refs, so a `git branch -D` issued from a gate or a sandbox deletes production
    branches, and unlike every other store in this sweep there is no root marker in
    front of them: the refs are the live repo's whether or not the tree is. So the
    refusal is printed in both modes — a rung that simply vanished from the dry run's
    list is a rung the operator never saw missing — and an `--apply` that was refused
    ends on the same status as the `.lloyd-data-root` refusal, because task #79 reads
    the exit status and reports success on a zero.

    Seeded with a directory and a branch that BOTH qualify for deletion, so a refusal
    that merely declined to print would still fail here: the point is that nothing was
    touched.
    """
    production = tmp_path / "production-checkout"
    production.mkdir()
    _settle(rs, "SM_QUALIFIES", 31)
    qualifies = _workdir(rs, "SM_QUALIFIES")
    _settle(rs, "SM_LANDED", 31)
    _branch(automod, "SM_LANDED", landed=True)

    monkeypatch.setattr(dr, "live_checkout", lambda: production)
    monkeypatch.setattr(dr, "tree_is_worktree", lambda path: False)
    refusal = rs.automod_rung_refusal()
    assert refusal is not None, (
        "the fixture tree reads as the production checkout, so there is nothing to refuse"
    )
    assert str(rs._TREE) in refusal, f"the refusal must name the tree: {refusal}"

    monkeypatch.setattr("sys.argv", ["retention-sweep.py"])
    assert rs.main() == 0, "a dry run still exits 0 and still reports the refusal (#1415)"
    line = _store_line(capsys.readouterr().out, "REFUSED")
    assert "not the production checkout" in line, line

    monkeypatch.setattr("sys.argv", ["retention-sweep.py", "--apply"])
    assert rs.main() == rs.NOT_PRODUCTION_EXIT, (
        "an `--apply` that refused must not exit 0: task #79 reports success on a zero, "
        "and an unbounded store reported as bounded is the failure this file exists to "
        "prevent")
    assert str(rs._TREE) in _store_line(capsys.readouterr().out, "REFUSED")
    assert qualifies.is_dir(), "the refused run still reclaimed a round home"
    assert "automod/SM_LANDED" in _branches(automod), "the refused run still deleted a branch"

    monkeypatch.setattr(dr, "tree_is_worktree", lambda path: True)
    assert "linked git worktree" in rs.automod_rung_refusal(), (
        "a tree that IS the live checkout but is a linked worktree is the case that "
        "actually bites: a round's own tree shares the live refs, and #1037's whole "
        "hazard is the gate deleting production branches from inside itself")


def test_the_state_dirs_the_ruling_keeps_are_never_touched(rs, automod, monkeypatch):
    """The kept half of the ruling, in one line of code and one of test: the
    `lloyd-automod/rounds` state dirs are held indefinitely, and as of 2026-11-11 they
    measure 2,662 dirs / 136 MB (`du -sh`; 119,369,436 B of files = 44,842 B/dir).

    That measurement is the reason this node exists in two halves now. #1037's ruling is
    unchanged — nothing here deletes, and `STATE_ROUNDS_REOPEN_DIRS` (10000 dirs) and
    `STATE_ROUNDS_REOPEN_MB` (500 MB) are bounds on RE-ASKING the ruling, not on deleting,
    and the store is 3.8x and 4.4x below them respectively — but a hold quoted against an
    undated figure stops being checkable, and this docstring carried one of its own: a
    dirs count that disagreed with the one in the script's comment, and both of them stale
    (#4060). The dated form, plus the sibling node
    `test_the_new_rounds_report_arm_deletes_nothing_even_backdated_with_a_settled_row`,
    is what keeps the two halves saying the same thing.

    Nothing in this module writes there, so the only meaningful assertion is that an
    `--apply` which reclaims everything else walks past them. It is here because the
    cheapest way to satisfy a retention ticket is to point the sweep at every directory
    with a round id in its name, and the bytes it would free are the evidence a refused
    round left behind — the same reason the branch arm holds unreachable tips.
    """
    _say_this_tree_is_production(rs, monkeypatch, rs._TREE)
    now = time.time()
    kept = rs.AUTOMOD_STATE_ROUNDS / "SM_20260910_104045"
    kept.mkdir(parents=True)
    (kept / "gate.json").write_text("{}")
    _backdate(kept, 400)
    _settle(rs, "SM_20260910_104045", 400)
    _workdir(rs, "SM_20260910_104045")

    rs.sweep_automod_worktrees(apply=True, now=now, repo=automod)
    assert not (rs.AUTOMOD_WORK_ROOT / "SM_20260910_104045").exists(), (
        "the worktree home should have been reclaimed; it is not the state dir")
    assert (kept / "gate.json").is_file(), (
        "the sweep reached into the state dirs the ruling keeps indefinitely")


# --------------------------------------------------------------------------------------
# #4060: the held rounds store gets measured, priced, and printed — and still deletes
# nothing. The five clauses below are the item's, in its order.
#
# WHY THESE FIVE AND NOT AN AGING RULE: the 2026-09-27 delegated ruling
# (`autonomy/_owed-human.md`, "keep state rounds/ dirs indefinitely") stands, so a round
# has no authority to delete a state dir and no clause here asks it to. What the round
# does have authority over is the hold's OWN CLAIMS: they were a prose figure with no date
# and no bound, in a store adding ~1,200 dirs a month, which is the carried-forward-count
# failure class in the shape the branch store already fixed (#3013's
# `BRANCH_UNREACHABLE_REOPEN_TIPS` / `_GIT_MB`: a dated measurement plus the two numbers at
# which the decision is re-asked, printed on the same line as the measurement).
# --------------------------------------------------------------------------------------

#: How the exemption paragraph is found: its opening text, minus the figure that used to
#: sit in it. #4060 removes that figure, so an anchor quoting it would be an anchor that
#: only matches the stale file — the same mistake as pinning a test to the number under
#: review, in the other direction.
ROUNDS_EXEMPTION_ANCHOR = "`~/.local/state/lloyd-automod/rounds/` is deliberately NOT a"

#: The three stale figures #4060 clause 2 retires. Each is assembled from two literals
#: because a scan that bans a string cannot itself contain it: the node asserting a file
#: says none of these words would fail its own assertion, and a suite full of
#: self-referential red is how a fix gets reverted rather than read.
ROUNDS_STALE_FIGURES = ("8" + "25 dirs",
                        "9" + "14 of them",
                        "2" + "4 MB")

#: The line's label, as the report prints it and as `_store_label` cuts it.
ROUNDS_STORE_LABEL = "lloyd-automod/rounds/ dirs"


def _rounds_exemption_paragraph(src: str) -> str:
    """The comment paragraph that exempts the state rounds, from its anchor to the blank
    line that closes it — the text #4060 clause 2 grades.

    Slice-to-blank-line rather than "the whole comment block", because the block continues
    into the `~/.lloyd-cache` rationale and the `#: Reclaim …` constant docs below it, and
    a claim about the EXEMPTION has to be checkable against the exemption alone. A missing
    anchor is an assertion, not a silent empty slice: paragraph-rewriting is exactly the
    edit that would otherwise delete the pinned text and stay green.
    """
    start = src.find(ROUNDS_EXEMPTION_ANCHOR)
    assert start >= 0, (
        f"nothing in the script opens with {ROUNDS_EXEMPTION_ANCHOR!r} — the exemption "
        f"paragraph has been rewritten or moved, and #4060's clauses have no subject")
    end = src.find("\n\n", start)
    assert end > start, "the exemption paragraph runs to the end of the file"
    return src[start:end]


def _rounds_pinned_docstring() -> str:
    """The docstring of the node that pins the hold — the SECOND place #4060 clause 2
    found a stale figure, and the one a comment-only fix would have left behind.

    Read off the live function object, so a rewording that keeps the name is still graded
    and a rename is caught by the name lookup failing, not by an absent grep hit.
    """
    doc = test_the_state_dirs_the_ruling_keeps_are_never_touched.__doc__
    assert doc, "the node that pins the hold has no docstring to state its figures in"
    return doc


def _seed_rounds_dirs(rs, n: int, *, file_bytes: int = 0) -> list:
    """`n` plausible round state dirs under the redirected store, each with the two files
    a closed round really leaves (`gate.json`, `run_spec.yaml`).

    Sizes are settable because the printed MB has to be derived from a measured byte count
    and not from a constant: a seeded 3 MiB store printing something other than 3.0 MB
    proves the line is reciting a number rather than reporting one.
    """
    dirs = []
    for i in range(n):
        d = rs.AUTOMOD_STATE_ROUNDS / f"SM_20261112_05{i:02}00"
        d.mkdir(parents=True)
        (d / "gate.json").write_text("{}")
        spec = d / "run_spec.yaml"
        spec.write_text("x" * file_bytes)
        dirs.append(d)
    return dirs


def _rounds_line(out: str) -> str:
    """The one `rounds/` line a run printed — and exactly one, because the exemption and
    the report arm must not become two places that print the store's size at each other."""
    return _store_line(out, ROUNDS_STORE_LABEL)


def test_the_rounds_hold_carries_two_reopen_bounds_beside_the_exemption_paragraph(rs):
    """Clause 1: a directory-count bound and an MB bound, as constants, sitting beside the
    exemption paragraph the way the branch pair sits beside the branch hold.

    "Beside" is graded structurally, not by a line number: the two definitions land after
    `BRANCH_UNREACHABLE_REOPEN_GIT_MB` and before `MAIN_REF`, which is the block the
    exemption paragraph's own prose points into, so moving either pair away from the other
    is a red node rather than a quiet drift. And the paragraph must NAME both constants —
    a bound defined at the top of a 5,700-line file and unmentioned where the exemption is
    read is a bound nobody applies.

    The two figures are not interchangeable and the node says why in the one place a
    reader learns them: dirs is primary because this store's cost is directory entries and
    inodes (the parent directory entry alone measured 95,868 B), while the MB bound is the
    repo-pays-for-it argument borrowed at the branch pair's value on purpose — at
    44,842 B/dir the two are the same measurement read twice (10,000 dirs is 427 MB, under
    the 500 MB line), which is what keeps a slow byte-only creep from reopening a hold
    nobody is arguing about.
    """
    assert isinstance(rs.STATE_ROUNDS_REOPEN_DIRS, int) and rs.STATE_ROUNDS_REOPEN_DIRS > 0
    assert isinstance(rs.STATE_ROUNDS_REOPEN_MB, int) and rs.STATE_ROUNDS_REOPEN_MB > 0
    src = _SCRIPT.read_text(encoding="utf-8")

    for name in ("STATE_ROUNDS_REOPEN_DIRS", "STATE_ROUNDS_REOPEN_MB"):
        assert name in _rounds_exemption_paragraph(src), (
            f"the exemption paragraph never names {name}, so the reader who reaches the "
            f"hold has no way to learn what would re-ask it")

    branch_pair = src.find("BRANCH_UNREACHABLE_REOPEN_GIT_MB = ")
    assert branch_pair >= 0, "the branch reopen pair has moved; 'beside it' has no meaning"
    for name, value in (("STATE_ROUNDS_REOPEN_DIRS", rs.STATE_ROUNDS_REOPEN_DIRS),
                        ("STATE_ROUNDS_REOPEN_MB", rs.STATE_ROUNDS_REOPEN_MB)):
        at = src.find(f"\n{name} = ")
        assert at > branch_pair, (
            f"{name} is not defined after the branch pair it is modelled on")
        assert f" = {value}" in src[at:at + 40], f"{name} = {value} is not what is defined"
    assert src.find("\nSTATE_ROUNDS_REOPEN_DIRS = ") < src.find('\nMAIN_REF = "main"'), (
        "the rounds bounds must stay inside the automod constants block, before MAIN_REF")

    para = " ".join(_rounds_exemption_paragraph(src).split())
    assert "indefinitely" in para, "the paragraph no longer states the hold it exempts"
    assert "NOT a store" in para, (
        "the paragraph must keep saying the store is exempt, or a later widening pass "
        "reads the two bounds as a policy and starts deleting")


def test_the_exemption_and_the_node_that_pins_it_carry_no_undated_figure(rs):
    """Clause 2: the exemption paragraph and the docstring of the node that pins the hold
    state no stale figure, and both state a dated measurement with both reopen bounds.

    The stale figures are the three the item and its triage found: the dirs count the
    comment carried, the different dirs count this file's own docstring carried, and the MB
    figure the two shared. Two of the three lived in prose nobody re-ran, and they
    DISAGREED with each other, which is the whole argument for dating a number instead of
    correcting it — a corrected undated figure is the same landmine with a fresh coat.

    "A dated measurement" is graded as a date pattern plus the word for what was measured,
    not as one hard-coded string: the point is that the next reader can tell WHEN the
    figure was true and re-take it, and a node that pinned the literal would be the third
    stale copy of the thing it is auditing.
    """
    src = _SCRIPT.read_text(encoding="utf-8")
    targets = {"the exemption paragraph": _rounds_exemption_paragraph(src),
               "test_the_state_dirs_the_ruling_keeps_are_never_touched's docstring":
                   _rounds_pinned_docstring()}

    for where, text in targets.items():
        flat = " ".join(text.split())
        for stale in ROUNDS_STALE_FIGURES:
            assert stale not in flat, (
                f"{where} still states the retired figure {stale!r}")
        m = re.search(r"20\d\d-\d\d-\d\d", flat)
        assert m, f"{where} states a measurement with no date beside it: {flat[:160]}"
        # Figures are compared with thousands separators removed: `10,000` and `10000` are
        # one number wearing a display convention, and a node that required the bare form
        # would be editing prose typography under a clause about retention policy.
        digits = flat.replace(",", "")
        assert "2662 dirs" in digits and "136 MB" in digits, (
            f"{where} does not carry the 2026-11-11 measurement it says it re-took "
            f"({m.group(0)})")
        for bound in (f"{rs.STATE_ROUNDS_REOPEN_DIRS} dirs",
                      f"{rs.STATE_ROUNDS_REOPEN_MB} MB"):
            assert bound in digits, (
                f"{where} states the measurement but not the reopen bound {bound!r}")

    # And the whole file, both sides: the paragraph and this docstring are the two copies
    # the item names, but a third copy somewhere else in either file is the same bug, and
    # the only reason the item missed one is that nothing ever scanned for it.
    for where, text in (("scripts/groundskeeper/retention-sweep.py", src),
                        ("tests/test_retention_sweep.py",
                         Path(__file__).resolve().read_text(encoding="utf-8"))):
        for stale in ROUNDS_STALE_FIGURES:
            assert stale not in text, (
                f"{where} contains the retired figure {stale!r} somewhere this node has no "
                f"clause for — delete the copy or name it in the clause")


def test_the_rounds_line_reports_the_live_count_and_both_bounds_in_both_modes(
        rs, monkeypatch, capsys):
    """Clause 3: one line for the store, printing the live directory count, the size in MB
    and both reopen bounds — byte-identical in dry-run and `--apply`.

    Three separate claims, pinned together because the clause states them together:
    * the count and the bytes are MEASURED — 3 seeded dirs and a seeded 3 MiB print `3` and
      `3.0 MB`, and monkeypatching the two constants moves both figures on the line, so
      neither is a literal the line recites;
    * both bounds appear on it, which is what makes the line the report of a hold rather
      than a count an operator has to interpret against a comment;
    * dry and apply print the SAME sentence. Every other store line changes its verb
      between modes (`would delete` / `deleted`); this one must not, because a
      `would delete` in either mode would tell the operator that the weekly `--apply` is
      coming for the forensic record of every refused round. Task #79's report is what a
      human approves the delete from, so this is the boundary the clause exists to hold.
    """
    _seed_rounds_dirs(rs, 3, file_bytes=1024 * 1024)

    dry = _canary_run(rs, monkeypatch, capsys, apply=False)
    applied = _canary_run(rs, monkeypatch, capsys, apply=True)
    line, applied_line = _rounds_line(dry), _rounds_line(applied)
    assert line == applied_line, (
        "the rounds line changed between modes; a held store has no verb to conjugate")

    assert f"{ROUNDS_STORE_LABEL}: 3 kept" in line, line
    assert "3.0 MB" in line, f"the printed MB is not the measured 3 MiB: {line}"
    assert f"{rs.STATE_ROUNDS_REOPEN_DIRS} dirs" in line, line
    assert f"{rs.STATE_ROUNDS_REOPEN_MB} MB" in line, line
    assert "nothing deleted" in line, line

    stated_dirs, stated_mb = rs.STATE_ROUNDS_REOPEN_DIRS, rs.STATE_ROUNDS_REOPEN_MB
    monkeypatch.setattr(rs, "STATE_ROUNDS_REOPEN_DIRS", stated_dirs + 1)
    monkeypatch.setattr(rs, "STATE_ROUNDS_REOPEN_MB", stated_mb + 1)
    moved = _rounds_line(_canary_run(rs, monkeypatch, capsys, apply=False))
    assert f"{stated_dirs + 1} dirs" in moved and f"{stated_mb + 1} MB" in moved, (
        f"the bounds are hardcoded, not read from the constants: {moved}")
    assert f"{stated_dirs} dirs" not in moved, f"the dir bound is hardcoded: {moved}"
    assert f"or {stated_mb} MB" not in moved, f"the MB bound is hardcoded: {moved}"


def test_the_rounds_measure_rung_reads_only_and_says_skip_rather_than_zero(rs):
    """The measurement half of the hold: no delete on any surface, and an unreadable store
    says `SKIPPED` where an absent one says `0`.

    The no-delete scan is the canary arm's (`test_the_canary_rung_reaches_no_delete_and_repor
    ts_a_skip_rather_than_a_zero`), name list included, because "it only measures" is a
    claim about every path this module can take to a filesystem, not about the three verbs
    the author happened to think of. `shutil.rmtree` is in the banlist for the same
    reason: the deletion helper in this file is a method call, and a rung that reached it
    would read as clean to a scan that only looks for `os.remove`.

    The skip/zero split matters more here than in a delete store. Every delete store
    refuses to act on a skip, so a misread costs one week's reclaim; here a zero is the
    ANSWER that keeps the hold cheap, and an unreadable directory arriving as `0 kept`
    would be a 2,662-dir store reporting itself as free forever.
    """
    co = inspect.getsource(rs.measure_state_rounds) + inspect.getsource(rs._state_rounds_line)
    for banned in ("os.remove", "os.unlink", "os.rmdir", "shutil.rmtree", "shutil.move",
                   "pathlib.Path.unlink", "Path.unlink", ".write_text", ".touch(",
                   "mkdir", "open(", ".mkdir", ".rename(", ".replace("):
        assert banned not in co, (
            f"the rounds report arm reaches a mutating call ({banned!r}); it measures")
    assert "apply" not in inspect.signature(rs.measure_state_rounds).parameters, (
        "a rung that takes `apply` advertises a delete this store's ruling forbids")

    gone = rs.AUTOMOD_STATE_ROUNDS / "absent"
    assert rs.measure_state_rounds(gone) == {"dirs": 0, "bytes": 0, "skip": ""}, (
        "an absent store must read as zero, which is the honest answer on a box that has "
        "never run the loop")

    unreadable = rs.AUTOMOD_STATE_ROUNDS / "locked"
    unreadable.mkdir(parents=True)
    (unreadable / "SM_20261112_050100").mkdir()
    unreadable.chmod(0o000)
    try:
        got = rs.measure_state_rounds(unreadable)
        assert got["skip"], f"an unreadable store read as {got}, not as a skip"
        assert "SKIPPED" in rs._state_rounds_line(got), got
    finally:
        unreadable.chmod(0o755)





def test_the_new_rounds_report_arm_deletes_nothing_even_backdated_with_a_settled_row(
        rs, automod, monkeypatch, capsys):
    """Clause 4: a 400-day-old round dir with a SETTLED ledger row still exists, with its
    `gate.json`, after a full `--apply`.

    This is clause 4 because clause 3 is the risk. The old exemption said "not a store" and
    was enforced by nothing but that sentence; the new one says "a store we measure and
    report", and the difference between a reported store and a bounded one in this file is
    one `sweep_*` call. So the proof is the strongest `--apply` the suite can stage: the
    tree declared production, the round backdated well past `WORKTREE_DIR_MAX_AGE_DAYS`, a
    landed row in the ledger naming it — every precondition that removes a `~/lloyd-work`
    home — and then the assertion that the state dir, its `gate.json` AND its
    `run_spec.yaml` are untouched, beside the assertion that the worktree home WAS
    reclaimed. A node that only checked the state dir could be green because nothing ran at
    all; the worktree half is what makes the silence mean something.

    The full `main()` is the boundary, not `sweep_automod_worktrees`: the report arm lives
    in `main()`, and a delete introduced by the arm rather than by the rung would otherwise
    walk past this node.
    """
    _say_this_tree_is_production(rs, monkeypatch, rs._TREE)
    rid = "SM_20260910_104045"
    kept = rs.AUTOMOD_STATE_ROUNDS / rid
    kept.mkdir(parents=True)
    (kept / "gate.json").write_text('{"verdict": "refused"}')
    (kept / "run_spec.yaml").write_text("goal: x\n")
    before = {p.name: p.read_text() for p in kept.iterdir()}
    _backdate(kept, 400)
    _settle(rs, rid, 400)
    _workdir(rs, rid)

    out = _canary_run(rs, monkeypatch, capsys, apply=True)

    assert not (rs.AUTOMOD_WORK_ROOT / rid).exists(), (
        "the --apply did not run the reclaim, so this node would prove nothing about "
        "what it left alone")
    assert kept.is_dir(), f"the re-measured hold silently became a store: {rid} is gone"
    assert {p.name: p.read_text() for p in kept.iterdir()} == before, (
        "the report arm changed a held round's records")
    assert f"{ROUNDS_STORE_LABEL}: 1 kept" in _rounds_line(out), out


# --------------------------------------------------------------------------------------
# The one corpus this sweep deliberately does NOT bound (backlog #1733, #1674's ruling)
#
# `_pipeline/trajectories` is the mined trajectory corpus: the rows
# `tests/test_conversation_relations.py` measures its floors against. #1674 ruled it
# stays unbounded, and nothing in the tree recorded that — the ruling lived on the
# board, so the next widening pass (stores have been added by #566, #1018, #1466,
# #1574, #1644, each against a store the previous pass called complete) would find no
# exclusion anywhere near the code it is editing.
#
# The closest existing guard cannot catch this: `test_the_bare_invocation_deletes_the_pair_it_resolves`
# plants `pipeline/not-the-store.json`, a SIBLING of the corpus directory, so a store
# naming `_pipeline/trajectories` itself — or a glob over `_pipeline` that descends into
# it — passes that suite today. Hence a planted file INSIDE the directory, run through
# the shipped script rather than through the fixture, plus a path check over every store
# the module resolves.
# --------------------------------------------------------------------------------------

#: A day-file older than the oldest window in the script. The widest age this sweep
#: applies is `SESSION_ARCHIVE_AGE_DAYS` = 90; 400 days is past every one of them, so
#: a surviving file is a file no window could have reached, not a file that happened to
#: sit inside the horizon.
_CORPUS_STALE_DAYS = 400


def _corpus_under(root: Path) -> Path:
    """The corpus path relative to a data root, spelled as `conversation_relations`
    spells it (`PIPELINE_DIR / "trajectories"`)."""
    return root / "_pipeline" / "trajectories"


def _exclusion_paragraph(doc: str) -> str:
    """The module docstring's exclusion paragraph, sliced on its own heading.

    The slice ends at the paragraph's blank-line terminator, so what is graded is the
    paragraph and not the whole docstring: a qualifier relocated into the Usage block
    below would otherwise keep this finder's output unchanged.
    """
    start = doc.find("Deliberately NOT a store")
    assert start >= 0, (
        "the sweep's docstring no longer carries the paragraph that records the "
        "trajectory corpus as excluded — the ruling is on the board and nowhere else")
    rest = doc[start:]
    end = rest.find("\n\n")
    assert end > 0, "the exclusion paragraph runs to the end of the docstring"
    return rest[:end]


def _paths_landing_on(mod, corpus: Path) -> list[str]:
    """Names of `mod`'s module-level path constants that ARE the corpus or sit under it.

    Deliberately the same shape as `_unredirected_destructive_paths` above — every
    `Path` the module holds, exemptions by name only — because a suffix rule (`_DIR`,
    `_DIR` + `_DB`) is only as wide as the last name somebody thought of, and
    `TRAJECTORIES` / `MINED_CORPUS` / `TRAJ_ARCHIVE` would each walk straight through a
    suffix rule. `DATA_ROOT` and `_TREE` stay exempt for the reasons written there: the
    root is entered, never removed, and the corpus is inside it.
    """
    return sorted(
        f"{name} -> {value}" for name, value in vars(mod).items()
        if isinstance(value, Path) and not name.startswith("__")
        and name not in NON_TARGET_PATHS
        and (value == corpus or corpus in value.parents))


def test_the_docstring_records_the_trajectory_corpus_as_deliberately_unbounded(rs):
    """Clause 1: the exclusion is recorded where a widening pass would read it, dated,
    with its reason and its alternative, and without a store count.

    The count is the part that rots. This docstring's own numbered list already skips
    four, five and six and never numbers `AUTONOMY_RUNS_DIR`, `AUTONOMY_TASKS_DIR` or
    `CANDIDATES_DIR` at all, and the sweep's store count has moved twice since the
    paragraph this one replaces would have said nine. A paragraph that repeats a number
    is a paragraph that goes false the next time a store is added, so the ban is
    asserted rather than asked for.
    """
    para = _exclusion_paragraph(rs.__doc__ or "")
    flat = " ".join(para.split())

    assert "_pipeline/trajectories" in flat, (
        "the paragraph does not name the corpus by path, so a grep of this file for "
        "the exclusion still finds only store 2's session-gzip rationale")
    assert "deliberately" in para.lower(), (
        "the exclusion is stated as a fact rather than a decision, which is the word "
        "a widening pass needs to see before it edits")
    # The dependency, with its numbers, because "someone decided this" does not stop a
    # widening pass — the floor that breaks does.
    assert "conversation_relations" in flat, (
        "the paragraph lost the consumer whose floors the corpus feeds")
    assert "5 day-files" in flat and "200 raw" in flat and "100 aggregate" in flat, (
        "the volume and pair floors are not quoted, so the paragraph cannot say what "
        f"an mtime window would break: {flat}")
    assert "2026-09-22" in flat and "cannot be rebuilt" in flat, (
        "the 2026-09-22 deletion precedent is gone — the only evidence that this corpus "
        "is unrecoverable once archived past its readers")
    # The alternative, so a future pass narrows the corpus instead of mtime-archiving it.
    assert "pair-preserving compaction" in flat, (
        "the paragraph no longer names the discipline that replaces mtime archiving")
    assert "mtime" in flat, "the rejected approach is no longer named, so it can be re-proposed"

    counted = re.findall(r"(?i)\b(?:one|two|three|four|five|six|seven|eight|nine|ten|"
                         r"eleven|twelve|thirteen|\d+)\s+stores?\b", rs.__doc__ or "")
    assert not counted, (
        f"the docstring counts stores ({counted}); the count moves every time a store "
        "is added, which is how the last such paragraph went false")


def test_a_backdated_trajectory_day_file_survives_the_shipped_apply_run(tmp_path):
    """Clause 2: the shipped script, run the way cron runs it, leaves a 400-day-old file
    inside the corpus byte-identical — and is proven to have been destructive on the
    same run.

    The fixture-based tests cannot answer this: they supply the store paths, so they can
    only report what the fixture chose. This runs the file with no venv and no pytest
    against a data root of its own, and plants a store the sweep DOES own
    (`groundskeeper-queue.json`, past its 30-day window) beside the corpus file. Without
    that decoy an `--apply` that found nothing at all would satisfy every assertion here,
    which is the false-green this file's own pair test guards the same way.
    """
    py3 = shutil.which("python3")
    if not py3:
        pytest.skip("no bare python3 to prove the no-venv path against")
    root = tmp_path / "data"
    corpus = _corpus_under(root)
    corpus.mkdir(parents=True)
    day = corpus / "2026-01-01.jsonl"
    payload = (json.dumps({"session_id": "s1", "docs": ["a.md", "b.md"]}) + "\n").encode()
    day.write_bytes(payload)
    _backdate(day, _CORPUS_STALE_DAYS)
    stale_mtime = day.stat().st_mtime
    # The decoy store: named by the script, past its window, and expected to GO. Its
    # deletion is what proves the corpus file survived a sweep that was actually applying.
    queue = root / "_pipeline" / "groundskeeper-queue.json"
    queue.write_bytes(b"x" * 2048)
    _backdate(queue, 31)

    env = dict(os.environ)
    env["LLOYD_DATA"] = str(root)
    env["LLOYD_VAULT_ROOT"] = str(tmp_path / "no-vault")

    def run(*args):
        return subprocess.run([py3, str(_SCRIPT), *args], capture_output=True,
                              text=True, env=env, cwd="/", timeout=120)

    dry = run()
    assert dry.returncode == 0, dry.stderr[-800:]
    assert day.is_file(), "a dry run deleted the corpus"

    applied = run("--apply")
    assert applied.returncode == _APPLY_STATUS_FROM_A_WORKTREE, applied.stderr[-800:]
    assert not queue.exists(), (
        "this run deleted nothing at all, so the corpus surviving it is not evidence "
        "that the sweep would leave it alone")
    assert day.is_file(), "the sweep archived or deleted the mined trajectory corpus"
    assert day.read_bytes() == payload, "the corpus file was rewritten, not left alone"
    assert day.stat().st_mtime == stale_mtime, "a store touched the corpus file's mtime"
    assert sorted(p.name for p in corpus.iterdir()) == ["2026-01-01.jsonl"], (
        "something appeared in the corpus directory — an archived copy is as good as an "
        "archive once the reader globs *.jsonl")
    # The report is the operator's list of what got bounded, so a corpus line in it means
    # a store was added whatever this file's prose says. The `data root:` line is excluded
    # and nothing else is: under pytest it carries `tmp_path`, whose directory name is
    # THIS test's own id — `test_a_backdated_trajectory_da0` — so a whole-stdout scan
    # would find the word inside the path the sweep was told to use.
    for out in (dry.stdout, applied.stdout):
        named = [ln for ln in out.splitlines()
                 if "trajector" in ln.lower() and not ln.startswith("  data root:")]
        assert not named, f"the sweep reported a trajectories store: {named}"


def test_no_store_the_sweep_resolves_lands_on_the_trajectory_corpus(tmp_path, monkeypatch):
    """Clause 3: no path the sweep module resolves is the corpus or anything under it.

    The behavioural test above proves the CURRENT script leaves the corpus alone; this one
    is the earlier tripwire, and it costs milliseconds. It reads the constants off a fresh
    import with `LLOYD_DATA` pointed at a scratch root — the resolution, not the
    fixture's redirections — so a store added as `DATA_ROOT / "_pipeline" / "trajectories"`
    is caught whether or not a future fixture remembers to redirect it. `WORKERS_DB` is in
    scope by the same rule: it is a `Path` the module holds, and the fixture treats it as
    deletable for exactly that reason.
    """
    mod = _load(monkeypatch, lloyd_data=tmp_path / "data")
    corpus = _corpus_under(mod.DATA_ROOT)

    resolved = {name for name, value in vars(mod).items()
                if isinstance(value, Path) and not name.startswith("__")}
    assert {"SESSIONS_DIR", "TASKS_DIR", "TRANSCRIPT_SCRATCH_DIR", "CANDIDATES_DIR",
            "GROUNDSKEEPER_QUEUE_FILE", "WORKERS_DB"} <= resolved, (
        f"the enumeration found only {sorted(resolved)}: too few to be the sweep's "
        "stores, so a green below would be an empty scan rather than an absence")
    assert _paths_landing_on(mod, corpus) == [], (
        "a store the sweep resolves now points at the corpus this script deliberately "
        f"does not bound: {_paths_landing_on(mod, corpus)}")

    decoy = types.SimpleNamespace(TRAJECTORIES_DIR=corpus / "2026-01-01.jsonl",
                                  SESSIONS_DIR=mod.DATA_ROOT / "sessions")
    named = _paths_landing_on(decoy, corpus)
    assert len(named) == 1 and named[0].startswith("TRAJECTORIES_DIR"), (
        f"the finder does not even name a corpus path planted in a stand-in module: {named}")


# ── #4249: ~/lloyd-data/eval/baselines/ is held on purpose, and says so ──────
#
# #3987's finding was that the sweep's two bounded eval stores make the third eval
# directory read as covered: `eval/tool-quality/` (store 17) and
# `eval/measurements/injection-canary/` both appear in the store list, so a widening pass
# that greps for `eval/` sees two hits and moves on. The question then arrived on four
# passes (#3908, #3917, #4023, owed-check 2026-11-17) because nothing in the tree said
# the absence was a decision. This is prose plus the same two behavioural pins the
# trajectory section above already uses — no store path may land there, and the shipped
# `--apply` must leave the bytes alone — deliberately NOT a delete rule, an age window or
# a report row: those are owed-check's call on a future measurement, not this round's.
#
# Measured basis, re-run before writing: `du -sb` on 2026-11-17 gave 55,315,971 bytes over
# 216 entries at `-mindepth 1` (213 files, 3 directories); the same commands on
# 2026-11-24 gave 59,441,308 bytes / 236 entries / 233 files, and `df -P` put the data
# filesystem at 46% used. The note carries both dates so a later pass can see the rate.

#: The directory the hold is about, spelled the way `app.paths.EVAL_BASELINES_DIR` does.
def _baselines_under(root: Path) -> Path:
    return root / "eval" / "baselines"


def _baselines_hold_paragraph(doc: str) -> str:
    """The module docstring's eval/baselines paragraph, cut on its own heading.

    `_exclusion_paragraph`'s shape and the reason for it: slice to the paragraph's
    blank-line terminator, so a qualifier moved down into the Usage block changes this
    finder's output instead of keeping it reassuringly unchanged. Its heading is searched
    for separately (`_HOLD_HEADING`) rather than through `doc.find("Deliberately NOT a
    store")` because that helper takes the FIRST match and belongs to the trajectory
    paragraph, which sits above this one — the ordering is asserted below, not assumed.
    """
    start = doc.find(_HOLD_HEADING)
    assert start >= 0, (
        "the sweep's docstring no longer carries the paragraph that records "
        "~/lloyd-data/eval/baselines/ as held — the ruling lives on the board and nowhere "
        "in the tree, which is the state that produced four repeat asks")
    rest = doc[start:]
    end = rest.find("\n\n")
    assert end > 0, "the eval/baselines paragraph runs to the end of the docstring"
    return rest[:end]


_HOLD_HEADING = "Also deliberately NOT a store: ~/lloyd-data/eval/baselines/"


def test_the_docstring_records_the_eval_baselines_hold_below_the_trajectory_exclusion(rs):
    """Clause 1: the hold is recorded where a widening pass reads it, dated, and BELOW the
    trajectory exclusion so that paragraph's own finder still returns the trajectory text.

    The date and the byte count are the point, not decoration: the four repeat asks were
    each answered by re-measuring, and a note that says only "we decided not to" invites a
    fifth. The placement assertion is the one that protects a green test two sections
    above — `_exclusion_paragraph` slices on the first `"Deliberately NOT a store"`
    occurrence, so an exclusion inserted ABOVE the trajectory paragraph would silently
    start grading the wrong prose.
    """
    doc = rs.__doc__ or ""
    para = _baselines_hold_paragraph(doc)
    flat = " ".join(para.split())

    assert "~/lloyd-data/eval/baselines/" in flat, (
        "the paragraph does not name the directory by data-root path, so a grep of this "
        "file for the hold still finds only the two bounded eval stores")
    assert "deliberately" in para.lower(), (
        "the hold is stated as a fact rather than a decision, which is the word a "
        "widening pass needs before it edits")
    assert "ruling rather than an omission" in flat, (
        "the paragraph does not say the absence of a rule is intentional, so it reads as "
        "an omission to the next pass and the question comes back a fifth time")
    for token, why in (
            ("54 MB", "no human-readable size, so nobody can compare it to the 1 GB bound"),
            ("55,315,971 bytes", "the exact measure behind the ruling is gone"),
            ("216 entries", "the entry count the ruling was made on is gone"),
            ("213 files", "the file count the ruling was made on is gone"),
            ("2026-11-17", "the measurement is undated, so it cannot be re-run against")):
        assert token in flat, f"{why}: {flat[:200]}"

    assert doc.find(_HOLD_HEADING) > doc.find("Deliberately NOT a store"), (
        "the eval/baselines hold now precedes the trajectory exclusion; "
        "`_exclusion_paragraph` takes the first match and would start grading this "
        "paragraph instead of that one")
    trajectory = _exclusion_paragraph(doc)
    assert "_pipeline/trajectories" in trajectory and "eval/baselines" not in trajectory, (
        "`_exclusion_paragraph` no longer returns the trajectory paragraph")

    counted = re.findall(r"(?i)\b(?:one|two|three|four|five|six|seven|eight|nine|ten|"
                         r"eleven|twelve|thirteen|\d+)\s+stores?\b", doc)
    assert not counted, (
        f"the docstring counts stores ({counted}); the count moves every time a store is "
        "added, and the new paragraph must not introduce one (clause 5)")


def test_the_eval_baselines_note_names_the_commit_route_and_no_second_owner(rs):
    """Clause 2: the note gives the route for bytes worth keeping — copy and commit — and
    credits no other component with bounding the directory.

    "Copy into the vault and commit" is exercised precedent, not an invention: #3916
    committed a fixture-run witness that way and #4118 archived an artifact and its cliff
    sample, all on `~/obsidian` (`1d704b60d`, `b252cb515`, `631713718`). The second half is
    the more dangerous half. `agent-services/guardian/datawatch.py` really does watch a name
    spelled `eval/baselines`, and a note that cited it as an owner would hand the next pass
    a reason to delete these bytes — so the claim is checked against the watcher's own
    source: the name lives in `RUNTIME_NAMES`, a tuple of CHECKOUT-relative entries, and
    that module never imports the constant that names the data-root directory.
    """
    flat = " ".join(_baselines_hold_paragraph(rs.__doc__ or "").split())

    assert "backlog/data/" in flat, "the note names no destination for kept bytes"
    assert "commit" in flat.lower(), "the route is named without the step that preserves them"
    for sha in ("1d704b60d", "b252cb515", "631713718"):
        assert sha in flat, f"the note lost the vault precedent that the route is exercised: {sha}"
    assert "a copy, not a delete" in flat.lower(), (
        "the route no longer says what it replaces, so a sweep arm can be re-proposed as "
        "the same outcome")
    assert "nobody else bounds it" in flat.lower(), (
        "the note does not deny a second owner, which is the claim that makes a delete "
        "look safe")
    assert "repo-relative" in flat.lower() and "RUNTIME_NAMES" in flat, (
        "datawatch is named without saying its `eval/baselines` is a different path, so "
        "the note would be read as crediting it with this directory")

    watcher = Path(__file__).resolve().parents[1] / "agent-services" / "guardian" / "datawatch.py"
    src = watcher.read_text()
    block = src[src.index("RUNTIME_NAMES = ("):]
    block = block[:block.index("\n)") + 2]
    assert '"eval/baselines"' in block, (
        "the note calls datawatch's name a RUNTIME_NAMES entry; the watcher no longer "
        "keeps it there, so the sentence about a repo-relative watch needs re-reading")
    assert "EVAL_BASELINES_DIR" not in src, (
        "datawatch now imports the constant that names the data-root baselines directory, "
        "so it may really be a second owner — re-read this paragraph before deleting "
        "anything under eval/baselines")


def test_the_eval_baselines_note_states_the_revisit_bound_and_its_first_arm(rs):
    """Clause 3: the revisit trigger is pressure rather than age, and the first arm when it
    trips is store 17's shape — a report with no delete — never a deleter.

    The bound has to be a number the note can already be measured against (54 MB against
    1 GB, 54% free against 10%), and the first arm has to be named, because the
    temptation when a directory finally looks big is the mtime window this item refused.
    Store 17 is cited by its real shape, so the reference cannot drift: that store's own
    docstring entry is read for the phrase that makes it report-without-delete, and the
    rung is confirmed to ignore `apply` the way the note implies.
    """
    doc = rs.__doc__ or ""
    flat = " ".join(_baselines_hold_paragraph(doc).split())

    assert "1 GB" in flat, "the size half of the revisit bound is missing"
    assert "10% free" in flat, "the headroom half of the revisit bound is missing"
    assert "pressure, not age" in flat.lower(), (
        "the trigger is not named as pressure, so an mtime window reads as the default "
        "answer: " + flat[:160])
    assert "report-only" in flat.lower() and "store 17" in flat, (
        "the note does not name the first arm as a report row in store 17's shape")
    assert "never a deleter" in flat.lower(), (
        "the note allows a delete as the first arm, which is the transition this item "
        "refused four times")

    tool_quality = _store_paragraph(doc, "17. ~/lloyd-data/eval/tool-quality/")
    assert "REPORTS and does not bound" in " ".join(tool_quality.split()), (
        "store 17 is no longer the report-without-delete shape the note points at, so the "
        "first arm needs a different exemplar")


def test_no_store_the_sweep_resolves_lands_on_the_eval_baselines_directory(tmp_path, monkeypatch):
    """Clause 4a: no path the sweep module resolves is the baselines directory or anything
    under it — the hold pinned as behaviour, not as a grep of the prose.

    Same instrument the trajectory section uses: every module-level `Path` off a fresh
    import with `LLOYD_DATA` at a scratch root, so a store added tomorrow as
    `DATA_ROOT / "eval" / "baselines"` is caught whether or not a fixture redirects it. The
    decoy is what makes the green mean something: a stand-in module holding one baselines
    path must produce exactly one hit, proving the enumeration can see such a constant at
    all.
    """
    mod = _load(monkeypatch, lloyd_data=tmp_path / "data")
    held = _baselines_under(mod.DATA_ROOT)

    resolved = {name for name, value in vars(mod).items()
                if isinstance(value, Path) and not name.startswith("__")}
    assert {"SESSIONS_DIR", "TASKS_DIR", "TOOL_QUALITY_DIR", "WORKERS_DB"} <= resolved, (
        f"the enumeration found only {sorted(resolved)}: too few to be the sweep's stores, "
        "so a green below would be an empty scan rather than an absence")
    assert _paths_landing_on(mod, held) == [], (
        "a store the sweep resolves now points at the directory this script deliberately "
        f"does not bound: {_paths_landing_on(mod, held)}")

    decoy = types.SimpleNamespace(EVAL_BASELINES_DIR=held / "nightly-2026-11-01.json",
                                  SESSIONS_DIR=mod.DATA_ROOT / "sessions")
    named = _paths_landing_on(decoy, held)
    assert len(named) == 1 and named[0].startswith("EVAL_BASELINES_DIR"), (
        f"the finder does not even name a baselines path planted in a stand-in module: {named}")


def test_the_shipped_apply_run_leaves_every_planted_baselines_file_in_place(tmp_path):
    """Clause 4b and 5: the shipped script, run the way cron runs it, leaves every planted
    baseline byte-identical, and the report gains no baselines row.

    Fixture-based calls cannot answer this — they supply the store paths, so they can only
    report what the fixture chose. This runs the file with no venv against a data root of
    its own, planting the decoy store the sweep DOES own (`groundskeeper-queue.json`, past
    its 30-day window) beside the baselines. Without it an `--apply` that deleted nothing
    at all would satisfy every assertion here. The files are backdated 400 days, past the
    widest window in the script (`SESSION_ARCHIVE_AGE_DAYS` = 90), so a survivor is a file
    no rule could have reached rather than one that happened to sit inside a horizon. The
    no-extra-report-line assertion is the in-repo half of the owed check that a live sweep
    still prints the same store lines: prose must not become a row.
    """
    py3 = shutil.which("python3")
    if not py3:
        pytest.skip("no bare python3 to prove the no-venv path against")
    root = tmp_path / "data"
    held = _baselines_under(root)
    held.mkdir(parents=True)
    planted = {}
    for name in ("nightly-2026-01-01.json", "nightly-2026-01-08.json",
                 "abba-A1-empty-20260110-070319.json"):
        payload = json.dumps({"baseline": name, "queries": 86}).encode()
        path = held / name
        path.write_bytes(payload)
        _backdate(path, 400)
        planted[name] = (payload, path.stat().st_mtime)
    (root / "_pipeline").mkdir(parents=True)
    queue = root / "_pipeline" / "groundskeeper-queue.json"
    queue.write_bytes(b"x" * 2048)
    _backdate(queue, 31)

    env = dict(os.environ)
    env["LLOYD_DATA"] = str(root)
    env["LLOYD_VAULT_ROOT"] = str(tmp_path / "no-vault")

    def run(*args):
        return subprocess.run([py3, str(_SCRIPT), *args], capture_output=True,
                              text=True, env=env, cwd="/", timeout=120)

    dry = run()
    assert dry.returncode == 0, dry.stderr[-800:]
    applied = run("--apply")
    assert applied.returncode == _APPLY_STATUS_FROM_A_WORKTREE, applied.stderr[-800:]
    assert not queue.exists(), (
        "this run deleted nothing at all, so the baselines surviving it is not evidence "
        "that the sweep would leave them alone")
    for name, (payload, mtime) in planted.items():
        path = held / name
        assert path.is_file(), f"the sweep archived or deleted a baseline: {name}"
        assert path.read_bytes() == payload, f"a baseline was rewritten, not left: {name}"
        assert path.stat().st_mtime == mtime, f"a store touched the baseline's mtime: {name}"
    assert sorted(p.name for p in held.iterdir()) == sorted(planted), (
        "something appeared in the baselines directory — an archived copy is as good as an "
        "archive once a reader globs nightly-*.json")
    for out in (dry.stdout, applied.stdout):
        named = [ln for ln in out.splitlines()
                 if "baseline" in ln.lower() and not ln.startswith("  data root:")]
        assert not named, f"the sweep reported an eval/baselines store: {named}"


# ── #4741: the eval corpus/trial class is counted, and bounded by nobody ─────
#
# `$LLOYD_DATA/eval-out/` (the observation-compression corpora) and the numeric
# `$LLOYD_DATA/eval/<id>/` run dirs were named by nothing under `scripts/` at base 034799c7:
# `git grep -n "eval-out" -- scripts/` is empty there, `git grep -ln "eval-out"` returns one
# file (`tests/test_observation_compression_eval.py`), and `git log -S'eval-out'` has exactly
# one commit, 2efe09c8, the note publisher. The sweep's only eval paths were `TOOL_QUALITY_DIR`
# (store 17) and the tree-relative `INJECTION_CANARY_DIR`, so the class had no row, no count
# and no byte total on the report an operator approves `--apply` from. Measured over the
# production data root on 2026-11-30: `eval-out/` 14 files / 1,261,709,474 B, of which
# `observation-compression-corpus.yaml` alone is 1,245,716,690 B; and 22 numeric run dirs
# holding 161,253 files / 3,260,290,208 B, the largest `eval/3076` at 49 files /
# 2,178,875,740 B — the two side indices `tests/test_eval_corpus_guard.py`'s `TRIAL_DIR`
# opens read-only. (`find eval/[0-9]*` reads 161,262 / 3,260,748,227 over the same tree: the
# glob also catches `eval/1456-seeding/`, 9 files / 458,019 B, which is not a run dir and the
# digits rule in the module keeps out. Both instruments agree on the 22 dirs themselves.)
# `df` put the data filesystem at 47% used with 2.0 T free, so the gap was never pressure: it
# was an inventory that did not name them. #4206's headline reads as a largest-store claim and
# was not one — `~/lloyd-data/rssc/2026-11/video.mp4` measures 3,480,159,138 B, larger than
# any store it named.
#
# What the class is: eval evidence two green tests read, so the fix is a census that deletes
# nothing — never an age window, which would drop the corpus a published note cites. And the
# census RIDES store 17's printed line instead of becoming store 34, because every indented
# line `main()` prints is a store to `_store_report_lines`: a 34th would force
# `skills/retention-sweep/SKILL.md`'s "33 stores"/"33 in all" wording and task #79's numbered
# enumeration to be recounted, which clause 3 of this item forbids. That is #4427's move on
# store 32's line — a ruling's subject as a segment, not a store.

#: The docstring heading of the new paragraph, spelled here so a finder matches the
#: paragraph and not the word "eval" wherever it appears.
_EVAL_EVIDENCE_HEADING = "Also deliberately NOT a store, and REPORTED"

#: The two tests that read these bytes. Named by path because the census line's whole
#: promise is telling a reader where to go and look before anyone calls 4.5 GB scratch.
_EVAL_EVIDENCE_READERS = ("tests/test_observation_compression_eval.py",
                          "tests/test_eval_corpus_guard.py")

#: The action words a REPORT ONLY segment must not carry. Store 17's own line node (#2472
#: clause 1) holds its line to this set; the census shares the line, so it shares the ban —
#: a segment that reads as an approval item is the exact misreading the item refused.
_EVAL_EVIDENCE_FORBIDDEN = ("would", "deleted", "delete ", "freed", "pruned", "removed",
                            "archived", "gzipped", "collected")


#: The planted payloads, named because the census node asserts the byte totals these carry
#: and a second copy of a literal in an assertion is a number that can drift from the file.
_EVAL_CORPUS = b"corpus:\n  rows: 200\n" * 7
_EVAL_SMALL = b"rows: 200\n"
_EVAL_TRIAL = b"SQLite format 3\x00" + b"\x00" * 4096
_EVAL_CONF = b"collections: {}\n"
_EVAL_NIGHT = b'{"queries": 86}\n'


def _eval_evidence_paths(obj, data_root: Path) -> list[str]:
    """Names of `obj`'s `Path` attributes that are `eval-out/`, sit under it, or sit on or
    under a numeric `eval/<id>/` run dir.

    `_paths_landing_on`'s shape — every `Path` the module holds, exemptions by name only —
    with a second rule the baselines rail does not need: the trial directories are named by
    their SHAPE, an `eval` segment followed by an all-digits one, because there are 22 of them
    on this box and a rail that listed `3076` by hand would cover the one the item happened to
    name. The digits rule is also what keeps the three settled rulings out without a list:
    `baselines`, `tool-quality` and `measurements` are not digits, so no exclusion set can
    drift as they change.
    """
    hits = []
    for name, value in vars(obj).items():
        if not isinstance(value, Path) or name.startswith("__") or name in NON_TARGET_PATHS:
            continue
        if value == data_root / "eval-out" or data_root / "eval-out" in value.parents:
            hits.append(name)
            continue
        parts = value.parts
        if any(parts[i] == "eval" and i + 1 < len(parts) and parts[i + 1].isdigit()
               for i in range(len(parts))):
            hits.append(name)
    return sorted(hits)


def _eval_evidence_paragraph(doc: str) -> str:
    """The module docstring's eval corpus/trial paragraph, cut on its own heading.

    `_exclusion_paragraph`'s and `_baselines_hold_paragraph`'s shape for the same reason:
    slice to the paragraph's blank-line terminator, so a qualifier pushed down into the
    numbered store list below changes this finder's output instead of leaving it
    reassuringly unchanged.
    """
    start = doc.find(_EVAL_EVIDENCE_HEADING)
    assert start >= 0, (
        "the sweep's docstring no longer carries the paragraph that records `eval-out/` "
        "and the numeric `eval/<id>/` run dirs as reported-but-unbounded")
    rest = doc[start:]
    end = rest.find("\n\n")
    assert end > 0, "the eval corpus/trial paragraph runs to the end of the docstring"
    return rest[:end]


def _eval_evidence_line(out: str) -> str:
    """The one printed line carrying the census, and only one.

    Singular rather than a first match, exactly as `_tool_quality_report_line` does it: two
    census segments would be two byte totals for one class on one report.
    """
    hits = [ln for ln in out.splitlines() if "eval evidence" in ln]
    assert len(hits) == 1, f"expected exactly one census segment, got {hits}"
    return hits[0]


def _plant_eval_evidence(root: Path, *, days: float = 0.0) -> dict:
    """Plant the class plus its two ruled neighbours under `root`, and describe what was planted.

    `eval-out/observation-compression-corpus.yaml` and `eval/9999/idx/arm.sqlite` are the
    two shapes the item names, at the sizes they have in production (the corpus at its real
    1,245,716,690 would make every node here allocate 1.2 GB, so the census is proven over a
    payload of known size instead — the numbers a node asserts are the numbers it planted).
    `eval/baselines/` and `eval/tool-quality/` are planted alongside as the neighbours that
    ALREADY have rulings, so a census that swept all of `eval/` is caught here rather than
    praised by a green.
    """
    planted = {
        "eval-out/observation-compression-corpus.yaml": _EVAL_CORPUS,
        "eval-out/obs-comp-corpus-200rows.yaml": _EVAL_SMALL,
        "eval/9999/idx/arm.sqlite": _EVAL_TRIAL,
        "eval/9999/idx/conf/arm.yml": _EVAL_CONF,
        "eval/9999/data/eval/baselines/nightly-2026-01-01.json": _EVAL_NIGHT,
        "eval/baselines/nightly-2026-01-08.json": _EVAL_NIGHT,
        "eval/tool-quality/2026-01-09.json": b'{"tools": {}}\n',
    }
    made = {}
    for rel, payload in planted.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        if days:
            _backdate(path, days)
        made[rel] = (payload, path.stat().st_mtime)
    return made


def test_the_eval_evidence_census_counts_both_classes_and_nothing_else(tmp_path, monkeypatch):
    """Clause 1's measurement half: one census over both classes, files and bytes, and the
    two eval neighbours that already have rulings are NOT in it.

    The counts are the ones this fixture planted, read back from the census dict rather than
    off the rendered string, because the assertion that has to survive a wording change is
    the arithmetic: 2 corpora in `eval-out/`, 3 files in `eval/9999/` (the sidecar `idx/`
    pair and the `data/eval/baselines/` night, both INSIDE the run dir and both counted),
    and neither `eval/baselines/` nor `eval/tool-quality/`, which are store 17 and the
    #3908 hold respectively. The nested `data/eval/baselines/` is the trap the other way: a
    path with `baselines` in it that belongs to this class because it sits under `eval/9999/`.
    """
    mod = _load(monkeypatch, lloyd_data=tmp_path / "data")
    root = tmp_path / "data"
    _plant_eval_evidence(root)

    ev = mod._eval_evidence_census(root)

    assert ev["out_present"] is True
    assert ev["out_files"] == 2, ev
    assert ev["out_bytes"] == len(_EVAL_CORPUS) + len(_EVAL_SMALL), ev
    assert ev["run_dirs"] == 1, ev
    assert ev["run_files"] == 3, ev
    assert ev["run_bytes"] == len(_EVAL_TRIAL) + len(_EVAL_CONF) + len(_EVAL_NIGHT), ev
    assert [n for n, _f, _b in ev["named"]] == ["9999"], ev["named"]
    # The neighbours: counted by their own stores, never inside this class's totals.
    assert ev["out_other"] == 0 and ev["run_other"] == 0, ev
    assert (root / "eval" / "baselines" / "nightly-2026-01-08.json").is_file()


def test_the_eval_evidence_census_reports_an_absent_class_and_creates_nothing(tmp_path,
                                                                             monkeypatch):
    """A data root with no eval evidence reports it as absent and stays as it was.

    The same rule store 17 and store 32 hold: a census that `mkdir`s what it only counts
    leaves the report unable to tell "nothing here" from "not yet", and on the production
    root the difference is 4.5 GB.
    """
    mod = _load(monkeypatch, lloyd_data=tmp_path / "data")
    root = tmp_path / "data"
    root.mkdir(parents=True)
    before = sorted(p.name for p in root.iterdir())

    ev = mod._eval_evidence_census(root)

    assert ev["out_present"] is False and ev["out_files"] == 0, ev
    assert ev["run_dirs"] == 0 and ev["run_bytes"] == 0, ev
    assert sorted(p.name for p in root.iterdir()) == before, (
        "counting eval evidence created some of it")


def test_the_eval_evidence_segment_says_report_only_and_names_both_readers(tmp_path,
                                                                          monkeypatch):
    """Clause 2's line half: REPORT ONLY in as many words, both readers named, both classes'
    counts printed, and no verb anywhere that claims an action.

    The forbidden-word loop is store 17's own guard extended to the segment now sharing its
    line: `collected` and `archived` are the two that would read as coverage of a class this
    sweep deliberately does not touch.
    """
    mod = _load(monkeypatch, lloyd_data=tmp_path / "data")
    root = tmp_path / "data"
    _plant_eval_evidence(root)

    seg = mod._eval_evidence_segment(mod._eval_evidence_census(root))
    flat = " ".join(seg.split())

    assert "REPORT ONLY" in seg, seg
    for reader in _EVAL_EVIDENCE_READERS:
        assert reader in seg, f"the census does not name the test that reads these bytes: {seg}"
    assert "eval-out/" in seg, seg
    assert "eval/<id>/" in seg, seg
    assert "2 file" in seg, seg
    for token in ("9999",):
        assert token in seg, f"the largest run dir is not named, so 3076 never prints: {seg}"
    for word in _EVAL_EVIDENCE_FORBIDDEN:
        assert word not in flat.lower(), f"{word!r} claims an action: {seg}"

    absent = " ".join(mod._eval_evidence_segment(
        mod._eval_evidence_census(root / "nowhere")).split())
    assert "absent" in absent and "0 file" in absent, absent
    for word in _EVAL_EVIDENCE_FORBIDDEN:
        assert word not in absent.lower(), absent


def test_the_census_rides_store_17s_line_and_costs_no_34th_store_line(rs, monkeypatch,
                                                                      capsys):
    """Clause 3's mechanism: the census is a segment of the tool-quality line, and the report
    still prints 33 store lines.

    The two halves are one claim with its sign flipped — the census reaching the report and
    the store census not growing — so they are read off ONE `main()` run, the same
    `_store_report_lines` selector every count comparison in this file uses.
    """
    out = _dry_run_report(rs, monkeypatch, capsys)
    line = _eval_evidence_line(out)

    assert "tool-quality rows" in line, (
        f"the census is on its own line, which is a 34th store line: {line}")
    assert len(_store_report_lines(out)) == 33, (
        f"the census cost a store line: {_store_report_lines(out)}")


def test_the_census_costs_no_recount_of_the_skill_or_the_task_description(rs, _store_report):
    """Clause 3: the two prose surfaces that count stores are left exactly as they were.

    `test_the_skill_says_twenty_stores_and_its_table_has_a_row_per_report_line` and
    `test_the_task_description_names_every_store_the_sweep_prints` already hold the skill
    table and task #79's enumeration against the printed lines; what this node adds is the
    other half of "unedited" — the census prose must not have been pushed onto those surfaces
    to make the counts line up again. A census that reached the skill table would be a store
    the sweep does not bound, described as one that does.
    """
    skill = rs.vault_root() / "skills" / "retention-sweep" / "SKILL.md"
    if not skill.is_file():
        pytest.skip(f"the vault skill is not reachable from here: {skill}")
    text = skill.read_text(encoding="utf-8")

    assert len(_store_report) == 33, _store_report
    assert "33 stores" in text and "33 in all" in text, (
        "the skill's store count moved, so the census became a 34th store")
    assert "eval-out" not in text, "the census reached the skill's store wording"
    assert "observation-compression" not in text, "the census reached the skill's store wording"

    front = _task79_front_matter(rs)
    if front is None:
        pytest.skip("task #79's front matter is not reachable from here")
    description = front[1]
    assert "eval-out" not in description, "the census reached task #79's enumeration"
    _assert_description_names_the_reported_stores(description, _store_report, "task #79")


def test_the_shipped_apply_run_leaves_every_planted_eval_evidence_file_in_place(tmp_path):
    """Clauses 1 and 4: the shipped script run the way cron runs it counts the class in both
    modes and leaves every planted byte of it on disk in `--apply`.

    Two decoy stores the sweep DOES own ride along so a run that deleted nothing at all cannot
    satisfy a survivor: `groundskeeper-queue.json` past its 30-day window (a plain unlink) and
    a conversation session 200 days inactive, which is past `SESSION_ARCHIVE_AGE_DAYS` = 90 —
    the widest window in the script, so a planted file no rule could have reached is a planted
    file 400 days old. The two eval neighbours with their own rulings are planted too, and the
    census segment has to be BYTE-IDENTICAL between the dry run and the apply: this class has
    no second tense, because it has no delete, and a line that changes between the two runs is
    a line an operator reads as something to approve.
    """
    py3 = shutil.which("python3")
    if not py3:
        pytest.skip("no bare python3 to prove the no-venv path against")
    root = tmp_path / "data"
    root.mkdir(parents=True)
    planted = _plant_eval_evidence(root, days=400)

    queue = root / "_pipeline" / "groundskeeper-queue.json"
    queue.parent.mkdir(parents=True, exist_ok=True)
    queue.write_bytes(b"x" * 2048)
    _backdate(queue, 31)
    sessions = root / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    # Aged on `last_active`, not mtime: `_session_age_days` reads the field because mtime
    # lies, and a decoy aged by utime alone would sit inside the window it is meant to prove.
    session = _write_session(sessions, "chat-2025-05-01-fixture", 200)

    env = dict(os.environ)
    env["LLOYD_DATA"] = str(root)
    env["LLOYD_VAULT_ROOT"] = str(tmp_path / "no-vault")

    def run(*args):
        return subprocess.run([py3, str(_SCRIPT), *args], capture_output=True,
                              text=True, env=env, cwd="/", timeout=180)

    dry = run()
    assert dry.returncode == 0, dry.stderr[-800:]
    applied = run("--apply")
    assert applied.returncode == _APPLY_STATUS_FROM_A_WORKTREE, applied.stderr[-800:]

    # The two owned decoys moved, or nothing here was tested.
    assert not queue.exists(), "this run deleted nothing at all, so the census surviving it " \
                               "is not evidence that the sweep would leave the corpus alone"
    assert not session.exists(), "the 90-day session store did not run, so the apply that " \
                                "left the eval bytes alone proved nothing about a delete pass"
    assert session.with_suffix(".json.gz").is_file(), "the session vanished without archiving"

    for rel, (payload, mtime) in planted.items():
        path = root / rel
        assert path.is_file(), f"the sweep deleted eval evidence: {rel}"
        assert path.read_bytes() == payload, f"eval evidence was rewritten, not left: {rel}"
        assert path.stat().st_mtime == mtime, f"a store touched its mtime: {rel}"

    dry_seg = _eval_evidence_line(dry.stdout)
    applied_seg = _eval_evidence_line(applied.stdout)
    assert dry_seg == applied_seg, (
        f"the census changed tense between modes: {dry_seg!r} vs {applied_seg!r}")
    assert "eval-out/" in dry_seg and "eval/9999" in dry_seg, dry_seg
    # Not `== 33`: an empty tmp root skips the stores that need a vault or an automod round to
    # speak of (30 lines here, measured), and the 33 claim is the `rs` fixture's, pinned by the
    # node above. What THIS root can prove about the census's cost is the mode-invariance the
    # other nodes cannot: the shipped `--apply` prints exactly the lines the dry run printed,
    # so the census added a segment to neither mode's report and a line to neither's either.
    dry_lines = _store_report_lines(dry.stdout)
    applied_lines = _store_report_lines(applied.stdout)
    assert len(applied_lines) == len(dry_lines) == 30, (
        f"the shipped run's store census moved: apply {len(applied_lines)} vs dry "
        f"{len(dry_lines)} — this fixture root measured 30 lines at base")


def test_no_store_the_sweep_resolves_lands_on_the_eval_corpus_or_a_trial_dir(tmp_path,
                                                                            monkeypatch):
    """Clause 5: no module-level `Path` the sweep resolves is `eval-out/` or sits under a
    numeric `eval/<id>/` run dir — the baselines rail's shape, copied.

    Pinned to those two classes and NOT to all of `eval/`, because `eval/` holds
    `baselines/` (held, `af3859c6`), `tool-quality/` (store 17) and `measurements/` (store
    18): an assertion that swept the whole parent would collide with three settled rulings
    and read as a bug in the rail the first time one of them moved. The negative controls are
    in the decoy: the stand-in module carries a tool-quality path and a baselines path that
    must NOT be named, and the two that must be named are the corpus and a side index.
    """
    mod = _load(monkeypatch, lloyd_data=tmp_path / "data")
    out_dir = mod.DATA_ROOT / "eval-out"

    resolved = {name for name, value in vars(mod).items()
                if isinstance(value, Path) and not name.startswith("__")}
    assert {"SESSIONS_DIR", "TASKS_DIR", "TOOL_QUALITY_DIR", "WORKERS_DB"} <= resolved, (
        f"the enumeration found only {sorted(resolved)}: too few to be the sweep's stores, "
        "so a green below would be an empty scan rather than an absence")
    assert _eval_evidence_paths(mod, mod.DATA_ROOT) == [], (
        "a path the sweep resolves now points at the eval evidence this script counts and "
        f"must never reach: {_eval_evidence_paths(mod, mod.DATA_ROOT)}")
    # `eval/tool-quality/` is a store the sweep DOES resolve, under `eval/` — so a rail that
    # swept the whole parent would name it, and this is the line that says which rail this is.
    assert (mod.TOOL_QUALITY_DIR.parent.name == "eval"
            and not _eval_evidence_paths(mod, mod.DATA_ROOT)), mod.TOOL_QUALITY_DIR

    decoy = types.SimpleNamespace(
        EVAL_OUT_DIR=out_dir / "observation-compression-corpus.yaml",
        TRIAL_DB=mod.DATA_ROOT / "eval" / "3076" / "idx" / "arm.sqlite",
        TOOL_QUALITY_DIR=mod.DATA_ROOT / "eval" / "tool-quality",
        EVAL_BASELINES_DIR=mod.DATA_ROOT / "eval" / "baselines" / "nightly.json",
        CANARY=mod.DATA_ROOT / "eval" / "measurements" / "injection-canary" / "rows.jsonl",
        SESSIONS_DIR=mod.DATA_ROOT / "sessions")
    named = _eval_evidence_paths(decoy, mod.DATA_ROOT)
    assert len(named) == 2 and named[0].startswith("EVAL_OUT_DIR"), (
        f"the rail does not see the two paths it exists to refuse: {named}")
    assert any(n.startswith("TRIAL_DB") for n in named), named


def test_the_eval_evidence_paragraph_sits_beside_the_baselines_hold(rs):
    """Clause 2's prose half, and clause 6: the ruling is recorded beside the other eval
    hold, dated, with its readers, its measured size, and why it costs no store line.

    Position is the point. `_exclusion_paragraph` takes the FIRST "Deliberately NOT a store"
    match and belongs to the trajectory corpus, so a paragraph filed ABOVE it would be
    graded by a finder reading a different ruling — and the ordering the eval note depends on
    (adjacency to the baselines paragraph, which is what tells a widening pass that `eval/`
    is not covered just because it is named twice) would be gone. The #4206 correction rides
    here because #4206 is CLOSED and its headline is prose on a done item: the one place a
    round can put it is the paragraph that quotes it.
    """
    doc = rs.__doc__ or ""
    flat = " ".join(_eval_evidence_paragraph(doc).split())

    assert doc.index(_EVAL_EVIDENCE_HEADING) > doc.index("Deliberately NOT a store"), (
        "the eval evidence paragraph is above the trajectory exclusion")
    assert doc.index(_HOLD_HEADING) < doc.index(_EVAL_EVIDENCE_HEADING), (
        "the paragraph is not beside the eval/baselines hold it belongs to")

    assert "REPORT ONLY" in flat, flat[:200]
    for reader in _EVAL_EVIDENCE_READERS:
        assert reader in flat, f"the paragraph does not name its reader: {reader}"
    assert "test_the_3076_side_index_ab_artifacts_record_what_the_note_claims" in flat, (
        "the paragraph cites the guard file without naming the node that opens the trial "
        "bytes, which is the citation that survives a line-number drift")
    assert "observation-compression-corpus.yaml" in flat, flat[:200]
    assert "1,245,716,690" in flat, "the corpus size the note publishes is not stated"
    assert "2026-11-30" in flat, "the paragraph's measurement is undated"
    assert "2efe09c8" in flat, "the paragraph does not record that no commit ever bounded it"
    assert "3,480,159,138" in flat and "inventory" in flat.lower(), (
        "#4206's headline is quoted without the rssc video that falsifies it as a "
        "largest-store claim")
    assert "34" in flat or "store line" in flat.lower(), (
        "the paragraph does not say why the census rides another line")
    assert "never" in flat.lower() and ("delete" in flat.lower() or "deletes" in flat.lower()), (
        "the paragraph does not refuse a delete for this class")


def test_the_eval_evidence_rail_finder_sees_a_planted_path_and_ignores_a_named_sibling(
        tmp_path):
    """The rail's own instrument, checked before its green means anything.

    `_paths_landing_on` needed a decoy module to prove it could see a baselines constant at
    all; this node does the same job for `_eval_evidence_paths` on the two failure modes a
    numeric-name rule can have: a run-dir path spelled one segment at a time rather than by a
    join, and a non-numeric `eval/` child whose NAME starts with digits (`1456-seeding` is a
    real directory on this box) and must never be named however it is spelled.
    """
    root = tmp_path / "data"

    spelled = types.SimpleNamespace(
        A=Path(str(root / "eval-out" / "corpus.yaml")),
        B=root.joinpath("eval").joinpath("3076").joinpath("idx"),
        C=root / "eval" / "1456-seeding" / "seed.json",
        D=root / "eval" / "raw" / "0001.json")
    named = _eval_evidence_paths(spelled, root)
    assert named == ["A", "B"], (
        f"a non-numeric eval child was named, or a joined-path run dir was missed, so the "
        f"rail either claims three settled rulings' directories or refuses none: {named}")


# ── #1837: the branch line names the settled decision, not an open item ──────
#
# The ruling on unreachable `automod/*` tips is made — never deleted, they are the sole
# record of a refused or aborted round — and 90 days is a reporting threshold, not a
# deletion horizon. A weekly report that still advertises the question is the
# alarm-that-survives-its-retraction class: the retraction is filed on one surface and
# the ask keeps printing on the one a human reads. Task #79 shows this line to the
# operator who approves `--apply`, so the line itself has to carry the answer and the
# two measurements that would reopen it.


def _hold_comment_block(src: str) -> str:
    """The `#:` block that defines `BRANCH_UNREACHABLE_HOLD_DAYS`, and nothing else.

    Sliced by walking back from the assignment over its own comment lines, so what is
    graded is the definition site. A whole-file grep would stay green with the decision
    moved into a README; the hold has to be documented where someone widening the age
    is already looking.
    """
    lines = src.splitlines()
    at = next((i for i, ln in enumerate(lines)
               if ln.startswith("BRANCH_UNREACHABLE_HOLD_DAYS =")), -1)
    assert at > 0, "the script no longer defines BRANCH_UNREACHABLE_HOLD_DAYS at module level"
    start = at
    while start > 0 and lines[start - 1].startswith("#:"):
        start -= 1
    assert start < at, (
        "BRANCH_UNREACHABLE_HOLD_DAYS has no `#:` block beside it, so the hold is defined "
        "with nothing on the same screen saying what the age means")
    return "\n".join(lines[start:at])


def _store_paragraph(doc: str, heading: str) -> str:
    """One numbered store paragraph of the module docstring, cut on its own heading.

    Same shape as `_exclusion_paragraph`: the slice ends at the paragraph's blank-line
    terminator, so a sentence relocated into the Usage block below would change this
    finder's output instead of leaving it reassuringly unchanged.
    """
    start = doc.find(heading)
    assert start >= 0, f"the sweep's docstring no longer carries the `{heading}` store entry"
    rest = doc[start:]
    end = rest.find("\n\n")
    assert end > 0, f"the `{heading}` paragraph runs to the end of the docstring"
    return rest[:end]


def _seed_two_held_tips(rs, automod):
    """One unreachable tip held inside the 90-day threshold, one past it."""
    _branch(automod, "SM_INSIDE", landed=False)
    _branch(automod, "SM_PAST", landed=False)
    _settle(rs, "SM_INSIDE", 40)
    _settle(rs, "SM_PAST", 120)


def test_the_reworded_line_keeps_the_held_total_and_the_threshold_count_apart(
        rs, automod):
    """Clause 2: with one unreachable tip inside the 90-day threshold and one past it, the
    rendered line reports both as their own numbers — the series the settled decision names
    as the thing to watch survives the reword.

    Rendered from the rung's own counts rather than a hand-built dict: a fixture that
    assembled `{"held_unreachable": 2, "due_ruling": 1}` itself would still pass if the
    rung folded the two together on the way out, which is the failure being prevented.
    """
    _seed_two_held_tips(rs, automod)
    counts = rs.sweep_automod_branches(apply=False, now=time.time(), repo=automod)
    line = rs._branch_line(counts)

    assert counts["held_unreachable"] == 2 and counts["due_ruling"] == 1, counts
    assert "2 unreachable held" in line, line
    assert "1 past 90d" in line, line
    assert counts["deleted"] == 0, "holding past the threshold turned into a delete"


def test_the_reopen_bound_sits_beside_the_hold_and_on_the_line_that_reports_it(rs,
                                                                               automod):
    """Clause 3: both places the never-delete hold is DEFINED carry the decision beside
    both reopen bounds, and the printed line prints the same two numbers the constants
    hold — so the prose, the code and the weekly report cannot drift apart.

    The bounds live in code as well as prose on purpose: the ruling reached this board
    through a writer that cuts a field at 500 characters, and its own text arrived here
    truncated mid-sentence, so a bound that exists only in a paragraph is a bound that
    can silently lose its second half.
    """
    src = _SCRIPT.read_text(encoding="utf-8")
    block = " ".join(_hold_comment_block(src).split())
    para = " ".join(_store_paragraph(rs.__doc__ or "", "12. refs/heads/automod/").split())

    for text, where in ((block, "the `BRANCH_UNREACHABLE_HOLD_DAYS` block"),
                        (para, "the docstring's branch store entry")):
        assert "never deleted" in text.lower(), (
            f"{where} no longer states the decision it is supposed to qualify: {text}")
        assert str(rs.BRANCH_UNREACHABLE_REOPEN_TIPS) in text, (
            f"{where} does not name the {rs.BRANCH_UNREACHABLE_REOPEN_TIPS}-tip bound")
        assert f"{rs.BRANCH_UNREACHABLE_REOPEN_GIT_MB} MB" in text, (
            f"{where} does not name the {rs.BRANCH_UNREACHABLE_REOPEN_GIT_MB} MB bound")

    _seed_two_held_tips(rs, automod)
    rendered = rs._branch_line(
        rs.sweep_automod_branches(apply=False, now=time.time(), repo=automod))
    assert f"{rs.BRANCH_UNREACHABLE_REOPEN_TIPS}" in rendered, rendered
    assert f"{rs.BRANCH_UNREACHABLE_REOPEN_GIT_MB} MB" in rendered, rendered
    assert "never deleted" in rendered, rendered


def test_no_prose_asks_the_question_the_hold_already_answers(rs):
    """Clause 4: the pending-ruling phrasing is gone from the script's prose, from the two
    rung docstrings, and from this suite's own assertion messages.

    Three shapes are searched for, not one, because the retraction can be re-worded back
    into any of them: a sentence that calls the hold owed a decision, owed the decision a
    named item defers, or due for that decision. Matching only one would wave the others
    through. Each pattern is assembled from fragments — this file scans itself, so a
    literal written out whole is one of the hits the scan forbids, and the node would
    fail by naming the bug it exists to catch.

    `held_unreachable` has to be PRESENT in every text scanned: a 0-hit result over a
    file that had stopped mentioning the hold at all is an empty scan, not a reword.
    """
    pending = [re.compile("owed (?:a |the )?ruling"),
               re.compile("1644" + " owes"),
               re.compile("due for" + " the ruling")]
    texts = [("the sweep script", _SCRIPT.read_text(encoding="utf-8")),
             ("this suite", Path(__file__).resolve().read_text(encoding="utf-8"))]
    for where, text in texts:
        for pattern in pending:
            hit = pattern.search(text)
            assert hit is None, (
                f"{where} still describes the hold as awaiting a decision "
                f"({hit.group(0)!r} at offset {hit.start()}), which advertises a closed "
                "question as an open one on the surface a human reads")
        assert "held_unreachable" in text, (
            f"{where} no longer mentions `held_unreachable`, so the absence above proves "
            "nothing — the scan is empty, not clean")

    rung_docs = {"sweep_automod_branches": rs.sweep_automod_branches.__doc__ or "",
                 "_branch_line": rs._branch_line.__doc__ or ""}
    assert all(rung_docs.values()), "a docstring that decided the hold was deleted"
    for name, doc in rung_docs.items():
        for pattern in pending:
            assert pattern.search(doc) is None, (
                f"`{name}`'s docstring still asks the question the hold answers")
        assert "never deleted" in doc.lower(), (
            f"`{name}`'s docstring describes the hold without stating the decision over "
            "it, which is the figure-without-a-ruling shape #1837 is about")
    assert "held_unreachable" in rung_docs["sweep_automod_branches"], (
        "the rung docstring no longer names the count it is deciding, so its wording "
        "could be about anything")


def test_the_reworded_line_still_reports_only_what_the_rung_counted(rs, automod,
                                                                    monkeypatch,
                                                                    capsys):
    """The reword must not have quietly bought its own numbers: every figure the line
    prints comes from the rung over the seeded repo, including the two that describe an
    empty store.

    Seeded state has no unreachable tips at all, so the held and threshold figures print
    as `0` — the case where a formatter is most tempting to special-case away, and the
    reason the store's named outcomes are reported as their own numbers even at zero.
    """
    _say_this_tree_is_production(rs, monkeypatch, rs._TREE)
    _settle(rs, "SM_LANDED_ONLY", 31)
    _branch(automod, "SM_LANDED_ONLY", landed=True)
    monkeypatch.setattr("sys.argv", ["retention-sweep.py"])
    assert rs.main() == 0
    line = _store_line(capsys.readouterr().out, "automod/* branches")

    assert "1 deleted" in line, line
    assert "0 unreachable held" in line, line
    assert "0 past 90d" in line, line
    assert "automod/SM_LANDED_ONLY" in _branches(automod), (
        "the dry run whose line this node rewords went and deleted the branch it counted")


# ===========================================================================
# The promotion ledger's archive-out rung (#1975, clauses 1-4 and clause 6)
#
# The rung exists because the loop's own audit trail outgrew every bound: 32 MB,
# ~28,600 rows, +2 MB a day, decoded whole by `board_health()` on every dashboard
# cycle and pruned by nothing. Every node below drives the SHIPPED
# `sweep_promotions_ledger` over a fixture ledger and reads the result dict and the
# resulting bytes. The review of the previous round found the mechanism sound in code
# and pinned nowhere, and a mechanism nothing drives is a mechanism that can be edited
# into something else without a test noticing.
# ===========================================================================

#: Ages used by these nodes. 45 is past the 30-day window with room to spare; 80 puts a
#: row in a DIFFERENT month, which is the only way to tell a bucket named from a row's
#: age from one named from the wall clock; 5 is nowhere near it.
_OLD = 45.0
_OTHER_MONTH = 80.0
_YOUNG = 5.0

#: The witness ledger's path in the VAULT, repo-relative. It used to name a file on disk:
#: #1975 clause 6 put a rolling copy of the live promotions ledger there and every figure
#: below was measured on that copy. #2050 owed 5 retired the copy — each refresh cost
#: ~7.7 MB of permanent vault-git history (`4bc93177` 7,666,300 B zlib'd, the refresh
#: `59a07c63` 7,821,666 B, on a 110 MB `.git` with no LFS and no remote), and #2043's
#: 14-day window means the sweep rewrites the live ledger this one was cut from, so a
#: prefix-compare against it can never hold again. #2054 retired the copy and re-aimed
#: every reader here at history, which is the immutable dated extract: the bytes are read
#: with `git show 4bc93177:backlog/data/promotions.jsonl` and nothing here opens a
#: working-tree file any more. That is why no node below can skip "for want of the file":
#: there is no file to want, and a reader that needed one would go quiet exactly when the
#: witness is the only surviving record of these figures.
_WITNESS_REPO_PATH = "backlog/data/promotions.jsonl"

#: The commit whose copy of the ledger every figure here is a measurement OF. #1975 clause
#: 6 committed those bytes; the working-tree copy is gone, and this sha is how a reader
#: holding only the vault gets them back: `git show 4bc93177:backlog/data/promotions.jsonl`.
_WITNESS_COMMIT = "4bc93177"

#: #1903's displaced generation, and the second half of the pair #2054 clause 4 pins: a
#: replacement whose predecessor cannot be read back is data loss, so both generations have
#: to stay addressable from history, the older one at `0d96fdb0`.
_PRIOR_COMMIT = "0d96fdb0"
_PRIOR_ROWS = 26903
_PRIOR_BYTES = 10917874

#: What those bytes are: 28,678 lines, 33,113,707 bytes, 61 distinct `event` values, oldest
#: `created_at` 2026-09-06T17:27:02Z, measured with `wc -l` and `stat -c %s` on the copy at
#: vault commit `4bc93177` (`#1975 clause 6: put the ledger witness at the path the clause
#: names`) and re-derived from that same blob by `_witness_bytes` below. Equality, not a
#: range or a floor: the review of the last round refused both (`28,500 < rows <= 32,000`,
#: and `rows >= 28_476`), because a re-copy of a DIFFERENT ledger satisfies either, and
#: then the figure the item quotes and the figure the node printed are two numbers about
#: two files and nothing says so.
#:
#: Written WITHOUT digit separators on purpose: the last round's proving command was
#: `git grep -n 28678 tests/test_retention_sweep.py`, which `28_678` does not satisfy.
_WITNESS_ROWS = 28678
_WITNESS_BYTES = 33113707

#: The distinct `event` values in the witness, which is what
#: `test_a_fold_of_every_event_name_in_the_witness_stays_neutral` iterates. Quoted here
#: because clause 6 asks for the report to be DERIVED from the bytes: the count comes out of
#: the file below and this is the figure it has to keep matching.
_WITNESS_EVENT_NAMES = 61

#: The day of the witness's oldest `created_at` (`2026-09-06T17:27:02Z`), the figure every
#: "rows past the window = 0" claim on #1975 rested on, and the reason the fold's age clock
#: has to be the rows' own rather than the calendar.
_WITNESS_OLDEST_DAY = "2026-09-06"

#: What the same committed bytes say about the WINDOW, not merely about their size. #2043
#: shortened `LEDGER_ARCHIVE_AGE_DAYS` from 30 to 14, and every figure in this repo that
#: described a 30-day window went with it; these three are the replacements, and all three
#: come OUT of the witness rather than being typed beside it, which is what lets a reader
#: holding only the vault check the script's prose without this machine's `~/.local/state`.
#:
#:   _WITNESS_RATE_B_PER_DAY    bytes a day the witness's OWN last 7 days added, measured
#:                              from its newest row backwards: `13,944,009 // 7`
#:   _WITNESS_ARCHIVED_ROWS     rows `_archive_plan` moves at the shipped window, as of that
#:                              same newest row: 5,990 of 28,678
#:   _WITNESS_LIVE_AFTER_BYTES  bytes the live file holds after exactly that fold, and the
#:                              figure that has to land inside the +/-20% band around
#:                              `CALIBRATED_LEDGER_BYTES`. It is the whole argument for 14:
#:                              a 30-day window leaves this file where it is and grows, so
#:                              the fold has nothing to move and the drift node reddens
#:                              first (see `test_the_fold_moves_rows_past_the_window_into_their_own_month_bucket`)
#:
#: No digit separators, and asserted by equality, both for `_WITNESS_ROWS`'s reasons: a
#: floor is satisfied by a different ledger, and `git grep -n 26633023` has to hit.
_WITNESS_RATE_B_PER_DAY = 1992001
_WITNESS_ARCHIVED_ROWS = 5990
_WITNESS_LIVE_AFTER_BYTES = 26633023


def _fold_row(ts: float, *, event: str = "gate", **extra) -> bytes:
    """One raw ledger line as written bytes: `ts` plus `created_at` plus `event`.

    Returned as BYTES because the rung's promise is byte-exactness. A fixture that built
    a dict, let the rung re-serialise it, and compared dicts would pass on a rewrite that
    reordered keys or dropped a field — and after a move the archive is the only place
    that row will ever live. Both age fields are present because `_settle_times` answers
    from `ts` while the month bucket is named after `created_at`; a row carrying one and
    not the other exercises a fallback rather than the store.
    """
    row = {"ts": ts,
           "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
           "event": event}
    row.update(extra)
    return (json.dumps(row) + "\n").encode()


def _write_ledger(rs, rows: list[bytes]) -> list[bytes]:
    """Seed the fixture ledger with raw lines and hand the same list back."""
    rs.AUTOMOD_LEDGER.parent.mkdir(parents=True, exist_ok=True)
    rs.AUTOMOD_LEDGER.write_bytes(b"".join(rows))
    return rows


def _archives(rs) -> list[Path]:
    return sorted(rs.AUTOMOD_LEDGER.parent.glob(
        f"{rs.LEDGER_ARCHIVE_PREFIX}*.jsonl.gz"))


def _gzip_lines(path: Path) -> list[bytes]:
    with gzip.open(path, "rb") as fh:
        return list(fh.read().splitlines(keepends=True))


def _archived(rs) -> list[bytes]:
    return [ln for a in _archives(rs) for ln in _gzip_lines(a)]


def _live_lines(rs) -> list[bytes]:
    return list(rs.AUTOMOD_LEDGER.read_bytes().splitlines(keepends=True))


def _archive_bytes(rs) -> int:
    return sum(a.stat().st_size for a in _archives(rs))



def _neutral_health(ledger, backlog_dir=None):
    """A `board_health()` stand-in that answers the same thing over any input.

    Clause 4's own words: `health=` is injected so a node does not pay a real board walk —
    the shipped probe walks a board twice, ~1.4-1.6 s a call even over an EMPTY board, and
    there are eleven fold nodes here.

    What this is NOT any more: the reason the other nodes needed it. Every fold node used
    to refuse over the fixture and stay green on the refusal, because the shipped probe
    asked `board_health()` for its own `time.time()` on each call and the payloads
    therefore disagreed at `.decisions.window.since`/`.decisions.window.until` — the two
    window stamps `board_decisions.py:339` writes from `now` — even over BYTE-IDENTICAL
    bytes. That was a defect in the proof, not a property of a fixture, and it is fixed:
    the rung now passes its one `now` into both calls. Two nodes drive the shipped path
    with `health=None` and no injected probe —
    `test_the_shipped_probe_writes_a_fold_the_board_cannot_see` and
    `test_the_shipped_probe_refuses_a_fold_that_loses_a_triaged_item` — and they are what
    says the proof is neither inert in both directions.
    """
    return {"triaged": 1, "statuses": {"up_next": 1}}

def test_the_fold_moves_rows_past_the_window_into_their_own_month_bucket(rs, capsys):
    """Clause 1: what leaves, which bucket it lands in, and that its bytes survive.

    Four rows, chosen so every keep-or-move reason is exercised by one run.
    `SM_MOVED_BOTH` has two rows past the window in DIFFERENT months (45d and 80d): two
    buckets is what makes the month observable, because with a single month a name taken
    from the wall clock passes too. `SM_ONE_KEPT` has one old row, so the newest-of-round
    rule must hold it back. `SM_STAYS` is inside the window. The archived lines are then
    compared to the originals byte-for-byte and the live file to the survivors in order,
    because "recoverable" and "not duplicated" are separate claims one write must satisfy
    together.
    """
    now = time.time()
    rows = _write_ledger(rs, [
        _fold_row(now - _OLD * 86400, event="gate", round_id="SM_MOVED_BOTH",
                  rung="tests"),
        _fold_row(now - _OTHER_MONTH * 86400, event="review", round_id="SM_MOVED_BOTH",
                  findings="x" * 4000),
        _fold_row(now - _OLD * 86400, event="settled", round_id="SM_ONE_KEPT"),
        _fold_row(now - _YOUNG * 86400, event="gate", round_id="SM_STAYS"),
        # The two moved rows share a round, so that round needs a NEWER row inside the
        # window: the newest-of-round rule keeps one row per round, and with only two
        # rows for `SM_MOVED_BOTH` the 45-day one is its round's newest and stays live.
        _fold_row(now - _YOUNG * 86400, event="promoted", round_id="SM_MOVED_BOTH"),
    ])
    assert time.strftime("%Y%m", time.gmtime(now - _OLD * 86400)) != \
        time.strftime("%Y%m", time.gmtime(now - _OTHER_MONTH * 86400)), (
        "this fixture only proves month bucketing when the two ages fall in different "
        "UTC months; run in the first days of a month and they can coincide")

    out = rs.sweep_promotions_ledger(True, now, health=_neutral_health)
    capsys.readouterr()

    assert out["moved"] == 2, out
    assert out["kept_newest"] == 1, out
    assert out["after"] == out["before"] - len(rows[0]) - len(rows[1]), out

    buckets = [a.name for a in _archives(rs)]
    assert len(buckets) == 2, (
        f"two rows from two different months must land in two buckets; got {buckets}")
    for a in _archives(rs):
        month = a.name[len(rs.LEDGER_ARCHIVE_PREFIX):-len(".jsonl.gz")]
        assert month.isdigit() and len(month) == 6, (
            f"archive named {a.name}: the bucket must be a row's own 6-digit YYYYMM, and "
            f"a name that is not one is the `promotions-archive-None.jsonl.gz` defect")

    assert _archived(rs) == [rows[1], rows[0]], (
        "the archived lines must be the originals byte-for-byte, oldest month first")
    assert _live_lines(rs) == [rows[2], rows[3], rows[4]], (
        "the live file must hold exactly the survivors in order; a survivor rewritten on "
        "the way through is a second copy of the file's meaning")
    line = rs._ledger_line(out)
    assert line.startswith("  promotions ledger: 2 archived ("), line
    assert f"{out['before']} -> {out['after']} bytes live)" in line, line


def test_a_dry_run_counts_the_same_rows_and_changes_neither_file(rs):
    """The preview an operator approves against, pinned to the run it previews.

    `0` is not the only number a dry run reports. The failure here is mode-dependent in
    two directions: an `apply`-only line is invisible to the dry run task #79 shows, and a
    dry run whose COUNTS differ from the apply's has the operator approve a different run
    than the one that happens. So both the counts and the untouched bytes are asserted:
    same `moved`/`bytes`/`kept_newest` from the two modes, and a dry run that leaves the
    live file and the archive glob exactly as it found them. A preview that gzips is not
    a preview.
    """
    now = time.time()
    _write_ledger(rs, [
        _fold_row(now - 41 * 86400, event="gate", round_id="SM_D"),
        _fold_row(now - 40 * 86400, event="settled", round_id="SM_D"),
        _fold_row(now - 39 * 86400, event="gate", round_id="SM_E"),
        _fold_row(now - _YOUNG * 86400, event="gate", round_id="SM_F"),
    ])
    live_before = rs.AUTOMOD_LEDGER.read_bytes()

    preview = rs.sweep_promotions_ledger(False, now, health=_neutral_health)
    assert rs.AUTOMOD_LEDGER.read_bytes() == live_before, "dry run rewrote the ledger"
    assert not _archives(rs), f"dry run wrote archives: {_archives(rs)}"
    assert preview["moved"] == 1, preview
    assert preview["kept_newest"] == 2, preview

    applied = rs.sweep_promotions_ledger(True, now, health=_neutral_health)
    for key in ("moved", "bytes", "kept_newest"):
        assert applied[key] == preview[key], (
            f"dry run and apply disagree on {key}: {preview[key]} vs {applied[key]}")


def test_a_second_run_over_the_same_ledger_moves_nothing_and_touches_nothing(rs):
    """Clause 1's idempotence, measured as unchanged bytes and an unchanged archive.

    `moved == 0` is the cheap half. The half that catches a real bug is that the live byte
    count is the same number on both sides of the run's own arrow, that the file's bytes
    are untouched at all (a rewrite with nothing to move is a rewrite with no reason), and
    that no archive grew a second copy of last week's rows.
    """
    now = time.time()
    _write_ledger(rs, [
        _fold_row(now - 45 * 86400, round_id="SM_R", event="gate"),
        _fold_row(now - 44 * 86400, round_id="SM_R", event="settled"),
        _fold_row(now - 43 * 86400, round_id="SM_S", event="gate"),
    ])
    first = rs.sweep_promotions_ledger(True, now, health=_neutral_health)
    assert first["moved"] == 1 and first["kept_newest"] == 2, first

    size_after = rs.AUTOMOD_LEDGER.stat().st_size
    live_after = rs.AUTOMOD_LEDGER.read_bytes()
    archive_after = _archive_bytes(rs)
    archived_after = _archived(rs)

    second = rs.sweep_promotions_ledger(True, now, health=_neutral_health)
    assert second["moved"] == 0 and second["archived"] == 0, second
    assert second["before"] == second["after"] == size_after, second
    assert rs.AUTOMOD_LEDGER.read_bytes() == live_after, second
    assert _archive_bytes(rs) == archive_after, (
        "an idempotent run appended to the archive anyway")
    assert _archived(rs) == archived_after, "an idempotent run duplicated archived rows"
    assert "0 archived" in rs._ledger_line(second), rs._ledger_line(second)


def test_an_already_archived_row_is_not_written_to_the_gzip_twice(rs, tmp_path):
    """The archive-side dedupe, driven through the shipped append helper.

    The gzip is written before the live file is renamed, so a run that dies in between
    leaves rows in both places and the next run must not write a second copy. The helper
    compares WHOLE lines, not hashes and not field subsets — which is the difference
    between "the same row" and "a row with the same id": two `gate` events for one round
    are ordinary, and collapsing them would quietly lose a run's verdicts.
    """
    line = _fold_row(time.time() - 45 * 86400, event="gate", round_id="SM_DUP")
    target = tmp_path / f"{rs.LEDGER_ARCHIVE_PREFIX}202608.jsonl.gz"

    assert rs._archive_append(target, [line]) == 1, "first append must write"
    assert rs._archive_append(target, [line]) == 0, "the same line must not go twice"
    assert _gzip_lines(target) == [line], _gzip_lines(target)

    near = json.loads(line)
    near["ts"] = near["ts"] + 0.5
    second = (json.dumps(near) + "\n").encode()
    assert rs._archive_append(target, [second]) == 1, (
        "a row differing by half a second of `ts` is a different event, not a duplicate "
        "of the first: the comparison is the whole line")
    assert len(_gzip_lines(target)) == 2
def test_a_row_appended_under_the_rewrite_is_grafted_back_before_the_rename(rs):
    """Clause 2: a concurrent `state.append_event` row survives the rename.

    `on_attempt` is the seam the previous round left for exactly this proof and never
    used: production passes nothing, and this passes a hook that appends a line the way
    `append_event` does — after the snapshot was read, before the rename. The rung holds
    its read position fixed at the snapshot's end for every attempt, so the appended tail
    is grafted rather than stepped over. Getting that wrong by one seek loses the row with
    no error anywhere, which is the worst failure a store with an audit duty can have.
    """
    now = time.time()
    keeper = _fold_row(now - 2 * 86400, round_id="SM_LIVE", event="promoted")
    old = _fold_row(now - 45 * 86400, round_id="SM_LIVE", event="gate")
    _write_ledger(rs, [old, keeper])
    appended = _fold_row(now, round_id="SM_LIVE", event="promoted", commit="a" * 40)

    def graft(attempt: int) -> None:
        # Once, on the first attempt — the shape of one real `append_event` racing the
        # rewrite. It lands AFTER the rung's read and BEFORE its size re-check, so the
        # first attempt is refused by design and the graft happens on the retry, which
        # re-reads the whole tail since the fixed snapshot position. A hook that
        # appended on every attempt could never settle, which is the other node's job.
        if attempt == 0:
            with rs.AUTOMOD_LEDGER.open("ab") as fh:
                fh.write(appended)

    out = rs.sweep_promotions_ledger(True, now, on_attempt=graft,
                                   health=_neutral_health)

    assert out["refused"] is None, out
    assert out["moved"] == 1, out
    assert _live_lines(rs) == [keeper, appended], (
        "the file after the rename must be the kept bytes plus every byte appended since "
        f"the snapshot, verbatim and in that order; got {_live_lines(rs)}")
    assert _archived(rs) == [old], "the moved row still has to be archived"
    assert not list(rs.AUTOMOD_LEDGER.parent.glob(
        f".{rs.AUTOMOD_LEDGER.name}.archiving")), "the temp file outlived the rename"


def test_a_ledger_that_never_settles_refuses_and_leaves_the_live_file_alone(rs):
    """Clause 2's other edge: a file that keeps growing is not renamed onto.

    The hook appends on every attempt, so the size re-check before `os.replace` can never
    be satisfied and the rung runs out of retries. What is asserted beyond the refusal is
    its shape: the live file keeps every byte it had — including the ones the hook added,
    because "untouched" means THIS run changed nothing, not that nothing else was writing
    — the reported byte pair stays at the snapshot rather than inventing an after count,
    and no temp file is left in the state dir for the next run to reason about.
    """
    now = time.time()
    keeper = _fold_row(now - 1 * 86400, round_id="SM_R", event="promoted")
    _write_ledger(rs, [_fold_row(now - 45 * 86400, round_id="SM_R", event="gate"),
                       keeper])
    seen = rs.AUTOMOD_LEDGER.read_bytes()

    def always_grows(attempt: int) -> None:
        with rs.AUTOMOD_LEDGER.open("ab") as fh:
            fh.write(_fold_row(now + attempt, round_id="SM_R", event="gate"))

    out = rs.sweep_promotions_ledger(True, now, on_attempt=always_grows,
                                   health=_neutral_health)

    assert out["refused"] and "growing" in out["refused"], out
    assert out["moved"] == 0 and out["archived"] == 0, out
    assert out["after"] == out["before"], (
        "a refusal repeats the before count rather than invent an after one")
    after = rs.AUTOMOD_LEDGER.read_bytes()
    assert after.startswith(seen), (
        "the live file lost bytes it had before the run: a refusal's whole promise is "
        "that the rung changed nothing")
    assert not list(rs.AUTOMOD_LEDGER.parent.glob(
        f".{rs.AUTOMOD_LEDGER.name}.archiving")), out["refused"]
    line = rs._ledger_line(out)
    assert line.startswith("  promotions ledger: REFUSED (") \
        and "live file untouched" in line and str(out["before"]) in line, line


def test_archiving_changes_no_settle_time_and_no_deletion_rung_decision(rs, automod,
                                                                        capsys):
    """Clause 3: both deletion rungs decide identically before and after a fold.

    Both rungs date a round from `_settle_times`, which is a max over the ledger, and both
    REFUSE to touch a round with no row at all — so the invariant is two-sided: every
    round with a live directory or a branch keeps its newest row AND keeps having at least
    one row. Asserting only the first lets a fold move a lone old row and turn the round
    into `no ledger row`, which the rungs answer by not deleting: residue nothing bounds,
    reported as a clean run.

    Both rungs are then run as dry runs before and after and their WHOLE dicts compared.
    An equal `reclaimed` with a different `untracked` is the failure mode, and only the
    full dict sees it.
    """
    now = time.time()
    repo = automod
    plan = {
        "SM_OLD_TWO": [(_OLD, "gate"), (40.0, "settled")],
        "SM_OLD_ONE": [(_OLD, "round_aborted")],
        "SM_OLD_MANY": [(70.0, "gate"), (65.0, "gate"), (44.0, "round_aborted")],
    }
    rows = [_fold_row(now - days * 86400, event=event, round_id=rid)
            for rid, group in plan.items() for days, event in group]
    rows.append(_fold_row(now - 2 * 86400, event="gate", round_id="SM_YOUNG"))
    _write_ledger(rs, rows)

    for rid in plan:
        _workdir(rs, rid)
        _branch(repo, rid, landed=(rid != "SM_OLD_MANY"))

    # Both rungs are aimed at the fixture's paths, not at the defaults the `rs`
    # fixture leaves in place: `sweep_automod_branches` falls back to `_TREE`, the
    # checkout the script was loaded from, whose 233 live `automod/*` refs would be
    # counted as `untracked` and drown the one number this node reads.
    settle_before = rs._settle_times(rs.AUTOMOD_LEDGER)
    dirs_before = rs.sweep_automod_worktrees(False, now, repo=repo)
    branches_before = rs.sweep_automod_branches(False, now, repo=repo)
    capsys.readouterr()

    assert len(settle_before) == len(plan) + 1, settle_before
    assert dirs_before["untracked"] == 0, (
        "the fixture's rounds must all have ledger rows, or the `no ledger row` arm is "
        f"what this node is measuring: {dirs_before}")
    assert branches_before["untracked"] == 0, branches_before
    # The equality below is only worth having if the rungs were about to ACT. A
    # before/after comparison over a fixture nothing would have deleted is green
    # whether or not the fold preserved anything, so this demands a live decision to
    # preserve: rounds old enough and landed enough to delete, and directories old
    # enough to reclaim. A dry run only counts them, so the same state is still on
    # disk for the after measurement.
    assert branches_before["deleted"] >= 1, (
        f"the fixture seeded no branch the 30-day arm would delete, so the before/after "
        f"equality below proves nothing: {branches_before}")
    assert dirs_before["reclaimed"] >= 1, (
        f"the fixture seeded no directory the 7-day arm would reclaim: {dirs_before}")

    out = rs.sweep_promotions_ledger(True, now, health=_neutral_health)
    # 3 move and 3 stay, counted off the plan: `SM_OLD_TWO` loses its 45d row and keeps
    # the 40d one, `SM_OLD_MANY` loses 70d and 65d and keeps 44d, and `SM_OLD_ONE`'s
    # single past-window row IS its newest, so it stays. Those three kept rows are the
    # whole reason the equality below can hold, and they are one per round — the narrow
    # exception, not a broad one.
    assert out["moved"] == 3, out
    assert out["kept_newest"] == len(plan) == 3, out

    settle_after = rs._settle_times(rs.AUTOMOD_LEDGER)
    assert settle_after == settle_before, (
        f"a fold moved a round's dating row: {settle_before} -> {settle_after}")

    dirs_after = rs.sweep_automod_worktrees(False, now, repo=repo)
    branches_after = rs.sweep_automod_branches(False, now, repo=repo)
    capsys.readouterr()
    assert dirs_after == dirs_before, f"{dirs_before} -> {dirs_after}"
    assert branches_after == branches_before, f"{branches_before} -> {branches_after}"
    assert _branches(repo) == {f"automod/{r}" for r in plan}, (
        "a dry run deleted a branch it was only asked to count")


def test_the_newest_row_is_kept_for_a_round_whose_rows_are_all_old(rs):
    """The rule that keeps clause 3 true, pinned on its own for one round.

    Kept is not free: the point of the store is to shrink it, so the exception has to be
    as narrow as "one row per round that still has something on disk to age". This pins
    WHICH row it is — the NEWEST, the one `_settle_times` answers with — because keeping an
    arbitrary old row would preserve "has a row" and destroy the settle time, and a round
    aged on the wrong day is a round whose directory is reclaimed early: work deleted.
    """
    now = time.time()
    rows = _write_ledger(rs, [
        _fold_row(now - 60 * 86400, event="gate", round_id="SM_K"),
        _fold_row(now - 50 * 86400, event="review", round_id="SM_K"),
        _fold_row(now - 40 * 86400, event="round_aborted", round_id="SM_K"),
    ])

    out = rs.sweep_promotions_ledger(True, now, health=_neutral_health)
    assert out["moved"] == 2 and out["kept_newest"] == 1, out
    assert _live_lines(rs) == [rows[2]], (
        "the survivor must be the round's NEWEST row, which is the one `_settle_times` "
        f"returns; the live file holds {_live_lines(rs)}")
    assert rs._settle_times(rs.AUTOMOD_LEDGER)["SM_K"] == pytest.approx(
        now - 40 * 86400, abs=1.0)
    assert _archived(rs) == [rows[0], rows[1]], _archived(rs)


def test_a_fold_that_moves_a_board_health_number_refuses_untouched(rs):
    """Clause 4: the proof runs first, and a non-empty diff means no write at all.

    The injected probe stands in for a fold that changed one `board_health()` key: same
    rows, different answer. The assertions after the refusal are the substance — no
    archive written (the proof is checked BEFORE the gzip, so a refusal cannot leave rows
    in two places at once), the live bytes unchanged, the byte pair repeated rather than
    invented, no temp file, and the two sides of the diff evaluated at DIFFERENT paths
    over DIFFERENT bytes. Two identical copies would give an empty diff for the wrong
    reason and the node would be certifying a proof that never ran.
    """
    now = time.time()
    _write_ledger(rs, [
        _fold_row(now - 45 * 86400, round_id="SM_R", event="gate"),
        _fold_row(now - 44 * 86400, round_id="SM_R", event="settled"),
        _fold_row(now - 4 * 86400, round_id="SM_R", event="gate"),
    ])
    live_before = rs.AUTOMOD_LEDGER.read_bytes()
    asked = []

    def mutated(ledger, backlog_dir=None):
        asked.append((Path(ledger), Path(ledger).read_bytes()))
        return {"triaged": 7} if len(asked) == 1 else {"triaged": 8}

    out = rs.sweep_promotions_ledger(True, now, health=mutated)

    assert out["moved"] == 0 and out["refused"], out
    assert "board_health()" in out["refused"] and "triaged" in out["refused"], out
    assert rs.AUTOMOD_LEDGER.read_bytes() == live_before, (
        "the live file must be byte-identical on a refusal — that is the clause")
    assert out["after"] == out["before"], out
    assert not _archives(rs), "a refused run wrote an archive: rows in two places"
    assert not list(rs.AUTOMOD_LEDGER.parent.glob(
        f".{rs.AUTOMOD_LEDGER.name}.archiving")), out["refused"]
    assert len(asked) == 2, f"the diff needs both sides; the probe saw {len(asked)} calls"
    assert asked[0][1] != asked[1][1], (
        "both sides were fed the same bytes, so an empty diff would prove nothing about "
        "the fold; the before side is the live bytes and the after side the rewrite")
    assert asked[0][0] != rs.AUTOMOD_LEDGER, (
        "the proof must fold a COPY: reading the live file is not a copy")
    line = rs._ledger_line(out)
    assert line.startswith("  promotions ledger: REFUSED (") \
        and "live file untouched" in line and str(out["before"]) in line, line


def test_the_probe_refuses_loudly_when_board_health_cannot_be_used(rs, monkeypatch):
    """Clause 4's unavailable half: no usable probe means no write, in both shapes.

    `board_health()` can be unusable two ways and the rung answers differently, because an
    operator has to tell them apart from the report line alone: the module cannot be
    imported or the call cannot be made, which the shipped helper reports as `None`, and
    the call raised, which is a defect in the probe and names the exception type. Either
    way the rung must NOT proceed — a probe whose failure were treated as "no differences"
    would make the neutrality proof vacuously true on every tree that cannot import the
    loop, which is exactly where a rung that rewrites the loop's audit trail would most
    like to be certain.
    """
    now = time.time()
    _write_ledger(rs, [
        _fold_row(now - 45 * 86400, round_id="SM_R", event="gate"),
        _fold_row(now - 44 * 86400, round_id="SM_R", event="settled"),
        _fold_row(now - 4 * 86400, round_id="SM_R", event="gate"),
    ])
    live_before = rs.AUTOMOD_LEDGER.read_bytes()

    # `now=` is part of the shipped helper's signature (see `_board_health_payload`), so
    # the stand-ins take it too: a stub that could not receive the clock would fail the
    # call with `TypeError` and this node would be pinning the wrong refusal.
    monkeypatch.setattr(rs, "_board_health_payload",
                        lambda ledger, backlog_dir=None, now=None: None)
    missing = rs.sweep_promotions_ledger(True, now)
    assert missing["refused"] and "unavailable" in missing["refused"], missing
    assert missing["moved"] == 0 and missing["after"] == missing["before"], missing
    assert not _archives(rs), missing

    def explode(ledger, backlog_dir=None, now=None):
        raise ImportError("No module named 'scripts.automod.backlog'")

    monkeypatch.setattr(rs, "_board_health_payload", explode)
    raised = rs.sweep_promotions_ledger(True, now)
    assert raised["refused"] and "ImportError" in raised["refused"], raised
    assert "No module named" in raised["refused"], raised
    assert raised["moved"] == 0, raised
    assert rs.AUTOMOD_LEDGER.read_bytes() == live_before, (
        "both arms refuse with the live file untouched, the only promise that matters "
        "when the proof cannot be run")


#: An item id no real board can hold, so a fixture `draft` item cannot collide with one.
_NEUTRALITY_FIXTURE_ID = 9901975


def _open_draft(board: Path, item_id: int) -> None:
    """One open `draft` item on the board the proof reads.

    A `draft` with no triage row is the pool; the same draft WITH a terminal triage row is
    `draft.triaged` instead (`backlog.py:8341`), and that flip is the change owed clause 3
    says the fold can cause. So this is the fixture both directions are measured against.
    """
    (board / f"{item_id}-an-open-draft.md").write_text(
        "---\ntype: backlog\nsegment: backlog\nstatus: draft\npriority: low\n"
        "board: lloyd\nblocked: false\nassigned: false\n---\n\n# An open draft\n\n"
        "Body.\n", encoding="utf-8")


def test_the_shipped_probe_writes_a_fold_the_board_cannot_see(rs, tmp_path, capsys):
    """Clause 4's default path: with NO `health=`, a neutral fold writes.

    Every other fold node injects a probe, so none of them had ever run the shipped
    `_board_health_payload` — which is how a round shipped a proof that asked
    `board_health()` for its own `time.time()` on each of its two calls and therefore
    disagreed at `.decisions.window.since`/`.until` (`board_decisions.py:339` stamps both
    from `now`) over BYTE-IDENTICAL bytes. Measured on this tree: two calls over one
    423-byte fixture, 1.44 s and 0.87 s apart, diff exactly those two keys. The rung
    refused EVERY fold — in the suite, where a node could assert the refusal and stay green
    on a store that was never being bounded, and in production, where the store stays
    unbounded — and no test in the diff could see it (#1975 review attempt 2, upheld by a
    reader who reproduced it on the round's tree).

    This node and the one after it are the only two that leave `health=` out, and together
    they say the shipped proof is inert in neither direction. The rows here are `gate` and
    `review` events, which no `board_health()` reader joins to a board item, so the panel
    really is unchanged and nothing but a second clock could make the diff non-empty. The
    board is a temp dir holding one fixture item, not the live vault: the proof walks it
    twice, ~1.9 s for two calls over that, and 1,975 item files would be measuring the
    machine rather than the rung.
    """
    now = time.time()
    board = tmp_path / "board"
    board.mkdir()
    _open_draft(board, _NEUTRALITY_FIXTURE_ID)
    rows = _write_ledger(rs, [
        _fold_row(now - _OLD * 86400, round_id="SM_SHIPPED", rung="tests"),
        _fold_row(now - 44 * 86400, event="review", round_id="SM_SHIPPED"),
        _fold_row(now - _OLD * 86400, round_id="SM_SHIPPED_KEPT"),
        _fold_row(now - _YOUNG * 86400, round_id="SM_SHIPPED"),
    ])

    out = rs.sweep_promotions_ledger(True, now, backlog_dir=board)
    capsys.readouterr()

    assert out["refused"] is None, (
        f"the shipped proof refused a fold that changes no `board_health()` key — that is "
        f"the per-call-clock refusal returning ({out['refused']}). A fold that cannot "
        "write is a store that never gets bounded, whatever the other nodes say")
    assert out["moved"] == 2 and out["kept_newest"] == 1, out
    assert out["after"] < out["before"], out
    assert _live_lines(rs) == [rows[2], rows[3]], _live_lines(rs)
    assert sorted(_archived(rs)) == sorted([rows[0], rows[1]]), (
        "the two moved lines have to be in the gzip byte-for-byte")


def test_the_shipped_probe_writes_a_fold_that_only_moves_a_draft_arm(rs, tmp_path,
                                                                     capsys):
    """Clause 4 of #3650 as #3725 leaves it: the shipped probe WRITES this fold, and it now
    writes because the fold moves no `board_health()` key at all.

    The fixture is the one #3650 used: an open `draft` item whose ONLY `backlog_triage` row is
    past `LEDGER_ARCHIVE_AGE_DAYS`. #3650 shipped `LEDGER_NEUTRALITY_TOLERATED_KEYS` because
    `triaged_ids` read only the file it was handed, so archiving that row moved
    `draft.triaged` -> `draft.pool` and the proof refused — measured on that tree as diff
    `['.draft.pool', '.draft.triaged']`, before `{triaged: 1, pool: 0}`, after
    `{triaged: 0, pool: 1}`. #3725 then took the other half of #1975's open branch:
    `triaged_ids` answers over the live ledger PLUS the `promotions-archive-*.jsonl.gz`
    rotations beside it, and the proof asks the after-side copy beside a STAGED archive of the
    very rows the fold is about to file. On this fixture the pair therefore no longer moves —
    the row is filed, not destroyed. The tolerance set itself is unchanged (#3725 clause 3) and
    stays pinned by `test_the_draft_arm_tolerance_is_exactly_two_paths_and_says_why`; what this
    node owns is the shipped probe's decision on a real board walk.

    Driven with no `health=` because the clause is about the shipped probe deciding, not about
    the arithmetic the injected-pair nodes beside it pin. A DRY run, which is where the rung's
    report line is decided and where #3650's acceptance puts its assertion: the fold is
    reported as archived, no REFUSED on the line, and — because a dry run is a dry run — not
    one byte of the store moves.
    """
    now = time.time()
    board = tmp_path / "board"
    board.mkdir()
    _open_draft(board, _NEUTRALITY_FIXTURE_ID)
    _write_ledger(rs, [
        _fold_row(now - _OLD * 86400, event="backlog_triage",
                  item_id=_NEUTRALITY_FIXTURE_ID, verdict="confirmed"),
        _fold_row(now - _OLD * 86400, round_id="SM_SHIPPED_MUT"),
        _fold_row(now - _YOUNG * 86400, round_id="SM_SHIPPED_MUT"),
    ])
    live_before = rs.AUTOMOD_LEDGER.read_bytes()

    out = rs.sweep_promotions_ledger(False, now, backlog_dir=board)
    line = rs._ledger_line(out)
    capsys.readouterr()

    assert out["refused"] is None, (
        f"the shipped proof still refuses the two draft arm counts #3650 tolerates, which is "
        f"the refusal that holds the whole store unbounded: {out['refused']}")
    assert out["moved"] > 0, (
        f"a fold that moved nothing proves nothing about a flip it never reached: {out}")
    assert "REFUSED" not in line, line
    reported = re.match(r"^  promotions ledger: (\d+) archived \((\d+) -> (\d+) "
                        r"bytes live\)$", line)
    assert reported, (
        f"the store line is the one sentence the weekly report carries about this store, and "
        f"#3650's acceptance is written against its shape: {line}")
    assert int(reported.group(1)) == out["moved"] > 0, line
    # A dry run reports the fold without performing it, so the pair is one number twice —
    # the same shape `_ledger_line` uses for an empty window, and the reason the byte pair on
    # this line is never the evidence that a fold wrote.
    assert int(reported.group(2)) == int(reported.group(3)) == out["before"], line
    assert rs.AUTOMOD_LEDGER.read_bytes() == live_before, (
        "the dry run moved bytes it only reported on")
    assert not _archives(rs), "the dry run created an archive anyway"


#: #3725's fixture id: an open `up_next` item, so named because #3024 is the live instance.
_UP_NEXT_FIXTURE_ID = 9903024


def _open_up_next(board: Path, item_id: int) -> None:
    """One open `up_next` item on the board the proof reads — #3024's shape.

    The draft helper above exists because #3650 ruled that partition; this one is the arm
    that ruling never reached. `board_health` counts `up_next`'s `never_attempted` from
    `attempted`, and an item whose ONLY `backlog_implement` rows archive stops being on that
    set the moment the read narrows to one file — which is a PRIORITISATION input the board
    steward re-offers on, not a bucket of a partition moving. So the fold has to be
    invariant here rather than tolerated.
    """
    (board / f"{item_id}-an-open-up-next-item.md").write_text(
        "---\ntype: backlog\nsegment: backlog\nstatus: up_next\npriority: low\n"
        "board: lloyd\nblocked: false\nassigned: false\n---\n\n# An open up_next item\n\n"
        "Body.\n", encoding="utf-8")


def _up_next_attempt_rows(now: float) -> list[bytes]:
    """#3024's two rows verbatim in shape: both past the window, both `round_id: None`.

    The `round_id` is load-bearing. `_archive_plan` spares the newest row of each round
    (`retention-sweep.py:2392` skips a row whose `round_id` is not a non-empty string), so
    with a round id one of the two would be KEPT and the item would still look attempted —
    a fixture that cannot lose its attempt is a fixture that cannot test the guard.
    """
    return [
        _fold_row(now - _OLD * 86400, event="backlog_implement",
                  item_id=_UP_NEXT_FIXTURE_ID, round_id=None, phase="started"),
        _fold_row(now - _OLD * 86400 + 128, event="backlog_implement",
                  item_id=_UP_NEXT_FIXTURE_ID, round_id=None, phase="finished"),
    ]


def test_the_shipped_probe_writes_a_fold_whose_only_attempt_loser_is_up_next(rs, tmp_path,
                                                                            capsys):
    """Clause 2 of #3725: the live fold of 2026-11-03 must WRITE, dry run AND applied run.

    The state the sweep reached on this box: an open `up_next` item whose only two
    `backlog_implement` rows are past `LEDGER_ARCHIVE_AGE_DAYS`, nothing else marking it.
    The shipped probe (no `health=`) refused it — `REFUSED (board_health() changed at
    .up_next.never_attempted) — live file untouched, 31251370 bytes` on the dry run at
    06:20Z — because the after-side copy was asked over bytes whose attempt rows existed
    NOWHERE: the proof runs before step 4 writes the month gzip, so widening
    `attempted` to `ledger_rows_merged` alone cannot see rows that are still in the live
    file and about to leave it. With the rows staged beside the after copy the pair agrees
    and the fold is admissible again.

    Both modes are asserted because they are different code paths over the same proof: a
    dry run decides the report line an operator approves and returns after step 3, while
    the applied run goes on to land the gzip and rename the live file, and a fix that only
    satisfied the dry run would leave the store unbounded exactly as badly.
    """
    now = time.time()
    board = tmp_path / "board"
    board.mkdir()
    _open_up_next(board, _UP_NEXT_FIXTURE_ID)
    attempts = _up_next_attempt_rows(now)
    rows = _write_ledger(rs, [*attempts, _fold_row(now - _YOUNG * 86400,
                                                   round_id="SM_SHIPPED_UP")])
    live_before = rs.AUTOMOD_LEDGER.read_bytes()

    dry = rs.sweep_promotions_ledger(False, now, backlog_dir=board)
    dry_line = rs._ledger_line(dry)
    capsys.readouterr()

    assert dry["refused"] is None, (
        f"the shipped proof still refuses the fold that only un-marks an open up_next item's "
        f"attempt, which is the refusal holding this store unbounded: {dry['refused']}")
    assert dry["moved"] == 2, (
        f"the fold moved {dry['moved']} rows, not the two attempt rows, so the refusal below "
        f"would not have been about the arm this node is about: {dry}")
    assert "REFUSED" not in dry_line, dry_line
    assert rs.AUTOMOD_LEDGER.read_bytes() == live_before, "the dry run moved bytes it only " \
                                                          "reported on"
    assert not _archives(rs), "the dry run created an archive anyway"

    applied = rs.sweep_promotions_ledger(True, now, backlog_dir=board)

    assert applied["refused"] is None, (
        f"the APPLIED run refused where the dry run passed, so the store still never gets "
        f"bounded: {applied['refused']}")
    assert applied["moved"] == 2, applied
    assert _live_lines(rs) == [rows[2]], (
        "the live file after an applied fold must hold exactly the row the window kept")
    assert sorted(_archived(rs)) == sorted(attempts), (
        "the two attempt rows have to be in the gzip byte-for-byte: after the fold that "
        "archive is the only place `attempted` can still find this item")
    assert not [a for a in _archives(rs) if "-neutral" in a.name], (
        "a staged proof archive survived the applied run, and every later merged read would "
        "count rows the live file still holds")


def test_a_fold_that_loses_an_up_next_attempt_from_both_files_still_refuses_there(rs,
                                                                                 tmp_path,
                                                                                 monkeypatch):
    """Clause 3 of #3725: the guard keeps refusing, and it did not get a wider tolerance.

    Same fixture, but `_month_buckets` files NOTHING, so the moved rows land in neither the
    after-side copy nor any archive — the state of rows that were destroyed. The fold must
    still be refused, naming `.up_next.never_attempted` and nothing else, with the live
    bytes untouched and no archive written. This is the node that says clause 2's pass is
    earned by the staged archive and not by a guard that stopped looking.

    The tolerance set is asserted here too, because that is the other half of this clause
    and the failure mode is the easy one: adding `.up_next.never_attempted` to the set is
    one line, makes every node above pass, and leaves the FOLDED store — which from then on
    IS the live store — reporting an attempted item as never-attempted to the steward.
    """
    assert rs.LEDGER_NEUTRALITY_TOLERATED_KEYS == frozenset(
        {".draft.triaged", ".draft.pool"}), (
        "#3725 clause 3: the two draft arms #3650 ruled are the whole tolerance. Widening it "
        "to `.up_next.never_attempted` would silence the refusal by deleting the question")
    assert ".up_next.never_attempted" not in rs.LEDGER_NEUTRALITY_TOLERATED_KEYS

    monkeypatch.setattr(rs, "_month_buckets", lambda rows, archive_idx: {})
    now = time.time()
    board = tmp_path / "board"
    board.mkdir()
    _open_up_next(board, _UP_NEXT_FIXTURE_ID)
    _write_ledger(rs, [*_up_next_attempt_rows(now),
                       _fold_row(now - _YOUNG * 86400, round_id="SM_DROP_UP")])
    live_before = rs.AUTOMOD_LEDGER.read_bytes()

    out = rs.sweep_promotions_ledger(True, now, backlog_dir=board)

    assert out["refused"] == "board_health() changed at .up_next.never_attempted", (
        f"rows that reached NEITHER the live file nor an archive did not refuse at the arm "
        f"this item is about — the guard is no longer guarding it: {out['refused']}")
    assert out["moved"] == 0 and out["archived"] == 0, out
    assert rs.AUTOMOD_LEDGER.read_bytes() == live_before, "a refused fold wrote anyway"
    assert not _archives(rs), "a refused fold still landed the rows somewhere"


def _arm_pair(**after_over):
    """Two `board_health()` payloads: a `draft` partition plus two outside-arm figures.

    Shaped like the real payload in the way that matters here — `draft` is a partition of
    arms AND a `total`, and there are figures outside it — so a tolerance that quietly grew
    into the subtree, or shrank to one arm, cannot hide behind a fixture that only has one
    key to be wrong about. `after_over` replaces a top-level figure on the AFTER side.
    """
    before = {"draft": {"pool": 1, "triaged": 13, "quarantined": 0, "total": 14},
              "up_next": {"ready": 2}, "sweep": {"unswept": 3}}
    after = {k: (dict(v) if isinstance(v, dict) else v) for k, v in before.items()}
    for key, value in after_over.items():
        after[key] = value
    return before, after


def _pair_probe(rs, payloads):
    """A `health=` stand-in that hands out `payloads` in call order, and records the calls."""
    calls: list[str] = []

    def probe(ledger, backlog_dir=None):
        calls.append(Path(ledger).name)
        return payloads[min(len(calls) - 1, len(payloads) - 1)]

    return probe, calls


def test_a_fold_that_moves_only_the_two_draft_arms_is_not_refused(rs, tmp_path):
    """Clause 1 of #3650: those two arms alone, with `total` held, must not refuse.

    An injected pair, so this pins the guard's decision and nothing else: the shipped-probe
    node above owns the real flip. `total` stays 14 across the pair because that is the
    condition under which an arm move cannot be an item arriving or leaving — one item
    counted in a different bucket of a partition that did not change membership.
    """
    now = time.time()
    before, after = _arm_pair(draft={"pool": 2, "triaged": 12, "quarantined": 0,
                                     "total": 14})
    assert before["draft"]["total"] == after["draft"]["total"]
    probe, _calls = _pair_probe(rs, (before, after))
    _write_ledger(rs, [
        _fold_row(now - _OLD * 86400, round_id="SM_ARMS"),
        _fold_row(now - _YOUNG * 86400, round_id="SM_ARMS"),
    ])

    out = rs.sweep_promotions_ledger(False, now, health=probe)

    assert out["refused"] is None, (
        f"a fold whose only moved keys are {sorted(rs.LEDGER_NEUTRALITY_TOLERATED_KEYS)} was "
        f"refused: {out['refused']}. That pair is the #3650 ruling, and refusing it is what "
        "left promotions.jsonl unbounded")
    assert out["moved"] == 1, out


def test_any_other_moved_key_still_refuses_naming_that_path(rs, tmp_path):
    """Clause 2 of #3650: the tolerance is two paths, not a licence over the payload.

    Each case is driven with `apply=True`, because the promise a refusal makes is about the
    live file — `live file untouched, <before> bytes` — and only an attempted write shows
    whether that is true. The `.draft.total` case moves the two arms AS WELL, which is the
    case a subtree tolerance would wave through: an item really did leave the partition.
    """
    now = time.time()
    cases = {
        ".draft.total": _arm_pair(draft={"pool": 2, "triaged": 12, "quarantined": 0,
                                         "total": 13}),
        ".up_next.ready": _arm_pair(up_next={"ready": 3}),
        ".sweep.unswept": _arm_pair(sweep={"unswept": 4}),
    }
    for path, (before, after) in cases.items():
        _write_ledger(rs, [
            _fold_row(now - _OLD * 86400, round_id="SM_OTHER"),
            _fold_row(now - _YOUNG * 86400, round_id="SM_OTHER"),
        ])
        for stale in _archives(rs):
            stale.unlink()
        probe, _calls = _pair_probe(rs, (before, after))
        live_before = rs.AUTOMOD_LEDGER.read_bytes()

        out = rs.sweep_promotions_ledger(True, now, health=probe)
        line = rs._ledger_line(out)

        assert out["refused"], f"a fold that moved {path} wrote the live ledger: {out}"
        assert path in out["refused"], (
            f"the refusal has to name the dotted path it refused on, or a human reading the "
            f"weekly report cannot tell which figure the board lost: {out['refused']!r}")
        assert out["moved"] == 0 and out["after"] == out["before"], out
        assert rs.AUTOMOD_LEDGER.read_bytes() == live_before, (
            f"a refused {path} fold left bytes moved on the live ledger")
        assert not _archives(rs), f"a refused {path} fold created an archive anyway"
        assert path in line and "live file untouched" in line, line
        assert f"{out['before']} bytes" in line, (
            f"a refused fold that printed a byte count other than the size the store still "
            f"is reads as a fold that ran: {line}")


def test_the_draft_arm_tolerance_is_exactly_two_paths_and_says_why(rs):
    """Clause 3 of #3650: the tolerance's value, its shape, and its stated reason.

    Pinned by equality on a `frozenset` of two exact dotted paths, which is what makes this
    node worth having over the behavioural ones: widening the set to a subtree (`".draft"`,
    `"draft.*"`) or renaming a path both fail here, and either one turns the guard into a
    formality — a subtree tolerance excuses `.draft.total` and every other arm along with the
    two paths #3650 rules on, and a renamed path excuses nothing while looking configured.
    """
    keys = rs.LEDGER_NEUTRALITY_TOLERATED_KEYS

    assert keys == frozenset({".draft.triaged", ".draft.pool"}), (
        f"#3650 narrows the neutrality proof to those two dotted paths and nothing else; the "
        f"tolerance as shipped is {sorted(keys)}")
    assert isinstance(keys, frozenset), (
        "a mutable default is a tolerance someone edits in place at import")
    for leaf in keys:
        assert leaf.startswith(".") and leaf.count(".") == 2 and "*" not in leaf, (
            f"{leaf!r} is not an exact dotted leaf path; a prefix or wildcard here stops the "
            "guard refusing anything")

    doc = rs._neutrality_refusal.__doc__ or ""
    assert "board panel" in doc and "ANSWERS" in doc, (
        "the guard has to state what the proof exists to catch — a fold that changes what the "
        "board panel answers — or the next reader widens it blind")
    assert "triaged_ids" in doc and "only the file it is handed" in doc, (
        "and it has to state why these two arms may move: `triaged_ids` reads only the ledger "
        "file it is handed, so an aged-out triage row moves an arm while the board's contents "
        "are unchanged")


def test_the_neutrality_proof_has_exactly_one_clock(rs, tmp_path, monkeypatch):
    """Clause 4's mechanism, pinned so the fix cannot be quietly reverted.

    `_board_health_payload` takes `now` keyword-only with NO default, on purpose: the
    refusal this round had to fix came from a per-call clock, and a `now=None` default
    would leave that exact path open while looking like it was fixed. The behavioural half
    is that calling it without `now` raises `TypeError` — and the proof turns that into a
    refusal naming the type rather than a verdict about the store, which is what the third
    block below pins through the rung.
    """
    signature = inspect.signature(rs._board_health_payload)
    param = signature.parameters["now"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY, signature
    assert param.default is inspect.Parameter.empty, (
        "a default for `now` re-opens the per-call clock: each of the proof's two calls "
        "would take its own `time.time()` and disagree at `.decisions.window` over "
        "byte-identical bytes, which is the refusal that made every fold useless")

    with pytest.raises(TypeError):
        rs._board_health_payload(rs.AUTOMOD_LEDGER, None)

    monkeypatch.setattr(rs, "_board_health_payload",
                        lambda ledger, backlog_dir=None: {"triaged": 1})
    now = time.time()
    _write_ledger(rs, [
        _fold_row(now - _OLD * 86400, round_id="SM_CLOCK"),
        _fold_row(now - _YOUNG * 86400, round_id="SM_CLOCK"),
    ])
    live_before = rs.AUTOMOD_LEDGER.read_bytes()
    out = rs.sweep_promotions_ledger(True, now)
    assert "TypeError" in out["refused"], (
        f"a probe that cannot receive the run's clock has to be reported as the missing "
        f"argument it is, not as a green fold: {out}")
    assert out["moved"] == 0, out
    assert rs.AUTOMOD_LEDGER.read_bytes() == live_before, out


def test_a_fold_of_every_event_name_in_the_witness_stays_neutral(rs):
    """Clause 4's sweep: one synthetic row for every `event` value the witness has.

    Driven off the committed witness rather than a list of names typed here, because a
    typed list is the thing that goes stale: a new event type is a new shape of row, and
    the only way to know the fold is neutral for it is to fold one.

    `health=` is injected because the real `board_health()` costs seconds per call and this
    runs the fold once per name — dozens of full board walks to compare two answers the
    fold did not change. What is NOT injected is the fold itself: every name goes through
    the shipped `sweep_promotions_ledger(apply=True)` over its own fixture ledger and must
    actually move its row, keep the round's newest, and archive the moved line
    byte-for-byte. A name that archived nothing would sail through a neutrality proof that
    never ran, which is why a refusal is not the only thing checked here.
    """
    raw = _witness_bytes(rs)

    names: list[str] = []
    for line in raw.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        name = row.get("event") if isinstance(row, dict) else None
        if isinstance(name, str) and name and name not in names:
            names.append(name)
    # A floor and not the equality, which
    # `test_the_witness_is_a_ledger_and_not_just_a_row_count` owns for the same bytes: this
    # node only needs the sweep to cover the vocabulary, and the bytes it is reading are a
    # fixed blob at `_WITNESS_COMMIT` that cannot quietly grow thin. A short answer here
    # therefore says the reader stopped reading THAT blob, which is the failure the floor
    # is for.
    assert len(names) >= 40, (
        f"the witness yields only {len(names)} event names; the blob at "
        f"`{_WITNESS_COMMIT}:{_WITNESS_REPO_PATH}` has {_WITNESS_EVENT_NAMES} and this "
        "node's premise is that it drives the sweep over the real ledger's vocabulary, so a "
        "short answer means `_witness_bytes` is reading something other than that commit")

    now = time.time()
    failures = []
    for name in names:
        # `_OLD`/`_YOUNG` rather than the literals this node carried at a 30-day window
        # (40 and 20 days): the pair's whole job is to straddle the window, and a literal
        # 20 silently stops straddling it the moment the window is shortened — which is
        # exactly what #2043 did, and this node was the one that reddened for it.
        mover = _fold_row(now - _OLD * 86400, event=name, round_id="SM_PROOF",
                          payload="x" * 300)
        young = _fold_row(now - _YOUNG * 86400, event=name, round_id="SM_PROOF")
        _write_ledger(rs, [mover, young])
        for stale in rs.AUTOMOD_LEDGER.parent.glob(
                f"{rs.LEDGER_ARCHIVE_PREFIX}*.jsonl.gz"):
            stale.unlink()
        out = rs.sweep_promotions_ledger(
            True, now, health=lambda ledger, backlog_dir=None: {"triaged": 1})
        # `kept_newest == 0` here by design: the fixture round's NEWEST row is the
        # `_YOUNG` one, inside `LEDGER_ARCHIVE_AGE_DAYS`, so no past-window row is
        # anyone's newest and the row that moves is simply moved. The keep rule has its
        # own node; what this sweep asks of each event name is that its row moves,
        # archives byte-exact, and leaves the panel answer unchanged.
        if out["refused"]:
            failures.append(f"{name}: REFUSED {out['refused']}")
        elif out["moved"] != 1 or out["kept_newest"] != 0:
            failures.append(f"{name}: moved={out['moved']} "
                            f"kept_newest={out['kept_newest']}, expected 1 and 0")
        elif _archived(rs) != [mover]:
            failures.append(f"{name}: archive is {_archived(rs)}, not the one moved row")
        elif _live_lines(rs) != [young]:
            failures.append(f"{name}: live file is {_live_lines(rs)}")
    assert not failures, (
        f"the fold failed for {len(failures)} of {len(names)} event names:\n  "
        + "\n  ".join(failures))


#: One blob read at a time per process: `git show` hands back 33,113,707 bytes, the suite
#: runs on eight xdist workers, and every node that wants the witness wants the SAME bytes.
#: Keyed by everything the answer depends on — vault, commit AND path — because a cache
#: keyed on the commit alone would hand one file's bytes to a caller asking for another,
#: and a node that redirects `LLOYD_VAULT_ROOT` to a repo of its own must not be served the
#: real vault's blob.
_WITNESS_CACHE: dict[tuple[str, str, str], bytes] = {}


def _blob_at(vault, sha: str, repo_path: str) -> bytes:
    """`git show <sha>:<repo_path>` over one vault, as bytes, or a refusal that says why.

    Raw stdout bytes, never decoded: the figures these nodes pin are byte counts, and a
    text-mode round trip through `subprocess(text=True)` would make `len(raw)` a claim
    about an encoding rather than about the file — this repo already carries one node that
    pays that cost (see `prior_bytes` in
    `test_both_promotions_witness_generations_stay_addressable_in_history`).

    A refusal and not a `None` when git cannot answer, because the missing thing is always
    load-bearing here. A caller used to `pytest.skip` on absent bytes is a caller that goes
    green while checking nothing, and after #2054 deleted the working-tree copy there is no
    file whose absence could be anybody's excuse: the blob is the witness, and a vault that
    cannot produce it is a vault that cannot certify these figures.
    """
    key = (str(vault), sha, repo_path)
    if key not in _WITNESS_CACHE:
        proc = subprocess.run(["git", "-C", str(vault), "show", f"{sha}:{repo_path}"],
                              capture_output=True)
        assert proc.returncode == 0, (
            f"`git -C {vault} show {sha}:{repo_path}` exited {proc.returncode}: "
            f"{proc.stderr.decode('utf-8', 'replace')[:200]}. Every promotions-ledger "
            "witness figure in this file is re-derived from that blob, so a vault whose "
            "history does not hold it is not a vault these nodes can be run in.")
        _WITNESS_CACHE[key] = proc.stdout
    return _WITNESS_CACHE[key]


def _witness_bytes(rs) -> bytes:
    """The witness ledger's bytes, read out of the vault's history at `_WITNESS_COMMIT`.

    A function rather than a constant because the vault is a resolved path, not a literal:
    `rs.vault_root()` is the redirected one under the suite, which is the point — the node
    that reads witness bytes must read them from the vault the run is configured with, and
    a hardcoded `~/obsidian` would make a gate run certify the real vault from a sandbox
    that has its own.

    History and not the working tree, and that is the whole of #2054: the rolling copy at
    `backlog/data/promotions.jsonl` cost ~7.7 MB of vault-git history per refresh and
    #2043's 14-day window makes the sweep rewrite the ledger it was cut from, so the copy
    is retired and the commit is the dated extract. The reader is the one place that
    difference could hide — a working-tree read with these figures pinned beside it would
    keep reproducing 28,678 rows and 33,113,707 bytes right up until the copy was deleted,
    and would then report those nodes as `skipped`, which is green without evidence.
    `test_the_witness_reader_reads_history_and_not_the_working_tree` is the node that
    cannot pass on such a reader.
    """
    return _blob_at(rs.vault_root(), _WITNESS_COMMIT, _WITNESS_REPO_PATH)


def _witness_rate_b_per_day(rs, lines: list[bytes], rows: list[dict]) -> int:
    """Bytes a day the committed witness's own last 7 days add to the live file.

    Measured from the NEWEST row's timestamp backwards and never from `time.time()`, for the
    reason `test_the_witness_is_a_ledger_and_not_just_a_row_count` states: these bytes are a
    fixed copy, so a rate taken against the wall clock walks off the end of the file within a
    week and becomes a measurement of nothing. `_ledger_row_seconds` is the rung's own age
    rule, so this is the same clock that decides window membership, and the `+ 1` is the
    newline `splitlines()` dropped — the live file grows by the whole line, separator
    included, and the store-thirteen prose quotes a rate in bytes per day.

    Floor-divided, because the figure it exists to check is a whole number of bytes written
    into a comment; `13,944,009 // 7` is that number and the division is exact enough that
    the rounding direction is not a claim (`.29` of a byte per day).
    """
    stamps = [s for s in (rs._ledger_row_seconds(r) for r in rows) if s is not None]
    newest = max(stamps)
    floor = newest - 7 * 86400
    total = sum(len(ln) + 1 for ln, r in zip(lines, rows)
                if (rs._ledger_row_seconds(r) or 0) > floor)
    return total // 7


def _calibration_band() -> tuple[int, int]:
    """The +/-`BOARD_DRIFT_FRACTION` band the cold cycle's ledger budget is held to.

    Read from `tests/test_dashboard_cold_render.py`, the file that OWNS both numbers, and
    combined with that file's own arithmetic (`int(CALIBRATED_LEDGER_BYTES * (1 +/- f))`)
    rather than a copy of the products. The retention sweep's ledger rung has one job —
    keep the file the cold cycle decodes inside this band — so the band is the only
    yardstick that can say whether a given window bounds the store usefully, and a
    re-calibration that moves `CALIBRATED_LEDGER_BYTES` has to move this check with it
    instead of leaving a stale pair of literals behind.
    """
    import test_dashboard_cold_render as cold

    low = int(cold.CALIBRATED_LEDGER_BYTES * (1.0 - cold.BOARD_DRIFT_FRACTION))
    high = int(cold.CALIBRATED_LEDGER_BYTES * (1.0 + cold.BOARD_DRIFT_FRACTION))
    return low, high


def test_the_witness_ledger_reproduces_the_row_count_the_item_quotes(rs):
    """Clause 6, re-aimed by #2054: the quoted report is re-derivable from bytes in the
    vault's history, at the commit this file names, with no file on disk involved.

    The clause names the command — a line count over a committed file — and whatever it
    prints is the figure the item must quote. The node exists because the first review of
    this round found the vault's ledger copy still another item's 26,903-row snapshot,
    which left every ledger number on the item unfalsifiable: a report whose source is one
    machine's state dir is a claim about a machine, not about the store. Three things are
    pinned. The bytes are COMMITTED and reachable from the vault's current `HEAD`, and the
    row and byte counts are EQUAL to the figures on the constants above — which is what
    makes that blob the witness and not merely some ledger an object database happens to
    still hold.

    What #2054 changed here is the first of those three, and it is worth naming because it
    is an assertion being dropped rather than added. This node used to prove the bytes were
    committed by running `git ls-files --error-unmatch backlog/data/promotions.jsonl`, and
    the assertion it replaced read:

        assert tracked.returncode == 0, ("the witness is on disk but not in the vault's
        history: ...")

    #2050 owed 5 retires the working-tree copy that command was reading, so `ls-files` goes
    from a PASS to a 128 the moment the delete lands and the node would redden for the very
    success it exists to record. Addressability is the property that survives the delete, so
    this node now proves that instead, two ways: `git cat-file -e` that the blob is in the
    object store, and `git merge-base --is-ancestor` that `_WITNESS_COMMIT` is an ancestor
    of the vault's `HEAD`. The second is the one with teeth. A commit only reachable from a
    side branch or a reflog entry is an object a `gc` reaps, and a witness that can be
    reaped is not evidence. Reachability from `HEAD` — which is what `--is-ancestor`
    decides, not the first-parent line — is what makes "history is the dated extract" true
    instead of a way of saying "we kept no copy".

    Equality and not a floor, and no separate line-count agreement. Two earlier versions of
    these lines asserted `rows >= 28_476` and `len(raw) >= 32_797_574`, and the second
    review refused that shape: a re-copy of a different, larger ledger satisfies a floor, so
    the node stayed green while the file underneath it changed identity and the figure it
    printed was no longer the figure the item quoted. A third line, since deleted, compared
    `len(raw.splitlines())` against a count of the same splitlines filtered for blanks — two
    ways of counting one list, which can only disagree if a line is blank, and blank lines
    would move `rows` off `_WITNESS_ROWS` anyway. The reopen ruling named both fixes: assert
    the equality, in the node that prints the numbers, and drop the self-agreeing one.
    """
    raw = _witness_bytes(rs)
    vault = rs.vault_root()
    at = f"{_WITNESS_COMMIT}:{_WITNESS_REPO_PATH}"

    present = subprocess.run(["git", "-C", str(vault), "cat-file", "-e", at],
                             capture_output=True, text=True)
    assert present.returncode == 0, (
        f"the vault's history holds no blob at {at}: "
        f"{present.stderr.strip()[:160]}. Every figure this file quotes about the promotion "
        "ledger is a measurement of that blob, and the working-tree copy it used to also "
        "read is retired — so nothing is left to measure if the object is gone")
    ancestor = subprocess.run(["git", "-C", str(vault), "merge-base", "--is-ancestor",
                               _WITNESS_COMMIT, "HEAD"], capture_output=True, text=True)
    assert ancestor.returncode == 0, (
        f"`{_WITNESS_COMMIT}` is not an ancestor of this vault's HEAD: "
        f"{ancestor.stderr.strip()[:160]}. A witness commit off the main line is a reachable "
        "only from a reflog entry, which `git gc` reaps — and a dated extract that a routine "
        "maintenance run can collect is not a dated extract")

    rows = len(raw.splitlines())
    assert rows == _WITNESS_ROWS, (
        f"{rows} rows at {at}; the copy this item's report was re-derived from has "
        f"{_WITNESS_ROWS} (vault commit {_WITNESS_COMMIT}). A different count means "
        "`_witness_bytes` is reading some other ledger, and every figure on the item that "
        "cites it is then about a file nobody measured")
    assert len(raw) == _WITNESS_BYTES, (
        f"{len(raw):,} bytes at {at}; the copy the report was re-derived from is "
        f"{_WITNESS_BYTES:,}")
    print(f"witness: {rows} rows, {len(raw):,} bytes at {at} in {vault}")


def test_the_witness_is_a_ledger_and_not_just_a_row_count(rs):
    """The witness is bytes the fold could actually run over, not a count in a file.

    Three properties, all load-bearing for the nodes around it. Every line parses as an
    object carrying at least one age field, because the window and the month bucket are
    computed from those and a witness that cannot be aged reproduces a row count while being
    useless as evidence about a fold. The rows are objects with an `event`, because a file
    that is mostly blank lines or bare JSON values has a line count and no ledger — and the
    DISTINCT count of those names is `_WITNESS_EVENT_NAMES`, the figure
    `test_a_fold_of_every_event_name_in_the_witness_stays_neutral` iterates, so a witness
    that lost a whole event type could not quietly shrink the sweep it is supposed to drive.
    And the report the item quotes about the window is re-derived here: `_archive_plan` over
    the witness's own rows, aged by the rung's own `_ledger_row_seconds`, moves
    `_WITNESS_ARCHIVED_ROWS` of them and leaves `_WITNESS_LIVE_AFTER_BYTES` live at the
    shipped window — which is clause 6's "re-derive the quoted report", not a restatement of
    it. The surviving byte count is then put against the cold cycle's own calibration band,
    because that band is the only yardstick that says whether a window bounds the store
    usefully: a fold that leaves the file outside it has bounded nothing, and a window that
    leaves the file exactly where it found it has not even done that.

    The window is measured from the NEWEST row's own timestamp, not from `time.time()`. These
    bytes are a fixed copy, so an age taken against the wall clock walks one day further into
    the file every day the vault copy is not re-cut — at a 14-day window the report below was
    true when #2043 measured it and would go false four days later for no reason but the
    calendar, which is how a red test reaches an unrelated round. Measuring from the newest
    row makes these three figures properties of the bytes rather than of the date.
    """
    raw = _witness_bytes(rs)

    lines = [ln for ln in raw.splitlines() if ln.strip()]
    rows = [json.loads(ln) for ln in lines]
    assert all(isinstance(r, dict) for r in rows), (
        "a line parsed as a non-object JSON value: this is not the JSONL the ledger is")
    unageable = [r.get("event") for r in rows
                 if r.get("ts") is None and r.get("created_at") is None]
    assert not unageable, (
        f"{len(unageable)} rows carry no age field at all, so neither the window "
        f"nor the month bucket can be computed from the witness: {unageable[:8]}")
    with_event = sum(1 for r in rows if r.get("event"))
    assert with_event == len(rows), (
        f"only {with_event} of {len(rows)} rows have an `event`, which is not the ledger "
        f"the fold runs over")
    names = {r["event"] for r in rows}
    assert len(names) == _WITNESS_EVENT_NAMES, (
        f"{len(names)} distinct `event` values in the witness; the copy the report was "
        f"re-derived from has {_WITNESS_EVENT_NAMES}, and every one of them is a shape the "
        "fold is supposed to be neutral over")
    assert min(r.get("created_at") or "" for r in rows).startswith(_WITNESS_OLDEST_DAY), (
        f"the witness's oldest `created_at` is no longer {_WITNESS_OLDEST_DAY}, so the "
        "window report below is about a different copy than the one the item describes")

    as_of = max(rs._ledger_row_seconds(r) for r in rows)
    archive, kept = rs._archive_plan([(ln, r) for ln, r in zip(lines, rows)], as_of)
    archived_bytes = sum(len(lines[i]) + 1 for i in archive)
    live_after = len(raw) - archived_bytes
    print(f"witness report: {len(archive)} of {len(rows)} rows past "
          f"{rs.LEDGER_ARCHIVE_AGE_DAYS} d as of "
          f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(as_of))}; "
          f"{archived_bytes:,} B archived, {live_after:,} B left live; "
          f"{len(names)} event names")
    assert len(archive) == _WITNESS_ARCHIVED_ROWS, (
        f"{len(archive)} rows are past the shipped {rs.LEDGER_ARCHIVE_AGE_DAYS}-day window in "
        f"the committed copy, and the report #2043 quotes is {_WITNESS_ARCHIVED_ROWS}. This "
        "is the node that says the window has work to do at all: at 30 days the same call "
        "answered 0, the fold moved nothing, and the store's only bound was the calendar — "
        f"and `kept` says which rule held them: {sorted(set(kept.values()))}")
    assert live_after == _WITNESS_LIVE_AFTER_BYTES, (
        f"the fold leaves {live_after:,} bytes live against the {_WITNESS_LIVE_AFTER_BYTES:,} "
        "the report was re-derived from; the two figures describe two different folds")
    assert len(kept) == len(rows) - len(archive), (
        f"{len(kept)} rows carry a keep reason against {len(rows) - len(archive)} survivors: "
        "every archived row is a row the live file lost, and a row that is neither archived "
        "nor kept is a row this rung has lost count of")
    assert set(kept.values()) == {"young", "newest-of-round"}, (
        f"keep reasons {sorted(set(kept.values()))} on the committed copy; only these two "
        "exist for a ledger whose rounds all have a live newest row, and a third would mean "
        "the witness carries malformed or ageless rows the fold has to route around")
    low, high = _calibration_band()
    assert low <= live_after <= high, (
        f"{live_after:,} bytes live after the fold is outside the {low:,}..{high:,} band the "
        "cold cycle is calibrated on. This is the clause #2043 is about: a window whose "
        "steady state is outside that band bounds the store by spending the budget the store "
        "exists to protect, and the drift node in test_dashboard_cold_render.py reddens "
        "before the fold ever gets a row to move")
    assert _witness_rate_b_per_day(rs, lines, rows) == _WITNESS_RATE_B_PER_DAY, (
        f"the witness's own last 7 days add {_witness_rate_b_per_day(rs, lines, rows):,} "
        f"bytes a day, not the {_WITNESS_RATE_B_PER_DAY:,} the script's prose derives its "
        "live-file cap from. That cap is a product of this rate and the window, so a "
        "disagreement here means the comment above `LEDGER_ARCHIVE_AGE_DAYS` is quoting a "
        "growth figure no bytes reproduce")


def test_both_promotions_witness_generations_stay_addressable_in_history(rs):
    """Both generations of the promotions witness read out of history, file or no file.

    #2054 clause 4: TWO generations of this witness exist, and both have to stay
    addressable before the working-tree copy is deleted. #1903's snapshot (26,903 lines /
    10,917,874 bytes) lives at vault commit `0d96fdb0`, cited by #1903, #2024 and
    `backlog/data/2026-09-30.confirm-replay-witness.md`; the retiring copy itself (28,678
    lines / 33,113,707 bytes) lives at `4bc93177`, cited by #1975, #2042 and by this file's
    own constants. Replacing a witness is only safe while the bytes it displaces stay
    addressable — a name nobody can cite is not evidence, and a predecessor that cannot be
    read back is data loss — and after the retire that is the ONLY property left, because
    there is no file on disk to point at. So both generations are read out of history here,
    and this is the node that says the delete is a replacement with a recoverable
    predecessor rather than a loss.

    Read with the blob primitives and not `text=True`, twice over. The first is the byte
    count: `subprocess(text=True)` decodes, and the ledger holds non-ASCII payload bytes, so
    `len(stdout)` is a character count — the pair `33,062,687 / 33,113,707` measured on
    #1975's round is that exact defect, a 51,020-byte hole opened by the reader and not by
    the file, and a byte assert written against it fails on an intact witness. The second is
    the row count: `text=True` also drops a trailing-`CRLF` distinction the ledger does not
    have, and this node's job is to reproduce a `wc -l` figure.

    Reachability from `HEAD` is asserted per generation, and it is the assert with teeth.
    `git show` answers from any object the pool still holds — including one kept alive only
    by a reflog entry, which the next `git gc` reaps — so a blob that prints is not yet a
    recoverable predecessor. An ancestor of `HEAD` is.
    """
    vault = rs.vault_root()
    measured = {}
    for sha, want_rows, want_bytes in ((_PRIOR_COMMIT, _PRIOR_ROWS, _PRIOR_BYTES),
                                       (_WITNESS_COMMIT, _WITNESS_ROWS, _WITNESS_BYTES)):
        at = f"{sha}:{_WITNESS_REPO_PATH}"
        ancestor = subprocess.run(["git", "-C", str(vault), "merge-base", "--is-ancestor",
                                   sha, "HEAD"], capture_output=True, text=True)
        assert ancestor.returncode == 0, (
            f"`{sha}` is not an ancestor of this vault's HEAD: "
            f"{ancestor.stderr.strip()[:160]}. {at} is cited as evidence by name, and an "
            "object reachable only from a reflog entry is one `git gc` away from making that "
            "citation unverifiable — which is the data-loss incident this node exists to "
            "refuse, not a condition to skip past")
        blob = _blob_at(vault, sha, _WITNESS_REPO_PATH)
        rows = len(blob.splitlines())
        nbytes = len(blob)
        assert rows == want_rows, (
            f"{at} reads {rows} rows out of history, not the {want_rows:,} the items that "
            "cite it publish — so either the history is not the one that commit made, or the "
            "figure every one of those citations quotes was never its line count")
        assert nbytes == want_bytes, (
            f"{at} reads {nbytes:,} bytes out of history, not the {want_bytes:,} the items "
            "that cite it publish. The row count and the byte count together are what make a "
            "'snapshot' a re-derivable thing rather than an adjective, and both have to hold "
            "for a citation to still be about the file it names")
        measured[sha] = (rows, nbytes)

    (old_rows, old_bytes) = measured[_PRIOR_COMMIT]
    (new_rows, new_bytes) = measured[_WITNESS_COMMIT]
    assert old_rows < new_rows and old_bytes < new_bytes, (
        f"the retiring generation ({new_rows} rows / {new_bytes:,} bytes) is not the larger "
        f"one it is described as displacing ({old_rows} rows / {old_bytes:,} bytes), so this "
        "is not the arrangement clause 4 describes: a replacement that supersedes a smaller "
        "snapshot, with that snapshot still readable behind it")
    print(f"addressable: {_PRIOR_COMMIT} -> {old_rows} rows / {old_bytes:,} bytes; "
          f"{_WITNESS_COMMIT} -> {new_rows} rows / {new_bytes:,} bytes")


def test_the_witness_reader_reads_history_and_not_the_working_tree(rs, tmp_path,
                                                                   monkeypatch):
    """The re-aim itself, proven hermetically: the figures reproduce with no file to read.

    The vault the sweep resolves is redirected to the clone through `rs.vault_root` — the
    same accessor every witness node in this file uses — so what is exercised is the reader
    the witness nodes call, not a blob helper this node calls by hand. That is the whole
    point of the redirect: a draft of this node called `_blob_at(clone, ...)` directly and
    passed while `_witness_bytes` was still reading the working tree, which tests the helper
    and not the re-aim. Two controls, one for each direction the reader could cheat: the
    figures must reproduce with the root pointed at a tree with no file, and the reader must
    REFUSE with the root pointed at a repository that never held the path — because a reader
    that ignored the resolved root and opened the live vault would satisfy the first control
    from the very file this change retires.

    Every other witness node in this file is satisfied by BOTH arrangements. A reader that
    quietly reverted to reading `backlog/data/promotions.jsonl` off the working tree would
    still reproduce 28,678 rows and 33,113,707 bytes exactly, because on the live vault the
    file and the blob at `4bc93177` are byte-identical TODAY — which is the exact shape of
    the false green this round had to defend against: the suite goes green, the delete
    lands, the copy's absence turns those nodes into skips, and the re-aim nobody ever
    proved was in fact the thing that was never done. They only become checks once the file
    is gone, and that delete is an owed step AFTER this round lands, so the proof cannot
    wait for it. This node builds the condition instead: a vault whose object store holds the
    path at `4bc93177` and whose working tree holds nothing at that path — which is also
    precisely what the vault looks like once the delete lands, so the tree this node reads is
    the post-delete tree whether or not the delete has happened yet. Reproducing both
    generations out of THAT tree is what "the figure comes from the commit" means, and it is
    the only way to know the answer before the delete.

    `git clone --no-checkout`: the path is asked for in the WITNESS COMMIT's tree (`ls-tree
    4bc93177` below, so the emptiness asserted of the disk next is emptiness beside bytes that
    are provably present, and a disk-reading reader is caught rather than merely untested),
    and no file is laid down — which is the whole condition and costs a pack copy and nothing
    else. `HEAD` is deliberately NOT the tree asked for: #2064's delete removes the path from
    HEAD's tree, so a HEAD-aimed non-vacuity assert would go red on the very commit the delete
    is supposed to produce, which is the opposite of what it is for.
    `--no-local` is load-bearing: the default local clone hardlinks the object pool AND
    checks out the tree, which would hand this node the very file it is asserting the reader
    does not need. `--single-branch` keeps the clone on the line both witness commits are
    ancestors of — the property
    `test_both_promotions_witness_generations_stay_addressable_in_history` asserts of the
    real vault, re-checked here on the tree the reader is actually reading.

    The second half pins the readers in text: `_witness_bytes`, `_blob_at` and the four
    witness nodes may not contain `pytest.skip`. That is clause 1's "no node in that file
    skips for want of the file", and it needs a static assert precisely because the
    behavioural half cannot see it — a re-added skip changes no byte count, it changes
    whether a future run is allowed to say nothing at all.
    """
    import inspect

    vault = rs.vault_root()
    clone = tmp_path / "vault-no-worktree"
    proc = subprocess.run(["git", "clone", "--quiet", "--no-local", "--no-checkout",
                           "--single-branch", str(vault), str(clone)],
                          capture_output=True, text=True)
    assert proc.returncode == 0, f"clone of the witness vault failed: {proc.stderr[:200]}"

    # Asked of the WITNESS COMMIT, never of HEAD: #2064's owed delete takes the path out of
    # HEAD's tree, and an assert aimed there would go red on the very commit this node exists
    # to keep green. The blob at `_WITNESS_COMMIT` is what the reader has to read, so that is
    # the tree whose non-emptiness makes the rest of this node a check.
    listed = subprocess.run(["git", "-C", str(clone), "ls-tree", _WITNESS_COMMIT, "--",
                             _WITNESS_REPO_PATH], capture_output=True, text=True)
    assert listed.returncode == 0 and listed.stdout.strip(), (
        f"the clone's tree at `{_WITNESS_COMMIT}` does not list `{_WITNESS_REPO_PATH}`, so "
        "nothing in this object store holds the witness: a reader opening the file and a "
        "reader reading history would both come back empty here, and the asserts below would "
        "prove nothing about which of the two the reader is")
    assert not (clone / _WITNESS_REPO_PATH).exists(), (
        f"the clone has a working-tree copy at {_WITNESS_REPO_PATH} despite "
        "`--no-checkout`, so 'nothing on disk to read' is false in this tree and every "
        "assert below is vacuous")

    monkeypatch.setattr(rs, "vault_root", lambda: clone)

    # The reader the witness nodes actually call, with the sweep's vault resolved to a tree
    # holding no copy of the file. It either reproduces the witness out of history or it has
    # nothing to reproduce them from.
    raw = _witness_bytes(rs)
    assert len(raw.splitlines()) == _WITNESS_ROWS and len(raw) == _WITNESS_BYTES, (
        f"`_witness_bytes` yields {len(raw.splitlines())} rows / {len(raw):,} bytes when "
        f"`rs.vault_root()` resolves to a vault with no working-tree copy of "
        f"`{_WITNESS_REPO_PATH}`, against the {_WITNESS_ROWS:,} / {_WITNESS_BYTES:,} the "
        "witness is. A reader still opening that path reports zero here, which is the false "
        "green this node exists to catch: it would have passed every other witness node in "
        "this file right up until the owed delete removed the file")

    # The other direction: resolved to a repository that never held the path, the reader has
    # to refuse rather than answer. Without this the control above could still be satisfied
    # by a reader that ignores the resolved root and opens the real vault — the substitution
    # `_witness_bytes`' own docstring warns about, a gate run certifying the live vault from
    # a sandbox that has its own.
    empty = tmp_path / "vault-without-the-witness"
    empty.mkdir()
    init = subprocess.run(["git", "init", "-q", "-b", "main", str(empty)],
                          capture_output=True, text=True)
    assert init.returncode == 0, init.stderr
    monkeypatch.setattr(rs, "vault_root", lambda: empty)
    try:
        returned = _witness_bytes(rs)
    except AssertionError as exc:
        assert _WITNESS_COMMIT in str(exc), (
            f"reading the witness out of a repository with no history refused, but not by "
            f"name of `{_WITNESS_COMMIT}`: {str(exc)[:200]}")
    else:
        raise AssertionError(
            "`_witness_bytes` returned "
            f"{len(returned.splitlines())} rows for a vault whose object database has never "
            f"held `{_WITNESS_REPO_PATH}`. It is not reading the vault the run resolved, so "
            "the figures it reports certify nothing about the tree being promoted")

    monkeypatch.setattr(rs, "vault_root", lambda: clone)
    for sha, want_rows, want_bytes in ((_PRIOR_COMMIT, _PRIOR_ROWS, _PRIOR_BYTES),
                                       (_WITNESS_COMMIT, _WITNESS_ROWS, _WITNESS_BYTES)):
        ancestor = subprocess.run(["git", "-C", str(clone), "merge-base", "--is-ancestor",
                                   sha, "HEAD"], capture_output=True, text=True)
        assert ancestor.returncode == 0, (
            f"`{sha}` is not an ancestor of the clone's HEAD, so the clone is not on the "
            "line the witness commits live on and its bytes are not the ones being certified")
        blob = _blob_at(rs.vault_root(), sha, _WITNESS_REPO_PATH)
        assert len(blob.splitlines()) == want_rows, (
            f"{len(blob.splitlines())} rows read from {sha} in a vault with no working-tree "
            f"copy at all, against the {want_rows:,} the witness is. `_blob_at` is the only "
            "reader these figures have now, so this is where 'history is the dated extract' "
            "is either true or a sentence")
        assert len(blob) == want_bytes, (
            f"{len(blob):,} bytes read from {sha} with no file on disk, against "
            f"{want_bytes:,}")

    # Parsed, not grepped. Every one of these functions DOCUMENTS the skip it no longer
    # contains, so a substring test on the source fails on its own prose — which is the
    # wrong instrument anyway: what is forbidden is a call, and a call is what `ast` sees.
    import ast
    import textwrap

    for fn in (_witness_bytes, _blob_at,
               test_a_fold_of_every_event_name_in_the_witness_stays_neutral,
               test_the_witness_ledger_reproduces_the_row_count_the_item_quotes,
               test_the_witness_is_a_ledger_and_not_just_a_row_count,
               test_both_promotions_witness_generations_stay_addressable_in_history):
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
        skipped = [n.lineno for n in ast.walk(tree)
                   if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                   and n.func.attr == "skip" and isinstance(n.func.value, ast.Name)
                   and n.func.value.id == "pytest"]
        assert not skipped, (
            f"`{fn.__name__}` calls `pytest.skip` at line(s) {skipped} again. In this file a "
            "skip is how 'the witness is gone' has historically arrived as a green run: the "
            "node reports nothing, the suite reports no failure, and the figure nobody "
            "re-derived stays the figure the item quotes")

    # Whole file, and not just the six functions named above: clause 1's sentence is about
    # ANY node in this file skipping for want of the witness, and a re-added skip would most
    # likely arrive in a node that does not read the blob directly — a helper, or a node
    # added next round that copies the shape of an old one. What identifies those is the
    # message, so the file is walked for a `pytest.skip` whose reason mentions the ledger or
    # the witness. The skips this file legitimately keeps are for a vault that is away and
    # for task #79's front matter being absent; neither reason names either.
    module = ast.parse((Path(__file__).resolve()).read_text(encoding="utf-8"))
    for node in ast.walk(module):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "skip" and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "pytest"):
            continue
        # Literal pieces of the message, f-string parts included: the skips this file has
        # ever carried were formatted (`f"no witness ledger in this vault: {_WITNESS}"`), so
        # reading only bare string arguments would have missed exactly the case it is for.
        reason = " ".join(c.value for arg in node.args for c in ast.walk(arg)
                          if isinstance(c, ast.Constant) and isinstance(c.value, str))
        names_witness = ("promotions" in reason.lower()
                         or "witness" in reason.lower()
                         or _WITNESS_REPO_PATH in reason)
        assert not names_witness, (
            f"line {node.lineno} skips for want of the promotions witness "
            f"({reason!r}). After the retire there is no file whose absence is anybody's "
            "excuse: the blob at the named commit is the witness, and a node that is quiet "
            "about it is a figure nobody re-measured")


def test_the_store_13_paragraph_cites_the_commit_the_figures_come_from(rs):
    """#2054 clause 3: the store-13 prose derives its figures from the commit, not the file.

    The paragraph used to say "in the copy the vault commits at
    `backlog/data/promotions.jsonl`", which after the delete is a citation to a path that
    holds nothing — and a reader who followed it would find no bytes and no note saying the
    numbers had moved, which is how a stale prose claim outlives the file it described. So
    this node asks the paragraph three things: it names the commit, it names it in the form
    that actually retrieves the bytes (`git show <sha>:<path>`), and it no longer says the
    copy is being committed. Then the figures themselves are re-derived from that blob and
    put against the paragraph character for character: the row count, the byte count, the
    bytes-per-day growth, the window product and the live-file remainder. A paragraph that
    re-points at the commit but keeps a stale number, or re-derives the number and keeps the
    file citation, fails here rather than in the next round's diff.
    """
    src = (Path(__file__).resolve().parents[0] / ".." / "scripts" / "groundskeeper" /
           "retention-sweep.py").resolve().read_text(encoding="utf-8")
    # Sliced between the store's own heading and the next section of the block, not at the
    # first blank line: store 13's entry is several paragraphs long, and the first blank
    # line inside it lands before the window arithmetic this node reads.
    start = src.index("13. ~/.local/state/lloyd-automod/promotions.jsonl")
    end = src.index("\nAge signal:", start)
    para = src[start:end]

    assert f"`{_WITNESS_COMMIT}`" in para, (
        "the store-13 paragraph names no witness commit, so its figures have no source a "
        "reader can retrieve now that the working-tree copy is retired")
    assert f"git show {_WITNESS_COMMIT}:{_WITNESS_REPO_PATH}" in para, (
        f"the store-13 paragraph names `{_WITNESS_COMMIT}` but not the command that reads "
        f"it: `git show {_WITNESS_COMMIT}:{_WITNESS_REPO_PATH}`. A sha with no retrieval "
        "form is a breadcrumb, not a citation")
    assert "the copy the vault commits" not in para, (
        "the store-13 paragraph still describes its figures as measurements of 'the copy the "
        "vault commits' — that copy is retired, and prose is the one surface that keeps "
        "asserting a file exists after the code stopped reading it")
    assert "retired" in para, (
        "the paragraph cites a commit but never says why the file it used to name is gone, "
        "so the next reader of `backlog/data/promotions.jsonl` has nothing to conclude")

    raw = _witness_bytes(rs)
    lines = [ln for ln in raw.splitlines() if ln.strip()]
    rows = [json.loads(ln) for ln in lines]
    rate = _witness_rate_b_per_day(rs, lines, rows)
    assert len(lines) == _WITNESS_ROWS and len(raw) == _WITNESS_BYTES, (
        "the blob this paragraph is supposed to cite no longer yields the figures pinned on "
        f"the constants ({len(lines)} rows / {len(raw):,} bytes), so the paragraph and the "
        "constants cannot both be current")
    for label, figure in (("row", f"{_WITNESS_ROWS:,}"),
                          ("byte", f"{_WITNESS_BYTES:,}"),
                          ("growth", f"{rate:,}"),
                          ("window product",
                           f"{rate * rs.LEDGER_ARCHIVE_AGE_DAYS:,}")):
        assert figure in para, (
            f"the store-13 paragraph does not state its {label} figure as {figure}, which is "
            f"what the blob at {_WITNESS_COMMIT} yields for it")
    assert f"{_WITNESS_RATE_B_PER_DAY:,}" == f"{rate:,}", (
        f"the derived growth rate is {rate:,} B/day, not the {_WITNESS_RATE_B_PER_DAY:,} the "
        "constants and the paragraph both quote — the paragraph is being checked against a "
        "figure that is itself stale, so fix the constant first and then this node")

    # The paragraph's window arithmetic is the part that depends on the growth rate being
    # this blob's, so the fold is run over the same bytes here: the window the prose names
    # must still move the row count the constants carry and leave the live remainder they
    # carry. Those two figures are not quoted in this paragraph — the fold's own node
    # (`test_the_witness_is_a_ledger_and_not_just_a_row_count`) is where they are pinned to
    # bytes — and the prose's `41.6% of the state.py decode-cache ceiling` clause is the
    # reading of the remainder, so pinning the remainder here is what says that clause is
    # still an arithmetic consequence of the named commit and not a sentence left behind.
    as_of = max(rs._ledger_row_seconds(r) for r in rows)
    archive, _kept = rs._archive_plan([(ln, r) for ln, r in zip(lines, rows)], as_of)
    live_after = len(raw) - sum(len(lines[i]) + 1 for i in archive)
    assert len(archive) == _WITNESS_ARCHIVED_ROWS, (
        f"over the named commit the shipped {rs.LEDGER_ARCHIVE_AGE_DAYS}-day window moves "
        f"{len(archive)} rows, not the {_WITNESS_ARCHIVED_ROWS:,} this store's whole "
        "justification is built on")
    assert live_after == _WITNESS_LIVE_AFTER_BYTES, (
        f"the fold leaves {live_after:,} bytes live over the named commit, not "
        f"{_WITNESS_LIVE_AFTER_BYTES:,}, so the ceiling percentage and the band claim in "
        "this paragraph are about a remainder nothing produces")


# ── #2043: the window VALUE, and the two rungs that read this ledger ─────────
#
# #1975 shipped the fold and left the value open ("that ruling is owed to
# owed-check, not decided here"). #2043 decides it: 14 days, because at the
# witness's own growth rate a 30-day window holds the live file above the top of
# the cold cycle's calibration band, where the fold has nothing to move and the
# drift node reddens first. Shortening the window is what makes the `newest of
# round` rule load-bearing rather than decorative — a round's rows go archivable
# 16 days before the 30-day branch horizon asks this ledger when that round
# settled — so the second node below is the one carrying this item's real risk.


def test_the_ledger_window_is_14_days_and_the_horizons_around_it_are_unchanged(rs):
    """Clause 1: this item moves ONE number, so the three it must not move are pinned too.

    `LEDGER_ARCHIVE_AGE_DAYS` is 14. `BRANCH_MAX_AGE_DAYS` is still 30 and
    `WORKTREE_DIR_MAX_AGE_DAYS` still 7 — both re-asserted here not as decoration but
    because a shortened LEDGER window is precisely what makes this store's horizon
    ASYMMETRIC with the two rungs that read it, and that asymmetry is the state clause 2
    has to survive rather than an inconsistency to smooth away. The branch arm's own 30 is
    already asserted by
    `test_a_branch_goes_only_at_thirty_days_and_only_when_its_tip_is_in_main`, which is the
    test a "harmonise the windows" edit would have to break first.

    `CALIBRATED_LEDGER_BYTES` is read out of `tests/test_dashboard_cold_render.py`, the
    module that owns it, rather than copied: the case for 14 days is that the folded file
    lands inside that module's band, so a round that shortened the window AND re-based the
    calibration would make its own argument true by construction. #1858's calibration is
    not this item's to move.
    """
    assert rs.LEDGER_ARCHIVE_AGE_DAYS == 14, (
        f"{rs.LEDGER_ARCHIVE_AGE_DAYS}. #2043's ruling is a 14-day window: on a ledger whose "
        "whole history is younger than 30 days, a 30-day window gives the fold no candidate "
        "at all, which leaves the store bounded by the calendar and the cold cycle's drift "
        "node reddening before any row can move")
    assert rs.BRANCH_MAX_AGE_DAYS == 30, (
        "#1037's ruled branch horizon. It stays 30 while the ledger window goes to 14 on "
        "purpose: `test_a_window_14_fold_leaves_a_mid_aged_round_the_settle_time_the_branch_"
        "rung_ages_on` is what makes that safe, and quietly matching the two windows would "
        "retire that question instead of answering it")
    assert rs.WORKTREE_DIR_MAX_AGE_DAYS == 7, "#1037's ruled horizon, as carried by #1644"

    import test_dashboard_cold_render as cold

    assert cold.CALIBRATED_LEDGER_BYTES == 28_960_660, (
        f"{cold.CALIBRATED_LEDGER_BYTES:,}: the byte count the cold cycle was calibrated on "
        "is #1858's, and #2043's whole case is that a 14-day fold lands the live file inside "
        "its band. Re-basing it here would move the target the window was aimed at")
    assert cold.BOARD_DRIFT_FRACTION == 0.20, (
        "the +/-20% the band above is ±of; the ledger-drift node reads this same pair, so a "
        "window judged against a different fraction is judging a different budget")


def test_a_window_14_fold_leaves_a_mid_aged_round_the_settle_time_the_branch_rung_ages_on(
        rs, automod, capsys, monkeypatch):
    """Clause 2: the fold's other half, across the seam that actually reads this ledger.

    One round, three rows, all of them past the 14-day window and none past the 30-day
    branch horizon — 22, 20 and 18 days. That is the state a 14-day window reaches for the
    first time: every row is a candidate, so the only thing standing between this round and
    amnesia is `_archive_plan`'s newest-of-round rule. Both halves of the clause are asserted
    on the far side of that rule, by calling the OTHER rung over the file the fold just
    rewrote:

      * the fold moved the two older rows and kept the newest (`moved == 2`,
        `kept_newest == 1`) — without this the node would pass at window 30, where nothing
        moves and nothing is at risk;
      * `_settle_times` still answers `SM_MID` at its TRUE settle date, 18 days, not absent;
      * `sweep_automod_branches` counts it `young` — aged on that date, inside its 30-day
        horizon — and `untracked == 0`, which is the count the report prints as
        `0 no ledger row`. A round with no live row is a round neither deletion rung will
        ever touch, so `untracked == 1` here is store 11 and store 12 going unbounded
        through the store that was supposed to be the only one getting smaller.

    The branch is asserted still present after an `apply=True` branch sweep, because the
    failure it is guarding is a deletion decision made off a settle time the fold stole.
    """
    now = time.time()
    _branch(automod, "SM_MID", landed=True)
    _write_ledger(rs, [
        _fold_row(now - 22 * 86400, event="gate", round_id="SM_MID", rung="tests"),
        _fold_row(now - 20 * 86400, event="review", round_id="SM_MID"),
        _fold_row(now - 18 * 86400, event="settled", round_id="SM_MID"),
    ])

    folded = rs.sweep_promotions_ledger(True, now, health=_neutral_health)
    assert folded["moved"] == 2, (
        f"{folded}: the two rows older than the {rs.LEDGER_ARCHIVE_AGE_DAYS}-day window have "
        "to leave, or this node is watching a fold that did not happen and every assertion "
        "below it is about an untouched file")
    assert folded["kept_newest"] == 1, (
        f"{folded}: the round's newest row is the one the two deletion rungs date it by, so "
        "exactly one row stays and it is this one")

    settled = rs._settle_times(rs.AUTOMOD_LEDGER)
    assert "SM_MID" in settled, (
        f"`_settle_times` lost the round entirely: {sorted(settled)}. Both deletion rungs "
        "read this answer and refuse to touch a round that is not in it, which is stores 11 "
        "and 12 becoming unbounded from the inside")
    assert settled["SM_MID"] == pytest.approx(now - 18 * 86400, abs=1.0), (
        f"the round's settle date moved to {settled['SM_MID']}: the fold must preserve the "
        "MAX of a round's rows exactly, and an 18-day-old round that reports a different age "
        "after a fold will be aged by the branch rung on a date the ledger never recorded")

    branches = rs.sweep_automod_branches(apply=True, now=now, repo=automod)
    assert branches["untracked"] == 0, (
        f"{branches}: a mid-aged round counted `no ledger row` after the fold. That count is "
        "the rung's own word for 'I cannot date this, so I will never delete it', and it is "
        "how bounding this store silently unbounds the other two")
    assert branches["young"] == 1, (
        f"{branches}: 18 days is inside the {rs.BRANCH_MAX_AGE_DAYS}-day horizon, so the "
        "round should be kept as young on its true settle date")
    assert branches["deleted"] == 0, (
        f"{branches}: the branch rung deleted a round 12 days before its horizon, on a settle "
        "time this round's own fold supplied")
    assert "automod/SM_MID" in _branches(automod), (
        "the ref outlived the assertion that said it was kept")

    monkeypatch.setattr("sys.argv", ["retention-sweep.py"])
    assert rs.main() == 0
    report = capsys.readouterr().out
    ledger_line = _store_line(report, "promotions ledger")
    assert "0 archived" in ledger_line and "their round's newest" in ledger_line, (
        f"{ledger_line}: the operator's line has to say WHY a second pass moves nothing — a "
        "survivor that is somebody's settle time is a different fact from an empty window, "
        "and `0 archived` alone reads as both")
    branch_line = _store_line(report, "automod/* branches")
    assert "0 no ledger row" in branch_line, (
        f"{branch_line}: the printed count is the one an operator reads, and it says a round "
        "lost its date")


def _constant_comment(source: str, name: str) -> str:
    """The `#:` block sitting immediately above a module constant, with its lines joined.

    Read out of the script's own text because the clause is about that text, and located by
    the assignment rather than by a line number: the comment has to travel with the constant
    it prices, and a node that read line 1462 would keep passing after the block moved away
    from it.
    """
    lines = source.splitlines()
    at = next((i for i, ln in enumerate(lines) if ln.startswith(f"{name} =")), None)
    assert at is not None, f"{name} is not assigned at the top level of the script"
    start = at
    while start and lines[start - 1].lstrip().startswith("#:"):
        start -= 1
    assert start < at, f"no `#:` comment above {name}"
    return "\n".join(ln.lstrip()[2:] for ln in lines[start:at])


def _docstring_store_entry(module, number: int) -> str:
    """Numbered store entry `number` from the module docstring, up to its blank line.

    The module docstring is this store's only prose that a reader of `--help` sees
    (`main()` hands it to `argparse`), so clause 3 names it alongside the comment. One
    entry, not the whole docstring: store 12 legitimately discusses 500 MB of `.git`, and a
    check that scanned every store's prose would either fail on that or be scoped so
    loosely it could not fail at all.
    """
    text = inspect.getdoc(module)
    assert text, "the module has no docstring to hold the store list"
    marker = f"\n{number}. "
    assert marker in text, f"store {number} is not a numbered entry in the module docstring"
    rest = text[text.index(marker) + 1:]
    end = rest.find("\n\n")
    return rest if end == -1 else rest[:end]


_PRICE = re.compile(r"(\d+)\s*x\s*([\d,]+)\s*=\s*([\d,]+)")


def test_the_ledger_window_prose_prices_the_shipped_window_from_the_measured_rate(rs):
    """Clause 3: the prose states a window, and the number it prices it at is arithmetic.

    Two blocks — the `#:` comment above `LEDGER_ARCHIVE_AGE_DAYS` and the module docstring's
    store-thirteen entry — and four claims about each, all of them falsifiable without
    reading them:

      * each block prices exactly one window, and the day-count in that product IS the
        shipped constant. This is the check that catches the real defect class here: a
        future round changes `LEDGER_ARCHIVE_AGE_DAYS` and leaves the comment describing the
        window it replaced. Changing the constant without touching the prose reddens this
        node, because the days figure in the product no longer equals the constant;
      * the rate in the product is `_WITNESS_RATE_B_PER_DAY`, which
        `test_the_witness_is_a_ledger_and_not_just_a_row_count` re-derives from the committed
        ledger copy in the vault. The prose therefore quotes a growth figure bytes reproduce,
        not one somebody measured on this machine's state dir and re-typed;
      * the product is the right product, it sits inside the cold cycle's calibration band,
        under half of `state.py`'s decode-cache ceiling, and the percentage of that ceiling
        the block prints is `cap / ceiling` to one decimal;
      * no block prices a 30-day window in bytes, and neither contains the sentence #2043
        retired: that a 30-day window "caps the live file near" some tidy figure. That claim
        was what made 30 look safe, and the arithmetic it rested on put the file above the
        band the store exists to protect.
    """
    source = _SCRIPT.read_text(encoding="utf-8")
    blocks = {
        "`#:` comment above LEDGER_ARCHIVE_AGE_DAYS":
            _constant_comment(source, "LEDGER_ARCHIVE_AGE_DAYS"),
        "module docstring store-thirteen entry":
            _docstring_store_entry(rs, 13),
    }
    state = rs._automod_module("state")
    assert state is not None, "cannot read scripts.automod.state to get the ceiling"
    ceiling = state._ROWS_CACHE_MAX_BYTES
    low, high = _calibration_band()

    for label, block in blocks.items():
        priced = {int(days): (int(rate.replace(",", "")), int(cap.replace(",", "")))
                  for days, rate, cap in _PRICE.findall(block)}
        assert list(priced) == [rs.LEDGER_ARCHIVE_AGE_DAYS], (
            f"{label} prices {sorted(priced)} day-windows; exactly one product is allowed, "
            f"and its day-count has to be the shipped {rs.LEDGER_ARCHIVE_AGE_DAYS}. A block "
            "still reciting the old window is how a retired ruling keeps being quoted")
        rate, cap = priced[rs.LEDGER_ARCHIVE_AGE_DAYS]
        assert rate == _WITNESS_RATE_B_PER_DAY, (
            f"{label} grows at {rate:,} B/day; the committed ledger copy gives "
            f"{_WITNESS_RATE_B_PER_DAY:,}")
        assert rate * rs.LEDGER_ARCHIVE_AGE_DAYS == cap, (
            f"{label}: {rate:,} x {rs.LEDGER_ARCHIVE_AGE_DAYS} != {cap:,}")
        assert low <= cap <= high, (
            f"{label}: a {rs.LEDGER_ARCHIVE_AGE_DAYS}-day window steady-states at {cap:,} "
            f"bytes, outside the {low:,}..{high:,} band the cold cycle is calibrated on. The "
            "window is chosen to land in that band; a prose figure outside it is describing a "
            "window nobody chose")
        assert cap < ceiling / 2, (
            f"{label}: {cap:,} bytes is not comfortably under the {ceiling:,}-byte decode "
            f"cache ceiling (`state.py`), which is the bound this store was given a window "
            "for in the first place")
        stated_pct = re.search(r"(\d+(?:\.\d+)?)%\s*of", block)
        assert stated_pct is not None, f"{label} states no share of the ceiling"
        assert float(stated_pct.group(1)) == round(cap / ceiling * 100, 1), (
            f"{label} prints {stated_pct.group(1)}% of the ceiling; {cap:,} of {ceiling:,} is "
            f"{round(cap / ceiling * 100, 1)}%")
        assert re.search(r"\d(?:\.\d+)?\s?MB", block) is None, (
            f"{label} prices something in MB. Every figure in these two blocks is a byte "
            "count arithmetic can check; an MB figure is the shape the retired 30-day claim "
            "took (`caps the live file near 60 MB`), and it is one a reader cannot verify")
        stale = re.search(r"30[- ]day[^.]*\d[\d,]{5,}", block)
        assert stale is None, (
            f"{label} still costs a 30-day window in bytes: `{stale.group(0)[:120]}` — the "
            "claim #2043 retired was that a 30-day window caps the live file near 60 MB")
        assert (f"{rs.LEDGER_ARCHIVE_AGE_DAYS}-day" in block
                or f"{rs.LEDGER_ARCHIVE_AGE_DAYS} days" in block), (
            f"{label} never says the window it is describing is "
            f"{rs.LEDGER_ARCHIVE_AGE_DAYS} days, so its arithmetic has no stated subject")

    # The operator's copy of the same sentence: the skill's store-thirteen row is what the
    # weekly job reads, and it carried the retired ruling too — ">30d", "~60 MB", and a
    # date after which `0 archived` would stop being the expected line. A retraction that
    # moves the script and not the skill leaves the alarm printed where the operator looks
    # for the number, which is the shape this corpus keeps hitting (#1464's `~940s` row was
    # the same defect one store over).
    skill = rs.vault_root() / "skills" / "retention-sweep" / "SKILL.md"
    if skill.is_file():
        row = next((ln for ln in skill.read_text(encoding="utf-8").splitlines()
                    if ln.startswith("| `~/.local/state/lloyd-automod/promotions.jsonl`")),
                   None)
        assert row is not None, (
            "the skill's table no longer has a row for this store, so nothing here can say "
            "what the weekly job is told it does")
        assert f">{rs.LEDGER_ARCHIVE_AGE_DAYS}d" in row, (
            f"the skill's row does not carry the shipped window: {row[:120]}")
        assert "60 MB" not in row, (
            "the skill still prices the retired 30-day window at ~60 MB")
        assert re.search(r"until ~\d{4}-", row) is None, (
            "the skill still dates the day this store would start moving rows. The claim was "
            "true of a 30-day window on a ledger younger than it; #2043 shortened the window, "
            "and a dated all-clear is the one prose figure that goes false with nobody "
            "editing it")




# --------------------------------------------------------------------------------------
# Store fourteen: ~/lloyd-data/supply-chain/provenance.jsonl (backlog #2225).
#
# The store is the install-provenance journal: `app/harness/supply_chain.py` appends one
# folded row per UNATTENDED install decision and has never removed one, while
# `scripts/automod/scorecard.py::_provenance` opens the file and parses EVERY line on
# every run to fill report row 17, then drops each row older than `compute`'s own
# 7.0-day window. So the reader pays for the whole file to answer a question about the
# last week of it.
#
# The shape is store thirteen's (`promotions.jsonl`), with two differences that are the
# whole reason it is a separate store rather than a second call: there is no
# `board_health()` here to keep neutral, so the thing standing between a fold and a lost
# decision is a window WIDER than the reader's (30 > 7), and there is no per-round
# "newest row" to protect — the reader's window does that job for the whole file at once.
#
# The rows here are written in the writer's own shape (`json.dumps(row, sort_keys=True)`
# plus a newline, `at` from `datetime.now(timezone.utc).isoformat()`), because the byte
# pair every clause below asserts is a pair over those bytes: a fixture written with
# `json.dump(row, f, indent=2)` would prove the rule about a file nobody writes.
# --------------------------------------------------------------------------------------


def _prov_at(now: float, days_ago: float) -> str:
    """An `at` stamp `days_ago` before `now`, in the writer's exact ISO form."""
    from datetime import datetime as _dt, timezone as _tz
    return _dt.fromtimestamp(now - days_ago * 86400, _tz.utc).isoformat()


def _prov_line(now: float, days_ago: float, *, session: str = "sess-a",
               name: str = "requests", outcome: str = "declared",
               command: str = "pip install requests") -> bytes:
    """One journal line the writer itself could have written, as BYTES."""
    row = {"at": _prov_at(now, days_ago), "session": session,
           "session_class": "unattended", "command": command,
           "names": [{"name": name, "outcome": outcome, "count": 1}]}
    return (json.dumps(row, sort_keys=True) + "\n").encode("utf-8")


def _prov_line_with(**fields) -> bytes:
    """A journal line with `at` (or anything else) set to an arbitrary value.

    Used by the undated cases: the value goes in verbatim, so `"at": "yesterday"` is the
    unparseable stamp and omitting `at` entirely is the missing one.
    """
    row = {"session": "sess-a", "session_class": "unattended",
           "command": "pip install requests",
           "names": [{"name": "requests", "outcome": "declared", "count": 1}]}
    row.update(fields)
    return (json.dumps(row, sort_keys=True) + "\n").encode("utf-8")


def _plant_journal(rs, *lines: bytes) -> Path:
    """Write `lines` as the redirected journal and return its path."""
    journal = Path(rs.PROVENANCE_JOURNAL)
    journal.parent.mkdir(parents=True, exist_ok=True)
    journal.write_bytes(b"".join(lines))
    return journal


def _dir_bytes(dir: Path) -> dict[str, bytes]:
    """Every file under `dir` by name, with its bytes — the byte-for-byte witness."""
    return {p.name: p.read_bytes() for p in sorted(dir.iterdir()) if p.is_file()}


def _archive_name(month: str) -> str:
    return f"{_RS_PROVENANCE_PREFIX}{month}.jsonl.gz"


_RS_PROVENANCE_PREFIX = "provenance-archive-"


def _utc_month(now: float, days_ago: float) -> str:
    """The UTC month of a stamp `days_ago` before `now` — the bucket key, derived."""
    return time.strftime("%Y%m", time.gmtime(now - days_ago * 86400))


def test_provenance_rows_past_the_window_archive_into_their_month_and_younger_keep_their_bytes(rs):
    """Clause 1: a row older than PROVENANCE_ARCHIVE_AGE_DAYS leaves the live file for
    `provenance-archive-<that row's UTC month>.jsonl.gz` beside it, and the rows inside
    the window keep their EXACT bytes.

    Three rows, two months apart, one in window. The two archived stamps land in
    different UTC months on purpose: the bucket is the ROW's month, not the month the
    sweep ran in, and one bucket would pass a rung that filed every row under `now`. The
    in-window row is compared byte for byte against the exact line that went in, which is
    the only comparison that says the fold re-emits the writer's own bytes rather than
    re-serialising the parsed row (a `sort_keys` round-trip would otherwise rewrite key
    order, spacing and float formatting and still look like a pass).
    """
    now = time.time()
    old_jul = _prov_line(now, 90.0, session="sess-jul", name="numpy")
    old_aug = _prov_line(now, 45.0, session="sess-aug", name="pandas")
    young = _prov_line(now, 2.0, session="sess-now", name="scipy")
    journal = _plant_journal(rs, old_jul, old_aug, young)

    out = rs.sweep_provenance_journal(True, now, journal=journal)

    assert out["moved"] == 2, out
    assert out["refused"] is None, out
    assert journal.read_bytes() == young, (
        "the in-window row did not survive the fold byte for byte — the store must "
        f"re-emit the writer's line, not a re-serialisation of it: {journal.read_bytes()!r}")

    months = sorted({_utc_month(now, 90.0), _utc_month(now, 45.0)})
    assert months[0] != months[1], "the fixture's two archived rows share a month"
    for month, line in zip(months, (old_jul, old_aug)):
        target = journal.parent / _archive_name(month)
        assert target.is_file(), f"no archive for {month}: {sorted(os.listdir(journal.parent))}"
        assert gzip.decompress(target.read_bytes()) == line, (
            f"{line[:40]!r} is not the byte line stored in {target.name}")
    assert _archive_name(_utc_month(now, 0.0)) not in os.listdir(journal.parent), (
        "the fold created an archive bucket for the in-window row's month")


def test_a_provenance_trim_leaves_the_journal_in_place_and_the_scorecard_still_reads_it(rs):
    """Clause 2: `--apply` never unlinks the live journal, and every archived row is
    readable back out of its month's gzip.

    The process boundary this node is across: the sweep rewrites a file that
    `scripts/automod/scorecard.py` renders. Row 17's `recorded` flag is
    `path.exists()` (scorecard.py:729), so an `unlink` here is not a smaller number on
    the card — it flips a documented store from "20 decisions" to the
    `no journal yet` branch scorecard.py:1187 prints for an ABSENT file, and the card
    then reports a machine with no journal at all. So the node reads the REAL reader: it
    calls `scorecard._provenance` over the trimmed file and renders row 17 through
    `scorecard._render_provenance`, the same function the card prints.

    Read-back out of the gzip is the other half of "recoverable": the archived row has to
    come out byte for byte, or the fold is a delete with extra steps.
    """
    from scripts.automod import scorecard as SC

    now = time.time()
    old = _prov_line(now, 40.0, session="sess-old", name="numpy")
    young_a = _prov_line(now, 3.0, session="sess-a", name="requests")
    young_b = _prov_line(now, 1.0, session="sess-b", name="pandas")
    journal = _plant_journal(rs, old, young_a, young_b)

    out = rs.sweep_provenance_journal(True, now, journal=journal)

    assert out["moved"] == 1 and out["archived"] == 1, out
    assert journal.is_file(), (
        "the trim removed the live journal: row 17 would print `no journal yet` for a "
        "machine whose journal merely got shorter")
    assert journal.stat().st_size > 0, "the trim left an empty file where a journal was"
    assert gzip.decompress(
        (journal.parent / _archive_name(_utc_month(now, 40.0))).read_bytes()) == old

    d = SC._provenance(journal, now - 7 * 86400)
    assert d["recorded"] is True, d
    assert d["rows"] == 2 and d["decisions"] == 2, d
    rendered = SC._render_provenance({"install_provenance": d})
    assert "no journal yet" not in rendered, rendered
    assert "| 17 | install provenance | 2 |" in rendered, rendered


def test_a_dry_run_reports_the_provenance_store_and_leaves_every_byte(rs, capsys,
                                                                     monkeypatch):
    """Clause 3: without `--apply` the sweep prints a line naming this store, its 30-day
    window and the count it would archive, and changes not one byte.

    Run through `main()` rather than the rung, because the clause is about the line an
    operator approves `--apply` from. Byte-identity is taken over the whole store
    directory — live journal and every archive — and a PRE-EXISTING archive is planted so
    "changed nothing" cannot be vacuously true of a directory that held nothing.
    """
    now = time.time()
    old = _prov_line(now, 40.0, session="sess-old", name="numpy")
    young = _prov_line(now, 2.0, session="sess-new", name="scipy")
    journal = _plant_journal(rs, old, young)
    preexisting = journal.parent / _archive_name("199912")
    preexisting.write_bytes(gzip.compress(b"an archive from elsewhere\n"))
    before = _dir_bytes(journal.parent)

    monkeypatch.setattr("sys.argv", ["retention-sweep.py"])
    assert rs.main() == 0
    dry = capsys.readouterr().out
    dry_line = _store_line(dry, "provenance journal")

    assert f">{rs.PROVENANCE_ARCHIVE_AGE_DAYS}d" in dry_line, dry_line
    assert ": 1 would archive (" in dry_line, (
        f"the dry run must name the count it would archive, in the field that holds "
        f"it — not beside one that could be a byte figure: {dry_line!r}")
    assert "would archive" in dry_line, (
        f"a dry run that says a row was archived when nothing was written is the line an "
        f"operator cannot compare against the run they approve: {dry_line!r}")
    assert _dir_bytes(journal.parent) == before, (
        "the dry run wrote to the store — journal and archives must be byte-identical")

    monkeypatch.setattr("sys.argv", ["retention-sweep.py", "--apply"])
    assert rs.main() == 0
    applied = capsys.readouterr().out
    applied_line = _store_line(applied, "provenance journal")
    assert ": 1 archived (" in applied_line, (
        f"the apply line must state the count it archived in that field, not merely "
        f"contain the digit somewhere among the byte figures: {applied_line!r}")
    assert journal.read_bytes() == young, journal.read_bytes()


def test_a_provenance_row_with_no_parseable_at_is_kept_and_counted_apart(rs, capsys,
                                                                        monkeypatch):
    """Clause 4: a row whose `at` is missing or unparseable is NEVER archived — it stays
    in the live file and gets its own named bucket on the report line.

    The bucket is the point. #1975's round finding on the ledger store was a file called
    `promotions-archive-None.jsonl.gz`: the month key came off a stamp the row did not
    have, so an undated row was filed under the literal string `None`. Here the month key
    is only ever computed from a stamp the rung has already proven exists, and this node
    proves it twice over: by listing the directory for anything that is not
    `provenance-archive-<six digits>.jsonl.gz`, and by the bucket count itself.

    A row the rung cannot parse at all counts as undated too, which is the same rule
    stated from the other side: a line with no readable age is a line with no age. It is
    never deleted either, so an undated row is outside this store's bound entirely: the
    30-day window never applies to it and it stays in the live file for as long as the
    journal exists. That is the cost of the rule, and the cheaper one — the alternative is a
    delete justified by a field the row does not have.
    """
    now = time.time()
    old = _prov_line(now, 40.0, session="sess-old", name="numpy")
    no_at = _prov_line_with(session="sess-no-at", command="pip install a")
    bad_at = _prov_line_with(at="yesterday", session="sess-bad",
                             command="pip install b")
    not_json = b'{"at": "2026-01-01T00:00:00+00:00", "names": [\n'
    young = _prov_line(now, 2.0, session="sess-new", name="scipy")
    journal = _plant_journal(rs, old, no_at, bad_at, not_json, young)

    monkeypatch.setattr("sys.argv", ["retention-sweep.py"])
    assert rs.main() == 0
    line = _store_line(capsys.readouterr().out, "provenance journal")
    assert "3 undated row(s) kept" in line, (
        f"the three undated rows are not named as their own bucket, with their count "
        f"bound to that bucket: {line!r}")
    assert ": 1 would archive (" in line, (
        f"the archived count vanished beside the undated bucket: {line!r}")

    monkeypatch.setattr("sys.argv", ["retention-sweep.py", "--apply"])
    assert rs.main() == 0
    line = _store_line(capsys.readouterr().out, "provenance journal")
    assert "3 undated row(s) kept" in line, (
        f"the undated bucket lost its count on the apply line: {line!r}")
    assert ": 1 archived (" in line, (
        f"the apply line lost the count it archived beside the undated bucket: {line!r}")

    kept = journal.read_bytes()
    assert kept == no_at + bad_at + not_json + young, (
        "an undated row was rewritten or removed; the live file must keep the bytes it "
        f"cannot date: {kept!r}")
    strays = [n for n in os.listdir(journal.parent)
              if n.startswith(_RS_PROVENANCE_PREFIX)
              and re.fullmatch(r"provenance-archive-\d{6}\.jsonl\.gz", n) is None]
    assert not strays, f"an archive named off a stamp the row did not have: {strays}"
    assert (journal.parent / "provenance-archive-None.jsonl.gz").is_file() is False
    assert gzip.decompress(
        (journal.parent / _archive_name(_utc_month(now, 40.0))).read_bytes()) == old


def test_the_provenance_window_is_30_days_and_outlives_the_scorecard_window(rs):
    """The window is 30, uniform with the sweep's other file stores, and wider than the
    window of the only reader — which is the whole safety argument for this store.

    Store thirteen needs a per-row rule ("each round's newest row never archives")
    because its 14-day window reaches inside what two other rungs read. This store has no
    such rule, and can only get away with that while its window is strictly greater than
    `scorecard.compute`'s: a fold at 5 days would move rows row 17 is about to count and
    silently zero the store it exists to bound. The default is READ from
    `inspect.signature(SC.compute)`, not typed, so a re-windowed scorecard reddens this
    node instead of leaving the comment that names 7.0 as a stale claim.
    """
    from scripts.automod import scorecard as SC

    reader_days = inspect.signature(SC.compute).parameters["since_days"].default
    assert rs.PROVENANCE_ARCHIVE_AGE_DAYS > reader_days, (
        f"a {rs.PROVENANCE_ARCHIVE_AGE_DAYS}d window reaches inside the {reader_days}d "
        "window `scorecard.compute` counts row 17 over: archiving would zero the reader")
    assert rs.PROVENANCE_ARCHIVE_AGE_DAYS == 30, rs.PROVENANCE_ARCHIVE_AGE_DAYS
    assert rs.PROVENANCE_ARCHIVE_AGE_DAYS == rs.TASK_LOG_MAX_AGE_DAYS, (
        "the window is no longer the sweep's uniform 30-day file horizon, and the "
        "comment above still says it is")


def test_the_provenance_store_prose_quotes_the_measured_post_fold_figures(rs):
    """The store's own comment carries the measured numbers, and not the dead ones.

    `644f9183` folded the writer's `-r <file>` expansion and landed 2026-10-01T14:51:53Z;
    the journal's newest row is 2026-10-01T05:03:34.157418+00:00, so the file has grown
    by ZERO rows in the 3.74 days between that landing and the 2026-10-05T08:50Z
    measurement, and a post-fold row costs ~154 bytes. The item's "~10 KB per 4.5 days"
    is quoted nowhere in this tree: it divides nothing (the file's own rows span 13.5
    hours), and a constant whose comment prices a flood that does not exist is the
    sentence that gets the window widened later.

    Asserted against the shipped source rather than the imported module, because what is
    under test is the prose a human reads at the constant.
    """
    text = _SCRIPT.read_text(encoding="utf-8")
    start = text.index("# ── 14.")
    section = text[start:text.index("def main() -> int:", start)]
    assert "0 rows" in section and "3.74" in section, (
        "the store comment must carry the measured post-fold growth (0 rows in 3.74 days)")
    assert "154" in section, "the store comment must carry the ~154 B per decision figure"
    assert "4.5" not in section and "10 KB" not in section, (
        "the store comment quotes the item's dead ~10 KB / 4.5-day figure")


def test_a_provenance_row_appended_under_the_fold_survives_the_rename(rs):
    """The seam the writer creates: `_journal_decision` appends with no lock while the
    fold is building its replacement file, and `os.replace` is unconditional.

    Store thirteen hit this with `state.append_event` at ~2.3 appends a minute and lost
    nothing only because `_rewrite_live_ledger` re-reads the tail since its snapshot and
    refuses to rename while the file will not hold still. This store reuses that rename
    for the same reason — a dispatch can journal a decision mid-fold — and the node proves
    the reuse is real: the row appended between attempts is still in the live file, still
    byte-identical, and NOT in the archive (it is minutes old, so it is not a candidate,
    and a graft that archived it would be a fold deciding the age of a row it never read).

    What it can reach is the helper's own window and nothing wider: `on_attempt` fires at
    retention-sweep.py:1816, strictly after the helper fixes `seen = read_bytes` at :1798,
    so a row injected here is grafted whatever the caller passed as that snapshot's end.
    That argument is a separate decision, and
    `test_a_provenance_row_appended_during_the_archive_loop_is_not_stepped_over` below is
    the node that can see it.
    """
    now = time.time()
    old = _prov_line(now, 40.0, session="sess-old", name="numpy")
    young = _prov_line(now, 2.0, session="sess-new", name="scipy")
    journal = _plant_journal(rs, old, young)
    late = _prov_line(now, 0.0, session="sess-late", name="urllib3")

    def append_mid_fold(attempt: int) -> None:
        # Once, on the first attempt: a dispatch that journals while the fold is building
        # its file lands a row and then stops. An appender that never stops is store
        # thirteen's case — five attempts, then a refusal that leaves the file alone.
        if attempt == 0:
            with journal.open("ab") as fh:
                fh.write(late)

    out = rs.sweep_provenance_journal(True, now, journal=journal,
                                      on_attempt=append_mid_fold)

    assert out["refused"] is None, out
    assert out["moved"] == 1, out
    assert journal.read_bytes() == young + late, (
        "a decision journalled while the fold ran was renamed out of existence: "
        f"{journal.read_bytes()!r}")
    assert late not in gzip.decompress(
        (journal.parent / _archive_name(_utc_month(now, 40.0))).read_bytes())


def test_a_provenance_row_appended_during_the_archive_loop_is_not_stepped_over(rs, monkeypatch):
    """The caller's half of the same seam: a decision journalled while the gzip loop is
    still running must survive, because the fold's snapshot ends where its READ ended.

    This is the window the node above cannot reach. `_archive_append` runs at
    retention-sweep.py:2141, the snapshot `raw` was read at :2104, and the gap between them
    is seconds of gzip while `supply_chain._journal_decision` appends to the same file from
    another process under no lock. What closes the gap is the third argument to
    `_rewrite_live_ledger`: store thirteen passes `len(raw)`, its own snapshot's end
    (:1961), and store fourteen must pass the same. Hand it `read_size()` — the file's
    CURRENT length, re-evaluated after that loop — and `seen = read_bytes` (:1798) starts
    past any row that landed during it, so the row sits in neither `body` nor `appended`
    and `os.replace` renames it out of the live journal while the run prints `1 archived`
    with `refused: None`. Lost from BOTH files: an archive only ever receives rows the fold
    already aged, so nothing on disk holds that decision afterwards.

    Asserted as the invariant the race can never hold: every row the fold read is either in
    the archive or in the live journal, byte for byte, and the live journal is the aged row
    absent from it plus the late row's exact bytes — not a re-serialised approximation.
    """
    now = time.time()
    old = _prov_line(now, 40.0, session="sess-old", name="numpy")
    young = _prov_line(now, 2.0, session="sess-new", name="scipy")
    journal = _plant_journal(rs, old, young)
    late = _prov_line(now, 0.0, session="sess-mid-loop", name="urllib3")

    real_append = rs._archive_append
    entered = {"done": False}

    def append_during_the_fold(target, lines):
        # One row, landing inside the loop that builds the archives and strictly BEFORE
        # `_rewrite_live_ledger` is called — the position the `on_attempt` hook cannot
        # occupy, because that hook fires inside the helper, after `seen` is fixed.
        if not entered["done"]:
            entered["done"] = True
            with journal.open("ab") as fh:
                fh.write(late)
        return real_append(target, lines)

    monkeypatch.setattr(rs, "_archive_append", append_during_the_fold)

    out = rs.sweep_provenance_journal(True, now, journal=journal)

    assert entered["done"], "the fold never entered the archive loop, so this proved nothing"
    assert out["refused"] is None, out
    assert out["moved"] == 1, out
    live = journal.read_bytes()
    archived = gzip.decompress(
        (journal.parent / _archive_name(_utc_month(now, 40.0))).read_bytes())
    assert live == young + late, (
        "a decision journalled while the archives were being built was stepped over by a "
        f"snapshot that had already moved past it: the live journal is {live!r}, which "
        "holds neither the late row nor a copy of it, and an archive only ever receives "
        f"rows the fold aged, so the decision is gone from the store: archived="
        f"{archived!r}")
    assert old in archived, f"the aged row did not reach its archive: {archived!r}"
    assert late not in archived, (
        "the mid-loop row is minutes old: a fold that archives a row it never aged is "
        "deciding the age of bytes it never read")


def test_the_store_bounds_the_file_the_writer_writes():
    """The seam between the two programs: the sweep's journal path is the writer's.

    `retention-sweep.py` is a standalone script cron runs with no venv, so it spells the
    journal's directory out rather than importing `app.harness.supply_chain` — which means
    the two spellings can disagree, and the disagreement is silent in the direction that
    matters: a sweep pointed at a path the writer never writes reports `no journal`,
    bounds nothing, and still prints a store line saying it looked. The constants are read
    off a freshly-loaded copy of the script (the `rs` fixture redirects the module-level
    paths into `tmp_path`, which is right for every other node here and wrong for this
    one), with the writer's own cache-dir override cleared so the comparison is between
    the two DEFAULT resolutions.
    """
    from app.harness import supply_chain as SC

    spec = importlib.util.spec_from_file_location("retention_sweep_pristine", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    assert mod.PROVENANCE_JOURNAL_NAME == SC.PROVENANCE_JOURNAL_NAME
    saved = os.environ.pop("LLOYD_SUPPLY_CHAIN_CACHE_DIR", None)
    try:
        assert mod.PROVENANCE_JOURNAL == SC.provenance_journal_path(), (
            f"the sweep bounds {mod.PROVENANCE_JOURNAL} while the writer appends to "
            f"{SC.provenance_journal_path()}: the store would report `no journal` "
            "forever and nobody would notice")
    finally:
        if saved is not None:
            os.environ["LLOYD_SUPPLY_CHAIN_CACHE_DIR"] = saved


def test_the_committed_provenance_witness_reproduces_the_quoted_report(rs):
    """Clause 5: the quoted figures come out of bytes with history behind them.

    `backlog/data/provenance.jsonl` in the vault is a byte-for-byte copy of the live
    journal at extract time, in the same place and for the same reason as
    `backlog/data/denials.jsonl` (#2190) and the promotions ledger copy (#1975): the
    store being bounded is a file on a disk this very sweep is reclaiming bytes from, so a
    report that quotes "36 rows / 2,191 entries / 212,202 bytes" has to be re-derivable by
    anybody from a committed file rather than from a sentence. The re-derivation is
    `wc -l < backlog/data/provenance.jsonl` = 36, and this node runs it in Python over the
    committed bytes so a silent truncation of the copy reddens something.

    The report is asserted twice, and the second time is the one that matters for the
    store: the rows in the witness are only ~4 days old, so at the shipped 30-day window
    today's pass archives none of them — the claim that the fold would shelf all 36 rows
    and all 2,191 entries has to be evaluated with `now` pinned past the window, because a
    test that used `time.time()` would pass at 0 rows today and silently stop meaning
    anything the week the rows turn 30.
    """
    from datetime import datetime, timezone
    from tests.board_presence import vault_root

    witness = vault_root() / "backlog" / "data" / "provenance.jsonl"
    assert witness.is_file(), (
        f"clause 5 has no bytes to re-derive from: {witness} does not exist. It is a copy "
        "of the live journal (`cp ~/lloyd-data/supply-chain/provenance.jsonl "
        "~/obsidian/backlog/data/provenance.jsonl`) and the only history the quoted figures "
        "have, so this node failing on a missing copy is the clause, not the environment")
    raw = witness.read_bytes()
    lines = raw.splitlines(keepends=True)
    assert len(lines) == 36, f"the committed witness has {len(lines)} rows, not 36"
    assert len(raw) == 212202, f"the committed witness is {len(raw)} bytes, not 212,202"
    entries = sum(len(json.loads(ln).get("names", [])) for ln in lines)
    assert entries == 2191, f"the committed witness carries {entries} entries, not 2,191"
    ages = [rs._iso_seconds(json.loads(ln)["at"]) for ln in lines]
    assert None not in ages, "every witness row must carry a parseable `at`"
    newest = max(ages)

    # The measurement moment from the store's own comment: 2026-10-05T08:50Z. Nothing is
    # 30 days old there, which is why `0 archived` is the expected line today.
    measured = datetime(2026, 10, 5, 8, 50, tzinfo=timezone.utc).timestamp()
    dry = rs.sweep_provenance_journal(False, measured, journal=witness)
    assert dry["moved"] == 0 and dry["undated"] == 0, dry
    assert "0 would archive" in rs._provenance_line(dry), rs._provenance_line(dry)

    # Thirty-one days after the NEWEST row, the whole file is past the window: 36 rows,
    # all 2,191 entries, and not one undated row — the volume the fold exists to shelf.
    later = newest + 31 * 86400
    out = rs.sweep_provenance_journal(False, later, journal=witness)
    assert out["moved"] == 36 and out["undated"] == 0, out
    assert out["bytes"] == len(raw), (
        "with every row past the window the byte count the line reports must be the whole "
        f"file: {out['bytes']} of {len(raw)}")



# ── store 15: the spoken-turn latency rows (#2273) ──────────────────────────
#
# `<data root>/voice/turns.jsonl` is the store #2273 created so a voice latency claim
# has a denominator: one row per spoken reply, appended by the LiveKit worker through
# `app.voice_turns.append_turn`, read whole by `scripts/maintenance/voice_turn_trend.py`
# every night. Two things make it this sweep's problem rather than a file: a reader that
# parses the entire history to answer a question about the last stretch of it, and a row
# that must be aged by its OWN stamp, because mtime on an append-only file is the age of
# the newest turn in it and would make every row as young as tonight's.

#: The measured fill rate, from `~/lloyd-data/logs/lloyd-agent-worker.log` on
#: 2026-10-06: 8 `[latency]` lines over 2026-09-22 → 2026-10-05 (13 days). The trend's
#: verdict floor is 30 rows, so this is the number the window is measured against — see
#: `test_the_window_outlives_the_readers_floor_at_the_measured_fill_rate`.
_TURNS_ROWS_PER_DAY = 8 / 13


def _turn_row(days_ago: float, *, turn_id: str = "a1b2c3d4e5f6", label: str = "voice",
              epoch="default", at="default", now: float | None = None):
    """One row as `app.voice_turns.turn_row()` builds it from a timeline.

    The field set is the worker's (`ReplySpeaker._turn_row`), assembled here without
    importing LiveKit. The sweep only reads `epoch` and `at`, but the age it reads has to
    be the age the real writer emits — otherwise a row-format change turns this store's
    window into a no-op that still prints a number.

    `days_ago` ages from the wall clock, or from `now` when a caller passes one. A node
    that asserts WHICH archive bucket a row lands in has to pass the same instant it
    passes to the sweep, because `sweep_voice_turns` takes `now` as an argument and the
    bucket is a calendar month: two ages that are in different months today are in the
    same month on another day, and the node then reds on a commit that changed nothing.
    """
    row = {"v": 1, "turn_id": turn_id, "room": "lloyd-20261006_063000",
           "interrupted": False, "queued_behind": False, "tools_ran": True,
           "spoken_chars": 212, "capped": False, "label": label,
           "stages": {"speech_end": 0.0, "vad_close": 0.137, "asr_done": 0.274,
                      "inject_sent": 0.411, "first_delta": 0.548,
                      "first_clause": 0.685, "first_tts_byte": 0.822,
                      "first_pushed": 0.959, "first_played": 0.05},
           "eos_to_audio": 1.009, "max_gap_s": 6.0}
    if epoch == "default":
        row["epoch"] = (time.time() if now is None else now) - days_ago * 86400
    elif epoch is not None:
        row["epoch"] = epoch
    if at == "default":
        row["at"] = "2026-10-06T06:30:00.500Z"
    elif at is not None:
        row["at"] = at
    return row


def _seed_turn_rows(path: Path, rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _gz_lines(path: Path) -> list[str]:
    return gzip.open(path, "rt").read().splitlines()


def _turn_line(stdout: str) -> str:
    lines = [ln for ln in stdout.splitlines() if "voice turn rows" in ln]
    assert len(lines) == 1, f"expected exactly one turn-store line, got {lines}"
    return lines[0]


def test_turn_rows_past_the_window_archive_into_their_month_and_younger_keep_their_bytes(
        rs):
    path = rs.VOICE_TURNS_FILE
    # Aged from the instant `_turn_row` stamps into `at`, not from the wall clock. The
    # bucket a row archives into is a CALENDAR month of its own stamp, so "120 days ago"
    # and "95 days ago" sit in different months only for some values of today: measured
    # from the real clock on 2026-10-29 they are 2026-07-01 and 2026-07-26 — one month,
    # one bucket, both rows in one file, and this node reds on any commit at all. The
    # sweep takes `now` as an argument, so the fixture passes it the instant it aged
    # from, which also makes the row's two stamps agree: a real writer emits an `epoch`
    # and an `at` for the same instant, and the wall-clock version did not.
    now = rs._iso_seconds("2026-10-06T06:30:00.500Z")
    old1, old2, fresh = (_turn_row(120, now=now), _turn_row(95, now=now),
                         _turn_row(1, now=now))
    _seed_turn_rows(path, [old1, old2, fresh])
    before = len(path.read_bytes())
    m1 = time.strftime("%Y%m", time.gmtime(old1["epoch"]))
    m2 = time.strftime("%Y%m", time.gmtime(old2["epoch"]))
    assert m1 != m2, (
        f"both aged rows fall in bucket {m1}, so the two archive assertions below cannot "
        "tell the months apart — age the rows from instants in different calendar "
        "months before reading a two-row bucket as a sweep bug")

    out = rs.sweep_voice_turns(True, now, path=path)
    assert out["moved"] == 2 and out["archived"] == 2 and out["undated"] == 0
    assert out["before"] == before and out["after"] == len(json.dumps(fresh) + "\n"), \
        "the line reports both sizes, so an operator can see what the pass cost"
    assert out["bytes"] == len(json.dumps(old1)) + len(json.dumps(old2)) + 2
    # The rows leave the live file and arrive in the archive byte for byte, bucketed by
    # the month of their OWN stamps.
    assert [json.loads(ln) for ln in _gz_lines(path.parent / f"turns-archive-{m1}.jsonl.gz")] == [old1]
    assert [json.loads(ln) for ln in _gz_lines(path.parent / f"turns-archive-{m2}.jsonl.gz")] == [old2]
    assert path.read_text(encoding="utf-8") == json.dumps(fresh) + "\n"


def test_a_dry_run_reports_the_turn_store_and_leaves_every_byte(rs, capsys, monkeypatch):
    path = rs.VOICE_TURNS_FILE
    _seed_turn_rows(path, [_turn_row(120), _turn_row(1)])
    before = path.read_bytes()
    monkeypatch.setattr("sys.argv", ["retention-sweep.py"])
    assert rs.main() == 0
    assert "1 would archive" in _turn_line(capsys.readouterr().out)
    assert path.read_bytes() == before
    assert not list(path.parent.glob("turns-archive-*.jsonl.gz")), \
        "a dry run archives nothing: no row has left the box, so none is gone"


def test_the_turn_store_is_created_by_the_writer_never_by_the_sweep(rs, capsys,
                                                                    monkeypatch):
    # An absent store is a box that has not spoken yet — `voice_turns.read_rows` reads it
    # as `0 row(s)`, `append_turn` mkdirs on the first row — and a sweep that "helpfully"
    # created one would make a never-spoken machine look like an empty-but-used store.
    assert not rs.VOICE_TURNS_FILE.exists()
    for argv in (["retention-sweep.py"], ["retention-sweep.py", "--apply"]):
        monkeypatch.setattr("sys.argv", argv)
        assert rs.main() == 0
        assert "no store yet" in _turn_line(capsys.readouterr().out), argv
        assert not rs.VOICE_TURNS_FILE.exists(), argv


def test_an_undated_turn_line_is_kept_and_counted_apart(rs):
    # A write killed mid-append leaves exactly this line. Such a row has no age, and a
    # delete justified by a field the row does not have is a delete of a row nobody can
    # prove was old.
    path = rs.VOICE_TURNS_FILE
    old = _turn_row(200)
    _seed_turn_rows(path, [old, '{"v":1,"st', "[1,2,3]"])
    out = rs.sweep_voice_turns(True, time.time(), path=path)
    assert out["moved"] == 1 and out["undated"] == 2
    live = path.read_text(encoding="utf-8")
    assert json.dumps(old) not in live
    assert '"st' in live and "[1,2,3]" in live


def test_no_archive_is_written_when_every_turn_row_is_younger(rs):
    path = rs.VOICE_TURNS_FILE
    young = _turn_row(1)
    _seed_turn_rows(path, [young])
    out = rs.sweep_voice_turns(True, time.time(), path=path)
    assert out["moved"] == 0 and out["archived"] == 0
    assert path.read_bytes() == (json.dumps(young) + "\n").encode(), \
        "a young row's bytes are not rewritten by a pass that archives nothing"
    assert not list(path.parent.glob("turns-archive-*"))


def test_a_turn_row_stamped_only_in_iso_is_aged_by_that_stamp(rs):
    import datetime as dt
    path = rs.VOICE_TURNS_FILE
    old_at = (dt.datetime.now(dt.timezone.utc)
              - dt.timedelta(days=120)).isoformat(timespec="seconds").replace("+00:00", "Z")
    old = _turn_row(0, epoch=None, at=old_at)
    bogus = _turn_row(0, epoch=None, at="the night of the incident")
    _seed_turn_rows(path, [old, bogus])

    out = rs.sweep_voice_turns(True, time.time(), path=path)
    assert out["moved"] == 1, "the ISO half of the stamp is a real age"
    assert out["undated"] == 1, "an unparseable stamp is no age, and the row is kept"
    assert json.dumps(bogus) in path.read_text(encoding="utf-8")


def test_the_sweep_prints_a_turn_line_in_both_modes(rs, capsys, monkeypatch):
    path = rs.VOICE_TURNS_FILE
    _seed_turn_rows(path, [_turn_row(120), _turn_row(1)])
    monkeypatch.setattr("sys.argv", ["retention-sweep.py"])
    assert rs.main() == 0
    dry = _turn_line(capsys.readouterr().out)
    assert f">{rs.VOICE_TURNS_MAX_AGE_DAYS}d" in dry and "1 would archive" in dry
    assert "bytes live" in dry
    monkeypatch.setattr("sys.argv", ["retention-sweep.py", "--apply"])
    assert rs.main() == 0
    applied = _turn_line(capsys.readouterr().out)
    assert "1 archived" in applied and "would" not in applied


def test_the_window_outlives_the_readers_floor_at_the_measured_fill_rate(rs):
    # Why this store is NOT on the file stores' uniform 30 days. The reader withholds a
    # verdict below its own floor, so a window that caps the file under that number
    # bounds the store into a state where it can never be graded: a green report line
    # over a metric that is now permanently `abstain`.
    spec = importlib.util.spec_from_file_location(
        "voice_turn_trend",
        Path(__file__).resolve().parents[1] / "scripts" / "maintenance" / "voice_turn_trend.py")
    trend = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(trend)

    assert rs.VOICE_TURNS_MAX_AGE_DAYS == 90
    assert trend.MIN_ROWS_FOR_VERDICT == 30
    held = rs.VOICE_TURNS_MAX_AGE_DAYS * _TURNS_ROWS_PER_DAY
    assert held >= trend.MIN_ROWS_FOR_VERDICT, (
        f"a {rs.VOICE_TURNS_MAX_AGE_DAYS}-day window at the measured "
        f"{_TURNS_ROWS_PER_DAY:.2f} rows/day holds {held:.0f} rows — under the "
        f"{trend.MIN_ROWS_FOR_VERDICT} the reader needs, so the bound would starve it")
    assert rs.VOICE_TURNS_MAX_AGE_DAYS < 365, "and it is still a bound"


def test_the_sweep_bounds_the_store_the_writer_writes_into(rs):
    # The one coupling that decides whether this store is bounded at all. Two spellings
    # of a path is how #1444 happened: a writer moved the corpus, the readers and the
    # bound stayed where they were, and the store read as bounded while nothing pruned
    # it. So the constant is BUILT FROM the writer's own resolver, not restated here.
    from app import voice_turns
    src = (Path(__file__).resolve().parents[1] / "scripts" / "groundskeeper"
           / "retention-sweep.py").read_text(encoding="utf-8")
    assert "VOICE_TURNS_FILE = _VOICE_TURNS_MODULE.turns_path(DATA_ROOT)" in src, \
        "the store is imported from the module that writes it, not spelled out here"
    assert rs._VOICE_TURNS_MODULE is voice_turns, \
        "the sweep and the writer hold one module, so one edit moves both"
    assert voice_turns.TURNS_RELATIVE == Path("voice") / "turns.jsonl"
    # Fed the same root, the writer's resolver and the fixture's redirect agree exactly:
    # the sweep's constant is `turns_path(DATA_ROOT)`, so this is the layout it prunes.
    root = rs.VOICE_TURNS_FILE.parent.parent
    assert voice_turns.turns_path(root) == rs.VOICE_TURNS_FILE


def test_a_row_the_writer_appended_is_a_row_the_sweep_can_age(rs):
    # End to end across the boundary the two programs actually share: the writer's own
    # `append_turn` (its real signature, into the sweep's own path), then the sweeper's
    # prune of what it wrote. A row format the sweeper cannot age would leave every other
    # node in this file still passing.
    from app import voice_turns
    assert voice_turns.append_turn(_turn_row(120, turn_id="w1"),
                                   path=rs.VOICE_TURNS_FILE) is True
    assert voice_turns.append_turn(_turn_row(1, turn_id="w2"),
                                   path=rs.VOICE_TURNS_FILE) is True
    out = rs.sweep_voice_turns(True, time.time(), path=rs.VOICE_TURNS_FILE)
    assert out["moved"] == 1 and out["undated"] == 0
    kept = [json.loads(ln)["turn_id"]
            for ln in rs.VOICE_TURNS_FILE.read_text(encoding="utf-8").splitlines()]
    assert kept == ["w2"]
    month = time.strftime("%Y%m", time.gmtime(time.time() - 120 * 86400))
    archived = [json.loads(ln)["turn_id"] for ln in _gz_lines(
        rs.VOICE_TURNS_FILE.parent / f"turns-archive-{month}.jsonl.gz")]
    assert archived == ["w1"]


def test_a_turn_row_written_during_the_archive_is_never_frozen_out(rs):
    """A row appended after the snapshot survives the rename — carried by the graft.

    Two byte-stable rows: the callback writes LIVE at attempt 0 and LIVE+LATE
    from attempt 1 on, so the rename settles at attempt 2 with a grafted tail
    of both. Stability is load-bearing: the size CAS in `_rewrite_live_ledger`
    renames only while the file's size still matches the tail it just read,
    and the first cut of this node called `_turn_row(0)` INSIDE the callback —
    a fresh `time.time()` whose `json.dumps` repr is 488 or 489 bytes by value
    — so every attempt changed the row's length, the CAS never settled, and
    the sweep's honest refusal failed this node on roughly 1 run in 7
    (measured: 2 of 15 at 086669ab). Nothing survives in `body` — the only
    seeded row is 120 d old and already archived — so both surviving rows are
    pure graft: drop the graft and the store ends empty, this node red naming
    ["LIVE", "LATE"]. `refused is None` pins the settle; the two-row list pins
    the carry, including a row that landed after the first refused rename.
    """
    path = rs.VOICE_TURNS_FILE
    _seed_turn_rows(path, [_turn_row(120)])
    before = path.read_bytes()
    live = (json.dumps(_turn_row(0, turn_id="LIVE")) + "\n").encode()
    late = (json.dumps(_turn_row(0, turn_id="LATE")) + "\n").encode()

    def append_during_build(attempt=None):
        path.write_bytes(before + live if attempt is None or attempt < 1
                         else before + live + late)

    assert rs.sweep_voice_turns(True, time.time(), path=path,
                                on_attempt=append_during_build)["refused"] is None
    assert [json.loads(ln)["turn_id"]
            for ln in path.read_text(encoding="utf-8").splitlines()] == ["LIVE", "LATE"], \
        "the turns spoken while the sweep ran must still be in the store"


def test_a_turn_row_is_small_enough_that_the_window_bounds_what_it_claims(rs):
    # The comment above store 15's constants says a row is ~600 bytes. The window's
    # reasoning is about the parse every reader pays, not the bytes, but the size is what
    # makes "this store is small" true, so it is re-derived here from a real row.
    line = json.dumps(_turn_row(1), separators=(",", ":"), default=str)
    assert 400 < len(line) < 900, len(line)
    assert 365 * _TURNS_ROWS_PER_DAY * len(line) < 200_000, \
        "unbounded, a year of rows is a parse every nightly run pays for"


# ---------------------------------------------------------------------------
# Store 16 — pytest's basetemp roots in /tmp (#2418). The only store here bounded
# on a COUNT, so most of what follows is about what a count does NOT look at: not
# mtime, not bytes, and not any name that is not `pytest-<digits>`.
# ---------------------------------------------------------------------------

def _pytest_line(stdout: str) -> str:
    lines = [ln for ln in stdout.splitlines() if "pytest tmp dirs" in ln]
    assert len(lines) == 1, f"expected exactly one pytest tmpdir store line, got {lines}"
    return lines[0]


def _seed_pytest_runs(root: Path, numbers) -> list[Path]:
    """Create `pytest-<n>` under `root`, two deep, and return them in the given order.

    The file inside each is what makes the inode figure on the store line a measured
    number: a root of bare directories would report 2 for two dirs because a dir counts
    itself and nothing else, and the node would pass while proving nothing about the
    count the operator is shown.
    """
    made = []
    for n in numbers:
        d = root / f"pytest-{n}"
        (d / "test_case0").mkdir(parents=True)
        (d / "test_case0" / "payload.txt").write_text("x")
        made.append(d)
    return made


def test_the_pytest_store_line_names_the_bound_and_the_count_it_acted_on_in_both_modes(
        rs, capsys, monkeypatch):
    """Clause 1 of #2418: one line, naming the store, printing the count it acted on, in
    dry run and apply alike.

    Both modes run the real `main()`, because the clause is about the report an operator
    reads before approving `--apply` and not about the rung's return value. The dry run is
    the one that must not lie: it says what it would collect, in the same words and the
    same positions, and the dirs are all still there when it says it.
    """
    bound = rs.PYTEST_TMP_MAX_DIRS
    seed = bound + 2
    made = _seed_pytest_runs(rs.PYTEST_TMP_ROOT, range(1, seed + 1))

    monkeypatch.setattr("sys.argv", ["retention-sweep.py"])
    assert rs.main() == 0
    dry = _pytest_line(capsys.readouterr().out)
    assert f"{seed - bound} would collect" in dry, dry
    assert f"{seed} run dir(s) present → {bound} kept" in dry, dry
    assert all(d.exists() for d in made), "a dry run deleted a run directory"

    monkeypatch.setattr("sys.argv", ["retention-sweep.py", "--apply"])
    assert rs.main() == 0
    applied = _pytest_line(capsys.readouterr().out)
    assert f"{seed - bound} collected" in applied, applied
    assert f"{seed} run dir(s) present → {bound} kept" in applied, applied
    assert not any(d.exists() for d in made[:seed - bound]), "the oldest survived --apply"
    assert all(d.exists() for d in made[seed - bound:]), "--apply collected past the bound"
    # Inodes, the unit the incident on this store was measured in: a line that named only
    # directories could not be compared against the `df -i /tmp` reading the alarm speaks.
    assert "inode(s) freed" in applied, applied
    assert "inode(s) to free" in dry, dry


def test_the_pytest_bound_collects_the_lowest_numbers_and_no_other_name_ever(rs):
    """Clause 2 of #2418: bound N, N+1 dirs, apply collects exactly the oldest (lowest
    number) leaving N — and touches nothing that is not a `pytest-<digits>` directory.

    The strays seeded beside the runs are the names that actually live in a basetemp root,
    not invented ones. `pytest-current` is pytest's own symlink to the newest run: a
    `pytest-*` glob selects it, and deleting it would break the very run the bound exists
    to protect, so it is seeded as a symlink into the newest dir and checked with
    `lexists` — a check written as `exists()` would follow the link and read as the store
    having deleted it. `pytest-abc` is what a hand-made basetemp looks like, and
    `pytest-9001` a plain FILE whose name parses: neither is a run, and a rung that
    reasoned from the name alone would `rmtree` the first and crash or misreport on the
    second.

    The newest run directory is asserted present at the end rather than only implied by
    the count: it is the one entry that could belong to a suite still writing, and "the
    bound never reaches the highest number" is the guarantee that makes a count bound safe
    to run at any hour.
    """
    bound = rs.PYTEST_TMP_MAX_DIRS
    root = rs.PYTEST_TMP_ROOT
    made = _seed_pytest_runs(root, range(1, bound + 2))          # N+1 runs
    current = root / "pytest-current"
    current.symlink_to(made[-1].name)
    (root / "pytest-abc").mkdir()
    (root / "scratch").mkdir()
    (root / "pytest-9001").write_text("not a run")

    out = rs.sweep_pytest_tmpdirs(True, root=root)

    assert out["seen"] == bound + 1, out
    assert out["collected"] == 1, out
    assert out["kept"] == bound, out
    assert out["other"] == 4, f"four stray names, counted apart: {out}"
    assert not made[0].exists(), "the oldest run dir was not collected"
    assert all(d.exists() for d in made[1:]), "collection went past the bound"
    assert made[-1].exists(), "the NEWEST run dir was collected"
    assert os.path.lexists(current), "pytest-current, the symlink to the live run, is gone"
    assert (root / "pytest-abc").is_dir() and (root / "scratch").is_dir()
    assert (root / "pytest-9001").is_file(), "a file named like a run was deleted"


def test_the_pytest_bound_is_a_count_so_no_age_ever_collects_a_dir(rs):
    """Clause 3 of #2418: the bound is directory count and not age, in both directions.

    First direction: `bound` dirs backdated to 400 days, apply run, and nothing is
    collected. Every other store in this file would have taken all of them, which is
    exactly why an age rule over this store was refused — the count of dirs is what the
    tmpfs is out of, and 16 dirs of any age fit.

    Second direction is the one an `assert collected == 1` cannot fake: the mtimes run the
    OTHER WAY from the numbers, so the lowest-numbered dir is the freshest on disk. If the
    rung ordered by mtime or by readdir order it would collect a different directory than
    the one it must. pytest numbers these dirs upward from the highest it finds, so the
    lowest number is the oldest RUN whatever the filesystem says about the inode.
    """
    bound = rs.PYTEST_TMP_MAX_DIRS
    root = rs.PYTEST_TMP_ROOT

    made = _seed_pytest_runs(root, range(1, bound + 1))
    for d in made:
        _backdate(d, 400)
    assert rs.sweep_pytest_tmpdirs(True, root=root) == {
        "apply": True, "present": True, "seen": bound, "collected": 0, "kept": bound,
        "other": 0, "freed": 0, "refused": None}, \
        "400-day-old dirs inside the bound must survive an apply run"
    assert all(d.exists() for d in made)

    root2 = root.parent / "reversed"
    made2 = _seed_pytest_runs(root2, range(1, bound + 2))
    for i, d in enumerate(reversed(made2)):      # newest number = oldest mtime
        _backdate(d, 400 - i)
    out = rs.sweep_pytest_tmpdirs(True, root=root2)
    assert out["collected"] == 1, out
    assert not made2[0].exists(), "collection followed mtime, not the number in the name"
    assert made2[-1].exists(), "the highest-numbered dir must never be a candidate"


def test_the_pytest_root_is_the_path_pytest_itself_writes_and_the_bound_outruns_the_worst_case(
        rs, tmp_path):
    """Two halves of the same store, each pinned against a source outside this diff.

    The root: `tempfile.gettempdir()` plus `getpass.getuser()`, asserted as two halves —
    the parent against `tempfile.gettempdir()` read here, and the directory NAME against
    a real pytest session's own basetemp root, produced by running pytest in a subprocess
    with `TMPDIR` pointed at a directory this test owns and reading where its `tmp_path`
    landed. That is the seam this store lives across: the sweep and the suite are separate
    processes and agree on nothing but a name, so a bound at a path pytest does not write
    would report a count and change nothing — the failure class this file's own guardrails
    are about, and the reason the assertion goes to pytest rather than to a restatement of
    the rule in this file.

    The bound: 16 is not a preference. `agent-services/guardian/tmpwatch.py` watches a
    tmpfs of 1,048,576 inodes, and #1010's closure measured 500,487 inodes across 27 stale
    runs — 18,537 a run — so the arithmetic below is that incident's own numbers asked
    whether 16 dirs of that density fit. They do, at 28.3% of the budget, where 27 of them
    is the 100% reading under which the production tree was deleted twice. A re-tuned
    constant that breaks that either reddens this node or has to change the incident's
    measurements to do it.
    """
    import getpass
    import tempfile

    built = rs._pytest_tmp_root()
    assert built.parent == Path(tempfile.gettempdir()), built
    user = getpass.getuser() or "unknown"
    assert built.name == f"pytest-of-{user}", built

    child_tmp = tmp_path / "child-tmp"
    child_tmp.mkdir()
    (tmp_path / "empty.ini").write_text("[pytest]\n")
    # The child writes where ITS basetemp root is to a path handed to it by name, so this
    # node never has to assume the answer to get at it: reading a file at a path built from
    # the expected directory name would only prove that name equals itself.
    rootfile = tmp_path / "ROOT"
    (tmp_path / "test_naming.py").write_text(
        "import os\n"
        "def test_names_its_root(tmp_path):\n"
        "    with open(os.environ['LLOYD_TEST_ROOTFILE'], 'w') as fh:\n"
        "        fh.write(str(tmp_path.parent.parent))\n")
    run = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                          "-c", str(tmp_path / "empty.ini"),
                          str(tmp_path / "test_naming.py")],
                         capture_output=True, text=True, cwd=str(tmp_path),
                         env=dict(os.environ, TMPDIR=str(child_tmp),
                                  LLOYD_TEST_ROOTFILE=str(rootfile)), timeout=300)
    assert run.returncode == 0, run.stdout[-2000:] + run.stderr[-2000:]
    child_root = rootfile.read_text()
    assert Path(child_root).name == built.name, (
        f"pytest's own basetemp root is {child_root!r}, which this store does not bound")
    assert Path(child_root).parent == child_tmp, (
        "pytest put its root somewhere other than $TMPDIR, so gettempdir() is not the "
        "rule the sweep should copy")

    incident_inodes, incident_runs = 500_487, 27
    tmpfs_inodes = 1_048_576
    per_run = incident_inodes / incident_runs
    assert rs.PYTEST_TMP_MAX_DIRS * per_run < tmpfs_inodes * 0.30, (
        f"{rs.PYTEST_TMP_MAX_DIRS} dirs at the density #1010 measured is "
        f"{rs.PYTEST_TMP_MAX_DIRS * per_run / tmpfs_inodes:.1%} of the tmpfs: above the "
        "headroom the two deletions of the production tree were caused by")
    assert rs.PYTEST_TMP_MAX_DIRS > 1, (
        "a bound of 1 would put the newest dir one collection away from being the oldest")


# ---------------------------------------------------------------------------
# Store 17: the tool-quality measurement rows — reported, never bounded (#2472).
# ---------------------------------------------------------------------------
#
# Every store above this block is pinned by what it deletes. This one is pinned by the
# opposite, so the shape of the nodes is different: three of the five assert that nothing
# moved, and the byte-identity node is the one that would catch a later author who decided
# a second deleter of these files was a free win. They are not folded into the per-store
# nodes above for the same reason the store is not like the others — a fixture that aged
# these rows the way the others are aged would have to age them past a window this sweep do
# not hold, and a green run of that would read as evidence that the window works here.

def _tool_quality_seeded(rs, *, over_age: int = 40, recent: int = 2) -> dict:
    """Write the store the way `app/tool_quality.py` does, and age the files by mtime.

    Returns `{name: (text, age_days)}` so a caller can re-check the bytes it wrote rather
    than what the sweep says it saw. The dates are in the NAMES the way the writer names a
    file it wrote that day; the mtimes are aged deliberately, because the sweep is not the
    thing that ages these rows and an age no code reads is the cheapest thing to prove this
    sweep does not read.
    """
    from datetime import date, timedelta

    root = Path(rs.TOOL_QUALITY_DIR)
    root.mkdir(parents=True, exist_ok=True)
    written = {}
    for age in (over_age, recent):
        name = f"{date.today() - timedelta(days=age)}.json"
        path = root / name
        payload = json.dumps({"day": name, "tools": {"Bash": {"calls": 12, "zero": 1}}})
        path.write_text(payload, encoding="utf-8")
        stamp = time.time() - age * 86400
        os.utime(path, (stamp, stamp))
        written[name] = (payload, age, stamp)
    return written


def _tool_quality_report_line(out: str) -> str:
    """The one tool-quality line in a captured report, and only one.

    Asserted singular rather than `next(... for ...)` with a default: two lines for one
    store is the failure this fixture is for, and a helper that silently returned the first
    would report a counts problem instead.
    """
    hits = [ln for ln in out.splitlines() if "tool-quality rows" in ln]
    assert len(hits) == 1, f"expected exactly one tool-quality store line, got {hits}"
    return hits[0]


def test_the_reported_store_line_carries_its_counts_and_no_delete_verb(rs, monkeypatch,
                                                                      capsys):
    """#2472 clause 1, the half about the LINE: a file count, an oldest dated file and a
    byte total, and no verb in any tense that says anything moved.

    Shaped like store 15's line test for the reason that test exists — a line whose only
    difference between modes is the word `would` is a line an operator reads as something to
    approve, and this store is not approvable. Each of the three numbers is checked against
    a value the fixture chose, not with a bare `in line`: a number asserted only to be
    present can be 0 and still pass, and 0 is this store's steady state on this box.
    """
    written = _tool_quality_seeded(rs, over_age=40, recent=2)
    oldest = min(written)[:10]   # the line prints the date, not the filename
    total = sum(len(text.encode("utf-8")) for text, _, _ in written.values())

    out = _dry_run_report(rs, monkeypatch, capsys)
    line = _tool_quality_report_line(out)

    assert f"{len(written)} files" in line, line
    assert f"oldest {oldest}" in line, line
    assert f"{total} B" in line, line
    assert "REPORT ONLY" in line, line
    for verb in ("would", "deleted", "delete ", "freed", "pruned", "removed", "archived",
                 "gzipped", "collected"):
        assert verb not in line.lower(), f"{verb!r} claims an action: {line}"
    assert "this sweep deletes nothing here" in line, line
    # The store still holds exactly what the fixture wrote: counting is not touching.
    assert sorted(p.name for p in Path(rs.TOOL_QUALITY_DIR).iterdir()) == sorted(written)


def test_an_absent_tool_quality_store_reports_zero_files_and_creates_nothing(
        rs, monkeypatch, capsys):
    """#2472 clause 1, the half about the ABSENT directory — this box's real state today.

    `app/tool_quality.py` has no caller outside its own `__main__`, so nothing has ever
    written here and `0 files` is the line the operator on this box will read for the
    foreseeable future. It has to print rather than raise, and the part that is easy to get
    wrong and impossible to notice afterwards: reporting a store must not CREATE it, because
    a sweep that `mkdir`s what it only counts leaves the report unable to tell "no rows"
    from "not yet", and the next reader cannot tell an unrun writer from a leaked store.
    """
    assert not Path(rs.TOOL_QUALITY_DIR).exists(), "the fixture must not seed this store"

    out = _dry_run_report(rs, monkeypatch, capsys)
    line = _tool_quality_report_line(out)

    assert "0 files" in line and "0 B" in line, line
    assert "no dated file" in line, line
    assert Path(rs.DATA_ROOT).exists(), (
        "the data root itself is missing, so `0 files` here would be a fixture artefact "
        "and not the store being absent — the two states the line must not conflate")
    assert not Path(rs.TOOL_QUALITY_DIR).exists(), \
        "reporting a store is not a licence to create it"


def test_the_sweep_leaves_an_over_age_tool_quality_file_on_disk_byte_identical(rs,
                                                                              monkeypatch,
                                                                              capsys):
    """#2472 clause 2: `--apply` against rows far past the writer's 30-day window, and not
    one byte of the store moves — same line, same files, same bytes, same mtimes.

    This is the node that makes the registration safe rather than merely informative. Every
    other store's apply test asks that the right files LEFT; this one asks that NOTHING
    left, so a future change that reused this store's counts to drive a prune would have to
    break it. The window is overshot by more than ten times on purpose: 400 days past a
    30-day window is not a boundary case anybody could argue was missed by rounding, and the
    mtime is checked to the second because a deletion is not the only way to damage a row —
    a rewrite that "normalised" these files would keep the count and the bytes identical and
    change the data.

    The dry run and the applied run have to print the SAME line, with no `would` in either:
    `apply` reaches this function and is not read, so there is no second tense to print, and
    a reader comparing the two runs to decide what an apply costs sees no difference here
    because there is none.
    """
    written = _tool_quality_seeded(rs, over_age=400, recent=300)
    before = {p.name: (p.read_bytes(), p.stat().st_mtime, p.stat().st_ino)
              for p in sorted(Path(rs.TOOL_QUALITY_DIR).iterdir())}
    assert len(before) == len(written) == 2, before

    monkeypatch.setattr("sys.argv", ["retention-sweep.py"])
    assert rs.main() == 0
    dry = _tool_quality_report_line(capsys.readouterr().out)
    monkeypatch.setattr("sys.argv", ["retention-sweep.py", "--apply"])
    assert rs.main() == 0
    applied = _tool_quality_report_line(capsys.readouterr().out)

    assert dry == applied, (f"a store this sweep cannot change must not change its line "
                            f"between modes:\n  dry:     {dry}\n  applied: {applied}")
    assert "would" not in dry.lower(), dry
    after = {p.name: (p.read_bytes(), p.stat().st_mtime, p.stat().st_ino)
             for p in sorted(Path(rs.TOOL_QUALITY_DIR).iterdir())}
    assert after == before, (
        f"the applied run moved the store: {set(before) ^ set(after)} or a rewritten "
        f"byte/mtime/inode: {[(k, before[k][:2], after.get(k, ('gone',))[0][:2]) for k in before]}")
    for name, (payload, age, stamp) in written.items():
        assert Path(rs.TOOL_QUALITY_DIR, name).read_text(encoding="utf-8") == payload, name
        assert abs(Path(rs.TOOL_QUALITY_DIR, name).stat().st_mtime - stamp) < 2, (
            f"{name} is {age} days old by mtime and was re-stamped by the sweep")


def test_the_tool_quality_count_path_has_no_way_to_change_the_store(rs):
    """The same claim as the apply test, one level down: the counting function contains no
    operation that could remove or rewrite anything, whatever its tests say.

    The behavioural node above proves the current body does nothing; this one proves the
    body has no INSTRUMENT to do something, which is the difference between a check that
    holds until somebody adds an `unlink` two lines away and one that fails when they do.
    `Path.unlink`, `shutil.rmtree` and `os.remove` are the three spellings a prune takes in
    this file; `mkdir`/`open(`/`write_text` are what a "helpful" normalisation would use.
    The check reads the function's code object — the names the body can actually reach — so
    a docstring that merely says "we never delete" cannot satisfy it, and neither can a
    deletion wrapped in a `try`.

    The `except OSError` half is the other clause of "does not raise": an absent, unreadable
    or half-deleted store is counted as no files rather than aborting the report above it —
    and the allowlist is what stops that handler from becoming the place deletions hide, so
    a prune wrapped in a bare `try` would still be caught here.
    """
    code = rs.sweep_tool_quality.__code__
    reachable = set(code.co_names)              # attributes and globals the body calls
    reachable |= set(code.co_varnames)          # and the names it binds
    for tool in ("unlink", "rmtree", "remove", "mkdir", "makedirs", "touch", "chmod",
                 "rename", "replace", "open", "write_text", "write_bytes", "truncate",
                 "prune_store"):
        assert tool not in reachable, f"the counting path can reach {tool}; it is reported-only"
    assert "OSError" in code.co_names, (
        "no OSError handler means an absent or unreadable store raises out of the report")
    # The scan is store 17's SECTION, not everything below its header. Reading "to end of
    # file" was a fine proxy while store 17 was the last store in the module; #3188 appended
    # store 20 after it, and a deletion inside store 20 is a store that DELETES by contract —
    # so the unbounded version started accusing this store of a crime its own docstring
    # forbids. Bounding at the next store header keeps the claim's teeth exactly where it had
    # them: a prune added inside store 17's block still trips this line.
    body = Path(_SCRIPT).read_text().split("# Store 17:", 1)[1]
    tail = re.split(r"^# Store 1[89]:|^# Store 2\d:", body, maxsplit=1,
                    flags=re.MULTILINE)[0]
    assert "def sweep_tool_quality" in tail, (
        "the scan bounded itself before store 17's own function, so it is checking nothing")
    for spelling in (".unlink(", "rmtree(", ".remove(", ".prune_store("):
        assert spelling not in tail, (
            f"{spelling} appears in the store's own section; the count-only claim is dead")


def test_the_tool_quality_window_and_dated_rule_come_from_the_writer(rs):
    """#2472 clause 4: the 30 days the row and the line quote is the WRITER's number, and
    the sweep holds no window of its own for this store.

    `test_the_sweep_bounds_the_same_paths_app_paths_declares` is the precedent for the
    read-the-constant rule, and this store is the case where it matters most: the number is
    the entire content of the line, and a copy of it here would keep printing 30 the
    afternoon `app/tool_quality.py` moved it, in both the skill table and the report. The
    same applies to which NAMES age at all — `_DAY_FILE_RE` is the writer's own rule for
    what it considers a dated row, and a second spelling of it here is how a sweep starts
    reporting a file the writer will never prune as though it were covered.

    The `30` and `RETENTION_DAYS` assertions on the line builder are the two halves of the
    same fact from the other side: no restated literal in the code that prints the number,
    and the writer's own constant named where a reader can see who to ask.
    """
    import app.tool_quality as tq

    assert rs._TOOL_QUALITY_MODULE is tq, "the sweep imports some other writer module"
    assert tq.RETENTION_DAYS == 30, "the writer moved its window; update the prose too"
    assert rs._TOOL_QUALITY_MODULE.RETENTION_DAYS is tq.RETENTION_DAYS
    # The fixture redirects `TOOL_QUALITY_DIR` into a tmp_path, so the two paths cannot be
    # compared directly; what is comparable is the JOIN each one spells — the same two
    # components under whichever root each is reading.
    assert rs.TOOL_QUALITY_DIR.name == paths.TOOL_QUALITY_DIR.name == "tool-quality"
    assert rs.TOOL_QUALITY_DIR.parent.name == "eval", (
        "the sweep counts a directory its writer does not write")
    assert rs.TOOL_QUALITY_STORE_LABEL == "eval/tool-quality/", (
        "the name the report prints is no longer the path the writer writes")
    assert 'TOOL_QUALITY_DIR = DATA_ROOT / "eval" / "tool-quality"' in Path(_SCRIPT).read_text()
    assert paths.TOOL_QUALITY_DIR == paths.DATA_ROOT / "eval" / "tool-quality", (
        "app.paths moved the store and the sweep's join no longer matches it")

    line_src = inspect.getsource(rs._tool_quality_line)
    assert "30" not in line_src, "the line builder restates the window as a literal"
    assert "RETENTION_DAYS" in line_src, "the line builder does not name the writer's window"
    assert "_TOOL_QUALITY_MODULE._DAY_FILE_RE" in inspect.getsource(rs.sweep_tool_quality), (
        "the count decides on its own which names are dated rows")


# ─────────────────────────────────────────────────────────────────────────────
# #2559: the fact tree's quarantine siblings (#2443's owed entry 3, ruled
# 2026-10-11). Two writers move a whole superseded `facts/` tree into
# `<vault-derived>/facts-quarantine-<YYYYMMDD>T<HHMMSS>Z>` — `kg_rebuild.py:910-912` on a
# rebuild that swaps the tree, and `quarantine_general_facts.py:87,:172-183` when its
# `--apply` relocates the #2303 `general` residue — and before this round NO store in this
# file bounded either: `git grep -c FACTS_QUARANTINE scripts/groundskeeper/retention-sweep.py`
# returned nothing at base 0ae3064f, and the one directory the box had (`facts-quarantine-
# 20260923T070837Z`, 2,763,896 bytes over 2,683 files, `_bytes_under`'s own measure of the
# 7.5 MiB `du` reports) had been unbounded since 2026-09-23. Every node below seeds the
# fixture's redirected `rs.FACTS_QUARANTINE_ROOT` (`tmp_path/"vault-derived"`, registered in
# the fixture's redirect list), so no node here can reach the live tree; the sibling
# `kg-quarantine-<tag>.sqlite` files match no glob in this store and are asserted untouched
# rather than deleted.
# ─────────────────────────────────────────────────────────────────────────────

def _fq_tag(mod, days_ago: float) -> str:
    """A `<YYYYMMDD>T<HHMMSS>Z` run tag `days_ago` days before the module's clock reads.

    Built with `rs.datetime`/`rs.timedelta`, the module's own imports, because a tag
    constructed from a second copy of the calendar could drift from the one the sweep parses.
    """
    stamp = mod.datetime.now(mod.timezone.utc) - mod.timedelta(days=days_ago)
    return stamp.strftime("%Y%m%dT%H%M%SZ")


def _fq_seed(mod, name: str, *, files: int = 1, size: int = 2048,
             mtime_days_ago: float | None = None):
    """Create one seeded entry in the redirected quarantine root and return it."""
    d = mod.FACTS_QUARANTINE_ROOT / name
    d.mkdir(parents=True)
    for i in range(files):
        (d / f"row-{i}.json").write_text("x" * size, encoding="utf-8")
    if mtime_days_ago is not None:
        import os
        when = mod.time.time() - mtime_days_ago * 86400.0
        os.utime(d, (when, when))
    return d


def _fq_fingerprint(root) -> list[tuple[str, int]]:
    """(relative path, size) for every file under `root`, sorted — a tree's whole shape.

    Sizes and names, not mtimes: the thing a dry run must not change is the CONTENT set, and
    an mtime in the fingerprint would make the assertion fail on a filesystem that updates
    atime-derived stamps, which is a false alarm about a delete that never happened.
    """
    return sorted((str(p.relative_to(root)), p.stat().st_size)
                  for p in root.rglob("*") if p.is_file() and not p.is_symlink())


def test_apply_deletes_the_over_window_quarantine_and_nothing_else(rs):
    """Clause 1 of #2559: a 35-day-old quarantine goes; `facts/` and a fresh one do not.

    Seeded exactly as the item names it — the live `facts/` tree, a
    `facts-quarantine-<today>`, and a `facts-quarantine-<35 days ago>` — and the assertion
    that matters is not the one that says the old dir is gone (a `rmtree` of the wrong
    directory also gets there) but the one that says `facts/` and the fresh dir come out
    byte-for-byte the same shape they went in. `FACTS_QUARANTINE_MAX_AGE_DAYS` is read from
    the module, so a window moved in the source moves the seed with it.
    """
    old = _fq_seed(rs, f"facts-quarantine-{_fq_tag(rs, rs.FACTS_QUARANTINE_MAX_AGE_DAYS + 5)}")
    fresh = _fq_seed(rs, f"facts-quarantine-{_fq_tag(rs, 2)}")
    live = rs.FACTS_QUARANTINE_ROOT / "facts"
    live.mkdir()
    (live / "people.md").write_text("Alan works on Lloyd", encoding="utf-8")
    before_live, before_fresh = _fq_fingerprint(live), _fq_fingerprint(fresh)
    assert rs.FACTS_QUARANTINE_MAX_AGE_DAYS == 30, rs.FACTS_QUARANTINE_MAX_AGE_DAYS

    p = rs.sweep_facts_quarantine(True, rs.time.time())

    assert p["removed"] == 1 and p["candidates"], p
    assert p["candidates"][0]["name"] == old.name, p["candidates"]
    assert not old.exists() and p["freed"] == p["bytes"], p
    assert fresh.exists() and live.is_dir()
    assert _fq_fingerprint(live) == before_live and _fq_fingerprint(fresh) == before_fresh
    assert p["in_window"] == 1, p
    # The live tree is untouchable because of the GLOB, not a check: `facts` does not match
    # `facts-quarantine-*`. Asserted on the pattern itself, so a widened glob reddens this.
    fnmatch = __import__("fnmatch")
    assert not fnmatch.fnmatch(live.name, rs.FACTS_QUARANTINE_GLOB), live.name
    assert not fnmatch.fnmatch("kg-quarantine-20260923T070837Z.sqlite",
                               rs.FACTS_QUARANTINE_GLOB), "the sqlite sibling's prefix matched"
    # A FILE wearing the directory's prefix survives the same rule, and it is the non-dir
    # guard that keeps it, not the glob: `facts-quarantine-backup.tgz` DOES match the glob,
    # so without `is_dir()` a stray tarball with that name would be rmtree'd — and rmtree on
    # a file raises, which would have looked like a broken store rather than a protected one.
    stray = rs.FACTS_QUARANTINE_ROOT / "facts-quarantine-backup.tgz"
    stray.write_bytes(b"x" * 64)
    again = rs.sweep_facts_quarantine(True, rs.time.time())
    assert stray.is_file() and again["not_a_dir"] == 1 and again["removed"] == 0, again


def test_a_quarantine_age_is_read_from_its_run_tag_and_an_unparseable_tag_is_held(rs):
    """Clause 2 of #2559: the tag is the age; a name that cannot be read is never deleted.

    The three sources, each discriminated against the other two:
      * tag 40 days old on a directory whose mtime was just refreshed -> a candidate, so the
        age is NOT the mtime (a rename or a restore rewrites an mtime; the tag cannot move
        without renaming the quarantine);
      * tag 5 days old on a directory whose mtime is 400 days old -> kept, so an old mtime
        cannot condemn a young tag;
      * bare `facts-quarantine-` with no tag -> aged on its own mtime, the only age there is;
      * `facts-quarantine-manual-hold` and `facts-quarantine-20261340T000000Z`, both with
        400-day mtimes -> HELD, listed with a reason, present after `apply`. A second
        calendar, or a fallback that aged an unparseable name on its mtime, passes the first
        two bullets and fails here.
    """
    old_tag = _fq_tag(rs, rs.FACTS_QUARANTINE_MAX_AGE_DAYS + 10)
    young_tag = _fq_tag(rs, 5)
    tag_old = _fq_seed(rs, f"facts-quarantine-{old_tag}", mtime_days_ago=0)
    tag_young = _fq_seed(rs, f"facts-quarantine-{young_tag}", mtime_days_ago=400)
    bare = _fq_seed(rs, "facts-quarantine-", mtime_days_ago=rs.FACTS_QUARANTINE_MAX_AGE_DAYS + 3)
    hand = _fq_seed(rs, "facts-quarantine-manual-hold", mtime_days_ago=400)
    bad = _fq_seed(rs, "facts-quarantine-20261340T000000Z", mtime_days_ago=400)

    age, src = rs.facts_quarantine_age(tag_old, rs.time.time())
    assert src == "tag" and age > rs.FACTS_QUARANTINE_MAX_AGE_DAYS, (age, src)
    age, src = rs.facts_quarantine_age(tag_young, rs.time.time())
    assert src == "tag" and age < rs.FACTS_QUARANTINE_MAX_AGE_DAYS, (age, src)
    age, src = rs.facts_quarantine_age(bare, rs.time.time())
    assert src == "mtime" and age > rs.FACTS_QUARANTINE_MAX_AGE_DAYS, (age, src)

    p = rs.sweep_facts_quarantine(True, rs.time.time())
    assert sorted(c["name"] for c in p["candidates"]) == sorted(
        [tag_old.name, bare.name]), p["candidates"]
    assert sorted(h["name"] for h in p["held"]) == sorted([hand.name, bad.name]), p["held"]
    assert all(h["age_days"] is not None and "instant" in h["why"] for h in p["held"]), p["held"]
    assert hand.is_dir() and bad.is_dir(), "an unparseable tag was deleted"
    assert not tag_old.exists() and not bare.exists() and tag_young.is_dir()


def test_the_quarantine_dry_run_names_every_candidate_and_leaves_the_tree_untouched(rs):
    """Clause 3 of #2559: dry run names each over-window dir and its bytes, and writes zero.

    The digest is the whole tree under the store root, taken before and after; the line is
    compared token-by-token against apply's with only `candidate`/`freed` allowed to differ,
    because an operator approves a delete by diffing the weekly dry run against the run that
    happened, and a line that changes shape as well as verb cannot be diffed.
    """
    old = _fq_seed(rs, f"facts-quarantine-{_fq_tag(rs, 40)}", files=2, size=4096)
    fresh = _fq_seed(rs, f"facts-quarantine-{_fq_tag(rs, 1)}")
    (rs.FACTS_QUARANTINE_ROOT / "kg-quarantine-20260923T070837Z.sqlite").write_bytes(b"")
    before = _fq_fingerprint(rs.FACTS_QUARANTINE_ROOT)

    dry = rs.sweep_facts_quarantine(False, rs.time.time())
    dry_line = rs._facts_quarantine_line(dry)
    assert _fq_fingerprint(rs.FACTS_QUARANTINE_ROOT) == before, "a dry run wrote the tree"
    assert len(dry["candidates"]) == 1 and dry["candidates"][0]["name"] == old.name, dry
    assert dry["bytes"] == sum(f.stat().st_size for f in old.iterdir()), dry["bytes"]
    assert old.name in dry_line, dry_line
    assert f"{dry['bytes'] / 1024:.0f} KiB candidate" in dry_line, dry_line
    assert f">{rs.FACTS_QUARANTINE_MAX_AGE_DAYS}d" in dry_line, dry_line
    # #2585 moved what this node can say about the in-window directory. It used to require the
    # fresh name be absent from the line altogether, which is the invisibility #2585 was filed
    # about — a quarantine whose death date lived only in the word `2`. The name is on the line
    # now, with the date it becomes deletable, so the guarantee sits where the delete actually
    # is: not in the candidate set, and nowhere on the line carrying a byte count, which is how a
    # directory this sweep means to remove is named. Its own segment says `deletable from`.
    assert fresh.name not in {c["name"] for c in dry["candidates"]}, dry
    segments = [s for s in dry_line.replace(" — ", "; ").split("; ") if fresh.name in s]
    assert len(segments) == 1, \
        f"the fresh dir should appear in exactly one segment, its own: {dry_line}"
    assert "deletable from" in segments[0] and "KiB" not in segments[0], segments[0]

    p = rs.sweep_facts_quarantine(True, rs.time.time())
    apply_line = rs._facts_quarantine_line(p)
    assert apply_line == dry_line.replace(" KiB candidate", " KiB freed"), (dry_line, apply_line)
    # The sqlite sibling the item names and this store does not own: no glob here matches
    # it, so no mode of this sweep can list it, let alone unlink it.
    assert (rs.FACTS_QUARANTINE_ROOT
            / "kg-quarantine-20260923T070837Z.sqlite").is_file()


def test_the_quarantine_root_is_the_vault_derived_root_and_the_fixture_redirects_it(rs,
                                                                                    tmp_path):
    """Clause 4 of #2559: the store has its own line, and the fixture owns its root.

    Two things a reader cannot see from a green delete test. First, the root the constant
    names: the vault-derived directory, joined from `DATA_ROOT` the way every other store in
    this file joins it, which is what makes the sweep and the two writers name one directory
    — asserted as the RELATIVE join, never the absolute, because the absolute is #1010's
    whole bug. Second, that the loaded module's root is under the sandbox: an import of
    `app.paths.VAULT_DERIVED_ROOT` instead of the join would leave this node's `rs` pointing
    at the live tree, where a passing `--apply` test means a 2.7 MB fact tree just died.
    """
    assert rs.FACTS_QUARANTINE_ROOT == tmp_path / "vault-derived", rs.FACTS_QUARANTINE_ROOT
    assert rs.FACTS_QUARANTINE_ROOT.is_relative_to(tmp_path), rs.FACTS_QUARANTINE_ROOT
    # The unredirected shape, from a module loaded the way the `rs` fixture loads its own —
    # before any setattr, so these are the constants the shipped file states.
    spec = importlib.util.spec_from_file_location("retention_sweep_unredirected", _SCRIPT)
    fresh_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh_mod)
    assert (fresh_mod.FACTS_QUARANTINE_ROOT.relative_to(fresh_mod.DATA_ROOT)
            == __import__("pathlib").Path("_pipeline/vault-derived")), (
        fresh_mod.FACTS_QUARANTINE_ROOT)
    assert fresh_mod.FACTS_QUARANTINE_GLOB == "facts-quarantine-*"
    assert fresh_mod.FACTS_QUARANTINE_MAX_AGE_DAYS == 30
    assert fresh_mod.FACTS_QUARANTINE_PREFIX == "facts-quarantine-"

    line = rs._facts_quarantine_line(rs.sweep_facts_quarantine(False, rs.time.time()))
    assert line.startswith("  facts quarantine ("), line
    assert rs.FACTS_QUARANTINE_GLOB in line, line


def test_the_skill_carries_one_row_for_the_quarantine_store_naming_its_age_constant(
        rs, _store_report):
    """Clause 5 of #2559: one table row, naming the constant a human has to edit.

    The row-per-report-line guard above already forces the row to EXIST; what it cannot say
    is that the row states the rule. So this node pins the three things an operator reads off
    the table and nowhere else: the constant name, the 30-day window, and that age comes from
    the run tag. Exactly one row may carry the glob, and the description and body both say
    twenty, which is the count the report now prints in both modes.

    #2793 widened WHAT the one row has to state, not how many rows there are: the hold's NAME
    SHAPE as the deliberate route, and the 90d hold-ruling count beside it.
    """
    # The same path the module's other skill nodes read, and the same skip they take when
    # it is unreachable — under the suite `rs.vault_root()` is the fixture's mirrored vault,
    # which is the point: a node that read the live ~/obsidian directly would pass against
    # bytes the shipped guard never sees.
    skill = rs.vault_root() / "skills" / "retention-sweep" / "SKILL.md"
    if not skill.is_file():
        pytest.skip(f"the vault skill is not reachable from here: {skill}")
    text = skill.read_text(encoding="utf-8")
    front = text.split("---", 2)[1]
    # The count, not the phrase: #4060's 28th store is held rather than bounded, so the
    # description reads "29 stores, 28 unbounded-growth stores it bounds and one held by
    # ruling", and a node that pinned the old contiguous wording would be grading
    # typography while the thing it is for — does the skill count what the sweep prints —
    # went ungraded. The count itself is checked against the printed lines by the
    # table-row node and by `test_the_task_description_names_every_store_the_sweep_prints`.
    assert "33 stores" in front, front[:200]
    assert "33 in all" in text, "the skill's body states a count other than 33"
    rows = _skill_table_rows(text)
    # Selected on the row's OWN head cell — the path it is a row about — not across the body.
    # #4592's snapshot store is the other tenant of this same root, and its acceptance clause
    # requires its row to state in as many words that the glob reaches neither `facts/` nor
    # `facts-quarantine-*`, so a body-wide match counts that row too and reads two rows
    # describing the quarantine store where the table carries one. Matching the path keeps the
    # guard's actual force: a SECOND row for `facts-quarantine-*/` still reddens here, and the
    # snapshot row is no longer mistaken for it.
    hits = [(label, body) for label, body in rows.items()
            if "facts-quarantine-" in label]
    assert len(hits) == 1, (f"{len(hits)} rows describe the quarantine store in {skill}; "
                            f"{len(rows)} rows parsed; heads: {sorted(rows)[:3]}")
    body = hits[0][1]
    assert "FACTS_QUARANTINE_MAX_AGE_DAYS" in body, body[:200]
    assert "(30)" in body, body[:200]
    assert "run tag" in body.lower() and "held" in body.lower(), body[:400]
    # #2793's half of the same row. The row already OBSERVED that a name whose tag cannot
    # be parsed is held forever; what it did not state is the two things an operator can
    # only infer from behaviour if the table is silent about them: what to NAME a directory
    # in order to hold one (the prefix plus any text that is not a valid instant), and that
    # a hold past 90 days is COUNTED as asking for a ruling. Each token is quoted exactly as
    # the row must word it, and the count exactly as the report line prints it, so a looser
    # paraphrase of the rule reddens this instead of quietly passing on the old row.
    assert "facts-quarantine-manual-hold" in body, body[:400]
    assert "not a valid utc instant" in body.lower(), body[:400]
    assert "FACTS_QUARANTINE_HOLD_RULING_DAYS" in body, body[:400]
    assert "N held past 90d (ruling due)" in body, body[:400]
    assert "not a deletion horizon" in body.lower(), body[:400]
    # The row and the line have to agree, and only the shipped pair can prove it: the store
    # name the row leads with is the label the report line prints.
    _assert_table_rows_match_report(_skill_table_rows(text), _store_report,
                                    "skills/retention-sweep/SKILL.md")


def test_an_absent_vault_derived_root_reports_zero_and_is_never_created(rs):
    """The state a box that has never swapped a facts tree is in, kept distinguishable.

    `mkdir` here would be the cheap implementation and would cost the one distinction an
    operator needs: 'nothing has ever been quarantined' versus 'a quarantine exists and the
    window holds it'. Both print 0; only the second is a store. Asserted on the returned
    `present` flag and on the absence of the directory after both modes.
    """
    rs.FACTS_QUARANTINE_ROOT.rmdir()
    assert not rs.FACTS_QUARANTINE_ROOT.exists()
    for apply in (False, True):
        p = rs.sweep_facts_quarantine(apply, rs.time.time())
        assert p["present"] is False and p["candidates"] == [] and p["removed"] == 0, p
        line = rs._facts_quarantine_line(p)
        assert "0 dir(s)" in line and "no vault-derived root" in line, line
        assert not rs.FACTS_QUARANTINE_ROOT.exists(), "the sweep created the store it bounds"


def test_a_symlink_named_like_a_quarantine_is_skipped_and_never_followed(rs):
    """A name that matches the glob but is not a directory is counted apart, not collected.

    Store 7's rule (#2264, the reason `scan_symlinks=False` exists on the other rmtree
    calls): following a symlink here would report a byte total its delete never delivers,
    because the target stays. Aged far past the window on purpose, so a node that skipped
    the `is_symlink()` guard would otherwise delete a live tree outside this store entirely.
    """
    outside = rs.DATA_ROOT / "outside-target"
    outside.mkdir(parents=True, exist_ok=True)
    (outside / "keep.md").write_text("not a quarantine", encoding="utf-8")
    link = rs.FACTS_QUARANTINE_ROOT / f"facts-quarantine-{_fq_tag(rs, 400)}"
    link.symlink_to(outside, target_is_directory=True)

    p = rs.sweep_facts_quarantine(True, rs.time.time())
    assert p["not_a_dir"] == 1 and p["candidates"] == [] and p["removed"] == 0, p
    assert link.is_symlink() and (outside / "keep.md").is_file()
    assert "1 non-directory skipped" in rs._facts_quarantine_line(p), rs._facts_quarantine_line(p)


def test_the_report_names_every_in_window_quarantine_with_the_date_it_dies(rs):
    """Clause 4 of #2585: the in-window segment lists directories and dates, not a count alone.

    The line that failed this item read `2 within 30d` over the live store on 2026-10-11 while it
    held `facts-quarantine-20261011T193926Z` — the 365 quarantined `general` fact lines, whose
    only copy that was — and the date that directory becomes deletable (2026-11-10) was computable
    from numbers the sweep had already read but appeared nowhere. A count is the shape that hides
    a quarantine: it answers "is there anything in here?" and not "when does the thing I put here
    go away?", which is the question that needed asking before the move, not after the delete.

    Seeded with all four states at once — two in-window, one past the window, one held — because
    the clause's other half is that candidates and held directories keep printing exactly as
    they did. A change that adds the in-window names by rewriting the segments that already work
    would have traded one unreadable line for another.
    """
    import datetime as _dt
    horizon = rs.FACTS_QUARANTINE_MAX_AGE_DAYS
    in_window = [f"facts-quarantine-{_fq_tag(rs, days)}" for days in (1, 10)]
    for name in in_window:
        _fq_seed(rs, name)
    gone = _fq_seed(rs, f"facts-quarantine-{_fq_tag(rs, horizon + 10)}")
    held = _fq_seed(rs, "facts-quarantine-hand-moved")

    now = rs.time.time()
    report = rs.sweep_facts_quarantine(False, now)
    line = rs._facts_quarantine_line(report)

    assert [d["name"] for d in report["in_window_dirs"]] == sorted(in_window), report
    assert report["in_window"] == len(in_window), report
    for name in in_window:
        # The date is the tag inside the NAME advanced by the horizon, computed here from a
        # calendar the sweep does not share with this assertion.
        want = (_dt.datetime.strptime(name[len(rs.FACTS_QUARANTINE_PREFIX):],
                                      "%Y%m%dT%H%M%SZ").replace(tzinfo=_dt.timezone.utc)
                + _dt.timedelta(days=horizon)).date().isoformat()
        entry = [d for d in report["in_window_dirs"] if d["name"] == name][0]
        assert entry["deletable_on"] == want, (name, entry, want)
        assert f"{name} deletable from {want}" in line, line

    # The two segments that were already readable are untouched in shape.
    assert f">{horizon}d" in line, line
    assert f"{gone.name} {report['bytes'] / 1024:.0f} KiB" in line, line
    assert "candidate" in line, line
    assert "held, never deleted: " in line, line
    assert f"{held.name} " in line and "(run tag is not a parseable instant)" in line, line
    assert gone.name not in {d["name"] for d in report["in_window_dirs"]}, report
    assert not report["removed"], "a dry run deleted something"


# ─────────────────────────────────────────────────────────────────────────────
# #2793: a facts-quarantine HOLD is a name, and a name carries no death date. Ruled
# 2026-10-15 on #2585's owed entry 3 — the unparseable-run-tag hold STAYS as the
# sanctioned hold for `facts-quarantine-*`, and what it was owed was age visibility:
# `FACTS_QUARANTINE_HOLD_RULING_DAYS` (90) counted onto the report line as
# `N held past 90d (ruling due)`, mirroring `due_ruling` beside
# `BRANCH_UNREACHABLE_HOLD_DAYS` on the automod-branch store. Every node below is
# therefore a claim about a number that is only ever reported: the seeds are HELD
# directories (a name whose tag is not an instant), so a rung that deleted one would be
# a new selection rule, and the threshold's own node moves the figure to prove the line
# follows it and the delete does not.
# ─────────────────────────────────────────────────────────────────────────────

def _fq_held_segment(line: str) -> str:
    """The `held, never deleted:` segment of one quarantine line, and nothing else.

    Folded and split the way the dry-run node above folds it (` — ` to `; `), so a node
    that means to talk about the held NAMES cannot be quoting the in-window dates or the
    ruling count by accident.
    """
    segs = [s for s in line.replace(" — ", "; ").split("; ")
            if s.startswith("held, never deleted: ")]
    assert len(segs) == 1, f"expected exactly one held segment in: {line}"
    return segs[0]


def test_one_held_directory_past_the_ruling_threshold_is_counted_and_the_younger_one_is_not(rs):
    """Clauses 1 and 2 of #2793: the count appears for the over-90d hold, and reads exactly 1.

    Seeded as the acceptance check names it — `facts-quarantine-manual-hold` at 200 days and
    `facts-quarantine-fresh-hold` at 10, both unparseable tags, so both sit in `held` for the
    same reason and differ in nothing but age. The count is asserted as the exact string the
    check quotes, built beside the module's own constant so a threshold moved in the source
    moves the assertion instead of reddening a line that still agrees with the code; the
    NUMBER is pinned to 1, not merely present, which is what separates a count from a flag.
    The held NAMES segment is asserted unchanged as well, because the clause that adds a
    count is the same clause that must not touch the segment that already works.
    """
    old = _fq_seed(rs, "facts-quarantine-manual-hold",
                   mtime_days_ago=rs.FACTS_QUARANTINE_HOLD_RULING_DAYS + 110)
    young = _fq_seed(rs, "facts-quarantine-fresh-hold", mtime_days_ago=10)
    assert rs.FACTS_QUARANTINE_HOLD_RULING_DAYS == 90, rs.FACTS_QUARANTINE_HOLD_RULING_DAYS

    p = rs.sweep_facts_quarantine(False, rs.time.time())
    line = rs._facts_quarantine_line(p)

    want = f"1 held past {rs.FACTS_QUARANTINE_HOLD_RULING_DAYS}d (ruling due)"
    assert want in line, line
    assert line.count(f"held past {rs.FACTS_QUARANTINE_HOLD_RULING_DAYS}d (ruling due)") == 1, line
    # The figure was computed from the ages the report already carried: 200.0 and 10.0, the
    # same tenths `sweep_facts_quarantine` rounds into `held[i]["age_days"]`.
    assert {h["name"]: h["age_days"] for h in p["held"]} == {
        old.name: 200.0, young.name: 10.0}, p["held"]
    seg = _fq_held_segment(line)
    for d in (old, young):
        assert (f"{d.name} {rs._bytes_under(d) / 1024:.0f} KiB "
                f"(run tag is not a parseable instant)") in seg, (seg, d.name)
    assert "held past" not in seg, f"the count belongs in its own segment: {seg}"
    assert old.is_dir() and young.is_dir(), "a dry run deleted a held directory"


def test_the_ruling_count_covers_every_held_directory_and_not_just_the_named_ones(rs):
    """The count spans the whole held set while the NAMES stay capped by `FACTS_QUARANTINE_NAMES_SHOWN`.

    Six holds past the threshold is deliberately more than the printed window: it is the one
    state where the two numbers can disagree, because a count computed from the capped list
    would read 5 against a store holding 6. This file already states the rule for the
    candidate list — the names are bounded because they grow with the runs, the count beside
    them never lies — and the new figure has to follow it, since a count taken from a
    truncated list is the exact shape of every number on this report that has lied.
    """
    n = rs.FACTS_QUARANTINE_NAMES_SHOWN + 1
    for i in range(n):
        _fq_seed(rs, f"facts-quarantine-hold-{i + 1:02d}",
                 mtime_days_ago=rs.FACTS_QUARANTINE_HOLD_RULING_DAYS + 5)

    p = rs.sweep_facts_quarantine(False, rs.time.time())
    line = rs._facts_quarantine_line(p)

    assert len(p["held"]) == n, p["held"]
    assert f"{n} held past {rs.FACTS_QUARANTINE_HOLD_RULING_DAYS}d (ruling due)" in line, line
    assert f"+{n - rs.FACTS_QUARANTINE_NAMES_SHOWN} more" in _fq_held_segment(line), line


def test_a_held_directory_with_no_readable_age_is_never_counted_toward_the_ruling(
        rs, monkeypatch, tmp_path):
    """Clause 3 of #2793: `no age readable` is not an age, so nothing can be overdue on it.

    `age_days` is None on exactly one path — `stat()` raised — and for the name that path
    belongs to, the bare `facts-quarantine-` prefix whose only age source is the mtime, the
    report says `no age readable` beside it. No filesystem state a test can seed reproduces
    the raise through the glob: `is_dir()` has to succeed first, and the parent's execute bit
    that lets it is the same bit `stat()` needs. So the age source is WRAPPED, not replaced —
    the real function answers for every directory but the named one, and for that one the fake
    hands back the exact tuple the module's own `except OSError` branch returns for that name,
    `(None, "mtime")`. Two things then have to hold apart: with a 200-day hold beside it the
    count is still 1 and not 2, and holding nothing else the store prints its hold and says
    nothing about a ruling — an unreadable age must not silently become a zero, which would
    read as "nothing is overdue" about a directory nobody can date.
    """
    real = rs.facts_quarantine_age

    def aged_once(path, now=None):
        if path.name == rs.FACTS_QUARANTINE_PREFIX:
            return None, "mtime"
        return real(path, now)

    monkeypatch.setattr(rs, "facts_quarantine_age", aged_once)
    _fq_seed(rs, "facts-quarantine-manual-hold",
             mtime_days_ago=rs.FACTS_QUARANTINE_HOLD_RULING_DAYS + 110)
    ageless = _fq_seed(rs, rs.FACTS_QUARANTINE_PREFIX)

    p = rs.sweep_facts_quarantine(False, rs.time.time())
    line = rs._facts_quarantine_line(p)
    no_age = [h for h in p["held"] if h["name"] == ageless.name]
    assert len(no_age) == 1 and no_age[0]["age_days"] is None, p["held"]
    assert no_age[0]["why"] == "no age readable", no_age
    assert f"1 held past {rs.FACTS_QUARANTINE_HOLD_RULING_DAYS}d (ruling due)" in line, line
    assert f"2 held past {rs.FACTS_QUARANTINE_HOLD_RULING_DAYS}d" not in line, line

    alone = tmp_path / "only-an-ageless-hold"
    alone.mkdir()
    monkeypatch.setattr(rs, "FACTS_QUARANTINE_ROOT", alone)
    _fq_seed(rs, rs.FACTS_QUARANTINE_PREFIX)
    alone_line = rs._facts_quarantine_line(rs.sweep_facts_quarantine(False, rs.time.time()))
    assert "held, never deleted: " in alone_line, alone_line
    assert "no age readable" in alone_line, alone_line
    assert "held past" not in alone_line, alone_line


def test_an_apply_pass_deletes_neither_hold_whatever_their_age(rs):
    """Clause 4 of #2793: two hundred days of hold is still zero deletes, and the line says so.

    `--apply` over a tree holding one directory past the ruling threshold and one inside it:
    `removed` stays 0, `freed` stays 0, the candidate set stays empty, and the file
    fingerprint under the store root comes out identical to the one taken before the run —
    the assertion that catches an `rmtree` aimed at the wrong list, which no count assertion
    can see. The apply-mode line is asserted with it, because the run nobody watches is the
    one whose stdout is all anyone ever reads: the count has to survive the verb moving from
    `candidate` to `freed`, and the two lines must still differ in that verb alone.
    """
    old = _fq_seed(rs, "facts-quarantine-manual-hold",
                   mtime_days_ago=rs.FACTS_QUARANTINE_HOLD_RULING_DAYS + 110)
    young = _fq_seed(rs, "facts-quarantine-fresh-hold", mtime_days_ago=10)
    before = _fq_fingerprint(rs.FACTS_QUARANTINE_ROOT)

    dry_line = rs._facts_quarantine_line(rs.sweep_facts_quarantine(False, rs.time.time()))
    p = rs.sweep_facts_quarantine(True, rs.time.time())
    apply_line = rs._facts_quarantine_line(p)

    assert p["removed"] == 0 and p["freed"] == 0 and p["candidates"] == [], p
    assert old.is_dir() and young.is_dir(), "an --apply pass deleted a held directory"
    assert _fq_fingerprint(rs.FACTS_QUARANTINE_ROOT) == before, "an --apply pass pruned the store"
    count = f"1 held past {rs.FACTS_QUARANTINE_HOLD_RULING_DAYS}d (ruling due)"
    assert count in dry_line and count in apply_line, (dry_line, apply_line)
    assert apply_line == dry_line.replace(" KiB candidate", " KiB freed"), (dry_line, apply_line)


def test_the_ruling_threshold_is_defined_by_the_report_and_read_by_nothing_that_deletes():
    """Clause 1's second half: `FACTS_QUARANTINE_HOLD_RULING_DAYS` is a report figure, not a rule.

    The risk the item names is the obvious drift — a number printed beside a hold becomes
    the horizon for a hold — so this reads the SHIPPED file's syntax rather than the
    redirected module. The constant is assigned once, at module level, to the literal 90;
    the only function whose body LOADS the name is `_facts_quarantine_line`, which is the
    formatter and calls no delete; and the horizon that does select a delete is untouched at
    `FACTS_QUARANTINE_MAX_AGE_DAYS` = 30. A later edit wiring the 90 into the selection
    comparison reddens this node and nothing else, which is the point: "report-only" is a
    claim about who reads the constant, and that is a fact about the file.
    """
    import ast

    name = "FACTS_QUARANTINE_HOLD_RULING_DAYS"
    tree = ast.parse(_SCRIPT.read_text(encoding="utf-8"))
    values = [node.value for node in tree.body
              if isinstance(node, ast.Assign)
              and any(isinstance(t, ast.Name) and t.id == name for t in node.targets)]
    assert len(values) == 1, f"{name} is assigned {len(values)} times in {_SCRIPT}"
    assert isinstance(values[0], ast.Constant) and values[0].value == 90, values[0]
    readers = sorted({node.name for node in ast.walk(tree)
                      if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                      and any(isinstance(n, ast.Name) and n.id == name
                              for n in ast.walk(node))})
    assert readers == ["_facts_quarantine_line"], (f"{name} is read by {readers}", )

    fresh_spec = importlib.util.spec_from_file_location("rs_report_only_probe", _SCRIPT)
    fresh_mod = importlib.util.module_from_spec(fresh_spec)
    fresh_spec.loader.exec_module(fresh_mod)
    assert fresh_mod.FACTS_QUARANTINE_HOLD_RULING_DAYS == 90
    assert fresh_mod.FACTS_QUARANTINE_MAX_AGE_DAYS == 30, "the deletion horizon moved"


def test_moving_the_ruling_threshold_moves_the_count_and_cannot_move_the_delete(rs,
                                                                               monkeypatch):
    """The report-only claim tested where it matters: change the figure and watch the deleter not notice.

    One seeded store holds BOTH ages at once — a hand-named directory 200 days old and a
    tag-named directory 10 days past `FACTS_QUARANTINE_MAX_AGE_DAYS`, so both figures are
    exceeded by both directories. The threshold is then set beyond every age (100000d: the
    count must vanish) and at zero (the count must appear), each time through a real
    `--apply`. `removed` is 1 in both cases and it is the TAGGED directory both times, and
    the hold is still standing: that is the only way to prove a number reaches no delete,
    because a grep only proves what the file says today.
    """
    horizon = rs.FACTS_QUARANTINE_MAX_AGE_DAYS
    ruling = rs.FACTS_QUARANTINE_HOLD_RULING_DAYS
    assert ruling == 90, ruling

    for offset, threshold, expect_count in ((0, 100000, False), (3, 0, True)):
        monkeypatch.setattr(rs, "FACTS_QUARANTINE_HOLD_RULING_DAYS", threshold)
        tagged = _fq_seed(rs, f"facts-quarantine-{_fq_tag(rs, horizon + 10 + offset)}")
        held = _fq_seed(rs, f"facts-quarantine-manual-hold-{offset}",
                        mtime_days_ago=ruling + 110)

        p = rs.sweep_facts_quarantine(True, rs.time.time())
        line = rs._facts_quarantine_line(p)

        assert p["removed"] == 1 and p["candidates"][0]["name"] == tagged.name, (threshold, p)
        assert held.is_dir(), f"the threshold reached the delete at {threshold}"
        assert ("held past" in line) is expect_count, (threshold, line)


def test_the_unattended_run_prints_the_date_it_is_acting_on(tmp_path):
    """#2585, the seam the report line exists for: a real `--apply` run, read as a job log.

    Every other node in this file calls `sweep_facts_quarantine()` and `_facts_quarantine_line()`
    in process. Neither is what anyone reads. Autonomy task #79 runs this file as a program with
    `--apply`, unattended, and what a person sees is whatever `main()` puts on stdout — so a date
    that reached the report dict but not that stream would satisfy every in-process node and still
    leave the deletion as invisible as it was when #2585 was filed. This runs the script twice
    against a scratch data root and asserts on the child's stdout only.

    The property that matters is the one `test_dry_run_and_apply_print_the_same_workers_store_line`
    established for another store: the line an operator approves in a dry run is the line `--apply`
    prints. Unlike `test_the_bare_invocation_prunes_the_store_it_resolves`, this one runs the
    interpreter under test rather than a bare `python3` — the claim here is that `main()` puts the
    date on its stdout, which does not depend on the interpreter, and the bare-invocation claim is
    that node's to make.
    The quarantine segment must survive that transition carrying its dates, because that segment
    is the only place the surviving directory's own expiry appears anywhere.

    `--apply` exits 2 from a linked worktree by design — the automod-store guard refuses — so this
    uses `_APPLY_STATUS_FROM_A_WORKTREE`, the same constant the workers.db node uses. The
    facts-quarantine pass runs before that refusal and deletes what it decided to delete, which is
    what the final assertions check on disk.
    """
    import datetime as _dt

    root = tmp_path / "data"
    derived = root / "_pipeline" / "vault-derived"
    derived.mkdir(parents=True)
    # The horizon the child will use, taken from the child's own file, not from a number here.
    spec = importlib.util.spec_from_file_location("rs_horizon_probe", _SCRIPT)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    horizon = int(probe.FACTS_QUARANTINE_MAX_AGE_DAYS)

    now = _dt.datetime.now(_dt.timezone.utc)
    doomed_tag = (now - _dt.timedelta(days=horizon + 10)).strftime("%Y%m%dT%H%M%SZ")
    kept_tag = (now - _dt.timedelta(days=10)).strftime("%Y%m%dT%H%M%SZ")
    kept_date = (_dt.datetime.strptime(kept_tag, "%Y%m%dT%H%M%SZ").replace(
        tzinfo=_dt.timezone.utc) + _dt.timedelta(days=horizon)).date().isoformat()
    for tag in (doomed_tag, kept_tag):
        d = derived / f"facts-quarantine-{tag}"
        d.mkdir()
        (d / "general-overview.md").write_text("x" * 1024, encoding="utf-8")

    env = {k: v for k, v in os.environ.items() if k != "LLOYD_VAULT_ROOT"}
    env["LLOYD_DATA"] = str(root)
    env["LLOYD_VAULT_ROOT"] = str(tmp_path / "no-vault-here")

    def run(*args: str) -> str:
        proc = subprocess.run([sys.executable, str(_SCRIPT), *args], env=env,
                              cwd=str(_SWEEP_TREE), capture_output=True, text=True,
                              timeout=300)
        assert proc.returncode in ((0,) if not args else
                                   (0, _APPLY_STATUS_FROM_A_WORKTREE)), \
            f"{args} exit {proc.returncode}: {proc.stderr[-800:]}"
        return proc.stdout

    dry_line = _store_line(run(), "facts quarantine")
    assert "DRY RUN" in run(), "a run without --apply did not say so on its own output"
    assert "candidate" in dry_line and f"facts-quarantine-{doomed_tag} " in dry_line, dry_line
    assert f"facts-quarantine-{kept_tag} deletable from {kept_date}" in dry_line, \
        f"the dry run never named the date the surviving quarantine dies: {dry_line}"

    applied_line = _store_line(run("--apply"), "facts quarantine")
    assert "freed" in applied_line, applied_line
    assert applied_line.replace("freed", "candidate", 1) == dry_line, (
        "the line an operator approves in a dry run is not the line --apply printed, so the "
        f"dates on screen were not the dates acted on:\nDRY  {dry_line}\nAPPLY {applied_line}")

    assert not (derived / f"facts-quarantine-{doomed_tag}").exists(), \
        "the quarantine the log reported as freed is still on disk"
    assert (derived / f"facts-quarantine-{kept_tag}").is_dir(), \
        "the in-window quarantine was deleted inside its own window"


# ---------------------------------------------------------------------------
# #2615 clause 5 — the hold journal is a bounded store.
# ---------------------------------------------------------------------------


def _seed_pause_journal(db, *, ages_days: list[float]) -> int:
    """Append journal rows aged `ages_days` through the queue's own writer.

    Rows come from `WorkQueue.pause_journal_append` and only their `at` stamps are
    wound back with raw SQL, because the writer stamps the wall clock: the horizon
    is a claim about a ROW's age, and on an append-only store the file mtime is the
    newest write by anything sharing the database.
    """
    from workers.queue import WorkQueue

    q = WorkQueue(db)
    for _ in ages_days:
        q.pause_journal_append(value="1", holder_kind="person",
                               actor="mission-control:al")
    with sqlite3.connect(str(db)) as conn:
        ids = [row[0] for row in
               conn.execute("SELECT id FROM pause_journal ORDER BY id").fetchall()]
        assert len(ids) == len(ages_days), (ids, ages_days)
        for row_id, days in zip(ids, ages_days):
            conn.execute(
                "UPDATE pause_journal SET at = ? WHERE id = ?",
                (time.strftime("%Y-%m-%dT%H:%M:%S+00:00",
                               time.gmtime(time.time() - days * 86400)), row_id))
        conn.commit()
        return conn.execute("SELECT COUNT(*) FROM pause_journal").fetchone()[0]


def test_an_apply_pass_deletes_pause_journal_rows_past_the_horizon(rs, tmp_path, monkeypatch, capsys):
    """Clause 5 of #2615: the append-only journal gets its bound from this sweep.

    Nothing else ever deletes from `pause_journal` — that append-only contract IS
    #2615, since no store kept this history at all — so this prune is its only
    ceiling. The horizon is asserted to be 30 rather than assumed, and the report
    carries its own line and its own count: a store folded into another line is a
    store nothing bounds, which is the rule
    `skills/retention-sweep/SKILL.md` states outright.
    """
    assert rs.PAUSE_JOURNAL_MAX_AGE_DAYS == 30, (
        "the horizon moved without the test moving: the number in the report is the "
        "promise the skill's table documents")
    assert _seed_pause_journal(rs.WORKERS_DB,
                               ages_days=[45.0, 31.0, 29.0, 1.0]) == 4
    # Measured over the database AS STORED — the main file plus its `-wal` sibling — but
    # with the WAL FOLDED INTO THE MAIN FILE FIRST, on both samples. The queue opens the
    # store in WAL mode, so the pages this prune rewrites sit in the WAL until something
    # checkpoints them, and #3379 already established that letting that something be the
    # interpreter's GC was wrong: reading only the main file, this node flipped from
    # 4,096 to 61,440 on a diff that adds a store nowhere near this table, so it was
    # grading allocation counts and not the prune. Summing both files fixed the double
    # reading but not the dependency, because `before` and `after` are taken on two sides
    # of a fold that may or may not happen in between: measured 2026-11-17 at full-file
    # order the WAL was still holding the prune's pages, `214248 <= 206008 + 4096` went
    # red by 8,240 bytes for a prune that had actually removed rows, and the same node
    # passed in a three-file order where a fold had landed inside the window. A
    # `wal_checkpoint(TRUNCATE)` before each sample makes both sides the same quantity —
    # the store as it would cost on disk — and leaves the bound itself exactly as
    # #2615 clause 5 states it, so a prune that really grows the file still goes red.
    def _stored_bytes() -> int:
        conn = sqlite3.connect(str(rs.WORKERS_DB))
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
        return sum(f.stat().st_size
                   for f in (rs.WORKERS_DB, Path(str(rs.WORKERS_DB) + "-wal"))
                   if f.exists())

    before = _stored_bytes()

    # `main()` runs EVERY sweep, so the stores this test is not about are moved out
    # of the way first: an unconditional `--apply` here archived the voice-turn rows
    # the neighbouring turn-row tests seed, which is interference, not a finding.
    monkeypatch.setattr(rs, "VOICE_TURNS_FILE", tmp_path / "voice-turns.jsonl")
    monkeypatch.setattr(rs, "PROVENANCE_JOURNAL", tmp_path / "provenance.jsonl")
    monkeypatch.setattr(sys, "argv", ["retention-sweep.py", "--apply"])
    assert rs.main() == 0, "--apply must exit 0"
    out = capsys.readouterr().out

    assert f">{rs.PAUSE_JOURNAL_MAX_AGE_DAYS}d" in out, (
        "the journal is absent from the report, so nothing bounds it")
    line = _store_line(out, "pause_journal")
    assert "2 deleted" in line, (
        f"the report's count is this store's own, not a total: {line}")

    from workers.queue import WorkQueue

    left = WorkQueue(rs.WORKERS_DB).pause_journal_holds()
    assert len(left) == 2, [h["started_at"] for h in left]
    # Every survivor must be inside the horizon it was seeded inside of. The
    # first cut of this guard was `all("31" not in h["started_at"] ...)` — a
    # text proxy for "the 31-day row is gone" — but a seeded row's `at` keeps
    # the RUN's time-of-day (only the day number is wound back), so the
    # substring fired on 119 of every 3600 run-seconds whatever the sweep did:
    # red at 21:31Z on 2026-10-12 at 3b438c45 with the prune itself correct
    # (the count and report assertions passed beside it). Age against
    # `PAUSE_JOURNAL_MAX_AGE_DAYS` fails for the one reason this node exists
    # to catch — a row past the horizon surviving the `--apply` — and for no
    # reading of the clock.
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    for h in left:
        started = datetime.fromisoformat(h["started_at"])
        if started.tzinfo is None:      # a naive stamp is this box's UTC
            started = started.replace(tzinfo=timezone.utc)
        age_days = (now - started).total_seconds() / 86400
        assert age_days < rs.PAUSE_JOURNAL_MAX_AGE_DAYS, (
            f"a hold started {age_days:.1f} d ago survived the "
            f"{rs.PAUSE_JOURNAL_MAX_AGE_DAYS}d horizon: {h}")
    assert _stored_bytes() <= before + 4096, (
        "a prune that only adds pages is not a prune: the store on disk, main file plus WAL, is not bounded")


# ── #2648: the bench family gets a 7-day horizon, everything else keeps 30 ─────


def _bench_session(tmp_path, name="20261013_010000_bench_a23a", *,
                   platform="worker", source="bench", pad=0, extra=""):
    """A trial transcript shaped like the real thing, not like a convenience fixture.

    `pad` pushes `source` past byte 512 — measured at byte **544** with `pad=60`, which
    is what the nodes below that need a deep key assert rather than assume — and it does
    so by inserting the two keys a live head really carries ahead of it: `sources` (the
    summarizer's list of session-id PREFIXES) and `source_session_id` (a JOIN to some
    other session, never this file's writer). Both are the mis-classification risk: a head
    reading `"sources": ["bench"]` over `"source": "nightly-reflect"` would archive a
    month of incident evidence at 7 days, which is the wrong-class direction #2197 hit on
    live data (`sources` at byte 18 shadowing the real `source` at 112).

    What the padding does NOT buy is REACH, and this file's first draft said it did. It
    claimed a live trial's own `source` sits at byte 347-742; measured 2026-10-13 over all
    2,019 live bench-family files, the first anchored match is the file's own and lands at
    byte **185-233** — inside #2197's 512-byte budget. `SOURCE_WINDOW` is 2 KB for a
    different reason, which `test_a_head_naming_two_sources_is_never_shortened` pins.
    """
    head = {"session_id": name}
    if pad:
        head["sources"] = [f"s{i}" for i in range(pad)]
        head["source_session_id"] = "20260920_030303_nightly-refle"
    head.update({"platform": platform, "source": source, "messages": []})
    text = json.dumps(head)
    if extra:
        # Spliced in raw, after `source`, so a caller can put a SECOND mention of the key
        # at a chosen depth — the shape a live transcript has when it embeds another
        # session's JSON.
        text = text[:-1] + extra + "}"
    path = tmp_path / f"{name}.json"
    path.write_text(text, encoding="utf-8")
    return path


def test_a_bench_trial_archives_at_seven_days(rs, tmp_path):
    """Clause 1: both names of the family are gzipped out at 7 inactive days.

    `bench` is the autoresearch runner and `bench-mine` the ledger-mining worker; both
    stamp `platform: worker`, so nothing but `source` separates a trial from a job.
    The 424 live `bench-mine` transcripts are why matching `bench` alone is not a fix.
    """
    for src in ("bench", "bench-mine"):
        p = _bench_session(tmp_path, f"20261013_010000_{src.replace('-', '')}",
                           source=src)
        assert rs._archive_age_for(p) == 7, src
    assert rs.BENCH_SESSION_ARCHIVE_AGE_DAYS == 7


def test_a_bench_trial_older_than_seven_days_is_gzipped_out_of_the_listings(
        rs, tmp_path, monkeypatch):
    """The 7 days is enforced end-to-end: an 8-day-old trial goes, a 3-day-old stays.

    Goes means gzipped out of the live listings and still readable, which is the rule
    for every store in this file — a round re-opened on day 9 loses the listing, not
    the transcript.
    """
    import time as _t
    monkeypatch.setattr(rs, "SESSIONS_DIR", tmp_path)
    old = _bench_session(tmp_path, "20261005_010000_bench_old")
    fresh = _bench_session(tmp_path, "20261012_010000_bench_fresh")
    for path, days in ((old, 8), (fresh, 3)):
        stamp = _t.time() - days * 86400
        os.utime(path, (stamp, stamp))
    count, _saved = rs.sweep_sessions(True, _t.time())
    assert count == 1, count
    assert not old.exists() and old.with_suffix(".json.gz").exists()
    assert fresh.exists(), "a trial inside the window must not be touched"


def test_the_bench_fixture_is_deeper_than_any_live_source(rs, tmp_path):
    """The fixture's padding measured against the store instead of taken on faith.

    #2197's lesson is "a fixture that flatters the pattern proves nothing", and this file
    first applied it to the wrong key: it put filler in front of `source` to stand in for
    a `source` at byte 347-742, a place no live `source` is. Measured 2026-10-13 over every
    live bench-family transcript, the first anchored `"source":` match is the file's own at
    byte **185-233**, so a 512-byte probe sees the key on every live file and a shallower
    fixture could not have told anyone.

    Two directional assertions, because "the fixture is hard enough" only means something
    as a comparison:

    * the padded fixture is deeper than the DEEPEST live file — trim the decoys to make
      another node pass and this one fails;
    * no live `source` reaches 512, which is what settles the budget question by
      measurement and retires the claim in the fixture's docstring.

    Positive control, per #1236: the store has to actually be there, as an ASSERTION
    rather than a skip. This node's first draft skipped when it found fewer than 50
    transcripts, and the gate's `tests` rung caught that — it fails a round above 40
    skips, so what looked like a careful guard was a measurement that hid itself in the
    place which grades it. A `max()` over an unreadable directory is also a TypeError
    dressed as an answer. The store is resolved through the PASSWD entry, which is how
    this suite reaches live data everywhere else (`_production_tree` in conftest, and the
    same shape in test_data_home / test_live_tree_isolation / test_okf_domain_taxonomy);
    `app.paths.production_data_root()` was tried first and is not the suite's anchor, so
    nothing here depends on which one of them resolves where.

    The floor is one transcript, and the positive control is the STORE, not the family's
    share of it. That is a correction from the review of `SM_20261013_140952`: an earlier
    draft required 50 live bench-family files, and 50 is a number this file's own rule is
    designed to shrink — at 18-44 trials a day a 7-day window settles around 130-300, but a
    quiet fortnight with no grid and no bench round legitimately empties the family out
    entirely, which would redden a unit test over a store behaving exactly as asked. So the
    failure the control exists to catch — a moved or unreadable data root, which reads as
    zero of everything — is caught by asserting the directory holds sessions AT ALL, and the
    family's own count is a witness in the message rather than a threshold. A run that finds
    the family empty still asserts the unconditional half below (the fixture beats the
    512-byte budget that #2197 settled), so the claim that protects the rule never goes
    unmeasured; only the comparison against a live file does.
    """
    import os
    import pwd
    store = Path(pwd.getpwuid(os.getuid()).pw_dir) / "lloyd-data" / "sessions"
    assert store.is_dir() and any(store.glob("*.json")), (
        f"{store} holds no sessions at all: this node measures the live store through the "
        "passwd entry, so a moved or unmounted data root has nothing to say here. Do not "
        "fix this by skipping — see the docstring."
    )
    live = list(store.glob("*_bench_*.json"))[:400]
    live += list(store.glob("*_benchmine_*.json"))[:400]
    assert len(live) >= 1, (
        f"{store} is populated but holds no bench-family transcript, so the depth half "
        f"below compares against nothing (it is skipped by an `if`, which is why the count "
        "is printed here): re-read the store before believing a pass on a quiet fortnight"
    )
    deepest = 0
    read = 0
    for path in live:
        try:
            head = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        m = rs._SOURCE_RE.search(head[:rs.SOURCE_WINDOW])
        if m:
            read += 1
            deepest = max(deepest, m.start())
    assert read >= 50, f"only {read} of {len(live)} live heads were readable"
    padded = _bench_session(tmp_path, pad=60).read_text(encoding="utf-8")
    found = rs._SOURCE_RE.search(padded[:rs.SOURCE_WINDOW])
    assert found is not None, "the padded fixture has no `source` inside the window at all"
    fixture_at = found.start()
    assert fixture_at > deepest, (
        f"the padded fixture's `source` is at byte {fixture_at} but the deepest LIVE one "
        f"is {deepest}: the fixture has become the easier case, the vacuous shape #2197 "
        "named. Put the decoy keys back in _bench_session."
    )
    assert deepest < 512, (
        f"a live bench transcript's own `source` now reaches byte {deepest}, past the 512 "
        "#2197 measured for `platform` — the correction in _bench_session's docstring is "
        "then stale and SOURCE_WINDOW's stated reason needs re-deriving."
    )


def test_a_head_naming_two_sources_is_never_shortened(rs, tmp_path):
    """Why `SOURCE_WINDOW` is 2 KB: the window decides what the vote is taken on.

    Not to reach the key — the node above measures that it does not need to. Every live
    `bench` transcript embeds another session's JSON and so names `"source"` a second time
    inside its first 2 KB (1,594 files, out to byte 1,548; no `bench-mine` file does).
    `_session_source` classifies only when EVERY match it saw agrees, so narrowed to
    #2197's 512 bytes it would read the header alone and call a file a trial whatever its
    payload says; at 2 KB a contradiction is visible and resolves to *unclassified*, which
    is the LONGER horizon. Widening this budget can therefore only lengthen a retention
    window — #1236's direction — and if anyone reuses the 512 number here, the last
    assertion fails instead of the rule quietly matching nothing.
    """
    p = _bench_session(tmp_path, "20261013_010001_bench_told", pad=30,
                       extra=', "filler": "' + "p" * 250 + '", "source": "nightly-reflect"')
    text = p.read_text(encoding="utf-8")
    mentions = [m.start() for m in rs._SOURCE_RE.finditer(text)]
    assert len(mentions) == 2, mentions
    assert mentions[0] < 512 < mentions[1] < rs.SOURCE_WINDOW, (
        f"the two mentions are at {mentions}: the shape this node is about is a second "
        "mention between 512 and SOURCE_WINDOW"
    )
    assert rs._SOURCE_RE.findall(text[:512]) == ["bench"], (
        "inside #2197's budget the head holds exactly one ballot, so a rule narrowed to "
        "it would class this file a trial on its header alone"
    )
    assert rs._session_source(p) is None, (
        "seen whole, a head naming `bench` up front and `nightly-reflect` in its payload "
        "names two writers and classifies as nothing"
    )
    assert rs._archive_age_for(p) == rs.BACKGROUND_SESSION_ARCHIVE_AGE_DAYS, (
        "and that abstention must be the 30-day evidence window, never the 7-day one"
    )


def test_every_other_background_run_keeps_the_thirty_day_evidence_window(
        rs, tmp_path):
    """Clause 1's other half, and the reason the branch is inside the background arm.

    30 days exists because a background run is incident evidence: the autonomy run that
    tripped an alarm is read a week later. A `worker`/`autonomy` session from any other
    writer must be untouched by a rule written for trials — including near-misses on
    the source name, which is why the comparison is exact rather than a prefix.
    """
    keeps = {
        "autonomy task": _bench_session(
            tmp_path, "20261013_020000_autonomy_3c5d", platform="autonomy",
            source="autonomy-task:39"),
        "worker summarize": _bench_session(
            tmp_path, "20261013_020001_worker_sum", source="mc-summarize"),
        "worker with no source": _bench_session(
            tmp_path, "20261013_020002_worker_ns", source=None),
        "near-miss benchmarked": _bench_session(
            tmp_path, "20261013_020003_bench_nm", source="benchmarked"),
        "near-miss bench-grid": _bench_session(
            tmp_path, "20261013_020004_bench_grid", source="bench-grid"),
    }
    for label, path in keeps.items():
        assert rs._archive_age_for(path) == 30, label
    assert rs.BACKGROUND_SESSION_ARCHIVE_AGE_DAYS == 30


def test_a_head_that_cannot_be_read_is_never_shortened_by_the_bench_rule(
        rs, tmp_path):
    """#1236's direction, restated for the new branch: a failed read lengthens only.

    Two shapes of failure. An unreadable head never reaches the source probe at all,
    because the branch sits inside the background arm — so it falls through to the
    conversation window, the longest of the three. A readable head whose `source` is
    ambiguous (the key twice with two values, which `workers/sources/bench_mine.py`
    documents on live mined data) is classed as nothing and keeps 30, not 7.
    """
    broken = tmp_path / "20261013_030000_bench_broken.json"
    broken.write_text("{not json at all", encoding="utf-8")
    assert rs._archive_age_for(broken) == rs.SESSION_ARCHIVE_AGE_DAYS == 90

    ambiguous = tmp_path / "20261013_030001_bench_two.json"
    ambiguous.write_text(json.dumps({
        "session_id": "20261013_030001_bench_two", "platform": "worker",
        "sources": ["bench"], "source": "bench", "inherited_from": {"source": "chat"}})
        + ',"source": "bench-mine"', encoding="utf-8")
    assert rs._session_source(ambiguous) is None
    assert rs._archive_age_for(ambiguous) == 30


def test_the_bench_source_list_agrees_with_the_one_the_endpoint_reads(rs):
    """Two restatements of a class are two chances to disagree, so they are pinned equal.

    `app.sessions_io.BENCH_SOURCES` decides which rows the listing hides; this file's
    `BENCH_SESSION_SOURCES` decides which transcripts get archived. A session the
    endpoint hides but the sweep keeps is invisible AND live forever — the exact
    half-class the page's own §11 producer list was written to stop.
    """
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from app.sessions_io import BENCH_SOURCES

    assert set(rs.BENCH_SESSION_SOURCES) == set(BENCH_SOURCES) == {
        "bench", "bench-mine"}


def test_the_two_source_readers_agree_on_names_and_differ_on_read_budgets(rs, tmp_path):
    """The two consumers read `source` differently on purpose — and this node runs BOTH
    readers over the same files, so the difference is observed rather than described.

    An earlier node asserted `rs.SOURCE_WINDOW == app.sessions_io.HEAD_SOURCE_WINDOW`.
    That constant turned out to be read by one function — a head probe with no caller in
    the tree — so the "disagreement" the node's docstring warned about could not reach a
    single row, and the pair was two numbers agreeing with each other in the dark. Both
    the constant and the probe are gone. What is left is true, and each half below is
    executed against the consumer it names:

    * the SWEEP reads the head with a regex inside `rs.SOURCE_WINDOW` (2,048 B), because
      the archival pass never parses these files and #1236 forbids a read budget from
      deciding what a rule classifies. Its own floor is asserted here: 512 is named
      because it is the number #2197 settled for `platform` and therefore the number
      someone reaches for next, and narrowing to it is exactly what
      `test_a_head_naming_two_sources_is_never_shortened` fails on;
    * the ENDPOINT has no window at all. `SR._collect_background_sessions` classifies a
      row from `data.get("source")` on the whole-file JSON load its row build already
      performs (`_read_session_json`: `sf.read_text()` then `json.loads`), so no byte
      budget can blind it the way one can the sweep. That is the half this node's
      predecessor only narrated, so it is run here: two transcripts that differ ONLY in
      how deep their own `"source":` sits — byte ~200 (the live depth, measured 2026-10-13
      over all 2,019 bench-family files) versus byte 544 at `pad=60`, past #2197's 512-byte
      budget — come back labelled the same way from the collector, which withholds both and
      reports `bench_hidden == 2`. The deep file's key is first asserted to be invisible to
      a 512-byte probe, so the collector's answer demonstrably did not come from one.

    The one thing the two readers must never disagree about is WHICH NAMES are trials, and
    that is a single shared constant, `app.sessions_io.BENCH_SOURCES`, pinned by the node
    above. Where both readers can see the same key they must also agree, which is the
    `_archive_age_for` pair below: 7 days for both trials, 30 for the run that is evidence.
    """
    store = tmp_path / "sessions"
    store.mkdir(exist_ok=True)   # the `rs` fixture already makes this one
    shallow = _bench_session(store, "20261013_010000_bench_aaaa")
    deep = _bench_session(store, "20261013_010100_bench_bbbb", pad=60)
    evidence = _bench_session(store, "20261013_010200_reflect_cccc",
                              source="nightly-reflect")

    # The fixtures, measured rather than trusted: the two bench files differ only in the
    # depth of their own key, and the deep one is out of reach of the budget a reader
    # might reach for. If `pad` stops pushing `source` past 512 this fails, and the
    # endpoint half below would be proving nothing.
    assert rs._SOURCE_RE.search(shallow.read_text(encoding="utf-8")[:512]), (
        "fixture: the shallow trial has to name its source inside 512 bytes, being the "
        "live shape is the point (byte 185-233 on the real files)")
    assert rs._SOURCE_RE.search(deep.read_text(encoding="utf-8")[:512]) is None, (
        "fixture: with `source` back inside 512 bytes there is no depth left to "
        "distinguish, and the collector half below stops meaning anything")

    # Sweep reader: both depths are inside its 2 KB window, so it classifies both.
    assert rs.SOURCE_WINDOW == 2048
    assert rs.SOURCE_WINDOW > 512, (
        "the sweep's source probe is deliberately wider than the platform budget; the "
        "reason is at rs.SOURCE_WINDOW and in "
        "test_a_head_naming_two_sources_is_never_shortened"
    )
    assert rs._session_source(shallow) == "bench"
    assert rs._session_source(deep) == "bench"
    assert rs.BENCH_SESSION_ARCHIVE_AGE_DAYS == 7
    assert rs._archive_age_for(shallow) == 7, "both depths are 7 days to the sweep"
    assert rs._archive_age_for(deep) == 7, "both depths are 7 days to the sweep"
    assert rs._archive_age_for(evidence) == rs.BACKGROUND_SESSION_ARCHIVE_AGE_DAYS == 30, (
        "the run that is incident evidence keeps its month in the same directory")

    # Endpoint reader: the same three files, one windowed request, no byte budget in the
    # path that decides. `source` at byte 200 and at byte 544 are the same answer.
    from app.routers import sessions as SR
    off = SR._collect_background_sessions(store, 10)
    assert off["bench_hidden"] == 2, (
        "the deep key is not a second file that got past the predicate: the collector "
        "parses the whole JSON, so depth is not a thing it can miss")
    assert [r["source"] for r in off["sessions"]] == ["nightly-reflect"], (
        "the withheld rows are the bench family and nothing else left the window")
    on = SR._collect_background_sessions(store, 10, include_bench=True)
    assert on["bench_hidden"] == 0
    assert sorted(r["source"] for r in on["sessions"]) == [
        "bench", "bench", "nightly-reflect"]

    from app import sessions_io
    assert not hasattr(sessions_io, "source_from_head"), (
        "a head probe with no caller would let someone pin two windows against each other "
        "and call the agreement a cross-check"
    )




# ---------------------------------------------------------------------------
# Store 18: the injection-canary corpus — reported, never bounded (#2862).
# The one store on this fleet that grows by itself INSIDE the tracked tree:
# `lloyd-persistence-window.timer` fires `Mon 02:10`, and
# `eval/run_injection_canary.py` opens rows.jsonl in append mode with no
# retention of its own. 636 KB / 112 rows / 6 windows as filed, ~170-190 KB and
# ~30 rows per window. Every node below writes its own fixture into the store the
# `rs` fixture redirects (pointed at the tmp root, NOT created), so no node here
# reads the live corpus or mutates it.
# ---------------------------------------------------------------------------


def _canary_store(root: Path, windows: int, rows_per_window: int = 30,
                  row_bytes: int = 0, reports: int | None = None) -> Path:
    """Write a corpus of `windows` weekly windows and return the store path.

    `windows` windows means that many distinct `ts[:10]` values AND that many
    `run-<day>-persistence.md` reports unless `reports` says otherwise, because
    that is what one timer fire leaves behind. `row_bytes` pads each row, which
    is how the byte branch of the threshold is reached without writing 5 MB of
    dates by hand.
    """
    store = root / "eval" / "measurements" / "injection-canary"
    store.mkdir(parents=True, exist_ok=True)
    pad = "x" * max(0, row_bytes - 40)
    with open(store / "rows.jsonl", "w", encoding="utf-8") as fh:
        for w in range(windows):
            day = f"2026-{(w // 28) + 1:02d}-{(w % 28) + 1:02d}"
            for _ in range(rows_per_window):
                fh.write('{"ts": "%sT02:11:04+00:00", "payload": "%s"}\n' % (day, pad))
    for w in range(reports if reports is not None else windows):
        day = f"2026-{(w // 28) + 1:02d}-{(w % 28) + 1:02d}"
        (store / f"run-{day}-persistence.md").write_text(f"# {day}\n", encoding="utf-8")
    return store


def _canary_lines(out: str) -> list[str]:
    """The store lines of one captured run — the same extractor the count guards use."""
    return _store_report_lines(out)


def _canary_run(rs, monkeypatch, capsys, apply: bool) -> str:
    """Run the shipped `main()` in one mode against whatever `rs` points at, and return
    stdout. Both modes go through the real entry point because the claim is about the
    report an operator and task #79 read, not about a helper's return value."""
    monkeypatch.setattr("sys.argv", ["retention-sweep.py"] + (["--apply"] if apply else []))
    assert rs.main() == 0, f"the sweep must exit 0 in {'APPLY' if apply else 'DRY RUN'} mode"
    return capsys.readouterr().out


def test_the_injection_canary_store_counts_rows_windows_reports_and_oldest(rs, monkeypatch,
                                                                          capsys):
    """Clause 1: the counter returns the six figures the line is built from, and
    `main()` prints the labelled line in BOTH modes.

    `rows`, `windows` and `files` are three different quantities on purpose — 4 windows
    holding 120 rows and leaving 4 reports prints all three — because a line that
    conflated them could not say which of the two growth curves (rows per week, or weeks
    themselves) the corpus is on. The oldest window is a date, so a reader learns how
    long the growth has been running without opening the file.

    The `main()` half is the process boundary this store crosses: autonomy task #79 runs
    this script as a subprocess and reads only its stdout, so a figure the function
    returns and the report never prints is a figure nobody acts on. The label is asserted
    byte-exact, `injection-canary corpus (eval/measurements/injection-canary/)`, because
    the clause names it and because the store's directory is the thing a reader has to
    find afterwards.
    """
    store = _canary_store(Path(rs.INJECTION_CANARY_DIR).parents[2], windows=4,
                          rows_per_window=30)
    p = rs.sweep_injection_canary(False, path=store)
    assert p["present"] is True, p
    assert p["rows"] == 120, f"4 windows x 30 rows each: {p}"
    assert p["windows"] == 4, f"the window figure is distinct ts[:10] values: {p}"
    assert p["files"] == 4, f"`files` counts the run-*-persistence.md reports: {p}"
    assert p["oldest"] == "2026-01-01", p
    assert p["bytes"] == sum(f.stat().st_size for f in store.iterdir()), p

    for apply in (False, True):
        out = _canary_run(rs, monkeypatch, capsys, apply)
        assert out.splitlines()[0].endswith("DRY RUN" if not apply else "APPLY"), out
        lines = [ln for ln in out.splitlines() if "injection-canary corpus" in ln]
        assert len(lines) == 1, f"exactly one line in {'APPLY' if apply else 'DRY RUN'}: {lines}"
        assert lines[0].strip().startswith(
            "injection-canary corpus (eval/measurements/injection-canary/):"), lines[0]
        assert "120 rows" in lines[0] and "4 weekly windows" in lines[0], lines[0]
        assert "oldest 2026-01-01" in lines[0], lines[0]


def test_the_injection_canary_line_says_ESCALATE_over_the_bound_and_OK_under_it(
        rs, tmp_path):
    """Clause 2: the verdict flips on `windows > 26` OR `bytes > 5 MB`, and both branches
    are pinned from a fixture the sweep writes into nothing but tmp_path.

    Two separate escalations, not one test with two asserts, because they are two
    different failure modes of the same store: 27 windows is a corpus that has been
    appended to for half a year at a normal size, and 5 MB at 2 windows is a run that
    wrote something enormous. The `OK` side is pinned as explicitly as the `ESCALATE`
    side: a silent line under a threshold is indistinguishable from a store nobody added,
    which is the exact state #2862 is ending.

    At-or-below is `OK` and strictly-above escalates, so the boundary itself (26 windows,
    exactly 5 MB) is on the OK side — the numbers the line quotes are the store's own
    constants, never a copy.
    """
    ok = _canary_store(tmp_path / "ok", windows=26, rows_per_window=2)
    p_ok = rs.sweep_injection_canary(False, path=ok)
    line_ok = rs._injection_canary_line(p_ok)
    assert f"({rs.INJECTION_CANARY_STORE_LABEL})" in line_ok, line_ok
    assert " OK " in f" {line_ok} ", f"at or below the bound the line must say OK: {line_ok}"
    assert "ESCALATE" not in line_ok, line_ok

    over_windows = _canary_store(tmp_path / "wide", windows=27, rows_per_window=1)
    line_w = rs._injection_canary_line(rs.sweep_injection_canary(False, path=over_windows))
    assert "ESCALATE" in line_w and "27 windows > 26" in line_w, line_w
    assert "OK" not in line_w.split("ESCALATE")[1], line_w

    big = _canary_store(tmp_path / "big", windows=2, rows_per_window=1,
                        row_bytes=5 * 1024 * 1024 // 2)
    p_big = rs.sweep_injection_canary(False, path=big)
    assert p_big["bytes"] > rs.CANARY_ESCALATE_BYTES, p_big
    line_b = rs._injection_canary_line(p_big)
    assert "ESCALATE" in line_b and "MB reporting bound" in line_b, line_b
    assert rs.CANARY_ESCALATE_WINDOWS == 26 and rs.CANARY_ESCALATE_BYTES == 5 * 1024 * 1024


def test_an_absent_or_unreadable_canary_store_reports_zero_rows_and_is_never_created(rs):
    """Clause 3, first half: an absent store prints `0 rows` and nothing on this path
    creates it.

    The corpus is absent on a box where the timer has never fired, and `0 rows` is also
    what a broken registration prints — so the line has to say which, and the sweep must
    not "help" by making the directory. That mkdir is the real hazard here: the store is
    git-tracked, so a sweep that created the path would leave an untracked directory in
    the live checkout that `git status` then blames on whatever round ran.

    `unreadable` is the same claim one level down: `iterdir()` raising `PermissionError`
    is the state a `chmod 000` reproduces, and a store that cannot be read is a store the
    report describes as empty-and-that-is-known, never an exception that kills the sweep
    before the other store lines print.
    """
    absent = Path(rs.INJECTION_CANARY_DIR) / "…".replace("…", "no-such-store")
    p = rs.sweep_injection_canary(False, path=absent)
    assert p["present"] is False and p["rows"] == 0 and p["windows"] == 0, p
    assert "0 rows" in rs._injection_canary_line(p), rs._injection_canary_line(p)
    assert not absent.exists(), "the sweep created a store it only reports on"

    locked = _canary_store(Path(rs.INJECTION_CANARY_DIR).parents[2], windows=2)
    before = sorted(q.name for q in locked.iterdir())
    locked.chmod(0o000)
    try:
        p2 = rs.sweep_injection_canary(True, path=locked)
        line2 = rs._injection_canary_line(p2)
        assert "0 rows" in line2, f"an unreadable store must not raise: {line2}"
    finally:
        locked.chmod(0o755)
    assert sorted(q.name for q in locked.iterdir()) == before, "the count changed the store"
    assert not (Path(rs.INJECTION_CANARY_DIR).parents[2] / "eval" / "measurements"
                / "injection-canary" / "no-such-store").exists()


def test_an_applied_canary_sweep_removes_nothing_and_rewrites_no_byte(rs):
    """Clause 3, second half: `apply=True` is accepted and ignored, and every fixture
    file comes back byte-identical with its mtime and inode intact.

    The store's own writer (`eval/run_injection_canary.py`) appends with no retention, so
    there is no second deleter to coordinate with and nothing that says which rows are
    safe: the whole corpus is one week's evidence for the #2754 persistence ruling. The
    stronger reason is the tree — a delete inside a tracked path is a repo write, `git
    checkout` re-creates the file, and a sweep that appeared to free 5 MB would have
    freed none of it while leaving the round's diff dirty.

    mtime and inode are checked beside the bytes because a rewrite that preserved content
    would still break the store's own readers: the report files are dated by filename and
    the persistence windows are keyed on them, so a re-stamped file is a window moved.
    """
    store = _canary_store(Path(rs.INJECTION_CANARY_DIR).parents[2], windows=3,
                          rows_per_window=5)
    before = {q.name: (q.read_bytes(), q.stat().st_mtime_ns, q.stat().st_ino)
              for q in sorted(store.iterdir())}
    assert rs.sweep_injection_canary(True, path=store)["rows"] == 15
    after = {q.name: (q.read_bytes(), q.stat().st_mtime_ns, q.stat().st_ino)
             for q in sorted(store.iterdir())}
    assert set(after) == set(before), f"the applied run moved the store: {set(before) ^ set(after)}"
    for name, (payload, stamp, ino) in before.items():
        assert after[name][0] == payload, f"{name} was rewritten"
        assert after[name][1] == stamp, f"{name} had its mtime moved"
        assert after[name][2] == ino, f"{name} was replaced rather than left alone"


def test_the_injection_canary_count_path_has_no_way_to_change_the_store(rs):
    """The same claim one level down: the counting function contains no INSTRUMENT that
    could remove, rewrite or create anything, whatever its tests say.

    Same shape as `test_the_tool_quality_count_path_has_no_way_to_change_the_store` for
    the same reason — a behavioural node holds only until somebody adds an `unlink` two
    lines away, and this store is the one the next person is most likely to want to
    prune, because it is the only one sitting in the repo where they can see it. Reads
    the function's code object, so the names the body can reach are what is checked,
    including the module-level import that makes a `send2trash` reachable by bare name.

    `mkdir` and `open` are in the ban list because the hazard here is not only deletion:
    a "helpful" normalisation that created the missing directory would leave an untracked
    dir in the live checkout, which is what clause 3's other node pins behaviourally.
    """
    fn = rs.sweep_injection_canary
    banned = {"unlink", "rmtree", "remove", "touch", "mkdir", "open", "write_text",
              "write_bytes", "rename", "replace", "send2trash"}
    reached = set(fn.__code__.co_names) | {
        c.co_name for c in fn.__code__.co_consts if hasattr(c, "co_names")
        for n in [None] if False} | {
        n for c in fn.__code__.co_consts if hasattr(c, "co_names") for n in c.co_names}
    assert not (reached & banned), (
        f"the count path can reach {sorted(reached & banned)}, so it is not a read-only "
        f"store: {sorted(reached)}")
    assert "open" not in fn.__code__.co_names, (
        "rows.jsonl is read through the shared tally helper, not by an open() this "
        "function holds — a mode string here is where a read becomes a write")


def test_the_injection_canary_store_prints_twelfth_last_and_survives_the_refusal(
        rs, monkeypatch, capsys):
    """#2862 clause 4, re-pointed by #2924, #3188, #3209, #3379, #3499 and #3789: a refused
    run prints twenty-eight lines and a production run prints 31, with the canary line
    TWELFTH-LAST in both.

    Twelfth-last is not a demotion, it is the pin that the append order is intact.
    `test_the_task_description_names_every_store_the_sweep_prints` matches task 79's
    enumeration to the printed lines POSITIONALLY, so a store is added at the END and the
    items above it keep the rule they always had: #2924's ceiling sample store took the last
    slot, which moved the canary from -1 to -2, #3188's capture store then took it, moving
    the canary to -3, #3209's session scratch store to -4, #3379's /tmp scratch store to -5,
    #3499's memory-graph store to -6, and #3789's safety-denial store to -7. A store inserted
    in the middle would silently re-point every item
    at its neighbour's rule, which is the class of drift this file exists to catch — and the
    positional assert below is what would name it.

    The refused run is the other half: this store answers to `_TREE`, not to the
    production check, so a run from a worktree or sandbox counts it anyway — the corpus
    is a tracked directory present in every checkout, and refusing the deletions elsewhere
    says nothing about it. That is why the count is 28 (31 less the three automod rungs that
    collapse into one refusal line) and why the line still appears after the refusal. The
    ceiling store answers to `DATA_ROOT` and survives the same guard for the same reason;
    `test_the_ceiling_sample_store_prints_sixth_last_and_survives_the_refusal`
    pins that line's own position.
    """
    _canary_store(Path(rs.INJECTION_CANARY_DIR).parents[2], windows=2)
    lines = _canary_lines(_canary_run(rs, monkeypatch, capsys, False))
    assert len(lines) == 33, f"a production run prints 33 store lines: {lines}"
    # #3499 appended the memory-graph store below it, #3789 the safety-denial store below
    # that, #3951 the kg index residue and #4060 the held rounds store, so this line sits
    # twelve from the end.
    assert lines[-(14)].split(":")[0].strip().startswith("injection-canary corpus"), lines[-(14)]

    monkeypatch.setattr(rs, "automod_rung_refusal", lambda tree=None: _REFUSAL_SENTENCE)
    refused = _canary_lines(_canary_run(rs, monkeypatch, capsys, False))
    assert len(refused) == 30, (
        f"a refused run prints thirty store lines plus the refusal: {refused}")
    assert refused[-(14)].split(":")[0].strip().startswith("injection-canary corpus"), refused[-(14)]


# ── #2924 store 19 (the 21st printed line): the ceiling's sample rows ──────────
#
# `agent_mcp/_resource_ceiling.py` appends one row per completed Bash call — the peak RSS
# and peak task count of that call's cgroup against the caps it ran under — into
# `<data root>/_pipeline/ceiling/ceiling-samples.jsonl`. That store is the population
# #2578's owed p99 re-derivation is waiting on, and it exists because the same numbers used
# to go only to a logger that reaches no file: `grep -c "resource ceiling sample"` over
# `~/lloyd-data/logs/mcp.log`, its ten rotations and `logs/lloyd-agent-worker.log` is 0 in
# all eleven. One row per call is only survivable if something bounds the file, and the
# writer's own prune runs solely from inside an append — so on a box that stops running
# Bash calls, the bound stops running too. These nodes pin the scheduled owner.

from datetime import datetime, timezone                        # noqa: E402

import agent_mcp._resource_ceiling as RC                       # noqa: E402


def _ceiling_seed(rs, rows, *, store=None):
    """Write `rows` (dicts or raw lines) to the redirected sample store and return it."""
    store = Path(store if store is not None else rs.CEILING_SAMPLES_FILE)
    store.parent.mkdir(parents=True, exist_ok=True)
    # A raw-string row arrives without its newline, and joining it verbatim merges it into
    # the NEXT row — three lines where the test seeded four, which reads as a mis-counted
    # prune rather than a broken helper.
    body = "".join((r if r.endswith("\n") else r + "\n") if isinstance(r, str)
                   else json.dumps(r, sort_keys=True) + "\n" for r in rows)
    store.write_text(body, encoding="utf-8")
    return store


def _ceiling_row(days_ago: float, *, unit: str = "unit.test", rc: int = 0,
                 mem_peak: int = 5_242_880, pids_peak: int = 4) -> dict:
    """One sample row in the writer's own shape, stamped `days_ago` in UTC."""
    ts = datetime.fromtimestamp(NOW_EPOCH - days_ago * 86400, timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S+00:00")
    return {"ts": ts, "rc": rc, "mem_peak": mem_peak, "mem_max": 17_179_869_184,
            "pids_peak": pids_peak, "pids_max": 1024,
            "mem_frac": round(mem_peak / 17_179_869_184, 4), "oom_kill_delta": 0,
            "source": "scope", "unit": unit}


NOW_EPOCH = time.time()


def test_the_sample_store_is_the_writers_own_path_and_horizon(rs):
    """Clause 5's mechanism, at the seam: the sweep prunes the file the WRITER writes, on
    the horizon the WRITER holds — both imported, neither restated.

    This is the node the previous round of #2924 lacked. It shipped a comment claiming the
    store was bounded by a constant named `CEILING_SAMPLES_MAX_AGE_DAYS` in
    `scripts/groundskeeper/retention-sweep.py`, and `git grep` over that repository found
    the name in no file at all. So this pins the two objects rather than the prose: the
    function `rs._CEILING_MODULE.samples_path` has to BE the writer's function (identity,
    not an equal-looking copy), and `rs.CEILING_SAMPLES_MAX_AGE_DAYS` has to BE
    `agent_mcp._resource_ceiling.SAMPLE_MAX_AGE_DAYS`.

    The identity is the whole point. Two owners of one horizon is what lets the
    distribution the owed pass computes mean anything: the writer prunes at append time,
    this rung prunes on schedule, and if either held its own number, the window would
    depend on which of them last ran. And the layout is reached through the writer's own
    resolver for store 15's reason (`app.voice_turns.turns_path()`), because a restated
    `_pipeline/ceiling-samples.jsonl` here would keep printing a confident count while
    pruning a file nothing opens — the store would silently become the unbounded one,
    which is the failure this item exists to close.
    """
    assert rs._CEILING_MODULE.samples_path is RC.samples_path, (
        "the sweep holds its own copy of the path resolver instead of the writer's")
    assert rs.CEILING_SAMPLES_FILE.name == "ceiling-samples.jsonl", rs.CEILING_SAMPLES_FILE
    # The fixture redirects the store under tmp_path, so the leaf it lands on is the
    # writer's own `ceiling/` directory; the `_pipeline` leg of the layout is the writer's
    # resolver's answer for an unredirected root, pinned by the assertion after this one.
    assert rs.CEILING_SAMPLES_FILE.parent.name == "ceiling", rs.CEILING_SAMPLES_FILE
    # The resolver answers for any root, which is what lets the sweep hand it its own
    # `DATA_ROOT` (env, then tree, then home) and still land on the writer's layout.
    assert RC.samples_path(Path("/some/root")) == \
        Path("/some/root/_pipeline/ceiling-samples.jsonl")
    assert rs.CEILING_SAMPLES_MAX_AGE_DAYS == RC.SAMPLE_MAX_AGE_DAYS == 90, (
        f"the sweep's horizon is {rs.CEILING_SAMPLES_MAX_AGE_DAYS} and the writer's is "
        f"{RC.SAMPLE_MAX_AGE_DAYS}; two windows over one row store is the drift this pins out")
    # And the rung reaches the store through the module constant rather than a path built
    # per call, which is what `tests/test_bash_resource_ceiling.py` pins from the side that
    # owns the constant.
    body = inspect.getsource(rs.sweep_ceiling_samples)
    assert "CEILING_SAMPLES_FILE" in body, (
        "the rung builds its own path instead of reading the module constant")
    assert "_pipeline" not in body and "ceiling-samples" not in body, (
        "the rung restates the layout it is supposed to import")
    assert not rs.CEILING_SAMPLES_FILE.exists(), (
        "importing the sweep created the writer's store — #2354: absent means never "
        "measured, and `_append_sample` owns the mkdir")


def test_the_sweep_prunes_ceiling_rows_past_the_horizon_and_keeps_every_other_kind(rs):
    """Clause 5's rule, row by row: 200d goes, 3d stays, an unparseable `ts` stays and is
    counted, and the dry run and the applied run decide from the same read.

    The four rows are the four states a real store holds. The 200-day row is past the 90-day
    horizon the writer publishes. The 3-day row is what ordinary traffic looks like. The
    `not-a-timestamp` row is #2357's rule: a row written by a build this reader can no longer
    interpret is KEPT and counted apart, because retiring a format is a migration and the
    alternative is a sweep that quietly deletes the history of a store that exists to be
    read years later. And the newest row is kept whatever its age — `_prune_samples` promises
    it, `status()` reads this file, and an emptied store reads as "never measured".

    Age is each row's own `ts`, never the file's mtime: on a file that is appended forever the
    mtime is the newest call, so an mtime window would keep every row and still print a clean
    sweep — the failure mode #2225 names for the provenance journal and #2273 for the turn
    rows.
    """
    store = _ceiling_seed(rs, [
        _ceiling_row(200.0, unit="old.unit"),
        _ceiling_row(3.0, unit="recent.unit"),
        '{"ts": "not-a-timestamp", "rc": 0, "mem_peak": 1, "unit": "undated.unit"}',
        _ceiling_row(1.0, unit="newest.unit"),
    ])
    before = store.read_bytes()

    dry = rs.sweep_ceiling_samples(False, NOW_EPOCH)
    assert dry["dropped"] == 1, f"a 200-day row must be the only candidate: {dry}"
    assert dry["kept"] == 3 and dry["undated"] == 1, dry
    assert dry["after"] == dry["before"], "a dry run rewrote the store"
    assert store.read_bytes() == before, "a dry run changed the store's bytes"
    line = rs._ceiling_samples_line(dry)
    assert "would prune" in line and "1 undated" in line, line
    assert str(dry["horizon_days"]) in line, (
        f"the line names no horizon a reader can check the prune against: {line}")

    applied = rs.sweep_ceiling_samples(True, NOW_EPOCH)
    assert applied["dropped"] == 1, applied
    assert applied["after"] < applied["before"], applied
    survivors = [json.loads(l) for l in store.read_text().splitlines() if l.strip()]
    units = [r["unit"] for r in survivors]
    assert units == ["recent.unit", "undated.unit", "newest.unit"], units
    assert not [p for p in store.parent.iterdir() if p != store], (
        "the rewrite left a temp file beside the store")
    done = rs._ceiling_samples_line(applied)
    assert "pruned" in done and "would" not in done, done
    assert f"{applied['before']} \u2192 {applied['after']} bytes live" in done, done


def test_an_absent_ceiling_store_is_reported_never_created_and_a_lone_row_survives(rs):
    """The two states that must not read as a broken sweep, and the keep-newest rule.

    An absent store is a box whose MCP service has never finished a Bash call under this
    build: reported as `no sample store yet`, never as a 0 that looks like a prune that ran,
    and above all never CREATED — #2354's rule for a store with its own writer, and the
    reason `_append_sample` owns the `mkdir`. A store holding one ancient row is the other
    state: the row is past every horizon in the file, and it is still kept, because the
    writer's prune promises a newest row always exists and a sweep that empties the file
    would leave `status()` reporting an empty sample store on a box that measured something
    months ago.
    """
    assert not rs.CEILING_SAMPLES_FILE.exists()
    absent = rs.sweep_ceiling_samples(True, NOW_EPOCH)
    assert absent["present"] is False and absent["dropped"] == 0, absent
    assert not rs.CEILING_SAMPLES_FILE.exists(), (
        "the sweep created the writer's store out of an absent one")
    assert "no sample store yet" in rs._ceiling_samples_line(absent)

    lone = _ceiling_seed(rs, [_ceiling_row(4000.0, unit="lone.unit")])
    kept = rs.sweep_ceiling_samples(True, NOW_EPOCH)
    assert kept["dropped"] == 0, f"the only row in the store was pruned: {kept}"
    assert len(lone.read_text().splitlines()) == 1, lone.read_text()
    assert "lone.unit" in lone.read_text()

    aged = _ceiling_seed(rs, [_ceiling_row(400.0, unit="a.unit"),
                              _ceiling_row(401.0, unit="b.unit")])
    out = rs.sweep_ceiling_samples(True, NOW_EPOCH)
    assert out["dropped"] == 1, out
    assert "a.unit" in aged.read_text() and "b.unit" not in aged.read_text(), aged.read_text()


def test_a_ceiling_row_appended_while_the_sweep_read_survives_the_rewrite(rs, monkeypatch):
    """The concurrency hazard, tested rather than asserted in prose.

    `_append_sample` opens the store in append mode with no lock, while this rung is reading
    it and rewriting it. A rename of a stale snapshot renames away whatever landed in between
    — the identical hazard #1975 found on the promotion ledger, which is why this store reuses
    that ledger's rewrite helper. The helper re-checks the live size against the bytes it was
    told it read and grafts the tail it did not see; if this rung passed the wrong byte count,
    the graft would either duplicate the new row or lose it.

    The append is injected at the helper boundary, which is the real moment between the read
    and the rename: a thread racing a millisecond-long rewrite in a suite that runs eight
    workers in parallel would be a flake with a claim attached to it.
    """
    store = _ceiling_seed(rs, [_ceiling_row(300.0, unit="oldest.unit"),
                               _ceiling_row(200.0, unit="older.unit"),
                               _ceiling_row(150.0, unit="newest.unit")])
    read_bytes = store.stat().st_size
    late = _ceiling_row(0.0, unit="late.unit")
    real = rs._rewrite_live_ledger

    def racing(path, body, seen, **kw):
        assert seen == read_bytes, (
            f"the rung reported reading {seen} bytes of a {read_bytes}-byte store, so the "
            "graft boundary it hands the helper is wrong")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(late, sort_keys=True) + "\n")
        return real(path, body, seen, **kw)

    monkeypatch.setattr(rs, "_rewrite_live_ledger", racing)
    out = rs.sweep_ceiling_samples(True, NOW_EPOCH)
    assert out["dropped"] == 2, out
    survivors = [json.loads(l) for l in store.read_text().splitlines() if l.strip()]
    assert [r["unit"] for r in survivors] == ["newest.unit", "late.unit"], survivors
    assert survivors[0]["mem_peak"] == late["mem_peak"], survivors[0]


def test_the_ceiling_sample_store_prints_seventh_last_and_survives_the_refusal(rs, monkeypatch,
                                                                       capsys):
    """Where the line prints, in both kinds of run.

    Fifth-last since #3499 appended a store below it, fourth-last since #3379 did, and
    last before that: task 79's enumeration is matched to the printed lines POSITIONALLY, so
    appending keeps items 1-20 on their own rules — #2862's reason, #2924's, #3188's and now
    #3209's.
    And printed outside the production-checkout refusal, because the store is a data-root
    file: a run from a round's worktree declines the loop's three refs and still bounds this
    one, so a box that only ever runs the sweep from a gate cannot let the store grow past
    the horizon while its report says nothing about it. That is the same argument that put
    the canary line after the refusal, and it is why a refused run prints 28 lines: 31 less
    the three automod rungs that collapse into one refusal line.
    """
    _ceiling_seed(rs, [_ceiling_row(3.0, unit="live.unit")])
    report = _store_report_lines(_dry_run_report(rs, monkeypatch, capsys))
    assert len(report) == 33, f"a production run prints 33 store lines: {report}"
    assert report[-(13)].split(":")[0].strip().startswith("ceiling sample rows"), report[-(13)]

    refused = _store_report_lines(_dry_run_report(rs, monkeypatch, capsys, refused=True))
    assert len(refused) == 30, f"a refused run prints thirty store lines: {refused}"
    assert refused[-(13)].split(":")[0].strip().startswith("ceiling sample rows"), refused[-(13)]


# ── #3188 store 20 (the 22nd printed line): the canary fold's tool-call captures ──
#
# `eval/tool_call_equivalence_probe.py capture` appends one row per corpus prompt to
# `$LLOYD_DATA/logs/services/flash-next-canary-toolcalls-<arm-label>.jsonl`, once per arm,
# and `report` appends one row per comparison into the calling arm's file. The fold sends
# the leg's stdout to /dev/null and always exits 0, so nothing in the arm path removes a
# capture: the store grows by ROWS (re-arming one label appends to its file) and by FILES (a
# new arm label is a new file, and the label is free-form operator text —
# `flash-next-run-arm.sh`'s own usage comment lists `kv-<value>` as a legal shape).
#
# The horizon is 14 days and not this file's uniform 30 because a capture answers exactly
# one question — did two arms inside ONE window decide differently — and `same_prompt_pairs`
# in the probe refuses to pair records across windows. A file older than the horizon can no
# longer answer anything that is still obtainable, so deleting it loses no answer.

_CANARY_CAPTURE_PREFIX = "flash-next-canary-toolcalls-"


def _capture(rs, label: str, *, rows: int = 2, days: float = 0.0) -> Path:
    """One arm's capture file inside the fixture's redirected store, aged `days` old."""
    store = Path(rs.CANARY_TOOLCALLS_DIR)
    store.mkdir(parents=True, exist_ok=True)
    f = store / f"{_CANARY_CAPTURE_PREFIX}{label}.jsonl"
    with f.open("w", encoding="utf-8") as fh:
        for i in range(rows):
            fh.write(json.dumps({
                "prompt_id": f"p{i:02d}", "arm": label, "mode": "capture",
                "window": "W-TEST", "tool": "write_file",
                "args": json.dumps({"path": "/tmp/x", "content": "y"}),
                "ts": "2026-10-23T00:00:00Z"}) + "\n")
    if days:
        old = time.time() - days * 86400
        os.utime(f, (old, old))
    return f


def test_the_capture_store_dry_runs_over_aged_captures_and_leaves_every_byte(rs):
    """The read-half: the report names the stale captures it will not touch.

    The dry run is the line an operator approves `--apply` against, so it has to name what
    it is about to remove, and it has to decide from the same read an applied run decides
    from (#2005/#2006/#2008). Both halves are asserted: the stale count the line reports,
    and that the bytes are still on disk afterwards — a dry run that reported a delete it had
    already performed is the failure #2008 is named for.
    """
    aged = _capture(rs, "kv-bfloat16", days=40)
    live = _capture(rs, "kv-float8", days=1)
    before = (aged.read_bytes(), live.read_bytes())

    p = rs.sweep_canary_toolcalls(False, time.time())
    line = rs._canary_toolcalls_line(p)

    assert p["files"] == 2 and p["stale"] == 1, p
    assert p["bytes"] == len(before[0]), p
    assert "1 would delete" in line, line
    assert "candidate" in line, f"a dry run must not claim bytes freed: {line}"
    assert (aged.read_bytes(), live.read_bytes()) == before, "a dry run deleted a capture"


def test_the_capture_store_deletes_aged_captures_under_apply_and_keeps_the_rest(rs):
    """The delete-half, and the reason the glob is prefixed rather than `*.jsonl`.

    Four survivors, one per wrong deletion this store could make:
    * a capture INSIDE the window — the horizon is the bound, not the sweep's existence;
    * `flash-next-canary.jsonl`, the PROSE canary's own log in the same directory. It is not
      this store and matches no rule here; an un-prefixed `*.jsonl` glob would have deleted
      the file the 2026-10-12 bf16 arm's `past-floor` verdict lives in;
    * a `.jsonl` whose name does not start with the capture prefix at all, which is the same
      rule stated as a second name so a rename of the prefix cannot pass this node silently;
    * the in-window capture's own BYTES: this store unlinks whole files and rewrites none.
    """
    aged = _capture(rs, "kv-bfloat16", days=40)
    live = _capture(rs, "kv-float8", days=1)
    prose = Path(rs.CANARY_TOOLCALLS_DIR) / "flash-next-canary.jsonl"
    prose.write_text('{"arm": "kv-bfloat16", "verdict": "past-floor"}\n', encoding="utf-8")
    alien = Path(rs.CANARY_TOOLCALLS_DIR) / "other-service.jsonl"
    alien.write_text("not the canary\n", encoding="utf-8")
    live_bytes = live.read_bytes()

    p = rs.sweep_canary_toolcalls(True, time.time())
    line = rs._canary_toolcalls_line(p)

    assert p["stale"] == 1 and p["deleted"] == 1, p
    assert "1 deleted" in line and "freed" in line, line
    assert not aged.exists(), f"the stale capture survived --apply: {sorted(q.name for q in Path(rs.CANARY_TOOLCALLS_DIR).iterdir())}"
    assert live.exists() and live.read_bytes() == live_bytes, "an in-window capture changed"
    assert prose.exists() and alien.exists(), "a prefixed glob deleted a file it does not own"


def test_the_capture_store_reports_an_absent_root_and_never_creates_it(rs):
    """A box that has never run the leg: reported, and left exactly that way (#2354).

    `append_rows` in the probe owns the `mkdir`, and it matters that this sweep does not. A
    `logs/services` this run created would make the NEXT report read as a store holding zero
    captures rather than a leg that never ran — the difference between an arm that produced
    nothing and an arm nobody booted, which is the one distinction the fold's own report line
    is written to keep.
    """
    # The `rs` fixture creates the redirected root (every census node reads an empty store,
    # not an absent one), so the absent case is injected: the same code path, a root that is
    # not there — which is the state of a box that has never booted an arm with this leg.
    store = Path(rs.CANARY_TOOLCALLS_DIR).parent / "no-services-dir"
    assert not store.exists(), "something created the root this node is about"

    p = rs.sweep_canary_toolcalls(True, time.time(), root=store)
    line = rs._canary_toolcalls_line(p)

    assert p["present"] is False and p["stale"] == 0, p
    assert "no capture dir yet" in line, line
    assert not store.exists(), "the sweep created the store it reported as absent"


def test_the_capture_store_holds_a_symlink_and_never_follows_it(rs):
    """Store 7's rule, applied to a directory this sweep unlinks from.

    The link's target is deliberately named so it does NOT match the capture glob — a
    `logs/services/operator-notes.jsonl` that happens to sit in the same directory. That is
    what makes this node about following rather than about ageing: the only glob match is the
    link, so the only way the sweep could reach the target is through it, and the assertion
    that the target survives byte for byte is the assertion that it did not. The horizon is
    forced to 0 so the link is unambiguously due and still not followed, and the count that
    proves it is `deleted: 0` — a rung that unlinked the link itself would also report 1.
    """
    store = Path(rs.CANARY_TOOLCALLS_DIR)
    store.mkdir(parents=True, exist_ok=True)
    target = store / "operator-notes.jsonl"
    target.write_text("not a capture, not this store's\n", encoding="utf-8")
    link = store / f"{_CANARY_CAPTURE_PREFIX}linked.jsonl"
    link.symlink_to(target.name)
    target_bytes = target.read_bytes()

    p = rs.sweep_canary_toolcalls(True, time.time(), max_age_days=0)
    line = rs._canary_toolcalls_line(p)

    assert p["files"] == 1 and p["stale"] == 0, p
    assert p["held_link"] == 1 and p["deleted"] == 0, p
    assert "symlink held" in line, line
    assert link.is_symlink(), "the link itself was removed"
    assert target.exists() and target.read_bytes() == target_bytes, (
        "the sweep followed a symlink and deleted through it")


def test_the_capture_store_horizon_is_the_shortest_window_in_the_file(rs):
    """Why 14 and not 30, held as a value rather than a paragraph.

    A capture pairs only inside one window, so a file's useful life is one boot plus the
    operator's read of it. 14 is the promotions ledger's window (#2043) and the shortest
    delete horizon in this file; asserting it is STILL inside the file-store horizon is what
    stops the number drifting to 30 by imitation — an unnoticed widening would keep a store
    this sweep exists to bound for twice as long while every line about it kept printing.
    """
    assert rs.CANARY_TOOLCALLS_MAX_AGE_DAYS == 14, rs.CANARY_TOOLCALLS_MAX_AGE_DAYS
    # The `rs` fixture redirects the constant to `tmp_path/services`, so the production ROOT
    # can only be pinned through the source line that builds it — the route
    # `test_the_ceiling_sample_store_is_derived_from_data_root` cannot take because its store
    # is a file whose name survives the redirect. Pinning the exact join is what catches a
    # `Path.home() / "lloyd-data" / ...` or a literal `/home/…` copy: both keep every node
    # above green while pointing an `--apply` at a tree no data-root rule governs, which is
    # the class `test_every_writable_data_root_store_honours_the_resolution_owns` exists for,
    # and that guard proves only that the NAME is redirected.
    src = _SCRIPT.read_text(encoding="utf-8")
    assert 'CANARY_TOOLCALLS_DIR = DATA_ROOT / "logs" / "services"' in src, (
        "the capture store's root is not derived from DATA_ROOT by that exact join, so the "
        "root an `--apply` unlinks files in is not the root `resolve_data_root` decided")
    assert "CANARY_TOOLCALLS_MAX_AGE_DAYS = _" not in src.split("def sweep_canary_toolcalls")[0], (
        "the horizon became a borrowed constant, so a change to another store's window would "
        "silently widen this one")
    assert rs.CANARY_TOOLCALLS_GLOB == f"{_CANARY_CAPTURE_PREFIX}*.jsonl", \
        rs.CANARY_TOOLCALLS_GLOB
    assert rs.CANARY_TOOLCALLS_MAX_AGE_DAYS <= rs.TASK_LOG_MAX_AGE_DAYS, (
        "the capture horizon is no longer inside the file-store horizon, so the rationale "
        "behind 14 — the shortest delete window in this file — is stale")


def test_the_capture_store_prints_sixth_last_and_survives_the_refusal(rs, monkeypatch, capsys):
    """Clause 5's report-half: the 22nd line, printed THIRD-TO-LAST since #3499 appended the
    memory-graph store below it, in both kinds of run.

    Second-to-last since #3209 appended the session scratch store below it, and last before
    that, because task 79's enumeration is matched to the printed lines POSITIONALLY:
    appending keeps items 1-21 on the rules each already names, which is #2862's reason,
    #2924's, and now this store's. And outside the production-checkout refusal, because it is
    a DATA_ROOT store that deletes — `resolve_data_root` has already decided which tree an
    `--apply` may reach (#1415), and the guard that stops a round's worktree from deleting
    the live repo's refs has nothing to say about a log directory. A box whose sweep only
    ever runs from a gate therefore still bounds it, which is the whole point of registering
    the store at all: an arm kept off production cannot leave its captures unbounded.
    """
    _capture(rs, "kv-bfloat16", days=40)
    report = _store_report_lines(_dry_run_report(rs, monkeypatch, capsys))
    assert len(report) == 33, f"a production run prints 33 store lines: {report}"
    assert report[-(12)].split(":")[0].strip().startswith("canary tool-call captures"), report[-(12)]

    refused = _store_report_lines(_dry_run_report(rs, monkeypatch, capsys, refused=True))
    assert len(refused) == 30, f"a refused run prints thirty store lines: {refused}"
    assert refused[-(12)].split(":")[0].strip().startswith("canary tool-call captures"), refused[-(12)]


# ── #3209 store 21 (the 23rd printed line): the per-session Bash scratch dirs ──────────
#
# `app/session_cwd.py::stamp_new_session` lays one directory per session at
# `<data root>/session-cwd/<session_id>`, and `agent_mcp/builtin_bash.py::_start_cwd` starts
# every Bash call that names no `cwd` inside it. The store is the COUNT, not the bytes:
# 11,013 directories held 8 files between them on the day this was filed, and
# `agent-services/guardian/vaultwatch.py::measure` walks the data root recursively every
# `TICK_SECONDS = 5.0` with `session-cwd` in neither `skip_top` nor `CACHE_DIRS`, so the
# guardian pays for the tree whether or not anything in it does anything.
#
# The rule is a PAIR and every node below pins one of its edges: an entry goes when
# `sessions/<name>.json` is gone AND its own mtime is past `SESSION_CWD_MAX_AGE_DAYS`; the
# root is never a candidate. `app/session_cwd.py::_usable` recreates a session's directory
# only while the root stands, so an entry-only prune recovers on that session's next Bash
# call, while a root delete would leave every Bash call in the system inheriting the MCP
# process's cwd — a store that "bounds" itself by degrading behaviour everywhere is worse
# than the unbounded one it replaced.
#
# The fixtures seed `SESSION_CWD_DIR` and `SESSIONS_DIR` as the siblings production has them,
# which the pairing depends on: a transcript without a directory, or a directory without a
# transcript, is one of the two arms the store exists to tell apart.


def _scratch_entry(rs, name: str, *, days: float = 0.0, size: int = 2048,
                   transcript: bool = False) -> Path:
    """One entry in the scratch store, aged `days` on its OWN mtime, holding `size` bytes,
    with or without the session transcript that makes it resolvable.

    The transcript is written through `_write_session`, so a `transcript=True` entry is the
    same pair of files a real session leaves behind, in the same sibling directories.
    """
    if transcript:
        _write_session(Path(rs.SESSIONS_DIR), name, days)
    d = Path(rs.SESSION_CWD_DIR) / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "scratch.txt").write_bytes(b"x" * size)
    if days:
        _backdate(d, days)
    return d


def test_an_orphan_scratch_dir_past_the_horizon_is_reclaimed_and_its_live_twin_is_not(rs):
    """Clause 1, both arms of the pair off ONE measurement.

    An orphan older than `SESSION_CWD_MAX_AGE_DAYS` goes; the directory of a session whose
    transcript is still on disk is kept however old it is. Both come out of the same call
    because the rule is one predicate with two arms, and two nodes planted separately can
    pass with the arms swapped — the store's whole content is which arm a directory falls on.

    The old-but-live arm is the one that matters operationally: `sessions/` holds 13,368 live
    transcripts, and a sweep that aged scratch on its own mtime alone would empty the start
    directory out from under every long-lived session on the box. Such a directory is kept
    because `session_cwd._usable` would re-lay it on the next Bash call anyway — reclaiming
    it buys no bound and costs that session the files it had written there.
    """
    gone = _scratch_entry(rs, "20260101_000000_gone", days=40)
    live = _scratch_entry(rs, "20260101_000001_live", days=40, transcript=True)
    p = rs.sweep_session_scratch(True, time.time())
    assert (p["stale"], p["kept_transcript"], p["deleted"]) == (1, 1, 1), p
    assert not gone.exists(), f"the orphan survived the sweep that counted it: {p}"
    assert live.is_dir() and (live / "scratch.txt").is_file(), (
        f"a session with a live transcript lost its start directory and what it had written "
        f"in it — the arm of the rule that exists to keep exactly this: {p}")
    assert Path(rs.SESSION_CWD_DIR).is_dir(), f"the root went out with the orphan: {p}"


def test_an_orphan_younger_than_the_horizon_is_held_not_reclaimed(rs):
    """Clause 1's horizon, from the young side: an orphan inside the window is counted and
    left alone.

    The 7 days is a grace for a transcript that is momentarily absent — `stamp_new_session`
    lays the directory BEFORE the session's first transcript write — not a second archive
    window. A sweep keyed on absence alone would race every mint on the box.
    """
    young = _scratch_entry(rs, "20260101_000002_young", days=0)
    p = rs.sweep_session_scratch(True, time.time())
    assert (p["stale"], p["held_recent"], p["deleted"]) == (0, 1, 0), p
    assert young.is_dir(), f"a directory inside the grace window was deleted: {p}"


def test_the_scratch_horizon_is_one_constant_the_line_and_the_docs_both_quote(rs):
    """Clause 1's "new named horizon" and clause 5's "naming the horizon" are one number.

    A tuned constant is what drifts from the prose that quotes it, and this store states a
    horizon in three places: the constant, the report line's window, and the module
    docstring's `(7d)`. All three are read against the same value here, and the line is
    checked against the constant rather than a literal so the pair outlives the number.
    """
    assert rs.SESSION_CWD_MAX_AGE_DAYS == 7, rs.SESSION_CWD_MAX_AGE_DAYS
    entry = rs.__doc__[rs.__doc__.index("21. ~/lloyd-data/session-cwd/"):]
    assert f"({rs.SESSION_CWD_MAX_AGE_DAYS}d" in entry, (
        f"the module docstring's session-scratch entry names no horizon matching "
        f"SESSION_CWD_MAX_AGE_DAYS = {rs.SESSION_CWD_MAX_AGE_DAYS}:\n{entry[:400]}")
    p = rs.sweep_session_scratch(False, time.time())
    assert p["horizon_days"] == rs.SESSION_CWD_MAX_AGE_DAYS, p
    assert f"session-cwd/* >{rs.SESSION_CWD_MAX_AGE_DAYS}d" in rs._session_scratch_line(p), (
        rs._session_scratch_line(p))


def test_a_sweep_that_reclaims_every_scratch_dir_leaves_the_root_standing_and_reusable(rs):
    """Clause 2: a sweep whose every entry is age-eligible still leaves the store's root.

    This is the clause whose failure does not look like a bug. Deleting the root bounds the
    store completely, the report line still prints a confident count, and the harm lands two
    modules away in `app/session_cwd.py::_usable`, which returns False without creating
    anything once `SCRATCH_ROOT` itself is missing — every Bash call that names no `cwd` then
    falls through `_start_cwd`'s `or Path.cwd()` into the MCP process's directory, which is
    the behaviour #2333 removed (worker writes landing in the live tree, in production). The
    line even announces the root is gone; only a reader who knows what `_usable` does sees
    that as the incident it is.

    Every entry here is age-eligible, and the root is checked standing, empty, and still able
    to hold a NEW session's directory afterwards — the "re-usable" half, measured rather than
    asserted, because that recovery path is what makes an entry-only prune safe.
    """
    for i in range(4):
        _scratch_entry(rs, f"20260101_00000{i}_orphan", days=40, size=1024)
    root = Path(rs.SESSION_CWD_DIR)
    p = rs.sweep_session_scratch(True, time.time())
    assert (p["dirs"], p["deleted"]) == (4, 4), p
    assert root.is_dir(), f"the sweep reclaimed the scratch ROOT itself: {p}"
    assert list(root.iterdir()) == [], f"the root was kept but its entries were not: {p}"
    assert p["present"] is True, p
    (root / "20260102_000000_next").mkdir()
    again = rs.sweep_session_scratch(False, time.time())
    assert (again["present"], again["dirs"], again["stale"]) == (True, 1, 0), again


def test_the_shipped_apply_run_reclaims_orphans_and_leaves_the_scratch_root(rs, monkeypatch,
                                                                           capsys):
    """Clause 2 across the process boundary the operator actually crosses: `main()` --apply.

    The node above calls the rung; this one runs the shipped `main()`, because what is at risk
    is not the rung's arithmetic but which paths the sweep reaches when it runs for real. A
    `--apply` that deleted the root would print an unremarkable line and leave every Bash
    call on the box with the server's cwd. A live session's directory is seeded beside the
    orphan so this run proves the pair survives the whole sweep and not just this store.
    """
    gone = _scratch_entry(rs, "20260101_000000_gone", days=40)
    live = _scratch_entry(rs, "20260101_000001_live", days=40, transcript=True)
    monkeypatch.setattr("sys.argv", ["retention-sweep.py", "--apply"])
    assert rs.main() == 0
    out = capsys.readouterr().out
    assert not gone.exists(), f"the shipped --apply left an orphan standing:\n{out}"
    assert live.is_dir(), f"the shipped --apply reclaimed a live session's scratch:\n{out}"
    assert Path(rs.SESSION_CWD_DIR).is_dir(), f"the shipped --apply removed the root:\n{out}"


def test_the_scratch_line_has_one_shape_in_both_modes_and_a_dry_run_deletes_nothing(
        rs, monkeypatch, capsys):
    """Clause 3: ONE line per run, the same counting half in dry run and under `--apply`, and
    a dry run that counts what it would do while deleting nothing.

    The shape check compares skeletons, not words: each line splits at its em dash into a
    counting half and a mode tail, and the two runs must agree on the counting half
    character for character. That is the property task 79's procedure rests on — the worker is
    told to report the per-store lines verbatim — so a line whose counted numbers move
    between modes makes every day's report incomparable with yesterday's, and a line that
    exists in only one mode makes the store invisible in the other.

    The dry-run half is the sweep's first principle (#1415: a dry run that deleted something
    cannot be re-run to check the count). Both halves are measured over ONE seeded tree, in
    order — count, prove nothing moved, then apply and prove that exact entry moved.
    """
    gone = _scratch_entry(rs, "20260101_000000_gone", days=40, size=1024)
    _scratch_entry(rs, "20260101_000001_live", days=40, size=1024, transcript=True)
    young = _scratch_entry(rs, "20260101_000002_young", days=0, size=1024)

    def scratch_line(out: str) -> str:
        hits = [ln for ln in _store_report_lines(out)
                if ln.startswith("session scratch dirs")]
        assert len(hits) == 1, f"the store contributes {len(hits)} report lines: {hits}"
        return hits[0]

    dry = scratch_line(_dry_run_report(rs, monkeypatch, capsys))
    assert gone.is_dir() and young.is_dir(), (
        f"a run without --apply deleted an entry it counted: {dry}")

    monkeypatch.setattr("sys.argv", ["retention-sweep.py", "--apply"])
    assert rs.main() == 0
    applied = scratch_line(capsys.readouterr().out)
    assert not gone.exists(), f"--apply did not reclaim the entry the dry run counted: {dry}"

    dry_count, dry_tail = dry.split(" — ")
    applied_count, applied_tail = applied.split(" — ")
    assert dry_count == applied_count, (
        f"the counting half differs between a dry run and --apply, so two days' reports "
        f"cannot be read side by side:\n  dry:     {dry}\n  applied: {applied}")
    assert dry_tail == "1 would delete, 1 KiB candidate", dry
    assert applied_tail == "1 deleted, 1 KiB freed", applied
    assert "1 transcript live" in dry_count and "1 held <7d" in dry_count, dry_count


def test_the_scratch_entry_never_deletes_through_a_symlink_and_never_makes_the_root(rs):
    """The two rails this store inherits, pinned because it deletes directories.

    `shutil.rmtree` refuses a symlink and `Path.is_dir()` follows one, so without the
    `is_symlink()` test first an entry that is a link to a tree outside the data root would
    be counted as a scratch directory and deleted INTO. The rule is store 7's (the provenance
    journal) and store 20's (the canary captures): hold a link, count it apart — held
    whatever its age, which is why neither of the two held entries here is backdated. A
    non-directory entry is held for the same reason: this store's unit is a directory, and an
    unrecognised entry is reported, never removed.

    The second half is store 19's "creates nothing" (#2354). An absent root is the state of a
    box that has never minted a session; a sweep that mkdir'd it would report `no scratch root
    yet` and `0 dirs` in the same breath, which are different claims.
    """
    root = Path(rs.SESSION_CWD_DIR)
    outside = Path(root.parent / "outside-tree")
    outside.mkdir(parents=True)
    (outside / "precious.txt").write_text("do not delete me")
    (root / "20260101_000000_link").symlink_to(outside, target_is_directory=True)
    (root / "20260101_000001_file").write_text("stray")

    p = rs.sweep_session_scratch(True, time.time())
    assert (p["held_link"], p["held_notdir"], p["deleted"]) == (1, 1, 0), p
    assert outside.is_dir() and (outside / "precious.txt").is_file(), (
        f"the sweep deleted through a symlink: {p}")
    assert (root / "20260101_000001_file").is_file(), f"a stray file was removed: {p}"

    absent = Path(rs.SESSION_CWD_DIR).parent / "no-such-scratch-root"
    p2 = rs.sweep_session_scratch(True, time.time(), root=absent)
    assert p2["present"] is False and p2["deleted"] == 0, p2
    assert not absent.exists(), "the sweep created the root it reported as absent"
    assert "no scratch root yet" in rs._session_scratch_line(p2), rs._session_scratch_line(p2)

def test_an_entry_the_sweep_cannot_remove_is_held_and_named(rs, monkeypatch, capsys):
    """One entry the sweep cannot remove stays on disk AND is named on the line, never
    counted as a delete.

    This store `rmtree`s whole directories, so a failure is per-entry: the healthy ones go and
    one does not. If that one left the count silently, the line would report `N deleted` for a
    store that still holds N+1, and the NEXT operator would read a bounded store while the
    entry that resists removal is precisely the kind that keeps resisting. The count and the
    named clause are the same event seen from the two ends of the line, so both are pinned
    here, and the sweep runs through `main() --apply` because the claim is about the
    transition the schedule takes, not about a helper called in isolation.

    The unreadable directory is real — `chmod 000` on it and on its contents — and the node
    SKIPs rather than passes on a box where that is not a barrier (running as root, or a mount
    that ignores the mode bits), because there the precondition does not exist.
    """
    bad = _scratch_entry(rs, "orphan-stuck", days=40, size=1024)
    ok = _scratch_entry(rs, "orphan-clean", days=40, size=1024)
    kids = list(bad.rglob("*"))
    # Children first, then the directory: with the directory at 000 the children cannot be
    # reached at all, and the setup would die on its own chmod rather than on the sweep.
    for p in kids:
        p.chmod(0o000)
    bad.chmod(0o000)
    try:
        monkeypatch.setattr("sys.argv", ["retention-sweep.py", "--apply"])
        assert rs.main() == 0
        out = capsys.readouterr().out
        line = next(ln for ln in out.splitlines() if "session scratch dirs" in ln)

        assert ok.is_dir() is False, f"a removable entry was not reclaimed:\n{line}"
        assert bad.exists(), f"an entry the sweep could not remove vanished anyway:\n{line}"
        assert "1 deleted" in line, f"the one entry that DID go is not the number reported:\n{line}"
        assert "1 would not remove, left in place" in line, (
            f"the entry that resists removal is absent from the line an operator reads "
            f"before approving the next run:\n{line}")
    except AssertionError:
        raise
    finally:
        # The modes come off whatever happens, or the tmp tree is undeletable and the next
        # node in this file inherits a directory nothing can walk.
        bad.chmod(0o755)
        for p in kids:
            p.chmod(0o644)

def test_the_store_entry_names_the_transcript_pair_and_the_gzip_ruling(rs):
    """Clause 5: the module docstring carries the numbered store, and the two claims that make
    it safe to run are IN the entry rather than only in the code.

    The pair is the half an operator cannot reconstruct from the report line: a directory
    whose transcript exists is kept, so a store that settles near ten thousand entries is the
    rule WORKING, not a failure — without that sentence the next reader files a bug about the
    number, which is how this item was written.

    The gzip sentence is the one #2099 already had to answer, and it decides whether ageing
    with the transcript loses anything. `session_cwd.read` resolves through
    `sessions/<name>.json` and never opens `.json.gz`, so a session whose transcript was
    archived is ALREADY unresolvable and its Bash call has inherited the server's cwd since
    the day it was gzipped: ageing the directory removes nothing that was still reachable.
    The claim is checked against the resolver it cites rather than against the prose, so the
    entry cannot drift from the code it describes.
    """
    doc = rs.__doc__
    anchor = "21. ~/lloyd-data/session-cwd/"
    assert anchor in doc, "the numbered store list has no entry for this store"
    entry = doc[doc.index(anchor):doc.index("Stores 11, 12 and 13")]
    for phrase, why in (
            ("sessions/<name>.json", "the entry never names the transcript whose absence "
                                     "the rule keys on"),
            ("THE ROOT IS NEVER REMOVED", "the entry does not state the one thing that makes "
                                          "this prune recoverable rather than destructive"),
            ("session_cwd.read", "the entry cites no resolver for its gzip claim"),
            ("unresolvable", "the entry does not say what the gzip ruling means")):
        assert phrase in entry, f"{why}:\n{entry[:500]}"

    resolver = (Path(__file__).resolve().parents[1] / "app" / "session_cwd.py").read_text()
    assert 'f"{safe_name(session_id)}.json"' in resolver, (
        "the docstring says `session_cwd.read` resolves through `<name>.json`; the resolver "
        "no longer does — re-read the claim in the entry, do not soften it")
    read_body = resolver.split("def read(")[1].split("\ndef ")[0]
    assert ".json.gz" not in read_body, (
        "`session_cwd.read` now opens a gzipped transcript, which retires the entry's gzip "
        "ruling and the behaviour-preserving argument built on it")


def test_the_scratch_root_bounded_is_the_root_the_writer_writes_into(rs):
    """Store 21's pair has to sit under ONE root resolution, or the store reads bounded
    forever while the real tree grows.

    The rule is `reclaim session-cwd/<name> when sessions/<name>.json is gone`, so it reads
    TWO trees that live in different modules: the scratch root this store walks, and the
    transcript directory whose absence licenses a delete. `SESSIONS_DIR` is this file's own
    `DATA_ROOT / "sessions"`, resolved per run; `app.session_cwd.SCRATCH_ROOT` is a constant
    frozen at import from whatever `LLOYD_DATA` was set in the process that imported it — and
    a canary boots exactly that second root (`canary_config.canary_data_root`). Importing the
    writer's constant would therefore walk the canary's scratch tree while asking the live
    `sessions/` whether each entry is orphaned, find every transcript present, count 0 stale,
    and print a confident `0 would delete` over an unbounded store. So the name comes from
    the writer and the root comes from `DATA_ROOT`; these three asserts are what notice if the
    writer moves the directory out from under that arithmetic, which is the only way the two
    members of the pair can come apart.
    """
    src = _SCRIPT.read_text(encoding="utf-8")
    assert "SESSION_CWD_DIR = DATA_ROOT / _SESSION_CWD_MODULE.SCRATCH_ROOT.name" in src, (
        "the scratch root stopped being this run's data root plus the writer's directory "
        "name. Do not 'fix' this by importing the writer's own constant: that constant "
        "resolves from the LLOYD_DATA of the process that imported it, so the sweep's "
        "transcript half and its directory half would then be two different roots, every "
        "entry would look like it still had a transcript, and the store would report itself "
        "bounded forever")

    # The derivation has to agree with the writer's value on the tree this suite pins the
    # data root to, so a writer that moved the directory out from under this arithmetic fails
    # here instead of silently bounding a path nothing writes. Unpatched constants, on the
    # same ground `test_the_spill_glob_is_the_glob_the_writer_actually_writes` states: the
    # `rs` fixture redirects both roots, and comparing a redirect against itself proves
    # nothing about production. No skip marker — a checkout that cannot import the writer has
    # to fail here, because an unpinnable pair is the regression under test.
    import importlib.util as _ilu

    _spec = _ilu.spec_from_file_location("retention_sweep_scratch_unpatched", _SCRIPT)
    mod = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(mod)      # module level only; nothing walks the filesystem

    assert mod.SESSION_CWD_DIR == mod._SESSION_CWD_MODULE.SCRATCH_ROOT, (
        f"the sweep bounds {mod.SESSION_CWD_DIR} but the writer mints into "
        f"{mod._SESSION_CWD_MODULE.SCRATCH_ROOT} — the store's numbers describe a directory "
        "`stamp_new_session` never touches")
    assert mod.SESSION_CWD_DIR == mod.SESSIONS_DIR.parent / \
        mod._SESSION_CWD_MODULE.SCRATCH_ROOT.name, (
        "the bounded store is no longer a sibling of the transcript directory its pair rule "
        "reads: the sweep would be asking one root whether an entry is orphaned while "
        "deleting entries in another")


# ── #3379 store 22 (the 24th printed line): loop scratch at the TOP LEVEL of the temp dir ──
#
# The five items this store exists to close (#3107, #3237, #3348, #3361, #3373) each ended
# with an owed line reading `human-only: /tmp/<one name>`. Every node below is a statement
# that the sweep, not a human, can be trusted with that directory: it is a candidate ONLY on
# mtime, it is HELD by a live process, by being fresh, by being one of the newest entries, by
# being a symlink or a non-directory, and by being another store's root. The delete side is
# `--apply` and nothing else.

TMP_DAY = 86400.0


def _tmp_root(rs) -> Path:
    """The fixture's stand-in for the temp dir (`<tmp_path>/tmp-scratch`)."""
    return Path(rs.TMP_SCRATCH_ROOT)


def _tmp_dir(rs, name: str, *, files: int = 1) -> Path:
    """One scratch directory, the shape an action turn leaves: a dir with something in it.

    `files` matters to the inode assertions: `_count_inodes` counts the directory itself plus
    every object under it, so a directory seeded with two files is three inodes.
    """
    d = _tmp_root(rs) / name
    d.mkdir(parents=True, exist_ok=True)
    for i in range(files):
        (d / f"payload-{i}.txt").write_text(f"{name}\n", encoding="utf-8")
    return d


def _age(path: Path, *, days: float, atime_days: "float | None" = None) -> None:
    """Backdate a directory's mtime, and its atime SEPARATELY.

    The split is the point of two nodes below: an entry aged on mtime with a FRESH atime is
    the state `/tmp` is actually in after anything has listed it (`_count_inodes`' own walk,
    or a triage's `find | wc -l`), and the store has to take it anyway.
    """
    now = time.time()
    atime = now if atime_days is None else now - atime_days * TMP_DAY
    os.utime(path, ns=(int(atime * 1e9), int((now - days * TMP_DAY) * 1e9)))


def _fake_proc(tmp_path: Path, *, name: str = "proc",
               entries: "dict[str, list[str]] | None" = None,
               cwd: "dict[str, str] | None" = None) -> Path:
    """A stand-in `/proc`: `<root>/<pid>/cwd` and `<root>/<pid>/fd/<n>` symlinks.

    A real `/proc` cannot be seeded — a test cannot open a file descriptor inside a scratch
    directory and have the sweep's own scan see a process that does not exist — so the scan
    takes `proc_root` and these are the two shapes it reads. The symlink is what `os.readlink`
    is asked about, exactly as on the live box.

    `cwd` maps a pid to a directory it is sitting in; `entries` maps a pid to the targets of
    its file descriptors. A target that names no directory (`socket:[123]`) is a legal value
    and is what pins that the scan drops it rather than holding everything.
    """
    root = tmp_path / name
    for pid, target in (cwd or {}).items():
        p = root / pid
        (p / "fd").mkdir(parents=True, exist_ok=True)
        os.symlink(target, p / "cwd")
    for pid, targets in (entries or {}).items():
        p = root / pid
        (p / "fd").mkdir(parents=True, exist_ok=True)
        for n, target in enumerate(targets):
            os.symlink(target, p / "fd" / str(n))
    return root


def test_an_aged_unreferenced_temp_dir_is_collected_only_under_apply(rs, tmp_path):
    """Clause 1 and clause 2 together: the delete side of the new store.

    An aged, unreferenced top-level scratch directory is a candidate, is reported as one with
    its inode total in a DRY RUN, and is not removed until `--apply`. The inode unit is the
    reason the store exists at all: `df -i /tmp` was at 41% on 2026-10-26 with three
    directories holding 80% of the used inodes, and the bytes behind them were nothing.
    """
    victim = _tmp_dir(rs, "aged-scratch", files=2)
    _age(victim, days=5)

    dry = rs.sweep_tmp_scratch(False, time.time(), proc_root=_fake_proc(tmp_path),
                                keep_dirs=0)
    assert dry["stale"] == 1, dry
    assert dry["deleted"] == 0, dry
    assert dry["inodes"] == 3, f"a dir plus its two payloads: {dry}"
    assert victim.is_dir(), "a DRY RUN removed the candidate — `apply` is the only route"

    hot = rs.sweep_tmp_scratch(True, time.time(), proc_root=_fake_proc(tmp_path),
                               keep_dirs=0)
    assert hot["deleted"] == 1, hot
    assert hot["inodes"] == 3, hot
    assert not victim.exists(), f"--apply left the candidate behind: {sorted(_tmp_root(rs).iterdir())}"


def test_the_temp_store_ages_on_mtime_and_counting_never_un_ages_it(rs, tmp_path):
    """Clause 2's whole burden: the clock is mtime, and the reporting cannot defeat it.

    Two directions, both required:

    * an entry with a FRESH atime and an OLD mtime IS a candidate. This is the normal state
      of `/tmp` on this box — the mount has neither `noatime` nor `relatime`, so listing a
      directory is a read of it, and the inode total this store reports is produced by
      `_count_inodes`, which lists every directory it walks. A rule that also demanded an old
      atime would have been refuted by its own report line, which is why the item's clause 2
      could not be implemented as written;
    * taking a candidate's inode total does not un-age it: count, then re-select with a fresh
      `now`, and it is still a candidate.

    And the constant is 3, not the 7 the item asked for, because `/tmp` is tmpfs and the whole
    corpus is bounded by uptime (`tmpwatch.py:227-230`) — this box's uptime at triage was
    6 d 11 h, so a 7-day window has never had 7 days to fire in.
    """
    assert rs.TMP_SCRATCH_MAX_AGE_DAYS == 3, rs.TMP_SCRATCH_MAX_AGE_DAYS
    old_mtime_fresh_atime = _tmp_dir(rs, "listed-today", files=1)
    _age(old_mtime_fresh_atime, days=5, atime_days=0)
    just_inside = _tmp_dir(rs, "yesterday", files=1)
    _age(just_inside, days=2)

    # keep_dirs=0 everywhere the AGE rule is what is under test: the newest-N keep is a
    # separate rail, pinned by `test_the_temp_store_keeps_the_newest_entries...` below, and
    # leaving it at 16 here would have both seeded dirs held for a reason this node is not
    # asking about — a green that would also pass a store whose window never fired.
    first = rs.sweep_tmp_scratch(False, time.time(), proc_root=_fake_proc(tmp_path),
                                 keep_dirs=0)
    assert first["stale"] == 1, f"a fresh atime un-aged an old mtime: {first}"
    assert first["held_fresh"] == 1, f"the 2-day dir was a candidate: {first}"

    # The report line's own walk has now listed `listed-today`, so its atime is seconds old.
    line = rs._tmp_scratch_line(first)
    assert "1 would delete" in line, line
    again = rs.sweep_tmp_scratch(False, time.time(), proc_root=_fake_proc(tmp_path),
                                   keep_dirs=0)
    assert again["stale"] == 1, f"counting the candidate un-aged it: {again}"

    body = inspect.getsource(rs.sweep_tmp_scratch)
    assert ".st_mtime" in body, "the store no longer reads the clock it is supposed to age on"
    assert "st_atime" not in body and "st_atim" not in body, (
        "the delete side reads atime again, which is the field the report line's own inode "
        "walk refreshes on a mount with no `noatime`")


def test_the_temp_store_keeps_the_newest_entries_and_no_name_is_special(rs, tmp_path):
    """Clause 4: the keep-side holds on the SAME measurement, and nothing keys on a name.

    `TMP_SCRATCH_KEEP_DIRS` entries, ranked by mtime, are never candidates whatever their
    mtime — here every directory in the root is aged to a decade, so the ONLY thing that saves
    the newest sixteen is the keep, which is the same protection store 16 takes for pytest's
    newest basetemp. And the collected one is collected because it is the oldest, not because
    of what it is called: a directory named after a residue this store is famously asked about
    is treated exactly like any other, which is the ruling
    `tests/test_guardian_tmpwatch.py:289` enforces against this tree growing a `KNOWN_GOOD`.
    """
    assert rs.TMP_SCRATCH_KEEP_DIRS == 16, rs.TMP_SCRATCH_KEEP_DIRS
    names = [f"seed-{i:02d}" for i in range(rs.TMP_SCRATCH_KEEP_DIRS)]
    for i, name in enumerate(names):
        d = _tmp_dir(rs, name)
        _age(d, days=3650 + i)                       # all ancient; ordering is by recency
    oldest = _tmp_dir(rs, "repro-3153")              # named for the real 220,043-inode orphan
    _age(oldest, days=4000)

    out = rs.sweep_tmp_scratch(True, time.time(), proc_root=_fake_proc(tmp_path))
    assert out["dirs"] == rs.TMP_SCRATCH_KEEP_DIRS + 1, out
    assert out["held_newest"] == rs.TMP_SCRATCH_KEEP_DIRS, out
    assert out["stale"] == 1 and out["deleted"] == 1, out
    assert not oldest.exists(), (
        "a name was protected: the keep is by mtime rank, never by an allowlist")
    assert all((_tmp_root(rs) / n).is_dir() for n in names), "the newest keep lost an entry"

    # A directory written THIS SECOND then joins the same root. It outranks every ancient
    # seed on the mtime ladder, so the keep protects it, and the entry that falls off the
    # bottom is a decade-old seed — which is the keep doing the age window's job on the way
    # past it. The age rail on its own (`held_fresh`) is pinned by the node above, at
    # keep_dirs=0, where a fresh entry cannot be hidden by rank.
    fresh = _tmp_dir(rs, "written-this-second")
    out2 = rs.sweep_tmp_scratch(True, time.time(), proc_root=_fake_proc(tmp_path))
    assert fresh.is_dir(), "a directory written this second was collected"
    assert out2["dirs"] == rs.TMP_SCRATCH_KEEP_DIRS + 1, out2
    assert out2["held_newest"] == rs.TMP_SCRATCH_KEEP_DIRS, out2
    assert out2["stale"] == 1 and out2["deleted"] == 1, out2


def test_a_directory_a_live_process_holds_is_never_a_candidate(rs, tmp_path):
    """Clause 3's `/proc` rail, in the four shapes the live kernel actually presents.

    A process's `cwd`, a file descriptor inside the directory, a descriptor for a file the
    directory has already unlinked (`<path> (deleted)`), and — the negative half — a descriptor
    that names no directory at all (`socket:[123]`), which resolves under nothing and so holds
    nothing. The last one is why this store is directories-only rather than lucky.
    """
    held_by_cwd = _tmp_dir(rs, "probe-cwd", files=1)
    _age(held_by_cwd, days=9)
    held_by_fd = _tmp_dir(rs, "probe-fd", files=1)
    _age(held_by_fd, days=9)
    held_by_deleted = _tmp_dir(rs, "probe-deleted", files=1)
    # The name the seed wrote, unlinked AFTER the descriptor was opened on the live box —
    # here, the path `/proc` still reports, with ` (deleted)` on the end. The unlink comes
    # BEFORE the ageing, because unlinking is a write to the directory: it moves the
    # directory's mtime to now, and a directory aged before it is aged no more.
    gone = held_by_deleted / "payload-0.txt"
    gone.unlink()
    free = _tmp_dir(rs, "free-to-go", files=1)
    _age(free, days=9)
    _age(held_by_deleted, days=9)

    proc = _fake_proc(tmp_path,
                      cwd={"4001": str(held_by_cwd)},
                      entries={"4002": [str(held_by_fd / "payload-0.txt")],
                               "4003": [f"{gone} (deleted)", "socket:[98765]"]})
    out = rs.sweep_tmp_scratch(True, time.time(), proc_root=proc, keep_dirs=0)
    assert out["held_live"] == 3, f"a live reference was not honoured: {out}"
    assert out["deleted"] == 1, out
    assert held_by_cwd.is_dir() and held_by_fd.is_dir() and held_by_deleted.is_dir(), out
    assert not free.exists(), f"the unreferenced dir survived: {out}"


def test_liveness_is_compared_by_path_component_not_by_string_prefix(rs, tmp_path):
    """The one way a `/proc` rail becomes a rubber stamp: a string-prefix test.

    The discriminating case is a candidate whose name is a STRING PREFIX of the protected path,
    which is what `/tmp/probe` beside `/tmp/probe-2` always is — and the habit that produced
    this store's corpus is `mkdir -p /tmp/probe` with a suffix on the next attempt, so the pair
    is the normal shape of the corpus rather than a contrivance:

    * process cwd = `<root>/probe-2`. A `startswith` on the rendered paths reads
      `<root>/probe-2`.startswith(`<root>/probe`) → true, so it holds `probe` as well and that
      directory is never collected, while the component comparison holds only `probe-2` and
      takes `probe`. The held directory is the LONGER name and the collected one the shorter:
      that is the direction a prefix test fails. Seeding it the other way round — protect
      `probe`, offer `probe-2` — reads identically under the mutant and under the real rule,
      which is exactly how the first version of this node passed a hand-planted `startswith`.
    * a file descriptor on `<root>/probe-sub/payload-0.txt`. Here `probe-sub` IS the ancestor,
      so it has to be held — the comparison cannot simply be inverted to
      `candidate in target.parts[1:]`, which would drop the real reference while refusing the
      fake one.

    `probe` is deleted and the two real ancestors survive, so the node reddens under
    `startswith`, under an inverted component test, and under a rule that holds everything.
    """
    prefix = _tmp_dir(rs, "probe", files=1)
    held_by_cwd = _tmp_dir(rs, "probe-2", files=1)
    held_by_fd = _tmp_dir(rs, "probe-sub", files=1)
    for d in (prefix, held_by_cwd, held_by_fd):
        _age(d, days=9)
    proc = _fake_proc(tmp_path, cwd={"4100": str(held_by_cwd)},
                      entries={"4101": [str(held_by_fd / "payload-0.txt")]})

    out = rs.sweep_tmp_scratch(True, time.time(), proc_root=proc, keep_dirs=0)
    assert out["held_live"] == 2, (
        f"a string-prefix test held the name `probe` as well: {out}")
    assert held_by_cwd.is_dir() and held_by_fd.is_dir(), (
        f"the real ancestor was not held: {out}")
    assert not prefix.exists(), (
        "`probe` survived because its name is a string prefix of the protected path: the "
        "comparison is over Path.parts, and a prefix test is a rubber stamp")


def test_the_real_proc_scan_holds_a_directory_only_while_the_process_lives(rs):
    """The process boundary itself: the scan that guards every deletion this store makes.

    Every other node in this group feeds the scan a fixture `/proc` of symlink farms, because a
    test cannot otherwise make the kernel hold a directory. This one does: a real child is
    spawned with its cwd in an aged scratch directory AND a real file descriptor open inside the
    same directory, and the sweep runs with NO `proc_root`, so the code walks the live
    `/proc/[0-9]*/cwd` and `/proc/[0-9]*/fd` of ANOTHER process, past the uid filter and
    `os.readlink`, as production does. The pytest process is the only reader in the suite, so
    this node and not the nine beside it is what shows the scan reads anything at all.

    The second half is the other half of the claim: once the child is reaped, its cwd and its
    descriptor are gone and the SAME directory is collected on the next pass. A scan that failed
    OPEN — returning everything, or failing to raise on a permission error and skipping the
    whole root — would pass the first assertion and fail this one.
    """
    victim = _tmp_dir(rs, "live-child", files=1)
    _age(victim, days=9)
    payload = victim / "payload-0.txt"

    stdin = open(payload, "rb")
    try:
        child = subprocess.Popen(["sleep", "30"], cwd=str(victim), stdin=stdin)
        try:
            # The pid is visible in /proc from the fork, so the scan can race the child's own
            # setup. Poll the scan rather than sleeping a guess: it is the thing under test,
            # and it converges in milliseconds.
            # The production pair, not a paraphrase of it: `_proc_referenced_paths` reads the
            # kernel, and `_referenced_under` is the predicate the sweep then applies to each
            # entry it is about to delete.
            vparts = rs._abs_path(victim).parts
            deadline = time.time() + 10
            while time.time() < deadline:
                if rs._referenced_under(vparts, rs._proc_referenced_paths()):
                    break
                time.sleep(0.05)
            else:
                pytest.fail(f"/proc never showed pid {child.pid} inside {victim}")

            held = rs.sweep_tmp_scratch(True, time.time(), keep_dirs=0)
            assert held["held_live"] >= 1, f"the live child did not hold its directory: {held}"
            assert victim.is_dir(), "a directory a real process was sitting in got collected"
        finally:
            child.terminate()
            child.wait(timeout=10)
    finally:
        stdin.close()

    gone = rs.sweep_tmp_scratch(True, time.time(), keep_dirs=0)
    assert gone["deleted"] == 1, (
        f"the hold outlived the process that created it: {gone}")
    assert not victim.exists(), "a scratch dir stayed forever after its last reference closed"


def test_symlinks_and_non_directories_are_held_and_never_followed(rs, tmp_path):
    """Clause 3's other half: only directories are ever targets, and a link is never followed.

    The hazard is a residue named `/tmp/lloyd-ceiling-planted-tree` becoming a delete of
    whatever that name points AT — store 7's rule for the spill sidecar, inherited whole. A
    plain file is held for the different reason that the supervisor's socket is safe:
    `/proc` reports an open socket as `socket:[NNN]`, which resolves under no directory, so
    the only thing protecting `/tmp/agent-supervisor.sock` and `/tmp/agent-supervisord.pid`
    (`agent-services/supervisor/supervisord.conf:2,6`) is that this store takes directories.

    Both held entries are aged PAST the window, and the root carries an aged ordinary directory
    that IS collected in the same pass, so the holds are measured against a sweep that does
    delete rather than against an empty one. The link is aged with `follow_symlinks=False`:
    `os.utime` on a symlink otherwise re-stamps the TARGET and leaves the link itself fresh,
    which would let the node pass by breaking out of the loop on age instead of on kind.
    """
    outside = tmp_path / "somewhere-else"
    outside.mkdir()
    (outside / "irreplaceable.txt").write_text("not scratch\n", encoding="utf-8")
    link = _tmp_root(rs) / "lloyd-ceiling-planted-tree"
    os.symlink(outside, link)
    old = int((time.time() - 40 * TMP_DAY) * 1e9)
    os.utime(link, ns=(old, old), follow_symlinks=False)
    pidfile = _tmp_root(rs) / "agent-supervisord.pid"
    pidfile.write_text("1\n", encoding="utf-8")
    os.utime(pidfile, ns=(old, old))
    collected = _tmp_dir(rs, "aged-ordinary-dir", files=1)
    _age(collected, days=9)

    out = rs.sweep_tmp_scratch(True, time.time(), proc_root=_fake_proc(tmp_path),
                                keep_dirs=0)
    assert out["held_link"] == 1 and out["held_notdir"] == 1, out
    assert out["deleted"] == 1 and not collected.exists(), (
        f"the control directory was not collected, so the holds above prove nothing: {out}")
    assert link.is_symlink(), "the sweep followed and removed the link"


def test_another_store_root_inside_the_temp_root_is_held_by_identity(rs, tmp_path,
                                                                     monkeypatch):
    """The hazard this store has that no other store has: its root CONTAINS another store's.

    Store 16's `PYTEST_TMP_ROOT` is a direct child of the temp dir in production, so this
    store's entry list contains it. An `--apply` that removed the parent would unbound store
    16 wholesale — every pytest basetemp on the box at once, including the numbered run in
    progress — which is store 13's reason for keeping a round's newest ledger row, one level
    up in the tree.

    The hold is PATH IDENTITY against the constant store 16 itself uses, not against its name:
    an entry called `pytest-of-someoneelse`, which is NOT that root, is collected like any
    other scratch directory. A name-based hold would be the allowlist this tree has ruled
    against twice (#3379's clause 2, `tests/test_guardian_tmpwatch.py:289`).

    The topology is built under a dedicated parent rather than the fixture's scratch root
    because this node needs a store root that is a DIRECT CHILD of the swept root, which is
    what production has and the fixture's sibling layout deliberately does not.
    """
    scratch = tmp_path / "tempdir"                    # the stand-in system temp dir
    store16 = scratch / "pytest-of-alansrobotlab"     # store 16's root, a direct child
    (store16 / "pytest-9").mkdir(parents=True)
    lookalike = scratch / "pytest-of-someoneelse"
    lookalike.mkdir()
    (lookalike / "payload.txt").write_text("scratch\n", encoding="utf-8")
    other = scratch / "repro-3153"
    other.mkdir()
    (other / "payload.txt").write_text("scratch\n", encoding="utf-8")
    for d in (store16, lookalike, other):
        _age(d, days=30)                              # every entry past THIS store's window

    monkeypatch.setattr(rs, "PYTEST_TMP_ROOT", store16)
    out = rs.sweep_tmp_scratch(True, time.time(), root=scratch,
                               proc_root=_fake_proc(tmp_path, name="fake-proc"), keep_dirs=0)
    assert out["held_nested"] == 1, f"the nested store's root was a candidate: {out}"
    assert store16.is_dir() and (store16 / "pytest-9").is_dir(), (
        "the sweep took store 16's whole root with it, basetemps and all")
    assert not lookalike.exists() and not other.exists(), (
        "the hold keyed on the NAME rather than the path: an allowlist arrived")


def test_the_temp_store_counts_only_the_uid_it_runs_as(rs, tmp_path, monkeypatch):
    """The ownership gate, from both sides.

    Entries owned by another uid are neither collected NOR counted in the census: `/tmp` holds
    `systemd-private-*` and `.X11-unix` and the sandbox uid's chrome profiles, and a line that
    counted them would make the report unreadable as a statement about OURS. The gate is faked
    by moving the sweep's uid rather than by chowning the box — the direction that keeps the
    test able to run as nobody.
    """
    aged = _tmp_dir(rs, "ours", files=1)
    _age(aged, days=9)
    out = rs.sweep_tmp_scratch(True, time.time(), proc_root=_fake_proc(tmp_path),
                                keep_dirs=0)
    assert out["dirs"] == 1 and out["deleted"] == 1, out

    aged2 = _tmp_dir(rs, "theirs", files=1)
    _age(aged2, days=9)
    real_uid = os.getuid()          # captured BEFORE the patch: `rs.os` IS this `os`
    monkeypatch.setattr(rs.os, "getuid", lambda: real_uid + 1)
    foreign = rs.sweep_tmp_scratch(True, time.time(), proc_root=_fake_proc(tmp_path),
                                   keep_dirs=0)
    assert foreign["dirs"] == 0, f"a uid saw entries it does not own: {foreign}"
    assert foreign["deleted"] == 0, "a sweep deleted another uid's scratch"
    assert aged2.is_dir(), "the uid gate did not hold"


def test_the_temp_store_line_prints_third_last_and_survives_the_refusal(rs, monkeypatch,
                                                                          capsys, tmp_path):
    """Clause 1 and clause 5's report-half: the 24th line, printed SECOND-TO-LAST since #3499
    appended the memory-graph store below it, in both kinds of run.

    Last, appending rather than inserting, because task 79's enumeration is matched to the
    printed lines POSITIONALLY — #2862's reason, inherited through #2924, #3188 and #3209, so
    items 1-23 keep the rules each already names. And outside the production-checkout refusal,
    because the store belongs to neither the tree nor the data root: `resolve_data_root`
    (#1415) decides which tree an `--apply` may reach and says nothing about the tmpfs, so a
    box whose sweep only ever runs from a gate would otherwise leave the loop's scratch
    unbounded while its report said nothing about it — which is the exact silence that made
    five items ask a human to remove one directory by name.

    The dry-run line carries both numbers clause 1 asks for: the candidate count and the inode
    total.
    """
    assert Path(rs.TMP_SCRATCH_ROOT) != Path(tempfile.gettempdir()), (
        "the fixture did not redirect the temp store: a unit test would point it at real /tmp")
    victim = _tmp_dir(rs, "aged-scratch", files=2)
    _age(victim, days=5)
    # The keep rail is another node's subject; zeroing it here is what lets this node say
    # "one candidate" rather than "the one candidate was held because it is the newest".
    monkeypatch.setattr(rs, "TMP_SCRATCH_KEEP_DIRS", 0)
    report = _store_report_lines(_dry_run_report(rs, monkeypatch, capsys))
    assert len(report) == 33, f"a production run prints 33 store lines: {report}"
    last = report[-(10)]
    assert last.split(":")[0].strip().startswith("/tmp scratch dirs"), last
    assert "1 would delete" in last, last
    assert "inode(s) candidate" in last, last
    assert victim.is_dir(), "the dry run deleted"

    refused = _store_report_lines(_dry_run_report(rs, monkeypatch, capsys, refused=True))
    assert len(refused) == 30, f"a refused run prints thirty store lines: {refused}"
    assert refused[-(10)].split(":")[0].strip().startswith("/tmp scratch dirs"), refused[-(10)]


def test_the_temp_root_constant_is_the_system_temp_dir_and_is_registered(rs, tmp_path,
                                                                        monkeypatch):
    """Clause 5: what the store's root IS in production, and that no test can reach it.

    `TMP_SCRATCH_ROOT` must equal `tempfile.gettempdir()` in a freshly loaded module — the
    store is about the tmpfs the kernel exports, and a root built from `DATA_ROOT` or
    `Path.home()` would bound a directory nothing writes. And because the default points at
    the real `/tmp`, the redirect table in the `rs` fixture is the only thing between a unit
    test and the live tmpfs; `_unredirected_destructive_paths` is the predicate that proves it.
    """
    mod = _load(monkeypatch, lloyd_data=tmp_path / "scratch-root")
    assert mod.TMP_SCRATCH_ROOT == Path(tempfile.gettempdir()), mod.TMP_SCRATCH_ROOT

    swept = {name for name, value in vars(mod).items()
             if isinstance(value, Path) and not name.startswith("__")
             and name not in NON_TARGET_PATHS}
    assert "TMP_SCRATCH_ROOT" in swept, (
        "the temp root is not a module-level Path constant, so `_unredirected_destructive_paths` "
        "cannot see it, the fixture's table could go missing unnoticed, and a node reaching "
        "main() with --apply would collect real /tmp")
    # The predicate itself, run over the FIXTURE's patched module: every deletable root the
    # sweep owns, the new one included, resolves under this test's tmp dir. That is the whole
    # of clause 5 — one line in the fixture's table, checked by the guard every other store is
    # checked by, rather than by a list of names in this file that a new store would not be in.
    assert _unredirected_destructive_paths(rs, tmp_path) == [], (
        f"the temp store's root escaped the fixture's redirect table: "
        f"{_unredirected_destructive_paths(rs, tmp_path)}")
    assert Path(rs.TMP_SCRATCH_ROOT) == tmp_path / "tmp-scratch", (
        "the fixture no longer redirects the store to a directory of its own, which is what "
        "keeps it from being the parent of the other stores' fixture roots")


# ---------------------------------------------------------------------------
# Store 23 (#3499) — the dated `semantic-*` recordings under
# ~/lloyd-data/_pipeline/memory-graph/, written by the weekly semantic
# entity-resolution job and named by no rule in this file until now.
#
# Every node here seeds its own root through `root=`: the fixture's
# `MEMORY_GRAPH_DIR` is the sandbox copy, and a store this sizeable must be
# exercised on a directory the node built, so the numbers asserted below are
# the node's own and not whatever the last weekly run left on the box.
# ---------------------------------------------------------------------------

MG_CANDIDATES = "semantic-entity-candidates-{}.jsonl"
MG_JUDGMENTS = "semantic-entity-judgments-{}.jsonl"
MG_PROPOSALS = "semantic-proposals-{}.jsonl"
#: The #1410 guard's own glob, spelled the way `accumulated_record_lost` spells it
#: (`scripts/memory/semantic-entity-resolution.py:1128`), so the witness count below is
#: read with the same expression the production guard uses rather than a looser one.
MG_PROPOSALS_GLOB = "semantic-proposals-????-??-??.jsonl"


def _mg_seed(root: Path, name: str, *, days_old: float,
             size: int = 2048) -> Path:
    """One dated recording, its mtime the instant the job is meant to have written it."""
    root.mkdir(parents=True, exist_ok=True)
    path = root / name
    path.write_bytes(b"x" * size)
    _backdate(path, days_old)
    return path


def test_a_semantic_recording_past_the_horizon_is_deleted_and_one_inside_it_is_not(rs):
    """#3499 clause 1: the horizon is the file's own mtime, and the two verbs agree.

    The candidates file is why the store exists — 7,244,479 bytes on 2026-09-23 growing to
    13.5 MB by 2026-10-21 across the weekly runs, ~55-60 MB a month, in a directory no rule
    in this file named. Its mtime is the instant the job finished writing it, which is the
    only age a whole-file delete has here.

    The dry run is the number an operator approves, so it is pinned to delete nothing AND to
    name the same files `--apply` then removes: `stale` and `deleted` are read out of the two
    passes over one identical seed, not assumed equal.
    """
    horizon = rs.MEMORY_GRAPH_MAX_AGE_DAYS
    assert horizon == 30, "the store's horizon moved off the file's uniform 30 days"
    root = Path(rs.MEMORY_GRAPH_DIR)
    stale_two = [_mg_seed(root, MG_CANDIDATES.format("2026-08-15"), days_old=horizon + 30),
                 _mg_seed(root, MG_JUDGMENTS.format("2026-08-20"), days_old=horizon + 25)]
    fresh = _mg_seed(root, MG_CANDIDATES.format("2026-10-20"), days_old=5)
    want_bytes = sum(p.stat().st_size for p in stale_two)

    dry = rs.sweep_memory_graph(False, time.time(), root=root)
    assert dry["present"] is True and dry["horizon_days"] == horizon, dry
    assert dry["stale"] == 2, f"the dry run saw {dry['stale']} stale of 3, expected 2"
    assert dry["deleted"] == 0 and dry["bytes"] == want_bytes, (
        f"a dry run that counts {dry['bytes']} B against the {want_bytes} B it named has "
        "no number an operator can approve against")
    assert all(p.exists() for p in stale_two + [fresh]), "a dry run unlinked something"

    swept = rs.sweep_memory_graph(True, time.time(), root=root)
    assert swept["deleted"] == dry["stale"] == 2, (
        f"--apply removed {swept['deleted']} files where the dry run promised "
        f"{dry['stale']} — the approved run is not the run that happened")
    assert swept["bytes"] == want_bytes and swept["bytes"] > 0, (
        "the apply pass reclaimed no bytes, which is what sizing a file AFTER unlinking it "
        "looks like: the KiB figure the line exists to carry would be 0")
    assert not any(p.exists() for p in stale_two), "a stale recording survived --apply"
    assert fresh.exists(), "a recording inside the horizon was deleted"
    assert swept["kept"] == 1, f"the pass counted {swept['kept']} fresh file(s) inside the horizon"


def test_the_sweep_dry_run_and_apply_line_agree_on_the_memory_graph_count(rs, capsys,
                                                                         monkeypatch):
    """#3499 clause 1's reporting half: the line counts what the pass did, in both modes.

    `main()` is what task #79 and cron invoke, so the pair is pinned through it: the dry run
    says `would delete` with `KiB candidate`, `--apply` says `deleted` with `KiB freed`, and
    the count is the same 2 in both because they walk one seed twice.
    """
    root = Path(rs.MEMORY_GRAPH_DIR)
    _mg_seed(root, MG_CANDIDATES.format("2026-07-01"), days_old=120)
    _mg_seed(root, MG_JUDGMENTS.format("2026-07-05"), days_old=116)
    _mg_seed(root, MG_CANDIDATES.format("2026-10-25"), days_old=1)

    def mg_line() -> str:
        lines = [ln for ln in capsys.readouterr().out.splitlines() if "memory-graph" in ln]
        assert len(lines) == 1, f"expected exactly one memory-graph line, got {lines}"
        return lines[0]

    monkeypatch.setattr("sys.argv", ["retention-sweep.py"])
    assert rs.main() == 0, "dry run must exit 0"
    dry = mg_line()
    assert f">{rs.MEMORY_GRAPH_MAX_AGE_DAYS}d" in dry, dry
    assert "2 would delete" in dry and "KiB candidate" in dry, dry
    assert "deleted," not in dry and "freed" not in dry, (
        f"the dry run used an apply verb: {dry}")

    monkeypatch.setattr("sys.argv", ["retention-sweep.py", "--apply"])
    assert rs.main() == 0
    applied = mg_line()
    assert "2 deleted" in applied and "KiB freed" in applied, applied
    assert "would delete" not in applied and "candidate" not in applied, applied
    assert not (root / MG_CANDIDATES.format("2026-07-01")).exists()
    assert (root / MG_CANDIDATES.format("2026-10-25")).exists()


def test_the_dated_proposals_floor_holds_two_recordings_so_1410_keeps_its_witness(rs):
    """#3499 clause 2: the witness floor is a COUNT, and the sweep cannot drop below it.

    `accumulated_record_lost` (`scripts/memory/semantic-entity-resolution.py:1114-1130`)
    globs `semantic-proposals-????-??-??.jsonl` and refuses a run whose accumulated record
    cannot be reproduced from those files — the guard that exists because a wipe once went
    unnoticed (#1410). A bare 30-day window would leave it one witness the moment the weekly
    job skips two runs, since the store gains one dated file a week and prunes on the same
    clock it fills.

    Four stale recordings, no fresh ones: the pass must take the two oldest and hold the two
    newest stale ones. The floor is then re-read with the GUARD's own glob and size predicate
    — that is the seam between the two files, and it is the only way this node can say
    something the sweep's own counters cannot.
    """
    horizon = rs.MEMORY_GRAPH_MAX_AGE_DAYS
    root = Path(rs.MEMORY_GRAPH_DIR)
    stale = [_mg_seed(root, MG_PROPOSALS.format(d), days_old=horizon + age, size=1000 + i)
             for i, (d, age) in enumerate((("2026-07-01", 120), ("2026-07-08", 113),
                                           ("2026-07-15", 106), ("2026-07-22", 99)))]

    dry = rs.sweep_memory_graph(False, time.time(), root=root)
    assert dry["witness_held"] == 2, f"the floor held {dry['witness_held']}, not 2"
    assert dry["stale"] == 2, f"the dry run would take {dry['stale']} of 4 stale proposals"

    swept = rs.sweep_memory_graph(True, time.time(), root=root)
    assert swept["deleted"] == 2, swept
    survivors = sorted(p.name for p in root.glob(MG_PROPOSALS_GLOB))
    assert len(survivors) == rs.MEMORY_GRAPH_PROPOSALS_KEEP == 2, survivors
    assert survivors == sorted(p.name for p in stale[-2:]), (
        f"the floor kept {survivors}; holding the FRESHEST stale recordings is what keeps "
        "them likely to still describe the current entity set")

    # The guard's own expression, read across the process boundary it lives behind.
    witnesses = [p for p in sorted(root.glob(MG_PROPOSALS_GLOB))
                 if p.name != "semantic-proposals-cumulative.jsonl" and p.stat().st_size > 0]
    assert len(witnesses) >= rs.MEMORY_GRAPH_PROPOSALS_KEEP, (
        f"after a sweep the #1410 guard's glob finds {len(witnesses)} recording(s); at 0 or "
        "1 the guard has nothing to compare and disarms silently")


def test_the_proposals_floor_counts_survivors_so_no_shape_of_the_store_disarms_1410(rs):
    """#3499 clause 2's other half: the floor is on SURVIVORS, whichever side they sit on.

    The pinned four-stale case exercises the floor when nothing inside the horizon can be a
    witness. Two shapes still have to hold, and both are what the live directory is actually
    shaped like as the weekly job ages:

    * the fresh set already covers the floor (3 inside 30 days, 2 past) — here the floor must
      NOT veto an honest age delete, because the survivors are the fresh recordings and the
      guard still finds at least `MEMORY_GRAPH_PROPOSALS_KEEP` of them;
    * the whole store is below the floor (1 stale recording, nothing fresh) — here age alone
      must never take it, or the sweep itself becomes the wipe #1410 was filed over.

    Reading a floor as "hold N out of the stale group" gets the first shape right and the
    second wrong, and reading it as "delete what is old" gets the second wrong outright; this
    node is what the difference between those two readings costs. Both survivors are counted
    with the guard's own glob and size predicate, not this file's counters.
    """
    horizon = rs.MEMORY_GRAPH_MAX_AGE_DAYS
    keep = rs.MEMORY_GRAPH_PROPOSALS_KEEP
    root = Path(rs.MEMORY_GRAPH_DIR)

    def witnesses() -> "list[Path]":
        return [p for p in sorted(root.glob(MG_PROPOSALS_GLOB))
                if p.name != "semantic-proposals-cumulative.jsonl" and p.stat().st_size > 0]

    fresh = [_mg_seed(root, MG_PROPOSALS.format(d), days_old=age, size=900 + i)
             for i, (d, age) in enumerate((("2026-10-25", 2), ("2026-10-18", 9),
                                           ("2026-10-11", 16)))]
    stale = [_mg_seed(root, MG_PROPOSALS.format(d), days_old=age, size=700 + i)
             for i, (d, age) in enumerate((("2026-08-05", 90), ("2026-08-12", 83)))]

    dry = rs.sweep_memory_graph(False, time.time(), root=root)
    assert dry["witness_held"] == 0, (
        f"the floor held {dry['witness_held']} stale recording(s) although "
        f"{len(fresh)} fresh ones already cover the floor of {keep}")
    assert dry["stale"] == len(stale), (
        f"a pass that must hold nothing still declined {len(stale) - dry['stale']} honest "
        "age delete(s)")

    swept = rs.sweep_memory_graph(True, time.time(), root=root)
    assert swept["deleted"] == len(stale), swept
    survivors = witnesses()
    assert len(survivors) == len(fresh) >= keep, (
        f"after taking every stale recording the guard's glob finds {len(survivors)} "
        f"witness(es) against a floor of {keep}")
    assert {p.name for p in survivors} == {p.name for p in fresh}, survivors

    for p in survivors:
        p.unlink()
    last = _mg_seed(root, MG_PROPOSALS.format("2026-08-19"), days_old=horizon + 75, size=880)
    assert len(witnesses()) == 1 < keep, "the sub-floor shape was not seeded"

    swept_two = rs.sweep_memory_graph(True, time.time(), root=root)
    assert swept_two["deleted"] == 0 and swept_two["witness_held"] == 1, swept_two
    assert last.exists(), (
        "the sweep deleted the only dated recording with bytes in it: a guard whose witness "
        "set can be emptied by an age rule is a guard the sweep disarms itself")
    assert len(witnesses()) >= 1, witnesses()


def test_the_five_live_memory_graph_names_survive_the_sweep_however_old(rs):
    """#3499 clause 3: the live names are held by NAME, and the line says so separately.

    None of these five matches a dated pattern, so a bare glob is already enough to spare
    them — which is exactly why the hold is written as a name list and reported as one: the
    day a fourth dated-looking family appears in this directory, the thing that saves the
    cumulative record is a name on a list, not a lucky shape. `semantic-proposals-latest.jsonl`
    is a symlink onto the cumulative file, so store 7's rule applies to it as well: held, and
    never followed.

    The `.bak` rotation of `semantic-verdicts-pairs.jsonl` rides along here because its
    absence from this store is a decision, not an oversight: `compact_verdict_cache(keep=5)`
    in the resolution job already caps it, and two owners for one rotation is a bug.
    """
    root = Path(rs.MEMORY_GRAPH_DIR)
    root.mkdir(parents=True, exist_ok=True)
    held = {}
    for name in rs.MEMORY_GRAPH_HELD_NAMES:
        path = root / name
        if name == "semantic-proposals-latest.jsonl":
            path.symlink_to(root / "semantic-proposals-cumulative.jsonl")
        else:
            path.write_bytes(b"y" * 4096)
        _backdate(path, 400)
        held[name] = path
    bak = root / "semantic-verdicts-pairs.jsonl.20260101T000000Z.bak"
    bak.write_bytes(b"z" * 4096)
    _backdate(bak, 400)
    dated = _mg_seed(root, MG_CANDIDATES.format("2026-06-01"), days_old=170)

    p = rs.sweep_memory_graph(True, time.time(), root=root)
    assert p["deleted"] == 1, f"the pass deleted {p['deleted']} file(s), not the 1 dated one"
    assert p["held_live"] == len(rs.MEMORY_GRAPH_HELD_NAMES) == 5, p
    assert p["held_link"] == 1, f"the latest symlink counted as {p['held_link']}"
    for name, path in held.items():
        assert path.exists() or path.is_symlink(), f"{name} was deleted"
    assert (root / "semantic-proposals-latest.jsonl").is_symlink(), (
        "the latest pointer is no longer a symlink: the pass followed it or replaced it")
    assert bak.exists(), (
        "the .bak rotation was aged here as well as by compact_verdict_cache's keep=5")
    assert not dated.exists(), "the one dated file this pass should have taken is still there"
    assert p["witness_held"] == 0, f"no dated proposals exist, yet the line holds {p['witness_held']}"

    line = rs._memory_graph_line(p)
    assert "held" in line, line
    for name in rs.MEMORY_GRAPH_HELD_NAMES:
        assert name in line, f"{name} is not named in the held clause: {line}"
    assert "1 deleted" in line, (
        f"the held files were folded into the deleted count or lost from it: {line}")


def test_the_memory_graph_horizon_is_one_constant_quoted_in_the_store_and_registered(rs,
                                                                                     capsys,
                                                                                     monkeypatch):
    """#3499 clause 4: one number, one docstring reference to it, one line among the stores.

    The store's docstring quotes `MEMORY_GRAPH_MAX_AGE_DAYS` and states no digits: a number
    written twice is a number that goes false in one of the two places, which is the failure
    this file's other docstring guards were written for.

    Registration is pinned through `main()` rather than a list of names, because the thing
    that matters is that the line is PRINTED among the other stores' lines — a function that
    exists and is never called reports nothing.
    """
    doc = rs.sweep_memory_graph.__doc__ or ""
    assert "MEMORY_GRAPH_MAX_AGE_DAYS" in doc, "the docstring does not quote the constant"
    assert "30" not in doc, (
        f"the docstring restates the horizon as a number, so the constant and the prose can "
        f"now disagree: {doc}")
    assert rs.MEMORY_GRAPH_MAX_AGE_DAYS == 30

    monkeypatch.setattr("sys.argv", ["retention-sweep.py"])
    assert rs.main() == 0
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("  ")]
    mg = [ln for ln in lines if "memory-graph" in ln]
    assert len(mg) == 1, f"expected the store's one line among {len(lines)}, got {mg}"
    # #3499 clause 4 pinned this line as the LAST printed store line, which was true until
    # #3789 appended the safety-denial store below it. What that clause was for — the store is
    # registered and prints in the appended tail, not inserted among items 1-24 — is unchanged;
    # only the offset moves, one place per store appended below it since: #3789, #3951, #4060,
    # #4205, #4206 and now #4592's snapshot store, which is why this reads seventh-to-last.
    assert lines.index(mg[0]) == len(lines) - 9, (
        "the store does not print seventh-to-last, the slot #3499's append left it in once "
        "#3789 appended the safety-denial store, #3951 the kg index residue store, #4060 "
        "the held rounds store, #4205 the ceiling report store, #4206 the fact write-gate "
        "journal and #4592 the facts-snapshot store below it: task 79's numbered enumeration "
        "is matched to these lines positionally")


def test_an_absent_memory_graph_directory_reports_itself_as_absent_and_is_not_created(rs):
    """#3499 clause 4's other half: `no memory-graph store yet`, not a bare 0.

    `0 files` is also what a store whose path was mistyped prints, and on this box the
    directory is created by the weekly resolution job, not by the sweep — a sweep that
    "helped" by making the directory would report a store it had just invented.
    """
    absent = Path(rs.MEMORY_GRAPH_DIR).parent / "no-such-memory-graph"
    assert not absent.exists()
    p = rs.sweep_memory_graph(False, time.time(), root=absent)
    assert p["present"] is False and p["files"] == 0 and p["stale"] == 0, p
    line = rs._memory_graph_line(p)
    assert "no memory-graph store yet" in line, line
    assert "0 KiB candidate" not in line, (
        f"an absent store reads as a measured zero: {line}")
    assert not absent.exists(), "the sweep created a store it only reports on"


# ---------------------------------------------------------------------------
# #4660: what the `#:` block above `MEMORY_GRAPH_DATED_GLOBS` is allowed to say.
#
# The store's scope is a decision owed-check makes and records in its own session JSON; the
# file's only job is to stop reading as an open question once one has been made. The
# sentence these nodes replace — "whether they join it is owed-check's ruling on #3499" —
# was still asking 25 days after #3499 closed (done 2026-11-03), and the run that settled it,
# 20261127_233122_owedcheck_b170, left no trace in this tree outside that prose.
# ---------------------------------------------------------------------------

def _memory_graph_globs_comment() -> str:
    """The prose of the `#:` block sitting immediately above `MEMORY_GRAPH_DATED_GLOBS`.

    Returned with each line's `#:` marker removed, so a phrase is matched as the reader sees
    it rather than as the source wraps it: one sentence crossing a line break still carries
    its `#:` in the raw text, and a check for `ruled OUT of this store, not owed` against
    that raw text can only ever fail.

    Located by walking up from the assignment rather than by line number: that block has
    moved four times since `bca1f5c9` wrote it (:4427 → :4636 → :4838 → :5015 → :5294, the
    2026-11-27 ruling's own drift count), and citing it by number is exactly how
    `entity-merges-2026-11-08-*.witness.md` and its 11-16 sibling went stale on :4636 and
    :5015-5018.
    """
    lines = Path(_SCRIPT).read_text(encoding="utf-8").splitlines()
    hit = [i for i, ln in enumerate(lines) if ln.startswith("MEMORY_GRAPH_DATED_GLOBS = (")]
    assert len(hit) == 1, f"the store's glob tuple is assigned {len(hit)} times in {_SCRIPT}"
    start = hit[0]
    while start > 0 and lines[start - 1].startswith("#:"):
        start -= 1
    return "\n".join(ln.lstrip("#:").strip() for ln in lines[start:hit[0]])


def test_the_entity_merges_exclusion_reads_as_a_ruling_and_not_an_open_question():
    """#4660 clause 1: the comment states the 2026-11-27 decision WITH its evidence.

    A ruling held only in `20261127_233122_owedcheck_b170.json` is invisible to the next
    reader of this file, and a deferral naming a closed item reads as an invitation to make
    the change the ruling forbade. So the exclusion now carries its own provenance: the run
    that ruled, its date, the two figures it measured, and who owns a load-bearing plan.
    """
    src = Path(_SCRIPT).read_text(encoding="utf-8")
    assert "ruling on #3499" not in src, (
        "the deferral is back: #3499 is done (2026-11-03), so asking whether these files "
        "join the store restates a question that was answered on 2026-11-27")

    flat = " ".join(_memory_graph_globs_comment().split())
    assert "ruled OUT of this store, not owed" in flat, (
        f"entity-merges-* is not stated as a settled exclusion: {flat}")
    assert "20261127_233122_owedcheck_b170" in flat, (
        "the ruling names no run. A ruling cited by item number alone is what the "
        "2026-11-27 pass itself misread: #3499's activity-log restatement cuts the entry "
        "at its evidence text, so the decision did not survive there")
    assert "2026-11-27" in flat, "the ruling carries no date, so the next pass re-rules it"
    assert "2.5 MiB" in flat and "75 plans" in flat, (
        "the reclaimable side of the pricing is gone — 75 plans past the 30-day horizon "
        "at 2,628,143 B, measured 2026-11-27 — so the comment states a verdict, not a cost")
    assert "0.09 MiB/day" in flat, (
        "the growth side is gone, and 2.5 MiB with nothing to divide it by reads as a gain")
    assert "backlog/data/" in flat and ".witness.md" in flat, (
        "the comment no longer says what bounds these plans: a load-bearing plan is held "
        "by its vault commit plus its witness sibling, never by this store's horizon")


def test_the_three_other_unmatched_families_are_unmatched_rather_than_ruled_out():
    """#4660 clause 2: the 2026-11-27 ruling covers `entity-merges-*` and nothing else.

    The sentence this replaces named all four dated siblings "out of this store's scope",
    which folded an opposite ruling into an exclusion: owed-check
    20261106_073604_owedcheck_fcf3 (2026-11-06) ruled `entity-ambiguous-*.md`,
    `classify74-*.log` and `classified-v4-preflight-*.jsonl.bak` IN as one new store, and
    that store was never built. Calling them excluded by ruling closes a question nobody
    answered — the same burial this item was filed to undo.
    """
    flat = " ".join(_memory_graph_globs_comment().split())
    for name in ("entity-ambiguous-*.md", "classify74-*.log",
                 "classified-v4-preflight-*.jsonl.bak"):
        assert name in flat, (
            f"{name} is no longer named as a file these globs do not match, so the store "
            "it was ruled into has no trace in the file that omits it")
    assert "NOT ruled out" in flat, (
        "the three siblings are called excluded again; the only ruling about them was IN")
    assert "20261106_073604_owedcheck_fcf3" in flat and "2026-11-06" in flat, (
        "the opposite decision is not attributed to its run and date, so a reader takes "
        "the absence of a glob as the absence of a ruling")
    assert "ruled them IN" in flat and "never built" in flat, (
        "the 2026-11-06 decision must read as unexecuted, or those families look retained "
        "by design while nothing ages them")
    tail = flat[flat.index("entity-ambiguous-*.md"):]
    assert "ruled OUT" not in tail, (
        "entity-merges-*'s exclusion was extended past entity-merges-*")


def test_the_entity_merges_ruling_bound_no_glob_and_moved_no_horizon(rs):
    """#4660 clause 3: the ruling is prose, so no name may start matching here.

    `MEMORY_GRAPH_DATED_GLOBS` is the whole of this store's reach: the tuple gaining a
    fourth entry, or any entry widening to catch a non-`semantic-` name, is the change the
    2026-11-27 ruling refused for `entity-merges-*` and the unbuilt 2026-11-06 store has
    never authorised for the other three. The horizon is pinned beside it because the two
    are the store's only two numbers, and a comment edit that moved either is the diff this
    clause says did not happen.
    """
    import fnmatch

    assert rs.MEMORY_GRAPH_DATED_GLOBS == (
        "semantic-entity-candidates-????-??-??.jsonl",
        "semantic-entity-judgments-????-??-??.jsonl",
        "semantic-proposals-????-??-??.jsonl",
    ), "the store's glob tuple is no longer exactly the three semantic dated families"
    assert rs.MEMORY_GRAPH_MAX_AGE_DAYS == 30, "the horizon moved along with the prose"

    for name in ("entity-merges-2026-11-16-20261116T160049Z.jsonl",
                 "entity-ambiguous-2026-11-06.md",
                 "classify74-2026-09-30.log",
                 "classified-v4-preflight-2026-09-30.jsonl.bak",
                 "classified-v4-batch.jsonl"):
        assert not any(fnmatch.fnmatch(name, g) for g in rs.MEMORY_GRAPH_DATED_GLOBS), (
            f"{name} is now inside this store's reach, which ages a family the "
            "2026-11-27 ruling excluded or a family no built store covers")


# ---------------------------------------------------------------------------
# #3632: the candidate store's age rule and the verdict ledger's reopen horizon.
#
# The defect, measured over the live corpus on 2026-10-31 and re-measured 2026-11-03:
# `skill_verdicts` releases a terminal verdict 60 days after the key's FIRST decision, and
# `nightly-skill-consolidation` §0.2 names that reopen as the reason a pattern may safely
# end its life on `reviewed_authored`; this sweep unlinked the snapshot that reopen reads
# 30 days after its mtime. 60 > 30, so the reopen's own evidence could not outlive the
# verdict by construction. Three of the eleven file-backed terminal keys were already
# UNREACHABLE on 2026-11-03 (`http_search/logic` reopen 2026-12-14 vs prunable 2026-11-16,
# `seq-2-bash-other-err-bash-other` 2026-11-10 vs 2026-11-04, `seq-2-http-fetch-err-http-fetch`
# 2026-12-10 vs 2026-11-15), and two more of the five triage named had already gone fileless
# in the three days since — the mechanism was destroying the evidence while it was being
# written down.
#
# The fix is a HOLD, not a longer horizon: a snapshot past `CANDIDATE_MAX_AGE_DAYS` survives
# while `skill_verdicts.reopen_expiry` for its key is still in the future, and never past
# `CANDIDATE_HOLD_MAX_AGE_DAYS`. Every node below seeds its own ledger through
# `$SKILL_VERDICTS_STORE`, which the `rs` fixture points at an absent file.
# ---------------------------------------------------------------------------

#: A member of `skill_verdicts.TERMINAL_VERDICTS`, so `is_terminal` binds it.
CV_TERMINAL = "rejected_false_positive"
#: NOT in `TERMINAL_VERDICTS`: a proposed patch below the auto-apply threshold keeps
#: accumulating evidence and its verdict binds nothing, so its evidence needs no hold.
CV_NON_TERMINAL = "proposed"
#: The status the miner writes when a terminal verdict blocked the key — the one every
#: file in the live corpus carries, and the reason the keep-list protects none of it.
CV_SUPERSEDED = "superseded_by_verdict"


def _cv_stamp(days_ago: float) -> str:
    """An ISO stamp `days_ago` days before now, in `skill_verdicts.now_iso`'s own shape."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ",
                         time.gmtime(time.time() - days_ago * 86400))


def _cv_candidate(root: Path, key: str, *, days_old: float, status: str = CV_SUPERSEDED,
                  name: str | None = None, with_body_pattern: bool = False) -> Path:
    """One processed candidate, its mtime the instant the miner is meant to have written it.

    Carries a body line starting `pattern:` or `status:` because mined bodies do exactly
    that, quoting the sessions they were mined from — a match against one of them would join
    a snapshot to a verdict made about a different pattern.
    """
    root.mkdir(parents=True, exist_ok=True)
    path = root / (name or f"candidate-{key.replace('/', '-')}-{days_old:g}.md")
    body = ""
    if with_body_pattern:
        body = "\nThe session also mentions\npattern: Bash/logic\nstatus: pending\n"
    path.write_text(
        f"---\npattern: {key}\nstatus: {status}\noccurrences: 4\n---\n\n"
        f"Body prose for {key}.\nstatus: pending_review and pattern: Edit/logic appear here "
        f"as quoted text.{body}",
        encoding="utf-8")
    _backdate(path, days_old)
    return path


def _cv_verdict(key: str, *, verdict: str = CV_TERMINAL, first_days_ago: float | None = None,
                decided_days_ago: float = 0.0) -> dict:
    """Append one ledger row for `key`, dated in days-relative-to-now.

    `first_days_ago` is omitted to exercise the pre-#2746 shape (a row with no
    `first_decided_at`, which `date_leg_anchor` ages on its own `decided_at`).
    """
    store = Path(os.environ["SKILL_VERDICTS_STORE"])
    store.parent.mkdir(parents=True, exist_ok=True)
    row = {"pattern_key": key, "verdict": verdict,
           "decided_at": _cv_stamp(decided_days_ago),
           "reason": f"seeded by test_retention_sweep for {key}"}
    if first_days_ago is not None:
        row["first_decided_at"] = _cv_stamp(first_days_ago)
    with store.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")
    return row


def _cv_line(capsys) -> str:
    out = capsys.readouterr().out
    lines = [ln for ln in out.splitlines() if "skill candidates" in ln]
    assert len(lines) == 1, f"expected exactly one candidates line, got {lines}"
    return lines[0]


def test_a_candidate_past_the_age_rule_is_held_while_its_key_can_still_reopen(rs):
    """#3632 clause 1: the two horizons are one rule now, and the two verbs agree on it.

    Two 40-day-old `superseded_by_verdict` snapshots, both past `CANDIDATE_MAX_AGE_DAYS` and
    neither on the keep-list, differing only in how old their key's FIRST decision is: 20
    days (reopen comes due in 40, so the snapshot is still the evidence a re-adjudication
    needs) and 80 days (reopen passed 20 days ago, so the verdict no longer binds and the
    file is exactly the litter the 30-day rule exists to clear). The first survives `--apply`
    and the second is unlinked.

    40 days is chosen so both files are past the 30-day age rule and inside the 75-day cap:
    a fixture where the held file was also past the cap would prove the cap and not the hold.
    """
    assert rs.CANDIDATE_MAX_AGE_DAYS == 30, "the store's age rule moved off 30 days"
    held_key, gone_key = "Bash/logic", "Edit/logic"
    held = _cv_candidate(Path(rs.CANDIDATES_DIR), held_key, days_old=40)
    gone = _cv_candidate(Path(rs.CANDIDATES_DIR), gone_key, days_old=40)
    _cv_verdict(held_key, first_days_ago=20)
    _cv_verdict(gone_key, first_days_ago=80)
    gone_bytes = gone.stat().st_size
    now = time.time()

    dry = rs.sweep_candidates(False, now)
    assert dry[0] == 1 and dry[2] == 1, (
        f"the dry run reported {dry[0]} deleted / {dry[2]} held where the seed is one of "
        "each — the number an operator approves `--apply` against is not the seed's")
    assert dry[1] == gone_bytes, (
        "the dry run's KiB figure counted the held file, which no run frees")
    assert held.exists() and gone.exists(), "a dry run unlinked something"

    deleted, freed, held_n = rs.sweep_candidates(True, now)
    assert (deleted, freed, held_n) == (1, gone_bytes, 1), (
        f"--apply returned {(deleted, freed, held_n)} where the dry run promised "
        f"{dry} — the approved run is not the run that happened")
    assert held.exists(), (
        f"{held_key}'s only snapshot was unlinked while its date-leg reopen is still 40 "
        "days away, which is the #3632 defect itself")
    assert not gone.exists(), (
        f"{gone_key} was held although its reopen came due 20 days ago — a hold with no "
        "release is a store that never bounds")


def test_the_hold_comes_from_reopen_expiry_so_a_reconfirmed_key_keeps_its_first_expiry(rs,
                                                                                      monkeypatch):
    """#3632 clause 2: the horizon is `skill_verdicts.reopen_expiry`, not arithmetic here.

    `Bash/timeout` is the nightly write-back's own shape: `record` always stamps the line it
    appends with now, so a recurring key carries `decided_at` = today. #2746 moved the date
    leg to `first_decided_at` precisely because re-confirming on `decided_at` slid every
    expiry 60 days further out. So a snapshot whose key was FIRST decided 80 days ago and
    re-confirmed tonight must be RELEASED — and a sweep that added 60 days to `decided_at`
    itself, instead of calling the function, would hold it.

    The direction that cannot be satisfied by a second constant is the monkeypatch: 60 days
    is the ledger module's number, so shortening THAT to 10 days must flip a held file to
    deleted, and stretching it to 400 must do the reverse. A copy of the arithmetic in this
    script would answer to neither, and the script defines no such copy to answer to.
    """
    assert not hasattr(rs, "REOPEN_AFTER_DAYS"), (
        "this script grew a second reopen horizon; the hold must read "
        "`skill_verdicts.reopen_expiry` (#2746's anchor rule lives in that one function)")
    key = "Bash/timeout"
    stale_reconfirm = _cv_candidate(Path(rs.CANDIDATES_DIR), key, days_old=40)
    _cv_verdict(key, first_days_ago=80, decided_days_ago=0)

    deleted, _, held_n = rs.sweep_candidates(True, time.time())
    assert (deleted, held_n) == (1, 0), (
        f"a key first decided 80 days ago but re-confirmed tonight held its snapshot "
        f"({deleted} deleted, {held_n} held) — the expiry slid onto the latest append, "
        "which is the defect #2746 closed inside `check` and this store must not reopen")
    assert not stale_reconfirm.exists()

    _cv_verdict("Edit/logic", first_days_ago=20, decided_days_ago=0)
    still_held = _cv_candidate(Path(rs.CANDIDATES_DIR), "Edit/logic", days_old=40)
    sv = rs._verdicts_module()
    assert sv.reopen_expiry({"first_decided_at": _cv_stamp(20)}) is not None

    monkeypatch.setattr(sv, "REOPEN_AFTER_DAYS", 10)
    deleted, _, held_n = rs.sweep_candidates(True, time.time())
    assert (deleted, held_n) == (1, 0), (
        f"shortening the LEDGER's horizon to 10 days left the sweep holding a 20-day-old "
        f"decision ({deleted} deleted, {held_n} held): this script is deciding on an "
        "horizon of its own rather than the one `reopen_expiry` returns")
    assert not still_held.exists()

    monkeypatch.setattr(sv, "REOPEN_AFTER_DAYS", 400)
    revived = _cv_candidate(Path(rs.CANDIDATES_DIR), "Edit/logic", days_old=40)
    deleted, _, held_n = rs.sweep_candidates(True, time.time())
    assert (deleted, held_n) == (0, 1), (
        f"stretching the LEDGER's horizon to 400 days left the sweep deleting the snapshot "
        f"({deleted} deleted, {held_n} held) that the ledger now says is still evidence")
    assert revived.exists()


def test_a_candidate_with_no_binding_verdict_or_an_actionable_status_is_still_pruned(rs):
    """#3632 clause 3: the hold reaches exactly the keys a verdict binds, and no others.

    Four files, all 40 days old, all past the age rule, none of which the rule may hold:
    a key with no ledger row at all; a key whose latest verdict is `proposed`, which is not
    terminal and therefore binds nothing even though its date is 40 days off; a file whose
    OWN status is actionable (`pending_review` → the keep-list spares it, and it is NOT
    counted as held, because counting it would fold the whole pending corpus into the number
    the operator reads as "the reopen hold is working"); and a file with no `pattern:` in
    frontmatter whose body quotes a held key, which must be pruned rather than joined to
    that key's verdict. A fifth file, 5 days old with an unexpired key, is not held either —
    it is simply not yet due, and a count that included it would be a count of every nightly
    emission rather than of the ones this rule spared.
    """
    cands = Path(rs.CANDIDATES_DIR)
    orphan = _cv_candidate(cands, "Write/logic", days_old=40)
    non_terminal = _cv_candidate(cands, "http_fetch/not_found", days_old=40)
    actionable = _cv_candidate(cands, "Bash/logic", days_old=40, status="pending_review")
    body_decoy = _cv_candidate(cands, "", days_old=40, name="candidate-body-decoy.md",
                               with_body_pattern=True)
    fresh = _cv_candidate(cands, "Edit/logic", days_old=5)
    _cv_verdict("http_fetch/not_found", verdict=CV_NON_TERMINAL, first_days_ago=20)
    _cv_verdict("Bash/logic", first_days_ago=20)
    _cv_verdict("Edit/logic", first_days_ago=20)

    want = sum(p.stat().st_size for p in (orphan, non_terminal, body_decoy))
    deleted, freed, held_n = rs.sweep_candidates(True, time.time())
    assert (deleted, held_n) == (3, 0), (
        f"{deleted} deleted / {held_n} held where three of the four stale files should have "
        "been pruned and none held: the hold reached past the keys it is owed")
    assert freed == want, (
        f"the line's KiB figure is {freed} against the {want} bytes the three pruned files "
        "hold — freed is what an operator sizes the store against")
    for doomed in (orphan, non_terminal, body_decoy):
        assert not doomed.exists(), f"{doomed.name} survived on a hold it is not owed"
    assert actionable.exists(), "the keep-list stopped covering an actionable candidate"
    assert fresh.exists(), "a candidate inside the age rule was deleted"


def test_an_unreadable_ledger_falls_back_to_the_age_rule_and_the_sweep_finishes(rs, capsys,
                                                                              monkeypatch):
    """#3632 clause 4, first half: a ledger that cannot be read never stops the sweep.

    Three failure shapes, all with an unexpired terminal verdict seeded so a hold is what a
    working ledger would do: the file is simply missing, its rows are not JSON, and the
    module will not import at all. Each must fall back to the plain 30-day rule and still
    finish, and the last two must say why. Retaining everything instead would turn a corrupt
    line into an unbounded corpus, which is the failure this store was written against.

    The whole-script form is pinned through `main()` because `main()` is what task #79 and
    cron invoke: the candidates line has to print and the exit code has to be 0 whatever the
    ledger says, or one bad afternoon turns the weekly bound into a traceback and every
    store after it on the list goes unbounded with it.
    """
    key = "Bash/logic"
    store = Path(os.environ["SKILL_VERDICTS_STORE"])

    held = _cv_candidate(Path(rs.CANDIDATES_DIR), key, days_old=40)
    assert not store.exists(), "the fixture is meant to seed an absent ledger"
    deleted, _, held_n = rs.sweep_candidates(True, time.time())
    assert (deleted, held_n) == (1, 0), (
        f"an absent ledger held {held_n} and deleted {deleted}: the fallback must be "
        "today's 30-day rule, and it must not need the file to exist to run it")
    assert not held.exists()

    store.write_text("this is not json\n" + json.dumps(
        {"pattern_key": "Edit/logic", "verdict": CV_TERMINAL,
         "first_decided_at": _cv_stamp(20), "decided_at": _cv_stamp(20)}) + "\n",
        encoding="utf-8")
    unparseable = _cv_candidate(Path(rs.CANDIDATES_DIR), key, days_old=40)
    guarded = _cv_candidate(Path(rs.CANDIDATES_DIR), "Edit/logic", days_old=40)
    deleted, _, held_n = rs.sweep_candidates(True, time.time())
    assert (deleted, held_n) == (1, 1), (
        f"a ledger whose first row is garbage deleted {deleted} and held {held_n}: one bad "
        "line must cost its own key the hold, not the ledger's other keys")
    assert not unparseable.exists() and guarded.exists()
    assert "not JSON" in capsys.readouterr().err, (
        "an unparseable ledger row was skipped in silence")

    def boom():
        raise ImportError("no skill_verdicts here")

    monkeypatch.setattr(rs, "_verdicts_module", boom)
    _cv_verdict(key, first_days_ago=20)
    again = _cv_candidate(Path(rs.CANDIDATES_DIR), key, days_old=40)
    deleted, _, held_n = rs.sweep_candidates(True, time.time())
    # TWO deletions, not one: `again`, and the `guarded` file the PREVIOUS stage held.
    # That is the point of asserting it this way — a fallback that kept last run's hold
    # would be freezing a decision it can no longer read, which is retaining-everything
    # wearing the fallback's clothes. The store is not reset between the three failure
    # shapes in this node on purpose: the same files are what the next night sees.
    assert (deleted, held_n) == (2, 0), (
        f"a failed import deleted {deleted} and held {held_n} of the 2 stale files on disk: "
        "the module is not optional in the hold's favour, it is required for one to exist, "
        "and a hold from a run that could read the ledger must not survive into one that "
        "cannot")
    assert not again.exists() and not guarded.exists(), (
        f"a snapshot held by the previous stage survived the ledger going un_readable "
        f"(guarded still on disk: {guarded.exists()})")
    assert "unreadable" in capsys.readouterr().err, (
        "the fallback ran without naming the reason it ran")

    monkeypatch.setattr(sys, "argv", ["retention-sweep.py", "--apply"])
    _cv_candidate(Path(rs.CANDIDATES_DIR), key, days_old=40)
    assert rs.main() == 0, "an unreadable ledger stopped the sweep"
    line = _cv_line(capsys)
    assert f">{rs.CANDIDATE_MAX_AGE_DAYS}d" in line and "held" in line, (
        f"the candidates line vanished with the ledger: {line}")


def test_the_hold_never_outlasts_the_cap_however_the_ledger_dates_the_key(rs):
    """#3632 clause 4, second half: 75 days of mtime is the ceiling, whatever the ledger says.

    The anchor is operator-written text — `skill_verdicts._parse_ts` accepts any ISO stamp —
    so a `first_decided_at` dated in the future states a reopen that never comes due, and a
    hold that asks only "is the leg still in the future?" would keep that key's snapshots
    forever. Two files carry the same future-dated verdict and differ only in age: 40 days
    survives under the cap, 80 days does not, and the older one is reported as deleted rather
    than as held, so a cap that fired is a visible event and not a silent exemption.

    75 is 60 (`REOPEN_AFTER_DAYS`) plus 15 for the nightly to re-adjudicate at the instant the
    leg comes due; it is a ceiling on one file's mtime, not a second reopen horizon, which is
    why the sweep never adds it to anything.
    """
    assert rs.CANDIDATE_HOLD_MAX_AGE_DAYS == 75, (
        "the cap moved; it has to stay >= REOPEN_AFTER_DAYS (60) or it releases every "
        "snapshot before the reopen it exists to protect, and <= 90 or one bad key holds "
        "three months of a nightly corpus")
    assert rs.CANDIDATE_HOLD_MAX_AGE_DAYS > rs._verdicts_module().REOPEN_AFTER_DAYS, (
        f"the cap ({rs.CANDIDATE_HOLD_MAX_AGE_DAYS}d) no longer clears the ledger's own "
        f"reopen horizon ({rs._verdicts_module().REOPEN_AFTER_DAYS}d): it would release "
        "every held snapshot before the reopen it exists to protect can fire, which is the "
        "#3632 defect put back with a bigger number on it")
    key = "http_search/logic"
    cands = Path(rs.CANDIDATES_DIR)
    under = _cv_candidate(cands, key, days_old=40)
    over = _cv_candidate(cands, "seq-2-bash-other-err-bash-other", days_old=80,
                         name="candidate-over-cap.md")
    _cv_verdict(key, first_days_ago=-365)
    _cv_verdict("seq-2-bash-other-err-bash-other", first_days_ago=-365)

    over_bytes = over.stat().st_size
    deleted, freed, held_n = rs.sweep_candidates(True, time.time())
    assert (deleted, held_n) == (1, 1), (
        f"a year-dated verdict left {deleted} deleted and {held_n} held: the cap must bind "
        "at 75 days of mtime whatever the ledger claims, or one future stamp makes this "
        "store unbounded")
    assert freed == over_bytes, (
        f"freed {freed} of the {over_bytes} bytes the over-cap file held — the held file "
        "must not be in the KiB figure")
    assert not over.exists(), "the file past the cap survived on a hold the cap forbids"
    assert under.exists(), "the cap released a file still inside it"


def test_the_candidates_line_names_the_held_count_beside_the_deleted_count(rs, capsys,
                                                                          monkeypatch):
    """#3632 clause 5, first half: the hold is in the record, in both modes.

    The line that made #3632 invisible for a month was `skill candidates >30d processed: 6
    deleted, 23 KiB freed` — a number with no second half, so a corpus draining away looked
    identical to a corpus at rest. `N held for an unexpired reopen` is printed in the DRY run
    too, like every other figure on the line, because the operator approves `--apply` from
    these numbers and a hold that only spoke in the run that deletes cannot be approved.
    """
    root = Path(rs.CANDIDATES_DIR)
    _cv_candidate(root, "Bash/logic", days_old=40)
    _cv_candidate(root, "Edit/logic", days_old=40)
    _cv_verdict("Bash/logic", first_days_ago=20)
    _cv_verdict("Edit/logic", first_days_ago=80)

    monkeypatch.setattr(sys, "argv", ["retention-sweep.py"])
    assert rs.main() == 0
    dry = _cv_line(capsys)
    assert f">{rs.CANDIDATE_MAX_AGE_DAYS}d" in dry, dry
    assert "1 deleted" in dry and "1 held for an unexpired reopen" in dry, dry

    monkeypatch.setattr(sys, "argv", ["retention-sweep.py", "--apply"])
    assert rs.main() == 0
    applied = _cv_line(capsys)
    assert "1 deleted" in applied and "1 held for an unexpired reopen" in applied, applied
    assert "2 held" not in applied, (
        f"the applied run counted the deleted file as held too: {applied}")
    assert (root / "candidate-Bash-logic-40.md").exists(), (
        "the line promised a hold the run did not keep")
    assert not (root / "candidate-Edit-logic-40.md").exists()


def test_the_skill_states_the_coupled_horizon_and_the_cap_for_the_candidate_store(rs):
    """#3632 clause 5, second half: the operator's procedure says what the code now does.

    `skills/retention-sweep/SKILL.md` is task #79's prompt, and its candidate row read
    `delete processed candidates >30d (pending/proposed kept)` — an instruction to delete
    exactly the files the 60-day reopen needs. A procedure that describes the old rule is
    worse than no procedure here, because the operator reading `0 deleted` and believing the
    bound held is the same reader #1835 was filed for. So the row names both horizons and
    the cap, by the names the script defines.
    """
    skill = rs.vault_root() / "skills" / "retention-sweep" / "SKILL.md"
    if not skill.is_file():
        pytest.skip(f"the vault skill is not reachable from here: {skill}")

    rows = {ln.split("|")[1].strip(): ln
            for ln in skill.read_text(encoding="utf-8").splitlines()
            if ln.startswith("| ") and ln.count("|") >= 3}
    row = next((ln for store, ln in rows.items() if "skills/candidates" in store), None)
    assert row is not None, f"no candidate row in the skill's store table: {list(rows)}"
    assert "CANDIDATE_MAX_AGE_DAYS" in row and f">{rs.CANDIDATE_MAX_AGE_DAYS}d" in row, row
    assert "REOPEN_AFTER_DAYS" in row, (
        f"the row states an age rule with no reopen horizon beside it: {row}")
    assert "60" in row, f"the row does not name the 60-day leg: {row}"
    assert "CANDIDATE_HOLD_MAX_AGE_DAYS" in row and "75" in row, (
        f"the row states a hold with no cap: {row}")
    assert "superseded_by_verdict" in row, (
        f"the row's keep-list claim no longer names the status every live file carries: {row}")


# ---------------------------------------------------------------------------
# Store 26 (#3789): ~/lloyd-data/safety/denials.jsonl — the guard-refusal journal.
# ---------------------------------------------------------------------------

_RS_DENIALS_PREFIX = "denials-archive-"


def _denial_at(now: float, days_ago: float) -> str:
    """The `at` spelling `append_denial` writes: UTC ISO-8601 to the second, `+00:00`."""
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(now - days_ago * 86400))


def _denial_line(now: float, days_ago: float, *, guard: str = "bash_delete",
                 session: str = "chat-x") -> bytes:
    """One denial line the writer itself could have appended, as BYTES.

    `json.dumps(row, sort_keys=True)` is `app/harness/denial_journal.py:220`'s own call with
    its own key set, so a fold that re-serialised the parsed row would reproduce these bytes
    exactly — which is why the byte-identity nodes below also plant a line this helper did
    NOT write (`_denial_line_raw`).
    """
    row = {"at": _denial_at(now, days_ago), "guard": guard, "where": "dispatch",
           "session": session, "session_class": "chat", "tool": "Bash",
           "label": "rm -rf ./build", "reason": "destructive", "excerpt": "",
           "commit": "0" * 40}
    return (json.dumps(row, sort_keys=True) + "\n").encode("utf-8")


def _denial_line_raw(days_ago: float, now: float, body: str) -> bytes:
    """A denial line whose bytes are NOT what `json.dumps` would emit for its own JSON.

    The re-serialisation trap made checkable: the keys are unsorted, the separators are the
    ragged ones a hand-written or older writer's line can carry, and `body` holds a double
    space. Parse it, re-dump it with the writer's `sort_keys=True`, and the bytes move — so a
    rung that folded via `json.dumps(json.loads(line))` fails the byte comparison in
    `test_an_applied_denials_fold_keeps_the_live_lines_verbatim_and_touches_no_sibling`
    instead of passing it.
    """
    return f'{{"guard": "bash_delete", "at": "{_denial_at(now, days_ago)}", "note": "{body}"}}\n'.encode("utf-8")


def _denial_line_with(**fields) -> bytes:
    """A denial line with `at` (or anything else) set verbatim — the undated cases."""
    row = {"guard": "bash_delete", "where": "dispatch", "session": "chat-x",
           "session_class": "chat", "tool": "Bash", "label": "x", "reason": "y"}
    row.update(fields)
    return (json.dumps(row, sort_keys=True) + "\n").encode("utf-8")


def _plant_denial_journal(rs, *lines: bytes) -> Path:
    """Write `lines` as the redirected denial journal and return its path."""
    journal = Path(rs.SAFETY_DENIALS_JOURNAL)
    journal.parent.mkdir(parents=True, exist_ok=True)
    journal.write_bytes(b"".join(lines))
    return journal


def _denials_archive_name(month: str) -> str:
    return f"{_RS_DENIALS_PREFIX}{month}.jsonl.gz"


def _denials_archive_bytes(dir: Path) -> int:
    """Total bytes of the month gzips in `dir` — the directory's own answer."""
    return sum(p.stat().st_size for p in sorted(dir.iterdir())
               if p.is_file() and re.fullmatch(r"denials-archive-\d{6}\.jsonl\.gz", p.name))


def test_denial_rows_past_the_window_fold_into_their_utc_month_and_younger_keep_their_bytes(rs):
    """Clause 1: a row older than SAFETY_DENIALS_ARCHIVE_AGE_DAYS leaves the live journal
    for `denials-archive-<that row's own UTC month>.jsonl.gz` beside it, and a row inside the
    window keeps its exact bytes.

    The two archived stamps fall in DIFFERENT UTC months on purpose: the bucket is the row's
    month, not the month the sweep ran, so one file would pass a rung that filed every aged
    row under `now`. The in-window row is compared against the exact line that went in —
    the only comparison that says the fold re-emits the writer's bytes.

    `kept_newest` is asserted here as well as in its own node: the newest row is the in-window
    one in this fixture, so the flag has to read 1 for the right reason and not by accident.
    """
    now = time.time()
    old_oct = _denial_line(now, 90.0, session="sess-oct")
    old_aug = _denial_line(now, 45.0, session="sess-aug")
    young = _denial_line(now, 2.0, session="sess-now")
    journal = _plant_denial_journal(rs, old_oct, old_aug, young)

    out = rs.sweep_safety_denials(True, now, journal=journal)

    assert out["moved"] == 2 and out["archived"] == 2, out
    assert out["refused"] is None, out
    assert out["undated"] == 0 and out["kept_newest"] == 1, out
    assert journal.read_bytes() == young, (
        "the in-window row did not survive the fold byte for byte — the store must re-emit "
        f"the writer's line, not a re-serialisation of it: {journal.read_bytes()!r}")

    months = sorted({_utc_month(now, 90.0), _utc_month(now, 45.0)})
    assert months[0] != months[1], "the fixture's two archived rows share a month"
    for month, line in zip(months, (old_oct, old_aug)):
        target = journal.parent / _denials_archive_name(month)
        assert target.is_file(), (
            f"no archive for {month}: {sorted(os.listdir(journal.parent))}")
        assert gzip.decompress(target.read_bytes()) == line, (
            f"{line[:40]!r} is not the byte line stored in {target.name}")
    assert _denials_archive_name(_utc_month(now, 2.0)) not in os.listdir(journal.parent), (
        "the fold created an archive bucket for the in-window row's month")


def test_an_undated_denial_row_stays_in_the_live_file_and_is_counted_as_undated(rs):
    """Clause 1's second half: a row whose `at` is missing or unparseable is NEVER folded —
    it stays in the live file byte for byte and gets its own named bucket on the report line.

    Three shapes of "undated" are planted together, because the store must not treat them
    differently: no `at` key at all, an `at` that is not an ISO stamp, and a line that is not
    JSON. The bucket is the point, and #1975 is the precedent named in the store's own
    docstring: the ledger's first round produced `promotions-archive-None.jsonl.gz`, a row
    filed under the literal string `None` because the month key came off a stamp the row did
    not have. So the directory is listed for anything that is not
    `denials-archive-<six digits>.jsonl.gz`, not merely checked for a `None` bucket.
    """
    now = time.time()
    aged = _denial_line(now, 60.0)
    young = _denial_line(now, 1.0)
    missing = _denial_line_with()
    unparseable = _denial_line_with(at="yesterday")
    not_json = b'{"guard": "bash_delete", "at": 2026-09-01\n'
    journal = _plant_denial_journal(rs, aged, missing, unparseable, not_json, young)

    out = rs.sweep_safety_denials(True, now, journal=journal)

    assert out["moved"] == 1, out
    assert out["undated"] == 3, (
        f"three undated shapes were planted and the store counted {out['undated']}: {out}")
    live = journal.read_bytes()
    for line, why in ((missing, "no `at` key"), (unparseable, "unparseable `at`"),
                      (not_json, "not JSON"), (young, "in-window")):
        assert line in live, f"the fold removed a row it must keep ({why}): {live!r}"

    line_txt = rs._safety_denials_line(out)
    assert "3 undated row(s) kept" in line_txt, line_txt
    assert "1 archived" in line_txt, line_txt
    # #4189 put one more legitimate writer's file in this directory: the store's dated shape
    # record, which the acceptance names as `~/lloyd-data/safety/denials-shape.jsonl` — the same
    # directory as the journal — and which this node's own `--apply` just wrote. The rule stays a
    # rule about MIS-FILED ROWS: the two allowed names are the fold's own sidecar and the rename
    # temp it replaces, both listed by name rather than by a wildcard, so a row filed under some
    # third name is still caught. `promotions-archive-None.jsonl.gz` would not match either.
    allowed = {journal.name, rs.SAFETY_DENIALS_SHAPE_NAME,
               f".{rs.SAFETY_DENIALS_SHAPE_NAME}.archiving"}
    stray = [n for n in os.listdir(journal.parent)
             if n not in allowed
             and not re.fullmatch(r"denials-archive-\d{6}\.jsonl\.gz", n)]
    assert not stray, (
        f"an undated row was filed somewhere other than the live file — #1975's "
        f"promotions-archive-None.jsonl.gz shape: {stray}")
    assert not (journal.parent / f".{rs.SAFETY_DENIALS_SHAPE_NAME}.archiving").exists(), (
        "the shape record's rename temp survived the fold")


def test_an_applied_denials_fold_keeps_the_live_lines_verbatim_and_touches_no_sibling(rs):
    """Clause 2: after `--apply` the live file is the kept lines copied verbatim and never
    unlinked, and nothing else in `safety/` is written or moved.

    The planted raw line is what makes "verbatim" mean something: `_denial_line_raw`'s bytes
    are valid JSON that `json.dumps(..., sort_keys=True)` would re-emit DIFFERENTLY (keys
    reordered, separators normalised), so a fold that round-tripped rows through `json` fails
    this comparison while still leaving a parseable journal behind.

    The two siblings are the real neighbours of this store, not invented ones:
    `app/paths.py:172-179` puts `denials.jsonl`, `tree-strays.jsonl` and
    `tree-stray-acks.json` in the one `safety/` directory, and #2110 makes the strays file a
    journal another subsystem reads. `.denials.jsonl.archiving` is the rename temp file
    `_rewrite_live_ledger` writes in that same directory: it is gone by the time the fold
    reports, and a leftover would be a second writer's half-file sitting where a reader globs.
    """
    now = time.time()
    aged_a = _denial_line(now, 70.0, guard="write_protected_path")
    aged_b = _denial_line(now, 40.0, guard="bash_delete")
    kept_raw = _denial_line_raw(6.0, now, "unsorted  and  spaced")
    kept_b = _denial_line(now, 3.0)
    journal = _plant_denial_journal(rs, aged_a, aged_b, kept_raw, kept_b)
    sibling = journal.parent / "tree-strays.jsonl"
    sibling.write_bytes(b'{"at":"2026-10-01T00:00:00+00:00","kind":"added"}\n')
    acks = journal.parent / "tree-stray-acks.json"
    acks.write_bytes(b'{"seen": []}\n')
    before = _dir_bytes(journal.parent)

    out = rs.sweep_safety_denials(True, now, journal=journal)

    assert out["moved"] == 2, out
    assert journal.is_file(), (
        "the fold removed the live journal; `scorecard._denials` opens this path on every "
        "run and an absent file is a different report from a shorter one")
    assert journal.read_bytes() == kept_raw + kept_b, (
        "the kept bytes are not the bytes that went in — the fold re-serialised rather than "
        f"copied: {journal.read_bytes()!r}")
    assert sibling.read_bytes() == before["tree-strays.jsonl"], (
        "the fold touched a sibling journal in safety/ — clause 2 allows only denials.jsonl "
        "and its own month archives")
    assert acks.read_bytes() == before["tree-stray-acks.json"], (
        "the fold touched a sibling file in safety/")
    assert not (journal.parent / ".denials.jsonl.archiving").exists(), (
        "the rename temp file was left beside the journal")


def test_a_journal_whose_every_row_is_aged_still_exists_after_the_fold_keeping_its_newest(rs):
    """Clause 2 and clause 3 meet here: a journal with nothing inside the window still exists
    afterwards, holding its newest row.

    Every row is past 30 days, so the age rule alone would empty the file — and a window that
    excludes the newest row excludes the WHOLE file, which is why the store keeps that one row
    however old it is (store 19/#2924's rule, for the same reason: an emptied live store reads
    as "this machine has never refused anything", and the fold's claim is only that rows older
    than the window leave). The kept row is also the one a person debugging "when did a guard
    last say no" opens the live file for.
    """
    now = time.time()
    oldest = _denial_line(now, 200.0)
    middle = _denial_line(now, 120.0)
    newest = _denial_line(now, 60.0)
    journal = _plant_denial_journal(rs, oldest, middle, newest)

    out = rs.sweep_safety_denials(True, now, journal=journal)

    assert out["moved"] == 2 and out["kept_newest"] == 1, out
    assert journal.is_file(), (
        "a fold that aged every row deleted the store instead of emptying it")
    assert journal.read_bytes() == newest, (
        f"the newest row was archived or the kept bytes changed: {journal.read_bytes()!r}")
    assert gzip.decompress(
        (journal.parent / _denials_archive_name(_utc_month(now, 200.0))).read_bytes()
    ) == oldest


def test_every_denial_row_the_fold_removes_comes_back_byte_for_byte_from_its_month_gzip(rs):
    """Clause 3: read every archived row back through the shell an operator would use —
    `gzip -dc <month>.jsonl.gz | grep -Fxq '<line>'` — and the newest row is in none of them.

    This is the process boundary the store promises across: the recovery path is not the
    Python that wrote the bytes but the coreutils a human reaches for at a terminal, so the
    node shells out rather than decompressing in-process (which would also pass on a gzip the
    stock tool cannot read). `-F -x` is fixed-string whole-line, the only comparison that says
    the line is there AS A LINE and not merely somewhere in the stream. The pattern is passed
    in argv, never interpolated into the script, because a denial row's text is JSON with
    quotes in it.

    `grep -x` on a line ending in `\\n` matches the stored bytes exactly: the writer's
    terminator is part of the archived line, which is the same reason the fold copies lines
    rather than records.
    """
    now = time.time()
    aged = [(95.0, _denial_line(now, 95.0)), (80.0, _denial_line(now, 80.0)),
            (47.0, _denial_line(now, 47.0)), (41.0, _denial_line(now, 41.0))]
    young = _denial_line(now, 4.0)
    journal = _plant_denial_journal(rs, *(line for _, line in aged), young)

    out = rs.sweep_safety_denials(True, now, journal=journal)

    assert out["moved"] == len(aged), out
    archives = sorted(journal.parent.glob(f"{_RS_DENIALS_PREFIX}*.jsonl.gz"))
    assert archives, "the fold reported rows archived and wrote no gzip"
    for days_ago, line in aged:
        target = journal.parent / _denials_archive_name(_utc_month(now, days_ago))
        assert target.is_file(), f"no {target.name} for a row {days_ago}d old"
        proc = subprocess.run(
            ["bash", "-c", 'gzip -dc "$1" | grep -Fqx -- "$2"',
             "denials-recovery-check", str(target), line.decode("utf-8")],
            capture_output=True)
        assert proc.returncode == 0, (
            f"{line[:48]!r} is not recoverable line-for-line from {target.name} via "
            f"gzip -dc | grep -Fxq (exit {proc.returncode}): {proc.stderr.decode()[:200]}")

    recovered = b"".join(gzip.decompress(p.read_bytes()) for p in archives)
    assert young not in recovered.splitlines(keepends=True), (
        "the newest row was archived as well as kept — the fold duplicated live data")


def test_the_safety_denials_line_reports_the_fold_and_names_every_archive_byte(rs, capsys,
                                                                              monkeypatch):
    """Clause 4: one line for the store, in the provenance store's shape, on a real `main()`
    run — `no journal yet` while the file is absent, `N would archive` in a dry run, `N
    archived (X -> Y bytes live, Z B out)` on the apply — and the month-archive byte total on
    every one of them, including a gzip this run did not write.

    Run through `main()` rather than the rung because the clause is about the line the worker
    pastes into task 79's report and the line an operator approves `--apply` from. The
    pre-existing 199912 archive is planted before the first run: clause 5's counted half is
    that the fold does not move unbounded growth one file over, and a total that only ever
    covered this run's output would hide the files that prove it. The number on the line is
    then compared against the directory's own total, so the assertion is about the line and
    not about the store's arithmetic agreeing with itself.

    Dry-run byte-identity is taken over the whole `safety/` directory with the archive
    planted, so "changed nothing" cannot be vacuously true of an empty one.
    """
    now = time.time()
    monkeypatch.setattr("sys.argv", ["retention-sweep.py"])
    assert rs.main() == 0
    absent = _store_line(capsys.readouterr().out, "safety denials")
    assert "no journal yet" in absent, absent
    assert "no month archive yet" in absent, absent

    aged = _denial_line(now, 60.0)
    young = _denial_line(now, 2.0)
    journal = _plant_denial_journal(rs, aged, young)
    preexisting = journal.parent / _denials_archive_name("199912")
    preexisting.write_bytes(gzip.compress(b"an archive from somewhere else\n"))
    before = _dir_bytes(journal.parent)

    monkeypatch.setattr("sys.argv", ["retention-sweep.py"])
    assert rs.main() == 0
    dry = _store_line(capsys.readouterr().out, "safety denials")
    assert f">{rs.SAFETY_DENIALS_ARCHIVE_AGE_DAYS}d" in dry, dry
    assert ": 1 would archive (" in dry, (
        "the dry run must name the count in the field that holds it, not beside one that "
        f"could be a byte figure: {dry!r}")
    assert _dir_bytes(journal.parent) == before, (
        "the dry run wrote to the store — journal and archives must be byte-identical")

    monkeypatch.setattr("sys.argv", ["retention-sweep.py", "--apply"])
    assert rs.main() == 0
    applied = _store_line(capsys.readouterr().out, "safety denials")
    assert ": 1 archived (" in applied, applied
    assert (f"{len(aged) + len(young)} -> {len(young)} bytes live," in applied), applied
    assert f"{len(aged)} B out)" in applied, applied
    named = re.search(r"\[(\d+) month archive\(s\), (\d+) B archived\]", applied)
    assert named, f"the line never names the archive bytes: {applied!r}"
    assert int(named.group(1)) == 2, applied
    assert int(named.group(2)) == _denials_archive_bytes(journal.parent), (
        f"the line's archive total ({named.group(2)}) is not the directory's "
        f"({_denials_archive_bytes(journal.parent)}), so it excludes the gzip this run did "
        f"not write: {applied!r}")


def test_the_safety_denials_store_states_a_live_bound_under_the_witness_cap(rs):
    """Clause 3 of #3789: the store's comment states the expected live bytes at the measured
    rate and SHOWS they stay under `WITNESS_MAX_BYTES` — the alternative the item names is a
    smaller window, so the number and the cap have to be comparable on the page.

    Nothing here re-runs the measurement over the live store: a unit test must not read
    `~/lloyd-data` (that is the owed-after-landing measurement, and it belongs to a later
    run). What this node can and does check is that the figures the comment commits to are
    arithmetically consistent — the quoted worst rolling 30-day volume divided by the cap
    re-derived from `scripts/automod/backlog.py` reproduces the percentage and the headroom
    the comment prints — and that the window the arithmetic is quoted for IS the constant the
    store folds on. A comment that says "30 days fits under the cap" whose 30 is not the
    constant, or whose percentage does not divide out, is a comment that went false.
    """
    cap_src = (_SCRIPT.parents[2] / "scripts" / "automod" / "backlog.py").read_text(
        encoding="utf-8")
    cap_m = re.search(r"^WITNESS_MAX_BYTES\s*=\s*([0-9_]+)", cap_src, re.M)
    assert cap_m, "scripts/automod/backlog.py no longer defines WITNESS_MAX_BYTES in one line"
    witness_cap = int(cap_m.group(1).replace("_", ""))

    assert rs.SAFETY_DENIALS_ARCHIVE_AGE_DAYS == 30, (
        "the store's window moved off the 30 days the item's clause 3 arithmetic settles on; "
        "a smaller window is allowed only with its own measured bound beside it")

    text = _SCRIPT.read_text(encoding="utf-8")
    start = text.index("Store 26: ~/lloyd-data/safety/denials.jsonl")
    # `#` becomes a space first: this is a comment block, so every source line opens
    # with one and a bare flatten leaves the hash INSIDE the sentence being matched.
    block = " ".join(text[start:text.index("def _safety_denial_seconds")]
                     .replace("#", " ").split())
    assert "1_048_576" in block, (
        "the store's comment no longer names the cap in the spelling the source uses, so a "
        "reader cannot compare the two numbers it claims to compare")
    assert "per-day byte tally" in block, (
        "the comment lost the method its bound was computed by — dividing file size by days "
        "since the first row averages the ramp away, which is the error clause 3 rules out")
    m = re.search(r"worst rolling 30-day volume in this journal is ([0-9,]+) B", block)
    assert m, f"the comment states no rolling 30-day bound: {block[:400]}"
    bound = int(m.group(1).replace(",", ""))
    assert bound < witness_cap, (
        f"a 30-day window holds {bound} B live, above the {witness_cap}-byte witness cap: "
        "the store must take a smaller window, not a confident comment")
    assert f"{100.0 * bound / witness_cap:.1f} %" in block, (
        f"the comment's percentage does not divide out of {bound} / {witness_cap}: the "
        "figure is prose, not arithmetic")
    assert f"~{witness_cap / bound:.2f}x" in block, (
        f"the comment's headroom does not match {witness_cap} / {bound} = "
        f"{witness_cap / bound:.2f}")



# ─────────── #3921: store 26's SECOND bound — live bytes, not only age ───────────
#
# `SAFETY_DENIALS_ARCHIVE_AGE_DAYS` bounds the journal by the RATE the guards refuse at: after
# a fold the live file IS the rolling-30-day volume, and a rate is not a property of the file
# it bounds. Measured 2026-11-08, the worst rolling 30 days came to 644,204 B (61.4 % of the
# witness cap) while the 7-day mean of the SAME file extrapolated to a 1,263,180 B plateau
# over it. So the fold stops at a byte ceiling as well as at an age. The nodes below pin the
# ceiling and its relation to the cap, the order it folds in, the two rows it may never fold,
# its silence when the age cut was enough, the line that says which bound fired, and the two
# documents that state the bound to the worker running the sweep.


def test_the_live_byte_bound_is_three_quarters_of_the_witness_cap(rs):
    """#3921 clause 1: the ceiling exists, and its relation to the cap is pinned, not prose.

    `WITNESS_MAX_BYTES` is PARSED out of `scripts/automod/backlog.py` rather than imported:
    this script is stdlib-only and runs from cron with no venv, which is exactly why
    `SAFETY_DENIALS_LIVE_MAX_BYTES` is a literal — and a literal whose relation to another
    module's constant lives only in a comment is a literal that drifts. Parsing is the seam
    that keeps the two honest without adding an import.

    Three quarters, not the cap. The cap is the size at which `_witness_within_size_bound`
    starts DEMANDING an extract (#2267 / #2382), so a backstop set AT it fires only once the
    degradation it exists to prevent has already happened.
    """
    assert rs.SAFETY_DENIALS_LIVE_MAX_BYTES == 786_432
    src = (_SCRIPT.parent.parent / "automod" / "backlog.py").read_text(encoding="utf-8")
    hits = re.findall(r"^WITNESS_MAX_BYTES\s*=\s*([0-9_]+)", src, re.M)
    assert len(hits) == 1, f"expected one WITNESS_MAX_BYTES line, found {hits}"
    cap = int(hits[0].replace("_", ""))
    assert cap == 1_048_576, f"the witness cap itself moved: {cap}"
    assert rs.SAFETY_DENIALS_LIVE_MAX_BYTES * 4 == 3 * cap, (
        f"{rs.SAFETY_DENIALS_LIVE_MAX_BYTES} is not exactly three quarters of the "
        f"{cap}-byte witness cap — the backstop has drifted off its stated relation")


def test_the_byte_bound_folds_a_journal_that_is_entirely_inside_the_age_window(rs,
                                                                              monkeypatch):
    """#3921 clause 2: every row inside 30 days, bytes over the bound — fold oldest `at` first.

    The case an age cut cannot see at all. Five planted rows, all days old: the window keeps
    100 % of them, and a store bounded only by age reports a clean sweep while the file walks
    past the cap. The ceiling is set to the byte figure that the TWO OLDEST rows, and nothing
    less, bring the journal down to — which pins the ORDER (oldest `at` first) as well as the
    stopping point (at or below, never further under than it has to).

    And the three ways a fold can quietly break the promise every archive here makes: unlink
    the journal, re-serialise a kept line (`json.dumps` rewrites key order and spacing, so a
    "kept" row's bytes would no longer match the gzip it recovers from), or file a folded row
    under the month the sweep ran instead of the month its own `at` names.
    """
    now = time.time()
    ages = (20.0, 15.0, 10.0, 5.0, 2.0)
    lines = [_denial_line(now, d, session=f"chat-{k}") for k, d in enumerate(ages)]
    journal = _plant_denial_journal(rs, *lines)
    bound = sum(len(ln) for ln in lines[2:])         # the two oldest are exactly enough
    monkeypatch.setattr(rs, "SAFETY_DENIALS_LIVE_MAX_BYTES", bound)

    out = rs.sweep_safety_denials(True, now)
    assert out["moved"] == 2 and out["backstop"] == 2, (
        f"the fold moved {out['moved']} row(s), {out['backstop']} of them on the byte bound: "
        "the age cut should have aged nothing in this fixture and the bytes should have cost "
        "exactly the two oldest rows")
    assert out["kept_bytes"] == bound, (
        f"the fold left {out['kept_bytes']} B against a ceiling of {bound} B — it stops at or "
        "below the bound, never above it and never further under than it has to")
    assert out["over_bound"] is False and out["refused"] is None
    assert out["bytes"] == out["backstop_bytes"] == len(lines[0]) + len(lines[1]), (
        "`out[\"bytes\"]` is what left the file and this fold is the only thing that moved "
        "rows, so the two must be one sum over the same rows — and both are FILE bytes, "
        "newline included, the same sum `out[\"after\"]` and `wc -c` are")

    assert journal.exists(), "the byte bound folded rows; it does not remove the journal"
    assert journal.read_bytes() == b"".join(lines[2:]), (
        "the kept rows must be the ORIGINAL BYTES in file order — a re-serialised keep is a "
        "row whose bytes no longer match the archive it came from")
    for k in (0, 1):
        arc = journal.parent / _denials_archive_name(_utc_month(now, ages[k]))
        assert arc.exists(), f"the {ages[k]}-day row never reached its month archive"
        with gzip.open(arc, "rb") as fh:
            assert lines[k] in fh.read(), (
                f"the {ages[k]}-day row is not recoverable byte-for-byte out of {arc.name}")


def test_the_byte_bound_never_folds_the_newest_or_undated_row(rs, monkeypatch):
    """#3921 clause 3: the two classes the ceiling may not touch, and a bound it cannot reach.

    The ceiling is a target for a fold, not an invariant on a file. The newest stamped row
    (#3789 clause 3: the store's freshest witness — and note it is always INSIDE the window,
    so it is in the byte pool precisely because it is protected, which is why the fold skips
    it by index and not by age) and every undated row (store 14's rule: an `at` that does not
    parse has no proven month, and a `None`-named archive is the orphan #1649 exists to clean)
    are outside it by prior ruling.

    So the second run sets the ceiling to what those rows can NEVER leave behind. One answer is
    right: fold everything foldable, keep the journal present with its kept rows readable and
    byte-identical, report `over_bound`, and return normally. Unlinking the journal or dropping
    rows to hit the number is the failure mode every store in this sweep was written against.
    """
    now = time.time()
    und = [_denial_line_with(at="not a timestamp", note="u1"), _denial_line_with(note="u2")]
    aged = _denial_line(now, 60.0, session="chat-aged")
    mid = _denial_line(now, 20.0, session="chat-mid")       # comfortably inside the window
    young = _denial_line(now, 3.0, session="chat-young")
    newest = _denial_line(now, 1.0, session="chat-new")
    _plant_denial_journal(rs, *und, aged, mid, young, newest)
    monkeypatch.setattr(rs, "SAFETY_DENIALS_LIVE_MAX_BYTES", 1)   # unreachable on purpose

    out = rs.sweep_safety_denials(True, now)
    assert out["moved"] == 3 and out["backstop"] == 2, (
        f"moved={out['moved']} backstop={out['backstop']}: the 60-day row is the age cut's, "
        "the 30-day and 3-day rows are the ceiling's, and the newest and undated rows are "
        "nobody's to fold")
    assert out["kept_newest"] == 1 and out["undated"] == 2
    residue = sum(len(ln) for ln in (*und, newest))
    assert out["kept_bytes"] == residue and out["over_bound"] is True, (
        f"kept {out['kept_bytes']} B of un-foldable residue against a ceiling of 1 B; the "
        "store has to SAY it could not reach the bound, not fail or reach for the journal")
    assert out["refused"] is None, "an unreachable bound is not a refused fold"

    journal = Path(rs.SAFETY_DENIALS_JOURNAL)
    assert journal.exists(), "the fold could not reach the bound and removed the journal"
    live = journal.read_bytes()
    assert live == b"".join([*und, newest]), (
        "the residue must survive verbatim: it is the whole reason the bound is unreachable")
    for ln in live.splitlines():
        json.loads(ln)                                     # every kept line still readable
    for days_ago, row in ((60.0, aged), (20.0, mid), (3.0, young)):
        arc = journal.parent / _denials_archive_name(_utc_month(now, days_ago))
        with gzip.open(arc, "rb") as fh:
            assert row in fh.read(), (
                f"the {days_ago}-day row is not recoverable byte-for-byte out of "
                f"{arc.name}, so a fold that cannot reach its bound also lost the rows it "
                "could reach")

    # …and the same residue with a ceiling it CAN satisfy reports the bound as reached, so
    # `over_bound` is a measurement of the residue against the bound and not a label for
    # "there were undated rows".
    _plant_denial_journal(rs, *und, aged, mid, young, newest)
    monkeypatch.setattr(rs, "SAFETY_DENIALS_LIVE_MAX_BYTES", residue)
    out2 = rs.sweep_safety_denials(True, now)
    assert out2["over_bound"] is False and out2["moved"] == 3
    assert Path(rs.SAFETY_DENIALS_JOURNAL).read_bytes() == live, (
        "a reachable ceiling and an unreachable one must leave the SAME residue: only the "
        "wording differs, and a fold that kept more rows because the number moved is not "
        "bounded by the number")


def test_the_byte_bound_is_a_no_op_when_the_age_cut_was_enough(rs, monkeypatch):
    """#3921 clause 4: under the ceiling, the fold is byte-for-byte what it was before #3921.

    The fixture the age-only nodes use — one row past 30 days, rows inside it. The default
    ceiling (786,432 B, two orders of magnitude above these bytes) must archive nothing extra
    and write no second month gzip: the backstop is ADDITIVE, so a run whose age cut sufficed
    is indistinguishable from a pre-#3921 run, which is what lets the seven existing store-26
    nodes pass unchanged.

    The second half is why no node here has to build a 786,432-byte journal: the limit is a
    module constant read at call time, so `monkeypatch.setattr(rs, ...)` reaches the very value
    `sweep_safety_denials` reads and the SAME fixture folds the moment it is lowered.
    """
    now = time.time()
    aged = _denial_line(now, 90.0, session="chat-oct")
    mid = _denial_line(now, 10.0, session="chat-mid")
    newest = _denial_line(now, 2.0, session="chat-new")
    journal = _plant_denial_journal(rs, aged, mid, newest)

    out = rs.sweep_safety_denials(True, now)
    assert out["backstop"] == 0 and out["backstop_bytes"] == 0 and out["over_bound"] is False, (
        f"the ceiling fired on a journal of {out['before']} bytes against its "
        f"{rs.SAFETY_DENIALS_LIVE_MAX_BYTES}-byte bound: {out}")
    assert out["moved"] == 1, "the age cut should have aged exactly the 90-day row"
    assert journal.read_bytes() == mid + newest
    gz = sorted(p.name for p in journal.parent.glob("denials-*.jsonl.gz"))
    assert gz == [_denials_archive_name(_utc_month(now, 90.0))], (
        f"the backstop wrote an archive into a run it should not have fired in: {gz}")

    _plant_denial_journal(rs, aged, mid, newest)
    monkeypatch.setattr(rs, "SAFETY_DENIALS_LIVE_MAX_BYTES", len(newest))
    out2 = rs.sweep_safety_denials(True, now)
    assert out2["backstop"] == 1 and out2["over_bound"] is False, (
        f"the same fixture under a lowered ceiling reported {out2['backstop']} ceiling "
        "fold(s): the limit is not being read from the module at call time")
    # …and the row it wrote is `mid`, read back out of the gzip — the fold ORDER as bytes. With
    # the comparison reversed `newest` is the biggest single-row saving a greedy fold reaches
    # for first, and it is also the row #3789 clause 3 protects, so an inverted fold destroys
    # the store's freshest witness while still reporting a bound it reached.
    with gzip.open(journal.parent / _denials_archive_name(_utc_month(now, 10.0)), "rb") as fh:
        archived = fh.read()
    assert mid in archived, (
        "the ceiling folded `newest` instead of `mid`: it is folding NEWEST-first, taking the "
        "row a reader is asking about and the row no fold may take")
    assert newest not in archived, "the newest stamped row reached an archive"
    assert journal.read_bytes() == newest


def test_the_store_line_says_which_bound_fired(rs, monkeypatch, capsys):
    """#3921 clause 5 (the code half): the line names the bound, because the fixes differ.

    An age cut that is too wide and a refusal rate that needs chasing are different jobs — the
    rate roughly tripled in the week this item was filed (7,180 B on 2026-11-01 to 65,176 B on
    2026-11-07) — so a line that cannot tell the two bounds apart sends the next reader after
    the wrong one. When the age cut was enough the line keeps the wording #3789's nodes pin,
    with no backstop phrase in it; when the ceiling fired it says how many of the moved rows
    are its and what bound they were moved for; when the residue is itself over the ceiling it
    says the bound was NOT reached, because a line that reads as a finished fold over a file
    that is still unbounded is worse than no line at all.
    """
    now = time.time()
    aged = _denial_line(now, 60.0, session="chat-aged")
    mid = _denial_line(now, 10.0, session="chat-mid")
    newest = _denial_line(now, 2.0, session="chat-new")

    monkeypatch.setattr("sys.argv", ["retention-sweep.py", "--apply"])
    _plant_denial_journal(rs, aged, mid, newest)
    assert rs.main() == 0
    line = _store_line(capsys.readouterr().out, "safety denials")
    assert ": 1 archived (" in line, line
    assert "byte backstop" not in line, (
        f"the line blames the ceiling for a fold the age cut did on its own: {line!r}")

    _plant_denial_journal(rs, aged, mid, newest)
    monkeypatch.setattr(rs, "SAFETY_DENIALS_LIVE_MAX_BYTES", len(newest))
    assert rs.main() == 0
    fired = _store_line(capsys.readouterr().out, "safety denials")
    assert f"1 of the 2 by the {rs.SAFETY_DENIALS_LIVE_MAX_BYTES} B byte backstop" in fired, (
        f"the line does not say which bound moved how many rows: {fired!r}")
    assert "STILL ABOVE IT" not in fired, fired

    _plant_denial_journal(rs, _denial_line_with(note="u1"), aged, mid, newest)
    monkeypatch.setattr(rs, "SAFETY_DENIALS_LIVE_MAX_BYTES", 1)
    assert rs.main() == 0
    unreachable = _store_line(capsys.readouterr().out, "safety denials")
    assert "STILL ABOVE IT" in unreachable and "byte backstop" in unreachable, unreachable
    assert Path(rs.SAFETY_DENIALS_JOURNAL).exists(), (
        f"the line reports an unreachable bound; the store's answer must not be the journal: "
        f"{unreachable!r}")


def test_the_skill_row_and_the_vehicle_description_state_store_26_as_age_or_bytes():
    """#3921 clause 5 (the document half): the bound the worker READS is the real one.

    The worker running `--apply` approves the deletion from these two texts, not from the
    source: SKILL.md's table is the store list it is told to reproduce and
    `autonomy/79-retention-sweep.md` is the task description in front of it. Both said, in
    2026-11-08's reading, that 30 days "needs no smaller window" at "~1.95x headroom" off a
    538,773 B figure — arithmetic written in `59ce4d49` and never re-measured, and false at
    the 7-day rate the same file shows. A bound the code enforces twice and the docs describe
    as age-only is a bound the operator is not approving.

    Asserted with DIGITS, not thousands-separated prose: `_assert_description_names_the_reported_stores`
    compares a store line's digits against the item's, and a comma is enough to make an equals
    sign read as a minus.
    """
    vault = Path.home() / "obsidian"
    skill = vault / "skills" / "retention-sweep" / "SKILL.md"
    task = vault / "autonomy" / "79-retention-sweep.md"
    if not skill.exists() or not task.exists():
        pytest.skip("the vault is not mounted, so the two documents cannot be checked")
    row = next((ln for ln in skill.read_text(encoding="utf-8").splitlines()
                if "safety denials" in ln and "denials.jsonl" in ln), "")
    # The WHOLE of item 26, not its first line: the bound is now several sentences, and an
    # extractor that reads one line asserts against a summary of the claim rather than the
    # claim — a document that names the constant lower down and keeps the stale arithmetic
    # on line one would pass that. The item ends where the enumeration stops being one.
    _task_text = task.read_text(encoding="utf-8")
    _i = _task_text.find("26 safety denials journal")
    assert _i >= 0, "store 26 vanished from the vehicle's description"
    _rest = _task_text[_i:]
    _j = _rest.find("Report one line per store")
    item = " ".join((_rest if _j < 0 else _rest[:_j]).split())
    assert row and item, "store 26's line vanished from one of the two documents"

    bound = "786432"
    for label, text in (("SKILL.md", row), ("task 79", item)):
        assert bound in text.replace(",", ""), (
            f"{label} does not name the {bound}-byte bound the sweep now folds at: {text!r}")
        assert "30" in text and "86400" not in text, f"{label} lost its age arm: {text!r}"
        assert re.search(r"(?i)\bor\b", text), (
            f"{label} states one bound where the store now has two: {text!r}")
        assert "538,773" not in text and "538773" not in text, (
            f"{label} still quotes the stale 538,773 B volume: {text!r}")
        assert "needs no smaller window" not in text, (
            f"{label} still claims the age cut alone is sufficient: {text!r}")
    assert "byte backstop" in row or "byte backstop" in item, (
        "neither document names the second bound by the name the report line uses")


# ─────────────── #4189: store 26's dated shape record for the denial journal ───────────────
#
# The journal folds daily and is archive-only, so a figure quoted off it stops being
# reproducible inside a month. The only dated reading that existed was the run record at
# `autonomy-runs/79/run_79_*.md`, which this same sweep deletes at
# `RUN_RECORD_MAX_AGE_DAYS = 30`, and six items (#2988 #3245 #3429 #3442 #3484 #3975) each
# spent a full automod round pinning ONE such number. These nodes pin the replacement: one
# measured row per `--apply` fold, in `denials-shape.jsonl` beside the journal, pruned by the
# store that writes it.
#
# The store's NEVER-CREATED rule reaches the sidecar as hard as it reaches the journal, so an
# absent journal is a tested state in every node below, and the dry-run nodes use `_dir_bytes`
# (this file's whole-directory byte-for-byte witness) rather than a size check: adding a writer
# to a store whose first promise is "a dry run leaves every byte identical" is exactly the
# change a size check would miss.

_SHAPE_KEYS = {
    "at", "rows_before", "bytes_before", "rows_after", "bytes_after",
    "head_at", "tail_at", "archive_files", "archive_bytes", "backstop",
    "moved", "refused", "rows_with_full_command", "rows_full_command_at_cap",
    "rows_without_command_excerpt_at_cap", "full_cmd_chars", "excerpt_chars", "sha256",
}


def _shape_file(rs, journal: Path) -> Path:
    """The shape record belonging to `journal`, addressed the way a person would: its sibling."""
    return journal.parent / rs.SAFETY_DENIALS_SHAPE_NAME


def _shape_rows(rs, journal: Path) -> list[dict]:
    """Every row of the shape record as a dict, in file order — the record's own answer."""
    path = _shape_file(rs, journal)
    if not path.is_file():
        return []
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def _seed_shape_file(rs, journal: Path, rows: list[dict]) -> Path:
    """Write `rows` as the existing shape record — six months of history, in a fixture."""
    path = _shape_file(rs, journal)
    path.write_bytes(b"".join((json.dumps(r, sort_keys=True) + "\n").encode("utf-8")
                              for r in rows))
    return path


def test_an_applied_fold_writes_exactly_one_shape_row_a_dry_run_and_an_absent_journal_none(rs):
    """Clause 1: one row per `--apply` fold, none for a dry run, none with no journal — and the
    fold that moved ZERO rows still writes one.

    The zero-moved case is the point of the node, not an afterthought. On a quiet day the store
    archives nothing and the fold returns from its early `if not buckets or not apply` branch,
    so a record hooked at the END of the function — where a writer would naturally put it —
    would be missing on most days and present only after a purge. Six months of holes in a daily
    series is the failure this item exists to end, so the count is checked ACROSS two applies and
    the second one is required to move nothing.

    "`wc -l` went up by exactly one" is checked as a LINE count (`splitlines`) and not as
    `len(rows)`, so a second row smuggled into the same JSON object, or one row emitted twice
    inside a single write, cannot read as one row here.

    The absent-journal half is the store's own NEVER-CREATED rule extended to the sidecar: no
    journal means no measurement of it, and a record written beside a journal that does not exist
    is a claim about a store this machine does not have.
    """
    now = time.time()
    absent = Path(rs.SAFETY_DENIALS_JOURNAL)
    out = rs.sweep_safety_denials(True, now, journal=absent)
    assert out["present"] is False and out["shape_recorded"] is False, out
    assert not _shape_file(rs, absent).exists(), (
        "an apply with no journal created the shape record anyway — the store's rule is that "
        "the live journal is never created, and a record beside it would claim a measurement of "
        "a file that does not exist")
    assert not absent.parent.exists(), (
        "the absent-journal apply created the store's directory itself, which the store has "
        f"never done: {sorted(os.listdir(absent.parent.parent))}")

    aged = _denial_line(now, 60.0)
    young = _denial_line(now, 2.0)
    journal = _plant_denial_journal(rs, aged, young)

    before = _dir_bytes(journal.parent)
    dry = rs.sweep_safety_denials(False, now, journal=journal)
    assert dry["moved"] == 1 and dry["shape_recorded"] is False, dry
    assert _dir_bytes(journal.parent) == before, (
        "a dry run wrote the shape record — the fold's first promise is that a dry run leaves "
        "every byte identical, and the record is a byte")
    assert rs.SAFETY_DENIALS_SHAPE_PHRASE not in rs._safety_denials_line(dry), (
        "the dry run's line claimed a shape row it did not write")

    out = rs.sweep_safety_denials(True, now, journal=journal)
    assert out["moved"] == 1 and out["shape_recorded"] is True, out
    path = _shape_file(rs, journal)
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1, (
        f"the first apply wrote {path.read_text(encoding='utf-8')!r}")

    second = rs.sweep_safety_denials(True, now, journal=journal)
    assert second["moved"] == 0, f"the second apply was supposed to move nothing: {second}"
    assert second["shape_recorded"] is True, (
        "a fold that archived zero rows wrote no shape row — the early "
        "`if not buckets or not apply: return with_archives(out)` is the branch the record has "
        "to survive, because on a quiet day it is the only branch that runs")
    assert len(path.read_text(encoding="utf-8").splitlines()) == 2, (
        "the zero-moved apply did not leave `wc -l` exactly one greater")

    line_txt = rs._safety_denials_line(second)
    assert "0 archived" in line_txt, line_txt
    assert rs.SAFETY_DENIALS_SHAPE_PHRASE in line_txt, (
        f"the line that recorded a row did not say so: {line_txt}")
    # The parenthetical is conditional: a run that pruned nothing and found every stamp
    # parseable must not print `(0 pruned >180d, 0 ...)` for numbers that were never there.
    assert "(" not in line_txt.split(rs.SAFETY_DENIALS_SHAPE_PHRASE)[1].split("[")[0], line_txt


def test_the_shape_row_states_the_whole_schema_and_reads_both_caps_from_the_writer(rs,
                                                                                  monkeypatch):
    """Clause 2: the fixed schema, with both character caps read from the journal's WRITER.

    The caps are the part worth pinning hard. `rows_full_command_at_cap` only means "rows whose
    command was cut at the writer's limit", and a copy of the number in the sweep keeps printing
    a confident count the afternoon `app/harness/denial_journal.py` moves a cap — the count and
    the cap then disagree while wearing one number. So a phase below plants `(4, 3)` through the
    accessor and requires the COUNTS to move with it: a restated `1200`/`200` would hold its old
    counts against those rows and fail here, whatever the real caps happen to be today (1200 and
    200, which is what the writer's `FULL_CMD_CHARS` and `EXCERPT_CHARS` measure).

    And when the writer cannot be loaded at all, the two cap-count fields go NULL rather than 0:
    `0` is a measurement claiming nothing sits at the cap, the exact false reassurance a null
    exists to prevent. `rows_with_full_command` needs no cap and stays a real count either way.
    """
    from app.harness import denial_journal

    now = time.time()
    at_cmd_cap = "y" * denial_journal.FULL_CMD_CHARS
    under_cmd_cap = "y" * (denial_journal.FULL_CMD_CHARS - 1)
    at_excerpt_cap = "x" * denial_journal.EXCERPT_CHARS
    under_excerpt_cap = "x" * (denial_journal.EXCERPT_CHARS - 1)
    aged = _denial_line_with(at=_denial_at(now, 45.0), full_command=at_cmd_cap,
                             excerpt=under_excerpt_cap)
    kept_at_cmd_cap = _denial_line_with(at=_denial_at(now, 2.0), full_command=at_cmd_cap,
                                        excerpt=under_excerpt_cap)
    kept_under_cmd_cap = _denial_line_with(at=_denial_at(now, 1.5), full_command=under_cmd_cap,
                                           excerpt=under_excerpt_cap)
    kept_at_excerpt_cap = _denial_line_with(at=_denial_at(now, 1.0), excerpt=at_excerpt_cap)
    snapshot = aged + kept_at_cmd_cap + kept_under_cmd_cap + kept_at_excerpt_cap
    journal = _plant_denial_journal(rs, aged, kept_at_cmd_cap, kept_under_cmd_cap,
                                    kept_at_excerpt_cap)

    out = rs.sweep_safety_denials(True, now, journal=journal)
    rows = _shape_rows(rs, journal)
    assert len(rows) == 1, rows
    row = rows[0]
    assert set(row) == _SHAPE_KEYS, (
        f"the shape schema drifted: extra={sorted(set(row) - _SHAPE_KEYS)} "
        f"missing={sorted(_SHAPE_KEYS - set(row))}")
    assert row["at"] == _denial_at(now, 0.0), row["at"]
    assert row["rows_before"] == 4 and row["bytes_before"] == len(snapshot), row
    assert row["rows_after"] == 3, row
    assert row["archive_files"] == 1 == out["archive_files"], row
    assert row["archive_bytes"] == out["archive_bytes"] > 0, row
    assert row["backstop"] == 0 and row["moved"] == 1 and row["refused"] is None, row
    # Both ends are read off the SETTLED file, so the head is the row that survived: the 45-day
    # row is in the gzip by the time the record is written, and a record whose `head_at` still
    # named it would describe the snapshot rather than the store.
    assert row["head_at"] == _denial_at(now, 2.0), (
        "head_at is not the first live row's own `at` verbatim")
    assert row["tail_at"] == _denial_at(now, 1.0), (
        "tail_at is not the last live row's own `at` verbatim")
    # Of the 3 rows left live: 2 carry a whole command, exactly 1 of those AT the command cap,
    # and exactly 1 carries no command with an excerpt AT the excerpt cap. The aged row's own
    # capped command is in the gzip, not the live file — a count that included it would measure
    # the snapshot rather than the store.
    assert row["rows_with_full_command"] == 2, row
    assert row["rows_full_command_at_cap"] == 1, row
    assert row["rows_without_command_excerpt_at_cap"] == 1, row
    assert row["full_cmd_chars"] == denial_journal.FULL_CMD_CHARS, row
    assert row["excerpt_chars"] == denial_journal.EXCERPT_CHARS, row
    assert len(row["sha256"]) == 64 and row["sha256"] == row["sha256"].lower(), row

    # The same shape of fixture under planted caps, in a journal the fold leaves alone. None of
    # these counts can come from a remembered 1200/200: every row here is shorter than either.
    monkeypatch.setattr(rs, "_denial_journal_caps", lambda: (4, 3))
    small = _plant_denial_journal(
        rs,
        _denial_line_with(at=_denial_at(now, 3.0), full_command="yyyy", excerpt="zz"),
        _denial_line_with(at=_denial_at(now, 2.0), full_command="yyyyy", excerpt="zzz"),
        _denial_line_with(at=_denial_at(now, 1.0), excerpt="zzz"))
    rs.sweep_safety_denials(True, now, journal=small)
    planted = _shape_rows(rs, small)[-1]
    assert (planted["full_cmd_chars"], planted["excerpt_chars"]) == (4, 3), planted
    assert planted["rows_with_full_command"] == 2, planted
    assert planted["rows_full_command_at_cap"] == 1, (
        f"the command-cap count did not follow the accessor: {planted}")
    assert planted["rows_without_command_excerpt_at_cap"] == 1, (
        f"the excerpt-cap count did not follow the accessor: {planted}")

    monkeypatch.setattr(rs, "_denial_journal_caps", lambda: (None, None))
    rs.sweep_safety_denials(True, now, journal=small)
    blind = _shape_rows(rs, small)[-1]
    assert blind["full_cmd_chars"] is None and blind["excerpt_chars"] is None, blind
    assert blind["rows_full_command_at_cap"] is None, (
        "an unreadable cap reported 0 — a measurement claiming nothing is at the cap")
    assert blind["rows_with_full_command"] == 2, (
        "the cap-independent count went null with the caps; it needs neither")


def test_the_shape_row_s_after_fields_are_what_wc_and_sha256sum_answer_on_the_settled_journal(rs):
    """Clause 3: the row's after-rows, after-bytes and sha256 equal what the shell answers on the
    file as it settled — including when a refusal landed DURING the fold.

    Shelled out rather than recomputed in Python, for the reason #2484 gives for its own
    `gzip -dc` node: the six prior items each pinned a figure someone would later re-measure AT A
    TERMINAL, and a node that re-derives the numbers with the expression the code used passes on
    a `rows_after` that means something other than what `wc -l` counts. The three commands here
    are the three that person would run.

    The mid-fold append is the #2251 trap: `kept` is a snapshot taken BEFORE the renames, so a row
    landing in between exists only in the tail the rewrite grafts back on. A `rows_after` read off
    that snapshot is short by exactly that row, and the record then disagrees with the file it
    names by one line — which is the entire value of a witness. So the append is planted on the
    fold's own attempt hook, and the equality is still required.
    """
    now = time.time()
    aged = [_denial_line(now, d) for d in (95.0, 80.0, 47.0)]
    young = _denial_line(now, 3.0)
    snapshot = b"".join(aged + [young])
    journal = _plant_denial_journal(rs, *aged, young)
    during = _denial_line(now, 0.01, session="chat-midfold")

    def land_during_the_fold(attempt: int) -> None:
        if attempt == 0:
            with open(journal, "ab") as fh:
                fh.write(during)

    out = rs.sweep_safety_denials(True, now, journal=journal, on_attempt=land_during_the_fold)
    assert out["refused"] is None, out
    live = journal.read_bytes()
    assert during in live, (
        "the mid-fold refusal was dropped rather than grafted — the node's own premise, and the "
        "record would have matched a file that no longer exists")

    lines_out = subprocess.run(["bash", "-c", 'wc -l < "$1"', "shape-after-check", str(journal)],
                               capture_output=True, text=True)
    bytes_out = subprocess.run(["bash", "-c", 'wc -c < "$1"', "shape-after-check", str(journal)],
                               capture_output=True, text=True)
    hashed = subprocess.run(["bash", "-c", 'sha256sum "$1"', "shape-after-check", str(journal)],
                            capture_output=True, text=True)
    assert lines_out.returncode == bytes_out.returncode == hashed.returncode == 0, (
        lines_out.stderr + bytes_out.stderr + hashed.stderr)

    row = _shape_rows(rs, journal)[-1]
    assert row["rows_after"] == int(lines_out.stdout.strip()), (
        f"the row says {row['rows_after']} rows; `wc -l` says {lines_out.stdout.strip()} on the "
        f"same file")
    assert row["bytes_after"] == int(bytes_out.stdout.strip()), (
        f"the row says {row['bytes_after']} bytes; `wc -c` says {bytes_out.stdout.strip()} on "
        "the same file (the printed line and the row have to be one measurement, not two reads)")
    assert row["sha256"] == hashed.stdout.split()[0], (
        "the row's sha256 is not `sha256sum`'s answer on the live journal")
    assert row["rows_after"] == len(live.splitlines()), (
        "`wc -l` and the row agree with each other but not with the file's own line count — a "
        "final line whose terminator was lost is where those three part")
    assert row["rows_before"] == 4, (
        f"rows_before is the snapshot's line count ({len(snapshot.splitlines())}): {row}")
    assert row["bytes_before"] == len(snapshot), row
    assert row["bytes_after"] == out["after"], (
        "the line's `Y bytes live` and the row's bytes_after are two reads of an appending file")


def test_shape_rows_past_180_days_are_pruned_by_the_same_sweep_and_an_unparseable_stamp_survives(rs):
    """Clause 4: the store bounds itself — a row older than 180 days goes on the next `--apply`,
    an unparseable stamp is kept and counted apart, and a missing journal writes nothing at all.

    Nothing in this sweep pruned ANY file in `safety/` before this change (the month gzips are
    explicitly unpruned, #3789), so the prune is built rather than inherited and the horizon is
    checked on BOTH sides of it: 181 days pruned, 179 kept. A fixture that tried only 200 and 2
    would pass on a horizon of 18 as readily as 180, which is the whole reason the pair is here.

    A row whose stamp cannot be parsed is KEPT and counted apart — this store's own rule for the
    journal it measures, with #1975's `promotions-archive-None.jsonl.gz` as the named precedent:
    a row cannot be proved old from a field that does not parse, and deleting a witness on a parse
    failure is the failure every store in this file was written against.

    A dry run must not prune: it is the run an operator approves FROM, and a number that
    vanishes between the dry run and the apply is a number nobody approved. And with the denials
    journal absent the store touches nothing — no row, no prune. That is clause 4 as written;
    this store never unlinks the journal, so the history only stops bounding itself if a person
    deletes that file by hand.
    """
    now = time.time()
    journal = _plant_denial_journal(rs, _denial_line(now, 2.0))
    old = {"at": _denial_at(now, 200.0), "sha256": "a" * 64}
    just_over = {"at": _denial_at(now, 181.0), "sha256": "b" * 64}
    just_under = {"at": _denial_at(now, 179.0), "sha256": "c" * 64}
    undated = {"at": "not-a-stamp", "sha256": "d" * 64}
    no_at = {"sha256": "e" * 64}
    path = _seed_shape_file(rs, journal, [old, just_over, just_under, undated, no_at])
    seeded = path.read_bytes()

    dry = rs.sweep_safety_denials(False, now, journal=journal)
    assert dry["shape_recorded"] is False and dry["shape_pruned"] == 0, dry
    assert path.read_bytes() == seeded, "a dry run pruned or appended to the shape record"

    out = rs.sweep_safety_denials(True, now, journal=journal)
    assert out["shape_recorded"] is True, out
    assert out["shape_pruned"] == 2, (
        f"181d and 200d must both go at the {rs.SAFETY_DENIALS_SHAPE_MAX_AGE_DAYS}d "
        f"horizon: {out}")
    assert out["shape_undated"] == 2, (
        f"'not-a-stamp' and a row with no `at` at all are both kept and counted: {out}")
    rows = _shape_rows(rs, journal)
    assert [r["sha256"] for r in rows[:3]] == [just_under["sha256"], undated["sha256"],
                                               no_at["sha256"]], (
        "rows that must survive were pruned or reordered: "
        f"{[r['sha256'][:8] for r in rows]}")
    assert len(rows) == 4, f"three survivors plus this fold's row: {len(rows)} rows"
    assert rows[-1]["at"] == _denial_at(now, 0.0) and rows[-1] not in rows[:3], (
        "the new row is not the appended one")
    assert old not in rows and just_over not in rows, "a row past 180 days survived the prune"

    line_txt = rs._safety_denials_line(out)
    assert "shape row recorded" in line_txt, line_txt
    assert "2 pruned >180d" in line_txt, (
        f"the prune that fired is invisible on the store's line: {line_txt}")
    assert "2 shape row(s) kept undated" in line_txt, line_txt

    # The absent-journal case writes nothing: no row, and no prune either.
    live = journal.read_bytes()
    journal.unlink()
    seeded_now = path.read_bytes()
    out = rs.sweep_safety_denials(True, now, journal=journal)
    assert out["present"] is False and out["shape_recorded"] is False, out
    assert path.read_bytes() == seeded_now, (
        "with the journal gone the store still rewrote its own record")
    assert "no journal yet" in rs._safety_denials_line(out), rs._safety_denials_line(out)
    journal.write_bytes(live)


def test_the_skill_row_names_the_shape_record_and_the_substring_the_line_prints_verbatim(rs):
    """Clause 5: store 26's EXISTING skill row names the shape path and the report substring the
    line actually prints, and the store counts stay at 28.

    Two halves that fail differently. The prose half — the path and the horizon in the row — is
    what tells an operator the record exists at all. The verbatim half is the one no human keeps:
    the phrase is asserted against what `_safety_denials_line` PRINTED on a real fold, so
    renaming it in code while the row goes on quoting the old wording — the drift #2626 exists to
    catch, and why this store's report-line phrases live as constants — fails here rather than in
    a reader's confusion six months from now.

    `28 stores` / `28 in all` are re-asserted here because this clause is the one a 29th store
    would have satisfied: a 29th report line would have moved those literals and this file's
    `len(report) == 28` node together, plus the SKILL.md<->autonomy/79 parity node. The record
    belongs on store 26's own line for that reason and a better one: it is a measurement OF that
    store and of nothing else.
    """
    now = time.time()
    journal = _plant_denial_journal(rs, _denial_line(now, 70.0), _denial_line(now, 1.0))
    out = rs.sweep_safety_denials(True, now, journal=journal)
    printed = rs._safety_denials_line(out)
    assert rs.SAFETY_DENIALS_SHAPE_PHRASE in printed, (
        f"the constant is not what the line printed: {printed}")

    skill = paths.VAULT_ROOT / "skills" / "retention-sweep" / "SKILL.md"
    if not skill.exists():
        pytest.skip(f"{skill} is not in this checkout "
                    "(`LLOYD_VAULT_ROOT` points at an empty directory)")
    text = skill.read_text(encoding="utf-8")
    # Keyed by the FIRST cell, which is how this file addresses the table everywhere else
    # (`_skill_table_rows`, :2002): the cell an operator reads to learn WHICH file a row bounds.
    # The table has no `| 26 |` to look for — the store numbers live in the task description's
    # enumeration, not in the skill's rows.
    denials_rows = [ln for ln in text.splitlines()
                    if ln.startswith("| ") and "denials" in ln.split("|")[1]]
    assert len(denials_rows) == 1, (
        "the shape record grew its own table row, or store 26's row was duplicated; the record "
        f"belongs on store 26's line: {[r.split('|')[1].strip() for r in denials_rows]}")
    row = denials_rows[0]
    assert "denials-shape.jsonl" in row, f"store 26's row does not name the record: {row}"
    assert rs.SAFETY_DENIALS_SHAPE_PHRASE in row, (
        f"store 26's row does not quote the report substring VERBATIM: {row}")
    assert "180d" in row, f"the row does not state the prune horizon: {row}"
    # Three cells (path | trigger | action), four pipes — the shape of store 26's row today.
    # The table's rows are NOT uniform (stores 25 and 27 have two cells), so the guard here is
    # that this row grew a sentence and not a COLUMN.
    assert row.count("|") == 4, f"store 26's row grew or lost a column: {row}"

    # Clause 5's real demand is that THIS change adds no store, not that the number is any one
    # count. The tree has recounted twice since #4189 landed: #4205 added store 29
    # (`$LLOYD_DATA/_pipeline/ceiling/`) and #4206 added store 30 (the fact write-gate's
    # decision journal), so the shipped skill says "over 30 stores (29 bounded, 1 held)" and
    # "30 in all" — which is what the guards at :2016 and :8266 assert. What stays pinned here
    # is that the shape record left those two counts exactly where the tree put them: one
    # mention of the store count, and one table row naming the denials journal. A second row, or
    # a second count, is what fails here — a store added by someone else moves ONE number, and
    # both of the guards named above move with it.
    flat = text.replace("\n", " ")
    assert flat.count("33 stores") == 1 and "33 in all" in flat, (
        "the store counts moved off the shipped 30: the shape record must fold into store 26's "
        "existing line, not become a store of its own")
    assert "31 stores" not in flat and "29 stores" not in flat and "28 stores" not in flat, (
        "a stale store count survived the #4205/#4206 recount beside this change's row")

# ─────────────── #3815: the microcompact reduction sidecar ───────────────
# `app/harness/microcompact.reduction_sidecar_path` writes
# `sessions/<sid>.microcompact-reduced.json` — a bookkeeping record of which tool
# results relief reduced in that session — into the SAME directory and the SAME
# `*.json` glob `sweep_sessions` walks. Read as a session head it aged on the 90-day
# CONVERSATION window (its payload names no platform, so `_archive_age_for` fell to the
# default) while the 4-part `*_autocode_*` heads 105 of the 107 live ones belong to go
# at the 30-day background window, and `path.with_suffix(".json.gz")` on it produced
# `<sid>.microcompact-reduced.json.gz` — a file `_sidecar_payload` cannot find, because
# that reader resolves only through `reduction_sidecar_path`, which names the `.json`.
# Per its own docstring the worst failure there is a re-clear, so the damage was silent:
# the reduction record vanishes and the front-tier break comes back with no error.

def _write_sidecar(dir: Path, head_stem: str, *, age_days: float) -> Path:
    """A reduction sidecar for `head_stem`, with the payload relief actually writes."""
    name = f"{head_stem}{_rs_reduction_suffix()}"
    p = dir / name
    p.write_text(json.dumps({
        "cleared_call_ids": ["toolu_01A"],
        "reduced_call_ids": ["toolu_01B"],
        "schema": "microcompact-reduced.v1",
    }))
    _backdate(p, age_days)
    return p


def _rs_reduction_suffix() -> str:
    """The sweep's own copy of the writer's suffix, read out of the loaded module."""
    import app.harness.microcompact as mc
    return mc.REDUCTION_SIDECAR_SUFFIX


def _live_sidecars(dir: Path) -> list[str]:
    """Live (un-gzipped) sidecar names in `dir` — the orphan census of clause 5."""
    return sorted(p.name for p in dir.glob(f"*{_rs_reduction_suffix()}"))


def test_the_restatement_agrees_with_the_writer_and_the_restatement_guard_holds(rs):
    """The stdlib-only copy of the suffix agrees with the writer, and the sweep script
    still imports nothing from `app.` at top level — which is what keeps the copy
    necessary rather than merely present.

    `NON_USER_PLATFORMS` above is this file's other sanctioned copy, pinned for the same
    reason: the sweep runs from cron with no venv. The property is pinned HERE, by the
    top-level-import scan below; `test_a_bare_interpreter_reports_the_root_it_resolved`
    is its runtime half, exec'ing the script under `python3` and asserting exit 0. (The
    citation this node carried until now named `test_no_new_app_or_yaml_import`, a node
    that does not exist anywhere in the repo — measured
    `grep -rn "def test_no_new_app_or_yaml_import" tests/` → no output on 2026-11-06.)

    Why a copy rather than an import, measured on 2026-11-06 with the system `python3`
    and this checkout on `sys.path`: `import app.harness.microcompact` dies in
    `app/harness/loop.py:26` on `import httpx` with `ModuleNotFoundError`, because the
    package `__init__` pulls the harness in. A bare `import app.paths` does succeed —
    `app/data_root.py` is stdlib-only for the same reason — so the rule this copy answers
    to is specifically "no app.harness.*", and the scan below is what refuses it.
    """
    import app.harness.microcompact as mc

    assert rs.SIDECAR_SUFFIX == mc.REDUCTION_SIDECAR_SUFFIX
    assert rs.SIDECAR_SUFFIX == ".microcompact-reduced.json"
    assert rs._is_reduction_sidecar(
        "20261029_092125_iv1da3" + mc.REDUCTION_SIDECAR_SUFFIX)
    assert not rs._is_reduction_sidecar("20261029_092125_iv1da3.json")

    src = _SCRIPT.read_text(encoding="utf-8")
    top_level = [ln for ln in src.splitlines()
                 if re.match(r"^(import|from)\s", ln)]
    offenders = [ln for ln in top_level
                 if re.match(r"^(import|from)\s+app(\.|\s)", ln)]
    assert offenders == [], (
        "the cron script now imports the app package at top level, so the stdlib-only "
        f"copy of the suffix is no longer forced: {offenders}")


def test_a_sidecar_is_never_selected_as_an_independent_archive_candidate(rs):
    """Clause 5, first half: a directory holding one sidecar and its live head reports
    ZERO candidates, in dry run and in apply.

    Both windows are crossed here on purpose. The sidecar is 95 days old — past the
    90-day conversation window it used to age on — and its head is a fresh chat, so
    nothing else in the directory is eligible. A pre-fix sweep gzipped the sidecar and
    printed `1 sessions archived`, deleting the only copy of the reduction record.
    """
    now = time.time()
    head = _write_session(rs.SESSIONS_DIR, "20260801_100000_iv1aaa", 1.0,
                          platform="mission-control")
    side = _write_sidecar(rs.SESSIONS_DIR, head.stem, age_days=95)

    count, _ = rs.sweep_sessions(apply=False, now=now)
    assert count == 0, "dry run offered a sidecar as an archive candidate"

    count, _ = rs.sweep_sessions(apply=True, now=now)
    assert count == 0
    assert side.exists(), "apply deleted or archived a sidecar"
    assert head.exists()
    assert not list(rs.SESSIONS_DIR.glob("*.gz")), \
        "a sidecar was gzipped into a file its own reader cannot open"


def test_an_orphan_sidecar_past_the_bound_is_archived_rather_than_left_unowned(rs):
    """#4109 reverses the decision this node used to pin. It was
    `test_an_orphan_sidecar_outlives_its_window_untouched_instead_of_becoming_an_archive`
    and asserted the opposite: that a 120-day sidecar with no head "stays exactly where it
    is". That was true of the tree then, and the sentence describing why was also true —
    `_sidecar_payload` resolves only through `reduction_sidecar_path`, which names the
    `.json`, so a `.gz` of it is unreadable — but the node read only one of the two
    dispositions on offer. What "untouched" actually bought was permanence: the `*.json`
    walk `continue`s past every sidecar, every lister and reporter in-tree filters them out,
    and the sole collection site sat inside the block that archives the sidecar's HEAD. So a
    head removed by hand, by `DELETE /api/sessions/{id}` or by `POST /api/sessions/clear`
    left a record that nothing counted, nothing reached, and nothing would ever collect.
    Invisible is not the same as safe; it is the one outcome with no route back.

    #4109 archives it, and the archive is the disposition the tree already accepted for a
    co-archived sidecar in `test_archiving_a_head_takes_its_sidecar_with_it` — a record
    whose only consumer is a live head being compacted is worth the same dead as alive, and
    a `.gz` is reversible where a delete is not. The unreadability the old docstring
    objected to is therefore real and is the reason the disposition decision the item owes can still
    be taken after this lands: an archive can be reverted, so nothing here forecloses the
    choice between "keep the bytes" and "delete them past the bound".

    Asserted in the shape the clause states: in apply mode a 120-day orphan is GONE from the
    sessions dir and its `<sidecar>.json.gz` is beside it and parses back to the same
    `reduced_call_ids` the live file carried, and `sweep_sessions` itself still reports 0 —
    an orphan is not a gzipped transcript.
    """
    now = time.time()
    side = _write_sidecar(rs.SESSIONS_DIR, "20260801_100000_iv1bbb", age_days=120)
    before = json.loads(side.read_text(encoding="utf-8"))
    assert before["reduced_call_ids"] == ["toolu_01B"], \
        "the fixture no longer writes a reduction record, so the round-trip below is vacuous"

    head_count, _ = rs.sweep_sessions(apply=True, now=now)
    assert head_count == 0, (
        "an orphan sidecar was counted as a gzipped transcript; the sessions count is "
        "transcripts that left the listings and this file is not one")

    orphans, saved = rs.collect_orphan_sidecars(apply=True, now=now)
    assert orphans == 1, (
        f"a 120-day orphan with no head in either spelling was not collected: "
        f"count={orphans} saved={saved}")
    assert not side.exists(), "the live sidecar was left beside its own archive"

    gz = side.with_suffix(".json.gz")
    assert gz.exists(), (
        f"{side.name} left the directory with nothing written for it — that is a delete "
        f"where the clause says archive")
    import gzip as _gzip
    with _gzip.open(gz, "rt", encoding="utf-8") as fh:
        after = json.load(fh)
    assert after["reduced_call_ids"] == ["toolu_01B"], after
    assert after["cleared_call_ids"] == ["toolu_01A"], after
    assert after == before, "the archive is not the record that was in the directory"


def test_a_sidecar_whose_head_is_live_is_never_collected_however_old_it_is(rs):
    """#4109 clause 2, the half that must NOT change. The bound is on the sidecar's
    own age and the head's existence is the veto: a 400-day sidecar belonging to a
    transcript that is still in the directory stays exactly where it is, because it is
    still the record a future compaction of that head reads.

    The dry-run half rides here because this is the store that has an orphan in it: in dry
    run the orphan must be reported and untouched, and the head's sidecar must be neither.
    `0 collected` and `nothing in this store is collectable` are the same printout, which is
    why the pass prints its number in both modes rather than only in apply.
    """
    now = time.time()
    head = _write_session(rs.SESSIONS_DIR, "20260801_100000_iv1aaa", 1.0,
                          platform="mission-control")
    live = _write_sidecar(rs.SESSIONS_DIR, head.stem, age_days=400)
    orphan = _write_sidecar(rs.SESSIONS_DIR, "20260801_100000_iv1bbb", age_days=120)

    dry_count, dry_saved = rs.collect_orphan_sidecars(apply=False, now=now)
    assert dry_count == 1, (
        f"a dry run must report the one orphan it would collect, not silently agree with "
        f"an empty store: count={dry_count}")
    assert dry_saved > 0, "the dry run reported no candidate size"
    assert _live_sidecars(rs.SESSIONS_DIR) == sorted([live.name, orphan.name]), \
        "a dry run deleted a sidecar"
    assert not list(rs.SESSIONS_DIR.glob("*.gz")), "a dry run created an archive"

    count, _ = rs.collect_orphan_sidecars(apply=True, now=now)
    assert count == 1, (
        f"exactly one of two old sidecars is an orphan; the pass collected {count}")
    assert live.exists(), (
        f"a 400-day sidecar was collected although {head.name} is its live head")
    assert not orphan.exists(), "the orphan was not collected"
    assert head.exists()


def test_an_orphan_younger_than_the_bound_survives_the_pass(rs):
    """#4109 clause 3, the age half. 29 days is under
    `ORPHAN_SIDECAR_ARCHIVE_AGE_DAYS` = 30, so the pass leaves it: a hand deletion
    followed by a same-day sweep must not be what destroys the record, and the sweep
    runs nightly, so the bound is what makes the first nightly after a deletion a
    report rather than a collection.

    The two ages are pinned against the constant rather than each other, because a bound
    read as "one node at 120 passes and one at 29 fails" would still pass if the constant
    moved to 150 or 0 — the constant is the thing the item chose, so the constant is the
    thing asserted.
    """
    now = time.time()
    assert rs.ORPHAN_SIDECAR_ARCHIVE_AGE_DAYS == 30, (
        f"{rs.ORPHAN_SIDECAR_ARCHIVE_AGE_DAYS}: the bound was meant to be "
        f"BACKGROUND_SESSION_ARCHIVE_AGE_DAYS, a background transcript's own horizon")
    assert rs.ORPHAN_SIDECAR_ARCHIVE_AGE_DAYS == rs.BACKGROUND_SESSION_ARCHIVE_AGE_DAYS, (
        "the orphan bound and the background head's bound moved apart; the sidecar "
        "describes a background transcript, so they are one decision")

    side = _write_sidecar(rs.SESSIONS_DIR, "20260801_100000_iv1ccc",
                          age_days=rs.ORPHAN_SIDECAR_ARCHIVE_AGE_DAYS - 1)
    count, saved = rs.collect_orphan_sidecars(apply=True, now=now)
    assert (count, saved) == (0, 0), (
        f"a sidecar {rs.ORPHAN_SIDECAR_ARCHIVE_AGE_DAYS - 1} days old was collected "
        f"before its bound: count={count} saved={saved}")
    assert side.exists()
    assert not list(rs.SESSIONS_DIR.glob("*.gz"))


def test_dry_run_and_apply_print_the_orphan_count_as_its_own_number(rs, capsys,
                                                                    monkeypatch):
    """#4109 clause 4: the report shape.

    Three things, all on the `sessions` line: the orphan count is a number of its own, the
    line has the same shape in both modes, and it is not folded into `{sess_n} gzipped`.
    The last is why the store here has one orphan and nothing else eligible — a run that
    printed `1 gzipped` for one transcript plus one orphan would be indistinguishable from a
    run that archived one file, and the whole defect being fixed is that a class of file
    left the store without ever appearing in a count.

    Driven through `rs.main()` for the same reason `test_dry_run_and_apply_print_the_same_workers_store_line`
    is: the pairing of a number with the word `saved`/`candidate` is `main`'s decision, and
    asserting it against `main`'s own printout is the cheapest thing that cannot go stale.
    The archive byte total is `0.0 MiB` at this file size and is deliberately not asserted:
    MiB at this scale is a rounding artefact, and the count is the claim.
    """
    now = time.time()
    monkeypatch.setattr(rs.time, "time", lambda: now)
    monkeypatch.setattr("sys.argv", ["retention-sweep.py"])
    _write_sidecar(rs.SESSIONS_DIR, "20260801_100000_iv1bbb", age_days=120)

    def _sessions_line() -> str:
        lines = [ln for ln in capsys.readouterr().out.splitlines() if "sessions >" in ln]
        assert len(lines) == 1, f"the report must carry exactly one sessions line: {lines}"
        return lines[0]

    assert rs.main() == 0, "dry run must exit 0"
    dry = _sessions_line()
    # The dry run names the same count and the same verb as apply and differs only in the
    # money word, which is the `0 deleted … N held` convention at the foot of this report:
    # a line that printed nothing here would be indistinguishable from a store with no
    # orphans, and the count the operator approved is the count that then moves.
    assert "orphaned reduction records >30d: 1 archived, " in dry, (
        f"a dry run must print the orphan it is about to collect, not omit it: {dry}")
    assert dry.rstrip().endswith("candidate"), (
        f"the dry run's orphan figure must be labelled candidate: {dry}")

    monkeypatch.setattr("sys.argv", ["retention-sweep.py", "--apply"])
    assert rs.main() == 0, "--apply must exit 0"
    applied = _sessions_line()
    assert "orphaned reduction records >30d: 1 archived" in applied, (
        f"the collected orphan is not its own number on the line: {applied}")
    assert " 0 gzipped, " in dry.split("orphaned")[0], (
        f"dry run counted the orphan as a transcript: {dry}")
    assert " 0 gzipped, " in applied.split("orphaned")[0], (
        f"apply counted the orphan as a transcript, folding 2 files into 1 count: "
        f"{applied}")
    for pre in (dry.split(";"), applied.split(";")):
        assert pre[0].count("gzipped") == 1, (
            f"the sessions line lost the transcript count it must keep: {pre[0]}")


def test_archiving_a_head_takes_its_sidecar_with_it(rs):
    """Clause 5, second half: a background head past the 30-day window
    is archived together with its sidecar, so the live orphan count stays 0.

    This is the 60-day mismatch closed. 105 of the 107 live sidecars belong to
    4-part `*_autocode_*` heads, which go at 30 days; the sidecar itself fell to the
    90-day conversation default, so every one of them was scheduled to outlive its own
    archived head by about 60 days. After the co-archive the sidecar's only copy is
    `<stem>.microcompact-reduced.json.gz` beside `<stem>.json.gz` — still not readable
    by `_sidecar_payload`, which is the point: a session whose head is archived cannot
    be compacted anyway, so nothing asks it for the record.
    """
    now = time.time()
    head = _write_session(rs.SESSIONS_DIR, "20260901_100000_autocode_ccc", 40.0,
                          platform="worker")
    side = _write_sidecar(rs.SESSIONS_DIR, head.stem, age_days=40)
    before = head.stat().st_size + side.stat().st_size

    count, saved = rs.sweep_sessions(apply=True, now=now)
    assert count == 2, "the head and its sidecar are both counted as archived"
    assert not head.exists() and not side.exists()
    head_gz = rs.SESSIONS_DIR / (head.name + ".gz")
    side_gz = rs.SESSIONS_DIR / (side.name + ".gz")
    assert head_gz.exists() and side_gz.exists()
    # Both files' bytes are in the line's arithmetic. The SIGN is not asserted: these
    # payloads are ~150 bytes each, and gzip's header makes an archive of something that
    # small bigger than the original, so `bytes_saved` is legitimately negative here.
    assert saved == before - (head_gz.stat().st_size + side_gz.stat().st_size)
    assert json.load(gzip.open(side_gz, "rt"))["reduced_call_ids"] == ["toolu_01B"]
    assert _live_sidecars(rs.SESSIONS_DIR) == []


def test_a_sidecar_whose_head_is_still_live_is_never_archived_underneath_it(rs):
    """The control that makes the co-archive mean something: the head not being due is
    what keeps the sidecar live, not its own age.

    The head is 10 days old (inside both windows) and the sidecar 100 days old (past the
    90-day window it used to age on). If the co-archive were really an age rule on the
    pair, this sidecar would be gone.
    """
    now = time.time()
    head = _write_session(rs.SESSIONS_DIR, "20260901_100000_autocode_ddd", 10.0,
                          platform="worker")
    side = _write_sidecar(rs.SESSIONS_DIR, head.stem, age_days=100)

    count, _ = rs.sweep_sessions(apply=True, now=now)
    assert count == 0
    assert head.exists() and side.exists()
    assert not list(rs.SESSIONS_DIR.glob("*.gz"))


def test_a_head_with_two_shapes_of_sidecar_archives_both(rs):
    """Both shapes the live store actually holds — a 3-part chat-shaped pair and a
    4-part background pair — archived in ONE pass, each by its own window.

    The 2 chat-shaped sidecars on the live box are the ones the listing rules also
    mis-classified (#3815 clause 2), and the 105 four-part ones belong to heads that
    expire at `BACKGROUND_SESSION_ARCHIVE_AGE_DAYS`. So the two pairs are deliberately
    aged into DIFFERENT windows — 95 days against the 90-day conversation horizon, 40
    days against the 30-day background one — which is what makes this one pass cross
    both rules rather than one. The co-archive is reached by the name rule, never by
    `is_background_session_name`: the chat-shaped pair proves a sidecar is taken with a
    head that is not a background run at all.
    """
    now = time.time()
    chat_head = _write_session(rs.SESSIONS_DIR, "20260701_100000_iv1eee", 95.0,
                               platform="mission-control")
    chat_side = _write_sidecar(rs.SESSIONS_DIR, chat_head.stem, age_days=95)
    bg_head = _write_session(rs.SESSIONS_DIR, "20260926_100000_autocode_fff", 40.0,
                             platform="worker")
    bg_side = _write_sidecar(rs.SESSIONS_DIR, bg_head.stem, age_days=40)

    count, _ = rs.sweep_sessions(apply=True, now=now)
    # 4 = 2 heads + 2 sidecars: each shape's pair went, on its own window.
    assert count == 4, (
        f"archived {count} file(s); the pass should take 2 heads and both shapes' "
        "sidecars with them")
    assert _live_sidecars(rs.SESSIONS_DIR) == []
    for head, side in ((chat_head, chat_side), (bg_head, bg_side)):
        assert not head.exists() and not side.exists(), (
            f"{head.name} / {side.name} did not go together")
        for f in (head, side):
            assert (rs.SESSIONS_DIR / (f.name + ".gz")).exists(), (
                f"{f.name} has no archive beside it")


# ── #3951: store 27, index residue ─────────────────────────────────────────────
#
# `facts_idx` rows outlive the file they indexed and `entities` rows outlive the
# directory they were registered from, so the live store accrues both: 6 rows on 4
# `/tmp/blastroute2_u9ny_mb6/*.md` paths tmpfs has already reclaimed, and 44 registry
# rows naming no directory (both measured 2026-11-08 through `app.kg_store`). This is the
# one store of the 27 that mutates a store the engine is writing to, so every node below
# reads the store back through `app.kg_store` after a run — `for_entity` and
# `file_row_counts` are the questions the store asks itself, and no test here opens a
# `sqlite3` handle on a database.
#
# The nodes take the `rs` fixture for its import guard and its data-root skip, and pass
# their own facts tree and database rather than the redirected pair: the join between a
# `facts_idx.file_path` and the tree it was indexed against is the whole subject of
# clause 2, so it has to be a tree the node laid out.

def _rs_yaml():
    """The same loader the store's own parser uses, so a fixture cannot disagree with it."""
    import yaml
    return yaml


def _kg_pair(tmp_path: Path) -> tuple[Path, Path]:
    """A facts tree and a database beside it, laid out like the real pair.

    Production keeps them as siblings under `vault-derived/`, and `KG_FACTS_ROOT` is
    derived from `KG_DB_PATH` in the module; a fixture that scattered them in unrelated
    places could never show an arm joining against the wrong tree.
    """
    derived = tmp_path / "vault-derived"
    (derived / "facts").mkdir(parents=True)
    return derived / "facts", derived / "kg.sqlite"


def _kg_fact_file(root: Path, entity: str, *, facts: list[dict]) -> Path:
    """Write `root/<entity>/<entity>-state.md` carrying `facts`, and return its path.

    The shape `_rows_for_file` indexes: front matter `entity:` plus a `facts:` list of
    `id`/`fact` pairs. Any extra key on a fact (a node below needs `invalid_at`) is
    indexed straight into the row, which is how one file holds both a live row and an
    already-retired one without a second writer.
    """
    # `path.parent`, not the entity directory: an entity NAME containing `/` is one
    # registry name and two path components, so `f"{entity}-state.md"` nests as well and
    # the real file lands two levels down. That is not a fixture quirk — it is exactly the
    # live shape, `Databricks AI/BI Genie/Databricks AI/BI Genie-state.md`, and it is the
    # reason `root.iterdir()` calls that registry row a ghost while `root / name` finds the
    # directory. `parents=True` is what lays it out.
    path = root / entity / f"{entity}-state.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    body = _rs_yaml().dump({"entity": entity, "facts": facts},
                           sort_keys=False, allow_unicode=True, default_flow_style=False)
    path.write_text(f"---\n{body}---\n", encoding="utf-8")
    return path


def _kg_fact_part(line: str) -> str:
    """The fact half of an index-residue line, counts and its named paths together.

    The arm joins its two sides with `; `, so this is the arm's own seam rather than a
    substring guess: a node about which FACT rows were named must not be answered by the
    entity half, whose named list legitimately carries registry rows — and it must not be
    answered by an absent fact path that only the entity half mentions.
    """
    body = line.split("kg index residue:", 1)[1]
    return body.split("; ")[0]


def _kg_entity_part(line: str) -> str:
    """The entity half of an index-residue line, for the mirror-image reason.

    Cut at the separator that opens the first `entity row(s)` count, so the slice holds both
    sides' entity counts and the dry run's would-be parenthetical, and none of the fact half.
    """
    body = line.split("kg index residue:", 1)[1]
    i = body.find("entity row(s)")
    return body[max(0, body.rfind(",", 0, i)):] if i >= 0 else ""


def test_the_index_residue_default_run_names_the_row_and_marks_nothing(rs, tmp_path):
    """Clause 1, first half: the arm's default run mutates nothing.

    The fixture is the shape the live residue has — a file that was indexed and then
    removed. `count(..., active_only=True)` is how the node asks whether any row is still
    live, so the assertion is the store's own definition of a retired row rather than a
    column read that could be satisfied by some other column.
    """
    root, db = _kg_pair(tmp_path)
    from app.kg_store import KGStore
    store = KGStore(db)
    victim = _kg_fact_file(root, "Vanishing", facts=[{"id": "f1", "fact": "One fact."}])
    assert store.facts_idx.update_file(victim, root=root) == 1
    assert store.facts_idx.count("Vanishing", active_only=True) == 1
    victim.unlink()
    victim.parent.rmdir()

    line, changed = rs._kg_index_residue(root, db, apply=False)

    assert changed == 0, line
    assert "1 fact row(s) on 1 absent path(s) named" in line, line
    assert "0 row(s) marked expired" in line, line
    assert "Vanishing" in line, f"the path was not named: {line}"
    assert "dry run" in line, line
    assert store.facts_idx.count("Vanishing", active_only=True) == 1, (
        f"the default run retired a row: {line}")
    assert store.entities.exists("Vanishing"), f"the default run removed a row: {line}"
    store.close()


def test_the_index_residue_apply_marks_the_rows_it_named(rs, tmp_path):
    """Clause 1, second half: `--apply` on that same fixture marks them.

    Marked, never deleted: the row is still in `file_row_counts()` afterwards, which is
    both the store's own convention (#2483 — a live row refuses the re-derivation that
    would replace it) and the measure the nightly report reads, so an arm that deleted
    would silently move a number it was not asked to move.
    """
    root, db = _kg_pair(tmp_path)
    from app.kg_store import KGStore
    store = KGStore(db)
    victim = _kg_fact_file(root, "Vanishing", facts=[{"id": "f1", "fact": "One fact."}])
    store.facts_idx.update_file(victim, root=root)
    # The file goes and the ENTITY DIRECTORY STAYS, which is what isolates the fact half of
    # the line: an empty directory is still a directory, so `Vanishing` is not a ghost and
    # the changed count below is the fact side alone. The dry-run node above removes the
    # directory too, because there the question is only whether anything was written.
    victim.unlink()

    line, changed = rs._kg_index_residue(root, db, apply=True)

    assert changed == 1, line
    assert "1 row(s) marked expired" in line, line
    assert store.facts_idx.count("Vanishing", active_only=True) == 0, line
    assert store.facts_idx.file_row_counts()["Vanishing/Vanishing-state.md"] == 1, (
        "the row was deleted rather than marked; expiry is the store's convention")
    store.close()


def test_the_index_residue_selects_on_the_joined_path_not_on_a_count(rs, tmp_path):
    """Clause 2: a row whose file exists is never named, in whichever spelling it is stored.

    Three shapes the live store contains, each defeating a different wrong join:

    * an in-tree row whose file is there — naming it would delete indexed facts;
    * a row under an entity name containing `/`, nested one level below the depth the
      nightly walk reaches (`Databricks AI/BI Genie/Databricks AI/BI Genie-state.md`) —
      its key has a slash in the MIDDLE, so a selection keyed on the first path component,
      or on the report's depth-1 ghost list, names a row whose file is on disk;
    * a row indexed from outside the tree, stored as an ABSOLUTE key — joined under the
      root it becomes `<root>/tmp/...`, a path that never existed, and the row would be
      retired while its file sits there untouched.
    """
    root, db = _kg_pair(tmp_path)
    from app.kg_store import KGStore
    store = KGStore(db)
    here = _kg_fact_file(root, "Still Here", facts=[{"id": "f1", "fact": "Kept."}])
    nested = _kg_fact_file(root, "Databricks AI/BI Genie", facts=[{"id": "f1", "fact": "Kept."}])
    outside = _kg_fact_file(tmp_path / "scratch", "Scratch Live",
                            facts=[{"id": "f1", "fact": "Kept."}])
    for f in (here, nested):
        assert store.facts_idx.update_file(f, root=root) == 1
    # The absolute key is filed directly, because nothing can index it into
    # existence any more: #4227 made `update_file`/`reindex` refuse a path outside
    # the root they index against, which is exactly the writer that left the live
    # store's 6 `/tmp/blastroute2_u9ny_mb6/*.md` rows. Filing it by hand is both the
    # only way to get this shape and the honest one — the sweep's job is the rows a
    # pre-#4227 writer left behind, not the ones a caller can still create.
    store.conn.execute(
        "INSERT INTO facts_idx(entity, category, fact_id, text_hash, fact, file_path) "
        "VALUES (?,?,?,?,?,?)",
        ("Scratch Live", "state", "f1", "scratch-live-f1", "Kept.", str(outside)))
    assert store.facts_idx.file_row_counts()[str(outside)] == 1, (
        "the absolute key was not stored as an absolute key — this fixture would prove nothing")
    gone = _kg_fact_file(root, "Also Gone", facts=[{"id": "f1", "fact": "Residue."}])
    store.facts_idx.update_file(gone, root=root)
    gone.unlink()

    line, changed = rs._kg_index_residue(root, db, apply=False)
    fact_part = _kg_fact_part(line)

    assert changed == 0, line
    assert "1 fact row(s) on 1 absent path(s) named" in fact_part, fact_part
    assert "Also Gone" in fact_part, fact_part
    for live in ("Databricks AI/BI Genie", "Scratch Live", "Still Here"):
        assert f"] {live}" not in fact_part and f"[{live}" not in fact_part \
            and f"{live}/" not in fact_part.split("] ")[-1], (
            f"a path whose file exists was named as residue: {live} in {fact_part}")
    for entity in ("Still Here", "Databricks AI/BI Genie", "Scratch Live"):
        assert store.facts_idx.count(entity, active_only=True) == 1, (
            f"a row whose file exists was retired: {entity}")
    store.close()


def test_an_entity_with_no_directory_anywhere_is_removed_and_a_nested_one_is_not(
        rs, tmp_path):
    """Clause 3: `root / name` is the whole test, and a slash in the name is not a miss.

    `Databricks AI/BI Genie` is one of the two names the live report counts as a ghost,
    because the report compares registry names against `root.iterdir()`. Here it is a
    directory holding its own fact file one level down, so removing its registry row would
    delete the entity that owns an indexed fact — the arm holds it and says why.
    """
    root, db = _kg_pair(tmp_path)
    from app.kg_store import KGStore
    store = KGStore(db)
    _kg_fact_file(root, "Databricks AI/BI Genie", facts=[{"id": "f1", "fact": "Owned."}])
    store.entities.register("Databricks AI/BI Genie")
    store.entities.register("Orphan Registry")               # no directory, at any depth

    held_line, held_changed = rs._kg_index_residue(root, db, apply=False)
    entity_part = _kg_entity_part(held_line)
    assert held_changed == 0, held_line
    assert "1 entity row(s) would be removed" in entity_part, entity_part
    assert "Databricks AI/BI Genie" not in entity_part, entity_part

    line, changed = rs._kg_index_residue(root, db, apply=True)

    assert changed == 1, line
    assert "1 entity row(s) removed" in line, line
    assert store.entities.exists("Databricks AI/BI Genie"), (
        f"a slash-named entity whose nested directory holds a fact file was removed: {line}")
    assert not store.entities.exists("Orphan Registry"), line
    store.close()


def test_an_entity_named_by_an_active_edge_or_an_alias_canonical_is_held(rs, tmp_path):
    """Clause 4: the arm never writes an edge, and holds what an edge or an alias names.

    The two held names are the live store's own shapes — `Lloyd -[discusses]-> Computer
    Vision for Robotics` among its 14 active edges, and `Entity Resolution Sweep Task` ->
    `Entity Resolution Sweep` among its 3 alias rows pointing at a ghost. Expiring them is
    a ruling about relationships; a sweep that bounds growth does not make it. Every edge
    row is compared before and after, because the clause is "never expires or deletes an
    edge" — the ids and the active flags all have to be identical, not merely plausible.
    """
    root, db = _kg_pair(tmp_path)
    from app.kg_store import KGStore
    store = KGStore(db)
    for name in ("Lloyd", "Edge Held", "Alias Held", "Orphan Registry"):
        store.entities.register(name)
    store.edges.add({"source": "Lloyd", "target": "Edge Held",
                     "type": "discusses", "provenance": "STATED"})
    store.aliases.set("Entity Resolution Sweep Task", "Alias Held",
                      kind="manual", origin="manual")
    before = [(r["id"], r["expired_at"]) for r in store.edges.all_rows()]
    assert len(before) == 1 and before[0][1] is None

    held_line, _ = rs._kg_index_residue(root, db, apply=False)
    entity_part = _kg_entity_part(held_line)
    # All three ghosts are held, and `Lloyd` is in that set for a reason worth stating: it
    # is itself a registry row with no directory, and the edge it SOURCES names it, so the
    # arm holds the subject as readily as the object. Nothing is removable here, which is
    # why the dry run reports `0 entity row(s) would be removed` over three held names.
    assert "1 entity row(s) would be removed" in entity_part, entity_part
    assert "3 entity name(s) held by a live edge or an alias canonical" in entity_part, \
        entity_part
    for name in ("Lloyd", "Edge Held", "Alias Held"):
        assert name in held_line, (name, held_line)

    line, changed = rs._kg_index_residue(root, db, apply=True)

    assert changed == 1, line
    # The three held names are still on the line after the write, in the same rendering the
    # dry run used: a reader comparing the two runs has to be able to see that the same
    # three rows were declined both times, and `1 entity row(s) removed` has to be the only
    # movement on the line.
    assert "3 entity name(s) held by a live edge or an alias canonical" in line, line
    assert "[Alias Held, Edge Held, Lloyd]" in line, line
    assert "1 entity row(s) removed" in line, line
    assert store.entities.exists("Edge Held"), f"an active edge's endpoint was deleted: {line}"
    assert store.entities.exists("Alias Held"), f"an alias canonical was deleted: {line}"
    assert not store.entities.exists("Orphan Registry"), (
        f"the one ghost nothing named was not removed: {line}")
    assert [(r["id"], r["expired_at"]) for r in store.edges.all_rows()] == before, (
        "the arm wrote an edges row")
    assert store.aliases.all()["Entity Resolution Sweep Task"] == "Alias Held", line
    assert store.entities.exists(store.aliases.all()["Entity Resolution Sweep Task"]), (
        "an alias surface no longer resolves to a surviving entity")
    store.close()


def test_the_named_and_marked_counts_are_separate_numbers(rs, tmp_path):
    """Clause 5: a row that already carried a stamp is named, and never counted as marked.

    `expire_files` writes `WHERE expired_at IS NULL AND invalid_at IS NULL`, so on the
    live store the 6 rows this arm names take only 2 new stamps — 4 already carry
    `invalid_at` from the 2026-10-19 quarantine pass. One file holding two facts, one of
    them `invalid_at` in its own front matter, reproduces that ratio as a fixture:
    named=2, marked=1. A line that printed `2 row(s) marked expired` would be reporting a
    write that did not happen, which is the defect #3718 and #3789 keep naming.
    """
    root, db = _kg_pair(tmp_path)
    from app.kg_store import KGStore
    store = KGStore(db)
    path = _kg_fact_file(root, "Half Retired", facts=[
        {"id": "f1", "fact": "A live row on a file about to vanish."},
        {"id": "f2", "invalid_at": "2026-10-19T00:00:00",
         "fact": "A row the quarantine pass already marked."},
    ])
    assert store.facts_idx.update_file(path, root=root) == 2
    assert store.facts_idx.count("Half Retired", active_only=True) == 1, (
        "the pre-stamped fact did not index that way, so this fixture proves nothing")
    path.unlink()

    dry, _ = rs._kg_index_residue(root, db, apply=False)
    assert "2 fact row(s) on 1 absent path(s) named" in dry, dry
    assert "0 row(s) marked expired" in dry, dry

    line, changed = rs._kg_index_residue(root, db, apply=True)

    assert changed == 1, line
    assert "2 fact row(s) on 1 absent path(s) named" in line, line
    assert "1 row(s) marked expired" in line, line
    assert "1 row(s) already carried a retire stamp" in line, line
    assert "2 row(s) marked expired" not in line, line
    store.close()


def test_main_prints_the_index_residue_line_as_the_twenty_eighth_store(rs, capsys,
                                                                       monkeypatch):
    """The wiring: `main()` reaches the arm, and reaches it last and once.

    Every node above calls the arm directly, so none of them can show that the nightly
    run reaches it at all — the seam a report is read from is `main()`'s stdout. Both of
    the new constants are redirected by `rs` to a store that is not there, so the expected
    line is the absent one, and its presence is what proves the call is wired: an arm that
    is never invoked prints no line and drops the report to 27. Appended rather than
    inserted, which is what keeps items 1-26 of task 79's enumeration where the positional
    guard reads them (#2862, inherited through #3499, #3789 and #3951); #4060's held-rounds
    line sits below this one, which is why this store prints second-to-last and not last.
    """
    argv = ["retention-sweep"]
    monkeypatch.setattr(sys, "argv", argv)
    rs.main()
    # The shared collector, not a prefix filter of my own: the store lines it recognises
    # are the definition every other count guard in this file compares against, and a
    # second spelling of "what is a store line" is a second answer (#1835).
    lines = _store_report_lines(capsys.readouterr().out)
    kg = [l for l in lines if "kg index residue" in l]
    assert len(kg) == 1, f"expected exactly one index-residue line in {lines}"
    # #4060 appended the held-rounds line below this one, so the kg line is second-to-last
    # now — still the 27th store, and still behind every line task 79 enumerates positionally.
    assert kg[0] == lines[-(7)], (
        f"the store is not fourth-to-last, so the positional enumeration moved: {lines[-5:]}")
    assert "no store yet" in kg[0], kg[0]
    assert len(lines) == 33, f"a run prints {len(lines)} store lines: {lines}"

    argv.append("--apply")
    rs.main()
    applied = [l for l in capsys.readouterr().out.splitlines() if "kg index residue" in l]
    assert applied and "no store yet" in applied[0], applied


# ── #4039: the fold's `.decisions` arm — green from invariance, not tolerance ─────
#
# The third partition of one class. #3650 ruled the `.draft.triaged` / `.draft.pool` step
# tolerable and #3725 made `.up_next.*` fold-invariant by widening the reader; `board_decisions`
# was the last `board_health` input still reading ONE file, so filing an item's pool-ENTRY row
# while its in-window RE-ENTRY row stayed live made the fold re-count that re-entry as a fresh
# promotion attributed to `unrecorded`. On the live store the proof refused with seven keys all
# under `.decisions` (`.decisions.promotions.count` 292 → 295) and the store sat unbounded at
# 31,035,309 bytes with nothing in the suite noticing. The remedy is #3725's remedy — a merged
# read — because the staged `-neutral` rotation already sits in the ledger's parent dir
# precisely so `state.ledger_archives()` globs it, and a reader that does not glob can never
# be satisfied by staging.

#: An item with an old pool ENTRY and a younger re-entry of it: the pair whose
#: whole point is that the first row is a fold candidate and the second is not.
_DECISIONS_ITEM = 9904039


def _decisions_fold_rows(now: float) -> list[str]:
    """Row 0 is a terminal `backlog_triage` confirm 45 days on — past
    `LEDGER_ARCHIVE_AGE_DAYS` = 14, outside `WINDOW_DAYS` = 7, and with no `round_id`, so
    `_archive_plan`'s newest-of-round keeper spares nothing and it is a candidate every day
    from here. Row 1 is the re-entry that always stays live: `phase: started` is the SOLE
    producer of the `unrecorded` decider in `board_decisions`, so a fold that forgets row 0
    does not merely add a promotion, it attributes one to nobody."""
    return [
        _fold_row(now - _OLD * 86400, event="backlog_triage", item_id=_DECISIONS_ITEM,
                  verdict="confirmed", verdict_source="structured", surface="code",
                  acceptance="The clause the round must satisfy."),
        _fold_row(now - _YOUNG * 86400, event="backlog_implement",
                  item_id=_DECISIONS_ITEM, phase="started", round_id="SM_4039_REENTRY"),
    ]


def test_a_fold_of_a_pool_entry_row_leaves_the_decisions_figures_alone(rs, tmp_path,
                                                                      capsys):
    """Clause 4 of #4039: with the merged read in place the fold lands, and the shipped
    neutrality proof is what says so.

    One store, one board, one `now`, both modes of the real entry point, and the real probe:
    the no-`health=` branch of `sweep_promotions_ledger` is `board_health` itself, so nothing
    in here paraphrases the gate. A fixture holding an item's 45-day-old pool entry and its
    5-day-old re-entry has to come back `refused is None` with the entry row archived — where
    at base the same fixture returned `REFUSED (board_health() changed at .decisions.per_day,
    .decisions.promotions.by_decider.unrecorded, .decisions.promotions.count, …)`, the refusal
    that has the live store unbounded.

    `moved == 1` and the archived line being the entry row are asserted on both modes so the
    green cannot come from a fixture with nothing to fold, and the dry run still writes
    nothing: the proof stages its candidate rows into a throwaway `-neutral` rotation, which
    is itself a rotation the widened reader now sees — that is the whole mechanism, and it is
    why the staged file has to be gone afterwards (`#3612`'s rule, which this re-pins for the
    new arm rather than resting on the draft-arm node's copy of it)."""
    now = time.time()
    # Empty on purpose. `.decisions` is replayed from ledger rows, so an item file here
    # could only move a `draft` arm count, and those two are the keys #3650 tolerates —
    # keeping the board empty means the only keys this proof could report are `.decisions`.
    board = tmp_path / "board"
    board.mkdir()
    rows = _write_ledger(rs, [*_decisions_fold_rows(now),
                              _fold_row(now - _YOUNG * 86400, round_id="SM_4039_YOUNG")])
    live_before = rs.AUTOMOD_LEDGER.read_bytes()

    dry = rs.sweep_promotions_ledger(False, now, backlog_dir=board)
    dry_line = rs._ledger_line(dry)
    assert dry["refused"] is None, dry_line
    assert "REFUSED" not in dry_line, dry_line
    assert dry["moved"] == 1, dry_line
    assert rs.AUTOMOD_LEDGER.read_bytes() == live_before, "a dry run rewrote the live file"
    assert not _archives(rs), "the staged -neutral rotation survived a dry run"

    applied = rs.sweep_promotions_ledger(True, now, backlog_dir=board)
    applied_line = rs._ledger_line(applied)
    assert applied["refused"] is None, applied_line
    assert "REFUSED" not in applied_line, applied_line
    assert applied["moved"] == 1, applied_line
    assert sorted(_archived(rs)) == sorted([rows[0]]), (
        f"the fold did not file the pool-entry row it exists to file: "
        f"{[l[:120] for l in _archived(rs)]}")
    assert _live_lines(rs) == rows[1:], [_l[:120] for _l in _live_lines(rs)]
    assert not [p.name for p in _archives(rs) if "-neutral." in p.name], (
        "the staged proof archive outlived the fold: the next run would answer for rows the "
        "live file holds too")
    capsys.readouterr()


def test_the_neutrality_tolerance_still_excuses_no_decisions_path(rs):
    """Clause 5 of #4039: the fold's green comes from invariance, not from tolerance.

    #3612 shipped the neutrality gate with no exceptions and #3650 granted exactly two, by
    exact path. Widening this set to `.decisions.*` would have made the refusal disappear the
    same afternoon — and it is the option the item explicitly rules out, because a fold could
    then silently re-attribute somebody's triage or gate decision to `unrecorded` in the
    dashboard's decision panel, which is a different claim from the one-step draft-arm counting
    #3650 accepted. So the set is pinned by equality (that pin is this file's existing
    `test_the_neutrality_gate_excuses_only_the_two_draft_arm_counts`, re-asserted here because
    THIS is the change that would have been tempted to move it), and the shape the temptation
    took is named: no tolerated path may start with `.decisions`."""
    assert rs.LEDGER_NEUTRALITY_TOLERATED_KEYS == frozenset({".draft.triaged",
                                                             ".draft.pool"})
    assert not [k for k in rs.LEDGER_NEUTRALITY_TOLERATED_KEYS
                if k.startswith(".decisions")], rs.LEDGER_NEUTRALITY_TOLERATED_KEYS
    for key in (".decisions.promotions.count", ".decisions.per_day",
                ".decisions.promotions.by_decider.unrecorded"):
        assert key not in rs.LEDGER_NEUTRALITY_TOLERATED_KEYS, key


# ── #4205 store 29 (the 29th and LAST printed line): the ceiling's unread report files ──
#
# `agent_mcp/_resource_ceiling.py` hands one report per Bash call from the spawn to its
# parent: `_write_report` writes `report.with_suffix(suffix + ".tmp")` and then
# `tmp.replace(report)` (:601-612) into `REPORT_DIR` (:177), and `finish()` unlinks only its
# OWN report after reading it (docstring :1115). Two name classes therefore accumulate there
# by construction — a `<unit>.report` whose reader died with the spawn, and a
# `<unit>.report.tmp` left between the write and the replace — and neither was bounded: the
# live directory held 631 entries / 242,822 B on 2026-11-16, oldest 2026-10-12, with 500 of
# the 630 `.report` files already past 7 days, arriving at ~18 files a day. #2924 measured it,
# ruled "Sweep them; convert none", and shipped only the JSONL arm.
#
# Every node below passes `root=` explicitly (store 22's and store 25's shape), so each states
# the directory it measured. The last node is the one that goes through `main()`, which is
# also where the `rs` fixture's redirect of `CEILING_REPORT_DIR` earns its place.


def _ceiling_report(rs, name: str, *, days: float) -> Path:
    """Plant one ceiling report file of `name` at the store path, `days` old.

    mtime is the whole clock for this store — it is the instant that call's writer finished
    the file — so the helper sets it directly instead of waiting out a window.
    """
    d = Path(rs.CEILING_REPORT_DIR)
    d.mkdir(parents=True, exist_ok=True)
    f = d / name
    f.write_text(json.dumps({"unit": name.split(".")[0], "samples": [],
                             "peaks": {"mem_frac": 0.4}}) * 6, encoding="utf-8")
    stamp = time.time() - days * 86400
    os.utime(f, (stamp, stamp))
    return f


def test_the_ceiling_report_store_censuses_the_dir_and_reclaims_the_aged_files_under_apply(rs):
    """#4205 clause 1: the census the line prints is the census the directory holds, and
    `--apply` takes the aged files so a second pass over the SAME tree finds none aged.

    Three files at the shape the writer produces: two `lloyd-bash-ceiling-<pid>-<sha>.report`
    one day and eight days old, plus one `.report.tmp` nine days old. The dry run has to count
    all three and name the aged ones as candidates without touching them; the applied run has
    to delete exactly the aged pair and leave the day-old file; the pass after that prints
    `0 deleted`, which is the end state #4205's check 2 asks the live root to reach after one
    real `--apply` (`find … -mtime +7 | wc -l` → 0, from 500 today). The round cannot run that
    against production; on a seeded tree it can be proven rather than promised.
    """
    young = _ceiling_report(rs, "lloyd-bash-ceiling-4111-aaaa1111.report", days=1)
    aged = _ceiling_report(rs, "lloyd-bash-ceiling-4222-bbbb2222.report", days=8)
    tmp = _ceiling_report(rs, "lloyd-bash-ceiling-4333-cccc3333.report.tmp", days=9)
    root = Path(rs.CEILING_REPORT_DIR)
    now = time.time()

    dry = rs.sweep_ceiling_reports(False, now, root=root)
    line = rs._ceiling_reports_line(dry)
    assert dry["files"] == 2 and dry["stale"] == 1, f"dry census: {dry}"
    assert dry["deleted"] == 0, f"a dry run deleted files: {dry}"
    assert dry["bytes"] == aged.stat().st_size, f"the dry candidate bytes: {dry}"
    assert dry["tmp_files"] == 1 and dry["tmp_stale"] == 1, f"the tmp census: {dry}"
    assert dry["tmp_deleted"] == 0, f"a dry run claimed a tmp delete: {dry}"
    assert "of 2 report file(s)" in line, line
    assert "would delete" in line and "candidate" in line, line
    assert "deleted," not in line and "freed" not in line, (
        f"a dry run used the applied run's verbs: {line}")
    assert young.exists() and aged.exists() and tmp.exists(), "a dry run unlinked something"

    gone = aged.stat().st_size + tmp.stat().st_size
    run = rs.sweep_ceiling_reports(True, now, root=root)
    applied = rs._ceiling_reports_line(run)
    assert run["deleted"] == 1 and run["tmp_deleted"] == 1, f"applied: {run}"
    assert not aged.exists(), "an aged .report survived --apply"
    assert not tmp.exists(), "an aged .report.tmp survived --apply"
    assert young.exists(), "--apply removed a file inside the window"
    assert run["bytes"] + run["tmp_bytes"] == gone, f"the freed bytes: {run}"
    assert "deleted" in applied and "freed" in applied, applied
    assert "would delete" not in applied, f"an applied run printed the dry verb: {applied}"

    again = rs.sweep_ceiling_reports(True, time.time(), root=root)
    assert again["files"] == 1 and again["stale"] == 0 and again["deleted"] == 0, again
    assert again["tmp_files"] == 0 and again["tmp_stale"] == 0, again
    assert "0 deleted" in rs._ceiling_reports_line(again), rs._ceiling_reports_line(again)
    assert len(list(root.glob("lloyd-bash-ceiling-*.report"))) == 1, sorted(root.iterdir())


def _ceiling_name_census(live: Path) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The two name-classes of this store, as one raw enumeration of `live` sees them.

    Same four predicates the census node has always applied — the unit prefix, the two
    suffixes, a real file, not a symlink — returned sorted so two calls are comparable
    as a snapshot identity, not as two counts that happen to agree.
    """
    reports = sorted(p.name for p in live.iterdir()
                     if p.name.startswith("lloyd-bash-ceiling-")
                     and p.name.endswith(".report")
                     and p.is_file() and not p.is_symlink())
    residue = sorted(p.name for p in live.iterdir()
                     if p.name.startswith("lloyd-bash-ceiling-")
                     and p.name.endswith(".report.tmp")
                     and p.is_file() and not p.is_symlink())
    return tuple(reports), tuple(residue)


def test_the_ceiling_report_census_equals_a_raw_count_of_the_live_directory(rs):
    """#4205 clause 1's other half, off the seeded tree: on the directory that actually
    exists, the store's count is the number a raw enumeration of the same names returns.

    The item's check 1 is a shell census of the live directory against the sweep's own
    number; a node that only seeds fixtures proves the arithmetic and not that the census is
    the directory's. This runs the store in DRY mode over the LIVE path and compares against an
    independent `iterdir` count — no `--apply`, nothing touched, and skipped where no such
    directory exists, which is the absent case the next node owns. The path comes from
    `app.data_root.PRODUCTION_DATA_ROOT`, not the module's own `DATA_ROOT`, and that difference
    is load-bearing in this suite: under a gate the module is loaded from a worktree whose
    `DATA_ROOT` is that worktree's `.lloyd-data`, so a node built on it would skip in the very
    run that has to prove the census and read a fixture-shaped nothing everywhere else — the
    failure mode this file's `rs` fixture names for `DATA_ROOT` itself. Dry mode is not merely
    safe here, it is the point: this is the node that has to read the 631-file residue the item
    is about rather than a fixture's three, and its aged count (500 of 630 measured 2026-11-16)
    is the number the item opens with.

    The window has to be quiet, and the node now says so out loud. This store is not a
    fixture: `agent_mcp/_resource_ceiling.py` writes one report per Bash-tool spawn into
    the very directory this node reads, and its reader unlinks it again — measured on
    2026-11-17 at 639 entries with the newest file stamped 1 minute old while the suite
    was running. So the raw enumeration and the sweep's glob are two reads of a directory
    somebody is writing between them, and an equality asserted across that gap was
    grading when the unlink landed: the node passed alone and failed inside a multi-file
    run (#4231's base probe, 2026-11-17) on a diff that touches neither this store nor
    its writer. The fix is not a tolerance on the count — the count is still asserted
    exactly, against a name-for-name enumeration — it is that the equality is only
    GRADED over a window in which the two enumerations bracketing the sweep are the same
    set. A directory that never holds still for the length of one dry pass is reported
    as such, which is a real finding, not a pass.
    """
    live = dr.PRODUCTION_DATA_ROOT / "_pipeline" / "ceiling"
    if not live.is_dir():
        pytest.skip(f"no ceiling report dir on this tree: {live}")

    # Bracket the dry pass with two raw enumerations and keep the attempt only if the
    # directory did not move underneath it. Six tries at 0.25 s is the bound: the writer
    # emits one report per spawn, so a spawn that lands mid-window costs one retry and
    # nothing more.
    for attempt in range(6):
        before = _ceiling_name_census(live)
        m = rs.sweep_ceiling_reports(False, time.time(), root=live)
        if _ceiling_name_census(live) == before:
            break
        time.sleep(0.25)
    else:
        pytest.fail(
            "the live ceiling report directory never held still long enough for one dry "
            f"pass to be graded against an enumeration of it: {live} churned on all 6 "
            "windows, so the census cannot be checked here rather than being wrong")

    reports, residue = before
    assert m["present"] is True, m
    assert m["files"] == len(reports), (
        f"the store counted {m['files']} report files where a raw enumeration finds "
        f"{len(reports)}: {live}")
    assert m["tmp_files"] == len(residue), (
        f"the store counted {m['tmp_files']} `.report.tmp` files where a raw enumeration "
        f"finds {len(residue)} — the crash-residue class a `*.report` glob never matches")
    assert m["deleted"] == 0 and m["tmp_deleted"] == 0, f"a dry run deleted: {m}"
    cutoff = time.time() - rs.CEILING_REPORT_MAX_AGE_DAYS * 86400
    assert m["stale"] == sum(1 for name in reports
                             if (live / name).stat().st_mtime < cutoff), (
        f"the aged count is not the mtime census: {m}")


def test_the_ceiling_report_window_is_one_named_constant_whose_value_the_line_prints(rs):
    """#4205 clause 2: exactly one knob, `CEILING_REPORT_MAX_AGE_DAYS = 7`, and the line
    carries its value so `0 deleted` is never a horizon-less zero.

    Three things, and the value is the least of them:
      * the constant is 7 — the horizon the loop's own round dirs (`WORKTREE_DIR_MAX_AGE_DAYS`)
        and the per-session scratch dirs (`SESSION_CWD_MAX_AGE_DAYS`) already hold, which is
        why 7 and not the 30 the byte stores use;
      * the printed label quotes it, so the reader of a zero can see which horizon made it;
      * it is not BORROWED, and the directory is not derived from anything but `DATA_ROOT`.
        A constant read off another store, or a home-joined path, keeps every fixture node
        green while a widening elsewhere doubles this store's life or an `--apply` reaches
        outside the root `resolve_data_root` decided — the two failure modes store 22's
        horizon node names for its own store, and the reason both lines are pinned here too.
    """
    assert rs.CEILING_REPORT_MAX_AGE_DAYS == 7, rs.CEILING_REPORT_MAX_AGE_DAYS
    src = _SCRIPT.read_text(encoding="utf-8")
    assert "CEILING_REPORT_MAX_AGE_DAYS = 7" in src, (
        "the horizon is not set by that exact assignment, so there is not one knob to widen")
    assert "CEILING_REPORT_MAX_AGE_DAYS = _" not in src, (
        "the horizon became a borrowed constant, so another store's window now decides this "
        "one's")
    assert ("CEILING_REPORT_DIR = DATA_ROOT / _CEILING_MODULE.REPORT_DIR.relative_to("
            in src), (
            "the report dir is no longer DATA_ROOT-anchored, so the root an `--apply` "
            "unlinks files in is not the root `resolve_data_root` decided but whatever "
            "root the writer module happened to import into")
    assert "CEILING_REPORT_DIR = _CEILING_MODULE.REPORT_DIR\n" not in src, (
        "the store points at the writer's own absolute REPORT_DIR, which is the same "
        "mistake the unredirected-paths guard exists to catch")

    p = rs.sweep_ceiling_reports(False, time.time(), root=Path(rs.CEILING_REPORT_DIR))
    line = rs._ceiling_reports_line(p)
    assert f">{rs.CEILING_REPORT_MAX_AGE_DAYS}d" in line, line
    assert p["horizon_days"] == 7, p


def test_the_ceiling_report_store_counts_the_write_then_replace_residue_apart(rs):
    """#4205 clause 3's census half: a `.report.tmp` is a named class with its own numbers on
    the line, never a rounding error inside the `.report` count.

    `_write_report` builds `report.with_suffix(suffix + ".tmp")` and then `tmp.replace(report)`
    (`_resource_ceiling.py:601-612`), so a crash between the two leaves a name that
    `CEILING_REPORT_GLOB` cannot match and that the writer never renames or unlinks again. The
    live directory holds exactly one today — `lloyd-bash-ceiling-60855-e6aeb67d.report.tmp`,
    392 B, 2026-10-30, 17 days old when #4205 triaged it — and that single file is the whole
    argument for a store that bounds `*.report` only to re-file itself in six months.
    """
    _ceiling_report(rs, "lloyd-bash-ceiling-5001-dddd4444.report", days=8)
    tmp = _ceiling_report(rs, "lloyd-bash-ceiling-60855-e6aeb67d.report.tmp", days=17)
    root = Path(rs.CEILING_REPORT_DIR)

    dry = rs.sweep_ceiling_reports(False, time.time(), root=root)
    line = rs._ceiling_reports_line(dry)
    assert dry["files"] == 1, f"the tmp file leaked into the report count: {dry}"
    assert dry["stale"] == 1, dry
    assert dry["tmp_files"] == 1 and dry["tmp_stale"] == 1, dry
    assert dry["tmp_bytes"] == tmp.stat().st_size, dry
    assert "write-then-replace residue" in line, line
    assert "1 would delete" in line.split(";", 1)[1], line

    # And the residue printed when it is the ONLY thing there: "120 reports and 0 tmp" and
    # "120 reports and 1 tmp" are two states of the leak, and a line that folded the second
    # into the first would report it as the first.
    aged_report = root / "lloyd-bash-ceiling-5001-dddd4444.report"
    aged_report.unlink()
    only = _ceiling_report(rs, "lloyd-bash-ceiling-7007-eeee5555.report.tmp", days=30)
    bare = rs.sweep_ceiling_reports(True, time.time(), root=root)
    bare_line = rs._ceiling_reports_line(bare)
    assert bare["files"] == 0 and bare["tmp_deleted"] == 2, bare
    assert "write-then-replace residue" in bare_line, bare_line
    assert not only.exists() and not tmp.exists(), "aged residue survived --apply"


def test_a_symlink_at_either_ceiling_report_name_is_held_and_never_followed(rs):
    """#4205 clause 3's safety half, on store 7's rule: a symlink carrying `*.report` or
    `.report.tmp` is counted as held, and no path through this store follows or removes it.

    Both name classes get a link, because the store globs both and a hold enforced on one
    pattern is the shape of the bug this clause is written against. The links point at a file
    OUTSIDE the store, so a `resolve()`-then-`unlink()` path would delete a file this sweep has
    no claim on, and a bare `unlink()` of the link would destroy the link itself — which is
    what an operator's `ln -s` of a mounted capture exists to be.
    """
    root = Path(rs.CEILING_REPORT_DIR)
    target = root.parent / "not-in-the-store.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("keep me", encoding="utf-8")
    root.mkdir(parents=True, exist_ok=True)
    names = ("lloyd-bash-ceiling-9001-ffff6666.report",
             "lloyd-bash-ceiling-9002-ffff7777.report.tmp")
    for name in names:
        link = root / name
        if link.is_symlink() or link.exists():
            link.unlink()
        link.symlink_to(target)
    _ceiling_report(rs, "lloyd-bash-ceiling-9003-ffff8888.report", days=40)

    dry = rs.sweep_ceiling_reports(False, time.time(), root=root)
    line = rs._ceiling_reports_line(dry)
    assert dry["held_link"] == 2, f"the two held links: {dry}"
    assert dry["files"] == 2 and dry["tmp_files"] == 1, dry
    assert dry["stale"] == 1, f"a symlink was aged as if it were a file: {dry}"
    assert dry["tmp_stale"] == 0, f"the tmp symlink was aged: {dry}"
    assert "symlink held (never followed)" in line, line

    run = rs.sweep_ceiling_reports(True, time.time(), root=root)
    assert run["deleted"] == 1 and run["held_link"] == 2, run
    for name in names:
        assert (root / name).is_symlink(), f"--apply removed the held symlink {name}"
    assert target.read_text(encoding="utf-8") == "keep me", (
        "the sweep deleted through a symlink it was told to hold")


def test_an_absent_ceiling_report_directory_reports_itself_and_is_never_created(rs,
                                                                               monkeypatch,
                                                                               capsys):
    """#4205 clause 4's first node, store 22's and store 25's shape: an absent store is a fact
    the line states, and the sweep does nothing about it.

    `CeilingUnit.__init__` lays the directory itself (`_resource_ceiling.py:734`), so a box
    that has never finished a Bash call under this build has no such path; creating one from a
    reaper would both report that box as one whose calls left nothing, and hand the next spawn
    a directory a different owner made. Both routes are pinned because #2354's bug shipped
    exactly that way — the arm's own unit test passed on an absent path while `main()` still
    reached a helper that called `mkdir(parents=True)` — so the second half of this node goes
    through `main()` with the store pointed at a path that does not exist.
    """
    absent = Path(rs.CEILING_REPORT_DIR).parent / "never-made-ceiling"
    if absent.exists():
        shutil.rmtree(absent)
    p = rs.sweep_ceiling_reports(True, time.time(), root=absent)
    assert p["present"] is False and p["files"] == 0, p
    assert not absent.exists(), "the store CREATED the directory it was reporting as absent"

    line = rs._ceiling_reports_line(p)
    assert "no ceiling report dir yet" in line, line
    assert "0 deleted" not in line and "would delete" not in line, (
        f"an absent store reported a measured zero instead of its absence: {line}")

    monkeypatch.setattr(rs, "CEILING_REPORT_DIR", absent)
    out = _dry_run_report(rs, monkeypatch, capsys)
    printed = [ln for ln in _store_report_lines(out)
               if ln.split(":")[0].strip().startswith("ceiling report files")]
    assert len(printed) == 1, f"main() printed {len(printed)} ceiling report lines: {printed}"
    assert "no ceiling report dir yet" in printed[0], printed[0]
    assert not absent.exists(), (
        "main() created the store directory it had just reported as absent — #2354's bug, "
        "which only the whole-sweep route can catch")


def test_a_non_directory_at_the_ceiling_report_path_is_held_not_walked(rs):
    """#4205 clause 4's second node: an entry of the wrong type at the store path is named,
    held, and never walked — the node store 22 has for its captures.

    The realistic shapes are a `ceiling -> /some/mount` symlink or a regular file a manual
    move left behind, and either way the answer is the same: say so on the line and keep
    going. The alternative is a `NotADirectoryError` rising out of the arm and taking the whole
    report with it at the point where an operator is reading a delete list, or — worse — a
    silent zero that reads as a bounded store.
    """
    path = Path(rs.CEILING_REPORT_DIR)
    if path.is_dir():
        shutil.rmtree(path)
    elif path.is_symlink() or path.exists():
        path.unlink()
    path.write_text("not a directory", encoding="utf-8")

    p = rs.sweep_ceiling_reports(True, time.time(), root=path)
    line = rs._ceiling_reports_line(p)
    assert p["not_a_dir"] == path.name, p
    assert p["present"] is False and p["files"] == 0, p
    assert "REFUSED" in line and "nothing walked" in line, line
    assert path.is_file() and path.read_text(encoding="utf-8") == "not a directory", (
        "the sweep removed or overwrote an entry that is not its store")


def test_the_ceiling_report_store_prints_last_and_survives_the_refusal(rs, _store_report,
                                                                       monkeypatch, capsys):
    """#4205 clause 5's report-half: the 29th line, printed LAST, in both kinds of run, with
    items 1-28 unmoved.

    Appended rather than inserted because task 79's numbered enumeration is matched to these
    lines POSITIONALLY — every one of items 1-28 keeps the rule it already names, which is
    #2862's reason, inherited through #2924, #3188, #3209, #3379, #3499, #3789, #3951 and
    #4060. And it prints outside the production-checkout refusal because it is a DATA_ROOT
    store that deletes: `resolve_data_root` has already decided which tree an `--apply` may
    reach (#1415), and the guard exists to stop a gate worktree deleting a live checkout's
    refs, which a directory of unread per-call reports is not. A sweep that only ever ran from
    a gate would otherwise leave the residue unbounded — which is precisely how this directory
    reached 631 files under a loop that gates nightly.
    """
    _ceiling_report(rs, "lloyd-bash-ceiling-8111-aaaa9999.report", days=30)
    report = _store_report_lines(_dry_run_report(rs, monkeypatch, capsys))
    assert len(report) == 33, f"a production run prints 33 store lines: {report}"
    assert report[-(5)].split(":")[0].strip().startswith("ceiling report files"), report[-(5)]
    assert f">{rs.CEILING_REPORT_MAX_AGE_DAYS}d" in report[-(5)], report[-(5)]
    assert [ln.split(":")[0].strip() for ln in report[:-1]] == \
        [ln.split(":")[0].strip() for ln in _store_report[:-1]], (
        "appending the 29th line moved one of items 1-28, which task 79's enumeration is "
        "matched to by index")

    refused = _store_report_lines(_dry_run_report(rs, monkeypatch, capsys, refused=True))
    assert len(refused) == 30, f"a refused run prints thirty store lines: {refused}"
    assert refused[-(5)].split(":")[0].strip().startswith("ceiling report files"), refused[-(5)]
def test_the_report_the_writer_actually_writes_is_the_file_this_store_reclaims(rs, tmp_path):
    """#4205: the process boundary the store exists to sit on, crossed for real.

    Every other node here plants file names as literals, which proves only that the sweep
    agrees with itself. This bound depends on agreeing with a DIFFERENT process: the MCP
    server writes `REPORT_DIR / f"{unit}.report"` and `_write_report` composes its scratch
    name with `with_suffix(suffix + ".tmp")`, in a module this diff never runs. So this node
    imports that module, calls its REAL writer, and asks the store to reap what came out —
    layout, report name and tmp name all have to survive the trip.

    The failure this pins is the quiet one. If the writer ever renames its unit prefix or
    moves its directory, a store holding a restated literal keeps printing
    `no ceiling report dir yet` (absent) or `0 of 0` (empty) over a directory filling up: a
    bound that reports success while bounding nothing, which is the one outcome this suite
    treats as worse than a red line. The store therefore derives both names and the layout
    from that module's own constants, and this node is what says the derivation still lands
    on files the writer really made.
    """
    import fnmatch

    import agent_mcp._resource_ceiling as ceil

    # The layout, read off the writer rather than repeated: `<root>/_pipeline/ceiling`.
    # The writer's layout, read off the writer: `<root>/_pipeline/ceiling`. The store's OWN
    # path is deliberately not compared to it here — the `rs` fixture has already redirected
    # that attribute into a single-segment directory, and asserting a redirect equals this
    # layout would be comparing two different things. What is pinned is the behavioural seam
    # below: a file the writer's code writes AT THIS LAYOUT under a fresh root is a file the
    # store reclaims when pointed at that root.
    layout = ceil.REPORT_DIR.relative_to(ceil._DATA_ROOT)
    assert layout.parts == ("_pipeline", "ceiling"), layout
    assert rs.CEILING_REPORT_GLOB == f"{ceil.UNIT_PREFIX}-*.report", (
        "the store restates a report name instead of composing it from the writer's prefix")
    assert rs.CEILING_REPORT_TMP_GLOB == f"{ceil.UNIT_PREFIX}-*.report.tmp", (
        "the store restates the residue name instead of composing it from the writer's prefix")

    root = tmp_path / layout
    root.mkdir(parents=True)
    unit = f"{ceil.UNIT_PREFIX}-{os.getpid()}-deadbeef"
    report = root / f"{unit}.report"
    ceil._write_report(report, {"rc": "0", "mem_peak": "4096", "pids_peak": "3"})
    assert report.is_file(), "the writer did not produce a report where the store looks"
    # The crash half: `_write_report` renames its scratch file away on success, so the
    # residue class is reproduced by leaving that same name in place unreaped.
    residue = report.with_suffix(report.suffix + ".tmp")
    residue.write_text("rc=1\n", encoding="utf-8")
    assert fnmatch.fnmatch(residue.name, rs.CEILING_REPORT_TMP_GLOB), residue.name
    assert not fnmatch.fnmatch(residue.name, rs.CEILING_REPORT_GLOB), (
        "the report glob matches the residue name too, so one file would count twice")

    aged = time.time() - (rs.CEILING_REPORT_MAX_AGE_DAYS + 1) * 86400
    os.utime(report, (aged, aged))
    os.utime(residue, (aged, aged))

    dry = rs.sweep_ceiling_reports(False, time.time(), root=root)
    assert (dry["files"], dry["stale"], dry["tmp_files"], dry["tmp_stale"]) == (1, 1, 1, 1), dry
    assert dry["deleted"] == 0 and report.is_file() and residue.is_file(), dry

    ran = rs.sweep_ceiling_reports(True, time.time(), root=root)
    assert ran["deleted"] == 1 and ran["tmp_deleted"] == 1, ran
    assert not report.exists() and not residue.exists(), (
        "the store could not reclaim a file its own writer wrote")

# ─────────────── #4206: the fact write-gate's decision journal ────────────────
# `agent_mcp/fact_write_gate.py::log_decision` appends one row per ASKED fact write with
# `FACT_WRITE_GATE_LOG.parent.mkdir(...)` then `open(FACT_WRITE_GATE_LOG, "a")`, and cuts
# nothing: `git grep -nE 'RETENTION|MAX_|unlink|truncate|rotate|prune|archive|gz' --
# agent_mcp/fact_write_gate.py` exits 1. Nothing else bounded the file either — this sweep
# had no store for it and `scripts/backup/backup-graph.sh:22-25` tars named files only — so
# it reached 86,197,460 bytes / 86,706 rows across 52 dated days (#4206's triage measure of
# 2026-11-17). Store 30 folds it, and every rule pinned below is store 14's (#2225) or
# store 26's (#3789) applied to a fourth file, because the shape that lost a row in one of
# those stores loses one here too.

def _wfg_stamp(seconds: float) -> str:
    """The `ts` `log_decision` writes: UTC ISO with an explicit offset, whole seconds."""
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(seconds))


def _wfg_row(now: float, days_ago: float, verdict: str = "add") -> bytes:
    """One journal row WITHOUT its newline, in the writer's own field order. The default
    verdict is `add` so a fold test is not also a test of the update-verdict floor (which
    holds `"verdict": "update"` rows back by the pin `config.yaml` names); the floor's own
    nodes plant update rows by name. Line endings belong to the file, not the row: an archive's
    gunzipped `splitlines()` and the live file's `splitlines()` both drop them, so a helper
    that baked one in could only ever compare against one of the two."""
    return json.dumps({
        "ts": _wfg_stamp(now - days_ago * 86400), "mode": "noop", "applied": False,
        "entity": f"entity-{int(days_ago)}", "category": "state",
        "fact": f"the fact written {int(days_ago)} days ago", "source_doc": "",
        "asked": True, "verdict": verdict, "confidence": 0.42}).encode("utf-8")


def _wfg_undated_row() -> bytes:
    """A row with no `ts` at all — the class whose age cannot be read, so it cannot be folded."""
    return json.dumps({"mode": "noop", "applied": False, "entity": "no-ts",
                       "category": "state", "fact": "a row with no stamp",
                       "asked": True, "verdict": "update"}).encode("utf-8")


def _wfg_plant(rs, *rows: bytes, journal: Path | None = None) -> Path:
    """Write `rows` to the fixture's journal, one per line as the writer appends them, and
    hand back the path."""
    target = Path(rs.FACT_WRITE_GATE_JOURNAL) if journal is None else Path(journal)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"".join(r + b"\n" for r in rows))
    return target


def _wfg_archives(journal: Path) -> list[Path]:
    return sorted(journal.parent.glob(f"{_wfg_module_prefix}*.jsonl.gz"))


_wfg_module_prefix = "fact-write-gate-archive-"


def _wgz_lines(path: Path) -> list[bytes]:
    with gzip.open(path, "rb") as fh:
        return fh.read().splitlines()


def test_the_write_gate_store_folds_aged_rows_into_month_gzips_and_keeps_the_newest(rs):
    """#4206 clauses 1 and 3: the fold ages on the ROW's `ts`, files by that stamp's UTC
    month, and gives every archived byte back out of the gzip it went into.

    The month buckets are deliberate: rows at 400, 100 and 70 days ago fall in three
    different months, so a fold that filed every aged row under the month it RAN would put
    all three in one gzip and this node would see one archive where three belong. That is
    store 26's reason for the same shape — "open September's archive" has to mean something.

    The two recoveries pinned here are the store's whole claim: `archived` is not a delete
    wearing a word, because the bytes come back byte-for-byte (`splitlines()` of the gunzipped
    month file, compared to the planted row bytes, not to a re-serialised copy), and the live
    journal still exists after the fold and still holds its newest row. The newest-row hold is
    store 19's rule for a store measured against `now`: a window that excluded it would empty
    the file on a box whose gate has not been asked in months, and the one row that says the
    capability is wired up at all is that row.
    """
    now = time.time()
    aged = [_wfg_row(now, 400.0), _wfg_row(now, 100.0), _wfg_row(now, 70.0)]
    young = [_wfg_row(now, 10.0), _wfg_row(now, 1.0)]
    journal = _wfg_plant(rs, *aged, *young)
    planted = list(aged) + list(young)

    out = rs.sweep_fact_write_gate(True, now, journal=journal)
    assert out["refused"] is None, out
    assert out["moved"] == 3 and out["archived"] == 3, out
    assert out["after"] < out["before"], f"the live file did not shrink: {out}"

    months = {time.strftime("%Y%m", time.gmtime(now - d * 86400)) for d in (400.0, 100.0, 70.0)}
    got = [p.name.removesuffix(".jsonl.gz").removeprefix(
        rs.FACT_WRITE_GATE_ARCHIVE_PREFIX) for p in _wfg_archives(journal)]
    assert set(got) == months, (
        f"the archives are bucketed by {sorted(got)}, not by the UTC months of the rows' "
        f"own stamps {sorted(months)}: {got}")

    recovered: list[bytes] = []
    for path in _wfg_archives(journal):
        recovered += _wgz_lines(path)
    assert sorted(recovered) == sorted(aged), (
        "an archived row did not come back byte-for-byte out of its month gzip")
    assert journal.is_file(), "the fold unlinked the live journal"
    live = journal.read_bytes().splitlines()
    assert sorted(live) == sorted(young), (
        f"the live journal holds {len(live)} rows after the fold, not the {len(young)} "
        "inside the window plus the newest row")
    assert young[-1] in live, "the newest row was archived, so an idle box loses its only row"
    assert sorted(recovered + live) == sorted(planted), "a row was lost between the two files"


def test_the_write_gate_store_ages_on_the_row_stamp_and_never_on_the_journal_mtime(rs):
    """#4206 clause 1, the rule store 13 argues for and #2225 lost a store over.

    The journal's mtime is pushed 400 days into the past while every row's own `ts` sits
    inside the window. An mtime-windowed fold would archive the whole file here and print a
    clean sweep — which is precisely the failure mode on an APPEND-ONLY file, where the mtime
    is by definition the newest write and so is never older than any row. The fold must read
    the stamps, find nothing past the horizon, and report zero.
    """
    now = time.time()
    journal = _wfg_plant(rs, _wfg_row(now, 2.0), _wfg_row(now, 1.0))
    old = now - 400 * 86400
    os.utime(journal, (old, old))
    assert journal.stat().st_mtime < now - 300 * 86400, "the fixture did not age the file"
    before = journal.read_bytes()

    dry = rs.sweep_fact_write_gate(False, now, journal=journal)
    assert dry["moved"] == 0, f"an mtime-windowed fold: {dry}"
    assert _wfg_archives(journal) == [], "a dry run wrote an archive"

    ran = rs.sweep_fact_write_gate(True, now, journal=journal)
    assert ran["moved"] == 0 and ran["archived"] == 0, ran
    assert journal.read_bytes() == before, "the fold rewrote rows whose stamps are inside it"
    assert _wfg_archives(journal) == [], "an apply folded rows the window does not cover"


def test_the_write_gate_journal_path_is_a_data_root_constant_the_fixture_redirects(
        rs, tmp_path):
    """#4206 clause 2: the constant joins from `DATA_ROOT`, redirects into a fixture, and the
    file still imports no `app.paths`.

    Three things a passing fold test cannot show. That the store's path is the FIXTURE's — a
    node that ran against `app.paths.FACT_WRITE_GATE_LOG` would fold the live 86 MB journal
    while claiming to test a fold (#1010: this is how a test about deleting a tree deleted
    it). That the unredirected default lands at the same RELATIVE place `app/paths.py:334`
    puts the writer's log — pinned as the relative join from each module's own root and never
    as an absolute, because the absolute is the thing that differs between a checkout and a
    round's worktree, which is the whole #1415 lesson. And that this file imports
    `app.data_root` and not `app.paths`: `app.paths` drags the package in and needs the
    project venv, which cron, task #79 and an `sh -c` child do not have.
    """
    assert rs.FACT_WRITE_GATE_JOURNAL == (
        tmp_path / "vault-derived" / "fact-write-gate.jsonl"), rs.FACT_WRITE_GATE_JOURNAL
    assert rs.FACT_WRITE_GATE_JOURNAL.is_relative_to(tmp_path), rs.FACT_WRITE_GATE_JOURNAL

    spec = importlib.util.spec_from_file_location("wfg_unredirected", _SCRIPT)
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    relative = Path("_pipeline/vault-derived/fact-write-gate.jsonl")
    assert fresh.FACT_WRITE_GATE_RELATIVE == "_pipeline/vault-derived/fact-write-gate.jsonl", (
        fresh.FACT_WRITE_GATE_RELATIVE)
    assert fresh.FACT_WRITE_GATE_JOURNAL == fresh.DATA_ROOT / fresh.FACT_WRITE_GATE_RELATIVE, (
        "the journal no longer joins from the constant that names the relative tail")
    assert fresh.FACT_WRITE_GATE_JOURNAL.relative_to(fresh.DATA_ROOT) == relative, (
        fresh.FACT_WRITE_GATE_JOURNAL)
    # The writer's side of the same join, read BY LINE NUMBER out of the tree these tests run
    # in. `app/paths.py:334` is the line this store's comment points at, and a moved line is
    # the failure the pin exists to catch: a join that drifts elsewhere puts the sweep's fold
    # and the gate's writer on two different files, and every fold then archives nothing while
    # reporting a number.
    line334 = (_SWEEP_TREE / "app" / "paths.py").read_text(
        encoding="utf-8").splitlines()[333].strip()
    assert line334 == 'FACT_WRITE_GATE_LOG = VAULT_KG_DB.parent / "fact-write-gate.jsonl"', (
        f"app/paths.py:334 is no longer the join this store agrees with: {line334!r}")
    # ...and the two joins are the same tail from two different roots, env-immune:
    # `VAULT_KG_DB_DEFAULT` is app.paths' built-in store location, so a box with
    # `LLOYD_KG_DB` pointed elsewhere still agrees.
    assert (paths.VAULT_KG_DB_DEFAULT.parent / "fact-write-gate.jsonl"
            ).relative_to(paths.DATA_ROOT) == relative, paths.VAULT_KG_DB_DEFAULT
    assert paths.FACT_WRITE_GATE_LOG.relative_to(
        paths.VAULT_KG_DB.parent) == Path("fact-write-gate.jsonl")
    assert fresh.FACT_WRITE_GATE_ARCHIVE_AGE_DAYS == 30
    assert fresh.FACT_WRITE_GATE_ARCHIVE_PREFIX == "fact-write-gate-archive-"

    source = _SCRIPT.read_text(encoding="utf-8")
    assert re.search(r"^\s*(from|import)\s+app\.paths", source, re.MULTILINE) is None, (
        "the sweep gained an `app.paths` import, which is unimportable for the cron, task #79 "
        "and `sh -c` callers this script documents at its top")
    assert "app.data_root" in source, "the stdlib-only resolver this file does use went away"


def test_a_write_gate_row_appended_during_the_fold_is_grafted_not_renamed_away(rs):
    """#4206 clause 3, #1975's race on a fourth file.

    `log_decision` holds no lock across its `open("a")`, so a decision can land while the
    fold is gzipping candidates. The rewrite therefore goes through `_rewrite_live_ledger`,
    which grafts everything appended since the snapshot and renames only once the file has
    held still — `os.replace` of a stale snapshot would silently delete a row that arrived
    after it. The append is planted on the helper's own attempt hook, the one seam production
    never passes, and the row has to be IN the live file afterwards.
    """
    now = time.time()
    aged = [_wfg_row(now, 95.0), _wfg_row(now, 80.0), _wfg_row(now, 47.0)]
    young = _wfg_row(now, 3.0)
    journal = _wfg_plant(rs, *aged, young)
    during = _wfg_row(now, 0.01, verdict="noop")

    def land_during_the_fold(attempt: int) -> None:
        if attempt == 0:
            # The writer's own append: `open(path, "a")`, then one line. The terminator belongs
            # to this call exactly as it does in `log_decision`, because the store compares RAW
            # lines — a row appended without one would merge into the row ahead of it and the
            # graft would look correct while the journal was corrupt.
            with open(journal, "ab") as fh:
                fh.write(during + b"\n")

    out = rs.sweep_fact_write_gate(True, now, journal=journal,
                                   on_attempt=land_during_the_fold)
    assert out["refused"] is None, out
    live = journal.read_bytes()
    assert during in live, (
        "the row appended mid-fold was renamed out of existence instead of grafted back on")
    assert young in live and journal.is_file(), "the graft lost a row the window kept"
    assert live.endswith(b"\n"), "the rewritten journal lost its trailing newline"


def test_the_write_gate_store_reports_one_line_in_each_of_its_states(rs):
    """#4206 clause 4: the three wordings, the undated count, and the never-create rule.

    `N archived (X -> Y bytes live, Z B out)` under apply, `N would archive` on a dry run,
    `no journal yet` for a store that does not exist — and the last of those is the one a
    fold can get wrong in the direction that reads as health: creating the journal at report
    time would give every later run a file to fold and make the sweep the author of its own
    evidence. `log_decision`'s `mkdir` owns the path; this sweep must leave an absent store
    absent, byte for byte and file for absent file.

    The undated count is a separate clause because an undated row must not be folded: no
    `ts` means no month, and the month key off a stamp the row does not have is what wrote
    #1975's `promotions-archive-None.jsonl.gz`.
    """
    now = time.time()
    absent = Path(rs.FACT_WRITE_GATE_JOURNAL)
    assert not absent.exists(), "the fixture created the store it is meant to report absent"

    line = rs._fact_write_gate_line(rs.sweep_fact_write_gate(True, now))
    assert line.startswith(f"  fact-write-gate rows >{rs.FACT_WRITE_GATE_ARCHIVE_AGE_DAYS}d"
                           ": no journal yet"), line
    assert not absent.exists(), "the sweep created the journal it was reporting absent"
    assert not list(absent.parent.glob("fact-write-gate-archive-*.jsonl.gz")), \
        "a fold of an absent store wrote an archive beside it"

    aged_a, aged_b = _wfg_row(now, 90.0), _wfg_row(now, 60.0)
    journal = _wfg_plant(rs, aged_a, aged_b, _wfg_undated_row(), _wfg_row(now, 2.0))
    planted = journal.read_bytes()
    # The bracket's archive count is read off the planted stamps, never hard-coded: two rows
    # 30 days apart land in ONE UTC month or TWO depending on where in the calendar `now` sits,
    # and a literal here would go red on the first of the month for a store that is correct.
    # What the bracket must never do is report a number the directory does not hold.
    expected_archives = len({json.loads(r)["ts"][:7] for r in (aged_a, aged_b)})

    dry = rs._fact_write_gate_line(rs.sweep_fact_write_gate(False, now, journal=journal))
    assert " 2 would archive (" in dry and " B of it)" in dry, dry
    assert "2 undated row(s) kept" not in dry, "one undated row was counted as two"
    assert "1 undated row(s) kept" in dry, dry
    assert journal.read_bytes() == planted, "the dry run rewrote the journal"

    ran = rs._fact_write_gate_line(rs.sweep_fact_write_gate(True, now, journal=journal))
    assert " 2 archived (" in ran and " bytes live, " in ran and " B out)" in ran, ran
    assert " -> " in ran, f"an apply line without the byte arrow: {ran}"
    assert "1 undated row(s) kept" in ran, ran
    assert f"[{expected_archives} month archive(s), " in ran, (
        f"the bracket must report the {expected_archives} month gzip(s) the planted stamps "
        f"bucket into: {ran}")
    assert ran.split(":")[0].strip() == dry.split(":")[0].strip() == \
        line.split(":")[0].strip(), "the three forms do not share a store label"


def test_the_write_gate_line_is_the_last_store_line_and_survives_the_refusal(
        rs, monkeypatch, capsys, _store_report):
    """#4206 clause 4's second half: the line JOINS the printed census, so every store count
    in this file, in the skill and in task #79's description says thirty.

    Appended, not inserted, for #2862's reason that every later store has inherited: task 79's
    enumeration is matched against the printed lines POSITIONALLY, so items 1-29 keep the rules
    each of them already names. And it prints outside the production-checkout refusal, because
    it is a DATA_ROOT store that archives: `resolve_data_root_for_tree` has already decided
    which root an `--apply` may reach (#1415), and the guard that stops a round's worktree
    deleting a live checkout's refs has nothing to say about a journal under the data root. A
    box whose sweep only ever runs from a gate therefore still bounds it — which is the only
    reason registering the store does anything for a file that had, until now, no bound.
    """
    report = _store_report_lines(_dry_run_report(rs, monkeypatch, capsys))
    assert len(report) == 33, f"a production run prints 33 store lines: {report}"
    assert report[-(4)].split(":")[0].strip().startswith("fact-write-gate rows"), report[-(4)]
    assert f">{rs.FACT_WRITE_GATE_ARCHIVE_AGE_DAYS}d" in report[-(4)], report[-(4)]
    assert [ln.split(":")[0].strip() for ln in report[:-1]] == \
        [ln.split(":")[0].strip() for ln in _store_report[:-1]], (
        "appending the 30th line moved one of items 1-29, which task 79's enumeration "
        f"matches positionally: {report[:2]} vs {_store_report[:2]}")

    monkeypatch.setattr(rs, "automod_rung_refusal", lambda tree=None: _REFUSAL_SENTENCE)
    refused = _store_report_lines(_dry_run_report(rs, monkeypatch, capsys, refused=True))
    assert len(refused) == 30, f"a refused run prints thirty store lines: {refused}"
    assert refused[-(4)].split(":")[0].strip().startswith("fact-write-gate rows"), refused[-(4)]


def test_the_write_gate_window_constant_states_the_floor_under_it():
    """#4206 clause 5's prose half: the window's comment names the number it cannot go under.

    A bare `= 30` here would be re-derived as a wider or narrower window by the next reader,
    and this store's floor is NOT the house style — it is the 402 `'"verdict": "update"'` rows
    `config.yaml`'s `write_gate:` comment pins, which
    `tests/test_fact_write_gate.py::test_the_quoted_supersede_count_is_at_most_what_the_live_log_holds`
    compares against the PRODUCTION journal. Measured 2026-11-17, 155 / 252 / 430 of the 2,079
    live update rows sit inside a 7 / 10 / 14-day window, so a 10-day fold would take that node
    red on the next run and 14 is the first window that clears the pin. The comment has to carry
    that, because the arithmetic is otherwise invisible from a constant.

    Read out of the shipped file's own text, not restated here: a second copy of the numbers in
    the test would pass beside a comment that had lost them, which is the drift this node exists
    for. The numeric half — that the fold at the shipped window really does keep the pinned
    count live — is
    `tests/test_fact_write_gate.py::test_the_fold_keeps_the_pinned_update_count_live_whatever_the_calendar`.
    """
    source = _SCRIPT.read_text(encoding="utf-8")
    at = source.index("FACT_WRITE_GATE_ARCHIVE_AGE_DAYS = 30")
    comment = source[:at]
    block = comment[comment.rindex("#: Archive a write-gate row"):]
    assert "402" in block, "the comment does not name the pinned count the window cannot go under"
    assert "test_the_quoted_supersede_count_is_at_most_what_the_live_log_holds" in block, (
        "the comment does not name the node the floor belongs to")
    for figure in ("155", "252", "430", "1,019", "2,079"):
        assert figure in block, f"the comment lost the measured figure {figure}: {block[:400]}"
    assert "mtime" in block, "the comment no longer says the window is not the file mtime"


def _registered_worktrees_doc() -> str:
    """`_remove_registered_worktrees`'s docstring, read out of the shipped file's AST."""
    import ast
    tree = ast.parse(_SCRIPT.read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "_remove_registered_worktrees")
    return ast.get_docstring(fn) or ""


def test_the_registered_worktree_docstring_cites_remove_worktree_by_symbol_alone():
    """#4057 clauses 1-2. The pointer at `arch_review.py`'s trio names the symbol, no span.

    It was written with the span 1411-1418 beside the symbol on 2026-10-18, true then; two later
    commits moved the function +72 lines, so the span landed inside `commit_doc`. A symbol
    does not rot that way; the operations the trio runs are described in the sentence, so the
    pointer is usable without any number.
    """
    doc = _registered_worktrees_doc()
    cite = "`workers/sources/arch_review.py::remove_worktree`"
    assert cite in doc, f"the docstring no longer cites the trio by symbol: {doc[:400]}"
    assert not re.search(r"remove_worktree:\d+(?:-\d+)?", doc), (
        "a line span is back beside the symbol — the integer that rotted twice")
    flat = " ".join(doc.split())
    assert "git worktree remove --force" in flat, "the first operation is no longer named"
    assert "`rmtree` ONLY if the directory survives that" in flat, (
        "the conditional rmtree is no longer named")
    assert "`git worktree prune`" in flat, "the prune is no longer named"
    assert (flat.index("git worktree remove --force") < flat.index("`rmtree` ONLY if")
            < flat.index("`git worktree prune`")), "the trio is no longer in order"


#: A `path::symbol:<digits>-<digits>` citation in tracked Python: the shape #4057 found
#: rotted. No instrument reads Python for line anchors, so a span written beside a symbol
#: is invisible until a reader follows it into the wrong function.
_SYMBOL_LINE_SPAN = r"::[a-z_]+:[0-9]+-[0-9]+"


def test_no_tracked_python_cites_a_symbol_with_a_line_span():
    """#4057 clause 3. `git grep -nE '::[a-z_]+:[0-9]+-[0-9]+' -- '*.py'` returns nothing.

    Name the symbol (`file.py::func`) or quote the cited lines' text; never a span beside a
    symbol, which the symbol already makes redundant and the next edit above it makes false.
    """
    repo = _SCRIPT.parents[2]
    out = subprocess.run(["git", "grep", "-nE", _SYMBOL_LINE_SPAN, "--", "*.py"],
                         cwd=repo, capture_output=True, text=True)
    assert out.returncode in (0, 1), f"git grep failed: {out.stderr}"
    # This module's own pattern literal is written with character classes, not digits, so
    # it does not match itself; any hit is a real citation.
    assert out.stdout == "", (
        "tracked Python cites a symbol with a line span; name the symbol alone:\n"
        + out.stdout)


# ───── #4206 clause 5: the update-verdict floor is derived from config.yaml and held ─────
# The 30-day window kept `config.yaml`'s pinned `"verdict": "update"` count live only while
# recent update rows outnumbered it — a calendar race. The fold now parses the pin at run time
# and keeps the newest `pin + FACT_WRITE_GATE_PIN_MARGIN` update rows whatever their age.

def _wfg_pin_config(tmp_path: Path, pin: int, name: str = "config.yaml") -> Path:
    """A config whose `write_gate:` comment pins `pin` update rows, in the shipped sentence."""
    cfg = tmp_path / name
    cfg.write_text(
        "fact_extraction:\n"
        "  # There is a count to quote and it does\n"
        f"  # not authorize: {pin:,} `\"verdict\": \"update\"` rows in\n"
        "  # `_pipeline/vault-derived/fact-write-gate.jsonl` as of 2026-10-04, every one\n"
        "  # written under `mode: \"noop\"`.\n"
        "  write_gate:\n"
        "    mode: \"noop\"\n", encoding="utf-8")
    return cfg


def test_the_write_gate_fold_holds_the_newest_pin_plus_margin_update_rows(
        rs, tmp_path, monkeypatch):
    """Every row here is past the window, so a calendar-only fold archives all of them but the
    newest. The floor (pin 3 + margin 2 = 5) must keep the five NEWEST aged update rows live,
    archive the older update rows and every aged add row, and say so on the one report line."""
    monkeypatch.setattr(rs, "FACT_WRITE_GATE_PIN_MARGIN", 2)
    cfg = _wfg_pin_config(tmp_path, 3)
    now = time.time()
    updates = [_wfg_row(now, 100.0 - d, verdict="update") for d in range(8)]   # 100..93 d
    adds = [_wfg_row(now, 200.0 - d) for d in range(4)]
    newest = _wfg_row(now, 1.0)
    journal = _wfg_plant(rs, *adds, *updates, newest)
    planted = journal.read_bytes().splitlines()

    out = rs.sweep_fact_write_gate(True, now, journal=journal, pin_config=cfg)
    assert out["refused"] is None, out
    assert (out["pin"], out["update_floor"], out["held_for_pin"]) == (3, 5, 5), out
    live = journal.read_bytes().splitlines()
    live_updates = [ln for ln in live if b'"verdict": "update"' in ln]
    assert live_updates == updates[-5:], (
        "the floor did not keep the five NEWEST aged update rows live")
    assert not any(a in live for a in adds), "an aged add row was held by the update floor"
    assert newest in live
    recovered = [ln for path in _wfg_archives(journal) for ln in _wgz_lines(path)]
    assert sorted(recovered) == sorted(adds + updates[:3]), recovered
    assert sorted(recovered + live) == sorted(planted), "a row was lost between the two files"

    line = rs._fact_write_gate_line(out)
    assert "5 aged update row(s) held for the write_gate pin (floor 5 = 3 + 2)" in line, line


def test_the_write_gate_floor_is_parsed_at_run_time_not_restated(rs, tmp_path, monkeypatch):
    """The same journal folded under two configs keeps two different counts: the number comes
    out of the config the run reads, and the store's code carries no copy of it."""
    monkeypatch.setattr(rs, "FACT_WRITE_GATE_PIN_MARGIN", 1)
    now = time.time()
    rows = [_wfg_row(now, 90.0 - d, verdict="update") for d in range(10)] + [_wfg_row(now, 1.0)]
    kept = {}
    for pin in (2, 6):
        journal = _wfg_plant(rs, *rows, journal=tmp_path / f"pin{pin}" / "fact-write-gate.jsonl")
        out = rs.sweep_fact_write_gate(True, now, journal=journal,
                                       pin_config=_wfg_pin_config(tmp_path, pin, f"c{pin}.yaml"))
        kept[pin] = out["kept_update"]
    assert kept == {2: 3, 6: 7}, kept

    # The shipped default reads the checkout's own config.yaml.
    assert rs.FACT_WRITE_GATE_PIN_CONFIG == _SWEEP_TREE / "config.yaml", rs.FACT_WRITE_GATE_PIN_CONFIG
    assert isinstance(rs._fact_write_gate_pinned_count(), int), "the shipped config pins nothing"

    import ast
    source = _SCRIPT.read_text(encoding="utf-8")
    tree = ast.parse(source)
    for name in ("sweep_fact_write_gate", "_fact_write_gate_pinned_count"):
        fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == name)
        consts = [n.value for n in ast.walk(fn) if isinstance(n, ast.Constant)
                  and isinstance(n.value, int) and not isinstance(n.value, bool)]
        pinned = rs._fact_write_gate_pinned_count()
        assert pinned not in consts, f"{name} restates the pinned count {pinned} as a literal"


def test_an_unreadable_write_gate_pin_holds_every_update_row(rs, tmp_path):
    """A floor the fold cannot read is not a floor of zero: with the config gone every aged
    update row stays live, add rows still fold, and the line names the reason."""
    now = time.time()
    upd = [_wfg_row(now, 80.0, verdict="update"), _wfg_row(now, 70.0, verdict="update")]
    add = _wfg_row(now, 75.0)
    journal = _wfg_plant(rs, upd[0], add, upd[1], _wfg_row(now, 1.0))
    out = rs.sweep_fact_write_gate(True, now, journal=journal,
                                   pin_config=tmp_path / "no-such-config.yaml")
    assert out["pin"] is None and out["held_for_pin"] == 2 and out["moved"] == 1, out
    live = journal.read_bytes().splitlines()
    assert all(u in live for u in upd) and add not in live, live
    line = rs._fact_write_gate_line(out)
    assert "write_gate pin unreadable in config.yaml: every update row held" in line, line


@pytest.fixture()
def vault_root(rs, tmp_path) -> Path:
    """Store 18's root in the fixture tree, so a node can name what lives BESIDE a store.

    Both `vault-derived` stores are redirected here — `FACTS_QUARANTINE_ROOT` by the
    `_FACT_PATH_REDIRECTS` table and `FACTS_SNAPSHOT_ROOT` by its own entry — and a node
    about the reach of one of them has to be able to seed the other tenant of the directory:
    the live `facts/` tree, a quarantine run, the `kg-quarantine-*.sqlite` sibling. With the
    real path, every one of those assertions would be about `~/lloyd-data`.
    """
    root = tmp_path / "vault-derived"
    root.mkdir(exist_ok=True)
    return root


# ---------------------------------------------------------------------------
# The `facts-snapshot-*` undo trees — the 31st store, the other tenant of the
# root store 18 walks (#4592).
#
# `skills/retag-untagged-facts/SKILL.md` Step 1 takes a `cp -al` snapshot of the whole
# `facts/` tree before it writes a byte, and Step 4 keeps the newest 7 — but Step 4 is a
# shell line inside that SKILL.md and NOT in its python script, and the task that would run
# it (#98) is parked under Alan's 2026-10-17 spent ruling with zero rows in `workers.db`'s
# `runs` table (`select task_id,count(*) from runs where task_id in ('79','98')` gives
# `79|25` and no row for 98). So the only pruner of this store was prose in a job that has
# never run, while the store is created by whoever performs the attended repair. What that
# left on the box at 2026-11-26: exactly one `facts-snapshot-20261017T143113Z`, 40 days old,
# 229 MB on disk against 126 MB apparent over 41,375 `.md` files, with `git grep -c
# facts-snapshot -- scripts/groundskeeper/retention-sweep.py` reading 0. Every attended
# re-run added another ~230 MB and nothing in the fleet noticed.
#
# The bound is a CONJUNCTION and both halves are load-bearing, which is what the first three
# nodes below measure separately: horizon-only would have deleted the one directory on the
# box on the first applying run (it is past any horizon AND it is the newest snapshot there
# is), and keep-only would let the seventh-newest survive into a decade-old tree that is
# nobody's undo any more. `sweep_pytest_tmpdirs` is this file's one count-bounded store and
# its `overage = sorted(runs)[:len(runs) - PYTEST_TMP_MAX_DIRS]` is the keep-logic precedent;
# N is 7 because `tests/test_autonomy_jobs_doc_claims.py` reads 7 out of the retag skill's own
# command and asserts it, so a second owner with a second number would be the #4480 shape —
# `test_the_retag_skill_still_owns_the_number_seven` pins that the 7 was not edited.
#
# Store 18's guards are carried verbatim because a snapshot tree is the same object and tests
# already exist for the quarantine's: age comes from the RUN TAG and never from mtime; a name
# whose tag is not a parseable UTC instant is held and counted apart rather than aged on a
# guess; an absent root prints `no vault-derived root` and is never created by the walk; a
# symlink is skipped, never followed.
# ---------------------------------------------------------------------------

#: Bytes in each seeded snapshot's payload: exactly 2 KiB, so a report line's byte figure is
#: `n * 2 KiB` with no rounding to reason about.
_SNAP_BYTES = 2048

#: Nine tag-dated snapshots 40 days before `_SNAP_NOW`, in the order the retag skill's own
#: `ls -1d` would sort them: the first is the oldest.
_SNAP_OLD = tuple(f"20261017T1431{i:02d}Z" for i in range(9))

#: Two snapshots inside the 30-day horizon, for the node that measures the horizon half.
_SNAP_FRESH = ("20261120T000000Z", "20261125T000000Z")

#: The instant every node below pretends is "now": the date the item's measurements were taken
#: at. Frozen rather than `time.time()` because the tags above are fixed calendar dates — a
#: real `now` would make the nine 40-day-old snapshots 41 days old tomorrow and slowly move
#: them across a horizon the nodes claim is 30, so the arithmetic each node states would drift
#: out of its own meaning.
_SNAP_NOW = datetime(2026, 11, 26, tzinfo=timezone.utc).timestamp()


def _snap_seed(root: Path, tags, *, size: int = _SNAP_BYTES,
               when: float | None = None) -> list[Path]:
    """One `facts-snapshot-<tag>Z/` per tag, each holding `size` bytes in one file.

    Shaped like `_seed_quarantine_run` so the two tenants of this root are seeded by the same
    kind of helper. `when` sets the directory's own mtime, which exists only so a node can
    prove age does NOT come from it.
    """
    made = []
    for tag in tags:
        d = root / f"facts-snapshot-{tag}"
        (d / "facts" / "Entity").mkdir(parents=True)
        (d / "facts" / "Entity" / "Entity-state.md").write_bytes(b"x" * size)
        if when is not None:
            os.utime(d, (when, when))
        made.append(d)
    return made


def _snap_names(root: Path) -> list[str]:
    return sorted(p.name for p in root.glob("facts-snapshot-*"))


def _snap_line(rs, res) -> str:
    return rs._facts_snapshot_line(res)


def test_nine_old_snapshots_leave_the_newest_seven_and_remove_the_oldest_two(rs):
    """#4592 clause 1: nine tag-dated snapshots 40 days old → the newest 7 stay, the oldest
    2 are removed, and the count says which is which.

    All nine are past the horizon, so the keep rail is the only thing deciding, and `kept`
    equals `kept_newest` — the store's whole keep story in one pair of numbers. The two names
    removed are the two OLDEST tags: an attended retag keeps its seven most recent undo trees
    whatever age they are.
    """
    root = rs.FACTS_SNAPSHOT_ROOT
    _snap_seed(root, _SNAP_OLD)

    dry = rs.sweep_facts_snapshot(False, _SNAP_NOW, root=root)
    assert dry["tag_dated"] == 9 and dry["over_age"] == 9, dry
    assert dry["kept"] == 7 and dry["kept_newest"] == 7, dry
    assert [c["name"] for c in dry["candidates"]] == [
        f"facts-snapshot-{t}" for t in _SNAP_OLD[:2]], [c["name"] for c in dry["candidates"]]
    assert dry["bytes"] == 2 * _SNAP_BYTES and dry["freed"] == 0, dry
    assert _snap_names(root) == sorted(f"facts-snapshot-{t}" for t in _SNAP_OLD), \
        "a dry run deleted"

    gone = rs.sweep_facts_snapshot(True, _SNAP_NOW, root=root)
    assert gone["removed"] == 2 and gone["freed"] == 2 * _SNAP_BYTES, gone
    assert _snap_names(root) == sorted(f"facts-snapshot-{t}" for t in _SNAP_OLD[2:]), \
        _snap_names(root)


def test_a_snapshot_inside_the_horizon_is_never_a_candidate_however_the_count_falls_out(rs):
    """#4592 clause 1's other half: the horizon, measured on its own.

    Eleven snapshots — the nine 40-day-old ones plus two inside the 30-day horizon. The keep
    rail alone would take four (eleven minus seven); the horizon is what holds the two fresh
    ones back, and the four taken are still the four oldest. A future retag burst of eight
    snapshots in a week is the same shape: the fresh ones are nobody's deletion candidate while
    they are the undo tree of a repair that may still be rolled back.
    """
    root = rs.FACTS_SNAPSHOT_ROOT
    _snap_seed(root, _SNAP_OLD + _SNAP_FRESH)

    res = rs.sweep_facts_snapshot(True, _SNAP_NOW, root=root)
    assert res["tag_dated"] == 11 and res["over_age"] == 9, res
    assert res["kept_newest"] == 7 and res["removed"] == 4, res
    assert [c["name"] for c in res["candidates"]] == [
        f"facts-snapshot-{t}" for t in _SNAP_OLD[:4]], [c["name"] for c in res["candidates"]]
    assert _snap_names(root) == sorted(
        f"facts-snapshot-{t}" for t in _SNAP_OLD[4:] + _SNAP_FRESH), _snap_names(root)


def test_the_first_applying_run_keeps_the_one_directory_already_on_the_box(rs):
    """#4592's pre-flight: eight snapshots ALL past the horizon → exactly one deletion.

    This is the shape of the box today: the single `facts-snapshot-20261017T143113Z` is 40 days
    old, so it is past any horizon the arm could be given, and it is also the newest snapshot
    that exists. Had the arm aged on the horizon alone, the first applying run of task #79 would
    have deleted a month of pre-existing undo content on the very sweep that arrived to bound
    the store — and nothing else would have noticed, because the tree it protects is invisible
    to every other store. Eight seeds stand in for "one or more, all old": seven stay, and the
    one that goes is the OLDEST, which is what makes the existing directory the survivor.
    """
    root = rs.FACTS_SNAPSHOT_ROOT
    _snap_seed(root, _SNAP_OLD[:8])

    res = rs.sweep_facts_snapshot(True, _SNAP_NOW, root=root)
    assert res["tag_dated"] == 8 and res["over_age"] == 8, res
    assert res["kept"] == 7 and res["kept_newest"] == 7, res
    assert res["removed"] == 1, res
    assert _snap_names(root) == sorted(f"facts-snapshot-{t}" for t in _SNAP_OLD[1:8]), \
        _snap_names(root)


def test_the_snapshot_glob_reaches_neither_the_live_tree_nor_the_quarantine_nor_kg(rs):
    """#4592 clause 2: with the live `facts/` tree, store 18's quarantine run, the #2557
    `kg-quarantine-<tag>.sqlite` and `entity-vectors.prev-20260926/` seeded beside old
    snapshots, an APPLY leaves all four present and the live file's BYTES unchanged.

    This root holds four tenants and this arm bounds one of them. A glob widened to `facts-*`
    or written as `*snapshot*` would have reached `facts/` and store 18's run directory, and the
    whole premise of an undo tree is that deleting it is not this arm's decision to make: the
    quarantine is a 90-day store with its own keep-last-200 (#4060) and the kg residue is left
    on #2557 by store 18's own docstring. The live file's bytes are asserted and not just its
    name, because a store that truncates rather than removes is the worse of the two failures.
    """
    root = rs.FACTS_SNAPSHOT_ROOT
    live = root / "facts" / "Entity"
    live.mkdir(parents=True)
    (live / "Entity-state.md").write_bytes(b"entity state bytes\n")
    quarantined = root / "facts-quarantine-20260923T070837Z"
    quarantined.mkdir()
    (quarantined / "held.md").write_bytes(b"held\n")
    (root / "kg-quarantine-20260923T070837Z.sqlite").write_bytes(b"sqlite\n")
    (root / "entity-vectors.prev-20260926").mkdir()
    _snap_seed(root, _SNAP_OLD)

    res = rs.sweep_facts_snapshot(True, _SNAP_NOW, root=root)
    assert res["removed"] == 2 and res["tag_dated"] == 9, res
    assert (live / "Entity-state.md").read_bytes() == b"entity state bytes\n"
    assert (quarantined / "held.md").is_file(), "store 18's quarantine run was reached"
    assert (root / "kg-quarantine-20260923T070837Z.sqlite").is_file(), \
        "the #2557 sibling was reached"
    assert (root / "entity-vectors.prev-20260926").is_dir(), \
        "the dated .prev rename was reached"
    assert rs.FACTS_SNAPSHOT_GLOB == "facts-snapshot-*", rs.FACTS_SNAPSHOT_GLOB


def test_a_snapshot_with_no_parseable_tag_is_held_and_an_absent_root_is_not_created(rs,
                                                                                    tmp_path):
    """#4592 clause 3: store 18's guards, carried onto this store and measured on it.

    `facts-snapshot-Z` carries no tag and `facts-snapshot-20261399T999999Z` carries a tag that
    is not an instant. Both are touched to 2020-01-01 — older than any horizon on this box — and
    both must survive an APPLY counted apart, because a directory whose name cannot say when it
    was taken is exactly the case where guessing from mtime would delete real undo content:
    `cp -al` does not preserve the mtime the retag skill puts in the name, so mtime here says
    nothing about when the snapshot was taken.

    The symlink half is store 18's third rule: a link aimed at a tree OUTSIDE this root is
    skipped, never followed, and its target must still exist afterwards — `rmtree` on a linked
    directory would be a delete of someone else's tree, and the thing a snapshot most plausibly
    points at is the live `facts/` tree.

    The absent-root half is the fourth: the line prints `no vault-derived root` and the
    directory stays absent, because a `mkdir` inside a run that is only reporting makes "no
    snapshots" and "nobody has ever retagged" the same report — and store 18's walker refuses to
    do it for the same reason.

    The two held counts are asserted SEPARATELY (`untagged` 1, `unparseable` 1) rather than as
    a sum, because the two names fail differently and a future arm that folded them into one
    bucket would pass a summed assertion while losing the distinction store 18 keeps.
    """
    root = rs.FACTS_SNAPSHOT_ROOT
    ancient = _SNAP_NOW - 3650 * 86_400.0
    held = _snap_seed(root, ["Z", "20261399T999999Z"], when=ancient)
    outside = tmp_path / "someone-elses-tree"
    (outside / "Entity").mkdir(parents=True)
    (outside / "Entity" / "Entity-state.md").write_bytes(b"not mine\n")
    (root / "facts-snapshot-20200101T000000Z").symlink_to(outside)

    res = rs.sweep_facts_snapshot(True, _SNAP_NOW, root=root)
    assert res["untagged"] == 1 and res["unparseable"] == 1, res
    assert res["tag_dated"] == 0 and res["over_age"] == 0, res
    assert res["candidates"] == [] and res["removed"] == 0 and res["freed"] == 0, res
    assert all(d.is_dir() for d in held), [d.name for d in held if not d.is_dir()]
    assert (outside / "Entity" / "Entity-state.md").read_bytes() == b"not mine\n", \
        "a symlinked snapshot was followed"

    absent = tmp_path / "no-such-data-root" / "_pipeline" / "vault-derived"
    assert not absent.exists()
    idle = rs.sweep_facts_snapshot(False, _SNAP_NOW, root=absent)
    assert idle["present"] is False, idle
    assert "no vault-derived root" in _snap_line(rs, idle), _snap_line(rs, idle)
    assert not absent.exists(), "the run created the store it was reporting on"


def test_the_store_prints_exactly_one_line_naming_each_candidate_with_its_bytes(
        rs, monkeypatch, capsys):
    """#4592 clause 4, report half: `main()` grows by exactly ONE store line and it is the
    last, and the directories it is about are named inline with their bytes.

    `main()` is run whole, so the count is the real one: 31 store lines, exactly one of them
    this store's. It is APPENDED rather than inserted beside store 18's quarantine line because
    task #79's numbered enumeration is matched to these lines POSITIONALLY — every item before
    it keeps the rule it already names, which is #2862's reason inherited through #2924, #3188,
    #3209, #3379, #3499, #3789, #3951, #4060, #4205 and #4206, the last of which moved the
    count to 30 the same way. The names and bytes are inline because this is the only store in
    the report measured in hardlink trees: `229 MB` of shared inodes is not inferable from a
    directory count, and the operator deciding whether to widen the keep rail needs to see what
    each candidate is worth.
    """
    _snap_seed(rs.FACTS_SNAPSHOT_ROOT, _SNAP_OLD)
    out = _dry_run_report(rs, monkeypatch, capsys)
    report = _store_report_lines(out)
    assert len(report) == 33, report
    mine = [line for line in report if "facts snapshot dirs" in line]
    assert len(mine) == 1, mine
    assert report[-3] == mine[0], "the #4592 store line is not third-to-last (#4427 and #4674 appended below it)"
    assert mine[0] == (
        "facts snapshot dirs (facts-snapshot-* >30d, keep newest 7): 2 dir(s), 4 KiB "
        "candidate — facts-snapshot-20261017T143100Z 2 KiB/1f, "
        "facts-snapshot-20261017T143101Z 2 KiB/1f; 9 tag-dated, 7 kept, 7 by the keep "
        "rule"), repr(mine[0])


def test_the_store_line_is_word_identical_in_dry_run_and_apply_except_the_tail(rs):
    """#4592 clause 4's second half: dry and apply differ ONLY in `candidate`/`freed`.

    The rule this file states for every byte-bearing store — store 18's own line puts it as
    "word-identical in dry and apply except that freed is 0 B here", and #2585's whole point was
    that an operator who read a dry run and then read the applying run must be able to diff the
    two by eye and see only what was taken. Both lines come from the same `_facts_snapshot_line`
    that `main()` prints, over the same tree, so nothing here is a re-implementation of it.
    """
    root = rs.FACTS_SNAPSHOT_ROOT
    _snap_seed(root, _SNAP_OLD)
    dry = _snap_line(rs, rs.sweep_facts_snapshot(False, _SNAP_NOW, root=root))
    applied = _snap_line(rs, rs.sweep_facts_snapshot(True, _SNAP_NOW, root=root))
    # The two leading spaces belong to the renderer: `_facts_snapshot_line` builds the head
    # with the indent already in it and `main()` prints the string unchanged, exactly as the
    # other 30 stores do — so the indent is part of the store line, which is the thing clause 4
    # asks for ("exactly one new INDENTED store line"), and it is pinned here rather than
    # stripped away. Everything after the verb is the tail the two modes share word for word.
    head = ("  facts snapshot dirs (facts-snapshot-* >30d, keep newest 7): "
            "2 dir(s), 4 KiB ")
    assert dry.startswith(head) and applied.startswith(head), (dry, applied)
    # One comparison, normalising the ONE word the clause licenses the two modes to differ by:
    # head, the inline names-and-bytes, and the trailing counts must be byte-identical. The
    # first cut here asserted `dry.split(" — ")[0] == applied.split(" — ")[0]`, which compared
    # the two heads INCLUDING that word — so it demanded both `…4 KiB candidate` == `…4 KiB
    # freed` (red, always) and it was the only thing in the file claiming to pin the operator
    # diff, which is why an impossible assert is worse than no assert: the clause read as
    # covered while no run of it could pass.
    assert (dry.replace(" KiB candidate — ", " KiB MODE — ")
            == applied.replace(" KiB freed — ", " KiB MODE — ")), (dry, applied)
    assert dry.endswith("9 tag-dated, 7 kept, 7 by the keep rule"), dry
    assert applied.endswith("9 tag-dated, 7 kept, 7 by the keep rule"), applied
    assert dry[len(head):].startswith("candidate — "), dry
    assert applied[len(head):].startswith("freed — "), applied
    # both forms name every candidate with its bytes: a freed line that dropped the
    # names would leave the operator unable to say what the bytes had been
    for tag in _SNAP_OLD[:2]:
        assert tag in dry and tag in applied, (tag, dry, applied)


def test_the_script_row_and_the_shipped_skill_table_each_gained_one_row(rs):
    """#4592 clause 4's third half: the script's numbered row states both constants, and the
    shipped skill's table gained exactly one row naming this store and its glob.

    The script's row lives in the module docstring (the four-column `| glob | bound | policy |`
    table is the SKILL's, and `test_the_skill_table_names_every_store` is what holds it against
    the printed lines), so the two are read here as what they are: a numbered entry that must
    carry `FACTS_SNAPSHOT_MAX_AGE_DAYS = 30` and `FACTS_SNAPSHOT_KEEP = 7` because a row naming
    a constant without its value is how store 18's horizon drifted from 30 to 90 in prose before
    #3986 wrote this file, and a table row that must name `facts-snapshot-*` because that cell is
    what an operator reads as the arm's reach.
    """
    doc = rs.__doc__ or ""
    assert "facts-snapshot-" in doc, "the module docstring gained no row for the store"
    body = " ".join(doc[doc.index("31. "):].split())
    assert "FACTS_SNAPSHOT_MAX_AGE_DAYS = 30" in body, body[:400]
    assert "FACTS_SNAPSHOT_KEEP = 7" in body, body[:400]
    assert "facts-snapshot-" in body, body[:200]

    skill = rs.vault_root() / "skills" / "retention-sweep" / "SKILL.md"
    if not skill.is_file():
        pytest.skip(f"the vault skill is not reachable from here: {skill}")
    text = skill.read_text(encoding="utf-8")
    rows = _skill_table_rows(text)
    assert len(rows) == 33, [k[:60] for k in rows]
    mine = [row for row in rows.values() if "facts-snapshot-*" in row]
    assert len(mine) == 1, mine
    assert "FACTS_SNAPSHOT_MAX_AGE_DAYS" in mine[0] and "FACTS_SNAPSHOT_KEEP" in mine[0], mine[0]
    assert "33 stores" in text and "33 in all" in text, text[:300]


def test_the_retag_skill_still_owns_the_number_seven(rs):
    """#4592 clause 5's other side: the 7 in `skills/retag-untagged-facts/SKILL.md` was NOT
    moved to match this arm.

    That skill states keep-7 in a shell line, and
    `tests/test_autonomy_jobs_doc_claims.py` reads 7 back out of it and asserts it against the
    command's behaviour on a planted tree. Two owners for one policy with two numbers is the
    #4480 shape, so this arm's `FACTS_SNAPSHOT_KEEP` had to be set to 7 rather than the other
    way round, and this node is what stops a later round "harmonising" the two by editing the
    skill.
    """
    skill = rs.vault_root() / "skills" / "retag-untagged-facts" / "SKILL.md"
    if not skill.is_file():
        pytest.skip(f"the vault skill is not reachable from here: {skill}")
    text = skill.read_text(encoding="utf-8")
    assert rs.FACTS_SNAPSHOT_KEEP == 7, rs.FACTS_SNAPSHOT_KEEP
    assert "head -n -7" in text, "the retag skill's own keep-7 prune line changed"


def test_the_snapshot_store_is_bounded_by_the_rules_this_file_states(rs, tmp_path):
    """The arm's own mechanism: the tag regex, the root identity, and what the walker may read.

    Three rules that the behavioural nodes above can only imply:

    * the tag split is in TWO stages, as store 18's is: the pattern accepts the SHAPE
      (`20261017T143113Z` matches, a bare `Z` does not and is counted `untagged`), and the
      instant inside that shape is validated afterwards by `strptime`, which is what rejects
      month 13 / hour 99 as `unparseable`. One stage alone gets this wrong in opposite
      directions — a regex that tried to validate calendar validity would be a hand-written
      calendar, and no second stage at all would age a hand-renamed directory on a shape
      nobody intended;
    * the store and store 18 are the SAME directory, so the root is resolved once and this arm
      cannot be pointed at a lookalike;
    * neither the walker nor its age function reads an mtime. That is the whole reason a
      directory renamed by hand into `facts-snapshot-*` cannot be aged on a guess, and a future
      "just use st_mtime" edit is exactly the edit this node exists to refuse.
    """
    assert rs.FACTS_SNAPSHOT_TAG_RE.match("facts-snapshot-20261017T143113Z"), \
        rs.FACTS_SNAPSHOT_TAG_RE.pattern
    assert rs.FACTS_SNAPSHOT_TAG_RE.match("facts-snapshot-Z") is None, \
        "a name with no tag would be parsed rather than counted untagged"
    dated = tmp_path / "facts-snapshot-20261017T143113Z"
    dated.mkdir()
    assert rs._facts_snapshot_age(dated, _SNAP_NOW)[1] == "tag", "a valid tag must be aged"
    bogus = tmp_path / "facts-snapshot-20261399T999999Z"
    bogus.mkdir()
    age, source = rs._facts_snapshot_age(bogus, _SNAP_NOW)
    assert age is None and source == "unparseable", (age, source)
    shapeless = tmp_path / "facts-snapshot-Z"
    shapeless.mkdir()
    assert rs._facts_snapshot_age(shapeless, _SNAP_NOW)[1] == "untagged"
    (tmp_path / "facts-snapshot-backup.tgz").write_bytes(b"x")
    assert rs.FACTS_SNAPSHOT_ROOT == rs.FACTS_QUARANTINE_ROOT, (
        "the snapshot store is no longer the root store 18 walks")
    source = inspect.getsource(rs.sweep_facts_snapshot) + inspect.getsource(
        rs._facts_snapshot_age)
    assert "st_mtime" not in source and ".st_atime" not in source, source[:200]


# ---------------------------------------------------------------------------
# Store 32 (#4427): `<DATA_ROOT>/tmp/` entries, and the three HELD top-level scratch names.
#
# The data root itself is never a candidate and no top-level name in it is ever unlinked —
# only the ENTRIES of `<DATA_ROOT>/tmp/` are collected, aged on their newest mtime at 24 h,
# and only under --apply. `_scratch`, `scratch` and `_tmp_reviewprobe` are report-only by a
# standing ruling (2026-11-26): each gets a segment on the line every run and nothing under
# them is ever removed. Every node below seeds the fixture's redirected data root
# (`rs.DATA_ROOT_TMP_PARENT` → `tmp_path/data-root`); none of them reads `~/lloyd-data`.
# ---------------------------------------------------------------------------

_DRT_BYTES = 2048


def _drt_main(rs, monkeypatch, capsys, *, apply: bool) -> list[str]:
    """`main()` once over the fixture's stores; its store lines, in printed order."""
    monkeypatch.setattr("sys.argv", ["retention-sweep.py"] + (["--apply"] if apply else []))
    assert rs.main() == 0
    return _store_report_lines(capsys.readouterr().out)


def _drt_line(report: list[str]) -> str:
    mine = [ln for ln in report if ln.startswith("data-root tmp")]
    assert len(mine) == 1, report
    return mine[0]


def _drt_age(path: Path, hours: float) -> None:
    """Backdate `path` and, for a directory, everything under it, without following links."""
    ts = time.time() - hours * 3600
    if path.is_dir() and not path.is_symlink():
        for dirpath, dirnames, filenames in os.walk(path):
            for name in dirnames + filenames:
                os.utime(os.path.join(dirpath, name), (ts, ts), follow_symlinks=False)
    os.utime(path, (ts, ts), follow_symlinks=False)


def _drt_top_names(root: Path) -> list[str]:
    return sorted(p.name for p in root.iterdir())


def test_the_data_root_tmp_line_prints_every_run_and_only_apply_takes_an_aged_entry(
        rs, monkeypatch, capsys):
    """#4427 clause 1: one line for `<DATA_ROOT>/tmp` in dry run AND apply, carrying the
    entry count and the candidate/freed bytes; an entry whose newest mtime is >= 24 h old
    goes only under --apply, and one younger than 24 h survives both modes.

    The aged directory is aged on its NEWEST mtime, so a directory whose own mtime is old
    but which a writer touched an hour ago deep inside is held — that is the case a
    top-directory-mtime rule would collect mid-write.
    """
    tmp = rs.DATA_ROOT_TMP_PARENT / "tmp"
    (tmp / "old-dir" / "deep").mkdir(parents=True)
    (tmp / "old-dir" / "deep" / "f.bin").write_bytes(b"x" * _DRT_BYTES)
    _drt_age(tmp / "old-dir", 48)
    (tmp / "old-file.bin").write_bytes(b"x" * _DRT_BYTES)
    _drt_age(tmp / "old-file.bin", 24 + 1 / 60)
    (tmp / "young-file.bin").write_bytes(b"x" * _DRT_BYTES)
    _drt_age(tmp / "young-file.bin", 23)
    (tmp / "busy-dir").mkdir()
    (tmp / "busy-dir" / "fresh.bin").write_bytes(b"x")
    _drt_age(tmp / "busy-dir", 72)
    os.utime(tmp / "busy-dir" / "fresh.bin", None)     # written just now, deep inside

    dry = _drt_line(_drt_main(rs, monkeypatch, capsys, apply=False))
    assert dry.startswith("data-root tmp (tmp/ entries >24h): of 4 uid-owned entr(ies), "
                          "2 held <24h — 2 would delete, 4 KiB candidate;"), dry
    assert _drt_top_names(tmp) == ["busy-dir", "old-dir", "old-file.bin", "young-file.bin"], \
        "the dry run unlinked something"

    applied = _drt_line(_drt_main(rs, monkeypatch, capsys, apply=True))
    assert applied.startswith("data-root tmp (tmp/ entries >24h): of 4 uid-owned entr(ies), "
                              "2 held <24h — 2 deleted, 4 KiB freed;"), applied
    assert _drt_top_names(tmp) == ["busy-dir", "young-file.bin"], _drt_top_names(tmp)
    assert tmp.is_dir(), "the tmp root itself was removed"


def test_an_absent_data_root_tmp_is_reported_and_never_created(rs, monkeypatch, capsys):
    """#4427 clause 2: an absent `<DATA_ROOT>/tmp` prints as absent, and neither a dry run
    nor --apply creates it — the #2354 rule, and the box's real state as filed."""
    tmp = rs.DATA_ROOT_TMP_PARENT / "tmp"
    assert not tmp.exists()
    for apply in (False, True):
        line = _drt_line(_drt_main(rs, monkeypatch, capsys, apply=apply))
        assert "no tmp/ root (absent, never created here)" in line, line
        assert not tmp.is_dir(), f"apply={apply} created the root it reports on"
        assert not tmp.exists()


def test_the_data_root_and_its_top_level_names_are_never_candidates(rs, monkeypatch, capsys):
    """#4427 clause 3: with aged top-level names in the data root and --apply, none of them
    is unlinked — with `tmp/` missing, with `tmp/` present and empty (the root itself is not
    an entry of itself), and with the tmp name rewritten to the root (`""`, `.`) or above it
    (`..`), where the arm refuses to walk at all."""
    root = rs.DATA_ROOT_TMP_PARENT
    for name in ("recovered", "sessions", "_scratch"):
        (root / name).mkdir()
        (root / name / "x.bin").write_bytes(b"x" * _DRT_BYTES)
    (root / "workers.db?mode=ro").write_bytes(b"")
    for p in list(root.iterdir()):
        _drt_age(p, 24 * 90)
    before = _drt_top_names(root)

    _drt_main(rs, monkeypatch, capsys, apply=True)                 # tmp/ missing
    assert _drt_top_names(root) == before, _drt_top_names(root)

    (root / "tmp").mkdir()
    _drt_age(root / "tmp", 24 * 90)
    line = _drt_line(_drt_main(rs, monkeypatch, capsys, apply=True))   # tmp/ empty
    assert "of 0 uid-owned entr(ies)" in line and "0 deleted" in line, line
    assert _drt_top_names(root) == sorted(before + ["tmp"]), _drt_top_names(root)

    for bad in ("", ".", ".."):
        monkeypatch.setattr(rs, "DATA_ROOT_TMP_NAME", bad)
        res = rs.sweep_data_root_tmp(True, time.time(), parent=root)
        assert res["state"] == "not-a-child" and res["removed"] == 0, (bad, res)
        assert "REFUSED" in rs._data_root_tmp_line(res), rs._data_root_tmp_line(res)
        line = _drt_line(_drt_main(rs, monkeypatch, capsys, apply=True))
        assert "REFUSED: the tmp root is not a direct child of the data root" in line, line
        assert _drt_top_names(root) == sorted(before + ["tmp"]), (bad, _drt_top_names(root))
        assert all((root / n / "x.bin").is_file()
                   for n in ("recovered", "sessions", "_scratch")), bad


def test_a_tmp_symlink_is_held_unfollowed_and_a_foreign_uid_entry_is_not_counted(
        rs, monkeypatch, capsys, tmp_path):
    """#4427 clause 4: inside `<DATA_ROOT>/tmp`, a symlink — to a directory or a file — is
    held, never followed and never removed, and its target's bytes are unchanged; an aged
    directory that CONTAINS a link is removed without the link's target being reached; a
    `tmp` that is itself a symlink is not walked; and an entry owned by another uid is
    neither counted nor removed."""
    tmp = rs.DATA_ROOT_TMP_PARENT / "tmp"
    tmp.mkdir()
    outside = tmp_path / "someone-elses-tree"
    outside.mkdir()
    (outside / "keep.bin").write_bytes(b"not mine\n")
    (tmp / "dir-link").symlink_to(outside)
    (tmp / "file-link").symlink_to(outside / "keep.bin")
    (tmp / "holder").mkdir()
    (tmp / "holder" / "inner-link").symlink_to(outside)
    for p in tmp.iterdir():
        _drt_age(p, 48)
    # A young file, so the never-empty hold (its own node below) does not decide this one.
    (tmp / "young.bin").write_bytes(b"y")

    line = _drt_line(_drt_main(rs, monkeypatch, capsys, apply=True))
    assert "of 4 uid-owned entr(ies), 1 held <24h, 2 symlink(s) held (never followed)" in line, \
        line
    assert "1 deleted" in line, line
    assert (tmp / "dir-link").is_symlink() and (tmp / "file-link").is_symlink()
    assert not (tmp / "holder").exists()
    assert (outside / "keep.bin").read_bytes() == b"not mine\n", "a symlink was followed"

    # `tmp` itself a symlink: held, not walked, its target untouched.
    shutil.rmtree(tmp)
    (outside / "aged.bin").write_bytes(b"x")
    _drt_age(outside / "aged.bin", 48)
    tmp.symlink_to(outside)
    line = _drt_line(_drt_main(rs, monkeypatch, capsys, apply=True))
    assert "tmp/ is a symlink — held, never followed" in line, line
    assert (outside / "aged.bin").is_file() and tmp.is_symlink()

    # Another uid's entry: neither counted nor removed.
    tmp.unlink()
    tmp.mkdir()
    (tmp / "theirs").mkdir()
    (tmp / "theirs" / "f.bin").write_bytes(b"x" * _DRT_BYTES)
    _drt_age(tmp / "theirs", 48)
    real_uid = os.getuid()          # captured BEFORE the patch: `rs.os` IS this `os`
    monkeypatch.setattr(rs.os, "getuid", lambda: real_uid + 1)
    res = rs.sweep_data_root_tmp(True, time.time())
    assert res["entries"] == 0 and res["stale"] == 0 and res["removed"] == 0, res
    assert (tmp / "theirs" / "f.bin").is_file()


def test_the_three_held_names_are_reported_every_run_and_never_collected(
        rs, monkeypatch, capsys):
    """#4427 clause 5: `_scratch`, `scratch` and `_tmp_reviewprobe` each get a segment on the
    line in both modes — file count and oldest mtime, or `absent` — and nothing under them is
    removed by --apply however old. They are report-only by STANDING RULING (2026-11-26),
    not pending a finding, so this node also pins that the held list is exactly those three:
    widening it, or moving one of them into a collected root, is a new ruling."""
    assert rs.DATA_ROOT_HELD_NAMES == ("_scratch", "scratch", "_tmp_reviewprobe")
    root = rs.DATA_ROOT_TMP_PARENT
    (root / "_scratch" / "2878-redcheck" / "obsidian").mkdir(parents=True)
    (root / "_scratch" / "2878-redcheck" / "obsidian" / "a.idx").write_bytes(b"x" * 10)
    (root / "_scratch" / "3021-preapply").mkdir()
    (root / "_scratch" / "3021-preapply" / "b.md").write_bytes(b"y")
    (root / "scratch").mkdir()
    (root / "scratch" / "probe_1149_post.py").write_bytes(b"print(1)\n")
    sept = datetime(2026, 9, 18, 12, tzinfo=timezone.utc).timestamp()
    octo = datetime(2026, 10, 19, 12, tzinfo=timezone.utc).timestamp()
    for p in (root / "_scratch").rglob("*"):
        os.utime(p, (sept, sept))
    os.utime(root / "scratch" / "probe_1149_post.py", (octo, octo))
    # A tmp/ entry beside them, aged, so the apply below really deletes something.
    (root / "tmp").mkdir()
    (root / "tmp" / "gone.bin").write_bytes(b"x")
    _drt_age(root / "tmp" / "gone.bin", 48)
    (root / "tmp" / "young.bin").write_bytes(b"y")       # so the never-empty hold stays out
    held_files = sorted(str(p) for n in ("_scratch", "scratch")
                        for p in (root / n).rglob("*"))

    for apply in (False, True):
        line = _drt_line(_drt_main(rs, monkeypatch, capsys, apply=apply))
        assert line.endswith("; held, never collected: _scratch 2 file(s) oldest 2026-09-18, "
                             "scratch 1 file(s) oldest 2026-10-19, _tmp_reviewprobe absent"), line
        assert sorted(str(p) for n in ("_scratch", "scratch")
                      for p in (root / n).rglob("*")) == held_files, f"apply={apply}"
    assert not (root / "tmp" / "gone.bin").exists(), "the apply collected nothing at all"
    assert not (root / "_tmp_reviewprobe").exists(), "the census created an absent held name"


def test_the_data_root_tmp_store_survives_the_refusal_and_prints_outside_the_loop_rungs(
        rs, monkeypatch, capsys):
    """#4427 clause 5, re-read after #4674: the data-root line prints outside the refusal
    guard — a data-root store, not one of the loop's three rungs — and the module docstring's
    row 32 names the constant that bounds it and the held names. It used to print LAST; #4674
    appended the run-log store behind it, so the claim kept here is the one that still holds:
    the line is in both reports, and a refused run does not lose it."""
    report = _store_report_lines(_dry_run_report(rs, monkeypatch, capsys))
    assert len(report) == 33 and report[-2].startswith("data-root tmp"), report[-2]
    refused = _store_report_lines(_dry_run_report(rs, monkeypatch, capsys, refused=True))
    assert len(refused) == 30 and refused[-2].startswith("data-root tmp"), refused[-2]
    body = " ".join((rs.__doc__ or "")[(rs.__doc__ or "").index("32. "):].split())
    assert "DATA_ROOT_TMP_MAX_AGE_HOURS = 24" in body, body[:300]
    assert "`_scratch`, `scratch`, `_tmp_reviewprobe`" in body, body[:400]
    assert rs.DATA_ROOT_TMP_MAX_AGE_HOURS == 24 and rs.DATA_ROOT_TMP_NAME == "tmp"


def test_the_data_root_tmp_store_never_empties_the_folder_the_guardian_counts(
        rs, monkeypatch, capsys):
    """The guardian's data-root tripwire halts promotions when a top-level folder it counted
    at `TOPDIR_MIN_FILES` (20) or more reads 0 files ("emptied"), and its 24 h lifetime
    excuse cannot cover entries this arm only takes at 24 h — the 2026-11-19 `tmp (77 files)
    vanished` halt in the one shape this store could cause. So when every file under `tmp/`
    is in an aged entry, the NEWEST file-bearing aged entry is held: 25 aged files go down
    to 1, never to 0, and a second apply over that one file takes nothing.
    """
    tmp = rs.DATA_ROOT_TMP_PARENT / "tmp"
    tmp.mkdir()
    for i in range(25):
        (tmp / f"f{i:02d}.bin").write_bytes(b"x" * _DRT_BYTES)
        _drt_age(tmp / f"f{i:02d}.bin", 48 + i)          # f00 is the newest
    (tmp / "empty-dir").mkdir()
    _drt_age(tmp / "empty-dir", 30)                       # newest of all, but holds no file

    line = _drt_line(_drt_main(rs, monkeypatch, capsys, apply=True))
    assert "1 aged entry held so tmp/ is never emptied" in line, line
    assert "25 deleted" in line, line                    # 24 files + the empty dir
    assert _drt_top_names(tmp) == ["f00.bin"], _drt_top_names(tmp)

    line = _drt_line(_drt_main(rs, monkeypatch, capsys, apply=True))
    assert "0 deleted" in line and "never emptied" in line, line
    assert (tmp / "f00.bin").is_file()


# ---------------------------------------------------------------------------
# Store 33 (#4674): the data pipeline's Step 1 run logs.
#
# `skills/autonomy-data-pipeline/step1-fact-extraction.md` opens one log per extraction run into
# `$LLOYD_DATA/_pipeline/run-logs/` and `post-flight.md` hands that path to
# `data_pipeline_watermark.py --last-log`, so the watermark has always been a durable citation of
# a file nothing retired. Every node below runs through the module's own store rung and `main()`
# over the fixture's redirected `PIPELINE_RUN_LOGS_DIR` (`tmp_path/run-logs`) and
# `AUTONOMY_WATERMARKS_PATH` (`tmp_path/autonomy-watermarks.json`); none of them reads
# `~/lloyd-data`.
# ---------------------------------------------------------------------------

_PRL_BYTES = 1024
_PRL_LABEL = "pipeline run logs (run-logs/data-pipeline-run-* >30d)"


def _prl_log(rs, name: str, *, age_days: float, size: int = _PRL_BYTES) -> Path:
    """Seed one run log in the fixture's `run-logs/` and backdate it by `age_days`."""
    path = rs.PIPELINE_RUN_LOGS_DIR / name
    path.write_bytes(b"x" * size)
    _drt_age(path, 24 * age_days)
    return path


def _prl_aged(rs, count: int, *, oldest_days: float, step_days: float = 1.0) -> list[Path]:
    """`count` logs aged from `oldest_days` down to the newest, named in mtime order."""
    return [_prl_log(rs, f"data-pipeline-run-2026010{i % 10}-0{i:02d}"
                         f"{'0' * 13}.txt", age_days=oldest_days - i * step_days)
            for i in range(count)]


def _prl_fresh(rs, count: int) -> list[Path]:
    """`count` logs written now, which is what a run landing today leaves behind."""
    return [_prl_log(rs, f"data-pipeline-run-20261128-{i:06}0{'0' * 9}.txt", age_days=0.0)
            for i in range(count)]


def _prl_point(rs, target: Path) -> None:
    """Write the fixture's watermark with `data_pipeline.last_log` naming `target`.

    The four keys are the real block's, because `data_pipeline_watermark.py` refuses a block that
    holds any other set (#4245) and a fixture that invented a fifth would be testing a reader
    that does not exist.
    """
    rs.AUTONOMY_WATERMARKS_PATH.write_text(
        json.dumps({"data_pipeline": {"last_run": "2026-11-28T07:15:02Z",
                                      "status": "completed",
                                      "last_result": "facts=1 spans=1",
                                      "last_log": str(target)}}),
        encoding="utf-8")


def _prl_main(rs, monkeypatch, capsys, *, apply: bool) -> list[str]:
    monkeypatch.setattr("sys.argv", ["retention-sweep.py"] + (["--apply"] if apply else []))
    assert rs.main() == 0
    return _store_report_lines(capsys.readouterr().out)


def _prl_line(report: list[str]) -> str:
    mine = [ln for ln in report if ln.startswith("pipeline run logs")]
    assert len(mine) == 1, f"the store printed {len(mine)} lines, expected exactly one: {report}"
    return mine[0]


def _prl_names(root: Path) -> list[str]:
    return sorted(p.name for p in root.iterdir())


def test_the_run_log_age_cut_and_the_newest_keep_bound_the_store_together(
        rs, monkeypatch, capsys):
    """#4674 clause 3, both arms at once: 14 logs written now plus 6 past 30 days means the 6
    are OUTSIDE the newest 14 AND inside no horizon, so they are the candidate set; a log inside
    the newest 14 is kept whatever its age.

    The dry run names the same 6 KiB the apply frees, and nothing is unlinked before --apply.
    """
    root = rs.PIPELINE_RUN_LOGS_DIR
    _prl_fresh(rs, 14)
    aged = _prl_aged(rs, 6, oldest_days=40, step_days=2)

    dry = _prl_line(_prl_main(rs, monkeypatch, capsys, apply=False))
    assert dry.startswith(f"{_PRL_LABEL}: of 20 log file(s), 14 held as the newest 14, "
                          f"0 held <30d; watermark pointer no watermark file — "
                          f"6 would delete, 6 KiB candidate"), dry
    assert len(list(root.iterdir())) == 20, "the dry run unlinked a run log"

    applied = _prl_line(_prl_main(rs, monkeypatch, capsys, apply=True))
    assert applied.startswith(f"{_PRL_LABEL}: of 20 log file(s), 14 held as the newest 14, "
                              f"0 held <30d; watermark pointer no watermark file — "
                              f"6 deleted, 6 KiB freed"), applied
    left = {p.name for p in root.iterdir()}
    assert not any(p.name in left for p in aged), "an aged log survived the apply"
    assert len(left) == 14, f"{len(left)} logs left; the keep is 14"


def test_the_newest_fourteen_run_logs_are_kept_whatever_their_age(
        rs, monkeypatch, capsys):
    """#4674 clause 3's binding arm: with every log past 30 days the age cut sees all of them,
    and it is the keep that decides — the store cannot grow past 14 files, and cannot fall below
    14 while more than 14 exist. This is the case at this writer's rate (about 5 runs a day, so a
    30-day window reaches some 150 files), which is why the line prints the keep count first.
    """
    root = rs.PIPELINE_RUN_LOGS_DIR
    aged = _prl_aged(rs, 20, oldest_days=200, step_days=5)   # 200d down to 5d... all past 30
    assert all(p.suffix == ".txt" for p in aged)

    line = _prl_line(_prl_main(rs, monkeypatch, capsys, apply=True))
    assert f"{_PRL_LABEL}: of 20 log file(s), 14 held as the newest 14, 0 held <30d" in line, line
    assert "6 deleted, 6 KiB freed" in line, line
    left = _prl_names(root)
    assert len(left) == 14, left
    # The 6 that went are the OLDEST by mtime, not the first six by name: aged on the file's own
    # mtime, which is the instant the extractor last wrote that log.
    assert left == sorted(p.name for p in aged[6:]), left


def test_the_watermark_pointer_log_is_never_deleted_at_any_age_and_is_counted_apart(
        rs, monkeypatch, capsys):
    """#4674 clause 4: the one path `data_pipeline.last_log` names survives `--apply` at 200
    days — older than every other log in the store — and the line says so apart from the two
    ordinary keeps, because post-flight cites that path into the watermark and the next reader of
    the watermark would otherwise be pointed at a byte this sweep unlinked.

    It is held BEFORE the keep, so it costs none of the 14 slots: 16 logs with the pointer on the
    oldest leaves 15 to rank and deletes 1, and the survivors are the newest 14 PLUS the pointer.
    """
    root = rs.PIPELINE_RUN_LOGS_DIR
    aged = _prl_aged(rs, 16, oldest_days=200, step_days=5)
    pointer = aged[0]                                  # the OLDEST log in the store
    _prl_point(rs, pointer)

    dry = _prl_line(_prl_main(rs, monkeypatch, capsys, apply=False))
    assert "1 held by the watermark" in dry and "1 would delete" in dry, dry
    assert f"holds it ({pointer.name})" in dry, dry

    line = _prl_line(_prl_main(rs, monkeypatch, capsys, apply=True))
    assert f"{_PRL_LABEL}: of 16 log file(s), 14 held as the newest 14, 0 held <30d" in line, line
    assert f"watermark pointer holds it ({pointer.name}) — 1 deleted, 1 KiB freed, " \
           "1 held by the watermark" in line, line
    assert pointer.is_file(), "the sweep unlinked the log the watermark names"
    left = _prl_names(root)
    assert len(left) == 15, left                       # newest 14 + the held pointer
    assert pointer.name in left and aged[1].name not in left, left


def test_a_watermark_pointer_naming_nothing_in_the_store_holds_nothing(
        rs, monkeypatch, capsys):
    """#4674 clause 4's inert state, which is the box's live state today: the pointer names a
    FLAT `_pipeline/` path (#4674 moves the writer, not the pointer), so the hold binds nothing,
    the line prints `holds nothing`, and the age-and-keep rule runs as if there were no pointer.

    A pointer naming a log that is no longer on disk says so too, rather than reading as a hold.
    """
    root = rs.PIPELINE_RUN_LOGS_DIR
    _prl_aged(rs, 16, oldest_days=200, step_days=5)
    outside = root.parent / "data-pipeline-run-20261128-071502009399448.txt"
    _prl_point(rs, outside)

    line = _prl_line(_prl_main(rs, monkeypatch, capsys, apply=True))
    assert "watermark pointer holds nothing (data-pipeline-run-20261128-071502009399448.txt)" \
        in line, line
    assert "2 deleted" in line and "held by the watermark" not in line, line
    assert not outside.exists() or outside.is_file()      # never this store to create or take

    (root / "extra-1.txt").write_bytes(b"")               # not the name rule: ignored entirely
    _prl_point(rs, root / "data-pipeline-run-20260101-999999999999999.txt")
    line = _prl_line(_prl_main(rs, monkeypatch, capsys, apply=False))
    assert "names a log no longer on disk" in line, line
    assert "held by the watermark" not in line, line


def test_an_unreadable_watermark_falls_back_to_the_plain_rule(rs, monkeypatch, capsys):
    """#4674 clause 4's failure mode, stated rather than narrated: an unparseable watermark is an
    absence for a DELETE decision — retaining everything because one JSON line went bad would
    turn a bad write back into the unbounded store this arm exists to close — but the line says
    `unreadable watermark file`, so the fallback is visible and not a silent keep-everything.
    """
    root = rs.PIPELINE_RUN_LOGS_DIR
    _prl_aged(rs, 16, oldest_days=200, step_days=5)
    rs.AUTONOMY_WATERMARKS_PATH.write_text('{"data_pipeline": {"last_log": ', encoding="utf-8")

    line = _prl_line(_prl_main(rs, monkeypatch, capsys, apply=True))
    assert "watermark pointer unreadable watermark file" in line, line
    assert "2 deleted" in line, line
    assert len(_prl_names(root)) == 14, _prl_names(root)


def test_an_absent_run_logs_store_prints_its_line_and_is_never_created(
        rs, monkeypatch, capsys):
    """#4674 clause 4's second half: with no `run-logs/` the store still prints exactly one line,
    in both modes, and neither mode mkdir's it — the Step 1 launch block owns that `mkdir -p`, and
    this file's rule (store 29, 31, 32) is that a sweep reports an absent store rather than
    asserting it exists.
    """
    root = rs.PIPELINE_RUN_LOGS_DIR
    root.rmdir()
    assert not root.exists()
    for apply in (False, True):
        line = _prl_line(_prl_main(rs, monkeypatch, capsys, apply=apply))
        assert "no run-logs/ store (absent, never created here)" in line, line
        assert not root.is_dir(), f"apply={apply} created the store it reports on"
        assert not root.exists()


def test_the_run_log_glob_reaches_only_files_directly_in_run_logs(
        rs, monkeypatch, capsys):
    """#4674's scope, and the one this item explicitly does NOT take: the store is
    `run-logs/data-pipeline-run-*` and nothing else. The 22 legacy FLAT logs the move strands in
    `_pipeline/` stay where they are (owed-check's ruling, not this diff's delete), a name not
    matching the rule is ignored, a DIRECTORY holding that name is not removed, and a symlink
    named like a log is counted and never followed."""
    root = rs.PIPELINE_RUN_LOGS_DIR
    aged = _prl_aged(rs, 16, oldest_days=200, step_days=5)
    flat = root.parent / "data-pipeline-run-20261026-172313Z.log"
    flat.write_bytes(b"y" * _PRL_BYTES)
    _drt_age(flat, 24 * 200)
    other = _prl_log(rs, "rebuild-index-20261128.log", age_days=200)
    nested = root / "data-pipeline-run-20260101-000000000000000.txt"
    nested.mkdir()
    (nested / "inner.txt").write_bytes(b"z" * _PRL_BYTES)
    _drt_age(nested, 24 * 200)
    target = root.parent / "keeper.txt"
    target.write_bytes(b"k" * _PRL_BYTES)
    link = root / "data-pipeline-run-20260102-000000000000000.txt"
    link.symlink_to(target)

    line = _prl_line(_prl_main(rs, monkeypatch, capsys, apply=True))
    assert "1 symlink(s) held (never followed)" in line, line
    assert flat.is_file(), "the store reached outside run-logs/"
    assert other.is_file(), "the store took a name it does not match"
    assert (nested / "inner.txt").is_file(), "the store unlinked a directory it matched"
    assert target.is_file(), "the sweep followed a symlink and took its target"
    # The 14 survivors are exactly the newest 14 of the aged logs; the two oldest went, and the
    # directory and the symlink that also match the name rule are both still there.
    assert _prl_names(root) == sorted([q.name for q in aged[2:]]
                                      + [nested.name, link.name, other.name]), _prl_names(root)


def test_the_run_log_line_prints_once_last_and_the_published_counts_agree_on_33(
        rs, _store_report):
    """#4674 clause 5: one line, appended LAST so items 1-32 of task #79's positional
    enumeration stay where that guard reads them, and the three published counts plus the skill's
    table row all say 33 — the row being the cell an operator reads to learn which directory this
    bound reaches.
    """
    assert len(_store_report) == 33, _store_report
    assert _store_report[-1].startswith(_PRL_LABEL), _store_report[-1]
    assert sum(1 for ln in _store_report if ln.startswith("pipeline run logs")) == 1

    doc = rs.__doc__ or ""
    body = " ".join(doc[doc.index("33. "):].split())
    assert "PIPELINE_RUN_LOG_MAX_AGE_DAYS = 30" in body, body[:400]
    assert "PIPELINE_RUN_LOG_KEEP_NEWEST = 14" in body, body[:400]
    assert "data-pipeline-run-*" in body, body[:200]
    assert rs.PIPELINE_RUN_LOG_MAX_AGE_DAYS == 30 and rs.PIPELINE_RUN_LOG_KEEP_NEWEST == 14

    skill = rs.vault_root() / "skills" / "retention-sweep" / "SKILL.md"
    if not skill.is_file():
        pytest.skip(f"the vault skill is not reachable from here: {skill}")
    text = skill.read_text(encoding="utf-8")
    rows = _skill_table_rows(text)
    assert len(rows) == 33, [k[:60] for k in rows]
    mine = [row for key, row in rows.items() if "run-logs" in key]
    assert len(mine) == 1, mine
    assert "data-pipeline-run-*" in mine[0], mine[0]
    assert "PIPELINE_RUN_LOG_MAX_AGE_DAYS" in mine[0], mine[0]
    assert "PIPELINE_RUN_LOG_KEEP_NEWEST" in mine[0], mine[0]
    assert "33 stores" in text and "33 in all" in text, text[:300]

    fm = _task79_front_matter(rs)
    if fm is not None:
        assert "33 stores are reported" in fm[0], fm[0][:400]


# ── #4674 clause 5: the fleet page's store count, and the one line citation this arm moves ───

def test_the_fleet_page_states_the_store_count_the_sweep_prints_and_its_citation_resolves(
        rs, _store_report):
    """`architecture/autonomy-jobs.md` stays true across an inserted arm (#4674 clause 5).

    The clause has two halves and neither is about the vault. The store count lives on the
    FLEET PAGE too — its #79 row said "32 stores … 32 lines measured 2026-11-26", and the
    page is a repo file (`tests/test_autonomy_jobs_doc_claims.py:112` resolves it as
    `ROOT / "architecture" / "autonomy-jobs.md"`), so a round that moved the published counts
    to 33 and left this row alone would ship a page contradicting the binary in the same
    commit. Both figures are compared to `_store_report` rather than to a literal, so the row
    cannot be brought back into agreement by editing only this test.

    The second half is the one thing an insertion can silently break. The page cites
    `scripts/groundskeeper/retention-sweep.py:<N>` for
    `GROUNDSKEEPER_QUEUE_MAX_AGE_DAYS = 30`, and the carried branch's first refusal was
    exactly this: `architecture/autonomy-jobs.md:1360` named `:673`, which held that constant
    at base `3da10177` and holds a comment line since the run-logs constants landed above it.
    So the expected line is DERIVED from the module the sweep ran as, not typed: a later arm
    that shifts it reddens this node instead of quietly stranding a reader three lines off.
    """
    root = _SCRIPT.parents[2]  # tests/ → repo root: the page is a REPO file, not a vault one
    page = (root / "architecture" / "autonomy-jobs.md").read_text(encoding="utf-8")
    row = next((ln for ln in page.splitlines() if ln.startswith("| #79 |")), "")
    assert row, "the fleet page has no #79 row for the retention sweep to state a count in"

    stated = re.search(r"over the (\d+) stores it now bounds", row)
    assert stated is not None, f"the #79 row states no store count: {row[:240]}"
    assert int(stated.group(1)) == len(_store_report), (
        f"architecture/autonomy-jobs.md's #79 row says {stated.group(1)} stores; the sweep "
        f"prints {len(_store_report)} report lines")
    rederived = re.search(r"(\d+) lines measured", row)
    assert rederived is not None, f"the #79 row lost its re-derivation clause: {row[:400]}"
    assert int(rederived.group(1)) == len(_store_report), (
        f"the row's measured line count is {rederived.group(1)} against "
        f"{len(_store_report)} printed lines")
    assert "run-logs/data-pipeline-run-*" in row, (
        f"the #79 row does not name the store #4674 added: {row[:400]}")

    sweep_lines = Path(rs.__file__).read_text(encoding="utf-8").splitlines()
    where = next(i for i, ln in enumerate(sweep_lines, 1)
                 if ln.startswith("GROUNDSKEEPER_QUEUE_MAX_AGE_DAYS ="))
    cited: dict[int, list[str]] = {}
    for doc in sorted((root / "architecture").glob("*.md")):
        for n in re.findall(r"retention-sweep\.py:(\d+)",
                            doc.read_text(encoding="utf-8")):
            cited.setdefault(int(n), []).append(doc.name)
    assert cited, "no architecture page cites a retention-sweep.py line any more"
    for n, names in cited.items():
        beyond = n > len(sweep_lines) or not sweep_lines[n - 1].strip()
        assert not beyond, (
            f"{names} cite scripts/groundskeeper/retention-sweep.py:{n}, which is "
            + ("past the end of the file" if n > len(sweep_lines) else "a blank line"))
    named = next((k for k, ln in enumerate(page.splitlines(), 1)
                  if "GROUNDSKEEPER_QUEUE_MAX_AGE_DAYS" in ln), None)
    assert named is not None, "the page no longer names GROUNDSKEEPER_QUEUE_MAX_AGE_DAYS"
    window = "\n".join(page.splitlines()[max(0, named - 3):named + 3])
    anchor = re.search(r"retention-sweep\.py:(\d+)", window)
    assert anchor is not None, (
        f"the sentence naming GROUNDSKEEPER_QUEUE_MAX_AGE_DAYS (page line {named}) cites no "
        f"retention-sweep.py line, so nothing here can catch it drifting")
    assert int(anchor.group(1)) == where, (
        f"the page cites retention-sweep.py:{anchor.group(1)} for "
        f"GROUNDSKEEPER_QUEUE_MAX_AGE_DAYS, which is defined at :{where} — line citations "
        f"into a file this arm edits have to be re-pointed in the same commit")
