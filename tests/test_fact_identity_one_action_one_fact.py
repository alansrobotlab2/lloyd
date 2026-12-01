"""#874 — one action addresses exactly one fact, and the loop reports only
signals and numbers it can actually see.

Every test here pins one acceptance clause of backlog #874. The defect class is
"a check that reports a verdict it cannot justify", and the fact store had two
of them at once: a writer that condemned a fact by `id` while ids are a
per-file counter (`app/fact_ids.next_fact_id` numbers within one
`<entity>-<category>.md`, so `fact-001` is one fact in a file and an alias for
several across an entity — 104 of the first 400 live entity dirs have an id
shared by more than one active fact, measured 2026-09-19), and a corrections
reader that read a file last written in May while the live log went unparsed.

The cost on record before this change: 2 planned actions invalidated 25 facts on
the live `Assistant` entity (29 active → 4), and `fact_entity_recall` moved
0.35 → 0.30 because of it, which `architecture/memory.md` cited as evidence of
quality movement. It was blast radius.
"""

from __future__ import annotations

import datetime
import json
import subprocess
import sys
import threading
import yaml
import pytest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import agent_mcp._shared as shared                     # noqa: E402
from agent_mcp import facts as facts_mod               # noqa: E402
from agent_mcp import retrieval                        # noqa: E402
from agent_mcp import skills as skills_mod             # noqa: E402
from agent_mcp import fact_improvement as fi           # noqa: E402
from app import kg_store                               # noqa: E402


def _iso(days_ago: int) -> str:
    return (datetime.datetime.now(datetime.timezone.utc)
            - datetime.timedelta(days=days_ago)).isoformat()


def _write(root: Path, entity: str, category: str, facts: list[dict]) -> Path:
    """One fact file. Ids are taken verbatim, because the collision is the point."""
    d = root / entity
    d.mkdir(parents=True, exist_ok=True)
    prepared = [{"fact": f["fact"], "confidence": f.get("confidence", 0.9),
                 "category": category, "id": f["id"], "created_at": f["created_at"],
                 "valid_at": f["created_at"], "expired_at": None, "invalid_at": None,
                 "provenance": "STATED", "source_doc": None} for f in facts]
    fm = {"type": "facts", "entity": entity, "category": category, "facts": prepared}
    path = d / f"{entity}-{category}.md"
    path.write_text(f"---\n{yaml.dump(fm, sort_keys=False)}---\n\n# {entity}\n",
                    encoding="utf-8")
    return path


@pytest.fixture
def tree(tmp_path, monkeypatch):
    """A fact tree + store + vault root in tmp, with every reader repointed."""
    facts_root = tmp_path / "facts"
    facts_root.mkdir()
    vault_root = tmp_path / "vault"
    (vault_root / "memory").mkdir(parents=True)
    (vault_root / "lloyd").mkdir()

    monkeypatch.setattr(shared, "FACTS_ROOT", facts_root)
    monkeypatch.setattr(retrieval, "FACTS_ROOT", facts_root)
    monkeypatch.setattr(facts_mod, "FACTS_ROOT", facts_root)
    monkeypatch.setattr(fi, "FACTS_ROOT", facts_root)
    monkeypatch.setattr(fi, "CORRECTIONS_PATH", vault_root / "memory" / "corrections.md")
    monkeypatch.setattr(fi, "CORRECTIONS_BULLETS_PATH", vault_root / "lloyd" / "USER.md")
    # All THREE source constants must be repointed (#2789). The loaded-memory index
    # resolves through `VAULT_ROOT`, which is the real vault, so patching only two
    # left this file's corrections test reading the operator's live
    # `lloyd/MEMORY.md` — 12 dated `[feedback]` bullets, 4 of them in window — and
    # reporting `entries_no_entity` for a fixture whose own log is empty.
    monkeypatch.setattr(fi, "CORRECTIONS_MEMORY_INDEX_PATH",
                        vault_root / "lloyd" / "MEMORY.md")
    monkeypatch.setattr(fi, "CORRECTIONS_SOURCES", None)
    monkeypatch.setattr(fi, "RECORD_DIR", tmp_path / "records")
    shared._invalidate_entity_dirs_cache()
    retrieval.invalidate_fact_file_cache()
    retrieval._entity_index_cache = None

    st = kg_store.configure(tmp_path / "kg.sqlite")
    yield facts_root, st, vault_root
    kg_store.reset()


def _reindex(st, root):
    st.facts_idx.reindex(root=root)


def _marked(root: Path) -> list[tuple[str, str, str]]:
    """(file, id, field) for every marked fact on disk — read back, not returned."""
    out = []
    for path in sorted(root.rglob("*.md")):
        fm = yaml.safe_load(path.read_text()[3:path.read_text().find("\n---", 3)]) or {}
        for f in fm.get("facts") or []:
            for field in ("invalid_at", "expired_at"):
                if f.get(field):
                    out.append((path.name, f.get("id"), field))
    return out


# ── the two-file fixture every id-collision clause is graded against ─────────
# A fixture that puts the SAME two texts in both category files yields two
# equal-confidence pairs, which `_fact_resolve_apply` skips — it marks 0 and
# proves nothing. This one puts the loser's id on a fact the other file uses for its
# winner, which is what the live corpus looks like: state/fact-001 is condemned
# while usage/fact-001 must survive.

def _colliding_entity(root: Path) -> Path:
    """The id-colliding pair set, in a shape the improve loop is allowed to act on.

    Each pair co-names ONE identifier-shaped predicate token and VALUES it
    differently — `lloyd.indexer disabled` against `lloyd.indexer enabled`,
    `lloyd.daemon false` against `lloyd.daemon true` — which is what #2078's basis
    requires of a pair, and since #4490 the confidence branch asks that question
    too. Written without the value words this fixture is a bare keyword opposition,
    and the loop would plan nothing, leaving the writer below with nothing to aim:
    this file is about WHICH fact a write marks, and that needs an actionable pair.
    The value words also become the classification the `reason` names, because
    `_OPPOSING_PAIRS` is scanned in list order and `true/false` sits above
    `enabled/disabled` and `active/inactive` — so the daemon pair now reads
    `opposing_terms:true/false` where it read `active/inactive`. The ids,
    confidences and ages this file pins are untouched.
    """
    d = _write(root, "Idcol", "state", [
        {"fact": "The indexer is disabled (lloyd.indexer disabled).",
         "confidence": 0.3, "id": "fact-001", "created_at": _iso(40)},
        {"fact": "The indexer is enabled (lloyd.indexer enabled).",
         "confidence": 0.9, "id": "fact-002", "created_at": _iso(3)},
    ]).parent
    _write(root, "Idcol", "usage", [
        {"fact": "The daemon is active (lloyd.daemon true).",
         "confidence": 0.9, "id": "fact-001", "created_at": _iso(40)},
        {"fact": "The daemon is inactive (lloyd.daemon false).",
         "confidence": 0.3, "id": "fact-002", "created_at": _iso(3)},
    ])
    return d


# ── clause 1: the non-condemned twin keeps its null marks ────────────────────

def test_fact_resolve_apply_leaves_the_noncondemned_twin_unmarked(tree):
    facts_root, st, _vault = tree
    _colliding_entity(facts_root)
    out = facts_mod._fact_resolve_apply({"entity": "Idcol"})
    marked = _marked(facts_root)
    assert ("Idcol-state.md", "fact-001", "invalid_at") in marked, marked
    assert ("Idcol-usage.md", "fact-001", "invalid_at") not in marked, \
        "usage/fact-001 shares state/fact-001's id but was never condemned"
    assert out["resolved"] == len(marked)


# ── clause 2: exactly 2 facts marked, and `resolved` equals that ─────────────

def test_fact_resolve_apply_marks_exactly_two_and_reports_what_it_marked(tree):
    facts_root, st, _vault = tree
    _colliding_entity(facts_root)
    out = facts_mod._fact_resolve_apply({"entity": "Idcol"})
    marked = _marked(facts_root)
    assert len(marked) == 2, marked
    assert out["resolved"] == 2 == len(marked)
    # The returned list names the file of each marked fact: a caller cannot
    # audit a count that does not say where the writes landed.
    assert sorted((m["file"], m["id"]) for m in out["facts"]) == [
        ("Idcol/Idcol-state.md", "fact-001"), ("Idcol/Idcol-usage.md", "fact-002")]


# ── clause 3/4: the improve loop's own writes ────────────────────────────────

def test_confidence_class_records_its_loser_with_invalid_at_not_expired_at(tree):
    facts_root, st, _vault = tree
    _colliding_entity(facts_root)
    _reindex(st, facts_root)
    plan = fi.plan_entity("Idcol")
    assert plan["actions"], "fixture must produce an actionable pair"
    action = plan["actions"][0]
    assert action["kind"] == "confidence"
    result = fi.apply_action(action, _iso(0))
    assert result["expired_count"] == 1, result
    marked = _marked(facts_root)
    assert len(marked) == 1, marked
    assert marked[0][2] == "invalid_at", \
        "a claim that should not have been recorded is invalid, not expired " \
        "(agent_mcp/facts.py `_fact_resolve_apply` is the semantics)"
    assert not any(f == "expired_at" for _, _, f in marked)


def test_no_single_action_reports_more_than_one_fact_on_a_colliding_entity(tree):
    facts_root, st, _vault = tree
    _colliding_entity(facts_root)
    _reindex(st, facts_root)
    rec = fi.run_improvement(apply=True, entities=["Idcol"])
    actions = [a for e in rec["per_entity"] for a in e["actions"]]
    assert actions, rec["per_entity"]
    for action in actions:
        assert action["changed"] <= 1, \
            f"one action condemned {action['changed']} facts: {action}"
        assert not action.get("error"), action
    # Every action that ran condemned exactly one fact, and the run's total is
    # the sum of those ones — the figure that used to be 25 for 2 actions.
    assert rec["actions_taken"] == len(actions) == len(_marked(facts_root))


def test_marking_holds_the_file_lock_across_its_whole_read_modify_write(tree,
                                                                        monkeypatch):
    """Scope was the bug; a lost update was the way it could come back.

    `_fact_add` and `_fact_invalidate` each wrap their read-modify-write in
    `locked_file`, because the extractor runs four worker threads and a chat turn
    can fire `fact_add` at the same moment — the later writer drops whatever the
    earlier one added (`app/atomic_io.py:247`). The shared marking route this
    change introduced read outside any lock and wrote with a bare
    `atomic_write_text`, so a fact added while a resolve was in flight vanished
    from the file: one fact per action, and the neighbour it lost was a neighbour
    of a different kind.

    The interleaving is forced, not raced, so both outcomes are deterministic:
    the marker's write is gated on an event, and a concurrent writer of exactly
    `_fact_add`'s shape is started while the marker is between its read and its
    write. Holding the lock makes that writer wait; not holding it lets the
    writer land its addition a moment before the marker overwrites the file with
    its own stale snapshot.
    """
    from app.atomic_io import atomic_write_text as real_write, locked_file

    facts_root, st, _vault = tree
    path = _write(facts_root, "Locky", "state", [
        {"fact": "The queue is disabled.", "confidence": 0.3, "id": "fact-001",
         "created_at": _iso(40)},
        {"fact": "The queue is enabled.", "confidence": 0.9, "id": "fact-002",
         "created_at": _iso(3)},
    ])
    _reindex(st, facts_root)

    in_write = threading.Event()
    proceed = threading.Event()

    def gated_write(target, text):
        in_write.set()
        try:
            assert proceed.wait(timeout=15), "the marker's write never resumed"
        finally:
            real_write(target, text)

    monkeypatch.setattr(facts_mod, "atomic_write_text", gated_write)

    holder_added = threading.Event()

    def concurrent_adder():
        with locked_file(path):
            raw = path.read_text(encoding="utf-8")
            fm = facts_mod._parse_fact_frontmatter(raw)
            fm["facts"].append({
                "fact": "The queue drained 4 items.", "confidence": 0.9,
                "category": "state", "id": "fact-003",
                "created_at": _iso(0), "valid_at": _iso(0), "expired_at": None,
                "invalid_at": None, "provenance": "STATED", "source_doc": None})
            body = raw[raw.find("---", 3) + 3:]
            real_write(path, facts_mod._write_fact_frontmatter(fm) + body)
            holder_added.set()

    marker = threading.Thread(target=facts_mod._fact_resolve_apply,
                              args=({"entity": "Locky"},),
                              daemon=True)
    adder = threading.Thread(target=concurrent_adder, daemon=True)
    try:
        marker.start()
        assert in_write.wait(timeout=10), "the marker never reached its write"

        adder.start()
        adder.join(1.0)
        assert not holder_added.is_set(), (
            "a concurrent fact_add completed while the marker still had its own "
            "snapshot in hand — the marker is not holding locked_file across its "
            "read and its write, so this write will drop that fact")
    finally:
        proceed.set()
    marker.join(15)
    adder.join(15)

    fm = facts_mod._parse_fact_frontmatter(path.read_text(encoding="utf-8"))
    by_id = {f["id"]: f for f in fm["facts"]}
    assert by_id["fact-001"].get("invalid_at"), "the condemned fact was not marked"
    assert "fact-003" in by_id, \
        "the fact added during the resolve is gone: lost update"
    assert not by_id["fact-003"].get("invalid_at")
    assert not by_id["fact-003"].get("expired_at")


# ── clauses 5-8: the corrections log the loop can actually read ──────────────

def test_bullet_format_corrections_yield_a_signal(tree):
    """`## corrections_log` entries in USER.md are `- 2026-09-11: …` bullets.

    Pointing a heading parser at that file returns a silent zero — which is how
    the loop reported "no corrections" while the operator's own corrections sat
    unread in the file that actually holds them.
    """
    facts_root, st, vault_root = tree
    _write(facts_root, "TTS", "state",
           [{"fact": "TTS built-in voices return 500 errors.", "confidence": 0.9,
             "id": "stat-001", "created_at": _iso(4)}])
    _reindex(st, facts_root)
    (vault_root / "lloyd" / "USER.md").write_text(
        "# User\n\n## corrections_log\n"
        f"- **{_iso(1)[:10]}:** TTS built-in voices were returning 500s; fixed.\n"
        "\n## other_business\n- nothing entity-shaped\n", encoding="utf-8")
    found = fi.read_correction_signals()
    assert [s["entity"] for s in found] == ["TTS"], found
    assert found[0]["corrections_path"].endswith("lloyd/USER.md"), found[0]


def test_record_corrections_path_names_the_file_that_yielded_the_signals(tree):
    facts_root, st, vault_root = tree
    _write(facts_root, "TTS", "state",
           [{"fact": "TTS built-in voices return 500 errors.", "confidence": 0.9,
             "id": "stat-001", "created_at": _iso(4)}])
    _reindex(st, facts_root)
    (vault_root / "memory" / "corrections.md").write_text("# Corrections\n", encoding="utf-8")
    (vault_root / "lloyd" / "USER.md").write_text(
        "## corrections_log\n"
        f"- {_iso(2)[:10]}: TTS service status was wrong.\n", encoding="utf-8")
    rec = fi.run_improvement(sources=("corrections",))
    assert rec["signals"] == 1, rec["signals"]
    assert rec["corrections_path"].endswith("lloyd/USER.md"), rec["corrections_path"]
    assert "corrections.md" not in rec["corrections_path"]
    assert rec["corrections_status"] == "signals"


def test_zero_distinguishes_an_empty_log_from_an_unreadable_one(tree, monkeypatch):
    """Three zeros, three meanings, three records.

    `[]` from the corrections reader used to mean any of: no log, an empty log,
    a log whose format it cannot parse, a log whose entries are all too old, or
    a store that cannot say what an entity is. The last one is the trap: an
    unreadable registry writes "nothing to correct" over "I could not tell".
    """
    facts_root, _st, vault_root = tree
    head = vault_root / "memory" / "corrections.md"
    user = vault_root / "lloyd" / "USER.md"
    user.write_text("# nothing here\n", encoding="utf-8")
    # Present and quiet, like the other two here. `_roll_up`'s rule is "else the
    # worst file", and `missing` outranks `empty`, so an absent third log (#2789's
    # source) would make every phase below report `missing` and this node would
    # stop distinguishing the three zeros it exists to separate.
    (vault_root / "lloyd" / "MEMORY.md").write_text("# Memory\n", encoding="utf-8")
    monkeypatch.setattr(fi, "_known_entities", lambda: {"tts": "TTS"})

    head.write_text("# Corrections Log\n", encoding="utf-8")
    assert fi.read_correction_signals() == []
    assert fi.last_corrections_read()["status"] == "empty"

    head.write_text("### 2026-09-10 — TTS something\n", encoding="utf-8")
    monkeypatch.setattr(fi, "_known_entities", lambda: {})
    assert fi.read_correction_signals() == []
    assert fi.last_corrections_read()["status"] == "registry_unreadable", \
        fi.last_corrections_read()

    monkeypatch.setattr(fi, "_known_entities", lambda: {"tts": "TTS"})
    head.unlink()
    assert fi.read_correction_signals() == []
    assert fi.last_corrections_read()["status"] == "missing"


def test_a_heading_outside_the_window_contributes_no_entity(tree, monkeypatch):
    """Undated-by-window means no entity, but it is counted — not silence."""
    facts_root, _st, vault_root = tree
    monkeypatch.setattr(fi, "_known_entities", lambda: {"gateway": "Gateway"})
    head = vault_root / "memory" / "corrections.md"
    head.write_text(
        "# Corrections Log\n\n"
        "## 2026-03-31 20:04 PDT — Skipped skill check before gateway restart\n"
        "## 2026-03-30 — Thorough autonomy audit\n", encoding="utf-8")
    (vault_root / "lloyd" / "USER.md").write_text("## corrections_log\n", encoding="utf-8")
    # Present and holding no correction, so the read-level verdict below is the
    # stale window being reported and not `missing` for a source that was never
    # written (#2789 added this third log; `missing` outranks `no_entries_in_window`).
    (vault_root / "lloyd" / "MEMORY.md").write_text("# Memory\n", encoding="utf-8")
    assert fi.read_correction_signals() == []
    read = fi.last_corrections_read()
    per = read["sources"][str(head)]
    assert per["status"] == "no_entries_in_window", per
    assert per["entries"] == 2 and per["outside_window"] == 2, per
    assert read["status"] == "no_entries_in_window"


# ── clause 9: any skill naming an absent repo script fails, generically ──────

def test_a_skill_naming_an_absent_repo_script_is_caught(tmp_path):
    """The rule is generic: it reads a skill's text, not one hardcoded pair.

    #376's vault half shipped a day without its code half because the only check
    of this kind was `tests/test_memory_improvement.py`, written for the
    fact-improvement pair. Nothing checked *any* skill.
    """
    import importlib.util
    spec = importlib.util.spec_from_file_location("skill_lint",
                                                 ROOT / "scripts" / "skill_lint.py")
    skill_lint = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(skill_lint)

    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "scripts" / "here.py").write_text("#\n", encoding="utf-8")
    skill_dir = tmp_path / "skills" / "demo"
    skill_dir.mkdir(parents=True)

    hits = skill_lint.check_script_paths(
        "Run `~/lloyd/scripts/here.py` then `~/lloyd/scripts/gone.py`.",
        skill_dir=skill_dir, repo_root=repo)
    paths = {h["path"] for h in hits}
    assert paths == {"scripts/gone.py"}, hits
    assert hits[0]["known_stale"] == "", "a new absent path is a failure, not a footnote"

    # A skill-relative path resolves inside the skill, and prose examples that
    # are not anchored to the repo are not claims about this checkout.
    (skill_dir / "scripts").mkdir()
    (skill_dir / "scripts" / "own.py").write_text("#\n", encoding="utf-8")
    assert skill_lint.check_script_paths("see scripts/own.py", skill_dir=skill_dir,
                                        repo_root=repo) == []
    assert skill_lint.check_script_paths("write tests/test_login.py for it",
                                        skill_dir=skill_dir, repo_root=repo) == []


def test_the_lint_report_and_totals_line_carry_the_missing_script_count(tmp_path,
                                                                        monkeypatch,
                                                                        capsys):
    """A rule that cannot report itself is a rule that silently does nothing.

    The check landed wired into `lint()` and its JSON, but not into either of the
    two places a human reads: `render_report` never counted its own new key into
    the table or the body — a run whose ONLY defect was an absent script printed
    `## ✅ Clean / All skills pass lint` — and `main()`'s totals line referenced
    `n_scripts`, a local of `render_report`, so every invocation raised
    `NameError` on the way out. Both shapes are asserted here over one fabricated
    result, with the report path redirected into `tmp_path`: writing it for real
    would put a test's fake skill into the vault's lint report.
    """
    import importlib.util
    spec = importlib.util.spec_from_file_location("skill_lint",
                                                 ROOT / "scripts" / "skill_lint.py")
    skill_lint = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(skill_lint)

    result = {
        "generated_at": "2026-09-19T04:00:00", "total": 1,
        "dead": [], "missing_desc": [], "drift": [], "duplicates": [],
        "stale": [], "phantom": [],
        "missing_script": [{"name": "demo-skill", "path": "/x/SKILL.md",
                            "scripts": [{"path": "scripts/demo.py",
                                         "known_stale": ""}]}],
    }

    report = skill_lint.render_report(result)
    # #4367 widened the row's gloss from "a repo script" to "a file": this row now
    # also carries an absolute path a command reads, which is usually a data file,
    # and a table that called it a repo script misdescribed what the reader must go
    # fix. The category name, the count and the two substrings below are unchanged.
    assert "| MISSING_SCRIPT (names a file absent from the tree) | **1** |" in report
    assert "`demo-skill`" in report and "`scripts/demo.py`" in report
    assert "All skills pass lint" not in report, report[-400:]

    monkeypatch.setattr(skill_lint, "REPORT_PATH", tmp_path / "skill-lint-report.md")
    monkeypatch.setattr(skill_lint, "lint", lambda: result)
    assert skill_lint.main() == 0, "main() raised — the totals line cannot reach stdout"
    totals = capsys.readouterr().out
    assert "missing_script=1" in totals, totals

    # #1826 clause 4: the OKF header the same `main()` now prepends must ADD to those
    # bytes, not shift them. Asserted against the file rather than the string because
    # the header exists only on disk, and asserted as containment of the same three
    # substrings graded above plus `endswith` of the rendered body — so a header that
    # swallowed a paragraph, or a body re-flowed around it, reddens this node while
    # the render-side asserts above stay green.
    written = (tmp_path / "skill-lint-report.md").read_text(encoding="utf-8")
    assert "| MISSING_SCRIPT (names a file absent from the tree) | **1** |" in written
    assert "`demo-skill`" in written and "`scripts/demo.py`" in written
    assert "All skills pass lint" not in written, written[-400:]
    assert written.endswith(report), "the body on disk is not the body that was rendered"
    assert written != report, "main() wrote no header at all"


def _load_skill_lint():
    import importlib.util
    spec = importlib.util.spec_from_file_location("skill_lint",
                                                 ROOT / "scripts" / "skill_lint.py")
    skill_lint = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(skill_lint)
    return skill_lint


def _scan_corpus(skill_lint, skills_dir: Path,
                 include_quarantined: bool = False):
    """(skills scanned, {skill: [absent paths not in the ledger]}, skipped names).

    A folder whose `SKILL.md` the loader quarantines is skipped, and the skipped names
    come back so the caller can prove the skip is the loader's decision rather than a
    list someone typed. Why it has to be skipped: `lint()` walks
    `agent_mcp.skills.iter_active_skills()`, so a retired skill reaches only the
    counted-never-failed quarantined tally, while a walk of the folder tree here reads
    every retired `SKILL.md` too, and #4657 ruled a quarantined file's dead path
    permanently unactionable noise. `include_quarantined` lifts the skip so the caller
    can MEASURE what the skip suppresses instead of asserting it: the node below uses
    it to name the one folder whose charge the skip is holding back.
    """
    offenders: dict[str, list[str]] = {}
    scanned = 0
    skipped: list[str] = []
    for entry in sorted(skills_dir.iterdir()):
        skill_file = entry / "SKILL.md"
        if not skill_file.is_file():
            continue
        if not include_quarantined and skills_mod.is_quarantined_skill_file(skill_file):
            skipped.append(entry.name)
            continue
        scanned += 1
        # The folder, as the lint reads it (#624): a spilled skill cites from its
        # sibling files too, and a citation that moved there is still a citation.
        for hit in skill_lint.check_script_paths(
                skill_lint.skill_folder_text(
                    entry, skill_file.read_text(encoding="utf-8", errors="replace")),
                skill_dir=entry, repo_root=ROOT):
            if not hit["known_stale"]:
                offenders.setdefault(entry.name, []).append(hit["path"])
    return scanned, offenders, skipped


def test_no_shipped_skill_names_an_absent_repo_script():
    """The rule runs over the real skill corpus, with named pre-existing drift.

    An entry in `KNOWN_ABSENT_SCRIPTS` is a dated debt the rule found the day it
    was written; a path NOT listed there fails the suite.

    A missing corpus is a failure, not a skip. The earlier revision skipped when
    `~/obsidian/skills` was absent, which let the corpus half of clause 9 pass
    silently on a host without the vault — a gate that reports nothing on a host
    where its subject should exist is the same defect this item is about. The
    denominator is asserted too: scanning zero skills, or one, is not a corpus
    (194 `SKILL.md` files live here as of 2026-09-19), so the floor is well below
    any real tree and above an empty one.

    Since #4761 the scan drops the folders the loader quarantines, so the denominator
    has to be pinned from both sides or "skipped the retired ones" is indistinguishable
    from "skipped whatever was convenient": 219 skill folders with 11 quarantined sat
    here on 2026-12-01, so 208 are scanned. The four asserts below are that partition and
    its cost — skipped equals what the loader's own predicate reports, the two halves sum
    to every folder on disk, at least one folder is actually being skipped so the branch
    is exercised rather than vacuously correct, and re-running the scan with the skip
    lifted charges exactly one folder, named here by the path it is charged for. A
    hand-picked exclusion list fails the first, a scan that skipped everything fails the
    second and the floor, and a skip that suppresses nothing — or something other than
    the folder it was written for — fails the fourth.
    """
    skill_lint = _load_skill_lint()
    skills_dir = Path.home() / "obsidian" / "skills"
    assert skills_dir.is_dir(), (
        f"{skills_dir} is absent — this rule's subject is the shipped skill "
        "corpus, and a scan that ran over nothing is not a pass")
    scanned, offenders, skipped = _scan_corpus(skill_lint, skills_dir)
    assert scanned >= 20, f"only {scanned} skills scanned; that is not a corpus"
    assert not offenders, offenders

    folders = [entry for entry in skills_dir.iterdir()
               if (entry / "SKILL.md").is_file()]
    quarantined = {entry.name for entry in folders
                   if skills_mod.is_quarantined_skill_file(entry / "SKILL.md")}
    assert quarantined, (
        "no skill folder under the served root is quarantined, so the skip in "
        f"`_scan_corpus` was never exercised over {len(folders)} folders — a branch "
        "that has run over nothing cannot be trusted to skip only the retired ones"
    )
    assert set(skipped) == quarantined, (
        f"the scan skipped {sorted(set(skipped) - quarantined)} that the loader does "
        f"not quarantine and scanned {sorted(quarantined - set(skipped))} that it "
        "does: the exclusion has to be the loader's quarantine decision, not a list "
        "of names someone typed next to a finding they wanted gone"
    )
    assert scanned + len(skipped) == len(folders), (
        f"{scanned} scanned + {len(skipped)} skipped != {len(folders)} folders with a "
        "`SKILL.md`: folders left the scan entirely, which is a narrowed corpus "
        "reported as a clean one"
    )

    # And what the skip suppresses is measured, not asserted in prose: with the skip
    # lifted over the same folders by the same call, exactly one skill is charged and it
    # is `wiki-compile-sweep` — retired 2026-12-01, vault commit 71c6afcde, #4761 — for
    # the script its Step 1 orders relative to that line's `cd`. Lift the flag in a
    # future round and this is the node that says what the skip was holding back.
    _, unfiltered, _ = _scan_corpus(skill_lint, skills_dir, include_quarantined=True)
    assert set(unfiltered) == {"wiki-compile-sweep"}, (
        f"lifting the quarantine skip charges {unfiltered}, not exactly the one skill the "
        "skip exists for: either a live skill has a dead command operand, which is a real "
        "finding this assert must not bury, or the skip no longer matches the loader"
    )
    assert unfiltered["wiki-compile-sweep"] == [
        str(Path.home() / "lloyd/_pipeline/memory-graph/sweep_triangles.py")
    ], ("the charge the skip holds back is not the cd-relative Step 1 script of "
        "wiki-compile-sweep, retired 2026-12-01, vault commit 71c6afcde, #4761 — the "
        "guard's cd-relative arm is not reaching the retired file, so the skip is "
        "suppressing something else")


def test_the_absent_script_ledger_only_carries_drift_still_cited():
    """A named allowlist inside an enforced rule needs a retirement route.

    `KNOWN_ABSENT_SCRIPTS` is two entries as of 2026-10-08 (three until #2422
    retired the third) — the exact set is
    pinned by `test_the_absent_script_ledger_holds_exactly_the_cited_debts`
    below, not by this sentence. Every one must still be cited
    by a shipped skill, or the entry is a stale allowance: the day a skill drops
    its bad path, the line proving it stays behind and the rule quietly permits a
    *new* citation of that path forever. The failure message names the move —
    delete the entry. That is the route #1417 took for
    `tests/test_system_health_check_frontend_endpoint.py`, whose only citation
    lost its `~/lloyd/` anchor in the 2026-09-23 `system-health-check` edit.
    """
    skill_lint = _load_skill_lint()
    skills_dir = Path.home() / "obsidian" / "skills"
    assert skills_dir.is_dir(), f"{skills_dir} is absent"
    cited: set[str] = set()
    for entry in sorted(skills_dir.iterdir()):
        skill_file = entry / "SKILL.md"
        if not skill_file.is_file():
            continue
        # The folder, as the lint reads it (#624): a spilled skill cites from its
        # sibling files too, and a citation that moved there is still a citation.
        for hit in skill_lint.check_script_paths(
                skill_lint.skill_folder_text(
                    entry, skill_file.read_text(encoding="utf-8", errors="replace")),
                skill_dir=entry, repo_root=ROOT):
            if hit["known_stale"]:
                cited.add(hit["path"])
    stale = sorted(set(skill_lint.KNOWN_ABSENT_SCRIPTS) - cited)
    assert not stale, (
        f"KNOWN_ABSENT_SCRIPTS entries no longer cited by any skill: {stale} — "
        "retire them, or the ledger is allowing paths nobody asked it to allow")


def test_the_absent_script_ledger_holds_exactly_the_cited_debts():
    """The allowlist is a named set, so its membership is a claim under test (#1417).

    `test_the_absent_script_ledger_only_carries_drift_still_cited` proves no
    entry has gone stale, and it is satisfied by ANY subset — a path could be
    added to `KNOWN_ABSENT_SCRIPTS`, silence the rule for that path forever, and
    that node would stay green. So the corpus node and the stale-entry node
    between them pin the two edges of the ledger but not its contents, which is
    how a debt allowlist quietly becomes the reason a guard never fires. Pinning
    the exact mapping — every key AND the note naming the drift it excuses —
    means an entry can only arrive with a visible edit here, and #1417's
    retirement of `tests/test_system_health_check_frontend_endpoint.py` (the
    skill's lone citation lost its `~/lloyd/` anchor, so the entry was allowing
    a path nobody cited) is the route out, pinned by the same node.

    #2422 took that route a second time on 2026-10-08, and its case is the clean
    one: `tests/test_health_skill_docs_live_fleet.py` has never existed anywhere in
    this repo (`git cat-file -e HEAD:tests/test_health_skill_docs_live_fleet.py`
    exits 128 and `git log --all --` that path prints nothing), the
    `system-health-check` line citing it claimed in the present tense that it
    re-checked the supervisor table on every suite run, and #2422 deleted the line.
    An entry whose citation is gone excuses nothing, so two entries is the settled
    set here, not a state waiting on #2129.
    """
    skill_lint = _load_skill_lint()
    assert skill_lint.KNOWN_ABSENT_SCRIPTS == {
        "scripts/memory/extract-session-log.py":
            "historical-knowledge-refresh; superseded by extract-transcript.py",
        "scripts/memory/next-gen-memory/context_bundle.py":
            "memory-path-scoping; directory removed with the next-gen-memory scripts",
    }, ("the absent-path allowlist changed shape; every entry must name a drift "
        f"the rule actually found, and #1417 retired "
        f"'tests/test_system_health_check_frontend_endpoint.py' precisely because "
        f"its citation was gone: {skill_lint.KNOWN_ABSENT_SCRIPTS}")


# ── clause 10: a before/after number its own mechanism can move ──────────────

def test_record_carries_a_pair_count_its_own_writes_can_move(tree):
    facts_root, st, _vault = tree
    _write(facts_root, "TTS", "state", [
        {"fact": "TTS built-in voices are working and returning 200 OK (tts.builtin enabled).",
         "confidence": 0.9, "id": "stat-001", "created_at": _iso(30)},
        {"fact": "TTS built-in voices are broken and returning 500 errors (tts.builtin disabled).",
         "confidence": 0.9, "id": "stat-002", "created_at": _iso(2)},
    ])
    _reindex(st, facts_root)
    rec = fi.run_improvement(apply=True, sources=("drift",), days=3)
    assert rec["actions_taken"] == 1, rec["per_entity"]
    # Nonzero before, zero after: retiring the superseded claim removes the
    # pair, which is the thing `fact_entity_recall` cannot show.
    assert rec["pairs_before"] == 1, rec["pairs_before"]
    assert rec["pairs_after"] == 0, rec["pairs_after"]
    written = sorted((fi.RECORD_DIR).glob("*.json"))
    assert written, "the pass must be recorded, not just returned"
    on_disk = json.loads(written[-1].read_text(encoding="utf-8"))
    assert on_disk["pairs_before"] == 1 and on_disk["pairs_after"] == 0
    for key in ("corrections_paths_read", "corrections_status"):
        assert key in on_disk, key


def test_a_near_duplicate_is_counted_once_and_stays_a_subset_of_the_pairs(tree):
    """`pairs_before` is the pair count, not the pair count plus its own subset.

    The field ships next to a comment calling it "the loop's own denominator",
    and beside `near_duplicates`, which it then also counted: an expression of
    `C + (C - actable)` charges a pair the loop declines to touch twice — once as
    a pair and once as a near-duplicate. The clause-10 test above keeps
    `near_duplicates` at zero, where the two expressions agree, so the inflation
    had no test and the record's absolute count (the half anyone reads) was wrong
    by one for every pair the loop chose to leave alone. This fixture has one of
    each, which is where the two formulas disagree.
    """
    facts_root, st, _vault = tree
    _write(facts_root, "Pairct", "state", [
        # An opposing-terms pair the loop is allowed to act on: the two rows
        # co-name `lloyd.indexer` and value it differently, which #4490 now
        # requires of a confidence pair as well as of an age pair. Without the
        # value words this is a bare keyword opposition, plans nothing, and the
        # counts below would pin a withheld pair instead of an acted-on one.
        {"fact": "The indexer is disabled (lloyd.indexer disabled).",
         "confidence": 0.3, "id": "stat-001", "created_at": _iso(40)},
        {"fact": "The indexer is enabled (lloyd.indexer enabled).",
         "confidence": 0.9, "id": "stat-002", "created_at": _iso(3)},
    ])
    _write(facts_root, "Pairct", "usage", [
        # A 6-of-8-token Jaccard pair, 0.75 > 0.6, with no opposing term in
        # either text: the detector's near-duplicate class, which this loop
        # reports and refuses to delete.
        {"fact": "The vault sync runs at 03:00 daily.", "confidence": 0.9,
         "id": "usag-001", "created_at": _iso(5)},
        {"fact": "The vault sync runs at 04:00 daily.", "confidence": 0.9,
         "id": "usag-002", "created_at": _iso(2)},
    ])
    _reindex(st, facts_root)

    plan = fi.plan_entity("Pairct")
    assert plan["contradictions"] == 2, plan["contradictions"]
    assert plan["near_duplicates"] == 1, plan
    assert len(plan["actions"]) == 1, plan["actions"]
    # One pair, one count: the subset is not added to its own superset. The
    # inflated expression gives 3 here.
    assert plan["pairs_before"] == plan["contradictions"] == 2, plan["pairs_before"]
    assert plan["near_duplicates"] <= plan["pairs_before"]


# ── clause 11: over-reach reads as a regression, a correction does not ───────

# `scripts/memory/measure_overreach_snapshot.py` builds a fixture on a SNAPSHOT
# copy (`LLOYD_FACTS_ROOT`/`LLOYD_KG_DB` pointed at a temp tree, so no production
# fact is touched), runs both writes through the real store, and prints one JSON
# object. Running it here rather than reimplementing it means the clause is pinned
# against the real `run_eval` scorer over the real `_rank` pool cap — the number
# the nightly comparison produces is the number asserted below.
_SNAPSHOT_SCRIPT = ROOT / "scripts" / "memory" / "measure_overreach_snapshot.py"


def _run_snapshot(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(_SNAPSHOT_SCRIPT), *args],
        capture_output=True, text=True, timeout=180, cwd=str(ROOT))


def test_the_snapshot_measurement_refuses_a_facts_root_pointing_at_the_live_tree():
    """Before its numbers mean anything: the script must run, and `--facts-root`
    naming the live fact tree outright must be refused, not honoured."""
    assert _SNAPSHOT_SCRIPT.exists(), f"{_SNAPSHOT_SCRIPT} is gone"
    # The live root as `app.paths` computes it in this same checkout — the script
    # runs with this ROOT as its cwd, so its own `app.paths` resolves identically.
    from app.paths import VAULT_FACTS_ROOT
    refused = _run_snapshot(["--facts-root", str(VAULT_FACTS_ROOT)])
    assert refused.returncode == 2, refused.stderr[-300:]
    assert "live fact tree" in refused.stderr, refused.stderr[-300:]


def test_the_snapshot_number_sees_over_reach_and_ignores_a_correction():
    """Clause 11, measured on a snapshot copy: expiring an eval-named entity's
    top-scoring fact yields a nonzero regression count, expiring a near-duplicate's
    older twin yields zero."""
    done = _run_snapshot(["--json"])
    assert done.returncode == 0, done.stderr[-400:]
    m = json.loads(done.stdout)

    # Each write touched exactly one fact — including on an entity whose two
    # category files share the id `fact-001` (clauses 1/2, through the real store).
    assert m["expired_by_overreach_write"] == 1
    assert m["expired_by_near_duplicate_write"] == 1

    # A pass over an unchanged corpus finds nothing: the detector cannot fire on
    # noise, so any nonzero below is the writes and nothing else.
    assert m["same_run_regressions"] == []

    # The over-reach: the entity the query expected is no longer in the answer.
    reg = m["regressions_after_writes"]
    assert len(reg) == 1, reg
    assert reg[0]["query"] == "Snapshot Alpha indexer throughput", reg
    assert reg[0]["entities"] == ["snapshot alpha indexer"], reg
    assert m["matched_entities_before"][reg[0]["query"]] == ["snapshot alpha indexer"]
    assert m["matched_entities_after"][reg[0]["query"]] == []

    # The correction: retiring the older twin of a near-duplicate is not a
    # regression, and that query still answers.
    assert not any(r["query"] == "Snapshot Beta queue port" for r in reg), reg
    assert m["matched_entities_after"]["Snapshot Beta queue port"] == ["snapshot beta"]

    # And this is where `fact_entity_recall` is the wrong instrument: it reads
    # 1.0 → 1.0 across the Beta write, which is why the loop needs the count above
    # as its gate and not that average.
    assert m["fact_entity_recall_before"]["Snapshot Beta queue port"] == 1.0
    assert m["fact_entity_recall_after"]["Snapshot Beta queue port"] == 1.0


def test_the_eval_scorer_counts_only_an_entity_that_left_the_answer():
    """`count_overreach_regressions`' own semantics, over hand-built records.

    It reports an expected entity that was in the fact answer before and is not
    now, on the query that named it; it stays silent when the entity is still
    there. The end-to-end half — that expiring one top-scoring fact actually
    ejects an entity from the ten-slot pool, and that retiring a near-duplicate's
    older twin does not — is the snapshot test above, which measures it through the
    real `_rank` rather than simulating it here.
    """
    import importlib.util
    spec = importlib.util.spec_from_file_location("run_eval", ROOT / "eval" / "run_eval.py")
    run_eval = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(run_eval)

    def _records(fact_entities: list[str]) -> list[dict]:
        scored = run_eval._score({"query": "q1", "expect_entities": ["Assistant"]},
                                 {"documents": [], "facts": [
                                     {"entity": e, "fact": f"claim about {e}"}
                                     for e in fact_entities]})
        return [{"query": "q1", "category": "c", "scoring": scored}]

    baseline = _records(["assistant"])
    overreach = _records([])                    # its only expected entity is gone
    assert run_eval.count_overreach_regressions(baseline, overreach) == [
        {"query": "q1", "category": "c", "entities": ["assistant"]}]

    retired_twin = _records(["assistant"])      # survivor still carries it
    assert run_eval.count_overreach_regressions(baseline, retired_twin) == []
    # And the average cannot see the difference — which is why this exists.
    assert [r["scoring"]["fact_entity_recall"] for r in baseline] == [1.0]
    assert [r["scoring"]["fact_entity_recall"] for r in overreach] == [0.0]


# ── clause 12: the doc cannot cite the number without the caveat ─────────────

def test_memory_md_names_the_blast_radius_behind_the_metric_move():
    doc = (ROOT / "architecture" / "memory.md").read_text(encoding="utf-8")
    section = doc[doc.index("## 4."):] if "## 4." in doc else doc
    assert "0.35 → 0.30" in section
    window = section[max(0, section.index("0.35 → 0.30") - 1200):
                     section.index("0.35 → 0.30") + 2500]
    for phrase in ("blast-radius", "category file", "25"):
        assert phrase in window, f"{phrase!r} missing beside the number it explains"
