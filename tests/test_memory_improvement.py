"""Backlog #376 — the `improve` feedback loop and the unified memory surface.

Three things are pinned here. The first two were absent when #376 landed; the
third (#699) is pinned in section 1b below: the drift slice must be the newest
writes rather than the alphabetically-first ones, and every run must state the
pool it selected from.

1. **An `improve`-equivalent.** A consumer that reads a *real* feedback
   signal, treats the existing contradiction detector as *evidence* rather
   than a verdict, and acts only through the two existing fact writers
   (`fact_resolve(auto_resolve=…)` / `fact_invalidate`) while recording
   before/after active-fact counts. It is dry-run by default.

   The detector alone is not a verdict: `_token_overlap > 0.6` fires on two
   facts phrased alike. That is exactly why `fact_resolve`'s `auto_resolve`
   stopped defaulting to true, and why every action this loop takes must
   carry an independent reason — the user contested the entity, or the
   `created_at` ordering says which fact is the current one.

2. **A unified entry point.** `remember` / `recall` / `forget` over the
   19 memory-family tools, so there is one verb per cognitive operation and
   the long-tail tools stay available as the escape hatch.

Run: .venvs/lloyd/bin/python -m pytest tests/test_memory_improvement.py
"""
import asyncio
import ast
import importlib.util
import inspect
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent_mcp import fact_improvement as fi          # noqa: E402
from agent_mcp import facts                            # noqa: E402
from app import kg_store                               # noqa: E402
from app import paths as app_paths                     # noqa: E402


# ── fixture: a fact tree + store + vault, all in tmp_path ────────────────────

@pytest.fixture
def world(tmp_path, monkeypatch):
    """Temp facts tree, KG store and vault root, wired into every reader."""
    import agent_mcp._shared as shared
    from agent_mcp import retrieval

    facts_root = tmp_path / "facts"
    facts_root.mkdir()
    vault_root = tmp_path / "vault"
    (vault_root / "memory").mkdir(parents=True)
    (vault_root / "lloyd").mkdir()

    monkeypatch.setattr(shared, "FACTS_ROOT", facts_root)
    monkeypatch.setattr(retrieval, "FACTS_ROOT", facts_root)
    from agent_mcp import facts as facts_mod
    monkeypatch.setattr(facts_mod, "FACTS_ROOT", facts_root)
    monkeypatch.setattr(fi, "FACTS_ROOT", facts_root)
    monkeypatch.setattr(fi, "CORRECTIONS_PATH", vault_root / "memory" / "corrections.md")
    # The live logs live in `lloyd/USER.md` and `lloyd/MEMORY.md`, and the reader
    # consults all three. Left as None, `corrections_paths()` resolves the three
    # constants above at call time; pinning a list here would be a fourth path to
    # keep in sync.
    monkeypatch.setattr(fi, "CORRECTIONS_BULLETS_PATH", vault_root / "lloyd" / "USER.md")
    # Patched too, and it is not optional (#2789): the third source resolves
    # through `VAULT_ROOT`, which is the REAL vault, so a fixture that repointed
    # only the two older constants would have every corrections test in this file
    # silently reading the operator's live `lloyd/MEMORY.md` — 12 dated
    # `[feedback]` bullets, 4 of them inside a 30-day window — and reporting a
    # verdict that mixed a temp vault with the running system. Two of three is not
    # isolation; it is a test whose result depends on what the operator recorded
    # this week.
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
    shared._invalidate_entity_dirs_cache()
    retrieval.invalidate_fact_file_cache()
    retrieval._entity_index_cache = None


#: Pass this as a fact's `created_at` or `source_doc` value to leave that key
#: out of the written front matter entirely. `_read_facts_cached` hands back the
#: YAML entries verbatim, so a fact whose file never carried a key comes back as
#: a dict that *omits* the key — which is not the same object as the key present
#: with value None. That distinction is the live shape, not a hypothetical: the
#: 2026-09-21 `pass@k` winner row (#1348) had neither `created_at` nor
#: `source_doc` among its keys (`['category', 'confidence', 'entity',
#: 'event_date', 'fact', 'id', 'provenance', 'source_file']`), so a guard
#: written `f["created_at"]` raises `KeyError` on the exact row it exists to
#: catch, and a fixture that could only write `created_at: None` could not
#: reproduce it at all.
OMIT = object()


def _write_facts(root, entity, category, facts):
    """One fact file with explicit per-fact fields (mirrors the real shape).

    `created_at` is required unless it is `OMIT`; `source_doc` defaults to
    `None` and is written as `None`, so every fixture here has always written a
    fact that carries `created_at` — the shape the confidence tests in section 2
    and 2b are built on, and the reason the attribution guard (#1348) does not
    disturb them. `OMIT` is the only way to write the keyless row the live
    corpus is mostly made of.
    """
    d = root / entity
    d.mkdir(parents=True, exist_ok=True)
    prepared = []
    for i, f in enumerate(facts, start=1):
        created_at = f["created_at"]
        source_doc = f["source_doc"] if "source_doc" in f else None
        row = {
            "fact": f["fact"], "confidence": f.get("confidence", 0.9),
            # An explicit id wins: ids are per-file counters, so a test that
            # wants two category files to share `fact-001` — the collision the
            # live corpus actually has — has to be able to say so. Without the
            # override every helper-written id is category-prefixed and
            # collision-free, which is why the collision went untested.
            "category": category, "id": f.get("id") or f"{category[:4]}-{i:03d}",
            "invalid_at": None, "expired_at": None, "provenance": "STATED",
        }
        if created_at is not OMIT:
            row["created_at"] = created_at
            row["valid_at"] = created_at
        if source_doc is not OMIT:
            row["source_doc"] = source_doc
        prepared.append(row)
    fm = {"type": "facts", "entity": entity, "category": category, "facts": prepared}
    (d / f"{entity}-{category}.md").write_text(
        f"---\n{yaml.dump(fm, sort_keys=False)}---\n\n# {entity}\n", encoding="utf-8")


def _active(st, entity=None):
    return st.facts_idx.count(entity=entity, active_only=True)


def _reindex(st, root):
    st.facts_idx.reindex(root=root)


def _days_ago(n, hours=0):
    return (datetime.now(timezone.utc) - timedelta(days=n, hours=hours)).isoformat()


def _filler(prefix, n, days=20, confidence=0.9):
    """`n` facts that pair with nothing — not each other, not an opposing term.

    Size a scan up to the bound without the size coming from claims the scan would
    flag. The detector pairs two facts above 0.6 token overlap, so 50 rows phrased
    alike are C(50,2) = 1,225 near-duplicate pairs in one category and a test that
    then asserted a pair count would be asserting nothing about the pair it was
    built for. Each row here carries the entity prefix and the word `marker`, and
    six tokens unique to itself, so the Jaccard overlap the detector computes
    between any two rows is 2/14 = 0.14 against its 0.6 trigger. The six are
    coinages and none is a member of `_OPPOSING_PAIRS`, so a filler row cannot
    become an opposing-terms pair either — nor pair with a test's real pair, which
    sits 0.083 from a filler row.
    """
    return [{"fact": f"{prefix} marker zts{i} qlu{i} vex{i} wray{i} yron{i} zura{i}",
             "created_at": _days_ago(days), "confidence": confidence}
            for i in range(n)]


# ── 1. signals: a real source, not an invented one ───────────────────────────

def test_correction_signal_names_the_entity_the_user_contested(world):
    """`memory/corrections.md` entries are the user's own corrections; the
    entity named in the entry is the one worth re-checking."""
    facts_root, st, vault_root = world
    # An entity with no facts has nothing to improve, and a heading that names
    # an unknown word must not become a fact edit — so TTS has to exist first.
    _write_facts(facts_root, "TTS", "state",
                 [{"fact": "TTS built-in voices return 500 errors.", "created_at": _days_ago(4)}])
    _reindex(st, facts_root)
    # Relative dates, not literals: this fixture feeds a windowed read, and a
    # hard-coded heading is inside the window only until the calendar says
    # otherwise — the same trap #802 names for the live log, and one that a
    # green suite cannot see coming (`_ago`, section 1c).
    (vault_root / "memory" / "corrections.md").write_text(
        "# Corrections Log\n\n"
        f"## {_ago(1)} 07:00 PDT — TTS service status\n"
        "**Correction:** TTS is fixed; the built-in voices were returning 500s.\n\n"
        f"## {_ago(2)} 09:00 PDT — plain prose with no entity\n"
        "**Correction:** nothing entity-shaped here.\n",
        encoding="utf-8")
    found = fi.read_correction_signals()
    assert [s["entity"] for s in found] == ["TTS"], found
    assert found[0]["source"] == "corrections"


def test_drift_signal_finds_the_tree_a_writer_touched_today(world):
    """A fact file written in the last N days is a claim that may already be
    stale — it is the only automatic feedback source the store itself offers."""
    import os
    facts_root, st, _ = world
    _write_facts(facts_root, "FRESH", "state",
                 [{"fact": "FRESH is running on the box.", "created_at": _days_ago(40)},
                  {"fact": "FRESH runs two workers.", "created_at": _days_ago(2)}])
    _write_facts(facts_root, "STALE", "state",
                 [{"fact": "STALE is not running.", "created_at": _days_ago(60)}])
    _reindex(st, facts_root)
    old = datetime.now() - timedelta(days=30)
    stale_file = facts_root / "STALE" / "STALE-state.md"
    os.utime(stale_file, (old.timestamp(), old.timestamp()))
    os.utime(facts_root / "STALE", (old.timestamp(), old.timestamp()))
    found = fi.read_drift_signals(days=3)
    assert [s["entity"] for s in found] == ["FRESH"], found
    assert found[0]["source"] == "drift"
    # #1461: the backdated mtimes above no longer decide anything. Freshen
    # STALE's file the way the nightly rebuild does — rewritten, rows unchanged
    # — and it is still not drift: its newest row was created 60 days ago.
    os.utime(stale_file, None)
    os.utime(facts_root / "STALE", None)
    found = fi.read_drift_signals(days=3)
    assert [s["entity"] for s in found] == ["FRESH"], found


def test_collect_signals_dedupes_by_entity(world):
    facts_root, st, vault_root = world
    _write_facts(facts_root, "TTS", "state",
                 [{"fact": "TTS built-in voices return 500 errors.", "created_at": _days_ago(1)}])
    _reindex(st, facts_root)
    # Both sources must name TTS for the dedupe to be exercised: a row created
    # yesterday (drift reads `created_at` since #1461, and this row used to be
    # drift only through its file mtime) and a dated, in-window correction (an
    # undated heading names no entity since #802).
    (vault_root / "memory" / "corrections.md").write_text(
        f"## {_ago(1)} 07:00 PDT — TTS regression\n**Correction:** TTS broke again.\n",
        encoding="utf-8")
    assert "TTS" in {s["entity"] for s in fi.read_drift_signals(days=3)}
    assert "TTS" in {s["entity"] for s in fi.read_correction_signals()}
    signals = fi.collect_signals(sources=("corrections", "drift"))
    assert sum(1 for s in signals if s["entity"] == "TTS") == 1
    assert signals[0]["source"] == "corrections", signals


# ── 1b. #699: the drift slice must be the newest writes, and its size stated ──
#
# Nightly `--limit 40` took the ASCII-earliest 40 of the drifted pool — 1,594
# entities with a fact file written in the last 3 days, measured 2026-09-15 —
# so the pass never looked at today's writes: the records for 09-12, 09-13 and
# 09-14 hold the identical 40 entities with `actions_planned=0`, and that slice
# shared 0 of 38 entities with the 38 most-recently-written ones. Two defects,
# both pinned below: the ranking, and a report that gave no denominator for its
# zero. The overlap number itself moves with the nightly pool — re-measured
# against live `main` on 2026-09-16 it was 2 of 38 over 1,552 candidates, and
# 0 of 38 over 1,269 the morning of the same day — so what these tests pin is
# the ranking, not a number. Post-fix, the same live check on 2026-09-16 reads
# 38 of 38 over that same 1,552.


def _aged(facts_root, entity, days=0, hours=0):
    """Backdate every fact row of one entity so its drift age is explicit.

    Stamps each row's `created_at` — the field the drift signal reads since
    #1461 — and deliberately leaves the file mtime at "just now": the rewrite
    here is what the nightly rebuild does to every file, so a fixture that
    passes with fresh mtimes is one the mtime signal could not have passed.

    Fails when `entity` matches no fact file. A helper that silently no-ops on a
    missed target leaves that entity freshly written, so a fixture meaning "this
    one is 30 days old" quietly becomes "this one is new" and the test it feeds
    keeps passing while pinning nothing — the review rung of this item's first
    round found the helper doing exactly that, and clause 5 is the guard.
    """
    stamp = _days_ago(days, hours=hours)
    paths = list((facts_root / entity).glob("*.md"))
    assert paths, (
        f"_aged({entity!r}) matched no *.md under {facts_root}, so the intended "
        f"backdating never happened and that entity is still freshly written")
    for path in paths:
        text = path.read_text(encoding="utf-8")
        end = text.index("\n---", 3)
        fm = yaml.safe_load(text[3:end])
        assert fm.get("facts"), f"{path} carries no fact rows to backdate"
        for row in fm["facts"]:
            row["created_at"] = stamp
        path.write_text(f"---\n{yaml.dump(fm, sort_keys=False)}{text[end + 1:]}",
                        encoding="utf-8")


def _five_drifted(facts_root, st):
    """Five entities that all drifted, aged 6 hours apart: E0's last write is 24 h
    ago, E1's 18 h, E2's 12 h, E3's 6 h, and E4's is now. Returned in the
    newest-first order the fixed ranking must produce."""
    for name in ("E0", "E1", "E2", "E3", "E4"):
        _write_facts(facts_root, name, "state",
                     [{"fact": f"{name} is running on the box.", "created_at": _days_ago(2)}])
    _reindex(st, facts_root)
    for i, name in enumerate(("E0", "E1", "E2", "E3", "E4")):
        _aged(facts_root, name, hours=(4 - i) * 6)
    return ["E4", "E3", "E2", "E1", "E0"]


def test_drift_limit_takes_the_newest_write_not_the_alphabetical_head(world):
    """#699 clause 1: two entities whose fact files have different mtimes and
    `limit=1` must return the *newer* one — even though the older one sorts
    first by name, which is precisely the slice the nightly pass selected."""
    facts_root, st, _ = world
    for name in ("ALPHA_STALE", "ZEBRA_FRESH"):
        _write_facts(facts_root, name, "state",
                     [{"fact": f"{name} is running on the box.", "created_at": _days_ago(2)}])
    _reindex(st, facts_root)
    _aged(facts_root, "ALPHA_STALE", days=2)   # ASCII-earliest, written 2 days ago
    _aged(facts_root, "ZEBRA_FRESH", hours=1)  # ASCII-latest, written an hour ago

    found = fi.read_drift_signals(days=3, limit=1)
    assert [s["entity"] for s in found] == ["ZEBRA_FRESH"], found
    assert found[0]["source"] == "drift"


def test_drift_signals_are_ranked_newest_first_as_a_list(world):
    """The ranking holds for the whole returned slice, not just the survivor of
    a limit of 1: five entities written 6 hours apart come back newest-first,
    and each `evidence` stamp agrees with the order it was ranked on."""
    facts_root, st, _ = world
    expected = _five_drifted(facts_root, st)

    found = fi.read_drift_signals(days=3, limit=5)
    assert [s["entity"] for s in found] == expected, found
    stamps = [s["evidence"] for s in found]
    assert stamps == sorted(stamps, reverse=True), stamps
    # The slice a truncated run takes is a prefix of the full ranking, so the
    # `limit=38` set is the 38 newest of the whole candidate pool by construction.
    full = fi.read_drift_signals(days=3, limit=10 ** 9)
    assert full[:3] == found[:3], (full[:3], found[:3])


def test_run_record_names_the_denominator_it_selected_from(world):
    """#699 clause 2: `actions planned=0` was a statement about 40 entities read
    as a statement about the tree. The record must carry the candidate total the
    run selected from, distinct from `signals`, so the scanned fraction is
    computable from the JSON a run already writes."""
    facts_root, st, _ = world
    expected = _five_drifted(facts_root, st)

    rec = fi.run_improvement(sources=("drift",), days=3, limit=2)
    assert rec["drift_candidates_total"] == 5, rec["drift_candidates_total"]
    assert rec["signals"] == 2, rec["signals"]
    assert rec["entities"] == expected[:2], rec["entities"]
    # The zero the item complained about, now readable as a zero over 2 of 5.
    assert rec["actions_planned"] == 0
    assert rec["signals"] < rec["drift_candidates_total"]

    saved = json.loads(Path(rec["record_path"]).read_text(encoding="utf-8"))
    assert saved["drift_candidates_total"] == 5, saved.keys()
    assert saved["drift_candidates_total"] != saved["signals"]

    # Explicit entities consult no drift population, so there is no denominator
    # to print — 0 would be a number the run never measured.
    named = fi.run_improvement(entities=["E4"], record=False)
    assert named["drift_candidates_total"] is None, named["drift_candidates_total"]


def test_cli_summary_reports_scanned_over_total(world, capsys, monkeypatch):
    """#699 clause 3: the stdout line is what a worker quotes in its report, so
    it carries the denominator too — `scanned=2 of 5`, not a bare `scanned=2`."""
    facts_root, st, _ = world
    _five_drifted(facts_root, st)
    spec = importlib.util.spec_from_file_location("fact_improvement_cli", _SCRIPT_PATH)
    cli = importlib.util.module_from_spec(spec)
    sys.modules["fact_improvement_cli"] = cli
    spec.loader.exec_module(cli)

    monkeypatch.setattr(sys, "argv", ["fact-improvement.py", "--sources", "drift", "--limit", "2"])
    assert cli.main() == 0
    out = capsys.readouterr().out
    assert "entities scanned=2 of 5 drift candidates" in out, out


def test_improvement_reports_the_denominator_in_its_record(world):
    """The record is the pass's only report: the nightly script prints it and
    writes it to `_pipeline/improvement/`. Pin that the denominator is in it.
    (It was pinned across the `improve` MCP tool's serialisation until that
    tool was retired on 2026-09-23; nothing calls the pass over MCP now.)"""
    facts_root, st, _ = world
    _five_drifted(facts_root, st)

    payload = fi.run_improvement(sources=("drift",), limit=2)
    payload = json.loads(json.dumps(payload))
    assert payload["drift_candidates_total"] == 5, sorted(payload)
    assert payload["signals"] == 2, payload["signals"]
    # #1383: the store verdict is read by whoever receives this payload, not
    # only by the script's exit code, so it has to survive the same
    # serialization. `improve()` is a pass-through, which is exactly why the
    # key is worth pinning here rather than assumed.
    assert payload["store_ok"] is True and payload["store_error"] is None, payload


def test_corrections_outrank_drift_when_every_drift_write_is_newer(world):
    """#699 clause 4: re-ranking drift by recency must not promote drift over a
    correction. `TTS` was contested by the user and its last write is 30 days
    old, so every drift mtime in the tree is newer — and it still comes first,
    followed by the newest drift, not the alphabetically-first one."""
    facts_root, st, vault_root = world
    _write_facts(facts_root, "TTS", "state",
                 [{"fact": "TTS built-in voices return 500 errors.", "created_at": _days_ago(30)}])
    for name in ("AAA", "BBB"):
        _write_facts(facts_root, name, "state",
                     [{"fact": f"{name} is running on the box.", "created_at": _days_ago(1)}])
    _reindex(st, facts_root)
    _aged(facts_root, "TTS", days=30)
    _aged(facts_root, "AAA", days=1)
    _aged(facts_root, "BBB", hours=1)
    # `_ago`, not a literal date: the corrections branch is windowed, so a
    # hard-coded heading silently stops being a correction (see 1c).
    (vault_root / "memory" / "corrections.md").write_text(
        f"## {_ago(1)} 09:00 PDT — TTS regression\n"
        "**Correction:** TTS broke again.\n", encoding="utf-8")

    # The docstring's premise — every drift mtime is newer than TTS's — is a
    # measured claim, not a fixture intention: if the 30-day backdating above had
    # missed its target, TTS would still be in the drift pool and the ordering
    # below would pass for the wrong reason (dedupe keeps corrections first).
    drift_pool = {s["entity"] for s in fi.read_drift_signals(days=3, limit=10 ** 9)}
    assert "TTS" not in drift_pool, sorted(drift_pool)
    assert {"AAA", "BBB"} <= drift_pool, sorted(drift_pool)

    signals = fi.collect_signals(sources=("corrections", "drift"), days=3, limit=2)
    assert [(s["entity"], s["source"]) for s in signals] == [
        ("TTS", "corrections"), ("BBB", "drift")], signals


# ── 1b'. #1461: drift reads per-fact created_at, and names a sweep or a stall ──
#
# The nightly rebuild rewrites the whole fact tree, so on 2026-09-25 11,806 of
# 11,807 entity dirs had a file modified inside the 3-day window: the "drift
# pool" was the corpus and `scanned=40 of 11806` named the tree, not a slice.
# The inverse was silent: a rebuild stopped for >3 days would print
# `signals=0` and exit 0. Every tree below is written in the test, so every
# file's mtime is "now" — the rebuild's shape — and only `created_at` differs.

def _dated_tree(facts_root, st, recent=(), old=()):
    """Entities with rows created 2 h ago (`recent`) and 30 days ago (`old`)."""
    for name in recent:
        _write_facts(facts_root, name, "state",
                     [{"fact": f"{name} is running.", "created_at": _days_ago(0, hours=2)}])
    for name in old:
        _write_facts(facts_root, name, "state",
                     [{"fact": f"{name} is running.", "created_at": _days_ago(30)}])
    _reindex(st, facts_root)


def _cli(monkeypatch, capsys, *argv):
    spec = importlib.util.spec_from_file_location("fact_improvement_cli_1461", _SCRIPT_PATH)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    monkeypatch.setattr(sys, "argv", ["fact-improvement.py", *argv])
    code = cli.main()
    return code, capsys.readouterr().out


def test_drift_pool_is_a_strict_subset_when_only_mtimes_are_fresh(world):
    """Clause 1: five dirs rewritten just now, two with rows created inside the
    window. The mtime signal called all five drift; the pool is the two."""
    facts_root, st, _ = world
    _dated_tree(facts_root, st, recent=("NEW1", "NEW2"), old=("OLD1", "OLD2", "OLD3"))

    candidates, census = fi._drift_scan(3)
    assert sorted(c["entity"] for c in candidates) == ["NEW1", "NEW2"], candidates
    assert census["corpus"] == 5 and census["pool"] == 2, census
    assert census["fraction"] == 0.4 and census["status"] == "slice", census

    rec = fi.run_improvement(sources=("drift",), days=3, limit=40, record=False)
    assert rec["drift_candidates_total"] == 2
    assert rec["drift_corpus_total"] == 5
    assert rec["drift_pool_fraction"] == 0.4
    assert rec["drift_status"] == "slice"


def test_a_pool_that_is_the_corpus_is_named_a_sweep(world, capsys, monkeypatch):
    """Clause 2: when every dir has a row created in the window (a rebuild
    re-stamped them), the count line carries the fraction and stdout says
    `sweep` — `of 5 drift candidates` alone read as a selection."""
    facts_root, st, _ = world
    _dated_tree(facts_root, st, recent=("A1", "A2", "A3", "A4", "A5"))

    code, out = _cli(monkeypatch, capsys, "--sources", "drift", "--limit", "2")
    assert code == 0, out
    assert "entities scanned=2 of 5 drift candidates (5/5 entity dirs = 100.00% of the corpus)" \
        in out, out
    assert "[drift] sweep: 5 of 5 entity dirs" in out, out
    assert "[drift] 0 candidates" not in out, out


def test_an_empty_pool_prints_a_stale_line_not_a_bare_zero(world, capsys, monkeypatch):
    """Clause 3: nothing created inside the window across a populated tree is
    a stopped writer. The record says `stale` with the newest row's date, and
    stdout says so beside the counts — the drift twin of #802's corrections
    line."""
    facts_root, st, _ = world
    _dated_tree(facts_root, st, old=("OLD1", "OLD2"))

    rec = fi.run_improvement(sources=("drift",), days=3, record=False)
    assert rec["drift_candidates_total"] == 0 and rec["signals"] == 0
    assert rec["drift_status"] == "stale", rec["drift_status"]
    assert rec["drift_newest_fact"][:10] == _days_ago(30)[:10], rec["drift_newest_fact"]

    code, out = _cli(monkeypatch, capsys, "--sources", "drift")
    assert "[drift] 0 candidates in window: no fact created in the last 3 days " \
           "across 2 entity dirs; stale since " + _days_ago(30)[:10] in out, out
    assert "[drift] sweep" not in out, out


def test_a_discriminating_pool_prints_neither_drift_caveat(world, capsys, monkeypatch):
    """The two caveats are verdicts, not decoration: a real slice prints the
    fraction and no `[drift]` line at all."""
    facts_root, st, _ = world
    _dated_tree(facts_root, st, recent=("NEW1",), old=("OLD1", "OLD2", "OLD3"))

    code, out = _cli(monkeypatch, capsys, "--sources", "drift")
    assert "entities scanned=1 of 1 drift candidates (1/4 entity dirs = 25.00% of the corpus)" \
        in out, out
    assert "[drift]" not in out, out


def test_drift_census_is_null_when_drift_was_not_consulted(world):
    """A run that walked no tree measured no corpus: every census key is None,
    never 0, for explicit entities and for `--sources corrections`."""
    facts_root, st, _ = world
    _dated_tree(facts_root, st, recent=("NEW1",))
    for rec in (fi.run_improvement(entities=["NEW1"], record=False),
                fi.run_improvement(sources=("corrections",), record=False)):
        for key in ("drift_candidates_total", "drift_corpus_total", "drift_pool_fraction",
                    "drift_status", "drift_newest_fact", "drift_undated_dirs"):
            assert rec[key] is None, (key, rec[key])


def test_drift_reads_front_matter_rows_only_and_counts_undated_dirs(world):
    """A `created_at:` line in the rendered body is not a row, and a dir whose
    rows carry no `created_at` at all is counted `undated`, never drift."""
    facts_root, st, _ = world
    _write_facts(facts_root, "KEYLESS", "state",
                 [{"fact": "KEYLESS has no stamp.", "created_at": OMIT}])
    body = facts_root / "KEYLESS" / "KEYLESS-state.md"
    body.write_text(body.read_text(encoding="utf-8")
                    + f"\ncreated_at: '{_days_ago(0)}'\n", encoding="utf-8")
    _dated_tree(facts_root, st, recent=("NEW1",))

    candidates, census = fi._drift_scan(3)
    assert [c["entity"] for c in candidates] == ["NEW1"], candidates
    assert census["undated"] == 1 and census["corpus"] == 2, census


# ── 1c. #802: the corrections window, its threading, and its stale marker ────
#
# `memory/corrections.md` has had one commit ever (the 2026-08-22 baseline) and
# its newest dated heading is 2026-05-08, yet the corrections branch of the
# signal union applied no date filter at all while the drift branch took
# `days=DRIFT_WINDOW_DAYS`. The two 2026-05-08 headings therefore entered every
# nightly run as if they were fresh corrections — and, because
# `_collect_signals` extends corrections into the union first, ahead of every
# drift candidate. A window constant exists now; what is pinned below is the
# four things that make it real: it filters in both directions, the caller's
# window is the one the reader uses, a wholly stale log is recorded as stale
# rather than as a zero, and the function's own prose names the route it is.
#
# Dates here are relative to an explicit `now` (`_ago`) or to the constant, so
# no fixture ages out of the window it is testing — the shape that made the two
# hard-coded headings above (#802's own hazard, noted at filing) rot within a
# fortnight of being written.

def _ago(days: int, now: datetime | None = None) -> str:
    """ISO date `days` before `now` (default: real now, UTC)."""
    base = now or datetime.now(timezone.utc)
    return (base - timedelta(days=days)).date().isoformat()


def _corrections_log(path, entries):
    """Write a `memory/corrections.md` carrying one dated heading per entry."""
    path.write_text(
        "# Corrections Log\n\n" + "".join(
            f"## {date} 07:00 PDT — {entity} service status\n"
            f"**Correction:** the {entity} status was wrong.\n\n"
            for date, entity in entries),
        encoding="utf-8")
    return path


def test_the_corrections_window_admits_an_in_window_entry_and_drops_an_older_one(world):
    """Both directions, pinned against an injected `now`.

    An entry 3 days old is a correction; one 15 days past the window is not an
    entry at all, but it is still counted, because a window that silently drops
    is indistinguishable from a log that is empty.
    """
    facts_root, st, vault_root = world
    now = datetime(2026, 9, 24, 12, 0, tzinfo=timezone.utc)
    for name in ("TTS", "ZED"):
        _write_facts(facts_root, name, "state",
                     [{"fact": f"{name} is running on the box.", "created_at": _days_ago(4)}])
    _reindex(st, facts_root)
    head = _corrections_log(vault_root / "memory" / "corrections.md", [
        (_ago(3, now), "TTS"), (_ago(fi.CORRECTIONS_WINDOW_DAYS + 15, now), "ZED")])

    found = fi.read_correction_signals(now=now)
    assert [s["entity"] for s in found] == ["TTS"], (
        "an entry inside the window must survive and one past it must not", found)
    per = fi.last_corrections_read()["sources"][str(head)]
    assert (per["in_window"], per["outside_window"]) == (1, 1), per


def test_collect_signals_threads_its_corrections_window_into_the_read(world):
    """The window is an argument, not only a default.

    Before this, `collect_signals(days=…)` threaded the window to the drift
    branch alone and the corrections branch received none, so no caller could
    narrow or widen what a stale log contributes. The same log must yield a
    signal under a 60-day window and nothing under a 7-day one, and the read
    must report the window it actually used.
    """
    facts_root, st, vault_root = world
    _write_facts(facts_root, "TTS", "state",
                 [{"fact": "TTS built-in voices return 500 errors.", "created_at": _days_ago(4)}])
    _reindex(st, facts_root)
    _corrections_log(vault_root / "memory" / "corrections.md", [(_ago(40), "TTS")])
    (vault_root / "lloyd" / "USER.md").write_text(
        "# User\n\n## corrections_log\n", encoding="utf-8")

    narrow = fi.collect_signals(sources=("corrections",), corrections_days=7)
    assert narrow == [], "a 40-day-old correction must not pass a 7-day window"
    assert fi.last_corrections_read()["window_days"] == 7

    wide = fi.collect_signals(sources=("corrections",), corrections_days=60)
    assert [s["entity"] for s in wide] == ["TTS"], (
        "the same entry must pass a 60-day window — the argument, not the "
        "constant, decides what is admitted", wide)
    assert fi.last_corrections_read()["window_days"] == 60


def test_a_fully_stale_corrections_log_is_recorded_as_stale_not_as_zero(world):
    """"0 corrections" and "the log has been stale since 2026-05-08" are two
    different verdicts, and a run record that cannot say which it means is the
    instrument that reads as a quiet week while it is dead.
    """
    facts_root, st, vault_root = world
    _write_facts(facts_root, "TTS", "state",
                 [{"fact": "TTS built-in voices return 500 errors.", "created_at": _days_ago(4)}])
    _reindex(st, facts_root)
    newest = _ago(400)
    _corrections_log(vault_root / "memory" / "corrections.md", [(newest, "TTS")])
    (vault_root / "lloyd" / "USER.md").write_text(
        "# User\n\n## corrections_log\n\nStanding corrections only.\n", encoding="utf-8")
    # The third log (#2789) is written here, present and holding no correction: an
    # absent source is reported `missing`, and `_roll_up`'s documented rule is
    # "signals beat everything, else the worst file" — so a file that simply is not
    # there would outrank this test's subject and the aggregate would say `missing`
    # instead of naming the stale log. Writing the quiet index is what keeps this
    # node testing the verdict it was written for. The per-source block below is
    # where an absent third log would have to be caught, and it is asserted there.
    _memory_index(vault_root / "lloyd" / "MEMORY.md", [],
                  [("project", "state note: the pass selects its own pool")])

    rec = fi.run_improvement(sources=("corrections",))
    assert rec["signals"] == 0, rec["signals"]
    assert rec["corrections_status"] == "no_entries_in_window", rec["corrections_status"]
    # The marker: newest entry in the stale log, and the window that excluded it.
    assert rec["corrections_stale_since"] == newest, rec["corrections_stale_since"]
    assert rec["corrections_window_days"] == fi.CORRECTIONS_WINDOW_DAYS
    assert rec["corrections_path"] is None, (
        "no signal came from any log, so no log may be named as its source")

    # The other zero stays distinguishable from it: a log with nothing in it is
    # `empty`, and there is no date to name.
    (vault_root / "memory" / "corrections.md").write_text(
        "# Corrections Log\n", encoding="utf-8")
    fresh = fi.run_improvement(sources=("corrections",))
    assert fresh["corrections_status"] == "empty", fresh["corrections_status"]
    assert fresh["corrections_stale_since"] is None, fresh["corrections_stale_since"]
    assert fresh["corrections_window_days"] == fi.CORRECTIONS_WINDOW_DAYS


def test_cli_reports_a_stale_corrections_log_instead_of_a_bare_zero(world, capsys,
                                                                    monkeypatch):
    """The process boundary: the nightly job runs this script and quotes its
    stdout, so a dead channel has to be visible on the line it prints and in the
    record it persists — not only in a key inside the JSON nobody opens.
    """
    facts_root, st, vault_root = world
    _write_facts(facts_root, "TTS", "state",
                 [{"fact": "TTS built-in voices return 500 errors.", "created_at": _days_ago(4)}])
    _reindex(st, facts_root)
    newest = _ago(400)
    _corrections_log(vault_root / "memory" / "corrections.md", [(newest, "TTS")])
    (vault_root / "lloyd" / "USER.md").write_text(
        "# User\n\n## corrections_log\n\nStanding corrections only.\n", encoding="utf-8")

    spec = importlib.util.spec_from_file_location("fact_improvement_cli_stale",
                                                 _SCRIPT_PATH)
    cli = importlib.util.module_from_spec(spec)
    sys.modules["fact_improvement_cli_stale"] = cli
    spec.loader.exec_module(cli)

    monkeypatch.setattr(sys, "argv", ["fact-improvement.py", "--sources", "corrections"])
    assert cli.main() == 0
    out = capsys.readouterr().out
    assert f"log stale since {newest} (window {fi.CORRECTIONS_WINDOW_DAYS} days)" in out, out

    # The same verdict has to survive into the persisted record, since that is
    # what an audit reads a week later.
    record = sorted(Path(fi.RECORD_DIR).glob("*.json"))[-1]
    persisted = json.loads(record.read_text(encoding="utf-8"))
    assert persisted["corrections_stale_since"] == newest, sorted(persisted)
    assert persisted["corrections_window_days"] == fi.CORRECTIONS_WINDOW_DAYS


def test_the_corrections_reader_docstring_names_the_route_and_the_window():
    """The docstring used to assert that nothing routes `corrections.md` into
    *fact* quality while the function below it was exactly that route. Prose
    that denies the call path is how a dead channel survives: the reader, the
    record and the metric all said "no corrections" and nothing said "the
    channel is the fact-quality signal, and here is its window".

    The same node now pins the other prose failure in that passage: a sentence
    that defers a decision already made. #2789's owed pass ruled on 2026-10-18
    that `lloyd/USER.md` stays a corrections source, and the docstring kept
    saying the question was left "to its owed pass — this round keeps reading it
    rather than deciding", while an earlier sentence in the same block still
    called that file the live log. Both are pinned by what the text must NOT
    contain, and the settled ruling by what it MUST: `lloyd/MEMORY.md`'s dated
    `[feedback]` bullets as the channel a dated ruling lands in, and USER.md's
    `## corrections_log` as the standing-bullet surface that reaches a window
    only through `_file_fallback_date`. The presence arm is what stops the
    absence arm being satisfied by deleting the paragraph.

    Phrases are compared against the docstring with line wraps collapsed, and
    always against `inspect.getdoc` — never a grep of this module or of the
    source file. Two reasons: a docstring gets re-wrapped by anybody who edits it
    and a pin that snaps on a line break is a pin people delete; and the phrase
    `the live log is `lloyd/USER.md`` occurs legitimately in this module's own
    comment above the undated-log section, so a file-wide absence grep fails with
    the code correct.
    """
    doc = inspect.getdoc(fi.read_correction_signals)
    assert "nothing routes" not in doc, doc
    for named in ("fact quality", "collect_signals", "run_improvement",
                  "CORRECTIONS_WINDOW_DAYS"):
        assert named in doc, f"docstring must name {named!r}: {doc}"

    flat = " ".join(doc.split())

    # The deferral, and the refuted live-log claim, both gone. Named in full and
    # verbatim on purpose: the bare substring "live log" is legitimate elsewhere
    # in this module, so a shorter pattern would refuse valid prose.
    for gone in ("leaves to its owed pass", "rather than deciding",
                 "the live log is `lloyd/USER.md`", "USER.md alone the live log"):
        assert gone not in flat, \
            f"docstring still defers the #2789 ruling or still claims {gone!r}: {doc}"

    # What the ruling actually says, so the gap left by those sentences is filled
    # with the decision and not with silence. Each fragment is a clause of the
    # ruling on #2789's activity log, not a phrasing preference.
    for settled in (
            "lloyd/USER.md` stays a corrections source",       # the ruling itself
            "admitted on its own date",                        # a dated bullet wins
            "standing",                                        # the 2 bullets' shape
            "_file_fallback_date",                             # the only leg for them
            "timestamp: '2026-07-11T18:49:41'",                # that file's fallback
            "lloyd/MEMORY.md",                                 # the dated surface
            "[feedback]",                                      # its entry shape
            "recorded now",                                    # it is the live channel
    ):
        assert settled in flat, \
            f"docstring must record the settled #2789 ruling ({settled!r}): {doc}"


# ── 1c. an UNDATED correction is still a correction (#2198) ──────────────────
#
# The live log is `lloyd/USER.md`'s `## corrections_log`, and its bullets are
# standing prose with no date on the line — the section's own text says it holds
# standing corrections and not a write-changelog (`lloyd/USER.md:74`), and it is
# written both by hand and by the nightly reflection job. The reader used to answer
# that shape by returning `(None, "")`: the prose was discarded with the date, the
# consumer counted `undated` and `continue`d before the token scan, and the channel
# has returned 0 signals every night since it moved. What is pinned below: the prose
# survives (clause 1); one documented fallback date places the entry and can say *no*
# (clause 2); an entry admitted on the log's own clock is never reported as one the
# operator dated, in the read or in the record (clause 3); a zero-signal night names
# the count, the date and where the date came from, on stdout and in the record
# (clause 4); the heading-shaped log is never admitted by that clock, which is a
# decision and not an accident; and the run record the item's numbers were quoted
# from is re-derivable from committed bytes (clause 5).

def _standing_log(path, bullets, *, front="", mtime_days_ago=None):
    """Write a `## corrections_log` bullet log; `bullets` are the lines verbatim.

    Verbatim on purpose: whether a bullet carries a date is the variable under
    test, so the helper must not add one. `front` is the file's front-matter block
    ("" = none, which leaves the file's mtime as the only clock), and
    `mtime_days_ago` stamps the bytes so a test can pin where on the window the
    file itself sits without waiting for a night to pass.

    Either configured path may be handed to it, including `memory/corrections.md`,
    which the live log shapes as headings: the reader chooses heading- or
    bullet-parsing from the file's CONTENT (`_SECTION_HEAD_RE` finds no section in a
    bullet log), so a bullet log written at that path is the same code path a live
    bullet log takes and not a mis-shape. The heading shape's half of that — an
    undatable heading log, which can never be admitted by the file clock — is pinned
    by `test_an_undatable_heading_log_is_never_admitted_by_the_file_clock`.
    """
    body = ((front if front.startswith("---") else f"---\n{front}---\n")
            if front else "")
    body += "# User\n\n## corrections_log\n\nStanding corrections only.\n"
    for bullet in bullets:
        body += f"- {bullet}\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    if mtime_days_ago is not None:
        epoch = (datetime.now(timezone.utc) - timedelta(days=mtime_days_ago)).timestamp()
        os.utime(path, (epoch, epoch))
    return path


def test_an_undated_corrections_bullet_returns_its_own_prose(world):
    """Clause 1: an undated entry keeps its text, or nothing downstream can place it.

    The old `return None, ""` was the second half of the bug: a caller that gets
    `""` cannot window the entry, cannot scan it for an entity, and cannot report
    what it dropped. The standing prose in the same section is still NOT an entry —
    the count, not just the text, is what keeps a run from crediting the operator
    with a mistake they never made.
    """
    _, _, vault_root = world
    log = _standing_log(vault_root / "lloyd" / "USER.md", [
        "**Standing**: a loaded-memory line names its source document",
        "**Standing**: TTS health verdicts require a synthetic end-to-end request"])
    entries, status, _skipped = fi._corrections_entries(log)
    assert status == "undated", status
    assert len(entries) == 2, entries            # the prose paragraph is not an entry
    assert [d for d, _ in entries] == [None, None], entries
    assert entries[0][1] == ("**Standing**: a loaded-memory line names its "
                             "source document"), entries[0]
    assert "TTS health verdicts" in entries[1][1], entries[1]
    assert all(text for _, text in entries), "an undated entry must never return ''"


def test_undated_bullets_are_placed_by_the_log_own_fallback_date(world):
    """Clause 2: one documented clock — front-matter `updated:`, else `timestamp:`,
    else mtime — and it admits entries only inside `window_days`.

    Both directions, because the point of giving the reader a clock is that it can
    refuse: the failure mode the item named is a fallback that silently admits every
    old standing correction forever, and a `timestamp:` 90 days back must yield
    `in_window: 0` and no signal. The third leg (no front matter at all) is pinned
    too, since `lloyd/USER.md` today carries `timestamp:` and NO `updated:`, so the
    waterfall's order is the live behaviour and not a hypothetical.
    """
    facts_root, st, vault_root = world
    _write_facts(facts_root, "TTS", "state",
                 [{"fact": "TTS is running on the box.", "created_at": _days_ago(4)}])
    _reindex(st, facts_root)
    _write_facts(facts_root, "ZED", "state",
                 [{"fact": "ZED is running on the box.", "created_at": _days_ago(4)}])
    _reindex(st, facts_root)
    fresh = _standing_log(vault_root / "memory" / "corrections.md",
                          ["TTS built-in voices are the wrong default"],
                          front=f"updated: '{_ago(2)}T09:00:00'\n")
    stale = _standing_log(vault_root / "lloyd" / "USER.md",
                          ["TTS health verdicts require a synthetic request"],
                          front=f"timestamp: '{_ago(90)}T09:00:00'\n")
    got = fi.read_correction_signals()
    assert [s["entity"] for s in got] == ["TTS"], got
    assert got[0]["corrections_path"] == str(fresh)
    # The evidence says which clock placed it, so a reader of the signal alone can
    # see this is a standing correction and not something the operator dated today.
    assert got[0]["entry_date_origin"] == "front_matter:updated", got[0]
    assert got[0]["evidence"] == (
        f"[standing correction; placed by front_matter:updated date {_ago(2)}] "
        "TTS built-in voices are the wrong default"), got[0]
    # One 200-character budget, shared by both shapes: the label is spent from
    # inside it and not stacked on top, so a fallback-placed signal can neither
    # arrive over-long nor arrive unlabelled.
    assert len(got[0]["evidence"]) <= 200, len(got[0]["evidence"])
    assert got[0]["evidence"].startswith("[standing correction; placed by"), got[0]
    read = fi.last_corrections_read()["sources"]
    admitted = read[str(fresh)]
    assert (admitted["entries"], admitted["undated"], admitted["in_window"]) == (1, 1, 1)
    assert admitted["fallback_admitted"] == 1, admitted
    assert admitted["fallback_date"] == _ago(2), admitted
    assert admitted["fallback_origin"] == "front_matter:updated", admitted
    refused = read[str(stale)]
    assert (refused["entries"], refused["undated"], refused["in_window"],
            refused["outside_window"], refused["fallback_admitted"]) == (1, 1, 0, 1, 0), refused
    assert refused["fallback_date"] == _ago(90), refused
    assert refused["status"] == "no_entries_in_window", refused
    assert sum(1 for s in got if s["corrections_path"] == str(stale)) == 0, got
    # mtime leg: no front matter means the bytes' own stamp is the clock, and the
    # report says so rather than leaving the reader to guess which date it used.
    # `ZED` and not `TTS`: an entity a co-read log already claimed is deduped, and
    # a signal lost to dedupe would prove nothing about this clock.
    mtime_log = _standing_log(vault_root / "lloyd" / "USER.md",
                              ["ZED health needs a synthetic request"],
                              mtime_days_ago=5)
    got = fi.read_correction_signals()
    info = fi.last_corrections_read()["sources"][str(mtime_log)]
    assert info["fallback_origin"] == "mtime", info
    assert info["fallback_date"] == _ago(5), info
    assert info["fallback_admitted"] == 1, info
    zed = [s for s in got if s["entity"] == "ZED"]
    assert len(zed) == 1 and zed[0]["entry_date_origin"] == "mtime", got


def test_fallback_admitted_entries_are_never_reported_as_dated_ones(world):
    """Clause 3: the fallback gets its own count and its own status, on both sides.

    `undated` says how many lines carried no date; `fallback_admitted` says how many
    the clock placed inside the window; a log whose ONLY in-window content arrived
    that way reports `fallback_admitted`, never `entries_no_entity` or `signals` —
    while a log that ALSO has a genuinely dated in-window entry keeps a dated status
    and still counts its admitted bullet. The mixed log written below is that case:
    one dated entry and one undated one, both inside the window, so `in_window: 2` and
    `fallback_admitted: 1` — the count records the admission, and the status is not
    `fallback_admitted` either, because the window there is not filled only by the
    clock: one entry in it carries its own date. `fallback_admitted` as a status means
    "the file's date is the whole reason this log has in-window content", which is the
    case worth warning about, and nothing weaker. The two facts stay independent on
    purpose: the status says
    what KIND of evidence got in, the counts say how much of each kind. The vocabulary
    is one flat tuple, so the new member has to sit where its meaning sits: better than
    "nothing got in", worse than the same verdict earned from a date the operator wrote.
    """
    assert "fallback_admitted" in fi.CORRECTIONS_STATUSES, fi.CORRECTIONS_STATUSES
    order = fi.CORRECTIONS_STATUSES
    assert (order.index("entries_no_entity") < order.index("fallback_admitted")
            < order.index("no_entries_in_window")), order
    facts_root, st, vault_root = world
    for name in ("TTS", "ZED"):
        _write_facts(facts_root, name, "state",
                     [{"fact": f"{name} is running on the box.", "created_at": _days_ago(4)}])
    _reindex(st, facts_root)
    only_fallback = _standing_log(
        vault_root / "memory" / "corrections.md",
        ["TTS default voice is wrong", "**Standing**: TTS needs a synthetic check"],
        front=f"updated: '{_ago(2)}T09:00:00'\n")
    # A log with a real dated in-window entry AND an undated one, so the status has
    # to be the dated one and the fallback has to show up only as a count. `ZED`
    # here and `TTS` there because two logs naming one entity dedupe to one signal,
    # and a deduped signal would hide which entry the status was decided from.
    dated_too = _standing_log(
        vault_root / "lloyd" / "USER.md",
        [f"{_ago(3)}: ZED default is wrong", "**Standing**: ZED needs a synthetic check"],
        front=f"updated: '{_ago(2)}T09:00:00'\n")
    got = fi.read_correction_signals()
    assert sorted(s["entity"] for s in got) == ["TTS", "ZED"], got
    read = fi.last_corrections_read()["sources"]
    info = read[str(only_fallback)]
    assert info["status"] == "fallback_admitted", info
    assert (info["undated"], info["fallback_admitted"], info["in_window"]) == (2, 2, 2), info
    mixed = read[str(dated_too)]
    assert mixed["status"] not in ("fallback_admitted", "entries_no_entity",
                                   "no_entries_in_window"), mixed
    assert (mixed["undated"], mixed["fallback_admitted"], mixed["in_window"],
            mixed["outside_window"]) == (1, 1, 2, 0), mixed
    assert mixed["newest_entry"] == _ago(3), mixed   # the clock is not the newest entry
    assert [s["entity"] for s in got if s["corrections_path"] == str(dated_too)] == ["ZED"]
    assert next(s for s in got if s["entity"] == "ZED")["entry_date_origin"] == "entry"
    # The record carries the same distinction the read made, because the owed ruling
    # on whether standing corrections ever produce a USEFUL signal is made from these
    # records and not from a re-read of the log.
    rec = fi.run_improvement(apply=False, sources=("corrections",), limit=2,
                             max_actions=0, record=False)
    src = rec["corrections_sources"][str(only_fallback)]
    assert src["status"] == "fallback_admitted", src
    assert src["fallback_date"] == _ago(2) and src["fallback_admitted"] == 2, src
    assert rec["corrections_sources"][str(dated_too)]["fallback_admitted"] == 1, rec
    fallback_rec = rec["corrections_undated_fallback"]
    assert (fallback_rec["undated"], fallback_rec["admitted"]) == (3, 3), fallback_rec


def test_a_zero_signal_read_names_the_count_the_date_and_where_it_came_from(
        world, capsys, monkeypatch):
    """Clause 4: 0 signals with undated entries present has to explain itself.

    This is the half the run never printed: `memory/corrections.md` had a stale-line,
    so the pass printed one line and read as a two-source pass while the live log
    reported a bare `undated` and nothing else. The report must carry the undated
    count, the fallback date, and whether it came from front matter or the mtime —
    in the record AND on stdout, since a caveat only in the JSON nobody opens is the
    false green #802 was filed about.
    """
    facts_root, st, vault_root = world
    _write_facts(facts_root, "TTS", "state",
                 [{"fact": "TTS is running on the box.", "created_at": _days_ago(4)}])
    _reindex(st, facts_root)
    # Neither bullet names a registered entity, so the read legitimately yields zero
    # signals — the exact live shape of `lloyd/USER.md`, both entries prose rules.
    log = _standing_log(vault_root / "lloyd" / "USER.md", [
        "**Standing**: a loaded-memory line names its source document",
        "**Standing**: a health verdict needs a synthetic request"],
        front=f"timestamp: '{_ago(3)}T09:00:00'\n")
    # The co-read log, dated but far outside the window: the stale channel's own
    # line has to survive beside this one, and the file's date convention stays
    # relative so no future calendar can retire this assertion.
    _corrections_log(vault_root / "memory" / "corrections.md", [(_ago(400), "TTS")])
    assert fi.read_correction_signals() == [], fi.last_corrections_read()
    fb = fi.last_corrections_read()["undated_fallback"]
    assert fb["undated"] == 2 and fb["admitted"] == 2, fb
    assert fb["date"] == _ago(3) and fb["origin"] == "front_matter:timestamp", fb
    assert str(fb["undated"]) in fb["summary"] and fb["date"] in fb["summary"], fb
    assert "front matter" in fb["summary"], fb
    assert fi.last_corrections_read()["sources"][str(log)]["undated"] == 2
    # And the mtime leg says which leg it was, rather than borrowing the word
    # "front matter" for a timestamp no operator wrote.
    _standing_log(vault_root / "lloyd" / "USER.md",
                  ["**Standing**: a loaded-memory line names its source document"],
                  mtime_days_ago=4)
    fi.read_correction_signals()
    fb = fi.last_corrections_read()["undated_fallback"]
    assert fb["origin"] == "mtime" and "mtime" in fb["summary"], fb

    # The same process boundary #802 pinned: the nightly job quotes this script's
    # stdout, so the fallback has to reach the printed line and the persisted record,
    # not only a key inside the JSON nobody opens.
    spec = importlib.util.spec_from_file_location("fact_improvement_cli_undated",
                                                  _SCRIPT_PATH)
    cli = importlib.util.module_from_spec(spec)
    sys.modules["fact_improvement_cli_undated"] = cli
    spec.loader.exec_module(cli)
    monkeypatch.setattr(sys, "argv", ["fact-improvement.py", "--sources", "corrections"])
    assert cli.main() == 0
    out = capsys.readouterr().out
    printed = [ln for ln in out.splitlines() if ln.startswith("[corrections]")]
    assert any(_ago(4) in ln and "mtime" in ln and "undated" in ln for ln in printed), out
    record = sorted(Path(fi.RECORD_DIR).glob("*.json"))[-1]
    persisted = json.loads(record.read_text(encoding="utf-8"))
    assert persisted["corrections_undated_fallback"]["origin"] == "mtime", persisted
    # One undated bullet by this point (the rewrite above), placed by the mtime and
    # counted as admitted — the record has to carry both, or the night reads as a
    # bare zero with a date attached.
    src = persisted["corrections_sources"][str(log)]
    assert (src["undated"], src["fallback_admitted"], src["in_window"]) == (1, 1, 1), src
    assert src["fallback_date"] == _ago(4), src


def test_an_undatable_heading_log_is_never_admitted_by_the_file_clock(world):
    """The fallback is for a standing bullet, not for a log the reader cannot parse.

    `_corrections_entries`' heading branch drops a heading whose text carries no
    date, so a heading-shaped log contributes ZERO entries: there is nothing for the
    clock to place, the read stays `undated` with `fallback_date: null`, and no
    `undated_fallback` summary is produced for it. That is deliberate and pinned
    here rather than left to the shape of the code: admitting an undatable HEADING
    by the file's mtime is precisely the silent-admission failure #2198 was filed
    about, and the log that needed a clock is the bullet-shaped one.
    """
    _, _, vault_root = world
    (vault_root / "memory" / "corrections.md").write_text(
        "# Corrections Log\n\n## Standing rule about voices\n\nprose\n\n"
        "## Another rule with no date\n\nprose\n", encoding="utf-8")
    (vault_root / "lloyd" / "USER.md").write_text(
        "# User\n\n## corrections_log\n", encoding="utf-8")
    # The third element is #4681's tag census, and a heading log is the shape that has
    # none: no tag on any line, so no class admitted and nothing stepped over. Pinned
    # as the full tuple because this is where the no-census shape is settled — an index
    # block says `admitted_class: feedback, skipped: 91`, and a reader that cannot tell
    # a `skipped: 0` from a missing field cannot tell those two files apart.
    assert fi._corrections_entries(vault_root / "memory" / "corrections.md") == (
        [], "undated", {"admitted_class": None, "skipped": 0, "newest_skipped": None,
                        "dates": None})
    assert fi.read_correction_signals() == [], fi.last_corrections_read()
    info = fi.last_corrections_read()["sources"][
        str(vault_root / "memory" / "corrections.md")]
    assert info["status"] == "undated" and info["entries"] == 0, info
    assert info["fallback_date"] is None and info["fallback_admitted"] == 0, info
    assert fi.last_corrections_read()["undated_fallback"]["undated"] == 0, (
        "a log that yielded no entries must not be counted as undated entries "
        "awaiting a clock")


def test_the_committed_witness_bytes_still_carry_the_quoted_two_silent_channels():
    """Clause 5: the record #2198's numbers came from has history and is re-derivable.

    This is the tree's copy of the vault witness clause 5 names,
    `backlog/data/20261004-210010-dryrun.json` (committed under #2199), and identity
    between the two is CHECKED below rather than asserted in prose: when the vault is
    reachable the bytes must compare equal, and under the gate they are not, because
    the run happens with HOME at the round home where no vault exists — which is
    exactly why a copy had to be committed here for a node to read at all. No hash is
    quoted in this file or in `tests/fixtures/.gitignore`: a bare object-id in a
    comment gets read as a commit by whatever validates citations, and this claim has
    a better witness than a digest. The clause's own re-derive is `wc -l` of the
    record whole, which is why the file is kept whole rather than cut down to the
    two blocks the item quotes: 1052 lines is the figure it asks for.

    What the bytes say, and what the change is a response to: the pass printed
    `signals: 40`, every one of them from drift (`drift_status: slice`,
    `drift_candidates_total: 1887`), while BOTH correction channels returned 0 —
    `memory/corrections.md` 10 entries newest 2026-05-08 and outside the window,
    `lloyd/USER.md` 2 entries with BOTH undated and the bare status `undated`. And no
    key in either source block names a fallback, because before this change there was
    no clock to report: that absence is the defect, recorded.
    """
    witness = ROOT / "tests" / "fixtures" / "improvement_20261004-210010-dryrun.json"
    # The clause names the vault copy, so where the vault is readable the copy in the
    # tree is only a witness if it is the same bytes. Skipped, not assumed, when it is
    # not there — which is the gate's own condition.
    vault_copy = Path.home() / "obsidian" / "backlog" / "data" / (
        "20261004-210010-dryrun.json")
    if vault_copy.exists():
        assert vault_copy.read_bytes() == witness.read_bytes(), (
            "the committed copy has drifted from the vault witness clause 5 names")
    # No `else: skip` — the re-derive below is the node's job and must run in the
    # gate too, where no vault exists at this path. What is conditional is only the
    # comparison against the out-of-band copy, never the figures themselves.
    raw = witness.read_text(encoding="utf-8")
    # `wc -l` counts NEWLINES, and `json.dump` leaves the last `}` unterminated, so
    # the clause's figure is one below the line count a split gives: 1052 by `wc -l`,
    # 1053 by `splitlines()`. Counted the way the clause counts, because a witness
    # pinned to the wrong convention is a witness that fails on someone else's box.
    assert raw.count("\n") == 1052, raw.count("\n")
    assert not raw.endswith("\n") and len(raw.splitlines()) == 1053, "as emitted"
    rec = json.loads(raw)
    # `apply: false` is the record's own dry-run key (the `-dryrun` in the filename is
    # derived from it), so the witness pins that nothing was written on the night the
    # numbers come from — the pass being discussed reported, it did not act.
    assert rec["signals"] == 40 and rec["apply"] is False, rec["signals"]
    assert rec["drift_status"] == "slice" and rec["drift_candidates_total"] == 1887
    assert rec["corrections_status"] == "undated", rec["corrections_status"]
    assert rec["corrections_stale_since"] == "2026-05-08", rec["corrections_stale_since"]
    assert rec["corrections_newest_entry"] == "2026-05-08", "both channels' newest date"
    assert rec["corrections_window_days"] == 30
    src = rec["corrections_sources"]
    by_leaf = {Path(p).parent.name + "/" + Path(p).name: v for p, v in src.items()}
    assert set(by_leaf) == {"memory/corrections.md", "lloyd/USER.md"}, sorted(src)
    # The dated channel was fine and merely stale; the live channel could not be read
    # at all. Two different silences, and the printed pass showed only the first.
    head = by_leaf["memory/corrections.md"]
    assert (head["status"], head["entries"], head["outside_window"], head["undated"],
            head["in_window"], head["signals"]) == (
        "no_entries_in_window", 10, 10, 0, 0, 0), head
    live = by_leaf["lloyd/USER.md"]
    assert (live["status"], live["entries"], live["undated"], live["in_window"],
            live["outside_window"], live["signals"]) == (
        "undated", 2, 2, 0, 0, 0), live
    assert all("fallback_date" not in v for v in src.values()), (
        "the pre-fix record has no clock to report — that absence is the premise")


# ── 2. the loop: evidence + reason, dry-run by default ───────────────────────

def test_equal_confidence_contradiction_needs_a_time_order_reason(world):
    """Detector says "these two disagree", confidences tie → the tie is broken
    by created_at, and only when the loser is clearly older."""
    facts_root, st, _ = world
    _write_facts(facts_root, "TTS", "state", [
        {"fact": "TTS built-in voices are working and returning 200 OK (tts.builtin enabled).",
         "created_at": _days_ago(30), "confidence": 0.9},
        {"fact": "TTS built-in voices are broken and returning 500 errors (tts.builtin disabled).",
         "created_at": _days_ago(2), "confidence": 0.9},
    ])
    _reindex(st, facts_root)
    plan = fi.plan_entity("TTS")
    assert plan["contradictions"] >= 1, plan
    assert len(plan["actions"]) == 1
    action = plan["actions"][0]
    assert action["kind"] == "superseded"
    assert action["loser_fact"].startswith("TTS built-in voices are working")
    assert "created" in action["reason"]           # states *why* this side lost
    assert plan["before_active"] == 2


# ── #4490: which node pins which acceptance clause ──────────────────────────
# 1  test_the_confidence_branch_withholds_a_basis_less_pair_at_a_full_gap
# 2  test_a_withheld_confidence_pair_is_reported_with_its_trigger_and_basis, and
#    test_the_equal_confidence_report_is_unchanged_by_the_confidence_arm for the
#    clause's "the existing equal-confidence entries are unchanged" half
# 3  the node below, plus test_the_confidence_basis_is_a_shared_identifier_valued_differently
# 4  test_the_write_seam_refuses_a_confidence_record_with_no_basis, and
#    test_the_write_seam_writes_a_confidence_record_that_has_a_basis for the arm
#    that must still write
# 5  test_a_floor_lineage_or_attribution_decline_is_not_a_withheld_basis
# All six live in this file; the three withhold/seam nodes fail at the item's
# base commit and pass on the change.

def test_unequal_confidence_is_planned_as_the_confidence_class(world):
    """#4490 clause 3: the confidence class STILL fires where the basis exists —
    two facts in different source documents, 0.9 against 0.4, co-naming
    `lloyd.voices` and valuing it `enabled` against `disabled`, plan exactly one
    action with `kind: "confidence"`.

    A low-confidence claim contradicted by a high-confidence one is a
    separate evidence class: the loser is the weak one regardless of which was
    written first — PROVIDED the gap has a basis under it.

    Refactored for that clause. This fixture used to be "ASR wake word detection
    is working end to end." (0.95) against "ASR wake word detection is broken."
    (0.4): `_predicate_tokens` returns the empty set for BOTH texts, so #2078's
    basis question has nothing to answer and the pair is now a withheld keyword
    opposition — which is exactly what #4490 intends, so the class had to be
    pinned with a pair that has a basis rather than with one that does not. The
    survivor below is the known-good shape already used elsewhere in this file:
    two rows in different source documents co-naming `lloyd.voices` and valuing
    it `enabled` against `disabled`, the 0.9 against 0.4 pair #4490 names as the
    clause-3 witness. The detector classifies it (`opposing_terms:enabled/disabled`),
    so it arrives here through the same gate the bare pair used to.
    """
    facts_root, st, _ = world
    _write_facts(facts_root, "ASR", "state", [
        {"fact": "ASR wake word detection is working end to end (lloyd.voices enabled).",
         "created_at": _days_ago(2), "confidence": 0.9, "source_doc": "asr.md"},
        {"fact": "ASR wake word detection is broken (lloyd.voices disabled).",
         "created_at": _days_ago(4), "confidence": 0.4, "source_doc": "wake.md"},
    ])
    _reindex(st, facts_root)
    plan = fi.plan_entity("ASR")
    # EXACTLY one action, which is what the clause claims — not merely a
    # non-empty list. These two rows are the entity's only pair, so a second
    # entry could only be a duplicate of this one.
    assert len(plan["actions"]) == 1, plan["actions"]
    assert plan["keyword_only_flags"] == [], \
        "a pair that co-names a differently-valued predicate was withheld"
    action = plan["actions"][0]
    assert action["kind"] == "confidence"
    assert action["loser_fact"].startswith("ASR wake word detection is broken")
    assert action["reason"].startswith("opposing_terms:enabled/disabled;"), action["reason"]


def test_one_action_cannot_touch_a_fact_it_did_not_condemn(world):
    """The collateral-damage class this loop exists next to: fact ids are
    per-file counters, so `fact-001` names several facts in one entity.
    `fact_resolve(auto_resolve=true)` selects losers by id and invalidated 25
    facts to change 2 on the live `Assistant` entity. An improve action may
    expire only the fact it names."""
    facts_root, st, _ = world
    loser = "Lloyd built-in voices are working and returning 200 OK (lloyd.voices enabled)."
    _write_facts(facts_root, "Lloyd", "state", [
        {"fact": loser, "created_at": _days_ago(30)},
        {"fact": "Lloyd built-in voices are broken and returning 500 errors (lloyd.voices disabled).",
         "created_at": _days_ago(2)},
    ])
    _write_facts(facts_root, "Lloyd", "usage", [
        {"fact": "Lloyd is used for nightly reflection runs.", "created_at": _days_ago(20)}])
    _write_facts(facts_root, "Lloyd", "preference", [
        {"fact": "Lloyd is preferred over the older assistant.", "created_at": _days_ago(20)}])
    _reindex(st, facts_root)
    # Both files carry a fact with id `state-001`/`usage-001` etc. — the point is
    # the plan condemns exactly one claim and exactly one fact must go.
    assert _active(st, "Lloyd") == 4
    rec = fi.run_improvement(apply=True, entities=["Lloyd"])
    assert rec["actions_taken"] == 1, rec["per_entity"]
    assert _active(st, "Lloyd") == 3
    survivors = [f["fact"] for f in
                 fi._get_facts_sync("Lloyd").get("facts", [])]
    assert loser not in survivors
    assert any("nightly reflection" in f for f in survivors), survivors
    assert any("broken and returning 500" in f for f in survivors), survivors
    assert any("preferred over the older" in f for f in survivors), survivors


def test_same_day_equal_confidence_pair_is_left_alone(world):
    """No basis to pick a winner: same confidence, written an hour apart. This
    is the false-positive class that made `auto_resolve` default to false."""
    facts_root, st, _ = world
    _write_facts(facts_root, "QMD", "state", [
        {"fact": "QMD index is current and queryable.", "created_at": _days_ago(1, 2)},
        {"fact": "QMD index is stale and not queryable.", "created_at": _days_ago(1, 1)},
    ])
    _reindex(st, facts_root)
    plan = fi.plan_entity("QMD")
    assert plan["contradictions"] >= 1
    assert plan["actions"] == []


def test_a_near_duplicate_pair_is_reported_not_deleted(world):
    """The detector's second trigger is token overlap alone — two facts that
    say nearly the same thing. Acting on those is where an `improve` loop eats
    useful facts (measured: 0.35 -> 0.30), so the pair is reported and left
    alone even when the confidences differ."""
    facts_root, st, _ = world
    _write_facts(facts_root, "Transcripts", "usage", [
        {"fact": "Transcripts were extracted from the video with the VTT parser.",
         "created_at": _days_ago(20), "confidence": 0.9},
        {"fact": "Transcripts were extracted from the video with the parser.",
         "created_at": _days_ago(19), "confidence": 0.6},
    ])
    _reindex(st, facts_root)
    plan = fi.plan_entity("Transcripts")
    assert plan["contradictions"] >= 1, plan
    assert plan["near_duplicates"] >= 1
    assert plan["actions"] == []
    rec = fi.run_improvement(apply=True, entities=["Transcripts"])
    assert rec["actions_taken"] == 0
    assert _active(st) == 2


def test_godnode_entity_is_refused_not_rescanned(world):
    """The detector refuses above FACT_GODNODE_THRESHOLD; the loop inherits the
    refusal instead of paying O(n²) for noise."""
    facts_root, st, _ = world
    from agent_mcp.retrieval import FACT_GODNODE_THRESHOLD
    facts = [{"fact": f"QMD detail number {i} differs from {i + 1}.",
              "created_at": _days_ago(20)} for i in range(FACT_GODNODE_THRESHOLD + 1)]
    _write_facts(facts_root, "QMD", "state", facts)
    _reindex(st, facts_root)
    plan = fi.plan_entity("QMD")
    assert plan.get("refused") is True
    assert plan["actions"] == []
    # The per-category retry (#1251) must not rescue THIS shape: every one of the
    # entity's facts sits in one category that is itself above the bound, so the
    # retry has nothing to scan and the entity-level refusal stands. `scan_scope`
    # says which scan answered — the entity-level one — and no category is
    # reported as scanned, so a wholly-refused entity cannot be read as a
    # partially-scanned one.
    assert plan["scan_scope"] == "entity", plan
    assert plan["categories_scanned"] == [], plan


def test_entity_over_bound_with_small_categories_is_scanned_by_category(world):
    """#1251 clause 1: an entity the entity-level scan refuses is not discarded
    when each of its category files sits under the bound.

    The live shape this replaces: `Assistant` is 55 facts across 5 files, largest
    26, and `plan_entity` returned it with zero actions because the refusal says
    "Pass a narrower `category`" and no caller ever had. Here 55 facts sit in 3
    files, and the pair to act on is inside one of them."""
    facts_root, st, _ = world
    _write_facts(facts_root, "MULTI", "state", _filler("MULTI", 26))
    _write_facts(facts_root, "MULTI", "event", _filler("MULTI", 23))
    _write_facts(facts_root, "MULTI", "preference", [
        {"fact": "MULTI cache eviction is enabled (multi.cache.evict enabled).", "created_at": _days_ago(20)},
        {"fact": "MULTI cache eviction is disabled (multi.cache.evict disabled).", "created_at": _days_ago(2)},
        *_filler("MULTI", 4),
    ])
    _reindex(st, facts_root)
    plan = fi.plan_entity("MULTI")
    assert plan["refused"] is False, plan
    assert plan["scan_scope"] == "by_category", plan
    # `checked` covers exactly the facts in the scanned categories — all 55 here,
    # since no category of this entity is over the bound.
    assert plan["checked"] == 55, plan
    assert plan["categories_scanned"] == ["event", "preference", "state"], plan
    assert plan["categories_skipped"] == [], plan
    # And the recovered scan finds what the discarded one would have: the older
    # side of a pair the detector classified as opposing terms.
    assert plan["contradictions"] >= 1, plan
    assert len(plan["actions"]) == 1, plan
    act = plan["actions"][0]
    assert act["category"] == "preference", act
    assert act["kind"] == "superseded", act
    assert act["loser_fact"] == "MULTI cache eviction is enabled (multi.cache.evict enabled).", act


def test_category_over_bound_is_skipped_and_named_in_the_plan(world):
    """#1251 clause 2: the retry still honours the bound per category, and the
    plan names what it did not scan.

    Without the name, a partial scan is indistinguishable from a full one: the
    pair count and `checked` are simply smaller, and the next reader has no way to
    tell "nothing opposed in the other 51 facts" from "those 51 were never read".
    """
    facts_root, st, _ = world
    from agent_mcp.retrieval import FACT_GODNODE_THRESHOLD
    _write_facts(facts_root, "MIXED", "state",
                 _filler("MIXED", FACT_GODNODE_THRESHOLD + 1))       # 51: unscanable
    _write_facts(facts_root, "MIXED", "event", [
        {"fact": "MIXED tailnet relay is working (mix.tailnet.relay true).", "created_at": _days_ago(18)},
        {"fact": "MIXED tailnet relay is broken (mix.tailnet.relay false).", "created_at": _days_ago(3)},
        *_filler("MIXED", 8),
    ])
    _write_facts(facts_root, "MIXED", "preference", _filler("MIXED", 5))
    _reindex(st, facts_root)
    plan = fi.plan_entity("MIXED")
    assert plan["refused"] is False, plan                 # partial coverage, not a refusal
    assert plan["scan_scope"] == "by_category", plan
    assert plan["categories_skipped"] == ["state"], plan
    assert plan["categories_scanned"] == ["event", "preference"], plan
    assert plan["checked"] == 15, plan                    # 10 + 5; the 51 never read
    assert len(plan["actions"]) == 1, plan
    assert plan["actions"][0]["loser_fact"] == "MIXED tailnet relay is working (mix.tailnet.relay true).", plan

    # Distinguishability, asserted on the record FILE and with all three shapes in
    # one run side by side — that is what clause 2 actually claims, and it is the
    # artifact the nightly refusal count is read from (`per_entity[]` in
    # `_pipeline/improvement/*-dryrun.json`). Asserted on disk rather than on the
    # returned dict because a scope that survived only in memory would be exactly
    # as invisible there as the discarded refusal this change replaced.
    #
    # GODNODE: every fact in one 51-fact category — nothing scanable, so the
    # whole-entity refusal stands. ALLSMALL: over the bound in total, no category
    # over it, so the retry covers everything. MIXED: covered above.
    _write_facts(facts_root, "GODNODE", "state",
                 _filler("GODNODE", FACT_GODNODE_THRESHOLD + 1))
    _write_facts(facts_root, "ALLSMALL", "state", _filler("ALLSMALL", 26))
    _write_facts(facts_root, "ALLSMALL", "event", _filler("ALLSMALL", 23))
    _write_facts(facts_root, "ALLSMALL", "preference", _filler("ALLSMALL", 4))
    _reindex(st, facts_root)
    rec = fi.run_improvement(entities=["MIXED", "GODNODE", "ALLSMALL"])
    entries = {e["entity"]: e for e in _persisted_record(rec)["per_entity"]}
    # (refused, scan_scope, categories_skipped) — the triple the record exposes.
    triples = {name: (e["refused"], e["scan_scope"], tuple(e["categories_skipped"]))
               for name, e in entries.items()}
    assert triples["GODNODE"] == (True, "entity", ()), triples
    assert triples["MIXED"] == (False, "by_category", ("state",)), triples
    assert triples["ALLSMALL"] == (False, "by_category", ()), triples
    # Three distinct rows: a partial scan reads as neither a full scan nor a
    # refusal, and no two of the three collapse onto the same triple.
    assert len(set(triples.values())) == 3, triples


def test_entity_under_bound_is_still_scanned_whole_across_categories(world):
    """#1251 clause 4: the partition is a refusal-path fallback, not the scan.

    An entity at or under the bound keeps its cross-category pairs, which a
    category-partitioned scan structurally cannot find. Pair split across two
    categories: if the retry ran here the plan would come back empty, so the
    action below is the assertion that the entity-level scan answered."""
    facts_root, st, _ = world
    _write_facts(facts_root, "SPLIT", "state", [
        {"fact": "SPLIT ingestion watcher is enabled (split.ingest.watch enabled).", "created_at": _days_ago(21)},
        *_filler("SPLIT", 19),
    ])
    _write_facts(facts_root, "SPLIT", "event", [
        {"fact": "SPLIT ingestion watcher is disabled (split.ingest.watch disabled).", "created_at": _days_ago(4)},
        *_filler("SPLIT", 19),
    ])
    _reindex(st, facts_root)
    plan = fi.plan_entity("SPLIT")
    assert plan["refused"] is False, plan
    assert plan["scan_scope"] == "entity", plan
    assert plan["checked"] == 40, plan                    # both categories, one scan
    assert len(plan["actions"]) == 1, plan                # the cross-category pair
    assert plan["actions"][0]["loser_fact"] == "SPLIT ingestion watcher is enabled (split.ingest.watch enabled).", plan


def test_run_is_dry_run_by_default_and_acts_on_request(world):
    facts_root, st, _ = world
    _write_facts(facts_root, "TTS", "state", [
        {"fact": "TTS built-in voices are working and returning 200 OK (tts.builtin enabled).",
         "created_at": _days_ago(30)},
        {"fact": "TTS built-in voices are broken and returning 500 errors (tts.builtin disabled).",
         "created_at": _days_ago(2)},
    ])
    _reindex(st, facts_root)
    _reindex(st, facts_root)

    dry = fi.run_improvement(sources=("drift",), days=3)
    assert dry["apply"] is False
    assert dry["actions_planned"] == 1 and dry["actions_taken"] == 0
    assert _active(st) == 2, "dry run must not touch a single fact"
    text = (facts_root / "TTS" / "TTS-state.md").read_text(encoding="utf-8")
    assert "expired_at: null" in text
    # A plan-mode pass that reports only a count is not a plan: the list of
    # what it would do, with the reason, is the whole point of running it.
    listed = dry["per_entity"][0]["actions"]
    assert len(listed) == 1 and listed[0]["planned"] is True and listed[0]["applied"] is False
    assert listed[0]["loser_fact"].startswith("TTS built-in voices are working")
    assert "created" in listed[0]["reason"]

    wet = fi.run_improvement(apply=True, sources=("drift",), days=3)
    assert wet["apply"] is True
    assert wet["actions_taken"] == 1
    assert wet["before_active"] == 2 and wet["after_active"] == 1


def test_run_record_carries_before_after_counts_and_is_persisted(world):
    facts_root, st, tmp_vault = world
    _write_facts(facts_root, "TTS", "state", [
        {"fact": "TTS built-in voices are working and returning 200 OK (tts.builtin enabled).",
         "created_at": _days_ago(30)},
        {"fact": "TTS built-in voices are broken and returning 500 errors (tts.builtin disabled).",
         "created_at": _days_ago(2)},
    ])
    _reindex(st, facts_root)
    rec = fi.run_improvement(apply=True, sources=("drift",), days=3)
    for key in ("before_active", "after_active", "delta_active", "signals",
                "actions_planned", "actions_taken", "per_entity", "fact_entity_recall"):
        assert key in rec, key
    assert rec["delta_active"] == rec["after_active"] - rec["before_active"] == -1
    written = list((fi.RECORD_DIR).glob("*.json"))
    assert written, "the run must be recorded, not just returned"
    on_disk = json.loads(written[0].read_text(encoding="utf-8"))
    assert on_disk["before_active"] == 2 and on_disk["after_active"] == 1


# ── 2b. #700: a run record names the tree, the store and the commit ──────────
#
# Five `--apply` records from 2026-09-09 report 32 fact expirations that never
# reached the live knowledge graph: all 32 condemned facts are still active and
# `facts_idx` holds no row stamped 09-09. Nothing in those records said which
# fact tree or which sqlite file the run had acted on, and because `RECORD_DIR`
# is code-relative while `LLOYD_FACTS_ROOT`/`LLOYD_KG_DB` are env-overridable, a
# run aimed at a copy lands in the same directory as a real one. A deletion
# loop's audit trail must not be able to read as a deletion that did not
# happen, so every record now describes itself. The four keys below are asserted
# on the FILE, because the file is the artifact a reader actually opens.

def _persisted_record(rec: dict) -> dict:
    """The JSON this run wrote under RECORD_DIR, not the returned dict."""
    path = Path(rec["record_path"])
    assert path.parent == Path(fi.RECORD_DIR), "the record must live under RECORD_DIR"
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("apply", [False, True])
def test_record_names_the_fact_tree_store_and_commit_it_acted_on(world, apply):
    """The record is the only evidence of a deletion, so it has to name what it
    deleted from — dry-run and apply alike."""
    facts_root, st, _ = world
    _write_facts(facts_root, "TTS", "state", [
        {"fact": "TTS built-in voices are working and returning 200 OK (tts.builtin enabled).",
         "created_at": _days_ago(30)},
        {"fact": "TTS built-in voices are broken and returning 500 errors (tts.builtin disabled).",
         "created_at": _days_ago(2)},
    ])
    _reindex(st, facts_root)
    rec = fi.run_improvement(apply=apply, sources=("drift",), days=3)
    on_disk = _persisted_record(rec)
    assert on_disk["apply"] is apply
    # The tmp tree and the tmp store, never the live locations.
    assert on_disk["facts_root"] == str(facts_root)
    assert on_disk["kg_db"] == str(st.path)
    assert on_disk["facts_root"] != str(app_paths.VAULT_FACTS_ROOT_DEFAULT)
    assert on_disk["kg_db"] != str(app_paths.VAULT_KG_DB_DEFAULT)
    assert re.fullmatch(r"[0-9a-f]{40}", on_disk["git_head"]), on_disk["git_head"]
    assert on_disk["isolated"] is True, "a redirected run must say so"


def test_record_stamps_git_head_unknown_when_git_cannot_answer(world, monkeypatch):
    """`app.gitinfo.head_commit` returns None rather than raising; the key may
    never be absent, or a reader cannot tell 'no commit' from 'no such field'."""
    monkeypatch.setattr(fi, "_head_commit", lambda root: None)
    rec = fi.run_improvement(sources=("drift",), days=3)
    assert _persisted_record(rec)["git_head"] == "unknown"


def test_a_run_on_the_production_locations_is_not_marked_isolated(world, monkeypatch,
                                                                  tmp_path):
    """The stamp has to be able to say False, or every future record reads as a
    verification pass and the flag says nothing. Stands the production pair in
    for a tmp pair: what binds here is that the resolved tree and store equal
    the defaults the record compares against."""
    prod_facts = tmp_path / "prod-facts"
    prod_facts.mkdir()
    prod_db = tmp_path / "prod-kg.sqlite"
    monkeypatch.setattr(fi._paths, "VAULT_FACTS_ROOT_DEFAULT", prod_facts)
    monkeypatch.setattr(fi._paths, "VAULT_KG_DB_DEFAULT", prod_db)
    monkeypatch.setattr(fi, "FACTS_ROOT", prod_facts)
    kg_store.configure(prod_db)
    rec = fi.run_improvement(sources=("drift",), days=3)
    on_disk = _persisted_record(rec)
    assert on_disk["facts_root"] == str(prod_facts)
    assert on_disk["kg_db"] == str(prod_db)
    assert on_disk["isolated"] is False


def test_an_environment_redirect_still_reads_as_isolated(world, monkeypatch):
    """`LLOYD_FACTS_ROOT`/`LLOYD_KG_DB` move `app.paths.VAULT_FACTS_ROOT` and
    `VAULT_KG_DB` along with them, so comparing a run against THOSE constants is
    exactly how a copy certifies itself as production. The record compares
    against the built-in defaults, which the env cannot move."""
    facts_root, st, _ = world
    monkeypatch.setattr(fi._paths, "VAULT_FACTS_ROOT", facts_root)
    monkeypatch.setattr(fi._paths, "VAULT_KG_DB", st.path)
    rec = fi.run_improvement(sources=("drift",), days=3)
    assert _persisted_record(rec)["isolated"] is True


def test_the_default_paths_cannot_be_moved_by_the_environment(tmp_path):
    """The comparison target has to be env-immune or the flag is self-declared.
    Reloaded under an override: the overridable paths move, the defaults do
    not."""
    import importlib
    import os

    from app import paths as paths_mod
    expected = paths_mod.DATA_ROOT / "_pipeline" / "vault-derived"
    saved = {k: os.environ.get(k) for k in ("LLOYD_FACTS_ROOT", "LLOYD_KG_DB")}
    try:
        os.environ["LLOYD_FACTS_ROOT"] = str(tmp_path / "copy-facts")
        os.environ["LLOYD_KG_DB"] = str(tmp_path / "copy-kg.sqlite")
        moved = importlib.reload(paths_mod)
        assert moved.VAULT_FACTS_ROOT == tmp_path / "copy-facts"
        assert moved.VAULT_KG_DB == tmp_path / "copy-kg.sqlite"
        assert moved.VAULT_FACTS_ROOT_DEFAULT == expected / "facts"
        assert moved.VAULT_KG_DB_DEFAULT == expected / "kg.sqlite"
        assert moved.VAULT_FACTS_ROOT != moved.VAULT_FACTS_ROOT_DEFAULT
        assert moved.VAULT_KG_DB != moved.VAULT_KG_DB_DEFAULT
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        importlib.reload(paths_mod)


def test_run_reports_the_metric_it_claims_to_move(world, monkeypatch):
    """The acceptance bar for #376: a change that cannot move
    `fact_entity_recall` is not this feature — so the run carries the number."""
    facts_root, st, _ = world
    seen = {}
    detail = {"score": 0.5, "queries": 2, "queries_answered": 1, "errors": 0,
              # #3009 clause 3: whatever the scorer's own shape carries, the saved
              # record has to carry too — the config is a key of the detail, so it
              # reaches the file with the score it describes and a reader of the
              # JSON can ask which arm produced 0.5.
              "run_config": {"seed_top_k": 10, "semantic_seeding": {"enabled": True, "k": 3},
                             "expand_graph": True,
                             "expand_graph_matches_production": False,
                             "matches_production_defaults": True},
              "per_query": [{"id": "q1", "fact_entity_recall": 0.5,
                             "fact_entities_matched": ["A"], "expected_entities": ["A", "B"],
                             "error": None},
                            {"id": "q2", "fact_entity_recall": None,
                             "fact_entities_matched": [], "expected_entities": [],
                             "error": None}]}

    def _fake_report(limit, status_out=None):
        # `status_out` is the #3008 seam: the real arm writes its refusal
        # reason into the caller's dict. This fake measures, so it writes
        # nothing — but it has to accept the argument the operation passes.
        seen["limit"] = limit
        return detail

    monkeypatch.setattr(fi, "_fact_entity_recall_detail", _fake_report)
    rec = fi.run_improvement(sources=("drift",), days=3, report_eval=True, eval_limit=7)
    assert rec["fact_entity_recall"] == 0.5
    assert seen["limit"] == 7
    # #702 clause 5: the evidence rides beside the score — how many queries
    # answered and the raw per-query hits — and it reaches the file.
    saved = _persisted_record(rec)
    assert saved["fact_entity_recall"] == 0.5
    assert saved["fact_entity_recall_detail"]["queries_answered"] == 1
    assert saved["fact_entity_recall_detail"]["queries"] == 2
    assert [q["fact_entity_recall"] for q in saved["fact_entity_recall_detail"]["per_query"]] == [0.5, None]
    # #3009 clause 3: the config travels with the detail it describes — the record
    # stores the detail whole, so a key the scorer adds cannot be dropped on the way
    # to the file, which is where the 0.375 in `architecture/memory.md` §4 is read
    # from and where "which arm?" has to be answerable without re-running anything.
    assert saved["fact_entity_recall_detail"]["run_config"]["seed_top_k"] == 10
    assert (saved["fact_entity_recall_detail"]["run_config"]
            ["expand_graph_matches_production"]) is False
    # #3008 clause 3: a pass that measured says so, and the score and detail
    # — `run_config` included — keep exactly the shape above; the status is a
    # third key beside them, never a re-spelling of them.
    assert saved["fact_entity_recall_status"] == "measured"
    assert saved["fact_entity_recall_status_reason"] is None
    skipped = fi.run_improvement(sources=("drift",), days=3)
    assert skipped.get("fact_entity_recall") is None, "off by default"
    assert skipped.get("fact_entity_recall_detail") is None, "null is the only 'did not run'"
    # The scheduled route (`report_eval` defaults False, and the autonomy task never
    # passes `--report-eval`) keeps those two keys exactly as they were: no score, no
    # detail, and so no config to name — a stubbed-in empty config would be the
    # "measured nothing" reading #702 refuses, and #3009's scope bound says a
    # scheduled record must not start carrying `run_config`. What it does gain is the
    # state below (#3008): the null pair now travels with the reason it is null.
    assert "run_config" not in str(skipped.get("fact_entity_recall_detail")), skipped


def test_the_recorded_run_config_survives_from_the_scorer_into_the_saved_record(world, monkeypatch):
    """#3009 clause 3 across the whole boundary: real scorer path, real record.

    Only the corpus-touching calls are spied, so what lands in the JSON is the dict
    `_fact_entity_recall_detail` built — including the `build_run_config` output —
    and the assertion is that the saved file's `fact_entity_recall_detail.run_config`
    equals the config the scorer named, not merely that a key exists.
    """
    facts_root, st, _ = world
    _write_facts(facts_root, "QMD", "state",
                 [{"fact": "QMD indexes the vault.", "created_at": _days_ago(4)}])
    _reindex(st, facts_root)
    recorded: dict = {}
    monkeypatch.setattr(fi, "_load_run_eval", _spy_run_eval_loading(recorded))
    rec = fi.run_improvement(entities=["QMD"], report_eval=True, eval_limit=2)
    assert rec["fact_entity_recall"] == 0.5, rec["fact_entity_recall"]
    saved = _persisted_record(rec)
    cfg = saved["fact_entity_recall_detail"]["run_config"]
    for key in REQUIRED_RUN_CONFIG_KEYS:
        assert key in cfg, (key, sorted(cfg))
    assert cfg["seed_top_k"] == recorded["knobs"]["seed_top_k"], (cfg, recorded["knobs"])


def test_a_pass_that_never_asked_for_the_eval_names_that_state_in_its_record(world):
    """#3008 clause 1: `report_eval=False` is a state the artefact states.

    Until #3008 a record from a pass that never asked was byte-identical, on
    every eval key, to one from a pass whose eval ran and could not measure —
    the reason lived only in a `logger.warning` that is gone when the JSON is
    read. The null pair itself keeps its spelling (the test above pins it);
    what changes is that a third key names which state the null is in, on the
    file the nightly audit trail is made of, not just in the returned dict.
    """
    facts_root, st, _ = world
    rec = fi.run_improvement(sources=("drift",), days=3)
    saved = _persisted_record(rec)
    assert "fact_entity_recall_status" in saved, (
        "the state has to be in the artefact itself, not only in the return value")
    assert saved["fact_entity_recall_status"] == "not_requested"
    assert saved["fact_entity_recall_status_reason"] is None, (
        "a pass that was never asked has no refusal to explain — the same rule "
        "`writes_refused_reason` (#1654) follows for a dry run")
    assert saved["fact_entity_recall"] is None
    assert saved["fact_entity_recall_detail"] is None


def test_the_docstring_stops_promising_a_score_the_fleet_never_takes():
    """#3008 clause 4: `run_improvement`'s own doc claimed the score "has to
    come out of the operation, not out of a human remembering to run the eval
    afterwards", while the only shipped invocation (task #84 via
    `skills/fact-improvement/SKILL.md`) never passes `--report-eval`. A
    docstring asserting something production contradicts is how #3004's
    headline got believed; the sentence is pinned out here the way
    `tests/test_action_review.py:230` pins doc text.
    """
    doc = fi.run_improvement.__doc__
    assert doc, "run_improvement must keep a docstring to pin"
    assert "human remembering to run" not in doc, (
        "the over-promising sentence is back: the fleet never takes this score")
    assert "--report-eval" in doc, "the doc must still name the flag it describes"
    assert "operator" in doc, "the flag is an apply-time operator act, and the doc says so"
    assert "#82" in doc, (
        "the standing daily measurement is autonomy task #82's arm, and the "
        "doc has to point a reader at it rather than at this flag")


def test_recall_detail_keeps_the_per_query_evidence_run_eval_returned():
    """#702 clause 5, on `run_eval`'s own row shape: the count of queries that
    answered excludes a query with no expected entities (its per-query value is
    None, which is not-run rather than zero), and every row's hits survive."""
    records = [
        {"id": "q1", "scoring": {"fact_entity_recall": 1.0, "fact_entities_matched": ["vllm"]},
         "expected": {"entities": ["vllm"]}, "error": None},
        {"id": "q2", "scoring": {"fact_entity_recall": 0.0, "fact_entities_matched": []},
         "expected": {"entities": ["qmd", "djev"]}, "error": None},
        {"id": "q3", "scoring": {"fact_entity_recall": None, "fact_entities_matched": []},
         "expected": {"entities": []}, "error": None},
    ]
    summary = {"overall": {"fact_entity_recall_avg": 0.5, "errors": 0}}
    detail = fi._recall_detail(records, summary)
    assert detail["score"] == 0.5 and detail["queries"] == 3
    assert detail["queries_answered"] == 2, detail
    assert [q["fact_entity_recall"] for q in detail["per_query"]] == [1.0, 0.0, None]
    assert detail["per_query"][0]["fact_entities_matched"] == ["vllm"]
    assert detail["per_query"][1]["expected_entities"] == ["qmd", "djev"]


# ── #3009: the score names the arm that produced it ─────────────────────────
#
# `eval/run_eval.py::build_run_config` has stamped 15 configuration keys into every
# nightly artifact since #843 (seed count), #1000 (the expand_graph parity field)
# and #1486 (semantic seeding), for one reason: a score whose knobs are unknown
# cannot be compared with tomorrow's. The improvement pass calls the SAME scorer and
# records only `score`, `queries`, `queries_answered`, `errors`, `per_query`. So
# `RECALL_SEED_TOP_K` 5→10 (2026-09-11) and semantic seeding (`dbfde750`, 2026-09-25)
# both redefined what `fact_entity_recall` means while the record shape did not
# change, and `git_head` cannot separate arms inside a commit span.
#
# These nodes pin the record to the nightly artifact's own source: the config comes
# from `build_run_config` over the parser `run_eval` defaults itself from, so the
# stamp and the call are one read of one namespace, and a knob moved under the
# loaded module changes what the next record says.

#: The five keys #3009's acceptance names. `build_run_config` emits fifteen; these
#: are the ones a reader of the improvement record needs to know whether two
#: scores are the same measurement — the two seed inputs and the parity verdicts.
REQUIRED_RUN_CONFIG_KEYS = ("seed_top_k", "semantic_seeding", "expand_graph",
                            "expand_graph_matches_production",
                            "matches_production_defaults")


def _spy_run_eval_loading(recorded):
    """Load the REAL `eval/run_eval.py`, with its retrieval and its aggregator
    replaced by recorders, through the seam `_fact_entity_recall_detail` loads by.

    Only the two calls that touch a corpus are replaced. `build_parser`,
    `build_run_config`, `_semantic_seeding_record` and `_dup.calibration_agreement`
    stay the real ones, because the thing under test is which namespace the recorded
    configuration is derived from — and a fake of THAT would be an assertion about
    this file's own invention, the tautology `build_parser`'s docstring names for the
    hand-mirrored version of these same defaults.
    """
    real_load = fi._load_run_eval

    def _spy():
        module = real_load()

        def _recording_run_eval(queries, limit=20, **knobs):
            recorded["limit"] = limit
            recorded["knobs"] = knobs
            return [{"id": q.get("id"), "category": "?",
                     "scoring": {"fact_entity_recall": 0.5,
                                 "fact_entities_matched": ["vllm"]},
                     "expected": {"entities": ["vllm"]}, "error": None}
                    for q in queries]

        module.run_eval = _recording_run_eval
        module.summarize = lambda recs: {"overall": {
            "fact_entity_recall_avg": 0.5, "errors": 0}}
        return module

    return _spy


def test_the_scored_recall_record_names_the_arm_that_scored_it(monkeypatch):
    """#3009 clause 1: `run_config` rides beside the score, and carries the
    configuration keys the nightly artifact already carries."""
    recorded: dict = {}
    monkeypatch.setattr(fi, "_load_run_eval", _spy_run_eval_loading(recorded))
    detail = fi._fact_entity_recall_detail(limit=2)
    assert detail is not None, detail
    cfg = detail["run_config"]
    for key in REQUIRED_RUN_CONFIG_KEYS:
        assert key in cfg, (key, sorted(cfg))
    # The three verdicts this consumer is actually read for, at the defaults of the
    # module that was loaded: the eval scores the graph leg expanded, production
    # does not (#1000), so the arm is named by its own field while the parity flag
    # stays green. Values here are read, not asserted from a literal the page and
    # this file would then both re-state.
    assert cfg["expand_graph"] is True, cfg
    assert cfg["expand_graph_matches_production"] is False, cfg
    assert cfg["matches_production_defaults"] is True, cfg
    assert isinstance(cfg["semantic_seeding"], dict), cfg


def test_the_recorded_seed_top_k_is_the_knob_the_run_measured_against(monkeypatch):
    """#3009 clause 2: the field cannot be a restated literal, because moving the
    knob the loaded module measures against moves both the call and the record.

    `vault.RECALL_SEED_TOP_K` is patched to 7 BEFORE the eval script is loaded, and
    `run_eval.py` imports that name at module scope, so the freshly loaded module's
    parser default and its parity term both read 7. An implementation restating 10 —
    or reading `agent_mcp.vault` itself instead of the parser the run goes through —
    records 10 here and fails on the line below, which is also the #843 failure
    reproduced: a night seeded at 5 beside a production seeded at 10 that both read
    `matches_production_defaults: true`.
    """
    from agent_mcp import vault
    recorded: dict = {}
    monkeypatch.setattr(vault, "RECALL_SEED_TOP_K", 7)
    monkeypatch.setattr(fi, "_load_run_eval", _spy_run_eval_loading(recorded))
    detail = fi._fact_entity_recall_detail(limit=2)
    assert detail["run_config"]["seed_top_k"] == 7, detail["run_config"]
    # One namespace, not two readers: the count the stamp names is the count the
    # scorer was actually handed, so the record describes the run it is attached to
    # rather than the machine it happens to be running on.
    assert recorded["knobs"]["seed_top_k"] == 7, recorded["knobs"]
    assert detail["run_config"]["seed_top_k"] == recorded["knobs"]["seed_top_k"]


def test_the_recall_config_is_build_run_config_output_not_a_parallel_spelling(monkeypatch):
    """#3009 clause 1's second half: the record's config IS what
    `eval/run_eval.py::build_run_config` stamps, key set and values included.

    Compared against a builder read off the same freshly loaded module at the same
    defaults: a hand-built dict in `fact_improvement.py` — a subset that grows
    stale, or a superset that invents keys — fails here on the key set even while
    every value it did copy is correct, which is the drift #843 and #1547 fixed for
    the nightly artifact and never for this consumer.
    """
    recorded: dict = {}
    real_load = fi._load_run_eval
    monkeypatch.setattr(fi, "_load_run_eval", _spy_run_eval_loading(recorded))
    detail = fi._fact_entity_recall_detail(limit=2)
    reference = real_load()
    assert detail["run_config"] == reference.build_run_config(
        reference.build_parser().parse_args([])), (
        "the improvement record's run_config drifted from the artifact builder")
    assert "seed_top_k" in detail["run_config"] and "semantic_seeding" in detail["run_config"]


def test_a_refused_entity_is_not_recorded_as_scanned_and_clean(world):
    """#702 clause 2: the record entry for a refused god-node carries the
    detector's reason and the facts it holds, and null pair counts — a scanned
    entity with nothing found carries 0 and no reason. The two shapes must not
    collapse, on the file the nightly refusal count is read from."""
    facts_root, st, _ = world
    from agent_mcp.retrieval import FACT_GODNODE_THRESHOLD
    _write_facts(facts_root, "GODNODE", "state",
                 _filler("GODNODE", FACT_GODNODE_THRESHOLD + 1))
    _write_facts(facts_root, "CLEAN", "state", _filler("CLEAN", 3))
    _reindex(st, facts_root)
    rec = fi.run_improvement(entities=["GODNODE", "CLEAN"])
    entries = {e["entity"]: e for e in _persisted_record(rec)["per_entity"]}
    god, clean = entries["GODNODE"], entries["CLEAN"]
    assert god["refused"] is True and god["contradictions"] is None and god["near_duplicates"] is None
    assert god["checked"] == FACT_GODNODE_THRESHOLD + 1 == god["before_active"], god
    assert god["skipped_reason"] and "category" in god["skipped_reason"], god
    assert clean["refused"] is False and clean["contradictions"] == 0
    assert clean["checked"] == 3 and clean["skipped_reason"] is None, clean


def test_cli_summary_counts_and_names_the_refusals(world, capsys, monkeypatch):
    """#702 clause 3: the stdout line is what the nightly run quotes, and
    `entities scanned=2` over a refused god-node was a coverage claim about
    facts nobody compared. The refusal comes off the count and is named."""
    facts_root, st, _ = world
    from agent_mcp.retrieval import FACT_GODNODE_THRESHOLD
    _write_facts(facts_root, "GODNODE", "state",
                 _filler("GODNODE", FACT_GODNODE_THRESHOLD + 1))
    _write_facts(facts_root, "CLEAN", "state", _filler("CLEAN", 3))
    _reindex(st, facts_root)
    spec = importlib.util.spec_from_file_location("fact_improvement_cli_refused", _SCRIPT_PATH)
    cli = importlib.util.module_from_spec(spec)
    sys.modules["fact_improvement_cli_refused"] = cli
    spec.loader.exec_module(cli)

    monkeypatch.setattr(sys, "argv", ["fact-improvement.py", "--entity", "GODNODE", "--entity", "CLEAN"])
    assert cli.main() == 0
    out = capsys.readouterr().out
    # Asserted in two parts on one line, not as one contiguous substring. #3007
    # clause 4 puts the fact fraction between the entity count and the refusal list
    # — "… entities scanned=1 facts scanned=3 of 54 = 5.6% refused=1 (GODNODE) …" —
    # so the contiguity this assertion used to require is no longer the line's
    # shape. What the node exists to pin is unchanged and still asserted in full:
    # the refusal comes OFF the entity count, is named, and both land on the same
    # stdout line a nightly report quotes. Asserting the same-line join is strictly
    # more than the substring did, since it also fails if either half moves to
    # another line.
    line = next((ln for ln in out.splitlines() if "entities scanned=" in ln), "")
    assert "entities scanned=1" in line, out
    assert "refused=1 (GODNODE)" in line, out
    assert "entities scanned=2" not in out, out


# ── #3007: a partial scan publishes its fact denominator ────────────────────
#
# Since #1251 an entity too large for one pairwise scan is scanned in
# category-sized pieces, and a category over `FACT_GODNODE_THRESHOLD` is skipped
# and named. The names were published; the sizes were computed to decide the skip
# and then thrown away (`_rescan_by_category` sizes `groups[category]`, keeps only
# the name). So the live 2026-10-18 record printed `Voice` 17 and `SKILL.md` 96
# beside entities scanned whole, and the aggregate `checked` over its 9 partial
# rows was 442 of 1,638 facts — 27.0% — with nothing on the row saying so.
#
# These nodes pin the denominator that comes off the SAME per-category read that
# names the skipped categories: `facts_excluded` and `facts_total` on the plan, on
# the run record's row beside `checked` and `pairs_before`, and as a fact fraction
# on the CLI line beside the entity fraction. No new "facts scanned" number is
# added: `checked` is already the facts the detector read, so a second field would
# be a second source for one figure.

def _write_facts_named_rows(root, entity, file_category, row_category, n):
    """A facts file whose NAME says one category and whose ROWS say another.

    `_facts_by_category` groups on the row's own `category` key, the same way the
    display path does, so the partition the retry walks is a property of the read
    and not of the directory listing. Writing name and rows apart is the only way
    a test can tell those two sources apart: an implementation that enumerated
    `FACTS_ROOT/<entity>/*.md` would name and size `file_category`, while every
    assertion in the node below follows `row_category`.
    """
    d = root / entity
    d.mkdir(parents=True, exist_ok=True)
    rows = [{"fact": f["fact"], "confidence": 0.9, "category": row_category,
             "id": f"{row_category[:4]}-{i:03d}", "invalid_at": None,
             "expired_at": None, "provenance": "STATED",
             "created_at": f["created_at"], "valid_at": f["created_at"],
             "source_doc": None}
            for i, f in enumerate(_filler(entity, n), start=1)]
    fm = {"type": "facts", "entity": entity, "category": file_category, "facts": rows}
    (d / f"{entity}-{file_category}.md").write_text(
        f"---\n{yaml.dump(fm, sort_keys=False)}---\n\n# {entity}\n", encoding="utf-8")


def _file_row_count(path):
    """How many fact rows one facts file carries, read back off its bytes."""
    return len(yaml.safe_load(path.read_text(encoding="utf-8").split("---")[1])["facts"])


def test_an_entity_scanned_whole_publishes_no_excluded_facts(world):
    """#3007 clause 1, whole-entity shape: nothing was set aside, so the total IS
    the scanned count — the shape that makes a partial row's fraction legible by
    contrast."""
    facts_root, st, _ = world
    _write_facts(facts_root, "SMALL", "state", _filler("SMALL", 3))
    _write_facts(facts_root, "SMALL", "event", _filler("SMALL", 2))
    _reindex(st, facts_root)
    plan = fi.plan_entity("SMALL")
    assert plan["refused"] is False and plan["scan_scope"] == "entity", plan
    assert plan["checked"] == 5, plan
    assert plan["facts_excluded"] == 0, plan
    assert plan["facts_total"] == plan["checked"] == 5, plan


def test_a_partial_scan_publishes_the_facts_it_never_read(world):
    """#3007 clause 1, partial `by_category` shape: 4 facts scanned out of 114, so
    the row has to say 110 excluded and 114 total. A `pairs_before` of 0 here was
    indistinguishable from the clean entity in the node above."""
    facts_root, st, _ = world
    from agent_mcp.retrieval import FACT_GODNODE_THRESHOLD as BOUND
    _write_facts(facts_root, "HUB", "state", _filler("HUB", BOUND + 7))   # 57, skipped
    _write_facts(facts_root, "HUB", "event", _filler("HUB", BOUND + 3))   # 53, skipped
    _write_facts(facts_root, "HUB", "general", _filler("HUB", 4))         # 4, scanned
    _reindex(st, facts_root)
    plan = fi.plan_entity("HUB")
    assert plan["refused"] is False and plan["scan_scope"] == "by_category", plan
    assert plan["categories_skipped"] == ["event", "state"], plan
    assert plan["checked"] == 4, plan
    assert plan["facts_excluded"] == (BOUND + 7) + (BOUND + 3) == 110, plan
    assert plan["facts_total"] == plan["checked"] + plan["facts_excluded"] == 114, plan
    # Clause 3's third limb, checked against the files rather than the plan: every
    # category the row names contributes more than `FACT_GODNODE_THRESHOLD` facts,
    # so a name in `categories_skipped` is always a bound decision and never a
    # category that simply went missing from the read — which would otherwise make
    # `facts_excluded` understate the entity while still looking well-formed.
    for name in plan["categories_skipped"]:
        n = _file_row_count(facts_root / "HUB" / f"HUB-{name}.md")
        assert n > BOUND, (name, n, BOUND)


def test_a_refused_entity_reports_its_size_as_excluded_never_as_scanned(world):
    """#3007 clause 1, refused shape — the trap the new field has to handle.

    On a refused row `checked` is NOT the facts scanned: it is the size of the read
    that was not scanned (`facts.py` returns `checked=len(facts)` with
    `refused: True`). A fraction that used `checked` as its numerator there would
    report 100% coverage of an entity it never compared, which is the same "did not
    measure recorded as measured zero" error the god-node partition exists to
    remove. So excluded = `checked` and nothing counts as scanned here.

    `categories_skipped` stays empty on this path: the entity-level refusal stands
    (`skipped_reason` quotes it) because no scope at all could scan the entity, so
    the refusal flag is the qualifier `facts_excluded` reads against, not a
    category list.
    """
    facts_root, st, _ = world
    from agent_mcp.retrieval import FACT_GODNODE_THRESHOLD as BOUND
    _write_facts(facts_root, "GOD", "state", _filler("GOD", BOUND + 1))   # 51
    _write_facts(facts_root, "GOD", "event", _filler("GOD", BOUND + 9))   # 59
    _reindex(st, facts_root)
    plan = fi.plan_entity("GOD")
    assert plan["refused"] is True, plan
    assert plan["checked"] == 110 == plan["facts_excluded"], plan
    assert plan["facts_total"] == 110, plan
    assert plan["categories_skipped"] == [] and plan["skipped_reason"], plan


def test_the_run_record_row_shows_the_facts_it_skipped_beside_its_pair_count(world):
    """#3007 clause 2: the nightly JSON is the artifact the apply-mode decision is
    argued from, so numerator and denominator have to sit on the one row that also
    carries `checked` and `pairs_before` — a reader of that row alone must not have
    to re-walk the facts tree to know what the count covers."""
    facts_root, st, _ = world
    from agent_mcp.retrieval import FACT_GODNODE_THRESHOLD as BOUND
    _write_facts(facts_root, "HUB", "state", _filler("HUB", BOUND + 7))
    _write_facts(facts_root, "HUB", "general", _filler("HUB", 4))
    _write_facts(facts_root, "SMALL", "state", _filler("SMALL", 3))
    _reindex(st, facts_root)
    rec = fi.run_improvement(entities=["HUB", "SMALL"])
    entries = {e["entity"]: e for e in _persisted_record(rec)["per_entity"]}
    hub, small = entries["HUB"], entries["SMALL"]
    for key in ("checked", "pairs_before", "facts_excluded", "facts_total",
                "scan_scope", "categories_skipped"):
        assert key in hub and key in small, (key, sorted(hub))
    assert hub["scan_scope"] == "by_category" and hub["categories_skipped"] == ["state"]
    assert (hub["checked"], hub["facts_excluded"], hub["facts_total"]) == (4, 57, 61), hub
    assert (small["checked"], small["facts_excluded"], small["facts_total"]) == (3, 0, 3), small


def test_facts_excluded_is_counted_from_the_read_and_not_from_the_store(world):
    """#3007 clause 3, first half: the denominator is the read's, not the index's.

    The two are made to disagree on purpose — the second category file is written
    AFTER the reindex, so `facts_idx` still reports 61 active facts while the read
    the plan is built on holds 114. A store-sourced `facts_total` would come back
    61, and the store's own count already sits on the row as `before_active`: two
    denominators from two readers is the drift this clause refuses.
    """
    facts_root, st, _ = world
    from agent_mcp.retrieval import FACT_GODNODE_THRESHOLD as BOUND
    _write_facts(facts_root, "HUB", "general", _filler("HUB", 4))
    _write_facts(facts_root, "HUB", "state", _filler("HUB", BOUND + 7))
    _reindex(st, facts_root)
    assert _active(st, "HUB") == 61, "fixture: the index saw only the first two files"
    _write_facts(facts_root, "HUB", "event", _filler("HUB", BOUND + 3))
    plan = fi.plan_entity("HUB")
    assert plan["facts_total"] == 114, plan
    assert plan["facts_total"] != _active(st, "HUB") == 61, plan
    assert plan["before_active"] == 61, plan


def test_the_excluded_count_follows_the_rows_not_the_file_names(world):
    """#3007 clause 3, second half: the count and the names come from one read.

    The over-bound rows live in `HUB-phantom.md` but carry `category: merged`, and
    the grouping the retry walks is the rows'. An `facts_excluded` summed from a
    listing of the entity's files would attribute those 57 to `phantom`, so the new
    count and `categories_skipped` would disagree while both looked plausible. Each
    named category is also asserted over the bound here — 57 > 50 — which is what
    makes a skip a bound decision rather than a category that went missing.
    """
    facts_root, st, _ = world
    from agent_mcp.retrieval import FACT_GODNODE_THRESHOLD as BOUND
    _write_facts_named_rows(facts_root, "HUB", "phantom", "merged", BOUND + 7)
    _write_facts(facts_root, "HUB", "general", _filler("HUB", 4))
    _reindex(st, facts_root)
    plan = fi.plan_entity("HUB")
    assert plan["categories_skipped"] == ["merged"], plan
    assert "phantom" not in plan["categories_skipped"], plan
    assert plan["facts_excluded"] == BOUND + 7 == 57, plan
    assert plan["facts_total"] == 61 and plan["checked"] == 4, plan


def test_cli_line_prints_the_fact_fraction_beside_the_entity_fraction(world, capsys, monkeypatch):
    """#3007 clause 4: `entities scanned=40 of 1,383 drift candidates` is an entity
    count, and an entity is where the fraction was taken, not how much of it was
    read. The fact fraction goes on the SAME stdout line, because a caveat on a
    second line is the false green #1383 already names for the store verdict."""
    facts_root, st, _ = world
    from agent_mcp.retrieval import FACT_GODNODE_THRESHOLD as BOUND
    _write_facts(facts_root, "HUB", "state", _filler("HUB", BOUND + 7))   # 57 skipped
    _write_facts(facts_root, "HUB", "general", _filler("HUB", 4))         # 4 scanned
    _reindex(st, facts_root)
    spec = importlib.util.spec_from_file_location("fact_improvement_cli_cov", _SCRIPT_PATH)
    cli = importlib.util.module_from_spec(spec)
    sys.modules["fact_improvement_cli_cov"] = cli
    spec.loader.exec_module(cli)
    monkeypatch.setattr(sys, "argv", ["fact-improvement.py", "--entity", "HUB"])
    assert cli.main() == 0
    out = capsys.readouterr().out
    assert "entities scanned=1 facts scanned=4 of 61 = 6.6%" in out, out
    line = next((ln for ln in out.splitlines() if "entities scanned=" in ln), "")
    assert "facts scanned=" in line, out


def test_cli_prints_no_fact_fraction_when_nothing_was_scanned(world, capsys, monkeypatch):
    """#3007 clause 4, the zero case: every entity refused. Each refused row still
    carries a `facts_total`, so a naive aggregate would divide 0 by a real total and
    print 0.0% as though it had measured a coverage rather than an absence. No
    fraction is printed, and the refusal is named, as #702 requires."""
    facts_root, st, _ = world
    from agent_mcp.retrieval import FACT_GODNODE_THRESHOLD as BOUND
    _write_facts(facts_root, "GODNODE", "state", _filler("GODNODE", BOUND + 1))
    _reindex(st, facts_root)
    spec = importlib.util.spec_from_file_location("fact_improvement_cli_cov_none", _SCRIPT_PATH)
    cli = importlib.util.module_from_spec(spec)
    sys.modules["fact_improvement_cli_cov_none"] = cli
    spec.loader.exec_module(cli)
    monkeypatch.setattr(sys, "argv", ["fact-improvement.py", "--entity", "GODNODE"])
    assert cli.main() == 0
    out = capsys.readouterr().out
    assert "facts scanned=" not in out, out
    assert "entities scanned=0 refused=1 (GODNODE)" in out, out


def test_run_with_no_signals_changes_nothing(world):
    facts_root, st, _ = world
    _write_facts(facts_root, "OLD", "state",
                 [{"fact": "OLD is disabled.", "created_at": _days_ago(90)}])
    _reindex(st, facts_root)
    import os
    old = datetime.now() - timedelta(days=40)
    target = facts_root / "OLD" / "OLD-state.md"
    os.utime(target, (old.timestamp(), old.timestamp()))
    os.utime(facts_root / "OLD", (old.timestamp(), old.timestamp()))
    rec = fi.run_improvement(apply=True, sources=("drift", "corrections"), days=2)
    assert rec["signals"] == 0 and rec["entities"] == []
    assert rec["actions_taken"] == 0
    assert _active(st) == 1


# ── #3820: a corrections signal's own evidence scopes the scan on a hub ──────
#
# The nightly pass reads the corrections logs and gets exactly one signal a
# night, always on the entity `Lloyd`, which carries 5,831 facts. The whole-entity
# scan refuses it (`FACT_GODNODE_THRESHOLD`, #1251), the by-category retry skips
# every category over the bound (#3007 publishes that count as `facts_excluded`),
# and what is left scanned on the live tree is `decision` (35), `capability` (36)
# and `overview` (17) — 35 of 5,831 = 0.6% for the row that ran, and precisely
# none of the seven categories a human correction is written about (`state`,
# `goal`, `event`, `general`, `preference`, `relationship`, `session-extracted`).
# Records 2026-10-30 → 11-05 each read `corr_signals=1 acts=0` on that row, with
# `checked` pinned at 35 while `facts_total` grew 5,493 → 5,831.
#
# The signal has always carried the text to scope on — `evidence`, built at
# `agent_mcp/fact_improvement.py` from the correction's own line — and the scan
# path never read it. These nodes pin that a corrections signal naming one of the
# entity's own categories is checked against THAT category's facts, that narrowing
# the scan never shrinks the denominator #3007 landed, that evidence naming no
# category falls back to the old path and says so in the record, that a
# partially-scanned entity now prints its fraction per entity on stdout, and that
# none of this touches the bound or expires anything.
#
# #4067 lands that commit and closes the gap it deliberately left open. Its
# `_scoped_retry` gave up the moment the named category was itself over the bound:
# it wrote the category into the fallback REASON, set the category back to None and
# took the plain partition — so a correction naming `state`, the live case, was
# still answered out of three other files. Measured on the tree this round was cut
# from, `~/lloyd-data/_pipeline/improvement/20261111-220008-dryrun.json`
# `per_entity[0]`: entity `Lloyd`, signal `corrections`, `scan_scope by_category`,
# `checked 35` of `facts_total 6056` (0.58%), `facts_excluded 6021`, seven
# `categories_skipped`, `contradictions 0`, `actions []` — and neither
# `corrections_category` nor `scan_scope_fallback` present at all, so the row names
# neither what it compared nor why not.
#
# The added nodes pin that an over-bound named category is narrowed to the
# correction's OWN keywords instead of falling back (#4067 clause 3), that the
# narrowing is capped at `FACT_GODNODE_THRESHOLD` and says so when it cuts, that a
# narrowing matching no fact is a recorded fallback and never an empty slice
# reported as a scan, and that a whole-scan row keeps `checked == facts_total` over
# SEVERAL facts, so the CLI's partial-scan line cannot be satisfied by a 1-of-1
# fixture (#4067 clauses 4 and 5).

#: `facts_total` for `_hub_with_scannable_state`: 12 + 10 + 57 + 53.
_HUB_TOTAL = 132


def _hub_with_scannable_state(facts_root, entity):
    """An entity the whole-entity scan refuses, holding two scannable categories.

    `state` (12 rows) carries the detector's token-overlap class — two rows
    phrased alike, which the loop reports and never deletes (see
    `test_a_near_duplicate_pair_is_reported_not_deleted`) — plus ten filler rows
    that pair with nothing. `decision` (10 rows) is filler only. `event` (57) and
    `goal` (53) are each over the bound, so neither is ever scanned.

    The two scannable categories are the point. A hub with only ONE would report
    the same `checked` whether or not the scope was narrowed, and a test on it
    could not tell the narrowed scan from the partition. Here the whole-entity
    refusal is answered by the partition at 22 facts (`decision` + `state`), while
    a correction naming `state` is answerable at 12 — so `checked` says which of
    the two scans ran, and `facts_total` says the entity's size either way.
    """
    from agent_mcp.retrieval import FACT_GODNODE_THRESHOLD as BOUND
    _write_facts(facts_root, entity, "state", [
        {"fact": f"{entity} transcripts were extracted from the video with the VTT parser.",
         "created_at": _days_ago(20), "confidence": 0.9},
        {"fact": f"{entity} transcripts were extracted from the video with the parser.",
         "created_at": _days_ago(19), "confidence": 0.9},
        *_filler(entity, 10),
    ])
    _write_facts(facts_root, entity, "decision", _filler(entity, 10))
    _write_facts(facts_root, entity, "event", _filler(entity, BOUND + 7))
    _write_facts(facts_root, entity, "goal", _filler(entity, BOUND + 3))


def _corrections_heading(path, date, text):
    """One `memory/corrections.md` entry: a dated heading carrying `text`.

    The live log's shape (`## 2026-05-08 14:37 PDT — Tool calls without
    ToolSearch schema loading`), because the reader hands the scan path whatever
    the heading's own words were — so the words are the input this feature reads.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"# Corrections Log\n\n## {date} 07:00 PDT — {text}\n\n",
                    encoding="utf-8")
    return path


def test_a_corrections_signal_naming_a_category_scans_that_category(world):
    """#4067 clause 1 (carried from #3820): the corrections leg checks the category
    the correction names, and the record says which category that was.

    The correction below names `state`. The partition would have answered this
    entity at 22 facts across `decision` and `state`; the corrections-scope scan
    answers it at the 12 facts of `state` alone and names the category on the
    record row, so `contradictions: 0` on a hub reads as a verdict about the
    category the operator corrected rather than about whichever files happened to
    sit under the bound.
    """
    facts_root, st, vault_root = world
    _hub_with_scannable_state(facts_root, "HUBX")
    _reindex(st, facts_root)
    _corrections_heading(vault_root / "memory" / "corrections.md", _ago(1),
                         "HUBX state facts are wrong")

    # The premise, on the reader's own output: this is a corrections signal, and
    # its `evidence` is the heading's words, which name the category. Without this
    # the scan-scope assertions below could be reached by any source at all.
    signals = fi.collect_signals(sources=("corrections",), limit=10)
    assert [(s["entity"], s["source"]) for s in signals] == [("HUBX", "corrections")], signals
    assert "state" in signals[0]["evidence"], signals[0]

    rec = fi.run_improvement(sources=("corrections",), limit=10)
    entry = _persisted_record(rec)["per_entity"][0]
    assert entry["entity"] == "HUBX" and entry["signal"] == "corrections", entry
    assert entry["scan_scope"] == "corrections_evidence", entry
    assert entry["corrections_category"] == "state", entry
    assert entry["scan_scope_fallback"] is None, entry
    assert entry["checked"] == 12, entry
    assert entry["categories_skipped"] == ["decision", "event", "goal"], entry
    # The scan really ran on those 12 facts rather than reading nothing: the
    # near-duplicate pair lives in `state`, and it is the only pair in the entity
    # the detector can find.
    assert entry["contradictions"] == 1 and entry["near_duplicates"] == 1, entry
    assert entry["pairs_before"] == 1, entry


def test_narrowing_the_corrections_scan_never_shrinks_the_denominator(world):
    """#4067 clause 4 (carried from #3820): a hub read at the narrowed scope still
    publishes the whole entity's fact count, so a 12-of-132 read cannot publish 100%
    coverage. The filtered arm of the same clause — a scan narrowed twice over, by
    category and then by keyword — is in
    `test_an_over_bound_category_named_by_a_correction_is_scanned_by_its_keywords`.

    The same tree is run twice — once reached by a correction naming `state`,
    once by an explicit `--entity`-style signal, which is not corrections-sourced
    and so takes the partition. `checked` differs (12 against 22) and proves the
    two scans ran; `facts_total` is identical at 132 and proves neither one moved
    the denominator. That is the trap #3007 was landed for: `facts_total` is
    derived as `checked + facts_excluded`, so a narrowing that carried only the
    bound's refusals would publish 12 of 12 — a hub read at 9% reporting itself
    whole.
    """
    facts_root, st, vault_root = world
    _hub_with_scannable_state(facts_root, "HUBX")
    _reindex(st, facts_root)
    _corrections_heading(vault_root / "memory" / "corrections.md", _ago(1),
                         "HUBX state facts are wrong")

    narrowed = _persisted_record(
        fi.run_improvement(sources=("corrections",), limit=10))["per_entity"][0]
    partition = _persisted_record(
        fi.run_improvement(entities=["HUBX"]))["per_entity"][0]

    assert (narrowed["scan_scope"], partition["scan_scope"]) == \
        ("corrections_evidence", "by_category"), (narrowed, partition)
    assert (narrowed["checked"], partition["checked"]) == (12, 22), (narrowed, partition)
    assert narrowed["facts_total"] == partition["facts_total"] == _HUB_TOTAL, \
        (narrowed, partition)
    assert narrowed["checked"] + narrowed["facts_excluded"] == _HUB_TOTAL, narrowed
    assert narrowed["facts_excluded"] == _HUB_TOTAL - 12 == 120, narrowed
    # The excluded facts are named, not just counted: `decision` is set aside
    # because the scope was narrowed, not because it was over the bound, and the
    # names carry the same 120 either way.
    assert set(narrowed["categories_skipped"]) == {"decision", "event", "goal"}, narrowed


def test_corrections_evidence_naming_no_category_falls_back_and_says_so(world):
    """#4067 clause 2 (carried from #3820): a scope-resolution miss must not scan
    nothing and print a clean zero.

    Tonight's live signal is exactly this shape — its evidence is `2026-10-30
    Lloyd's memory system (Lloyd)**: an applied-check booked "unapplied ×N" …`,
    which names no category at all. The pass therefore has to fall back to the
    entity-level refusal plus the partition and record that it did, rather than
    resolve to nothing, scan nothing, and leave `contradictions: 0` standing as
    the answer to a human correction.

    The second entity pins the other miss, and under #4067 it needs stating
    precisely: the evidence DOES name `event`, and `event` is over the bound, so the
    whole-category focus reads nothing; and the line's only other words are the
    entity's own name plus boilerplate about facts being wrong, every one of which
    is scope rather than subject (`_keywords_from_evidence` drops them), so there is
    nothing to narrow `event` WITH. The fallback therefore stands, with the category
    named in the reason. An over-bound category whose correction DOES carry a
    discriminating word is the #4067 case and takes the keyword-filtered scan
    instead — see `test_an_over_bound_category_named_by_a_correction_is_scanned_by_its_keywords`.
    """
    facts_root, st, vault_root = world
    _hub_with_scannable_state(facts_root, "HUBY")
    _hub_with_scannable_state(facts_root, "HUBZ")
    _reindex(st, facts_root)
    _corrections_heading(vault_root / "memory" / "corrections.md", _ago(1),
                         "HUBY service status was wrong")
    _corrections_heading(vault_root / "lloyd" / "MEMORY.md", _ago(1),
                         "HUBZ event facts are wrong")

    entries = {e["entity"]: e for e in _persisted_record(
        fi.run_improvement(sources=("corrections",), limit=10))["per_entity"]}
    assert set(entries) == {"HUBY", "HUBZ"}, entries

    unresolved = entries["HUBY"]
    assert unresolved["signal"] == "corrections", unresolved
    assert unresolved["scan_scope"] == "by_category", unresolved
    assert unresolved["corrections_category"] is None, unresolved
    assert unresolved["scan_scope_fallback"] == \
        "corrections_evidence_names_no_category", unresolved
    # Not a zero-scan: the partition still read the two under-bound categories.
    assert unresolved["checked"] == 22 and unresolved["facts_total"] == _HUB_TOTAL, \
        unresolved

    over_bound = entries["HUBZ"]
    assert over_bound["scan_scope"] == "by_category", over_bound
    assert over_bound["corrections_category"] is None, over_bound
    assert over_bound["scan_scope_fallback"] == \
        "corrections_category_over_bound:event", over_bound
    assert over_bound["checked"] == 22 and over_bound["facts_total"] == _HUB_TOTAL, \
        over_bound


def _hub_with_over_bound_event(facts_root, entity):
    """The same 132-fact hub, with the detectable pair in an OVER-bound category.

    `_hub_with_scannable_state` puts its pair in `state` (12 rows), a category a
    focused scan can read whole, so that fixture never brings the bound into play
    and cannot pin #4067. Here the pair lives in `event` (4 real rows plus 53
    filler = 57, over `FACT_GODNODE_THRESHOLD`), and the only route the detector
    has to it is a keyword filter inside `event`: the partition skips the category
    for size, and the whole-entity scan refuses the entity.

    `state` (12) and `decision` (10) stay under the bound so a fallback still has
    something to scan, and `goal` (53) stays over it so a fallback row remains a
    partial one. Total is `_HUB_TOTAL` again: 57 + 12 + 10 + 53.
    """
    from agent_mcp.retrieval import FACT_GODNODE_THRESHOLD as BOUND
    _write_facts(facts_root, entity, "event", [
        {"fact": f"{entity} mqtt broker handshake retried after the controller reboot sequence.",
         "created_at": _days_ago(20), "confidence": 0.9},
        {"fact": f"{entity} mqtt broker handshake retried after the reboot sequence.",
         "created_at": _days_ago(19), "confidence": 0.9},
        {"fact": f"{entity} mqtt broker TLS fingerprint pinned for the plant gateway.",
         "created_at": _days_ago(18), "confidence": 0.9},
        {"fact": f"{entity} handshake timeout default documented for the orphaned session.",
         "created_at": _days_ago(17), "confidence": 0.9},
        *_filler(entity, 53),
    ])
    _write_facts(facts_root, entity, "state", _filler(entity, 12))
    _write_facts(facts_root, entity, "decision", _filler(entity, 10))
    _write_facts(facts_root, entity, "goal", _filler(entity, BOUND + 3))


def _mqtt_filler(prefix, n, days=20):
    """`n` facts that all carry the word `mqtt` and pair with nothing.

    `_filler` with `marker` swapped for the keyword, so every row matches the
    filter while any two of them sit 2 shared tokens out of 8 (0.25, against the
    detector's 0.6 trigger). That is what makes the cap observable: 56 rows the
    filter wants against a bound of 50, with no pair to read the count off.
    """
    return [{"fact": f"{prefix} mqtt zts{i} qlu{i} vex{i} wray{i} yron{i} zura{i}",
             "created_at": _days_ago(days), "confidence": 0.9}
            for i in range(n)]


def test_an_over_bound_category_named_by_a_correction_is_scanned_by_its_keywords(world):
    """#4067 clause 3: a correction about a category too big to scan gets THAT
    category's facts, narrowed to the correction's own words.

    `fef15430` stopped one step short of this: it wrote the category into the
    fallback REASON, set it back to None and took the plain partition — so on the
    live hub the answer to a correction about `state` was 35 facts of `decision`,
    `capability` and `overview`, 0.58% of the entity, and `contradictions: 0`. The
    pair below lives in `event`, over the bound, so the partition reads 22 facts and
    reports nothing; the narrowed scan reads the 4 facts of `event` that carry mqtt,
    broker or handshake, and finds it.

    `facts_total` stays 132 with 128 excluded: narrowing inside a category reduces
    what is COMPARED and never what is COUNTED (#3007). The row names the category
    and the filter, and names no fallback, because it did not need one.
    """
    facts_root, st, vault_root = world
    _hub_with_over_bound_event(facts_root, "HUBW")
    _reindex(st, facts_root)
    _corrections_heading(vault_root / "memory" / "corrections.md", _ago(1),
                         "HUBW event facts about the mqtt broker handshake are wrong")

    # The premise, measured through the same path a fallback takes: `event` is
    # skipped for size, so without the filter this entity answers a correction
    # about `event` with zero pairs and a clean-looking row.
    plain = fi.plan_entity("HUBW")
    assert plain["scan_scope"] == "by_category", plain
    assert set(plain["categories_skipped"]) == {"event", "goal"}, plain
    assert (plain["checked"], plain["facts_total"]) == (22, _HUB_TOTAL), plain
    assert plain["contradictions"] == 0, plain

    entry = _persisted_record(
        fi.run_improvement(sources=("corrections",), limit=10))["per_entity"][0]
    assert entry["entity"] == "HUBW" and entry["signal"] == "corrections", entry
    assert entry["scan_scope"] == "corrections_evidence", entry
    assert entry["corrections_category"] == "event", entry
    assert entry["corrections_filter"] == "keywords:mqtt,broker,handshake", entry
    assert entry["scan_scope_fallback"] is None, entry
    # The nightly's own check, on one row: a corrections scan names the category it
    # compared or names why it did not. This one does the first, so it may leave the
    # second empty.
    assert entry["corrections_category"] or entry["scan_scope_fallback"], entry
    # 4 of the category's 57 rows, and no cap involved: the entity's own name is
    # not a keyword (every row carries it), so the filter selects what the
    # correction named rather than all of `event` plus a truncation.
    assert entry["checked"] == 4, entry
    assert entry["facts_total"] == _HUB_TOTAL, entry
    assert entry["facts_excluded"] == _HUB_TOTAL - 4 == 128, entry
    assert set(entry["categories_skipped"]) == {"decision", "goal", "state"}, entry
    # The scan reached the pair the partition could not: the token-overlap class,
    # reported and never deleted.
    assert entry["contradictions"] == 1 and entry["near_duplicates"] == 1, entry
    assert entry["pairs_before"] == 1, entry
    assert entry["actions"] == [] and entry["planned"] == 0, entry


def test_a_keyword_filtered_scan_stops_at_the_bound_and_names_the_cap(world):
    """#4067 clause 3, the bounded half: more matching facts than the threshold
    means the scan compares the threshold's worth and says that it did.

    `_keyword_slice` could hand the detector all 56 rows mentioning `mqtt` — which
    is how this pass got here, since the detector refuses a piece over
    `FACT_GODNODE_THRESHOLD`. It caps at the threshold instead and appends
    `;bounded_at_50_of_56` to the filter, because a row reading `event, 50 facts`
    is a claim about 50 of 57 matching facts in a 132-fact entity and has to read
    that way. The 6 matches the cap dropped are in `facts_excluded`, not in a
    footnote: 82 of 132 excluded, so `facts_total` is still the entity's size.
    """
    from agent_mcp.retrieval import FACT_GODNODE_THRESHOLD
    facts_root, st, vault_root = world
    _write_facts(facts_root, "HUBQ", "event", [
        *_mqtt_filler("HUBQ", FACT_GODNODE_THRESHOLD + 6),
        {"fact": "HUBQ audit ledger rebuilt from the raw export.",
         "created_at": _days_ago(15), "confidence": 0.9},
    ])
    _write_facts(facts_root, "HUBQ", "state", _filler("HUBQ", 12))
    _write_facts(facts_root, "HUBQ", "decision", _filler("HUBQ", 10))
    _write_facts(facts_root, "HUBQ", "goal",
                 _filler("HUBQ", FACT_GODNODE_THRESHOLD + 3))
    _reindex(st, facts_root)
    _corrections_heading(vault_root / "memory" / "corrections.md", _ago(1),
                         "HUBQ event facts about the mqtt link are wrong")

    entry = _persisted_record(
        fi.run_improvement(sources=("corrections",), limit=10))["per_entity"][0]
    assert entry["scan_scope"] == "corrections_evidence", entry
    assert entry["corrections_category"] == "event", entry
    assert entry["corrections_filter"] == \
        "keywords:mqtt,link;bounded_at_50_of_56", entry
    assert entry["scan_scope_fallback"] is None, entry
    assert entry["checked"] == FACT_GODNODE_THRESHOLD == 50, entry
    assert entry["facts_total"] == _HUB_TOTAL, entry
    assert entry["facts_excluded"] == _HUB_TOTAL - 50 == 82, entry
    # Nothing paired in the kept slice, and that 0 is a property of `_mqtt_filler`
    # (0.25 apart against a 0.6 trigger), not a clean verdict on the entity — the
    # `facts_excluded` above is what keeps it from reading as one.
    assert entry["contradictions"] == 0, entry


def _hub_with_ruling_in_the_big_categories(facts_root, entity):
    """A 132-fact hub whose only detectable pair lives in `preference` (57).

    `preference` is over the bound and is the category a `[feedback]` ruling actually
    gets written into; `state` (53) is over the bound too and carries none of the
    correction's words, which is the half of the shape that must KEEP being skipped.
    `goal` (12) and `interest` (10) are the under-bound leftovers a no-category
    partition reads on its own — 22 facts, none of them about the correction — which
    is the live `Alan` shape (56 of 810 compared, `preference` 207 and `state` 183
    skipped) scaled down to a second the gate can grade. Total 57 + 53 + 12 + 10.
    """
    from agent_mcp.retrieval import FACT_GODNODE_THRESHOLD as BOUND
    _write_facts(facts_root, entity, "preference", [
        {"fact": f"{entity} mqtt broker handshake retried after the controller reboot sequence.",
         "created_at": _days_ago(20), "confidence": 0.9},
        {"fact": f"{entity} mqtt broker handshake retried after the reboot sequence.",
         "created_at": _days_ago(19), "confidence": 0.9},
        {"fact": f"{entity} mqtt broker TLS fingerprint pinned for the plant gateway.",
         "created_at": _days_ago(18), "confidence": 0.9},
        {"fact": f"{entity} handshake timeout default documented for the orphaned session.",
         "created_at": _days_ago(17), "confidence": 0.9},
        *_filler(entity, 53),
    ])                            # 57 rows, over the bound; 4 carry the correction's words
    _write_facts(facts_root, entity, "state", _filler(entity, BOUND + 3))   # 53, over
    _write_facts(facts_root, entity, "goal", _filler(entity, 12))           # under
    _write_facts(facts_root, entity, "interest", _filler(entity, 10))       # under


def _widened_row(world, entity, evidence):
    """One corrections-sourced record row for `entity` with a no-category `evidence`."""
    facts_root, st, vault_root = world
    _hub_with_ruling_in_the_big_categories(facts_root, entity)
    _reindex(st, facts_root)
    _corrections_heading(vault_root / "memory" / "corrections.md", _ago(1), evidence)
    return _persisted_record(
        fi.run_improvement(sources=("corrections",), limit=10))["per_entity"][0]


def test_a_correction_naming_no_category_still_reaches_the_big_categories(world):
    """#4679 clause 1: the miss stays recorded, and the big categories get read.

    `_category_from_evidence` matches a category NAME whole-word, and a behavioural
    ruling's prose says `home_channel` and `config.yaml`, never `preference` — so all
    14 corrections rows in the 16 records before this item resolved to no category and
    fell through to the size-only partition: 56 of `Alan`'s 810 facts compared,
    `preference` (207) and `state` (183) in `categories_skipped`, and `actions=0`
    printed as a verdict about the 754 facts the scan never opened. Here `preference`
    (57) holds the only contradictory pair and 4 of its rows carry the correction's
    words, so a row that compares only the 22 under-bound facts is the same lie.
    """
    row = _widened_row(world, "HUBP", "HUBP mqtt broker handshake retried")
    assert row["entity"] == "HUBP" and row["signal"] == "corrections"
    # The resolution miss is unchanged and still named: no category was resolved, so
    # no `corrections_category` can appear on this row at all.
    assert row["corrections_category"] is None
    assert row["scan_scope_fallback"] == "corrections_evidence_names_no_category"
    # ...but the correction's own words now slice the file the partition skipped.
    assert row["corrections_filter"] == "keywords:mqtt,broker,handshake,retried"
    assert row["scan_scope"] == fi.SCAN_CORRECTIONS_EVIDENCE
    assert "preference" not in row["categories_skipped"]
    # 22 under-bound facts + the 4 `preference` rows the words reach. 22 is what the
    # partition would have read, so exceeding it is the widening happening.
    assert row["checked"] == 26 and row["categories_skipped"] == ["state"]
    assert row["checked"] > 22
    # And the pair the correction was about is now in front of the detector at all:
    # the row that could not open `preference` reported both counts as zero.
    assert row["contradictions"] == 1 and row["near_duplicates"] == 1
    assert row["planned"] == 0


def test_a_widened_corrections_scan_that_reaches_nothing_is_todays_row(world):
    """#4679 clause 2: keywords that touch no over-bound fact widen nothing.

    The widening is a claim about the facts a correction's words reach, so when they
    reach none the row is the one this pass printed before it existed: the partition's
    22 under-bound facts, BOTH over-bound categories still named in
    `categories_skipped`, no filter, and the no-category miss still recorded. A
    widening that fired on an empty slice would leave `checked: 22` intact while
    claiming `preference` had been compared — the did-not-measure-read-as-measured
    zero that #2334 and #3007 exist to stop.
    """
    row = _widened_row(world, "HUBQ", "HUBQ widget calibration drifted")
    assert row["checked"] == 22
    assert row["categories_skipped"] == ["preference", "state"]
    assert row["scan_scope"] == fi.SCAN_BY_CATEGORY
    assert row["scan_scope_fallback"] == "corrections_evidence_names_no_category"
    assert row["corrections_category"] is None
    assert row["corrections_filter"] is None
    assert row["facts_total"] == _HUB_TOTAL
    assert row["facts_excluded"] == _HUB_TOTAL - 22 == 110
    assert row["contradictions"] == 0 and row["planned"] == 0


def test_widening_a_corrections_scan_never_inflates_the_denominator(world):
    """#4679 clause 3: what the keyword slice set aside is counted, not forgotten.

    Narrowing what is DETECTED must never narrow what is COUNTED (#3007), and the
    widening makes that rule bite harder than #4067's named-file case did: one scan
    now reads 22 whole small files AND a 4-row slice of a 57-row `preference`, so 53
    `preference` facts and all 53 `state` facts are set aside by two different rules
    at once. `facts_total` is derived from the detector's own `checked` plus the
    partition's `facts_excluded`, both off the same grouping, and lands at the
    entity's full 132 with `checked` at 26 — so a hub narrowed by keywords cannot
    report the 100% coverage its own `checked` would imply.
    """
    row = _widened_row(world, "HUBR", "HUBR mqtt broker handshake retried")
    assert row["facts_total"] == _HUB_TOTAL
    assert row["facts_total"] == row["checked"] + row["facts_excluded"]
    # 53 is `preference` minus the 4 rows the slice kept; another 53 is the
    # untouched `state`. Neither is scanned, both are counted.
    assert row["facts_excluded"] == 106 == (57 - 4) + 53
    assert row["checked"] == 26 < row["facts_total"]
    assert row["corrections_filter"] == "keywords:mqtt,broker,handshake,retried"


def test_the_widened_filter_names_only_the_shared_extractors_keywords(world):
    """#4679 clause 4: the slice's words come from `_keywords_from_evidence`.

    The widened note is the only thing on the row saying what was compared — there is
    no `corrections_category` to name a file — so it inherits every rule the named-file
    path learned the hard way: no entity name (every fact in a hub carries it, so
    keeping it selects the whole category and lets the cap decide what was compared),
    no category name, no `_EVIDENCE_NON_DISCRIMINATORS` filler, no digit runs, nothing
    under `_MIN_KEYWORD_LEN`, and at most `MAX_FILTER_KEYWORDS` of them.

    One assertion covers the sharing directly: the row's filter equals the same
    extractor's output on the same line, recomputed here — a second private word list
    in the widened branch could satisfy every ban above and still not be the shared
    extractor. On the no-category path there is no ONE category in focus, so all four
    of the entity's category names are scope and all four drop out; with `also_skip`
    empty the same call keeps `event`, which is what makes that guard real.
    """
    from agent_mcp.retrieval import FACT_GODNODE_THRESHOLD
    stuffed = ("HUBS 42-h of it ab the facts are wrong and stale memory mqtt broker "
               "handshake retried widget calibration drifted voltage resistor tuning")
    row = _widened_row(world, "HUBS", stuffed)
    # Exactly the cap, so the row cannot name more than `MAX_FILTER_KEYWORDS` words.
    assert row["corrections_filter"] == (
        "keywords:mqtt,broker,handshake,retried,widget,calibration,drifted,voltage")
    words = row["corrections_filter"].removeprefix("keywords:").split(",")
    assert len(words) == 8 == fi.MAX_FILTER_KEYWORDS
    banned = (set(fi._EVIDENCE_NON_DISCRIMINATORS)
              | {"hubs", "preference", "state", "goal", "interest"})
    assert not (set(words) & banned)
    # The correction's OWN shape — a note line, not a subject line — contributes the
    # framing words and the numbers, and none of them may aim a scan.
    assert not (set(words) & {"facts", "wrong", "stale", "memory", "the", "and",
                             "are", "of", "it", "ab", "42", "42-h", "h"})
    assert not [w for w in words if w.isdigit() or len(w) < fi._MIN_KEYWORD_LEN]
    assert row["checked"] == 26          # only the 4 rows the words actually reach

    keywords = fi._keywords_from_evidence(stuffed, entity="HUBS", category=None,
                                         also_skip=("goal", "interest",
                                                    "preference", "state"))
    assert row["corrections_filter"] == "keywords:" + ",".join(keywords)
    assert fi._keywords_from_evidence("HUBS event mqtt broker handshake",
                                      entity="HUBS", category=None,
                                      also_skip=("event",)) == [
                                          "mqtt", "broker", "handshake"]
    assert fi._keywords_from_evidence("HUBS event mqtt broker handshake",
                                      entity="HUBS", category=None) == [
                                          "event", "mqtt", "broker", "handshake"]
    # The other path is unaffected by the new argument, including its cap.
    assert fi._keywords_from_evidence(
        "HUBW event facts are stale", entity="HUBW",
        category="event") == []
    assert len(fi._keywords_from_evidence(
        " ".join(f"sensor{i}" for i in range(20)), entity="HUBW",
        category="event")) == fi.MAX_FILTER_KEYWORDS
    assert FACT_GODNODE_THRESHOLD == 50


def test_a_capped_widened_slice_names_the_category_it_cut(world):
    """#4679, the cap's half of the note: five categories can each hit it alone.

    #4067's note ends `;bounded_at_50_of_56` because exactly one category was ever
    sliceable. The widening slices every over-bound category with the same words and
    caps each on its own, so one unqualified `bounded_at` would name the wrong file —
    here `preference` is capped at 50 of 53 matches while `state` is skipped whole, and
    the tail has to say which. The 3 rows the cap dropped are in `facts_excluded`
    beside `state`'s 53 (72 checked of 128), not in a footnote.
    """
    from agent_mcp.retrieval import FACT_GODNODE_THRESHOLD as BOUND
    facts_root, st, vault_root = world
    _write_facts(facts_root, "HUBT", "preference", [
        {"fact": "HUBT mqtt broker handshake retried after the controller reboot sequence.",
         "created_at": _days_ago(20), "confidence": 0.9},
        {"fact": "HUBT mqtt broker handshake retried after the reboot sequence.",
         "created_at": _days_ago(19), "confidence": 0.9},
        *_mqtt_filler("HUBT", BOUND + 1),
    ])                            # 53 rows over the bound, all 53 carry `mqtt`
    _write_facts(facts_root, "HUBT", "state", _filler("HUBT", BOUND + 3))
    _write_facts(facts_root, "HUBT", "goal", _filler("HUBT", 10))
    _write_facts(facts_root, "HUBT", "interest", _filler("HUBT", 12))
    _reindex(st, facts_root)
    _corrections_heading(vault_root / "memory" / "corrections.md", _ago(1),
                         "HUBT mqtt broker handshake retried")

    row = _persisted_record(
        fi.run_improvement(sources=("corrections",), limit=10))["per_entity"][0]
    assert row["corrections_filter"] == (
        "keywords:mqtt,broker,handshake,retried;preference_bounded_at_50_of_53")
    assert row["checked"] == BOUND + 10 + 12 == 72
    assert row["facts_total"] == 128 == row["checked"] + row["facts_excluded"]
    assert row["facts_excluded"] == 3 + 53
    assert row["categories_skipped"] == ["state"]
    assert row["scan_scope_fallback"] == "corrections_evidence_names_no_category"
    # The two rank first by hits, so the cap cannot drop the pair it was looking for.
    assert row["contradictions"] == 1 and row["near_duplicates"] == 1
    assert row["planned"] == 0


def test_a_keyword_filter_matching_no_fact_falls_back_and_says_so(world):
    """#4067 clause 3's negative arm: a narrowing that finds nothing is a recorded
    fallback, never an empty scan reported as a scan.

    This correction names `event`, which is over the bound, and carries a real
    discriminating word — `canary` — that no fact in `event` contains. The filter
    selects zero rows. Passing an empty slice to the detector would put `event` in
    `categories_scanned` with `checked: 0` and publish `contradictions: 0` as the
    answer to a human correction: the did-not-measure-read-as-measured-zero error
    #3007 named, arriving through the new door. The partition answers instead, at
    22 facts, and the reason says which category was tried and that its filter
    matched nothing.
    """
    facts_root, st, vault_root = world
    _hub_with_scannable_state(facts_root, "HUBV")  # `event` = 57 filler rows
    _reindex(st, facts_root)
    _corrections_heading(vault_root / "memory" / "corrections.md", _ago(1),
                         "HUBV event facts about the canary rollout are wrong")

    entry = _persisted_record(
        fi.run_improvement(sources=("corrections",), limit=10))["per_entity"][0]
    assert entry["scan_scope"] == "by_category", entry
    assert entry["corrections_category"] is None, entry
    assert entry["corrections_filter"] is None, entry
    assert entry["scan_scope_fallback"] == \
        "corrections_keywords_matched_no_facts:event", entry
    assert entry["corrections_category"] or entry["scan_scope_fallback"], entry
    # A fallback is a scan at the partition's scope, not a zero-scan.
    assert entry["checked"] == 22 and entry["facts_total"] == _HUB_TOTAL, entry


def test_stdout_says_checked_of_facts_total_for_a_partially_scanned_entity(
        world, capsys, monkeypatch):
    """#4067 clause 5 (and #3820's): the aggregate fraction already prints, so the
    number that hid the dead corrections leg was the per-entity one. `scripts/memory/
    fact-improvement.py` printed a per-entity line only for an error, an action or
    a halt — an entity scanned at 0.6% with no actions printed nothing per entity,
    and `contradictions: 0` in the record read as a clean verdict on the same
    screen. Now the fraction goes on the entity's own line, beside its
    contradiction and action counts.

    The other half is the NEGATIVE arm, and #4067 is the reason it is a fixture of
    SEVERAL facts rather than one: the line fires only on `0 < checked < facts_total`,
    so a whole-scan entity must print nothing — its fraction is not a caveat, and a
    row that read "4 of 4 facts" would dress a complete scan up as a partial one.
    With one fact in `WHOLE` a CLI that printed the fraction for a whole scan could
    still pass on `"scanned 1 of 1 facts" not in out` by accident of wording, so
    `WHOLE` carries four facts, and the record row beside it pins `checked ==
    facts_total` at the same four (#4067 clause 4's whole-scan arm).
    """
    facts_root, st, _ = world
    _hub_with_scannable_state(facts_root, "PARTIAL")
    _write_facts(facts_root, "WHOLE", "state", _filler("WHOLE", 4))
    _reindex(st, facts_root)

    spec = importlib.util.spec_from_file_location("fact_improvement_cli_3820",
                                                  _SCRIPT_PATH)
    cli = importlib.util.module_from_spec(spec)
    sys.modules["fact_improvement_cli_3820"] = cli
    spec.loader.exec_module(cli)
    monkeypatch.setattr(sys, "argv", ["fact-improvement.py", "--entity", "PARTIAL"])
    assert cli.main() == 0
    out = capsys.readouterr().out
    line = next((ln for ln in out.splitlines() if "PARTIAL" in ln and " of " in ln), "")
    assert "~ PARTIAL scanned 22 of 132 facts" in line, out
    assert "contradictions=" in line and "actions=" in line, line

    capsys.readouterr()
    monkeypatch.setattr(sys, "argv", ["fact-improvement.py", "--entity", "WHOLE"])
    assert cli.main() == 0
    out = capsys.readouterr().out
    assert "~ WHOLE" not in out, out
    assert "scanned 4 of 4 facts" not in out, out
    assert " of 4 facts" not in out, out

    # The same four facts, on the record rather than the screen: a whole-scan row
    # keeps `checked == facts_total` over several facts, which is what makes the
    # partial row's fraction a fraction OF something (#3007's denominator, and
    # #4067 clause 4's whole-scan arm). `scan_scope: entity` says no narrowing ran,
    # so `corrections_category` and its filter have nothing to say.
    whole = _persisted_record(fi.run_improvement(entities=["WHOLE"]))["per_entity"][0]
    assert whole["scan_scope"] == "entity", whole
    assert whole["checked"] == whole["facts_total"] == 4, whole
    assert whole["facts_excluded"] == 0, whole
    assert whole["corrections_category"] is None, whole
    assert whole["corrections_filter"] is None, whole


def test_a_narrowed_corrections_scan_expires_nothing_and_the_bound_unchanged(world):
    """#4067 clause 4 (carried from #3820): the scope change weakens no gate.

    `FACT_GODNODE_THRESHOLD` is the n² guard #1251 and #2078 exist to respect, so
    it is pinned at its value rather than trusted to stay, and an APPLY pass whose
    scan was narrowed by a correction is asserted to leave every one of the
    entity's 132 facts standing: narrowing which facts are READ is not a basis to
    retire any, and the pair the narrowed scan does find is the token-overlap
    class the loop has always reported and never deleted. The second half runs the
    same guard over the KEYWORD-FILTERED scan #4067 adds, which is this clause's new
    write surface: a filter that compares 4 facts of one category, and a cap that
    can compare only 50, are bounds on COMPARISONS and never a licence to write.
    """
    from agent_mcp.retrieval import FACT_GODNODE_THRESHOLD
    facts_root, st, vault_root = world
    _hub_with_scannable_state(facts_root, "HUBX")
    _reindex(st, facts_root)
    _corrections_heading(vault_root / "memory" / "corrections.md", _ago(1),
                         "HUBX state facts are wrong")

    assert FACT_GODNODE_THRESHOLD == 50, FACT_GODNODE_THRESHOLD

    rec = fi.run_improvement(apply=True, sources=("corrections",), limit=10)
    entry = _persisted_record(rec)["per_entity"][0]
    assert entry["scan_scope"] == "corrections_evidence", entry
    assert entry["actions"] == [], entry
    assert entry["planned"] == 0 and entry["taken"] == 0, entry
    assert rec["actions_planned"] == 0 and rec["actions_taken"] == 0, rec
    assert rec["delta_active"] == 0, rec
    assert _active(st, "HUBX") == _HUB_TOTAL, _active(st, "HUBX")

    # The same guard over the filtered scan. `HUBW`'s correction names `event`,
    # which is over the bound, so this APPLY pass compares the 4 facts the keyword
    # filter selected out of that category's 57 and none of the other 128 — and
    # still retires nothing, because a scan that reads less is not a scan that
    # earned the right to write more.
    _hub_with_over_bound_event(facts_root, "HUBW")
    _reindex(st, facts_root)
    _corrections_heading(vault_root / "lloyd" / "MEMORY.md", _ago(1),
                         "HUBW event facts about the mqtt broker handshake are wrong")

    filtered = fi.run_improvement(apply=True, sources=("corrections",), limit=10)
    rows = {e["entity"]: e for e in _persisted_record(filtered)["per_entity"]}
    assert set(rows) == {"HUBX", "HUBW"}, rows
    hubw = rows["HUBW"]
    assert hubw["corrections_category"] == "event", hubw
    assert hubw["corrections_filter"] == "keywords:mqtt,broker,handshake", hubw
    assert hubw["checked"] == 4 and hubw["facts_total"] == _HUB_TOTAL, hubw
    assert hubw["actions"] == [] and hubw["planned"] == 0 and hubw["taken"] == 0, hubw
    assert filtered["actions_planned"] == 0 and filtered["actions_taken"] == 0, filtered
    assert filtered["delta_active"] == 0, filtered
    assert _active(st, "HUBW") == _HUB_TOTAL, _active(st, "HUBW")


# ── #2078: a keyword-opposition match is a screen, not an authority ──────────
#
# #701's owed ruling: `opposing_terms:<a>/<b>` is a required screen and never
# the sole authority to expire a fact. `created_at` order says only which row
# was written last, so on the equal-confidence branch the whole basis was the
# detector reading its own keyword match twice.
#
# #2366 note, for whoever diffs the fixtures below: the idiom-carrying pairs in
# this file and its two siblings (`(tts.builtin)`, `(lloyd.voices)`,
# `(build.lloyd.ci)`, `(multi.cache.evict)`, `(split.ingest.watch)`,
# `(mix.tailnet.relay)`, `(aged.indexer.state)`) gained a value word after the
# token, because since #2366 a co-named token valued by NEITHER side admits
# nothing and every one of those pairs reaches the planner's age branch. The
# annotation has to be one of the four words `_PREDICATE_VALUE_RE` actually
# reads — `true`, `false`, `enabled`, `disabled` — and since
# `_OPPOSING_PAIRS` is matched in list order, a pair whose English said
# `working`/`broken` now reports the value word's own classification in its
# `reason`. `on`/`off` are NOT value words to that regex; a fixture spelled that
# way plans nothing, which is the trap that caught this change mid-flight.
#
# These nodes are graded against
# the two actions that guard planned after #701 landed, as the corpus wrote
# them: `_pipeline/improvement/20260930-210019-dryrun.json` and
# `20261001-210151-dryrun.json`, whose rows sit on disk under
# `_pipeline/vault-derived/facts/TTS/TTS-event.md` and `.../Kit/`.

#: The TTS pair, both rows at the 0.95 the live rows carry (equal, so the pair
#: reaches the age branch and never #701's floor), 3.4 days apart as recorded.
#: A success-path claim and a failure-path claim about one subsystem: the older
#: row names no identifier at all, so nothing here is about the same named
#: thing as the newer one.
_LIVE_TTS_OLDER = "TTS success JSON response reads were bounded in commit #96984."
_LIVE_TTS_NEWER = ("TTS failure during an outage results in a connection-refused "
                   "error and leaves only a `voice.log` line.")

#: The Kit pair, 0.95 on both live rows, 1.7 days apart. Two unrelated
#: subsystems: each names its own identifier-shaped predicate and neither names
#: the other's. The older row is also the reason the basis has to be a property
#: of the PAIR — it is itself a sentence saying something was "flipped ... from
#: false to true", so a basis keyed on one side's wording ("an explicit
#: supersession statement") would let it authorise its own expiry.
_LIVE_KIT_OLDER = ("Kit commit 9e5dd32c (OMPE-65433) flipped "
                   "`/rtx/dldenoiser/responsiveDenoising` from false to true.")
_LIVE_KIT_NEWER = ("The sim.has_gui property is always False in Isaac Lab "
                   "3.0.0-beta2.patch1, leading to a missing IsaacLab GUI tab.")


def test_a_kit_flag_and_an_isaac_lab_property_are_not_one_predicate():
    """The basis unit on its own, with no tree: what counts as "the same named
    thing", and what does not, at the level of the two live witnesses."""
    from agent_mcp.fact_improvement import _predicate_tokens, _shared_predicate

    # The two false witnesses: co-naming a subsystem in prose is not a
    # predicate, and each side naming its OWN flag is not co-naming either.
    assert _shared_predicate(_LIVE_TTS_OLDER, _LIVE_TTS_NEWER) is None
    assert _shared_predicate(_LIVE_KIT_OLDER, _LIVE_KIT_NEWER) is None
    # The witness that is a real supersession: the same flag, different value.
    assert _shared_predicate(
        "/rtx/dldenoiser/responsiveDenoising is false in the shipping build.",
        "/rtx/dldenoiser/responsiveDenoising is true in the current build."
    ) == "rtx/dldenoiser/responsivedenoising"
    # A dotted identifier is a predicate; a hyphenated English compound is not,
    # because `connection-refused` and `read-only` are how prose is written and
    # counting them is the "shared word is too loose" failure — both live TTS
    # witnesses say "TTS".
    assert _predicate_tokens("The read-only view of sim.has_gui is cached.") == {
        "sim.has_gui"}
    # A citation is a shared source, which is #1941's ONE reason, never a
    # predicate either of the facts is about.
    assert _predicate_tokens(
        "See https://github.com/isaac-sim/IsaacLab/pull/5941.") == set()


# ── #2199: the entity's own identifier is not a shared predicate ─────────────
#
# #2078 requires one identifier-shaped token BOTH facts name before an equal-
# confidence pair may be expired as `superseded`. Measured on the live corpus,
# that bar was free to clear for an entity written by a dotted, hyphenated id:
# `_PREDICATE_TOKEN_RE` cuts `anthropic.claude-code` at the hyphen and returns
# `anthropic.claude`, a FRAGMENT of the entity's own identifier, so every fact
# about that extension co-named every other one. The witness then named the
# alphabetically-first shared token, which is how the vacuous one displaced the
# real field `metadata.pinned` in the `reason` a reviewer reads
# (`backlog/data/20261004-210010-dryrun.json`, 1052 lines).
#
# The fix is name-based, not length-based: `_MIN_PREDICATE_TOKEN_LEN` stays 4,
# because `metadata.pinned` (15) and `anthropic.claude` (16) both clear it today.

#: The item's probe: two facts whose only co-naming is the entity's own dotted,
#: hyphenated identifier. Before #2199 this pair shared `anthropic.claude`.
_PROBE_OLDER = "anthropic.claude-code ships a TUI affordance"
_PROBE_NEWER = "anthropic.claude-code supports a planning mode"


def test_an_identifier_cut_at_its_hyphen_is_not_a_shared_predicate():
    """Clause 1: the item's probe returns None, and the reason is the cut.

    The guard is the truncation, not the dot: a dotted identifier the text
    actually writes that way is still a predicate, and a real predicate in the
    same sentence as a cut identifier survives with it."""
    from agent_mcp.fact_improvement import (
        _MIN_PREDICATE_TOKEN_LEN, _predicate_tokens, _shared_predicate)

    assert _shared_predicate(_PROBE_OLDER, _PROBE_NEWER) is None
    assert _predicate_tokens(_PROBE_OLDER) == set(), (
        "the extension id is still yielding its pre-hyphen fragment")
    # Not a length rule: `metadata.pinned` is longer than the fragment, so a
    # raised floor would have removed neither. The floor is untouched.
    assert _MIN_PREDICATE_TOKEN_LEN == 4
    assert "metadata.pinned" in _predicate_tokens("metadata.pinned was set")
    # A whole token beside a cut one is kept — the cut, not the dot, is excluded.
    assert _predicate_tokens("sim.has_gui is set by anthropic.claude-code only") == {
        "sim.has_gui"}
    # And an identifier the corpus really does write this way is still a token.
    assert _predicate_tokens("The split is documented in agent_mcp/facts.py.") == {
        "agent_mcp/facts.py"}


def test_the_pair_s_own_entity_name_and_its_aliases_are_not_predicates():
    """Clause 2: the exclusion narrows the basis without silencing it.

    A token that IS the subject — the entity's own name, a prefix of it, or a
    known alias — answers a different question than #2078 asked: this scan is
    already entity-scoped, so every pair in the entity's file co-names it. What
    the bar is for, a predicate both facts name ABOUT that entity, still counts,
    and so does a token LONGER than the name, which is a field of the subject."""
    from agent_mcp.fact_improvement import _shared_predicate

    # The entity's own dotted name, written whole in both rows.
    assert _shared_predicate("claude.code skipped the 09-30 sweep",
                             "claude.code installed nothing on 10-01",
                             entity="claude.code") is None
    # A PREFIX of it: the entity is `claude.code.extensions`, the rows co-name
    # the shorter spelling. Equality alone would have let this through.
    assert _shared_predicate("claude.code is pinned", "claude.code is unpinned",
                             entity="claude.code.extensions") is None
    # A KNOWN ALIAS the caller names, over an entity whose display name is prose.
    assert _shared_predicate("claude.code is pinned", "claude.code is unpinned",
                             entity="Claude Code", aliases=["claude.code"]) is None
    # A genuine predicate about that same entity still stands …
    assert _shared_predicate("claude.code reads metadata.pinned as true",
                             "claude.code reads metadata.pinned as false",
                             entity="Claude Code",
                             aliases=["claude.code"]) == "metadata.pinned"
    # … and so does a deeper field: longer than the name, so not the name.
    assert _shared_predicate("claude.code.enabled is true",
                             "claude.code.enabled is false",
                             entity="claude.code") == "claude.code.enabled"


def test_the_alias_look_up_in_the_store_and_a_missing_store_is_not_a_crash(world,
                                                                           monkeypatch):
    """The alias half crosses into `app.kg_store`, so it is tested across that.

    `aliases=` is the caller's own knowledge; the store's alias table is what
    says two spellings are one entity for a caller that did not pass anything.
    And `StoreUnavailable` is a real state on this box (#1236): the guard loses
    its alias half there and keeps the half read off the entity name — a missing
    store must not raise inside a nightly scan, and must not silently disable
    the exclusion the caller handed it either.
    """
    facts_root, st, _ = world
    st.aliases.set("claude.code", "Claude Code", kind="punct", origin="test")
    st.aliases.set("claude.code.plugin", "Claude Code", kind="semantic", origin="test")
    assert {r["surface"] for r in st.aliases.for_canonical("Claude Code")} == {
        "claude.code", "claude.code.plugin"}, "the alias rows did not land"
    # Both rows name the alias AND a real field: only the field may count. Both
    # rows also VALUE that field, one `true` and one `false` — since #2366 a
    # token valued by neither fact admits nothing, so a pair whose subject is the
    # alias exclusion has to carry a real value flip to be a pair the planner
    # would ever have declined for the right reason.
    assert fi._shared_predicate("claude.code.plugin reads metadata.pinned as true",
                                "metadata.pinned says claude.code.plugin is false",
                                entity="Claude Code") == "metadata.pinned"
    # Both rows name ONLY the alias: nothing is predicated in common.
    assert fi._shared_predicate("claude.code.plugin skipped the sweep",
                                "claude.code.plugin installed nothing",
                                entity="Claude Code") is None

    monkeypatch.setattr(fi, "_store",
                        lambda: (_ for _ in ()).throw(fi._StoreUnavailable("no db")))
    # With no store that alias is unreadable, so the pair is admitted on it again
    # — the loss is real and bounded to the alias half. The two rows state
    # opposite values of the alias, which is what makes it an admissible pair
    # under #2366 as well as under #2199.
    assert fi._shared_predicate("claude.code.plugin is enabled",
                                "claude.code.plugin is disabled",
                                entity="Claude Code") == "claude.code.plugin"
    # A caller that handed its own alias in is not affected by the missing store.
    assert fi._shared_predicate("claude.code.plugin is enabled",
                                "claude.code.plugin is disabled",
                                entity="Claude Code",
                                aliases=["claude.code.plugin"]) is None
    # The name half needed no store: `claude.code` and `Claude Code` are one name
    # written two ways, and `_name_form` says so without asking the database.
    assert fi._shared_predicate("claude.code is pinned", "claude.code is unpinned",
                                entity="Claude Code") is None


def test_the_witness_names_every_shared_token_not_the_alphabetically_first():
    """Clause 3: `sorted(shared)[0]` reported the weak token and hid the real
    field, so a reviewer reading `reason` could not tell a vacuous co-naming
    from a genuine one — #701's "name what admitted it" implemented as "name one
    thing that admitted it", with the alphabet choosing."""
    from agent_mcp.fact_improvement import _shared_predicate

    older = ("The pin on claude.code held: metadata.pinned was true and "
             "auto_update.gate was enabled in extensions.json.")
    newer = ("The sweep skipped claude.code because metadata.pinned was false and "
             "auto_update.gate was disabled in extensions.json.")
    witness = _shared_predicate(older, newer, entity="Claude Code",
                                aliases=["claude.code"])
    assert witness == "auto_update.gate, metadata.pinned", witness
    assert "metadata.pinned" in witness, "the real field was displaced again"
    assert "claude.code" not in witness, "the subject is still in its own witness"
    # #2366: `extensions.json` is named by both rows and valued by neither, so it
    # left the witness when the value rule widened. The pair still stands on the
    # two tokens that carry a value each, which is what "narrows without
    # silencing" means here.
    assert "extensions.json" not in witness, witness
    # One token, one name: the single-token string is that token, unchanged.
    assert _shared_predicate("metadata.pinned is true", "metadata.pinned is false",
                             entity="Claude Code") == "metadata.pinned"


# ── #2310: a shared token proves aboutness, not opposition ───────────────────
#
# #2078 requires a non-lexical pair-level basis — one identifier-shaped token
# BOTH facts name — before an equal-confidence pair may be expired as
# `superseded`, and #2199 removed the token that is the entity's own name. Those
# bars were cleared in order by the pair below and the action was still wrong:
# `_pipeline/improvement/20261006-210031-dryrun.json` (entity `Claude Code`, 2
# actions planned, 0 taken) planned to expire `upda-019` as superseded by
# `upda-024`, on the basis that both rows name `metadata.pinned`. They do, and
# both rows say the same thing about it — `metadata.pinned is true` /
# `metadata.pinned re-read as true` — so the pair is one claim measured twice,
# and the only thing the age basis under it was worth was the plan's own clock.
#
# The guard therefore reads the VALUE each text asserts beside the token. What it
# may not do is invent a disagreement: a value has to be asserted on both sides
# and be the same literal word, so the pair is withheld only on the narrowest
# evidence the two sentences offer.

#: `upda-019`, verbatim from `_pipeline/vault-derived/facts/Claude Code/Claude
#: Code-update.md`, with `upda-024` below it. The pair's own gap is 1.006 days
#: (written 2026-10-01T09:55:57Z and 2026-10-02T10:05:24Z), both rows at
#: `confidence: 0.9`, which is what puts them on the equal-confidence age branch
#: where `MIN_CONFIDENCE_GAP` never applies and #2078's bar is the whole gate.
#: The `false` that fired `opposing_terms:true/false` sits in
#: `ms-python.python (pinned false)` — a control clause three clauses away from
#: this row's own `metadata.pinned is true`, and the reason the value has to be
#: read from the token rather than from the sentence.
_LIVE_PIN_OLDER = """\
The VS Code gallery sweep DOES skip anthropic.claude-code because metadata.pinned \
is true: sweeps at 2026-09-30T14:10:14Z and 2026-10-01T02:10:15Z named it outdated \
with 2.1.285 18h43m and 30h43m old (past the 12h auto-update delay) and installed \
nothing, while ms-python.python (pinned false) beside it installed 1.2s after the \
09-29 stamp; being named in the sweep line proves the gallery had a newer build. \
This refutes the 2026-09-30 pass's "timing, not the pin" verdict, which compared a \
local PDT stamp to a UTC publication time."""

_LIVE_PIN_NEWER = """\
The VS Code claude-code extension's unattended sweep kept skipping the pinned \
record through 2026-10-01, measured on one clock: metadata.pinned re-read as true \
with the record byte-stable at 2.1.284 / installedTimestamp \
2026-09-29T02:41:13.450Z, and two sweeps named it as outdated without installing \
- 2026-10-01 07:10:15 PDT = 14:10:15Z, when 2.1.286 was 19 h old, and 2026-10-01 \
19:10:16 PDT = 2026-10-02T02:10:16Z, when 2.1.287 was only 8 h 10 m old and so \
inside the 12 h non-trusted-publisher delay, which means the second sweep \
discriminates on 2.1.286 (31 h old) and not on 2.1.287. Being named in the sweep \
line is gallery-side evidence. Ceiling per #1814: this supports only "the \
unattended sweep skips it", never "the channel is held". extensions.json mtime was \
still 2026-09-29 19:10:17 local after five installing-zero sweeps."""


def test_a_token_value_is_read_forward_from_the_token_that_carries_it():
    """The mechanism unit: which word belongs to which token.

    Forward-only and first-wins, because the live loser's `false` belongs to
    `ms-python.python` and not to `metadata.pinned`. Both live rows come back
    `{'true'}`, which is the whole basis for withholding them; a token named
    without a value comes back empty, which is #2078's answer and not an
    agreement; and a row asserting two values of one token can never equal the
    other side, so a text that hedges is never called a re-measurement."""
    from agent_mcp.fact_improvement import _asserted_predicate_values, _compare_predicates

    assert _asserted_predicate_values(_LIVE_PIN_OLDER, "metadata.pinned") == {"true"}
    assert _asserted_predicate_values(_LIVE_PIN_NEWER, "metadata.pinned") == {"true"}
    # The control clause is not the token's value, even though it is in the text.
    assert _asserted_predicate_values(
        "ms-python.python is false while metadata.pinned is true", "metadata.pinned"
    ) == {"true"}
    # Named but not valued: this side asserts nothing checkable about it.
    assert _asserted_predicate_values("metadata.pinned decides which build runs",
                                      "metadata.pinned") == set()
    # #2366 clause 2: and that is the end of it for the PAIR too. One side
    # valuing the token and the other only naming it leaves no differing value
    # between them, so there is nothing here that could authorise an expiry —
    # the pair is reported, not planned. This assertion is the reverse of the
    # one #2310 shipped (`== "metadata.pinned"`), because #2310's reasoning
    # "no evidence either way, so the pair stays admitted" describes a token
    # that cannot carry a disagreement, not one that carries one.
    assert _compare_predicates("metadata.pinned decides it",
                               "metadata.pinned is true",
                               entity="Claude Code").witness is None
    assert _compare_predicates("metadata.pinned decides it",
                               "metadata.pinned is true",
                               entity="Claude Code").unvalued == (
        ("metadata.pinned", "one"),)
    # Two values in one text → both, and a hedge is never an agreement.
    assert _asserted_predicate_values(
        "metadata.pinned is true now; metadata.pinned was false on 09-29",
        "metadata.pinned") == {"true", "false"}
    assert _compare_predicates(_LIVE_PIN_OLDER, _LIVE_PIN_NEWER,
                               entity="Claude Code").witness is None


def test_the_live_pinned_pair_agrees_so_nothing_is_planned(world):
    """Clause 1: the two live `Claude Code` rows plan nothing and are reported.

    1 day apart at equal confidence, exactly as the record has them, so the pair
    still reaches the age branch the way it reached the nightly. It stays a
    contradiction — the detector's screen found something, and that finding is
    what is worth reporting — but the expiry is withheld, and nothing is written.
    """
    facts_root, st, _ = world
    _write_facts(facts_root, "Claude Code", "update", [
        {"fact": _LIVE_PIN_OLDER, "created_at": _days_ago(1), "confidence": 0.9},
        {"fact": _LIVE_PIN_NEWER, "created_at": _days_ago(0), "confidence": 0.9},
    ])
    _reindex(st, facts_root)
    plan = fi.plan_entity("Claude Code")
    assert plan["contradictions"] == 1, plan
    assert plan["actions"] == [], plan
    assert len(plan["keyword_only_flags"]) == 1, plan
    assert _active(st, "Claude Code") == 2, "a withheld pair was written anyway"


def test_the_write_seam_refuses_the_live_pinned_pair(world):
    """Clause 2: the writer refuses what the planner now declines.

    The action is assembled by hand carrying the two live texts, so this is the
    seam on its own grounds and not a plan that agrees with it: a record written
    by an older revision, or applied from one, must not mark either row."""
    facts_root, st, _ = world
    _write_facts(facts_root, "Claude Code", "update", [
        {"fact": _LIVE_PIN_OLDER, "created_at": _days_ago(1), "confidence": 0.9},
        {"fact": _LIVE_PIN_NEWER, "created_at": _days_ago(0), "confidence": 0.9},
    ])
    _reindex(st, facts_root)
    hand_built = {
        "entity": "Claude Code", "category": "update", "kind": "superseded",
        "loser_fact": _LIVE_PIN_OLDER, "loser_id": "upda-019",
        "loser_confidence": 0.9, "winner_confidence": 0.9,
        "winner_fact": _LIVE_PIN_NEWER, "winner_id": "upda-024",
        "loser_source_file": "Claude Code/Claude Code-update.md",
        "winner_source_file": "Claude Code/Claude Code-update.md",
        "reason": "opposing_terms:true/false; written 1.0 days later; both facts "
                  "name `metadata.pinned`, so the later write is about that predicate",
    }
    result = fi.apply_action(hand_built, _days_ago(0))
    assert result["expired_count"] == 0, result
    assert result["skipped"], result
    assert "keyword opposition" in result["skipped"], result
    assert "`metadata.pinned`" in result["skipped"], result
    assert _active(st, "Claude Code") == 2, "the write seam expired an agreeing pair"


def test_opposite_values_of_the_same_token_still_plan_one_action(world):
    """Clause 3: only the VALUE differs from clause 1's pair, so the verdict flips.

    Same entity, same token, same gap, same confidence. `metadata.pinned as
    false` against `metadata.pinned as true` is the correction the guard exists
    to take, and it must still be taken: this is the pair the value comparison
    could most easily have destroyed. `test_a_genuine_predicate_admits_the_pair_
    at_both_seams` (`auto_update.gate` disabled→enabled) and
    `test_a_later_fact_naming_the_same_predicate_still_supersedes`
    (`responsiveDenoising` false→true) are the same clause on the two fixtures
    #2078 shipped with."""
    facts_root, st, _ = world
    _write_facts(facts_root, "Claude Code", "update", [
        {"fact": "claude.code reads metadata.pinned as false in extensions.json.",
         "created_at": _days_ago(1), "confidence": 0.9},
        {"fact": "claude.code reads metadata.pinned as true in extensions.json.",
         "created_at": _days_ago(0), "confidence": 0.9},
    ])
    _reindex(st, facts_root)
    plan = fi.plan_entity("Claude Code")
    assert plan["keyword_only_flags"] == [], plan
    assert len(plan["actions"]) == 1, plan
    action = plan["actions"][0]
    assert action["kind"] == "superseded", action
    assert "metadata.pinned" in action["reason"], action
    assert action["loser_fact"].endswith("as false in extensions.json."), action
    result = fi.apply_action(action, _days_ago(0))
    assert result["expired_count"] == 1, result
    assert _active(st, "Claude Code") == 1, "an opposing-value supersession did not apply"


def test_a_pair_withheld_on_agreement_says_what_it_withheld_on(world):
    """Clause 4: the flag's `basis` names the token and the one value.

    The shipped sentence — that neither fact names an identifier-shaped token the
    other also names — is FALSE of this pair, which names `metadata.pinned` in
    both rows and was paired by the detector because of it. A record that
    publishes the wrong reason for its own refusal cannot be reviewed against the
    facts beside it, so the agreement case gets its own sentence and the old one
    stays for the pairs it is true of."""
    facts_root, st, _ = world
    _write_facts(facts_root, "Claude Code", "update", [
        {"fact": _LIVE_PIN_OLDER, "created_at": _days_ago(1), "confidence": 0.9},
        {"fact": _LIVE_PIN_NEWER, "created_at": _days_ago(0), "confidence": 0.9},
    ])
    _reindex(st, facts_root)
    flag = fi.plan_entity("Claude Code")["keyword_only_flags"][0]
    assert flag["entity"] == "Claude Code", flag
    assert flag["trigger"] == "opposing_terms:true/false", flag
    assert flag["older_fact"] == _LIVE_PIN_OLDER, flag
    assert flag["newer_fact"] == _LIVE_PIN_NEWER, flag
    assert "`metadata.pinned` (true)" in flag["basis"], flag
    assert "assert the same value of it" in flag["basis"], flag
    assert "neither fact names" not in flag["basis"], flag


def test_a_pair_sharing_no_token_keeps_the_no_shared_token_basis(world):
    """Clause 4's other half: the original wording is not deleted, it is scoped.

    The live TTS pair names no identifier-shaped token at all, and its basis must
    read exactly the sentence #2078 shipped — otherwise this change would have
    traded one false claim for another, and the #2078 fixtures that quote the
    wording verbatim would have moved."""
    facts_root, st, _ = world
    _write_facts(facts_root, "TTS", "event", [
        {"fact": _LIVE_TTS_OLDER, "created_at": _days_ago(3.4), "confidence": 0.95},
        {"fact": _LIVE_TTS_NEWER, "created_at": _days_ago(0), "confidence": 0.95},
    ])
    _reindex(st, facts_root)
    flag = fi.plan_entity("TTS")["keyword_only_flags"][0]
    assert flag["basis"] == (
        "opposing_terms keyword plus created_at order only; neither fact names an "
        "identifier-shaped predicate token the other also names"), flag


# ── #2366: a token neither fact VALUES is not a supersession basis ────────────
#
# #2310 dropped the co-named token whose asserted value is IDENTICAL on both
# sides and left every other co-naming admitted. One of the shapes it left
# standing is its own false positive: `unparsed on both sides`. The live pair is
# `upda-015` ("the per-extension pin … does not freeze what runs") and `upda-024`
# ("the unattended sweep kept skipping the pinned record"), which co-name
# `metadata.pinned` (both `true`, so #2310 withheld it) and `extensions.json`
# (a file both rows merely mention). With the agreeing token dropped,
# `extensions.json` was the sole surviving witness, and `plan_entity` at HEAD
# c2c18121 planned `upda-015` as superseded — reason "both facts name
# `extensions.json`, so the later write is about that predicate" — expiring a
# behavioural finding on a file name that says nothing about behaviour.
#
# So the value rule is one condition, not a special case: a token counts only
# when BOTH sides yield a non-empty value set and those sets differ. A token
# valued on one side only is the same absence from the other direction, and it
# admits nothing either — which reverses what #2310's docstring and its test
# asserted about that shape.

#: `upda-015`, verbatim from `_pipeline/vault-derived/facts/Claude Code/Claude
#: Code-update.md`, alongside `_LIVE_PIN_NEWER` (`upda-024`) below it. The live
#: gap is 2.93 days (2026-09-29T09:27:50Z and 2026-10-02T10:05:24Z); both rows
#: carry `confidence: 0.9`, so the pair reaches the equal-confidence age branch
#: where #2078's bar is the whole gate. `metadata.pinned` and `extensions.json`
#: are the only tokens it co-names with `upda-024`: the first is `true` in both
#: rows, the second is valued in neither.
_LIVE_UNVALUED_OLDER = ("The per-extension pin on anthropic.claude-code does not "
                        "freeze what runs: with metadata.pinned true in "
                        "extensions.json, VS Code installed 2.1.283 on "
                        "2026-09-29T01:35:44Z — 410 ms after its own 'Auto updating "
                        "outdated extensions' sweep and 77 h 45 min past publication, "
                        "so the pin alone was in the way — and 2.1.284 at 02:41:17Z, "
                        "leaving the running build ahead of the mise-eligible build "
                        "because the gallery has no 24 h hold. The bypass is not "
                        "located; the shipped shouldAutoUpdateExtension returns false "
                        "for pinned extensions, so the path that installed never "
                        "consulted it.")


def test_a_token_named_by_both_but_valued_by_neither_admits_nothing():
    """Clause 1: co-naming a file is not predicating anything about it.

    `extensions.json` is named by both rows and valued by neither, so the pair has
    no assertion in common to be corrected — the only thing the token proves is
    that both facts are about the same extension directory, which the entity
    scoping already knew. It is reported (`unvalued`) rather than planned."""
    from agent_mcp.fact_improvement import _compare_predicates, _shared_predicate

    older = "The pin that governed the sweep is listed in extensions.json."
    newer = "The sweep rewrote its own line in extensions.json afterwards."
    assert _shared_predicate(older, newer) is None
    basis = _compare_predicates(older, newer)
    assert basis.witness is None, basis
    assert basis.agreement == (), basis
    assert basis.unvalued == (("extensions.json", "neither"),), basis


def test_the_live_unvalued_pair_plans_no_expiry_and_says_why(world):
    """Clause 3: `upda-015`/`upda-024` plan nothing, and the flag's `basis` names
    `extensions.json` truthfully.

    Before the fix this pair's only surviving witness was the file both rows
    mention, so the plan expired `upda-015` — a claim about what the pin does NOT
    do — on a token that carries no value on either side. The pair stays a
    contradiction and is reported; the basis says the co-naming is valueless on
    both sides, which is what the texts actually show, and not the #2078 sentence
    that #2310 clause 4 exists to keep off pairs which plainly do co-name
    something.
    """
    facts_root, st, _ = world
    _write_facts(facts_root, "Claude Code", "update", [
        {"fact": _LIVE_UNVALUED_OLDER, "created_at": _days_ago(3), "confidence": 0.9},
        {"fact": _LIVE_PIN_NEWER, "created_at": _days_ago(0), "confidence": 0.9},
    ])
    _reindex(st, facts_root)
    plan = fi.plan_entity("Claude Code")
    assert plan["contradictions"] == 1, plan
    assert plan["actions"] == [], plan
    assert len(plan["keyword_only_flags"]) == 1, plan
    flag = plan["keyword_only_flags"][0]
    assert flag["older_fact"] == _LIVE_UNVALUED_OLDER, flag
    assert "`extensions.json`" in flag["basis"], flag
    assert "neither asserts a value of it" in flag["basis"], flag
    assert "`metadata.pinned` (true)" in flag["basis"], flag
    assert "neither fact names" not in flag["basis"], flag
    assert _active(st, "Claude Code") == 2, "a valueless co-naming was written anyway"


def test_the_write_seam_refuses_the_live_unvalued_pair(world):
    """The same pair at the writer, on its own grounds (#2366's free narrowing).

    `apply_action` asks `_compare_predicates` too, so the seam declines what the
    planner now declines without a second mechanism. The action is assembled by
    hand carrying the two live texts: a record written by an older revision, or
    applied from one, must not mark either row — and its refusal must name the
    file the pair co-names rather than claiming nothing was co-named."""
    facts_root, st, _ = world
    _write_facts(facts_root, "Claude Code", "update", [
        {"fact": _LIVE_UNVALUED_OLDER, "created_at": _days_ago(3), "confidence": 0.9},
        {"fact": _LIVE_PIN_NEWER, "created_at": _days_ago(0), "confidence": 0.9},
    ])
    _reindex(st, facts_root)
    hand_built = {
        "entity": "Claude Code", "category": "update", "kind": "superseded",
        "loser_fact": _LIVE_UNVALUED_OLDER, "loser_id": "upda-015",
        "loser_confidence": 0.9, "winner_confidence": 0.9,
        "winner_fact": _LIVE_PIN_NEWER, "winner_id": "upda-024",
        "loser_source_file": "Claude Code/Claude Code-update.md",
        "winner_source_file": "Claude Code/Claude Code-update.md",
        "reason": "opposing_terms:true/false; written 2.9 days later; both facts "
                  "name `extensions.json`, so the later write is about that predicate",
    }
    result = fi.apply_action(hand_built, _days_ago(0))
    assert result["expired_count"] == 0, result
    assert result["skipped"], result
    assert "keyword opposition" in result["skipped"], result
    assert "`extensions.json`" in result["skipped"], result
    assert "no predicate token named by both facts" not in result["skipped"], result
    assert _active(st, "Claude Code") == 2, "the write seam expired a valueless pair"


def test_a_token_valued_on_one_side_is_flagged_as_valued_on_one_side(world):
    """Clause 2 at the reporting seam: the withheld sentence must not overclaim.

    One row values the field, the other only names it, so there is no shared value
    to report AND no differing value to plan on. The flag says exactly that — not
    the agreement sentence (no value was measured twice) and not the #2078
    sentence (a token IS co-named)."""
    facts_root, st, _ = world
    _write_facts(facts_root, "Claude Code", "update", [
        {"fact": "The sweep reports success while metadata.pinned is set to true.",
         "created_at": _days_ago(5), "confidence": 0.9},
        {"fact": "The sweep reports failure after metadata.pinned was re-read from "
                 "the file on disk.",
         "created_at": _days_ago(0), "confidence": 0.9},
    ])
    _reindex(st, facts_root)
    plan = fi.plan_entity("Claude Code")
    assert plan["actions"] == [], plan
    assert len(plan["keyword_only_flags"]) == 1, plan
    basis = plan["keyword_only_flags"][0]["basis"]
    assert "only one fact asserts a value of `metadata.pinned`" in basis, basis
    assert "assert the same value of it" not in basis, basis
    assert "neither fact names" not in basis, basis


def test_a_genuine_value_flip_still_plans_and_writes_at_both_seams(world):
    """Clause 4: the basis narrowed without silencing the guard.

    The live Kit witness is the shape the guard exists to take — one flag,
    `false` then `true` — so it is re-pinned here at both seams after widening
    the value rule: exactly one `superseded` action naming that token, and
    `apply_action` writing it."""
    facts_root, st, _ = world
    _write_facts(facts_root, "Kit", "state", [
        {"fact": "/rtx/dldenoiser/responsiveDenoising is false in the shipping build.",
         "created_at": _days_ago(4), "confidence": 0.95},
        {"fact": "/rtx/dldenoiser/responsiveDenoising is true in the current build.",
         "created_at": _days_ago(1), "confidence": 0.95},
    ])
    _reindex(st, facts_root)
    plan = fi.plan_entity("Kit")
    assert plan["keyword_only_flags"] == [], plan
    assert len(plan["actions"]) == 1, plan
    action = plan["actions"][0]
    assert action["kind"] == "superseded", action
    assert "both facts name `rtx/dldenoiser/responsivedenoising`" in action["reason"]
    assert "`metadata.pinned`" not in action["reason"], action
    result = fi.apply_action(action, _days_ago(1))
    assert result["expired_count"] == 1, result
    assert _active(st, "Kit") == 1, "a real value flip stopped being written"


def test_planning_and_the_write_seam_refuse_the_entity_name_pair_alike(world):
    """Clause 4: one pair, one verdict, at both seams.

    Before the entity was threaded through, the two could disagree by
    construction: `_shared_predicate(t1, t2)` took only the two texts, so the
    write seam in `apply_action` asked a strictly weaker question than the
    planner. A pair whose only co-naming is the entity's own alias is keyword-
    only at plan time and refused at write time, and the alias it declines on
    comes from the store both seams read."""
    facts_root, st, _ = world
    st.aliases.set("claude.code", "Claude Code", kind="punct", origin="test")
    _write_facts(facts_root, "Claude Code", "update", [
        {"fact": "The claude.code auto-update gate is disabled.",
         "created_at": _days_ago(30), "confidence": 0.95},
        {"fact": "The claude.code auto-update gate is enabled.",
         "created_at": _days_ago(0), "confidence": 0.95},
    ])
    _reindex(st, facts_root)
    plan = fi.plan_entity("Claude Code")
    assert plan["pairs_before"] == 1, plan
    assert plan["actions"] == [], plan
    assert len(plan["keyword_only_flags"]) == 1, plan
    assert plan["keyword_only_flags"][0]["trigger"] == "opposing_terms:enabled/disabled"
    hand_built = {
        "entity": "Claude Code", "category": "update", "kind": "superseded",
        "loser_fact": "The claude.code auto-update gate is disabled.",
        "loser_id": "upda-001", "loser_confidence": 0.95, "winner_confidence": 0.95,
        "winner_fact": "The claude.code auto-update gate is enabled.",
        "winner_id": "upda-002",
        "loser_source_file": "Claude Code/Claude Code-update.md",
        "winner_source_file": "Claude Code/Claude Code-update.md",
        "reason": "opposing_terms:enabled/disabled; written 30.0 days later",
    }
    result = fi.apply_action(hand_built, _days_ago(0))
    assert result["expired_count"] == 0, result
    assert "keyword opposition" in result["skipped"], result
    assert _active(st, "Claude Code") == 2, "the write seam expired a keyword-only pair"


def test_a_genuine_predicate_admits_the_pair_at_both_seams(world):
    """The other direction of clause 4, so the agreement above is not two refusals:
    a pair that names a real predicate about the entity is planned AND written,
    and the `reason` names every token that survives the exclusion."""
    facts_root, st, _ = world
    st.aliases.set("claude.code", "Claude Code", kind="punct", origin="test")
    _write_facts(facts_root, "Claude Code", "update", [
        {"fact": "The claude.code auto_update.gate is disabled in extensions.json.",
         "created_at": _days_ago(30), "confidence": 0.95},
        {"fact": "The claude.code auto_update.gate is enabled in extensions.json.",
         "created_at": _days_ago(0), "confidence": 0.95},
    ])
    _reindex(st, facts_root)
    plan = fi.plan_entity("Claude Code")
    assert plan["keyword_only_flags"] == [], plan
    assert len(plan["actions"]) == 1, plan
    action = plan["actions"][0]
    assert action["kind"] == "superseded", action
    reason = action["reason"]
    # #2366 narrowed this reason by one token: `extensions.json` is co-named by
    # both rows but valued by neither, so it is no longer part of the basis. The
    # field that carries two different values still carries the whole reason, and
    # the pair is still planned AND written.
    assert ("both facts name `auto_update.gate`, so the later write is about "
            "that predicate") in reason, reason
    assert "`claude.code`" not in reason, reason
    assert "`extensions.json`" not in reason, reason
    result = fi.apply_action(action, _days_ago(0))
    assert result["expired_count"] == 1, result
    assert _active(st, "Claude Code") == 1, result


def test_the_live_tts_pair_plans_nothing_and_is_flagged(world):
    """Clause 1 and 2, on the witness the record calls
    `opposing_terms:success/failure`, written 3.4 days later."""
    facts_root, st, _ = world
    _write_facts(facts_root, "TTS", "event", [
        {"fact": _LIVE_TTS_OLDER, "created_at": _days_ago(3.4), "confidence": 0.95},
        {"fact": _LIVE_TTS_NEWER, "created_at": _days_ago(0), "confidence": 0.95},
    ])
    _reindex(st, facts_root)
    plan = fi.plan_entity("TTS")
    # The pair is still a contradiction — the screen found something, and that
    # finding is what is worth reporting. What it is no longer worth is a write.
    assert plan["pairs_before"] == 1, plan
    assert plan["contradictions"] == 1, plan
    assert plan["actions"] == [], plan
    assert len(plan["keyword_only_flags"]) == 1, plan
    flag = plan["keyword_only_flags"][0]
    assert flag["entity"] == "TTS", flag
    assert flag["trigger"] == "opposing_terms:success/failure", flag
    assert flag["older_fact"] == _LIVE_TTS_OLDER, flag
    assert flag["newer_fact"] == _LIVE_TTS_NEWER, flag
    assert _active(st, "TTS") == 2, "a flagged pair must not have been touched"


def test_the_live_kit_pair_against_an_isaac_lab_property_plans_nothing(world):
    """Clause 2, on the witness that paired two unrelated subsystems:
    `opposing_terms:true/false`, the Kit flag against Isaac Lab's `sim.has_gui`,
    written 1.7 days later. Each fact names an identifier; neither names the
    other's, which is what makes the pairing false and what the co-naming test
    is there to catch."""
    facts_root, st, _ = world
    _write_facts(facts_root, "Kit", "event", [
        {"fact": _LIVE_KIT_OLDER, "created_at": _days_ago(1.7), "confidence": 0.95},
        {"fact": _LIVE_KIT_NEWER, "created_at": _days_ago(0), "confidence": 0.95},
    ])
    _reindex(st, facts_root)
    plan = fi.plan_entity("Kit")
    assert plan["pairs_before"] == 1, plan
    assert plan["actions"] == [], plan
    assert len(plan["keyword_only_flags"]) == 1, plan
    flag = plan["keyword_only_flags"][0]
    assert flag["trigger"] == "opposing_terms:true/false", flag
    assert flag["older_fact"] == _LIVE_KIT_OLDER, flag
    assert flag["newer_fact"] == _LIVE_KIT_NEWER, flag
    assert _active(st, "Kit") == 2


def test_a_later_fact_naming_the_same_predicate_still_supersedes(world):
    """Clause 3: the age path narrowed, not deleted. Two rows on ONE flag, the
    later one 3 days newer, both at 0.95 — a real supersession of exactly the
    shape the live Kit witness has, minus the second subsystem. The write seam is
    in here too: `apply_action` may not refuse what the planner just planned."""
    facts_root, st, _ = world
    _write_facts(facts_root, "Kit", "state", [
        {"fact": "/rtx/dldenoiser/responsiveDenoising is false in the shipping build.",
         "created_at": _days_ago(4), "confidence": 0.95},
        {"fact": "/rtx/dldenoiser/responsiveDenoising is true in the current build.",
         "created_at": _days_ago(1), "confidence": 0.95},
    ])
    _reindex(st, facts_root)
    plan = fi.plan_entity("Kit")
    assert plan["keyword_only_flags"] == [], plan
    assert len(plan["actions"]) == 1, plan
    action = plan["actions"][0]
    assert action["kind"] == "superseded", action
    assert action["loser_fact"].startswith("/rtx/dldenoiser/responsiveDenoising is false")
    assert action["winner_fact"].startswith("/rtx/dldenoiser/responsiveDenoising is true")
    # The basis is in the reason beside the trigger (#701's rule that an
    # admitted action names what admitted it, now covering the non-lexical half
    # of the basis too).
    assert "rtx/dldenoiser/responsiveDenoising" in action["reason"], action
    rec = fi.run_improvement(apply=True, entities=["Kit"], record=False)
    assert rec["actions_taken"] == 1, rec["per_entity"]
    assert _active(st, "Kit") == 1, "the same-predicate supersession did not apply"


def test_the_run_record_reports_the_flagged_pairs_beside_the_pair_count(world):
    """Clause 1's reporting half: the withheld class is a number the record can
    be asked for, in the same field group as the denominator it is a subset of.
    Without it `actions_planned: 0` cannot tell a clean tree from a tree whose
    every pair rested on keyword-plus-write-order alone — the #1348 and #1941
    lesson, one refusal later."""
    facts_root, st, _ = world
    _write_facts(facts_root, "TTS", "event", [
        {"fact": _LIVE_TTS_OLDER, "created_at": _days_ago(3.4), "confidence": 0.95},
        {"fact": _LIVE_TTS_NEWER, "created_at": _days_ago(0), "confidence": 0.95},
    ])
    _reindex(st, facts_root)
    rec = fi.run_improvement(sources=("drift",), days=3)
    assert rec["actions_planned"] == 0, rec["per_entity"]
    assert rec["pairs_before"] == 1, rec["pairs_before"]
    assert len(rec["keyword_only_flags"]) == 1, rec["keyword_only_flags"]
    assert rec["keyword_only_flags"][0]["older_fact"] == _LIVE_TTS_OLDER
    per_entity = rec["per_entity"][0]
    assert per_entity["entity"] == "TTS", per_entity
    assert per_entity["pairs_before"] == 1, per_entity
    assert [f["older_fact"] for f in per_entity["keyword_only_flags"]] == [_LIVE_TTS_OLDER]
    on_disk = _persisted_record(rec)
    assert len(on_disk["keyword_only_flags"]) == 1, on_disk["keyword_only_flags"]


# ── 2f. #4490: the confidence branch asks the SAME basis question ────────────
#
# #2078 put the identifier-shaped-predicate basis on the equal-confidence branch
# and left the confidence branch gating on the gap, `shared_lineage` and
# `_unattributed_winner` alone — all three of them properties of the two NUMBERS
# and of where the rows came from, none of them asking whether the two rows are
# about one named thing. The witness is the 2026-11-21 dry run
# (`_pipeline/improvement/20261121-220045-dryrun.json`, git_head 91ce4b04): entity
# `Anomaly Detection`, 22 facts scanned, 17 contradiction pairs, 3 lineage pairs,
# and the ONLY planned action of the whole 40-entity run —
#
#   stat-017  conf 0.85  created 2026-11-01  projects/lloyd/channel-eval/ai-engineer.md
#     "Anomaly detection flags structural deviations like skipped or late steps in
#      runs reporting success."
#   stat-001  conf 0.95  created 2026-09-23  knowledge/ai/streaming-mcp-real-time-
#      agent-monitoring.md
#     "Anomaly detection in Streaming MCP uses a 30% failure threshold in a
#      100-event sliding window."
#
# A gap of exactly `MIN_CONFIDENCE_GAP`, two different subsystems, two different
# documents, and both sentences true at once — the only link is the words
# success/failure, which is the same false-witness class #2078 was filed from.
# `_shared_predicate` of those two texts is None. `shared_lineage` could not veto
# it precisely BECAUSE the rows came from different documents, so the veto admitted
# the cross-subsystem coincidence and spent itself on the same-document
# re-extractions (830 of 873 pairs that run). And `stat-017` was the newest of ten
# corroborated copies of one claim, so the expiry removed a corroborated claim's
# latest copy in favour of another system's threshold.
#
# A guard on only one of two surfaces is not a guard, and this class had TWO open
# surfaces: the planner's confidence branch, and the write seam, which ended its
# basis call with `if not is_confidence else None`. The five nodes below pin the
# item's five acceptance clauses — the withhold (clause 1), the report (2), the
# class still firing on a real basis (3), the seam (4), and one decline counted
# under one cause only (5).

_ANOM_WINNER = ("Anomaly detection in Streaming MCP uses a 30% failure threshold "
                "in a 100-event sliding window.")
_ANOM_LOSER = ("Anomaly detection flags structural deviations like skipped or late "
               "steps in runs reporting success.")
_ANOM_WINNER_SOURCE = ("knowledge/ai/streaming-mcp-real-time-agent-monitoring.md")
_ANOM_LOSER_SOURCE = "projects/lloyd/channel-eval/ai-engineer.md"


def _anomaly_detection(facts_root):
    """The item's witness pair, verbatim, at the confidences and ages it names."""
    _write_facts(facts_root, "Anomaly Detection", "state", [
        {"fact": _ANOM_WINNER, "created_at": _days_ago(59), "confidence": 0.95,
         "source_doc": _ANOM_WINNER_SOURCE},
        {"fact": _ANOM_LOSER, "created_at": _days_ago(20), "confidence": 0.85,
         "source_doc": _ANOM_LOSER_SOURCE},
    ])


def test_the_confidence_branch_withholds_a_basis_less_pair_at_a_full_gap(world):
    """Clause 1: `plan_entity` yields no action of ANY kind for the item's
    opposing-terms pair — 0.85 against 0.95, a gap of exactly
    `MIN_CONFIDENCE_GAP`, no identifier-shaped predicate token that both facts
    value differently.

    Every guard the branch had before this change still passes: the gap clears the
    floor, the two `source_doc`s differ so `shared_lineage` (#1941) cannot veto,
    and the winner carries a `source_doc` so `_unattributed_winner` (#1348) cannot
    veto. Before #4490 those three passes WERE the whole decision, and the plan
    contained one action; the dry run's `actions_planned` for this entity was 1,
    and it was the only planned action of that run.

    Asserted through `apply=True` as well as in plan mode: a withheld pair that
    plans nothing but still gets written by the caller is the same defect one seam
    over, and `_active` is the read that cannot be argued with."""
    from agent_mcp import facts as facts_mod
    from agent_mcp.fact_improvement import MIN_CONFIDENCE_GAP, REQUIRE_OPPOSING_TERMS
    assert REQUIRE_OPPOSING_TERMS is True, \
        "with the screen off the detector's own pairing no longer implies any opposition"
    assert facts_mod._opposing_reason(_ANOM_LOSER.lower(), _ANOM_WINNER.lower()) == \
        "opposing_terms:success/failure"
    assert fi._shared_predicate(_ANOM_LOSER, _ANOM_WINNER, "Anomaly Detection") is None
    assert round(0.95 - 0.85, 10) == pytest.approx(MIN_CONFIDENCE_GAP), \
        "the witness is a gap of exactly the floor, not above it"
    facts_root, st, _ = world
    _anomaly_detection(facts_root)
    _reindex(st, facts_root)
    plan = fi.plan_entity("Anomaly Detection")
    assert plan["contradictions"] >= 1, plan
    assert plan["actions"] == [], plan
    plan_rec = fi.run_improvement(entities=["Anomaly Detection"])
    assert plan_rec["actions_planned"] == 0, plan_rec["per_entity"]
    assert plan_rec["actions_taken"] == 0, plan_rec
    applied = fi.run_improvement(apply=True, entities=["Anomaly Detection"])
    assert applied["actions_planned"] == 0 and applied["actions_taken"] == 0, applied
    assert applied["before_active"] == applied["after_active"] == 2, applied
    assert _active(st, "Anomaly Detection") == 2, "an unplanned expiry reached the facts"


def test_a_withheld_confidence_pair_is_reported_with_its_trigger_and_basis(world):
    """Clause 2: the withheld pair is in the entity's withhold report and in the
    run record's aggregate, carrying its `opposing_terms:success/failure` trigger
    and a basis sentence naming why nothing stood under the confidence gap.

    `_keyword_only_age_flags` used to open with `if conf1 != conf2: continue`, so
    this class could never be named by the one report whose job is to name
    withheld expiries — the record showed `actions_planned: 1` and
    `keyword_only_flags: []` for the same entity, which reads as a night with
    nothing questionable in it.

    The entry names the low-confidence and high-confidence rows, NOT
    `older_fact`/`newer_fact`: `stat-017` is the NEWER row of this pair and the
    LOWER of its confidences, so writing it into `older_fact` would publish a
    falsehood about its clock — the defect #2310 clause 4 exists to prevent. And
    the reporter is called directly on the pair it ships, so the flag cannot be
    assembled by the plan that counts it."""
    from agent_mcp.fact_improvement import _keyword_only_age_flags
    facts_root, st, _ = world
    _anomaly_detection(facts_root)
    _reindex(st, facts_root)
    plan = fi.plan_entity("Anomaly Detection")
    assert plan["actions"] == [], plan
    assert len(plan["keyword_only_flags"]) == 1, plan["keyword_only_flags"]
    flag = plan["keyword_only_flags"][0]
    assert flag["entity"] == "Anomaly Detection", flag
    assert flag["trigger"] == "opposing_terms:success/failure", flag
    assert "opposing_terms keyword plus a confidence gap only" in flag["basis"], flag
    assert ("neither fact names an identifier-shaped predicate token the other "
            "also names") in flag["basis"], flag
    assert flag["lower_confidence_fact"] == _ANOM_LOSER, flag
    assert flag["lower_confidence"] == 0.85, flag
    assert flag["higher_confidence_fact"] == _ANOM_WINNER, flag
    assert flag["higher_confidence"] == 0.95, flag
    assert "older_fact" not in flag and "newer_fact" not in flag, flag

    # Same function, shipped form, the pair assembled the way the detector ships
    # it: the reporter's output IS the plan's entry, not a parallel account.
    pair = {"fact1": {"fact": _ANOM_LOSER, "confidence": 0.85,
                      "created_at": _days_ago(20), "source_doc": _ANOM_LOSER_SOURCE},
            "fact2": {"fact": _ANOM_WINNER, "confidence": 0.95,
                      "created_at": _days_ago(59), "source_doc": _ANOM_WINNER_SOURCE},
            "reason": "opposing_terms:success/failure"}
    assert _keyword_only_age_flags("Anomaly Detection", [pair]) == [flag]

    rec = fi.run_improvement(entities=["Anomaly Detection"])
    assert rec["actions_planned"] == 0, rec
    assert [f["entity"] for f in rec["keyword_only_flags"]] == ["Anomaly Detection"], \
        rec["keyword_only_flags"]
    assert [f["trigger"] for f in rec["keyword_only_flags"]] == \
        ["opposing_terms:success/failure"], rec["keyword_only_flags"]
    assert rec["per_entity"][0]["keyword_only_flags"] == [flag], rec["per_entity"][0]
    assert _persisted_record(rec)["keyword_only_flags"] == [flag]


def test_the_equal_confidence_report_is_unchanged_by_the_confidence_arm(world):
    """Clause 2's other half: the equal-confidence entries in that report are
    unchanged — same keys, same `older_fact`/`newer_fact` naming, same byte-for-
    byte `basis` sentence.

    The withhold reporter's first filter used to be `confidence1 != confidence2 →
    skip`, so every entry it ever shipped came from the age branch; relaxing that
    filter may only ADD entries, never re-word or re-key an existing one. This
    runs the shipped age fixture through both the plan and the reporter."""
    facts_root, st, _ = world
    _write_facts(facts_root, "TTS", "event", [
        {"fact": _LIVE_TTS_OLDER, "created_at": _days_ago(3.4), "confidence": 0.95},
        {"fact": _LIVE_TTS_NEWER, "created_at": _days_ago(0), "confidence": 0.95},
    ])
    _reindex(st, facts_root)
    plan = fi.plan_entity("TTS")
    assert plan["actions"] == [], plan
    assert len(plan["keyword_only_flags"]) == 1, plan["keyword_only_flags"]
    flag = plan["keyword_only_flags"][0]
    assert flag["trigger"] == "opposing_terms:success/failure", flag
    assert flag["older_fact"] == _LIVE_TTS_OLDER, flag
    assert flag["newer_fact"] == _LIVE_TTS_NEWER, flag
    assert flag["basis"] == ("opposing_terms keyword plus created_at order only; "
                             "neither fact names an identifier-shaped predicate "
                             "token the other also names"), flag
    assert "lower_confidence_fact" not in flag and "higher_confidence_fact" not in flag, flag
    assert flag["older_created_at"] and flag["newer_created_at"], flag


def test_the_write_seam_refuses_a_confidence_record_with_no_basis(world):
    """Clause 4, the surface: a `kind: "confidence"` record whose only basis is the
    gap is refused by the write seam, exactly as a `superseded` record is.

    Until #4490 the seam's basis call ended `if not is_confidence else None`, so
    this record wrote — the planner's guard could be bypassed by whoever assembled
    the dict, which is the shape of a record written by an older revision and
    hand-applied later. The pair here is the item's own `Anomaly Detection`
    witness, both rows on disk, at the confidences the dry run recorded: the
    planner declines it (the clause-1 node above), so the ONLY route from those
    two rows to an `invalid_at` mark is this seam. The same shape was open for
    #2078, #2310, #2366 and #1941 — every one of them a superseded-basis round
    that left the confidence kind passing straight through.

    A `skipped` refusal, not an error — the caller's loop reads a skip as "took
    none of these", and the #1255 invariant (a reported count equals the marks it
    wrote) is what that reading rests on."""
    facts_root, st, _ = world
    _anomaly_detection(facts_root)
    _reindex(st, facts_root)
    assert fi.plan_entity("Anomaly Detection")["actions"] == [], \
        "the pair must still be unactionable, or the seam below is not the only guard"
    hand_built = {
        "entity": "Anomaly Detection", "category": "state", "kind": "confidence",
        "loser_fact": _ANOM_LOSER, "loser_id": "stat-002",
        "loser_confidence": 0.85, "winner_confidence": 0.95,
        "winner_fact": _ANOM_WINNER, "winner_id": "stat-001",
        "loser_source_file": "Anomaly Detection/Anomaly Detection-state.md",
        "winner_source_file": "Anomaly Detection/Anomaly Detection-state.md",
        "reason": "opposing_terms:success/failure; confidence 0.85 < 0.95",
    }
    state_file = facts_root / "Anomaly Detection" / "Anomaly Detection-state.md"
    before = state_file.read_text(encoding="utf-8")
    assert "invalid_at: null" in before, before
    result = fi.apply_action(hand_built, _days_ago(0))
    assert result["expired_count"] == 0, result
    assert "confidence basis" in result["skipped"], result
    assert "keyword opposition" in result["skipped"], result
    assert "no predicate token named by both facts" in result["skipped"], result
    assert result["traces_written"] == 0, result
    assert state_file.read_text(encoding="utf-8") == before, \
        "the seam wrote a gap-only confidence record"
    assert _active(st, "Anomaly Detection") == 2, result


def test_the_write_seam_writes_a_confidence_record_that_has_a_basis(world):
    """Clause 4's other arm, so the seam above is not a second refusal that reads
    as a guard: on the same tree, with the same `kind`, the same files and the
    same two confidences, an action whose facts DO co-name one identifier-shaped
    predicate token and value it differently is written.

    The ONLY difference between this node and the refusal above is the wording
    inside the parentheses, and the test below reaches the writer through this
    planner rather than by hand — so the seam and the planner agree in both
    directions, which is what "all three surfaces ask exactly that one question"
    has to mean before it can be said again."""
    facts_root, st, _ = world
    _write_facts(facts_root, "Indexer", "state", [
        {"fact": "The indexer is disabled (lloyd.indexer disabled).",
         "created_at": _days_ago(30), "confidence": 0.4, "source_doc": "a.md"},
        {"fact": "The indexer is enabled (lloyd.indexer enabled).",
         "created_at": _days_ago(3), "confidence": 0.9, "source_doc": "b.md"},
    ])
    _reindex(st, facts_root)
    plan = fi.plan_entity("Indexer")
    assert len(plan["actions"]) == 1, plan
    assert plan["actions"][0]["kind"] == "confidence", plan
    assert plan["keyword_only_flags"] == [], plan
    assert _active(st, "Indexer") == 2
    result = fi.apply_action(plan["actions"][0], _days_ago(0))
    assert result["expired_count"] == 1, result
    assert _active(st, "Indexer") == 1, "a confidence action with a basis did not write"


def test_a_floor_lineage_or_attribution_decline_is_not_a_withheld_basis(world):
    """Clause 5: one decline, one cause. A pair declined for a sub-floor gap, a
    `shared_lineage` pair, and an `_unattributed_winner` pair each produce no
    action AND are not added to the withhold report.

    Each fixture below is deliberately basis-less — no token, or a token with no
    value on either side — so were the withhold reporter to sweep up every
    unequal-confidence pair it sees, it would report all three and the same
    decline would be counted twice, once under its real cause and once under the
    basis. The withhold arm is LAST in the planner's order and mirrored in the
    reporter's, and these are the three refusals that come before it.

    The three entities go in one run so the aggregate is tested too: a per-entity
    empty list that reappears as a populated run-level list would be the same bug
    at the other end."""
    facts_root, st, _ = world
    # (a) the floor. 0.9 against 0.85 is a 0.05 gap, under MIN_CONFIDENCE_GAP.
    _write_facts(facts_root, "Subfloor", "state", [
        {"fact": "The gate is enabled.", "created_at": _days_ago(20), "confidence": 0.9},
        {"fact": "The gate is disabled.", "created_at": _days_ago(10), "confidence": 0.85},
    ])
    # (b) shared lineage, at exactly the floor, from one document and one moment —
    # the item's point that the veto's ABSENCE admits the cross-subsystem pair, so
    # where it is present it stays the cause of the decline.
    _write_facts(facts_root, "Lineageonly", "state", [
        {"fact": "QMD reranking is working.", "source_doc": "one.md",
         "created_at": _days_ago(40), "confidence": 0.85},
        {"fact": "QMD reranking is broken.", "source_doc": "one.md",
         "created_at": _days_ago(40), "confidence": 0.95},
    ])
    # (c) the unattributed winner — the #1348 shape, `OMIT` on both evidence
    # fields of the 1.0 row, which is the only way this fixture can write the
    # keyless row the live corpus is mostly made of.
    _write_facts(facts_root, "Attributed", "state", [
        {"fact": "QMD reranking is working.", "confidence": 1.0,
         "created_at": OMIT, "source_doc": OMIT},
        {"fact": "QMD reranking is broken.", "created_at": _days_ago(2),
         "confidence": 0.7},
    ])
    _reindex(st, facts_root)
    for entity in ("Subfloor", "Lineageonly", "Attributed"):
        plan = fi.plan_entity(entity)
        assert plan["contradictions"] >= 1, plan
        assert plan["actions"] == [], (entity, plan["actions"])
        assert plan["keyword_only_flags"] == [], (
            entity, "one decline counted under two causes", plan["keyword_only_flags"])
    rec = fi.run_improvement()
    assert rec["actions_planned"] == 0 and rec["actions_taken"] == 0, rec
    assert rec["keyword_only_flags"] == [], rec["keyword_only_flags"]
    assert _active(st, "Subfloor") == 2 and _active(st, "Lineageonly") == 2 \
        and _active(st, "Attributed") == 2


def test_the_opposing_terms_screen_still_classifies_and_still_admits_confidence(world):
    """Clause 4: the narrowing is in the branch, not in the screen. The whole-word
    classifier still fires on `enabled` against `disabled`, and the pair it
    classifies still reaches the confidence basis at a gap of 0.3 — and the flag
    list stays empty for it because this pair ANSWERS the basis question: the two
    rows co-name `lloyd.gate.autoupdate` and value it `enabled` against `disabled`.

    That token is not decoration. This node used to run on the bare pair and call
    the empty flag list "a pair with a confidence basis was never asking the age
    question", which #4490 showed was a rationalisation — the age branch was not
    the only branch with a basis, and a bare keyword pair at a 0.3 gap is now
    withheld and REPORTED. The classifier assertions below stay on the bare
    strings, because they are about the screen; the fixture carries the value
    words, because it is about the basis. `MIN_CONFIDENCE_GAP` is #701's, and the
    confidence nodes above and beside this one are that floor's own guards."""
    from agent_mcp import facts as facts_mod
    from agent_mcp.fact_improvement import REQUIRE_OPPOSING_TERMS
    assert REQUIRE_OPPOSING_TERMS is True
    assert facts_mod._opposing_reason(
        "The gate is enabled.", "The gate is disabled.") == "opposing_terms:enabled/disabled"
    assert facts_mod._opposing_reason(
        "A redeployed container.", "He re-enabled the sync.") is None
    facts_root, st, _ = world
    _write_facts(facts_root, "Gate", "state", [
        {"fact": "The gate is enabled (lloyd.gate.autoupdate enabled).",
         "created_at": _days_ago(30), "confidence": 0.9},
        {"fact": "The gate is disabled (lloyd.gate.autoupdate disabled).",
         "created_at": _days_ago(2), "confidence": 0.6},
    ])
    _reindex(st, facts_root)
    plan = fi.plan_entity("Gate")
    assert len(plan["actions"]) == 1, plan
    assert plan["actions"][0]["kind"] == "confidence", plan
    assert plan["actions"][0]["loser_fact"] == \
        "The gate is disabled (lloyd.gate.autoupdate disabled).", plan
    assert plan["keyword_only_flags"] == [], plan


def test_an_assembled_superseded_action_with_no_shared_predicate_is_refused(world):
    """Clause 5's apply seam: the write path refuses a superseded action whose
    only basis is keyword opposition plus write order, even one that did not come
    from this planner — an action dict assembled by hand, or a record written by
    an older revision and applied later. A `skipped` refusal, not an error: the
    caller's loop reads a skip as "took none of these", and the #1255 invariant
    (a reported count equals the marks it wrote) is what that reading rests on."""
    facts_root, st, _ = world
    _write_facts(facts_root, "TTS", "event", [
        {"fact": _LIVE_TTS_OLDER, "created_at": _days_ago(3.4), "confidence": 0.95},
        {"fact": _LIVE_TTS_NEWER, "created_at": _days_ago(0), "confidence": 0.95},
    ])
    _reindex(st, facts_root)
    plan = fi.plan_entity("TTS")
    assert plan["actions"] == [], plan
    hand_built = {
        "entity": "TTS", "category": "event",
        "kind": "superseded",
        "loser_fact": _LIVE_TTS_OLDER, "loser_id": "evnt-001",
        "loser_confidence": 0.95, "winner_confidence": 0.95,
        "winner_fact": _LIVE_TTS_NEWER, "winner_id": "evnt-002",
        "loser_source_file": "TTS/TTS-event.md", "winner_source_file": "TTS/TTS-event.md",
        "reason": "opposing_terms:success/failure; written 3.4 days later",
    }
    result = fi.apply_action(hand_built, _days_ago(0))
    assert result["expired_count"] == 0, result
    assert "keyword opposition" in result["skipped"], result
    assert result["traces_written"] == 0, result
    assert _active(st, "TTS") == 2, "the write seam expired a keyword-only pair"

# ── 2b. #701: what may authorise an expiry, and what a reviewer can see ──────
#
# `REQUIRE_OPPOSING_TERMS` is the only gate between a detected pair and a
# planned expiry, and until #701 the confidence basis beneath it was "the two
# numbers differ". The 2026-09-15 nightly board shows what that cost: of 215
# pairs scanned, the 2 that reached `opposing_terms` both became actions, both
# were false positives, and neither action's `reason` said which pair had fired
# — `plan_entity` dropped the detector's classification and rebuilt its own
# sentence. So now: an admitted action names its trigger, and a confidence
# difference smaller than MIN_CONFIDENCE_GAP condemns nothing.

def test_every_admitted_action_names_the_opposing_pair_that_admitted_it(world):
    """Both bases, one entity. The confidence action and the superseded action
    each open with the detector's own classification of its pair, so a reviewer
    reading a run record sees `opposing_terms:enabled/disabled` or
    `opposing_terms:true/false` and can reject that pair — not merely the
    loser's text.

    The superseded pair's trigger reads as `true/false` rather than the
    `working/broken` this node was written asserting, because #2366 requires the
    co-named token to be VALUED on both sides before a pair is planned at all,
    and `_OPPOSING_PAIRS` is matched in list order: `("true", "false")` sits
    above `("working", "broken")`, so the value words the fixture had to gain
    became the classification the reason names. Two actions, two different
    classifications, which is what this node is about."""
    facts_root, st, _ = world
    # `lloyd.gate.autoupdate` valued `enabled` against `disabled`: the confidence
    # pair needs a basis to be planned at all since #4490, and these value words
    # are the same words the prose already carries, so the classification this
    # node is about stays `enabled/disabled` — the pair's own trigger, not a
    # second keyword the fixture had to invent.
    _write_facts(facts_root, "Trig", "state", [
        {"fact": "The gate is enabled (lloyd.gate.autoupdate enabled).",
         "confidence": 0.9, "created_at": _days_ago(2)},
        {"fact": "The gate is disabled (lloyd.gate.autoupdate disabled).",
         "confidence": 0.3, "created_at": _days_ago(30)},
    ])
    _write_facts(facts_root, "Trig", "usage", [
        {"fact": "The build is working (build.lloyd.ci true).", "confidence": 0.9, "created_at": _days_ago(30)},
        {"fact": "The build is broken (build.lloyd.ci false).", "confidence": 0.9, "created_at": _days_ago(2)},
    ])
    _reindex(st, facts_root)
    plan = fi.plan_entity("Trig")
    assert len(plan["actions"]) == 2, plan["actions"]
    by_kind = {a["kind"]: a for a in plan["actions"]}
    assert sorted(by_kind) == ["confidence", "superseded"], by_kind
    assert by_kind["confidence"]["reason"].startswith(
        "opposing_terms:enabled/disabled;"), by_kind["confidence"]["reason"]
    assert by_kind["confidence"]["loser_fact"] == \
        "The gate is disabled (lloyd.gate.autoupdate disabled)."
    assert by_kind["superseded"]["reason"].startswith(
        "opposing_terms:true/false;"), by_kind["superseded"]["reason"]


def test_a_confidence_gap_below_the_floor_is_reported_not_condemned(world):
    """The 2026-09-15 class, rebuilt with whole-word terms so that nothing but
    the gap can save it: 0.95 against 0.9 on a success-rate claim and a
    failure-cause claim — two compatible facts, one naming a rate, one naming a
    cause. MIN_CONFIDENCE_GAP is 0.1, so a 0.05 gap is not evidence and no
    action is planned."""
    facts_root, st, _ = world
    _write_facts(facts_root, "Subgap", "state", [
        {"fact": "ALFWorld reached a 43% success rate on the tasks.",
         "confidence": 0.95, "created_at": _days_ago(20)},
        {"fact": "ALFWorld task failure is a rate the harness moves, not a "
                 "property of the model.", "confidence": 0.9, "created_at": _days_ago(10)},
    ])
    _reindex(st, facts_root)
    plan = fi.plan_entity("Subgap")
    assert plan["contradictions"] == 1, plan["contradictions"]
    assert plan["actions"] == [], plan["actions"]
    # Declining for the floor is not the same as calling the pair a
    # near-duplicate. The detector classified it as an opposition; the figure
    # that reports that is the classification, not what this loop chose to do.
    assert plan["near_duplicates"] == 0, plan["near_duplicates"]
    assert _active(st) == 2


def test_the_confidence_floor_admits_a_gap_of_exactly_its_value(world):
    """The floor is `gap >= MIN_CONFIDENCE_GAP`, not `>`. The 2026-09-15
    working/broken hit had 0.9 against 1.0 — exactly the floor — so it stays
    admissible, and that is deliberate: whether it should be is the scope
    ruling on the item, which no threshold answers.

    `lloyd.alfworld.success_reporting` valued `enabled` against `disabled` is what
    lets this pair reach the floor at all: since #4490 a pair with no co-named,
    differently-valued predicate is withheld before the gap is the question, and
    this node is about the gap's boundary, so its fixture has to be a pair the
    planner is allowed to consider. The two facts still carry no shared token in
    their prose — the value words are the whole basis, which is the shape the
    shipped `_extract_value` recognises.

    Because `_OPPOSING_PAIRS` is matched in list order, those value words are also
    what the classifier now reports: `enabled/disabled` sits above
    `success/failure`, so the trigger reads `opposing_terms:enabled/disabled`
    where this node once asserted `success/failure`. Same pair, same firing, one
    more pair of opposing words in the text — the precedent is the `Trig` node's
    note on #2366 doing exactly this to `working/broken`."""
    facts_root, st, _ = world
    _write_facts(facts_root, "Floor", "state", [
        {"fact": "ALFWorld reached a 43% success rate on the tasks "
                 "(lloyd.alfworld.success_reporting enabled).",
         "confidence": 1.0, "created_at": _days_ago(20)},
        {"fact": "ALFWorld task failure is a rate the harness moves, not a "
                 "property of the model (lloyd.alfworld.success_reporting disabled).",
         "confidence": 0.9, "created_at": _days_ago(10)},
    ])
    _reindex(st, facts_root)
    plan = fi.plan_entity("Floor")
    assert len(plan["actions"]) == 1, plan["actions"]
    action = plan["actions"][0]
    assert action["kind"] == "confidence"
    assert action["loser_fact"].startswith("ALFWorld task failure"), action
    assert action["reason"].startswith("opposing_terms:enabled/disabled;"), action["reason"]


def test_the_equal_confidence_age_basis_is_unmoved_by_the_floor(world):
    """MIN_CONFIDENCE_GAP bounds the CONFIDENCE basis only. An equal-confidence
    pair has a gap of 0.0 — below any floor — and its own basis is write order
    plus the predicate BOTH rows name, so a 28-day gap still plans a
    `superseded` expiry. #2078 narrowed that basis to pairs co-naming one
    identifier (`build.lloyd.ci` here) and did not move the floor: a pair of
    whole-word opposing terms still reaches this branch through
    `REQUIRE_OPPOSING_TERMS`, and only the basis is in question."""
    facts_root, st, _ = world
    _write_facts(facts_root, "Ageway", "state", [
        {"fact": "The build is working (build.lloyd.ci true).", "confidence": 0.9, "created_at": _days_ago(30)},
        {"fact": "The build is broken (build.lloyd.ci false).", "confidence": 0.9, "created_at": _days_ago(2)},
    ])
    _reindex(st, facts_root)
    plan = fi.plan_entity("Ageway")
    assert len(plan["actions"]) == 1, plan["actions"]
    action = plan["actions"][0]
    assert action["kind"] == "superseded"
    assert action["loser_fact"] == "The build is working (build.lloyd.ci true)."
    assert "created_at" in action["reason"], action["reason"]


# ── 2c. #1348: a bare confidence number may not beat an attributed fact ───────
#
# The 2026-09-21 nightly improve pass (`_pipeline/improvement/
# 20260921-210019-dryrun.json`, and reproducible live through
# `plan_entity('pass@k')` at this round's base) planned ONE action across 40
# entities and 207 contradiction pairs, and the action demoted the right row.
# On `pass@k` the detector paired — both rows read through `app.kg_store`, the
# only reader of the store:
#
#   stat-009  conf 0.9  created_at 2026-09-21T17:50:12.961951+00:00
#             source_doc knowledge/youtube/AI_Engineer/20260820-your-agent-
#                       evolved-your-evals-didnt-ameya-bhatawdekar-braintrust.md
#   fact-001  conf 1.0  created_at NULL  source_doc NULL
#
# `loser, winner = (f2, f1) if c1 > c2 else (f1, f2)` ranked them on the bare
# numbers, so the claim written that afternoon from a named talk note lost to a
# row with no date and no source document on `0.9 < 1.0`. Both rows read
# `provenance='EXTRACTED'`, so the provenance column cannot separate them; the
# two fields that can are `source_doc` and `created_at`, and this module had
# never consulted either — `grep -c source_doc agent_mcp/fact_improvement.py`
# returned 0 and `git log -S'source_doc'` on that file is empty, so the
# condition was never removed, it was never written.
#
# The guard is one-sided and has to stay that way. Measured through the store on
# 2026-09-21: 204,706 of 321,252 active rows (64%) carry neither field, and
# 162,175 of those sit at confidence >= 0.95. A rule barring every unattributed
# row from winning would suppress most of the actions the pass can take; what
# #1348 asks for is narrower — the winner may not be the row with no evidence
# while the loser has some.
#
# The two live claim strings are reused verbatim below, and the third test is
# the control for the first two: same entity, same texts, same confidences, both
# rows attributed → the action fires. So a 0-action result in the first two can
# only come from attribution, never from the pair failing to pair or from
# `MIN_CONFIDENCE_GAP` declining the 0.1 gap.

# Both texts carry `lloyd.passk.equivalence` valued `enabled` against `disabled`.
# The control node below — same texts, both rows attributed, action FIRES — needs
# a pair the planner is allowed to act on, and since #4490 a pair whose only link
# is the keyword opposition is withheld on the confidence branch too. The two
# withhold nodes are declined by attribution, which the planner asks BEFORE the
# basis, so adding the token moves none of them: the control's whole value is that
# a 0-action result in the first two can only come from attribution. The value
# words are `enabled`/`disabled`, which appear nowhere in the prose, so the
# classification the `reason` names stays the pair's own `success/failure`.
_PASSK_UNATTRIBUTED = ("The pass@k metric on a deterministic environment is "
                       "mathematically equivalent to the success rate of a replay "
                       "agent (lloyd.passk.equivalence enabled).")
_PASSK_LOSER = ("A system can appear strong on pass@k but weak on pass^k, "
                "revealing variance as a failure mode (lloyd.passk.equivalence disabled).")
_PASSK_LOSER_SOURCE = ("knowledge/youtube/AI_Engineer/20260820-your-agent-evolved-"
                       "your-evals-didnt-ameya-bhatawdekar-braintrust.md")


def test_an_unattributed_winner_cannot_demote_an_attributed_loser(world):
    """Clause 1: the live shape, and it yields no action.

    The higher-confidence row carries neither `source_doc` nor `created_at`; the
    lower-confidence row carries `created_at` — either field alone is enough,
    which is what "carrying either" means. The pair is a contradiction the
    detector still reports (its count includes it, and the control test below
    proves the same pair is actable), it simply stops being actable: a demotion
    needs evidence on the winning side, and a bare `1.0` is not evidence.
    """
    facts_root, st, _ = world
    _write_facts(facts_root, "pass@k", "state", [
        {"fact": _PASSK_UNATTRIBUTED, "confidence": 1.0,
         "created_at": OMIT, "source_doc": OMIT},
        {"fact": _PASSK_LOSER, "confidence": 0.9, "created_at": _days_ago(1),
         "source_doc": OMIT},
    ])
    _reindex(st, facts_root)
    plan = fi.plan_entity("pass@k")
    assert plan["contradictions"] >= 1, plan
    assert plan["actions"] == [], plan["actions"]


def test_two_unattributed_rows_still_demote_on_confidence_alone(world):
    """Clause 2: the guard is asymmetric, so 64% of the corpus stays actable.

    Both rows lack `source_doc` and `created_at` — nobody can say where either
    came from — and the ordinary confidence basis decides, demoting the lower
    one exactly as it did before #1348. This is the majority shape on the board,
    so a symmetric guard ("no unattributed row ever wins") would have gutted the
    loop's whole output to fix one wrong line: the pass would report 40 entities
    and zero actions every night and look healthy doing it.
    """
    facts_root, st, _ = world
    _write_facts(facts_root, "PassBoth", "state", [
        {"fact": _PASSK_UNATTRIBUTED, "confidence": 1.0,
         "created_at": OMIT, "source_doc": OMIT},
        {"fact": _PASSK_LOSER, "confidence": 0.9, "created_at": OMIT, "source_doc": OMIT},
    ])
    _reindex(st, facts_root)
    plan = fi.plan_entity("PassBoth")
    assert len(plan["actions"]) == 1, plan["actions"]
    action = plan["actions"][0]
    assert action["kind"] == "confidence", action
    assert action["loser_fact"] == _PASSK_LOSER, action
    # `enabled/disabled`, not `success/failure`: the value words #4490's basis
    # requires of the `_PASSK_*` texts sit higher in `_OPPOSING_PAIRS`, so they
    # are what the whole-word classifier reports. The pair and the basis are the
    # node's subject; the trigger label is the detector's own, and #701 only asks
    # that an admitted action NAME its trigger.
    assert action["reason"].startswith("opposing_terms:enabled/disabled;"), action["reason"]


def test_two_attributed_rows_still_demote_on_confidence_alone(world):
    """Clause 3: attribution on both sides leaves the confidence basis untouched.

    The same entity, the same two claim texts and the same 1.0 vs 0.9 gap as the
    test above, with `created_at` restored to both rows — the shape every other
    fixture in this file writes. The demotion fires and the loser is the
    lower-confidence row. This is also the control for
    `test_an_unattributed_winner_cannot_demote_an_attributed_loser`: it shows
    that pair does reach `opposing_terms`, does clear `MIN_CONFIDENCE_GAP`, and
    is declined only by the attribution guard.
    """
    facts_root, st, _ = world
    _write_facts(facts_root, "PassSourced", "state", [
        {"fact": _PASSK_UNATTRIBUTED, "confidence": 1.0, "created_at": _days_ago(20)},
        {"fact": _PASSK_LOSER, "confidence": 0.9, "created_at": _days_ago(1)},
    ])
    _reindex(st, facts_root)
    plan = fi.plan_entity("PassSourced")
    assert len(plan["actions"]) == 1, plan["actions"]
    action = plan["actions"][0]
    assert action["kind"] == "confidence", action
    assert action["loser_fact"] == _PASSK_LOSER, action


def test_the_attribution_guard_reads_a_row_that_omits_the_keys_entirely(world):
    """Clause 4: absent key, not `None` key — and reading it must not raise.

    `plan_entity` judges rows handed back by `_read_facts_cached`, which returns
    the parsed YAML entries verbatim: a fact whose file never carried
    `created_at` or `source_doc` is a dict that has no such key, exactly the
    live `fact-001` row. The first assertion is the positive control that this
    fixture really produced that shape rather than a `None` under the key — a
    guard written `f["created_at"]` would raise `KeyError` here instead of
    planning anything, and a guard written `if "created_at" in f` would answer a
    different question than the one the guard has to answer.

    Here the winner omits both keys and the loser's only evidence is
    `source_doc` — the other half of "carries either", and the half the live
    loser also satisfied.
    """
    facts_root, st, _ = world
    _write_facts(facts_root, "PassKeys", "state", [
        {"fact": _PASSK_UNATTRIBUTED, "confidence": 1.0,
         "created_at": OMIT, "source_doc": OMIT},
        {"fact": _PASSK_LOSER, "confidence": 0.9, "created_at": OMIT,
         "source_doc": _PASSK_LOSER_SOURCE},
    ])
    rows = yaml.safe_load((facts_root / "PassKeys" / "PassKeys-state.md")
                           .read_text(encoding="utf-8").split("---")[1])["facts"]
    winner_row = [r for r in rows if r["fact"] == _PASSK_UNATTRIBUTED][0]
    assert "created_at" not in winner_row and "source_doc" not in winner_row, (
        f"the fixture wrote the keys after all; the live row omits them: "
        f"{sorted(winner_row)}")
    loser_row = [r for r in rows if r["fact"] == _PASSK_LOSER][0]
    assert "created_at" not in loser_row, (
        f"the loser was meant to be attributed by source_doc alone: {sorted(loser_row)}")

    _reindex(st, facts_root)
    plan = fi.plan_entity("PassKeys")          # must not raise KeyError
    assert plan["contradictions"] >= 1, plan
    assert plan["actions"] == [], plan["actions"]


# ── 3. the unified verbs were retired into the tools they wrapped ─────────────
#
# `remember`/`recall`/`forget`/`improve` (#376) were routers layered on top of
# `fact_add`/`vault_recall`/`fact_invalidate`/`run_improvement`, each adding one
# guard. On 2026-09-23 the guards moved into the tools and the verbs went:
# `fact_add` already had the duplicate refusal (#499), `fact_invalidate` took the
# scope refusal and the default date, `recall` was `vault_recall` with a
# default, and the improvement pass is the nightly script's. These pin that the
# guards survived the move.

_RETIRED_VERBS = ("remember", "recall", "forget", "improve")


def test_the_retired_verbs_are_gone_from_the_catalog_and_every_table():
    from agent_mcp import main as M
    from agent_mcp import annotations as A
    names = {t.name for t in asyncio.run(M.list_tools())}
    tables = (A.READ_ONLY | A.DESTRUCTIVE | A.IDEMPOTENT | A.REPEAT_EXPECTED
              | A.PLAN_MODE_ALWAYS_ALLOWED)
    for verb in _RETIRED_VERBS:
        assert verb not in names, verb
        assert verb not in M._dispatch, verb
        assert verb not in tables, verb


def test_fact_add_adds_a_fact_once(world):
    facts_root, st, _ = world
    res = facts._fact_add({"entity": "Bernie", "category": "state",
                           "fact": "Bernie uses a mecanum drive."})
    assert res.get("success") is True, res
    assert _active(st, "Bernie") == 1
    again = facts._fact_add({"entity": "Bernie", "category": "state",
                             "fact": "Bernie uses a mecanum drive."})
    assert again.get("skipped") is True
    assert _active(st, "Bernie") == 1, "fact_add must not duplicate a fact"


def test_fact_invalidate_expires_only_facts_that_match(world):
    facts_root, st, _ = world
    _write_facts(facts_root, "Bernie", "state", [
        {"fact": "Bernie uses a mecanum drive.", "created_at": _days_ago(20)},
        {"fact": "Bernie has a 5-lb Olympic plate mount.", "created_at": _days_ago(20)},
    ])
    _reindex(st, facts_root)
    res = facts._fact_invalidate({"entity": "Bernie", "fact_substring": "mecanum"})
    assert res.get("expired_count") == 1, res
    assert _active(st, "Bernie") == 1


def test_fact_invalidate_refuses_to_blank_an_entity(world):
    """A bare `fact_invalidate(entity=…)` is a blanket expire over every fact
    the entity has. Refused — the guard `forget` carried, now on the tool."""
    facts_root, st, _ = world
    _write_facts(facts_root, "Bernie", "state",
                 [{"fact": "Bernie uses a mecanum drive.", "created_at": _days_ago(20)}])
    _reindex(st, facts_root)
    res = facts._fact_invalidate({"entity": "Bernie", "ended": "2026-09-23"})
    assert res.get("error"), res
    assert res.get("expired_count") == 0
    assert _active(st, "Bernie") == 1


def test_improvement_defaults_to_dry_run(world):
    facts_root, st, _ = world
    _write_facts(facts_root, "TTS", "state", [
        {"fact": "TTS built-in voices are working and returning 200 OK (tts.builtin enabled).",
         "created_at": _days_ago(30)},
        {"fact": "TTS built-in voices are broken and returning 500 errors (tts.builtin disabled).",
         "created_at": _days_ago(2)},
    ])
    _reindex(st, facts_root)
    res = fi.run_improvement(sources=("drift",), days=3)
    assert res["apply"] is False and res["actions_taken"] == 0
    assert _active(st) == 2


def test_an_applied_improvement_records_what_it_acted_on(world):
    """The file that lands in `_pipeline/improvement/` has to say which store
    it deleted from, or the one entry point that can delete facts is the one
    whose record cannot."""
    facts_root, st, _ = world
    _write_facts(facts_root, "TTS", "state", [
        {"fact": "TTS built-in voices are working and returning 200 OK (tts.builtin enabled).",
         "created_at": _days_ago(30)},
        {"fact": "TTS built-in voices are broken and returning 500 errors (tts.builtin disabled).",
         "created_at": _days_ago(2)},
    ])
    _reindex(st, facts_root)
    res = fi.run_improvement(sources=("drift",), days=3, apply=True)
    assert res["actions_taken"] == 1 and _active(st) == 1
    on_disk = _persisted_record(res)
    assert on_disk["apply"] is True
    assert on_disk["facts_root"] == str(facts_root)
    assert on_disk["kg_db"] == str(st.path)
    assert re.fullmatch(r"[0-9a-f]{40}", on_disk["git_head"]), on_disk["git_head"]
    assert on_disk["isolated"] is True


# ── 4. the schedule half: a consumer nobody dispatches is dead text ───────────
#
# Everything above is reachable-but-unrunnable until something calls it on a
# schedule. That is not a hypothetical here: the 09-08 attempt at this item
# landed the *vault* half (autonomy task #84 + the `fact-improvement` skill)
# and aborted the code half, so the vault spent a day naming a script that did
# not exist — and #463 is the same failure class one level up, a consolidation
# pass described everywhere that runs nowhere.

_AUTONOMY_DIR = Path.home() / "obsidian" / "autonomy"
_SKILL_PATH = Path.home() / "obsidian" / "skills" / "fact-improvement" / "SKILL.md"
_SCRIPT_PATH = ROOT / "scripts" / "memory" / "fact-improvement.py"


def _improvement_tasks() -> list[tuple[Path, dict]]:
    """Autonomy tasks whose `skill_name` is the fact-improvement pass."""
    if not _AUTONOMY_DIR.is_dir():
        pytest.skip("no vault on this box; the schedule lives in the vault")
    found = []
    for path in sorted(_AUTONOMY_DIR.glob("*.md")):
        text = path.read_text(encoding="utf-8", errors="replace")
        if not text.startswith("---"):
            continue
        try:
            front = yaml.safe_load(text.split("---", 2)[1]) or {}
        except yaml.YAMLError:
            continue
        if str(front.get("skill_name", "")) == "fact-improvement":
            found.append((path, front))
    return found


def test_the_improvement_pass_is_armed_on_a_schedule():
    """#376 asks for a *scheduled* consumer. `up_next` is the only status the
    scheduler dispatches (app/autonomy.py:419), so a task sitting in `draft` is a
    description of a feature, not one."""
    tasks = _improvement_tasks()
    assert tasks, "no autonomy task runs the fact-improvement skill"
    for path, front in tasks:
        assert str(front.get("status")) == "up_next", (
            f"{path.name} is status={front.get('status')!r}: the improvement "
            "pass is not scheduled. Arm it (status up_next) or archive it; a "
            "draft task is dead text, which is #463's failure class.")
        assert str(front.get("frequency")) in ("daily", "weekly"), front.get("frequency")


def test_the_skill_names_a_script_that_exists():
    """The wiring is only complete if the file the skill tells the worker to
    run is in the tree — the half that the 09-08 attempt left missing."""
    tasks = _improvement_tasks()
    assert tasks, "no autonomy task runs the fact-improvement skill"
    assert _SKILL_PATH.is_file(), _SKILL_PATH
    skill_text = _SKILL_PATH.read_text(encoding="utf-8", errors="replace")
    assert "scripts/memory/fact-improvement.py" in skill_text, (
        "the skill must name the command it runs")
    assert _SCRIPT_PATH.is_file(), (
        f"{_SCRIPT_PATH} is named by {_SKILL_PATH} but is not in the tree")


# ── #1326: the write half of `fact_resolve` is its own writer-classified verb ──
#
# `fact_resolve` sat in `READ_ONLY` while `auto_resolve=true` marked the weaker
# side of a pair `invalid_at`. That table is the predicate behind four refusals,
# and none of them fired: plan mode (`plan_mode_blocked_tools`), a bench or eval
# session (`_tool_sandbox.refusal`), a sessionless `call_tool` (#1053), and
# `MCPPool._retry_safe`, which re-sends a read-only call after a transport drop
# — so one dropped stream could re-mark a fact it had already marked. The
# marking now lives in `fact_resolve_apply`, a name absent from every annotation
# table and therefore a writer everywhere; `fact_resolve` only reports.

def _resolve_pair(facts_root):
    """A contradictory pair with one clearly weaker side, ids `stat-001`/`-002`."""
    _write_facts(facts_root, "Lloyd", "state", [
        {"fact": "the feature is enabled", "confidence": 0.9, "created_at": _days_ago(2)},
        {"fact": "the feature is disabled", "confidence": 0.5, "created_at": _days_ago(30)},
    ])


def _fact_rows(facts_root, entity="Lloyd", category="state"):
    raw = (facts_root / entity / f"{entity}-{category}.md").read_text(encoding="utf-8")
    return {f["id"]: f for f in yaml.safe_load(raw.split("---")[1])["facts"]}


def test_fact_resolve_apply_marks_the_weaker_side_and_names_the_files(world):
    """Clause 3, write half: it invalidates the loser, says which facts in which
    files, and the invalidation is visible to a reader without a reindex. A count
    that does not name the file cannot be audited — the reason #874 left the list
    in the payload."""
    from agent_mcp import facts as facts_mod
    facts_root, st, _vault = world
    _resolve_pair(facts_root)
    _reindex(st, facts_root)
    assert _active(st, "Lloyd") == 2, "the pair did not index as two active facts"
    out = facts_mod._fact_resolve_apply({"entity": "Lloyd"})
    assert out["resolved"] == 1, out
    assert sorted((m["file"], m["id"]) for m in out["facts"]) == [
        ("Lloyd/Lloyd-state.md", "stat-002")], out["facts"]
    rows = _fact_rows(facts_root)
    assert rows["stat-002"]["invalid_at"], "the lower-confidence fact was not invalidated"
    assert not rows["stat-002"].get("expired_at"), (
        "invalid is 'should not have been recorded'; expired is 'was true, no longer is'")
    assert "fact_resolve_apply" in (rows["stat-002"].get("invalid_reason") or ""), (
        "the audit line in the vault must name the verb that wrote it")
    assert not rows["stat-001"].get("invalid_at"), "the winner lost its fact too"
    # No `_reindex` between the mark and this count: an invalidation the index
    # still shows as active is not an invalidation, it is a footnote in one file.
    assert _active(st, "Lloyd") == 1, (
        "the marked fact is still active in facts_idx after fact_resolve_apply")


def test_fact_resolve_marks_nothing_even_when_asked_to_auto_resolve(world):
    """Clause 3, read half: the shape that used to write is now inert, and the
    file it used to rewrite does not change at all."""
    from agent_mcp import facts as facts_mod
    facts_root, _st, _vault = world
    _resolve_pair(facts_root)
    path = facts_root / "Lloyd" / "Lloyd-state.md"
    before = path.read_bytes()
    out = facts_mod._fact_resolve({"entity": "Lloyd", "auto_resolve": True})
    assert out["resolved"] == 0, out
    assert out["remaining"] >= 1, out
    assert out["contradictions"], "the report stopped reporting"
    assert "fact_resolve_apply" in json.dumps(out), (
        "a caller that asked for the write has to be told where it went")
    assert path.read_bytes() == before, "`fact_resolve` still writes"
    assert not [i for i, f in _fact_rows(facts_root).items()
                if f.get("invalid_at") or f.get("expired_at")]


def test_the_two_fact_verbs_split_over_the_mcp_module_seam(world):
    """The boundary a caller crosses is `agent_mcp.facts.call_tool`, not the
    private handler: the read must come back clean and the write must arrive."""
    from agent_mcp import facts as facts_mod
    facts_root, _st, _vault = world
    _resolve_pair(facts_root)
    path = facts_root / "Lloyd" / "Lloyd-state.md"
    before = path.read_bytes()
    read = asyncio.run(facts_mod.call_tool(
        "fact_resolve", {"entity": "Lloyd", "auto_resolve": True}))
    assert not (getattr(read, "isError", False) or getattr(read, "is_error", False)), read
    assert json.loads(read.content[0].text)["resolved"] == 0
    assert path.read_bytes() == before, "the read verb wrote to the tree"
    applied = asyncio.run(facts_mod.call_tool(
        "fact_resolve_apply", {"entity": "Lloyd"}))
    assert json.loads(applied.content[0].text)["resolved"] == 1
    assert path.read_bytes() != before


def test_fact_resolve_apply_is_a_registered_writer_and_resolve_stays_a_reader():
    """The classification is the fix: an unlisted name is a writer by the safe
    default in `annotations_for`, and the reader must stop advertising a
    parameter that no longer does anything."""
    import asyncio as _asyncio

    from agent_mcp import annotations as A
    from agent_mcp import facts as facts_mod
    assert "fact_resolve" in A.READ_ONLY
    assert "fact_resolve_apply" not in A.READ_ONLY | A.IDEMPOTENT | A.REPEAT_EXPECTED
    tools = {t.name: t for t in _asyncio.run(facts_mod.list_tools())}
    assert "fact_resolve_apply" in tools, sorted(tools)
    assert "auto_resolve" not in (
        tools["fact_resolve"].input_schema.get("properties") or {})
    assert tools["fact_resolve_apply"].input_schema.get("required") == ["entity"]
    for name in ("fact_resolve", "fact_resolve_apply"):
        assert len(tools[name].description or "") >= 60, name
        for pname, spec in (tools[name].input_schema.get("properties") or {}).items():
            assert (spec.get("description") or "").strip(), f"{name}.{pname}"
        assert "fact_resolve_apply" in (tools["fact_resolve"].description or "") \
            or "fact_resolve_apply" in (tools[name].description or ""), name


# ── #1383: an unreadable store must not report success ───────────────────────
#
# The 2026-09-23 nightly pass ran with no `kg.sqlite` at all and exited 0:
# `_known_entities()` and `_active_count()` turn every store failure into the
# `{}` / `-1` sentinels BY DESIGN (a missing count must never read as a zero),
# so `run_improvement` never raises, and the wrapper's only store signal was
# "did it throw" — which the design guarantees it never does. The sentinels
# stay. What must not stay silent is the verdict: one probe sets a flag and an
# error text, the record carries both, the wrapper prints the line beside its
# counts, and the exit code says 2. These tests pin that whole chain across
# both boundaries — the module call and the subprocess exit status.

def _point_the_store_at_nothing(monkeypatch, tmp_path):
    """Make `app.kg_store.store()` raise the real `StoreUnavailable`.

    Not `configure()` — that *provisions* an absent path on purpose (the
    writer's route); `store()` refuses one. Pointing the default path at a
    missing file and resetting the cached handle reproduces exactly what the
    09-23 nightly hit: `StoreUnavailable: no knowledge-graph database at …`.
    """
    missing = tmp_path / "no-store-here" / "kg.sqlite"
    monkeypatch.setattr(kg_store, "_default_path", missing)
    kg_store.reset()
    return missing


def test_record_carries_the_store_verdict_and_the_pass_still_plans(world, monkeypatch,
                                                                   tmp_path):
    """Clause 1: the returned record and its on-disk copy name the unreadable
    store — flag plus error text naming `StoreUnavailable` — from ONE probe,
    while the markdown half still produces its plan."""
    facts_root, _st, _vault = world
    _write_facts(facts_root, "TTS", "state", [
        {"fact": "TTS built-in voices are working and returning 200 OK (tts.builtin enabled).",
         "created_at": _days_ago(30)},
        {"fact": "TTS built-in voices are broken and returning 500 errors (tts.builtin disabled).",
         "created_at": _days_ago(2)},
    ])
    missing = _point_the_store_at_nothing(monkeypatch, tmp_path)
    probe = fi._store_probe()
    assert probe["store_ok"] is False
    assert "StoreUnavailable" in probe["store_error"], probe
    assert str(missing) in probe["store_error"], (
        "the verdict must name the path the failing probe could not open")
    # "Derived from ONE probe" is the clause, so count the probes: a pass that
    # asked the store twice could write a record whose flag and its counts
    # describe two different readings of it — the exact shape that let `-1`
    # read as a zero while some other line claimed the graph had been seen.
    calls = []
    real_probe = fi._store_probe

    def counting_probe():
        calls.append(None)
        return real_probe()

    monkeypatch.setattr(fi, "_store_probe", counting_probe)
    rec = fi.run_improvement(entities=["TTS"])
    assert len(calls) == 1, f"run_improvement probed the store {len(calls)} times"
    assert rec["store_ok"] is False
    assert rec["store_error"] == probe["store_error"], (
        "the record's verdict must come from the one probe, not a second read")
    # The markdown-driven half runs on a dead index — that is what makes this
    # partial success rather than a failed pass, and why exit 2 must still be
    # reachable after real planning happened.
    assert rec["actions_planned"] == 1, rec["per_entity"]
    # The sentinels propagate into the record unchanged (#1383's `Do not`).
    assert rec["before_active"] == -1 and rec["after_active"] == -1
    assert rec["delta_active"] is None
    on_disk = _persisted_record(rec)
    assert on_disk["store_ok"] is False
    assert "StoreUnavailable" in on_disk["store_error"]


def test_store_probe_reports_ok_and_the_sentinels_stay_when_it_cannot_answer(
        world, monkeypatch, tmp_path):
    """Clause 5: `_active_count()` still answers -1 and `_known_entities()`
    still answers {} when the store cannot — propagated, not removed. The
    probe must also be able to say ok against the live handle, or it is an
    unconditional alarm rather than a verdict."""
    facts_root, st, _vault = world
    assert fi._store_probe() == {"store_ok": True, "store_error": None}
    assert fi._active_count() == 0
    _write_facts(facts_root, "TTS", "state", [
        {"fact": "TTS built-in voices are broken and returning 500 errors.",
         "created_at": _days_ago(2)}])
    _reindex(st, facts_root)
    assert fi._active_count() == 1
    assert fi._known_entities() == {"tts": "TTS"}
    _point_the_store_at_nothing(monkeypatch, tmp_path)
    assert fi._store_probe()["store_ok"] is False
    assert fi._active_count() == -1, "the -1 sentinel must stay"
    assert fi._known_entities() == {}, "the {} sentinel must stay"


def _run_wrapper(tmp_path, kg_db, args):
    """The wrapper as the nightly runs it: a real subprocess, the store moved
    with `LLOYD_KG_DB`, all runtime data pointed at tmp."""
    import os
    env = dict(os.environ)
    env["LLOYD_DATA"] = str(tmp_path / "data")
    env["LLOYD_FACTS_ROOT"] = str(tmp_path / "facts")
    env["LLOYD_KG_DB"] = str(kg_db)
    return subprocess.run(
        [sys.executable, str(_SCRIPT_PATH), *args],
        capture_output=True, text=True, env=env, timeout=180,
        cwd=str(tmp_path))


def test_wrapper_warns_and_exits_2_when_the_store_was_unreadable(tmp_path):
    """Clauses 2+3 against the real process boundary: with `LLOYD_KG_DB`
    pointing at a missing file the pass prints the unreadable line beside its
    counts, keeps printing the sentinel counts line, and exits 2 — even though
    the drift/contradiction half completed."""
    db = tmp_path / "absent" / "kg.sqlite"
    proc = _run_wrapper(tmp_path, db, ["--entity", "Probe-Entity"])
    out = proc.stdout
    assert proc.returncode == 2, f"exit {proc.returncode}\nstdout:\n{out}\nstderr:\n{proc.stderr}"
    assert "[warn] knowledge-graph store unreadable:" in out, out
    assert "StoreUnavailable" in out, out
    assert "[facts] active -1 -> -1 (delta None)" in out, (
        "the sentinel line stays beside the warning, not replaced by it")
    assert "[store] ok" not in out, out


def test_wrapper_exits_0_and_calls_the_store_ok_on_the_control(tmp_path):
    """Clause 4: a real store at the `LLOYD_KG_DB` path flips every reading —
    store ok, no warning line, exit 0. This is what proves the change is a
    verdict and not an unconditional alarm."""
    db = tmp_path / "real" / "kg.sqlite"
    st = kg_store.KGStore(db)  # the writer's route: provision on purpose
    st.close()
    proc = _run_wrapper(tmp_path, db, ["--entity", "Probe-Entity"])
    out = proc.stdout
    assert proc.returncode == 0, f"exit {proc.returncode}\nstdout:\n{out}\nstderr:\n{proc.stderr}"
    assert "[store] ok" in out, out
    assert "unreadable" not in out.lower(), out
    assert "[facts] active 0 -> 0 (delta 0)" in out, out
    records = list((tmp_path / "data" / "_pipeline" / "improvement").glob("*.json"))
    assert len(records) == 1, records
    rec = json.loads(records[0].read_text())
    assert rec["store_ok"] is True and rec["store_error"] is None


def test_wrapper_exit_codes_keep_their_distinct_meanings(monkeypatch, capsys):
    """Clause 3's second half: 2 (store unreadable) and 3 (budget overrun) are
    distinct codes, and an overrun that COINCIDES with an unreadable store
    still reports 3 — the budget signal is never swallowed into the new one.
    Each case also checks the printed store line: `[store] ok` is owed only to
    a record that actually says so, and a code nobody can read beside the
    counts is the same false green in a different column."""
    def run(argv, drop=(), **rec_over):
        rec = {"apply": False, "signals": 0, "entities": [], "drift_candidates_total": None,
               "actions_planned": 0, "actions_taken": 0, "before_active": 0,
               "after_active": 0, "delta_active": 0, "per_entity": [],
               "store_ok": True, "store_error": None, "kg_db": "/x/kg.sqlite",
               "fact_entity_recall": None, "record_path": "/x/record.json"}
        rec.update(rec_over)
        for key in drop:
            rec.pop(key, None)
        spec = importlib.util.spec_from_file_location(
            "fact_improvement_script_exit_codes", _SCRIPT_PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        monkeypatch.setattr(fi, "run_improvement", lambda **kw: rec)
        monkeypatch.setattr(sys, "argv", ["fact-improvement.py", *argv])
        code = mod.main()
        return code, capsys.readouterr().out

    code, out = run(["--entity", "E"])
    assert code == 0, "store ok, in budget: clean pass"
    assert "[store] ok (/x/kg.sqlite)" in out, out

    code, out = run(["--entity", "E"], store_ok=False, store_error="StoreUnavailable: gone",
                    before_active=-1, after_active=-1, delta_active=None)
    assert code == 2
    assert "[warn] knowledge-graph store unreadable: StoreUnavailable: gone" in out, out
    assert "[store] ok" not in out, out

    code, out = run(["--apply", "--entity", "E", "--max-actions", "5"],
                    apply=True, actions_planned=7, actions_taken=7)
    assert code == 3

    code, out = run(["--apply", "--entity", "E", "--max-actions", "5"],
                    apply=True, actions_planned=7, actions_taken=7,
                    store_ok=False, store_error="StoreUnavailable: gone",
                    before_active=-1, after_active=-1, delta_active=None)
    assert code == 3, "the budget overrun keeps code 3 even when the store was also unreadable"
    assert "[warn] knowledge-graph store unreadable:" in out, out

    # A record that carries no verdict at all gets neither line: the printed
    # half of the fix is a measurement, not a default for a missing key. Its
    # exit code is pinned to 0 here (a missing flag is not evidence of an
    # unreadable store either) so that if the wrapper ever starts demanding a
    # verdict, this test is what names the change.
    code, out = run(["--entity", "E"], drop=("store_ok", "store_error"))
    assert code == 0
    assert "[store] ok" not in out, out
    assert "unreadable" not in out, out


# ── #3006: a blast-radius halt must leave the process, not only the record ────
#
# `run_improvement`'s last-resort guard (the `changed > 1` branch of its apply
# loop, `agent_mcp/fact_improvement.py:2557-2564`) records an error row, sets
# `entry["stopped"]`, zeroes the budget and `break`s. It raises nothing, so the
# ladder above it saw a run that finished and exited 0: the scheduler recorded a
# success, `/api/autonomy/health`'s `script_alarm_runs` never moved, and the only
# trace was one stdout line plus a field in a JSON record nobody opens.
#
# What the new rung keys on matters as much as that it exists. `entry["stopped"]`
# ALSO carries "run action budget" (`fact_improvement.py:2549`), which is simply
# the normal end of a capped apply — so a rung on any `stopped` key would make
# every budget-limited night red, and the alarm would be dismissed inside a week.

#: The value the writer records for a blast-radius halt, verbatim, and the code
#: the CLI now returns for it. 4 is the first code this CLI does not already use:
#: 2 is the unreadable store (and argparse's own usage error), 3 the budget
#: overrun, and 1 the bare "[error] improvement pass failed" path.
BLAST_RADIUS_HALT = "blast radius exceeded one fact per action"
BLAST_RADIUS_EXIT = 4


def _halt_entry(**over):
    """One `per_entity` entry as a halted apply leaves it: the over-reach logged
    as an un-applied action, the halt on `stopped`, the store healthy and the
    budget NOT overrun — the exact record that exited 0 before #3006."""
    entry = {"entity": "Widget", "error": None, "stopped": BLAST_RADIUS_HALT,
             "actions": [{"kind": "confidence", "loser_fact": "x" * 40,
                          "reason": "probe", "applied": False, "changed": 3,
                          "error": "writer expired 3 facts for one action; "
                                   "run halted for this entity"}]}
    entry.update(over)
    return entry


def _clean_entry(**over):
    """The same entity with one fact expired and no halt recorded: what a normal
    capped apply leaves behind, and the control that keeps the new rung honest."""
    entry = _halt_entry(**over)
    entry.pop("stopped", None)
    entry["actions"] = [{"kind": "confidence", "loser_fact": "x" * 40,
                         "reason": "probe", "applied": True, "changed": 1,
                         "error": None}]
    return entry


def _exit_over(monkeypatch, capsys, argv, **rec_over):
    """The CLI's `main()` over a stubbed record, as (code, stdout, stderr).

    stderr too, unlike the `run` helper in
    `test_wrapper_exit_codes_keep_their_distinct_meanings` above: #3006's alarm
    has to land in the TEXT of a tool result. `app/autonomy.py` scans tool
    results with `EXIT_SENTINEL_RE` and records what it finds in the run's
    `meta_json.script_alarm` — it never sees the exit code, which is the whole
    reason #2619's alarm night recorded `status: success`.
    """
    rec = {"apply": True, "signals": ["drift"], "entities": ["Widget"],
           "drift_candidates_total": 1, "actions_planned": 2, "actions_taken": 1,
           "before_active": 10, "after_active": 9, "delta_active": -1,
           "per_entity": [_halt_entry()], "store_ok": True, "store_error": None,
           "kg_db": "/x/kg.sqlite", "fact_entity_recall": None,
           "record_path": "/x/record.json"}
    rec.update(rec_over)
    spec = importlib.util.spec_from_file_location(
        "fact_improvement_script_blast_radius", _SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(fi, "run_improvement", lambda **kw: rec)
    monkeypatch.setattr(sys, "argv", ["fact-improvement.py", *argv])
    code = mod.main()
    cap = capsys.readouterr()
    return code, cap.out, cap.err


def test_a_blast_radius_halt_exits_a_code_distinct_from_2_and_3(monkeypatch, capsys):
    """Clause 1: a halted apply — store healthy, budget not overrun — can no
    longer exit 0. Before #3006 all three cases below printed exit 0, the halt
    byte-identical to a clean apply."""
    code, out, err = _exit_over(monkeypatch, capsys,
                                ["--apply", "--entity", "Widget", "--max-actions", "10"])
    assert code == BLAST_RADIUS_EXIT, (
        f"a halt with store_ok True and actions_taken 1 <= 10 must not exit 0 "
        f"(the #3006 premise); got {code}\nstdout:\n{out}\nstderr:\n{err}")
    assert code not in (2, 3), (
        "the halt is neither the unreadable-store rung nor the budget overrun; "
        "collapsing it into either loses which guard fired")
    # And the halt stays printed on both halves of the stream: the human branch
    # carries `= Widget: stopped — <halt>` on stdout, the `[error]` alarm goes to
    # stderr beside the overrun rung's (so a `--json` reader still parses
    # stdout). A code with no line saying which guard fired is the false green in
    # a different column (#1383's rule).
    assert BLAST_RADIUS_HALT in out, out
    assert "= Widget: stopped —" in out, out
    assert "[error] blast radius exceeded for Widget" in err, err


def test_a_halted_apply_prints_the_sentinel_the_fleet_scanner_reads(monkeypatch, capsys):
    """Clause 4: the halt's code reaches `app/autonomy.py`'s scanner on BOTH
    streams, in the shape it matches — checked against the real
    `_scan_exit_sentinels`, not a copy of its regex, so the format cannot drift
    from the reader without one of these two tests going red. Checked in human
    and `--json` mode alike: task 84's runner pipes, and a code that only prints
    on one branch of the printer is still invisible on the other."""
    from app.autonomy import _scan_exit_sentinels

    expected = {"fact-improvement.py": BLAST_RADIUS_EXIT}
    for argv in (["--apply", "--entity", "Widget", "--max-actions", "10"],
                 ["--apply", "--json"]):
        code, out, err = _exit_over(monkeypatch, capsys, argv)
        assert code == BLAST_RADIUS_EXIT, argv
        for text, where in ((out, "stdout"), (err, "stderr")):
            assert _scan_exit_sentinels(text) == expected, (
                f"{where} of {argv} does not read back as an alarm for this "
                f"script at this code:\n{text}")

    # The sentinel is the ONLY thing the halt adds to stdout: the alarm went to
    # stderr, so a `--json` consumer can still take the record off the front of
    # the stream. This is the trade the rung makes — the fleet reads the merged
    # stream and needs the line, a JSON reader must not be handed prose.
    code, out, err = _exit_over(monkeypatch, capsys, ["--apply", "--json"])
    payload = json.loads(out[:out.index("\nLLOYD_SCRIPT_EXIT")])
    assert payload["per_entity"][0]["stopped"] == BLAST_RADIUS_HALT, payload
    assert out.count("LLOYD_SCRIPT_EXIT") == 1, (
        f"exactly one sentinel line, last: {out!r}")


def test_the_halt_rung_keys_on_the_halt_value_not_on_any_stop(monkeypatch, capsys):
    """Clause 2: `stopped` is not the alarm — its VALUE is. "run action budget"
    is how every capped apply ends, so an alarm on any `stopped` key would make
    a normal night red; a clean apply has no `stopped` at all and stays green.
    Neither may print a sentinel line: `exit=0` is deliberately unmatchable by
    `EXIT_SENTINEL_RE`, and emitting one anyway would say "a script ran" where
    the marker means "a script is red"."""
    code, out, err = _exit_over(
        monkeypatch, capsys, ["--apply", "--entity", "Widget", "--max-actions", "10"],
        per_entity=[_halt_entry(stopped="run action budget"), _clean_entry()])
    assert code == 0, (
        f"a budget stop is the normal end of a capped apply, not an alarm; "
        f"got {code}\nstdout:\n{out}\nstderr:\n{err}")
    assert "LLOYD_SCRIPT_EXIT" not in out + err, (
        "a green run must print no exit sentinel — one on a 0 would make the "
        "marker mean 'ran' instead of 'red'")

    code, out, err = _exit_over(
        monkeypatch, capsys, ["--apply", "--entity", "Widget", "--max-actions", "10"],
        per_entity=[_clean_entry()])
    assert code == 0, f"a clean apply stays green; got {code}\n{out}\n{err}"
    assert "LLOYD_SCRIPT_EXIT" not in out + err, out


def test_the_halt_rung_leaves_3_and_2_their_codes_and_their_order(monkeypatch, capsys):
    """Clause 3: the new rung is additive. A budget overrun keeps 3 even while
    an entity also carries the halt (the overrun is the bigger number and the
    older signal, and it is checked first), and an unreadable store with no halt
    keeps 2 — the halt must not swallow either existing verdict."""
    code, out, err = _exit_over(
        monkeypatch, capsys, ["--apply", "--entity", "Widget", "--max-actions", "10"],
        actions_taken=11, actions_planned=11)
    assert code == 3, (
        f"a 11-of-10 overrun keeps 3 even beside a halt; got {code}\n{out}\n{err}")
    assert "over the 10 allowed" in err, err

    code, out, err = _exit_over(
        monkeypatch, capsys, ["--apply", "--entity", "Widget", "--max-actions", "10"],
        per_entity=[_clean_entry()], store_ok=False,
        store_error="StoreUnavailable: gone",
        before_active=-1, after_active=-1, delta_active=None)
    assert code == 2, f"an unreadable store with no halt keeps 2; got {code}\n{out}"
    assert "[warn] knowledge-graph store unreadable: StoreUnavailable: gone" in out, out


# ── #1654: an unreadable store must stop the WRITES, not the pass ────────────
#
# #1383 made an unreadable store loud — one probe, a verdict in the record, a
# warning line, exit 2 — and every one of those fires AFTER the pass has written.
# The apply loop never consults `store_verdict`, and the writes do not go to the
# unreadable store at all: `apply_action` stamps `expired_at` / `invalid_at` into
# the MARKDOWN fact files under `FACTS_ROOT` (its `_apply_fact_marks` call) and
# aims through `_get_facts_sync`, which is also the markdown read path; the index
# is only consulted for counts, where a dead store answers the `-1` sentinel. So
# an operator who ran `--apply` during a store outage retired facts, was told the
# store was unreadable only by the exit code they got afterwards
# (`scripts/memory/fact-improvement.py`, the `store_ok is False` → 2 rung, which
# is evaluated after `run_improvement` has already written), and got a record
# whose `before_active`/`after_active` were both `-1` — unable to show what it
# changed, while the index went on serving the facts it had just retired until a
# rebuild.
#
# The gate therefore belongs on the write path and nowhere else: #1383 pins that
# a dry run on a dead store still plans (`actions_planned == 1`) and still exits
# 2, so an outage must not silence the pass — only stop it from writing.

def _write_voices_pair(root, entity):
    """Write one contradictory entity and return its fact file path.

    The 30-day-old `working / 200 OK` claim loses to the 2-day-old `broken / 500
    errors` one on recency alone, so a plan over this entity is exactly ONE
    action — the unit the apply loop is required to take or leave.
    """
    _write_facts(root, entity, "state", [
        {"fact": "TTS built-in voices are working and returning 200 OK (tts.builtin enabled).",
         "created_at": _days_ago(30)},
        {"fact": "TTS built-in voices are broken and returning 500 errors (tts.builtin disabled).",
         "created_at": _days_ago(2)},
    ])
    return root / entity / f"{entity}-state.md"


def test_an_apply_pass_writes_nothing_when_the_store_could_not_be_read(world,
                                                                       monkeypatch,
                                                                       tmp_path):
    """Clause 1, both arms. On a readable store this call retires the loser; with
    the store unreadable it retires nothing and the fact file is byte-identical —
    which is the whole difference between an outage and a clean tree, and today
    only the clean tree is safe."""
    facts_root, st, _vault = world
    control_file = _write_voices_pair(facts_root, "TTSCtl")
    target_file = _write_voices_pair(facts_root, "TTS")
    _reindex(st, facts_root)

    control_before = control_file.read_bytes()
    applied = fi.run_improvement(apply=True, entities=["TTSCtl"])
    assert applied["store_ok"] is True, applied["store_error"]
    assert (applied["actions_planned"], applied["actions_taken"]) == (1, 1), \
        applied["per_entity"]
    assert control_file.read_bytes() != control_before, \
        "the readable-store arm must actually write, or the refused arm proves nothing"

    _point_the_store_at_nothing(monkeypatch, tmp_path)
    target_before = target_file.read_bytes()
    rec = fi.run_improvement(apply=True, entities=["TTS"])
    assert rec["store_ok"] is False
    assert rec["actions_planned"] == 1, (
        "the markdown half still plans on a dead store — that is what makes this "
        "a refusal rather than an empty pass:", rec["per_entity"])
    assert rec["actions_taken"] == 0, rec["per_entity"]
    assert target_file.read_bytes() == target_before, (
        "an apply pass that could not read the store retired a fact anyway")


def test_a_refused_apply_record_names_the_store_as_the_reason_it_wrote_nothing(
        world, monkeypatch, tmp_path):
    """Clause 2. A refused apply and an empty plan both report
    `actions_taken: 0`, and only the record can tell them apart: the refused one
    pairs `apply: true` with `store_ok: false` and a reason quoting the store's
    own error, and the readable pass that simply had nothing to do carries no
    such reason."""
    facts_root, st, _vault = world
    _write_voices_pair(facts_root, "TTS")
    # A near-duplicate pair, which the loop reports and never deletes: an apply
    # pass over it plans 0 and takes 0 on a healthy store.
    _write_facts(facts_root, "Transcripts", "usage", [
        {"fact": "Transcripts were extracted from the video with the VTT parser.",
         "created_at": _days_ago(20), "confidence": 0.9},
        {"fact": "Transcripts were extracted from the video with the parser.",
         "created_at": _days_ago(19), "confidence": 0.6},
    ])
    _reindex(st, facts_root)

    empty = fi.run_improvement(apply=True, entities=["Transcripts"])
    assert empty["store_ok"] is True and empty["store_error"] is None
    assert (empty["actions_planned"], empty["actions_taken"]) == (0, 0), empty["per_entity"]
    assert empty["writes_refused_reason"] is None, (
        "a pass with nothing to do must not borrow the refusal reason — that "
        "would make the new key a second spelling of `actions_taken: 0`")

    _point_the_store_at_nothing(monkeypatch, tmp_path)
    rec = fi.run_improvement(apply=True, entities=["TTS"])
    assert rec["apply"] is True and rec["store_ok"] is False
    assert (rec["actions_planned"], rec["actions_taken"]) == (1, 0), rec["per_entity"]
    why = rec["writes_refused_reason"]
    assert why and "unreadable" in why, rec
    assert "StoreUnavailable" in why, (
        "the reason must quote the probe's error, which is the only text naming "
        "the store the pass could not open:", why)
    on_disk = _persisted_record(rec)
    assert on_disk["apply"] is True and on_disk["store_ok"] is False
    assert on_disk["writes_refused_reason"] == why, (
        "the reason has to survive into the record an operator reads, not just "
        "the returned dict")


def test_a_dry_run_on_an_unreadable_store_still_plans_and_reports_no_refusal(
        world, monkeypatch, tmp_path):
    """Clause 3, the module-call half: the gate is on the write path ONLY. The
    #1383 dry-run behaviour is unchanged — same plan, same sentinels, same
    record — and the refusal key stays null, because a dry run was never asking
    to write and a reason there would read as an apply pass that was refused."""
    facts_root, st, _vault = world
    target_file = _write_voices_pair(facts_root, "TTS")
    _reindex(st, facts_root)
    _point_the_store_at_nothing(monkeypatch, tmp_path)
    before = target_file.read_bytes()

    rec = fi.run_improvement(entities=["TTS"])
    assert rec["apply"] is False and rec["store_ok"] is False
    assert rec["actions_planned"] == 1, rec["per_entity"]
    assert rec["actions_taken"] == 0
    assert rec["writes_refused_reason"] is None, rec["writes_refused_reason"]
    assert target_file.read_bytes() == before
    assert {a["planned"] for a in rec["per_entity"][0]["actions"]} == {True}, \
        rec["per_entity"][0]["actions"]


def test_the_cli_exits_2_and_writes_nothing_when_apply_meets_an_absent_store(tmp_path):
    """Clause 3, across the real process boundary: `--apply` with `LLOYD_KG_DB`
    pointing at a missing file still exits 2 and still prints the unreadable
    line — but it leaves the fact tree alone, so the exit code stops arriving
    after the writes it used to follow."""
    db = tmp_path / "absent" / "kg.sqlite"
    target_file = _write_voices_pair(tmp_path / "facts", "TTS")
    before = target_file.read_bytes()

    proc = _run_wrapper(tmp_path, db, ["--apply", "--entity", "TTS"])
    out = proc.stdout
    assert proc.returncode == 2, (
        f"exit {proc.returncode}\nstdout:\n{out}\nstderr:\n{proc.stderr}")
    assert "[warn] knowledge-graph store unreadable:" in out, out
    assert "[facts] active -1 -> -1 (delta None)" in out, out
    assert target_file.read_bytes() == before, (
        "the wrapper retired a fact through an unreadable store")


# ── #1544: a resolved contradiction leaves a trace naming the winner ─────────
#
# `fact_resolve_apply` invalidated the weaker fact and recorded nothing else: no
# winner, no counterparty. "What did this contradict, and who won?" had no answer
# anywhere downstream, and the canonical `conflicts_with` edge type
# (`app.kg_store.EDGE_TYPES`, canonical since 4f4432f3 / #546) held exactly 1 row
# — hand-filed through `fact_relate` — over 36,875 active edges, measured
# 2026-09-27 through `app.kg_store` on the live store.
#
# The trace is a record on the LOSER, not an edge row, because a contradiction
# pair has no two entities to be an edge's endpoints: `_resolve_scan` globs ONE
# entity directory and `_detect_contradictions_sync` pairs inside that one list,
# while `EdgeStore.add` raises `refusing self-loop edge` when `source == target`
# (`app/kg_store.py:745`) and `rewrite_endpoint` drops such a pair rather than
# rewriting it (`:893`). Measured the same day: 12,244 entity dirs, 0 of them
# holding more than one distinct `entity`; 48,488 edge rows, 0 with
# `source = target` in any state. Which shape an intra-entity contradiction takes
# in the graph was #1596's to settle, and it settled it markdown-only on
# 2026-09-30: neither guard relaxes and no fact-granularity node id is minted, so
# the trace is the representation of record and
# `test_a_resolution_mints_no_edge_row_under_the_markdown_only_ruling` is the
# permanent fence on that state — reopen only through the trigger written into
# `_contradiction_trace`'s own docstring (a `contradiction_trace_coverage` count
# above 0 AND a demonstrated traversal gain), not through a round's preference.

TRACE_KEY = "conflicts_with"          # the canonical edge type's own spelling
PAIR_FILE = "Lloyd/Lloyd-state.md"    # spelled as `retrieval.fact_source_file` does


def _write_adjudicable_pair(facts_root, *, winner_conf=0.9, loser_conf=0.5,
                            omit_from_loser=()):
    """One file, one adjudicable pair: `stat-001` beats `stat-002`.

    `enabled`/`disabled` is a member of `_OPPOSING_PAIRS` matched whole-word
    (#701), so the detector fires `opposing_terms` rather than the 0.6-overlap
    heuristic, which pairs facts that merely read alike. The YAML is written here
    rather than through `_write_facts` so a test can drop the loser's `id` — the
    one shape that makes `fact_identity` return None, and with it both the mark
    and the trace refuse to land.
    """
    def row(fid, text, conf, days):
        return {"fact": text, "confidence": conf, "category": "state", "id": fid,
                "created_at": _days_ago(days), "valid_at": _days_ago(days),
                "invalid_at": None, "expired_at": None, "provenance": "STATED",
                "source_doc": None}
    winner = row("stat-001", "the feature is enabled", winner_conf, 2)
    loser = row("stat-002", "the feature is disabled", loser_conf, 30)
    for key in omit_from_loser:
        loser.pop(key, None)
    fm = {"type": "facts", "entity": "Lloyd", "category": "state",
          "facts": [winner, loser]}
    d = facts_root / "Lloyd"
    d.mkdir(parents=True, exist_ok=True)
    (d / "Lloyd-state.md").write_text(
        f"---\n{yaml.dump(fm, sort_keys=False)}---\n\n# Lloyd\n", encoding="utf-8")


def _traced_facts(facts_root):
    """(file_name, fact_id) for every fact entry carrying a contradiction trace."""
    out = []
    for path in sorted(facts_root.rglob("*.md")):
        fm = yaml.safe_load(path.read_text(encoding="utf-8").split("---")[1]) or {}
        for f in fm.get("facts") or []:
            if isinstance(f, dict) and f.get(TRACE_KEY):
                out.append((path.name, f.get("id")))
    return out


def test_a_resolved_pair_leaves_exactly_one_trace_on_the_loser(world):
    """Clause 1: the mark and the trace are one event, on the fact that lost."""
    facts_root, _st, _vault = world
    _write_adjudicable_pair(facts_root)
    out = facts._fact_resolve_apply({"entity": "Lloyd"})
    assert out["resolved"] == 1, out
    assert out["traces_written"] == 1, out
    assert _traced_facts(facts_root) == [("Lloyd-state.md", "stat-002")], \
        "the pair's trace must sit on the loser and nowhere else"
    rows = _fact_rows(facts_root)
    assert rows["stat-002"]["invalid_at"], "the loser was not invalidated"
    assert not rows["stat-001"].get("invalid_at"), "the winner lost its fact too"
    trace = rows["stat-002"][TRACE_KEY]
    assert trace["resolved_at"] == rows["stat-002"]["invalid_at"], (
        "a trace stamped apart from the mark is a claim about a resolution the "
        "file does not record")
    assert trace["reason"] == "opposing_terms:enabled/disabled", trace


def test_the_trace_names_the_winner_by_a_pointer_that_resolves(world):
    """Clause 2: who won, answered from the loser's own record.

    `fact` is copied so the answer needs no second read, and `file` + `fact_id`
    are the handle `fact_identity` uses, so the winner is one fact and not every
    fact sharing a per-file counter id (#874). The pointer is asserted to land: a
    trace naming a file or an id that is not there would satisfy a "names both
    sides" reading of the clause while answering nothing.
    """
    facts_root, _st, _vault = world
    _write_adjudicable_pair(facts_root)
    facts._fact_resolve_apply({"entity": "Lloyd"})
    read = facts._fact_get({"entity": "Lloyd", "include_expired": True})
    losers = [f for f in read["facts"] if f.get(TRACE_KEY)]
    assert [f["id"] for f in losers] == ["stat-002"], read["facts"]
    trace = losers[0][TRACE_KEY]
    assert trace["type"] == TRACE_KEY and trace["entity"] == "Lloyd", trace
    assert trace["fact_id"] == "stat-001" and trace["confidence"] == 0.9, trace
    assert trace["file"] == PAIR_FILE, trace
    assert trace["fact"] == "the feature is enabled", trace
    assert (facts_root / trace["file"]).is_file(), (
        f"the trace names a file that is not there: {trace['file']}")
    winner = _fact_rows(facts_root)["stat-001"]
    assert (winner["fact"], winner["confidence"]) == (trace["fact"],
                                                      trace["confidence"])
    # The default read does not show it. An invalidated fact leaves the active
    # path, so the trace is reachable only through the read that asks for
    # expired/invalid facts — the shape the clause names, not an accident.
    assert [f["id"] for f in facts._fact_get({"entity": "Lloyd"})["facts"]] == [
        "stat-001"], "the loser is still on the active read path"


def test_a_second_resolve_apply_over_a_resolved_pair_adds_no_trace(world):
    """Clause 3, dedupe half: a settled pair stays settled, byte for byte."""
    facts_root, _st, _vault = world
    _write_adjudicable_pair(facts_root)
    path = facts_root / "Lloyd" / "Lloyd-state.md"
    facts._fact_resolve_apply({"entity": "Lloyd"})
    after_first = path.read_bytes()
    out = facts._fact_resolve_apply({"entity": "Lloyd"})
    assert out["resolved"] == 0 and out["traces_written"] == 0, out
    assert len(_traced_facts(facts_root)) == 1, "the same pair was traced twice"
    assert path.read_bytes() == after_first, "a second run rewrote a settled pair"


def test_a_run_that_marks_no_fact_traces_nothing(world):
    """Clause 3, zero-mark halves: equal confidences, and an unattributed loser."""
    facts_root, _st, _vault = world
    _write_adjudicable_pair(facts_root, winner_conf=0.7, loser_conf=0.7)
    equal = facts._fact_resolve_apply({"entity": "Lloyd"})
    assert equal["resolved"] == 0 and equal["traces_written"] == 0, equal
    assert _traced_facts(facts_root) == [], (
        "a pair with no basis to pick a winner must not name one")
    assert not [f for f in _fact_rows(facts_root).values() if f.get("invalid_at")]

    (facts_root / "Lloyd" / "Lloyd-state.md").unlink()
    _write_adjudicable_pair(facts_root, omit_from_loser=("id",))
    orphan = facts._fact_resolve_apply({"entity": "Lloyd"})
    assert orphan["resolved"] == 0 and orphan["traces_written"] == 0, orphan
    assert _traced_facts(facts_root) == [], (
        "a loser that cannot be marked cannot be traced either")
    assert orphan["unapplied"], "the run has to say it marked nothing, and why"


def test_a_resolution_mints_no_edge_row_under_the_markdown_only_ruling(world):
    """The fence on the half of #1544 that was never built — permanent by ruling.

    A `conflicts_with` edge for an intra-entity pair would need either
    `EdgeStore.add` to stop refusing self-loops or fact-granularity node ids — the
    two designs #1596 settled on 2026-09-30 with the answer markdown-only, each of
    which would act on all 48,488 edge rows and on `edges.nodes()`, from which
    `fact_neighbors` and `fact_search` derive their nodes. Neither was built: the
    trace shipped, the edge did not, and that is the decision rather than the
    open question this node was annotated as when the ruling was still owed.

    So the fence is permanent unless the reopen trigger is met —
    `contradiction_trace_coverage` reporting a trace count above 0 over the live
    corpus AND a demonstrated traversal gain, both halves, as written into
    `_contradiction_trace`'s docstring. Until then a red run here means the WRITE
    regressed by minting an edge row; it does not mean the ruling changed, and it
    is not licence to relax a guard to get to green.
    """
    facts_root, st, _vault = world
    _write_adjudicable_pair(facts_root)
    out = facts._fact_resolve_apply({"entity": "Lloyd"})
    assert out["traces_written"] == 1, out
    assert st.edges.active(types=[TRACE_KEY]) == []
    assert st.edges.count(active_only=False) == 0, "the resolve path wrote an edge row"


# ── #1596: the trace is on the advertised surface, not only in the write ──────
# #1596 also settled the ENDPOINT shape markdown-only (#1871); this header is
# about the advertised surface, and the ruling is named so an id sweep finds it.
#
# `fact_resolve_apply` has left a `conflicts_with` trace on every loser since
# #1544, and neither surface a client reads said so: the registered description
# promised only "mark `invalid_at` … and report which facts in which files it
# marked", and the `architecture/tools.md` row said the same in fewer words, while
# the result carried `traces_written` and the loser carried the winning fact. A
# caller therefore had to read the handler to learn that a resolution is
# recoverable at all (#1596 clause 1).

TRACE_COUNT_KEY = "traces_written"     # the key the result reports the count under


def _registered_tool(name: str):
    """One tool exactly as an MCP client receives it from `list_tools()`."""
    tools = {t.name: t for t in asyncio.run(facts.list_tools())}
    assert name in tools, sorted(tools)
    return tools[name]


def _tools_md_row(tool_name: str) -> str:
    """The single `architecture/tools.md` table row for `tool_name`."""
    rows = [ln for ln in (ROOT / "architecture" / "tools.md").read_text(
                encoding="utf-8").splitlines()
            if ln.startswith(f"| `{tool_name}` |")]
    assert len(rows) == 1, rows
    return rows[0]


def test_the_registered_description_names_the_trace_and_its_count():
    """Clause 1, first half: what a client can learn without reading the handler."""
    desc = _registered_tool("fact_resolve_apply").description or ""
    assert f"`{facts._CONTRADICTION_TRACE}`" in desc, (
        f"the advertised surface never names the trace key: {desc}")
    assert TRACE_COUNT_KEY in desc, (
        f"the advertised surface never names the returned count: {desc}")
    assert "loser" in desc, desc


def test_the_advertised_names_are_the_ones_the_write_produces(world):
    """Clause 1, the join: the description describes THIS handler's output.

    A description naming a key the result does not carry is worse than one naming
    nothing, so both promised names are checked against a real resolve run — the
    MCP registration on one side of the seam, the fact tree on the other.
    """
    facts_root, _st, _vault = world
    _write_adjudicable_pair(facts_root)
    desc = _registered_tool("fact_resolve_apply").description or ""
    out = facts._fact_resolve_apply({"entity": "Lloyd"})
    assert out["resolved"] == 1 and out[TRACE_COUNT_KEY] == 1, out
    assert f"`{facts._CONTRADICTION_TRACE}`" in desc, desc
    assert _traced_facts(facts_root) == [("Lloyd-state.md", "stat-002")], (
        "the description promises a trace the write does not leave")


def test_the_tools_md_row_says_the_same_thing():
    """Clause 1, second half: the human-readable row names trace and count too."""
    row = _tools_md_row("fact_resolve_apply")
    assert facts._CONTRADICTION_TRACE in row, row
    assert TRACE_COUNT_KEY in row, row
    assert "invalid_at" in row, "the row still has to say what the mark is"


def test_the_vault_overview_row_says_counts_and_offers_no_second_mode():
    """#3099 clause 4. `architecture/tools.md` is the human-facing half of the
    same advertisement, and it went stale beside the schema: its
    `vault_overview` row read "File counts per segment, or the most-linked
    notes" while `_vault_overview` counted files and nothing else. Nothing
    parsed that row before this node, which is why the stale half survived the
    schema's life unchanged — so the row is asserted through `_tools_md_row`
    (which pins the tool appearing EXACTLY once), states what the handler
    returns by key, and is then checked against the parameterless surface the
    MCP client is served."""
    row = _tools_md_row("vault_overview")
    for dead in ("most-linked", "hubs"):
        assert dead not in row, f"the doc row still offers a {dead!r} mode: {row}"
    assert "counts" in row and "`total_files`" in row, (
        f"the row must state the counts it actually returns, by key: {row}")
    cells = [c.strip() for c in row.strip().strip("|").split("|")]
    assert cells[2] == "—", f"the Required column says {cells[2]!r}: {row}"

    from agent_mcp import vault as vault_mod
    tool = next(t for t in asyncio.run(vault_mod.list_tools())
                if t.name == "vault_overview")
    assert tool.input_schema["properties"] == {}, (
        "the row's em dash and the served schema no longer agree: "
        f"{sorted(tool.input_schema['properties'])}")
    assert "`detail`" not in row, (
        "the row names the parameter the schema lost")


#: #1596's ruling, recorded 2026-09-30 from measurement: a resolved intra-entity
#: contradiction stays **markdown-only** — the per-record `conflicts_with` trace is
#: the representation of record, neither `EdgeStore` self-loop guard relaxes, and no
#: fact-granularity node id is minted. The reopen trigger lives in
#: `_contradiction_trace`'s own docstring, and
#: `test_the_endpoint_ruling_is_stated_in_the_shipped_prose` is what keeps this
#: file's prose from drifting back into asking the question again.
RULING = "markdown-only"

#: Words that mark a prose block as being about the endpoint shape, which #1596
#: settled markdown-only. Any block carrying one has to state that ruling — that is
#: how a stale pointer fails this file instead of shipping.
ENDPOINT_POINTER_MARKS = ("self-loop", "fact-granularity", "edge row")

#: framings that presented the ruling as still owed to somebody. Each needle is
#: assembled from fragments so this file cannot be the hit for the grep that proves
#: the phrasing is gone — the reason `#1769`'s test splits its needle the same way.
OPEN_QUESTION_FRAMINGS = (
    "for a person to " + "rule on",
    "is open, " + "now",
    "puts to a " + "person",
    "when #" + "1596's ruling lands",
    "the test that has to " + "change",
    "ruling " + "#1596 now carries",
    "_while_" + "1593_is_unruled",
)


def _flat(text: str) -> str:
    """Prose with its line wrapping folded away, so a phrase is matched whole.

    Every instance of the framings below wrapped mid-phrase, and the line-oriented
    form of the tree-wide check that #1871's triage recorded as the premise grep
    reported nothing about the wrapped one while that claim was shipped.
    """
    return " ".join(text.split())


def _prose_blocks(src: str) -> list[str]:
    """Every module-level prose block in a file: unindented `#` runs and docstrings.

    Prose here travels in two shapes — a `#:` block above a module constant, or a
    header comment above a section of tests, and a docstring — and #1596's round put
    a pointer in both, so a check that reads only `inspect.getdoc` of one function
    sees one of the four it is grading. An indented `#` line is a step marker inside
    a test body rather than a pointer: sweeping those would turn the endpoint-shape
    check into a hunt for the word "markdown-only" under every comment that happens
    to mention an endpoint, which grades the prose of the test rather than the
    shipped claim.
    """
    blocks: list[str] = []
    run: list[str] = []
    for line in src.splitlines():
        if line.startswith("#"):
            run.append(line.lstrip("#").strip())
        elif run:
            blocks.append(" ".join(run))
            run = []
    if run:
        blocks.append(" ".join(run))
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef)):
            doc = ast.get_docstring(node)
            if doc:
                blocks.append(doc)
    return blocks


def _comment_above(src: str, name: str) -> str:
    """The comment block immediately above the module-level binding `name`.

    `_CONTRADICTION_TRACE`'s pointer is a `#:` comment, invisible to `getdoc`, and
    it is the one line of shipped prose an MCP client never sees but every future
    reader of the key does.
    """
    lines = src.splitlines()
    at = next((i for i, ln in enumerate(lines)
               if re.match(rf"^{name}\b", ln)), None)
    assert at is not None, f"{name} is no longer a module-level binding"
    block: list[str] = []
    j = at - 1
    while j >= 0 and lines[j].strip().startswith("#"):
        block.append(lines[j].strip().lstrip("#").strip())
        j -= 1
    return " ".join(reversed(block))


def _shipped_prose_blocks() -> list[tuple[str, str]]:
    """Every module-level prose block of both files this ruling is written into,
    as `(flattened, raw)`.

    The two files are the two that carry a pointer: `agent_mcp/facts.py` holds the
    builder, and this file holds the section header and the fence docstring. Raw is
    kept beside the flattened form because an assertion that only prints folded prose
    cannot show the line break a reader has to find.
    """
    return [(_flat(b), b) for f in (facts.__file__, __file__)
            for b in _prose_blocks(Path(f).read_text(encoding="utf-8"))]


def test_the_endpoint_ruling_is_named_in_both_prose_shapes():
    """#1871 clause 1: the shipped prose states the ruling, in BOTH shapes.

    `#1596 settled the endpoint shape **markdown-only** on 2026-09-30`, and no edge
    row will ever be minted for an intra-entity pair. Two shapes because the
    `_CONTRADICTION_TRACE` pointer is a `#:` comment — invisible to `getdoc`, never
    sent to an MCP client, and read by every human who opens the key.

    Falsified by reverting either block of `agent_mcp/facts.py` prose to what #1596's
    round shipped: the docstring then names no ruling and the comment offers the join
    key to "whoever rules on" the design.
    """
    doc = inspect.getdoc(facts._contradiction_trace) or ""
    flat_doc = _flat(doc)
    assert RULING in flat_doc, (
        "the trace docstring does not name the ruling, so a reader cannot tell "
        f"whether the endpoint shape is still owed: {doc}")
    assert "no edge row will ever be minted" in flat_doc, (
        "the docstring names the ruling but not what it forecloses, so a later "
        f"round can read 'markdown-only' as this week's convenience: {doc}")

    key_comment = _comment_above(
        Path(facts.__file__).read_text(encoding="utf-8"), "_CONTRADICTION_TRACE")
    assert RULING in key_comment, (
        "the trace-key comment no longer states the ruling — it is the pointer a "
        f"reader of the constant itself sees: {key_comment}")
    assert "no edge row" in key_comment, (
        "the trace-key comment offers the shared spelling as a join key again, "
        f"which is the framing that invited a round to use it: {key_comment}")


def test_the_endpoint_ruling_is_not_asked_as_an_open_question():
    """#1871 clause 2: nothing shipped still asks what #1596 settled markdown-only.

    The predecessor of this node asserted `"#1596's endpoint design" in src` — prose
    pinning an open item, which is a claim with an expiry date that expired the
    moment the ruling landed. What is pinned now is the opposite: the open framings
    are ABSENT. It fails when a round re-asks, which is the same event seen from the
    side that keeps shipping prose honest.

    Matching is whole-phrase on folded prose, and the same needles are re-run against
    the whole tree with `git grep -F`: every shipped instance wrapped mid-phrase,
    which is how a line-oriented grep reported nothing about the wrapped open-item
    framing while that claim was in the file.
    """
    own = Path(__file__).read_text(encoding="utf-8")
    for needle in OPEN_QUESTION_FRAMINGS:
        assert needle not in _flat(Path(facts.__file__).read_text(encoding="utf-8")), (
            f"{needle!r} is back in agent_mcp/facts.py: the endpoint shape was "
            "settled markdown-only by #1596 on 2026-09-30 and must not be re-opened "
            "in prose")
        assert needle not in _flat(own), (
            f"{needle!r} is back in this file's prose — the module header, this "
            "section's fence docstring or this node's own text")

    out = subprocess.run(
        ["git", "grep", "-rln", *sum([["-e", n] for n in OPEN_QUESTION_FRAMINGS], [])],
        cwd=str(ROOT), capture_output=True, text=True)
    assert out.returncode in (0, 1), out.stderr
    assert not out.stdout.strip(), (
        "these lines still present the endpoint shape as owed to someone:\n"
        + out.stdout)

    # A positive control on the instrument, not on the needles. #1769's lesson: a
    # `git grep -e` whose needle list is silently empty exits 1, which is the exact
    # output a clean sweep produces — so absence alone is not evidence the command
    # could have found anything. The same command shape, run on a phrase that IS
    # shipped, has to name the file; if it does not, the sweep above proves nothing.
    assert OPEN_QUESTION_FRAMINGS, "the framing list is empty, so the sweep proves 0"
    control = subprocess.run(
        ["git", "grep", "-rln", "-e", RULING, "--", "agent_mcp/facts.py"],
        cwd=str(ROOT), capture_output=True, text=True)
    assert control.returncode == 0 and "facts.py" in control.stdout, (
        f"the same `git grep -e` shape cannot find a phrase that IS shipped "
        f"(rc={control.returncode!r}, out={control.stdout.strip()!r}): its silence "
        "above is not a clean bill")


def test_the_endpoint_ruling_trigger_names_the_counter_it_reads():
    """#1871 clause 3: the reopen trigger is bounded, and measurable from code.

    Stated inside `_contradiction_trace`'s own docstring: revisit the graph
    representation only if `contradiction_trace_coverage` reports a trace count above
    0 over the live corpus AND putting the pair in the graph demonstrates a traversal
    gain. Both halves, because the first alone buys the ability to express a row that
    nothing writes.

    Both halves AND the instrument are asserted inside ONE paragraph. The counter's
    name also appears in the paragraph above, describing what counts the records
    today, so the whole-docstring form of this check stayed green while I deleted the
    instrument from the trigger sentence alone — measured, not hypothesised.
    """
    doc = inspect.getdoc(facts._contradiction_trace) or ""
    trigger = [_flat(par) for par in doc.split("\n\n")
               if "above 0" in _flat(par) and "traversal gain" in _flat(par)]
    assert trigger, (
        "no paragraph of the docstring states both halves of the bounded trigger — "
        f"a trace count above 0 AND a demonstrated traversal gain: {doc}")
    assert "contradiction_trace_coverage" in trigger[0], (
        "the trigger states a threshold without the instrument that measures it, so "
        f"nobody can tell whether it has fired: {trigger[0]}")

    counter = ROOT / "scripts" / "memory" / "knowledge-health-report.py"
    assert "def contradiction_trace_coverage" in counter.read_text(
        encoding="utf-8"), (
        "the counter the trigger reads is gone or renamed: the first half of the "
        "trigger can no longer be measured, which silently un-bounds it")


def test_the_endpoint_ruling_sweep_covers_every_endpoint_pointer():
    """#1871 clause 5, first half: a stale pointer fails this file, it does not ship.

    #1596's round — which settled the endpoint shape markdown-only — put pointers in
    two shapes and this item's list named four of the
    five — the section header above these tests was the fifth, unpinned by anything,
    so a round that reworded it would have gone unnoticed and a round that did not
    left a fifth open-question block behind. So the rule is not "these four lines say
    the ruling" but a sweep: any module-level prose block in either file that carries
    an endpoint-shape mark — one of ENDPOINT_POINTER_MARKS —
    has to state the ruling in the same block.

    The count floor is the non-vacuity control, and it is on the denominator rather
    than on a needle: five blocks qualified when this landed, so four blocks found
    means a pointer stopped being read, which is the failure this sweep exists for.
    """
    blocks = [(flat, raw) for flat, raw in _shipped_prose_blocks()
              if any(m in raw for m in ENDPOINT_POINTER_MARKS)]
    assert len(blocks) >= 4, (
        f"the endpoint-shape sweep found only {len(blocks)} block(s) across the two "
        "files. It existed to police five (#: key comment, trace docstring, section "
        "header, fence docstring, two constant comments); a smaller count means a "
        "pointer shape stopped being read, and a sweep that reads none passes "
        "vacuously")
    for flat, raw in blocks:
        assert RULING in flat, (
            "a pointer about the endpoint shape states no ruling, which is the "
            f"stale-pointer state this item closed: {raw}")


def test_the_endpoint_ruling_cites_the_two_self_loop_guard_lines():
    """#1871 clause 5, second half: the guard line numbers in that markdown-only
    ruling's prose are the guards themselves.

    Both shipped pointers cited lines 704-705 of `app/kg_store.py` for guards already
    at 719 and 867 — the same rot class as a stale ruling, arriving on the same
    schedule, and invisible to a reader who trusts the citation while checking whether
    the self-loop refusal is still there. So every line this prose cites for the
    guards must be a line that really holds `if src == tgt`, and BOTH guards must be
    cited: one correct number still leaves the other unfindable.

    Read off the prose blocks, not the whole file: the first version scanned the raw
    source and failed on this file's own history comment, which quotes the rotted
    `704-705` deliberately to explain the rot. A check that grades its own commentary
    is not grading the prose.
    """
    guard_src = (ROOT / "app" / "kg_store.py").read_text(encoding="utf-8")
    guards = {i for i, ln in enumerate(guard_src.splitlines(), 1)
              if "if src == tgt" in ln}
    assert len(guards) == 2, (
        f"expected the two self-loop guards #1596's markdown-only ruling refuses to relax, found "
        f"{sorted(guards)} — this check is out of date with the file it reads")

    cited: set[int] = set()
    for flat in (f for f, _ in _shipped_prose_blocks() if "kg_store" in f):
        cited |= {int(n) for n in re.findall(r"kg_store\.py:(\d+)", flat)}
    assert cited, "neither file cites a guard line any more, so this checks nothing"
    assert cited <= guards, (
        f"prose cites {sorted(cited - guards)} which is not a self-loop guard line — "
        f"the guards are at {sorted(guards)}")
    assert cited == guards, (
        f"prose cites {sorted(cited)} but the guards are at {sorted(guards)}: the "
        "uncited one is unfindable by the next reader")


def test_the_endpoint_ruling_sweeps_every_mention_of_the_item_that_settled_it():
    """#1871 clause 5, third half: naming the item means stating its markdown-only
    decision.

    Narrower than the endpoint-mark sweep and aimed at the rot that produced this
    item: #1596's own round shipped four pointers naming #1593 as the authority for
    the endpoint representation while #1593 sat CLOSED with the ruling unmade. So any
    module-level prose block in either file that names #1593 or #1596 has to state the
    ruling in the same block — a closed item's id may appear beside a decision, never
    beside a question. No exemption list, because an exemption is the hole the next
    stale pointer is written into.

    The floor is the denominator: ten blocks named an item id when this landed, so a
    drop means a block stopped being read rather than the rot being fixed.
    """
    ITEM_IDS = ("#1593", "#1596")
    blocks = [(flat, raw) for flat, raw in _shipped_prose_blocks()
              if any(i in raw for i in ITEM_IDS)]
    assert len(blocks) >= 8, (
        f"the item-id sweep read {len(blocks)} block(s); ten qualified when this "
        "landed, so a smaller number is a prose shape going unread, not a cleanup")
    for flat, raw in blocks:
        assert RULING in flat, (
            "a block names the item that settled the endpoint shape but not what it "
            f"settled it to — the #1593-pointing-at-a-closed-item state again: {raw}")


def test_the_fence_names_itself_permanent_and_points_at_the_trigger():
    """#1871 clause 4: the fence reads as a decision, not as a to-do.

    Asserted about the shipped node rather than restated as a comment: its name must
    not claim the ruling is unmade, and its docstring must say the fence is permanent
    AND name the reopen trigger, so a reader who finds a red run learns to look for a
    WRITE regression instead of permission to relax a guard. Both halves are needed:
    a docstring that only says "permanent" hides the way back, and one that only names
    the trigger reads like an invitation.
    """
    fence = "test_a_resolution_mints_no_edge_row_under_the_markdown_only_ruling"
    node = globals().get(fence)
    assert node is not None, (
        f"{fence} is gone: the fence on the markdown-only ruling has to exist")
    assert "_while_" + "1593_is_unruled" not in fence, (
        "the fence's own name still claims the ruling is unmade")
    doc = _flat(inspect.getdoc(node) or "")
    assert RULING in doc, f"the fence docstring does not name the ruling: {doc}"
    assert "permanent" in doc, (
        f"the fence docstring does not say the fence is permanent: {doc}")
    assert "contradiction_trace_coverage" in doc and "above 0" in doc, (
        "the fence docstring does not name the bounded reopen trigger, so 'permanent' "
        f"has no stated end condition: {doc}")
    assert "and st." not in doc and "has to change" not in doc, (
        f"the fence docstring still tells the next round to edit it: {doc}")


# ---------------------------------------------------------------------------
# Section: the loaded-memory index as a corrections source (#2789).
#
# `memory/corrections.md` has held no entry since 2026-05-08 and the pass has
# printed `[corrections] 0 signals in window: log stale since 2026-05-08` on
# every night since, while rulings the operator issued and that WERE honoured sat
# in `lloyd/MEMORY.md` as dated `[feedback]` bullets — 12 of them, 4 inside a
# 30-day window measured on 2026-10-15. A dry channel and a live channel one file
# away read identically, which is the blindness this section pins shut.
# ---------------------------------------------------------------------------


def _memory_index(path, feedback, others=(), *, front=""):
    """Write a `lloyd/MEMORY.md`-shaped loaded-memory index.

    `feedback` is a list of `(date_or_None, text)` and becomes `- [feedback]
    (<date>): <text>` bullets — the date inline, exactly as the live index writes
    it, because the inline stamp is the thing the reader has to find. `others` is
    the list of `(tag, text)` `[project]`/`[reference]` index lines that are NOT
    corrections. Neither list is touched: whether a bullet carries a date and which
    tag it wears are the two variables under test.
    """
    body = ((front if front.startswith("---") else f"---\n{front}---\n")
            if front else "")
    body += "---\ntype: note\n---\n\n# Lloyd Long-Term Memory\n\n## Key Knowledge\n\n"
    for date, text in feedback:
        stamp = f" ({date})" if date else ""
        body += f"- [feedback]{stamp}: {text}\n"
    for tag, text in others:
        body += f"- [{tag}]: {text}\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def test_the_memory_index_is_a_third_corrections_source_in_the_run_record(world):
    """The channel is fed by the surface corrections actually land on.

    `corrections_paths()` has to name `lloyd/MEMORY.md` beside the two logs it
    already read, and a run's record has to list all three in
    `corrections_paths_read` — because the record is what the nightly job and the
    owed-check read back, and a source that is read but not named is a source that
    cannot be audited.
    """
    facts_root, st, vault_root = world
    _write_facts(facts_root, "TTS", "state",
                 [{"fact": "TTS built-in voices return 500 errors.", "created_at": _days_ago(4)}])
    _reindex(st, facts_root)

    names = [str(p) for p in fi.corrections_paths()]
    assert names == [str(vault_root / "memory" / "corrections.md"),
                     str(vault_root / "lloyd" / "USER.md"),
                     str(vault_root / "lloyd" / "MEMORY.md")], names
    assert len(names) == len(set(names)), f"a source is listed twice: {names}"

    rec = fi.run_improvement(sources=("corrections",))
    assert rec["corrections_paths_read"] == sorted(names), rec["corrections_paths_read"]
    # The record's per-source block covers every path it claims to have read: a
    # `paths_read` longer than `corrections_sources` would be a log named as
    # consulted that nothing was ever measured in.
    assert sorted(rec["corrections_sources"]) == sorted(names), sorted(rec["corrections_sources"])


def test_only_a_feedback_bullet_in_a_memory_index_counts_as_a_correction(world):
    """12 `[feedback]` bullets among 87 tagged index lines are 12 entries.

    The live `lloyd/MEMORY.md` census on 2026-10-15 is 87 tagged bullets: 12
    `[feedback]`, 73 `[project]`, 2 `[reference]`. Counting the other 75 would
    report 75 corrections the operator never made — the same class of falsehood as
    counting a heading's standing prose as an entry — and the number would look
    like a busy fortnight rather than an index.
    """
    facts_root, st, vault_root = world
    _write_facts(facts_root, "TTS", "state",
                 [{"fact": "TTS built-in voices return 500 errors.", "created_at": _days_ago(4)}])
    _reindex(st, facts_root)
    index = vault_root / "lloyd" / "MEMORY.md"

    # 12 feedback + 73 project + 2 reference = 87 tagged lines, the live census.
    _memory_index(index,
                  [(_ago(2 + i), f"ruling {i} on the TTS surface") for i in range(12)],
                  [("project", f"state note {i} mentions TTS") for i in range(73)]
                  + [("reference", f"where note {i} lives") for i in range(2)])
    rec = fi.run_improvement(sources=("corrections",))
    src = rec["corrections_sources"][str(index)]
    assert src["entries"] == 12, src
    assert src["entries"] != 87, "the whole index was counted as corrections"
    assert src["undated"] == 0, src
    assert src["status"] == "entries", src          # in-window, and one names TTS
    assert src["in_window"] == 12, src              # all 12 sit at 2..13 days back
    assert rec["corrections_status"] == "signals", rec["corrections_status"]
    # `seen` is shared across logs, so the twelve bullets naming TTS are one signal.
    assert rec["signals"] == 1, rec["signals"]

    # An index of ONLY `[project]`/`[reference]` lines names TTS in every bullet and
    # still yields no entries, no signals, and the honest `empty` verdict: the file
    # parsed fine, it just holds no operator ruling.
    _memory_index(index, [], [("project", "TTS built-in voices return 500 errors.")
                              for _ in range(73)]
                         + [("reference", "TTS lives in agent-services") for _ in range(2)])
    rec = fi.run_improvement(sources=("corrections",))
    src = rec["corrections_sources"][str(index)]
    assert (src["entries"], src["signals"]) == (0, 0), src
    assert src["status"] == "empty", src


def test_a_feedback_bullet_is_dated_from_its_inline_stamp_and_an_undated_one_falls_back(world):
    """The inline `(YYYY-MM-DD)` is the clock; a missing one takes the one leg.

    An inline stamp inside `window_days` admits the entry, and the same shape
    stamped outside it does not — the date is the entry's own, so an index bullet
    cannot be made current by editing the file. A bullet with NO stamp still goes
    through the single documented fallback leg (`_file_fallback_date`) and is
    reported in `corrections_undated_fallback`, never silently dropped and never
    given a date invented at parse time.
    """
    facts_root, st, vault_root = world
    _write_facts(facts_root, "TTS", "state",
                 [{"fact": "TTS built-in voices return 500 errors.", "created_at": _days_ago(4)}])
    _reindex(st, facts_root)
    index = vault_root / "lloyd" / "MEMORY.md"
    outside = _ago(400)
    _memory_index(index, [(_ago(2), "TTS status must be proven by a synthetic request"),
                          (outside, "TTS used to fall back to built-in voices")])
    rec = fi.run_improvement(sources=("corrections",))
    src = rec["corrections_sources"][str(index)]
    assert (src["entries"], src["in_window"], src["outside_window"]) == (2, 1, 1), src
    assert src["newest_entry"] == _ago(2), (
        f"newest_entry must be the inline stamp, not the file clock: {src}")
    # `rec["signals"]` is a count; the list is the reader's own return, and the
    # evidence line is where the entry's own date has to appear.
    sig = fi.read_correction_signals()
    assert [s["entity"] for s in sig] == ["TTS"], sig
    assert sig[0]["corrections_path"] == str(index), sig[0]
    assert sig[0]["entry_date_origin"] == "entry", sig[0]
    assert sig[0]["evidence"].startswith(_ago(2)), sig[0]["evidence"]
    assert outside not in json.dumps(sig), (
        f"the out-of-window bullet's own stamp leaked into the evidence: {sig}")

    # The undated leg, unchanged and still single: one bullet with no stamp, in a
    # file whose only clock is its front matter, is admitted BY that clock and says
    # so in `corrections_undated_fallback`.
    _memory_index(index, [(_ago(2), "TTS status must be proven by a synthetic request"),
                          (None, "TTS verdicts need a synthetic request")],
                  front=f"timestamp: '{_ago(1)}T09:00:00'\n")
    rec = fi.run_improvement(sources=("corrections",))
    src = rec["corrections_sources"][str(index)]
    assert (src["entries"], src["undated"], src["in_window"]) == (2, 1, 2), src
    fb = rec["corrections_undated_fallback"]
    assert fb["undated"] == 1 and fb["admitted"] == 1, fb
    assert fb["date"] == _ago(1) and fb["origin"] == "front_matter:timestamp", fb


def test_the_cli_prints_one_corrections_line_per_source_with_its_own_counts(
        world, monkeypatch, capsys):
    """Three logs, three lines, each with its own counts — never one channel verdict.

    The block this replaces printed a single age for the whole channel, taken from
    `corrections_stale_since`, which is the newest entry across every stale log.
    With a heading log last written 400 days back, a standing-prose log, and an
    index carrying in-window rulings, that line read `log stale since <400 days
    ago>` while the run had in fact just read two fresh corrections — and the same
    words appeared for a run that read nothing at all. Each line now carries the
    entries / in-window / signals counts of the log it names.
    """
    facts_root, st, vault_root = world
    _write_facts(facts_root, "TTS", "state",
                 [{"fact": "TTS built-in voices return 500 errors.", "created_at": _days_ago(4)}])
    _reindex(st, facts_root)
    stale = _ago(400)
    _corrections_log(vault_root / "memory" / "corrections.md", [(stale, "TTS")])
    _standing_log(vault_root / "lloyd" / "USER.md",
                  ["**Standing**: a loaded-memory line names its source document"],
                  front=f"timestamp: '{_ago(3)}T09:00:00'\n")
    _memory_index(vault_root / "lloyd" / "MEMORY.md",
                  [(_ago(2), "TTS status must be proven by a synthetic request"),
                   (_ago(5), "TTS verdicts need a synthetic request")])

    spec = importlib.util.spec_from_file_location("fact_improvement_cli_per_source",
                                                  _SCRIPT_PATH)
    cli = importlib.util.module_from_spec(spec)
    sys.modules["fact_improvement_cli_per_source"] = cli
    spec.loader.exec_module(cli)
    monkeypatch.setattr(sys, "argv", ["fact-improvement.py", "--sources", "corrections"])
    assert cli.main() == 0
    out = capsys.readouterr().out

    per_source = [ln for ln in out.splitlines() if ": entries=" in ln
                  and ln.startswith("[corrections] ")]
    assert len(per_source) == 3, out
    by_path = {ln.split("[corrections] ", 1)[1].split(": ", 1)[0]: ln for ln in per_source}
    assert set(by_path) == {str(vault_root / "memory" / "corrections.md"),
                            str(vault_root / "lloyd" / "USER.md"),
                            str(vault_root / "lloyd" / "MEMORY.md")}, sorted(by_path)

    # Each line's counts are ITS OWN: the stale log says so on its own line, and
    # the index that carried two in-window rulings is never called stale.
    stale_line = by_path[str(vault_root / "memory" / "corrections.md")]
    assert "entries=1" in stale_line and "in_window=0" in stale_line, stale_line
    assert f"log stale since {stale}" in stale_line, stale_line
    index_line = by_path[str(vault_root / "lloyd" / "MEMORY.md")]
    assert "entries=2" in index_line and "in_window=2" in index_line, index_line
    assert "signals=1" in index_line, (
        f"both rulings name TTS and TTS is registered, so one signal is the count: {index_line}")
    assert "stale" not in index_line, index_line
    # The channel as a whole is not stale, and no line may say it is.
    assert "0 signals in window" not in out, out
    assert out.count("log stale since") == 1, out


# ---------------------------------------------------------------------------
# Section: the corrections reader says what it STEPPED OVER (#4681).
#
# `_index_feedback_entries` admits `[feedback]` and passes over every other tagged
# bullet. That admission rule is #2789's settled ruling and this section does not
# touch it — what it pins is that the pass-over became a number. Measured on the
# live `lloyd/MEMORY.md` on 2026-11-28: 101 dated tagged bullets — 10 `[feedback]`,
# 89 `[project]`, 2 `[reference]` — newest `[feedback]` 2026-11-10, newest
# `[project]` 2026-11-27, 12 of the not-admitted bullets dated after the newest
# admitted one. The run record published `entries: 10, newest_entry: 2026-11-10`
# and nothing else, so a fortnight of corrections written under a tag the reader is
# built to skip was indistinguishable from a fortnight in which the operator said
# nothing — the exact "quiet fortnight" reading `read_correction_signals`' docstring
# says the channel exists to prevent.
# ---------------------------------------------------------------------------


def _memory_index_typed(path, feedback, others=(), *, front=""):
    """Write a loaded-memory index whose NON-feedback bullets carry inline dates.

    `_memory_index` above writes `[project]`/`[reference]` lines with no stamp, which
    is the shape #2789's census was taken in on 2026-10-15. The live index is not that
    shape: every tagged bullet there leads with `(YYYY-MM-DD)` after the tag, and 12 of
    the `[project]` bullets measured on 2026-11-28 are dated after the newest
    `[feedback]` bullet. A test that wants to name the NEWEST SKIPPED DATE has to be
    able to date the skipped bullets, which the older helper cannot write.

    `feedback` is a list of `(date_or_None, text)`; `others` is a list of
    `(tag, date_or_None, text)` where tag is `project` or `reference`. Neither list is
    modified: which tag a bullet wears and whether it carries a stamp are the two
    variables under test.
    """
    body = ((front if front.startswith("---") else f"---\n{front}---\n")
            if front else "")
    body += "---\ntype: note\n---\n\n# Lloyd Long-Term Memory\n\n## Key Knowledge\n\n"
    for date, text in feedback:
        stamp = f" ({date})" if date else ""
        body += f"- [feedback]{stamp}: {text}\n"
    for tag, date, text in others:
        stamp = f" ({date})" if date else ""
        body += f"- [{tag}]{stamp}: {text}\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def _live_census_index(path):
    """`lloyd/MEMORY.md`-shaped index carrying the #4681 census, dated relatively.

    10 `[feedback]` + 89 `[project]` + 2 `[reference]` = 101 tagged bullets, of which
    91 are not corrections; newest admitted `_ago(18)` (the 18-day-old newest_entry the
    item reports), newest skipped `_ago(1)`, and exactly 12 of the skipped bullets
    dated after the newest admitted one. The 12 name no entity: this fixture is for
    counting, and the entity question is clause 4's.
    """
    newer = [(_ago(i + 1), f"state note {i} about the surface") for i in range(12)]
    older = [(_ago(60 + i), f"state note {12 + i} about the surface")
             for i in range(77)]
    others = ([("project", d, t) for d, t in newer]
              + [("project", d, t) for d, t in older]
              + [("reference", _ago(200), "where the index lives"),
                 ("reference", _ago(201), "where the ledger lives")])
    feedback = ([(_ago(18), "a ruling about the memory index itself")]
                + [(_ago(100 + i), f"older ruling {i} about the index")
                   for i in range(9)])
    assert len(feedback) == 10 and len(others) == 91, "the census this mirrors"
    return _memory_index_typed(path, feedback, others)


def test_an_index_source_reports_the_tagged_bullets_it_did_not_admit(world):
    """Clause 1: the per-source block counts the step-over, not just the admission.

    `entries: 10` on an index holding 101 tagged bullets is a true statement about the
    admitted class and a false statement about the file: with nothing naming what was
    passed over, it is the same record an index of 10 bullets and nothing else would
    produce. The two fields the clause asks for — how many tagged bullets were not
    admitted, and the newest inline date among them — are what make an index holding
    89 `[project]` + 2 `[reference]` lines distinguishable from one holding none,
    without re-reading the vault.
    """
    facts_root, st, vault_root = world
    _write_facts(facts_root, "TTS", "state",
                 [{"fact": "TTS built-in voices return 500 errors.",
                   "created_at": _days_ago(4)}])
    _reindex(st, facts_root)
    index = vault_root / "lloyd" / "MEMORY.md"
    _live_census_index(index)
    manual = vault_root / "memory" / "corrections.md"
    manual.write_text("---\ntype: note\n---\n\n# Operator Corrections\n\n"
                      "Nothing here.\n", encoding="utf-8")

    assert fi.read_correction_signals() == [], (
        "the 10 `[feedback]` bullets name no registered entity, so nothing here is a "
        f"signal: {fi.last_corrections_read()}")
    src = fi.last_corrections_read()["sources"][str(index)]
    assert src["entries"] == 10, src
    assert src["newest_entry"] == _ago(18), src
    assert src["admitted_class"] == "feedback", src
    assert src["skipped"] == 91, src
    assert src["newest_skipped"] == _ago(1), src
    # The half the item's headline is about: not 91 bullets "newer than the newest
    # admitted one", but 12. The count and the date answer different questions and the
    # record carries both.
    assert src["skipped_newer"] == 12, src

    # The same read over a source with NO tagged bullet: zero entries the same way,
    # and now a different count. Before this change both blocks said only
    # `entries: 0/10` and a reader could not tell the two files apart from the record.
    other = fi.last_corrections_read()["sources"][str(manual)]
    assert (other["skipped"], other["newest_skipped"], other["admitted_class"]) == (
        0, None, None), other


def test_the_skipped_tagged_count_survives_into_the_written_record(world):
    """Clause 2: the fields reach the JSON the pass writes, not just the in-memory read.

    `last_corrections_read()` is process-local; `corrections_sources` in
    `~/lloyd-data/_pipeline/improvement/<run>.json` is what the nightly report and the
    owed-check read back, and it is where #4681's staleness was measured from. A field
    that stops at the reader is a field nobody downstream can see. The assertion that
    this is NOT a staleness fix in disguise is the `corrections_newest_entry` line
    below: the published channel date stays the newest ADMITTED entry, so a skipped
    `[project]` date can never quietly move the channel's staleness marker.
    """
    facts_root, st, vault_root = world
    _write_facts(facts_root, "TTS", "state",
                 [{"fact": "TTS built-in voices return 500 errors.",
                   "created_at": _days_ago(4)}])
    _reindex(st, facts_root)
    index = vault_root / "lloyd" / "MEMORY.md"
    _live_census_index(index)

    rec = fi.run_improvement(sources=("corrections",))
    assert rec["corrections_sources"][str(index)]["skipped"] == 91, rec["corrections_sources"]
    persisted = sorted(Path(fi.RECORD_DIR).glob("*.json"))[-1]
    saved = json.loads(persisted.read_text(encoding="utf-8"))
    src = saved["corrections_sources"][str(index)]
    assert src["skipped"] == 91, src
    assert src["newest_skipped"] == _ago(1), src
    assert src["skipped_newer"] == 12, src
    assert src["admitted_class"] == "feedback", src
    assert saved["corrections_newest_entry"] == _ago(18), (
        "the channel's published newest entry is the newest ADMITTED bullet; the "
        "skipped date is reported beside it, never in its place")
    # A source with no tagged bullets carries the keys too, at zero: a record where
    # the key is absent for one file and present for another is a record a reader has
    # to special-case, and an absent key reads as "0" only to whoever wrote the code.
    manual_src = saved["corrections_sources"][
        str(vault_root / "memory" / "corrections.md")]
    assert manual_src["skipped"] == 0 and manual_src["newest_skipped"] is None, (
        manual_src)


def test_the_cli_states_the_admitted_class_and_the_bullets_it_skipped(
        world, monkeypatch, capsys):
    """Clause 3: the per-source stdout line says which class it admitted and what that cost.

    A 1-signal night printed `entries=10 in_window=2 signals=1` and stopped, which is
    the line that got read as a quiet fortnight. The suffix here is the whole product:
    the admitted tag class, the count of tagged bullets it did not admit, and the newest
    date among them — the item's option (b), landed as text rather than as a rule
    change.
    """
    facts_root, st, vault_root = world
    _write_facts(facts_root, "TTS", "state",
                 [{"fact": "TTS built-in voices return 500 errors.",
                   "created_at": _days_ago(4)}])
    _reindex(st, facts_root)
    index = vault_root / "lloyd" / "MEMORY.md"
    _live_census_index(index)
    manual = vault_root / "memory" / "corrections.md"
    manual.write_text("---\ntype: note\n---\n\n# Operator Corrections\n\n"
                      "## 2026-05-08 14:37 PDT — TTS voice fallback\n\nprose\n",
                      encoding="utf-8")

    spec = importlib.util.spec_from_file_location("fact_improvement_cli_skipped",
                                                  _SCRIPT_PATH)
    cli = importlib.util.module_from_spec(spec)
    sys.modules["fact_improvement_cli_skipped"] = cli
    spec.loader.exec_module(cli)
    monkeypatch.setattr(sys, "argv", ["fact-improvement.py", "--sources", "corrections"])
    assert cli.main() == 0
    out = capsys.readouterr().out

    per_source = [ln for ln in out.splitlines()
                  if ln.startswith("[corrections] ") and ": entries=" in ln]
    by_path = {ln.split("[corrections] ", 1)[1].split(": ", 1)[0]: ln
               for ln in per_source}
    line = by_path[str(index)]
    # The counts that were already there are unchanged — the suffix is additive.
    assert "entries=10" in line and "in_window=1" in line, line
    assert "admitted class: [feedback] only" in line, line
    assert "91 tagged bullets not admitted" in line, line
    assert f"newest {_ago(1)}" in line, line
    assert f"12 of them newer than the newest admitted entry {_ago(18)}" in line, line
    # Only the index-shaped source gets the sentence: a heading log admits no tag
    # class at all, and claiming one there would be a false statement about a file
    # that has no tagged bullets to skip.
    manual_line = by_path[str(manual)]
    assert "admitted class" not in manual_line, manual_line
    assert "not admitted" not in manual_line, manual_line


def test_the_admission_rule_still_holds_while_the_skip_is_reported(world):
    """Clause 4: reporting the 91 bullets is not admitting them.

    Every `[project]` bullet here names the registered entity TTS and carries an
    in-window stamp — the population #4681 is actually about, and the population a
    reader tempted to widen the admitted class would reach for. The counter counts
    them and the admission rule still refuses them: 0 entries, 0 signals, the same
    honest `empty` status `test_only_a_feedback_bullet_in_a_memory_index_counts_as_a_correction`
    established, whose undated-`[project]` fixture this does not replace. In the
    mixed read the two `[feedback]` bullets and the 89 `[project]` bullets name the
    SAME entity, so a leak would show as 91 entries; it shows as 2.
    """
    facts_root, st, vault_root = world
    _write_facts(facts_root, "TTS", "state",
                 [{"fact": "TTS built-in voices return 500 errors.",
                   "created_at": _days_ago(4)}])
    _reindex(st, facts_root)
    index = vault_root / "lloyd" / "MEMORY.md"

    _memory_index_typed(
        index, [],
        [("project", _ago(i + 1), f"TTS state note {i}") for i in range(89)]
        + [("reference", _ago(i + 2), f"TTS lives in agent-services {i}")
           for i in range(2)])
    rec = fi.run_improvement(sources=("corrections",))
    src = rec["corrections_sources"][str(index)]
    assert (src["entries"], src["signals"]) == (0, 0), src
    assert src["status"] == "empty", src
    assert rec["signals"] == 0, rec["signals"]
    assert str(index) not in fi.last_corrections_read()["paths_yielding_signals"], (
        fi.last_corrections_read()["paths_yielding_signals"])
    # The new fields report the same 91 bullets the parser refused, and refusing them
    # is what the clause pins.
    assert src["skipped"] == 91, src
    assert src["newest_skipped"] == _ago(1), src
    # `skipped_newer` is None here, and that is the honest answer rather than a 0 or a
    # 91: nothing was admitted, so `newest_entry` is None and there is no earlier date
    # for a skipped bullet to be newer than. A 0 would read as "nothing arrived since"
    # and a 91 would invent a reference date the source never produced.
    assert src["skipped_newer"] is None, src
    assert src["newest_entry"] is None, src

    _memory_index_typed(
        index,
        [(_ago(2), "TTS verdicts need a synthetic end-to-end request"),
         (_ago(3), "TTS health is a channel, not a grep")],
        [("project", _ago(i + 1), f"TTS state note {i}") for i in range(89)]
        + [("reference", _ago(i + 2), f"TTS lives in agent-services {i}")
           for i in range(2)])
    rec = fi.run_improvement(sources=("corrections",))
    src = rec["corrections_sources"][str(index)]
    assert src["entries"] == 2, (
        f"the 89 `[project]` bullets naming TTS were admitted: {src}")
    assert src["signals"] == 1, src
    assert src["skipped"] == 91 and src["newest_skipped"] == _ago(1), src
    # Measured against the newest ADMITTED date (_ago(2), the feedback pair), exactly
    # one skipped bullet is newer: the `_ago(1)` one. The other 90 sit at _ago(2) or
    # older. This is the comparison the live channel needs — `newest_entry` is 18 days
    # old there and 12 `[project]` bullets post-date it — and it is a different number
    # from `skipped`, so the record keeps both.
    assert src["skipped_newer"] == 1, src


# ── recent_corrections_text: the renderer shared with the autoresearch proposer ──
# #2977, follow-through of #2789. `read_correction_signals` above consumes these
# three logs to NAME entities; this function renders the same three for a reader
# that has no KG to consult — the proposer prompt, whose whole corrections block
# used to be one file's 2,000-char tail.

def _no_correction_surfaces(vault_root):
    """The manual log and the USER.md log present and saying nothing, so a test that
    expects only one surface's line is not passing because two files are missing."""
    (vault_root / "memory" / "corrections.md").write_text(
        "---\ntype: note\n---\n\n# Operator Corrections\n\nNothing here.\n",
        encoding="utf-8")
    (vault_root / "lloyd" / "USER.md").write_text(
        "# User\n\n## corrections_log\n\nStanding prose only, no dated bullet.\n",
        encoding="utf-8")


def test_recent_corrections_text_labels_only_the_source_that_has_entries(world):
    """Every line carries the label of the surface it came from, and a surface with
    nothing to contribute adds no line AND no label: three headers over nothing
    would tell a reader the channel is empty in a way that reads as three quiet
    logs rather than two empty and one parsed to nothing.
    """
    facts_root, st, vault_root = world
    _no_correction_surfaces(vault_root)
    _corrections_log(vault_root / "memory" / "corrections.md",
                     [(_ago(3), "TTS stays on the local engine")])
    _memory_index(vault_root / "lloyd" / "MEMORY.md", [],
                  others=[("project", "The KG rebuild was abandoned in 34e3016.")])

    out = fi.recent_corrections_text()

    assert out.startswith("[memory/corrections.md] "), out
    assert "TTS stays on the local engine" in out, out
    assert "[lloyd/USER.md]" not in out, out
    assert "[lloyd/MEMORY.md]" not in out, out
    assert "Standing prose only" not in out, out
    assert "abandoned in 34e3016" not in out, out
    assert "\n" not in out, f"one entry in, one line out: {out!r}"


def test_recent_corrections_text_carries_a_memory_index_bullet_with_corrections_md_empty(world):
    """The case #2977 exists for. An operator ruling recorded ONLY as a dated
    `[feedback]` index line has to reach a caller that reads
    `memory/corrections.md`, and the `[project]` / `[reference]` lines sitting in the
    same file still may not: the tag is the whole difference between a correction and
    a remembered fact (#2789).
    """
    facts_root, st, vault_root = world
    _no_correction_surfaces(vault_root)
    _memory_index(vault_root / "lloyd" / "MEMORY.md",
                  [(_ago(2), "Never restart the engine from a round.")],
                  others=[("project", "The uptake probe table is usually swept."),
                          ("reference", "USER.md lines have a ledger.")])

    out = fi.recent_corrections_text()

    assert "[lloyd/MEMORY.md] " in out, out
    assert _ago(2) in out, out
    assert "Never restart the engine from a round." in out, out
    assert "usually swept" not in out, out
    assert "USER.md lines have a ledger" not in out, out
    assert "[memory/corrections.md]" not in out, out


def test_recent_corrections_text_is_bounded_by_limit_chars_and_stays_labelled(world):
    """Three logs together over the cap come back at or under it, and what survives
    is still entries with their labels — never an unlabelled raw tail, which is the
    failure this replaces. The cap is load-bearing: the proposer prompt documents a
    47,228-char render against a 131,072-token engine context, so an uncapped
    three-source block is an unbounded prompt.
    """
    facts_root, st, vault_root = world
    filler = "".join(f"correction {i} about the worker pool. " for i in range(40))
    _corrections_log(vault_root / "memory" / "corrections.md",
                     [(_ago(2), filler), (_ago(4), filler)])
    _standing_log(vault_root / "lloyd" / "USER.md", [f"- {_ago(3)}: {filler}"])
    _memory_index(vault_root / "lloyd" / "MEMORY.md", [(_ago(1), filler)])

    over = fi.recent_corrections_text(limit_chars=10 ** 6)
    assert len(over.splitlines()) == 4, over

    cap = 260
    out = fi.recent_corrections_text(limit_chars=cap)

    assert 0 < len(out) <= cap, f"{len(out)} chars against a cap of {cap}"
    for line in out.splitlines():
        assert re.match(r"^\[(memory/corrections\.md|lloyd/USER\.md|lloyd/MEMORY\.md)\] "
                        r"\d{4}-\d{2}-\d{2} ", line), line
    assert out.endswith("…"), f"a cut line is the only way to land under the cap: {out[-8:]!r}"


def test_recent_corrections_text_is_empty_when_no_surface_holds_a_correction(world):
    """An honest empty, so a caller writes `(none)` and not three labelled headers
    claiming surfaces that said nothing."""
    facts_root, st, vault_root = world
    _no_correction_surfaces(vault_root)
    _memory_index(vault_root / "lloyd" / "MEMORY.md", [],
                  others=[("project", "Only facts here.")])

    assert fi.recent_corrections_text() == ""


# ── the signals skill's pre-flight names the same three surfaces (#2977 clause 5) ──

_SIGNALS_SKILL = (Path.home() / "obsidian" / "skills" / "nightly-reflection-signals"
                  / "SKILL.md")


def _signals_preflight_section() -> str:
    """The `## Pre-Flight Data Load` section of the live signals skill, and only it.

    Fails rather than passing an absence, the way `test_ambient_inject` does for its
    skill. Scoped because the file-wide grep is useless here: `lloyd/MEMORY.md`
    already occurs six times in that 628-line file in unrelated prose (the #1070
    data-loss check, the probe rules), so a whole-file count of 6 was reported as
    evidence the pre-flight named the surface while item 1 loaded one file.
    """
    if not _SIGNALS_SKILL.exists():
        pytest.fail(f"the live vault is not at {_SIGNALS_SKILL.parent.parent.parent}")
    text = _SIGNALS_SKILL.read_text(encoding="utf-8")
    m = re.search(r"^## Pre-Flight Data Load\n(.*?)\n---\n", text, re.S | re.M)
    if not m:
        pytest.fail("the signals skill has no `## Pre-Flight Data Load` section")
    return m.group(1)


def test_the_signals_skill_preflight_names_every_corrections_surface():
    """Item 1 of the pre-flight load has to send this job to all three logs, because
    the manual log has held no entry since its newest `## 2026-05-08` heading while
    the other two have carried rulings — a job reading only the first reports a
    corrections channel that is quiet, which is the same misreading #2789 was filed
    for, one surface further along.
    """
    section = _signals_preflight_section()

    assert "memory/corrections.md" in section, section
    assert "lloyd/USER.md" in section, section
    assert "lloyd/MEMORY.md" in section, section
    # Each surface is named with the shape its entries take, so a reader who has the
    # file in hand can tell an entry from the prose sitting around it.
    assert "corrections_log" in section, section
    assert "[feedback]" in section, section
    # Positive control that the section is the real item list and not an empty
    # heading: item 2 of the same load names the daily notes.
    assert "memory/YYYY-MM-DD.md" in section, section
