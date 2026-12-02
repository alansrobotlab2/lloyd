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
"""
import json
import pytest
import subprocess
import sys
import importlib.util
import shutil
import tempfile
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
