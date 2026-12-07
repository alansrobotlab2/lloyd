"""#4262: the witness naming-convention report — reading-date stays, self-declaration is checkable.

Every node builds its own temporary vault (a real git repo) so the report reads
`git ls-files` exactly as it does over `~/obsidian`, and never touches the real one.
"""
from __future__ import annotations

import ast
import inspect
import os
import sqlite3
import subprocess
from pathlib import Path

import pytest

from scripts.automod import backlog as B
from scripts.maintenance import witness_naming_report as W

REPO = Path(__file__).resolve().parents[1]
STORE = "backlog/data/2026-01-02.7-store-x.db"


def _git(vault: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(vault), "-c", "user.name=t", "-c", "user.email=t@t",
         "-c", "commit.gpgsign=false", *args],
        capture_output=True, text=True, check=True).stdout


def _db(path: Path, *, stamp: str | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE queue (id INTEGER, kind TEXT)")
    con.execute("INSERT INTO queue VALUES (1, 'scheduled-task')")
    if stamp == "kv":            # 2026-11-06.3850-lloyd-data-usage.db's shape
        con.execute("CREATE TABLE witness_meta (key TEXT, value TEXT)")
        con.execute("INSERT INTO witness_meta VALUES ('source_store', 'usage.db, read-only')")
    elif stamp == "columnar":    # 2026-11-07.3907-lloyd-data-workers.db's shape
        con.execute("CREATE TABLE witness_meta (captured_at TEXT, source TEXT, "
                    "source_bytes INTEGER, rows INTEGER, note TEXT)")
        con.execute("INSERT INTO witness_meta VALUES ('2026-11-10T00:05:30Z', 'workers.db', "
                    "32935936, 14433, 'CAPTURE READING, NOT A 2026-11-07 SNAPSHOT')")
    con.commit()
    con.close()


@pytest.fixture
def vault(tmp_path):
    v = tmp_path / "vault"
    (v / "backlog" / "data").mkdir(parents=True)
    _git(v, "init", "-q")
    (v / ".gitignore").write_text("backlog/data/*.db-wal\nbacklog/data/*.db-shm\n"
                                  "backlog/data/*.sqlite*-wal\nbacklog/data/*.sqlite*-shm\n")
    _db(v / STORE)
    _git(v, "add", "-A")
    _git(v, "commit", "-qm", "seed")
    return v


def _commit(v: Path, msg: str = "x") -> None:
    _git(v, "add", "-A")
    _git(v, "commit", "-qm", msg)


@pytest.mark.parametrize("shape", ["kv", "columnar"])
def test_an_unstamped_store_is_named_and_a_witness_meta_table_clears_it(vault, shape):
    """Clause 1: listed with no stamp and no note; gone once `witness_meta` exists, in
    either committed schema — detection is by table name."""
    r = W.report(vault)
    assert r["unstamped_stores"] == [STORE], r
    assert STORE in W.render(r)

    (vault / STORE).unlink()
    _db(vault / STORE, stamp=shape)
    _commit(vault)
    r = W.report(vault)
    assert STORE not in r["unstamped_stores"], (shape, r)
    assert r["dated"] == 1


def test_an_uncommitted_store_is_not_reported(vault):
    _db(vault / "backlog/data/2026-01-03.8-loose.db")
    assert "backlog/data/2026-01-03.8-loose.db" not in W.report(vault)["unstamped_stores"]


@pytest.mark.parametrize("note", [
    "2026-01-02.7-store-x-witness.md",       # `-witness.md`, shared <date>.<id> prefix
    "2026-01-02.7-queue-kinds.witness.md",   # `.witness.md`, prefix shared, stem differs
    "store-x.db.witness.md",                 # no <date>.<id>- prefix at all
    "store-x-witness.md",                    # no prefix, extension dropped
])
def test_either_note_spelling_satisfies_the_sibling_arm(vault, note):
    """Clause 2."""
    assert W.report(vault)["unstamped_stores"] == [STORE]
    (vault / "backlog/data" / note).write_text("captured 2026-01-04T00:00Z\n")
    _commit(vault)
    assert W.report(vault)["unstamped_stores"] == [], note


def test_a_note_for_another_item_does_not_clear_it(vault):
    (vault / "backlog/data/2026-01-02.8-store-x-other-witness.md").write_text("x\n")
    (vault / "backlog/data/other.db.witness.md").write_text("x\n")
    _commit(vault)
    assert W.report(vault)["unstamped_stores"] == [STORE]


def test_text_artifacts_are_counted_apart_and_only_a_note_clears_them(vault):
    # The `.md` here deliberately does NOT share the artifact's `<date>.<id>-` prefix:
    # one that does is a family note and clears the artifact (#4874, pinned by
    # `test_a_plain_md_sharing_the_date_id_prefix_clears_the_text_artifact`). What this
    # node keeps is the half that did not change: a `.md` is never itself an artifact, and
    # a text artifact with no note of either arm stays flagged.
    (vault / "backlog/data/2026-01-05.9-ledger.jsonl").write_text('{"a": 1}\n')
    (vault / "backlog/data/2026-01-05-readme.md").write_text("not an artifact\n")
    _commit(vault)
    r = W.report(vault)
    assert r["unstamped_text"] == ["backlog/data/2026-01-05.9-ledger.jsonl"], r
    assert r["dated"] == 2, "a .md file is never a dated artifact"
    (vault / "backlog/data/2026-01-05.9-ledger.witness.md").write_text("x\n")
    _commit(vault)
    assert W.report(vault)["unstamped_text"] == []


def test_sidecars_are_counted_by_directory_scan_where_git_status_sees_nothing(vault):
    """Clause 3."""
    _db(vault / "backlog/data/kg.sqlite")
    _commit(vault)
    shm = vault / (STORE + "-shm")
    wal = vault / "backlog/data/kg.sqlite-wal"
    shm.write_bytes(b"\0" * 32768)
    wal.write_bytes(b"")
    porcelain = _git(vault, "status", "--porcelain", "--untracked-files=all")
    assert porcelain == "", f"the fixture must hide the sidecars from git status: {porcelain!r}"
    assert os.path.exists(shm) and os.path.exists(wal)

    r = W.report(vault)
    assert sorted(r["sidecars"]) == sorted([STORE + "-shm", "backlog/data/kg.sqlite-wal"]), r
    assert r["sidecars_indexed"] == []
    assert "2 SQLite sidecars beside tracked stores" in W.render(r)


def test_the_report_writes_nothing_and_no_commit_door_imports_it(vault, capsys):
    """Clause 4: report-only, structurally."""
    (vault / STORE).with_name("2026-01-02.7-store-x.db-shm").write_bytes(b"\0" * 8)
    before_status = _git(vault, "status", "--porcelain", "--untracked-files=all",
                         "--ignored")
    index = vault / ".git" / "index"
    before_index = (index.read_bytes(), index.stat().st_mtime_ns)
    before_tree = sorted((str(p.relative_to(vault)), p.stat().st_mtime_ns, p.stat().st_size)
                         for p in vault.rglob("*") if ".git" not in p.parts)

    assert W.main(["--vault", str(vault)]) == 0
    assert W.main(["--vault", str(vault), "--json"]) == 0
    assert STORE in capsys.readouterr().out

    # The index first: the test's own `git status` below may refresh it.
    assert (index.read_bytes(), index.stat().st_mtime_ns) == before_index, (
        "the report touched the vault index")
    assert _git(vault, "status", "--porcelain", "--untracked-files=all",
                "--ignored") == before_status
    after_tree = sorted((str(p.relative_to(vault)), p.stat().st_mtime_ns, p.stat().st_size)
                        for p in vault.rglob("*") if ".git" not in p.parts)
    assert after_tree == before_tree, "the report created, renamed or rewrote a file"

    for door in ("scripts/automod/vault_round.py", "scripts/util/vault-commit.sh"):
        text = (REPO / door).read_text(encoding="utf-8")
        assert "witness_naming_report" not in text, f"{door} wires the report into a land"


@pytest.mark.parametrize("fn", ["_witness_artifact", "_over_bound_extract_demand"])
def test_both_emitters_state_the_naming_ruling(fn):
    """Clause 5. The functions moved from `scripts/automod/backlog.py` into
    `scripts/automod/witness.py` (1868cb27) and are bound back onto `backlog`, so the
    source is read through the `backlog` name the clause cites."""
    src = inspect.getsource(getattr(B, fn))
    flat = " ".join(src.split())
    assert "a filename's date is the READING / demand date" in flat, fn
    assert "capture instant lives INSIDE the artifact" in flat, fn
    assert "Capture-date equality is deliberately NOT checked" in flat \
        or "capture-date equality is deliberately NOT checked" in flat, fn


def test_the_tree_now_names_witness_meta_in_python():
    """The item's own verification: `git grep -c witness_meta -- '*.py'` was empty."""
    out = subprocess.run(["git", "-C", str(REPO), "grep", "-l", "witness_meta", "--", "*.py"],
                         capture_output=True, text=True).stdout
    assert "scripts/maintenance/witness_naming_report.py" in out.split()


# ── #4746: the report's scope is a settled ruling, stated in the shipped docstring ──
#
# #4262's owed-check run of 2026-11-30 (`20261130_234244_owedcheck_617b`, logged
# 2026-12-01T07:45:12 in #4262's activity log, entry ending `follow_up: 4746`) ruled
# which of the two printed figures IS the report. The module — whose one and only
# commit until this round was 671cb708 (2026-11-25) — shipped the sentence that ASKED
# that question instead, so the one place the decision was meant to live kept
# re-opening it for every later reader and round. These nodes read the shipped TEXT and
# never call `report()`: the flagged-store count moves (stamped stores went 2→4 across
# 11-18→11-30, #4262's own evidence), so a node that measured the live vault would go
# red on an unrelated day with the ruling intact. Joined whitespace is the comparison
# because the deferral wraps across two source lines: the item's own
# `git grep -n 'owed-check.s to rule'` exits 1 on the UNEDITED file — the false green
# its triage names — while the joined form below was True before the change.

def _src_joined() -> str:
    """The whole module, every run of whitespace collapsed to a single space."""
    return " ".join(Path(W.__file__).read_text(encoding="utf-8").split())


def _docstring_joined() -> str:
    """Just the module docstring, joined — so a phrase living only in `render()`'s
    f-strings cannot answer a question about what the DOCSTRING says. `assert` on the
    `None` `ast.get_docstring` returns for a module with no docstring, so a stripped
    docstring names itself as the failure instead of raising AttributeError here."""
    doc = ast.get_docstring(ast.parse(
        Path(W.__file__).read_text(encoding="utf-8")))
    assert doc is not None, "the module has no docstring to state the ruling in"
    return " ".join(doc.split())


def test_the_docstring_stops_posing_the_settled_scope_question():
    """Clause 1. Both halves of the deferral are gone, and the naming-ruling citation
    the deferral sat under survives — so the edit deleted the question, not the
    section. Asserted against the joined SOURCE text, as the clause words it."""
    flat = _src_joined()
    assert "which of them is" not in flat
    assert "owed-check's to rule" not in flat
    assert "#4022's owed-check, 2026-11-19" in flat, (
        "line 4's citation is the ruling this module CHECKS, not the scope question; "
        "a clause forbidding the string `owed-check` outright is unsatisfiable")


def test_the_docstring_names_the_sqlite_store_arm_as_the_report():
    """Clause 2. The ruling reads as a decision, asserted against module source text
    rather than any live report count."""
    doc = _docstring_joined()
    assert "the SQLite store arm IS the report" in doc, doc[:600]


def test_the_docstring_demotes_the_text_figure_and_gives_the_reason():
    """Clause 3. Secondary tally, not a debt — and why: text has no in-artifact stamp
    convention, so a sibling witness note is a text artifact's only remedy."""
    doc = _docstring_joined()
    assert "text figure is a secondary tally, not a debt" in doc, doc[:600]
    assert ("text has no in-artifact stamp convention, so a sibling witness note is a "
            "text artifact's only remedy") in doc, doc[:600]


def test_the_docstring_dates_and_attributes_the_ruling_so_a_reader_can_re_derive_it():
    """Clause 4. Attribution, date, and the run's scoped figures cited as THAT RUN'S,
    which is what lets a later reader re-derive instead of re-open."""
    doc = _docstring_joined()
    assert "#4262's owed-check run of 2026-11-30" in doc, doc[:600]
    assert "20261130_234244_owedcheck_617b" in doc, "the run id, to go read"
    assert "22 flagged of 47 dated stores" in doc, doc[:600]


def test_the_two_figures_still_print_apart_and_the_exit_code_is_still_zero(vault, capsys):
    """Clause 5. The ruling is about SCOPE, not behaviour: `render()` still prints one
    figure per arm under its own heading, the text heading still names the stamp
    convention, and `main()` still returns 0. The no-writes and no-commit-door halves
    of clause 5 stay pinned by `test_the_report_writes_nothing_and_no_commit_door_imports_it`."""
    (vault / "backlog/data/2026-01-05.9-ledger.jsonl").write_text('{"a": 1}\n')
    _commit(vault)

    assert W.main(["--vault", str(vault)]) == 0
    out = capsys.readouterr().out
    assert "1 dated SQLite stores declare no capture instant" in out, out
    assert "1 dated text artifacts have no sibling witness note" in out, out
    assert "(text has no in-artifact stamp convention)" in out, out
    assert out.index("declare no capture instant") < out.index(
        "have no sibling witness note"), "the report arm still prints first"


# ── #4874: the family arm — a committed plain `.md` sharing the `<date>.<id>-` prefix ──
#
# #4682 landed the convention that one item's run publishes its extracts under one
# `<date>.<id>-` stem, with a dated note beside them; those notes are plain `.md`, not
# `-witness.md`. Until #4874 this module could not see them at all, and not for the reason
# it looks like: `report()` built its `notes` list already filtered to the witness suffixes
# (`_note_stem(n) is not None`), so a plain `.md` never reached the prefix test inside
# `has_sibling_note()` even once. Two edits, both pinned below — the collection and the
# arm. Measured as a counterfactual over the committed vault on 2026-12-04, the arm clears
# 41 of the 145 `unstamped_text` rows and 6 of the 22 `unstamped_stores` rows; clause B4's
# live re-measure is owed to the post-landing pass, so no node here reads the real vault.
#
# | clause | node |
#|---|---|
#| 4 a plain `.md` sharing the prefix clears it | `test_a_plain_md_sharing_the_date_id_prefix_clears_the_text_artifact`, `test_a_plain_md_sharing_the_prefix_clears_an_unstamped_store_too` |
#| 4 `NOTE_SUFFIXES` is unchanged | `test_note_suffixes_stay_the_witness_family` |
#| 5 a plain `.md` that does not share it clears nothing | `test_a_plain_md_that_does_not_share_the_prefix_clears_nothing`, `test_a_plain_md_in_another_directory_clears_nothing` |
#| 5 the real false-clear shape, pinned as the accepted cost | `test_the_family_arm_clears_a_note_about_a_different_extract` — INVERTED by #4943, see the table below |
#| 3 no write path and no `--record` flag | `test_the_module_gains_no_write_path_and_no_record_flag` |
#
# ── #4943: the family arm narrowed by note-name affinity ──────────────────────────
#
# #4874's own triage found the cost and called it owed to its owed-check pass: 3 of the 47
# rows the arm cleared were prefix-only, so a note documenting one extract cleared its
# siblings too. #4943 settles that ruling by narrowing the PLAIN `.md` half of the arm: the
# prefix is still necessary, and now the note must also NAME the artifact — as its own stem
# minus the prefix, or in its front matter under any key. The witness-suffix half is
# untouched, because a `-witness.md` note documents the run that published it.
#
# | clause | node |
#|---|---|
#| 1 a prefix-only plain note no longer clears | `test_the_family_arm_no_longer_clears_a_note_about_a_different_extract` |
#| 2 front matter naming the artifact clears, under any key | `test_a_plain_md_whose_front_matter_names_the_artifact_still_clears_it` |
#| 3 a witness note still clears a sibling it is not named for | `test_a_witness_note_still_clears_a_sibling_it_is_not_named_for`, `test_note_suffixes_stay_the_witness_family` |
#| 4 a plain note named for the artifact clears it (the six real stores) | `test_a_plain_md_named_for_the_artifact_clears_the_store_it_names` |
#| 5 the two #4874 nodes pass with a naming fixture, none deleted | `test_a_plain_md_sharing_the_date_id_prefix_clears_the_text_artifact`, `test_a_plain_md_sharing_the_prefix_clears_an_unstamped_store_too` |

TEXT = "backlog/data/2026-01-06.11-ledger.jsonl"
#: A real vault pair, quoted from #4874's triage: an item that published several extracts
#: under one id, only one of which the note documents.
GATE_ARTIFACT = "2026-10-14.2691-SM_20261014_080544-gate.json"


@pytest.fixture
def gate_json(vault):
    """The seeded vault plus the real gate.json whose note documents another extract."""
    (vault / "backlog" / "data" / GATE_ARTIFACT).write_text('{"ok": true}\n')
    _commit(vault)
    return vault


def test_a_plain_md_sharing_the_date_id_prefix_clears_the_text_artifact(vault):
    """#4874's clause 4, narrowed by #4943 and kept green by giving the fixture a naming
    stem: the prefix is still necessary, and now the note must also name the artifact.

    The fixture note used to be `2026-01-06.11-ledger-run.md` — prefix-sharing, and naming
    no artifact in particular, which is exactly the shape #4943 stops clearing (its stem
    `ledger-run` is neither `2026-01-06.11-ledger.jsonl` nor `ledger`). It is now
    `2026-01-06.11-ledger.md`, the surviving half of #4874's clause 4.

    The direct call is asserted too because it is the half that broke silently in #4874:
    widening only `has_sibling_note()` leaves `report()`'s pre-filtered `notes` list blind to
    plain `.md`, so the function passes this test while the report still flags the file.
    """
    (vault / TEXT).write_text('{"a": 1}\n')
    _commit(vault)
    assert W.report(vault)["unstamped_text"] == [TEXT]

    (vault / "backlog/data/2026-01-06.11-ledger.md").write_text("captured 2026-01-06\n")
    _commit(vault)
    assert W.report(vault)["unstamped_text"] == [], (
        "a committed plain .md sharing the `<date>.<id>-` prefix AND named for the artifact "
        "must clear it — if this is red while the direct call below is green, the note set "
        "in `report()` is filtering non-witness names out again")
    assert W.has_sibling_note("2026-01-06.11-ledger.jsonl",
                              ["2026-01-06.11-ledger.md"]) is True
    assert W.has_sibling_note("2026-01-06.11-ledger.jsonl",
                              ["2026-01-06.11-ledger-run.md"]) is False, (
        "#4943's narrowing: the prefix alone no longer clears")
    assert W.report(vault)["dated"] == 2, "a .md is still never a dated artifact"


def test_a_plain_md_sharing_the_prefix_clears_an_unstamped_store_too(vault):
    """#4874's clause 4 on the arm #4262 ruled IS the report, narrowed by #4943 to a note
    whose front matter names the store.

    The arm is not restricted to text: `has_sibling_note()` runs before the store/text split.
    The fixture used to be `2026-01-02.7-store-x-extract-notes.md` with no front matter at
    all — a stem that names nothing, the other prefix-only shape #4943 stops clearing. It now
    carries the `artifact:` key the live store notes carry, which is the half of #4874's
    clause 4 that survives: the 6 store rows it counted cleared were notes naming their own
    artifact.

    Pinning that the store arm moves at all is what makes the post-landing check — that no
    store row is cleared by a note that does not document it — a question with a yes-or-no
    answer.
    """
    assert W.report(vault)["unstamped_stores"] == [STORE]
    (vault / "backlog/data/2026-01-02.7-store-x-extract-notes.md").write_text(
        "---\nartifact: backlog/data/2026-01-02.7-store-x.db\n---\n"
        "captured 2026-01-02T00:00Z\n")
    _commit(vault)
    r = W.report(vault)
    assert r["unstamped_stores"] == [], r
    assert r["dated"] == 1


@pytest.mark.parametrize("note", [
    "2026-10-14.2692-lloyd-automod-promotions.md",   # a different item id
    "2026-10-15.2691-lloyd-automod-promotions.md",   # a different date
    "2026-10-14.269-lloyd-automod-promotions.md",    # the id, truncated
    "lloyd-automod-promotions.md",                   # no dated prefix at all
])
def test_a_plain_md_that_does_not_share_the_prefix_clears_nothing(gate_json, note):
    """Clause 5: the prefix is the arm, so anything short of it clears nothing.

    The four spellings are the ways a neighbouring note can LOOK related — same directory,
    same date, same item id, same words — and each must leave the artifact flagged.
    """
    (gate_json / "backlog/data" / note).write_text("another extract\n")
    _commit(gate_json)
    r = W.report(gate_json)
    assert r["unstamped_text"] == [f"backlog/data/{GATE_ARTIFACT}"], (note, r)


def test_a_plain_md_in_another_directory_clears_nothing(gate_json):
    """Clause 4's 'in the artifact's own directory', pinned on the other side."""
    other = gate_json / "backlog" / "data" / "sub"
    other.mkdir()
    (other / "2026-10-14.2691-lloyd-automod-promotions.md").write_text("elsewhere\n")
    _commit(gate_json)
    assert W.report(gate_json)["unstamped_text"] == [f"backlog/data/{GATE_ARTIFACT}"]


#: The live pair for clause 3: one run's witness note, beside two of that run's extracts.
WITNESS_NOTE = "2026-10-17.2874-SM_20261017_032627-witness.md"
SIBLING_GATE = "2026-10-17.2874-SM_20261017_032627-gate.json"
SIBLING_ATTEMPT = "2026-10-17.2874-SM_20261017_032627-gate-attempt2-tests-rung.json"
#: The six committed stores whose clearing note is named for them (#4874's 6 store rows).
WORKERS_STORE_IDS = ("2026-10-20.3089", "2026-10-30.3602", "2026-11-02.3713",
                     "2026-11-06.3547", "2026-11-06.3607", "2026-10-25.3321")


def test_the_family_arm_no_longer_clears_a_note_about_a_different_extract(gate_json):
    """Clause 1, and the INVERSION of `test_the_family_arm_clears_a_note_about_a_different_extract`
    — the node that pinned this same vault pair as #4874's ACCEPTED cost and said in its own
    message "if #4874's owed ruling tightened this to `artifact:`, rewrite this node to
    assert the flag instead". This round is that ruling executed.

    The pair is the real one: `2026-10-14.2691-lloyd-automod-promotions.md` beside
    `2026-10-14.2691-SM_20261014_080544-gate.json`. The committed note has no front matter at
    all — its first line is a heading — and never names the gate.json, so neither affinity
    #4943 adds can clear it: its stem minus the prefix, `lloyd-automod-promotions`, is not
    the artifact's bare name under any spelling, and there is no front matter to name a path.
    One of the 3 prefix-only rows #4874 counted; the OTHER arm it counted, a witness note
    clearing a sibling, stays clearing, pinned by
    `test_a_witness_note_still_clears_a_sibling_it_is_not_named_for`.
    """
    (gate_json / "backlog/data/2026-10-14.2691-lloyd-automod-promotions.md").write_text(
        "documents a different extract of item 2691\n")
    _commit(gate_json)
    assert W.report(gate_json)["unstamped_text"] == [f"backlog/data/{GATE_ARTIFACT}"], (
        "the prefix-only clear came back: a plain .md clears an artifact only when it names "
        "it, by stem or in its front matter")
    assert W.has_sibling_note(GATE_ARTIFACT,
                              ["2026-10-14.2691-lloyd-automod-promotions.md"]) is False, (
        "the arm itself, not just the report: same directory, same `<date>.<id>-` prefix, "
        "no affinity — no clear")


def test_a_plain_md_whose_front_matter_names_the_artifact_still_clears_it(gate_json):
    """Clause 2: the front-matter arm, keyed on nothing but the path.

    Seeded on the live shape that survives the narrowing —
    `2026-11-22.4483-lloyd-automod-promotions.md` names
    `2026-11-22.4483-SM_20261121_105002-gate.json` under `companion:`, not `artifact:`.
    #4943's triage counted `artifact` on 41 notes, `witness_of` 3, `labels_file` 2, and one
    each under `witnesses`, `reference`, `extract`, `companion` and `adjudicates`, so the
    arm asks only whether the block names this artifact's file, never which key said it: a
    whitelist would flag a note that states in its own header which file it documents.

    Both value spellings the live notes really use are seeded: the vault-relative path
    (`backlog/data/…`, the `companion:` and most `artifact:` notes) and the bare name (the
    `artifact: 2026-11-07.4150-lloyd-data-usage.jsonl` spelling).
    """
    for key, value in (("companion", f"backlog/data/{GATE_ARTIFACT}"),
                       ("artifact", f"backlog/data/{GATE_ARTIFACT}"),
                       ("witness_of", GATE_ARTIFACT),
                       ("adjudicates", GATE_ARTIFACT)):
        (gate_json / "backlog/data/2026-10-14.2691-lloyd-automod-promotions.md").write_text(
            f"---\n{key}: {value}\n---\ndocuments the gate.json of item 2691\n")
        _commit(gate_json)
        assert W.report(gate_json)["unstamped_text"] == [], (key, value)
        assert W.has_sibling_note(
            GATE_ARTIFACT, ["2026-10-14.2691-lloyd-automod-promotions.md"],
            gate_json / "backlog" / "data") is True, (key, value)


def test_a_witness_note_still_clears_a_sibling_it_is_not_named_for(vault):
    """Clause 3: the narrowing is the PLAIN `.md` half of the family arm, and nothing else.

    The live trio is `2026-10-17.2874-SM_20261017_032627-witness.md` beside that same run's
    `-gate.json` and `-gate-attempt2-tests-rung.json` — two extracts, one note. Strip
    `-witness.md` and the stem is `2026-10-17.2874-SM_20261017_032627`, which is neither
    artifact's name under any spelling, so the prefix is the only arm that can clear them —
    and clause 3 keeps it, because a witness note documents the RUN and everything the run
    published under its own prefix. Whether those surviving 7 clears should tighten too is
    #4943's owed ruling; this node pins that this round did not decide it.
    """
    (vault / "backlog/data" / SIBLING_GATE).write_text('{"ok": true}\n')
    (vault / "backlog/data" / SIBLING_ATTEMPT).write_text('{"ok": true}\n')
    (vault / "backlog/data" / WITNESS_NOTE).write_text("captured 2026-10-17\n")
    _commit(vault)
    r = W.report(vault)
    assert r["unstamped_text"] == [], r
    assert W.has_sibling_note(SIBLING_GATE, [WITNESS_NOTE]) is True, (
        "a witness note clearing its own run's sibling is #4874's convention, untouched by "
        "#4943; only a plain .md was narrowed")


@pytest.mark.parametrize("date_id", WORKERS_STORE_IDS)
def test_a_plain_md_named_for_the_artifact_clears_the_store_it_names(vault, date_id):
    """Clause 4: the stem half of the new condition, seeded with the six REAL ids, so the
    store clears that live today are pinned rather than assumed.

    Every pair is the real shape on disk — `2026-10-20.3089-lloyd-data-workers.md` beside
    `2026-10-20.3089-lloyd-data-workers.db`, no front matter needed. The note's stem minus
    its `<date>.<id>-` prefix is `lloyd-data-workers`, the artifact's bare name with the `.db`
    dropped; the `.db` spelling is the other acceptance, and the last assert is the negative
    that makes the pair mean something: the same id with a note named for a different extract
    must still flag the store.
    """
    store = f"{date_id}-lloyd-data-workers.db"
    note = f"{date_id}-lloyd-data-workers.md"
    _db(vault / "backlog/data" / store)
    (vault / "backlog/data" / note).write_text("captured, no front matter\n")
    _commit(vault)
    r = W.report(vault)
    assert f"backlog/data/{store}" not in r["unstamped_stores"], (
        store, r["unstamped_stores"])
    assert W.has_sibling_note(store, [note]) is True
    assert W.has_sibling_note(store, [f"{date_id}-lloyd-automod-promotions.md"]) is False, (
        "the note beside the store must name it; sharing the item id is not documentation")


def test_note_suffixes_stay_the_witness_family():
    """Clause 4's constraint: the widening is the prefix arm's, never `NOTE_SUFFIXES`'."""
    assert W.NOTE_SUFFIXES == (".witness.md", "-witness.md"), W.NOTE_SUFFIXES
    assert W._note_stem("2026-01-02.7-store-x-extract-notes.md") is None, (
        "a plain .md must have no stem, or the stem arm would clear on file name alone")


def test_the_module_gains_no_write_path_and_no_record_flag():
    """Clause 3, pinned structurally rather than only by the vault-tree snapshot.

    `test_the_report_writes_nothing_and_no_commit_door_imports_it` proves the property by
    observation; that node passes for a module that has no writer at all, so it cannot see
    a `--record` flag being ADDED and left uncalled — the exact shape #2858 had to file a
    caller for. This node reads the syntax tree: no call that could create or grow a file,
    and no flag that would ask for one.
    """
    src = Path(W.__file__).read_text(encoding="utf-8")
    assert "--record" not in src and "--state-dir" not in src, (
        "the report grew a recording flag; the weekly job owns the append "
        "(scripts/maintenance/witness_naming_journal.py)")
    writers = {"open", "write_text", "write_bytes", "touch", "mkdir", "makedirs",
               "append_event", "rename", "replace", "unlink"}
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Call):
            fn = node.func
            name = fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", "")
            assert name not in writers, (
                f"{name}() at line {node.lineno}: the report module must stay write-free")


def test_the_sibling_widening_rewrote_neither_protected_citation():
    """Clause B5. #4746's entry-2 ruling protects the BYTES of a dated attribution: the
    '22 flagged of 47 dated stores' citation in the module docstring and the same literal
    this file's own docstring node asserts.

    Widening the sibling arm is a behaviour change in two functions and the note set; it has
    no bearing on what was measured on 2026-11-30. A diff that restated those figures to
    match its own new counts would be rewriting an attribution to make the series look
    self-consistent — which is exactly what a reader re-deriving the ruling depends on not
    happening. The offset is deliberately not pinned: this round appended nodes to both
    files, so the line numbers moved while the bytes did not, and the node that guards the
    literal is found by name.
    """
    doc = ast.get_docstring(ast.parse(Path(W.__file__).read_text(encoding="utf-8")))
    assert "22 flagged of 47 dated stores" in doc, doc[:600]
    assert "2026-11-30" in doc, "the date of the ruling, so a reader can go re-derive it"
    assert "20261130_234244_owedcheck_617b" in doc, "the run id, to go read"

    src = Path(__file__).read_text(encoding="utf-8")
    guard = "test_the_docstring_dates_and_attributes_the_ruling_so_a_reader_can_re_derive_it"
    assert f"def {guard}" in src, "the node that guards the literal is gone"
    assert '"22 flagged of 47 dated stores" in doc' in src[src.index(f"def {guard}"):].split(
        "\ndef ")[0], "the guard no longer asserts the literal it was written to protect"
