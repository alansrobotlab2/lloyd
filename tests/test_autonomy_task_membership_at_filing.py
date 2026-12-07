"""What a task-file CREATOR is told about the two membership tables (#2895).

`architecture/autonomy-jobs.md` lists the fleet twice — the functions table (`## The
functions`, `| Function | Jobs | What it is for |`) and the write-authority tier table
(`| Tier | Jobs | |`). Four rounds have been spent on those two rosters disagreeing with
the directory: #1102 for #86, #2630/#2631 for three paper digests, #2813 for #99, #2881 for
#100 and #101. Every one of them was caught by the same thing — a nightly suite node — and
the reason is structural, recorded at `tests/test_autonomy_jobs_doc_claims.py:3349` and
`:3377`: both reconciling nodes carry `@live_vault`, which the automod gate deselects
(`scripts/automod/gate.py:641`, `TESTS_MARK_EXPR = "not live_vault and not fault_injection"`).
So the first thing in any day to read both sides was allowed to be a red suite.

This file moves the check to the moment the file is written, on fixtures, and it runs at the
gate. Nothing that PROVES a direction reads `~/obsidian`: a filing test that graded the live
fleet would be written by the fleet — on 2026-10-17 the live tree measured `live 43` and
`([], [], [])` for both tables precisely because #2881 had hand-fixed the doc that morning, so
"green" here would have meant "nobody has filed anything today", and a guard nobody can see fail
is the same guard that has already failed four times. The seeded directions below are clause 4: a
directory holding `41-*.md` that neither table names, and a doc naming `#41` with no file behind
it.

The two nodes at the foot of the file are the exception, and they are the ones #4095 added. They
read the committed doc beside the real task directory because the artefact is that pair — a
fixture can prove the reconciler reports a lie, and only the live pair can prove this fleet is
not currently telling one — so they skip when no fleet is installed rather than pass on nothing.
The distinction that keeps the rule above intact: every failure MODE in this class is pinned by a
seeded fixture, and the live pair is asked only the standing question "is it clean today".

The bound this file is most careful to prove is the one that is easy to over-build: the
report NEVER refuses a write. A round that turned doc drift into a blocking error would have
traded a doc lag nobody can act on for a tool that cannot file tasks — and the doc lag is the
smaller failure, which is why the same item that asked for the report also says "never
refuses". So several nodes below assert on the written file as much as on the report.
"""

from __future__ import annotations

import ast
import json
import os
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in __import__("sys").path:
    __import__("sys").path.insert(0, str(ROOT))

from scripts.autonomy import jobs_membership as jm  # noqa: E402

#: The only ids either fixture doc names. An id outside this pair is the seeded drift.
LISTED = 40
UNLISTED = 41


def fixture_doc(*, functions: tuple[int, ...] = (LISTED,),
                tiers: tuple[int, ...] = (LISTED,)) -> str:
    """A two-table doc in the shape the real one has, naming exactly these ids.

    Which cell the ids sit in is the detail that matters, and it is the same in both tables:
    the SECOND. A real functions row is `| [Ingest](#ingest-68-30-53) | #68 #30 #53 | turn
    outside si… |` and a real tier row is `| Writes durable state unattended | #30 #53 · #38
    #42 … |`, so cell 1 is the group's name and cell 2 is the roster. `jm.table_rows` reads
    `cells[1]`, and a fixture that spelled the ids into cell 1 parses as a table naming
    nobody — which is not a harmless typo, because "names nobody" and "is in sync" look
    identical to any node that only checks one direction.

    The headers are `jm`'s own constants rather than typed strings for the same reason: a
    header the parser cannot locate raises `jm.UnreadableDoc` loudly, where a table that
    parses empty would have the whole file asserting against nothing.
    """
    fn_rows = "".join(f"| Group {i} | #{i} | what it does |\n" for i in functions)
    tier_rows = "".join(f"| Durable state | #{i} | note |\n" for i in tiers)
    return (f"## The functions\n\n{jm.FUNCTIONS_HEADER}\n|---|---|---|\n{fn_rows}\n"
            f"\n## Write authority\n\n{jm.TIERS_HEADER}\n|---|---|---|\n{tier_rows}\n")


def fixture_dir(tmp_path: Path, *ids: int) -> Path:
    """A task directory holding one `NN-slug.md` per id — no frontmatter needed.

    Membership is a FILENAME fact in this design, exactly as it is in `validate_tasks.py`
    and `app/autonomy.py`: an id the scheduler can see is a file whose name carries it.
    """
    d = tmp_path / "autonomy"
    d.mkdir(exist_ok=True)
    for i in ids:
        (d / f"{i}-seeded-job.md").write_text("---\ntype: autonomy\n---\n\nb\n",
                                              encoding="utf-8")
    return d


@pytest.fixture
def journal(tmp_path) -> Path:
    """The drift journal, redirected off the production data root.

    `jm.report_at_filing` takes the path as an argument precisely so no test can append to
    `~/lloyd-data/_pipeline/arch-review/membership-drift.jsonl`, which is a real record of
    real filings that the owed-check job reads a month from now.
    """
    return tmp_path / "arch-review" / "membership-drift.jsonl"


# ── Clause 4: the two directions, seeded ───────────────────────────────────────


def test_a_task_file_neither_table_names_is_unlisted_and_is_named(tmp_path):
    """`41-seeded-job.md` exists and neither table names #41: the drift names THAT id.

    This is the #2881 shape — #100 and #101 filed on 2026-10-16 with neither table naming
    them — reduced to one file and one doc. Naming the id is the whole value: a warning that
    says "membership drift" without `#41` sends a reader to diff the whole fleet.
    """
    d = fixture_dir(tmp_path, LISTED, UNLISTED)
    ghosts, unlisted, dupes = jm.membership_drift(fixture_doc(), d)
    assert unlisted == ["#41"], f"the seeded unlisted id was not the only finding: {unlisted}"
    assert ghosts == [] and dupes == [], f"the clean half of the fixture reported: {ghosts} {dupes}"


def test_a_table_that_names_an_id_with_no_file_is_a_ghost_and_is_named(tmp_path):
    """The opposite direction: the doc names #41, no `41-*.md` exists.

    The class #2630 closed for three paper digests and #1102 for #86. It is the direction a
    filing check cannot catch by definition — the file never arrives — so it lives here
    because `membership_drift` is ONE function that both the writers and the nightly node
    read, and the linter reports it too (`DOC_MEMBERSHIP` in
    `tests/test_validate_tasks_linter.py`). Splitting the pair across two implementations is
    how the two tables drifted from each other in the first place.
    """
    d = fixture_dir(tmp_path, LISTED)
    ghosts, unlisted, dupes = jm.membership_drift(
        fixture_doc(functions=(LISTED, UNLISTED), tiers=(LISTED,)), d)
    assert ghosts == ["#41"], ghosts
    assert unlisted == [] and dupes == []


def test_a_retired_membership_row_discharges_its_own_id(tmp_path):
    """The one exemption, read off the row rather than typed into a list.

    `#36`'s membership row says *Retired 2026-09-23* and its file is in `_archived/`, so the
    real doc would otherwise report it as a phantom forever. A row that merely mentions
    retirement in prose must NOT discharge: `RETIRED_MEMBERSHIP_ROW` is case-sensitive and
    anchored to the row's own cell, which is why #36's row matches and a sentence in another
    row about somebody else's retirement does not.
    """
    d = fixture_dir(tmp_path, LISTED)
    text = fixture_doc(functions=(LISTED, UNLISTED)) + (
        "| #41 | job | Retired 2026-10-17, superseded by #40 |\n")
    ghosts, _u, _dupes = jm.membership_drift(text, d)
    assert ghosts == [], f"a discharged id was still reported as a ghost: {ghosts}"
    # And the negative control: the same word in prose, outside a row for that id, is not a
    # discharge. Without this the exemption could be satisfied by any sentence anywhere.
    undischarged = fixture_doc(functions=(LISTED, UNLISTED)) + (
        "This section describes #40, whose predecessor was retired in 2026.\n")
    assert jm.membership_drift(undischarged, d)[0] == ["#41"], (
        "prose mentioning a retirement discharged an id it does not belong to")


def test_both_tables_are_asked_and_a_clean_pair_reports_nothing(tmp_path):
    """Drift is per table, so an id missing from ONE is still a finding.

    #2881's third instance put #100 and #101 in the functions table and not the tier table:
    symmetric omission is the easy case, and a check that asked only "is it listed anywhere"
    would have passed it. The names in the report are the two tables' own names, so the fixer
    knows which row to add.
    """
    d = fixture_dir(tmp_path, LISTED, UNLISTED)
    one_sided = fixture_doc(functions=(LISTED, UNLISTED), tiers=(LISTED,))
    per_table = {name: jm.table_drift(jm.named_ids(one_sided, header),
                                      jm.task_file_ids(d), jm.retired_named_ids(one_sided))
                 for name, header in jm.TABLES}
    assert per_table[jm.FUNCTIONS_TABLE] == ([], [], [])
    assert per_table[jm.TIERS_TABLE] == ([], ["#41"], []), per_table
    assert [name for name in (jm.FUNCTIONS_TABLE, jm.TIERS_TABLE)
            if jm.missing_tables(one_sided, UNLISTED).count(name)], (
        "a table that lists the id was reported as missing it")
    assert jm.missing_tables(one_sided, UNLISTED) == [jm.TIERS_TABLE]
    assert jm.missing_tables(fixture_doc(), LISTED) == [], (
        "an id in both tables came back as missing from one")


# ── Clause 3: the drift journal, one row per drifting filing ───────────────────


def test_a_drifting_filing_appends_exactly_one_row_with_these_four_fields(tmp_path, journal):
    """The row is the drift's start date, so its shape is the whole deliverable.

    `task_id`, the tables that omitted it, the doc's short sha and an ISO instant — the four
    the item names. The sha is what makes the row readable a month later: on 2026-10-17 the
    live doc hashes to a different 12 hex characters than it did on 2026-10-16, and #2881's
    report is precisely that a row which said "missing" could not say whether it still does.
    `ts` is UTC-aware ISO, not a naive local stamp, per the one-clock rule (`#1128` is the
    precedent in the file this guard now lives beside).
    """
    d = fixture_dir(tmp_path, LISTED, UNLISTED)
    doc = tmp_path / "autonomy-jobs.md"
    doc.write_text(fixture_doc(), encoding="utf-8")

    report = jm.report_at_filing(UNLISTED, task_dir=d, doc=doc,
                                 file_name=f"{UNLISTED}-seeded-job.md", journal=journal)
    assert report["tables_missing"] == [jm.FUNCTIONS_TABLE, jm.TIERS_TABLE], report
    assert report["row_written"] is True and report["journal"] == str(journal), report

    lines = journal.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1, f"one drifting filing must append exactly one row, got {len(lines)}"
    row = json.loads(lines[0])
    assert row["task_id"] == "#41" and row["file"] == "41-seeded-job.md", row
    assert row["tables_missing"] == [jm.FUNCTIONS_TABLE, jm.TIERS_TABLE]
    assert row["doc_short_sha"] == jm.doc_short_sha(fixture_doc()), (
        "the row's sha is not the sha of the doc that was read, so it cannot be compared "
        "against the doc later")
    assert len(row["doc_short_sha"]) == 12
    import datetime as dt
    assert dt.datetime.fromisoformat(row["ts"]).tzinfo is not None, (
        f"the journal's stamp is not offset-aware: {row['ts']!r} — a naive stamp in a "
        f"machine-facing row is read as UTC by every later reader")
    assert report["doc_short_sha"] == row["doc_short_sha"]


def test_a_filing_both_tables_already_name_writes_no_row(tmp_path, journal):
    """No drift, no row — otherwise `wc -l` counts filings instead of problems.

    The distinction the owed-check job has to make a month from now is "every filing drifts"
    versus "one filing drifted, on this date". A row per filing destroys it, and the journal
    would grow without bound for a store whose entire purpose is a start date.
    """
    d = fixture_dir(tmp_path, LISTED)
    doc = tmp_path / "autonomy-jobs.md"
    doc.write_text(fixture_doc(), encoding="utf-8")

    report = jm.report_at_filing(LISTED, task_dir=d, doc=doc,
                                 file_name=f"{LISTED}-seeded-job.md", journal=journal)
    assert report["tables_missing"] == [] and report["row_written"] is False, report
    assert report["doc_short_sha"], "a clean report still carries the sha it checked against"
    assert not journal.exists(), "a filing with nothing wrong with it created the journal"


def test_the_journal_appends_and_never_rewrites_a_previous_row(tmp_path, journal):
    """Append-only. Two drifts, two rows, the first row's bytes unchanged.

    The row is the only evidence of when a drift began; a later run that recomputed it and
    rewrote the file would erase the date, which is the entire reason the journal exists
    rather than a boolean in the report.
    """
    d = fixture_dir(tmp_path, LISTED, UNLISTED, 42)
    doc = tmp_path / "autonomy-jobs.md"
    doc.write_text(fixture_doc(functions=(), tiers=()), encoding="utf-8")
    jm.report_at_filing(UNLISTED, task_dir=d, doc=doc, journal=journal)
    first = journal.read_bytes()
    jm.report_at_filing(42, task_dir=d, doc=doc, journal=journal)
    lines = journal.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2, lines
    assert (lines[0] + "\n").encode() == first, "the append rewrote the row it followed"
    assert json.loads(lines[1])["task_id"] == "#42"


def test_the_journal_reaches_the_pipeline_dir_and_no_promotion_path_reads_it(tmp_path):
    """Where the default journal lives, and who is forbidden to read it.

    `jm.journal_path()` resolves off `app.paths.PIPELINE_DIR` at call time — the 2026-09-22
    rule that runtime state hangs off `DATA_ROOT` and never inside a checkout, so a worktree
    writing here lands in its own gitignored `.lloyd-data` and a `rm -r` aimed at the tree
    cannot reach a record the owed-check job needs. The second half is the bound the item
    states outright: a doc a day behind has never been a reason to stop a landing, so nothing
    under `scripts/automod/` may read this file. `git grep` over that tree is the check; it
    was empty of any reference to the journal at HEAD before this round and must stay so.
    """
    from app import paths

    p = jm.journal_path()
    assert p == paths.PIPELINE_DIR / "arch-review" / "membership-drift.jsonl", p
    # CONTAINMENT, never a substring of the path. The first draft of this line read
    # `str(ROOT) not in str(p)`, and that predicate is FALSE IN EVERY LAYOUT on this
    # box: `~/lloyd-data` is the SIBLING of `~/lloyd`, so `str(ROOT)` is a literal
    # prefix of the journal path wherever the code lives — measured at `dda964f0`,
    # `str(Path("<home>/lloyd")) in str(PIPELINE_DIR / "arch-review" / "…")` → True. A
    # check that can never pass is not a check, and it failed at the last round's
    # `tests` rung before any clause was graded. `is_relative_to` compares PATH
    # COMPONENTS, which is the question the docstring asks. "Not under ROOT" is not the
    # rule in the other direction either: for a non-production tree
    # `app.data_root.data_root_for_tree` deliberately puts the data root at
    # `<tree>/.lloyd-data`, INSIDE the tree path, so an in-tree journal is a bug only in
    # a layout whose data root is somewhere else — which is what the pair below says,
    # and it holds in production (`~/lloyd-data`, a sibling of `~/lloyd`), in a gate
    # worktree (data root `<round>/home/lloyd-data`, sibling of its
    # `<round>/home/lloyd`), and in a sandbox checkout alike.
    # Containment is a question about PATH COMPONENTS, so both sides are normalised
    # lexically first: an env-supplied `LLOYD_DATA` may spell a sibling as
    # `<round>/home/lloyd/../lloyd-data`, and un-normalised `is_relative_to` reads that
    # as being under the tree (measured that way at this commit: `assert (not True or
    # False)`). `os.path.normpath` cancels the `..` without following symlinks, which
    # `Path.resolve()` would — and a round's `<round>/home/lloyd` is a symlink to the
    # worktree, so following links would answer the question about the wrong tree.
    def inside(child: Path, parent: Path) -> bool:
        return Path(os.path.normpath(child)).is_relative_to(
            Path(os.path.normpath(parent)))

    assert inside(p, paths.DATA_ROOT), (
        f"the journal hangs off something other than the runtime data root "
        f"{paths.DATA_ROOT}: {p}")
    sanctioned_fallback = (os.path.normpath(str(paths.DATA_ROOT))
                           == os.path.normpath(str(paths.data_root_for_tree(paths.LLOYD_HOME))))
    assert not inside(p, paths.LLOYD_HOME) or sanctioned_fallback, (
        "the journal sits inside the code tree while the data root is somewhere else — "
        "the 2026-09-22 failure the data root exists to prevent "
        f"(DATA_ROOT={paths.DATA_ROOT}, tree={paths.LLOYD_HOME}, journal={p})")

    import subprocess

    hit = subprocess.run(["git", "grep", "-l", "-e", "membership-drift", "-e", "MEMBERSHIP_DRIFT",
                          "--", "scripts/automod/"],
                         cwd=ROOT, capture_output=True, text=True).stdout.strip()
    assert hit == "", f"a promotion/rollback path now reads the drift journal:\n{hit}"


def test_an_unreadable_doc_is_reported_as_unchecked_never_as_clean(tmp_path, journal):
    """Fail-open means the failure is visible, not silent.

    A doc that cannot be read, or that holds neither table header, yields BOTH table names
    plus an `unchecked` reason and no refusal. The alternative — an empty `tables_missing` —
    is the worst value in the whole design, because it is indistinguishable from a doc that
    names the id, and every later reader of the report would file nothing and believe it was
    clean. This is the same shape as the description guard's ledger at
    `agent_mcp/autonomy.py`: `resolved: null` kept separate from `resolved: 0`.
    """
    d = fixture_dir(tmp_path, UNLISTED)
    missing = tmp_path / "nowhere.md"
    r1 = jm.report_at_filing(UNLISTED, task_dir=d, doc=missing, journal=journal)
    assert r1["unchecked"] and set(r1["tables_missing"]) == {jm.FUNCTIONS_TABLE, jm.TIERS_TABLE}
    assert r1["row_written"] is False, "an unchecked filing is not evidence of drift"

    headerless = tmp_path / "headerless.md"
    headerless.write_text("# A doc with no tables at all\n", encoding="utf-8")
    r2 = jm.report_at_filing(UNLISTED, task_dir=d, doc=headerless, journal=journal)
    assert "no" in r2["unchecked"] and "header" in r2["unchecked"], r2
    assert not journal.exists(), "an unreadable doc was journaled as though it had been read"


def test_a_journal_that_cannot_be_opened_is_a_field_not_an_exception(tmp_path):
    """The journal is a witness, so its own failure cannot break a filing.

    A directory where the journal path is, is the smallest way to make `open(..., "a")`
    raise without monkeypatching the standard library.
    """
    d = fixture_dir(tmp_path, LISTED, UNLISTED)
    doc = tmp_path / "autonomy-jobs.md"
    doc.write_text(fixture_doc(), encoding="utf-8")
    # The journal path itself is a directory: `mkdir(parents=True)` happily creates the
    # parent, so an un creatable parent is not the failure this needs — opening a directory
    # as a file is.
    blocked = tmp_path / "j.jsonl"
    blocked.mkdir()
    r = jm.report_at_filing(UNLISTED, task_dir=d, doc=doc, journal=blocked)
    assert r["tables_missing"], "the report itself was lost with the journal"
    assert r["row_written"] is False and "journal_error" in r, r


# ── Clauses 2, 3 and 6: both writers, on a real create ─────────────────────────
#
# `jm.JOBS_DOC` and `jm.journal_path` are patched rather than passed, because the writers
# deliberately do NOT take them: a caller that could point the report at a friendly doc could
# also point it at nothing, and the whole value of checking at filing is that the filer cannot
# opt out. Both are read at call time inside `report_at_filing`, so patching the module is
# enough to keep every row in this file inside `tmp_path` — no test here can touch the
# production journal or the real doc.


@pytest.fixture
def seeded_fleet(tmp_path, monkeypatch):
    """A one-file fleet directory (`40-…`), a doc naming only #40, and an empty journal.

    A create therefore gets id 41 — `_autonomy_next_id()` and `_next_task_id()` both take the
    highest id on disk plus one, so the seeded `40-…` is what makes the NEW file the drifting
    one, and the fixture is a miniature of the state #2881 was filed against.
    """
    d = fixture_dir(tmp_path, LISTED)
    doc = tmp_path / "autonomy-jobs.md"
    doc.write_text(fixture_doc(), encoding="utf-8")
    monkeypatch.setattr(jm, "JOBS_DOC", doc)
    monkeypatch.setattr(jm, "journal_path", lambda: tmp_path / "arch-review" / "drift.jsonl")
    # The ROUTER reads TWO directory globals on a create, and both are redirected here:
    # `_autonomy_write_file` resolves the filename under `ROUTER._AUTONOMY_DIR`, while
    # `_autonomy_next_id()` asks `app.autonomy.AUTONOMY_DIR` for the highest id on disk.
    # Leaving the second one live derives the new id from the real fleet — a number like 102
    # in a directory holding `40-…`, which silently changes which file the create is and makes
    # every assertion below about "#41" a measurement of `~/obsidian`. The route already reads
    # both globals for one request (`app/routers/autonomy.py:244-250` records why that split
    # is itself a hazard); a test that redirected only one would be testing a route nobody runs.
    from app import autonomy as A

    monkeypatch.setattr(A, "AUTONOMY_DIR", d)
    return d, doc, tmp_path / "arch-review" / "drift.jsonl"


def test_the_http_writer_returns_the_path_and_names_both_missing_tables(seeded_fleet, monkeypatch):
    """Clause 2 for the route, and clause 6 in the same breath: the file is still written.

    `_autonomy_write_file` returns a `Path` to eleven call sites, so the contract that holds
    it together is that this stays true and the report only ever rides ALONGSIDE it. The
    returned object is a real `Path` — `jm.TaskFilePath` subclasses `Path` and declares no
    state, so a caller that treats it as a path cannot tell — and its `.report` names the two
    tables that omit #41.
    """
    from app.routers import autonomy as ROUTER

    d, _doc, journal = seeded_fleet
    monkeypatch.setattr(ROUTER, "_AUTONOMY_DIR", d)

    # The id is the ROUTE's job, not the writer's: `autonomy_task_write` calls
    # `_autonomy_next_id()`, puts the result in `task_dict`, and only then calls the writer,
    # which names the file from `task_dict["id"]`. Passing 0 here would create
    # `0-seeded-drifting-job.md` and grade a create that no caller ever performs.
    new_id = ROUTER._autonomy_next_id()
    assert new_id == UNLISTED, f"the seeded fleet no longer derives id {UNLISTED}: {new_id}"
    written = ROUTER._autonomy_write_file({
        "type": "autonomy", "id": new_id, "name": "seeded drifting job", "status": "draft",
        "priority": "low", "frequency": "daily", "body": ""})

    assert written.is_file() and written.name == "41-seeded-drifting-job.md", written
    assert isinstance(written, Path) and written.parent == d
    report = written.report
    assert report["task_id"] == "#41", report
    assert report["tables_missing"] == [jm.FUNCTIONS_TABLE, jm.TIERS_TABLE], report
    assert journal.is_file(), "the report reached the caller but never reached the journal"


def test_the_http_create_response_carries_the_membership_report(seeded_fleet, monkeypatch):
    """The route's own response body, which is the only channel this writer has.

    Before this change the create path answered `{"task": {"id": new_id}}` and nothing else:
    the Mission Control page that posted it has no way to open
    `architecture/autonomy-jobs.md`, and nothing downstream reads a log line from here, so a
    report that was not in this body would exist only in the writer's return value — which the
    route discards. HTTP status is still 200, because a report is not a refusal.
    """
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.routers import autonomy as ROUTER

    d, _doc, journal = seeded_fleet
    monkeypatch.setattr(ROUTER, "_AUTONOMY_DIR", d)
    app = FastAPI()
    app.include_router(ROUTER.router)
    with TestClient(app) as client:
        r = client.post("/api/autonomy/task-write",
                        json={"name": "seeded drifting job", "status": "draft"})
    assert r.status_code == 200, r.text
    membership = r.json()["task"]["membership"]
    assert membership["task_id"] == "#41"
    assert membership["tables_missing"] == [jm.FUNCTIONS_TABLE, jm.TIERS_TABLE], membership
    assert membership["doc_short_sha"] == jm.doc_short_sha(fixture_doc())
    assert journal.is_file()
    row = json.loads(journal.read_text(encoding="utf-8").splitlines()[0])
    assert row["task_id"] == "#41" and row["file"] == "41-seeded-drifting-job.md", row


def test_the_mcp_writer_reports_on_create_and_still_writes_the_file(seeded_fleet, monkeypatch):
    """Clause 2 for the other writer, and the same refusal-free bound.

    `agent_mcp/autonomy.py` is the route that has actually been used — 41 `autonomy_write_task`
    calls against 0 recorded creates on the HTTP route — and the file that carries the rule
    "a guard on one of two writers is not a guard" is `app/routers/autonomy.py:422`. Patching
    both module globals means this node tests the same code the scheduler's tools run, not a
    parallel one.
    """
    from agent_mcp import autonomy as MCP

    d, _doc, journal = seeded_fleet
    monkeypatch.setattr(MCP, "AUTONOMY_DIR", d)

    new_id = MCP._next_task_id()
    assert new_id == UNLISTED, f"the seeded fleet no longer derives id {UNLISTED}: {new_id}"
    written = MCP._write_task_file({
        "id": new_id, "name": "seeded drifting job", "status": "draft", "priority": "low",
        "frequency": "daily", "agent_id": "memory", "body": ""})

    assert written.is_file(), "the MCP writer stopped writing on a create"
    assert written.name == "41-seeded-drifting-job.md", written.name
    assert written.report["tables_missing"] == [jm.FUNCTIONS_TABLE, jm.TIERS_TABLE]
    assert journal.is_file()
    # The file's own frontmatter is untouched by the report: no extra key, no rewritten body.
    text = written.read_text(encoding="utf-8")
    assert "membership" not in text and "tables_missing" not in text, (
        "the report leaked into the task file the scheduler parses")


def test_the_mcp_create_tool_result_carries_membership_for_the_caller(seeded_fleet, monkeypatch):
    """`autonomy_write_task`'s JSON answer gains the report.

    `_handle_write` threw the writer's return value away, so `.report` alone would have been
    a field no one could read. The caller of the tool is the only party who can still add the
    two doc rows while the task is fresh, which is the entire point of reporting at filing.
    """
    from agent_mcp import autonomy as MCP

    d, _doc, _journal = seeded_fleet
    monkeypatch.setattr(MCP, "AUTONOMY_DIR", d)

    import json as _json

    out = _json.loads(MCP._handle_write({"name": "seeded drifting job", "status": "draft"}))
    assert out["membership"]["task_id"] == "#41", out
    assert out["membership"]["tables_missing"] == [jm.FUNCTIONS_TABLE, jm.TIERS_TABLE]
    assert out["task"]["id"] == 41, "the task itself was not created"


def test_a_writer_never_refuses_even_when_the_doc_is_unreadable(seeded_fleet, monkeypatch,
                                                                tmp_path):
    """Clause 2's other half, on BOTH writers at once.

    The doc is replaced by a path that does not exist, which is the same shape as a vault
    checkout that is missing the file, a doc with its headers reworded, or the module failing
    to import at all. Every one of those must cost the caller a report field and nothing else:
    a create refused over a documentation lag would be a worse outage than the drift, and the
    item says `never refuses` in three places because the four rounds this came out of were
    all about a check that arrived too late, not about one that was too strict.
    """
    from app.routers import autonomy as ROUTER

    d, _doc, journal = seeded_fleet
    monkeypatch.setattr(ROUTER, "_AUTONOMY_DIR", d)
    monkeypatch.setattr(jm, "JOBS_DOC", tmp_path / "gone.md")

    written = ROUTER._autonomy_write_file({
        "type": "autonomy", "id": ROUTER._autonomy_next_id(),
        "name": "still written job", "status": "draft"})
    assert written.is_file(), "an unreadable doc refused the write"
    assert written.report["unchecked"] and set(written.report["tables_missing"]) == {
        jm.FUNCTIONS_TABLE, jm.TIERS_TABLE}, written.report
    assert not journal.exists(), "an unchecked filing was written to the journal as drift"


def test_a_report_that_raises_cannot_lose_the_written_file(seeded_fleet, monkeypatch):
    """The last line of the fail-open bound: a bug IN the guard is not a failed filing.

    `report_at_filing` is already total, so this node aims at the case that is left — the
    module failing to import, which is what actually happens to a `scripts/` namespace import
    when the tree is started from somewhere unexpected. `_membership_at_filing` catches it,
    logs, and hands back the plain path; the create still returns a path, and the report is
    simply absent rather than wrong.
    """
    from app.routers import autonomy as ROUTER

    d, _doc, journal = seeded_fleet
    monkeypatch.setattr(ROUTER, "_AUTONOMY_DIR", d)

    def boom(*a, **k):
        raise RuntimeError("simulated import failure inside the guard")

    monkeypatch.setattr(jm, "report_at_filing", boom)
    written = ROUTER._autonomy_write_file({
        "type": "autonomy", "id": ROUTER._autonomy_next_id(),
        "name": "job the guard could not grade", "status": "draft"})
    assert written.is_file() and written.name == "41-job-the-guard-could-not-grade.md"
    assert getattr(written, "report", None) is None, (
        "a half-built report was attached, which a reader takes for a real one")
    assert not journal.exists()


# ── one id names one job (#3730) ─────────────────────────────────────────────
#
# Membership is a filename fact in this design (see the note above), and so is the id:
# `app/autonomy.py::_load_all` keys its whole task list by the front-matter `id:`,
# `compute_health` rolls run records up from `autonomy-runs/<task_id>/`, and
# `_find_task_file` resolves a run request by filename prefix. Two files declaring one id
# therefore do not merely duplicate a number — the report and the write path disagree about
# which job it is. #3730 found exactly that live: `104-artcraft-repo-sync.md` (armed, daily,
# five run records) and `104-scheduled-ceiling-flip-gate-daily-record.md` (never armed, never
# run) both declared 104, and the health payload showed one `104` row reading
# `never_run=True runs_in_window=5` — the draft's identity over the sync's history — while
# ArtCraft had no row in `tasks`, `idle_tasks` or `stalled` at all.
#
# The linter is the surface that can see both files at once, so the check lives where
# `validate_tasks.py` builds `parsed`, and it is a warning + `--strict` exit 2 like every
# other check in that file: the nightly's exit code is not this round's to change.

def _task_file(d: Path, stem: str, task_id, *, status: str = "draft") -> Path:
    """A task file named `stem.md` declaring `id: task_id`.

    `status: draft` by design: a draft is not dispatch-checked, so the only warnings a
    caller sees from a pair of these are the id checks under test. Nothing else in the
    file is stubbed away — the parse has to be real, since a file that failed to parse
    would be reported as CRITICAL and skip the id checks entirely.
    """
    p = d / f"{stem}.md"
    p.write_text(
        "---\n"
        f"id: {task_id}\n"
        f"name: {stem.replace('-', ' ')}\n"
        f"status: {status}\n"
        "frequency: daily\n"
        "agent_id: worker\n"
        "model: primary\n"
        "---\n\n# body\n\nDo the thing.\n",
        encoding="utf-8")
    return p


def _linter(d: Path, *extra: str) -> tuple[int, str]:
    """Run the real CLI over `d`; return `(exit code, printed output)`.

    The CLI rather than the internals, because the clause is about what a person running
    the linter sees and what the nightly's exit code becomes. `d` is never the default
    directory, so the membership-table checks stay out of the output and every warning
    line here is an id line.
    """
    import io
    import contextlib
    from scripts.autonomy import validate_tasks as vt

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = vt.main(["--autonomy-dir", str(d), *extra])
    return rc, buf.getvalue()


def _id_lines(out: str) -> list[str]:
    return [ln.strip() for ln in out.splitlines()
            if "DUPLICATE_TASK_ID" in ln or "ID_FILENAME_MISMATCH" in ln]


#: The codes a strict run over the LIVE tree is allowed to exit 2 on. Membership drift is
#: the fleet's own lag and not a defect: `scripts/autonomy/jobs_membership.py` reports it,
#: appends a drift-journal row so it has a start date, and its own docstring rules that it
#: "**never refuses anything** — a guard that withheld a task file would be a worse failure
#: than the drift, and the writer is not the doc's owner". So a task file legitimately
#: reaches the directory before its two rows do, and the rows come later from a human or a
#: nightly. Any other code the linter can print is a defect in the tree, which is the thing
#: the live-tree node below exists to catch.
#: #4564 added `UPSTREAM_NO_ARTIFACT` here, on its own acceptance check's word that after
#: landing the live list "still names 24, 48, 57, 58, 81, which is the point of a warning" —
#: five producers a live `depends_on` points at whose per-run artifact was an open ruling, so a
#: task file nobody had ruled on yet could not redden the suite that dispatches jobs. That set
#: has since emptied: #24, #48 and #81 declared on 2026-11-29 (#4689) and #57 and #58 the same
#: day (#4693), which is what this item existed to settle. The code is therefore NO LONGER
#: tolerated: an undeclared producer today is the defect the paragraph above describes, not a
#: pending ruling, and the node below fails on it. `tests/test_validate_tasks_linter.py` pins
#: the empty owed list from the other lane, so a re-widening here is caught there too.
TOLERATED_LIVE_CODES = frozenset({"DOC_MEMBERSHIP", "DRIFT_UNCLOSED"})


def _structural_warnings(out: str) -> list[str]:
    """The lines the linter printed under its `⚠️  N structural warning(s):` header.

    Located by the header rather than by matching a code name, for two reasons: the counts
    block printed ABOVE it (`  UNPARSEABLE: 0`, `scripts/autonomy/validate_tasks.py:816`) is
    a count and not a warning, and a warning code coined after this helper was written has to
    land in the list rather than be invisible to it.
    """
    lines = out.splitlines()
    for i, ln in enumerate(lines):
        if "structural warning(s):" in ln:
            return [rest.strip() for rest in lines[i + 1:] if rest.strip()]
    return []


def _warn_codes(out: str) -> set[str]:
    """The warning CODES in `out`, one per warning line, read off the message shape.

    Every message the linter builds is `<subject>: <CODE>: <message>` — `validate_tasks.py:604`
    (`<names>: DUPLICATE_TASK_ID: both declare …`), `:619` (`<file>: ID_FILENAME_MISMATCH:
    declares …`), `:510` (`#<id>: DOC_MEMBERSHIP: …`) — except the `DRIFT_UNCLOSED: unchecked`
    lines at `:445`/`:448`, which put the code first. So the code is the first colon-separated
    part that is an all-caps underscore word, and this reads it positionally instead of
    matching a list of known names: a code the linter grows later is a line the live-tree node
    below has to explain, and a classifier that only recognised the codes its author knew
    would pass a tree that had already grown a new failure mode.
    """
    codes: set[str] = set()
    for w in _structural_warnings(out):
        for part in w.split(":"):
            p = part.strip()
            if p and p.isupper() and p.replace("_", "").isalpha():
                codes.add(p)
                break
    return codes


def test_two_task_files_declaring_one_id_are_both_named_in_one_warning(tmp_path, ):
    """Clause 1: the collision is reported naming BOTH files, not one of them.

    The half that matters is that the message carries both names. `parsed[tid] = fm` —
    the dict the check was inserted at — is last-wins, so a message built from it can
    only ever name one owner, which is precisely the shape that made #3730 invisible for
    five days: whichever file happened to sort second was the one nobody saw.
    """
    # Each prefix matches its own id, so the collision is the ONLY defect on show —
    # a fixture that also mismatched would pass for the wrong reason.
    _task_file(tmp_path, "104-artcraft-repo-sync", 104)
    _task_file(tmp_path, "104-flip-gate-daily-record", 104)
    _task_file(tmp_path, "105-some-other-job", 105)

    rc, out = _linter(tmp_path)
    lines = _id_lines(out)
    assert len(lines) == 1, out
    assert "104-artcraft-repo-sync.md" in lines[0], lines[0]
    assert "104-flip-gate-daily-record.md" in lines[0], lines[0]
    assert "id: 104" in lines[0], lines[0]
    assert "105-some-other-job.md" not in lines[0], "a clean sibling is not dragged in"
    assert rc == 0, "a warning stays a warning: the nightly's exit code is unchanged"


def test_a_duplicated_id_exits_2_under_strict(tmp_path):
    """Clause 1's exit half: `--strict` turns the collision into exit 2, the same code
    every other warning in this file gets under the same flag."""
    _task_file(tmp_path, "104-artcraft-repo-sync", 104)
    _task_file(tmp_path, "104-flip-gate-daily-record", 104)

    assert _linter(tmp_path, "--strict")[0] == 2
    assert _linter(tmp_path)[0] == 0


def test_the_collision_check_fires_once_per_id_not_once_per_pair(tmp_path):
    """Three files on one id is one line naming all three.

    Pairwise reporting would print two lines for the same defect, and a reader who fixed
    the first pair would still be shown a warning about a file they had already ruled on.
    """
    _task_file(tmp_path, "104-a", 104)
    _task_file(tmp_path, "104-b", 104)
    _task_file(tmp_path, "104-c", 104)
    lines = _id_lines(_linter(tmp_path)[1])
    assert len(lines) == 1, lines
    assert all(n in lines[0] for n in ("104-a.md", "104-b.md", "104-c.md")), lines[0]


def test_a_numbered_file_whose_id_disagrees_with_its_prefix_is_named(tmp_path):
    """Clause 2: the file, its filename prefix and its declared id are all in the message.

    The stamp and the prefix are two different authorities over one id, and #3730's
    collision arrived through the stamp: vault commit `d46cdd257` added a file already
    hand-stamped `id: 104` under a fresh `104-` prefix. So a mismatch is the earlier
    symptom of the same disease — and if the message named only the file, the reader
    could not tell which of the two numbers to change.
    """
    _task_file(tmp_path, "150-flip-gate-daily-record", 104)

    lines = _id_lines(_linter(tmp_path)[1])
    assert len(lines) == 1, lines
    assert "150-flip-gate-daily-record.md" in lines[0], lines[0]
    assert "150" in lines[0] and "104" in lines[0], lines[0]
    assert "prefix" in lines[0] and "filename" in lines[0], lines[0]


def test_a_disagreeing_id_also_exits_2_under_strict(tmp_path):
    _task_file(tmp_path, "150-flip-gate-daily-record", 104)
    assert _linter(tmp_path, "--strict")[0] == 2
    assert _linter(tmp_path)[0] == 0


def test_a_file_whose_prefix_and_id_agree_fires_neither_check(tmp_path):
    """The zero-fires half of clause 2, in a fixture.

    Two live facts ride on this being quiet: the 49 files in the tree today all agree
    (`_next_task_id` derives the next id from prefixes alone, so a disagreeing file would
    already have been minted), and the check must not become the warning everyone learns
    to scroll past. An unnumbered file is the other half: the report jobs land
    `24-data-pipeline.md` style with no prefix at all, and they have no prefix to
    disagree with.
    """
    _task_file(tmp_path, "104-artcraft-repo-sync", 104)
    _task_file(tmp_path, "107-flip-gate-daily-record", 107)
    _task_file(tmp_path, "24-data-pipeline", 24)
    rc, out = _linter(tmp_path, "--strict")
    assert _id_lines(out) == [], out
    assert rc == 0, out


def test_the_check_reads_the_prefix_exactly_as_the_minter_does(monkeypatch):
    """The check and `agent_mcp/autonomy.py::_next_task_id` must share one convention, or
    the linter warns about a prefix the minter never promised.

    The minter takes the digits before the first hyphen of every `*.md` (skipping
    `_config.md`) and mints one above the max, so in this three-file tree it sees 7 and 9
    and mints 10 — `7x-odd.md` contributes nothing, and neither contributes anything to the
    check, which is the half that keeps the check from warning about files the minter treats
    as unnumbered.

    `007-zero-padded.md` is the interesting one, and it is a warning, not silence: the
    minter reads it as 7, so the NUMBER agrees, but `app/autonomy.py::_find_task_file`
    resolves a run request by globbing `f"{id}-"` — `7-` never matches `007-zero-padded.md`.
    A zero-padded file is unreachable by id lookup while looking clean to every count, so
    the string comparison is the right predicate and the numeric one would hide it.
    """
    from agent_mcp import autonomy as AM
    from agent_mcp.autonomy import _next_task_id

    d = _mkd()
    _task_file(d, "007-zero-padded", 7)
    _task_file(d, "9-nine", 9)
    _task_file(d, "7x-odd", 9)          # unnumbered to both readers
    monkeypatch.setattr(AM, "AUTONOMY_DIR", d)
    assert _next_task_id() == 10, "the minter sees 7 and 9, and no number in `7x-odd`"
    lines = _id_lines(_linter(d)[1])
    assert len(lines) == 1, lines
    assert "007-zero-padded.md" in lines[0], lines[0]
    assert "007" in lines[0] and "id: 7" in lines[0], lines[0]


def _mkd():
    import tempfile
    return Path(tempfile.mkdtemp())


def test_the_live_tree_declares_every_id_exactly_once():
    """Clause 2's live half and clause 3's tree state: over the real vault the two id
    checks are silent, which is what "fires on zero files in the current tree" claims and
    no fixture can establish.

    Six lines of this are the item's own acceptance pipeline — the `sed | sort | uniq -d`
    over `autonomy/[0-9]*.md` printing nothing — plus the specific pair #3730 was filed
    on by name, because a tree that merely happened to have no duplicate today would pass
    a bare `uniq -d` without showing that THIS collision was the one resolved.

    It is `live_vault` for the reason that mark exists: the tree is one a round under test
    does not control. The `--strict` exit code is NOT asserted, because it is not this
    check's to make — see the next node for what the strict run over this tree returns and
    why that is not an id problem.
    """
    live = Path(vt_default_dir())
    if not live.exists():
        pytest.skip(f"no autonomy dir at {live}")

    _rc, out = _linter(live)
    assert _id_lines(out) == [], out

    names = sorted(p.name for p in live.glob("[0-9]*.md"))
    assert "104-artcraft-repo-sync.md" in names, names
    assert "107-scheduled-ceiling-flip-gate-daily-record.md" in names, names
    assert "104-scheduled-ceiling-flip-gate-daily-record.md" not in names, names
    prefixes = [int(n.split("-", 1)[0]) for n in names]
    assert {i for i in prefixes if prefixes.count(i) > 1} == set(), names

    def declared(stem: str) -> str:
        text = (live / stem).read_text(encoding="utf-8")
        fm = text.split("---")[1]
        return [ln for ln in fm.splitlines() if ln.startswith("id:")][0].strip()

    assert declared("104-artcraft-repo-sync.md") == "id: 104"
    assert declared("107-scheduled-ceiling-flip-gate-daily-record.md") == "id: 107"


def test_the_strict_run_over_the_live_tree_is_quiet_apart_from_membership():
    """What `--strict` may exit 2 on over the live tree: the codes in `TOLERATED_LIVE_CODES`
    (the membership tables' lag and its drift journal), and NOTHING else.

    The name says "apart from membership", and since #4693 the set is exactly that again. #4564
    widened it with `UPSTREAM_NO_ARTIFACT` for five producers whose declaration was an open
    ruling; all five declared on 2026-11-29 (#24/#48/#81 under #4689, #57/#58 under #4693), so the
    tolerance has nothing left to cover and the code is gone from the set — an undeclared producer
    now reddens this node, which is the point. The shape it guards is unchanged either way: a code
    outside the set is a red suite.

    Four things, none of which is a size. The scheduler can read every task file
    (`UNPARSEABLE: 0`). The id checks are silent — `_id_lines` empty, so no
    `DUPLICATE_TASK_ID` and no `ID_FILENAME_MISMATCH`, which is #3730's own invariant and the
    reason this node exists. Every code the run prints is in `TOLERATED_LIVE_CODES`, so a
    warning of any other kind is a red suite, and each `DOC_MEMBERSHIP` line is *witnessed*:
    the id it blames is a task file that is actually in the directory (the ghost direction is
    a doc that lies, not a tolerated lag) and it names one of the two tables
    `scripts/autonomy/jobs_membership.py::TABLES` says the check reads. Plus the flag's
    meaning: exit 2 because a warning was printed, and 0 if none had been.

    What was here before was a size — `len(warned) == 2`, every line naming `#107`, `rc == 2`
    flat — and that size is what #3745 was filed on. It asserted one day's shape of a store
    that grows by design. Measured at this round's base `aec4159b` on 2026-11-03 the run
    printed FOUR lines, `#107` and `#108` once per table: `108-solidcraft-repo-sync.md` was
    created at 2026-11-03T19:53:37Z and its rows are not in `architecture/autonomy-jobs.md`
    yet, and that is the writer behaving as specified — `jobs_membership.py` reports the drift
    and appends a row rather than withholding the file, and
    `~/lloyd-data/_pipeline/arch-review/membership-drift.jsonl` holds `#108` twice with
    `closed_at: null` (opened 2026-11-03T19:52:51.930471+00:00 and 2026-11-03T19:53:37.502991+00:00)
    as the record the count was duplicating. The fleet is the thing that files tasks, so any
    count here is a claim that nobody has filed anything since the last author edited this
    node — the exact failure this file was written against: "green here would have meant
    'nobody has filed anything today'" (module docstring). `#107` is a `draft`, and whether a
    draft owes a membership row is the ruling #3730 still owes; adding its rows retires it from
    the warned set, which is a fix, and a node that asserted a size would have called that
    fix a red tree.
    """
    live = Path(vt_default_dir())
    if not live.exists():
        pytest.skip(f"no autonomy dir at {live}")

    rc, out = _linter(live, "--strict")
    warns = _structural_warnings(out)
    assert "UNPARSEABLE: 0" in out, out
    assert not _id_lines(out), out
    assert _warn_codes(out) <= TOLERATED_LIVE_CODES, (
        f"a strict run over the live tree complained about something that is not the "
        f"membership tables' lag: {sorted(_warn_codes(out) - TOLERATED_LIVE_CODES)}\n{out}")

    member_ids = {p.name.split("-", 1)[0] for p in live.glob("*.md")
                  if p.name.split("-", 1)[0].isdigit()}
    for w in warns:
        if "DOC_MEMBERSHIP" not in w:
            continue
        subject, _, rest = w.partition(":")
        blamed = subject.strip().lstrip("#")
        assert blamed.isdigit() and blamed in member_ids, (
            f"{w}\nblames {subject.strip()}, which is not a numbered task file under {live}: "
            f"a membership warning about a file the dispatch directory does not hold is the "
            f"doc lying about the fleet, not the lag this node tolerates")
        assert any(name in rest for name, _ in jm.TABLES), (
            f"{w}\nnames neither of the tables the parser reads "
            f"{[name for name, _ in jm.TABLES]}, so the message and `jm.TABLES` disagree "
            f"about what the membership check covers")

    assert rc == (2 if warns else 0), (
        "the flag's meaning is unchanged: any warning is exit 2 under --strict, and none is 0")


def test_the_live_tree_invariant_rejects_a_warning_that_is_not_membership_drift(tmp_path):
    """The bound above is only a guard if the classifier can put something on the wrong side
    of it, so both sides are shown on real CLI runs over fixtures — a node that merely recited
    `TOLERATED_LIVE_CODES` could not fail.

    The collision pair is the code the live tree must never print: the run reports
    `DUPLICATE_TASK_ID`, that code is absent from the tolerated set, and `--strict` exits 2 on
    it, so one such line in the live run reddens the node above rather than sliding past it.
    The clean tree is the other side: no warning block at all, so `_structural_warnings`
    returns the empty list instead of reading the `  UNPARSEABLE: 0` counts line as a warning —
    a false positive there would make the tolerated-set bound vacuous in exactly the direction
    that matters, because every run would already be holding a code the set must cover.
    """
    _task_file(tmp_path, "104-artcraft-repo-sync", 104)
    _task_file(tmp_path, "104-flip-gate-daily-record", 104)
    rc, out = _linter(tmp_path, "--strict")
    assert "DUPLICATE_TASK_ID" in _warn_codes(out), out
    assert "DUPLICATE_TASK_ID" not in TOLERATED_LIVE_CODES
    assert rc == 2, out

    d = _mkd()
    _task_file(d, "41-clean-single-job", 41)
    rc_clean, out_clean = _linter(d, "--strict")
    assert _structural_warnings(out_clean) == [], out_clean
    assert _warn_codes(out_clean) == set(), out_clean
    assert rc_clean == 0, out_clean


def vt_default_dir() -> str:
    """`validate_tasks.DEFAULT_DIR`, as a string, so the live test above asks the
    linter about the tree the linter is actually pointed at rather than a guessed one."""
    from scripts.autonomy.validate_tasks import DEFAULT_DIR
    return str(DEFAULT_DIR)


# ── #4095: the doc's PROSE about a job's parent, against the file it describes ─────
#
# Everything above reconciles IDS — is this job in the two membership tables. It says nothing
# about a dependency SENTENCE, and that is how §Measure could state, of #82, "it declares no
# `depends_on`, so a late #81 does not hold it" while `82-nightly-retrieval-eval.md:17` had
# declared `depends_on: 81` since the vault commit `a01fa34f` (2026-10-29). The sentence is
# the inverse of what the scheduler does (`app/autonomy.py` reads `task.get("depends_on")`
# into `_dependency_refusal` and holds the child fail-closed, #558), and nothing gated it:
# `TEN_EDGES`/`_diagram_edges()` in `tests/test_autonomy_jobs_doc_claims.py` read only the
# fenced wiring block — that constant is `WIRING_EDGES` and holds twelve pairs since #4094,
# which redrew the diagram; the blind spot described here is unchanged by it —, that file's
# `WATCH_JOBS` probes the group tables, and the nodes that
# do read the live pair carry `@live_vault` — which `scripts/automod/gate.py`'s
# `TESTS_MARK_EXPR = "not live_vault and not fault_injection"` deselects at every gate.
#
# So these nodes grade `jm.dependency_claim_drift` on a FIXTURE doc beside a FIXTURE task
# directory: no vault read, gate-running, and seeded in both directions the way
# `membership_drift` above is. Each passage is one physical line so an asserted `line` is the
# passage's own line number and not an artefact of how the fixture is wrapped.


def dep_dir(tmp_path: Path, parents: "dict[int, int | None]") -> Path:
    """A task directory whose files declare exactly these parents: `{82: 81, 81: None}`.

    A `None` parent is written as a file with NO `depends_on` key rather than an empty one,
    because "declares nothing" must be the shape the live fleet actually has — #81's file
    carries no such key — and a blank `depends_on:` line would be a third state neither side
    produces.
    """
    d = tmp_path / "autonomy"
    d.mkdir(parents=True, exist_ok=True)
    for job, parent in parents.items():
        decl = f"depends_on: {parent}\n" if parent is not None else ""
        (d / f"{job}-seeded-job.md").write_text(
            f"---\ntype: autonomy\nid: {job}\n{decl}---\n\nb\n", encoding="utf-8")
    return d


def dep_line(doc: str, needle: str) -> int:
    """The line `needle` sits on, 1-based — so an asserted line is read off the fixture."""
    return 1 + next(i for i, ln in enumerate(doc.splitlines()) if needle in ln)


def test_a_passage_that_denies_a_parent_the_file_declares_is_reported(tmp_path):
    """The #4095 shape, seeded: a `**#82 …**` passage says "it declares no `depends_on`" and
    `82-….md` declares `depends_on: 81`. Exactly #82 is reported, with both sides named.

    The attribution is what this node is really about. The sentence carrying the claim does
    not contain the string "#82" at all — the id is in the run-in header four lines up, and
    the nearest id before the claim is `#81`, the PARENT. Checking nearest-id would have read
    #81's file (which genuinely declares nothing) and called the passage clean, which is what
    every earlier reader of this doc did. `PASSAGE_SUBJECT` is the only rule that lands the
    claim on the job the passage describes.
    """
    doc = (
        "## Measure: #60, #82\n"
        "\n"
        "**#82 must pass no flags.** It is ordered after #81's index maintenance by window "
        "only — it declares no `depends_on`, so a late #81 does not hold it.\n"
    )
    d = dep_dir(tmp_path, {82: 81, 81: None})

    found = jm.dependency_claim_drift(doc, d)
    assert [f.job for f in found] == ["#82"], (
        f"the denial was not attributed to the passage's own subject: "
        f"{[(f.job, f.doc_claim) for f in found]}")
    f = found[0]
    assert f.doc_claim == "declares no `depends_on`", f.doc_claim
    assert f.file_declares == "depends_on: 81", f.file_declares
    assert f.file == "82-seeded-job.md", f.file
    assert f.line == dep_line(doc, "must pass no flags"), (
        f"a reader needs the doc line to fix: got {f.line}")
    line = f.describe()
    assert line.startswith("DOC_DEPENDS: line "), line
    assert "declares no `depends_on`" in line and "depends_on: 81" in line, line


def test_the_matched_pair_reports_nothing(tmp_path):
    """Green control: the same doc with the edge stated is clean, so the finding above is the
    disagreement and not the parser reacting to prose about dependencies.

    This is the wording clause 1 requires in the live doc — the declared edge named, the
    dependency gate as the thing that can hold #82 behind #81, and the hour window kept as
    the ADDITIONAL ordering, per the doc's own rule that what orders a chain is the freshness
    half of `depends_on`, not the clock.
    """
    doc = (
        "## Measure: #60, #82\n"
        "\n"
        "**#82 must pass no flags.** It declares `depends_on: 81`, so the scheduler's "
        "dependency gate is what can hold #82 behind #81; the hour window is the additional "
        "ordering, not the only one.\n"
    )
    d = dep_dir(tmp_path, {82: 81, 81: None})
    assert jm.dependency_claim_drift(doc, d) == [], (
        "a doc that agrees with the files was reported: "
        f"{[(f.job, f.doc_claim, f.file_declares) for f in jm.dependency_claim_drift(doc, d)]}")


def test_a_claimed_parent_the_file_disagrees_with_names_both_values(tmp_path):
    """The second shape the item was filed with: the doc states a parent, the file states
    another — and a file that declares none is a third answer, spelled out.

    The row shape is also the attribution control for a TABLE row: the live #98 row reads
    "its `depends_on: 24` is an ordering *statement* only, since #24 runs six times a day",
    which names #60 one clause earlier. A row's first cell is its subject, so #98 is credited
    and #60 is not; mutating the same row to a parent its file does not declare has to name
    #98, never #60.
    """
    row = ("| #98 | daily | #24 | **Armed, 0 rows.** Its `depends_on: 24` is an ordering "
           "*statement* only, since #24 runs six times a day. |")
    d = dep_dir(tmp_path, {98: 24, 24: None, 60: None})

    assert jm.dependency_claim_drift(f"{row}\n", d) == [], (
        "the live #98 row's own claim was reported as drift")

    wrong = row.replace("`depends_on: 24`", "`depends_on: 60`")
    found = jm.dependency_claim_drift(f"{wrong}\n", d)
    assert [f.job for f in found] == ["#98"], (
        f"a row's dependency claim was attributed to another id in the row: "
        f"{[(f.job, f.doc_claim) for f in found]}")
    assert found[0].doc_claim == "declares `depends_on: 60`", found[0].doc_claim
    assert found[0].file_declares == "depends_on: 24", found[0].file_declares

    orphan = dep_dir(tmp_path / "orphan", {98: None, 24: None, 60: None})
    found = jm.dependency_claim_drift(f"{row}\n", orphan)
    assert len(found) == 1 and found[0].job == "#98", found
    assert found[0].file_declares == "no depends_on field", found[0].file_declares


def test_a_denial_between_two_jobs_blames_neither_that_the_prose_credits(tmp_path):
    """§Measure's #70/#83 sentence: "there is no `depends_on` between them, and #83's own is
    `58`" — true of #70 (which declares nothing) and FALSE if read of #83, whose file declares
    `depends_on: 58`.

    This is the false-positive control for the denial pattern, and the reason `is `N`` is
    parsed into `credited` before the absent-claim pass runs: a check that accused #83 would
    be wrong about a job the sentence itself credits with a parent, and the first real use of
    this function would have had to be silenced by hand.
    """
    doc = (
        "## Measure: #60, #82\n"
        "\n"
        "**#70 owns half of it.** #70's findings are advisory and reach #83 only if #83 "
        "happens to look — there is no `depends_on` between them, and #83's own is `58`.\n"
    )
    d = dep_dir(tmp_path, {70: None, 83: 58, 58: 57})
    assert jm.dependency_claim_drift(doc, d) == [], (
        f"{[(f.job, f.doc_claim, f.file_declares) for f in jm.dependency_claim_drift(doc, d)]}")


def test_a_wrapped_line_beginning_with_an_id_does_not_cut_the_passage(tmp_path):
    """The parser bug this round hit while writing it, pinned: a paragraph line that OPENS
    with an id reference — §Measure's "#3454, whose test now reads the conjunction's own terms"
    — is not a heading, and treating it as one split the #82 passage in half.

    The split is not cosmetic. The `**#82 …**` subject lands in the first half and the denial
    in the second, so the second half has no subject and the check goes silent on the exact
    sentence #4095 was filed for. A `startswith("#")` test looked right against the doc's own
    headings and was wrong against its prose.
    """
    doc = (
        "## Measure: #60, #82\n"
        "\n"
        "**#82 must pass no flags.** The comment block introducing those knobs counted them\n"
        "#3454, whose test now reads the conjunction's own terms out of that file. It is\n"
        "ordered after #81's index maintenance by window only — it declares no `depends_on`.\n"
    )
    d = dep_dir(tmp_path, {82: 81, 81: None})
    found = jm.dependency_claim_drift(doc, d)
    assert [f.job for f in found] == ["#82"], (
        f"a paragraph line opening with an id was read as a heading and lost the subject: "
        f"{[(f.job, f.doc_claim) for f in found]}")


def test_a_fleet_wide_count_and_the_review_log_are_not_mined_for_claims(tmp_path):
    """The two things this check must NOT report, because a check that cries wolf on the live
    doc gets switched off: a COUNT of declarers, and the review log's own corrections.

    §The wiring's "29 of the 39 tasks (2026-10-12) declare no dependency at all: ten jobs name
    a parent" matches the denial pattern over a sentence with no id to attribute it to, and
    its replacement "Those five jobs declare nothing else in the fleet can see" opens with
    ids belonging to the OTHER sentence's roster — a fleet count is not eleven per-job claims.
    And §Review log's #4095 entry quotes "`depends_on: 106`" precisely to record that no row
    states it; parsing a narration of an edit as a job description would report the
    correction that closes this class as drift in it.
    """
    doc = (
        "## The wiring\n"
        "\n"
        "Those five jobs declare nothing else in the fleet can see. 29 of the 39 tasks\n"
        "(2026-10-12) declare no dependency at all: ten jobs name a parent, and only nine of\n"
        "them are drawn.\n"
        "\n"
        "**#107 is new here.** Neither #100 nor #105 nor #107 declares a parent.\n"
        "\n"
        "## Review log\n"
        "\n"
        "### #4095 — §Measure says #82 declares no `depends_on`, and the row asserts\n"
        "`depends_on: 106` while its file declares no such field.\n"
    )
    d = dep_dir(tmp_path, {100: None, 105: None, 107: None, 82: 81, 81: None})
    found = jm.dependency_claim_drift(doc, d)
    assert found == [], (
        f"a fleet-wide count or a review-log correction was reported as a per-job claim: "
        f"{[(f.job, f.doc_claim, f.line) for f in found]}")


def test_the_dependency_nodes_carry_no_live_vault_mark():
    """The mark is the point of #4095, read off this file's own AST rather than asserted once.

    The premise is that the reconciling nodes which could have seen the #82 sentence carry
    `@live_vault` and so never run at a gate (`scripts/automod/gate.py`'s `TESTS_MARK_EXPR =
    "not live_vault and not fault_injection"`); #3270's reasoning bank scores a clause pinned
    only by such a node as pinned by nothing. So a node that merely re-stated that rule in
    prose would not survive someone decorating the new nodes with the mark they were written
    to avoid.
    """
    src = Path(__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    dep_nodes = [n for n in tree.body
                 if isinstance(n, ast.FunctionDef) and n.name.startswith("test_")
                 and "dependency_claim_drift" in (ast.get_source_segment(src, n) or "")]
    assert len(dep_nodes) >= 5, (
        f"the dependency-claim class is barely present: {[n.name for n in dep_nodes]}")
    marked = [n.name for n in dep_nodes
              if any(getattr(d, "attr", "") == "live_vault" for d in n.decorator_list)]
    assert not marked, (
        f"a node gated on the live vault cannot fail a gate, which is the failure #4095 was "
        f"filed against: {marked}")


# ── The committed doc against the live fleet, through the seam the linter uses ────────
#
# Everything above this line runs on `tmp_path` and never reads the vault, which is what makes
# it gate-effective. These two nodes are the deliberate exception, and they are the only ones
# that can be: the artefact this class exists to keep honest is ONE committed doc beside ONE
# real task directory, so a fixture pair proves the mechanism and nothing about the drift. They
# ask `validate_tasks.doc_membership_warnings` — the function that prints the finding and sets
# the exit code a fleet change runs against — rather than the parser, so the seam is covered by
# the same assertion. `test_the_live_tree_invariant_rejects_a_warning_that_is_not_membership_drift`
# already proves this seam can receive a DOC_DEPENDS warning and the strict mode will not wave
# it through; this closes the half it left open by showing the seam emitting one.

def _live_doc_dependency_warnings(tmp_path, *, mutate=None):
    """`doc_membership_warnings` over the committed doc and the live task dir, DOC_DEPENDS only.

    `mutate`, when given, rewrites the doc text first and the pair is written under `tmp_path`
    so the run grades the drift rather than the clean pair. Returns the warnings and the doc
    text actually graded, because a caller asserting "the report names line 1246" needs the
    line number read off THAT text, not off the file on disk.
    """
    from scripts.autonomy.validate_tasks import doc_membership_warnings

    live = Path(vt_default_dir())
    if not any(live.glob("[0-9]*-*.md")):
        pytest.skip(f"the live task directory is not populated here ({live})")
    doc = (ROOT / "architecture" / "autonomy-jobs.md").read_text(encoding="utf-8")
    if mutate is None:
        path = ROOT / "architecture" / "autonomy-jobs.md"
    else:
        doc = mutate(doc)
        path = tmp_path / "autonomy-jobs.md"
        path.write_text(doc, encoding="utf-8")
    warns = [w for w in doc_membership_warnings(live, path) if "DOC_DEPENDS" in w]
    return warns, doc


_CORRECTED_82_EDGE = re.compile(
    r"What orders\s+it behind #81's index maintenance.*?#82 back", re.S)


def _deny_82s_parent(doc: str) -> str:
    """Put §Measure's stale sentence back into the committed doc, verbatim as filed.

    Matched across the doc's hard wraps rather than by a flat literal: the sentence is three
    lines long, so a one-line `str.replace` finds nothing and returns the input unchanged, and a
    control that mutates nothing reports the same clean answer as a check that is working. The
    `assert` below is what makes that failure mode loud instead of green.
    """
    hit = _CORRECTED_82_EDGE.search(doc)
    assert hit is not None, (
        "the corrected #82 edge sentence is not in architecture/autonomy-jobs.md where this "
        "control expects it — re-point the control, or the doc lost the clause it pins")
    return doc.replace(
        hit.group(0),
        "It is ordered after #81's index maintenance by window only — it declares no "
        "`depends_on`, so a late #81 does not hold it")


def test_the_committed_doc_agrees_with_the_live_fleet_about_every_parent(tmp_path):
    """The doc and the fleet agree about every `depends_on` the doc states, measured now.

    Zero findings, not zero findings-about-#82: clause 1's own correction is the reason a
    whole-doc assertion is available, and it is the rail that catches the next job whose prose
    falls behind its file — the failure mode #4095 was filed against, in which the fleet moved
    (`a01fa34f` put `depends_on: 81` into #82's file) and the doc went on denying it for 17 days
    because nothing ever asked the pair the question together.
    """
    warns, _ = _live_doc_dependency_warnings(tmp_path)
    assert warns == [], (
        "the committed doc misdescribes some job's parent. Fix the SENTENCE in "
        "architecture/autonomy-jobs.md — a new `depends_on` appearing in a task file is not "
        f"drift and is never reported, so a finding here is always the doc lagging: {warns}")


def test_the_linter_names_the_stale_sentence_when_the_doc_lags_the_fleet(tmp_path):
    """The control, and clause 4's finding seen from the real fleet's side.

    The committed doc with its #82 sentence restored to the as-filed wording must produce
    EXACTLY one warning, blamed to #82, naming the live file and the parent that file declares
    — read off `82-….md` rather than hard-coded, so this stays true if #82's parent ever moves
    while staying a lie in the doc. Zero findings would mean the seam is deaf on the real tree
    no matter how many fixture pairs it grades; two or more would mean the check cannot be
    switched off without also muting an unrelated job.
    """
    warns, _ = _live_doc_dependency_warnings(tmp_path, mutate=_deny_82s_parent)
    assert len(warns) == 1, f"expected exactly the #82 finding, got: {warns}"
    w = warns[0]
    assert w.startswith("#82: DOC_DEPENDS: line "), w
    assert "declares no `depends_on`" in w, w
    eight_two = sorted(Path(vt_default_dir()).glob("82-*.md"))
    assert len(eight_two) == 1, f"#82 must have exactly one task file, saw {eight_two}"
    parent = [ln.split(":", 1)[1].strip()
              for ln in eight_two[0].read_text(encoding="utf-8").splitlines()
              if ln.startswith("depends_on:") and ln.split(":", 1)[1].strip().isdigit()]
    assert parent, f"{eight_two[0].name} declares no numeric depends_on"
    assert eight_two[0].name in w and f"depends_on: {parent[0]}" in w, w


# ── The census sentence: #4962 arms the read the gate can see ────────────────
#
# Everything above this line reconciles the doc's two TABLES. This section reconciles the two
# FIGURES in its orphaned-skill sentence — "`skill_name` returns 59 values across the 59
# id-prefixed task files (measured 2026-12-06)" at
# `architecture/autonomy-jobs.md:1244-1245` — which are typed by hand and rot in the same way,
# for a sharper reason: the second figure counts every id-prefixed file the board holds, so it
# is wrong from the moment the next task lands. Three landings left it behind (#4727, #4737,
# #4917); the #117 land then reddened four tests at its base and needed a hot fix. The only node
# that re-derived the pair, `tests/test_autonomy_jobs_doc_claims.py::
# test_the_orphan_skill_claim_still_matches_the_live_board`, carries `@live_vault` — deselected
# by `scripts/automod/gate.py`'s `TESTS_MARK_EXPR` — so nothing on a landing path could see it.
#
# Same discipline as the tables above: every failure MODE is seeded here, and the live pair is
# asked only the standing question at the foot of the file. `jm.skill_census` is the read,
# `jm.census_advisory` the one sentence it produces, and both surfaces that print it
# (`scripts/autonomy/validate_tasks.py`'s linter, `scripts/automod/vault_round.py`'s landing
# door) share them, so a node below that pins the read pins both printings at once.

CENSUS_STATED = ("`skill_name` returns {declared} values across the {files} id-prefixed task "
                 "files (measured 2026-12-07).")


def census_doc(*, stated_declared: int, stated_files: int, wrap: bool = True) -> str:
    """A doc whose census sentence claims exactly these two figures.

    `wrap=True` breaks the line after `across the`, because that is what the real markdown does
    at `architecture/autonomy-jobs.md:1244-1245`. The default is the wrapped shape on purpose:
    the live sentence is the one this has to match, and an unwrapped-only pattern is the false
    negative that would leave the real claim unchecked — which reads as silence, not as an error.
    """
    sentence = CENSUS_STATED.format(declared=stated_declared, files=stated_files)
    if wrap:
        sentence = sentence.replace(" values across the ", " values\nacross the ")
    return f"## The board\n\n{sentence}\n"


def census_board(tmp_path: Path, ids, *, skills: dict[int, str] | None = None,
                 extra: tuple[str, ...] = ()) -> Path:
    """A board of `ids` whose files DECLARE skills, which membership fixtures never needed.

    `skill_name:` is what the first figure counts, so a census fixture has to carry it:
    `fixture_dir` above writes bare files, and a board of bare files re-derives zero declared
    values whatever it holds — a fixture that then asserted `declared == 3` would pass against
    a rule that ignored the field completely. `skills` maps id → value, defaulting to one
    distinct value per id. `extra` adds NON-id-prefixed `*.md` names, which the doc's command
    globs but its id-prefix filter drops.
    """
    d = tmp_path / "autonomy"
    d.mkdir(parents=True, exist_ok=True)
    for i in ids:
        skill = (skills or {}).get(i, f"skill-{i}")
        (d / f"{i}-job.md").write_text(f"---\ntype: autonomy\nskill_name: {skill}\n---\n\nb\n",
                                       encoding="utf-8")
    for name in extra:
        (d / name).write_text("---\ntype: note\n---\n\nprose about the board\n",
                              encoding="utf-8")
    return d


def test_the_census_read_names_stated_and_live_for_a_board_the_doc_lags(tmp_path):
    """Clause 1, the shape this was filed over: 58 files on the board, the doc still saying 57.

    Fifty-eight because that is the real board's order of magnitude and the real number the doc
    lagged at, and because a fixture with three files would pass against a read that matched a
    two-digit figure with a pattern tuned to two digits. The sentence is the WRAPPED shape, so
    this node fails if the match stops flattening whitespace — the exact shape a raw-line match
    returns nothing for, and nothing is what the nightly-only check has been reporting.
    """
    d = census_board(tmp_path, range(1, 59))
    doc = census_doc(stated_declared=57, stated_files=58)

    got = jm.skill_census(doc, d)
    assert got["status"] == "drift", f"a board of 58 files against a doc claiming 57: {got}"
    assert (got["stated_declared"], got["stated_files"]) == (57, 58), got
    assert (got["declared"], got["task_files"]) == (58, 58), got

    line = jm.census_advisory(got, doc=tmp_path / "autonomy-jobs.md")
    assert "returns 57 values across the 58 id-prefixed task files" in line, line
    assert "58 declared values across 58" in line, line


def test_the_census_read_counts_by_the_doc_s_own_rule_not_a_second_one(tmp_path):
    """Clause 1's other half: which files count, and how a value is counted once.

    The four numbers below are the doc's own rule read four ways, and each one is a different
    way to get it wrong: `files` is every `*.md` (4, including `notes.md`, because the doc's
    command globs `*.md`); `task_files` is the id-prefixed subset (3); `declared` folds
    duplicates (2, not 3 — `10-a` and `11-b` name the same skill, and the figure the sentence
    gives is DISTINCT values, which is why the doc's own command is `sort -u`); and a doc that
    claims the un-folded 3 is the drift this catches. A second counting rule anywhere would
    disagree with the printed command, which is how the doc and its tests came to differ.
    """
    d = census_board(tmp_path, (10, 11, 12), skills={10: "alpha", 11: "alpha", 12: "gamma"},
                     extra=("notes.md",))
    agreed = jm.skill_census(census_doc(stated_declared=2, stated_files=3), d)
    assert agreed["status"] == "ok", agreed
    assert (agreed["files"], agreed["task_files"], agreed["declared"]) == (4, 3, 2), agreed

    folded = jm.skill_census(census_doc(stated_declared=3, stated_files=3), d)
    assert folded["status"] == "drift", (
        f"two files naming one skill were counted twice: {folded}")
    assert (folded["declared"], folded["task_files"]) == (2, 3), folded


def test_the_census_read_is_unchecked_never_in_sync_when_it_cannot_run(tmp_path):
    """Clause 2: an unreadable doc, a doc with no such sentence, and no board at all.

    All three must come back `unchecked`, and none of them may come back `ok`, because `ok` is
    the answer that closes the question. A read that reported agreement when its pattern missed
    would certify a doc whose sentence had been deleted — and deletion is the cheapest way to
    pass any check, so this is the leg that stops the arm being satisfied by losing the claim.
    The advisory is empty for all three too: a sentence naming figures nobody measured is worse
    than the silence, because it is indistinguishable from a real finding.
    """
    d = census_board(tmp_path, (10, 11), )
    for label, got in (
            ("unreadable doc", jm.skill_census(None, d)),
            ("no such sentence", jm.skill_census("## The board\n\nnothing claims a count\n", d)),
            ("no board", jm.skill_census(census_doc(stated_declared=2, stated_files=2),
                                         tmp_path / "nowhere")),
    ):
        assert got["status"] == "unchecked", f"{label} reported {got}"
        assert (got["stated_declared"], got["stated_files"]) == (None, None), f"{label}: {got}"
        assert jm.census_advisory(got, doc=tmp_path / "autonomy-jobs.md") == "", label
        assert got["why"], f"{label} came back unchecked without saying why: {got}"


def test_the_census_read_agrees_when_both_figures_match_the_board(tmp_path):
    """Clause 2's clean edge, on a board that is NOT the drifted one.

    Without this leg the arm could be a machine that always says drift, and the first report
    would train everyone to ignore it — the fate of a warning with no false-positive discipline.
    """
    d = census_board(tmp_path, (7, 8, 9))
    got = jm.skill_census(census_doc(stated_declared=3, stated_files=3), d)
    assert got["status"] == "ok", got
    assert got["stated_declared"] == got["declared"] == 3, got
    assert got["stated_files"] == got["task_files"] == 3, got
    assert jm.census_advisory(got, doc=tmp_path / "autonomy-jobs.md") == ""


def test_the_census_read_touches_no_journal_and_no_store(tmp_path, monkeypatch):
    """Clause 1's word `pure`, made checkable: the read may only look at what it is handed.

    `jm.journal_path` is the one live path this module resolves, and `report_at_filing` writes
    the drift journal through it — so the spy below makes any journal access by the census read
    an instant failure rather than a row in a real store that the owed-check job reads a month
    from now. `~/lloyd-data/_pipeline/arch-review/membership-drift.jsonl` already carries
    fixture rows from the refused round for #4962, which is precisely the mess this prevents:
    an advisory that published a row would add to it, and an age derived from prior rows would
    then count fixtures as history.
    """
    calls: list[str] = []
    monkeypatch.setattr(jm, "journal_path", lambda *a, **k: calls.append("journal_path"))
    d = census_board(tmp_path, (10, 11))
    before = sorted(p.name for p in d.iterdir())

    got = jm.skill_census(census_doc(stated_declared=10, stated_files=11), d)
    jm.census_advisory(got, doc=tmp_path / "autonomy-jobs.md")

    assert calls == [], f"the census read resolved the journal: {calls}"
    assert sorted(p.name for p in d.iterdir()) == before, "the read modified the board"
    assert not (tmp_path / "arch-review").exists(), "the read wrote under the pipeline dir"


def test_the_census_code_is_not_on_the_list_of_live_tolerances():
    """Why `DOC_SKILL_CENSUS` is not a third tolerated code, unlike its two neighbours.

    `TOLERATED_LIVE_CODES` above excuses `DOC_MEMBERSHIP` and `DRIFT_UNCLOSED` because the two
    tables lag as a matter of routine and a `--strict` rung may not go red for something no
    agent on the box is allowed to edit. The census is not that: this round exists to close it,
    and the live pair agrees (`architecture/autonomy-jobs.md:1244-1245` states 59 and 59, and
    the board re-derives 59 and 59), so excusing the code would defuse the arm on the first
    report. If it ever prints over the live pair, the fix is to retype the two figures in the
    one sentence — which is what the advisory says, in the same words, in both surfaces.
    """
    assert "DOC_SKILL_CENSUS" not in TOLERATED_LIVE_CODES, (
        "tolerating the census code on the live tree would silence the very drift #4962 arms "
        "the guard for; retype the doc's two figures instead")
