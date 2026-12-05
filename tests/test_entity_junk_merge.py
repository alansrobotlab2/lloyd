"""#4782 clauses 3-5: the live-root junk-entity merge route.

`scripts/memory/entity_junk_merge.py` exists because #4361's owed purge was never a
purge. `kg_rebuild.py:708-710` only `record()`s a gate metric over
`REBUILD_FACTS = VAULT_DERIVED_ROOT / "facts-rebuild"` (`:57`) — the STAGING tree,
which did not exist at all on 2026-12-02 — so it can print `junk_entity_dirs 0`
forever while `VAULT_FACTS_ROOT` holds 24 ellipsis-named directories, all 24 of them
rows in `facts_idx` and served to retrieval today. Junk dirs leave the live tree only
through the whole-tree rename swap, and the last full rebuild was 2026-10-06.

Every tree here is a `tmp_path` tree. The route's own default is the LIVE root, and
the reason it ships dry-run is recorded in `nightly_extraction.py:136-147`: its
`clean_facts_directory` loop rmtree'd this exact tree on 2026-08-22 and took
`_relationships.json` (12,131 edges / 7,260 active), the merge history and the
hand-review state with no backup, because the tree is gitignored. Nothing in this file
may touch the real facts root either.

The #4873 section at the end of this file reads four stores that are OUTSIDE the facts
tree — the vault autonomy task dir, the `queue` table in `workers.db`,
`~/.config/systemd/user/` and `agent-services/supervisor/` — and reads them without
writing to any of them. Its fixture arms run against `tmp_path` trees, so the gate sees
them; the one arm that reads this machine's real stores is marked `live_vault`.
"""
import json
import pytest
import subprocess
import sys
import importlib.util
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
SCRIPT = REPO_ROOT / "scripts" / "memory" / "entity_junk_merge.py"
assert SCRIPT.exists(), f"the merge route is not where this test says: {SCRIPT}"

_spec = importlib.util.spec_from_file_location("entity_junk_merge", SCRIPT)
ejm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ejm)

from app.entity_naming import looks_like_junk_entity  # noqa: E402
from app.kg_store import KGStore  # noqa: E402
from app.paths import VAULT_DERIVED_ROOT, VAULT_FACTS_ROOT  # noqa: E402

# The tree #4361's gate measured: `kg_rebuild.py:57` binds REBUILD_FACTS to this, and
# it did not exist at all on 2026-12-02 while the live root held 24 clipped dirs.
STAGING_FACTS = VAULT_DERIVED_ROOT / "facts-rebuild"

# A truncated name with no full-name dir and no accepted prefix beside it: the
# predicate refuses it and nothing on the tree can receive its facts.
UNPAIRABLE = "NVIDIA N..."
# An entity name the shipped predicate accepts, used as the never-touched control.
CLEAN = "Nightly Reflection"


def fact_body(entity: str, n: int) -> str:
    """One valid per-entity fact file, in the shape `facts_idx` parses.

    Shaped from a real one (`facts/Eyal Bl/Eyal Bl-event.md`, read 2026-12-02): a
    `type: facts` document with a `facts:` list, then a body that names the entity a
    SECOND time in `# <name> - Category` and a third time in `**Entity:** <name>`.
    Those two body lines are why this fixture carries them: 66 of the first 400 fact
    files on the live tree contain a `**Entity:**` line, and a fixture that omitted it
    would leave `rewrite_entity`'s second prefix arm unexercised — the merged
    file would keep naming the clipped entity in prose a reader sees, while the test
    still reported a clean 12 rewrites.

    A file the parser rejects indexes as zero rows, and clause 5 would then pass for
    the wrong reason — 0 rows read as a clean removal whether or not anything was
    deleted — so the front matter is carried verbatim in shape, not approximated.
    """
    return (f"---\ntype: facts\nentity: {entity}\ncategory: state\nfacts:\n"
            f"- entity: {entity}\n  fact: Fact {n} about {entity}.\n"
            f"  confidence: 0.9\n  category: state\n  provenance: EXTRACTED\n"
            f"  source_doc: projects/lloyd/test-{n}.md\n  id: fact-{n:03d}\n---\n\n"
            f"# {entity} - State\n\n**Entity:** {entity}\n**Category:** state\n\n"
            f"## Facts\n\n### fact-{n:03d}\n\n"
            f"**Fact:** Fact {n} about {entity}.\n")


def tree(root, junk=(), accepted=(), sidecar=None):
    """Build a facts root. Each dir gets `<count>` unique fact files.

    Filenames carry the directory name, so two directories never collide unless a
    test asks for a collision on purpose — which is what makes the arithmetic in the
    `--apply` tests readable: a survivor gains exactly the refused dir's files.
    """
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    for group, names in (("junk", junk), ("accepted", accepted)):
        for i, name in enumerate(names):
            d = root / name
            d.mkdir(parents=True, exist_ok=True)
            for k in range(4 if group == "junk" else 2):
                (d / f"2026-11-17-{name}-fact-{k}.md").write_text(
                    fact_body(name, k))
            for entry, payload in (sidecar or {}).items():
                (d / entry).write_text(payload)
    return root


@pytest.fixture
def tmpdir():
    """A facts root under the OS temp dir, NOT under `tmp_path`.

    `tests/conftest.py` re-bases `tmp_path` inside the repository, and
    `app.paths` refuses to run against a path under a git checkout other than the
    main one (its worktree guard). A root inside the checkout would be refused on
    purpose, so this route's trees go to the OS temp dir — still throwaway, still
    never the live facts root.
    """
    d = Path(tempfile.mkdtemp(prefix="junk-merge-"))
    yield d
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def store(tmpdir):
    """A throwaway store, so an `--apply` reindex never opens the live one."""
    s = KGStore(tmpdir / "kg.sqlite")
    yield s
    s.close()


def facts_of(root, name):
    return len(list((Path(root) / name).glob("*.md")))


def _index(store, root):
    store.facts_idx.reindex(list(Path(root).rglob("*.md")), root=Path(root))


# ── Clause 3: the plan, and a dry run that moves nothing ─────────────────────

def test_every_refused_directory_is_printed_with_its_survivor(tmpdir, capsys):
    """Clause 3's report, read off stdout rather than off the return value.

    The pair count in the returned dict proves `run()` ran; it does not prove an
    operator was TOLD what would move. This report is the only interface an attended
    run has before it authorises an `--apply`, so each line is asserted as printed
    text, including which pairing rule fired.
    """
    root = tree(tmpdir / "facts",
                junk=["Eyal Bl...", "Kay Malco..."],
                accepted=["Eyal Bl", "Kay Malcolm"])
    pairs, unpaired, accepted = ejm.plan(root)
    assert unpaired == []
    assert {p["junk"] for p in pairs} == {"Eyal Bl...", "Kay Malco..."}
    assert {p["survivor"] for p in pairs} == {"Eyal Bl", "Kay Malcolm"}
    capsys.readouterr()
    out = ejm.run(root)["pairs"]
    assert out == 2, "run() must report the same pairs plan() found"
    logged = capsys.readouterr().out
    # `Eyal Bl...`'s stem IS a directory; `Kay Malco...` has no stem dir and is
    # matched by the completion arm. Two rules, both printed, never silently mixed.
    assert "PAIR  'Eyal Bl...' -> 'Eyal Bl' [stem dir]: 4 fact files of 4 entries in it" in logged, logged
    assert ("PAIR  'Kay Malco...' -> 'Kay Malcolm' [unique completion]: "
            "4 fact files of 4 entries in it") in logged, logged
    assert "HELD" not in logged, "nothing here is held; the report must not say so"


def test_the_route_asks_the_shipped_predicate_and_refuses_exactly_what_it_refuses(tmpdir):
    """Clause 3's refusing half, settled by calls rather than by the script's text.

    The node this replaces read `SCRIPT` for the strings `looks_like_junk_entity` and
    `entity_naming` and for the absence of a `def looks_like_junk_entity`. It caught
    exactly one re-implementation — the one that spells itself with that `def` — and
    passed on a lambda, a renamed import, or a copy under another name, which is the
    actual failure this item is about: #4361 is a check that measured a different tree
    from the one that serves readers, and a private second definition of "junk" is how
    that happens again. So both assertions here are code. First, the FUNCTION OBJECT
    the module bound is the one `app.entity_naming` exports — no local copy can satisfy
    identity, however it is spelled. Second, `plan()`'s partition of a real tree equals
    the shipped predicate's own answers name by name, so the route cannot quietly
    refuse a subset of what the mint refuses (the 24 clipped dirs) or widen it.
    """
    import app.entity_naming as en

    assert ejm.looks_like_junk_entity is en.looks_like_junk_entity, (
        "the route bound its own refusal rule instead of the shipped one")
    assert ejm.is_ellipsis_truncated_name is en.is_ellipsis_truncated_name, (
        "the route bound its own ellipsis rule instead of the shipped one")

    root = tree(tmpdir / "facts", junk=["Eyal Bl...", "2"],
                accepted=["Eyal Bl", CLEAN])
    live = {d.name for d in root.iterdir() if d.is_dir()}
    assert len(live) == 4, "fixture: two refused names and two accepted ones"
    pairs, unpaired, accepted = ejm.plan(root)
    refused = {p["junk"] for p in pairs} | {u["junk"] for u in unpaired}
    assert refused == {n for n in live if en.looks_like_junk_entity(n, None)}
    assert sorted(accepted) == sorted(n for n in live
                                      if not en.looks_like_junk_entity(n, None))
    assert refused == {"Eyal Bl...", "2"}, (
        "the predicate refuses a clipped name AND a bare number; both must reach pairing")


def test_dry_run_is_the_default_and_moves_no_file_and_removes_no_directory(tmpdir, capsys):
    root = tree(tmpdir / "facts",
                junk=["Eyal Bl...", "Safia Abda..."],
                accepted=["Eyal Bl", "Safia Abdalla"])
    before = {n: facts_of(root, n)
              for n in ("Eyal Bl...", "Safia Abda...", "Eyal Bl", "Safia Abdalla")}
    capsys.readouterr()
    out_default = ejm.run(root)                      # no apply= argument at all
    out_explicit = ejm.run(root, apply=False)
    for out in (out_default, out_explicit):
        assert out["dry_run"] is True
        assert out["moved"] == 8, "4 fact files refused under each of two names"
        assert out["pairs"] == 2
    after = {n: facts_of(root, n) for n in before}
    assert after == before, "a dry run moved something"
    assert (root / "Eyal Bl...").is_dir(), "a dry run removed a directory"
    logged = capsys.readouterr().out
    assert "DRY RUN" in logged
    assert "--apply" in logged, "the report must name the flag that would act"


def test_the_cli_default_facts_root_is_the_live_tree_not_a_staging_one(tmpdir, monkeypatch):
    """The whole #4361 failure, pinned at the one place it can be pinned.

    `kg_rebuild.py:57` binds `REBUILD_FACTS` to `VAULT_DERIVED_ROOT / "facts-rebuild"`
    and its `junk_entity_dirs` gate can print `0` over a tree that did not exist on
    2026-12-02 while `VAULT_FACTS_ROOT` held 24 clipped dirs and `facts_idx` served all
    24. A route that only ever gets tested with an explicit `--facts-root` can be
    re-pointed at a staging path in an innocent diff and stay green, so what is asserted
    here is the root the CLI ASSUMES when nobody names one — reached through `main()`,
    with `run` stubbed so the assertion cannot be satisfied by touching the real tree.
    """
    seen: dict = {}

    def fake_run(root, *, apply=False, get_store=None):
        seen["root"] = root
        seen["apply"] = apply
        return {}

    monkeypatch.setattr(ejm, "run", fake_run)
    assert ejm.main([]) == 0
    assert seen["root"] == VAULT_FACTS_ROOT, seen
    assert seen["root"] != STAGING_FACTS, "the default must not be the tree nobody reads"
    assert seen["apply"] is False, "a bare invocation must not move anything"
    # The identity that matters: the default IS the same `VAULT_FACTS_ROOT` object the
    # readers of the fact tree use (mint-time refusal, the health report, `vault_read`),
    # so an `LLOYD_FACTS_ROOT` override moves this route together with them and a
    # copied-in literal path could not.
    assert isinstance(seen["root"], Path) and seen["root"] is VAULT_FACTS_ROOT, (
        "the default is not the shared live-root object")


def test_running_the_cli_over_a_root_prints_each_pair_and_moves_nothing(tmpdir, capsys):
    """main() end to end: argparse to stdout, with no --apply and nothing moved.

    `plan()` and `run()` can both be satisfied by a function nobody calls; the shipped
    entry point is what an operator types, and this is the node that says the flags
    parsed by `main` are the flags `run` acts on. The tree is a fixture, never the live
    root, and the postconditions are the fixture's own file counts.
    """
    root = tree(tmpdir / "facts",
                junk=["Eyal Bl...", UNPAIRABLE],
                accepted=["Eyal Bl", CLEAN])
    capsys.readouterr()
    assert ejm.main(["--facts-root", str(root)]) == 0
    logged = capsys.readouterr().out
    assert "PAIR  'Eyal Bl...' -> 'Eyal Bl' [stem dir]: 4 fact files" in logged, logged
    assert f"LEAVE {UNPAIRABLE!r} —" in logged, "an unpaired name must be printed too"
    assert "DRY RUN" in logged and "--apply" in logged
    assert facts_of(root, "Eyal Bl...") == 4 and facts_of(root, "Eyal Bl") == 2
    assert (root / "Eyal Bl...").is_dir() and (root / UNPAIRABLE).is_dir()


def test_a_missing_facts_root_is_an_error_and_a_nonzero_exit(tmpdir, capsys):
    capsys.readouterr()
    assert ejm.main(["--facts-root", str(tmpdir / "not-here")]) == 2
    assert "facts root is not a directory" in capsys.readouterr().out


def test_the_stem_is_the_only_ellipsis_helper_needed():
    # `Eyal Bl...` compared raw against `Eyal Bl` is an equal-length near-miss;
    # one stem helper on BOTH sides is what makes the comparison land.
    assert ejm.clipped_stem("Eyal Bl...") == "Eyal Bl"
    assert ejm.clipped_stem("Eyal Bl") == "Eyal Bl"
    assert ejm.clipped_stem("Krishna Prasad S...") == "Krishna Prasad S"
    assert ejm.clipped_stem("Safia Abda...") == "Safia Abda"


def test_an_ambiguous_completion_is_reported_and_not_guessed(tmpdir):
    root = tree(tmpdir / "facts", junk=["Matt Dai..."],
                accepted=["Matt Dailey", "Matt Dailly"])
    pairs, unpaired, _ = ejm.plan(root)
    assert pairs == [], "two completions; guessing is not the route's job"
    assert [u["junk"] for u in unpaired] == ["Matt Dai..."]
    assert "2 accepted dirs complete 'Matt Dai'" in unpaired[0]["reason"], unpaired[0]


def test_a_many_way_fanout_is_refused_rather_than_resolved_by_the_longest_name(tmpdir):
    """The exact shape the review rung refused on the LIVE tree, made reproducible.

    `Ne...` and `So...` on `VAULT_FACTS_ROOT` have 118 and 86 accepted completions, and
    a `longest` tie-break — this item's Ask as first written — sent them to
    `Neural-Network-Based Decoupling Compensation` (44 chars) and `Sources of
    Nondeterminism in GPU LLM Inference` (46): two people-shaped dirs merged into paper
    titles, which is the 2026-09-03 151-merge class of damage, committed by a route that
    was reporting a clean dry run. No fixture with a multi-character stem reaches this,
    which is why the arm is now uniqueness-only and why the assertion is about the
    LONGEST candidate not being chosen, not merely about a tie.
    """
    accepted = ["Neural-Network-Based Decoupling Compensation", "Neumann", "Netherlands"]
    root = tree(tmpdir / "facts", junk=["Ne..."], accepted=accepted)
    pairs, unpaired, _ = ejm.plan(root)
    assert pairs == [], f"a fan-out was guessed into a survivor: {pairs}"
    assert len(unpaired) == 1 and "3 accepted dirs complete 'Ne'" in unpaired[0]["reason"]
    assert facts_of(root, "Ne...") == 4, "a refused pairing still moved the facts"


def test_a_refused_name_that_is_not_a_truncation_is_never_paired(tmpdir):
    """A bare number or date has no clipped form, so there is nothing to complete.

    Live, the first cut paired `'2' -> '20261023-the-boring-version-of-continual-
    learning-will-brown-prime-intellect.md'` and `'91' -> '91-person-level-entity-
    resolution-per-person-memory-file-context-pack.md'`, because any string starts with
    the digits it begins with. 112 of the 136 dirs the predicate refuses on the live root
    are this class, so the pairing must be defined for truncations only or the route's
    report is 112 wrong merges.
    """
    root = tree(tmpdir / "facts", junk=["2", "91"],
                accepted=["20261023-the-boring-version-of-continual-learning.md",
                          "91-person-level-entity-resolution.md"])
    out = ejm.run(root, apply=True, get_store=KGStore(tmpdir / "kg2.sqlite"))
    assert out["pairs"] == 0 and out["moved"] == 0
    assert facts_of(root, "2") == 4 and facts_of(root, "91") == 4


def test_a_name_that_is_only_an_ellipsis_has_no_stem_to_complete(tmpdir):
    survivor, rule = ejm.survivor_for("...", ["Eyal Bl", "Nightly Reflection"])
    assert survivor is None and "nothing but an ellipsis" in rule, rule


# ── Clause 4: what --apply may and may not do ────────────────────────────────

def test_apply_lands_every_fact_in_the_survivor_and_removes_the_refused_dir(tmpdir, store):
    root = tree(tmpdir / "facts", junk=["Eyal Bl..."], accepted=["Eyal Bl"])
    # The refusal is real, and so is the survivor's own record: `Eyal Bl...` holds 4
    # fact files to the prefix dir's 2, which is the shape of the live pair (7 and 3)
    # that makes a plain delete the wrong fix.
    assert facts_of(root, "Eyal Bl...") == 4 and facts_of(root, "Eyal Bl") == 2
    pairs, unpaired, _ = ejm.plan(root)
    out = ejm.run(root, apply=True, get_store=store)
    assert out["moved"] == 4 and out["failures"] == []
    assert facts_of(root, "Eyal Bl") == 6, "the survivor gained the refused dir's facts"
    assert not (root / "Eyal Bl...").exists(), "the refused dir is still on the tree"


def test_a_refused_directory_with_no_survivor_is_left_in_place_and_named(tmpdir, capsys, store):
    root = tree(tmpdir / "facts", junk=[UNPAIRABLE], accepted=[CLEAN])
    capsys.readouterr()
    out = ejm.run(root, apply=True, get_store=store)
    assert out["pairs"] == 0 and out["moved"] == 0
    assert (root / UNPAIRABLE).is_dir(), "a name nobody can receive was deleted"
    assert facts_of(root, UNPAIRABLE) == 4
    logged = capsys.readouterr().out
    assert UNPAIRABLE in logged, "the unpaired name must appear in the report"
    assert "no dir carries the clipped name" in logged


def test_a_directory_the_predicate_accepts_is_never_touched(tmpdir, store):
    assert looks_like_junk_entity(CLEAN, None) is False
    root = tree(tmpdir / "facts", junk=[UNPAIRABLE], accepted=[CLEAN])
    before = facts_of(root, CLEAN)
    ejm.run(root, apply=True, get_store=store)
    assert facts_of(root, CLEAN) == before
    assert (root / CLEAN).is_dir()


def test_protected_entries_survive_even_when_the_predicate_refuses_them(tmpdir, capsys, store):
    """A `_relationships.json` holding a record holds the whole pair.

    The 2026-08-22 wipe is the reason: `clean_facts_directory` took
    `_relationships.json` (12,131 edges / 7,260 active), the merge history and the
    hand-review state with no backup, and the facts tree is gitignored, so nothing
    restores them. HELD means the pair moves NOTHING — the refused dir keeps every
    byte and the survivor keeps its own — which is what makes a dry run an operator
    approved safe to apply.
    """
    edges = json.dumps({"Eyal Bl": {"target": "Nightly Reflection",
                                    "active": True, "confidence": 0.9}})
    root = tree(tmpdir / "facts", junk=["Eyal Bl..."], accepted=["Eyal Bl"])
    (root / "Eyal Bl.../_relationships.json").write_text(edges)
    (root / "Eyal Bl/_relationships.json").write_text(edges)
    kept_survivor_sidecar = (root / "Eyal Bl/_relationships.json").read_bytes()
    capsys.readouterr()
    out = ejm.run(root, apply=True, get_store=store)
    assert out["held"] == 1 and out["moved"] == 0
    assert (root / "Eyal Bl...").is_dir()
    assert facts_of(root, "Eyal Bl") == 2, "a held pair moved facts anyway"
    assert (root / "Eyal Bl/_relationships.json").read_bytes() == kept_survivor_sidecar
    logged = capsys.readouterr().out
    assert "HELD by _relationships.json" in logged, logged


def test_an_empty_protected_sidecar_holds_the_pair_rather_than_being_removed(
        tmpdir, capsys, store):
    """A protected file is never removed, whatever the bytes inside it say.

    The first cut of this route read a `_relationships.json`, saw `{}`, and unlinked
    it so the clipped dir could go. The review rung refused that commit, and it was
    right on both counts: clause 4 forbids removing anything `_is_protected` guards,
    and the exception bought nothing — every one of the 136 dirs the predicate
    refuses on the live root holds nothing but `.md` and `.md.lock`, so no clipped
    dir is actually being kept alive by an empty sidecar. Holding is recoverable: the
    name is printed, the dir stands, a person rules on it.
    """
    root = tree(tmpdir / "facts", junk=["Kay Malco..."], accepted=["Kay Malcolm"],
                sidecar={"_relationships.json": "{}"})
    kept = (root / "Kay Malco.../_relationships.json").read_bytes()
    capsys.readouterr()
    out = ejm.run(root, apply=True, get_store=store)
    assert out["held"] == 1 and out["moved"] == 0
    assert (root / "Kay Malco.../_relationships.json").read_bytes() == kept, (
        "a protected file was removed because it read as empty")
    assert (root / "Kay Malco...").is_dir(), "a held dir was removed anyway"
    assert facts_of(root, "Kay Malcolm") == 2, "the survivor gained facts past a hold"
    logged = capsys.readouterr().out
    assert "HELD by _relationships.json" in logged, logged


def test_no_protected_entry_named_by_the_clause_is_moved_or_removed(tmpdir, store):
    """The classes clause 4 lists, each pinned on its own pair.

    `_relationships.json` (exact) is pinned above; `entity-registry.json`, a
    `templates/` directory and a `.bak` recovery were named by the clause and untested,
    which means their only guard was the two frozensets and one substring arm at the
    top of the script. Each case checks three things: the entry is still in the refused
    dir, it has not appeared in the survivor, and the pair is held rather than partly
    moved.

    The fourth case is the one the previous round left unpinned: clause 4 writes
    `_relationships.json*` with a wildcard, and the exact filename is covered by the
    frozenset, so a route reduced to two frozensets and a `.bak` arm would still have
    passed everything else here. `_relationships.2026-09-03.recovered.json` matches no
    frozenset entry and carries no `.bak`, so the ONLY thing standing between it and a
    move is the `startswith("_relationships")` arm — the arm that covers the timestamped
    recoveries which are the sole recovery path the 2026-08-22 wipe left.
    """
    cases = {                       # refused dir -> (protected entry, payload)
        "Eyal Bl...": ("entity-registry.json", '{"aliases": {}}'),
        "Kay Malco...": ("templates", None),          # a protected DIRECTORY
        "Safia Abda...": ("hand-review.2026-08-22.bak", '{"merged": 151}'),
        "Krishna Prasad S...": ("_relationships.2026-09-03.recovered.json",
                                '{"edges": 12131}'),  # neither set, no `.bak`
    }
    root = tree(tmpdir / "facts", junk=list(cases),
                accepted=["Eyal Bl", "Kay Malcolm", "Safia Abdalla",
                          "Krishna Prasad S"])
    for junk, (entry, payload) in cases.items():
        target = root / junk / entry
        if payload is None:
            target.mkdir(parents=True)
            (target / "template.md").write_text("a template")
        else:
            target.write_text(payload)
    assert ejm._is_protected_name("_relationships.2026-09-03.recovered.json") is True, (
        "the prefix arm is what protects a recovery that no set names")
    assert "_relationships.2026-09-03.recovered.json" not in ejm.PROTECTED_NAMES
    assert ".bak" not in "_relationships.2026-09-03.recovered.json"
    survivors = {p["junk"]: p["survivor"] for p in ejm.plan(root)[0]}
    out = ejm.run(root, apply=True, get_store=store)
    assert out["pairs"] == 4 and out["held"] == 4 and out["moved"] == 0
    for junk, (entry, payload) in cases.items():
        assert (root / junk / entry).exists(), f"{entry} was removed from {junk}"
        if payload is not None:
            assert (root / junk / entry).read_text() == payload, f"{entry} changed"
        assert not (root / survivors[junk] / entry).exists(), (
            f"{entry} was moved into {survivors[junk]}")
        assert facts_of(root, junk) == 4, f"{junk} lost facts while held"
        assert facts_of(root, survivors[junk]) == 2, f"{survivors[junk]} gained while held"


def test_a_nested_entry_is_never_force_removed(tmpdir, store):
    """`rmdir` must fail loudly rather than `rmtree` quietly.

    The fixture nests a name that `looks_like_junk_entity` ACCEPTS, so the refusal
    cannot be what saves it: only the empty-only removal can.
    """
    root = tree(tmpdir / "facts", junk=["Eyal Bl..."], accepted=["Eyal Bl"])
    (root / "Eyal Bl.../memory-graph").mkdir(parents=True, exist_ok=True)
    src = SCRIPT.read_text(encoding="utf-8")
    assert "shutil.rmtree(" not in src, "the route grew the call that wiped the tree"
    assert "force=True)" not in src
    out = ejm.run(root, apply=True, get_store=store)
    assert (root / "Eyal Bl.../memory-graph").is_dir(), "a nested dir was force-removed"
    assert (root / "Eyal Bl...").is_dir(), "a directory with an entry left was removed"
    assert out["moved"] == 0, "nothing may move once something cannot"


def test_a_shared_filename_is_never_overwritten(tmpdir, store):
    """Both dirs can hold the same extraction pass's file; choosing one is data loss."""
    root = tree(tmpdir / "facts", junk=["Eyal Bl..."], accepted=["Eyal Bl"])
    (root / "Eyal Bl.../2026-11-17-shared.md").write_text("REFUSED COPY")
    (root / "Eyal Bl/2026-11-17-shared.md").write_text("SURVIVOR COPY")
    out = ejm.run(root, apply=True, get_store=store)
    assert out["collisions"] == 1
    assert (root / "Eyal Bl/2026-11-17-shared.md").read_text() == "SURVIVOR COPY"
    assert out["moved"] == 4, "the collision is not charged to the moved count"


# ── Clause 5: the index stops serving a name the tree no longer holds ────────

def test_the_shipped_apply_command_leaves_no_row_for_the_merged_name(tmpdir, store, capsys):
    """Clause 5, measured through `run(root, apply=True)` — the command an operator types.

    The two nodes below call `apply_pairs` and then `reindex` themselves, which proves
    those functions are right together but not that the shipped entry point CALLS
    `reindex` after it moves. Delete that one call from `run()` and they stay green
    while the live store goes on serving `Eyal Bl...` to every retrieval read — which is
    precisely the harm this item measured (24 clipped names sitting in `facts_idx`, all
    served, while the gate that should have caught it read a staging tree). So this node
    goes through `run`, hands it the SAME fixture store the assertions then read, and its
    postcondition is the store's own answer and nobody else's.
    """
    root = tree(tmpdir / "facts", junk=["Eyal Bl..."], accepted=["Eyal Bl"])
    _index(store, root)
    assert len(store.facts_idx.for_entity("Eyal Bl...", include_expired=True)) == 4, (
        "fixture: the clipped name is served before the run")
    assert len(store.facts_idx.for_entity("Eyal Bl", include_expired=True)) == 2
    capsys.readouterr()
    out = ejm.run(root, apply=True, get_store=store)      # no reindex call here
    assert out["dry_run"] is False and out["moved"] == 4 and out["failures"] == []
    assert not (root / "Eyal Bl...").exists(), "the tree still holds the merged name"
    assert store.facts_idx.for_entity("Eyal Bl...", include_expired=True) == [], (
        "the applied run left an orphan entity in the index")
    assert len(store.facts_idx.for_entity("Eyal Bl", include_expired=True)) == 6, (
        "the survivor's own rows must come back from the run's reindex")
    logged = capsys.readouterr().out
    assert "APPLIED" in logged, "the report must say it acted, not merely plan to"


def test_an_applied_run_leaves_no_orphan_index_row_for_the_merged_name(tmpdir, store):
    """The store read by these assertions is the `store` fixture, one handle, closed.

    Both clause-5 nodes used to take the fixture and immediately rebind the name to a
    second `KGStore` over the same path, which left a handle nobody closed and made it
    ambiguous which connection the assertions were reading. The fixture already points
    at `tmpdir / "kg.sqlite"`, so rebinding bought nothing.
    """
    root = tree(tmpdir / "facts", junk=["Eyal Bl..."], accepted=["Eyal Bl"])
    _index(store, root)
    assert len(store.facts_idx.for_entity("Eyal Bl...", include_expired=True)) == 4, (
        "fixture: the clipped name is indexed")
    assert len(store.facts_idx.for_entity("Eyal Bl", include_expired=True)) == 2
    pairs, unpaired, _ = ejm.plan(root)
    moved, failures = ejm.apply_pairs(root, pairs, apply=True)
    ejm.reindex(root, [m["junk"] for m in moved], get_store=lambda: store)
    assert store.facts_idx.for_entity("Eyal Bl...", include_expired=True) == [], (
        "the store still serves a name the tree no longer holds")
    assert len(store.facts_idx.for_entity("Eyal Bl", include_expired=True)) == 6, (
        "the survivor's rows must survive the reindex")


def test_the_survivor_s_own_rows_are_returned_after_an_unpaired_name_stands(tmpdir, store):
    root = tree(tmpdir / "facts", junk=[UNPAIRABLE], accepted=["Eyal Bl"])
    _index(store, root)
    pairs, unpaired, _ = ejm.plan(root)
    moved, _ = ejm.apply_pairs(root, pairs, apply=True)
    ejm.reindex(root, [m["junk"] for m in moved], get_store=lambda: store)
    assert len(store.facts_idx.for_entity("Eyal Bl", include_expired=True)) == 2
    assert len(store.facts_idx.for_entity(UNPAIRABLE, include_expired=True)) == 4, (
        "a directory the route left alone lost its rows")


# ── And the dry-run default holds in the tree, not only in the flag ──────────

def test_nothing_in_the_tree_runs_this_route_unattended():
    """The #4782 owed ruling ships this ATTENDED: only a human passes --apply.

    The 2026-08-22 tree wipe and the 2026-09-03 151-merge mistake are both recorded
    in this repo's own words; neither is worth re-learning by wiring a mover of fact
    directories to a schedule in the same change that introduced it.

    Scoped to what this repository can see, and that limit is stated rather than
    glossed. The first version of this node filtered the hits on `autonomy/` and
    `.github/`, and NEITHER prefix is tracked here (`git ls-files | grep -c
    '^autonomy/'` → 0, no `.github/` at top level), so both of its protective
    assertions could never fire. Lloyd's schedules live in vault `autonomy/*.md` task
    files and the workers queue — not tracked paths — so no assertion over a
    `git grep` here could catch a scheduled run either, and this node says so instead
    of pretending to a coverage it does not have. What IS catchable, and what this
    asserts, is that no tracked file in this repository invokes the route: not a
    worker source, not `agent-services/supervisor/supervisord.conf`, not another
    script. Whether a person later schedules it is the #4782 owed ruling.

    #4873 added the half this node cannot reach, beside it and not in place of it:
    `unattended_schedule_scan` at the end of this file reads the four live surfaces
    (vault task dir, workers queue, systemd user units, supervisor confs) per call,
    its fixture arms are the gate-visible proof, and
    `test_nothing_on_the_live_machine_schedules_this_route_unattended` is the reading
    of the real machine. Both assertions below are exactly as they were: a `git grep`
    over tracked files still has to hold, and an untracked route still cannot make the
    widened check vacuous.
    """
    tracked = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "grep", "-l", "entity_junk_merge", "--", "*"],
        capture_output=True, text=True, check=True).stdout.split()
    allowed = {str(SCRIPT.relative_to(REPO_ROOT)),
               str(Path(__file__).relative_to(REPO_ROOT))}
    assert set(tracked) <= allowed, (
        f"a tracked file now invokes the merge route: {sorted(set(tracked) - allowed)}")
    assert str(SCRIPT.relative_to(REPO_ROOT)) in tracked, (
        "the route itself is not tracked, so this check is reading an empty tree")


def test_a_moved_file_names_its_survivor_but_keeps_its_quoted_fact_text(tmpdir):
    """The retarget touches ENTITY FIELDS, never the quoted fact prose.

    Needed because `facts_idx` derives its `entity` column from the file's front
    matter (`kg_store.py`, `_rows_for_file`: `fm.get("entity") or path.parent.name`),
    not from the directory: a merge that moved bytes only would leave the file under
    `Eyal Bl/` still indexed as `Eyal Bl...`, and the next rebuild would re-mint the
    clipped name the route was written to remove.
    """
    root = tree(tmpdir / "facts", junk=["Eyal Bl..."], accepted=["Eyal Bl"])
    pairs, _, _ = ejm.plan(root)
    moved, failures = ejm.apply_pairs(root, pairs, apply=True)
    assert failures == []
    # 4 files x 4 name-bearing lines each: the top-level `entity:`, the per-fact
    # `- entity:`, the `# <name> - Category` heading and the body's `**Entity:**` line —
    # the four sites `rewrite_entity` knows, all four present in `fact_body`, which is
    # shaped from a live fact file rather than from a tidy one.
    assert moved[0]["rewritten"] == 16
    f = root / "Eyal Bl" / "2026-11-17-Eyal Bl...-fact-0.md"
    fields = [ln.strip().lstrip("- ") for ln in f.read_text().splitlines()
              if ln.strip().lstrip("- ").lstrip("*").lstrip().startswith("Entity:")
              or ln.strip().lstrip("- ").startswith("entity:")]
    assert fields and all(ln.endswith("Eyal Bl") for ln in fields), fields
    assert "Fact 0 about Eyal Bl..." in f.read_text(), (
        "the fact TEXT is quoted from the source note and is not rewritten")


def test_a_zero_byte_fact_lock_moves_with_its_fact_instead_of_holding_the_pair(tmpdir, store):
    """A `<fact>.md.lock` sibling must not hold a pair, or the route does nothing live.

    `app/atomic_io.py` writes a zero-byte lock beside a fact file, and 34,706 of them
    sit across the live tree — one next to nearly every fact. Classifying those as
    blocking would make the live dry run report every pair HELD and move nothing while
    still exiting 0 and printing a clean-looking report: the #4780 failure shape, a
    check that passes because it measures a tree nothing reads. The fixture here
    therefore mirrors the live shape, not a tidy one.
    """
    root = tree(tmpdir / "facts", junk=["Eyal Bl..."], accepted=["Eyal Bl"])
    for md in sorted((root / "Eyal Bl...").glob("*.md")):
        md.with_suffix(md.suffix + ".lock").write_text("")
    out = ejm.run(root, apply=True, get_store=store)
    assert out["held"] == 0 and out["moved"] == 4
    assert not (root / "Eyal Bl...").exists()
    moved_locks = list((root / "Eyal Bl").glob("*Eyal Bl...-fact-*.md.lock"))
    assert len(moved_locks) == 4, "each fact's lock travels with the fact"


def test_a_lock_whose_fact_cannot_move_keeps_the_directory(tmpdir, store):
    """The lock is movable only while its fact is: an unmoved fact keeps its lock.

    The root is `tmpdir / "facts"`, not `tmpdir` itself: `--apply` reindexes over the
    root it was given, and the `store` fixture's `kg.sqlite` sits in `tmpdir`, so a root
    at the tmpdir makes the walk read the test's own database as if it were a fact tree.
    """
    root = tree(tmpdir / "facts", junk=["Eyal Bl..."], accepted=["Eyal Bl"])
    shared = "2026-11-17-Eyal Bl...-fact-0.md"   # a name the fixture already makes
    (root / "Eyal Bl" / shared).write_text("SURVIVOR COPY")
    (root / "Eyal Bl..." / shared).write_text("REFUSED COPY")
    (root / "Eyal Bl..." / (shared + ".lock")).write_text("")
    out = ejm.run(root, apply=True, get_store=store)
    assert out["collisions"] == 1
    assert (root / "Eyal Bl...").is_dir(), "a collided fact keeps its directory"
    assert (root / "Eyal Bl..." / "2026-11-17-Eyal Bl...-fact-0.md.lock").exists(), (
        "a collided fact's lock moved out from beside the copy that stayed")


# ── #4873: the guard over the four surfaces a schedule can actually live on ───
#
# `test_nothing_in_the_tree_runs_this_route_unattended` sees tracked files only, and
# its own docstring says that is all it can see. This is the other half, over the four
# places a schedule can exist on this machine:
#
#   * the vault autonomy task dir — the files the pool dispatches on
#     (`app/autonomy.py:108` globs `AUTONOMY_DIR` NON-recursively for `*.md`);
#   * the `queue` table in `workers.db` — every TEXT column of it, since
#     `payload_json` is where a job's command actually travels;
#   * `~/.config/systemd/user/` — 20 of its 25 entries on 2026-12-04 are symlinks into
#     the repo's `agent-services/systemd/` and the other is a real file installed there
#     by `agent-services/setup/install-services.sh`, so what systemd would run lives at
#     paths no `git grep` over this repository reads;
#   * `agent-services/supervisor/` — supervisord's program confs, `conf.d/` included.
#
# None of the four named the route on 2026-12-04, in a body or in a file name:
# `grep -rl entity_junk_merge` over the three directories exited 1, `find` over them
# for `*entity_junk*` returned 0 paths, and the queue query this section makes returned
# 0 rows of 10 569. So the widened check lands GREEN and fires only on a real schedule.

#: The name a schedule must carry to dispatch the merge route. The module STEM, so a
#: task file naming either `entity_junk_merge.py` (what a `## Run command` block
#: carries) or `scripts.memory.entity_junk_merge` trips the same arm, and so does a
#: unit or program conf named after it. It is the same literal the tracked-file
#: `git grep` above searches for.
ROUTE_NAME = SCRIPT.stem

#: The three answers a surface can give. NO_DATA is never CLEAN: an unreadable store
#: answers a different question from an empty one, and #4780's shape is a green that
#: cannot fire. A pass-by-absence here would be worse than no check at all, because a
#: later reader would take it as evidence that somebody looked.
HIT = "hit"
CLEAN = "clean"
NO_DATA = "no_data"

TASK_SURFACE = "vault autonomy task dir"
QUEUE_SURFACE = "workers queue"
UNIT_SURFACE = "systemd user units"
SUPERVISOR_SURFACE = "supervisor conf"

#: Which root answers which surface, so a fixture can remove a root by its parameter
#: name and still assert on the right verdict.
SURFACE_OF_ROOT = {"task_dir": TASK_SURFACE, "workers_db": QUEUE_SURFACE,
                   "units_dir": UNIT_SURFACE, "supervisor_dir": SUPERVISOR_SURFACE}


@dataclass(frozen=True)
class SurfaceVerdict:
    """One surface's answer about the route's name, with its evidence beside it.

    `hits` are locators, never a bare count: a path relative to the surface that was
    read, or `queue row <id> column <name>`. A guard that reports "red" without the
    file or the row makes a person re-run it to learn what it saw.

    `notes` carries what a CLEAN had to be believed on — how many files or rows were
    actually read — so a scan over an empty directory cannot be mistaken for a scan
    over a clean one.
    """

    surface: str
    store: str
    state: str
    hits: tuple[str, ...] = ()
    reason: str = ""
    notes: tuple[str, ...] = ()

    def __str__(self) -> str:
        bits = [f"{self.surface}={self.state}", f"store={self.store}"]
        if self.hits:
            bits.append("hit at " + ", ".join(self.hits))
        if self.reason:
            bits.append(f"reason: {self.reason}")
        bits.extend(self.notes)
        return " | ".join(bits)


def _hit_bearing_paths(directory, route, pattern="*", recursive=False):
    """`(hits, unreadable, read)` over file NAMES and file BODIES under `directory`.

    Names count as well as contents: a unit called `entity_junk_merge.timer` is a
    schedule whatever its body says, and a symlink whose target has gone is invisible
    to a body read but not to its name. Bodies are read following symlinks, which is
    the whole point on the systemd surface, and paths are deduplicated by resolved
    target so one unit linked from three `.wants/` directories is read once.
    """
    paths = Path(directory).rglob(pattern) if recursive else Path(directory).glob(pattern)
    hits, unreadable, read, seen = [], [], 0, set()
    for path in sorted(paths):
        if path.is_dir():
            continue
        try:
            target = path.resolve()
        except OSError:
            target = path
        if target in seen:
            continue
        seen.add(target)
        if route in path.name:
            hits.append(str(path.relative_to(directory)))
            continue
        if not path.is_file():
            continue  # a broken link: its name was just checked, and it has no body
        try:
            body = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            unreadable.append(f"{path} ({type(exc).__name__})")
            continue
        read += 1
        if route in body:
            hits.append(str(path.relative_to(directory)))
    return hits, unreadable, read


def _scan_task_dir(directory, route):
    """The vault autonomy task dir: the files the scheduler actually parses.

    Non-recursive `*.md`, mirroring `app/autonomy.py:108`, so a HIT is in a file the
    pool could dispatch rather than in a note lying beside it.
    `~/obsidian/autonomy/_archived/` holds 15 retired files that the same glob can
    never reach, so a name there is not a dispatchable schedule: it is REPORTED in
    `notes` and deliberately not a HIT. Whether it should be is an owed ruling on
    #4873; what is not owed is a check that goes red over a file nothing reads.
    """
    directory = Path(directory)
    if not directory.is_dir():
        return SurfaceVerdict(TASK_SURFACE, str(directory), NO_DATA, reason=(
            f"no autonomy task directory at {directory}, so nothing here can say the "
            f"scheduler has no merge task to dispatch"))
    hits, unreadable, read = _hit_bearing_paths(directory, route, "*.md")
    if unreadable:
        return SurfaceVerdict(TASK_SURFACE, str(directory), NO_DATA, reason=(
            f"cannot read task file(s): {'; '.join(unreadable)}"))
    archived_hits, _archived_unreadable, archived_read = _hit_bearing_paths(
        directory / "_archived", route, "*.md")
    return SurfaceVerdict(
        TASK_SURFACE, str(directory), HIT if hits else CLEAN, tuple(hits),
        notes=(f"{read} task file(s) read",
               f"_archived: {archived_read} read, {len(archived_hits)} naming the "
               f"route, not dispatchable by app/autonomy.py:108"))


def _scan_queue(db_path, route):
    """The `queue` table, opened read-only by full path, over every TEXT column.

    Read-only because this is the live store the pool is writing: `mode=ro` is the
    route `app/cost_outlier.py::_ro` already takes over this same file, and it also
    makes a missing store an error instead of the created-empty-file lie a bare
    `sqlite3 <name>` opens with — the stray database #3095 records as a data loss.

    Rows are matched in Python rather than with SQL `LIKE` because SQLite's `LIKE`
    treats `_` as a single-character wildcard, so `LIKE '%entity_junk_merge%'` would
    also match `entity-junk-merge` and name a schedule that does not exist.
    """
    db_path = Path(db_path)
    surface, store = QUEUE_SURFACE, str(db_path)
    if not db_path.is_file():
        return SurfaceVerdict(surface, store, NO_DATA, reason=(
            f"no workers database at {db_path}: a read-only open creates nothing, so "
            f"this says the queue was not read, not that it was clean"))
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        return SurfaceVerdict(surface, store, NO_DATA,
                              reason=f"cannot open {db_path} read-only: {exc}")
    try:
        text_cols = [str(row[1]) for row in conn.execute('PRAGMA table_info("queue")')
                     if str(row[2]).upper().startswith("TEXT")]
        if not text_cols:
            return SurfaceVerdict(surface, store, NO_DATA, reason=(
                f"`queue` in {db_path} names no TEXT column, so the table is absent or "
                f"unreadable and the route's absence from it is unknown"))
        columns = ", ".join(f'"{name}"' for name in text_cols)
        rows = conn.execute(f'SELECT "id", {columns} FROM "queue"').fetchall()
    except sqlite3.Error as exc:
        return SurfaceVerdict(surface, store, NO_DATA,
                              reason=f"`queue` unreadable in {db_path}: {exc}")
    finally:
        conn.close()
    hits = [f"queue row {row[0]} column {name}"
            for row in rows
            for name, value in zip(text_cols, row[1:])
            if value is not None and route in str(value)]
    return SurfaceVerdict(surface, store, HIT if hits else CLEAN, tuple(hits),
                          notes=(f"{len(rows)} row(s) x {len(text_cols)} TEXT "
                                 f"column(s) read",))


def _scan_installed_tree(surface, directory, route):
    """Every file under `directory`, recursively, by name and body.

    Recursive because both surfaces keep content one level down — supervisor's
    `conf.d/` and `retired/`, systemd's `*.wants/` and any `<unit>.d/` drop-in — and a
    schedule in a drop-in is still a schedule.
    """
    directory = Path(directory)
    if not directory.is_dir():
        return SurfaceVerdict(surface, str(directory), NO_DATA, reason=(
            f"no directory at {directory}, so nothing here can say no unit or program "
            f"is installed"))
    hits, unreadable, read = _hit_bearing_paths(directory, route, recursive=True)
    if unreadable:
        return SurfaceVerdict(surface, str(directory), NO_DATA, reason=(
            f"cannot read file(s): {'; '.join(unreadable)}"))
    return SurfaceVerdict(surface, str(directory), HIT if hits else CLEAN, tuple(hits),
                          notes=(f"{read} file(s) read",))


def unattended_schedule_scan(*, task_dir, workers_db, units_dir, supervisor_dir,
                             route=ROUTE_NAME):
    """Ask each of the four surfaces, separately, whether it names the merge route.

    Every root is a parameter and every store is opened during the call. Nothing here
    may read `app.paths.WORKERS_DB` or `app.autonomy.AUTONOMY_DIR`: both bind at
    import, a round's `LLOYD_DATA` is its OWN empty root
    (`scripts/automod/worktree.py::round_data_root`), and
    `tests/conftest.py::_data_root_to_scratch` points every pytest run at a scratch
    root, so an imported constant answers about a machine that is not the one under
    test — the trap `tests/test_vault_write_schedule_guard.py::_runs_root` documents as
    "Read per call, never imported", and the same one recorded for
    `~/.config/systemd/user/` at `tests/test_architecture_coverage_doc_claims.py`.

    It reads and never writes: no directory is created, no store is opened for writing,
    and `kg.sqlite` is not one of the four surfaces.
    """
    verdicts = (_scan_task_dir(task_dir, route),
                _scan_queue(workers_db, route),
                _scan_installed_tree(UNIT_SURFACE, units_dir, route),
                _scan_installed_tree(SUPERVISOR_SURFACE, supervisor_dir, route))
    return {verdict.surface: verdict for verdict in verdicts}


def _verdicts(scan):
    """Every verdict on its own line, for an assert message a person can act on."""
    return "\n" + "\n".join(f"    {verdict}" for verdict in scan.values())


def _live_schedule_roots():
    """The four roots as this machine actually has them, resolved per call.

    The vault through `app.data_root.vault_root()`, which is how `app/autonomy.py:82`
    binds `AUTONOMY_DIR`, and the queue from `PRODUCTION_DATA_ROOT` rather than
    `app.paths.WORKERS_DB`, which conftest re-points at a scratch root for every run.
    """
    from app.data_root import vault_root
    from app.paths import LLOYD_HOME, PRODUCTION_DATA_ROOT
    return {"task_dir": vault_root() / "autonomy",
            "workers_db": PRODUCTION_DATA_ROOT / "workers.db",
            "units_dir": Path.home() / ".config" / "systemd" / "user",
            "supervisor_dir": LLOYD_HOME / "agent-services" / "supervisor"}


#: A task file in the shape a real one has: front matter, then the `## Run command`
#: fenced bash block where `~/obsidian/autonomy/67-semantic-entity-resolution.md`
#: keeps its command (lines 70-75 of that file). Nothing here names the route.
BENIGN_TASK = """---
id: 77
name: benign scheduled job
status: up_next
frequency: weekly
---

# Benign scheduled job

## Run command

```bash
cd ~/lloyd && .venvs/lloyd/bin/python scripts/maintenance/qmd_index_maintenance.py --dry-run
```
"""

#: What a scheduled run of the merge route looks like in a task file: the route's own
#: `--apply` flag in the block a person would add under `## Run command`.
ROUTE_TASK_BODY = BENIGN_TASK + """
```bash
cd ~/lloyd && .venvs/lloyd/bin/python scripts/memory/entity_junk_merge.py --apply
```
"""

#: The same thing as a systemd unit. This file would sit in
#: `~/.config/systemd/user/`, outside every tracked path, which is exactly why the
#: tracked-file grep could not have found it.
ROUTE_UNIT = """[Unit]
Description=Nightly junk-entity merge

[Service]
Type=oneshot
ExecStart=/bin/sh -c 'cd ~/lloyd && .venvs/lloyd/bin/python scripts/memory/entity_junk_merge.py --apply'
"""

#: And as a supervisord program, which is the shape that would start it at boot and
#: restart it on exit rather than once a period.
ROUTE_CONF = """[program:lloyd-entity-junk-merge]
command=/home/alansrobotlab/lloyd/.venvs/lloyd/bin/python /home/alansrobotlab/lloyd/scripts/memory/entity_junk_merge.py --apply
autorestart=true
"""

BENIGN_UNIT = "[Unit]\nDescription=A benign oneshot\n\n[Service]\nType=oneshot\nExecStart=/bin/true\n"
BENIGN_CONF = "[program:lloyd-benign]\ncommand=/bin/true\n"


def plant_task_file(task_dir, body):
    """Write the one task file the task-dir surface reads, and hand back its path."""
    path = Path(task_dir) / "77-benign-scheduled-job.md"
    path.write_text(body, encoding="utf-8")
    return path


def plant_queue_row(db_path, payload):
    """Append one queue row in the REAL schema, written by the queue's own writer.

    `WorkQueue` rather than a hand-rolled `CREATE TABLE` so the columns this scan reads
    are the ones `workers/queue.py` defines and `enqueue` puts `payload` where a real
    job's arguments go. The id it returns is the id the assertions name.
    """
    from workers.queue import WorkQueue
    row_id = WorkQueue(db_path).enqueue("autonomy_task", "kg_maintenance", payload)
    assert row_id is not None, "fixture: the queue coalesced the row it was handed"
    return row_id


@pytest.fixture
def schedule_tree(tmp_path):
    """A scratch machine: one schedule on each of the four surfaces, none of them the route.

    Everything is under `tmp_path`, so no planted variant below can reach a real task
    file, the live queue, a real unit or a real program conf.
    """
    roots = {"task_dir": tmp_path / "vault" / "autonomy",
             "workers_db": tmp_path / "data" / "workers.db",
             "units_dir": tmp_path / "config" / "systemd" / "user",
             "supervisor_dir": tmp_path / "checkout" / "agent-services" / "supervisor"}
    archived = roots["task_dir"] / "_archived"
    archived.mkdir(parents=True)
    plant_task_file(roots["task_dir"], BENIGN_TASK)
    (archived / "12-a-retired-job.md").write_text(BENIGN_TASK, encoding="utf-8")
    plant_queue_row(roots["workers_db"],
                    {"cmd": "scripts/maintenance/qmd_index_maintenance.py --dry-run"})
    roots["units_dir"].mkdir(parents=True)
    (roots["units_dir"] / "lloyd-benign.service").write_text(BENIGN_UNIT, encoding="utf-8")
    conf_d = roots["supervisor_dir"] / "conf.d"
    conf_d.mkdir(parents=True)
    (conf_d / "lloyd-benign.conf").write_text(BENIGN_CONF, encoding="utf-8")
    return roots


def plant_route_everywhere(roots):
    """Name the route on all four surfaces at once and return the four locators."""
    task = plant_task_file(roots["task_dir"], ROUTE_TASK_BODY)
    row_id = plant_queue_row(roots["workers_db"],
                             {"cmd": "scripts/memory/entity_junk_merge.py --apply"})
    unit = roots["units_dir"] / "lloyd-entity-junk-merge.service"
    unit.write_text(ROUTE_UNIT, encoding="utf-8")
    conf = roots["supervisor_dir"] / "conf.d" / "entity-junk-merge.conf"
    conf.write_text(ROUTE_CONF, encoding="utf-8")
    return task, row_id, unit, conf


def _surface_state(roots):
    """Every path and every byte under the four roots, as one comparable dict."""
    state = {}
    for name, root in roots.items():
        root = Path(root)
        for path in sorted(root.rglob("*")):
            if path.is_file():
                state[f"{name}:{path.relative_to(root).as_posix()}"] = path.read_bytes()
    return state


def test_the_scan_says_clean_for_every_surface_when_nothing_is_planted(schedule_tree):
    """The green half of clause 2, and the anti-vacuity half of clause 1.

    CLEAN has to mean "the files were read and none named the route", so the read-count
    notes are asserted alongside the states: verdicts over 0 files would satisfy a
    states-only assertion while saying nothing, which is #4780's green-that-cannot-fire
    arriving through the fixture instead of through the store.
    """
    scan = unattended_schedule_scan(**schedule_tree)
    assert [v.state for v in scan.values()] == [CLEAN] * 4, _verdicts(scan)
    task, queue = scan[TASK_SURFACE], scan[QUEUE_SURFACE]
    assert "1 task file(s) read" in task.notes, _verdicts(scan)
    queue_notes = " ".join(queue.notes)
    assert queue_notes.startswith("1 row(s) x ") and queue_notes.endswith(" read"), (
        f"the queue verdict does not say how much it read: {queue.notes}")
    assert "TEXT column(s)" in queue_notes, _verdicts(scan)


def test_the_archived_task_files_are_reported_rather_than_counted_as_a_schedule(schedule_tree):
    """The shipped answer to #4873's owed ruling, pinned rather than left as a gap.

    `app/autonomy.py:108` globs the task dir NON-recursively, so one of the 15 files
    under `_archived/` can never be dispatched. Going red there would be a check that
    fires on a file nothing reads; saying nothing would be #4780's shape. So the count
    travels in the verdict, visible to whoever reads it, and the state stays CLEAN.
    """
    archived = schedule_tree["task_dir"] / "_archived" / "12-a-retired-job.md"
    archived.write_text(ROUTE_TASK_BODY, encoding="utf-8")
    scan = unattended_schedule_scan(**schedule_tree)
    task = scan[TASK_SURFACE]
    assert task.state == CLEAN, _verdicts(scan)
    assert "_archived: 1 read, 1 naming the route, not dispatchable" in " ".join(task.notes), (
        f"the archived hit was not reported separately: {task.notes}")


def test_a_task_file_naming_the_route_turns_that_surface_red_and_names_the_file(schedule_tree):
    """Clause 2's first half, through the shape a real schedule takes.

    The planted text is `BENIGN_TASK` plus one fenced block, so the only difference
    from the green fixture is the route's own command line.
    """
    task = plant_task_file(schedule_tree["task_dir"], ROUTE_TASK_BODY)
    scan = unattended_schedule_scan(**schedule_tree)
    assert scan[TASK_SURFACE].state == HIT, _verdicts(scan)
    assert scan[TASK_SURFACE].hits == (task.name,), _verdicts(scan)
    assert [scan[s].state for s in (QUEUE_SURFACE, UNIT_SURFACE, SUPERVISOR_SURFACE)] \
        == [CLEAN] * 3, _verdicts(scan)


def test_a_queue_row_carrying_the_route_turns_that_surface_red_and_names_the_row(schedule_tree):
    """Clause 2's second half: the row is named by id and by column, not just counted."""
    row_id = plant_queue_row(schedule_tree["workers_db"],
                             {"cmd": "scripts/memory/entity_junk_merge.py --apply"})
    scan = unattended_schedule_scan(**schedule_tree)
    assert scan[QUEUE_SURFACE].state == HIT, _verdicts(scan)
    assert scan[QUEUE_SURFACE].hits == (f"queue row {row_id} column payload_json",), (
        _verdicts(scan))
    assert [scan[s].state for s in (TASK_SURFACE, UNIT_SURFACE, SUPERVISOR_SURFACE)] \
        == [CLEAN] * 3, _verdicts(scan)


def test_a_hit_on_each_of_the_four_surfaces_names_its_own_file_or_row(schedule_tree):
    """Clause 1 in full: four surfaces, four independent verdicts, four locators.

    Clause 2 only asks for fixtures on the task-file and queue arms, so this is the
    node that pins the other two, including the two paths that a `git grep` over the
    repository cannot reach at all.
    """
    task, row_id, unit, conf = plant_route_everywhere(schedule_tree)
    scan = unattended_schedule_scan(**schedule_tree)
    assert [v.state for v in scan.values()] == [HIT] * 4, _verdicts(scan)
    assert scan[TASK_SURFACE].hits == (task.name,), _verdicts(scan)
    assert scan[QUEUE_SURFACE].hits == (f"queue row {row_id} column payload_json",), (
        _verdicts(scan))
    assert scan[UNIT_SURFACE].hits == (unit.name,), _verdicts(scan)
    assert scan[SUPERVISOR_SURFACE].hits == ("conf.d/entity-junk-merge.conf",), (
        _verdicts(scan))


@pytest.mark.parametrize("removed", ["task_dir", "workers_db", "units_dir", "supervisor_dir"])
def test_removing_a_store_gives_a_stated_no_data_naming_that_store(schedule_tree, removed):
    """Clause 3, one arm per surface: absence is an ANSWER, never a pass.

    Each arm removes exactly one store and asserts two things at once — that the
    verdict for THAT surface is NO_DATA with a reason naming the missing path, and that
    the other three still report CLEAN, which is what makes this four checks rather
    than one flag for "some store was missing". The queue arm adds the stray-database
    assertion, because a reader that opens a missing store for writing leaves behind an
    empty file the next reader takes for an empty queue (#3095).
    """
    path = Path(schedule_tree[removed])
    if removed == "workers_db":
        path.unlink()
    else:
        shutil.rmtree(path)
    scan = unattended_schedule_scan(**schedule_tree)
    verdict = scan[SURFACE_OF_ROOT[removed]]
    assert verdict.state == NO_DATA, _verdicts(scan)
    assert str(path) in verdict.reason, _verdicts(scan)
    others = [scan[surface].state for root, surface in SURFACE_OF_ROOT.items()
              if root != removed]
    assert others == [CLEAN] * 3, _verdicts(scan)
    if removed == "workers_db":
        strays = [p.name for p in path.parent.iterdir() if p.suffix == ".db"]
        assert strays == [], f"the scan created a store it was told to read: {strays}"


@pytest.mark.parametrize("damage", ["queue table removed", "not a database"])
def test_an_unreadable_workers_database_is_no_data_naming_it(schedule_tree, damage):
    """The half of clause 2 that an absent store does not cover: present and unreadable.

    This is the dangerous case, because the file IS there, so any existence check
    passes, and a reader that then reports its silence has produced a clean that no
    query established. Both arms leave the file IN PLACE, so the reason can only have
    come from the failed read and not from a deleted file.
    """
    db = Path(schedule_tree["workers_db"])
    if damage == "queue table removed":
        conn = sqlite3.connect(db)
        conn.execute("DROP TABLE queue")
        conn.commit()
        conn.close()
    else:
        # The `-wal` has to go first. Measured here: replace a queue database's main
        # file with 56 bytes of prose while its write-ahead log stands, and a
        # read-only open still answers `PRAGMA table_info("queue")` with all 17
        # columns — SQLite recovers the schema and the rows out of the WAL, so the
        # corruption would have been invisible and this node would have been a green
        # that proves nothing.
        for suffix in ("-wal", "-shm"):
            db.with_name(db.name + suffix).unlink(missing_ok=True)
        db.write_bytes(b"this is no sqlite database, and no table is hiding in it")
    scan = unattended_schedule_scan(**schedule_tree)
    verdict = scan[QUEUE_SURFACE]
    assert verdict.state == NO_DATA, _verdicts(scan)
    assert str(db) in verdict.reason, _verdicts(scan)
    assert db.exists(), "the reason must come from an unreadable store, not a removed one"


def test_the_scan_writes_no_bytes_and_opens_only_the_queue_read_only(schedule_tree, monkeypatch):
    """Clause 5, pinned on a tree that has hits to find.

    A scan over empty surfaces proves nothing about writes, so all four surfaces are
    planted first and the read-only claim is made about a call that genuinely read the
    database. Every `sqlite3.connect` the call makes is recorded, and the claim is that
    there is exactly one, that it carries `mode=ro`, that it names the store by its
    full path, and that `kg.sqlite` is nowhere in it.
    """
    plant_route_everywhere(schedule_tree)
    before = _surface_state(schedule_tree)
    opens = []
    real_connect = sqlite3.connect

    def spy(*args, **kwargs):
        opens.append(str(args[0] if args else kwargs.get("database")))
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", spy)
    scan = unattended_schedule_scan(**schedule_tree)
    assert [v.state for v in scan.values()] == [HIT] * 4, (
        "a scan that found nothing proves nothing about writes")
    assert opens == [f"file:{Path(schedule_tree['workers_db']).as_posix()}?mode=ro"], (
        f"the queue was not the only store opened, read-only, by full path: {opens}")
    assert not [o for o in opens if "kg.sqlite" in o], (
        f"the scan opened the fact store, which clause 5 forbids: {opens}")
    assert _surface_state(schedule_tree) == before, (
        "the scan changed bytes on a surface it was only reading")


@pytest.mark.live_vault
def test_nothing_on_the_live_machine_schedules_this_route_unattended():
    """The same scan over the four real roots, marked so the gate cannot run it.

    `scripts/automod/gate.py::TESTS_MARK_EXPR` is `not live_vault and not
    fault_injection`, so the fixture arms above are the only gate-visible ones, and
    this node's reading is owed after landing: at the gate the queue would be the
    round's own store and the vault and unit halves resolve through the round's HOME
    farm to live content no round owns (`scripts/automod/worktree.py::HOME_LINK_SKIP`
    skips `lloyd` and `lloyd-data` alone).

    It asserts CLEAN, not merely "not HIT", on all four: each store is present on this
    machine (60 task files, 10 569 queue rows, 25 entries under
    `~/.config/systemd/user/`, 15 files under `agent-services/supervisor/`, measured
    2026-12-04), so a NO_DATA here is a defect in the check rather than a fact about
    the box. What a HIT would mean is a surface whose text names the route at all —
    this is a substring scan, not a parser — and that strictness is deliberate: the
    check cannot tell a schedule from a note about one, a false red costs one look, and
    a false green is #4780.
    """
    scan = unattended_schedule_scan(**_live_schedule_roots())
    assert [v.state for v in scan.values()] == [CLEAN] * 4, _verdicts(scan)
