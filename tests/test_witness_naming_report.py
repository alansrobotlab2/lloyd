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
#| 5 the real false-clear shape, pinned as the accepted cost | `test_the_family_arm_clears_a_note_about_a_different_extract` |
#| 3 no write path and no `--record` flag | `test_the_module_gains_no_write_path_and_no_record_flag` |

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
    """Clause 4: the family note clears a text artifact, through `report()` AND the arm.

    The direct call is asserted too because it is the half that broke silently: widening
    only `has_sibling_note()` leaves `report()`'s pre-filtered `notes` list blind to plain
    `.md`, so the function passes this test while the report still flags the file.
    """
    (vault / TEXT).write_text('{"a": 1}\n')
    _commit(vault)
    assert W.report(vault)["unstamped_text"] == [TEXT]

    (vault / "backlog/data/2026-01-06.11-ledger-run.md").write_text("captured 2026-01-06\n")
    _commit(vault)
    assert W.report(vault)["unstamped_text"] == [], (
        "a committed plain .md sharing the `<date>.<id>-` prefix must clear the artifact — "
        "if this is red while the direct call below is green, the note set in `report()` "
        "is filtering non-witness names out again")
    assert W.has_sibling_note("2026-01-06.11-ledger.jsonl",
                              ["2026-01-06.11-ledger-run.md"]) is True
    assert W.report(vault)["dated"] == 2, "a .md is still never a dated artifact"


def test_a_plain_md_sharing_the_prefix_clears_an_unstamped_store_too(vault):
    """Clause 4 applied to the arm #4262 ruled IS the report.

    The arm is not restricted to text: `has_sibling_note()` runs before the store/text
    split, and #4874's measurement found 6 of the 22 store rows cleared by a note that
    names its own artifact (`artifact:` front matter, e.g.
    `2026-10-20.3089-lloyd-data-workers.md` → `…-workers.db`). Pinning that the store arm
    moves at all is what makes the post-landing check — that no store row is cleared by a
    note that does not document it — a question with a yes-or-no answer.
    """
    assert W.report(vault)["unstamped_stores"] == [STORE]
    (vault / "backlog/data/2026-01-02.7-store-x-extract-notes.md").write_text("x\n")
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


def test_the_family_arm_clears_a_note_about_a_different_extract(gate_json):
    """Clause 5's other half: the real false-clear shape, pinned as the ACCEPTED cost.

    This is the vault pair triage named — `2026-10-14.2691-lloyd-automod-promotions.md`
    beside `2026-10-14.2691-SM_20261014_080544-gate.json` — and the prefix arm clears the
    gate.json although the note documents a different extract of the same item. #4874
    counts exactly 3 of the 47 rows the arm clears as prefix-only (two `SM_*-gate.json`
    and one `safety-denials.jsonl`) and rules the choice owed to its owed-check pass:
    tighten to the `artifact:` front-matter key 44 of the 47 notes already carry, or keep
    the convention as landed. This node does not settle that. It pins the current
    behaviour so a tightening round changes it INSTEAD of not noticing it, which is why
    it asserts the clear rather than the flag.
    """
    (gate_json / "backlog/data/2026-10-14.2691-lloyd-automod-promotions.md").write_text(
        "documents a different extract of item 2691\n")
    _commit(gate_json)
    assert W.report(gate_json)["unstamped_text"] == [], (
        "the prefix arm stopped clearing the same-item note; if #4874's owed ruling "
        "tightened this to `artifact:`, rewrite this node to assert the flag instead")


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
